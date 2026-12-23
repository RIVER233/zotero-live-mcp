#!/usr/bin/env bash
# One-click installer for zotero-live-mcp + Codex (Linux / macOS / WSL).
# Usage:
#   ./scripts/install_codex.sh                  # install from local checkout or GitHub tag
#   ./scripts/install_codex.sh --dry-run        # preview Codex config.toml change without writing
#   ./scripts/install_codex.sh --ref v0.2.1     # install a specific Git tag/branch
#   ./scripts/install_codex.sh --wheel file.whl # install from a downloaded release wheel
set -euo pipefail

REPO_URL="${ZOTERO_LIVE_MCP_REPO:-https://github.com/RIVER233/zotero-live-mcp.git}"
REF="${ZOTERO_LIVE_MCP_REF:-v0.2.1}"
INSTALL_HOME="${ZOTERO_LIVE_MCP_HOME:-$HOME/.zotero-live-mcp}"
WHEEL_PATH=""
DRY_RUN=0
SERVER_NAME="zotero-live"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref) REF="$2"; shift 2 ;;
    --home) INSTALL_HOME="$2"; shift 2 ;;
    --wheel) WHEEL_PATH="$2"; shift 2 ;;
    --name) SERVER_NAME="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      sed -n '2,8p' "$0"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

PYTHON_BIN="${PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Error: python3 (3.11-3.13) is required." >&2
  exit 1
fi

VENV_DIR="$INSTALL_HOME/venv"
mkdir -p "$INSTALL_HOME"
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

VENV_PY="$VENV_DIR/bin/python"
"$VENV_PY" -m pip install --upgrade pip >/dev/null

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCAL_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ -n "$WHEEL_PATH" ]]; then
  "$VENV_PY" -m pip install "${WHEEL_PATH}[pdf]"
elif [[ -f "$LOCAL_ROOT/pyproject.toml" ]] && grep -q 'name = "zotero-live-mcp"' "$LOCAL_ROOT/pyproject.toml"; then
  "$VENV_PY" -m pip install "${LOCAL_ROOT}[pdf]"
else
  "$VENV_PY" -m pip install "zotero-live-mcp[pdf] @ git+${REPO_URL}@${REF}"
fi

CLI="$VENV_DIR/bin/zotero-live-mcp"
echo ""
"$CLI" doctor || true

echo ""
SETUP_ARGS=(setup codex --name "$SERVER_NAME")
if [[ "$DRY_RUN" -eq 1 ]]; then
  SETUP_ARGS+=(--dry-run)
fi
"$CLI" "${SETUP_ARGS[@]}"

if [[ "$DRY_RUN" -eq 0 ]]; then
  echo ""
  echo "Done. Reload Codex and ask it to list your Zotero collections or search a paper."
fi
