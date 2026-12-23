# NOTICE

`zotero-live-mcp` (`zotero_mcp`) is adapted from **kujenga/zotero-mcp** (MIT License).

- Upstream: https://github.com/kujenga/zotero-mcp
- Upstream license: MIT (see `LICENSE.upstream`)
- Modifications and additions in `zotero-live-mcp` are licensed under the MIT License (see `LICENSE`), including:
  - multi-backend fallback (`Local API -> Web API -> read-only SQLite`),
  - automatic Zotero profile (`prefs.js`) discovery and cross-platform attachment resolution (`storage:`, `attachments:` linked base directory, Windows/WSL/POSIX paths),
  - top-level search alignment, offline SQLite tag/fulltext/deleted filtering,
  - page-window PDF reading with in-page character offsets and in-PDF keyword search,
  - collection browsing, recent items, and notes/annotations inspection,
  - classified machine-readable read errors, `doctor` diagnostics, and Codex MCP setup,
  - optional WarpBeam `source/1` read-only export bridge and offline synthetic tests.

Keep `LICENSE`, `LICENSE.upstream`, and `NOTICE.md` intact when redistributing.
