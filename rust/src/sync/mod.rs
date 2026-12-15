//! Document sources that feed the writer: a OneDrive-synced folder, SharePoint through Microsoft Graph, and a
//! GitHub repository at one commit (ports of `sharepoint.py` and `github.py`).
//!
//! Every file reaches the store through [`ingest`], the one place that publishes. For now it hands the file to
//! `docrag-ingest add` (the same contract as `handoff.rs`); the Rust writer replaces that body, and [`prepare`]
//! and [`refresh_index`], without touching the syncs. The syncs' own files keep the Python layout, so either
//! program can continue a sync the other started:
//! - `md/.sharepoint_delta.json`: `{scope: deltaLink}`, scope = JSON of [url, md, category, vendor, tool, backfill]
//! - `md/.sharepoint_items.json`: `{"category\tvendor\ttool\tname": [drive, item]}`, written under `.ingest.lock`
//! - `md/.sharepoint_tokens-<sha256>`: the refresh token (0600), rotated under `.sharepoint_tokens.lock`

pub mod github;
mod graph;
pub mod sharepoint;

use crate::store::{self, Meta};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::{Read, Seek, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

pub const IMAGE_EXTS: [&str; 6] = ["png", "jpg", "jpeg", "webp", "bmp", "gif"];

#[derive(clap::Args, Clone)]
pub struct Common {
    #[arg(long, help = "Override md_dir in the selected store")]
    md: Option<String>,
    #[arg(long, help = "Override raw_dir in the selected store")]
    raw: Option<String>,
    #[arg(long, help = "Directory for replaced originals")]
    archive: Option<String>,
    #[arg(long, default_value = "docs")]
    category: String,
    #[arg(long)]
    vendor: String,
    #[arg(long)]
    tool: String,
    #[arg(long, help = "Store plain .md instead of .md.zst")]
    no_compress: bool,
    #[arg(long, value_parser = ["docling", "docmill"])]
    converter: Option<String>,
    #[arg(long)]
    ocr: bool,
    #[arg(long, default_value = "")]
    caption_url: String,
    #[arg(long, default_value = "")]
    caption_model: String,
    #[arg(long, conflicts_with = "no_index", help = "Refresh the search index")]
    index: bool,
    #[arg(long, help = "Do not touch the search index")]
    no_index: bool,
}

/// The hidden writer subcommands, with the arguments of `docrag-ingest onedrive`, `sharepoint` and `add --from-github`.
#[derive(clap::Subcommand)]
pub enum SyncCmd {
    /// Ingest new files from a OneDrive-synced SharePoint folder
    #[command(hide = true, name = "writer-sync-onedrive")]
    Onedrive {
        folder: PathBuf,
        #[arg(long, default_value_t = 10.0)]
        debounce_minutes: f64,
        #[arg(long, default_value = "")]
        source_url_base: String,
        #[command(flatten)]
        common: Common,
    },
    /// Pull a SharePoint file or folder via Microsoft Graph
    #[command(hide = true, name = "writer-sync-sharepoint")]
    Sharepoint {
        url: String,
        #[arg(long)]
        tenant_id: String,
        #[arg(long)]
        client_id: String,
        #[arg(long)]
        no_backfill: bool,
        #[command(flatten)]
        common: Common,
    },
    /// Import a GitHub repository at one commit
    #[command(hide = true, name = "writer-import-github")]
    Github {
        #[arg(long = "from-github", value_name = "OWNER/REPO")]
        repo: String,
        #[arg(long = "ref")]
        git_ref: Option<String>,
        #[arg(long = "path", value_name = "SUBFOLDER")]
        paths: Vec<String>,
        #[arg(long = "version")]
        version: Option<String>,
        #[arg(long)]
        not_latest: bool,
        #[arg(long)]
        replace: bool,
        #[arg(long)]
        reconvert: bool,
        #[command(flatten)]
        common: Common,
    },
}

/// One store and the conversion settings every handed-over file shares.
pub struct SyncOpts {
    pub md: PathBuf,
    pub raw: PathBuf,
    pub archive: PathBuf,
    pub category: String,
    pub vendor: String,
    pub tool: String,
    pub compress: bool,
    pub index: bool,
    writer: Vec<String>,
    config: Option<PathBuf>,
    converter: Option<String>,
    ocr: bool,
    caption: Option<(String, String)>,
}

/// One file for the writer, with the name and provenance the sync chose.
pub struct IngestFile<'a> {
    pub path: &'a Path,
    /// Original name, relative to the version folder.
    pub rel: &'a str,
    pub version: &'a str,
    pub is_latest: bool,
    /// Markdown name from [`markdown_names`] (empty: the writer picks one).
    pub markdown_name: &'a str,
    pub source_url: &'a str,
    pub source_version: &'a str,
    /// SharePoint drive and item that reserved `markdown_name`.
    pub graph_identity: Option<(&'a str, &'a str)>,
    /// Folder that a Markdown file's image links resolve against.
    pub image_root: Option<&'a Path>,
    pub replace: bool,
    pub reconvert: bool,
}

impl<'a> IngestFile<'a> {
    /// The latest version, named by the writer, without provenance.
    pub fn new(path: &'a Path, rel: &'a str, version: &'a str) -> Self {
        IngestFile {
            path,
            rel,
            version,
            is_latest: true,
            markdown_name: "",
            source_url: "",
            source_version: "",
            graph_identity: None,
            image_root: None,
            replace: false,
            reconvert: false,
        }
    }
}

pub enum IngestError {
    /// The version exists with different content (exit 3).
    Exists(String),
    Failed(String),
}

impl IngestError {
    pub fn message(&self) -> &str {
        match self {
            IngestError::Exists(m) | IngestError::Failed(m) => m,
        }
    }
}

/// Publish one file and return its result row (`status`, `path`, `raw_sha256`, ...).
pub fn ingest(file: &IngestFile, o: &SyncOpts) -> Result<Value, IngestError> {
    let mut c = o.writer_command();
    c.arg("add").arg(file.path);
    c.arg(format!("--name={}", file.rel)).arg(format!("--version={}", file.version));
    if !file.is_latest {
        c.arg("--not-latest");
    }
    if file.replace {
        c.arg("--replace");
    }
    if file.reconvert {
        c.arg("--reconvert");
    }
    if !o.compress {
        c.arg("--no-compress");
    }
    for (flag, value) in [
        ("--markdown-name", file.markdown_name),
        ("--source-url", file.source_url),
        ("--source-version", file.source_version),
    ] {
        if !value.is_empty() {
            c.arg(format!("{flag}={value}"));
        }
    }
    if let Some((drive, item)) = file.graph_identity {
        c.arg("--graph-identity").arg(drive).arg(item);
    }
    if let Some(root) = file.image_root {
        let mut arg = std::ffi::OsString::from("--image-root=");
        arg.push(root);
        c.arg(arg);
    }
    o.scope_args(&mut c);
    c.arg(format!("--category={}", o.category))
        .arg(format!("--vendor={}", o.vendor))
        .arg(format!("--tool={}", o.tool));
    if let Some(converter) = &o.converter {
        c.arg(format!("--converter={converter}"));
    }
    if o.ocr {
        c.arg("--ocr");
    }
    if let Some((url, model)) = &o.caption {
        c.arg(format!("--caption-url={url}")).arg(format!("--caption-model={model}"));
    }
    c.arg("--no-index");
    let (code, stdout, error) = o.run(c).map_err(IngestError::Failed)?;
    match code {
        Some(0) => serde_json::from_slice::<Value>(&stdout)
            .ok()
            .and_then(|mut v| v["results"].as_array_mut().and_then(|rows| rows.pop()))
            .ok_or_else(|| IngestError::Failed(format!("Unreadable output from {}. Check the writer and retry.", o.writer[0]))),
        Some(store::EXIT_EXISTS) => Err(IngestError::Exists(error)),
        _ => Err(IngestError::Failed(error)),
    }
}

/// Validate the roots, replay an interrupted publication and claim the store (create it when new).
pub fn prepare(o: &SyncOpts) -> Result<(), String> {
    let mut c = o.writer_command();
    c.arg("init");
    o.scope_args(&mut c);
    match o.run(c)? {
        (Some(0), _, _) => Ok(()),
        (_, _, error) => Err(error),
    }
}

/// Bring the search index up to date after a sync; returns the touched rows' warnings, as Python's `finish_index`.
pub fn refresh_index(o: &SyncOpts, touched: &[Value]) -> Result<Vec<String>, String> {
    if !o.index {
        return Ok(Vec::new());
    }
    let mut c = o.writer_command();
    c.arg("index");
    o.scope_args(&mut c);
    let (code, _, error) = o.run(c)?;
    if code != Some(0) {
        return Err(error);
    }
    Ok(touched.iter().filter_map(|row| row["warning"].as_str().map(String::from)).collect())
}

impl SyncOpts {
    fn writer_command(&self) -> Command {
        let mut c = Command::new(&self.writer[0]);
        c.args(&self.writer[1..]).env("PYTHONIOENCODING", "utf-8");
        // With exporter = "rust" the writer calls back into this same program for `docrag export-md`.
        if std::env::var_os("DOCRAG_BIN").is_none() {
            if let Ok(exe) = std::env::current_exe() {
                c.env("DOCRAG_BIN", exe);
            }
        }
        if let Some(config) = &self.config {
            c.env("DOCRAG_CONFIG", config);
        }
        c
    }

    fn scope_args(&self, c: &mut Command) {
        for (key, path) in [("--md=", &self.md), ("--raw=", &self.raw), ("--archive=", &self.archive)] {
            let mut arg = std::ffi::OsString::from(key);
            arg.push(path);
            c.arg(arg);
        }
    }

    /// Exit code, stdout and the writer's last error sentence. Other stderr lines pass through.
    fn run(&self, mut c: Command) -> Result<(Option<i32>, Vec<u8>, String), String> {
        c.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let out = c
            .output()
            .map_err(|e| format!("Cannot run {}. Install docrag-ingest or set ingest_command. {e}", self.writer[0]))?;
        let stderr = String::from_utf8_lossy(&out.stderr);
        let mut error = None;
        for line in stderr.lines() {
            match line.strip_prefix("docrag-ingest error: ") {
                Some(e) => error = Some(e.to_string()),
                None => eprintln!("{line}"),
            }
        }
        let error = error.unwrap_or_else(|| format!("{} failed ({}). Check the writer and retry.", self.writer[0], out.status));
        Ok((out.status.code(), out.stdout, error))
    }
}

// ---------- the hidden subcommands ----------

/// Run a writer subcommand; returns the exit code.
pub fn run(cmd: SyncCmd, config: Option<&Path>) -> i32 {
    match execute(cmd, config) {
        Ok(code) => code,
        Err(IngestError::Exists(e)) => {
            eprintln!("docrag error: {e}");
            store::EXIT_EXISTS
        }
        Err(IngestError::Failed(e)) => {
            eprintln!("docrag error: {e}");
            1
        }
    }
}

fn execute(cmd: SyncCmd, config: Option<&Path>) -> Result<i32, IngestError> {
    let fail = IngestError::Failed;
    let cfg = crate::engine::load_config(config).map_err(fail)?;
    let common = match &cmd {
        SyncCmd::Onedrive { common, .. } | SyncCmd::Sharepoint { common, .. } | SyncCmd::Github { common, .. } => common,
    };
    let o = options(&cfg, config, common).map_err(fail)?;
    let report = match cmd {
        SyncCmd::Onedrive { folder, debounce_minutes, source_url_base, .. } => {
            sharepoint::sync_onedrive_folder(&folder, &o, debounce_minutes, &source_url_base, None).map_err(fail)?
        }
        SyncCmd::Sharepoint { url, tenant_id, client_id, no_backfill, .. } => {
            prepare(&o).map_err(fail)?;
            let token = graph::device_code_login(&tenant_id, &client_id, &o.md).map_err(fail)?;
            sharepoint::pull_from_sharepoint(&url, &token, &o, !no_backfill, None).map_err(fail)?
        }
        SyncCmd::Github { repo, git_ref, paths, version, not_latest, replace, reconvert, .. } => {
            let args = github::Args { repo, git_ref, paths, version, is_latest: !not_latest, replace, reconvert };
            github::import(&args, &cfg, &o)?;
            return Ok(0);
        }
    };
    println!("{}", py_dumps(&report, Some(2), true));
    let failed = |key: &str| report[key].as_array().is_some_and(|v| !v.is_empty());
    if failed("errors") || failed("conflicts") {
        eprintln!("Sync incomplete. Check errors and conflicts in the results and retry.");
        return Ok(1);
    }
    Ok(0)
}

fn options(cfg: &crate::engine::Config, config: Option<&Path>, c: &Common) -> Result<SyncOpts, String> {
    let target = crate::engine::destination(cfg, c.md.as_deref(), c.raw.as_deref(), c.archive.as_deref())?;
    let crate::engine::Source::Local { md_dir, originals, .. } = target else {
        return Err("Run syncs on the writer host with a local store. Pass --md, --raw and --archive.".into());
    };
    if !cfg.categories.iter().any(|x| x == &c.category) {
        let list = if cfg.categories.is_empty() { "none".to_string() } else { cfg.categories.join(", ") };
        return Err(format!("Unknown category '{}'. Configured categories: {list}. Pass --category with a configured name or add it to categories above [paths] in docrag.toml.", c.category));
    }
    if c.caption_url.is_empty() != c.caption_model.is_empty() {
        return Err("Pass --caption-url and --caption-model together.".into());
    }
    let converter = c.converter.clone().or_else(|| cfg.converter.clone());
    if converter.as_deref() == Some("docmill") && c.ocr {
        return Err("--ocr is for --converter docling. docmill runs its own OCR on pages without a text layer.".into());
    }
    if cfg.exporter.as_deref() == Some("rust") && !c.caption_url.is_empty() {
        return Err("Figure captions need exporter = \"python\". Drop --caption-url or the exporter setting.".into());
    }
    for (what, value) in [("category", &c.category), ("vendor", &c.vendor), ("tool", &c.tool)] {
        if !store::component(value) {
            return Err(format!("invalid {what}: {value}"));
        }
    }
    let writer = if cfg.ingest_command.is_empty() { vec!["docrag-ingest".to_string()] } else { cfg.ingest_command.clone() };
    Ok(SyncOpts {
        md: md_dir,
        raw: originals.raw,
        archive: originals.archive,
        category: c.category.clone(),
        vendor: c.vendor.clone(),
        tool: c.tool.clone(),
        compress: !c.no_compress,
        index: if c.index { true } else if c.no_index { false } else { cfg.search },
        writer,
        config: config.map(Path::to_path_buf).or_else(|| cfg.config_path.as_deref().and_then(|p| std::path::absolute(p).ok())),
        converter: c.converter.clone(),
        ocr: c.ocr,
        caption: (!c.caption_url.is_empty()).then(|| (c.caption_url.clone(), c.caption_model.clone())),
    })
}

// ---------- the writer lock and the store files the syncs keep ----------

/// md/.ingest.lock (and the token lock), interlocking with Python's `store.Lock`: `flock` on Unix,
/// `LockFileEx` on Windows (overlapping `msvcrt.locking`'s first byte). The file is never removed.
pub struct Lock {
    _file: fs::File,
}

impl Lock {
    pub fn acquire(path: &Path) -> Result<Lock, String> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("Cannot create {}. Check permissions and retry. {e}", parent.display()))?;
        }
        if path.is_dir() {
            return Err(format!("Legacy lock {}. Stop writers on all hosts before removing the directory.", path.display()));
        }
        let mut file = fs::OpenOptions::new()
            .read(true)
            .append(true)
            .create(true)
            .open(path)
            .map_err(|e| format!("Cannot open {}. Check permissions and retry. {e}", path.display()))?;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(600);
        loop {
            match file.try_lock() {
                Ok(()) => break,
                Err(fs::TryLockError::WouldBlock) if std::time::Instant::now() < deadline => {
                    std::thread::sleep(std::time::Duration::from_millis(100))
                }
                Err(_) => {
                    let mut owner = String::new();
                    let _ = file.seek(std::io::SeekFrom::Start(1)).and_then(|_| file.read_to_string(&mut owner));
                    return Err(format!("Busy lock {} {owner}. Check the writer and retry.", path.display()));
                }
            }
        }
        let time = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_secs_f64();
        let _ = file.set_len(0);
        let _ = write!(file, " host={} pid={} time={time}", hostname(), std::process::id());
        Ok(Lock { _file: file })
    }
}

fn hostname() -> String {
    #[cfg(unix)]
    {
        let mut buf = [0u8; 256];
        if unsafe { libc::gethostname(buf.as_mut_ptr().cast(), buf.len()) } == 0 {
            let end = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
            return String::from_utf8_lossy(&buf[..end]).into_owned();
        }
        String::new()
    }
    #[cfg(not(unix))]
    {
        std::env::var("COMPUTERNAME").unwrap_or_default()
    }
}

const FORMAT: &[u8] = b"0.4.0\n";

fn check_format(md: &Path) -> Result<(), String> {
    match fs::read(md.join(".docrag-format")) {
        Ok(v) if v == FORMAT => Ok(()),
        Ok(_) => Err("Unknown store format. Use a writer matching this store.".into()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound && !listed(md, ".docrag-format") => {
            atomic_write(&md.join(".docrag-format"), FORMAT)
        }
        Err(e) => Err(format!("Cannot read {}. Check the storage and retry. {e}", md.join(".docrag-format").display())),
    }
}

/// A share can misreport one lookup: trust "not found" only when the folder listing agrees.
fn listed(folder: &Path, name: &str) -> bool {
    fs::read_dir(folder).is_ok_and(|entries| entries.flatten().any(|e| e.file_name() == name))
}

/// Run `f` under md/.ingest.lock after any journalled publication was replayed.
pub fn locked<T>(o: &SyncOpts, mut f: impl FnMut() -> Result<T, String>) -> Result<T, String> {
    for _ in 0..3 {
        let lock = Lock::acquire(&o.md.join(".ingest.lock"))?;
        let pending = o.md.join(".pending.json");
        if !pending.exists() && !listed(&o.md, ".pending.json") {
            check_format(&o.md)?;
            let out = f();
            drop(lock);
            return out;
        }
        drop(lock);
        prepare(o)?;
    }
    Err("Another writer keeps publishing. Retry when other writers have finished.".into())
}

/// Write through a temporary file and an atomic rename, with the permissions the umask gives a new file.
pub fn atomic_write(path: &Path, data: &[u8]) -> Result<(), String> {
    write_replace(path, data, 0o666)
}

/// As [`atomic_write`], readable by the owner only (a credential).
pub fn atomic_write_private(path: &Path, data: &[u8]) -> Result<(), String> {
    write_replace(path, data, 0o600)
}

fn write_replace(path: &Path, data: &[u8], mode: u32) -> Result<(), String> {
    let folder = path.parent().unwrap_or(Path::new("."));
    let mut builder = tempfile::Builder::new();
    builder.prefix(".tmp-");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        builder.permissions(fs::Permissions::from_mode(mode));
    }
    #[cfg(not(unix))]
    let _ = mode;
    let mut tmp = builder
        .tempfile_in(folder)
        .map_err(|e| format!("Cannot write in {}. Check permissions and retry. {e}", folder.display()))?;
    tmp.write_all(data)
        .and_then(|_| tmp.as_file().sync_all())
        .map_err(|e| format!("Cannot write {}. Free space and retry. {e}", path.display()))?;
    tmp.persist(path).map_err(|e| format!("Cannot replace {}. Check permissions and retry. {e}", path.display()))?;
    Ok(())
}

/// Every manifest row of one tool, all versions.
pub fn tool_rows(md: &Path, category: &str, vendor: &str, tool: &str) -> Result<Vec<Meta>, String> {
    let dir = md.join(category).join(vendor).join(tool);
    let entries = match fs::read_dir(&dir) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(format!("Cannot list {}. Check the storage and retry. {e}", dir.display())),
    };
    let mut folders: Vec<String> = entries
        .flatten()
        .filter(|e| e.file_type().is_ok_and(|t| t.is_dir()))
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| !store::is_hidden(n))
        .collect();
    folders.sort();
    let mut rows = Vec::new();
    for ver in folders {
        let folder = format!("{category}/{vendor}/{tool}/{ver}");
        let text = match fs::read_to_string(md.join(&folder).join("manifest.tsv")) {
            Ok(text) => text,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => return Err(format!("Cannot read {folder}/manifest.tsv. Check the storage and retry. {e}")),
        };
        rows.extend(store::parse_manifest(&text, &folder).map_err(|reason| {
            format!("Cannot read {folder}/manifest.tsv. {reason} Restore the manifest from backup and retry.")
        })?);
    }
    Ok(rows)
}

/// Reserved SharePoint keys, read under the publication lock.
/// SharePoint drive and item.
pub type Identity = (String, String);

pub fn graph_owners(md: &Path) -> Result<Vec<(String, Identity)>, String> {
    let invalid = || "Invalid SharePoint identities. Restore .sharepoint_items.json from backup and retry.".to_string();
    let data = match fs::read(md.join(".sharepoint_items.json")) {
        Ok(data) => data,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound && !listed(md, ".sharepoint_items.json") => return Ok(Vec::new()),
        Err(e) => return Err(format!("Cannot read .sharepoint_items.json. Check the storage and retry. {e}")),
    };
    let map: serde_json::Map<String, Value> = serde_json::from_slice(&data).map_err(|_| invalid())?;
    let mut out = Vec::new();
    for (key, pair) in map {
        match pair.as_array().map(Vec::as_slice) {
            Some([Value::String(a), Value::String(b)]) if !a.is_empty() && !b.is_empty() => out.push((key, (a.clone(), b.clone()))),
            _ => return Err(invalid()),
        }
    }
    Ok(out)
}

// ---------- names (ports of store.py) ----------

pub fn fold(s: &str) -> String {
    unicase::UniCase::new(s).to_folded_case()
}

pub fn ext_lower(name: &str) -> String {
    let base = name.rsplit('/').next().unwrap_or(name);
    match base.get(1..).and_then(|rest| rest.rfind('.')) {
        Some(i) => base[i + 2..].to_lowercase(),
        None => String::new(),
    }
}

pub fn source_name(m: &Meta) -> String {
    let prefix = format!("raw/{}/{}/{}/{}-{}/", m.category, m.vendor, m.tool, m.version, &m.raw_sha256[..12.min(m.raw_sha256.len())]);
    match m.raw_path.strip_prefix(&prefix) {
        Some(rest) => rest.to_string(),
        None => m.raw_path.splitn(5, '/').last().unwrap_or("").to_string(),
    }
}

fn md_name_for(rel: &str) -> String {
    if store::TEXT_EXTS.contains(&ext_lower(rel).as_str()) {
        return rel.to_string();
    }
    match rel.rfind('.') {
        Some(i) if !rel[i..].contains('/') => format!("{}.md", &rel[..i]),
        _ => format!("{rel}.md"),
    }
}

fn md_rest(m: &Meta) -> String {
    let rest = m.md_path.splitn(5, '/').last().unwrap_or("");
    rest.strip_suffix(".zst").unwrap_or(rest).to_string()
}

/// Port of `store.markdown_names`: one uncompressed Markdown name per source name, respecting earlier versions.
pub fn markdown_names<'a>(names: impl IntoIterator<Item = &'a str>, rows: &[Meta], version: &str) -> Result<HashMap<String, String>, String> {
    let names: HashSet<&str> = names.into_iter().collect();
    let folded: HashSet<String> = names.iter().map(|n| fold(n)).collect();
    if folded.len() != names.len() {
        return Err("Source names differ only by case. Rename one and retry.".into());
    }
    let target = if version.is_empty() { String::new() } else { store::norm_ver(version).to_lowercase() };
    let mut previous: HashMap<String, String> = HashMap::new();
    let mut owners: HashMap<String, (String, String)> = HashMap::new();
    let mut stored_paths: HashMap<String, String> = HashMap::new();
    let mut existing: HashMap<String, String> = HashMap::new();
    for m in rows {
        let rel = source_name(m);
        let path = md_rest(m);
        if !target.is_empty() && m.version.to_lowercase() == target {
            if folded.contains(&fold(&rel)) && !names.contains(rel.as_str()) {
                return Err("The source path differs only by case. Use its stored spelling.".into());
            }
            existing.entry(rel.clone()).or_insert_with(|| path.clone());
            stored_paths.insert(fold(&path), path.clone());
        }
        if m.is_latest || !owners.contains_key(&fold(&path)) {
            owners.insert(fold(&path), (fold(&rel), path.clone()));
        }
        if m.is_latest || !previous.contains_key(&fold(&rel)) {
            previous.insert(fold(&rel), fold(&path));
        }
    }
    let mut groups: BTreeMap<String, Vec<&str>> = BTreeMap::new();
    for rel in &names {
        groups.entry(fold(&md_name_for(rel))).or_default().push(rel);
    }
    let mut result = HashMap::new();
    for (base, group) in &groups {
        for rel in group {
            if let Some(path) = existing.get(*rel) {
                result.insert(rel.to_string(), path.clone());
                continue;
            }
            let text = store::TEXT_EXTS.contains(&ext_lower(rel).as_str());
            let path = match previous.get(&fold(rel)) {
                Some(old) if owners[old].0 == fold(rel) => owners[old].1.clone(),
                _ if (group.len() > 1 && !text) || owners.contains_key(base) => {
                    let mut path = format!("{rel}.md");
                    if let Some((owner, stored)) = owners.get(&fold(&path)) {
                        if *owner != fold(rel) {
                            return Err(format!("Markdown name collision at {path}. Rename {rel} and retry."));
                        }
                        path = stored.clone();
                    }
                    path
                }
                _ => md_name_for(rel),
            };
            result.insert(rel.to_string(), path);
        }
    }
    let values: HashSet<&String> = result.values().collect();
    if values.len() != result.len() {
        return Err("Several originals need the same Markdown name. Rename one and retry.".into());
    }
    let folded_values: HashSet<String> = result.values().map(|p| fold(p)).collect();
    if folded_values.len() != result.len() || result.values().any(|p| stored_paths.get(&fold(p)).is_some_and(|s| s != p)) {
        return Err("Markdown paths differ only by case. Rename one and retry.".into());
    }
    let all: Vec<&String> = stored_paths.values().chain(result.values()).collect();
    let mut figures: HashMap<String, &String> = HashMap::new();
    for path in &all {
        let folder = match path.rsplit_once('/') {
            Some((dir, _)) => format!("{dir}/{}_assets", crate::export::assets_stem(path)),
            None => format!("{}_assets", crate::export::assets_stem(path)),
        };
        let other = *figures.entry(fold(&folder)).or_insert(path);
        if fold(other) != fold(path) {
            return Err(format!("{other} and {path} would share the figure folder {folder}. Rename one of them and retry."));
        }
    }
    let mut unique: HashMap<String, &String> = HashMap::new();
    for path in all {
        unique.insert(fold(path), path);
    }
    check_nesting(unique.values().map(|p| p.as_str()))?;
    Ok(result)
}

fn check_nesting<'a>(names: impl Iterator<Item = &'a str>) -> Result<(), String> {
    let names: Vec<&str> = names.collect();
    let mut stored: HashMap<String, &str> = HashMap::new();
    for name in &names {
        for path in [name.to_string(), format!("{name}.zst")] {
            stored.entry(fold(&path)).or_insert(name);
        }
    }
    for name in &names {
        let parts: Vec<&str> = name.split('/').collect();
        for i in 1..parts.len() {
            if let Some(other) = stored.get(&fold(&parts[..i].join("/"))) {
                return Err(format!("{other} and {name} would need the same path as a document and as a folder. Rename one of them and retry."));
            }
        }
    }
    Ok(())
}

// ---------- Python-compatible text ----------

/// `urllib.parse.quote(s, safe)`: UTF-8 bytes, letters, digits and `_.-~` kept, the rest %XX.
pub fn quote(s: &str, safe: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || b"_.-~".contains(&b) || (b.is_ascii() && safe.as_bytes().contains(&b)) {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn py_str(s: &str, ascii: bool, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 || (ascii && !c.is_ascii()) => {
                let mut units = [0u16; 2];
                for unit in c.encode_utf16(&mut units) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// `json.dumps(value, indent=indent, sort_keys=sort)` with Python's default separators and ensure_ascii.
pub fn py_dumps(v: &Value, indent: Option<usize>, sort: bool) -> String {
    fn walk(v: &Value, indent: Option<usize>, sort: bool, depth: usize, out: &mut String) {
        let (sep, colon) = if indent.is_some() { (",", ": ") } else { (", ", ": ") };
        let newline = |out: &mut String, depth: usize| {
            if let Some(n) = indent {
                out.push('\n');
                out.push_str(&" ".repeat(n * depth));
            }
        };
        match v {
            Value::Array(items) if !items.is_empty() => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push_str(sep);
                    }
                    newline(out, depth + 1);
                    walk(item, indent, sort, depth + 1, out);
                }
                newline(out, depth);
                out.push(']');
            }
            Value::Object(map) if !map.is_empty() => {
                out.push('{');
                let mut keys: Vec<&String> = map.keys().collect();
                if sort {
                    keys.sort();
                }
                for (i, key) in keys.into_iter().enumerate() {
                    if i > 0 {
                        out.push_str(sep);
                    }
                    newline(out, depth + 1);
                    py_str(key, true, out);
                    out.push_str(colon);
                    walk(&map[key], indent, sort, depth + 1, out);
                }
                newline(out, depth);
                out.push('}');
            }
            Value::Array(_) => out.push_str("[]"),
            Value::Object(_) => out.push_str("{}"),
            Value::String(s) => py_str(s, true, out),
            Value::Number(n) if n.is_f64() => {
                let f = n.as_f64().unwrap_or_default();
                out.push_str(&if f.fract() == 0.0 && f.abs() < 1e16 { format!("{f:.1}") } else { format!("{f}") });
            }
            other => out.push_str(&other.to_string()),
        }
    }
    let mut out = String::new();
    walk(v, indent, sort, 0, &mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_json_and_quote() {
        let v = serde_json::json!(["https://sp/Specs", "/m\u{e9}d", "docs", true]);
        assert_eq!(py_dumps(&v, None, false), "[\"https://sp/Specs\", \"/m\\u00e9d\", \"docs\", true]");
        let v = serde_json::json!({"b": [], "a": {"x": "\u{1F600}"}});
        assert_eq!(py_dumps(&v, Some(2), true), "{\n  \"a\": {\n    \"x\": \"\\ud83d\\ude00\"\n  },\n  \"b\": []\n}");
        assert_eq!(quote("a b/é~", "/"), "a%20b/%C3%A9~");
        assert_eq!(ext_lower("dir.x/.hidden"), "");
        assert_eq!(ext_lower("a/B.PDF"), "pdf");
    }

    #[test]
    fn markdown_names_disambiguate_same_stem() {
        let names = markdown_names(["a.pdf", "a.docx", "b.md"], &[], "1").unwrap_or_default();
        assert_eq!(names["a.pdf"], "a.pdf.md");
        assert_eq!(names["a.docx"], "a.docx.md");
        assert_eq!(names["b.md"], "b.md");
        assert!(markdown_names(["A.md", "a.md"], &[], "1").is_err());
    }
}
