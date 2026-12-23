# zotero-live-mcp

[简体中文](README.zh-CN.md) · [Using with WarpBeam](docs/with-warpbeam.md) · [Releases](https://github.com/RIVER233/zotero-live-mcp/releases) · [MIT License](LICENSE) · [Upstream Notice](NOTICE.md)

**Local-first, strictly read-only Zotero MCP server and CLI for Codex, Claude Code, Antigravity, and other stdio MCP clients.**

Let your AI coding agent search your live Zotero library, read your highlights/notes, grep inside PDFs, and inspect exact page windows — **even when your Zotero library or linked PDFs live outside the current workspace** (custom `dataDir`, ZotFile / ZotMoov / Attanger `attachments:` relative links, Windows, macOS, Linux, or WSL).

Zero pre-indexing required. Never writes back to Zotero. Works 100% standalone with vanilla Zotero + Codex, and pairs cleanly with [WarpBeam](https://github.com/RIVER233/WarpBeam) via the `source/1` contract for multi-paper verification and revision impact auditing.

---

## One-Click Install for Codex

Requires Python 3.11–3.13.

### Option A · Paste one prompt into Codex (Agent deployment)

> Install `https://github.com/RIVER233/zotero-live-mcp` (tag `v0.2.0`) into a dedicated Python 3.11–3.13 virtual environment at `~/.zotero-live-mcp/venv` (outside my current workspace) with `.[pdf]`, run `zotero-live-mcp doctor` to inspect my Zotero library and linked attachments, register it in Codex with `zotero-live-mcp setup codex`, and report the available read-only tools. Keep it 100% local (do not configure Zotero Web API credentials).

### Option B · One-line terminal install

**Linux / macOS / WSL:**

```bash
git clone --depth 1 --branch v0.2.0 https://github.com/RIVER233/zotero-live-mcp.git ~/.zotero-live-mcp/src && bash ~/.zotero-live-mcp/src/scripts/install_codex.sh
```

**Windows PowerShell:**

```powershell
git clone --depth 1 --branch v0.2.0 https://github.com/RIVER233/zotero-live-mcp.git "$HOME\.zotero-live-mcp\src"; & "$HOME\.zotero-live-mcp\src\scripts\install_codex.ps1"
```

### Option C · Manual / Release Wheel install

Download `zotero_live_mcp-0.2.0-py3-none-any.whl` and `SHA256SUMS.txt` from the [v0.2.0 Release](https://github.com/RIVER233/zotero-live-mcp/releases/tag/v0.2.0) (or install directly from Git):

```bash
python3 -m venv ~/.zotero-live-mcp/venv
~/.zotero-live-mcp/venv/bin/python -m pip install "zotero-live-mcp[pdf] @ git+https://github.com/RIVER233/zotero-live-mcp.git@v0.2.0"
~/.zotero-live-mcp/venv/bin/zotero-live-mcp doctor
~/.zotero-live-mcp/venv/bin/zotero-live-mcp setup codex --dry-run
~/.zotero-live-mcp/venv/bin/zotero-live-mcp setup codex
```

To remove it from Codex later (preserves comments and all other `[mcp_servers.*]` entries):

```bash
~/.zotero-live-mcp/venv/bin/zotero-live-mcp setup codex --remove
```

> **Tip (Zotero 7 Local API):** For fastest live search, enable **Zotero -> Settings -> Advanced -> Allow other applications on this computer to communicate with Zotero**. If Zotero is closed (or unreachable across WSL NAT), `zotero-live-mcp` automatically falls back to read-only SQLite (including lock-safe temp snapshots on WSL `/mnt/<drive>`).

---

## Why `zotero-live-mcp`?

- **Solves "outside the workspace / not in default path"**: Automatically discovers `extensions.zotero.dataDir` and `extensions.zotero.baseAttachmentPath` from Zotero's `prefs.js` (across Windows, macOS, Linux, and WSL reading Windows-side profiles) and resolves `storage:`, `attachments:` relative links, Windows drive paths, and POSIX paths.
- **3-tier automatic backend fallback**:
  1. **Zotero Local API** (`127.0.0.1:23119`, proxy-isolated) when Zotero Desktop is running with Local API enabled.
  2. **Zotero Web API** (optional — disabled unless you explicitly set `ZOTERO_API_KEY` and `ZOTERO_LIBRARY_ID`).
  3. **Read-only SQLite fallback** (`zotero.sqlite`, with lock-safe temp snapshot copy, `deletedItems` filtering, tag filtering, child note search, and `fulltextWords` offline PDF index lookup).
- **Token-efficient PDF reading**: `zotero_search_in_pdf` finds exact 1-based page numbers and context snippets first; `zotero_item_pages` reads bounded page windows with lossless intra-page `char_offset` continuation.
- **Honest failure classification**: Every read failure carries a machine-readable kind (`not_found`, `read_failed`, `permission_denied`, `dependency_missing`, `invalid_input`, `backend_unavailable`) with actionable hints — never disguised as an empty search result.
- **Optional WarpBeam bridge (`1 + 1 > 2`)**: Export any Zotero collection, tag, or selection as strict WarpBeam `source/1` events + content-addressed objects + revision tracking, with zero code coupling. See [Using with WarpBeam](docs/with-warpbeam.md).

---

## MCP Tools (10 Read-Only Tools)

| Tool | Purpose |
| :--- | :--- |
| `zotero_search_items` | Search top-level bibliographic items (`titleCreatorYear` or `everything` + tag filters) |
| `zotero_item_metadata` | Full bibliographic metadata, PDF page count, `zotero://select/...` & `zotero://open-pdf/...` URIs, and missing-path diagnostics |
| `zotero_search_in_pdf` | Grep/regex inside a single item's PDF to get exact 1-based page numbers, snippets, and jump calls |
| `zotero_item_pages` | Read bounded PDF page windows with exact `start_page` / `char_offset` continuation |
| `zotero_item_fulltext` | Read Zotero's full-text index or up to the first 20 PDF pages with provenance |
| `zotero_item_pdf_path` | Resolve local PDF path (stored or linked), file size, SHA-256 digest, attachment key, and deep link |
| `zotero_list_collections` | List all Zotero collections with item counts |
| `zotero_collection_items` | Browse top-level items inside a collection (by key or case-insensitive name) |
| `zotero_recent_items` | List recently added items (optional `since="YYYY-MM-DD"`) |
| `zotero_item_notes` | Read attached notes and PDF highlights/annotations with comments and page links |

---

## CLI (`zotero-query`)

Compact terminal queries for humans or shell workflows:

```bash
zotero-query find "solid-state electrolyte" -n 8
zotero-query find "cohesive zone" --fast --tag core
zotero-query new --since 2026-01-01
zotero-query show ABCD1234
zotero-query read ABCD1234 --grep "tortuosity"
zotero-query pdf ABCD1234 --json
zotero-query notes ABCD1234
zotero-query doctor
```

---

## Configuration & Data Boundaries

All configuration is optional when Zotero uses a standard profile (`prefs.js` is auto-discovered). Environment variables always take precedence, and you may also place them in `~/.config/zotero-mcp/env` (never scans `.env` in your current working directory):

| Variable | Default / Fallback | Purpose |
| :--- | :--- | :--- |
| `ZOTERO_STORAGE_DIR` (or `ZOTERO_DATA_DIR`) | Auto from `prefs.js` → `~/Zotero` | Directory containing `zotero.sqlite` and `storage/` |
| `ZOTERO_ATTACHMENT_BASE_DIR` | Auto from `prefs.js` (`baseAttachmentPath`) | Root directory for `attachments:...` relative linked PDFs |
| `ZOTERO_PROFILE_DIR` | Auto OS profile search | Explicit Zotero profile directory containing `prefs.js` |
| `ZOTERO_LOCAL_API_BASE` | `http://127.0.0.1:23119` | Zotero Local API URL |
| `ZOTERO_BIB` | Unset | Optional `.bib` path for offline citekey fallback in `zotero-query` |
| `ZOTERO_API_KEY` / `ZOTERO_LIBRARY_ID` | Unset (local-only) | Optional Zotero Web API fallback; leave unset for 100% local execution |

**Privacy & safety**: Strictly read-only. Local API uses `httpx.Client(trust_env=False)` so system proxies never intercept loopback traffic. Returned paths and excerpts are private local data — only expose this MCP server to trusted local clients.

---

## Verification

The test suite generates synthetic PDFs and synthetic Zotero SQLite databases at runtime — zero network access, zero private papers committed:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install ".[test]"
.venv/bin/python -m pytest -q tests
```

## License & Attribution

Licensed under the [MIT License](LICENSE). Adapted from [kujenga/zotero-mcp](https://github.com/kujenga/zotero-mcp) (MIT); see [NOTICE.md](NOTICE.md) and [LICENSE.upstream](LICENSE.upstream).
