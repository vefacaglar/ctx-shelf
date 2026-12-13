"""Minimal MCP stdio JSON-RPC 2.0 server exposing the 4 ctx-shelf tools."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from ctx_shelf import __version__
from ctx_shelf.runner import DEFAULT_MAX_CHARS, DEFAULT_TIMEOUT_S, run_captured
from ctx_shelf.store import DEFAULT_MAX_FILE_MB, DEFAULT_SLICE_MAX_CHARS, ShelfStore

DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "run_captured",
        "description": (
            "Run a shell command, store full stdout/stderr in local FTS5 shelf, "
            "and return a compact summary + source_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to execute."},
                "cwd": {"type": "string", "description": "Optional working directory."},
                "query": {
                    "type": "string",
                    "description": "Optional query to filter output immediately.",
                },
                "timeout_s": {
                    "type": "number",
                    "description": "Timeout in seconds (default 120).",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Summary character cap (default 2500).",
                },
                "label": {"type": "string", "description": "Optional short label."},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "index_file",
        "description": (
            "Index a local text file into the shelf and return source_id, "
            "line count, and structural outline."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to a local text file."},
                "label": {"type": "string", "description": "Optional short label."},
                "max_file_mb": {
                    "type": "number",
                    "description": "Max file size in MB (default 20).",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_output",
        "description": (
            "Search stored command outputs or indexed files via FTS5 BM25 "
            "with exact-substring fallback."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query or symbol/path."},
                "source_id": {
                    "type": "string",
                    "description": "Optional source_id (e.g. s1) to scope search.",
                },
                "limit": {"type": "integer", "description": "Max hits (default 8)."},
                "context_lines": {
                    "type": "integer",
                    "description": "Lines of context around each hit (default 1).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_slice",
        "description": "Read exact 1-based line-numbered lines from a stored source.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "Stored source_id (e.g. s1)."},
                "start_line": {
                    "type": "integer",
                    "description": "1-based start line number.",
                },
                "end_line": {
                    "type": "integer",
                    "description": "Optional 1-based inclusive end line.",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Character cap (default 6000).",
                },
            },
            "required": ["source_id", "start_line"],
            "additionalProperties": False,
        },
    },
]


def _require_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Missing or invalid string parameter: {key}")
    return val


def _optional_str(args: dict[str, Any], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"Parameter {key} must be a string")
    return val


def _optional_int(args: dict[str, Any], key: str, default: int | None) -> int | None:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Parameter {key} must be an integer")
    return int(val)


def _optional_float(args: dict[str, Any], key: str, default: float) -> float:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Parameter {key} must be a number")
    return float(val)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


class MCPServer:
    """Newline-delimited stdio JSON-RPC 2.0 MCP server."""

    def __init__(self, store: ShelfStore) -> None:
        self.store = store

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "run_captured":
                res = run_captured(
                    store=self.store,
                    command=_require_str(arguments, "command"),
                    cwd=_optional_str(arguments, "cwd"),
                    query=_optional_str(arguments, "query"),
                    timeout_s=_optional_float(arguments, "timeout_s", DEFAULT_TIMEOUT_S),
                    max_chars=_optional_int(arguments, "max_chars", DEFAULT_MAX_CHARS)
                    or DEFAULT_MAX_CHARS,
                    label=_optional_str(arguments, "label"),
                )
                text = res["summary"]
            elif name == "index_file":
                res = self.store.index_file(
                    path=_require_str(arguments, "path"),
                    label=_optional_str(arguments, "label"),
                    max_file_mb=_optional_float(arguments, "max_file_mb", DEFAULT_MAX_FILE_MB),
                )
                text = res["summary"]
            elif name == "search_output":
                res = self.store.search(
                    query=_require_str(arguments, "query"),
                    source_id=_optional_str(arguments, "source_id"),
                    limit=_optional_int(arguments, "limit", 8) or 8,
                    context_lines=_optional_int(arguments, "context_lines", 1)
                    if arguments.get("context_lines") is not None
                    else 1,
                )
                text = res["text"]
            elif name == "read_slice":
                start_line = _optional_int(arguments, "start_line", None)
                if start_line is None:
                    raise ValueError("Missing or invalid integer parameter: start_line")
                res = self.store.read_slice(
                    source_id=_require_str(arguments, "source_id"),
                    start_line=start_line,
                    end_line=_optional_int(arguments, "end_line", None),
                    max_chars=_optional_int(arguments, "max_chars", DEFAULT_SLICE_MAX_CHARS)
                    or DEFAULT_SLICE_MAX_CHARS,
                )
                text = res["text"]
            else:
                return {
                    "content": [{"type": "text", "text": f"Error: unknown tool {name!r}"}],
                    "isError": True,
                }
            return {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            }
        except (ValueError, KeyError, FileNotFoundError, OSError) as exc:
            return {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            }

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Process one decoded JSON-RPC message; return response dict or None for notifications."""
        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params")

        # Notifications have no "id" and must never produce a JSON-RPC response.
        if not has_id:
            return None

        if not isinstance(method, str):
            return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")
        params_dict: dict[str, Any] = params or {}

        if method == "initialize":
            client_version = params_dict.get("protocolVersion")
            if isinstance(client_version, str) and client_version.strip():
                negotiated = client_version.strip()
            else:
                negotiated = DEFAULT_PROTOCOL_VERSION
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ctx-shelf", "version": __version__},
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": TOOLS})

        if method == "tools/call":
            tool_name = params_dict.get("name")
            arguments = params_dict.get("arguments", {})
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params: arguments must be an object")
            return _jsonrpc_result(req_id, self._call_tool(tool_name, arguments))

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def serve_stdio(
        self,
        in_stream: TextIO | None = None,
        out_stream: TextIO | None = None,
    ) -> None:
        """Serve newline-delimited JSON-RPC 2.0 messages over stdio until EOF."""
        reader = sys.stdin if in_stream is None else in_stream
        writer = sys.stdout if out_stream is None else out_stream

        for raw_line in reader:
            line = raw_line.strip()
            if not line:
                continue

            try:
                decoded = json.loads(line)
            except json.JSONDecodeError as exc:
                self._write(writer, _jsonrpc_error(None, -32700, f"Parse error: {exc.msg}"))
                continue

            if not isinstance(decoded, dict):
                self._write(writer, _jsonrpc_error(None, -32600, "Invalid Request: expected object"))
                continue

            try:
                response = self.handle_message(decoded)
            except Exception as exc:  # pragma: no cover - defensive guard
                print(f"ctx-shelf internal error: {exc}", file=sys.stderr, flush=True)
                if "id" in decoded:
                    response = _jsonrpc_error(decoded.get("id"), -32603, "Internal error")
                else:
                    response = None

            if response is not None:
                self._write(writer, response)

    @staticmethod
    def _write(writer: TextIO, payload: dict[str, Any]) -> None:
        writer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        writer.flush()
