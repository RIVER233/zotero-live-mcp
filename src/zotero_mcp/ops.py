"""Operational helpers: `doctor` diagnostics and safe Codex MCP registration."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import tomllib
from typing import Any

from . import client as zclient
from .paths import discover_zotero_paths, is_windows, is_wsl

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TABLE_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")


def _inspect_sqlite_library(sqlite_path: Path) -> dict[str, Any]:
    """Read-only summary of a Zotero SQLite database for `doctor`."""
    info: dict[str, Any] = {
        "readable": False,
        "top_level_items": 0,
        "pdf_attachments": 0,
        "linked_attachments": 0,
        "relative_attachments": 0,
        "error": None,
    }
    if not sqlite_path.exists():
        info["error"] = "zotero.sqlite does not exist"
        return info
    try:
        with zclient._sqlite_conn(sqlite_path) as conn:
            not_del = zclient._sqlite_not_deleted_clause(conn, "i")
            info["top_level_items"] = conn.execute(
                f"""
                SELECT COUNT(*) FROM items i
                JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
                WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
                {not_del}
                """
            ).fetchone()[0]

            att_not_del = zclient._sqlite_not_deleted_clause(conn, "att")
            rows = conn.execute(
                f"""
                SELECT ia.path
                FROM itemAttachments ia
                JOIN items att ON att.itemID = ia.itemID
                WHERE ia.contentType = 'application/pdf'
                {att_not_del}
                """
            ).fetchall()
            info["pdf_attachments"] = len(rows)
            for row in rows:
                raw = (row["path"] or "").strip()
                if raw.startswith("attachments:"):
                    info["relative_attachments"] += 1
                    info["linked_attachments"] += 1
                elif raw and not raw.startswith("storage:"):
                    info["linked_attachments"] += 1
            info["readable"] = True
    except Exception as exc:
        info["error"] = str(exc)
    return info


def run_doctor() -> dict[str, Any]:
    """Diagnose Zotero backends, profile paths, linked attachments, and PDF extractors."""
    paths = discover_zotero_paths()
    local_api = zclient._local_api_reachable()
    web_api = zclient._web_api_available()
    sqlite_info = _inspect_sqlite_library(paths.sqlite_path)
    pymupdf_ok = zclient._fitz is not None
    pdftotext_ok = zclient._pdftotext_available()

    warnings: list[str] = []
    hints: list[str] = []

    if not local_api:
        if paths.local_api_pref_enabled is False:
            warnings.append("Zotero Local API is disabled in prefs.js.")
            hints.append(
                'Enable Local API in Zotero 7: Settings -> Advanced -> '
                '"Allow other applications on this computer to communicate with Zotero".'
            )
        elif is_wsl():
            warnings.append("Zotero Local API (127.0.0.1:23119) is not reachable from WSL.")
            hints.append(
                "Either start Zotero Desktop with Local API + WSL mirrored networking, "
                "or rely on the automatic read-only SQLite fallback (works out of the box when zotero.sqlite is found)."
            )
        else:
            warnings.append("Zotero Local API (127.0.0.1:23119) is not reachable.")
            hints.append(
                "Start Zotero Desktop and enable Local API in Settings -> Advanced, "
                "or rely on the read-only SQLite fallback."
            )

    if not sqlite_info["readable"]:
        warnings.append(f"SQLite fallback unavailable at {paths.sqlite_path}: {sqlite_info['error']}")
        hints.append("Set ZOTERO_STORAGE_DIR to the directory containing zotero.sqlite.")

    if sqlite_info["relative_attachments"] > 0:
        if paths.base_attachment_dir is None:
            warnings.append(
                f"Library contains {sqlite_info['relative_attachments']} relative linked PDFs (`attachments:...`), "
                "but no Linked Attachment Base Directory was discovered."
            )
            hints.append(
                "Set ZOTERO_ATTACHMENT_BASE_DIR to your Zotero Linked Attachment Base Directory "
                "(Zotero -> Settings -> Advanced -> Files and Folders)."
            )
        elif not paths.base_attachment_dir.exists():
            warnings.append(
                f"Configured base_attachment_dir does not exist: {paths.base_attachment_dir}"
            )
            hints.append("Verify ZOTERO_ATTACHMENT_BASE_DIR or your Zotero Linked Attachment Base Directory.")

    if not pymupdf_ok and not pdftotext_ok:
        warnings.append("No PDF text extractor found (neither PyMuPDF nor pdftotext).")
        hints.append("Install PyMuPDF (`pip install 'zotero-live-mcp[pdf]'`) or poppler-utils (`pdftotext`).")

    backend_ok = local_api or web_api or sqlite_info["readable"]
    extractor_ok = pymupdf_ok or pdftotext_ok
    active_backend = "local" if local_api else ("web" if web_api else ("sqlite" if sqlite_info["readable"] else None))

    return {
        "ok": bool(backend_ok and extractor_ok),
        "active_backend": active_backend,
        "platform": {
            "sys_platform": sys.platform,
            "is_windows": is_windows(),
            "is_wsl": is_wsl(),
            "python": sys.version.split()[0],
        },
        "paths": {
            "source": paths.source,
            "profile_prefs": str(paths.profile_prefs) if paths.profile_prefs else None,
            "local_api_pref_enabled": paths.local_api_pref_enabled,
            "data_dir": str(paths.data_dir),
            "sqlite_path": str(paths.sqlite_path),
            "storage_dir": str(paths.storage_dir),
            "storage_exists": paths.storage_dir.is_dir(),
            "base_attachment_dir": str(paths.base_attachment_dir) if paths.base_attachment_dir else None,
            "base_attachment_exists": bool(paths.base_attachment_dir and paths.base_attachment_dir.is_dir()),
        },
        "backends": {
            "local_api_reachable": local_api,
            "web_api_configured": web_api,
            "sqlite": sqlite_info,
        },
        "pdf_extractors": {
            "pymupdf": pymupdf_ok,
            "pdftotext": pdftotext_ok,
        },
        "warnings": warnings,
        "hints": hints,
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format `run_doctor()` output for human terminal readability."""
    p = report["paths"]
    b = report["backends"]
    sq = b["sqlite"]
    ex = report["pdf_extractors"]
    status = "OK" if report["ok"] else "ACTION REQUIRED"

    lines = [
        f"zotero-live-mcp doctor — {status}",
        f"  active backend    : {report['active_backend'] or 'none'}",
        f"  platform          : {report['platform']['sys_platform']}"
        + (" (WSL)" if report["platform"]["is_wsl"] else "")
        + f" · Python {report['platform']['python']}",
        f"  local API         : {'reachable' if b['local_api_reachable'] else 'unreachable'} ({zclient.LOCAL_API_BASE})",
        f"  web API           : {'configured' if b['web_api_configured'] else 'disabled (local-only)'}",
        f"  data dir          : {p['data_dir']} (via {p['source']})",
        f"  profile prefs.js  : {p['profile_prefs'] or 'not found'}",
        f"  sqlite            : {'readable' if sq['readable'] else 'unavailable'} ({p['sqlite_path']})",
    ]
    if sq["readable"]:
        lines.append(
            f"  library counts    : {sq['top_level_items']} items, "
            f"{sq['pdf_attachments']} PDFs "
            f"({sq['linked_attachments']} linked, {sq['relative_attachments']} relative attachments:)"
        )
    lines.append(
        f"  linked base dir   : {p['base_attachment_dir'] or 'not set'}"
        + (" (missing on disk)" if p["base_attachment_dir"] and not p["base_attachment_exists"] else "")
    )
    lines.append(
        f"  PDF extractors    : PyMuPDF={'yes' if ex['pymupdf'] else 'no'}, "
        f"pdftotext={'yes' if ex['pdftotext'] else 'no'}"
    )
    if report["warnings"]:
        lines.append("\nWarnings:")
        for w in report["warnings"]:
            lines.append(f"  - {w}")
    if report["hints"]:
        lines.append("\nNext steps:")
        for h in report["hints"]:
            lines.append(f"  - {h}")
    return "\n".join(lines)


# ── Codex MCP config registration ─────────────────────────────────────────────


def default_codex_config_path() -> Path:
    """Return Codex's default config.toml path."""
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "config.toml"
    return Path.home() / ".codex" / "config.toml"


def default_mcp_command() -> tuple[str, list[str]]:
    """Detect the best command + args to launch `zotero-live-mcp` from this environment."""
    exe_dir = Path(sys.executable).resolve().parent
    names = ("zotero-live-mcp.exe", "zotero-live-mcp") if is_windows() else ("zotero-live-mcp",)
    for name in names:
        candidate = exe_dir / name
        if candidate.is_file():
            return str(candidate), []
    found = shutil.which("zotero-live-mcp")
    if found:
        return str(Path(found).resolve()), []
    return str(Path(sys.executable).resolve()), ["-m", "zotero_mcp"]


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_codex_section(
    server_name: str,
    command: str,
    args: list[str],
    env: dict[str, str] | None = None,
) -> str:
    args_toml = ", ".join(_toml_str(a) for a in args)
    lines = [
        f"[mcp_servers.{server_name}]",
        f"command = {_toml_str(command)}",
        f"args = [{args_toml}]",
    ]
    if env:
        lines.append("")
        lines.append(f"[mcp_servers.{server_name}.env]")
        for k in sorted(env):
            lines.append(f"{k} = {_toml_str(env[k])}")
    return "\n".join(lines) + "\n"


def _strip_server_sections(content: str, server_name: str) -> tuple[str, bool]:
    """Remove `[mcp_servers.<name>]` and `[mcp_servers.<name>.*]` tables while preserving everything else."""
    target = f"mcp_servers.{server_name}"
    target_prefix = target + "."
    out_lines: list[str] = []
    skipping = False
    removed = False

    for line in content.splitlines(keepends=True):
        m = _TABLE_HEADER_RE.match(line)
        if m:
            header = m.group(1).strip()
            if header == target or header.startswith(target_prefix):
                skipping = True
                removed = True
                continue
            skipping = False
        if not skipping:
            out_lines.append(line)

    cleaned = "".join(out_lines)
    # Collapse excessive trailing blank lines while keeping a clean newline if non-empty
    cleaned = re.sub(r"\n{3,}$", "\n\n", cleaned)
    return cleaned, removed


def setup_codex(
    *,
    config_path: Path | None = None,
    server_name: str = "zotero-live",
    command: str | None = None,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    dry_run: bool = False,
    remove: bool = False,
) -> dict[str, Any]:
    """Register or remove `zotero-live-mcp` in Codex's `config.toml` safely.

    Guarantees:
    - Rejects symlink config targets.
    - Parses existing TOML with `tomllib` before modifying, and validates the
      resulting TOML before atomically replacing the file.
    - Preserves unrelated sections and user comments.
    """
    if not _SERVER_NAME_RE.fullmatch(server_name):
        raise ValueError(
            f"Invalid server name '{server_name}'. Use 1-64 ASCII letters, digits, hyphens, or underscores."
        )

    target = (config_path or default_codex_config_path()).expanduser()
    if target.is_symlink():
        raise ValueError(f"Refusing to modify symlink config file: {target}")

    existing = ""
    if target.exists():
        existing = target.read_text(encoding="utf-8")
        try:
            parsed_before = tomllib.loads(existing)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Existing Codex config is not valid TOML ({target}): {exc}") from exc
        # Reject inline-table style `[mcp_servers]` with inline server entry we could corrupt
        existing_servers = parsed_before.get("mcp_servers")
        if existing_servers is not None and not isinstance(existing_servers, dict):
            raise ValueError(f"Unexpected non-table `mcp_servers` in {target}.")

    stripped, had_existing = _strip_server_sections(existing, server_name)

    if remove:
        new_content = stripped
        snippet = ""
        action = "removed" if had_existing else "not_present"
    else:
        default_cmd, default_args = default_mcp_command()
        final_cmd = command or default_cmd
        final_args = list(default_args if args is None else args)
        snippet = _render_codex_section(server_name, final_cmd, final_args, env=env)
        sep = ""
        if stripped.strip():
            sep = "\n" if stripped.endswith("\n") else "\n\n"
            if not stripped.endswith("\n\n"):
                sep = "\n" if stripped.endswith("\n") else "\n\n"
                if stripped.endswith("\n") and not stripped.endswith("\n\n"):
                    sep = "\n"
        new_content = (stripped + sep + snippet) if stripped.strip() else snippet
        action = "updated" if had_existing else "added"

    # Round-trip TOML verification before touching disk
    try:
        parsed_after = tomllib.loads(new_content)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Generated Codex config failed TOML verification: {exc}") from exc

    if remove:
        if server_name in (parsed_after.get("mcp_servers") or {}):
            raise ValueError(
                f"Could not cleanly remove `{server_name}` from {target} "
                "(it may be declared as an inline table); edit the file manually."
            )
    else:
        srv = (parsed_after.get("mcp_servers") or {}).get(server_name)
        if not isinstance(srv, dict) or not srv.get("command"):
            raise ValueError("Round-trip TOML verification did not find the registered server entry.")

    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".codex-config-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(new_content)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    return {
        "action": action,
        "dry_run": dry_run,
        "config_path": str(target),
        "server_name": server_name,
        "snippet": snippet,
    }
