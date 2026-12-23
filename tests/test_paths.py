"""Offline tests for Zotero profile discovery and cross-platform attachment resolution."""

from __future__ import annotations

from pathlib import Path

from zotero_mcp.paths import (
    discover_zotero_paths,
    normalize_host_path,
    parse_prefs_js,
    resolve_attachment_path,
)


def test_parse_prefs_js_extracts_custom_dirs_and_local_api_flag(tmp_path: Path) -> None:
    prefs = tmp_path / "prefs.js"
    prefs.write_text(
        'user_pref("extensions.zotero.dataDir", "D:\\\\Zotero");\n'
        'user_pref("extensions.zotero.useDataDir", true);\n'
        'user_pref("extensions.zotero.baseAttachmentPath", "D:\\\\Papers\\\\Library");\n'
        'user_pref("extensions.zotero.httpServer.localAPI.enabled", false);\n'
        'user_pref("unrelated.pref", 42);\n',
        encoding="utf-8",
    )
    parsed = parse_prefs_js(prefs)
    assert parsed["extensions.zotero.dataDir"] == "D:\\Zotero"
    assert parsed["extensions.zotero.useDataDir"] is True
    assert parsed["extensions.zotero.baseAttachmentPath"] == "D:\\Papers\\Library"
    assert parsed["extensions.zotero.httpServer.localAPI.enabled"] is False
    assert "unrelated.pref" not in parsed


def test_normalize_host_path_handles_wsl_windows_and_posix() -> None:
    assert normalize_host_path(r"D:\Papers\sub\a.pdf", wsl=True, windows=False) == Path(
        "/mnt/d/Papers/sub/a.pdf"
    )
    assert str(normalize_host_path(r"D:\Papers\a.pdf", wsl=False, windows=True)).startswith("D:")
    assert normalize_host_path("/opt/papers/a.pdf", wsl=False, windows=False) == Path("/opt/papers/a.pdf")


def test_discover_zotero_paths_prefers_env_then_prefs_js(tmp_path: Path) -> None:
    custom_data = tmp_path / "custom_zotero"
    custom_data.mkdir()
    (custom_data / "zotero.sqlite").write_bytes(b"")
    linked_base = tmp_path / "linked_pdfs"
    linked_base.mkdir()

    prefs = tmp_path / "prefs.js"
    prefs.write_text(
        f'user_pref("extensions.zotero.dataDir", "{custom_data.as_posix()}");\n'
        'user_pref("extensions.zotero.useDataDir", true);\n'
        f'user_pref("extensions.zotero.baseAttachmentPath", "{linked_base.as_posix()}");\n'
        'user_pref("extensions.zotero.httpServer.localAPI.enabled", true);\n',
        encoding="utf-8",
    )

    found = discover_zotero_paths(home=tmp_path, wsl=False, windows=False, env={}, prefs_files=[prefs])
    assert found.source == "prefs.js"
    assert found.data_dir == custom_data
    assert found.base_attachment_dir == linked_base
    assert found.local_api_pref_enabled is True

    env_dir = tmp_path / "env_zotero"
    env_base = tmp_path / "env_linked"
    overridden = discover_zotero_paths(
        home=tmp_path,
        wsl=False,
        windows=False,
        env={"ZOTERO_STORAGE_DIR": str(env_dir), "ZOTERO_ATTACHMENT_BASE_DIR": str(env_base)},
        prefs_files=[prefs],
    )
    assert overridden.source == "env"
    assert overridden.data_dir == env_dir
    assert overridden.base_attachment_dir == env_base


def test_resolve_attachment_path_supports_storage_relative_links_and_absolute(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    att_dir = storage / "ATTKEY01"
    att_dir.mkdir(parents=True)
    stored_pdf = att_dir / "paper.pdf"
    stored_pdf.write_bytes(b"%PDF-1.4")

    linked_base = tmp_path / "external_papers"
    (linked_base / "2026").mkdir(parents=True)
    linked_pdf = linked_base / "2026" / "linked.pdf"
    linked_pdf.write_bytes(b"%PDF-1.4")

    abs_pdf = tmp_path / "standalone.pdf"
    abs_pdf.write_bytes(b"%PDF-1.4")

    # 1. Stored attachment without key prefix (`storage:paper.pdf`)
    path, reason = resolve_attachment_path(
        "storage:paper.pdf", attachment_key="ATTKEY01", storage_dir=storage
    )
    assert path == stored_pdf
    assert reason is None

    # 2. Stored attachment with key prefix (`storage:ATTKEY01/paper.pdf`)
    path, reason = resolve_attachment_path(
        "storage:ATTKEY01/paper.pdf", attachment_key="ATTKEY01", storage_dir=storage
    )
    assert path == stored_pdf
    assert reason is None

    # 3. Relative linked attachment (`attachments:2026/linked.pdf`)
    path, reason = resolve_attachment_path(
        "attachments:2026/linked.pdf",
        attachment_key="ATTKEY02",
        storage_dir=storage,
        base_attachment_dir=linked_base,
    )
    assert path == linked_pdf
    assert reason is None

    # 4. Relative linked attachment without base_attachment_dir gives explicit hint
    path, reason = resolve_attachment_path(
        "attachments:2026/linked.pdf",
        attachment_key="ATTKEY02",
        storage_dir=storage,
        base_attachment_dir=None,
    )
    assert path is None
    assert reason is not None
    assert "ZOTERO_ATTACHMENT_BASE_DIR" in reason

    # 5. Absolute POSIX path
    path, reason = resolve_attachment_path(
        str(abs_pdf),
        attachment_key="ATTKEY03",
        storage_dir=storage,
        wsl=False,
        windows=False,
    )
    assert path == abs_pdf
    assert reason is None
