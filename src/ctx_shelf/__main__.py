"""CLI entrypoint for ctx-shelf MCP server."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from ctx_shelf import __version__
from ctx_shelf.mcp_server import MCPServer
from ctx_shelf.store import DEFAULT_MAX_SOURCES, ShelfStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ctx-shelf",
        description="Zero-dependency local MCP server for off-context output shelving (SQLite FTS5).",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to SQLite database (default: $CTX_SHELF_DB or ~/.local/share/ctx-shelf/store.db).",
    )
    parser.add_argument(
        "--ttl-hours",
        type=float,
        default=None,
        help="Auto-prune sources older than this many hours (default: $CTX_SHELF_TTL_HOURS or 24).",
    )
    parser.add_argument(
        "--max-sources",
        type=int,
        default=DEFAULT_MAX_SOURCES,
        help=f"Maximum stored sources before oldest are pruned (default: {DEFAULT_MAX_SOURCES}).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"ctx-shelf {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with ShelfStore(
            db_path=args.db,
            ttl_hours=args.ttl_hours,
            max_sources=args.max_sources,
        ) as store:
            server = MCPServer(store)
            server.serve_stdio()
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"ctx-shelf fatal error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
