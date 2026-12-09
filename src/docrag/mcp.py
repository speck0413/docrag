"""Thin stdio JSON-RPC 2.0 MCP server for docrag (zero extra dependencies).

Exposes read-only tools: ls, find, grep, read, stat, image (returns MCP image content), sources.
Never exposes upload. Exposes `search` ONLY when a LanceDB index is present at runtime.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Callable


def _tools_list(has_lancedb: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "ls",
            "description": "List directories and files in the documentation store.",
            "inputSchema": {
                "type": "object",
                "properties": {"subdirs": {"type": "array", "items": {"type": "string"}}},
            },
        },
        {
            "name": "sources",
            "description": "List indexed vendor/tool/version corpora across configured sources.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "find",
            "description": "Find files by path, title, or heading substrings.",
            "inputSchema": {
                "type": "object",
                "properties": {"queries": {"type": "array", "items": {"type": "string"}}},
                "required": ["queries"],
            },
        },
        {
            "name": "stat",
            "description": "Show provenance metadata (raw_path, raw_sha256, version, is_latest, all versions, lines) for 1+ paths.",
            "inputSchema": {
                "type": "object",
                "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
                "required": ["paths"],
            },
        },
        {
            "name": "grep",
            "description": "Regex grep across documentation (targets latest by default; supports --version/--all-versions, -l, -c, -C, case_sensitive). Unlimited output with summary header and figure paths.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "patterns": {"type": "array", "items": {"type": "string"}},
                    "subdir": {"type": "string"},
                    "vendor": {"type": "string"},
                    "tool": {"type": "string"},
                    "versions": {"type": "array", "items": {"type": "string"}},
                    "all_versions": {"type": "boolean"},
                    "case_sensitive": {"type": "boolean"},
                    "files_only": {"type": "boolean"},
                    "count_only": {"type": "boolean"},
                    "context": {"type": "integer"},
                },
                "required": ["patterns"],
            },
        },
        {
            "name": "read",
            "description": "Read 1+ files or line ranges (e.g. 'path:120-180' or 'path').",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "specs": {"type": "array", "items": {"type": "string"}},
                    "start": {"type": "integer"},
                    "end": {"type": "integer"},
                },
                "required": ["specs"],
            },
        },
        {
            "name": "image",
            "description": "Return raw figure PNG(s) as MCP image content for direct visual inspection.",
            "inputSchema": {
                "type": "object",
                "properties": {"images": {"type": "array", "items": {"type": "string"}}},
                "required": ["images"],
            },
        },
    ]
    if has_lancedb:
        tools.append({
            "name": "search",
            "description": "Optional hybrid semantic + keyword search across LanceDB indices (RRF-merged across sources).",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                "required": ["query"],
            },
        })
    return tools


def run_stdio_mcp(
    *,
    has_lancedb: bool,
    call_tool: Callable[[str, dict[str, Any]], list[dict[str, Any]]],
    version: str = "0.3.0",
) -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {e}"}}) + "\n")
            sys.stdout.flush()
            continue

        if "id" not in req:
            continue
        req_id = req["id"]
        method = req.get("method", "")

        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "docrag", "version": version},
                },
            }
        elif method == "ping":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        elif method == "tools/list":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tools_list(has_lancedb)}}
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name", "")
            args = params.get("arguments") or {}
            try:
                content = call_tool(name, args)
                resp = {"jsonrpc": "2.0", "id": req_id, "result": {"content": content, "isError": False}}
            except Exception as e:
                resp = {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": str(e)}], "isError": True}}
        else:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"method not found: {method}"}}

        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    return 0
