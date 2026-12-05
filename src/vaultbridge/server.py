"""MCP stdio JSON-RPC 2.0 server for VaultBridge Core.

Implements newline-delimited JSON (and optional Content-Length framing) over stdio
using only the Python standard library. Never writes logs to stdout.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from .indexer import PathAccessError, VaultIndex

SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

# Standard JSON-RPC 2.0 error codes
ERR_PARSE_ERROR = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL_ERROR = -32603

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "vb_brief",
        "description": (
            "Return a compact, high-signal briefing of the vault (note/link/tag counts, "
            "top folders, top tags, entry/MOC notes, recent notes, and optional topic matches)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "Optional topic or keyword to focus the briefing on.",
                },
                "max_notes": {
                    "type": "integer",
                    "description": "Maximum notes per section (1-25, default 8).",
                    "minimum": 1,
                    "maximum": 25,
                    "default": 8,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "vb_search",
        "description": (
            "Full-text SQLite FTS5 search across Markdown notes with BM25 ranking. "
            "Supports English, Chinese (CJK), and mixed queries with optional tag or folder filtering."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query (English, Chinese, or mixed keywords/phrases).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum results to return (1-50, default 10).",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                },
                "tag": {
                    "type": "string",
                    "description": "Optional tag filter (with or without leading '#').",
                },
                "path_prefix": {
                    "type": "string",
                    "description": "Optional relative folder/path prefix filter (e.g. 'projects/').",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vb_get",
        "description": (
            "Read a single Markdown note by vault-relative path, returning frontmatter, "
            "headings, WikiLinks, tags, and content. Supports heading or line-range slicing "
            "with strict path-traversal and sensitive-file protection."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Vault-relative POSIX path to the Markdown note (e.g. 'notes/arch.md').",
                },
                "heading": {
                    "type": "string",
                    "description": "Optional heading text or slug to read only that section.",
                },
                "start_line": {
                    "type": "integer",
                    "description": "Optional 1-based start line.",
                    "minimum": 1,
                },
                "end_line": {
                    "type": "integer",
                    "description": "Optional 1-based inclusive end line.",
                    "minimum": 1,
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Maximum characters to return (200-100000, default 20000).",
                    "minimum": 200,
                    "maximum": 100000,
                    "default": 20000,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vb_related",
        "description": (
            "Discover connected notes for a given vault-relative note path: outgoing WikiLinks, "
            "incoming backlinks, shared-tag notes, same-folder peers, and ranked recommendations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Vault-relative POSIX path to the Markdown note.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum related notes to return (1-50, default 10).",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vb_status",
        "description": (
            "Check vault and SQLite FTS5 index health, note/link/tag counts, and staleness. "
            "Optionally triggers an incremental re-index when reindex=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "check_stale": {
                    "type": "boolean",
                    "description": "Scan vault for new, modified, or deleted files (default true).",
                    "default": True,
                },
                "reindex": {
                    "type": "boolean",
                    "description": "Run an incremental index before returning status (default false).",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
]


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any, code: int, message: str, data: Any | None = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_text_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


class VaultBridgeServer:
    """MCP JSON-RPC 2.0 server backed by a local `VaultIndex`."""

    def __init__(
        self,
        vault_root: str | Path,
        db_path: str | Path | None = None,
        auto_index: bool = True,
    ) -> None:
        self.index = VaultIndex(vault_root=vault_root, db_path=db_path)
        self.auto_index = auto_index
        self.initialized = False

    def _maybe_auto_index(self) -> None:
        if self.auto_index and self.index.vault_root.is_dir():
            self.index.index(force=False)

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        """Process a single decoded JSON-RPC 2.0 message.

        Returns a response dict for requests, or `None` for notifications.
        """
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, ERR_INVALID_REQUEST, "Request must be a JSON object.")

        req_id = msg.get("id")
        is_notification = "id" not in msg
        method = msg.get("method")

        if msg.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
            if is_notification:
                return None
            return _jsonrpc_error(
                req_id, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request envelope."
            )

        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if is_notification:
                return None
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "Params must be a JSON object.")

        # Notifications (no response required)
        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method.startswith("notifications/"):
            return None

        # Requests
        try:
            if method == "initialize":
                return _jsonrpc_result(req_id, self._handle_initialize(params))
            if method == "ping":
                return _jsonrpc_result(req_id, {})
            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})
            if method == "tools/call":
                return self._handle_tools_call(req_id, params)
            if is_notification:
                return None
            return _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")
        except Exception as exc:  # pragma: no cover - defensive catch-all
            if is_notification:
                return None
            return _jsonrpc_error(req_id, ERR_INTERNAL_ERROR, f"Internal server error: {exc}")

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        client_version = params.get("protocolVersion")
        if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS:
            negotiated = client_version
        else:
            negotiated = DEFAULT_PROTOCOL_VERSION

        self._maybe_auto_index()
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": "vaultbridge-mcp",
                "version": __version__,
            },
            "instructions": (
                "VaultBridge MCP provides read-only local access to a Markdown/Obsidian vault. "
                "Start with vb_brief for high-level orientation, vb_search for FTS5 retrieval, "
                "vb_get to read verified note contents, and vb_related for WikiLink/tag graph traversal."
            ),
        }

    def _handle_tools_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or not name:
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "Tool 'name' must be a string.")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(
                req_id, ERR_INVALID_PARAMS, "Tool 'arguments' must be a JSON object."
            )

        handlers = {
            "vb_brief": self._tool_brief,
            "vb_search": self._tool_search,
            "vb_get": self._tool_get,
            "vb_related": self._tool_related,
            "vb_status": self._tool_status,
        }
        handler = handlers.get(name)
        if handler is None:
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, f"Unknown tool: {name}")

        try:
            payload = handler(arguments)
            return _jsonrpc_result(req_id, _tool_text_result(payload, is_error=False))
        except (PathAccessError, FileNotFoundError, KeyError, ValueError, TypeError) as exc:
            return _jsonrpc_result(
                req_id,
                _tool_text_result(
                    {"error": type(exc).__name__, "message": str(exc)},
                    is_error=True,
                ),
            )

    def _tool_brief(self, args: dict[str, Any]) -> dict[str, Any]:
        topic = args.get("topic")
        if topic is not None and not isinstance(topic, str):
            raise ValueError("'topic' must be a string.")
        max_notes = int(args.get("max_notes", 8))
        return self.index.brief(topic=topic, max_notes=max_notes)

    def _tool_search(self, args: dict[str, Any]) -> dict[str, Any]:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("'query' must be a non-empty string.")
        limit = int(args.get("limit", 10))
        tag = args.get("tag")
        if tag is not None and not isinstance(tag, str):
            raise ValueError("'tag' must be a string.")
        path_prefix = args.get("path_prefix")
        if path_prefix is not None and not isinstance(path_prefix, str):
            raise ValueError("'path_prefix' must be a string.")
        hits = self.index.search(
            query=query,
            limit=limit,
            tag=tag,
            path_prefix=path_prefix,
        )
        return {
            "query": query,
            "count": len(hits),
            "results": hits,
        }

    def _tool_get(self, args: dict[str, Any]) -> dict[str, Any]:
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("'path' must be a non-empty vault-relative string.")
        heading = args.get("heading")
        if heading is not None and not isinstance(heading, str):
            raise ValueError("'heading' must be a string.")
        start_line = args.get("start_line")
        end_line = args.get("end_line")
        max_chars = int(args.get("max_chars", 20000))
        return self.index.get_note(
            path=path,
            heading=heading,
            start_line=int(start_line) if start_line is not None else None,
            end_line=int(end_line) if end_line is not None else None,
            max_chars=max_chars,
        )

    def _tool_related(self, args: dict[str, Any]) -> dict[str, Any]:
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("'path' must be a non-empty vault-relative string.")
        limit = int(args.get("limit", 10))
        return self.index.related(path=path, limit=limit)

    def _tool_status(self, args: dict[str, Any]) -> dict[str, Any]:
        check_stale = bool(args.get("check_stale", True))
        reindex = bool(args.get("reindex", False))
        reindex_stats = None
        if reindex:
            reindex_stats = self.index.index(force=False).to_dict()
        status_data = self.index.status(check_stale=check_stale)
        status_data["server_version"] = __version__
        if reindex_stats is not None:
            status_data["reindex"] = reindex_stats
        return status_data

    def run_stdio(
        self,
        in_stream: BinaryIO | None = None,
        out_stream: BinaryIO | None = None,
    ) -> None:
        """Run the MCP JSON-RPC 2.0 loop over stdio until EOF.

        Supports both newline-delimited JSON (MCP standard) and Content-Length framing.
        """
        reader = in_stream if in_stream is not None else sys.stdin.buffer
        writer = out_stream if out_stream is not None else sys.stdout.buffer

        while True:
            raw_line = reader.readline()
            if not raw_line:
                break

            stripped = raw_line.strip()
            if not stripped:
                continue

            use_content_length = False
            payload_bytes: bytes

            if stripped.lower().startswith(b"content-length:"):
                use_content_length = True
                try:
                    content_length = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    self._write_response(
                        writer,
                        _jsonrpc_error(None, ERR_PARSE_ERROR, "Invalid Content-Length header."),
                        framed=True,
                    )
                    continue

                # Consume remaining headers until blank line
                while True:
                    hdr = reader.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                payload_bytes = reader.read(content_length)
                if not payload_bytes:
                    break
            else:
                payload_bytes = stripped

            try:
                decoded = json.loads(payload_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._write_response(
                    writer,
                    _jsonrpc_error(None, ERR_PARSE_ERROR, f"Parse error: {exc}"),
                    framed=use_content_length,
                )
                continue

            response = self.handle_message(decoded)
            if response is not None:
                self._write_response(writer, response, framed=use_content_length)

    @staticmethod
    def _write_response(writer: BinaryIO, payload: dict[str, Any], framed: bool = False) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if framed:
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            writer.write(header + encoded)
        else:
            writer.write(encoded + b"\n")
        writer.flush()
