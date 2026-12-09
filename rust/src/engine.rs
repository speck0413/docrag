//! Federated execution over configured sources (local folders and docrag servers).
//! Shared by the CLI, the MCP server and the HTTP server.

use crate::search;
use crate::store::{self, GrepMatch, GrepOpts};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{BTreeSet, HashMap};
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::Duration;

#[derive(Debug, Default, Deserialize, Clone)]
pub struct Config {
    #[serde(default)]
    pub mode: String,
    #[serde(default)]
    pub server_url: String,
    /// Offer `ingest` (standalone: runs `docrag-ingest` here; server: accept uploads).
    #[serde(default)]
    pub allow_upload: bool,
    /// Semantic search over the index `docrag-ingest` builds. Off unless set.
    #[serde(default)]
    pub search: bool,
    /// Largest file `docrag ingest` uploads, and the server accepts, in MB (default 1024 = 1 GB).
    #[serde(default = "default_max_upload_mb")]
    pub max_upload_mb: u64,
    /// Server: conversions run at once; further uploads wait their turn (default 4).
    #[serde(default = "default_max_conversions")]
    pub max_conversions: usize,
    /// How to run the Python ingestion pipeline (default `["docrag-ingest"]`).
    #[serde(default)]
    pub ingest_command: Vec<String>,
    #[serde(default)]
    pub paths: PathsConfig,
    #[serde(default)]
    pub sources: Vec<SourceConfig>,
}

fn default_max_conversions() -> usize {
    4
}

fn default_max_upload_mb() -> u64 {
    1024
}

impl Config {
    pub fn max_upload_bytes(&self) -> u64 {
        self.max_upload_mb.saturating_mul(1024 * 1024)
    }
}

#[derive(Debug, Default, Deserialize, Clone)]
pub struct PathsConfig {
    #[serde(default)]
    pub raw_dir: String,
    #[serde(default)]
    pub md_dir: String,
}

#[derive(Debug, Default, Deserialize, Clone)]
pub struct SourceConfig {
    #[serde(default)]
    pub name: String,
    #[serde(rename = "type", default)]
    pub kind: String,
    #[serde(default)]
    pub md_dir: String,
    #[serde(default)]
    pub raw_dir: String,
    #[serde(default)]
    pub url: String,
}

#[derive(Debug, Clone)]
pub enum Source {
    Local { name: String, md_dir: PathBuf, raw_dir: PathBuf },
    Remote { name: String, url: String },
}

impl Source {
    pub fn name(&self) -> &str {
        match self {
            Source::Local { name, .. } | Source::Remote { name, .. } => name,
        }
    }
}

pub fn load_config(path: Option<&Path>) -> Result<Config, String> {
    let p = path.unwrap_or_else(|| Path::new("docrag.toml"));
    match fs::read_to_string(p) {
        Ok(s) => toml::from_str(&s).map_err(|e| format!("{}: {e}", p.display())),
        Err(_) if path.is_none() => Ok(toml::from_str("").unwrap()),
        Err(e) => Err(format!("{}: {e}", p.display())),
    }
}

fn default_raw(md: &Path) -> PathBuf {
    md.parent().unwrap_or(Path::new(".")).join("raw")
}

pub fn resolve_sources(cfg: &Config, md: Option<&Path>, raw: Option<&Path>) -> Vec<Source> {
    if let Some(md) = md {
        let raw_dir = raw.map(PathBuf::from).unwrap_or_else(|| default_raw(md));
        return vec![Source::Local { name: "local".into(), md_dir: md.to_path_buf(), raw_dir }];
    }
    if !cfg.sources.is_empty() {
        return cfg
            .sources
            .iter()
            .enumerate()
            .map(|(i, s)| {
                let name = if s.name.is_empty() { format!("source-{}", i + 1) } else { s.name.clone() };
                if s.kind == "remote" {
                    Source::Remote { name, url: s.url.trim_end_matches('/').to_string() }
                } else {
                    let md_dir = PathBuf::from(if s.md_dir.is_empty() { "corpus/md" } else { &s.md_dir });
                    let raw_dir = if s.raw_dir.is_empty() { default_raw(&md_dir) } else { PathBuf::from(&s.raw_dir) };
                    Source::Local { name, md_dir, raw_dir }
                }
            })
            .collect();
    }
    if cfg.mode == "remote" {
        return vec![Source::Remote { name: "remote".into(), url: cfg.server_url.trim_end_matches('/').to_string() }];
    }
    let md_dir = PathBuf::from(if cfg.paths.md_dir.is_empty() { "corpus/md" } else { &cfg.paths.md_dir });
    let raw_dir = raw.map(PathBuf::from).unwrap_or_else(|| {
        if cfg.paths.raw_dir.is_empty() { default_raw(&md_dir) } else { PathBuf::from(&cfg.paths.raw_dir) }
    });
    vec![Source::Local { name: "local".into(), md_dir, raw_dir }]
}

// ---------- HTTP client ----------

pub fn pct_encode(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

pub fn pct_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'+' => out.push(b' '),
            b'%' if i + 2 < b.len() => {
                let hex = std::str::from_utf8(&b[i + 1..i + 3]).ok().and_then(|h| u8::from_str_radix(h, 16).ok());
                match hex {
                    Some(v) => {
                        out.push(v);
                        i += 2;
                    }
                    None => out.push(b'%'),
                }
            }
            c => out.push(c),
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn agent(timeout_s: u64) -> ureq::Agent {
    ureq::AgentBuilder::new().timeout(Duration::from_secs(timeout_s)).build()
}

/// Error from a remote call: `Unreachable` is warned about and skipped, `Rejected` is a real error.
pub enum RemoteErr {
    Unreachable(String),
    Rejected(u16, String),
}

fn remote_json(req: Result<ureq::Response, ureq::Error>) -> Result<Value, RemoteErr> {
    match req {
        Ok(r) => r.into_json::<Value>().map_err(|e| RemoteErr::Unreachable(e.to_string())),
        Err(ureq::Error::Status(code, r)) => {
            let body: Value = r.into_json().unwrap_or(json!({}));
            Err(RemoteErr::Rejected(code, body["error"].as_str().unwrap_or("request rejected").to_string()))
        }
        Err(e) => Err(RemoteErr::Unreachable(e.to_string())),
    }
}

pub fn remote_get(url: &str, path: &str) -> Result<Value, RemoteErr> {
    remote_json(agent(60).get(&format!("{url}{path}")).call())
}

pub fn remote_post(url: &str, path: &str, body: Value) -> Result<Value, RemoteErr> {
    remote_json(agent(300).post(&format!("{url}{path}")).send_json(body))
}

pub fn remote_health(url: &str) -> Option<Value> {
    agent(2).get(&format!("{url}/v1/health")).call().ok()?.into_json().ok()
}

fn warn(source: &str, err: &str) {
    eprintln!("docrag warning: source '{source}' unreachable: {err}");
}

// ---------- engine ----------

pub struct Engine {
    pub sources: Vec<Source>,
    /// `search = true`: local sources may be searched (remote servers decide for themselves).
    pub search: bool,
}

pub struct GrepArgs {
    pub subdir: String,
    pub vendor: Option<String>,
    pub tool: Option<String>,
    pub versions: Vec<String>,
    pub all_versions: bool,
    pub ignore_case: bool,
    pub files_only: bool,
    pub count_only: bool,
    pub context: usize,
}

fn plural(n: usize, one: &str, many: &str) -> String {
    format!("{n} {}", if n == 1 { one } else { many })
}

fn label(federated: bool, source: &str, v: &Value) -> String {
    let fresh = if v["is_latest"].as_bool().unwrap_or(true) { "latest" } else { "superseded" };
    let base = format!(
        "{}/{} {} ({fresh})",
        v["vendor"].as_str().unwrap_or("general"),
        v["tool"].as_str().unwrap_or("general"),
        v["version"].as_str().unwrap_or("v1.0")
    );
    if federated { format!("{source} | {base}") } else { base }
}

impl Engine {
    fn federated(&self) -> bool {
        self.sources.len() > 1
    }

    pub fn ls(&self, subdirs: &[String]) -> String {
        let dirs: Vec<String> = if subdirs.is_empty() { vec![String::new()] } else { subdirs.to_vec() };
        let mut out = Vec::new();
        for sub in &dirs {
            if dirs.len() > 1 {
                out.push(format!("=== {} ===", if sub.is_empty() { "." } else { sub }));
            }
            let mut entries = BTreeSet::new();
            for src in &self.sources {
                match src {
                    Source::Local { md_dir, .. } => entries.extend(store::local_ls(md_dir, sub).unwrap_or_default()),
                    Source::Remote { name, url } => match remote_get(url, &format!("/v1/ls?subdir={}", pct_encode(sub))) {
                        Ok(v) => entries.extend(v["entries"].as_array().into_iter().flatten().filter_map(|x| x.as_str().map(String::from))),
                        Err(RemoteErr::Unreachable(e)) => warn(name, &e),
                        Err(RemoteErr::Rejected(..)) => {}
                    },
                }
            }
            out.extend(entries);
        }
        out.join("\n")
    }

    pub fn stat(&self, paths: &[String]) -> String {
        let mut by_path: HashMap<String, Value> = HashMap::new();
        for src in &self.sources {
            let items: Vec<Value> = match src {
                Source::Local { md_dir, .. } => paths.iter().map(|p| store::local_stat(md_dir, p)).collect(),
                Source::Remote { name, url } => match remote_post(url, "/v1/stat", json!({"paths": paths})) {
                    Ok(v) => v["items"].as_array().cloned().unwrap_or_default(),
                    Err(RemoteErr::Unreachable(e)) => {
                        warn(name, &e);
                        Vec::new()
                    }
                    Err(_) => Vec::new(),
                },
            };
            for mut it in items {
                if it.get("error").is_some() {
                    continue;
                }
                if let Some(p) = it["path"].as_str().map(String::from) {
                    if self.federated() {
                        it["source"] = json!(src.name());
                    }
                    by_path.entry(p).or_insert(it);
                }
            }
        }
        let ordered: Vec<Value> = paths
            .iter()
            .map(|p| {
                let k = p.trim_start_matches('/');
                by_path.get(k).cloned().unwrap_or_else(|| json!({"path": k, "error": "not found"}))
            })
            .collect();
        serde_json::to_string_pretty(&ordered).unwrap()
    }

    pub fn grep(&self, patterns: &[String], a: &GrepArgs) -> Result<String, String> {
        let opts = GrepOpts {
            subdir: &a.subdir,
            vendor: a.vendor.as_deref(),
            tool: a.tool.as_deref(),
            versions: &a.versions,
            all_versions: a.all_versions,
            ignore_case: a.ignore_case,
            files_only: a.files_only,
            count_only: a.count_only,
            context: a.context,
        };
        let mut out = Vec::new();
        for pat in patterns {
            if patterns.len() > 1 {
                out.push(format!("=== {pat} ==="));
            }
            let mut merged: Vec<(GrepMatch, Vec<String>)> = Vec::new();
            let mut by_key: HashMap<String, usize> = HashMap::new();
            for src in &self.sources {
                let res: Vec<GrepMatch> = match src {
                    Source::Local { md_dir, .. } => store::local_grep(md_dir, pat, &opts)?,
                    Source::Remote { name, url } => {
                        let body = json!({
                            "pattern": pat, "subdir": a.subdir, "vendor": a.vendor, "tool": a.tool,
                            "versions": a.versions, "all_versions": a.all_versions, "ignore_case": a.ignore_case,
                            "files_only": a.files_only, "count_only": a.count_only, "context": a.context,
                        });
                        match remote_post(url, "/v1/grep", body) {
                            Ok(v) => serde_json::from_value(v["matches"].clone()).unwrap_or_default(),
                            Err(RemoteErr::Unreachable(e)) => {
                                warn(name, &e);
                                Vec::new()
                            }
                            Err(RemoteErr::Rejected(_, e)) => return Err(format!("{name}: {e}")),
                        }
                    }
                };
                for m in res {
                    let lab = label(self.federated(), src.name(), &serde_json::to_value(&m).unwrap());
                    let key = if m.raw_sha256.is_empty() { m.path.clone() } else { m.raw_sha256.clone() };
                    match by_key.get(&key) {
                        Some(&i) => {
                            if !merged[i].1.contains(&lab) {
                                merged[i].1.push(lab);
                            }
                        }
                        None => {
                            by_key.insert(key, merged.len());
                            merged.push((m, vec![lab]));
                        }
                    }
                }
            }
            merged.sort_by(|a, b| b.0.priority.total_cmp(&a.0.priority).then_with(|| a.0.path.cmp(&b.0.path)));
            let total: usize = merged.iter().map(|(m, _)| m.match_count).sum();
            out.push(format!(
                "{} in {} across {}",
                plural(total, "match", "matches"),
                plural(merged.len(), "file", "files"),
                plural(self.sources.len(), "source", "sources")
            ));
            for (m, labels) in merged {
                let tag = format!("[{}]", labels.join(", "));
                for line in m.lines {
                    out.push(format!("{tag} {line}"));
                }
            }
        }
        Ok(out.join("\n"))
    }

    pub fn read(&self, specs: &[String], default_start: usize, default_end: usize) -> String {
        let mut out = Vec::new();
        for sp in specs {
            let (p, s, e) = parse_read_spec(sp, default_start, default_end);
            let mut found: Option<(String, Value)> = None;
            for src in &self.sources {
                let it = match src {
                    Source::Local { md_dir, .. } => store::local_read(md_dir, &p, s, e),
                    Source::Remote { name, url } => {
                        match remote_get(url, &format!("/v1/read?path={}&start={s}&end={e}", pct_encode(&p))) {
                            Ok(v) => v,
                            Err(RemoteErr::Unreachable(err)) => {
                                warn(name, &err);
                                continue;
                            }
                            Err(_) => continue,
                        }
                    }
                };
                if it.get("error").is_none() {
                    found = Some((src.name().to_string(), it));
                    break;
                }
            }
            match found {
                Some((sname, it)) => {
                    out.push(format!(
                        "--- {} [{}] (lines {}-{} of {}) ---",
                        it["path"].as_str().unwrap_or(&p),
                        label(self.federated(), &sname, &it),
                        it["start"].as_u64().unwrap_or(1),
                        it["end"].as_u64().unwrap_or(0),
                        it["total_lines"].as_u64().unwrap_or(0)
                    ));
                    out.extend(it["lines"].as_array().into_iter().flatten().filter_map(|l| l.as_str().map(String::from)));
                }
                None => out.push(format!("--- {p} ERROR: not found ---")),
            }
        }
        out.join("\n")
    }

    pub fn find(&self, queries: &[String]) -> String {
        let mut out = Vec::new();
        for q in queries {
            if queries.len() > 1 {
                out.push(format!("=== {q} ==="));
            }
            let mut merged: Vec<(Value, Vec<String>)> = Vec::new();
            let mut by_key: HashMap<String, usize> = HashMap::new();
            for src in &self.sources {
                let items: Vec<Value> = match src {
                    Source::Local { md_dir, .. } => store::local_find(md_dir, q),
                    Source::Remote { name, url } => match remote_get(url, &format!("/v1/find?q={}", pct_encode(q))) {
                        Ok(v) => v["items"].as_array().cloned().unwrap_or_default(),
                        Err(RemoteErr::Unreachable(e)) => {
                            warn(name, &e);
                            Vec::new()
                        }
                        Err(_) => Vec::new(),
                    },
                };
                for it in items {
                    let lab = label(self.federated(), src.name(), &it);
                    let sha = it["raw_sha256"].as_str().unwrap_or("");
                    let key = if sha.is_empty() { it["md_path"].as_str().unwrap_or("").to_string() } else { sha.to_string() };
                    match by_key.get(&key) {
                        Some(&i) => {
                            if !merged[i].1.contains(&lab) {
                                merged[i].1.push(lab);
                            }
                        }
                        None => {
                            by_key.insert(key, merged.len());
                            merged.push((it, vec![lab]));
                        }
                    }
                }
            }
            for (it, labels) in merged {
                out.push(format!(
                    "[{}] {}\t{}",
                    labels.join(", "),
                    it["md_path"].as_str().unwrap_or(""),
                    it["title"].as_str().unwrap_or("")
                ));
            }
        }
        out.join("\n")
    }

    pub fn sources_list(&self, filter: &str, as_json: bool) -> String {
        let mut all = Vec::new();
        for src in &self.sources {
            let mut items: Vec<Value> = match src {
                Source::Local { md_dir, .. } => store::local_sources(md_dir),
                Source::Remote { name, url } => match remote_get(url, "/v1/sources") {
                    Ok(v) => v["sources"].as_array().cloned().unwrap_or_default(),
                    Err(RemoteErr::Unreachable(e)) => {
                        warn(name, &e);
                        Vec::new()
                    }
                    Err(_) => Vec::new(),
                },
            };
            if self.federated() {
                for it in &mut items {
                    it["source"] = json!(src.name());
                }
            }
            all.extend(items);
        }
        let ft = filter.to_lowercase();
        let filtered: Vec<Value> = all.into_iter().filter(|it| ft.is_empty() || it.to_string().to_lowercase().contains(&ft)).collect();
        if as_json {
            return serde_json::to_string_pretty(&filtered).unwrap();
        }
        filtered
            .iter()
            .map(|it| {
                let fresh = if it["is_latest"].as_bool().unwrap_or(true) { "latest" } else { "superseded" };
                let prefix = it["source"].as_str().map(|s| format!("[{s}] ")).unwrap_or_default();
                format!(
                    "{prefix}{:10} {}/{}/{} ({fresh}, {})",
                    it["category"].as_str().unwrap_or("docs"),
                    it["vendor"].as_str().unwrap_or("general"),
                    it["tool"].as_str().unwrap_or("general"),
                    it["version"].as_str().unwrap_or("v1.0"),
                    plural(it["docs"].as_u64().unwrap_or(0) as usize, "doc", "docs")
                )
            })
            .collect::<Vec<_>>()
            .join("\n")
    }

    /// Figure bytes and a local path holding them (remote figures are saved under the temp dir, keeping their store path).
    pub fn image(&self, rel: &str) -> Result<(PathBuf, Vec<u8>), String> {
        for src in &self.sources {
            match src {
                Source::Local { md_dir, .. } => {
                    if let Ok(p) = store::safe_join(md_dir, rel) {
                        if let Ok(b) = fs::read(&p) {
                            return Ok((p, b));
                        }
                    }
                }
                Source::Remote { name, url } => {
                    match agent(60).get(&format!("{url}/v1/image?path={}", pct_encode(rel))).call() {
                        Ok(resp) => {
                            let mut bytes = Vec::new();
                            if resp.into_reader().read_to_end(&mut bytes).is_ok() {
                                let clean = store::clean_rel_name(rel.trim_start_matches('/'))?;
                                let dest = std::env::temp_dir().join("docrag_images").join(name).join(clean);
                                fs::create_dir_all(dest.parent().unwrap()).map_err(|e| e.to_string())?;
                                fs::write(&dest, &bytes).map_err(|e| e.to_string())?;
                                return Ok((dest, bytes));
                            }
                        }
                        Err(ureq::Error::Status(..)) => {}
                        Err(e) => warn(name, &e.to_string()),
                    }
                }
            }
        }
        Err(format!("image not found: {rel}"))
    }

    /// Whether any source has a search index (remote servers are asked, briefly).
    pub fn has_search(&self) -> bool {
        self.sources.iter().any(|s| match s {
            Source::Local { md_dir, .. } => self.search && search::has_index(md_dir),
            Source::Remote { url, .. } => remote_health(url).map(|h| h["search"] == json!(true)).unwrap_or(false),
        })
    }

    pub fn search(&self, query: &str, limit: usize, versions: &[String], all_versions: bool) -> Result<String, String> {
        let opts = search::SearchOpts { limit, versions, all_versions };
        let mut qvec: Option<Vec<f32>> = None;
        let mut lists: Vec<(String, Vec<Value>)> = Vec::new();
        for src in &self.sources {
            let hits = match src {
                Source::Local { md_dir, .. } => {
                    if !self.search || !search::has_index(md_dir) {
                        continue;
                    }
                    if qvec.is_none() {
                        let mut emb = search::Embedder::load()?;
                        qvec = emb.embed(&[query.to_string()])?.pop();
                    }
                    search::local_search(md_dir, qvec.as_ref().unwrap(), &opts)
                }
                Source::Remote { name, url } => {
                    let body = json!({"query": query, "limit": limit, "versions": versions, "all_versions": all_versions});
                    match remote_post(url, "/v1/search", body) {
                        Ok(v) => v["hits"].as_array().cloned().unwrap_or_default(),
                        Err(RemoteErr::Unreachable(e)) => {
                            warn(name, &e);
                            continue;
                        }
                        Err(RemoteErr::Rejected(..)) => continue,
                    }
                }
            };
            lists.push((src.name().to_string(), hits));
        }
        Ok(format_search(&fuse(lists, self.federated(), limit), self.sources.len()))
    }
}

pub fn parse_read_spec(sp: &str, default_start: usize, default_end: usize) -> (String, usize, usize) {
    if let Some((p, r)) = sp.rsplit_once(':') {
        if let Some((a, b)) = r.split_once('-') {
            if let (Ok(s), Ok(e)) = (a.parse::<usize>(), b.parse::<usize>()) {
                return (p.to_string(), s, e);
            }
        } else if let Ok(s) = r.parse::<usize>() {
            return (p.to_string(), s, s);
        }
    }
    (sp.to_string(), default_start, default_end)
}

/// Reciprocal-rank fusion (k = 60) across sources, deduped by original hash + line range.
pub fn fuse(lists: Vec<(String, Vec<Value>)>, federated: bool, limit: usize) -> Vec<(f64, Value, Vec<String>)> {
    let mut merged: Vec<(f64, Value, Vec<String>)> = Vec::new();
    let mut by_key: HashMap<String, usize> = HashMap::new();
    for (sname, hits) in lists {
        for (rank, h) in hits.into_iter().enumerate() {
            let rrf = 1.0 / (60.0 + (rank + 1) as f64);
            let lab = label(federated, &sname, &h);
            let sha = h["raw_sha256"].as_str().unwrap_or("");
            let id = if sha.is_empty() { h["md_path"].as_str().unwrap_or("").to_string() } else { sha.to_string() };
            let key = format!("{id}:{}-{}", h["start"], h["end"]);
            match by_key.get(&key) {
                Some(&i) => {
                    merged[i].0 += rrf;
                    if !merged[i].2.contains(&lab) {
                        merged[i].2.push(lab);
                    }
                }
                None => {
                    by_key.insert(key, merged.len());
                    merged.push((rrf, h, vec![lab]));
                }
            }
        }
    }
    merged.sort_by(|a, b| {
        b.0.total_cmp(&a.0)
            .then_with(|| a.1["md_path"].as_str().cmp(&b.1["md_path"].as_str()))
            .then_with(|| a.1["start"].as_u64().cmp(&b.1["start"].as_u64()))
    });
    merged.truncate(limit);
    merged
}

pub fn format_search(hits: &[(f64, Value, Vec<String>)], n_sources: usize) -> String {
    let mut out = vec![format!("{} across {}", plural(hits.len(), "result", "results"), plural(n_sources, "source", "sources"))];
    for (_, h, labels) in hits {
        let first = h["first_line"].as_str().unwrap_or("");
        let loc = format!("[{}] {}:{}-{}", labels.join(", "), h["md_path"].as_str().unwrap_or(""), h["start"], h["end"]);
        out.push(if first.is_empty() { loc } else { format!("{loc} {first}") });
    }
    out.join("\n")
}
