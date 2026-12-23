#!/usr/bin/env python3
"""Zotero live query CLI — fast, compact, read-only access to your Zotero library.

Connects via multi-backend fallback (Local API -> Web API -> read-only SQLite)
so queries stay in sync without stuffing the entire library into context.
Citation keys prefer Better BibTeX JSON-RPC when available and fall back to
Zotero item fields or an optional `ZOTERO_BIB` file.

Examples:
    zotero-query find "laguerre tessellation" -n 8
    zotero-query find "mesoscale fracture" --fast
    zotero-query new --since 2026-01-01 -n 30
    zotero-query show 4VQ8NNEE
    zotero-query read 4VQ8NNEE --grep "Euler"
    zotero-query pdf 4VQ8NNEE --json
    zotero-query notes 4VQ8NNEE
    zotero-query stats
    zotero-query doctor
    zotero-query export-source --collection "Review" --out ./wb-export
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import urllib.request

from .paths import sha256_file, zotero_open_pdf_uri, zotero_select_uri

BIB_PATH = Path(os.environ["ZOTERO_BIB"]).expanduser() if os.getenv("ZOTERO_BIB") else None
BBT_RPC = "http://127.0.0.1:23119/better-bibtex/json-rpc"

_SKIP_TYPES = frozenset({"attachment", "note", "annotation"})
_YEAR_RE = re.compile(r"(1[89]\d\d|20\d\d)")


# ── Formatting helpers ────────────────────────────────────────────────────────


def _year(data: dict) -> str:
    m = _YEAR_RE.search(data.get("date") or "")
    return m.group(1) if m else "????"


def _first_author(data: dict) -> str:
    for c in data.get("creators") or []:
        name = c.get("lastName") or c.get("name") or ""
        if name:
            return name
    return "?"


def _clip(text: str, width: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= width else text[: width - 1] + "…"


def _row(key: str, data: dict, width: int = 78) -> str:
    return (
        f"{key} {_year(data)} {_clip(_first_author(data), 16):<16} "
        f"{_clip(data.get('title') or '', width)}"
    )


def _is_paper(data: dict) -> bool:
    """True for top-level bibliographic items (excluding attachments/notes/annotations/deleted)."""
    return (
        not data.get("parentItem")
        and data.get("itemType") not in _SKIP_TYPES
        and not data.get("deleted")
    )


# ── citekey ───────────────────────────────────────────────────────────────────


def _live_citekeys(keys: list[str]) -> dict[str, str]:
    """Fetch authoritative citation keys from Better BibTeX JSON-RPC if running."""
    if not keys:
        return {}
    body = json.dumps({"jsonrpc": "2.0", "method": "item.citationkey", "params": [keys]}).encode()
    req = urllib.request.Request(BBT_RPC, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r).get("result") or {}
    except Exception:
        return {}


def _bib_citekeys() -> dict[str, str]:
    """Normalized title -> citekey offline fallback from `ZOTERO_BIB`."""
    if BIB_PATH is None or not BIB_PATH.exists():
        return {}
    text = BIB_PATH.read_text(encoding="utf-8", errors="replace")
    out: dict[str, str] = {}
    for block in re.split(r"\n(?=@)", text):
        m = re.match(r"@\w+\s*\{\s*([^,\s]+)", block)
        if not m:
            continue
        tm = re.search(r"\btitle\s*=\s*[{\"](.+?)[}\"]\s*,?\s*\n", block, re.S)
        if not tm:
            continue
        norm = re.sub(r"[^a-z0-9]+", "", tm.group(1).lower())
        if norm:
            out.setdefault(norm, m.group(1))
    return out


def _citekeys_for(pairs: list[tuple[str, dict]]) -> dict[str, str]:
    """key -> citekey: query BBT first, then item field / optional `.bib` fallback."""
    live = _live_citekeys([k for k, _ in pairs])
    if len(live) < len(pairs):
        table = _bib_citekeys()
        for key, data in pairs:
            if not live.get(key):
                norm = re.sub(r"[^a-z0-9]+", "", (data.get("title") or "").lower())
                if ck := data.get("citationKey") or table.get(norm):
                    live[key] = ck
    return live


# ── Backend ───────────────────────────────────────────────────────────────────


def _client():
    import logging

    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    from zotero_mcp.client import get_client

    return get_client()


def _pairs(items) -> list[tuple[str, dict]]:
    """Normalize ZoteroItem or raw API dicts into `(key, data)` tuples."""
    return [(i.key, i.data) if hasattr(i, "data") else (i["key"], i["data"]) for i in items]


def _brief(data: dict) -> dict:
    return {
        "year": _year(data),
        "first_author": _first_author(data),
        "title": data.get("title") or "",
        "type": data.get("itemType") or "",
        "doi": data.get("DOI") or "",
        "date": data.get("date") or "",
    }


# ── Subcommands ───────────────────────────────────────────────────────────────


def cmd_find(args) -> int:
    client = _client()
    qmode = "titleCreatorYear" if args.fast else "everything"
    items = _pairs(client.search(args.query, qmode=qmode, tag=args.tag, limit=args.limit))
    if not items:
        print(f"(0 matches) backend={client.backend} qmode={qmode}")
        return 0
    if args.json:
        print(json.dumps([{"key": k, **_brief(d)} for k, d in items], ensure_ascii=False, indent=1))
        return 0
    cks = _citekeys_for(items)
    for key, data in items:
        print(_row(key, data) + (f"  [{cks[key]}]" if cks.get(key) else ""))
    print(f"({len(items)} matches, backend={client.backend}, qmode={qmode})")
    return 0


def cmd_new(args) -> int:
    """List recently added items (optionally filtered by `--since YYYY-MM-DD`)."""
    since = args.since or (
        datetime.fromtimestamp(BIB_PATH.stat().st_mtime).strftime("%Y-%m-%d")
        if BIB_PATH is not None and BIB_PATH.exists()
        else None
    )
    client = _client()
    items = _pairs(client.get_recent_items(since=since, limit=args.limit))
    if args.json:
        print(
            json.dumps(
                [{"key": k, "added": (d.get("dateAdded") or "")[:10], **_brief(d)} for k, d in items],
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0
    for key, data in items:
        print((data.get("dateAdded") or "")[:10] or "????-??-??", _row(key, data, 70))
    scope = f" since {since}" if since else ""
    print(f"({len(items)} items{scope}, backend={client.backend})")
    return 0


def cmd_show(args) -> int:
    client = _client()
    item, _ = client.resolve_item(args.key)
    if item is None:
        print(f"Item not found: {args.key}")
        return 1
    d = item.data
    ck = _citekeys_for([(item.key, d)]).get(item.key)
    if args.json:
        print(json.dumps({"key": item.key, "citekey": ck, **d}, ensure_ascii=False, indent=1))
        return 0
    print(f"{d.get('title') or '(Untitled)'}")
    print(f"  key      {item.key}")
    if ck:
        print(f"  citekey  {ck}")
    print(f"  uri      {zotero_select_uri(item.key)}")
    print(f"  type     {d.get('itemType')}    date {d.get('date') or '?'}")
    creators = "; ".join(
        (c.get("lastName") or c.get("name") or "") + (f", {c['firstName']}" if c.get("firstName") else "")
        for c in (d.get("creators") or [])[:6]
    )
    if creators:
        print(f"  authors  {_clip(creators, 160)}")
    for label, field in (
        ("venue", "publicationTitle"),
        ("publisher", "publisher"),
        ("doi", "DOI"),
        ("url", "url"),
        ("added", "dateAdded"),
    ):
        if v := d.get(field):
            print(f"  {label:<8} {_clip(str(v), 140)}")
    if tags := [t.get("tag") for t in (d.get("tags") or []) if t.get("tag")]:
        print(f"  tags     {_clip(', '.join(tags), 140)}")
    if abstract := d.get("abstractNote"):
        print(f"  abstract {_clip(abstract, args.abstract)}")
    if path := client.get_pdf_path(item.key):
        print(f"  pdf      {path}")
    return 0


def cmd_read(args) -> int:
    client = _client()
    item, _ = client.resolve_item(args.key)
    key = item.key if item is not None else args.key
    if args.grep:
        res = client.search_in_pdf(key, args.grep, regex=True, max_matches=args.max_lines)
        for hit in res.hits:
            print(f"p.{hit.page}: {hit.snippet}")
        print(f"(--grep '{args.grep}': {res.total_matches} matches across {res.total_pages or '?'} pages)")
        return 0
    text = client.get_fulltext(key)
    if not text:
        print(f"No readable full text for {key}")
        return 1
    print(text[: args.max])
    if len(text) > args.max:
        print(f"\n… (full text {len(text)} chars, truncated to {args.max}; use --grep or --max)")
    return 0


def cmd_pdf(args) -> int:
    client = _client()
    item, _ = client.resolve_item(args.key)
    key = item.key if item is not None else args.key
    att = client.get_primary_pdf_attachment(key)
    path = att.resolved_path if att is not None and att.resolved_path is not None else client.get_pdf_path(key)
    if not path:
        reason = f" ({att.missing_reason})" if att is not None and att.missing_reason else ""
        print(f"No PDF found for {key}{reason}", file=sys.stderr)
        return 1
    if args.json:
        payload = {
            "item_key": key,
            "attachment_key": att.key if att else None,
            "path": str(path),
            "size_bytes": path.stat().st_size,
            "sha256": sha256_file(path),
            "zotero_select_uri": zotero_select_uri(key),
            "zotero_open_pdf_uri": zotero_open_pdf_uri(att.key) if att else None,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(path)
    return 0


def cmd_notes(args) -> int:
    client = _client()
    item, _ = client.resolve_item(args.key)
    if item is None:
        print(f"Item not found: {args.key}", file=sys.stderr)
        return 1
    bundle = client.get_item_notes(item.key)
    if args.json:
        print(json.dumps({"item_key": item.key, **bundle}, ensure_ascii=False, indent=2))
        return 0
    print(f"Notes: {len(bundle['notes'])}, Annotations: {len(bundle['annotations'])}")
    for n in bundle["notes"]:
        print(f"[note {n['key']}] {n['text']}")
    for a in bundle["annotations"]:
        print(f"[{a['type']} p.{a['page_label'] or '?'}] {a['text']}")
        if a["comment"]:
            print(f"  comment: {a['comment']}")
    return 0


def cmd_stats(args) -> int:
    from .ops import run_doctor

    report = run_doctor()
    sq = report["backends"]["sqlite"]
    print(f"backend      {report['active_backend'] or 'none'}")
    print(f"data_dir     {report['paths']['data_dir']} ({report['paths']['source']})")
    if sq["readable"]:
        print(f"items        {sq['top_level_items']} top-level")
        print(
            f"pdfs         {sq['pdf_attachments']} "
            f"({sq['linked_attachments']} linked, {sq['relative_attachments']} relative)"
        )
    if BIB_PATH is not None and BIB_PATH.exists():
        table = _bib_citekeys()
        print(
            f"bib          {len(table)} titles @ {BIB_PATH} "
            f"({datetime.fromtimestamp(BIB_PATH.stat().st_mtime):%Y-%m-%d})"
        )
    return 0


def cmd_doctor(args) -> int:
    from .ops import format_doctor_report, run_doctor

    report = run_doctor()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_doctor_report(report))
    return 0 if report["ok"] else 1


def cmd_export_source(args) -> int:
    from .bridge import export_warpbeam_source

    client = _client()
    keys = [k.strip() for k in (args.keys or "").split(",") if k.strip()] or None
    result = export_warpbeam_source(
        client,
        out_dir=Path(args.out),
        collection=args.collection,
        tag=args.tag,
        query=args.query,
        item_keys=keys,
        limit=args.limit,
        source_id=args.source_id,
        state_path=Path(args.state) if args.state else None,
        emit_withdrawals=args.emit_withdrawals,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    prefix = "[dry-run] " if result["dry_run"] else ""
    print(
        f"{prefix}WarpBeam source/1 export -> {result['out_dir']}\n"
        f"  selected  : {result['selected']}\n"
        f"  emitted   : {result['emitted']} events\n"
        f"  unchanged : {result['unchanged']}\n"
        f"  skipped   : {len(result['skipped'])}"
    )
    for sk in result["skipped"]:
        print(f"  skip {sk['item_key']}: {sk['reason']}")
    if result["emitted"] > 0:
        print(
            "\nNext (in WarpBeam):\n"
            f'  for f in "{result["events_dir"]}"/*.json; do\n'
            f'    warpbeam --home <LIB> source apply "$f" --objects "{result["objects_dir"]}"\n'
            "  done"
        )
    return 0


# ── CLI ───────────────────────────────────────────────────────────────────────


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("find", help="Search the Zotero library (full-text by default)")
    f.add_argument("query")
    f.add_argument("-n", "--limit", type=int, default=8)
    f.add_argument("--fast", action="store_true", help="Search title/creator/year only")
    f.add_argument("--tag")
    f.add_argument("--json", action="store_true")
    f.set_defaults(func=cmd_find)

    n = sub.add_parser("new", help="List recently added items")
    n.add_argument("--since", help="YYYY-MM-DD lower bound")
    n.add_argument("-n", "--limit", type=int, default=25)
    n.add_argument("--json", action="store_true")
    n.set_defaults(func=cmd_new)

    s = sub.add_parser("show", help="Show item metadata")
    s.add_argument("key")
    s.add_argument("--abstract", type=int, default=400)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_show)

    r = sub.add_parser("read", help="Read PDF text or grep inside a PDF")
    r.add_argument("key")
    r.add_argument("--max", type=int, default=4000)
    r.add_argument("--grep", help="Regex pattern to locate matching pages and snippets")
    r.add_argument("--max-lines", type=int, default=40)
    r.set_defaults(func=cmd_read)

    d = sub.add_parser("pdf", help="Resolve local PDF path (and optional SHA-256 / URI JSON)")
    d.add_argument("key")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_pdf)

    nt = sub.add_parser("notes", help="Read item notes and PDF annotations")
    nt.add_argument("key")
    nt.add_argument("--json", action="store_true")
    nt.set_defaults(func=cmd_notes)

    st = sub.add_parser("stats", help="Show library and backend summary")
    st.set_defaults(func=cmd_stats)

    doc = sub.add_parser("doctor", help="Diagnose Zotero Local API, SQLite, linked paths, and PDF extractors")
    doc.add_argument("--json", action="store_true")
    doc.set_defaults(func=cmd_doctor)

    exp = sub.add_parser("export-source", help="Export selected PDFs as WarpBeam source/1 events")
    exp.add_argument("--out", required=True, help="Output directory for events/, objects/, manifest.json")
    exp.add_argument("--collection", help="Collection key or name")
    exp.add_argument("--tag", help="Tag filter (e.g. 'review' or 'a || b')")
    exp.add_argument("--query", help="Search query")
    exp.add_argument("--keys", help="Comma-separated item keys or citation keys")
    exp.add_argument("--limit", type=int, default=200)
    exp.add_argument("--source-id", default="zotero")
    exp.add_argument("--state", help="Optional revision-tracking state JSON path")
    exp.add_argument("--emit-withdrawals", action="store_true", help="Emit withdraw events for removed docs")
    exp.add_argument("--dry-run", action="store_true")
    exp.add_argument("--json", action="store_true")
    exp.set_defaults(func=cmd_export_source)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
