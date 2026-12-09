mod memdb;
mod pg;

use base64::Engine;
use clap::{Parser, Subcommand};
use memdb::{CallerCtx, MemDb};
use pg::PgConfig;
use rayon::prelude::*;
use regex::RegexBuilder;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Mutex, RwLock};
use std::time::Instant;
use walkdir::WalkDir;

#[derive(Debug, Default, Deserialize)]
struct Config {
    #[serde(default)]
    mode: String, // "local" | "remote" | "postgres"
    #[serde(default)]
    server_url: String,
    #[serde(default)]
    allow_upload: bool, // false by default for mass read-only rollouts
    #[serde(default)]
    paths: PathsConfig,
    #[serde(default)]
    postgres: PgConfig,
}

#[derive(Debug, Default, Deserialize)]
struct PathsConfig {
    #[serde(default)]
    md_dir: String,
}

#[derive(Parser)]
#[command(name = "docrag", version, about = "Fast zero-DB Rust CLI & server for Docling Markdown + lazy VLM docs")]
struct Cli {
    /// Path to docrag.toml (defaults to ./docrag.toml if present)
    #[arg(long, global = true)]
    config: Option<PathBuf>,

    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// List directories and files under the doc store (like `ls`, single or batch)
    Ls {
        subdirs: Vec<String>,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
    },
    /// Show provenance metadata (vendor, tool, version, is_latest, lines, sha256) for 1+ paths
    Stat {
        #[arg(required = true)]
        paths: Vec<String>,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
    },
    /// Parallel native regex grep (1+ batched patterns, unlimited by default, targets latest unless --version/--all-versions)
    Grep {
        #[arg(required = true)]
        patterns: Vec<String>,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
        #[arg(long, default_value = "")]
        subdir: String,
        #[arg(long)]
        vendor: Option<String>,
        #[arg(long)]
        tool: Option<String>,
        #[arg(long)]
        version: Option<String>,
        #[arg(long)]
        all_versions: bool,
        #[arg(short = 'l', long)]
        files_with_matches: bool,
        #[arg(short = 'c', long)]
        count: bool,
        #[arg(short = 'C', long, default_value_t = 0)]
        context: usize,
        /// Optional per-file match limit (0 = unlimited, identical to normal grep)
        #[arg(long, default_value_t = 0)]
        per_file: usize,
        /// Optional total match limit (0 = unlimited, identical to normal grep)
        #[arg(short = 'n', long, default_value_t = 0)]
        max_count: usize,
    },
    /// Read one or more line ranges: `docrag read path:10-80 path2:1-50` or `docrag read path --start 10 --end 80`
    Read {
        #[arg(required = true)]
        specs: Vec<String>,
        #[arg(long, default_value_t = 1)]
        start: usize,
        /// End line (0 = read to end of file, like `cat`)
        #[arg(long, default_value_t = 0)]
        end: usize,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
    },
    /// List indexed corpora or filter manifest.tsv (local or remote HTTP)
    Sources {
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
        #[arg(long, default_value = "")]
        filter: String,
        #[arg(long)]
        json: bool,
    },
    /// Find files by one or more path/title substrings in manifest.tsv
    Find {
        #[arg(required = true)]
        queries: Vec<String>,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
    },
    /// Upload new/updated docs with required metadata (disabled unless allow_upload = true in docrag.toml)
    #[command(alias = "submit")]
    Upload {
        sources: Vec<PathBuf>,
        #[arg(long)]
        name: Option<String>,
        #[arg(long)]
        text: Option<String>,
        #[arg(long, default_value = "docs")]
        category: String,
        #[arg(long)]
        vendor: String,
        #[arg(long)]
        tool: String,
        #[arg(long)]
        version: String,
        /// Mark this upload as an older/archived version rather than the latest
        #[arg(long)]
        not_latest: bool,
        #[arg(long, default_value = "agent")]
        user: String,
        #[arg(long, default_value = "public")]
        visibility: String,
        #[arg(long)]
        allow_user: Vec<String>,
        #[arg(long)]
        allow_group: Vec<String>,
        #[arg(long, default_value = "corpus/raw")]
        raw: PathBuf,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
    },
    /// Initialize PostgreSQL schema (pg_trgm, LZ4 TOAST, Row-Level Security policies)
    InitDb {
        #[arg(long)]
        dsn: Option<String>,
    },
    /// Resolve or fetch raw figure PNGs so the AI inspects them directly (zero cached VLM bias)
    Image {
        #[arg(required = true)]
        images: Vec<String>,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
        #[arg(short = 'o', long)]
        out_dir: Option<PathBuf>,
    },
    /// Run collaborative multi-user HTTP server (filesystem or --memory native in-RAM DB with zstd snapshot)
    Serve {
        #[arg(long, default_value = "corpus/raw")]
        raw: PathBuf,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
        #[arg(long, default_value = "127.0.0.1")]
        host: String,
        #[arg(long, default_value_t = 8321)]
        port: u16,
        #[arg(long)]
        vlm_url: Option<String>,
        #[arg(long)]
        vlm_model: Option<String>,
        /// Load entire store into Rust native in-memory DB (single-digit ms grep + zstd snapshot flush/restore)
        #[arg(long)]
        memory: bool,
        /// Snapshot file path for --memory mode (auto-restores if present, flushes atomically on upload)
        #[arg(long)]
        snapshot: Option<PathBuf>,
    },
}

#[derive(Serialize)]
struct SourceSummary {
    category: String,
    vendor: String,
    tool: String,
    version: String,
    docs: usize,
}

fn load_cfg(path: Option<&Path>) -> Config {
    let p = path.unwrap_or_else(|| Path::new("docrag.toml"));
    if let Ok(s) = fs::read_to_string(p) {
        toml::from_str(&s).unwrap_or_default()
    } else {
        Config::default()
    }
}

fn remote_url(cfg: &Config) -> Option<&str> {
    if cfg.mode == "remote" && !cfg.server_url.is_empty() {
        Some(cfg.server_url.trim_end_matches('/'))
    } else {
        None
    }
}

fn safe_join(root: &Path, rel: &str) -> Result<PathBuf, String> {
    let clean = rel.trim_start_matches('/').trim_start_matches('\\');
    let root_abs = fs::canonicalize(root).map_err(|e| format!("root error: {e}"))?;
    let target = root_abs.join(clean);
    let target_abs = fs::canonicalize(&target).map_err(|e| format!("not found ({rel}): {e}"))?;
    if target_abs == root_abs || target_abs.starts_with(&root_abs) {
        Ok(target_abs)
    } else {
        Err("path escapes md root".to_string())
    }
}

fn read_text_maybe_zst(path: &Path) -> Result<String, String> {
    if path.extension().and_then(|s| s.to_str()).map(|s| s.eq_ignore_ascii_case("zst")).unwrap_or(false) {
        let f = fs::File::open(path).map_err(|e| format!("open error: {e}"))?;
        let mut dec = zstd::stream::read::Decoder::new(f).map_err(|e| format!("zstd error: {e}"))?;
        let mut s = String::new();
        dec.read_to_string(&mut s).map_err(|e| format!("zstd read error: {e}"))?;
        Ok(s)
    } else {
        fs::read_to_string(path).map_err(|e| format!("read error: {e}"))
    }
}

fn is_searchable_file(p: &Path) -> bool {
    let ext = p.extension().and_then(|s| s.to_str()).map(|s| s.to_ascii_lowercase());
    match ext.as_deref() {
        Some("md" | "csv" | "txt") => true,
        Some("zst") => {
            let stem = p.file_stem().and_then(|s| s.to_str()).unwrap_or("");
            let inner = Path::new(stem).extension().and_then(|s| s.to_str()).map(|s| s.to_ascii_lowercase());
            matches!(inner.as_deref(), Some("md" | "csv" | "txt"))
        }
        _ => false,
    }
}

fn local_ls(md_root: &Path, subdir: &str) -> Result<Vec<String>, String> {
    let target = if subdir.is_empty() || subdir == "." || subdir == "/" {
        fs::canonicalize(md_root).map_err(|e| e.to_string())?
    } else {
        safe_join(md_root, subdir)?
    };
    let mut entries = Vec::new();
    for entry in fs::read_dir(&target).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let name = entry.file_name().to_string_lossy().into_owned();
        if name.starts_with('.') {
            continue;
        }
        if entry.path().is_dir() {
            entries.push(format!("{name}/"));
        } else {
            entries.push(name);
        }
    }
    entries.sort();
    Ok(entries)
}

fn local_stat(md_root: &Path, rel: &str) -> Result<serde_json::Value, String> {
    let p = safe_join(md_root, rel)?;
    let content = read_text_maybe_zst(&p)?;
    let mut h = Sha256::new();
    h.update(content.as_bytes());
    let sha = format!("{:x}", h.finalize());
    let parts: Vec<&str> = rel.trim_start_matches('/').split('/').collect();
    let (cat, vendor, tool, version) = match parts.as_slice() {
        ["feedback", ..] => ("feedback", "general", "general", "latest"),
        ["internal", ..] => ("internal", "general", "general", "latest"),
        [c, v, t, ver, ..] if *c == "docs" || *c == "src" => (*c, *v, *t, *ver),
        _ => ("docs", "general", "general", "latest"),
    };
    Ok(serde_json::json!({
        "path": rel, "category": cat, "vendor": vendor, "tool": tool, "version": version,
        "is_latest": true, "lines": content.lines().count(), "bytes": content.len(), "sha256": sha,
    }))
}

fn local_grep(
    md_root: &Path,
    pattern: &str,
    subdir: &str,
    files_only: bool,
    count_only: bool,
    context: usize,
    per_file_limit: usize,
    max_matches: usize,
) -> Result<Vec<String>, String> {
    let re = RegexBuilder::new(pattern)
        .case_insensitive(true)
        .build()
        .map_err(|e| format!("invalid regex: {e}"))?;

    let root_abs = fs::canonicalize(md_root).map_err(|e| format!("md root error: {e}"))?;
    let target = if subdir.is_empty() {
        root_abs.clone()
    } else {
        safe_join(md_root, subdir)?
    };

    let files: Vec<PathBuf> = WalkDir::new(&target)
        .into_iter()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_type().is_file())
        .map(|e| e.into_path())
        .filter(|p| is_searchable_file(p))
        .collect();

    let mut hits: Vec<String> = files
        .par_iter()
        .flat_map_iter(|file| {
            let mut local = Vec::new();
            let Ok(content) = read_text_maybe_zst(file) else {
                return local;
            };
            let rel = file
                .strip_prefix(&root_abs)
                .unwrap_or(file)
                .to_string_lossy()
                .replace('\\', "/");
            let lines: Vec<&str> = content.lines().collect();
            let mut matched = 0usize;
            let mut extra = 0usize;
            for (idx, line) in lines.iter().enumerate() {
                if re.is_match(line) {
                    if files_only {
                        local.push(rel);
                        return local;
                    }
                    if count_only {
                        matched += 1;
                        continue;
                    }
                    if per_file_limit == 0 || matched < per_file_limit {
                        let start = idx.saturating_sub(context);
                        let end = (idx + context).min(lines.len().saturating_sub(1));
                        for j in start..=end {
                            let sep = if j == idx { ':' } else { '-' };
                            local.push(format!("{rel}{sep}{}{sep}{}", j + 1, lines[j]));
                        }
                        matched += 1;
                    } else {
                        extra += 1;
                    }
                }
            }
            if count_only {
                if matched > 0 {
                    local.push(format!("{rel}:{matched}"));
                }
                return local;
            }
            if extra > 0 {
                local.push(format!("{rel}:... (+{extra} more matches; narrow pattern or raise --per-file)"));
            }
            local
        })
        .collect();

    hits.sort();
    if max_matches > 0 {
        hits.truncate(max_matches);
    }
    Ok(hits)
}

fn local_read(md_root: &Path, rel: &str, start: usize, end: usize) -> Result<serde_json::Value, String> {
    let p = safe_join(md_root, rel)?;
    let content = read_text_maybe_zst(&p)?;
    let all: Vec<&str> = content.lines().collect();
    let total = all.len();
    let s = start.max(1);
    let e = if end == 0 { total } else { end.max(s).min(total) };
    let mut out = Vec::new();
    if s <= total {
        for i in s..=e {
            out.push(format!("{i}: {}", all[i - 1]));
        }
    }
    Ok(serde_json::json!({
        "path": rel,
        "start": s,
        "end": e,
        "total_lines": total,
        "lines": out,
    }))
}

fn manifest_etag(md_root: &Path) -> String {
    let mp = md_root.join("manifest.tsv");
    if let Ok(bytes) = fs::read(mp) {
        let mut h = Sha256::new();
        h.update(bytes);
        format!("{:x}", h.finalize())[..16].to_string()
    } else {
        "empty".to_string()
    }
}

fn describe_image_lazy(
    img_path: &Path,
    vlm_url: &str,
    vlm_model: &str,
    caption: &str,
    force: bool,
) -> Result<serde_json::Value, String> {
    if !img_path.is_file() {
        return Err(format!("image not found: {}", img_path.display()));
    }
    let cache_path = img_path.with_extension("vlm.json");
    if !force && cache_path.is_file() {
        if let Ok(s) = fs::read_to_string(&cache_path) {
            if let Ok(mut v) = serde_json::from_str::<serde_json::Value>(&s) {
                v["cached"] = serde_json::json!(true);
                return Ok(v);
            }
        }
    }
    let bytes = fs::read(img_path).map_err(|e| e.to_string())?;
    let b64 = base64::engine::general_purpose::STANDARD.encode(bytes);
    let mut prompt = String::from(
        "You are transcribing a technical diagram, schematic, pinout, timing diagram, or chart \
         from engineering documentation. Be exact and concise. Extract ALL visible labels, pin \
         names/numbers, signal names, numeric values, units, axes, and connections.",
    );
    if !caption.is_empty() {
        prompt.push_str(&format!("\nFigure caption: {caption}"));
    }
    let payload = serde_json::json!({
        "model": vlm_model,
        "temperature": 0.0,
        "max_tokens": 768,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": format!("data:image/png;base64,{b64}")}}
            ]
        }]
    });
    let endpoint = format!("{}/chat/completions", vlm_url.trim_end_matches('/'));
    let resp: serde_json::Value = ureq::post(&endpoint)
        .send_json(payload)
        .map_err(|e| format!("VLM HTTP error: {e}"))?
        .into_json()
        .map_err(|e| format!("VLM JSON error: {e}"))?;
    let desc = resp["choices"][0]["message"]["content"]
        .as_str()
        .unwrap_or("")
        .trim()
        .to_string();
    let rec = serde_json::json!({
        "image": img_path.to_string_lossy(),
        "model": vlm_model,
        "description": desc,
        "cached": false,
    });
    let _ = fs::write(&cache_path, serde_json::to_string_pretty(&rec).unwrap_or_default());
    Ok(rec)
}

fn append_manifest_entry(
    md_root: &Path,
    category: &str,
    vendor: &str,
    tool: &str,
    version: &str,
    md_rel: &str,
    title: &str,
) {
    let mp = md_root.join("manifest.tsv");
    let mut content = fs::read_to_string(&mp).unwrap_or_else(|_| {
        "doc_id\tpriority\tcategory\tvendor\ttool\tversion\tmd_path\traw_path\ttitle\theadings\n"
            .to_string()
    });
    let next_id = content.lines().count();
    let prio = match category {
        "feedback" => "3.0",
        "internal" => "2.0",
        _ => "1.0",
    };
    content.push_str(&format!(
        "{next_id}\t{prio}\t{category}\t{vendor}\t{tool}\t{version}\t{md_rel}\t{md_rel}\t{title}\t{title}\n"
    ));
    let _ = fs::write(mp, content);
}

fn ingest_submitted_file(
    raw_root: &Path,
    md_root: &Path,
    category: &str,
    vendor: &str,
    tool: &str,
    version: &str,
    rel_name: &str,
    data: &[u8],
) -> Result<String, String> {
    let sub_base = if category == "feedback" || category == "internal" {
        PathBuf::from(category)
    } else {
        PathBuf::from(category).join(vendor).join(tool).join(version)
    };
    let raw_dest = raw_root.join(&sub_base).join(rel_name);
    if let Some(p) = raw_dest.parent() {
        fs::create_dir_all(p).map_err(|e| e.to_string())?;
    }
    fs::write(&raw_dest, data).map_err(|e| e.to_string())?;

    let ext = Path::new(rel_name)
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();

    let md_rel = if ext == "md" || ext == "csv" || ext == "txt" {
        let md_dest = md_root.join(&sub_base).join(rel_name);
        if let Some(p) = md_dest.parent() {
            fs::create_dir_all(p).map_err(|e| e.to_string())?;
        }
        fs::write(&md_dest, data).map_err(|e| e.to_string())?;
        sub_base.join(rel_name).to_string_lossy().replace('\\', "/")
    } else {
        // Delegate binary office/PDF/HTML conversion to local docling python hook if available
        let _ = Command::new("uv")
            .args([
                "run",
                "docrag",
                "convert",
                "--raw",
                &raw_root.to_string_lossy(),
                "--md",
                &md_root.to_string_lossy(),
            ])
            .status();
        sub_base
            .join(Path::new(rel_name).with_extension("md"))
            .to_string_lossy()
            .replace('\\', "/")
    };

    let title = Path::new(rel_name)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or(rel_name);
    append_manifest_entry(md_root, category, vendor, tool, version, &md_rel, title);
    Ok(md_rel)
}

fn respond_json(req: tiny_http::Request, code: u16, val: serde_json::Value, etag: Option<&str>) {
    let body = serde_json::to_string(&val).unwrap_or_else(|_| "{}".to_string());
    let mut resp = tiny_http::Response::from_string(body)
        .with_status_code(code)
        .with_header(tiny_http::Header::from_bytes("Content-Type", "application/json").unwrap());
    if let Some(e) = etag {
        resp = resp.with_header(tiny_http::Header::from_bytes("ETag", e).unwrap());
    }
    let _ = req.respond(resp);
}

fn caller_from_headers(req: &tiny_http::Request) -> CallerCtx {
    let hdr = |name: &'static str| -> String {
        req.headers()
            .iter()
            .find(|h| h.field.equiv(name))
            .map(|h| h.value.as_str().to_string())
            .unwrap_or_default()
    };
    let user = hdr("X-Docrag-User");
    let groups: Vec<String> = hdr("X-Docrag-Groups")
        .split(',')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    let role = hdr("X-Docrag-Role");
    CallerCtx {
        user: if user.is_empty() { "anonymous".into() } else { user },
        groups,
        role: if role.is_empty() { "reader".into() } else { role },
    }
}

fn run_serve_memory(
    md_root: PathBuf,
    snapshot: Option<PathBuf>,
    host: String,
    port: u16,
    vlm_url: String,
    vlm_model: String,
) -> Result<(), String> {
    let t0 = Instant::now();
    let snap_path = snapshot.unwrap_or_else(|| md_root.with_file_name("store.docrag.zst"));
    let db = if snap_path.is_file() {
        let loaded = MemDb::load_snapshot(&snap_path)?;
        println!(
            "docrag (Rust in-memory DB) restored {} docs ({:.1} MB RAM) from {} in {:.2}s",
            loaded.len(),
            loaded.total_bytes() as f64 / 1_048_576.0,
            snap_path.display(),
            t0.elapsed().as_secs_f64()
        );
        loaded
    } else {
        let loaded = MemDb::load_from_md_dir(&md_root)?;
        let snap_bytes = loaded.save_snapshot(&snap_path)?;
        println!(
            "docrag (Rust in-memory DB) loaded {} docs ({:.1} MB RAM) & flushed {:.1} MB zstd snapshot {} in {:.2}s",
            loaded.len(),
            loaded.total_bytes() as f64 / 1_048_576.0,
            snap_bytes as f64 / 1_048_576.0,
            snap_path.display(),
            t0.elapsed().as_secs_f64()
        );
        loaded
    };

    let addr = format!("{host}:{port}");
    let server = tiny_http::Server::http(&addr).map_err(|e| format!("bind error: {e}"))?;
    println!("docrag (Rust in-memory DB) listening on http://{addr}");
    let shared = Arc::new(RwLock::new(db));
    let snap_arc = Arc::new(snap_path);

    for mut req in server.incoming_requests() {
        let shared = Arc::clone(&shared);
        let snap_arc = Arc::clone(&snap_arc);
        let md_root = md_root.clone();
        let vlm_url = vlm_url.clone();
        let vlm_model = vlm_model.clone();

        std::thread::spawn(move || {
            let url = req.url().to_string();
            let (path, query) = url.split_once('?').unwrap_or((&url, ""));
            let method = req.method().as_str().to_string();
            let caller = caller_from_headers(&req);

            match (method.as_str(), path) {
                ("GET", "/v1/health") => {
                    let db = shared.read().unwrap();
                    respond_json(
                        req,
                        200,
                        serde_json::json!({"ok": true, "mode": "memory", "docs": db.len(), "etag": db.etag()}),
                        None,
                    );
                }
                ("GET", "/v1/manifest") => {
                    let db = shared.read().unwrap();
                    let etag = db.etag();
                    let inm = req
                        .headers()
                        .iter()
                        .find(|h| h.field.equiv("If-None-Match"))
                        .map(|h| h.value.as_str().to_string());
                    if inm.as_deref() == Some(etag.as_str()) {
                        let _ = req.respond(tiny_http::Response::empty(304));
                        return;
                    }
                    let text = db.manifest_tsv(&caller);
                    respond_json(req, 200, serde_json::json!({"etag": etag, "manifest": text}), Some(&etag));
                }
                ("GET", "/v1/ls") => {
                    let mut sub = String::new();
                    for kv in query.split('&') {
                        if let Some(("subdir", v)) = kv.split_once('=') {
                            sub = v.replace("%2F", "/").replace("%2f", "/").replace("%20", " ");
                        }
                    }
                    let db = shared.read().unwrap();
                    respond_json(req, 200, serde_json::json!({"entries": db.ls(&caller, &sub)}), None);
                }
                ("POST", "/v1/stat") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let db = shared.read().unwrap();
                    let mut items = Vec::new();
                    if let Some(arr) = v["paths"].as_array() {
                        for p in arr {
                            items.push(db.stat(&caller, p.as_str().unwrap_or("")));
                        }
                    }
                    respond_json(req, 200, serde_json::json!({"items": items}), None);
                }
                ("GET", "/v1/image") => {
                    let mut p = String::new();
                    for kv in query.split('&') {
                        if let Some(("path", v)) = kv.split_once('=') {
                            p = v.replace("%2F", "/").replace("%2f", "/").replace("%20", " ");
                        }
                    }
                    match safe_join(&md_root, &p).and_then(|img| fs::read(&img).map_err(|e| e.to_string())) {
                        Ok(bytes) => {
                            let resp = tiny_http::Response::from_data(bytes)
                                .with_header(tiny_http::Header::from_bytes("Content-Type", "image/png").unwrap());
                            let _ = req.respond(resp);
                        }
                        Err(e) => respond_json(req, 404, serde_json::json!({"error": e}), None),
                    }
                }
                ("GET", "/v1/read") => {
                    let mut p = String::new();
                    let mut start = 1usize;
                    let mut end = 120usize;
                    for kv in query.split('&') {
                        if let Some((k, v)) = kv.split_once('=') {
                            let dec = v.replace("%2F", "/").replace("%2f", "/").replace("%20", " ");
                            match k {
                                "path" => p = dec,
                                "start" => start = dec.parse().unwrap_or(1),
                                "end" => end = dec.parse().unwrap_or(120),
                                _ => {}
                            }
                        }
                    }
                    let db = shared.read().unwrap();
                    respond_json(req, 200, db.read(&caller, &p, start, end), None);
                }
                ("POST", "/v1/read") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let db = shared.read().unwrap();
                    let mut items = Vec::new();
                    if let Some(arr) = v["requests"].as_array() {
                        for r in arr.iter() {
                            let p = r["path"].as_str().unwrap_or("");
                            let s = r["start"].as_u64().unwrap_or(1) as usize;
                            let e = r["end"].as_u64().unwrap_or(0) as usize;
                            items.push(db.read(&caller, p, s, e));
                        }
                    }
                    respond_json(req, 200, serde_json::json!({"items": items}), None);
                }
                ("POST", "/v1/grep") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let subdir = v["subdir"].as_str().unwrap_or("");
                    let ver = v["version"].as_str();
                    let all_ver = v["all_versions"].as_bool().unwrap_or(false);
                    let files_only = v["files_only"].as_bool().unwrap_or(false);
                    let count_only = v["count_only"].as_bool().unwrap_or(false);
                    let ctx = v["context"].as_u64().unwrap_or(0) as usize;
                    let per_file = v["per_file"].as_u64().unwrap_or(0) as usize;
                    let max_m = v["max_matches"].as_u64().unwrap_or(0) as usize;
                    let db = shared.read().unwrap();
                    if let Some(arr) = v["patterns"].as_array() {
                        let mut batches = Vec::new();
                        for p in arr.iter() {
                            let pat = p.as_str().unwrap_or("");
                            match db.grep(&caller, pat, subdir, ver, all_ver, files_only, count_only, ctx, per_file, max_m) {
                                Ok(hits) => batches.push(serde_json::json!({"pattern": pat, "hits": hits})),
                                Err(e) => batches.push(serde_json::json!({"pattern": pat, "error": e, "hits": []})),
                            }
                        }
                        respond_json(req, 200, serde_json::json!({"batches": batches}), None);
                    } else {
                        let pat = v["pattern"].as_str().unwrap_or("");
                        match db.grep(&caller, pat, subdir, ver, all_ver, files_only, count_only, ctx, per_file, max_m) {
                            Ok(hits) => respond_json(req, 200, serde_json::json!({"hits": hits, "total_shown": hits.len()}), None),
                            Err(e) => respond_json(req, 400, serde_json::json!({"error": e}), None),
                        }
                    }
                }
                ("POST", "/v1/upload") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let category = v["category"].as_str().unwrap_or("docs");
                    let vendor = v["vendor"].as_str().unwrap_or("custom");
                    let tool = v["tool"].as_str().unwrap_or("general");
                    let version = v["version"].as_str().unwrap_or("latest");
                    let is_latest = v["is_latest"].as_bool().unwrap_or(true);
                    let visibility = v["visibility"].as_str().unwrap_or("public");
                    let allow_u: Vec<String> = v["allowed_users"]
                        .as_array()
                        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                        .unwrap_or_default();
                    let allow_g: Vec<String> = v["allowed_groups"]
                        .as_array()
                        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                        .unwrap_or_default();
                    let filename = Path::new(v["filename"].as_str().unwrap_or("upload.md"))
                        .file_name()
                        .and_then(|s| s.to_str())
                        .unwrap_or("upload.md");
                    let doc_path = if category == "feedback" || category == "internal" {
                        format!("{category}/{filename}")
                    } else {
                        format!("{category}/{vendor}/{tool}/{version}/{filename}")
                    };
                    let Ok(bytes) = base64::engine::general_purpose::STANDARD.decode(v["content_b64"].as_str().unwrap_or("")) else {
                        respond_json(req, 400, serde_json::json!({"error": "invalid base64"}), None);
                        return;
                    };
                    let text = String::from_utf8_lossy(&bytes);
                    let mut db = shared.write().unwrap();
                    match db.upsert(&caller, &doc_path, category, vendor, tool, version, is_latest, visibility, &allow_u, &allow_g, &text) {
                        Ok(rec) => {
                            let _ = db.save_snapshot(&snap_arc);
                            respond_json(req, 200, rec, None);
                        }
                        Err(e) => respond_json(req, 403, serde_json::json!({"error": e}), None),
                    }
                }
                ("POST", "/v1/describe") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let rel = v["image_path"].as_str().unwrap_or("");
                    let cap = v["caption"].as_str().unwrap_or("");
                    match safe_join(&md_root, rel).and_then(|img| describe_image_lazy(&img, &vlm_url, &vlm_model, cap, false)) {
                        Ok(rec) => respond_json(req, 200, rec, None),
                        Err(e) => respond_json(req, 500, serde_json::json!({"error": e}), None),
                    }
                }
                _ => respond_json(req, 404, serde_json::json!({"error": "unknown endpoint"}), None),
            }
        });
    }
    Ok(())
}

fn run_serve(
    raw_root: PathBuf,
    md_root: PathBuf,
    host: String,
    port: u16,
    vlm_url: String,
    vlm_model: String,
) -> Result<(), String> {
    let addr = format!("{host}:{port}");
    let server = tiny_http::Server::http(&addr).map_err(|e| format!("bind error: {e}"))?;
    println!("docrag (Rust) server listening on http://{addr} (md={})", md_root.display());
    let write_lock = Arc::new(Mutex::new(()));

    for mut req in server.incoming_requests() {
        let md_root = md_root.clone();
        let raw_root = raw_root.clone();
        let vlm_url = vlm_url.clone();
        let vlm_model = vlm_model.clone();
        let write_lock = Arc::clone(&write_lock);

        std::thread::spawn(move || {
            let url = req.url().to_string();
            let (path, query) = url.split_once('?').unwrap_or((&url, ""));
            let method = req.method().as_str().to_string();

            match (method.as_str(), path) {
                ("GET", "/v1/health") => {
                    respond_json(req, 200, serde_json::json!({"ok": true, "etag": manifest_etag(&md_root)}), None);
                }
                ("GET", "/v1/manifest") => {
                    let etag = manifest_etag(&md_root);
                    let inm = req
                        .headers()
                        .iter()
                        .find(|h| h.field.equiv("If-None-Match"))
                        .map(|h| h.value.as_str().to_string());
                    if inm.as_deref() == Some(etag.as_str()) {
                        let _ = req.respond(tiny_http::Response::empty(304));
                        return;
                    }
                    let text = fs::read_to_string(md_root.join("manifest.tsv")).unwrap_or_default();
                    respond_json(req, 200, serde_json::json!({"etag": etag, "manifest": text}), Some(&etag));
                }
                ("GET", "/v1/ls") => {
                    let mut sub = String::new();
                    for kv in query.split('&') {
                        if let Some(("subdir", v)) = kv.split_once('=') {
                            sub = v.replace("%2F", "/").replace("%2f", "/").replace("%20", " ");
                        }
                    }
                    let entries = local_ls(&md_root, &sub).unwrap_or_default();
                    respond_json(req, 200, serde_json::json!({"entries": entries}), None);
                }
                ("POST", "/v1/stat") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let mut items = Vec::new();
                    if let Some(arr) = v["paths"].as_array() {
                        for p in arr {
                            let rel = p.as_str().unwrap_or("");
                            match local_stat(&md_root, rel) {
                                Ok(st) => items.push(st),
                                Err(e) => items.push(serde_json::json!({"path": rel, "error": e})),
                            }
                        }
                    }
                    respond_json(req, 200, serde_json::json!({"items": items}), None);
                }
                ("GET", "/v1/image") => {
                    let mut p = String::new();
                    for kv in query.split('&') {
                        if let Some(("path", v)) = kv.split_once('=') {
                            p = v.replace("%2F", "/").replace("%2f", "/").replace("%20", " ");
                        }
                    }
                    match safe_join(&md_root, &p).and_then(|img| fs::read(&img).map_err(|e| e.to_string())) {
                        Ok(bytes) => {
                            let resp = tiny_http::Response::from_data(bytes)
                                .with_header(tiny_http::Header::from_bytes("Content-Type", "image/png").unwrap());
                            let _ = req.respond(resp);
                        }
                        Err(e) => respond_json(req, 404, serde_json::json!({"error": e}), None),
                    }
                }
                ("GET", "/v1/read") => {
                    let mut p = String::new();
                    let mut start = 1usize;
                    let mut end = 120usize;
                    for kv in query.split('&') {
                        if let Some((k, v)) = kv.split_once('=') {
                            let dec = v.replace("%2F", "/").replace("%2f", "/").replace("%20", " ");
                            match k {
                                "path" => p = dec,
                                "start" => start = dec.parse().unwrap_or(1),
                                "end" => end = dec.parse().unwrap_or(120),
                                _ => {}
                            }
                        }
                    }
                    match local_read(&md_root, &p, start, end) {
                        Ok(v) => respond_json(req, 200, v, None),
                        Err(e) => respond_json(req, 404, serde_json::json!({"error": e}), None),
                    }
                }
                ("POST", "/v1/grep") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let subdir = v["subdir"].as_str().unwrap_or("");
                    let files_only = v["files_only"].as_bool().unwrap_or(false);
                    let count_only = v["count_only"].as_bool().unwrap_or(false);
                    let ctx = v["context"].as_u64().unwrap_or(0) as usize;
                    let per_file = v["per_file"].as_u64().unwrap_or(0) as usize;
                    let max_m = v["max_matches"].as_u64().unwrap_or(0) as usize;
                    if let Some(arr) = v["patterns"].as_array() {
                        let mut batches = Vec::new();
                        for p in arr.iter() {
                            let pat = p.as_str().unwrap_or("");
                            match local_grep(&md_root, pat, subdir, files_only, count_only, ctx, per_file, max_m) {
                                Ok(hits) => batches.push(serde_json::json!({"pattern": pat, "hits": hits})),
                                Err(e) => batches.push(serde_json::json!({"pattern": pat, "error": e, "hits": []})),
                            }
                        }
                        respond_json(req, 200, serde_json::json!({"batches": batches}), None);
                    } else {
                        let pattern = v["pattern"].as_str().unwrap_or("");
                        match local_grep(&md_root, pattern, subdir, files_only, count_only, ctx, per_file, max_m) {
                            Ok(hits) => respond_json(req, 200, serde_json::json!({"hits": hits, "total_shown": hits.len()}), None),
                            Err(e) => respond_json(req, 400, serde_json::json!({"error": e}), None),
                        }
                    }
                }
                ("POST", "/v1/read") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let mut items = Vec::new();
                    if let Some(arr) = v["requests"].as_array() {
                        for r in arr.iter() {
                            let p = r["path"].as_str().unwrap_or("");
                            let s = r["start"].as_u64().unwrap_or(1) as usize;
                            let e = r["end"].as_u64().unwrap_or(0) as usize;
                            match local_read(&md_root, p, s, e) {
                                Ok(res) => items.push(res),
                                Err(err) => items.push(serde_json::json!({"path": p, "error": err})),
                            }
                        }
                    }
                    respond_json(req, 200, serde_json::json!({"items": items}), None);
                }
                ("POST", "/v1/describe") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let cap = v["caption"].as_str().unwrap_or("");
                    if let Some(arr) = v["image_paths"].as_array() {
                        let mut items = Vec::new();
                        for p in arr.iter() {
                            let rel = p.as_str().unwrap_or("");
                            match safe_join(&md_root, rel).and_then(|img| describe_image_lazy(&img, &vlm_url, &vlm_model, cap, false)) {
                                Ok(rec) => items.push(rec),
                                Err(e) => items.push(serde_json::json!({"image": rel, "error": e})),
                            }
                        }
                        respond_json(req, 200, serde_json::json!({"items": items}), None);
                    } else {
                        let rel = v["image_path"].as_str().unwrap_or("");
                        match safe_join(&md_root, rel) {
                            Ok(img) => match describe_image_lazy(&img, &vlm_url, &vlm_model, cap, false) {
                                Ok(rec) => respond_json(req, 200, rec, None),
                                Err(e) => respond_json(req, 500, serde_json::json!({"error": e}), None),
                            },
                            Err(e) => respond_json(req, 404, serde_json::json!({"error": e}), None),
                        }
                    }
                }
                ("POST", "/v1/upload") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let category = v["category"].as_str().unwrap_or("docs");
                    let vendor = v["vendor"].as_str().unwrap_or("custom");
                    let tool = v["tool"].as_str().unwrap_or("general");
                    let version = v["version"].as_str().unwrap_or("latest");
                    let filename = Path::new(v["filename"].as_str().unwrap_or("upload.md"))
                        .file_name()
                        .and_then(|s| s.to_str())
                        .unwrap_or("upload.md");
                    let b64 = v["content_b64"].as_str().unwrap_or("");
                    let Ok(bytes) = base64::engine::general_purpose::STANDARD.decode(b64) else {
                        respond_json(req, 400, serde_json::json!({"error": "invalid base64"}), None);
                        return;
                    };
                    let _guard = write_lock.lock().unwrap();
                    match ingest_submitted_file(&raw_root, &md_root, category, vendor, tool, version, filename, &bytes) {
                        Ok(md_rel) => respond_json(req, 200, serde_json::json!({"uploaded": md_rel}), None),
                        Err(e) => respond_json(req, 500, serde_json::json!({"error": e}), None),
                    }
                }
                _ => respond_json(req, 404, serde_json::json!({"error": "unknown endpoint"}), None),
            }
        });
    }
    Ok(())
}

fn run() -> Result<(), String> {
    let cli = Cli::parse();
    let cfg = load_cfg(cli.config.as_deref());
    let rurl = remote_url(&cfg);
    let pg_cfg = if cfg.mode == "postgres" && !cfg.postgres.dsn.is_empty() {
        Some(&cfg.postgres)
    } else {
        None
    };

    match cli.cmd {
        Cmd::InitDb { dsn } => {
            let eff = dsn.unwrap_or_else(|| cfg.postgres.dsn.clone());
            if eff.is_empty() {
                return Err("provide --dsn or set [postgres] dsn in docrag.toml".into());
            }
            pg::init_schema(&eff)?;
            println!("{}", serde_json::json!({"ok": true, "initialized": "postgres"}));
            Ok(())
        }
        Cmd::Ls { subdirs, md } => {
            let dirs = if subdirs.is_empty() { vec![String::new()] } else { subdirs };
            let multi = dirs.len() > 1;
            for sub in &dirs {
                if multi { println!("=== {} ===", if sub.is_empty() { "." } else { sub }); }
                let entries: Vec<String> = if let Some(pgc) = pg_cfg {
                    pg::pg_ls(pgc, sub)?
                } else if let Some(base) = rurl {
                    let url = format!("{base}/v1/ls?subdir={}", sub.replace('/', "%2F"));
                    let v: serde_json::Value = ureq::get(&url).call().map_err(|e| e.to_string())?.into_json().map_err(|e| e.to_string())?;
                    v["entries"].as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_default()
                } else {
                    local_ls(&md, sub)?
                };
                for e in entries { println!("{e}"); }
            }
            Ok(())
        }
        Cmd::Stat { paths, md } => {
            let items: Vec<serde_json::Value> = if let Some(pgc) = pg_cfg {
                pg::pg_stat(pgc, &paths)?
            } else if let Some(base) = rurl {
                let v: serde_json::Value = ureq::post(&format!("{base}/v1/stat"))
                    .send_json(serde_json::json!({"paths": paths}))
                    .map_err(|e| e.to_string())?
                    .into_json()
                    .map_err(|e| e.to_string())?;
                v["items"].as_array().cloned().unwrap_or_default()
            } else {
                let mut out = Vec::new();
                for p in &paths {
                    match local_stat(&md, p) {
                        Ok(v) => out.push(v),
                        Err(e) => out.push(serde_json::json!({"path": p, "error": e})),
                    }
                }
                out
            };
            println!("{}", serde_json::to_string_pretty(&items).unwrap());
            Ok(())
        }
        Cmd::Grep { patterns, md, subdir, vendor, tool, version, all_versions, files_with_matches, count, context, per_file, max_count } => {
            let multi = patterns.len() > 1;
            if let Some(pgc) = pg_cfg {
                let batches = pg::pg_grep(pgc, &patterns, vendor.as_deref(), tool.as_deref(), version.as_deref(), all_versions, &subdir, files_with_matches, count, context, per_file, max_count)?;
                for (pat, hits) in batches {
                    if multi { println!("=== {pat} ==="); }
                    for h in hits { println!("{h}"); }
                }
                return Ok(());
            }
            let eff_subdir = if !subdir.is_empty() {
                subdir
            } else if let Some(v) = vendor {
                if let Some(t) = tool {
                    if let Some(ver) = &version { format!("docs/{v}/{t}/{ver}") } else { format!("docs/{v}/{t}") }
                } else {
                    format!("docs/{v}")
                }
            } else {
                String::new()
            };
            if let Some(base) = rurl {
                let payload = if multi {
                    serde_json::json!({
                        "patterns": patterns, "subdir": eff_subdir, "version": version, "all_versions": all_versions,
                        "files_only": files_with_matches, "count_only": count,
                        "context": context, "per_file": per_file, "max_matches": max_count
                    })
                } else {
                    serde_json::json!({
                        "pattern": patterns[0], "subdir": eff_subdir, "version": version, "all_versions": all_versions,
                        "files_only": files_with_matches, "count_only": count,
                        "context": context, "per_file": per_file, "max_matches": max_count
                    })
                };
                let v: serde_json::Value = ureq::post(&format!("{base}/v1/grep"))
                    .send_json(payload)
                    .map_err(|e| e.to_string())?
                    .into_json()
                    .map_err(|e| e.to_string())?;
                if multi {
                    if let Some(batches) = v["batches"].as_array() {
                        for b in batches {
                            println!("=== {} ===", b["pattern"].as_str().unwrap_or(""));
                            if let Some(arr) = b["hits"].as_array() {
                                for h in arr { if let Some(s) = h.as_str() { println!("{s}"); } }
                            }
                        }
                    }
                } else if let Some(arr) = v["hits"].as_array() {
                    for h in arr { if let Some(s) = h.as_str() { println!("{s}"); } }
                }
                Ok(())
            } else {
                let md_dir = if !cfg.paths.md_dir.is_empty() && md == Path::new("corpus/md") {
                    PathBuf::from(&cfg.paths.md_dir)
                } else {
                    md
                };
                for pat in &patterns {
                    if multi { println!("=== {pat} ==="); }
                    let hits = local_grep(&md_dir, pat, &eff_subdir, files_with_matches, count, context, per_file, max_count)?;
                    for h in hits { println!("{h}"); }
                }
                Ok(())
            }
        }
        Cmd::Read { specs, start, end, md } => {
            let parsed: Vec<(String, usize, usize)> = specs
                .iter()
                .map(|sp| {
                    if let Some((p, range)) = sp.rsplit_once(':') {
                        if let Some((a, b)) = range.split_once('-') {
                            if let (Ok(s), Ok(e)) = (a.parse::<usize>(), b.parse::<usize>()) {
                                return (p.to_string(), s, e);
                            }
                        } else if let Ok(s) = range.parse::<usize>() {
                            return (p.to_string(), s, s + 80);
                        }
                    }
                    (sp.clone(), start, end)
                })
                .collect();

            let items: Vec<serde_json::Value> = if let Some(pgc) = pg_cfg {
                pg::pg_read(pgc, &parsed)?
            } else if let Some(base) = rurl {
                if parsed.len() > 1 {
                    let reqs: Vec<serde_json::Value> = parsed
                        .iter()
                        .map(|(p, s, e)| serde_json::json!({"path": p, "start": s, "end": e}))
                        .collect();
                    let resp: serde_json::Value = ureq::post(&format!("{base}/v1/read"))
                        .send_json(serde_json::json!({"requests": reqs}))
                        .map_err(|e| e.to_string())?
                        .into_json()
                        .map_err(|e| e.to_string())?;
                    resp["items"].as_array().cloned().unwrap_or_default()
                } else {
                    let (p, s, e) = &parsed[0];
                    let url = format!("{base}/v1/read?path={}&start={s}&end={e}", p.replace('/', "%2F"));
                    let v: serde_json::Value = ureq::get(&url)
                        .call()
                        .map_err(|e| e.to_string())?
                        .into_json()
                        .map_err(|e| e.to_string())?;
                    vec![v]
                }
            } else {
                let mut out = Vec::new();
                for (p, s, e) in &parsed {
                    out.push(local_read(&md, p, *s, *e)?);
                }
                out
            };

            for v in items {
                if let Some(err) = v["error"].as_str() {
                    println!("--- {} ERROR: {err} ---", v["path"].as_str().unwrap_or(""));
                    continue;
                }
                let meta_tag = match (v["vendor"].as_str(), v["tool"].as_str(), v["version"].as_str()) {
                    (Some(ven), Some(t), Some(ver)) => {
                        let fresh = if v["is_latest"].as_bool().unwrap_or(true) { "latest" } else { "superseded" };
                        format!(" [{ven}/{t} {ver} ({fresh})]")
                    }
                    _ => String::new(),
                };
                println!("--- {}{} (lines {}-{} of {}) ---", v["path"].as_str().unwrap_or(""), meta_tag, v["start"], v["end"], v["total_lines"]);
                if let Some(arr) = v["lines"].as_array() {
                    for l in arr {
                        if let Some(s) = l.as_str() { println!("{s}"); }
                    }
                }
            }
            Ok(())
        }
        Cmd::Sources { md, filter, json } => {
            if let Some(pgc) = pg_cfg {
                let items = pg::pg_sources(pgc)?;
                if json {
                    println!("{}", serde_json::to_string_pretty(&items).unwrap());
                } else {
                    for it in items {
                        println!(
                            "{:<10} {}/{}/{} ({} docs)",
                            it["category"].as_str().unwrap_or(""),
                            it["vendor"].as_str().unwrap_or(""),
                            it["tool"].as_str().unwrap_or(""),
                            it["version"].as_str().unwrap_or(""),
                            it["docs"].as_i64().unwrap_or(0),
                        );
                    }
                }
                return Ok(());
            }
            let text = if let Some(base) = rurl {
                let v: serde_json::Value = ureq::get(&format!("{base}/v1/manifest"))
                    .call()
                    .map_err(|e| e.to_string())
                    .and_then(|r| r.into_json().map_err(|e| e.to_string()))?;
                v["manifest"].as_str().unwrap_or("").to_string()
            } else {
                fs::read_to_string(md.join("manifest.tsv")).map_err(|e| e.to_string())?
            };
            let rows: Vec<&str> = text.lines().skip(1).collect();
            if !filter.is_empty() {
                let ft = filter.to_ascii_lowercase();
                for r in rows.into_iter().filter(|r| r.to_ascii_lowercase().contains(&ft)) {
                    println!("{r}");
                }
                Ok(())
            } else {
                let mut counts: BTreeMap<(String, String, String, String), usize> = BTreeMap::new();
                for r in rows {
                    let p: Vec<&str> = r.split('\t').collect();
                    if p.len() >= 6 {
                        *counts.entry((p[2].into(), p[3].into(), p[4].into(), p[5].into())).or_insert(0) += 1;
                    }
                }
                let items: Vec<SourceSummary> = counts
                    .into_iter()
                    .map(|((category, vendor, tool, version), docs)| SourceSummary { category, vendor, tool, version, docs })
                    .collect();
                if json {
                    println!("{}", serde_json::to_string_pretty(&items).unwrap());
                } else {
                    for it in items {
                        println!("{:<10} {}/{}/{} ({} docs)", it.category, it.vendor, it.tool, it.version, it.docs);
                    }
                }
                Ok(())
            }
        }
        Cmd::Find { queries, md } => {
            let multi = queries.len() > 1;
            if let Some(pgc) = pg_cfg {
                for (q, rows) in pg::pg_find(pgc, &queries)? {
                    if multi { println!("=== {q} ==="); }
                    for r in rows { println!("{r}"); }
                }
                return Ok(());
            }
            let text = if let Some(base) = rurl {
                let v: serde_json::Value = ureq::get(&format!("{base}/v1/manifest"))
                    .call()
                    .map_err(|e| e.to_string())
                    .and_then(|r| r.into_json().map_err(|e| e.to_string()))?;
                v["manifest"].as_str().unwrap_or("").to_string()
            } else {
                fs::read_to_string(md.join("manifest.tsv")).map_err(|e| e.to_string())?
            };
            for query in &queries {
                if multi { println!("=== {query} ==="); }
                let q = query.to_ascii_lowercase();
                for r in text.lines().skip(1).filter(|r| r.to_ascii_lowercase().contains(&q)) {
                    println!("{r}");
                }
            }
            Ok(())
        }
        Cmd::Upload { sources, name, text, category, vendor, tool, version, not_latest, user, visibility, allow_user, allow_group, raw, md } => {
            if !cfg.allow_upload {
                return Err("uploads are disabled in docrag.toml (set `allow_upload = true` on authorized uploader machines)".into());
            }
            let is_latest = !not_latest;
            let mut items: Vec<(String, Vec<u8>)> = Vec::new();
            if !sources.is_empty() {
                for src in sources {
                    if src.is_dir() {
                        for e in WalkDir::new(&src).into_iter().filter_map(|e| e.ok()).filter(|e| e.file_type().is_file()) {
                            let rel = e.path().strip_prefix(&src).unwrap().to_string_lossy().replace('\\', "/");
                            items.push((rel, fs::read(e.path()).map_err(|e| e.to_string())?));
                        }
                    } else {
                        let fname = if items.is_empty() && name.is_some() {
                            name.clone().unwrap()
                        } else {
                            src.file_name().unwrap().to_string_lossy().into_owned()
                        };
                        items.push((fname, fs::read(&src).map_err(|e| e.to_string())?));
                    }
                }
            } else {
                let body = match text {
                    Some(t) => t,
                    None => {
                        let mut s = String::new();
                        io::stdin().read_to_string(&mut s).map_err(|e| e.to_string())?;
                        s
                    }
                };
                items.push((name.unwrap_or_else(|| "uploaded.md".to_string()), body.into_bytes()));
            }

            if let Some(pgc) = pg_cfg {
                let mut results = Vec::new();
                for (rel, data) in items {
                    let doc_path = if category == "feedback" || category == "internal" {
                        format!("{category}/{rel}")
                    } else {
                        format!("{category}/{vendor}/{tool}/{version}/{rel}")
                    };
                    let body = String::from_utf8_lossy(&data);
                    results.push(pg::pg_upsert_doc(
                        pgc, &doc_path, &body, &category, &vendor, &tool, &version, is_latest, &visibility, &allow_user, &allow_group
                    )?);
                }
                println!("{}", serde_json::to_string_pretty(&serde_json::json!({"mode": "postgres", "results": results})).unwrap());
                Ok(())
            } else if let Some(base) = rurl {
                let mut results = Vec::new();
                for (rel, data) in items {
                    let b64 = base64::engine::general_purpose::STANDARD.encode(data);
                    let resp: serde_json::Value = ureq::post(&format!("{base}/v1/upload"))
                        .send_json(serde_json::json!({
                            "user": user, "category": category, "vendor": vendor, "tool": tool,
                            "version": version, "is_latest": is_latest, "visibility": visibility,
                            "allowed_users": allow_user, "allowed_groups": allow_group,
                            "filename": rel, "content_b64": b64
                        }))
                        .map_err(|e| e.to_string())?
                        .into_json()
                        .map_err(|e| e.to_string())?;
                    results.push(resp);
                }
                println!("{}", serde_json::to_string_pretty(&serde_json::json!({"mode": "remote", "results": results})).unwrap());
                Ok(())
            } else {
                let mut written = Vec::new();
                for (rel, data) in items {
                    written.push(ingest_submitted_file(&raw, &md, &category, &vendor, &tool, &version, &rel, &data)?);
                }
                println!("{}", serde_json::to_string_pretty(&serde_json::json!({"mode": "local", "is_latest": is_latest, "written": written})).unwrap());
                Ok(())
            }
        }
        Cmd::Image { images, md, out_dir } => {
            // Fetch or resolve raw PNGs so the AI inspects them directly (zero cached VLM bias)
            for rel in &images {
                if let Some(base) = rurl {
                    let url = format!("{base}/v1/image?path={}", rel.replace('/', "%2F"));
                    let resp = ureq::get(&url).call().map_err(|e| format!("image fetch {rel}: {e}"))?;
                    let mut bytes = Vec::new();
                    resp.into_reader().read_to_end(&mut bytes).map_err(|e| e.to_string())?;
                    let dest_dir = out_dir.clone().unwrap_or_else(|| std::env::temp_dir().join("docrag_images"));
                    fs::create_dir_all(&dest_dir).map_err(|e| e.to_string())?;
                    let fname = Path::new(rel).file_name().and_then(|s| s.to_str()).unwrap_or("figure.png");
                    let out_path = dest_dir.join(fname);
                    fs::write(&out_path, bytes).map_err(|e| e.to_string())?;
                    println!("{}", out_path.display());
                } else {
                    let p = safe_join(&md, rel)?;
                    println!("{}", p.display());
                }
            }
            Ok(())
        }
        Cmd::Serve { raw, md, host, port, vlm_url, vlm_model, memory, snapshot } => {
            if memory {
                run_serve_memory(md, snapshot, host, port, vlm_url.unwrap_or_default(), vlm_model.unwrap_or_default())
            } else {
                run_serve(raw, md, host, port, vlm_url.unwrap_or_default(), vlm_model.unwrap_or_default())
            }
        }
    }
}

fn main() {
    if let Err(e) = run() {
        eprintln!("docrag error: {e}");
        std::process::exit(1);
    }
}
