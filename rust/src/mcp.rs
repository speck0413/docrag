//! Stdio JSON-RPC 2.0 MCP server built into the `docrag` binary.
//! Read-only tools: ls, sources, find, stat, grep, read, image (returns MCP image content),
//! plus `search` only when a search index exists. Never exposes ingest.

use serde_json::{json, Value};
use std::io::{self, BufRead, Write};

pub trait McpBackend {
    fn has_search(&self) -> bool;
    fn call_tool(&self, name: &str, args: &Value) -> Result<Vec<Value>, String>;
}

pub fn run_stdio_mcp<B: McpBackend>(backend: &B) -> Result<(), String> {
    let stdin = io::stdin();
    let mut stdout = io::stdout();

    for line_res in stdin.lock().lines() {
        let line = line_res.map_err(|e| e.to_string())?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                let err = json!({"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": format!("parse error: {e}")}});
                writeln!(stdout, "{err}").map_err(|e| e.to_string())?;
                stdout.flush().map_err(|e| e.to_string())?;
                continue;
            }
        };

        let id = req.get("id").cloned();
        let method = req["method"].as_str().unwrap_or("");
        if id.is_none() {
            // JSON-RPC notification (e.g. notifications/initialized) — no response
            continue;
        }
        let id = id.unwrap();

        let resp = match method {
            "initialize" => json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "docrag", "version": env!("CARGO_PKG_VERSION")}
                }
            }),
            "ping" => json!({"jsonrpc": "2.0", "id": id, "result": {}}),
            "tools/list" => {
                let mut tools = vec![
                    json!({
                        "name": "ls",
                        "description": "List directories and files in the documentation store.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"subdirs": {"type": "array", "items": {"type": "string"}}}
                        }
                    }),
                    json!({
                        "name": "sources",
                        "description": "List indexed vendor/tool/version corpora across configured sources.",
                        "inputSchema": {"type": "object", "properties": {}}
                    }),
                    json!({
                        "name": "find",
                        "description": "Find files by path, title, or heading substrings.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"queries": {"type": "array", "items": {"type": "string"}}},
                            "required": ["queries"]
                        }
                    }),
                    json!({
                        "name": "stat",
                        "description": "Show provenance metadata (raw_path, raw_sha256, version, is_latest, all versions, lines) for 1+ paths.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
                            "required": ["paths"]
                        }
                    }),
                    json!({
                        "name": "grep",
                        "description": "Regex grep across the documentation (latest versions unless versions/all_versions is given). Starts with a match-count summary; hits near a figure carry its PNG path and caption.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "patterns": {"type": "array", "items": {"type": "string"}},
                                "subdir": {"type": "string"},
                                "vendor": {"type": "string"},
                                "tool": {"type": "string"},
                                "versions": {"type": "array", "items": {"type": "string"}},
                                "all_versions": {"type": "boolean"},
                                "ignore_case": {"type": "boolean"},
                                "files_only": {"type": "boolean"},
                                "count_only": {"type": "boolean"},
                                "context": {"type": "integer"}
                            },
                            "required": ["patterns"]
                        }
                    }),
                    json!({
                        "name": "read",
                        "description": "Read 1+ files or line ranges (e.g. 'path:120-180', 'path:42' or 'path').",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "specs": {"type": "array", "items": {"type": "string"}},
                                "start": {"type": "integer"},
                                "end": {"type": "integer"}
                            },
                            "required": ["specs"]
                        }
                    }),
                    json!({
                        "name": "image",
                        "description": "Return raw figure PNG(s) as MCP image content for direct visual inspection.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"images": {"type": "array", "items": {"type": "string"}}},
                            "required": ["images"]
                        }
                    }),
                ];
                if backend.has_search() {
                    tools.push(json!({
                        "name": "search",
                        "description": "Semantic search for passages by meaning when you don't know the exact words (latest versions unless versions/all_versions is given).",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string"},
                                "limit": {"type": "integer"},
                                "versions": {"type": "array", "items": {"type": "string"}},
                                "all_versions": {"type": "boolean"}
                            },
                            "required": ["query"]
                        }
                    }));
                }
                json!({"jsonrpc": "2.0", "id": id, "result": {"tools": tools}})
            }
            "tools/call" => {
                let name = req["params"]["name"].as_str().unwrap_or("");
                let args = &req["params"]["arguments"];
                match backend.call_tool(name, args) {
                    Ok(content) => json!({"jsonrpc": "2.0", "id": id, "result": {"content": content, "isError": false}}),
                    Err(e) => json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": {"content": [{"type": "text", "text": e}], "isError": true}
                    }),
                }
            }
            _ => json!({
                "jsonrpc": "2.0",
                "id": id,
                "error": {"code": -32601, "message": format!("method not found: {method}")}
            }),
        };

        writeln!(stdout, "{resp}").map_err(|e| e.to_string())?;
        stdout.flush().map_err(|e| e.to_string())?;
    }
    Ok(())
}
