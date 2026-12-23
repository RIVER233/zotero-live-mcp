"""Entry point for `zotero-live-mcp` (MCP server + doctor + setup + WarpBeam source/1 export)."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys

from .server import mcp


def _run_server(transport: str, debug: bool) -> int:
    if debug:
        logging.basicConfig(level=logging.DEBUG)
    if transport == "stdio":
        mcp.run("stdio")
    elif transport == "sse":
        mcp.run("sse")
    elif transport == "streamable-http":
        mcp.run("streamable-http")
    return 0


def _parse_env_pairs(pairs: list[str] | None) -> dict[str, str]:
    env: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"Expected KEY=VALUE for --env, got '{item}'.")
        k, v = item.split("=", 1)
        k = k.strip()
        if not k:
            raise ValueError(f"Empty env var name in '{item}'.")
        env[k] = v
    return env


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zotero-live-mcp",
        description=(
            "Local-first, read-only Zotero MCP server.\n"
            "Run with no subcommand to start the MCP server (default: stdio)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="Transport when launching the MCP server directly (default: stdio)",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="subcommand")

    srv = sub.add_parser("serve", help="Start the MCP server explicitly")
    srv.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
    )
    srv.add_argument("--debug", action="store_true")

    doc = sub.add_parser("doctor", help="Diagnose Zotero Local API, SQLite, linked paths, and PDF extractors")
    doc.add_argument("--json", action="store_true", help="Emit JSON report")

    setup = sub.add_parser("setup", help="Register zotero-live-mcp in an AI coding client")
    setup_sub = setup.add_subparsers(dest="client", required=True)
    codex = setup_sub.add_parser("codex", help="Register or remove zotero-live-mcp in Codex config.toml")
    codex.add_argument("--config", help="Path to Codex config.toml (default: $CODEX_HOME/config.toml or ~/.codex/config.toml)")
    codex.add_argument("--name", default="zotero-live", help="MCP server key under [mcp_servers.<name>]")
    codex.add_argument("--command", dest="server_command", help="Override MCP server command path")
    codex.add_argument("--env", action="append", help="Extra env var KEY=VALUE (repeatable)")
    codex.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk")
    codex.add_argument("--remove", action="store_true", help="Remove the server entry instead of adding it")
    codex.add_argument("--json", action="store_true", help="Emit JSON output")

    exp = sub.add_parser("export-source", help="Export selected Zotero PDFs as WarpBeam source/1 events")
    exp.add_argument("--out", required=True, help="Output directory for events/, objects/, manifest.json")
    exp.add_argument("--collection", help="Collection key or name")
    exp.add_argument("--tag", help="Tag filter (e.g. 'review' or 'a || b')")
    exp.add_argument("--query", help="Search query")
    exp.add_argument("--keys", help="Comma-separated item keys or citation keys")
    exp.add_argument("--limit", type=int, default=200)
    exp.add_argument("--source-id", default="zotero")
    exp.add_argument("--state", help="Optional revision-tracking state JSON path")
    exp.add_argument("--emit-withdrawals", action="store_true")
    exp.add_argument("--dry-run", action="store_true")
    exp.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.subcommand is None or args.subcommand == "serve":
        return _run_server(args.transport, args.debug)

    if args.subcommand == "doctor":
        from .ops import format_doctor_report, run_doctor

        report = run_doctor()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_doctor_report(report))
        return 0 if report["ok"] else 1

    if args.subcommand == "setup" and args.client == "codex":
        from .ops import setup_codex

        try:
            env = _parse_env_pairs(args.env) if args.env else None
            res = setup_codex(
                config_path=Path(args.config) if args.config else None,
                server_name=args.name,
                command=args.server_command,
                env=env,
                dry_run=args.dry_run,
                remove=args.remove,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        prefix = "[dry-run] " if res["dry_run"] else ""
        print(f"{prefix}{res['action']} [mcp_servers.{res['server_name']}] in {res['config_path']}")
        if res["snippet"]:
            print("\n" + res["snippet"].rstrip())
        return 0

    if args.subcommand == "export-source":
        from .query import cmd_export_source

        return cmd_export_source(args)

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
