"""Offline tests for SQLite fallback, linked attachments, search consistency, and new MCP tools."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from _synthetic_docs import write_synthetic_paper_pdf
from zotero_mcp import client as zclient
from zotero_mcp import server as zserver


def _create_synthetic_zotero_db(tmp_path: Path) -> dict[str, Path]:
    """Create a realistic synthetic Zotero SQLite database + stored and linked PDFs."""
    data_dir = tmp_path / "zotero_data"
    storage_dir = data_dir / "storage"
    linked_base = tmp_path / "external_linked"
    (storage_dir / "ATT00001").mkdir(parents=True)
    (linked_base / "sub").mkdir(parents=True)

    stored_pdf = write_synthetic_paper_pdf(storage_dir / "ATT00001" / "stored.pdf")
    linked_pdf = write_synthetic_paper_pdf(linked_base / "sub" / "linked.pdf")

    db_path = data_dir / "zotero.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE itemTypes (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
            CREATE TABLE items (
                itemID INTEGER PRIMARY KEY,
                itemTypeID INTEGER,
                key TEXT UNIQUE,
                dateAdded TEXT,
                dateModified TEXT
            );
            CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
            CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT UNIQUE);
            CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
            CREATE TABLE creatorTypes (creatorTypeID INTEGER PRIMARY KEY, creatorType TEXT);
            CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT, fieldMode INTEGER);
            CREATE TABLE itemCreators (itemID INTEGER, creatorID INTEGER, creatorTypeID INTEGER, orderIndex INTEGER);
            CREATE TABLE tags (tagID INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE itemTags (itemID INTEGER, tagID INTEGER);
            CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, collectionName TEXT, key TEXT UNIQUE);
            CREATE TABLE deletedCollections (collectionID INTEGER PRIMARY KEY);
            CREATE TABLE collectionItems (collectionID INTEGER, itemID INTEGER);
            CREATE TABLE itemAttachments (
                itemID INTEGER PRIMARY KEY,
                parentItemID INTEGER,
                linkMode INTEGER,
                contentType TEXT,
                path TEXT
            );
            CREATE TABLE itemNotes (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, note TEXT, title TEXT);
            CREATE TABLE itemAnnotations (
                itemID INTEGER PRIMARY KEY,
                parentItemID INTEGER,
                type INTEGER,
                text TEXT,
                comment TEXT,
                color TEXT,
                pageLabel TEXT,
                sortIndex TEXT
            );
            CREATE TABLE fulltextWords (wordID INTEGER PRIMARY KEY, word TEXT UNIQUE);
            CREATE TABLE fulltextItemWords (wordID INTEGER, itemID INTEGER);

            INSERT INTO itemTypes VALUES
                (1, 'journalArticle'),
                (2, 'attachment'),
                (3, 'note'),
                (4, 'annotation');

            INSERT INTO creatorTypes VALUES (1, 'author');

            INSERT INTO fields VALUES
                (1, 'title'),
                (2, 'abstractNote'),
                (3, 'date'),
                (4, 'publicationTitle'),
                (5, 'citationKey'),
                (6, 'DOI');

            -- Items:
            -- 1: Paper A (stored PDF, tag: 'fracture', 'core', collection: 'Core Papers')
            -- 2: Paper B (relative linked PDF attachments:sub/linked.pdf, tag: 'battery')
            -- 3: Paper C (deleted in deletedItems — must never appear)
            -- 10: Stored PDF attachment for Paper A
            -- 11: Linked PDF attachment for Paper B
            -- 20: Note on Paper A
            -- 30: Highlight annotation on Paper A's PDF
            INSERT INTO items VALUES
                (1, 1, 'PAPER001', '2026-10-01 10:00:00', '2026-10-01 10:00:00'),
                (2, 1, 'PAPER002', '2026-12-15 12:00:00', '2026-12-15 12:00:00'),
                (3, 1, 'PAPERDEL', '2026-12-20 12:00:00', '2026-12-20 12:00:00'),
                (10, 2, 'ATT00001', '2026-10-01 10:01:00', '2026-10-01 10:01:00'),
                (11, 2, 'ATT00002', '2026-12-15 12:01:00', '2026-12-15 12:01:00'),
                (20, 3, 'NOTE0001', '2026-10-02 10:00:00', '2026-10-02 10:00:00'),
                (30, 4, 'ANNT0001', '2026-10-02 10:05:00', '2026-10-02 10:05:00');

            INSERT INTO deletedItems VALUES (3);

            INSERT INTO itemDataValues VALUES
                (1, 'Mesoscale fracture modeling'),
                (2, 'Study of cohesive zone fracture.'),
                (3, '2025-04'),
                (4, 'Journal of Mechanics'),
                (5, 'alice_fracture_2025'),
                (6, '10.0000/paper1'),
                (7, 'Solid-state battery separator transport'),
                (8, 'Tortuosity and ionic conductivity analysis.'),
                (9, '2026-08'),
                (10, 'Energy Storage'),
                (11, 'bob_battery_2026'),
                (12, '10.0000/paper2'),
                (13, 'Deleted fracture draft');

            INSERT INTO itemData VALUES
                (1, 1, 1), (1, 2, 2), (1, 3, 3), (1, 4, 4), (1, 5, 5), (1, 6, 6),
                (2, 1, 7), (2, 2, 8), (2, 3, 9), (2, 4, 10), (2, 5, 11), (2, 6, 12),
                (3, 1, 13);

            INSERT INTO creators VALUES
                (1, 'Alice', 'Zhang', 0),
                (2, 'Bob', 'Li', 0);
            INSERT INTO itemCreators VALUES
                (1, 1, 1, 0),
                (2, 2, 1, 0);

            INSERT INTO tags VALUES (1, 'fracture'), (2, 'core'), (3, 'battery');
            INSERT INTO itemTags VALUES (1, 1), (1, 2), (2, 3), (3, 1);

            INSERT INTO collections VALUES (1, 'Core Papers', 'COLL0001');
            INSERT INTO collectionItems VALUES (1, 1), (1, 2), (1, 3);

            INSERT INTO itemAttachments VALUES
                (10, 1, 0, 'application/pdf', 'storage:stored.pdf'),
                (11, 2, 2, 'application/pdf', 'attachments:sub/linked.pdf');

            INSERT INTO itemNotes VALUES
                (20, 1, '<p>Key takeaway: <b>cohesive stiffness</b> controls peak load.</p>', 'Reading Note');

            INSERT INTO itemAnnotations VALUES
                (30, 10, 1, 'Method row 3: synthetic value 6.', 'Check calibration factor', '#ffd400', '2', '00002|000001');

            INSERT INTO fulltextWords VALUES (1, 'percolation'), (2, 'threshold');
            INSERT INTO fulltextItemWords VALUES (1, 11), (2, 11);
            """
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "data_dir": data_dir,
        "sqlite_path": db_path,
        "storage_dir": storage_dir,
        "linked_base": linked_base,
        "stored_pdf": stored_pdf,
        "linked_pdf": linked_pdf,
    }


@pytest.fixture
def sqlite_env(tmp_path: Path, monkeypatch) -> tuple[zclient.ZoteroClient, dict[str, Path]]:
    paths = _create_synthetic_zotero_db(tmp_path)
    monkeypatch.setattr(zclient, "ZOTERO_STORAGE", paths["data_dir"])
    monkeypatch.setattr(zclient, "SQLITE_PATH", paths["sqlite_path"])
    monkeypatch.setattr(zclient, "PDF_STORAGE_BASE", paths["storage_dir"])
    monkeypatch.setattr(zclient, "ATTACHMENT_BASE_DIR", paths["linked_base"])
    monkeypatch.setattr(zclient, "_local_api_reachable", lambda: False)
    monkeypatch.setattr(zclient, "_web_api_available", lambda: False)

    client = zclient.ZoteroClient()
    monkeypatch.setattr(zserver, "get_client", lambda: client)
    return client, paths


def test_sqlite_search_excludes_deleted_and_supports_tags_and_fulltext(sqlite_env) -> None:
    client, _ = sqlite_env

    # Deleted item 'PAPERDEL' ("Deleted fracture draft") must never appear
    hits = client.search("fracture", qmode="titleCreatorYear")
    assert [h.key for h in hits] == ["PAPER001"]

    # Tag inclusion, OR, and exclusion
    assert [h.key for h in client.search("", tag="battery")] == ["PAPER002"]
    assert {h.key for h in client.search("", tag="fracture || battery")} == {"PAPER001", "PAPER002"}
    assert [h.key for h in client.search("", tag="-battery")] == ["PAPER001"]

    # Everything mode hits child notes and fulltextWords index on linked PDF attachment
    note_hits = client.search("cohesive stiffness", qmode="everything")
    assert [h.key for h in note_hits] == ["PAPER001"]

    ft_hits = client.search("percolation threshold", qmode="everything")
    assert [h.key for h in ft_hits] == ["PAPER002"]
    assert ft_hits[0].meta.get("matchedViaFulltext") is True


def test_linked_attachment_resolution_and_missing_base_hint(sqlite_env, monkeypatch) -> None:
    client, paths = sqlite_env

    # Linked relative `attachments:sub/linked.pdf` resolves outside Zotero storage
    assert client.get_pdf_path("PAPER002") == paths["linked_pdf"]

    out = zserver.get_item_pdf_path("PAPER002")
    assert str(paths["linked_pdf"]) in out
    assert "**SHA-256**:" in out
    assert "zotero://open-pdf/library/items/ATT00002" in out

    # Without ATTACHMENT_BASE_DIR, error explicitly explains why linked file is missing
    monkeypatch.setattr(zclient, "ATTACHMENT_BASE_DIR", None)
    meta_out = zserver.get_item_metadata("PAPER002")
    assert "ZOTERO_ATTACHMENT_BASE_DIR" in meta_out

    pages_out = zserver.get_item_pages("PAPER002")
    assert "kind: not_found" in pages_out
    assert "ZOTERO_ATTACHMENT_BASE_DIR" in pages_out


def test_collection_recent_notes_and_in_pdf_search_tools(sqlite_env) -> None:
    client, _ = sqlite_env

    # Collection lookup works by key or case-insensitive name and excludes deleted items
    col_out = zserver.get_collection_items("core papers")
    assert "Core Papers" in col_out
    assert "PAPER001" in col_out
    assert "PAPER002" in col_out
    assert "PAPERDEL" not in col_out

    # Recent items filter by since date
    recent_out = zserver.get_recent_items(since="2026-12-01")
    assert "PAPER002" in recent_out
    assert "PAPER001" not in recent_out
    assert "PAPERDEL" not in recent_out

    # Notes & PDF annotations with deep page links
    notes_out = zserver.get_item_notes("alice_fracture_2025")
    assert "cohesive stiffness controls peak load" in notes_out
    assert "Method row 3: synthetic value 6." in notes_out
    assert "Check calibration factor" in notes_out
    assert "zotero://open-pdf/library/items/ATT00001?page=2" in notes_out

    # In-PDF keyword and regex search
    pdf_search = zserver.search_in_pdf("PAPER002", "Result row 4")
    assert "**Page 3**" in pdf_search
    assert "zotero://open-pdf/library/items/ATT00002?page=3" in pdf_search
    assert 'zotero_item_pages(item_key="PAPER002", start_page=3' in pdf_search

    bad_regex = zserver.search_in_pdf("PAPER002", "[unclosed", regex=True)
    assert "kind: invalid_input" in bad_regex


def test_api_search_uses_top_and_filters_attachments(monkeypatch) -> None:
    """Regression: API search must call zot.top() and ignore child attachments."""

    class _FakeZot:
        def __init__(self):
            self.called_top = False
            self.called_items = False

        def add_parameters(self, **kwargs):
            self.last_params = kwargs

        def top(self):
            self.called_top = True
            return [
                {"key": "ATT99999", "data": {"itemType": "attachment", "title": "pdf"}},
                {"key": "PAPER009", "data": {"itemType": "journalArticle", "title": "Real Paper"}},
            ]

        def items(self):
            self.called_items = True
            raise AssertionError("search() should use top(), not items()")

    fake_zot = _FakeZot()
    client = zclient.ZoteroClient()
    client._backend = "local"
    client._pyzotero = fake_zot

    results = client.search("Real", qmode="everything", limit=5)
    assert fake_zot.called_top is True
    assert fake_zot.called_items is False
    assert [r.key for r in results] == ["PAPER009"]


def test_sqlite_conn_falls_back_to_temp_snapshot_on_wsl_disk_io_error(tmp_path: Path, monkeypatch) -> None:
    """Regression: WSL 9p/DrvFs raises `disk I/O error` on locked Windows SQLite files."""
    paths = _create_synthetic_zotero_db(tmp_path)
    real_connect = sqlite3.connect
    calls = {"n": 0}

    def _flaky_connect(database, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(zclient.sqlite3, "connect", _flaky_connect)
    with zclient._sqlite_conn(paths["sqlite_path"]) as conn:
        count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    assert count >= 2
    assert calls["n"] == 2
