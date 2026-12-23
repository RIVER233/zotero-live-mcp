"""
MCP Server — read-only Zotero tools and formatting logic.

Adapted from kujenga/zotero-mcp (MIT License) with extensions:
- Multi-backend client (Local API -> Web API -> read-only SQLite)
- Cross-platform linked attachment resolution (storage:, attachments:, Windows/WSL/POSIX)
- Page-window PDF reading with in-page character offsets
- In-PDF keyword/regex search, collection browsing, recent items, and notes/annotations
- Stable SHA-256 and Zotero deep links for downstream verification (e.g. WarpBeam)
"""

from __future__ import annotations

import logging
import re
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from pydantic import Field

from .client import (
    ZoteroError,
    classify_error,
    get_client,
    sha256_file,
    zotero_open_pdf_uri,
    zotero_select_uri,
)

logger = logging.getLogger(__name__)

mcp = MCPServer("zotero-live-mcp")

# ── Field formatting (adapted from kujenga/zotero-mcp) ────────────────────────

SOURCE_FIELDS = (
    "publicationTitle",
    "bookTitle",
    "proceedingsTitle",
    "encyclopediaTitle",
    "dictionaryTitle",
    "websiteTitle",
    "blogTitle",
    "forumTitle",
    "programTitle",
    "conferenceName",
    "repository",
    "institution",
    "university",
    "publisher",
)

FIELD_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Publication",
        (
            "publicationTitle",
            "bookTitle",
            "proceedingsTitle",
            "conferenceName",
            "encyclopediaTitle",
            "dictionaryTitle",
            "websiteTitle",
            "websiteType",
            "blogTitle",
            "forumTitle",
            "postType",
            "programTitle",
            "network",
            "repository",
            "repositoryLocation",
            "institution",
            "university",
            "thesisType",
            "publisher",
            "place",
            "edition",
            "series",
            "seriesTitle",
            "seriesNumber",
            "seriesText",
            "volume",
            "numberOfVolumes",
            "issue",
            "section",
            "pages",
            "numPages",
            "journalAbbreviation",
            "reportNumber",
            "reportType",
            "medium",
            "runningTime",
        ),
    ),
    (
        "Identifiers",
        (
            "url",
            "DOI",
            "ISBN",
            "ISSN",
            "PMID",
            "PMCID",
            "archiveID",
            "callNumber",
        ),
    ),
    (
        "Timestamps",
        (
            "dateAdded",
            "dateModified",
            "accessDate",
            "lastRead",
            "filingDate",
            "priorityDate",
        ),
    ),
    (
        "Library",
        (
            "libraryCatalog",
            "archive",
            "archiveLocation",
            "rights",
            "language",
            "shortTitle",
        ),
    ),
    (
        "File",
        (
            "contentType",
            "filename",
            "linkMode",
            "charset",
            "md5",
            "mtime",
            "path",
        ),
    ),
)

FIELD_LABELS = {
    "url": "URL",
    "publicationTitle": "Publication",
    "numPages": "Number of Pages",
    "numberOfVolumes": "Number of Volumes",
    "accessDate": "Accessed",
    "archiveID": "Archive ID",
    "md5": "MD5",
    "mtime": "File Modified",
}

SECTIONED_FIELDS = frozenset(f for _, fields in FIELD_SECTIONS for f in fields)

SPECIAL_FIELDS = frozenset(
    {
        "key",
        "version",
        "itemType",
        "title",
        "date",
        "citationKey",
        "creators",
        "abstractNote",
        "tags",
        "extra",
        "note",
        "parentItem",
        "relations",
        "collections",
        "annotationType",
        "annotationText",
        "annotationComment",
        "annotationColor",
        "annotationPageLabel",
        "annotationAuthorName",
        "annotationSortIndex",
        "annotationPosition",
    }
)

HYPHENATED_TERM = re.compile(r"\w-\w")


def get_source(data: dict[str, Any]) -> str | None:
    for field in SOURCE_FIELDS:
        if value := data.get(field):
            return f"In: {value}" if field == "bookTitle" else value
    return None


def field_label(field: str) -> str:
    if label := FIELD_LABELS.get(field):
        return label
    if field.isupper():
        return field
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", field)
    return spaced[0].upper() + spaced[1:]


def format_fields(data: dict[str, Any], fields: Any) -> list[str]:
    return [f"{field_label(f)}: {data[f]}" for f in fields if data.get(f)]


def format_tags(data: dict[str, Any]) -> str | None:
    if not (tags := data.get("tags")):
        return None
    return "\n### Tags\n" + ", ".join(f"`{t['tag']}`" for t in tags)


def _format_creators_short(creators: list[dict[str, Any]]) -> str:
    out = []
    for c in creators[:3]:
        if "firstName" in c and "lastName" in c:
            out.append(f"{c['lastName']}, {c['firstName']}")
        elif "name" in c:
            out.append(c["name"])
        elif "lastName" in c:
            out.append(c["lastName"])
    if len(creators) > 3:
        out.append("et al.")
    return "; ".join(out) if out else "No authors"


def _format_item_summary(index: int, item: Any, *, show_added: bool = False) -> str:
    data = item.data
    key = item.key
    item_type = data.get("itemType", "unknown")
    title = data.get("title", "Untitled")
    date = data.get("date", "")
    citation_key = data.get("citationKey", "")
    creator_str = _format_creators_short(data.get("creators", []))

    abstract = data.get("abstractNote", "")
    if len(abstract) > 150:
        abstract = abstract[:147] + "..."

    key_line = f"**Type**: {item_type} | **Date**: {date} | **Key**: `{key}`"
    if citation_key:
        key_line += f" | **Citation Key**: `{citation_key}`"
    if show_added and (added := (data.get("dateAdded") or "")[:10]):
        key_line += f" | **Added**: {added}"

    entry = [f"## {index}. {title}", key_line, f"**Authors**: {creator_str}"]

    if source := get_source(data):
        entry.append(f"**Source**: {source}")

    if item.meta.get("matchedViaFulltext"):
        entry.append("Matched via full-text index")

    if abstract:
        entry.append(f"\n{abstract}")

    if tags := data.get("tags"):
        tag_list = [f"`{t['tag']}`" for t in tags[:5]]
        if len(tags) > 5:
            tag_list.append("...")
        entry.append(f"\n**Tags**: {' '.join(tag_list)}")

    return "\n".join(entry)


def format_item(item: Any) -> str:
    """Format a Zotero item as markdown for LLM consumption."""
    if hasattr(item, "data"):
        data = item.data
        key = item.key
        meta = getattr(item, "meta", {})
    else:
        data = item.get("data", item)
        key = item.get("key", "")
        meta = item.get("meta", {})

    item_type = data.get("itemType", "unknown")
    title = data.get("title", "Untitled")

    lines = [f"## {title}", f"Item Key: `{key}`"]
    if citation_key := data.get("citationKey"):
        lines.append(f"Citation Key: `{citation_key}`")
    else:
        lines.append("Citation Key: not set (the item key is the stable handle)")
    lines += [
        f"Zotero URI: `{zotero_select_uri(key)}`",
        f"Type: {item_type}",
        f"Date: {data.get('date', 'No date')}",
    ]

    creators_by_role: dict[str, list[str]] = {}
    for creator in data.get("creators", []):
        role = creator.get("creatorType", "contributor")
        name = ""
        if "firstName" in creator and "lastName" in creator:
            name = f"{creator['lastName']}, {creator['firstName']}"
        elif "name" in creator:
            name = creator["name"]
        elif "lastName" in creator:
            name = creator["lastName"]
        if name:
            creators_by_role.setdefault(role, []).append(name)

    for role, names in creators_by_role.items():
        role_display = role.capitalize() + ("s" if len(names) > 1 else "")
        lines.append(f"{role_display}: {'; '.join(names)}")

    if abstract := data.get("abstractNote"):
        lines.append(f"\n### Abstract\n{abstract}")

    if tags := format_tags(data):
        lines.append(tags)

    for heading, fields in FIELD_SECTIONS:
        if fl := format_fields(data, fields):
            lines.append(f"\n### {heading}\n" + "\n".join(fl))

    if extra := data.get("extra"):
        lines.append(f"\n### Extra\n{extra}")

    unrendered = sorted(set(data) - SECTIONED_FIELDS - SPECIAL_FIELDS)
    if fl := format_fields(data, unrendered):
        lines.append("\n### Other Fields\n" + "\n".join(fl))

    additional = []
    if num_children := meta.get("numChildren"):
        additional.append(f"Number of notes/attachments: {num_children}")
    if parsed_date := meta.get("parsedDate"):
        additional.append(f"Parsed Date: {parsed_date}")
    if parent_item := data.get("parentItem"):
        additional.append(f"Parent Item: `{parent_item}`")
    if collections := data.get("collections"):
        additional.append("Collections: " + ", ".join(f"`{k}`" for k in collections))
    if library_name := item.library.get("name") if hasattr(item, "library") else None:
        additional.append(f"Library: {library_name}")
    if version := data.get("version"):
        additional.append(f"Version: {version}")
    if additional:
        lines.append("\n### Additional Information\n" + "\n".join(additional))

    if meta.get("matchedViaFulltext"):
        lines.append(
            "\n> This item matched via full-text index. "
            "Use `zotero_search_in_pdf` to locate matching pages or `zotero_item_pages` to read page windows."
        )

    return "\n".join(lines)


def format_error(kind: str, message: str, *, hint: str | None = None) -> str:
    """Format a classified failure so it is never mistaken for an empty result."""
    lines = [f"**Error [kind: {kind}]**: {message}"]
    if hint:
        lines.append(f"Hint: {hint}")
    return "\n".join(lines)


def format_page_window(item: Any, window: Any) -> str:
    """Format one PDF page window, including the range actually read."""
    if hasattr(item, "data"):
        data, key = item.data, item.key
    else:
        data, key = item.get("data", item), item.get("key", "")
    title = data.get("title", "Untitled")
    citekey = data.get("citationKey")

    lines = [f"# Pages for: {title}", f"Item Key: `{key}`"]
    lines.append(f"Citation Key: `{citekey}`" if citekey else "Citation Key: not set")
    lines.append(f"PDF: `{window.pdf_path}`")
    lines.append(f"Range read: {window.readable_range()} (extractor: {window.extractor})")
    chars = sum(len(page["text"]) for page in window.pages)
    lines.append(f"Pages returned: {len(window.pages)}, characters: {chars}")

    for page in window.pages:
        offset = page.get("char_offset", 0)
        complete = page.get("page_complete", True)
        if offset or not complete:
            end = offset + len(page["text"])
            note = f"characters {offset}-{end}"
            if not complete:
                note += ", page not finished"
            lines.append(f"\n## PDF page {page['page']} ({note})\n{page['text']}")
        else:
            lines.append(f"\n## PDF page {page['page']}\n{page['text']}")

    if window.next_page is not None:
        window_size = max(window.end_page - window.start_page + 1, 1)
        args = f'item_key="{key}", start_page={window.next_page}, max_pages={window_size}'
        next_offset = getattr(window, "next_char_offset", None)
        if next_offset:
            args += f", char_offset={next_offset}"
        continuation = f"zotero_item_pages({args})"
        if next_offset:
            lines.append(
                f"\nThe current page was only partly read. Continue with "
                f"`{continuation}` to read the rest of page {window.next_page}."
            )
        elif window.total_pages is None:
            lines.append(
                f"\nContinue with `{continuation}`. The document end is "
                f"unknown in `{window.extractor}` fallback mode; stop when a "
                f"window returns no text."
            )
        else:
            lines.append(f"\nContinue with `{continuation}` to read the next pages.")
    else:
        lines.append("\nEnd of document.")
    return "\n".join(lines)


# ── MCP Tools ─────────────────────────────────────────────────────────────────


@mcp.tool(
    name="zotero_search_items",
    description=(
        "Search top-level bibliographic items in your Zotero library (even when the library or linked PDFs live "
        "outside the current workspace). Returns a summary of each match; inspect details with zotero_item_metadata, "
        "locate pages with zotero_search_in_pdf, or read pages with zotero_item_pages."
        "\n\n"
        "Choosing a query mode:\n"
        "- 'titleCreatorYear' (the default) searches titles, creator names, and years.\n"
        "- 'everything' additionally searches abstracts, tags, notes, and PDF full-text indexes.\n\n"
        "Words match by prefix. A hyphen separates words and switches to OR in Zotero's API; "
        "write hyphenated terms with a space to require both."
    ),
)
def search_items(
    query: Annotated[str, Field(description="Text to match. Space-separated words must all be present.")],
    qmode: Annotated[
        Literal["titleCreatorYear", "everything"] | None,
        Field(description="'titleCreatorYear' for metadata search, 'everything' to also search notes and full text."),
    ] = "titleCreatorYear",
    tag: Annotated[
        str | None, Field(description="Filter by tag. Use 'foo || bar' for either, '-foo' to exclude.")
    ] = None,
    limit: Annotated[int | None, Field(description="Maximum number of matches (default 10).")] = 10,
) -> str:
    client = get_client()
    try:
        results = client.search(query, qmode=qmode or "titleCreatorYear", tag=tag, limit=limit or 10)
    except Exception as e:
        return format_error(
            classify_error(e),
            f"Search failed: {e!s}",
            hint="This is a backend failure, not an empty result set.",
        )

    if not results:
        hint = ""
        if qmode != "everything":
            hint = " Retry with qmode='everything' to also search abstracts, notes, and PDF full text."
        return (
            f"No items found matching '{query}'. "
            f"This is a successful search with zero matches, not a backend error.{hint}"
        )

    backend = client.backend
    backend_label = {"local": "local API", "web": "web API", "sqlite": "offline SQLite"}.get(backend, backend)
    header = [
        f"# Search Results for: '{query}'",
        f"Found {len(results)} items via {backend_label}.",
        "Use item keys with `zotero_item_metadata`, `zotero_search_in_pdf`, or `zotero_item_pages`.\n",
    ]

    if HYPHENATED_TERM.search(query):
        header.append("Note: hyphen in query may be treated as OR. Replace with space to require both halves.\n")

    formatted = [_format_item_summary(i + 1, item) for i, item in enumerate(results)]
    return "\n\n".join(header + formatted)


@mcp.tool(
    name="zotero_item_metadata",
    description="Get the complete metadata for a specific Zotero item. "
    "Accepts an item key (8 characters, e.g. 'ABCD1234') or a Better "
    "BibTeX citation key (e.g. 'smith_random_2008'); the reply tells "
    "which identifier matched, PDF page count, and Zotero deep links. "
    "Start here, then use zotero_search_in_pdf or zotero_item_pages.",
)
def get_item_metadata(
    item_key: Annotated[
        str,
        Field(description="Zotero item key (8 characters) or Better BibTeX citation key."),
    ],
) -> str:
    client = get_client()
    try:
        item, matched = client.resolve_item(item_key)
        if item is None:
            return format_error(
                "not_found",
                f"No item found for '{item_key}'.",
                hint="Search with zotero_search_items first. Item keys are 8 characters; "
                "citation keys look like 'author_title_year'.",
            )
        text = format_item(item)
        page_count = client.get_pdf_page_count(item.key)
        att = client.get_primary_pdf_attachment(item.key) if hasattr(client, "get_primary_pdf_attachment") else None
        if page_count:
            pdf_lines = [f"PDF: {page_count} pages"]
            if att is not None:
                pdf_lines.append(f"Attachment Key: `{att.key}`")
                pdf_lines.append(f"Open PDF URI: `{att.zotero_uri}`")
            pdf_lines.append(
                f"Search inside PDF with `zotero_search_in_pdf(item_key=\"{item.key}\", query=\"...\")` "
                f"or read page windows with `zotero_item_pages(item_key=\"{item.key}\", start_page=1, max_pages=3)`."
            )
            text += "\n\n### PDF\n" + "\n".join(pdf_lines)
        else:
            pdf_lines = ["No readable PDF attachment was found for this item."]
            if att is not None and att.missing_reason:
                pdf_lines.append(f"Attachment diagnostic: {att.missing_reason}")
            text += "\n\n### PDF\n" + "\n".join(pdf_lines)
        if matched == "citation_key":
            text += f"\n\nResolved from citation key `{item_key}`."
        return text
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error retrieving item metadata: {e!s}")


@mcp.tool(
    name="zotero_item_pages",
    description="Read one page window of a Zotero item's PDF attachment, by PDF page "
    "number (1-based). Works for both Zotero-stored PDFs and linked attachments "
    "(including ZotFile/ZotMoov relative `attachments:` paths). The reply states "
    "the exact page and character range read, plus the start_page/char_offset for the next window.",
)
def get_item_pages(
    item_key: Annotated[
        str,
        Field(description="Zotero item key or Better BibTeX citation key."),
    ],
    start_page: Annotated[int, Field(description="First PDF page to read (1-based).")] = 1,
    max_pages: Annotated[int, Field(description="Maximum pages in this window (default 3).")] = 3,
    max_chars: Annotated[int, Field(description="Character budget for this window (default 6000).")] = 6000,
    char_offset: Annotated[
        int,
        Field(description="Character offset into start_page; use the previous window's next_char_offset."),
    ] = 0,
) -> str:
    client = get_client()
    try:
        item, _matched = client.resolve_item(item_key)
        if item is None:
            return format_error(
                "not_found",
                f"No item found for '{item_key}'.",
                hint="Search with zotero_search_items first, then retry with the item key.",
            )
        window = client.read_pdf_pages(
            item.key,
            start_page=start_page,
            max_pages=max_pages,
            max_chars=max_chars,
            char_offset=char_offset,
        )
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error reading PDF pages: {e!s}")
    return format_page_window(item, window)


@mcp.tool(
    name="zotero_search_in_pdf",
    description="Search inside a single Zotero item's PDF for a keyword or regular expression, "
    "returning exact 1-based page numbers, context snippets, Zotero open-PDF links, and "
    "`zotero_item_pages` jump calls. Prefer this before paging through long papers.",
)
def search_in_pdf(
    item_key: Annotated[
        str,
        Field(description="Zotero item key or Better BibTeX citation key."),
    ],
    query: Annotated[str, Field(description="Case-insensitive substring or regex pattern to locate in the PDF.")],
    regex: Annotated[bool, Field(description="Treat query as a regular expression (default False).")] = False,
    max_matches: Annotated[int, Field(description="Maximum match snippets to return (default 20).")] = 20,
) -> str:
    client = get_client()
    try:
        item, _matched = client.resolve_item(item_key)
        if item is None:
            return format_error(
                "not_found",
                f"No item found for '{item_key}'.",
                hint="Search with zotero_search_items first.",
            )
        res = client.search_in_pdf(item.key, query, regex=regex, max_matches=max_matches)
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error searching PDF: {e!s}")

    title = item.data.get("title", "Untitled")
    lines = [
        f"# In-PDF Search for: {title}",
        f"Item Key: `{item.key}` | Query: `{res.query}` (regex={res.regex})",
        f"PDF: `{res.pdf_path}` (extractor: {res.extractor}, pages: {res.total_pages or 'unknown'})",
    ]
    if not res.hits:
        lines.append(
            "\nNo matches found in this PDF. "
            "This is a successful search with zero matches, not a backend error."
        )
        return "\n".join(lines)

    pages_hit = sorted({h.page for h in res.hits})
    lines.append(
        f"Matches: {res.total_matches} total across pages {', '.join(str(p) for p in pages_hit)}"
        + (f" (showing first {len(res.hits)})" if res.truncated else "")
        + "\n"
    )
    for i, hit in enumerate(res.hits, 1):
        link = f" · `{zotero_open_pdf_uri(res.attachment_key, page=hit.page)}`" if res.attachment_key else ""
        lines.append(f"{i}. **Page {hit.page}**{link}: {hit.snippet}")

    first_page = pages_hit[0]
    lines.append(
        f'\nRead surrounding text with `zotero_item_pages(item_key="{item.key}", start_page={first_page}, max_pages=2)`.'
    )
    return "\n".join(lines)


@mcp.tool(
    name="zotero_item_fulltext",
    description="Get the full text content of a Zotero item's PDF attachment. "
    "Uses Zotero's built-in index when available and otherwise reads up "
    "to the first 20 PDF pages with PyMuPDF or pdftotext. For long "
    "documents prefer zotero_search_in_pdf and zotero_item_pages.",
)
def get_item_fulltext(
    item_key: Annotated[
        str,
        Field(description="Zotero item key or Better BibTeX citation key."),
    ],
) -> str:
    client = get_client()
    try:
        item, _matched = client.resolve_item(item_key)
        if item is None:
            return format_error(
                "not_found",
                f"No item found for '{item_key}'.",
                hint="Search with zotero_search_items first.",
            )

        header = format_item(item)
        try:
            full = client.get_fulltext_with_provenance(item.key)
        except ZoteroError as e:
            return f"{header}\n\n## Document Content\n\n" + format_error(e.kind, str(e), hint=e.hint)

        if not full.text:
            return f"{header}\n\n## Document Content\n\n" + format_error(
                "read_failed",
                "The PDF attachment produced no readable text.",
                hint="The PDF may be scanned images or DRM-protected; try OCR or WarpBeam structured parsing.",
            )

        word_count = len(full.text.split())
        provenance = [f"Extractor: {full.extractor}"]
        if full.pages_read is not None:
            if full.total_pages is not None:
                provenance.append(f"Range: pages 1-{full.pages_read} of {full.total_pages}")
            else:
                provenance.append(
                    f"Range: pages 1-{full.pages_read} (total page count unavailable from {full.extractor} fallback)"
                )
        if full.truncated:
            provenance.append(
                "The text was truncated to the range above; use zotero_item_pages for further page windows."
            )
        return f"{header}\n\n## Document Content ({word_count} words)\n\n" + "\n".join(provenance) + "\n\n" + full.text

    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error retrieving full text: {e!s}")


@mcp.tool(
    name="zotero_item_pdf_path",
    description="Get the local filesystem path, SHA-256 digest, attachment key, and Zotero deep link "
    "for an item's PDF attachment (supports both stored and linked attachments). "
    "Useful for downstream tools or WarpBeam source/1 ingestion.",
)
def get_item_pdf_path(
    item_key: Annotated[
        str,
        Field(description="Zotero item key or Better BibTeX citation key."),
    ],
) -> str:
    client = get_client()
    try:
        item, _matched = client.resolve_item(item_key)
        if item is None:
            return format_error(
                "not_found",
                f"No item found for '{item_key}'.",
                hint="Search with zotero_search_items first.",
            )

        att = client.get_primary_pdf_attachment(item.key) if hasattr(client, "get_primary_pdf_attachment") else None
        pdf_path = att.resolved_path if att is not None and att.resolved_path is not None else client.get_pdf_path(item.key)
        if pdf_path:
            title = item.data.get("title", "Untitled")
            size_kb = pdf_path.stat().st_size / 1024
            digest = sha256_file(pdf_path)
            lines = [
                f"# PDF for: {title}",
                f"**Path**: `{pdf_path}`",
                f"**Size**: {size_kb:.0f} KB",
                f"**SHA-256**: `{digest}`",
                f"**Item Key**: `{item.key}`",
                f"**Select URI**: `{zotero_select_uri(item.key)}`",
            ]
            if att is not None:
                lines.append(f"**Attachment Key**: `{att.key}`")
                lines.append(f"**Open PDF URI**: `{att.zotero_uri}`")
            return "\n".join(lines)

        hint = (
            att.missing_reason
            if att is not None and att.missing_reason
            else "The PDF may not be downloaded, or its linked attachment base directory may not be configured."
        )
        return format_error(
            "not_found",
            f"No PDF attachment found for item: {item.key}",
            hint=hint,
        )
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error resolving PDF path: {e!s}")


@mcp.tool(
    name="zotero_list_collections",
    description="List all collections in your Zotero library with their item counts. "
    "Use a collection key or name with zotero_collection_items to browse its papers.",
)
def list_collections() -> str:
    client = get_client()
    try:
        collections = client.get_collections()
        if not collections:
            return "No collections found."

        lines = ["# Zotero Collections", f"Total: {len(collections)} collections\n"]
        for c in collections:
            lines.append(f"- **{c['name']}** (`{c['key']}`) — {c.get('count', '?')} items")
        return "\n".join(lines)
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error listing collections: {e!s}")


@mcp.tool(
    name="zotero_collection_items",
    description="List top-level bibliographic items inside a Zotero collection. "
    "Accepts either a collection key (from zotero_list_collections) or a case-insensitive collection name.",
)
def get_collection_items(
    collection: Annotated[str, Field(description="Collection key (8 chars) or exact collection name.")],
    limit: Annotated[int | None, Field(description="Maximum items to return (default 25).")] = 25,
) -> str:
    client = get_client()
    try:
        col, items = client.get_collection_items(collection, limit=limit or 25)
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error listing collection items: {e!s}")

    if col is None:
        return format_error(
            "not_found",
            f"Collection '{collection}' not found.",
            hint="Call zotero_list_collections first to inspect available keys and names.",
        )
    if not items:
        return (
            f"# Collection: {col['name']} (`{col['key']}`)\n\n"
            "No top-level items found in this collection."
        )

    header = [
        f"# Collection: {col['name']} (`{col['key']}`)",
        f"Showing {len(items)} top-level items.\n",
    ]
    formatted = [_format_item_summary(i + 1, item, show_added=True) for i, item in enumerate(items)]
    return "\n\n".join(header + formatted)


@mcp.tool(
    name="zotero_recent_items",
    description="List recently added top-level items in your Zotero library, newest first. "
    "Optionally filter by dateAdded >= since (YYYY-MM-DD).",
)
def get_recent_items(
    since: Annotated[str | None, Field(description="Optional lower bound date (YYYY-MM-DD).")] = None,
    limit: Annotated[int | None, Field(description="Maximum items to return (default 20).")] = 20,
) -> str:
    client = get_client()
    try:
        items = client.get_recent_items(since=since, limit=limit or 20)
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error retrieving recent items: {e!s}")

    if not items:
        scope = f" since {since}" if since else ""
        return f"No recent items found{scope}. This is a successful query with zero matches."

    scope = f" (since {since})" if since else ""
    header = [
        f"# Recently Added Items{scope}",
        f"Showing {len(items)} newest top-level items.\n",
    ]
    formatted = [_format_item_summary(i + 1, item, show_added=True) for i, item in enumerate(items)]
    return "\n\n".join(header + formatted)


@mcp.tool(
    name="zotero_item_notes",
    description="Read child notes and PDF annotations/highlights attached to a Zotero item, "
    "including page labels, user comments, and `zotero://open-pdf/...` deep links.",
)
def get_item_notes(
    item_key: Annotated[
        str,
        Field(description="Zotero item key or Better BibTeX citation key."),
    ],
) -> str:
    client = get_client()
    try:
        item, _matched = client.resolve_item(item_key)
        if item is None:
            return format_error(
                "not_found",
                f"No item found for '{item_key}'.",
                hint="Search with zotero_search_items first.",
            )
        bundle = client.get_item_notes(item.key)
    except ZoteroError as e:
        return format_error(e.kind, str(e), hint=e.hint)
    except Exception as e:
        return format_error(classify_error(e), f"Error retrieving item notes: {e!s}")

    title = item.data.get("title", "Untitled")
    notes = bundle.get("notes") or []
    annotations = bundle.get("annotations") or []
    lines = [
        f"# Notes & Annotations for: {title}",
        f"Item Key: `{item.key}` | Notes: {len(notes)} | PDF Annotations: {len(annotations)}",
    ]

    if not notes and not annotations:
        lines.append("\nNo notes or PDF annotations found for this item.")
        return "\n".join(lines)

    if notes:
        lines.append("\n## Notes")
        for i, note in enumerate(notes, 1):
            heading = note.get("title") or f"Note {i}"
            lines.append(f"\n### {i}. {heading} (`{note['key']}`)\n{note.get('text') or '(empty)'}")

    if annotations:
        lines.append("\n## PDF Annotations & Highlights")
        for i, ann in enumerate(annotations, 1):
            page_part = f"p. {ann['page_label']}" if ann.get("page_label") else "page ?"
            type_part = ann.get("type") or "annotation"
            color_part = f" {ann['color']}" if ann.get("color") else ""
            lines.append(f"\n{i}. **[{type_part}{color_part}, {page_part}]** · `{ann['zotero_uri']}`")
            if ann.get("text"):
                lines.append(f"   > {ann['text']}")
            if ann.get("comment"):
                lines.append(f"   - Comment: {ann['comment']}")

    return "\n".join(lines)
