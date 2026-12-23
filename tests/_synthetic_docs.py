"""Synthetic documents generated at test runtime.

PDFs are git-ignored in most consuming repos, so they are generated at test
runtime with PyMuPDF into a temporary directory instead of being committed.
"""

from __future__ import annotations

from pathlib import Path

PAGE_COUNT = 4


def paper_pages(*, long_first_page: bool = False) -> list[str]:
    """Four pages with unique first lines; optionally pad page 1 past 6000 chars.

    The long page exists for the intra-page character-offset regression: a
    single window cannot return the whole page, and following the continuation
    hints must reconstruct it without gaps or duplicates.
    """
    pages = [
        "Synthetic document fixture for offline tool tests.\n"
        "Page 1 of 4\n"
        "Title: A synthetic paper for Zotero MCP page-window tests\n"
        "Abstract: This file is generated only for tests. It contains no private data.\n"
        "Do not upload it to external services.\n",
        "Page 2 of 4\nMethods\nThe fixture has four pages with unique first lines.\n"
        + "".join(f"Method row {i}: synthetic value {i * 2}.\n" for i in range(1, 6)),
        "Page 3 of 4\nResults\n" + "".join(f"Result row {i}: synthetic value {i * 3}.\n" for i in range(1, 6)),
        "Page 4 of 4\nDiscussion\nThis is the last page of the synthetic fixture.\n"
        "Citation key: synthetic_paper_2026\n"
        "DOI: 10.0000/synthetic.fixture\n",
    ]
    if long_first_page:
        rows = ["Page 1 of 4 - long synthetic page for character-window tests."]
        rows += [f"long row {i:04d}: " + "abcdefghij" * 8 for i in range(150)]
        pages[0] = "\n".join(rows)
    return pages


def write_synthetic_paper_pdf(
    path: str | Path,
    *,
    long_first_page: bool = False,
) -> Path:
    """Write the synthetic multi-page PDF used by the offline tests."""
    try:
        import pymupdf as fitz  # PyMuPDF >= 1.24.3 (optional `[pdf]` extra)
    except ImportError:
        import fitz

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        for index, text in enumerate(paper_pages(long_first_page=long_first_page)):
            page = doc.new_page(width=612, height=792)
            # The long page uses a small font so its text stays inside the
            # page box and is fully extractable.
            fontsize = 4 if long_first_page and index == 0 else 11
            page.insert_text((36, 36), text, fontsize=fontsize)
        doc.set_metadata({"title": "Synthetic document fixture", "author": "zotero_mcp tests"})
        doc.save(path)
    finally:
        doc.close()
    return path
