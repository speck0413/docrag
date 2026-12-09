//! HTTP server over one local store (no auth or TLS: put it behind whatever your deployment uses).
//! Reads go straight to the store on disk, so ingests show up immediately.
//! `/v1/ingest` needs the server's own `allow_upload` and runs `docrag-ingest` on this machine.

use crate::engine::pct_decode;
use crate::handoff::{AddOpts, Ingester, Outcome};
use crate::search;
use crate::store::{self, GrepOpts};
use base64::Engine as _;
use serde_json::{json, Value};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

pub struct ServerCfg {
    pub md: PathBuf,
    pub raw: PathBuf,
    pub allow_upload: bool,
    pub search: bool,
    pub ingester: Ingester,
    pub max_upload_bytes: u64,
    pub pool: Pool,
}

/// At most N conversions at once (each is a Docling process with several GB of models); the rest queue in order.
pub struct Pool {
    state: Mutex<(usize, u64, u64)>, // (free slots, next ticket, now serving)
    cv: std::sync::Condvar,
}

pub struct Slot<'a>(&'a Pool);

impl Pool {
    pub fn new(n: usize) -> Self {
        Pool { state: Mutex::new((n.max(1), 0, 0)), cv: std::sync::Condvar::new() }
    }

    pub fn acquire(&self) -> Slot<'_> {
        let mut st = self.state.lock().unwrap();
        let ticket = st.1;
        st.1 += 1;
        while !(st.0 > 0 && st.2 == ticket) {
            st = self.cv.wait(st).unwrap();
        }
        st.0 -= 1;
        st.2 += 1;
        self.cv.notify_all();
        Slot(self)
    }
}

impl Drop for Slot<'_> {
    fn drop(&mut self) {
        self.0.state.lock().unwrap().0 += 1;
        self.0.cv.notify_all();
    }
}

static UPLOADS: AtomicU64 = AtomicU64::new(0);

fn respond(req: tiny_http::Request, code: u16, val: Value) {
    let resp = tiny_http::Response::from_string(val.to_string())
        .with_status_code(code)
        .with_header(tiny_http::Header::from_bytes("Content-Type", "application/json").unwrap());
    let _ = req.respond(resp);
}

fn str_list(v: &Value) -> Vec<String> {
    v.as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_default()
}

pub fn run(cfg: ServerCfg, host: &str, port: u16) -> Result<(), String> {
    fs_check(&cfg.md, cfg.allow_upload)?;
    let addr = format!("{host}:{port}");
    let server = tiny_http::Server::http(&addr).map_err(|e| format!("bind error: {e}"))?;
    println!("docrag listening on http://{addr}");
    let cfg = Arc::new(cfg);
    let embedder: Arc<Mutex<Option<search::Embedder>>> = Arc::new(Mutex::new(None));
    for req in server.incoming_requests() {
        let cfg = Arc::clone(&cfg);
        let embedder = Arc::clone(&embedder);
        std::thread::spawn(move || handle(req, &cfg, &embedder));
    }
    Ok(())
}

/// A read-only server needs an existing store; an ingest server creates it on start.
fn fs_check(md: &PathBuf, allow_upload: bool) -> Result<(), String> {
    if allow_upload {
        std::fs::create_dir_all(md).map_err(|e| format!("{}: {e}", md.display()))?;
    }
    if md.is_dir() { Ok(()) } else { Err(format!("store not found: {}", md.display())) }
}

fn handle(mut req: tiny_http::Request, cfg: &ServerCfg, embedder: &Mutex<Option<search::Embedder>>) {
    let url = req.url().to_string();
    let (path, query) = url.split_once('?').unwrap_or((&url, ""));
    let q = |key: &str| -> String {
        query
            .split('&')
            .filter_map(|kv| kv.split_once('='))
            .find(|(k, _)| *k == key)
            .map(|(_, v)| pct_decode(v))
            .unwrap_or_default()
    };
    let method = req.method().as_str().to_string();
    // base64 grows a file by 4/3; allow 1 MB for the JSON around it.
    let body_limit = cfg.max_upload_bytes / 3 * 4 + 1024 * 1024;
    if method == "POST" && req.body_length().is_some_and(|n| n as u64 > body_limit) {
        let mb = cfg.max_upload_bytes / 1024 / 1024;
        return respond(req, 413, json!({"error": format!("upload is larger than this server accepts ({mb} MB)")}));
    }
    let body: Value = if method == "POST" {
        let mut s = String::new();
        let _ = req.as_reader().read_to_string(&mut s);
        serde_json::from_str(&s).unwrap_or(json!({}))
    } else {
        json!({})
    };
    let md = &cfg.md;
    match (method.as_str(), path) {
        ("GET", "/v1/health") => respond(
            req,
            200,
            json!({"ok": true, "ingest": cfg.allow_upload && cfg.ingester.available(), "search": cfg.search && search::has_index(md)}),
        ),
        ("GET", "/v1/ls") => match store::local_ls(md, &q("subdir")) {
            Ok(e) => respond(req, 200, json!({"entries": e})),
            Err(_) => respond(req, 200, json!({"entries": []})),
        },
        ("GET", "/v1/find") => respond(req, 200, json!({"items": store::local_find(md, &q("q"))})),
        ("GET", "/v1/sources") => respond(req, 200, json!({"sources": store::local_sources(md)})),
        ("GET", "/v1/read") => {
            let s = q("start").parse().unwrap_or(1);
            let e = q("end").parse().unwrap_or(0);
            respond(req, 200, store::local_read(md, &q("path"), s, e))
        }
        ("GET", "/v1/image") => match store::safe_join(md, &q("path")).and_then(|p| std::fs::read(p).map_err(|e| e.to_string())) {
            Ok(bytes) => {
                let resp = tiny_http::Response::from_data(bytes)
                    .with_header(tiny_http::Header::from_bytes("Content-Type", "image/png").unwrap());
                let _ = req.respond(resp);
            }
            Err(e) => respond(req, 404, json!({"error": e})),
        },
        ("POST", "/v1/stat") => {
            let items: Vec<Value> = str_list(&body["paths"]).iter().map(|p| store::local_stat(md, p)).collect();
            respond(req, 200, json!({"items": items}))
        }
        ("POST", "/v1/grep") => {
            let versions = str_list(&body["versions"]);
            let o = GrepOpts {
                subdir: body["subdir"].as_str().unwrap_or(""),
                vendor: body["vendor"].as_str(),
                tool: body["tool"].as_str(),
                versions: &versions,
                all_versions: body["all_versions"].as_bool().unwrap_or(false),
                ignore_case: body["ignore_case"].as_bool().unwrap_or(false),
                files_only: body["files_only"].as_bool().unwrap_or(false),
                count_only: body["count_only"].as_bool().unwrap_or(false),
                context: body["context"].as_u64().unwrap_or(0) as usize,
            };
            match store::local_grep(md, body["pattern"].as_str().unwrap_or(""), &o) {
                Ok(m) => respond(req, 200, json!({"matches": m})),
                Err(e) => respond(req, 400, json!({"error": e})),
            }
        }
        ("POST", "/v1/search") => {
            if !cfg.search || !search::has_index(md) {
                return respond(req, 404, json!({"error": "not found"}));
            }
            let versions = str_list(&body["versions"]);
            let opts = search::SearchOpts {
                limit: body["limit"].as_u64().unwrap_or(10) as usize,
                versions: &versions,
                all_versions: body["all_versions"].as_bool().unwrap_or(false),
            };
            let qv = {
                let mut guard = embedder.lock().unwrap();
                if guard.is_none() {
                    match search::Embedder::load() {
                        Ok(e) => *guard = Some(e),
                        Err(e) => return respond(req, 500, json!({"error": e})),
                    }
                }
                guard.as_mut().unwrap().embed(&[body["query"].as_str().unwrap_or("").to_string()])
            };
            match qv {
                Ok(mut v) => respond(req, 200, json!({"hits": search::local_search(md, &v.pop().unwrap_or_default(), &opts)})),
                Err(e) => respond(req, 500, json!({"error": e})),
            }
        }
        ("POST", "/v1/ingest") => {
            if !cfg.allow_upload {
                return respond(req, 403, json!({"error": "ingest is disabled on this server (allow_upload = false)"}));
            }
            if !cfg.ingester.available() {
                return respond(req, 503, json!({"error": format!("{} is not installed on this server", cfg.ingester.cmd[0])}));
            }
            let field = |k: &str| body[k].as_str().unwrap_or("").to_string();
            let (vendor, tool, version) = (field("vendor"), field("tool"), field("version"));
            if vendor.is_empty() || tool.is_empty() || version.is_empty() {
                return respond(req, 400, json!({"error": "vendor, tool and version are required"}));
            }
            let name = match store::clean_rel_name(&field("filename")) {
                Ok(n) => n,
                Err(e) => return respond(req, 400, json!({"error": e})),
            };
            if !store::can_ingest(&name) {
                return respond(req, 415, json!({"error": format!("unsupported file type: {name}")}));
            }
            let Ok(data) = base64::engine::general_purpose::STANDARD.decode(field("content_b64")) else {
                return respond(req, 400, json!({"error": "invalid base64"}));
            };
            if data.len() as u64 > cfg.max_upload_bytes {
                let mb = cfg.max_upload_bytes / 1024 / 1024;
                return respond(req, 413, json!({"error": format!("upload is larger than this server accepts ({mb} MB)")}));
            }
            let dir = std::env::temp_dir().join(format!("docrag-upload-{}-{}", std::process::id(), UPLOADS.fetch_add(1, Ordering::SeqCst)));
            let file = dir.join(name.rsplit('/').next().unwrap_or(&name));
            if let Err(e) = std::fs::create_dir_all(&dir).and_then(|_| std::fs::write(&file, &data)) {
                return respond(req, 500, json!({"error": e.to_string()}));
            }
            let category = body["category"].as_str().unwrap_or("docs").to_string();
            let o = AddOpts {
                category: &category,
                vendor: &vendor,
                tool: &tool,
                version: &version,
                is_latest: body["is_latest"].as_bool().unwrap_or(true),
                replace: body["replace"].as_bool().unwrap_or(false),
                index: cfg.search,
            };
            let outcome = {
                let _slot = cfg.pool.acquire(); // waits here while max_conversions are already running
                cfg.ingester.add(md, &cfg.raw, &name, &file, &o, true)
            };
            let _ = std::fs::remove_dir_all(&dir);
            match outcome {
                Outcome::Done(res) => respond(req, 200, json!({"results": res})),
                Outcome::Exists(e) => respond(req, 409, json!({"error": e})),
                Outcome::Failed(e) => respond(req, 500, json!({"error": e})),
            }
        }
        _ => respond(req, 404, json!({"error": "not found"})),
    }
}
