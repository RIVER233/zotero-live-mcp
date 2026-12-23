"""Zero-dependency WarpBeam `source/1` read-only export bridge.

Exports selected Zotero items (by collection, tag, search query, or explicit
item keys) into:
  - `<out>/events/*.json`  : strict WarpBeam `source/1` events (7 required fields)
  - `<out>/objects/<sha256>`: content-addressed PDF bytes (regular files, never symlinks)
  - `<out>/manifest.json`  : Zotero identity bridge (doc_id <-> item_key, attachment_key,
                             citation_key, DOI, Zotero deep links) for SourceMap & citations
  - `<state>`              : optional revision tracker so replacing a PDF (e.g. arXiv v1 ->
                             journal final) automatically increments `revision`

This module never imports WarpBeam and never writes back to Zotero.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from typing import Any

from .client import ZoteroClient, ZoteroError, ZoteroItem
from .paths import sha256_file, zotero_open_pdf_uri, zotero_select_uri

SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_OBJECT_BYTES = 32 * 1024 * 1024  # WarpBeam source/1 limit: 32 MiB
MAX_EVENT_BYTES = 16 * 1024  # WarpBeam source/1 limit: 16 KiB


def validate_source_identifier(value: str, field_name: str) -> str:
    """Validate WarpBeam `source/1` `source_id` / `doc_id` rules."""
    if not SOURCE_ID_RE.fullmatch(value or ""):
        raise ZoteroError(
            "invalid_input",
            f"{field_name} '{value}' must be 1-128 ASCII chars starting with [A-Za-z0-9] "
            "followed by [A-Za-z0-9._-].",
        )
    return value


def make_doc_id(item_key: str, *, prefix: str = "zotero") -> str:
    """Build a stable, ASCII-safe WarpBeam `doc_id` from a Zotero item key."""
    clean_prefix = re.sub(r"[^A-Za-z0-9._-]+", "-", (prefix or "zotero").strip()).strip("._-") or "zotero"
    clean_key = re.sub(r"[^A-Za-z0-9._-]+", "", (item_key or "").strip())
    doc_id = f"{clean_prefix}_{clean_key}"
    return validate_source_identifier(doc_id, "doc_id")


def build_source_event(
    *,
    source_id: str,
    doc_id: str,
    revision: int,
    operation: str,
    media_type: str,
    sha256: str,
) -> dict[str, Any]:
    """Construct and validate a strict WarpBeam `source/1` event payload."""
    validate_source_identifier(source_id, "source_id")
    validate_source_identifier(doc_id, "doc_id")
    if not isinstance(revision, int) or revision < 1:
        raise ZoteroError("invalid_input", f"revision must be a positive integer (got {revision!r}).")
    if operation not in ("upsert", "withdraw"):
        raise ZoteroError("invalid_input", f"operation must be 'upsert' or 'withdraw' (got {operation!r}).")
    if media_type not in ("application/pdf", "text/plain"):
        raise ZoteroError("invalid_input", f"media_type must be 'application/pdf' or 'text/plain' (got {media_type!r}).")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        raise ZoteroError("invalid_input", f"sha256 must be 64 lowercase hex chars (got {sha256!r}).")

    event = {
        "schema": "source/1",
        "source_id": source_id,
        "doc_id": doc_id,
        "revision": revision,
        "operation": operation,
        "media_type": media_type,
        "sha256": sha256,
    }
    encoded = json.dumps(event, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_EVENT_BYTES:
        raise ZoteroError("invalid_input", f"source/1 event exceeds 16 KiB ({len(encoded)} bytes).")
    return event


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"schema": "zotero-live-export-state/1", "documents": {}}
    data = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("documents"), dict):
        raise ZoteroError("read_failed", f"Invalid export state file: {state_path}")
    return data


def _collect_items(
    client: ZoteroClient,
    *,
    collection: str | None = None,
    tag: str | None = None,
    query: str | None = None,
    item_keys: list[str] | None = None,
    limit: int = 200,
) -> list[ZoteroItem]:
    items_by_key: dict[str, ZoteroItem] = {}

    if item_keys:
        for ref in item_keys:
            item, _ = client.resolve_item(ref)
            if item is None:
                raise ZoteroError("not_found", f"No Zotero item found for '{ref}'.")
            items_by_key[item.key] = item

    if collection:
        col, col_items = client.get_collection_items(collection, limit=limit)
        if col is None:
            raise ZoteroError("not_found", f"Zotero collection '{collection}' not found.")
        for item in col_items:
            items_by_key[item.key] = item

    if query is not None or (tag and not collection and not item_keys):
        found = client.search(query or "", qmode="everything", tag=tag, limit=limit)
        for item in found:
            items_by_key[item.key] = item

    if not item_keys and not collection and query is None and not tag:
        raise ZoteroError(
            "invalid_input",
            "Specify at least one selector: --collection, --tag, --query, or --keys.",
        )

    return list(items_by_key.values())


def _item_year(data: dict[str, Any]) -> str:
    m = re.search(r"(1[89]\d\d|20\d\d)", data.get("date") or "")
    return m.group(1) if m else ""


def _item_authors(data: dict[str, Any]) -> list[str]:
    out = []
    for c in data.get("creators") or []:
        if c.get("firstName") and c.get("lastName"):
            out.append(f"{c['lastName']}, {c['firstName']}")
        elif c.get("lastName"):
            out.append(c["lastName"])
        elif c.get("name"):
            out.append(c["name"])
    return out


def export_warpbeam_source(
    client: ZoteroClient,
    *,
    out_dir: Path,
    collection: str | None = None,
    tag: str | None = None,
    query: str | None = None,
    item_keys: list[str] | None = None,
    limit: int = 200,
    source_id: str = "zotero",
    doc_prefix: str = "zotero",
    state_path: Path | None = None,
    emit_withdrawals: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Export selected Zotero PDFs as WarpBeam `source/1` events + `objects/` + `manifest.json`."""
    validate_source_identifier(source_id, "source_id")
    out_dir = Path(out_dir).expanduser()
    events_dir = out_dir / "events"
    objects_dir = out_dir / "objects"
    state_file = Path(state_path).expanduser() if state_path else (out_dir / ".zotero-export-state.json")

    state = _load_state(state_file)
    docs_state: dict[str, Any] = dict(state["documents"])
    items = _collect_items(
        client,
        collection=collection,
        tag=tag,
        query=query,
        item_keys=item_keys,
        limit=limit,
    )

    exported_events: list[dict[str, Any]] = []
    unchanged: list[str] = []
    skipped: list[dict[str, str]] = []
    manifest_entries: list[dict[str, Any]] = []
    seen_doc_ids: set[str] = set()

    if not dry_run:
        events_dir.mkdir(parents=True, exist_ok=True)
        objects_dir.mkdir(parents=True, exist_ok=True)

    seq = 1
    for item in sorted(items, key=lambda it: it.key):
        doc_id = make_doc_id(item.key, prefix=doc_prefix)
        seen_doc_ids.add(doc_id)

        att = client.get_primary_pdf_attachment(item.key) if hasattr(client, "get_primary_pdf_attachment") else None
        pdf_path = att.resolved_path if att is not None and att.resolved_path is not None else client.get_pdf_path(item.key)
        if pdf_path is None or not pdf_path.is_file():
            reason = att.missing_reason if att is not None and att.missing_reason else "No local PDF attachment found."
            skipped.append({"item_key": item.key, "doc_id": doc_id, "reason": reason})
            continue

        size = pdf_path.stat().st_size
        if size > MAX_OBJECT_BYTES:
            skipped.append(
                {
                    "item_key": item.key,
                    "doc_id": doc_id,
                    "reason": f"PDF size ({size} bytes) exceeds WarpBeam source/1 32 MiB limit.",
                }
            )
            continue

        digest = sha256_file(pdf_path)
        prev = docs_state.get(doc_id)
        att_key = att.key if att is not None else None

        if prev and prev.get("status") == "active" and prev.get("sha256") == digest:
            revision = int(prev["revision"])
            unchanged.append(doc_id)
        else:
            revision = int(prev["revision"]) + 1 if prev else 1
            event = build_source_event(
                source_id=source_id,
                doc_id=doc_id,
                revision=revision,
                operation="upsert",
                media_type="application/pdf",
                sha256=digest,
            )
            event_filename = f"{seq:04d}-{doc_id}-r{revision}-upsert.json"
            seq += 1
            if not dry_run:
                obj_dest = objects_dir / digest
                if not obj_dest.exists():
                    # Copy as a regular file; WarpBeam source/1 rejects symlink objects.
                    shutil.copyfile(pdf_path, obj_dest)
                (events_dir / event_filename).write_text(
                    json.dumps(event, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            exported_events.append({"file": str(events_dir / event_filename), "event": event})
            docs_state[doc_id] = {
                "revision": revision,
                "sha256": digest,
                "status": "active",
                "item_key": item.key,
                "attachment_key": att_key,
            }

        manifest_entries.append(
            {
                "source_id": source_id,
                "doc_id": doc_id,
                "revision": revision,
                "sha256": digest,
                "item_key": item.key,
                "attachment_key": att_key,
                "citation_key": item.data.get("citationKey") or "",
                "title": item.data.get("title") or "Untitled",
                "authors": _item_authors(item.data),
                "year": _item_year(item.data),
                "doi": item.data.get("DOI") or "",
                "zotero_select_uri": zotero_select_uri(item.key),
                "zotero_open_pdf_uri": zotero_open_pdf_uri(att_key) if att_key else None,
            }
        )

    if emit_withdrawals:
        for doc_id in sorted(docs_state):
            prev = docs_state[doc_id]
            if doc_id in seen_doc_ids or prev.get("status") != "active":
                continue
            revision = int(prev["revision"]) + 1
            event = build_source_event(
                source_id=source_id,
                doc_id=doc_id,
                revision=revision,
                operation="withdraw",
                media_type="application/pdf",
                sha256=prev["sha256"],
            )
            event_filename = f"{seq:04d}-{doc_id}-r{revision}-withdraw.json"
            seq += 1
            if not dry_run:
                (events_dir / event_filename).write_text(
                    json.dumps(event, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            exported_events.append({"file": str(events_dir / event_filename), "event": event})
            docs_state[doc_id] = {**prev, "revision": revision, "status": "withdrawn"}

    manifest = {
        "schema": "zotero-live-warpbeam-manifest/1",
        "source_id": source_id,
        "documents": manifest_entries,
    }

    if not dry_run:
        (out_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        state_out = {"schema": "zotero-live-export-state/1", "documents": docs_state}
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            json.dumps(state_out, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return {
        "dry_run": dry_run,
        "out_dir": str(out_dir),
        "events_dir": str(events_dir),
        "objects_dir": str(objects_dir),
        "manifest_path": str(out_dir / "manifest.json"),
        "state_path": str(state_file),
        "source_id": source_id,
        "selected": len(items),
        "emitted": len(exported_events),
        "unchanged": len(unchanged),
        "skipped": skipped,
        "events": exported_events,
    }
