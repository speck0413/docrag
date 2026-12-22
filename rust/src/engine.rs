//! Federated execution over configured sources (local folders and docrag servers).
//! Shared by the CLI, the MCP server and the HTTP server.

use crate::filters::{self, Counts, Filters, Miss, Selection, Versions};
use crate::search;
use crate::store::{self, GrepMatch, GrepOpts};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

#[derive(Debug, Default, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Config {
    #[serde(default)]
    pub allow_originals: Vec<String>,
    /// Read by the GitHub import (`rust/src/sync/github.rs`).
    #[serde(default)]
    pub github_base_url: String,
    #[serde(default)]
    pub github_token_env: String,
    #[serde(default = "default_categories")]
    pub categories: Vec<String>,
    #[serde(default = "default_warning")]
    pub warn_unscoped_docs: usize,
    #[serde(default)]
    pub mode: String,
    #[serde(default)]
    pub server_url: String,
    /// Offer `ingest` (standalone: runs `docrag add` here; server: accept uploads).
    #[serde(default)]
    pub allow_upload: bool,
    /// Semantic search over the index the writer builds. Off unless set.
    #[serde(default)]
    pub search: bool,
    /// Largest file `docrag ingest` uploads, and the server accepts, in MB (default 1024 = 1 GB).
    #[serde(default = "default_max_upload_mb")]
    pub max_upload_mb: u64,
    #[serde(default = "default_archive_files")]
    pub max_archive_files: u64,
    #[serde(default = "default_unpacked_gb")]
    pub max_unpacked_gb: u64,
    /// Server: conversions run at once; further uploads wait their turn (default 4).
    #[serde(default = "default_max_conversions")]
    pub max_conversions: usize,
    #[serde(default = "default_conversion_timeout")]
    pub conversion_timeout_secs: u64,
    pub docmill_binary: Option<String>,
    #[serde(default)]
    pub paths: PathsConfig,
    #[serde(default)]
    pub sources: Vec<SourceConfig>,
    #[serde(skip)]
    read_default: PathBuf,
    #[serde(skip)]
    pub config_path: Option<PathBuf>,
}

/// Keys of docrag 0.4 that chose its Python writer, its converter, exporter and indexer. docrag now converts with
/// docmill and writes and indexes the store itself, so a configuration that still names one is refused.
const REMOVED_KEYS: [&str; 5] = ["writer", "ingest_command", "converter", "exporter", "indexer"];

fn default_categories() -> Vec<String> {
    store::CATEGORIES.map(String::from).to_vec()
}
fn default_warning() -> usize {
    50_000
}

pub fn check_category(categories: &[String], category: &str, server: bool) -> Result<(), String> {
    if categories.iter().any(|c| c == category) {
        return Ok(());
    }
    let list = if categories.is_empty() {
        "none".into()
    } else {
        categories.join(", ")
    };
    let advice = if server {
        "Ask the server operator to add it to categories in the server's docrag.toml."
    } else {
        "Add it to categories above [paths] in docrag.toml."
    };
    Err(format!("Unknown category '{category}'. Configured categories: {list}. Pass --category with a configured name. {advice}"))
}

fn default_archive_files() -> u64 {
    1_000_000
}
fn default_unpacked_gb() -> u64 {
    64
}

fn default_conversion_timeout() -> u64 {
    3600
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
#[serde(deny_unknown_fields)]
pub struct PathsConfig {
    #[serde(default)]
    pub writer: bool,
    #[serde(default)]
    paths: Vec<String>,
    #[serde(default)]
    supplemental: bool,
    #[serde(default)]
    pub raw_dir: String,
    #[serde(default)]
    pub archive_dir: String,
    #[serde(default)]
    pub md_dir: String,
}

#[derive(Debug, Default, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct SourceConfig {
    #[serde(default)]
    paths: Vec<String>,
    #[serde(default)]
    supplemental: bool,
    #[serde(default)]
    pub name: String,
    #[serde(rename = "type", default)]
    pub kind: String,
    #[serde(default)]
    pub md_dir: String,
    #[serde(default)]
    pub raw_dir: String,
    #[serde(default)]
    pub archive_dir: String,
    #[serde(default)]
    pub url: String,
}

#[derive(Debug, Clone)]
pub enum Source {
    Local {
        name: String,
        md_dir: PathBuf,
        originals: store::Originals,
    },
    Remote {
        name: String,
        url: String,
    },
}

impl Source {
    pub fn name(&self) -> &str {
        match self {
            Source::Local { name, .. } | Source::Remote { name, .. } => name,
        }
    }
}

pub fn load_config(path: Option<&Path>) -> Result<Config, String> {
    let env_path = std::env::var_os("DOCRAG_CONFIG").map(PathBuf::from);
    let path = path.or(env_path.as_deref());
    let p = path.unwrap_or_else(|| Path::new("docrag.toml"));
    match fs::read_to_string(p) {
        Ok(s) => {
            let mut table: toml::Table = toml::from_str(&s).map_err(|e| format!("{}: {e}", p.display()))?;
            for key in [
                "mode",
                "server_url",
                "allow_upload",
                "search",
                "max_upload_mb",
                "max_archive_files",
                "max_unpacked_gb",
                "max_conversions",
                "conversion_timeout_secs",
            ] {
                if let Some(value) = table
                    .get_mut("paths")
                    .and_then(|v| v.as_table_mut())
                    .and_then(|t| t.remove(key))
                {
                    if table.insert(key.into(), value).is_some() {
                        return Err(format!("Duplicate {key}. Keep only the global value above [paths]."));
                    }
                    eprintln!("Deprecated {key} under [paths]. Move {key} above [paths].");
                }
            }
            if table
                .get("warn_unscoped_docs")
                .is_some_and(|v| v.as_integer().is_none_or(|n| n < 0))
            {
                return Err("Set warn_unscoped_docs to a nonnegative integer in docrag.toml.".into());
            }
            let sources = table
                .get("sources")
                .and_then(|v| v.as_array())
                .map(Vec::as_slice)
                .unwrap_or_default();
            for section in std::iter::once(&table)
                .chain(table.get("paths").and_then(|v| v.as_table()))
                .chain(sources.iter().filter_map(|v| v.as_table()))
            {
                for key in ["md_dir", "raw_dir", "archive_dir", "server_url", "url"] {
                    if section.get(key).and_then(|v| v.as_str()).is_some_and(|s| s.trim().is_empty()) {
                        let kind = if matches!(key, "url" | "server_url") { "URL" } else { "path" };
                        return Err(format!("Set {key} to a non-empty {kind}."));
                    }
                }
            }
            // `writer` stays in [paths] (local writes beside other sources); above [paths] it chose the 0.4 writer.
            for key in REMOVED_KEYS {
                let under_paths = key != "writer"
                    && table.get("paths").and_then(|v| v.as_table()).is_some_and(|t| t.contains_key(key));
                if table.contains_key(key) || under_paths {
                    let hint = if key == "writer" {
                        " To allow local writes beside other sources, put writer = true in [paths] beside md_dir."
                    } else {
                        ""
                    };
                    return Err(format!(
                        "Remove {key} from {}. docrag converts with docmill and writes and indexes the store itself \
                         since 0.5.0, so {key} no longer applies.{hint}",
                        p.display()
                    ));
                }
            }
            if let Some(paths) = table.get("paths").and_then(|v| v.as_table()) {
                if paths.get("writer").is_some_and(|v| !v.is_bool()) {
                    return Err("Set writer in [paths] to true or false.".into());
                }
                if paths.contains_key("writer") && paths.get("md_dir").and_then(|v| v.as_str()).unwrap_or("").is_empty()
                {
                    return Err("Set writer alongside md_dir in [paths].".into());
                }
            }
            let paths = table.get("paths");
            let remote = table.contains_key("server_url")
                || table.get("mode").and_then(|v| v.as_str()) == Some("remote");
            let local = ["md_dir", "raw_dir", "archive_dir"].iter()
                .any(|key| paths.and_then(|p| p.get(key)).is_some());
            let writer = paths.and_then(|p| p.get("writer")).and_then(|v| v.as_bool()) == Some(true);
            let stores = [remote, local, !sources.is_empty()];
            if stores.into_iter().filter(|v| *v).count() > 1 && !writer {
                return Err("Keep only one store configuration or set writer = true beside md_dir in [paths] for local writes.".into());
            }
            for src in sources {
                if src.get("type").and_then(|v| v.as_str()) == Some("remote") {
                    if src.get("md_dir").is_some() || src.get("raw_dir").is_some() || src.get("archive_dir").is_some() {
                        return Err("Remove md_dir, raw_dir and archive_dir from remote sources.".into());
                    }
                } else if src.get("url").is_some() {
                    return Err(r#"Add type = "remote" to the source with url."#.into());
                }
            }
            let mut cfg: Config = toml::Value::Table(table)
                .try_into()
                .map_err(|e| format!("{}: {e}", p.display()))?;
            if cfg.allow_originals.iter().any(|s| s.split('/').count() != 3 || !s.split('/').all(store::component)) {
                return Err("Set allow_originals to exact category/vendor/tool names.".into());
            }
            if !cfg.categories.iter().all(|v| store::component(v)) {
                return Err("Set categories to a list of portable single-component names in docrag.toml.".into());
            }
            for path in cfg
                .paths
                .paths
                .iter_mut()
                .chain(cfg.sources.iter_mut().flat_map(|s| &mut s.paths))
            {
                if path.trim().is_empty() {
                    return Err("Set paths to non-empty store paths or remove the blank entry.".into());
                }
                *path = filters::normalize_config(path)?;
            }
            let config_path = std::path::absolute(p).map_err(|e| e.to_string())?;
            let base = config_path.parent().ok_or("Choose a configuration file.")?;
            cfg.read_default = base.join("corpus/md");
            cfg.config_path = Some(p.to_owned());
            let resolve = |md: &mut String, raw: &mut String, archive: &mut String| {
                for path in [md, raw, archive] {
                    if !path.is_empty() {
                        *path = base.join(&*path).to_string_lossy().into_owned();
                    }
                }
            };
            resolve(&mut cfg.paths.md_dir, &mut cfg.paths.raw_dir, &mut cfg.paths.archive_dir);
            for src in &mut cfg.sources {
                if src.kind != "remote" && src.md_dir.trim().is_empty() {
                    return Err("Set md_dir to a non-empty path for every local source.".into());
                }
                resolve(&mut src.md_dir, &mut src.raw_dir, &mut src.archive_dir);
            }
            if !(1..=u64::MAX / 1048576).contains(&cfg.conversion_timeout_secs) {
                return Err("Set conversion_timeout_secs to a positive integer within range.".into());
            }
            if remote && !cfg.server_url.split_once("://").is_some_and(|(proto, host)| {
                matches!(proto, "http" | "https") && !host.trim_matches(['/', ' ']).is_empty()
            }) {
                return Err("Set server_url for remote mode.".into());
            }
            if cfg.docmill_binary.as_ref().is_some_and(|s| s.trim().is_empty()) {
                return Err("Set docmill_binary to a nonempty executable path.".into());
            }
            if !matches!(cfg.mode.as_str(), "" | "standalone" | "remote") {
                return Err("Set mode to standalone or remote.".into());
            }
            if !(1..=u64::MAX / 1048576).contains(&cfg.max_upload_mb) {
                return Err("Set max_upload_mb to a positive integer within range.".into());
            }
            if !(1..=u64::MAX / 1048576).contains(&cfg.max_archive_files) {
                return Err("Set max_archive_files to a positive integer within range.".into());
            }
            if !(1..=u64::MAX / (1 << 30)).contains(&cfg.max_unpacked_gb) {
                return Err("Set max_unpacked_gb to a positive integer within range.".into());
            }
            if !(1..=256).contains(&cfg.max_conversions) {
                return Err("Set max_conversions to an integer from 1 to 256.".into());
            }
            let mut names = BTreeSet::new();
            for src in resolve_sources(&cfg, None, None) {
                if src.name().contains([',', ':']) || src.name().contains(char::is_whitespace) {
                    return Err("Choose a source name without commas, colons or whitespace.".into());
                }
                if !store::component(src.name()) || !names.insert(src.name().to_string()) {
                    return Err("Choose unique single-component source names.".into());
                }
                if let Source::Remote { url, .. } = src {
                    if !url
                        .split_once("://")
                        .is_some_and(|(proto, host)| matches!(proto, "http" | "https") && !host.trim().is_empty())
                    {
                        return Err("Supply an HTTP or HTTPS URL for every remote store.".into());
                    }
                }
            }
            if cfg
                .sources
                .iter()
                .any(|s| !matches!(s.kind.as_str(), "" | "local" | "remote"))
            {
                return Err("Choose local or remote for each source type.".into());
            }
            Ok(cfg)
        }
        Err(e) if path.is_none() && e.kind() == std::io::ErrorKind::NotFound => Ok(toml::from_str("").unwrap()),
        Err(e) => Err(format!(
            "{}: {e}. Set DOCRAG_CONFIG to the configuration file.",
            p.display()
        )),
    }
}

fn read_originals(cfg: &Config, md: &Path, raw: Option<&Path>, configured: &str, archive: &str) -> store::Originals {
    let sibling = |name| md.parent().unwrap_or(Path::new(".")).join(name);
    let raw = raw.map(PathBuf::from).unwrap_or_else(|| {
        if configured.is_empty() { sibling("raw") } else { configured.into() }
    });
    let archive = if archive.is_empty() { raw.with_file_name("archive") } else { archive.into() };
    store::Originals { raw, archive, allowed: cfg.allow_originals.clone() }
}

/// Resolve writes from explicit values only. Read defaults never enter this path.
pub fn destination(
    cfg: &Config,
    md: Option<&str>,
    raw: Option<&str>,
    archive: Option<&str>,
) -> Result<Source, String> {
    let paths = &cfg.paths;
    let (markdown, originals, backups) = if paths.writer || cfg.sources.is_empty() {
        if !paths.writer && !cfg.server_url.is_empty() && md.is_none() && raw.is_none() && archive.is_none() {
            return Ok(resolve_sources(cfg, None, None).remove(0));
        }
        (&paths.md_dir, &paths.raw_dir, &paths.archive_dir)
    } else if let [source] = cfg.sources.as_slice() {
        if source.kind == "remote" && md.is_none() && raw.is_none() && archive.is_none() {
            return Ok(resolve_sources(cfg, None, None).remove(0));
        }
        (&source.md_dir, &source.raw_dir, &source.archive_dir)
    } else if md.is_some() {
        (&paths.md_dir, &paths.raw_dir, &paths.archive_dir)
    } else {
        return Err("Choose one destination with --md, --raw and --archive or a single-source config.".into());
    };
    let resolve = |key: &str, flag: Option<&str>, configured: &str| {
        let path = flag.unwrap_or(configured);
        if path.trim().is_empty() {
            return Err(format!("Set {key}_dir to a non-empty path in docrag.toml (--config or DOCRAG_CONFIG) or pass --{key} with a non-empty path."));
        }
        Ok(PathBuf::from(path))
    };
    Ok(Source::Local {
        name: "local".into(),
        md_dir: resolve("md", md, markdown)?,
        originals: store::Originals {
            allowed: cfg.allow_originals.clone(),
            raw: resolve("raw", raw, originals)?,
            archive: resolve("archive", archive, backups)?,
        },
    })
}

pub fn resolve_sources(cfg: &Config, md: Option<&Path>, raw: Option<&Path>) -> Vec<Source> {
    if let Some(md) = md {
        let originals = read_originals(cfg, md, raw, "", "");
        return vec![Source::Local {
            name: "local".into(),
            md_dir: md.to_path_buf(),
            originals,
        }];
    }
    if !cfg.sources.is_empty() {
        return cfg
            .sources
            .iter()
            .enumerate()
            .map(|(i, s)| {
                let name = if s.name.is_empty() {
                    format!("source-{}", i + 1)
                } else {
                    s.name.clone()
                };
                if s.kind == "remote" {
                    Source::Remote {
                        name,
                        url: s.url.trim_end_matches('/').to_string(),
                    }
                } else {
                    let md_dir = PathBuf::from(&s.md_dir);
                    let originals = read_originals(cfg, &md_dir, raw, &s.raw_dir, &s.archive_dir);
                    Source::Local { name, md_dir, originals }
                }
            })
            .collect();
    }
    if !cfg.server_url.is_empty() {
        return vec![Source::Remote {
            name: "server_url".into(),
            url: cfg.server_url.trim_end_matches('/').to_string(),
        }];
    }
    let md_dir = if !cfg.paths.md_dir.is_empty() {
        PathBuf::from(&cfg.paths.md_dir)
    } else if cfg.read_default.as_os_str().is_empty() {
        PathBuf::from("corpus/md")
    } else {
        cfg.read_default.clone()
    };
    let originals = read_originals(cfg, &md_dir, raw, &cfg.paths.raw_dir, &cfg.paths.archive_dir);
    vec![Source::Local {
        name: "local".into(),
        md_dir,
        originals,
    }]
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
    String::from_utf8_lossy(&pct_bytes(s)).into_owned()
}

pub fn pct_bytes(s: &str) -> Vec<u8> {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'+' => out.push(b' '),
            b'%' if i + 2 < b.len() => {
                let hex = std::str::from_utf8(&b[i + 1..i + 3])
                    .ok()
                    .and_then(|h| u8::from_str_radix(h, 16).ok());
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
    out
}

fn agent(timeout_s: u64) -> ureq::Agent {
    ureq::Agent::config_builder()
        .http_status_as_error(false)
        .timeout_global(Some(Duration::from_secs(timeout_s)))
        .build()
        .into()
}

/// Unreachable sources reduce coverage. Rejected requests propagate their HTTP error.
pub enum RemoteErr {
    Unreachable(String),
    Rejected(u16, String, Vec<Value>),
}

/// The server's answer while `search = false`. It reads its config only at start, so it must be restarted.
pub const SEARCH_OFF: &str =
    "Search is off on this server. Set search = true in its docrag.toml, run docrag index, then restart the server.";

fn remote_json(req: Result<ureq::http::Response<ureq::Body>, ureq::Error>) -> Result<Value, RemoteErr> {
    let mut response = req.map_err(|e| RemoteErr::Unreachable(e.to_string()))?;
    let code = response.status().as_u16();
    let body = serde_json::from_reader::<_, Value>(response.body_mut().as_reader());
    if code >= 400 {
        let body = body.unwrap_or_default();
        return Err(RemoteErr::Rejected(
            code,
            body["error"].as_str().unwrap_or("request rejected").to_string(),
            crate::handoff::partial(body),
        ));
    }
    body.map_err(|e| RemoteErr::Unreachable(e.to_string()))
}

pub fn remote_get(url: &str, path: &str) -> Result<Value, RemoteErr> {
    remote_json(agent(60).get(&format!("{url}{path}")).call())
}

pub fn remote_post(url: &str, path: &str, body: Value) -> Result<Value, RemoteErr> {
    remote_json(agent(300).post(&format!("{url}{path}")).send_json(body))
}

pub fn remote_upload(url: &str, body: Value, file: fs::File) -> Result<Value, RemoteErr> {
    let size = file
        .metadata()
        .map_err(|e| RemoteErr::Unreachable(e.to_string()))?
        .len();
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .http_status_as_error(false)
        .timeout_connect(Some(Duration::from_secs(30)))
        .build()
        .into();
    let mut request = agent
        .post(format!("{url}/v1/ingest"))
        .header("Content-Type", "application/octet-stream")
        .header("Content-Length", size.to_string())
        .header("X-Docrag-Metadata", pct_encode(&body.to_string()));
    // Read an early refusal before streaming a body that the server won't accept.
    if size > 0 {
        request = request.header("Expect", "100-continue");
    }
    let sent = request.send(file);
    // A connection that never opened sent nothing, so the upload's outcome is known: it didn't happen. (Status 0
    // marks this refusal from the client side; callers treat it as a plain failure.)
    if let Err(e @ (ureq::Error::HostNotFound | ureq::Error::ConnectionFailed)) = &sent {
        return Err(not_sent(url, e));
    }
    if let Err(ureq::Error::Io(io)) = &sent {
        if io.kind() == std::io::ErrorKind::ConnectionRefused {
            return Err(not_sent(url, io));
        }
    }
    remote_json(sent)
}

fn not_sent(url: &str, e: &dyn std::fmt::Display) -> RemoteErr {
    RemoteErr::Rejected(
        0,
        format!("Could not connect to {url}, so nothing was uploaded. Check that the server is running and retry. {e}"),
        Vec::new(),
    )
}

#[derive(Default)]
struct Coverage {
    attempted: usize,
    failed: usize,
    causes: BTreeMap<String, String>,
}

impl Coverage {
    fn begin(&mut self, source: &Source) -> bool {
        self.attempted += 1;
        if let Source::Local { md_dir, .. } = source {
            if let Err(err) = fs::read_dir(md_dir) {
                self.missing(source, &format!("Cannot open md_dir {}. Check the path and mount. {err}", md_dir.display()));
                return false;
            }
        }
        true
    }

    fn record(&mut self, name: &str, cause: &str) -> bool {
        self.failed += 1;
        if self.causes.contains_key(name) {
            return false;
        }
        self.causes.insert(name.to_owned(), cause.to_owned());
        true
    }

    fn rejected(&mut self, name: &str, code: u16, reason: &str) {
        let cause = format!("returned HTTP {code}: {reason}");
        if self.record(name, &cause) {
            eprintln!("docrag warning: Incomplete federated results. {name} {cause}");
        }
    }

    fn missing(&mut self, source: &Source, err: &str) {
        let name = source.name();
        if self.record(name, err) {
            match source {
                Source::Local { .. } => eprintln!("docrag warning: local source '{name}': {err}"),
                Source::Remote { .. } => eprintln!("docrag warning: source '{name}' {err}"),
            }
        }
    }

    fn details(&self) -> String {
        self.causes.iter().map(|(name, cause)| format!("{name} ({cause})")).collect::<Vec<_>>().join(", ")
    }

    fn warning(&self) -> Result<Option<String>, String> {
        if self.failed == 0 {
            return Ok(None);
        }
        let details = self.details();
        if self.failed == self.attempted {
            return Err(format!("No source answered. Check {details} and retry."));
        }
        Ok(Some(format!("Partial results. Check {details} and retry.")))
    }
}

fn remote_listing(v: Value, key: &str) -> store::Listing {
    let rows = v[key].as_array().cloned().unwrap_or_default();
    let warnings = serde_json::from_value(v["warnings"].clone()).unwrap_or_default();
    (
        rows,
        warnings,
        serde_json::from_value(v["counts"].clone()).unwrap_or_default(),
    )
}

// ---------- engine ----------

pub struct Answer {
    pub failed: bool,
    pub body: String,
    pub scope: String,
    pub note: Option<String>,
}

impl Answer {
    pub fn text(self) -> String {
        [Some(self.body), Some(self.scope), self.note]
            .into_iter()
            .flatten()
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("\n")
    }
}

struct Plan<'a> {
    unavailable: Coverage,
    failed: bool,
    items: Vec<(&'a Source, Filters)>,
    scope: String,
    threshold: usize,
}

impl Plan<'_> {
    // A probe and the query itself can fail on different sources. Combine
    // both sets before emitting a single notice for the entire command.
    fn partial(&mut self, mut coverage: Coverage) -> Result<Option<String>, String> {
        self.failed |= coverage.failed > 0;
        if self.unavailable.failed == 0 {
            return coverage.warning();
        }
        coverage.attempted += self.unavailable.failed;
        coverage.failed += self.unavailable.failed;
        coverage.causes.append(&mut self.unavailable.causes);
        if let Some(message) = coverage.warning()? {
            self.scope = format!("{message}\n{}", self.scope);
        }
        Ok(None)
    }

    fn answer(self, body: String, counts: Counts) -> Answer {
        Answer {
            failed: self.failed,
            body,
            scope: self.scope,
            note: filters::note(&counts, self.threshold),
        }
    }
}

#[derive(Clone)]
pub struct Engine {
    config_path: PathBuf,
    defaults: HashMap<String, Filters>,
    available_sources: String,
    supplemental: Vec<String>,
    qualify_citations: bool,
    implicit: bool,
    threshold: usize,
    pub sources: Vec<Source>,
    /// `search = true`: local sources may be searched (remote servers decide for themselves).
    pub search: bool,
}

pub struct GrepArgs {
    pub filters: Filters,
    pub versions: Vec<String>,
    pub all_versions: bool,
    pub ignore_case: bool,
    pub files_only: bool,
    pub count_only: bool,
    pub context: usize,
    pub preview: bool,
}

/// Keep rare matches visible when a broad regex also hits thousands of table rows.
/// Preserve file priority and source order within each preview. Never trim warnings.
fn preview(
    matches: &mut Vec<(GrepMatch, Vec<String>)>,
    budget: usize,
    earlier: &mut HashMap<String, usize>,
    pattern: &str,
    ignore_case: bool,
) -> bool {
    use std::cmp::Reverse;
    for (m, _) in matches.iter() {
        *earlier.entry(m.path.clone()).or_default() += 1;
    }
    let size = |m: &GrepMatch| {
        m.path.len() + 48 + m.lines.iter().map(|l| l.len().saturating_sub(m.path.len()) + 1).sum::<usize>()
    };
    if matches.iter().map(|(m, _)| size(m)).sum::<usize>() <= budget {
        return false;
    }
    // Prefer documents matching multiple terms in the same request.
    let regex = store::build_regex(pattern, ignore_case).ok();
    matches.sort_by_key(|(m, _)| (Reverse(earlier[&m.path]), m.match_count));
    matches.sort_by(|a, b| b.0.priority.total_cmp(&a.0.priority));
    let mut remaining = budget;
    let mut files = matches.len();
    matches.retain_mut(|(m, _)| {
        if remaining < m.path.len() + 48 {
            files -= 1;
            return false;
        }
        let minimum = if earlier[&m.path] > 1 { 1800 } else { 850 };
        let share = remaining.min((remaining / files).max(minimum));
        files -= 1;
        if size(m) > share {
            // Keep one caption per drawing ahead of repeated references. In
            // repetitive CSV data, longer rows often carry explanatory notes.
            let mut rows: Vec<_> = m.lines.drain(..).enumerate().filter(|(_, line)| {
                line.strip_prefix(&m.path).is_some_and(|s| s.starts_with(':'))
            }).collect();
            if m.path.trim_end_matches(".zst").to_ascii_lowercase().ends_with(".csv") {
                rows.sort_by_key(|(_, l)| Reverse(l.len()));
            } else {
                rows.sort_by_cached_key(|(_, l)| {
                    let body = &l[m.path.len()..];
                    let figure = body.contains("[figure: ");
                    let text = body[1..].split_once(':').map_or(body, |(_, s)| s);
                    let text = text.split("[figure: ").next().unwrap_or_default();
                    let hits = regex.as_ref().map_or(0, |re| re.find_iter(text).take(4).count());
                    // Show distinct drawings, then lines matching several terms.
                    (!figure, Reverse(hits), if figure { l.len() } else { 0 })
                });
            }
            let mut figures = BTreeSet::new();
            let (mut unique, repeats): (Vec<_>, Vec<_>) = rows.into_iter().partition(|(_, l)| {
                l.rsplit_once("[figure: ").is_none_or(|(_, f)| figures.insert(f.to_owned()))
            });
            unique.extend(repeats);
            let mut rows = unique;
            let mut left = share.saturating_sub(m.path.len() + 48);
            // When every line is longer than the share, show part of the best one: a match always names its place.
            let best = rows.first().map(|(i, l)| (*i, l.clone()));
            rows.retain(|(_, l)| {
                let cost = l.len() - m.path.len() + 1;
                if cost > left { return false; }
                left -= cost;
                true
            });
            if rows.is_empty() {
                rows.extend(best.map(|(i, l)| (i, clip(&l, m.path.len(), regex.as_ref(), left.min(600)))));
            }
            rows.sort_by_key(|(i, _)| *i);
            m.lines = rows.into_iter().map(|(_, l)| l).collect();
        }
        if m.lines.is_empty() || size(m) > remaining {
            return false;
        }
        remaining -= size(m);
        true
    });
    true
}

/// Part of a grep line (`path:12:text`) too long for a preview: the text around its first match, about `room` bytes.
fn clip(line: &str, path_len: usize, regex: Option<&regex::Regex>, room: usize) -> String {
    let text_at = line[path_len + 1..].find(':').map_or(path_len, |n| path_len + n + 2);
    let (place, text) = line.split_at(text_at);
    let hit = regex.and_then(|re| re.find(text)).map_or(0, |m| m.start());
    let note = format!("[part of a line of {} characters]", text.chars().count());
    let width = room.saturating_sub(note.len() + 8).max(40);
    let from = text.floor_char_boundary(hit.saturating_sub(width / 3));
    let to = text.floor_char_boundary(from.saturating_add(width));
    let (before, after) = (if from > 0 { "…" } else { "" }, if to < text.len() { "…" } else { "" });
    format!("{place}{before}{}{after} {note}", &text[from..to])
}

#[test]
fn a_preview_shows_part_of_a_line_that_is_too_long() {
    let text = format!("| {}é NEEDLE é{} |", "a é ".repeat(3000), "b é ".repeat(3000));
    let mut m = vec![(
        GrepMatch {
            path: "docs/v/t/1/x.md".into(),
            lines: vec![format!("docs/v/t/1/x.md:7:{text}")],
            match_count: 1,
            md_sha256: String::new(), raw_sha256: String::new(), vendor: String::new(), tool: String::new(),
            version: String::new(), is_latest: true, priority: 1.0, image_digest: String::new(),
        },
        vec![],
    )];
    assert!(preview(&mut m, 1800, &mut HashMap::new(), "NEEDLE", false));
    let line = &m[0].0.lines[0];
    assert!(line.starts_with("docs/v/t/1/x.md:7:…") && line.contains("NEEDLE"), "{line}");
    assert!(line.contains(&format!("[part of a line of {} characters]", text.chars().count())) && line.len() < 700, "{line}");
}

fn plural(n: usize, one: &str, many: &str) -> String {
    format!("{n} {}", if n == 1 { one } else { many })
}

fn label(federated: bool, source: &str, v: &Value) -> String {
    let fresh = if v["is_latest"].as_bool().unwrap_or(true) {
        "latest"
    } else {
        "superseded"
    };
    let base = format!(
        "{}/{} {} ({fresh})",
        v["vendor"].as_str().unwrap_or("general"),
        v["tool"].as_str().unwrap_or("general"),
        v["version"].as_str().unwrap_or("v1.0")
    );
    if federated {
        format!("{source} | {base}")
    } else {
        base
    }
}

fn image_digest(item: &Value) -> &str {
    item["docling_version"]
        .as_str()
        .and_then(|v| v.strip_prefix("markdown-images-"))
        .unwrap_or_default()
}

fn same_document(a: &Value, b: &Value) -> bool {
    a["raw_sha256"] == b["raw_sha256"]
        && a["md_sha256"].is_string()
        && a["md_sha256"] == b["md_sha256"]
        && image_digest(a) == image_digest(b)
}

const AMBIGUOUS: &str = "Ambiguous path. Use source::path to select a store.";

fn selected<'a>(src: &Source, spec: &'a str) -> Option<&'a str> {
    match spec.split_once("::") {
        Some((name, path)) if !name.contains('/') => (name == src.name()).then_some(path),
        _ => Some(spec),
    }
}

fn qualify(item: &mut Value, key: &str, name: &str) {
    if let Some(path) = item[key].as_str() {
        item[key] = json!(format!("{name}::{path}"));
    }
}

impl Engine {
    pub fn new(cfg: &Config, md: Option<&Path>) -> Self {
        let sources = resolve_sources(cfg, md, None);
        let implicit = md.is_some() || cfg.sources.is_empty();
        let mut defaults = HashMap::new();
        let mut supplemental = Vec::new();
        for (i, src) in sources.iter().enumerate() {
            let (paths, extra) = if implicit {
                let p = &cfg.paths;
                (&p.paths, p.supplemental)
            } else {
                let p = &cfg.sources[i];
                (&p.paths, p.supplemental)
            };
            if extra {
                supplemental.push(src.name().to_owned());
            }
            defaults.insert(src.name().to_owned(), Filters { paths: paths.clone() });
        }
        Self {
            config_path: cfg.config_path.clone().unwrap_or_else(|| "docrag.toml".into()),
            available_sources: sources.iter().map(Source::name).collect::<Vec<_>>().join(", "),
            qualify_citations: sources.len() > 1 || !supplemental.is_empty(),
            sources,
            defaults,
            supplemental,
            implicit,
            search: cfg.search,
            threshold: cfg.warn_unscoped_docs,
        }
    }

    pub fn select(&self, selection: &Selection, specs: &[String]) -> Result<Self, String> {
        for spec in specs {
            if let Some(error) = self.source_error(spec) {
                return Err(error);
            }
        }
        Ok(self.select_citations(selection, specs))
    }

    fn source_error(&self, spec: &str) -> Option<String> {
        let (name, _) = spec.split_once("::")?;
        if name.contains('/') || self.defaults.contains_key(name) {
            return None;
        }
        Some(format!(
            "Unknown source '{name}'. Available sources: {}. Choose a listed source.",
            self.available_sources
        ))
    }

    // Exact reads report invalid source names in their individual result slots.
    pub fn select_citations(&self, selection: &Selection, specs: &[String]) -> Self {
        let mut engine = self.clone();
        let names: Vec<_> = specs
            .iter()
            .filter_map(|p| {
                p.split_once("::")
                    .filter(|(name, _)| !name.contains('/'))
                    .map(|(name, _)| name)
            })
            .collect();
        engine.sources.retain(|s| {
            let extra = self.supplemental.iter().any(|n| n == s.name());
            let named = names.contains(&s.name());
            named
                || (extra && selection.with_supplemental)
                || (!extra && (specs.is_empty() || names.len() < specs.len()))
        });
        engine
            .supplemental
            .retain(|n| !engine.sources.iter().any(|s| s.name() == n));
        if selection.unscoped {
            for scope in engine.defaults.values_mut() {
                scope.paths.clear();
            }
        }
        engine
    }

    fn probe(
        &self,
        src: &Source,
        scope: &Filters,
        unavailable: &mut Coverage,
    ) -> Result<Option<Vec<Option<Miss>>>, String> {
        if scope.paths.is_empty() {
            return Ok(Some(vec![]));
        }
        let mut missing = |reason: &str| {
            unavailable.missing(src, reason);
            Ok(None)
        };
        match src {
            Source::Local { md_dir, .. } if !md_dir.is_dir() => {
                missing(&format!("Cannot open md_dir {}. Check the path and mount.", md_dir.display()))
            }
            Source::Local { md_dir, .. } => match store::snapshot(md_dir, || scope.discover(md_dir)) {
                Err(e) if self.sources.len() > 1 && e == store::UPDATING => missing(&e),
                result => result.map(Some),
            },
            Source::Remote { name, url } => match remote_get(url, &format!("/v1/folders?{}", scope.query())) {
                Ok(v) => {
                    let misses: Vec<Option<Miss>> =
                        serde_json::from_value(v).map_err(|_| format!("Check the server version on {name}."))?;
                    if misses.len() != scope.paths.len() {
                        return Err(format!("Check the server version on {name}."));
                    }
                    Ok(Some(misses))
                }
                Err(RemoteErr::Unreachable(e)) => missing(&format!("unreachable: {e}")),
                Err(RemoteErr::Rejected(code @ 500..=599, e, _)) if self.sources.len() > 1 => {
                    unavailable.rejected(name, code, &e);
                    Ok(None)
                }
                Err(RemoteErr::Rejected(code, e, _)) => Err(self.rejected(name, code, &e)),
            },
        }
    }

    fn default_scope(
        &self,
        src: &Source,
        warnings: &mut Vec<String>,
        unavailable: &mut Coverage,
    ) -> Result<Option<Filters>, String> {
        let mut scope = self.defaults.get(src.name()).cloned().unwrap_or_default();
        let Some(misses) = self.probe(src, &scope, unavailable)? else { return Ok(None) };
        let mut checks = misses.into_iter();
        let had_paths = !scope.paths.is_empty();
        scope.paths.retain(|p| {
            if let Some(Some(miss)) = checks.next() {
                warnings.push(format!(
                    "Warning: ignoring default /{p} for {}. {}",
                    if self.implicit { "default" } else { src.name() },
                    miss.message(p)
                ));
                false
            } else {
                true
            }
        });
        if had_paths && scope.paths.is_empty() {
            let name = if self.implicit { "the default source" } else { src.name() };
            warnings.push(format!("Warning: no default paths remain for {name}, so its default scope no longer applies."));
        }
        Ok(Some(scope))
    }

    // Exact citations bypass discovery paths, but never contact skipped stores.
    fn missing_path(&self, spec: &str) -> String {
        if let Some(error) = self.source_error(spec) {
            return error;
        }
        if self.supplemental.is_empty() || spec.split_once("::").is_some_and(|(name, _)| !name.contains('/')) {
            return store::MISSING_DOCUMENT.into();
        }
        let skipped = self
            .supplemental
            .iter()
            .map(|name| self.defaults.get(name).cloned().unwrap_or_default().describe(name))
            .collect::<Vec<_>>()
            .join(", ");
        format!("Supplemental sources outside the default scope were skipped: {skipped}. Try source::path or --with-supplemental.")
    }

    fn filtered(&self, filters: &Filters, versions: &[String], all: bool) -> Result<Plan<'_>, String> {
        if let [Source::Local { md_dir, .. }] = self.sources.as_slice() {
            if matches!(md_dir.try_exists(), Ok(false)) {
                return Err(format!("No store at md_dir {}. Check the path and mount. For a new store, run docrag init on the machine that writes it.", md_dir.display()));
            }
        }
        let mut items = Vec::new();
        let mut descriptions = Vec::new();
        let mut warnings = Vec::new();
        let mut misses: Vec<_> = filters.paths.iter().map(|_| Some(Miss::default())).collect();
        let mut unavailable = Coverage::default();
        if self.sources.is_empty() {
            return Err(format!(
                "No sources in scope. Use --with-supplemental. Supplemental sources: {}.",
                self.supplemental.join(", ")
            ));
        }
        let mut narrowed = !filters.paths.is_empty();
        let mut uncertain = vec![false; filters.paths.len()];
        for src in &self.sources {
            let Some(defaults) = self.default_scope(src, &mut warnings, &mut unavailable)? else {
                for (i, path) in filters.paths.iter().enumerate() {
                    uncertain[i] |= selected(src, path).is_some();
                }
                continue;
            };
            let mut candidates = Filters::default();
            let mut indices = Vec::new();
            for (i, spec) in filters.paths.iter().enumerate() {
                let Some(path) = selected(src, spec) else {
                    continue;
                };
                let path = filters::normalize(path)?;
                narrowed &= !path.is_empty();
                if defaults.active() {
                    for d in &defaults.paths {
                        if let Some(p) = filters::intersect(d, &path) {
                            indices.push(i);
                            candidates.paths.push(p);
                        } else if let Some(miss) = &mut misses[i] {
                            miss.outside(d, &path);
                        }
                    }
                } else {
                    indices.push(i);
                    candidates.paths.push(path);
                }
            }
            let mut scope = Filters::default();
            if filters.paths.iter().all(|p| selected(src, p).is_none()) {
                scope = defaults
            } else {
                if indices.is_empty() {
                    if self
                        .probe(
                            src,
                            &Filters {
                                paths: vec![String::new()],
                            },
                            &mut unavailable,
                        )?
                        .is_none()
                    {
                        for (i, p) in filters.paths.iter().enumerate() {
                            if selected(src, p).is_some() {
                                uncertain[i] = true
                            }
                        }
                    }
                    continue;
                }
                let Some(results) = self.probe(src, &candidates, &mut unavailable)? else {
                    for i in indices {
                        uncertain[i] = true
                    }
                    continue;
                };
                for ((i, path), result) in indices.into_iter().zip(candidates.paths).zip(results) {
                    if let Some(reason) = result {
                        if let Some(miss) = &mut misses[i] {
                            miss.merge(reason)
                        }
                    } else {
                        misses[i] = None;
                        if !scope.paths.contains(&path) {
                            scope.paths.push(path)
                        }
                    }
                }
                if scope.paths.is_empty() {
                    continue;
                }
            }
            let name = if self.implicit { "default" } else { src.name() };
            descriptions.push(scope.describe(name));
            items.push((src, scope));
        }
        if items.is_empty() && unavailable.failed > 0 {
            let names = unavailable.details();
            return Err(format!(
                "No source answered for the requested paths. Check {names} and retry."
            ));
        }
        for (i, miss) in misses
            .into_iter()
            .enumerate()
            .filter(|(i, _)| !uncertain[*i])
            .filter_map(|(i, m)| m.map(|v| (i, v)))
        {
            let message = miss.message(&filters.paths[i]);
            if items.is_empty() {
                return Err(message);
            }
            warnings.push(format!("Warning: {message}"));
        }
        warnings.push(filters::statement(&descriptions, &self.supplemental, versions, all));
        Ok(Plan {
            failed: unavailable.failed > 0,
            unavailable,
            items,
            scope: warnings.join("\n"),
            threshold: if narrowed { 0 } else { self.threshold },
        })
    }

    fn rejected(&self, name: &str, code: u16, reason: &str) -> String {
        let prefix = if self.federated() {
            "Incomplete federated results. "
        } else {
            ""
        };
        format!("{prefix}{name} returned HTTP {code}: {reason}")
    }

    fn federated(&self) -> bool {
        self.qualify_citations
    }

    pub fn ls(&self, filters: &Filters, versions: &Versions) -> Result<Answer, String> {
        let mut plan = self.filtered(filters, &versions.versions, versions.all_versions)?;
        let mut entries = BTreeSet::new();
        let mut coverage = Coverage::default();
        for (src, scope) in &plan.items {
            if !coverage.begin(src) {
                continue;
            }
            let rows = match src {
                Source::Local { md_dir, .. } => match store::local_ls(md_dir, scope, versions) {
                    Err(e) if self.sources.len() > 1 && e == store::UPDATING => {
                        coverage.missing(src, &e);
                        continue;
                    }
                    result => result?,
                },
                Source::Remote { name, url } => {
                    match remote_get(url, &format!("/v1/ls?{}{}", scope.query(), versions.query())) {
                        Ok(v) => serde_json::from_value::<Vec<String>>(v["entries"].clone())
                            .map_err(|_| format!("Invalid listing from {name}. Check the server version."))?,
                        Err(RemoteErr::Unreachable(e)) => {
                            coverage.missing(src, &format!("unreachable: {e}"));
                            continue;
                        }
                        Err(RemoteErr::Rejected(code @ 500..=599, e, _)) if self.sources.len() > 1 => {
                            coverage.rejected(name, code, &e);
                            continue;
                        }
                        Err(RemoteErr::Rejected(code, e, _)) => return Err(self.rejected(name, code, &e)),
                    }
                }
            };
            entries.extend(rows);
        }
        let out = plan.partial(coverage)?.into_iter().chain(entries).collect::<Vec<_>>();
        Ok(plan.answer(out.join("\n"), Counts::new()))
    }

    pub fn stat(&self, paths: &[String]) -> Result<(String, bool), String> {
        let mut ordered: Vec<Value> = paths
            .iter()
            .map(|p| json!({"path":p,"error":store::MISSING_DOCUMENT}))
            .collect();
        let mut errors = vec![Vec::new(); paths.len()];
        let mut coverage = Coverage::default();
        for src in &self.sources {
            let (indexes, requested): (Vec<_>, Vec<_>) = paths
                .iter()
                .enumerate()
                .filter_map(|(i, spec)| selected(src, spec).map(|p| (i, p.to_string())))
                .unzip();
            if requested.is_empty() {
                continue;
            }
            if !coverage.begin(src) {
                continue;
            }
            let response = match src {
                Source::Local { md_dir, originals, .. } => store::local_stats(md_dir, originals, &requested),
                Source::Remote { name, url } => match remote_post(url, "/v1/stat", json!({"paths":requested})) {
                    Ok(v) => v["items"]
                        .as_array()
                        .filter(|rows| rows.len() == indexes.len())
                        .cloned()
                        .ok_or_else(|| format!("Incomplete stat response. Check the server version on {name}.")),
                    Err(RemoteErr::Unreachable(e)) => {
                        coverage.missing(src, &format!("unreachable: {e}"));
                        continue;
                    }
                    Err(RemoteErr::Rejected(code, e, _)) => Err(self.rejected(name, code, &e)),
                },
            };
            let items = match response {
                Ok(rows) => rows,
                Err(e) if self.sources.len() > 1 => {
                    for &i in &indexes {
                        errors[i].push(format!("{}: {e}", src.name()));
                    }
                    coverage.missing(src, &e);
                    continue;
                }
                Err(e) => return Err(e),
            };
            for (i, mut it) in indexes.into_iter().zip(items) {
                if !it["raw_sha256"].is_string() {
                    if let Some(error) = it["error"].as_str().filter(|e| *e != store::MISSING_DOCUMENT) {
                        errors[i].push(if self.federated() {
                            format!("{}: {error}", src.name())
                        } else {
                            error.to_owned()
                        });
                    }
                    continue;
                }
                if ordered[i]["error"] == AMBIGUOUS {
                    continue;
                }
                if ordered[i]["raw_sha256"].is_string() {
                    if !same_document(&ordered[i], &it) {
                        ordered[i] = json!({"path":paths[i],"error":AMBIGUOUS});
                    }
                    continue;
                }
                if self.federated() {
                    it["source"] = json!(src.name());
                    qualify(&mut it, "path", src.name());
                    for version in it["versions"].as_array_mut().into_iter().flatten() {
                        qualify(version, "path", src.name());
                    }
                }
                ordered[i] = it;
            }
        }
        let partial = coverage.warning()?;
        // Put the command-wide notice on a usable result when one exists.
        let notice_at = ordered.iter().position(|item| !item["error"].is_string()).unwrap_or(0);
        let mut failed = partial.is_some();
        for (i, ((spec, item), mut issues)) in paths.iter().zip(&mut ordered).zip(errors).enumerate() {
            failed |= !issues.is_empty() || item["error"].is_string();
            if item["error"] == store::MISSING_DOCUMENT {
                item["error"] = if issues.is_empty() {
                    json!(self.missing_path(spec))
                } else {
                    json!(issues.join("\n"))
                };
                issues.clear();
            }
            if i == notice_at {
                issues.extend(partial.iter().cloned());
            }
            if !issues.is_empty() {
                issues.extend(item["warning"].as_str().map(str::to_owned));
                item["warning"] = json!(issues.join("\n"));
            }
        }
        Ok((serde_json::to_string_pretty(&ordered).unwrap(), failed))
    }

    pub fn grep(&self, patterns: &[String], a: &GrepArgs) -> Result<Answer, String> {
        let mut plan = self.filtered(&a.filters, &a.versions, a.all_versions)?;
        let mut counts = Counts::new();

        let mut out = Vec::new();
        let mut coverage = Coverage::default();
        let mut notices = BTreeSet::new();
        let mut earlier = HashMap::new();
        for pat in patterns {
            let prior_failures = coverage.failed;
            counts.clear();
            if patterns.len() > 1 {
                out.push(format!("=== {pat} ==="));
            }
            let mut merged: Vec<(GrepMatch, Vec<String>)> = Vec::new();
            let mut warnings = Vec::new();
            let mut searched_versions = Vec::new();
            let mut unreadable = 0;

            let mut by_key: HashMap<String, usize> = HashMap::new();
            for (src, scope) in plan.items.iter().cloned() {
                let opts = GrepOpts {
                    filters: &scope,
                    versions: &a.versions,
                    all_versions: a.all_versions,
                    ignore_case: a.ignore_case,
                    files_only: a.files_only,
                    count_only: a.count_only,
                    context: a.context,
                };
                if !coverage.begin(src) {
                    continue;
                }
                let res = match src {
                    Source::Local { md_dir, originals, .. } => store::local_grep(md_dir, originals, pat, &opts),
                    Source::Remote { name, url } => {
                        let body = json!({
                            "pattern": pat, "paths":scope.wire(),
                            "versions": a.versions, "all_versions": a.all_versions, "ignore_case": a.ignore_case,
                            "files_only": a.files_only, "count_only": a.count_only, "context": a.context,
                        });
                        match remote_post(url, "/v1/grep", body) {
                            Ok(v) => serde_json::from_value::<store::GrepResult>(v)
                                .map_err(|_| format!("Invalid grep response from {name}. Check the server version.")),
                            Err(RemoteErr::Unreachable(e)) => {
                                coverage.missing(src, &format!("unreachable: {e}"));
                                continue;
                            }

                            Err(RemoteErr::Rejected(500, e, _)) if e.starts_with("No files could be searched.") => {
                                Err(e)
                            }
                            Err(RemoteErr::Rejected(code @ 500..=599, e, _)) if self.sources.len() > 1 => {
                                coverage.rejected(name, code, &e);
                                continue;
                            }
                            Err(RemoteErr::Rejected(code, e, _)) => return Err(self.rejected(name, code, &e)),
                        }
                    }
                };
                let res = match res {
                    Err(e) if self.sources.len() > 1 && e == store::UPDATING => {
                        coverage.missing(src, &e);
                        continue;
                    }
                    Err(e) if self.federated() && e.starts_with("No files could be searched.") => {
                        coverage.missing(src, &e);
                        unreadable += 1;
                        warnings.push(format!("Warning from {}: {e}", src.name()));
                        continue;
                    }
                    Ok(result) => result,
                    Err(e) => return Err(e),
                };
                filters::add_counts(&mut counts, res.counts);
                searched_versions.extend(res.searched_versions);
                for warning in res.warnings {
                    warnings.push(self.warning(src, &warning));
                }
                for mut m in res.matches {
                    let lab = label(self.federated(), src.name(), &serde_json::to_value(&m).unwrap());
                    // Same original and Markdown can still carry different imported figures.
                    let key = if m.raw_sha256.is_empty() || m.md_sha256.is_empty() {
                        format!("{}::{}", src.name(), m.path)
                    } else {
                        format!("{}:{}:{}:{}", m.raw_sha256, m.md_sha256, m.image_digest, m.path)
                    };
                    match by_key.get(&key) {
                        Some(&i) => {
                            if !merged[i].1.contains(&lab) {
                                merged[i].1.push(lab);
                            }
                        }
                        None => {
                            by_key.insert(key, merged.len());
                            // Keep the wire format and deduplication key store-relative.
                            if self.federated() {
                                m.path = format!("{}::{}", src.name(), m.path);
                                for line in &mut m.lines {
                                    *line = format!(
                                        "{}::{}",
                                        src.name(),
                                        line.replacen("[figure: ", &format!("[figure: {}::", src.name()), 1)
                                    );
                                }
                            }
                            merged.push((m, vec![lab]));
                        }
                    }
                }
            }
            merged.sort_by(|a, b| {
                b.0.priority
                    .total_cmp(&a.0.priority)
                    .then_with(|| a.0.path.cmp(&b.0.path))
            });
            let answered = plan.items.len() - (coverage.failed - prior_failures);
            if answered == 0 && unreadable > 0 {
                return Err(warnings.join("\n"));
            }
            let missing: Vec<_> = a
                .versions
                .iter()
                .filter(|v| !store::version_matches(v, &searched_versions))
                .cloned()
                .collect();
            if answered > 0 && !missing.is_empty() {
                let message = format!(
                    "Version not found in the searched scope: {}. Check docrag sources and retry.",
                    missing.join(", ")
                );
                if searched_versions.is_empty() && coverage.failed == prior_failures && warnings.is_empty() {
                    return Err(message);
                }
                warnings.push(format!("Warning: {message}"));
            }
            let total: usize = merged.iter().map(|(m, _)| m.match_count).sum();
            out.push(format!(
                "{} in {} across {}",
                plural(total, "match", "matches"),
                plural(merged.len(), "file", "files"),
                plural(answered, "source", "sources")
            ));
            out.extend(warnings.into_iter().filter(|w| notices.insert(w.clone())));
            // Share the scoped preview allowance across batched patterns.
            // Reserve enough for several rows even in a large batch.
            let budget = if merged.len() == 1 && !a.filters.paths.is_empty() {
                (6000 / patterns.len()).max(1500)
            } else {
                (4800 / patterns.len()).max(1800)
            };
            if a.preview && preview(&mut merged, budget, &mut earlier, pat, a.ignore_case) {
                out.push("Preview only. Narrow paths or regex, or set full=true for all lines.".into());
            }
            for (m, labels) in merged {
                let tag = format!("[{}]", labels.join(", "));
                if m.lines.len() > 1 && m.lines.iter().all(|line| line.starts_with(&m.path)) {
                    out.push(format!("{tag} {}", m.path));
                    for line in m.lines {
                        out.push(line[m.path.len()..].to_owned());
                    }
                } else {
                    for line in m.lines {
                        out.push(format!("{tag} {line}"));
                    }
                }
            }
        }
        if let Some(message) = plan.partial(coverage)? {
            out.insert(0, message);
        }
        Ok(plan.answer(out.join("\n"), counts))
    }

    pub fn read(&self, specs: &[String], default_start: usize, default_end: usize) -> Result<(String, bool), String> {
        let mut failed = false;
        let mut results = Vec::new();
        let mut coverage = Coverage::default();
        for spec in specs {
            match self.read_one(spec, default_start, default_end, &mut coverage) {
                Ok((output, error)) => {
                    results.push(output);
                    failed |= error;
                }
                Err(e) if specs.len() > 1 => {
                    results.push(format!("--- {spec} ERROR: {e} ---"));
                    failed = true;
                }
                Err(e) => return Err(e),
            }
        }
        results.extend(coverage.warning()?);
        Ok((results.join("\n"), failed || coverage.failed > 0))
    }

    fn read_one(&self, sp: &str, default_start: usize, default_end: usize, coverage: &mut Coverage) -> Result<(String, bool), String> {
        let mut out = Vec::new();
        let mut repairs = Vec::new();
        let (p, s, e) = parse_read_spec(sp, default_start, default_end);
        let mut found: Option<(String, Value)> = None;
        for src in &self.sources {
            let Some(p) = selected(src, &p) else { continue };
            if !coverage.begin(src) {
                continue;
            }
            let mut it = match src {
                Source::Local { md_dir, originals, .. } => match store::local_read(md_dir, originals, p, s, e) {
                    Err(e) if self.sources.len() > 1 && e == store::UPDATING => {
                        coverage.missing(src, &e);
                        continue;
                    }
                    result => result?,
                },
                Source::Remote { name, url } => {
                    match remote_get(url, &format!("/v1/read?path={}&start={s}&end={e}", pct_encode(p))) {
                        Ok(v) => v,
                        Err(RemoteErr::Unreachable(err)) => {
                            coverage.missing(src, &format!("unreachable: {err}"));
                            continue;
                        }
                        Err(RemoteErr::Rejected(code @ 500..=599, e, _)) if self.sources.len() > 1 => {
                            coverage.rejected(name, code, &e);
                            continue;
                        }
                        Err(RemoteErr::Rejected(code, e, _)) => return Err(self.rejected(name, code, &e)),
                    }
                }
            };
            // A missing copy must not make a readable copy ambiguous.
            if !it["raw_sha256"].is_string() {
                if let Some(error) = it["error"].as_str().filter(|e| *e != store::MISSING_DOCUMENT) {
                    repairs.push(error.to_owned());
                }
                continue;
            }
            // Range errors carry the same identity as a successful read.
            // Compare it before deciding whether the requested lines exist.
            if found.as_ref().is_some_and(|(_, prev)| !same_document(prev, &it)) {
                return Ok((format!("--- {p} ERROR: {AMBIGUOUS} ---"), true));
            }
            if self.federated() {
                qualify(&mut it, "path", src.name());
            }
            found.get_or_insert((src.name().to_string(), it));
        }
        let missing = found.is_none();
        match found {
            Some((sname, it)) => {
                if let Some(error) = it["error"].as_str() {
                    out.push(format!("--- {p} ERROR: {error} ---"));
                    return Ok((out.join("\n"), true));
                }
                if let Some(warning) = it["warning"].as_str() {
                    out.push(format!("Warning: {warning}"));
                }
                out.push(format!(
                    "--- {} [{}] (lines {}-{} of {}) ---",
                    it["path"].as_str().unwrap_or(&p),
                    label(self.federated(), &sname, &it),
                    it["start"].as_u64().unwrap_or(1),
                    it["end"].as_u64().unwrap_or(0),
                    it["total_lines"].as_u64().unwrap_or(0)
                ));
                out.extend(
                    it["lines"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(|l| l.as_str().map(String::from)),
                );
            }
            None if !repairs.is_empty() => {
                out.push(format!("--- {p} ERROR ---"));
                out.extend(repairs);
            }
            None => {
                out.push(format!("--- {p} ERROR: {} ---", self.missing_path(&p)));
            }
        }
        Ok((out.join("\n"), missing))
    }

    fn warning(&self, src: &Source, warning: &str) -> String {
        if self.federated() {
            format!("Warning from {}: {warning}", src.name())
        } else {
            format!("Warning: {warning}")
        }
    }

    pub fn find(&self, queries: &[String], filters: &Filters, versions: &Versions) -> Result<Answer, String> {
        let mut plan = self.filtered(filters, &versions.versions, versions.all_versions)?;
        let mut counts = Counts::new();
        let mut out = Vec::new();
        let version_query = versions.query();
        let mut coverage = Coverage::default();
        for q in queries {
            counts.clear();
            if queries.len() > 1 {
                out.push(format!("=== {q} ==="));
            }
            let mut merged: Vec<(Value, Vec<String>)> = Vec::new();
            let mut by_key: HashMap<String, usize> = HashMap::new();
            for (src, scope) in plan.items.iter().cloned() {
                if !coverage.begin(src) {
                    continue;
                }
                let (items, warnings, searched) = match src {
                    Source::Local { md_dir, originals, .. } => match store::local_find(md_dir, originals, q, &scope, versions) {
                        Err(e) if self.sources.len() > 1 && e == store::UPDATING => {
                            coverage.missing(src, &e);
                            continue;
                        }
                        result => result?,
                    },
                    Source::Remote { name, url } => match remote_get(
                        url,
                        &format!("/v1/find?q={}{}{version_query}", pct_encode(q), scope.query()),
                    ) {
                        Ok(v) => remote_listing(v, "items"),
                        Err(RemoteErr::Unreachable(e)) => {
                            coverage.missing(src, &format!("unreachable: {e}"));
                            Default::default()
                        }
                        Err(RemoteErr::Rejected(code @ 500..=599, e, _)) if self.sources.len() > 1 => {
                            coverage.rejected(name, code, &e);
                            continue;
                        }
                        Err(RemoteErr::Rejected(code, e, _)) => return Err(self.rejected(name, code, &e)),
                    },
                };
                filters::add_counts(&mut counts, searched);
                out.extend(warnings.into_iter().map(|w| self.warning(src, &w)));
                for mut it in items {
                    let path = it["md_path"].as_str().unwrap_or("").to_owned();
                    if self.federated() {
                        qualify(&mut it, "md_path", src.name());
                    }
                    let lab = label(self.federated(), src.name(), &it);
                    let sha = it["raw_sha256"].as_str().unwrap_or("");
                    let key = match it["md_sha256"].as_str() {
                        Some(md) if !sha.is_empty() => format!("{sha}:{md}:{}:{path}", image_digest(&it)),
                        _ => it["md_path"].as_str().unwrap_or("").to_string(),
                    };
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
            if merged.is_empty() {
                out.push("0 matches".into());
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
        if let Some(message) = plan.partial(coverage)? {
            out.insert(0, message);
        }
        Ok(plan.answer(out.join("\n"), counts))
    }

    pub fn sources_list(
        &self,
        filter: &str,
        as_json: bool,
        filters: &Filters,
        versions: &Versions,
    ) -> Result<Answer, String> {
        let mut plan = self.filtered(filters, &versions.versions, versions.all_versions)?;
        let mut all = Vec::new();
        let mut notices = Vec::new();
        let mut coverage = Coverage::default();
        for (src, scope) in plan.items.iter().cloned() {
            if !coverage.begin(src) {
                continue;
            }
            let (mut items, warnings, _) = match src {
                Source::Local { md_dir, .. } => match store::local_sources(md_dir, &scope, versions) {
                    Err(e) if self.sources.len() > 1 && e == store::UPDATING => {
                        coverage.missing(src, &e);
                        continue;
                    }
                    result => result?,
                },
                Source::Remote { name, url } => {
                    match remote_get(url, &format!("/v1/sources?{}{}", scope.query(), versions.query())) {
                        Ok(v) => remote_listing(v, "sources"),
                        Err(RemoteErr::Unreachable(e)) => {
                            coverage.missing(src, &format!("unreachable: {e}"));
                            Default::default()
                        }
                        Err(RemoteErr::Rejected(code @ 500..=599, e, _)) if self.sources.len() > 1 => {
                            coverage.rejected(name, code, &e);
                            continue;
                        }
                        Err(RemoteErr::Rejected(code, e, _)) => return Err(self.rejected(name, code, &e)),
                    }
                }
            };
            if self.federated() {
                for it in &mut items {
                    it["source"] = json!(src.name());
                }
            }
            notices.extend(warnings.into_iter().map(|w| json!({"warning": self.warning(src, &w)})));
            all.extend(items);
        }
        let ft = filter.to_lowercase();
        let mut filtered: Vec<Value> = all
            .into_iter()
            .filter(|it| ft.is_empty() || it.to_string().to_lowercase().contains(&ft))
            .collect();
        filtered.extend(notices);
        let warning = plan.partial(coverage)?;
        if let Some(message) = warning {
            filtered.push(json!({"warning":message}));
        }
        if as_json {
            return Ok(plan.answer(serde_json::to_string_pretty(&filtered).unwrap(), Counts::new()));
        }
        if filtered.is_empty() && filter.is_empty() {
            let message = if versions.versions.is_empty()
                && !filters.active()
                && !plan.items.iter().any(|(_, scope)| scope.active())
            {
                "No documents. Run docrag ingest or check md_dir."
            } else {
                "No documents in scope. Check docrag sources --unscoped --all-versions."
            };
            return Ok(plan.answer(message.into(), Counts::new()));
        }
        Ok(plan.answer(
            filtered
                .iter()
                .map(|it| {
                    if let Some(message) = it["warning"].as_str() {
                        return message.to_owned();
                    }
                    let docs = it["docs"].as_u64().unwrap_or(0);
                    let fresh = match it["latest_docs"].as_u64() {
                        Some(0) => "superseded".to_owned(),
                        Some(n) if n == docs => "latest".to_owned(),
                        Some(n) => format!("{n} of {docs} latest"),
                        None => "latest count unknown".to_owned(),
                    };
                    let prefix = it["source"].as_str().map(|s| format!("[{s}] ")).unwrap_or_default();
                    format!(
                        "{prefix}{:10} {}/{}/{} ({fresh}, {})",
                        it["category"].as_str().unwrap_or("docs"),
                        it["vendor"].as_str().unwrap_or("general"),
                        it["tool"].as_str().unwrap_or("general"),
                        it["version"].as_str().unwrap_or("v1.0"),
                        plural(docs as usize, "doc", "docs")
                    )
                })
                .collect::<Vec<_>>()
                .join("\n"),
            Counts::new(),
        ))
    }

    pub fn has_originals(&self) -> bool {
        self.sources.iter().any(|s| match s {
            Source::Local { originals, .. } => !originals.allowed.is_empty(),
            Source::Remote { .. } => true,
        })
    }

    pub fn original(&self, spec: &str, page: Option<usize>, limit: u64) -> Result<crate::original::File, String> {
        use crate::original::{self, MISSING};
        let mut found = None;
        for src in &self.sources {
            let Some(rel) = selected(src, spec) else { continue };
            let file = match src {
                Source::Local { md_dir, originals, .. } => {
                    match original::fetch(md_dir, originals, rel, page, limit) {
                        Err(e) if e == MISSING => continue,
                        result => result?,
                    }
                }
                Source::Remote { url, .. } => {
                    let suffix = page.map(|n| format!("&page={n}")).unwrap_or_default();
                    let mut resp = agent(60).get(format!("{url}/v1/original?path={}{}", pct_encode(rel), suffix))
                        .call().map_err(|_| "Cannot reach the original server. Check the connection.")?;
                    if resp.status().as_u16() == 404 { continue; }
                    if !resp.status().is_success() {
                        let body: Value = resp.body_mut().read_json().unwrap_or_default();
                        return Err(body["error"].as_str().unwrap_or(MISSING).into());
                    }
                    let name = pct_decode(resp.headers().get("x-docrag-name").and_then(|s| s.to_str().ok()).ok_or(MISSING)?);
                    let bytes = original::bounded(resp.body_mut().as_reader(), limit)?;
                    original::File {name, bytes}
                }
            };
            if found.as_ref().is_some_and(|prev| prev != &file) {
                return Err(AMBIGUOUS.into());
            }
            found = Some(file);
        }
        found.ok_or_else(|| MISSING.into())
    }

    /// Remote images stay in memory until the CLI chooses an output path.
    pub fn image(&self, spec: &str, remaining: usize) -> Result<store::Figure, String> {
        if store::is_searchable_name(spec) {
            return Err(store::PICK_FIGURE.into());
        }
        let mut found: Option<store::Figure> = None;
        let mut coverage = Coverage::default();
        for src in &self.sources {
            let Some(rel) = selected(src, spec) else {
                continue;
            };
            if !coverage.begin(src) {
                continue;
            }
            let item = match src {
                Source::Local { md_dir, .. } => match store::figure(md_dir, rel, remaining) {
                    Err(e) if e == store::UPDATING || e == store::INVALID_PNG || e == store::image_limit_error() => return Err(e),
                    item => item.ok(),
                },
                Source::Remote { name, url } => {
                    match agent(60)
                        .get(&format!("{url}/v1/image?path={}", pct_encode(rel)))
                        .call()
                    {
                        Ok(resp) if resp.status().as_u16() == 404 => None,
                        Ok(resp) if resp.status().as_u16() == 413 => return Err(store::image_limit_error()),
                        Ok(mut resp) if resp.status().as_u16() >= 400 => {
                            let code = resp.status().as_u16();
                            let body: Value = resp.body_mut().read_json().unwrap_or_default();
                            return Err(self.rejected(name, code, body["error"].as_str().unwrap_or("Retry later.")));
                        }
                        Ok(mut resp) => {
                            let bytes = store::read_figure(resp.body_mut().as_reader(), remaining)?;
                            Some(store::Figure {
                                path: PathBuf::new(),
                                bytes,
                            })
                        }
                        Err(e) => {
                            coverage.missing(src, &format!("unreachable: {e}"));
                            None
                        }
                    }
                }
            };
            if let Some(item) = item {
                if found.as_ref().is_some_and(|prev| prev.bytes != item.bytes) {
                    return Err(AMBIGUOUS.into());
                }
                found.get_or_insert(item);
            }
        }
        if let Some(warning) = coverage.warning()? {
            return Err(warning);
        }
        found.ok_or_else(|| format!("Image {spec}: {}", self.missing_path(spec)))
    }

    /// Help and tools/list must never wait for remote folders or health checks.
    pub fn has_search(&self) -> bool {
        self.sources.iter().any(|src| match src {
            Source::Remote { .. } => true,
            Source::Local { md_dir, originals, .. } => {
                self.search
                    && search::has_index(
                        md_dir,
                        originals,
                        &self.default_scope(src, &mut Vec::new(), &mut Coverage::default())
                            .ok()
                            .flatten()
                            .unwrap_or_default(),
                    )
            }
        })
    }

    pub fn search(
        &self,
        query: &str,
        limit: usize,
        versions: &[String],
        all_versions: bool,
        filters: &Filters,
    ) -> Result<Answer, String> {
        let mut plan = self.filtered(filters, versions, all_versions)?;
        let mut counts = Counts::new();
        if !self.search && self.sources.iter().all(|s| matches!(s, Source::Local { .. })) {
            return Err(format!(
                "Enable search in {} with search = true and run docrag index, then restart docrag mcp if it is running.",
                self.config_path.display()
            ));
        }

        let mut qvec: Option<Vec<f32>> = None;
        let mut lists: Vec<(String, Vec<Value>)> = Vec::new();
        let mut errors = Vec::new();
        let mut coverage = Coverage::default();
        for (src, scope) in plan.items.iter().cloned() {
            coverage.attempted += 1;
            let opts = search::SearchOpts {
                filters: &scope,
                limit,
                versions,
                all_versions,
            };
            let hits = (|| -> Result<store::Listing, String> {
                match src {
                    Source::Local { md_dir, originals, .. } => {
                        if let Err(e) = fs::read_dir(md_dir) {
                            return Err(format!(
                                "Cannot open md_dir {}. Check the store and retry. {e}",
                                md_dir.display()
                            ));
                        }
                        if !self.search {
                            return Err(SEARCH_OFF.into());
                        }
                        if qvec.is_none() {
                            qvec = search::Embedder::load()?.embed(&[query.to_string()])?.pop();
                        }
                        search::local_search(md_dir, originals, qvec.as_ref().ok_or("No query embedding.")?, &opts)
                    }
                    Source::Remote { url, .. } => {
                        let body = json!({"query":query,"limit":limit,"paths":scope.wire(),"versions":versions,"all_versions":all_versions});
                        match remote_post(url, "/v1/search", body) {
                            Ok(v) if v["hits"].is_array() => Ok(remote_listing(v, "hits")),
                            Ok(_) => Err("Invalid search response.".into()),
                            Err(RemoteErr::Unreachable(e)) => Err(format!("unreachable: {e}")),
                            Err(RemoteErr::Rejected(_, e, _)) if e == SEARCH_OFF => Err(e),
                            Err(RemoteErr::Rejected(code, e, _)) => Err(format!("returned HTTP {code}: {e}")),
                        }
                    }
                }
            })();
            match hits {
                Ok((h, warnings, searched)) => {
                    filters::add_counts(&mut counts, searched);
                    errors.extend(warnings.iter().map(|w| self.warning(src, w)));
                    lists.push((src.name().to_string(), h));
                }
                Err(e) if e == SEARCH_OFF => {
                    plan.failed = true;
                    let (name, target, restart) = match src {
                        Source::Local { .. } => {
                            (src.name(), format!("in {}", self.config_path.display()), "docrag mcp if it is running")
                        }
                        Source::Remote { name, url } if name == "server_url" => {
                            (url.as_str(), "on that server".into(), "that server")
                        }
                        Source::Remote { name, .. } => (name.as_str(), format!("on the {name} server"), "that server"),
                    };
                    errors.push(format!(
                        "search is off on {name}. Set search = true {target}, run docrag index, then restart {restart}."
                    ));
                }
                Err(e) if self.sources.len() == 1 && matches!(src, Source::Local { .. }) => return Err(e),
                Err(e) => {
                    coverage.missing(src, &e);
                    errors.push(format!("{}: {e}", src.name()));
                }
            }
        }
        if lists.is_empty() {
            if coverage.failed == 0 && !errors.is_empty() {
                return Err(errors.join("\n"));
            }
            return Err(format!(
                "No source could complete the search. Check the stores and retry. {}",
                errors.join("\n")
            ));
        }
        let count = lists.len();
        if let Some(message) = plan.partial(coverage)? {
            errors.push(message);
        }
        let mut out = format_search(&fuse(lists, self.federated(), limit), count);
        if !errors.is_empty() {
            out.push_str(&format!("\nPartial search. {}", errors.join("\n")));
        }
        Ok(plan.answer(out, counts))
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

/// Reciprocal-rank fusion (k = 60) across sources, one vote per source, path, conversion and line range.
pub fn fuse(lists: Vec<(String, Vec<Value>)>, federated: bool, limit: usize) -> Vec<(f64, Value, Vec<String>)> {
    let mut merged: Vec<(f64, Value, Vec<String>)> = Vec::new();
    let mut by_key: HashMap<String, usize> = HashMap::new();
    for (sname, hits) in lists {
        let mut seen = BTreeSet::new();
        for (rank, mut h) in hits.into_iter().enumerate() {
            let path = h["md_path"].as_str().unwrap_or("").to_owned();
            if federated {
                qualify(&mut h, "md_path", &sname);
            }
            let rrf = 1.0 / (60.0 + (rank + 1) as f64);
            let lab = label(federated, &sname, &h);
            let sha = h["raw_sha256"].as_str().unwrap_or("");
            let id = if sha.is_empty() {
                h["md_path"].as_str().unwrap_or("").to_string()
            } else {
                sha.to_string()
            };
            let key = format!(
                "{id}:{path}:{}:{}:{}-{}",
                h["md_sha256"].as_str().unwrap_or(&sname),
                h["image_digest"].as_str().unwrap_or_default(),
                h["start"],
                h["end"]
            );
            let first_in_source = seen.insert(key.clone());
            match by_key.get(&key) {
                Some(&i) => {
                    if first_in_source {
                        merged[i].0 += rrf;
                    }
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
    let mut out = vec![format!(
        "{} across {}",
        plural(hits.len(), "result", "results"),
        plural(n_sources, "source", "sources")
    )];
    for (_, h, labels) in hits {
        let first = h["first_line"].as_str().unwrap_or("");
        let loc = format!(
            "[{}] {}:{}-{}",
            labels.join(", "),
            h["md_path"].as_str().unwrap_or(""),
            h["start"],
            h["end"]
        );
        out.push(if first.is_empty() {
            loc
        } else {
            format!("{loc} {first}")
        });
    }
    out.join("\n")
}
