"""Offline tests for zotero_mcp — page windows, ref kinds, error classes.

PDFs are generated at test time with PyMuPDF (see `tests/_synthetic_docs.py`).
No PDF is committed because `*.pdf` is git-ignored, so the tests also run in a
clean worktree. No network, no Zotero library, no private papers.

Covered behaviour:
- the same item can be read page window by page window;
- an unfinished page continues at a character offset on the same page, and
  following the continuation hints reconstructs the full text byte for byte;
- item key, citation key, and PDF page numbers are labelled separately;
- failures carry a kind: not_found / read_failed / permission_denied /
  dependency_missing / invalid_input, and never look like an empty result.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from _synthetic_docs import write_synthetic_paper_pdf

from zotero_mcp import client as zclient
from zotero_mcp import server as zserver

# ── helpers ───────────────────────────────────────────────────────────────────


@pytest.fixture
def synthetic_pdf(tmp_path: Path) -> Path:
    return write_synthetic_paper_pdf(tmp_path / "synthetic_paper.pdf")


@pytest.fixture
def long_pdf(tmp_path: Path) -> Path:
    """Page 1 holds more than 6000 characters, so it spans several windows."""
    return write_synthetic_paper_pdf(tmp_path / "long_paper.pdf", long_first_page=True)


def _pdf_client(monkeypatch, pdf: Path | None) -> zclient.ZoteroClient:
    """A real client whose SQLite path resolution points at a test PDF."""
    client = zclient.ZoteroClient()
    client._backend = "sqlite"
    monkeypatch.setattr(zclient, "_sqlite_get_pdf_path", lambda key: pdf)
    return client


class _FakeItem:
    def __init__(self, key: str = "KEY00001", citation_key: str = "synthetic_paper_2026"):
        self.key = key
        self.meta: dict = {}
        self.library: dict = {}
        self.data = {
            "itemType": "journalArticle",
            "title": "Synthetic paper for offline tool tests",
            "date": "2026-12",
            "creators": [
                {"creatorType": "author", "lastName": "Fixture", "firstName": "A."},
            ],
        }
        if citation_key:
            self.data["citationKey"] = citation_key


class _FakeClient:
    """Small stand-in for ZoteroClient used by the MCP formatting tests."""

    backend = "sqlite"

    def __init__(
        self,
        *,
        item=None,
        window=None,
        error=None,
        results=None,
        fulltext=None,
        page_count=4,
        resolved_kind="citation_key",
    ):
        self.item = item
        self.window = window
        self.error = error
        self.results = results if results is not None else []
        self.fulltext = fulltext
        self.page_count = page_count
        self.resolved_kind = resolved_kind

    def _raise(self):
        if self.error is not None:
            raise self.error

    def search(self, query, qmode="titleCreatorYear", tag=None, limit=10):
        self._raise()
        return self.results

    def resolve_item(self, ref):
        self._raise()
        return self.item, self.resolved_kind

    def get_pdf_page_count(self, key):
        self._raise()
        return self.page_count

    def read_pdf_pages(self, key, **kwargs):
        self._raise()
        return self.window

    def get_fulltext_with_provenance(self, key, max_chars=30000):
        self._raise()
        return self.fulltext

    def get_pdf_path(self, key):
        self._raise()
        return None


def _patch_client(monkeypatch, client) -> _FakeClient:
    monkeypatch.setattr(zserver, "get_client", lambda: client)
    return client


def _window(
    *, total=4, start=1, page_numbers=(1, 2), extractor="pymupdf", truncated=False, pdf_path="synthetic_paper.pdf"
):
    pages = [{"page": n, "text": f"Page {n} of 4 synthetic text."} for n in page_numbers]
    end = page_numbers[-1]
    if total is None:
        next_page = end + 1
    else:
        next_page = end + 1 if end < total else None
    return zclient.PdfPageWindow(
        item_key="KEY00001",
        pdf_path=str(pdf_path),
        total_pages=total,
        start_page=start,
        end_page=end,
        pages=pages,
        extractor=extractor,
        truncated=truncated,
        next_page=next_page,
    )


# ── page windows on the synthetic PDF ────────────────────────────────────────


def test_same_item_continues_page_window_until_end(monkeypatch, synthetic_pdf) -> None:
    client = _pdf_client(monkeypatch, synthetic_pdf)

    first = client.read_pdf_pages("KEY00001", start_page=1, max_pages=3)
    assert first.total_pages == 4
    assert (first.start_page, first.end_page) == (1, 3)
    assert [p["page"] for p in first.pages] == [1, 2, 3]
    assert "Page 1 of 4" in first.pages[0]["text"]
    assert first.extractor == "pymupdf"
    assert first.next_page == 4
    assert first.readable_range() == "pages 1-3 of 4"

    second = client.read_pdf_pages("KEY00001", start_page=first.next_page, max_pages=3)
    assert [p["page"] for p in second.pages] == [4]
    assert "Page 4 of 4" in second.pages[0]["text"]
    assert second.next_page is None
    assert second.readable_range() == "pages 4-4 of 4"


def test_page_window_rejects_start_page_beyond_document(monkeypatch, synthetic_pdf) -> None:
    client = _pdf_client(monkeypatch, synthetic_pdf)
    with pytest.raises(zclient.ZoteroError) as exc:
        client.read_pdf_pages("KEY00001", start_page=9)
    assert exc.value.kind == "invalid_input"
    assert "4 pages" in str(exc.value)


def test_page_window_distinguishes_missing_pdf_from_unreadable_pdf(monkeypatch, synthetic_pdf) -> None:
    client = _pdf_client(monkeypatch, pdf=None)
    with pytest.raises(zclient.ZoteroError) as exc:
        client.read_pdf_pages("KEY00001")
    assert exc.value.kind == "not_found"

    broken = synthetic_pdf.parent / "broken.pdf"
    try:
        broken.write_bytes(b"not a pdf")
        client2 = _pdf_client(monkeypatch, pdf=broken)
        with pytest.raises(zclient.ZoteroError) as exc2:
            client2.read_pdf_pages("KEY00001")
        assert exc2.value.kind == "read_failed"
    finally:
        broken.unlink(missing_ok=True)


def test_page_window_reports_dependency_missing_without_extractors(monkeypatch, synthetic_pdf) -> None:
    client = _pdf_client(monkeypatch, synthetic_pdf)
    monkeypatch.setattr(zclient, "_fitz", None)
    monkeypatch.setattr(zclient, "_pdftotext_available", lambda: False)
    with pytest.raises(zclient.ZoteroError) as exc:
        client.read_pdf_pages("KEY00001")
    assert exc.value.kind == "dependency_missing"
    assert "PyMuPDF" in str(exc.value)


def test_pdftotext_fallback_states_the_readable_range(monkeypatch, synthetic_pdf) -> None:
    """Fallback cannot report a document length; the window must say so."""
    monkeypatch.setattr(zclient, "_pdf_page_count", lambda path: None)
    monkeypatch.setattr(zclient, "_pdftotext_available", lambda: True)

    class _Proc:
        returncode = 0
        stdout = "page one text\fpage two text\f"
        stderr = ""

    monkeypatch.setattr(zclient.subprocess, "run", lambda *a, **k: _Proc())
    window = zclient._read_pdf_with_pdftotext(
        synthetic_pdf,
        item_key="KEY00001",
        start_page=1,
        max_pages=2,
        max_chars=6000,
    )
    assert window.extractor == "pdftotext"
    assert window.total_pages is None
    assert (window.start_page, window.end_page) == (1, 2)
    assert window.next_page == 3
    assert "unavailable" in window.readable_range()

    out = zserver.format_page_window(_FakeItem(), window)
    assert "pages 1-2" in out
    assert "unavailable" in out
    assert "start_page=3" in out


def test_pdftotext_fallback_keeps_intra_page_offset(monkeypatch, synthetic_pdf) -> None:
    """The poppler fallback uses the same same-page continuation rule."""
    monkeypatch.setattr(zclient, "_pdf_page_count", lambda path: None)
    monkeypatch.setattr(zclient, "_pdftotext_available", lambda: True)

    class _Proc:
        returncode = 0
        stdout = "abcdefghijklmnopqrstuvwxyz\fpage two text\f"
        stderr = ""

    monkeypatch.setattr(zclient.subprocess, "run", lambda *a, **k: _Proc())

    first = zclient._read_pdf_with_pdftotext(
        synthetic_pdf,
        item_key="KEY00001",
        start_page=1,
        max_pages=1,
        max_chars=10,
    )
    assert first.pages[0]["text"] == "abcdefghij"
    assert first.end_page == 1
    assert first.next_page == 1
    assert first.next_char_offset == 10

    second = zclient._read_pdf_with_pdftotext(
        synthetic_pdf,
        item_key="KEY00001",
        start_page=1,
        max_pages=1,
        max_chars=10,
        char_offset=10,
    )
    assert second.pages[0]["text"] == "klmnopqrst"
    assert second.next_page == 1
    assert second.next_char_offset == 20


def test_page_window_respects_character_budget(monkeypatch, synthetic_pdf) -> None:
    """An unfinished page continues at char_offset on that same page.

    Replaces the previous assertion `next_page == end_page + 1`, which encoded
    the reviewer-reported bug: continuing there skipped the rest of the page.
    """
    client = _pdf_client(monkeypatch, synthetic_pdf)
    window = client.read_pdf_pages("KEY00001", start_page=1, max_pages=3, max_chars=120)
    assert window.truncated is True
    assert window.pages[0]["page_complete"] is False
    assert len(window.pages[0]["text"]) == 120
    assert window.end_page == 1
    assert window.next_page == 1  # same page, not page 2
    assert window.next_char_offset == 120
    assert window.char_offset == 0


def test_char_offset_beyond_page_is_invalid_input(monkeypatch, synthetic_pdf) -> None:
    client = _pdf_client(monkeypatch, synthetic_pdf)
    with pytest.raises(zclient.ZoteroError) as exc:
        client.read_pdf_pages("KEY00001", start_page=1, char_offset=100_000)
    assert exc.value.kind == "invalid_input"


def _read_all_windows(client, key: str, *, max_chars: int, max_pages: int = 1) -> dict[int, str]:
    """Follow the continuation hints until the document ends, joining per page."""
    chunks: dict[int, list[str]] = {}
    page, offset = 1, 0
    for _ in range(10_000):
        window = client.read_pdf_pages(
            key,
            start_page=page,
            max_pages=max_pages,
            max_chars=max_chars,
            char_offset=offset,
        )
        for entry in window.pages:
            chunks.setdefault(entry["page"], []).append(entry["text"])
        if window.next_page is None:
            return {p: "".join(parts) for p, parts in chunks.items()}
        page = window.next_page
        offset = window.next_char_offset or 0
    raise AssertionError("continuation did not terminate")


@pytest.mark.parametrize(("max_chars", "first_segment"), [(120, 120), (6000, 6000)])
def test_reviewed_window_split_reconstructs_full_text(monkeypatch, long_pdf, max_chars, first_segment) -> None:
    """Regression: in-page truncation must not skip the rest of that page.

    Reviewer's table: max_chars=120 returned 120 chars, truncated=true, and
    next_page=2, skipping 117 characters of page 1. The window now points at
    the same page's remaining offset, and joining every window reproduces the
    one-shot extraction exactly.
    """
    client = _pdf_client(monkeypatch, long_pdf)
    full = client.read_pdf_pages("KEY00001", start_page=1, max_pages=100, max_chars=10_000_000)
    one_shot = {page["page"]: page["text"] for page in full.pages}
    assert len(one_shot[1]) > 6000

    first = client.read_pdf_pages("KEY00001", start_page=1, max_pages=1, max_chars=max_chars)
    assert len(first.pages[0]["text"]) == first_segment
    assert first.truncated is True
    assert first.next_page == 1
    assert first.next_char_offset == first_segment

    chunked = _read_all_windows(client, "KEY00001", max_chars=max_chars, max_pages=1)
    assert chunked == one_shot


def test_pages_tool_continuation_hint_uses_char_offset(monkeypatch, long_pdf) -> None:
    client = _pdf_client(monkeypatch, long_pdf)
    monkeypatch.setattr(client, "resolve_item", lambda ref: (_FakeItem(), "item_key"))
    _patch_client(monkeypatch, client)

    out = zserver.get_item_pages("KEY00001", start_page=1, max_pages=1, max_chars=120)
    assert "char_offset=120" in out
    assert "partly read" in out


def test_fulltext_provenance_reads_fixture_pdf_pages(monkeypatch, synthetic_pdf) -> None:
    client = _pdf_client(monkeypatch, synthetic_pdf)
    result = client.get_fulltext_with_provenance("KEY00001")
    assert result.extractor == "pymupdf"
    assert result.pages_read == 4
    assert result.total_pages == 4
    assert result.truncated is False
    assert "[PDF page 1]" in result.text
    assert "Page 4 of 4" in result.text


# ── item key vs citation key vs page number ──────────────────────────────────


def test_classify_error_covers_zotero_failure_kinds() -> None:
    assert zclient.classify_error(FileNotFoundError("x")) == "not_found"
    assert zclient.classify_error(PermissionError("x")) == "permission_denied"
    assert zclient.classify_error(ImportError("x")) == "dependency_missing"
    assert zclient.classify_error(OSError("x")) == "read_failed"
    assert zclient.classify_error(zclient.ZoteroError("backend_unavailable", "x")) == "backend_unavailable"


def test_classify_ref_separates_item_key_citekey_and_page_number() -> None:
    assert zclient.classify_ref("KEY00001") == "item_key"
    assert zclient.classify_ref("synthetic_paper_2026") == "citation_key"
    assert zclient.classify_ref("smith2020") == "citation_key"
    assert zclient.classify_ref("3") == "unknown"
    assert zclient.classify_ref("0,3") == "unknown"
    assert zclient.classify_ref("") == "unknown"


def test_resolve_item_reports_which_identifier_matched(monkeypatch, synthetic_pdf) -> None:
    item = _FakeItem()
    client = _pdf_client(monkeypatch, synthetic_pdf)
    monkeypatch.setattr(client, "get_item", lambda ref: None)
    monkeypatch.setattr(client, "get_item_by_citation_key", lambda ref: item if ref == "synthetic_paper_2026" else None)

    resolved, kind = client.resolve_item("synthetic_paper_2026")
    assert resolved is item
    assert kind == "citation_key"

    resolved2, _ = client.resolve_item("KEY00001")
    assert resolved2 is None


def test_metadata_labels_item_key_citekey_and_pdf_pages(monkeypatch) -> None:
    _patch_client(monkeypatch, _FakeClient(item=_FakeItem()))
    out = zserver.get_item_metadata("synthetic_paper_2026")
    assert "Item Key: `KEY00001`" in out
    assert "Citation Key: `synthetic_paper_2026`" in out
    assert "PDF: 4 pages" in out
    assert "Resolved from citation key" in out
    assert "zotero_item_pages" in out


def test_metadata_marks_absent_citation_key_explicitly(monkeypatch) -> None:
    item = _FakeItem(citation_key="")
    _patch_client(monkeypatch, _FakeClient(item=item))
    out = zserver.get_item_metadata("KEY00001")
    assert "Citation Key: not set" in out


# ── MCP page tool output ─────────────────────────────────────────────────────


def test_pages_tool_reports_continuation(monkeypatch) -> None:
    _patch_client(monkeypatch, _FakeClient(item=_FakeItem(), window=_window()))
    out = zserver.get_item_pages("KEY00001", start_page=1, max_pages=2)
    assert "Range read: pages 1-2 of 4" in out
    assert "## PDF page 1" in out
    assert "start_page=3" in out


def test_pages_tool_reports_document_end(monkeypatch) -> None:
    _patch_client(monkeypatch, _FakeClient(item=_FakeItem(), window=_window(page_numbers=(4,))))
    out = zserver.get_item_pages("KEY00001", start_page=4, max_pages=2)
    assert "End of document" in out


# ── error classification (never an empty result) ─────────────────────────────


def test_search_failure_is_reported_as_failure_not_empty_result(monkeypatch) -> None:
    _patch_client(monkeypatch, _FakeClient(error=RuntimeError("zotero backend offline")))
    out = zserver.search_items("laguerre")
    assert "kind: read_failed" in out
    assert "No items found" not in out


def test_search_zero_matches_is_a_successful_empty_result(monkeypatch) -> None:
    _patch_client(monkeypatch, _FakeClient(results=[]))
    out = zserver.search_items("laguerre")
    assert "No items found" in out
    assert "kind:" not in out


def test_fulltext_classifies_no_pdf_read_failure_and_missing_dependency(monkeypatch) -> None:
    for kind in ("not_found", "read_failed", "dependency_missing"):
        fake = _FakeClient(item=_FakeItem(), error=zclient.ZoteroError(kind, f"boom {kind}"))
        _patch_client(monkeypatch, fake)
        out = zserver.get_item_fulltext("KEY00001")
        assert f"kind: {kind}" in out


def test_fulltext_reports_extractor_and_readable_range(monkeypatch) -> None:
    fulltext = zclient.FulltextResult(
        text="synthetic body text",
        extractor="pymupdf",
        pages_read=2,
        total_pages=4,
        truncated=False,
    )
    _patch_client(monkeypatch, _FakeClient(item=_FakeItem(), fulltext=fulltext))
    out = zserver.get_item_fulltext("KEY00001")
    assert "synthetic body text" in out
    assert "pymupdf" in out
    assert "pages 1-2 of 4" in out
