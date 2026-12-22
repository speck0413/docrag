//! Stdio JSON-RPC 2.0 MCP server built into the `docrag` binary.
//! Read-only tools: ls, sources, find, stat, grep, read, image (returns MCP image content),
//! plus `search` for indexed local stores or configured remote sources. Never exposes ingest.

use serde_json::{json, Value};
use std::io::{self, BufRead, Write};

pub const MAX_IMAGES: usize = 8;

pub trait McpBackend {
    fn has_originals(&self) -> bool;
    fn has_search(&self) -> bool;
    fn call_tool(&self, name: &str, args: &Value) -> Result<Vec<Value>, String>;
}

fn schemas(search: bool, originals: bool) -> Vec<Value> {
    let mut tools = vec![
        json!({
            "name": "ls",
            "description": "List files and folders.",
            "inputSchema": {"additionalProperties": false,
                "type": "object",
                "properties": {}
            }
        }),
        json!({
            "name": "sources",
            "description": "Counts by vendor/tool/version.",
            "inputSchema": {"additionalProperties": false,"type": "object", "properties": {}}
        }),
        json!({
            "name": "find",
            "description": "Find paths by distinctive ID alone.",
            "inputSchema": {"additionalProperties": false,
                "type": "object",
                "properties": {"queries": {"type": "array", "minItems": 1, "items": {"type": "string"}}},
                "required": ["queries"]
            }
        }),
        json!({
            "name": "stat",
            "description": "Originals, hashes, lines, versions.",
            "inputSchema": {"additionalProperties": false,
                "type": "object",
                "properties": {"paths": {"type": "array", "minItems": 1, "items": {"type": "string"}}},
                "required": ["paths"]
            }
        }),
        json!({
            "name": "grep",
            "description": r#"Batch regexes {"patterns":["a|b","c"],"paths":"full/path"}. :line: hit, -line- context. Open linked drawings directly."#,
            "inputSchema": {"additionalProperties": false,
                "type": "object",
                "properties": {
                    "patterns": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "versions": {"type": "array", "items": {"type": "string"}},
                    "all_versions": {"type": "boolean"},
                    "ignore_case": {"type": "boolean"},
                    "files_only": {"type": "boolean"},
                    "count_only": {"type": "boolean"},
                    "full": {"type":"boolean"},
                    "context": {"type": "integer", "minimum": 0}
                },
                "required": ["patterns"]
            }
        }),
        json!({
            "name": "read",
            "description": "Batch path:12-20 or path:42. Cite lines stating value and unit.",
            "inputSchema": {"additionalProperties": false,
                "type": "object",
                "properties": {
                    "specs": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "start": {"type": "integer", "minimum": 0},
                    "end": {"type": "integer", "minimum": 0}
                },
                "required": ["specs"]
            }
        }),
        json!({
            "name": "image",
            "description": format!("Inspect PNGs (max {MAX_IMAGES}, {} MiB total). Cite PNG paths.", crate::store::IMAGE_MIB),
            "inputSchema": {"additionalProperties": false,
                "type": "object",
                "properties": {"images": {"type": "array", "minItems": 1, "items": {"type": "string"}}},
                "required": ["images"]
            }
        }),
    ];
    if search {
        tools.push(json!({
            "name": "search",
            "description": "Fallback after grep. Index checked on use.",
            "inputSchema": {"additionalProperties": false,
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 0},
                    "versions": {"type": "array", "items": {"type": "string"}},
                    "all_versions": {"type": "boolean"}
                },
                "required": ["query"]
            }
        }));
    }
    if originals {
        tools.push(json!({"name":"original","description":"Unreadable image fallback. Markdown path to PDF page or file (1 MiB).",
            "inputSchema":{"additionalProperties":false,"type":"object","required":["path"],
                "properties":{"path":{"type":"string"},"page":{"type":"integer","minimum":1}}}}));
    }
    for tool in &mut tools {
        let props = &mut tool["inputSchema"]["properties"];
        props["with_supplemental"] = json!({"type":"boolean"});
        props["unscoped"] = json!({"type":"boolean"});
        if matches!(tool["name"].as_str(), Some("ls" | "sources" | "find")) {
            tool["inputSchema"]["properties"]["versions"] = json!({"type":"array","items":{"type":"string"}});
            tool["inputSchema"]["properties"]["all_versions"] = json!({"type":"boolean"});
        }
        if matches!(
            tool["name"].as_str(),
            Some("ls" | "find" | "grep" | "sources" | "search")
        ) {
            tool["inputSchema"]["properties"]["paths"] = json!({
                "type":"string", "description":"Comma-separated: docs/a,notes::/internal"
            });
        }
    }
    tools
}

fn validate(name: &str, args: &Value) -> Result<(), String> {
    let tool = schemas(true, true)
        .into_iter()
        .find(|t| t["name"] == name)
        .ok_or_else(|| format!("Unknown tool {name}. Check tools/list."))?;
    let schema = &tool["inputSchema"];
    let fields = args.as_object().ok_or("Supply arguments as an object.")?;
    if let Some(required) = schema["required"].as_array() {
        for key in required.iter().filter_map(Value::as_str) {
            if !fields.contains_key(key) || args[key].as_array().is_some_and(Vec::is_empty) {
                return Err(format!("Supply {key} for {name}. Check tools/list."));
            }
        }
    }
    for (key, value) in fields {
        let valid = match schema["properties"][key]["type"].as_str() {
            Some("array") => value.as_array().is_some_and(|a| a.iter().all(Value::is_string)),
            Some("integer") => value.as_u64().is_some_and(|n| usize::try_from(n).is_ok()),
            Some("boolean") => value.is_boolean(),
            Some("string") => value.is_string(),
            _ => false,
        };
        if !valid {
            return Err(format!("Invalid argument {key} for {name}. Check tools/list."));
        }
    }
    Ok(())
}

pub fn run_stdio_mcp<B: McpBackend>(backend: &B) -> Result<(), String> {
    let stdin = io::stdin();
    let mut stdout = io::stdout();

    for line_res in stdin.lock().split(b'\n') {
        // Bytes, not text: a line that is not UTF-8 is that request's parse error, not the end of the server.
        let line = line_res.map_err(|e| e.to_string())?;
        let trimmed = line.trim_ascii();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_slice(trimmed) {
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
                let tools = schemas(backend.has_search(), backend.has_originals());
                json!({"jsonrpc": "2.0", "id": id, "result": {"tools": tools}})
            }
            "tools/call" => {
                let name = req["params"]["name"].as_str().unwrap_or("");
                let empty = json!({});
                let args = req["params"].get("arguments").filter(|a| !a.is_null()).unwrap_or(&empty);
                match validate(name, args).and_then(|_| backend.call_tool(name, args)) {
                    Ok(content) => {
                        json!({"jsonrpc": "2.0", "id": id, "result": {"content": content, "isError": false}})
                    }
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
