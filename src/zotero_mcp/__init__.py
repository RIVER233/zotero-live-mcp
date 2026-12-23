"""
zotero-live-mcp — local-first, read-only Zotero MCP server and CLI.

Backend chain (auto-fallback):
  1. Zotero Local API  (127.0.0.1:23119) — primary, requires Zotero Desktop running
  2. Zotero Web API    (api.zotero.org)  — optional, only when API key is configured
  3. SQLite direct     (read-only)       — offline fallback across Windows / macOS / Linux / WSL

Provides: live search, metadata, collections, recent items, notes/annotations,
in-PDF search, page-window PDF reading, attachment resolution (including linked
attachments), diagnostics (`doctor`), Codex MCP registration, and optional
WarpBeam `source/1` export.
"""

from .cli import main  # noqa: F401 — re-exported
from .server import mcp  # noqa: F401 — re-exported
