"""Cross-platform Zotero path discovery and attachment resolution.

Resolves:
- Zotero data directory (`zotero.sqlite` + `storage/`) via:
  1. Explicit env vars (`ZOTERO_STORAGE_DIR` / `ZOTERO_DATA_DIR`)
  2. Zotero profile `prefs.js` (`extensions.zotero.dataDir`) across
     Windows, macOS, Linux, and WSL (reading Windows-side Zotero profiles)
  3. Default `~/Zotero` (plus Windows `%USERPROFILE%/Zotero` fallback on WSL)
- Linked Attachment Base Directory (`extensions.zotero.baseAttachmentPath` or
  `ZOTERO_ATTACHMENT_BASE_DIR`) for `attachments:` relative links created by
  Zotero, ZotFile, ZotMoov, or Attanger.
- Cross-platform attachment paths: `storage:`, `attachments:`, native Windows
  drive paths, WSL `/mnt/<drive>/...` translation, and POSIX absolute paths.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_PREF_RE = re.compile(
    r'^\s*user_pref\(\s*"([^"]+)"\s*,\s*(.+?)\s*\)\s*;\s*$'
)


def is_windows() -> bool:
    """True when running on native Windows."""
    return sys.platform == "win32"


def is_wsl() -> bool:
    """True when running inside Windows Subsystem for Linux."""
    if os.name != "posix":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in platform.release().lower()
    except Exception:
        return False


def normalize_host_path(
    raw: str,
    *,
    wsl: bool | None = None,
    windows: bool | None = None,
) -> Path:
    """Normalize a Zotero-recorded filesystem path for the current host OS.

    - Native Windows keeps drive paths (`D:\\Papers\\a.pdf`).
    - WSL maps Windows drive paths (`D:\\Papers\\a.pdf`) to `/mnt/d/Papers/a.pdf`.
    - Native POSIX keeps POSIX paths and expands `~`.
    """
    use_wsl = is_wsl() if wsl is None else wsl
    use_win = is_windows() if windows is None else windows

    raw = (raw or "").strip()
    m = _WIN_DRIVE_RE.match(raw)
    if m:
        drive, rest = m.group(1), m.group(2)
        if use_wsl and not use_win:
            posix_rest = rest.replace("\\", "/").lstrip("/")
            return Path(f"/mnt/{drive.lower()}") / posix_rest
        if use_win:
            win_rest = rest.replace("/", "\\")
            return Path(f"{drive.upper()}:\\{win_rest}")
        posix_rest = rest.replace("\\", "/")
        return Path(f"{drive.upper()}:/{posix_rest}")

    return Path(raw).expanduser()


def parse_prefs_js(prefs_path: Path) -> dict[str, str | bool | int]:
    """Parse relevant `user_pref(...)` entries from a Zotero `prefs.js` file."""
    wanted = {
        "extensions.zotero.dataDir",
        "extensions.zotero.useDataDir",
        "extensions.zotero.baseAttachmentPath",
        "extensions.zotero.httpServer.localAPI.enabled",
    }
    parsed: dict[str, str | bool | int] = {}
    try:
        text = prefs_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return parsed

    for line in text.splitlines():
        m = _PREF_RE.match(line)
        if not m:
            continue
        key, raw_val = m.group(1), m.group(2).strip()
        if key not in wanted:
            continue
        if raw_val == "true":
            parsed[key] = True
        elif raw_val == "false":
            parsed[key] = False
        elif raw_val.startswith('"') and raw_val.endswith('"'):
            try:
                parsed[key] = json.loads(raw_val)
            except json.JSONDecodeError:
                parsed[key] = raw_val[1:-1].replace("\\\\", "\\").replace('\\"', '"')
        else:
            try:
                parsed[key] = int(raw_val)
            except ValueError:
                parsed[key] = raw_val
    return parsed


def _iter_profile_roots(
    *,
    home: Path | None = None,
    wsl: bool | None = None,
    windows: bool | None = None,
    env: dict[str, str] | None = None,
) -> Iterable[Path]:
    """Yield candidate directories that contain Zotero profile folders."""
    env_map = os.environ if env is None else env
    home_dir = Path.home() if home is None else home
    use_wsl = is_wsl() if wsl is None else wsl
    use_win = is_windows() if windows is None else windows

    override = env_map.get("ZOTERO_PROFILE_DIR")
    if override:
        yield normalize_host_path(override, wsl=use_wsl, windows=use_win)

    if use_win:
        appdata = env_map.get("APPDATA")
        if appdata:
            yield Path(appdata) / "Zotero" / "Zotero" / "Profiles"
        yield home_dir / "AppData" / "Roaming" / "Zotero" / "Zotero" / "Profiles"
        return

    if sys.platform == "darwin":
        yield home_dir / "Library" / "Application Support" / "Zotero" / "Profiles"
    else:
        yield home_dir / ".zotero" / "zotero"

    if use_wsl:
        users_root = Path("/mnt/c/Users")
        if users_root.is_dir():
            skip = {"Public", "Default", "Default User", "All Users"}
            try:
                user_dirs = sorted(users_root.iterdir())
            except OSError:
                user_dirs = []
            for user_dir in user_dirs:
                if user_dir.name in skip or not user_dir.is_dir():
                    continue
                yield user_dir / "AppData" / "Roaming" / "Zotero" / "Zotero" / "Profiles"


def discover_prefs_files(
    *,
    home: Path | None = None,
    wsl: bool | None = None,
    windows: bool | None = None,
    env: dict[str, str] | None = None,
) -> list[Path]:
    """Locate candidate Zotero `prefs.js` files, newest first."""
    found: list[Path] = []
    seen: set[Path] = set()
    for root in _iter_profile_roots(home=home, wsl=wsl, windows=windows, env=env):
        if not root.exists():
            continue
        candidates: list[Path] = []
        if root.is_file() and root.name == "prefs.js":
            candidates.append(root)
        elif (root / "prefs.js").is_file():
            candidates.append(root / "prefs.js")
        elif root.is_dir():
            try:
                for child in root.iterdir():
                    pf = child / "prefs.js"
                    if pf.is_file():
                        candidates.append(pf)
            except OSError:
                continue
        for pf in candidates:
            resolved = pf.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(pf)

    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    found.sort(key=_mtime, reverse=True)
    return found


@dataclass(frozen=True)
class ZoteroPaths:
    """Resolved Zotero library and linked-attachment locations."""

    data_dir: Path
    sqlite_path: Path
    storage_dir: Path
    base_attachment_dir: Path | None
    profile_prefs: Path | None
    local_api_pref_enabled: bool | None
    source: str


def discover_zotero_paths(
    *,
    home: Path | None = None,
    wsl: bool | None = None,
    windows: bool | None = None,
    env: dict[str, str] | None = None,
    prefs_files: list[Path] | None = None,
) -> ZoteroPaths:
    """Discover Zotero data directory and linked attachment base directory.

    Precedence for `data_dir`:
      1. `ZOTERO_STORAGE_DIR` or `ZOTERO_DATA_DIR` environment variable
      2. Zotero `prefs.js` (`extensions.zotero.dataDir` unless `useDataDir=false`)
      3. `~/Zotero` (if `zotero.sqlite` exists there)
      4. On WSL, Windows-side `/mnt/c/Users/<user>/Zotero` (if `zotero.sqlite` exists)
      5. Default `~/Zotero`

    Precedence for `base_attachment_dir`:
      1. `ZOTERO_ATTACHMENT_BASE_DIR` environment variable
      2. Zotero `prefs.js` (`extensions.zotero.baseAttachmentPath`)
    """
    env_map = os.environ if env is None else env
    home_dir = Path.home() if home is None else home
    use_wsl = is_wsl() if wsl is None else wsl
    use_win = is_windows() if windows is None else windows

    profiles = (
        discover_prefs_files(home=home_dir, wsl=use_wsl, windows=use_win, env=env_map)
        if prefs_files is None
        else list(prefs_files)
    )

    selected_prefs: Path | None = None
    prefs_data: dict[str, str | bool | int] = {}
    for pf in profiles:
        parsed = parse_prefs_js(pf)
        if parsed:
            selected_prefs = pf
            prefs_data = parsed
            break
    if selected_prefs is None and profiles:
        selected_prefs = profiles[0]

    local_api_pref = prefs_data.get("extensions.zotero.httpServer.localAPI.enabled")
    local_api_enabled = local_api_pref if isinstance(local_api_pref, bool) else None

    # ── Data directory ──
    env_data_dir = env_map.get("ZOTERO_STORAGE_DIR") or env_map.get("ZOTERO_DATA_DIR")
    data_dir: Path | None = None
    source = "default"

    if env_data_dir:
        data_dir = normalize_host_path(env_data_dir, wsl=use_wsl, windows=use_win)
        source = "env"
    else:
        use_custom = prefs_data.get("extensions.zotero.useDataDir")
        raw_pref_dir = prefs_data.get("extensions.zotero.dataDir")
        if isinstance(raw_pref_dir, str) and raw_pref_dir.strip() and use_custom is not False:
            candidate = normalize_host_path(raw_pref_dir, wsl=use_wsl, windows=use_win)
            if (candidate / "zotero.sqlite").exists() or candidate.exists():
                data_dir = candidate
                source = "prefs.js"

    if data_dir is None:
        default_dir = home_dir / "Zotero"
        if (default_dir / "zotero.sqlite").exists():
            data_dir = default_dir
            source = "default"
        elif use_wsl and not use_win and selected_prefs is not None:
            # Profile lives under /mnt/c/Users/<user>/AppData/... -> check /mnt/c/Users/<user>/Zotero
            parts = selected_prefs.parts
            if len(parts) >= 5 and parts[0] == "/" and parts[1] == "mnt" and parts[3] == "Users":
                win_default = Path("/") / parts[1] / parts[2] / parts[3] / parts[4] / "Zotero"
                if (win_default / "zotero.sqlite").exists():
                    data_dir = win_default
                    source = "wsl-windows-default"
        if data_dir is None:
            data_dir = default_dir
            source = "default"

    # ── Linked Attachment Base Directory ──
    base_attachment_dir: Path | None = None
    env_base = env_map.get("ZOTERO_ATTACHMENT_BASE_DIR")
    if env_base:
        base_attachment_dir = normalize_host_path(env_base, wsl=use_wsl, windows=use_win)
    else:
        raw_base = prefs_data.get("extensions.zotero.baseAttachmentPath")
        if isinstance(raw_base, str) and raw_base.strip():
            base_attachment_dir = normalize_host_path(raw_base, wsl=use_wsl, windows=use_win)

    return ZoteroPaths(
        data_dir=data_dir,
        sqlite_path=data_dir / "zotero.sqlite",
        storage_dir=data_dir / "storage",
        base_attachment_dir=base_attachment_dir,
        profile_prefs=selected_prefs,
        local_api_pref_enabled=local_api_enabled,
        source=source,
    )


def resolve_attachment_path(
    raw_path: str | None,
    *,
    attachment_key: str,
    storage_dir: Path,
    base_attachment_dir: Path | None = None,
    wsl: bool | None = None,
    windows: bool | None = None,
) -> tuple[Path | None, str | None]:
    """Resolve a Zotero `itemAttachments.path` string to an existing local file.

    Returns `(resolved_path, missing_reason)`. When `resolved_path` is not None,
    `missing_reason` is None. When missing, `missing_reason` explains why
    (for example, an `attachments:` relative link without a configured base
    attachment directory).
    """
    raw = (raw_path or "").strip()

    # 1. Stored attachment: `storage:file.pdf` or `storage:KEY/file.pdf`
    if raw.startswith("storage:"):
        rel = raw[len("storage:") :].lstrip("/\\").replace("\\", "/")
        if rel:
            by_key = storage_dir / attachment_key / rel
            if by_key.is_file():
                return by_key, None
            direct = storage_dir / rel
            if direct.is_file():
                return direct, None

    # 2. Linked attachment relative to Zotero's Linked Attachment Base Directory
    elif raw.startswith("attachments:"):
        rel = raw[len("attachments:") :].lstrip("/\\").replace("\\", "/")
        if base_attachment_dir is None:
            return (
                None,
                f"Linked attachment '{raw}' requires Zotero's Linked Attachment Base Directory "
                "(set ZOTERO_ATTACHMENT_BASE_DIR or configure baseAttachmentPath in Zotero).",
            )
        candidate = base_attachment_dir / rel
        if candidate.is_file():
            return candidate, None
        return (
            None,
            f"Linked attachment '{raw}' was not found at '{candidate}' "
            f"(base_attachment_dir={base_attachment_dir}).",
        )

    # 3. Absolute path (Windows drive path or POSIX absolute path)
    elif raw:
        if _WIN_DRIVE_RE.match(raw) or raw.startswith("/") or raw.startswith("~"):
            candidate = normalize_host_path(raw, wsl=wsl, windows=windows)
            if candidate.is_file():
                return candidate, None
            return None, f"Linked file '{raw}' was not found at '{candidate}'."

    # 4. Fallback for stored attachments: scan storage/<attachment_key>/*.pdf
    if attachment_key:
        att_dir = storage_dir / attachment_key
        if att_dir.is_dir():
            pdfs = sorted(att_dir.glob("*.pdf"))
            if pdfs:
                return pdfs[0], None

    if raw:
        return None, f"Attachment path '{raw}' could not be resolved under '{storage_dir}'."
    return None, f"No local file found for attachment '{attachment_key}'."


def sha256_file(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a file in streaming chunks."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def zotero_select_uri(item_key: str) -> str:
    """Deep link that selects an item in Zotero Desktop."""
    return f"zotero://select/library/items/{item_key}"


def zotero_open_pdf_uri(attachment_key: str, page: int | None = None) -> str:
    """Deep link that opens a PDF attachment in Zotero Desktop (optionally at a page)."""
    base = f"zotero://open-pdf/library/items/{attachment_key}"
    if page is not None and page >= 1:
        return f"{base}?page={page}"
    return base
