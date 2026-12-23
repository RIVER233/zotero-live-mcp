"""
Multi-backend Zotero client with automatic fallback.

Priority: Local API -> Web API -> Read-only SQLite
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import errno
import html
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from typing import Any, Iterator

from dotenv import load_dotenv

from .paths import (
    ZoteroPaths,
    discover_zotero_paths,
    resolve_attachment_path,
    sha256_file,
    zotero_open_pdf_uri,
    zotero_select_uri,
)

load_dotenv(Path.home() / ".config" / "zotero-mcp" / "env")

logger = logging.getLogger(__name__)

# ── Backend detection & auto-discovered paths ─────────────────────────────────

LOCAL_API_BASE = os.getenv("ZOTERO_LOCAL_API_BASE", "http://127.0.0.1:23119").rstrip("/")

_DEFAULT_PATHS = discover_zotero_paths()
ZOTERO_STORAGE: Path = _DEFAULT_PATHS.data_dir
SQLITE_PATH: Path = _DEFAULT_PATHS.sqlite_path
PDF_STORAGE_BASE: Path = _DEFAULT_PATHS.storage_dir
ATTACHMENT_BASE_DIR: Path | None = _DEFAULT_PATHS.base_attachment_dir

# Optional Web API credentials (never configured by default for local-only use)
ZOTERO_API_KEY = os.getenv("ZOTERO_API_KEY")
ZOTERO_LIBRARY_ID = os.getenv("ZOTERO_LIBRARY_ID")
ZOTERO_LIBRARY_TYPE = os.getenv("ZOTERO_LIBRARY_TYPE", "user")

_NON_PAPER_TYPES = frozenset({"attachment", "note", "annotation"})
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def get_zotero_paths() -> ZoteroPaths:
    """Return current Zotero path metadata (re-checking environment/profiles)."""
    return discover_zotero_paths()


def _local_api_reachable() -> bool:
    """Check if Zotero Local API is responding."""
    try:
        import urllib.request

        req = urllib.request.Request(f"{LOCAL_API_BASE}/api/users/0/items/top?limit=1")
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _web_api_available() -> bool:
    """Check if Web API credentials are configured."""
    return bool(ZOTERO_API_KEY and ZOTERO_LIBRARY_ID)


def _sqlite_available() -> bool:
    """Check if Zotero SQLite database is readable."""
    return SQLITE_PATH.exists()


def _is_top_level_paper(data: dict[str, Any]) -> bool:
    """True for top-level bibliographic items (excluding attachments/notes/annotations/deleted)."""
    return (
        not data.get("parentItem")
        and data.get("itemType") not in _NON_PAPER_TYPES
        and not data.get("deleted")
    )


def _html_to_text(raw: str | None) -> str:
    """Convert Zotero HTML notes into compact plain text."""
    if not raw:
        return ""
    text = re.sub(r"</?(p|div|br|li|h[1-6]|tr)\b[^>]*>", "\n", raw, flags=re.I)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


# ── Error kinds and reference kinds ───────────────────────────────────────────
# Failure kinds are reported to the MCP caller so a read error never looks like
# an empty result. Keep the vocabulary small and stable.

ERROR_KINDS = frozenset(
    {
        "not_found",  # item, attachment, or file does not exist
        "read_failed",  # file exists but could not be read or decoded
        "permission_denied",  # exists but not readable by this process
        "dependency_missing",  # PyMuPDF/pdftotext/backend dependency unavailable
        "invalid_input",  # bad page window, bad range, bad reference, bad regex
        "backend_unavailable",  # no Zotero backend reachable at all
    }
)

ITEM_KEY_RE = re.compile(r"^[A-Z0-9]{8}$")
_CITATION_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.-]*$")
_YEAR_IN_KEY_RE = re.compile(r"\d{4}")


class ZoteroError(RuntimeError):
    """A Zotero read failure carrying a machine-readable kind."""

    def __init__(self, kind: str, message: str, *, hint: str | None = None):
        if kind not in ERROR_KINDS:
            raise ValueError(f"unknown Zotero error kind: {kind}")
        super().__init__(message)
        self.kind = kind
        self.hint = hint


def classify_error(exc: BaseException) -> str:
    """Map an exception to one of ERROR_KINDS."""
    if isinstance(exc, ZoteroError):
        return exc.kind
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, (ImportError, ModuleNotFoundError)):
        return "dependency_missing"
    if isinstance(exc, OSError):
        if exc.errno in (errno.EACCES, errno.EPERM):
            return "permission_denied"
        if exc.errno == errno.ENOENT:
            return "not_found"
        return "read_failed"
    if isinstance(exc, (ValueError, TypeError)):
        return "invalid_input"
    return "read_failed"


def classify_ref(ref: str) -> str:
    """Classify a reference the user typed as item key, citation key, or unknown.

    A Zotero item key is exactly 8 upper-case letters/digits. A citation key
    (Better BibTeX) is lower-case and usually contains an underscore, a hyphen,
    a colon, or a four-digit year. A bare PDF page number ("3", "0,3") is
    neither, which keeps page numbers from being mistaken for item handles.
    """
    ref = (ref or "").strip()
    if not ref:
        return "unknown"
    if ITEM_KEY_RE.fullmatch(ref):
        return "item_key"
    if not _CITATION_KEY_RE.fullmatch(ref):
        return "unknown"
    if "_" in ref or "-" in ref or ":" in ref or ref.islower() or _YEAR_IN_KEY_RE.search(ref):
        return "citation_key"
    return "unknown"


# ── Data models ───────────────────────────────────────────────────────────────


@dataclass
class ZoteroItem:
    """Normalized Zotero item across all backends."""

    key: str
    data: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)
    library: dict[str, Any] = field(default_factory=dict)


@dataclass
class AttachmentInfo:
    """Resolved or unresolved PDF/file attachment attached to an item."""

    key: str
    parent_key: str
    content_type: str
    raw_path: str
    resolved_path: Path | None
    missing_reason: str | None = None
    link_mode: int | None = None

    @property
    def zotero_uri(self) -> str:
        return zotero_open_pdf_uri(self.key)


@dataclass
class PdfSearchHit:
    """One keyword/regex match inside a PDF page."""

    page: int
    snippet: str
    match_text: str


@dataclass
class PdfSearchResult:
    """Results of searching inside a single item's PDF."""

    item_key: str
    attachment_key: str | None
    pdf_path: str
    query: str
    regex: bool
    total_pages: int | None
    total_matches: int
    hits: list[PdfSearchHit]
    extractor: str
    truncated: bool = False


# ── SQLite connection & schema helpers ────────────────────────────────────────


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        [table_name],
    ).fetchone()
    return row is not None


@contextmanager
def _sqlite_conn(sqlite_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open Zotero SQLite strictly read-only, falling back to a temp snapshot if locked."""
    target = (sqlite_path or SQLITE_PATH).resolve()
    if not target.exists():
        raise ZoteroError(
            "not_found",
            f"Zotero SQLite database not found at '{target}'.",
            hint="Start Zotero Desktop with Local API enabled, or set ZOTERO_STORAGE_DIR.",
        )

    tmpdir: tempfile.TemporaryDirectory[str] | None = None
    conn: sqlite3.Connection | None = None
    try:
        try:
            conn = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=3.0)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if conn is not None:
                conn.close()
                conn = None
            if not any(tok in msg for tok in ("locked", "busy", "disk i/o error", "protocol error")):
                raise ZoteroError("read_failed", f"Could not open SQLite database '{target}': {exc}") from exc
            # Zotero Desktop holds a lock (or WSL 9p/DrvFs rejects SQLite locking);
            # copy database (+ WAL/SHM if present) to an isolated local temp dir.
            tmpdir = tempfile.TemporaryDirectory(prefix="zotero_ro_")
            snap = Path(tmpdir.name) / target.name
            shutil.copyfile(target, snap)
            for suffix in ("-wal", "-shm"):
                sidecar = target.parent / (target.name + suffix)
                if sidecar.exists():
                    try:
                        shutil.copyfile(sidecar, Path(tmpdir.name) / sidecar.name)
                    except OSError:
                        pass
            conn = sqlite3.connect(snap.resolve().as_uri() + "?mode=ro", uri=True, timeout=3.0)
            conn.row_factory = sqlite3.Row
        yield conn
    finally:
        if conn is not None:
            conn.close()
        if tmpdir is not None:
            tmpdir.cleanup()


def _parse_tag_filter(tag_expr: str) -> tuple[list[str], list[str]]:
    """Parse Zotero-style tag filter (`foo || bar`, `-excluded`, or `foo`).

    Returns `(include_any_tags, exclude_tags)`.
    """
    include_any: list[str] = []
    exclude: list[str] = []
    for part in tag_expr.split("||"):
        token = part.strip()
        if not token:
            continue
        if token.startswith("-") and len(token) > 1:
            exclude.append(token[1:].strip())
        else:
            include_any.append(token)
    return include_any, exclude


def _sqlite_tag_where(tag_expr: str | None) -> tuple[str, list[Any]]:
    """Build SQL WHERE fragments for Zotero tag filtering."""
    if not tag_expr or not tag_expr.strip():
        return "", []
    include_any, exclude = _parse_tag_filter(tag_expr)
    clauses: list[str] = []
    params: list[Any] = []
    if include_any:
        placeholders = ",".join("?" * len(include_any))
        clauses.append(
            f"""EXISTS (
                SELECT 1 FROM itemTags itag
                JOIN tags tg ON tg.tagID = itag.tagID
                WHERE itag.itemID = i.itemID AND LOWER(tg.name) IN ({placeholders})
            )"""
        )
        params.extend(t.lower() for t in include_any)
    for exc_tag in exclude:
        clauses.append(
            """NOT EXISTS (
                SELECT 1 FROM itemTags itag
                JOIN tags tg ON tg.tagID = itag.tagID
                WHERE itag.itemID = i.itemID AND LOWER(tg.name) = ?
            )"""
        )
        params.append(exc_tag.lower())
    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), params


def _sqlite_not_deleted_clause(conn: sqlite3.Connection, alias: str = "i") -> str:
    if _table_exists(conn, "deletedItems"):
        return f" AND NOT EXISTS (SELECT 1 FROM deletedItems di WHERE di.itemID = {alias}.itemID)"
    return ""


# ── SQLite backend ────────────────────────────────────────────────────────────


def _build_field_joins(field_names: list[str], table_alias: str = "i") -> str:
    """Build LEFT JOIN clauses for search queries (< 64 table limit).

    Not suitable for >20 fields — use _fetch_item_fields for single-item lookups.
    """
    joins = []
    for name in field_names:
        alias_data = f"d_{name}"
        alias_value = f"v_{name}"
        joins.append(
            f"LEFT JOIN fields f_{name} ON f_{name}.fieldName = '{name}'\n"
            f"        LEFT JOIN itemData {alias_data} ON {alias_data}.itemID = {table_alias}.itemID"
            f" AND {alias_data}.fieldID = f_{name}.fieldID\n"
            f"        LEFT JOIN itemDataValues {alias_value} ON {alias_value}.valueID = {alias_data}.valueID"
        )
    return "\n        ".join(joins)


def _fetch_item_fields(conn: sqlite3.Connection, item_id: int, field_names: list[str]) -> dict[str, str | None]:
    """Fetch field values for an item via fields+itemData+itemDataValues."""
    placeholders = ",".join("?" * len(field_names))
    rows = conn.execute(
        f"""SELECT f.fieldName, v.value
           FROM fields f
           JOIN itemData d ON d.fieldID = f.fieldID AND d.itemID = ?
           JOIN itemDataValues v ON v.valueID = d.valueID
           WHERE f.fieldName IN ({placeholders})""",
        [item_id] + field_names,
    ).fetchall()
    result = dict.fromkeys(field_names)
    for r in rows:
        result[r["fieldName"]] = r["value"]
    return result


def _sqlite_get_creators(conn: sqlite3.Connection, item_id: int) -> list[dict[str, str]]:
    """Get creators for an item from SQLite."""
    rows = conn.execute(
        """
        SELECT c.firstName, c.lastName, c.fieldMode, ct.creatorType
        FROM creators c
        JOIN itemCreators ic ON ic.creatorID = c.creatorID
        JOIN creatorTypes ct ON ic.creatorTypeID = ct.creatorTypeID
        WHERE ic.itemID = ?
        ORDER BY ic.orderIndex
    """,
        [item_id],
    ).fetchall()
    creators = []
    for r in rows:
        creator: dict[str, str] = {"creatorType": r["creatorType"]}
        if r["firstName"] and r["lastName"]:
            creator["firstName"] = r["firstName"]
            creator["lastName"] = r["lastName"]
        elif r["lastName"]:
            creator["name"] = r["lastName"]
        creators.append(creator)
    return creators


def _sqlite_get_tags(conn: sqlite3.Connection, item_id: int) -> list[dict[str, str]]:
    """Get tags for an item from SQLite."""
    rows = conn.execute(
        """
        SELECT t.name FROM tags t
        JOIN itemTags it ON it.tagID = t.tagID
        WHERE it.itemID = ?
    """,
        [item_id],
    ).fetchall()
    return [{"tag": r["name"]} for r in rows]


def _sqlite_hydrate_item(
    conn: sqlite3.Connection,
    item_id: int,
    key: str,
    type_name: str,
    *,
    date_added: str | None = None,
    date_modified: str | None = None,
    meta: dict[str, Any] | None = None,
) -> ZoteroItem:
    """Build a normalized ZoteroItem from an itemID in SQLite."""
    all_fields = [
        "title",
        "abstractNote",
        "date",
        "publicationTitle",
        "citationKey",
        "url",
        "DOI",
        "extra",
        "journalAbbreviation",
        "volume",
        "issue",
        "pages",
        "publisher",
        "language",
        "ISBN",
        "ISSN",
        "series",
        "edition",
        "place",
        "reportNumber",
        "seriesNumber",
        "archive",
        "archiveLocation",
        "callNumber",
        "rights",
        "accessDate",
    ]
    data: dict[str, Any] = {
        "key": key,
        "itemType": type_name,
    }
    if date_added:
        data["dateAdded"] = date_added
    if date_modified:
        data["dateModified"] = date_modified

    field_values = _fetch_item_fields(conn, item_id, all_fields)
    for name, value in field_values.items():
        if value:
            data[name] = value
    if not data.get("title"):
        data["title"] = "Untitled"

    data["creators"] = _sqlite_get_creators(conn, item_id)
    data["tags"] = _sqlite_get_tags(conn, item_id)

    children_count = conn.execute(
        "SELECT COUNT(*) FROM itemAttachments WHERE parentItemID = ?",
        [item_id],
    ).fetchone()[0]
    merged_meta = {"numChildren": children_count}
    if meta:
        merged_meta.update(meta)
    return ZoteroItem(key=key, data=data, meta=merged_meta)


def _sqlite_search(query: str, qmode: str, tag: str | None, limit: int) -> list[ZoteroItem]:
    """Search Zotero SQLite database directly (offline fallback).

    - Excludes deleted items (`deletedItems`), attachments, notes, and annotations.
    - Supports `tag` filtering (`foo`, `-foo`, `foo || bar`).
    - In `everything` mode, additionally searches item tags, child notes
      (`itemNotes`), and Zotero's `fulltextWords`/`fulltextItemWords` PDF word
      index when those tables exist.
    """
    with _sqlite_conn() as conn:
        terms = [t.strip() for t in re.split(r"[\s\-]+", (query or "").lower()) if t.strip()]
        results: dict[str, ZoteroItem] = {}
        not_deleted = _sqlite_not_deleted_clause(conn, "i")
        tag_sql, tag_params = _sqlite_tag_where(tag)

        # ── Metadata search (title, abstract, creators, date; plus tags/notes in everything mode) ──
        has_notes = _table_exists(conn, "itemNotes")
        metadata_conditions: list[str] = []
        metadata_params: list[Any] = []
        for term in terms:
            like_term = f"%{term}%"
            branches = [
                "LOWER(COALESCE(v_title.value, '')) LIKE ?",
                "LOWER(COALESCE(v_date.value, '')) LIKE ?",
                """EXISTS (
                       SELECT 1 FROM itemCreators ic2
                       JOIN creators c2 ON c2.creatorID = ic2.creatorID
                       WHERE ic2.itemID = i.itemID
                       AND (LOWER(c2.firstName || ' ' || c2.lastName) LIKE ?
                            OR LOWER(c2.lastName || ', ' || c2.firstName) LIKE ?)
                   )""",
            ]
            term_params: list[Any] = [like_term, like_term, like_term, like_term]

            if qmode == "everything":
                branches.append("LOWER(COALESCE(v_abstractNote.value, '')) LIKE ?")
                term_params.append(like_term)
                branches.append(
                    """EXISTS (
                        SELECT 1 FROM itemTags it2
                        JOIN tags t2 ON t2.tagID = it2.tagID
                        WHERE it2.itemID = i.itemID AND LOWER(t2.name) LIKE ?
                    )"""
                )
                term_params.append(like_term)
                if has_notes:
                    branches.append(
                        """EXISTS (
                            SELECT 1 FROM itemNotes n2
                            WHERE n2.parentItemID = i.itemID AND LOWER(COALESCE(n2.note, '')) LIKE ?
                        )"""
                    )
                    term_params.append(like_term)
            else:
                # Keep abstract match in default SQLite mode for compatibility
                branches.append("LOWER(COALESCE(v_abstractNote.value, '')) LIKE ?")
                term_params.append(like_term)

            metadata_conditions.append("(" + " OR ".join(branches) + ")")
            metadata_params.extend(term_params)

        metadata_where = "(" + " AND ".join(metadata_conditions) + ")" if metadata_conditions else "1=1"
        search_fields = ["title", "abstractNote", "date"]
        field_joins = _build_field_joins(search_fields)

        has_date_added = any(r["name"] == "dateAdded" for r in conn.execute("PRAGMA table_info(items)").fetchall())
        date_cols = ", i.dateAdded, i.dateModified" if has_date_added else ""

        metadata_sql = f"""
        SELECT i.itemID, i.key, it.typeName{date_cols}
        FROM items i
        JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
        {field_joins}
        WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
        {not_deleted}
        {tag_sql}
        AND {metadata_where}
        ORDER BY v_date.value DESC, i.itemID DESC
        LIMIT ?
        """
        params = list(tag_params) + metadata_params + [limit]
        for row in conn.execute(metadata_sql, params).fetchall():
            key = row["key"]
            if key not in results:
                results[key] = _sqlite_hydrate_item(
                    conn,
                    row["itemID"],
                    key,
                    row["typeName"],
                    date_added=row["dateAdded"] if has_date_added else None,
                    date_modified=row["dateModified"] if has_date_added else None,
                )

        # ── Offline fulltext word-index search (`everything` mode) ──
        if (
            qmode == "everything"
            and terms
            and len(results) < limit
            and _table_exists(conn, "fulltextWords")
            and _table_exists(conn, "fulltextItemWords")
        ):
            ft_clauses: list[str] = []
            ft_params: list[Any] = []
            for term in terms:
                ft_clauses.append(
                    """EXISTS (
                        SELECT 1 FROM itemAttachments ia_ft
                        JOIN fulltextItemWords fiw ON fiw.itemID = ia_ft.itemID
                        JOIN fulltextWords fw ON fw.wordID = fiw.wordID
                        WHERE ia_ft.parentItemID = i.itemID
                        AND LOWER(fw.word) LIKE ?
                    )"""
                )
                ft_params.append(f"{term}%")

            ft_sql = f"""
            SELECT i.itemID, i.key, it.typeName{date_cols}
            FROM items i
            JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
            WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
            {not_deleted}
            {tag_sql}
            AND {" AND ".join(ft_clauses)}
            ORDER BY i.itemID DESC
            LIMIT ?
            """
            ft_rows = conn.execute(ft_sql, list(tag_params) + ft_params + [limit * 2]).fetchall()
            for row in ft_rows:
                key = row["key"]
                if key not in results:
                    results[key] = _sqlite_hydrate_item(
                        conn,
                        row["itemID"],
                        key,
                        row["typeName"],
                        date_added=row["dateAdded"] if has_date_added else None,
                        date_modified=row["dateModified"] if has_date_added else None,
                        meta={"matchedViaFulltext": True},
                    )
                    if len(results) >= limit:
                        break

        return list(results.values())[:limit]


def _sqlite_get_item(key: str) -> ZoteroItem | None:
    """Get a single item's metadata from SQLite."""
    with _sqlite_conn() as conn:
        has_date_added = any(r["name"] == "dateAdded" for r in conn.execute("PRAGMA table_info(items)").fetchall())
        date_cols = ", i.dateAdded, i.dateModified" if has_date_added else ""
        not_deleted = _sqlite_not_deleted_clause(conn, "i")
        row = conn.execute(
            f"""
            SELECT i.itemID, i.key, it.typeName{date_cols}
            FROM items i
            JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
            WHERE i.key = ?
            {not_deleted}
        """,
            [key],
        ).fetchone()
        if not row:
            return None
        return _sqlite_hydrate_item(
            conn,
            row["itemID"],
            row["key"],
            row["typeName"],
            date_added=row["dateAdded"] if has_date_added else None,
            date_modified=row["dateModified"] if has_date_added else None,
        )


def _sqlite_get_attachments(item_key: str, *, content_type: str | None = "application/pdf") -> list[AttachmentInfo]:
    """List attachments for a parent item (or a standalone attachment key) from SQLite."""
    with _sqlite_conn() as conn:
        not_deleted = _sqlite_not_deleted_clause(conn, "i")
        row = conn.execute(
            f"SELECT i.itemID, i.key FROM items i WHERE i.key = ? {not_deleted}",
            [item_key],
        ).fetchone()
        if not row:
            return []

        parent_id = row["itemID"]
        has_link_mode = any(
            r["name"] == "linkMode" for r in conn.execute("PRAGMA table_info(itemAttachments)").fetchall()
        )
        link_col = ", ia.linkMode" if has_link_mode else ""
        att_not_deleted = _sqlite_not_deleted_clause(conn, "att")

        ct_clause = "AND ia.contentType = ?" if content_type else ""
        params: list[Any] = [parent_id, parent_id]
        if content_type:
            params.append(content_type)

        rows = conn.execute(
            f"""
            SELECT att.key, ia.contentType, ia.path{link_col}
            FROM itemAttachments ia
            JOIN items att ON att.itemID = ia.itemID
            WHERE (ia.parentItemID = ? OR ia.itemID = ?)
            {ct_clause}
            {att_not_deleted}
            ORDER BY att.itemID
        """,
            params,
        ).fetchall()

        out: list[AttachmentInfo] = []
        for att in rows:
            raw_path = att["path"] or ""
            resolved, reason = resolve_attachment_path(
                raw_path,
                attachment_key=att["key"],
                storage_dir=PDF_STORAGE_BASE,
                base_attachment_dir=ATTACHMENT_BASE_DIR,
            )
            out.append(
                AttachmentInfo(
                    key=att["key"],
                    parent_key=item_key,
                    content_type=att["contentType"] or "",
                    raw_path=raw_path,
                    resolved_path=resolved,
                    missing_reason=reason,
                    link_mode=att["linkMode"] if has_link_mode else None,
                )
            )
        return out


def _sqlite_get_pdf_path(item_key: str) -> Path | None:
    """Resolve the host-accessible PDF path for a Zotero item via SQLite."""
    for att in _sqlite_get_attachments(item_key, content_type="application/pdf"):
        if att.resolved_path is not None:
            return att.resolved_path
    return None


def _sqlite_key_for_citation_key(citekey: str) -> str | None:
    """Resolve a Better BibTeX citation key to an item key via SQLite."""
    if not citekey:
        return None
    with _sqlite_conn() as conn:
        not_deleted = _sqlite_not_deleted_clause(conn, "i")
        row = conn.execute(
            f"""
            SELECT i.key
            FROM items i
            JOIN itemData d ON d.itemID = i.itemID
            JOIN fields f ON f.fieldID = d.fieldID
            JOIN itemDataValues v ON v.valueID = d.valueID
            WHERE f.fieldName = 'citationKey' AND LOWER(v.value) = LOWER(?)
            {not_deleted}
            LIMIT 1
        """,
            [citekey],
        ).fetchone()
        return row["key"] if row else None


def _sqlite_get_collections() -> list[dict[str, Any]]:
    """List all non-deleted collections from SQLite."""
    with _sqlite_conn() as conn:
        del_col = (
            "WHERE NOT EXISTS (SELECT 1 FROM deletedCollections dc WHERE dc.collectionID = c.collectionID)"
            if _table_exists(conn, "deletedCollections")
            else ""
        )
        del_item = (
            "AND NOT EXISTS (SELECT 1 FROM deletedItems di WHERE di.itemID = ci.itemID)"
            if _table_exists(conn, "deletedItems")
            else ""
        )
        rows = conn.execute(
            f"""
            SELECT c.collectionName, c.key,
                   COUNT(CASE WHEN ci.itemID IS NOT NULL {del_item} THEN 1 END) as itemCount
            FROM collections c
            LEFT JOIN collectionItems ci ON ci.collectionID = c.collectionID
            {del_col}
            GROUP BY c.collectionID
            ORDER BY c.collectionName
        """
        ).fetchall()
        return [{"name": r["collectionName"], "key": r["key"], "count": r["itemCount"]} for r in rows]


def _sqlite_get_collection_items(collection_ref: str, *, limit: int = 25) -> tuple[dict[str, Any] | None, list[ZoteroItem]]:
    """Fetch top-level items in a collection by key or case-insensitive name."""
    with _sqlite_conn() as conn:
        del_col = (
            "AND NOT EXISTS (SELECT 1 FROM deletedCollections dc WHERE dc.collectionID = c.collectionID)"
            if _table_exists(conn, "deletedCollections")
            else ""
        )
        col = conn.execute(
            f"""
            SELECT c.collectionID, c.collectionName, c.key
            FROM collections c
            WHERE (c.key = ? OR LOWER(c.collectionName) = LOWER(?))
            {del_col}
            LIMIT 1
            """,
            [collection_ref, collection_ref],
        ).fetchone()
        if not col:
            return None, []

        has_date_added = any(r["name"] == "dateAdded" for r in conn.execute("PRAGMA table_info(items)").fetchall())
        date_cols = ", i.dateAdded, i.dateModified" if has_date_added else ""
        not_deleted = _sqlite_not_deleted_clause(conn, "i")
        order_col = "i.dateAdded DESC, i.itemID DESC" if has_date_added else "i.itemID DESC"
        rows = conn.execute(
            f"""
            SELECT i.itemID, i.key, it.typeName{date_cols}
            FROM collectionItems ci
            JOIN items i ON i.itemID = ci.itemID
            JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
            WHERE ci.collectionID = ?
            AND it.typeName NOT IN ('attachment', 'note', 'annotation')
            {not_deleted}
            ORDER BY {order_col}
            LIMIT ?
            """,
            [col["collectionID"], limit],
        ).fetchall()
        items = [
            _sqlite_hydrate_item(
                conn,
                r["itemID"],
                r["key"],
                r["typeName"],
                date_added=r["dateAdded"] if has_date_added else None,
                date_modified=r["dateModified"] if has_date_added else None,
            )
            for r in rows
        ]
        return {"key": col["key"], "name": col["collectionName"], "count": len(items)}, items


def _sqlite_get_recent_items(*, since: str | None = None, limit: int = 20) -> list[ZoteroItem]:
    """List recently added top-level items from SQLite."""
    with _sqlite_conn() as conn:
        has_date_added = any(r["name"] == "dateAdded" for r in conn.execute("PRAGMA table_info(items)").fetchall())
        if not has_date_added:
            raise ZoteroError("read_failed", "SQLite items table has no dateAdded column.")
        not_deleted = _sqlite_not_deleted_clause(conn, "i")
        params: list[Any] = []
        since_clause = ""
        if since:
            since_clause = "AND SUBSTR(i.dateAdded, 1, 10) >= ?"
            params.append(since[:10])
        params.append(limit)
        rows = conn.execute(
            f"""
            SELECT i.itemID, i.key, it.typeName, i.dateAdded, i.dateModified
            FROM items i
            JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
            WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
            {not_deleted}
            {since_clause}
            ORDER BY i.dateAdded DESC, i.itemID DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [
            _sqlite_hydrate_item(
                conn,
                r["itemID"],
                r["key"],
                r["typeName"],
                date_added=r["dateAdded"],
                date_modified=r["dateModified"],
            )
            for r in rows
        ]


def _sqlite_get_item_notes(item_key: str) -> dict[str, list[dict[str, Any]]]:
    """Read child notes and PDF annotations for an item from SQLite."""
    with _sqlite_conn() as conn:
        not_deleted = _sqlite_not_deleted_clause(conn, "i")
        row = conn.execute(
            f"SELECT i.itemID, i.key FROM items i WHERE i.key = ? {not_deleted}",
            [item_key],
        ).fetchone()
        if not row:
            return {"notes": [], "annotations": []}

        parent_id = row["itemID"]
        notes: list[dict[str, Any]] = []
        annotations: list[dict[str, Any]] = []

        if _table_exists(conn, "itemNotes"):
            n_del = _sqlite_not_deleted_clause(conn, "ni")
            n_rows = conn.execute(
                f"""
                SELECT ni.key, n.title, n.note
                FROM itemNotes n
                JOIN items ni ON ni.itemID = n.itemID
                WHERE n.parentItemID = ?
                {n_del}
                ORDER BY ni.itemID
                """,
                [parent_id],
            ).fetchall()
            for nr in n_rows:
                notes.append(
                    {
                        "key": nr["key"],
                        "title": nr["title"] or "",
                        "text": _html_to_text(nr["note"]),
                    }
                )

        if _table_exists(conn, "itemAnnotations"):
            a_del = _sqlite_not_deleted_clause(conn, "ai")
            ann_type_map = {1: "highlight", 2: "note", 3: "image", 4: "ink", 5: "underline"}
            a_rows = conn.execute(
                f"""
                SELECT ai.key AS annKey, att.key AS attKey,
                       a.type, a.text, a.comment, a.color, a.pageLabel, a.sortIndex
                FROM itemAnnotations a
                JOIN items ai ON ai.itemID = a.itemID
                JOIN items att ON att.itemID = a.parentItemID
                JOIN itemAttachments ia ON ia.itemID = a.parentItemID
                WHERE ia.parentItemID = ?
                {a_del}
                ORDER BY a.sortIndex, ai.itemID
                """,
                [parent_id],
            ).fetchall()
            for ar in a_rows:
                raw_type = ar["type"]
                ann_type = ann_type_map.get(raw_type, str(raw_type)) if isinstance(raw_type, int) else str(raw_type or "")
                page_label = ar["pageLabel"] or ""
                page_int = int(page_label) if page_label.isdigit() else None
                annotations.append(
                    {
                        "key": ar["annKey"],
                        "attachment_key": ar["attKey"],
                        "type": ann_type,
                        "color": ar["color"] or "",
                        "page_label": page_label,
                        "text": (ar["text"] or "").strip(),
                        "comment": (ar["comment"] or "").strip(),
                        "zotero_uri": zotero_open_pdf_uri(ar["attKey"], page=page_int),
                    }
                )

        return {"notes": notes, "annotations": annotations}


# ── PDF text reading & in-PDF search ──────────────────────────────────────────

try:
    import pymupdf as _fitz  # PyMuPDF >= 1.24.3
except ImportError:  # pragma: no cover - fallback for older PyMuPDF or missing extra
    try:
        import fitz as _fitz
    except ImportError:
        _fitz = None


def _pdftotext_available() -> bool:
    """True when the poppler `pdftotext` binary is on PATH."""
    return shutil.which("pdftotext") is not None


def _pdf_page_count(pdf_path: Path) -> int | None:
    """Return the number of PDF pages, or None when no reader can tell."""
    if _fitz is None:
        return None
    try:
        with _fitz.open(str(pdf_path)) as doc:
            return doc.page_count
    except Exception:
        return None


@dataclass
class PdfPageWindow:
    """One page window read from an item's PDF attachment."""

    item_key: str
    pdf_path: str
    total_pages: int | None
    start_page: int  # 1-based, inclusive
    end_page: int  # 1-based, inclusive
    pages: list[dict[str, Any]]
    extractor: str
    truncated: bool = False
    next_page: int | None = None
    char_offset: int = 0  # offset into start_page where this window began
    next_char_offset: int | None = None  # offset into next_page for the next window

    def readable_range(self) -> str:
        """Human-readable description of what this window actually read."""
        span = f"pages {self.start_page}-{self.end_page}"
        if self.char_offset:
            span += f" (page {self.start_page} from character {self.char_offset})"
        if self.total_pages is None:
            return f"{span} (total page count unavailable from {self.extractor} fallback)"
        return f"{span} of {self.total_pages}"

    def continuation(self) -> dict[str, Any] | None:
        """Arguments for the next window, or None at the end of the document."""
        if self.next_page is None:
            return None
        return {
            "start_page": self.next_page,
            "char_offset": self.next_char_offset or 0,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_key": self.item_key,
            "pdf_path": self.pdf_path,
            "total_pages": self.total_pages,
            "start_page": self.start_page,
            "end_page": self.end_page,
            "pages": self.pages,
            "extractor": self.extractor,
            "truncated": self.truncated,
            "next_page": self.next_page,
            "char_offset": self.char_offset,
            "next_char_offset": self.next_char_offset,
            "continuation": self.continuation(),
            "readable_range": self.readable_range(),
        }


@dataclass
class FulltextResult:
    """Full-text content plus the page range and extractor that produced it."""

    text: str
    extractor: str
    pages_read: int | None = None
    total_pages: int | None = None
    truncated: bool = False


def _window_from_page_texts(
    page_texts: list[tuple[int, str]],
    *,
    item_key: str,
    pdf_path: Path,
    total_pages: int | None,
    end_known: bool,
    start_page: int,
    max_pages: int,
    max_chars: int,
    char_offset: int,
    extractor: str,
) -> PdfPageWindow:
    """Apply the page/character budget to page texts and keep a continuation."""
    if not page_texts:
        raise ZoteroError(
            "read_failed",
            f"{extractor} returned no text for pages starting at {start_page} of {pdf_path}.",
        )
    if char_offset < 0:
        raise ZoteroError("invalid_input", f"char_offset must be >= 0 (got {char_offset}).")
    first_page, first_text = page_texts[0]
    if first_text and char_offset >= len(first_text):
        raise ZoteroError(
            "invalid_input",
            f"char_offset={char_offset} is at or beyond the end of page {first_page} "
            f"({len(first_text)} characters); continue with start_page={first_page + 1}.",
        )
    if not first_text and char_offset != 0:
        raise ZoteroError(
            "invalid_input",
            f"char_offset={char_offset} is beyond the end of empty page {first_page}.",
        )

    pages: list[dict[str, Any]] = []
    chars = 0
    idx = 0
    offset = char_offset
    while idx < len(page_texts):
        pnum, text = page_texts[idx]
        if offset > len(text):
            raise ZoteroError(
                "invalid_input",
                f"char_offset={offset} is beyond page {pnum} ({len(text)} characters).",
            )
        if offset == len(text) and offset > 0:
            idx += 1
            offset = 0
            continue
        if len(pages) >= max_pages:
            break
        budget = max_chars - chars
        if budget <= 0:
            break
        remaining = text[offset:]
        segment = remaining[:budget]
        complete = len(segment) == len(remaining)
        pages.append(
            {
                "page": pnum,
                "text": segment,
                "char_offset": offset,
                "page_complete": complete,
            }
        )
        chars += len(segment)
        if not complete:
            offset += len(segment)
            break
        idx += 1
        offset = 0
        if chars >= max_chars:
            break

    if not pages:
        raise ZoteroError(
            "read_failed",
            f"No text could be read from pages starting at {start_page} of {pdf_path}.",
        )

    if idx < len(page_texts):
        next_page = page_texts[idx][0]
        next_char_offset = offset
    elif not end_known:
        next_page = page_texts[-1][0] + 1
        next_char_offset = 0
    else:
        next_page = None
        next_char_offset = None

    return PdfPageWindow(
        item_key=item_key,
        pdf_path=str(pdf_path),
        total_pages=total_pages,
        start_page=start_page,
        end_page=pages[-1]["page"],
        pages=pages,
        extractor=extractor,
        truncated=next_page is not None,
        next_page=next_page,
        char_offset=char_offset,
        next_char_offset=next_char_offset,
    )


def _read_pdf_with_fitz(
    pdf_path: Path,
    *,
    item_key: str,
    start_page: int,
    max_pages: int,
    max_chars: int,
    char_offset: int = 0,
) -> PdfPageWindow:
    """Read a page window with PyMuPDF (exact page count available)."""
    assert _fitz is not None
    try:
        doc = _fitz.open(str(pdf_path))
    except Exception as exc:
        raise ZoteroError(
            classify_error(exc),
            f"Could not read PDF {pdf_path}: {exc}",
            hint="Check that the file is a valid PDF and is readable.",
        ) from exc

    try:
        total = doc.page_count
        if total <= 0:
            raise ZoteroError("read_failed", f"PDF has no pages: {pdf_path}")
        if start_page > total:
            raise ZoteroError(
                "invalid_input",
                f"start_page={start_page} is beyond the document ({total} pages).",
            )

        end = min(start_page + max_pages - 1, total)
        end_known = end >= total
        page_texts: list[tuple[int, str]] = []
        for pnum in range(start_page, end + 1):
            try:
                text = (doc[pnum - 1].get_text("text") or "").strip()
            except Exception as exc:
                raise ZoteroError(
                    classify_error(exc),
                    f"Could not extract text from PDF page {pnum}: {exc}",
                ) from exc
            page_texts.append((pnum, text))

        return _window_from_page_texts(
            page_texts,
            item_key=item_key,
            pdf_path=pdf_path,
            total_pages=total,
            end_known=end_known,
            start_page=start_page,
            max_pages=max_pages,
            max_chars=max_chars,
            char_offset=char_offset,
            extractor="pymupdf",
        )
    finally:
        doc.close()


def _read_pdf_with_pdftotext(
    pdf_path: Path,
    *,
    item_key: str,
    start_page: int,
    max_pages: int,
    max_chars: int,
    char_offset: int = 0,
) -> PdfPageWindow:
    """Read a page window with poppler pdftotext."""
    if not _pdftotext_available():
        raise ZoteroError(
            "dependency_missing",
            "pdftotext is not installed.",
            hint="Install poppler-utils (pdftotext) or PyMuPDF (pip install PyMuPDF).",
        )

    total = _pdf_page_count(pdf_path)
    if total is not None and start_page > total:
        raise ZoteroError(
            "invalid_input",
            f"start_page={start_page} is beyond the document ({total} pages).",
        )
    requested_end = start_page + max_pages - 1
    if total is not None:
        requested_end = min(requested_end, total)

    try:
        result = subprocess.run(
            ["pdftotext", "-f", str(start_page), "-l", str(requested_end), str(pdf_path), "-"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise ZoteroError("dependency_missing", "pdftotext is not installed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ZoteroError("read_failed", f"pdftotext timed out for {pdf_path}.") from exc

    if result.returncode != 0:
        raise ZoteroError(
            "read_failed",
            f"pdftotext failed for {pdf_path}: {result.stderr.strip()[:200]}",
        )

    segments = result.stdout.split("\f")
    if segments and segments[-1] == "":
        segments.pop()
    page_texts = [
        (start_page + i, segment.strip()) for i, segment in enumerate(segments) if start_page + i <= requested_end
    ]
    if not page_texts:
        raise ZoteroError(
            "read_failed",
            f"pdftotext returned no text for pages {start_page}-{requested_end} of {pdf_path}.",
        )
    last_page = page_texts[-1][0]
    end_known = total is not None and last_page >= total
    return _window_from_page_texts(
        page_texts,
        item_key=item_key,
        pdf_path=pdf_path,
        total_pages=total,
        end_known=end_known,
        start_page=start_page,
        max_pages=max_pages,
        max_chars=max_chars,
        char_offset=char_offset,
        extractor="pdftotext",
    )


def _extract_all_pages_for_search(pdf_path: Path) -> tuple[list[tuple[int, str]], int | None, str]:
    """Extract `(1-based page, text)` pairs for in-PDF search."""
    if _fitz is not None:
        try:
            with _fitz.open(str(pdf_path)) as doc:
                total = doc.page_count
                pages = [(i + 1, doc[i].get_text("text") or "") for i in range(total)]
                return pages, total, "pymupdf"
        except Exception as exc:
            if not _pdftotext_available():
                raise ZoteroError(
                    classify_error(exc),
                    f"Could not read PDF {pdf_path}: {exc}",
                ) from exc

    if _pdftotext_available():
        try:
            res = subprocess.run(
                ["pdftotext", str(pdf_path), "-"],
                capture_output=True,
                text=True,
                timeout=90,
            )
        except subprocess.TimeoutExpired as exc:
            raise ZoteroError("read_failed", f"pdftotext timed out for {pdf_path}.") from exc
        if res.returncode != 0:
            raise ZoteroError("read_failed", f"pdftotext failed for {pdf_path}: {res.stderr.strip()[:200]}")
        segments = res.stdout.split("\f")
        if segments and segments[-1] == "":
            segments.pop()
        pages = [(i + 1, seg) for i, seg in enumerate(segments)]
        return pages, len(pages), "pdftotext"

    raise ZoteroError(
        "dependency_missing",
        "No PDF text extractor is available (PyMuPDF or pdftotext).",
        hint="Install PyMuPDF (pip install 'zotero-live-mcp[pdf]') or poppler-utils (pdftotext).",
    )


# ── API client factory ────────────────────────────────────────────────────────


class ZoteroClient:
    """Multi-backend Zotero client with automatic fallback."""

    def __init__(self):
        self._pyzotero = None
        self._backend: str | None = None

    @property
    def backend(self) -> str:
        """Detect best available backend."""
        if self._backend:
            return self._backend
        if _local_api_reachable():
            self._backend = "local"
        elif _web_api_available():
            self._backend = "web"
        elif _sqlite_available():
            self._backend = "sqlite"
        else:
            raise ZoteroError(
                "backend_unavailable",
                "No Zotero backend available. "
                "Start Zotero Desktop with Local API enabled, configure ZOTERO_API_KEY, "
                "or point ZOTERO_STORAGE_DIR at the directory containing zotero.sqlite.",
                hint="Run `zotero-live-mcp doctor` to diagnose Zotero Local API and SQLite paths.",
            )
        return self._backend

    def _get_pyzotero(self):
        """Lazy-load pyzotero client."""
        if self._pyzotero is None:
            from pyzotero import zotero as zot

            backend = self.backend
            if backend == "local":
                # Local API is 127.0.0.1 loopback and must ignore proxy env vars;
                # malformed no_proxy entries (e.g. "[::1]") make httpx raise InvalidURL.
                import httpx

                self._pyzotero = zot.Zotero(
                    "0",
                    "user",
                    local=True,
                    client=httpx.Client(trust_env=False, timeout=30),
                )
            elif backend == "web":
                self._pyzotero = zot.Zotero(ZOTERO_LIBRARY_ID, ZOTERO_LIBRARY_TYPE, ZOTERO_API_KEY)
            else:
                return None
        return self._pyzotero

    # ── Search ──

    def search(
        self, query: str, qmode: str = "titleCreatorYear", tag: str | None = None, limit: int = 10
    ) -> list[ZoteroItem]:
        """Search top-level bibliographic items in the Zotero library."""
        backend = self.backend

        if backend == "sqlite":
            return _sqlite_search(query, qmode, tag, limit)

        zot = self._get_pyzotero()
        out: list[ZoteroItem] = []
        seen: set[str] = set()
        page_size = max(min(limit * 2, 50), 20)
        offset = 0
        max_scan = max(limit * 6, 200)

        while len(out) < limit and offset < max_scan:
            params: dict[str, Any] = {
                "q": query,
                "qmode": qmode,
                "limit": page_size,
                "start": offset,
            }
            if tag:
                params["tag"] = tag
            zot.add_parameters(**params)
            batch = zot.top()
            if not batch:
                break
            for r in batch:
                data = r.get("data", {})
                key = r["key"]
                if key not in seen and _is_top_level_paper(data):
                    seen.add(key)
                    out.append(
                        ZoteroItem(
                            key=key,
                            data=data,
                            meta=r.get("meta", {}),
                            library=r.get("library", {}),
                        )
                    )
                    if len(out) >= limit:
                        break
            if len(batch) < page_size:
                break
            offset += page_size

        return out[:limit]

    # ── Single item ──

    def get_item(self, key: str) -> ZoteroItem | None:
        """Get item metadata by key."""
        backend = self.backend

        if backend == "sqlite":
            return _sqlite_get_item(key)

        zot = self._get_pyzotero()
        try:
            item = zot.item(key)
            if not item:
                return None
            return ZoteroItem(
                key=item["key"], data=item.get("data", {}), meta=item.get("meta", {}), library=item.get("library", {})
            )
        except Exception:
            logger.debug("API failed for item %s, trying SQLite fallback", key, exc_info=True)
            if _sqlite_available():
                return _sqlite_get_item(key)
            raise

    # ── Citation-key lookup ──

    def get_item_by_citation_key(self, citekey: str) -> ZoteroItem | None:
        """Look up an item by its Better BibTeX citation key."""
        citekey = (citekey or "").strip()
        if not citekey:
            return None
        backend = self.backend

        if backend == "sqlite":
            key = _sqlite_key_for_citation_key(citekey)
            return _sqlite_get_item(key) if key else None

        zot = self._get_pyzotero()
        try:
            results = zot.top(q=citekey, qmode="everything", limit=10)
        except Exception as exc:
            raise ZoteroError(
                classify_error(exc),
                f"Citation-key lookup failed: {exc}",
            ) from exc
        for result in results:
            data = result.get("data", {})
            if (data.get("citationKey") or "").lower() == citekey.lower():
                return ZoteroItem(
                    key=result["key"], data=data, meta=result.get("meta", {}), library=result.get("library", {})
                )
        return None

    def resolve_item(self, ref: str) -> tuple[ZoteroItem | None, str]:
        """Resolve an item key or citation key to an item."""
        ref = (ref or "").strip()
        guessed = classify_ref(ref)
        if not ref:
            return None, "unknown"
        order = ("citation_key", "item_key") if guessed == "citation_key" else ("item_key", "citation_key")
        for kind in order:
            item = self.get_item(ref) if kind == "item_key" else self.get_item_by_citation_key(ref)
            if item is not None:
                return item, kind
        return None, guessed

    # ── Collections & recent items & notes ──

    def get_collections(self) -> list[dict[str, Any]]:
        """List all collections."""
        backend = self.backend

        if backend == "sqlite":
            return _sqlite_get_collections()

        zot = self._get_pyzotero()
        try:
            collections = zot.collections()
            return [
                {"name": c["data"]["name"], "key": c["key"], "count": c["meta"].get("numItems", 0)}
                for c in collections
            ]
        except Exception:
            if _sqlite_available():
                return _sqlite_get_collections()
            raise

    def get_collection_items(
        self, collection_ref: str, *, limit: int = 25
    ) -> tuple[dict[str, Any] | None, list[ZoteroItem]]:
        """List top-level items inside a collection (by collection key or name)."""
        collection_ref = (collection_ref or "").strip()
        if not collection_ref:
            raise ZoteroError("invalid_input", "collection_ref must be a non-empty collection key or name.")

        backend = self.backend
        if backend == "sqlite":
            return _sqlite_get_collection_items(collection_ref, limit=limit)

        collections = self.get_collections()
        matched_col = None
        for col in collections:
            if col["key"] == collection_ref or col["name"].lower() == collection_ref.lower():
                matched_col = col
                break
        if matched_col is None:
            return None, []

        zot = self._get_pyzotero()
        try:
            out: list[ZoteroItem] = []
            seen: set[str] = set()
            page_size = min(max(limit, 25), 100)
            offset = 0
            while len(out) < limit and offset < max(limit * 4, 200):
                zot.add_parameters(limit=page_size, start=offset)
                batch = zot.collection_items_top(matched_col["key"])
                if not batch:
                    break
                for r in batch:
                    data = r.get("data", {})
                    key = r["key"]
                    if key not in seen and _is_top_level_paper(data):
                        seen.add(key)
                        out.append(
                            ZoteroItem(
                                key=key,
                                data=data,
                                meta=r.get("meta", {}),
                                library=r.get("library", {}),
                            )
                        )
                        if len(out) >= limit:
                            break
                if len(batch) < page_size:
                    break
                offset += page_size
            return matched_col, out[:limit]
        except Exception:
            if _sqlite_available():
                return _sqlite_get_collection_items(collection_ref, limit=limit)
            raise

    def get_recent_items(self, *, since: str | None = None, limit: int = 20) -> list[ZoteroItem]:
        """List recently added top-level bibliographic items."""
        if limit < 1:
            raise ZoteroError("invalid_input", f"limit must be >= 1 (got {limit}).")
        if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since.strip()):
            raise ZoteroError("invalid_input", f"since must be YYYY-MM-DD (got '{since}').")

        backend = self.backend
        if backend == "sqlite":
            return _sqlite_get_recent_items(since=since, limit=limit)

        zot = self._get_pyzotero()
        out: list[ZoteroItem] = []
        offset, page = 0, 50
        while len(out) < limit and offset < 500:
            zot.add_parameters(sort="dateAdded", direction="desc", limit=page, start=offset)
            batch = zot.top()
            if not batch:
                break
            stop = False
            for r in batch:
                data = r.get("data", {})
                if not _is_top_level_paper(data):
                    continue
                if since and (data.get("dateAdded") or "")[:10] < since:
                    stop = True
                    break
                out.append(
                    ZoteroItem(
                        key=r["key"],
                        data=data,
                        meta=r.get("meta", {}),
                        library=r.get("library", {}),
                    )
                )
                if len(out) >= limit:
                    break
            if stop or len(batch) < page:
                break
            offset += page
        return out[:limit]

    def get_item_notes(self, key: str) -> dict[str, list[dict[str, Any]]]:
        """Read child notes and PDF annotations/highlights for an item."""
        backend = self.backend
        if backend == "sqlite":
            return _sqlite_get_item_notes(key)

        zot = self._get_pyzotero()
        try:
            children = zot.children(key)
            notes: list[dict[str, Any]] = []
            annotations: list[dict[str, Any]] = []
            pdf_keys: list[str] = []

            for child in children:
                cdata = child.get("data", {})
                ctype = cdata.get("itemType")
                if ctype == "note":
                    notes.append(
                        {
                            "key": child["key"],
                            "title": cdata.get("title") or "",
                            "text": _html_to_text(cdata.get("note")),
                        }
                    )
                elif ctype == "attachment" and cdata.get("contentType") == "application/pdf":
                    pdf_keys.append(child["key"])

            for att_key in pdf_keys:
                try:
                    att_children = zot.children(att_key)
                except Exception:
                    continue
                for ac in att_children:
                    adata = ac.get("data", {})
                    if adata.get("itemType") != "annotation":
                        continue
                    page_label = str(adata.get("annotationPageLabel") or "")
                    page_int = int(page_label) if page_label.isdigit() else None
                    annotations.append(
                        {
                            "key": ac["key"],
                            "attachment_key": att_key,
                            "type": adata.get("annotationType") or "highlight",
                            "color": adata.get("annotationColor") or "",
                            "page_label": page_label,
                            "text": (adata.get("annotationText") or "").strip(),
                            "comment": (adata.get("annotationComment") or "").strip(),
                            "zotero_uri": zotero_open_pdf_uri(att_key, page=page_int),
                        }
                    )
            return {"notes": notes, "annotations": annotations}
        except Exception:
            if _sqlite_available():
                return _sqlite_get_item_notes(key)
            raise

    # ── Attachments & PDF path resolution ──

    def get_attachments(self, key: str, *, content_type: str | None = "application/pdf") -> list[AttachmentInfo]:
        """Return resolved/unresolved attachments for an item."""
        if _sqlite_available():
            atts = _sqlite_get_attachments(key, content_type=content_type)
            if atts:
                return atts

        if self.backend in ("local", "web"):
            zot = self._get_pyzotero()
            out: list[AttachmentInfo] = []
            try:
                children = zot.children(key)
            except Exception:
                return []
            for child in children:
                cdata = child.get("data", {})
                if cdata.get("itemType") != "attachment":
                    continue
                ct = cdata.get("contentType") or ""
                if content_type and ct != content_type:
                    continue
                att_key = child["key"]
                raw_path = cdata.get("path") or ""
                if not raw_path and cdata.get("filename"):
                    raw_path = f"storage:{cdata['filename']}"
                resolved, reason = resolve_attachment_path(
                    raw_path,
                    attachment_key=att_key,
                    storage_dir=PDF_STORAGE_BASE,
                    base_attachment_dir=ATTACHMENT_BASE_DIR,
                )
                out.append(
                    AttachmentInfo(
                        key=att_key,
                        parent_key=key,
                        content_type=ct,
                        raw_path=raw_path,
                        resolved_path=resolved,
                        missing_reason=reason,
                        link_mode=cdata.get("linkMode"),
                    )
                )
            return out
        return []

    def get_primary_pdf_attachment(self, key: str) -> AttachmentInfo | None:
        """Return the best PDF attachment (preferring one with an existing local file)."""
        atts = self.get_attachments(key, content_type="application/pdf")
        for att in atts:
            if att.resolved_path is not None:
                return att
        return atts[0] if atts else None

    def get_pdf_path(self, key: str) -> Path | None:
        """Resolve the host-accessible PDF path for an item."""
        if self.backend == "sqlite":
            return _sqlite_get_pdf_path(key)

        if _sqlite_available():
            path = _sqlite_get_pdf_path(key)
            if path is not None:
                return path

        att = self.get_primary_pdf_attachment(key)
        return att.resolved_path if att is not None else None

    def _pdf_missing_hint(self, key: str) -> str:
        """Generate a specific hint when an item's PDF path could not be resolved."""
        try:
            att = self.get_primary_pdf_attachment(key)
        except Exception:
            att = None
        if att is not None and att.missing_reason:
            return att.missing_reason
        return "Check item metadata first; the PDF may not be downloaded or ZOTERO_STORAGE_DIR may need configuration."

    # ── PDF page windows & in-PDF search ──

    def get_pdf_page_count(self, key: str) -> int | None:
        """Number of PDF pages for an item, or None when unknown."""
        pdf_path = self.get_pdf_path(key)
        if pdf_path is None:
            return None
        return _pdf_page_count(pdf_path)

    def read_pdf_pages(
        self,
        key: str,
        *,
        start_page: int = 1,
        max_pages: int = 3,
        max_chars: int = 6000,
        char_offset: int = 0,
    ) -> PdfPageWindow:
        """Read one page window of an item's PDF attachment (1-based pages)."""
        if start_page < 1:
            raise ZoteroError("invalid_input", f"start_page must be >= 1 (got {start_page}).")
        if max_pages < 1:
            raise ZoteroError("invalid_input", f"max_pages must be >= 1 (got {max_pages}).")
        if max_chars < 1:
            raise ZoteroError("invalid_input", f"max_chars must be >= 1 (got {max_chars}).")
        if char_offset < 0:
            raise ZoteroError("invalid_input", f"char_offset must be >= 0 (got {char_offset}).")

        pdf_path = self.get_pdf_path(key)
        if pdf_path is None:
            raise ZoteroError(
                "not_found",
                f"No PDF attachment found for item {key}.",
                hint=self._pdf_missing_hint(key),
            )

        if _fitz is not None:
            try:
                return _read_pdf_with_fitz(
                    pdf_path,
                    item_key=key,
                    start_page=start_page,
                    max_pages=max_pages,
                    max_chars=max_chars,
                    char_offset=char_offset,
                )
            except ZoteroError as exc:
                if exc.kind != "read_failed" or not _pdftotext_available():
                    raise
                logger.debug("PyMuPDF read failed for %s; trying pdftotext", key, exc_info=True)

        if _pdftotext_available():
            return _read_pdf_with_pdftotext(
                pdf_path,
                item_key=key,
                start_page=start_page,
                max_pages=max_pages,
                max_chars=max_chars,
                char_offset=char_offset,
            )

        raise ZoteroError(
            "dependency_missing",
            "No PDF text extractor is available (PyMuPDF or pdftotext).",
            hint="Install PyMuPDF (pip install 'zotero-live-mcp[pdf]') or poppler-utils (pdftotext).",
        )

    def search_in_pdf(
        self,
        key: str,
        query: str,
        *,
        regex: bool = False,
        max_matches: int = 20,
        context_chars: int = 160,
    ) -> PdfSearchResult:
        """Search inside a single item's PDF and return exact page numbers + snippets."""
        query = (query or "").strip()
        if not query:
            raise ZoteroError("invalid_input", "query must be a non-empty string.")
        if max_matches < 1:
            raise ZoteroError("invalid_input", f"max_matches must be >= 1 (got {max_matches}).")
        try:
            pattern = re.compile(query if regex else re.escape(query), re.IGNORECASE)
        except re.error as exc:
            raise ZoteroError("invalid_input", f"Invalid regex '{query}': {exc}") from exc

        pdf_path = self.get_pdf_path(key)
        if pdf_path is None:
            raise ZoteroError(
                "not_found",
                f"No PDF attachment found for item {key}.",
                hint=self._pdf_missing_hint(key),
            )
        att_key: str | None = None
        try:
            att = self.get_primary_pdf_attachment(key)
            if att is not None:
                att_key = att.key
        except Exception:
            att_key = None

        pages, total_pages, extractor = _extract_all_pages_for_search(pdf_path)
        hits: list[PdfSearchHit] = []
        total_matches = 0
        half = max(context_chars // 2, 20)

        for pnum, text in pages:
            for m in pattern.finditer(text):
                total_matches += 1
                if len(hits) < max_matches:
                    start = max(m.start() - half, 0)
                    end = min(m.end() + half, len(text))
                    snippet = re.sub(r"\s+", " ", text[start:end]).strip()
                    if start > 0:
                        snippet = "…" + snippet
                    if end < len(text):
                        snippet = snippet + "…"
                    hits.append(PdfSearchHit(page=pnum, snippet=snippet, match_text=m.group(0)))

        return PdfSearchResult(
            item_key=key,
            attachment_key=att_key,
            pdf_path=str(pdf_path),
            query=query,
            regex=regex,
            total_pages=total_pages,
            total_matches=total_matches,
            hits=hits,
            extractor=extractor,
            truncated=total_matches > len(hits),
        )

    # ── Full text ──

    def get_fulltext_with_provenance(self, key: str, max_chars: int = 30000) -> FulltextResult:
        """Full text plus the extractor and page range that produced it."""
        backend = self.backend

        if backend in ("local", "web"):
            zot = self._get_pyzotero()
            try:
                item = zot.item(key)
                if not item:
                    raise ZoteroError("not_found", f"No item found with key: {key}")

                data = item.get("data", {})
                attachment_key = None
                if data.get("itemType") == "attachment" and data.get("contentType") == "application/pdf":
                    attachment_key = key
                else:
                    children = zot.children(key)
                    for child in children:
                        cdata = child.get("data", {})
                        if cdata.get("contentType") == "application/pdf":
                            attachment_key = cdata["key"]
                            break
                if attachment_key:
                    ft = zot.fulltext_item(attachment_key)
                    if ft and "content" in ft:
                        text = ft["content"]
                        truncated = len(text) > max_chars
                        if truncated:
                            text = text[:max_chars]
                        return FulltextResult(
                            text=text,
                            extractor="zotero-fulltext-index",
                            pages_read=None,
                            total_pages=None,
                            truncated=truncated,
                        )
            except ZoteroError:
                raise
            except Exception:
                logger.debug("API fulltext failed for %s, using the PDF", key, exc_info=True)

        window = self.read_pdf_pages(
            key,
            start_page=1,
            max_pages=20,
            max_chars=max_chars,
        )
        text = "\n\n".join(f"[PDF page {page['page']}]\n{page['text']}" for page in window.pages)
        return FulltextResult(
            text=text,
            extractor=window.extractor,
            pages_read=len(window.pages),
            total_pages=window.total_pages,
            truncated=window.truncated or window.next_page is not None,
        )

    def get_fulltext(self, key: str) -> str | None:
        """Get full text content of an item's PDF attachment (legacy contract)."""
        try:
            return self.get_fulltext_with_provenance(key).text
        except ZoteroError:
            return None

    def _fulltext_via_pdftotext(self, key: str, max_chars: int = 30000) -> str | None:
        """Backward-compatible alias for the PDF text fallback."""
        return self.get_fulltext(key)


# Singleton
_client: ZoteroClient | None = None
_client_lock = threading.Lock()


def get_client() -> ZoteroClient:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = ZoteroClient()
    return _client


__all__ = [
    "ATTACHMENT_BASE_DIR",
    "AttachmentInfo",
    "ERROR_KINDS",
    "FulltextResult",
    "LOCAL_API_BASE",
    "PDF_STORAGE_BASE",
    "PdfPageWindow",
    "PdfSearchHit",
    "PdfSearchResult",
    "SQLITE_PATH",
    "ZOTERO_STORAGE",
    "ZoteroClient",
    "ZoteroError",
    "ZoteroItem",
    "classify_error",
    "classify_ref",
    "get_client",
    "get_zotero_paths",
    "sha256_file",
    "zotero_open_pdf_uri",
    "zotero_select_uri",
]
