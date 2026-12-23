"""Offline tests for `doctor`, `setup codex`, and WarpBeam `source/1` export bridge."""

from __future__ import annotations

import json
from pathlib import Path
import tomllib

import pytest

from _synthetic_docs import write_synthetic_paper_pdf
from test_sqlite_and_tools import _create_synthetic_zotero_db
from zotero_mcp import cli as zcli
from zotero_mcp import client as zclient
from zotero_mcp.bridge import build_source_event, export_warpbeam_source
from zotero_mcp.ops import format_doctor_report, run_doctor, setup_codex
from zotero_mcp.paths import ZoteroPaths


def test_setup_codex_preserves_comments_and_other_servers(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "# Keep my personal comment\n"
        'model = "gpt-5"\n\n'
        "[mcp_servers.warpbeam]\n"
        'command = "/opt/warpbeam/python"\n'
        'args = ["-m", "warpbeam"]\n',
        encoding="utf-8",
    )

    # Dry-run leaves file untouched
    dry = setup_codex(config_path=cfg, command="/opt/zotero/bin/zotero-live-mcp", dry_run=True)
    assert dry["action"] == "added"
    assert "zotero-live" not in cfg.read_text(encoding="utf-8")

    # Add server with env block
    added = setup_codex(
        config_path=cfg,
        command="/opt/zotero/bin/zotero-live-mcp",
        env={"ZOTERO_ATTACHMENT_BASE_DIR": "/data/papers"},
    )
    assert added["action"] == "added"
    text = cfg.read_text(encoding="utf-8")
    assert "# Keep my personal comment" in text
    parsed = tomllib.loads(text)
    assert parsed["mcp_servers"]["warpbeam"]["command"] == "/opt/warpbeam/python"
    assert parsed["mcp_servers"]["zotero-live"]["command"] == "/opt/zotero/bin/zotero-live-mcp"
    assert parsed["mcp_servers"]["zotero-live"]["env"]["ZOTERO_ATTACHMENT_BASE_DIR"] == "/data/papers"

    # Update idempotently
    updated = setup_codex(config_path=cfg, command="/opt/zotero-v2/bin/zotero-live-mcp")
    assert updated["action"] == "updated"
    parsed2 = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert parsed2["mcp_servers"]["zotero-live"]["command"] == "/opt/zotero-v2/bin/zotero-live-mcp"
    assert "env" not in parsed2["mcp_servers"]["zotero-live"]
    assert parsed2["mcp_servers"]["warpbeam"]["command"] == "/opt/warpbeam/python"

    # Remove leaves warpbeam intact
    removed = setup_codex(config_path=cfg, remove=True)
    assert removed["action"] == "removed"
    parsed3 = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert "zotero-live" not in parsed3["mcp_servers"]
    assert parsed3["mcp_servers"]["warpbeam"]["command"] == "/opt/warpbeam/python"


def test_setup_codex_rejects_symlinks_and_broken_toml(tmp_path: Path) -> None:
    real = tmp_path / "real.toml"
    real.write_text("", encoding="utf-8")
    link = tmp_path / "link.toml"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        setup_codex(config_path=link)

    broken = tmp_path / "broken.toml"
    broken.write_text("[mcp_servers.bad\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid TOML"):
        setup_codex(config_path=broken)


def test_doctor_warns_on_missing_linked_base_and_disabled_local_api(tmp_path: Path, monkeypatch) -> None:
    paths = _create_synthetic_zotero_db(tmp_path)
    fake_paths = ZoteroPaths(
        data_dir=paths["data_dir"],
        sqlite_path=paths["sqlite_path"],
        storage_dir=paths["storage_dir"],
        base_attachment_dir=None,
        profile_prefs=tmp_path / "prefs.js",
        local_api_pref_enabled=False,
        source="prefs.js",
    )
    monkeypatch.setattr("zotero_mcp.ops.discover_zotero_paths", lambda: fake_paths)
    monkeypatch.setattr(zclient, "_local_api_reachable", lambda: False)
    monkeypatch.setattr(zclient, "_web_api_available", lambda: False)

    report = run_doctor()
    assert report["ok"] is True  # SQLite fallback + PyMuPDF are both ready
    assert report["active_backend"] == "sqlite"
    assert report["backends"]["sqlite"]["relative_attachments"] == 1
    joined_warnings = "\n".join(report["warnings"])
    assert "Zotero Local API is disabled" in joined_warnings
    assert "relative linked PDFs" in joined_warnings

    text = format_doctor_report(report)
    assert "zotero-live-mcp doctor" in text
    assert "ZOTERO_ATTACHMENT_BASE_DIR" in text


def test_warpbeam_source_export_lifecycle_upsert_revision_and_withdraw(tmp_path: Path, monkeypatch) -> None:
    paths = _create_synthetic_zotero_db(tmp_path)
    monkeypatch.setattr(zclient, "ZOTERO_STORAGE", paths["data_dir"])
    monkeypatch.setattr(zclient, "SQLITE_PATH", paths["sqlite_path"])
    monkeypatch.setattr(zclient, "PDF_STORAGE_BASE", paths["storage_dir"])
    monkeypatch.setattr(zclient, "ATTACHMENT_BASE_DIR", paths["linked_base"])
    monkeypatch.setattr(zclient, "_local_api_reachable", lambda: False)
    monkeypatch.setattr(zclient, "_web_api_available", lambda: False)

    client = zclient.ZoteroClient()
    out_dir = tmp_path / "wb_export"

    # 1. Initial export of collection "Core Papers" -> 2 revision-1 upserts
    r1 = export_warpbeam_source(client, out_dir=out_dir, collection="Core Papers")
    assert r1["selected"] == 2
    assert r1["emitted"] == 2
    assert r1["unchanged"] == 0
    assert r1["skipped"] == []

    for item in r1["events"]:
        ev_path = Path(item["file"])
        assert ev_path.is_file()
        ev = json.loads(ev_path.read_text(encoding="utf-8"))
        assert set(ev.keys()) == {"schema", "source_id", "doc_id", "revision", "operation", "media_type", "sha256"}
        assert ev["schema"] == "source/1"
        assert ev["revision"] == 1
        assert ev["operation"] == "upsert"
        assert ev["media_type"] == "application/pdf"
        obj_file = out_dir / "objects" / ev["sha256"]
        assert obj_file.is_file() and not obj_file.is_symlink()

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "zotero-live-warpbeam-manifest/1"
    assert len(manifest["documents"]) == 2
    assert any(d["zotero_open_pdf_uri"] == "zotero://open-pdf/library/items/ATT00002" for d in manifest["documents"])

    # 2. Idempotent re-export when PDFs have not changed
    r2 = export_warpbeam_source(client, out_dir=out_dir, collection="Core Papers")
    assert r2["emitted"] == 0
    assert r2["unchanged"] == 2

    # 3. Replace linked PDF (arXiv v1 -> journal final) -> revision increments to 2
    write_synthetic_paper_pdf(paths["linked_pdf"], long_first_page=True)
    r3 = export_warpbeam_source(client, out_dir=out_dir, collection="Core Papers")
    assert r3["emitted"] == 1
    assert r3["unchanged"] == 1
    ev3 = r3["events"][0]["event"]
    assert ev3["doc_id"] == "zotero_PAPER002"
    assert ev3["revision"] == 2
    assert ev3["operation"] == "upsert"

    # 4. Narrow export set with emit_withdrawals=True -> removed doc gets revision 3 withdraw
    r4 = export_warpbeam_source(
        client, out_dir=out_dir, item_keys=["PAPER001"], emit_withdrawals=True
    )
    assert r4["emitted"] == 1
    ev4 = r4["events"][0]["event"]
    assert ev4["doc_id"] == "zotero_PAPER002"
    assert ev4["revision"] == 3
    assert ev4["operation"] == "withdraw"


def test_build_source_event_rejects_bad_identifiers() -> None:
    with pytest.raises(zclient.ZoteroError) as exc:
        build_source_event(
            source_id="bad id with space",
            doc_id="zotero_KEY00001",
            revision=1,
            operation="upsert",
            media_type="application/pdf",
            sha256="a" * 64,
        )
    assert exc.value.kind == "invalid_input"


def test_cli_setup_codex_dry_run_smoke(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / "codex.toml"
    rc = zcli.main(["setup", "codex", "--config", str(cfg), "--dry-run", "--command", "/bin/zotero-live-mcp"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[dry-run]" in out
    assert "[mcp_servers.zotero-live]" in out
    assert not cfg.exists()
