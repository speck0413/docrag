//! HTTP server over one local store (no auth or TLS: put it behind whatever your deployment uses).
//! Reads go straight to the store on disk, so ingests show up immediately.
//! `/v1/ingest` needs the server's own `allow_upload` and runs `docrag-ingest` on this machine.

use crate::engine::pct_decode;
use crate::filters::Filters;
use crate::handoff::{AddOpts, Ingester, Outcome};
use crate::search;
use crate::store::{self, GrepOpts};
use base64::Engine as _;
use http_body_util::{BodyExt, Full};
use hyper::{
    body::{Bytes, Incoming},
    server::conn::http1,
    service::service_fn,
};
use hyper_util::rt::{TokioIo, TokioTimer};
use serde::Deserialize;
use serde_json::{json, Value};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::{
    sync::Semaphore,
    time::{timeout_at, Instant},
};

pub struct ServerCfg {
    pub md: PathBuf,
    pub originals: store::Originals,
    pub categories: Vec<String>,
    pub warn_unscoped_docs: usize,
    pub allow_upload: bool,
    pub search: bool,
    pub ingester: Ingester,
    pub max_upload_bytes: u64,
    pub max_conversions: usize,
}

impl ServerCfg {
    fn check_upload(&self) -> Result<(), HttpError> {
        if !self.allow_upload {
            return Err((403, "ingest is disabled on this server (allow_upload = false). Set allow_upload = true on the server to enable it.".into()));
        }
        if self.ingester.expected_store_id.is_none() {
            return Err((403, "This legacy store is read-only. Run docrag-ingest add locally once with an unchanged original and its original metadata to establish ownership, then restart the server.".into()));
        }
        if !self.ingester.available() {
            return Err((503, format!("{} is not installed on this server. Ask the server operator to install the writer.", self.ingester.cmd[0])));
        }
        Ok(())
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Upload {
    filename: String,
    vendor: String,
    tool: String,
    version: String,
    category: Option<String>,
    is_latest: Option<bool>,
    replace: Option<bool>,
    reconvert: Option<bool>,
    content_b64: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Stat {
    paths: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Query {
    #[serde(default)]
    paths: String,
    query: String,
    limit: Option<usize>,
    #[serde(default)]
    versions: Vec<String>,
    #[serde(default)]
    all_versions: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grep {
    #[serde(default)]
    paths: String,
    pattern: String,

    #[serde(default)]
    versions: Vec<String>,
    #[serde(default)]
    all_versions: bool,
    #[serde(default)]
    ignore_case: bool,
    #[serde(default)]
    files_only: bool,
    #[serde(default)]
    count_only: bool,
    #[serde(default)]
    context: usize,
}

type Response = hyper::Response<Full<Bytes>>;

fn respond(code: u16, val: Value) -> Response {
    hyper::Response::builder()
        .status(code)
        .header("Content-Type", "application/json")
        .body(Full::new(Bytes::from(val.to_string())))
        .unwrap()
}

// Separate bounded queues keep reads available while conversions run.
struct Pool {
    slots: Arc<Semaphore>,
    waiting: Semaphore,
}

impl Pool {
    fn new(n: usize) -> Self {
        Self {
            slots: Arc::new(Semaphore::new(n)),
            waiting: Semaphore::new(16),
        }
    }

    async fn acquire(&self, upload: bool) -> Option<(tokio::sync::OwnedSemaphorePermit, Instant)> {
        let received = Instant::now();
        let _queue = self.waiting.try_acquire().ok()?;
        let slot = self.slots.clone().acquire_owned().await.ok()?;
        Some((slot, if upload { Instant::now() } else { received }))
    }
}

struct Service {
    cfg: ServerCfg,
    legacy_root: Option<std::fs::Metadata>,
    reads: Pool,
    uploads: Pool,
    model: Mutex<Option<search::Embedder>>,
}

impl Service {
    async fn dispatch(
        self: Arc<Self>,
        request: hyper::Request<Incoming>,
    ) -> Result<Response, std::convert::Infallible> {
        let upload = request.uri().path() == "/v1/ingest";
        let pool = if upload { &self.uploads } else { &self.reads };
        let Some((slot, started)) = pool.acquire(upload).await else {
            return Ok(respond(503, json!({"error":"Server queue full. Retry later."})));
        };
        let req = Request {
            inner: request,
            started,
        };
        Ok(tokio::task::spawn_blocking(move || {
            let _slot = slot;
            handle(req, &self.cfg, &self.model, self.legacy_root.as_ref())
        })
        .await
        .unwrap_or_else(|_| respond(500, json!({"error":"Request failed. Check server logs."}))))
    }
}

pub fn run(mut cfg: ServerCfg, host: &str, port: u16) -> Result<(), String> {
    if cfg.search && !cfg!(feature = "onnx") && search::model_name() != "hash" {
        eprintln!("docrag warning: This static build cannot run or serve local search. Use the linux-x86_64-glibc or Windows bundle, or a build from source with the default features.");
    }
    let legacy_root = match store::identify(&cfg.md) {
        Some(store::StoreIdentity::Managed(id)) => {
            cfg.ingester.expected_store_id = Some(id);
            None
        }
        Some(store::StoreIdentity::Legacy(metadata)) => Some(metadata),
        None => return Err(format!("Cannot identify a store at md_dir {}. Check the mount and configuration. For a new store, run docrag-ingest init on the machine that writes it.", cfg.md.display())),
    };
    let addr = format!("{host}:{port}");
    if cfg.allow_upload {
        match cfg.check_upload() {
            Err((503, _)) => eprintln!(
                "docrag warning: uploads are enabled but unavailable: {} is not installed. Install docrag-ingest or set ingest_command in docrag.toml, then restart.",
                cfg.ingester.cmd[0]
            ),
            Err((_, why)) => eprintln!("docrag warning: uploads are enabled but unavailable: {why}"),
            Ok(()) => {}
        }
    }
    let service = Arc::new(Service {
        legacy_root,
        reads: Pool::new(8),
        uploads: Pool::new(if cfg.allow_upload { cfg.max_conversions } else { 1 }),
        cfg,
        model: Mutex::new(None),
    });
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .map_err(|e| format!("Cannot start HTTP workers. Check system resources. {e}"))?;
    runtime.block_on(async {
        let listener = tokio::net::TcpListener::bind(&addr)
            .await
            .map_err(|e| format!("bind error: {e}"))?;
        let bound = listener.local_addr().map_or(addr.clone(), |a| a.to_string()); // the real port for --port 0
        println!("docrag listening on http://{bound}");
        let connections = Arc::new(Semaphore::new(512));
        loop {
            let permit = connections.clone().acquire_owned().await.unwrap();
            let (socket, _) = match listener.accept().await {
                Ok(connection) => connection,
                Err(error) => {
                    eprintln!("Cannot accept HTTP connection. Check file descriptor limits. Retrying shortly. {error}");
                    tokio::time::sleep(Duration::from_millis(250)).await;
                    continue;
                }
            };
            let service = service.clone();
            tokio::spawn(async move {
                let _permit = permit;
                let _ = http1::Builder::new()
                    .timer(TokioTimer::new())
                    .header_read_timeout(Duration::from_secs(60))
                    .serve_connection(
                        TokioIo::new(socket),
                        service_fn(move |req| service.clone().dispatch(req)),
                    )
                    .await;
            });
        }
    })
}

// A legacy store is identified at startup. Check that the same directory
// remains mounted on every request without scanning for unrelated manifests.
fn still_mounted(cfg: &ServerCfg, legacy: Option<&std::fs::Metadata>) -> bool {
    if let Some(expected) = &cfg.ingester.expected_store_id {
        return store::owner_id(&cfg.md).as_ref() == Some(expected) && std::fs::read_dir(&cfg.md).is_ok();
    }
    let Some(old) = legacy else { return false };
    let Ok(now) = std::fs::metadata(&cfg.md) else {
        return false;
    };
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        (old.dev(), old.ino()) == (now.dev(), now.ino())
    }
    #[cfg(not(unix))]
    {
        old.created().is_ok() && old.created().ok() == now.created().ok()
    }
}

fn query_names(query: &str, key: &str) -> Vec<String> {
    query
        .split('&')
        .filter_map(|kv| kv.split_once('='))
        .filter(|(k, _)| *k == key)
        .flat_map(|(_, v)| v.split(','))
        .map(|s| pct_decode(s).trim().to_owned())
        .collect()
}

fn describe(
    mut response: Value,
    filters: &Filters,
    versions: &[String],
    all: bool,
    threshold: usize,
    counts: &crate::filters::Counts,
) -> Value {
    response["scope"] = json!(crate::filters::statement(
        &[filters.describe("default")],
        &[],
        versions,
        all
    ));
    if !filters.active() {
        if let Some(note) = crate::filters::note(counts, threshold) {
            response["note"] = json!(note);
        }
    }
    response["counts"] = json!(counts);
    response
}

// Raw HTTP callers can supply a mixed path list too. Keep /v1/folders
// positional so a federated client can combine misses across stores.
fn select_paths(md: &Path, mut filters: Filters) -> Result<(Filters, Vec<String>), String> {
    let mut warnings = Vec::new();
    if filters.paths.len() > 1 {
        let misses = store::snapshot(md, || filters.discover(md))?;
        let mut checks = misses.into_iter();
        filters.paths.retain(|path| {
            if let Some(Some(miss)) = checks.next() {
                warnings.push(miss.message(&format!("/{path}")));
                false
            } else {
                true
            }
        });
        if filters.paths.is_empty() {
            return Err(warnings.join("\n"));
        }
    }
    Ok((filters, warnings))
}

fn with_path_warnings(mut response: Value, warnings: &[String]) -> Value {
    if !warnings.is_empty() {
        if let Some(items) = response["warnings"].as_array_mut() {
            items.extend(warnings.iter().map(|w| json!(w)));
        } else {
            response["warnings"] = json!(warnings);
        }
    }
    response
}

fn handle(
    mut req: Request,
    cfg: &ServerCfg,
    embedder: &Mutex<Option<search::Embedder>>,
    legacy: Option<&std::fs::Metadata>,
) -> Response {
    if !still_mounted(cfg, legacy) {
        return respond(
            503,
            json!({"ok":false,"error":"Store unavailable. Check md_dir and the storage mount, then retry."}),
        );
    }
    let url = req.inner.uri().to_string();
    let (path, query) = url.split_once('?').unwrap_or((&url, ""));
    let q = |key: &str| -> String {
        query
            .split('&')
            .filter_map(|kv| kv.split_once('='))
            .find(|(k, _)| *k == key)
            .map(|(_, v)| pct_decode(v))
            .unwrap_or_default()
    };
    let names = |key: &str| query_names(query, key);
    macro_rules! paths {
        ($s:expr) => {{
            let filters = match Filters::local($s) {
                Ok(v) => v,
                Err(e) => return respond(400, json!({"error":e})),
            };
            if !matches!(path, "/v1/ls" | "/v1/sources" | "/v1/find" | "/v1/grep" | "/v1/search") {
                (filters, Vec::new())
            } else {
                match select_paths(&cfg.md, filters) {
                    Ok(v) => v,
                    Err(e) => return respond(if e.starts_with("Path ") { 400 } else { 500 }, json!({"error":e})),
                }
            }
        }}
    }
    if matches!(
        path,
        "/v1/ls" | "/v1/find" | "/v1/sources" | "/v1/health" | "/v1/folders"
    ) && query
        .split('&')
        .filter(|p| !p.is_empty())
        .any(|p| !matches!(p.split('=').next(), Some("paths" | "version" | "all_versions" | "q")))
    {
        return respond(400, json!({"error":"Use paths to select folders or documents."}));
    }
    let (filters, path_warnings) = paths!(&q("paths"));
    let versions = || crate::filters::Versions {
        versions: names("version"),
        all_versions: q("all_versions") == "true",
    };
    let listing = |data, counts: &crate::filters::Counts| {
        let v = versions();
        describe(
            with_path_warnings(data, &path_warnings),
            &filters,
            &v.versions,
            v.all_versions,
            cfg.warn_unscoped_docs,
            counts,
        )
    };
    let method = req.inner.method().as_str().to_string();
    macro_rules! parse {
        ($ty:ty) => {{
            match json_body::<$ty>(&mut req, 1024 * 1024) {
                Ok(v) => v,
                Err((code,e)) => return respond(code,json!({"error":e})),
            }
        }};
    }
    let md = &cfg.md;
    match (method.as_str(), path) {
        ("GET", "/v1/health") => {
            let ready = cfg.search && search::server_ready(md, &cfg.originals, &filters) && {
                let mut model = embedder.lock().unwrap();
                if model.is_none() {
                    *model = search::Embedder::load().ok();
                }
                model.is_some()
            };
            respond(
                200,
                json!({"ok":true,"ingest":cfg.check_upload().is_ok(),"search":ready}),
            )
        }
        ("GET", "/v1/folders") => match store::snapshot(md, || filters.discover(md)) {
            Ok(choices) => respond(200, json!(choices)),
            Err(e) => respond(if e.starts_with("Path ") { 400 } else { 500 }, json!({"error": e})),
        },
        ("GET", "/v1/ls") => match store::local_ls(md, &filters, &versions()) {
            Ok(e) => respond(200, listing(json!({"entries":e}), &Default::default())),
            Err(e) => respond(if e == store::UPDATING { 503 } else { 400 }, json!({"error": e})),
        },
        ("GET", "/v1/find") if q("q").is_empty() => respond(400, json!({"error":"Supply a find query."})),
        ("GET", "/v1/find") => match store::local_find(md, &cfg.originals, &q("q"), &filters, &versions()) {
            Ok((rows, warnings, counts)) => {
                respond(200, listing(json!({"items": rows, "warnings": warnings}), &counts))
            }
            Err(e) => respond(if e.starts_with("Path ") { 400 } else { 500 }, json!({"error": e})),
        },
        ("GET", "/v1/sources") => match store::local_sources(md, &filters, &versions()) {
            Ok((rows, warnings, counts)) => {
                respond(200, listing(json!({"sources": rows, "warnings": warnings}), &counts))
            }
            Err(e) => respond(if e.starts_with("Path ") { 400 } else { 500 }, json!({"error": e})),
        },
        ("GET", "/v1/read") => {
            let number = |key: &str, default| match q(key).as_str() {
                "" => Some(default),
                value => value.parse::<usize>().ok(),
            };
            let (Some(s), Some(e)) = (number("start", 1), number("end", 0)) else {
                return respond(400, json!({"error":"Use numeric line numbers."}));
            };
            if q("path").is_empty() {
                return respond(400, json!({"error":"Supply a document path."}));
            }
            match store::local_read(md, &cfg.originals, &q("path"), s, e) {
                Ok(row) => respond(200, row),
                Err(e) => respond(500, json!({"error":e})),
            }
        }
        ("GET", "/v1/original") => {
            use crate::original;
            let page = match q("page").as_str() {
                "" => None,
                n => Some(n.parse().unwrap_or(0)),
            };
            match original::fetch(md, &cfg.originals, &q("path"), page, original::LIMIT) {
                Ok(file) => hyper::Response::builder()
                    .header("Content-Type", if page.is_some() { "image/png" } else { "application/octet-stream" })
                    .header("Content-Disposition", "attachment")
                    .header("Cache-Control", "no-store")
                    .header("X-Docrag-Name", crate::engine::pct_encode(&file.name))
                    .body(Full::new(Bytes::from(file.bytes))).unwrap(),
                Err(e) => respond(if e == original::MISSING { 404 } else { 400 }, json!({"error": e})),
            }
        }
        ("GET", "/v1/image") => match store::figure(md, &q("path"), store::IMAGE_BYTES) {
            Ok(figure) => hyper::Response::builder()
                .header("Content-Type", "image/png")
                .body(Full::new(Bytes::from(figure.bytes)))
                .unwrap(),
            Err(e) if e == store::image_limit_error() => respond(413, json!({"error": e})),
            Err(e) if e == store::PICK_FIGURE => respond(400, json!({"error": e})),
            Err(e) if e == store::UPDATING => respond(503, json!({"error": e})),
            Err(e) if e == store::INVALID_PNG => respond(500, json!({"error": e})),
            Err(e) => respond(404, json!({"error": e})),
        },
        ("POST", "/v1/stat") => match store::local_stats(md, &cfg.originals, &parse!(Stat).paths) {
            Ok(items) => respond(200, json!({"items": items})),
            Err(e) => respond(if e.starts_with("Path ") { 400 } else { 500 }, json!({"error": e})),
        },
        ("POST", "/v1/grep") => {
            let g = parse!(Grep);
            let (filters, path_warnings) = paths!(&g.paths);
            let o = GrepOpts {
                filters: &filters,
                versions: &g.versions,
                all_versions: g.all_versions,
                ignore_case: g.ignore_case,
                files_only: g.files_only,
                count_only: g.count_only,
                context: g.context,
            };
            match store::local_grep(md, &cfg.originals, &g.pattern, &o) {
                Ok(m) => respond(
                    200,
                    describe(
                        with_path_warnings(json!(m), &path_warnings),
                        o.filters,
                        o.versions,
                        o.all_versions,
                        cfg.warn_unscoped_docs,
                        &m.counts,
                    ),
                ),
                Err(e) => respond(
                    if e.starts_with("Path ") || e.starts_with("invalid regex") {
                        400
                    } else {
                        500
                    },
                    json!({"error": e}),
                ),
            }
        }
        ("POST", "/v1/search") => {
            if !cfg.search {
                return respond(
                    404,
                    json!({"error": crate::engine::SEARCH_OFF}),
                );
            }
            let body = parse!(Query);
            let (filters, path_warnings) = paths!(&body.paths);
            let opts = search::SearchOpts {
                filters: &filters,
                limit: body.limit.unwrap_or(10),
                versions: &body.versions,
                all_versions: body.all_versions,
            };
            let qv = {
                let mut guard = embedder.lock().unwrap();
                if guard.is_none() {
                    match search::Embedder::load() {
                        Ok(e) => *guard = Some(e),
                        Err(e) => return respond(500, json!({"error": e})),
                    }
                }
                guard.as_mut().unwrap().embed(&[body.query])
            };
            match qv.and_then(|mut v| search::local_search(md, &cfg.originals, &v.pop().unwrap_or_default(), &opts)) {
                Ok((hits, warnings, counts)) => respond(
                    200,
                    describe(
                        with_path_warnings(json!({"hits": hits, "warnings": warnings}), &path_warnings),
                        opts.filters,
                        opts.versions,
                        opts.all_versions,
                        cfg.warn_unscoped_docs,
                        &counts,
                    ),
                ),
                Err(e) => respond(if e.starts_with("Path ") { 400 } else { 500 }, json!({"error": e})),
            }
        }
        ("POST", "/v1/ingest") => {
            let outcome = match cfg.check_upload().and_then(|()| upload(&mut req, cfg)) {
                Ok(v) => v,
                Err((code, e)) => return respond(code, json!({"error":e})),
            };
            match outcome {
                Outcome::Done(res) => respond(200, json!({"results": res})),
                Outcome::Exists(e, rows) => respond(409, json!({"error": e, "results":rows})),
                Outcome::Failed(e, rows) => respond(500, json!({"error": e, "results":rows})),
            }
        }
        _ => respond(404, json!({"error": "not found"})),
    }
}

type HttpError = (u16, String);

fn oversized() -> HttpError {
    (
        413,
        "Upload too large. Reduce the file size or ask the server operator to raise max_upload_mb.".into(),
    )
}

fn upload_seconds(bytes: u64) -> u64 {
    60 + bytes.div_ceil(1024 * 1024)
}

#[test]
fn streaming_deadline_allows_one_mib_per_second_plus_grace() {
    assert_eq!(upload_seconds(0), 60);
    assert_eq!(upload_seconds(1024 * 1024 + 1), 62);
    assert_eq!(upload_seconds(1024 * 1024 * 1024), 1084);
}

struct Request {
    inner: hyper::Request<Incoming>,
    started: Instant,
}

impl Request {
    fn body_length(&self) -> Option<u64> {
        self.inner.headers().get("content-length")?.to_str().ok()?.parse().ok()
    }

    // Upload time starts at slot acquisition. Reads retain their queue-inclusive deadline.
    fn copy_body(
        &mut self,
        mut dest: impl Write,
        limit: u64,
        seconds: u64,
        too_large: HttpError,
    ) -> Result<(), HttpError> {
        let deadline = self.started + Duration::from_secs(seconds);
        let timed_out = || (408, "Request body timed out. Check the connection and retry.".into());
        let mut total = 0;
        tokio::runtime::Handle::current().block_on(async {
            loop {
                let now = Instant::now();
                if now >= deadline {
                    return Err(timed_out());
                }
                let next = timeout_at(
                    deadline.min(now + Duration::from_secs(5)),
                    self.inner.body_mut().frame(),
                )
                .await
                .map_err(|_| timed_out())?;
                let Some(frame) = next else { break };
                let frame = frame.map_err(|_| (400, "Incomplete request body. Retry the request.".to_string()))?;
                if let Ok(data) = frame.into_data() {
                    total += data.len() as u64;
                    if total > limit {
                        return Err(too_large);
                    }
                    dest.write_all(&data)
                        .map_err(|e| (500, format!("Cannot stage upload. Check temporary storage. {e}")))?;
                }
            }
            if self.body_length().is_some_and(|n| n != total) {
                return Err((400, "Incomplete request body. Retry the request.".to_string()));
            }
            Ok(())
        })
    }
}

fn json_body<T: serde::de::DeserializeOwned>(req: &mut Request, limit: u64) -> Result<T, HttpError> {
    let oversized = (
        413,
        format!("Request too large. Reduce the JSON body to {limit} bytes or less."),
    );
    if req.body_length().is_some_and(|n| n > limit) {
        return Err(oversized);
    }
    let mut data = Vec::new();
    req.copy_body(&mut data, limit, 15, oversized)?;
    serde_json::from_slice(&data).map_err(|e| (400, format!("Check the request JSON and use UTF-8. {e}")))
}

fn upload_metadata(header: &str) -> Result<Upload, HttpError> {
    serde_json::from_slice(&crate::engine::pct_bytes(header))
        .map_err(|e| (400, format!("Check upload metadata and use UTF-8 file names. {e}")))
}

#[test]
fn upload_requires_utf8_names() {
    for name in ["bad%FF.md", r"bad\udcff.md"] {
        let header = format!(r#"{{"filename":"{name}","vendor":"a","tool":"b","version":"1"}}"#);
        assert!(matches!(upload_metadata(&header), Err((400, message)) if message.contains("UTF-8")));
    }
}

fn upload(req: &mut Request, cfg: &ServerCfg) -> Result<Outcome, HttpError> {
    let header = req.inner.headers().get("X-Docrag-Metadata");
    let streaming = header.is_some();
    let body: Upload = if let Some(h) = header {
        if req.body_length().is_some_and(|n| n > cfg.max_upload_bytes) {
            return Err(oversized());
        }
        if req.body_length().is_none() && !req.inner.headers().contains_key("transfer-encoding") {
            return Err((400, "Supply a file body or Content-Length: 0.".into()));
        }
        upload_metadata(h.to_str().unwrap_or_default())?
    } else {
        json_body(
            req,
            (2 * 1024 * 1024).min(cfg.max_upload_bytes.saturating_add(cfg.max_upload_bytes / 3 + 65536)),
        )?
    };
    let name = store::clean_rel_name(&body.filename).map_err(|e| (400, e))?;
    let category = body.category.as_deref().unwrap_or("docs");
    crate::engine::check_category(&cfg.categories, category, true).map_err(|e| (400, e))?;
    store::check_version(&body.version).map_err(|e| (400, e))?;
    if ![&body.vendor, &body.tool, &body.version]
        .iter()
        .all(|s| store::component(s))
    {
        return Err((
            400,
            "Supply a valid category and single-component vendor, tool and version.".into(),
        ));
    }
    if !store::can_ingest(&name) {
        return Err((
            415,
            format!(
                "Unsupported file type {name}. Choose a supported document or a .zip, .tar.gz or .tar.zst archive."
            ),
        ));
    }
    let io_error = |e: std::io::Error| (500, format!("Cannot stage upload. Check temporary storage. {e}"));
    let dir = crate::handoff::private_dir("docrag-upload-").map_err(io_error)?;
    let path = dir.path().join(name.rsplit('/').next().unwrap());
    let mut file = std::fs::File::create_new(&path).map_err(io_error)?;
    match (streaming, body.content_b64) {
        (true, None) => {
            let seconds = upload_seconds(req.body_length().unwrap_or(cfg.max_upload_bytes));
            req.copy_body(&mut file, cfg.max_upload_bytes, seconds, oversized())?;
        }
        (false, Some(encoded)) => {
            let data = base64::engine::general_purpose::STANDARD
                .decode(encoded)
                .map_err(|_| (400, "Supply valid Base64.".into()))?;
            if data.len() as u64 > cfg.max_upload_bytes {
                return Err(oversized());
            }
            file.write_all(&data).map_err(io_error)?;
        }
        _ => return Err((400, "Supply exactly one file payload.".into())),
    }
    drop(file);
    let opts = AddOpts {
        category,
        vendor: &body.vendor,
        tool: &body.tool,
        version: &body.version,
        is_latest: body.is_latest.unwrap_or(true),
        replace: body.replace.unwrap_or(false),
        reconvert: body.reconvert.unwrap_or(false),
        index: cfg.search,
    };
    Ok(cfg.ingester.add(&cfg.md, &cfg.originals, Some(&name), &[path], &opts, true))
}

#[test]
fn queued_upload_gets_a_fresh_body_deadline() {
    tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()
        .unwrap()
        .block_on(async {
            let uploads = Pool::new(1);
            let (busy, _) = uploads.acquire(true).await.unwrap();
            let mut queued = Box::pin(uploads.acquire(true));
            assert!(tokio::time::timeout(Duration::from_millis(10), &mut queued)
                .await
                .is_err());
            let released = Instant::now();
            drop(busy);
            let (_slot, started) = queued.await.unwrap();
            assert!(started >= released);
        });
}

#[test]
fn legacy_store_mount_identity() {
    let tmp = tempfile::tempdir().unwrap();
    let mut cfg = ServerCfg {
        md: tmp.path().join("md"),
        originals: store::Originals { allowed: vec![], raw: tmp.path().join("raw"), archive: tmp.path().join("archive") },
        categories: vec![],
        warn_unscoped_docs: 0,
        allow_upload: false,
        search: false,
        ingester: Ingester::new(&[]),
        max_upload_bytes: 1024,
        max_conversions: 1,
    };
    std::fs::create_dir(&cfg.md).unwrap();
    let legacy = std::fs::metadata(&cfg.md).unwrap();
    assert!(still_mounted(&cfg, Some(&legacy)));
    cfg.allow_upload = true;
    let (code, message) = cfg.check_upload().unwrap_err();
    assert_eq!(code, 403);
    assert!(message.contains("docrag-ingest add") && message.contains("restart"));
    std::fs::rename(&cfg.md, tmp.path().join("away")).unwrap();
    assert!(!still_mounted(&cfg, Some(&legacy)));
    std::fs::create_dir(&cfg.md).unwrap();
    assert!(!still_mounted(&cfg, None));
    let marker = cfg.md.join(".docrag-owner");
    cfg.ingester.expected_store_id = Some("a".repeat(32));
    std::fs::write(&marker, format!("md {}\n", "a".repeat(32))).unwrap();
    assert!(still_mounted(&cfg, None));
    std::fs::write(marker, format!("md {}\n", "b".repeat(32))).unwrap();
    assert!(!still_mounted(&cfg, None));
}

#[test]
fn http_scope_and_note_match_client_text() {
    use crate::filters::{self, Counts};
    let counts = Counts::from([("docs".into(), 3)]);
    let filters = Filters::default();
    let answer = describe(json!({"items":[]}), &filters, &[], false, 2, &counts);
    assert_eq!(
        answer["scope"],
        filters::statement(&[filters.describe("default")], &[], &[], false)
    );
    assert_eq!(answer["note"], filters::note(&counts, 2).unwrap());
    assert_eq!(answer["counts"]["docs"], 3);
    let narrowed = Filters::local("/docs/v").unwrap();
    let scoped = describe(json!({}), &narrowed, &["2".into()], false, 2, &counts);
    assert!(scoped.get("note").is_none());
    assert!(scoped["scope"].as_str().unwrap().contains("/docs/v"));
}

#[test]
fn mixed_http_paths_keep_existing_roots_and_report_choices() {
    let store = tempfile::tempdir().unwrap();
    let md = store.path();
    std::fs::create_dir(md.join("docs")).unwrap();
    let (selected, warnings) = select_paths(md, Filters::local("/docs,/absent").unwrap()).unwrap();
    assert_eq!(selected.paths, ["docs"]);
    let response = with_path_warnings(json!({"warnings":["prior"]}), &warnings);
    assert_eq!(response["warnings"][0], "prior");
    assert!(response["warnings"][1].as_str().unwrap().contains("docs"));
    assert!(select_paths(md, Filters::local("/absent,/missing").unwrap()).is_err());
}
