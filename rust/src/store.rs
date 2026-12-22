//! Read-only access to a local store: manifests, ls/stat/grep/read/find/sources.
//! The store is written only by the writer (`writer/`, `docrag add`; format: docs/STORE_FORMAT.md).
//!
//! Layout:
//!   raw/{category}/{vendor}/{tool}/{version}-{sha12}/{name}                original bytes, read-only
//!   md/{category}/{vendor}/{tool}/{version}/{name}.md[.zst]     Markdown
//!   md/{category}/{vendor}/{tool}/{version}/manifest.tsv        one manifest per version folder
//! A damaged manifest must never make its documents appear unversioned.

use crate::filters::{Filters, Versions};
use regex::{Regex, RegexBuilder};
use ring::digest;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use walkdir::WalkDir;

pub const CATEGORIES: [&str; 4] = ["docs", "src", "internal", "feedback"];
/// Text files in the store that grep, read and stat work on (`.zst`-compressed or not).
pub const TEXT_EXTS: [&str; 3] = ["md", "txt", "csv"];
/// File types the writer accepts (used to pick files out of folders before handing them over).
pub const INGEST_EXTS: [&str; 9] = ["pdf", "html", "htm", "docx", "pptx", "xlsx", "csv", "md", "txt"];
/// Archives the writer unpacks like a folder (.zip, .tar.gz/.tgz, .tar.zst/.tzst).
pub const ARCHIVE_SUFFIXES: [&str; 5] = [".zip", ".tar.gz", ".tgz", ".tar.zst", ".tzst"];

pub fn check_version(version: &str) -> Result<(), String> {
    if version.contains(',') {
        return Err("Choose a version without commas. The -V filter separates versions with commas.".into());
    }
    Ok(())
}

pub fn is_archive(name: &str) -> bool {
    let low = name.to_ascii_lowercase();
    ARCHIVE_SUFFIXES.iter().any(|s| low.ends_with(s))
}

pub fn can_ingest(name: &str) -> bool {
    let low = name.to_ascii_lowercase();
    is_archive(&low) || low.rsplit_once('.').is_some_and(|(_, x)| INGEST_EXTS.contains(&x))
}

/// Exit code for "same version already exists with a different hash".
pub const EXIT_EXISTS: i32 = 3;

#[derive(Debug, Clone, Default)]
pub struct Meta {
    pub md_path: String,
    pub raw_path: String,
    pub raw_sha256: String,
    pub category: String,
    pub vendor: String,
    pub tool: String,
    pub version: String,
    pub is_latest: bool,
    pub priority: f64,
    pub docling_version: String,
    pub source_url: String,
    pub source_version: String,
    pub title: String,
    pub headings: String,
    pub md_sha256: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GrepMatch {
    #[serde(default)]
    pub md_sha256: String,
    pub path: String,
    pub raw_sha256: String,
    pub vendor: String,
    pub tool: String,
    pub version: String,
    pub is_latest: bool,
    pub priority: f64,
    pub lines: Vec<String>,
    pub match_count: usize,
    /// Digest of imported Markdown images: identical Markdown can carry different figures.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub image_digest: String,
}

// ---------- small shared helpers ----------

pub fn norm_ver(ver: &str) -> String {
    let t = ver.trim();
    if t.starts_with('v') || t.starts_with('V') {
        t.to_string()
    } else {
        format!("v{t}")
    }
}

pub fn version_matches(have: &str, wanted: &[String]) -> bool {
    let h = norm_ver(have).to_lowercase();
    wanted.iter().any(|w| norm_ver(w).to_lowercase() == h)
}

pub fn priority_of(category: &str) -> f64 {
    match category {
        "feedback" => 3.0,
        "internal" => 2.0,
        _ => 1.0,
    }
}

pub fn sha256_hex(data: &[u8]) -> String {
    hex_digest(digest::digest(&digest::SHA256, data))
}

pub fn hex_digest(hash: digest::Digest) -> String {
    let mut out = String::with_capacity(64);
    const HEX: &[u8] = b"0123456789abcdef";
    for &v in hash.as_ref() {
        out.push(HEX[(v >> 4) as usize] as char);
        out.push(HEX[(v & 15) as usize] as char);
    }
    out
}

/// Lines exactly as Rust's `str::lines` splits them (the Python CLI mirrors this).
pub fn split_lines(text: &str) -> Vec<&str> {
    text.lines().collect()
}

fn read_bytes_maybe_zst(path: &Path) -> Result<Vec<u8>, String> {
    let bytes = fs::read(path).map_err(|e| format!("read error: {e}"))?;
    let is_zst = path
        .extension()
        .and_then(|s| s.to_str())
        .map(|s| s.eq_ignore_ascii_case("zst"))
        .unwrap_or(false);
    let data = if is_zst {
        let mut dec = zstd::stream::read::Decoder::new(&bytes[..]).map_err(|e| format!("zstd error: {e}"))?;
        let mut out = Vec::new();
        dec.read_to_end(&mut out).map_err(|e| format!("zstd error: {e}"))?;
        out
    } else {
        bytes
    };
    Ok(data)
}

pub fn is_hidden(name: &str) -> bool {
    name.starts_with('.')
}

pub fn is_searchable_name(name: &str) -> bool {
    if is_hidden(name) || name == "manifest.tsv" {
        return false;
    }
    let lower = name.to_ascii_lowercase();
    let inner = lower.strip_suffix(".zst").unwrap_or(&lower);
    TEXT_EXTS.iter().any(|e| inner.ends_with(&format!(".{e}")))
}

/// Resolve `rel` under `root`, refusing anything that escapes it.
pub fn safe_join(root: &Path, rel: &str) -> Result<PathBuf, String> {
    join_checked(root, rel, false)?.ok_or_else(|| format!("not found: {rel}"))
}

fn join_checked(root: &Path, rel: &str, figure: bool) -> Result<Option<PathBuf>, String> {
    let name = rel.trim_end_matches('/');
    let clean = clean_rel_name(name).or_else(|err| {
        let legacy = validate_name(name, true)?;
        let folder = format!("{legacy}/");
        let asset = legacy.rsplit_once('/').and_then(|(dir, _)| dir.strip_suffix("_assets"));
        let version = legacy.split('/').take(4).collect::<Vec<_>>().join("/");
        let manifested = if legacy.split('/').count() >= 4 {
            let base = fs::canonicalize(root).map_err(|_| err.clone())?;
            let dir = base.join(&version);
            if fs::canonicalize(&dir).ok().as_ref() != Some(&dir) {
                return Err(err);
            }
            crate::manifest::load(&base, &version)
                .ok()
                .flatten()
                .is_some_and(|file| {
                    let Some(relative) = legacy.splitn(5, '/').nth(4) else {
                        return file.all(&version).is_ok_and(|rows| !rows.is_empty());
                    };
                    if figure {
                        return asset.and_then(|stem| stem.splitn(5, '/').nth(4)).is_some_and(|stem| {
                            file.selected(&version, &format!("{stem}.md"), false).is_ok_and(|rows| {
                                rows.iter().any(|m| {
                                    m.md_path.strip_suffix(".zst").unwrap_or(&m.md_path)
                                        == format!("{version}/{stem}.md")
                                })
                            })
                        });
                    }
                    file.selected(&version, relative, false)
                        .is_ok_and(|rows| rows.iter().any(|m| m.md_path == legacy))
                        || file
                            .selected(&version, &format!("{relative}/"), true)
                            .is_ok_and(|rows| rows.iter().any(|m| m.md_path.starts_with(&folder)))
                })
        } else {
            // Legacy directories above version depth can still be listed.
            root.join(&legacy).is_dir()
                && load_all_manifests(root, &Filters::default())?
                    .rows
                    .keys()
                    .any(|p| p.starts_with(&folder))
        };
        if manifested {
            Ok(legacy)
        } else {
            Err(err)
        }
    })?;
    let root_abs = fs::canonicalize(root).map_err(|e| format!("root error: {e}"))?;
    let target = match fs::canonicalize(root_abs.join(&clean)) {
        Ok(path) => path,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("Cannot open {rel}. Check permissions and retry. {e}")),
    };
    if target == root_abs.join(&clean) && target.starts_with(&root_abs) {
        Ok(Some(target))
    } else {
        Err("path escapes the store".to_string())
    }
}

pub fn document(root: &Path, rel: &str) -> Result<PathBuf, String> {
    let path = safe_join(root, rel)?;
    if path.is_file() && is_searchable_name(rel) {
        Ok(path)
    } else {
        Err("Choose a visible Markdown, text or CSV file.".into())
    }
}

/// A retrieved legacy figure can keep its original punctuation on POSIX.
/// Windows still requires portable output components.
pub fn figure_output_name(name: &str) -> Result<String, String> {
    validate_name(name, cfg!(unix))
}

pub struct Figure {
    pub path: PathBuf,
    pub bytes: Vec<u8>,
}

pub const PICK_FIGURE: &str = "Choose a figure PNG path from the document shown by grep or read.";

pub const IMAGE_MIB: usize = 12;
pub const IMAGE_BYTES: usize = IMAGE_MIB << 20;

pub fn image_limit_error() -> String {
    format!("The PNG limit is {IMAGE_MIB} MiB total. Ask for fewer or smaller figures per call.")
}

pub fn read_figure(reader: impl Read, remaining: usize) -> Result<Vec<u8>, String> {
    let mut bytes = Vec::new();
    reader.take(remaining as u64 + 1).read_to_end(&mut bytes).map_err(|e| e.to_string())?;
    if bytes.len() > remaining {
        return Err(image_limit_error());
    }
    if !complete_png(&bytes) {
        return Err(INVALID_PNG.into());
    }
    Ok(bytes)
}

pub fn figure(root: &Path, rel: &str, remaining: usize) -> Result<Figure, String> {
    targeted_snapshot(root, &[rel], || {
        if is_searchable_name(rel) {
            return Err(PICK_FIGURE.into());
        }
        let (path, bytes) = figure_inner(root, rel, remaining)?;
        Ok(Figure { path, bytes })
    })
}

fn figure_inner(root: &Path, rel: &str, remaining: usize) -> Result<(PathBuf, Vec<u8>), String> {
    let path = join_checked(root, rel, true)?.ok_or_else(|| format!("not found: {rel}"))?;
    let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
    let folder = path
        .parent()
        .and_then(Path::file_name)
        .and_then(|s| s.to_str())
        .unwrap_or("");
    let number = name.strip_prefix("fig_").and_then(|n| n.strip_suffix(".png"));
    if !folder.ends_with("_assets") || !number.is_some_and(|n| n.len() >= 3 && n.bytes().all(|b| b.is_ascii_digit())) {
        return Err("Choose a figure PNG in an _assets folder.".into());
    }
    let file = fs::File::open(&path).map_err(|e| e.to_string())?;
    Ok((path, read_figure(file, remaining)?))
}

pub const INVALID_PNG: &str = "Invalid PNG. Restore the figure or re-ingest the original.";

pub fn complete_png(bytes: &[u8]) -> bool {
    bytes.ends_with(b"\0\0\0\0IEND\xaeB\x60\x82") && validate_png(bytes).is_ok()
}

fn validate_png(bytes: &[u8]) -> Result<(), png::DecodingError> {
    let mut decoder = png::Decoder::new(std::io::Cursor::new(bytes));
    decoder.set_ignore_text_chunk(true);
    decoder.set_ignore_iccp_chunk(true);
    let mut reader = decoder.read_info()?;
    while reader.next_row()?.is_some() {}
    reader.finish()
}

/// Walk visible entries in name order, preserving errors for coverage reporting.
pub fn walk(root: &Path) -> impl Iterator<Item = walkdir::Result<walkdir::DirEntry>> {
    WalkDir::new(root)
        .sort_by_file_name()
        .into_iter()
        .filter_entry(|e| e.depth() == 0 || !is_hidden(&e.file_name().to_string_lossy()))
}

pub fn scan_warning(e: walkdir::Error) -> String {
    format!("Store scan incomplete. Check permissions and retry. {e}")
}

pub fn rel_of(root_abs: &Path, p: &Path) -> Option<String> {
    Some(p.strip_prefix(root_abs).ok()?.to_string_lossy().replace('\\', "/"))
}

// ---------- manifests ----------

pub fn parse_manifest(text: &str, folder: &str) -> Result<Vec<Meta>, &'static str> {
    let invalid = "Invalid manifest.";
    let mut lines = text.lines();
    let header = lines.next().ok_or(invalid)?;
    let cols: Vec<&str> = header.split('\t').collect();
    let names = [
        "md_path",
        "raw_path",
        "raw_sha256",
        "category",
        "vendor",
        "tool",
        "version",
        "is_latest",
        "priority",
        "docling_version",
        "source_url",
        "source_version",
        "title",
        "headings",
    ];
    let has_digest = cols.len() == names.len() + 1 && cols.starts_with(&names) && cols.last() == Some(&"md_sha256");
    if (!has_digest && cols != names) || !text.ends_with('\n') {
        return Err(invalid);
    }
    let valid_digest = |s: &str| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase());
    let mut out = Vec::new();
    // Older writers left tabs and line breaks in path fields unescaped.
    let legacy = lines.clone().any(|l| l.split('\t').count() != cols.len());
    let records: Vec<Vec<&str>> = if legacy {
        static RECORDS: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
        let rx = RECORDS.get_or_init(|| Regex::new(r"(?s)(.*?)\t(raw/.*?)\t([0-9a-f]{64}\t[^\n]*)\n").unwrap());
        rx.captures_iter(text.split_once('\n').unwrap().1)
            .map(|c| {
                let mut fields = vec![c.get(1).unwrap().as_str(), c.get(2).unwrap().as_str()];
                fields.extend(c.get(3).unwrap().as_str().split('\t'));
                fields
            })
            .collect()
    } else {
        lines.map(|l| l.split('\t').collect()).collect()
    };
    let consumed: usize = records
        .iter()
        .map(|row| row.iter().map(|v| v.len() + 1).sum::<usize>())
        .sum();
    if consumed + header.len() + 1 != text.len() {
        return Err(invalid);
    }
    for parts in records {
        if parts.len() != cols.len() || !matches!(parts[7], "true" | "false") {
            return Err(invalid);
        }
        if parts[0].is_empty() || !parts[1].starts_with("raw/") || !valid_digest(parts[2]) {
            return Err(invalid);
        }
        let raw = format!("{}/{}/{}-{}/", parts[4], parts[5], parts[6], &parts[2][..12]);
        if !component(parts[3])
            || parts[3..7].join("/") != folder
            || validate_name(parts[1], true).ok().as_deref() != Some(parts[1])
            || !parts[0].starts_with(&format!("{folder}/"))
            || validate_name(parts[0], true).ok().as_deref() != Some(parts[0])
            || !(parts[1].starts_with(&format!("raw/{raw}"))
                || parts[1].starts_with(&format!("raw/{}/{raw}", parts[3])))
        {
            return Err(invalid);
        }
        if parts[8] != format!("{:.1}", priority_of(parts[3])) {
            return Err("Invalid priority for this category.");
        }
        let digest = parts.get(14).copied().unwrap_or("");
        if !digest.is_empty() && !valid_digest(digest) {
            return Err(invalid);
        }
        out.push(Meta {
            md_sha256: digest.into(),
            md_path: parts[0].into(),
            raw_path: parts[1].into(),
            raw_sha256: parts[2].into(),
            category: parts[3].into(),
            vendor: parts[4].into(),
            tool: parts[5].into(),
            version: parts[6].into(),
            is_latest: parts[7] == "true",
            priority: priority_of(parts[3]),
            docling_version: parts[9].into(),
            source_url: parts[10].into(),
            source_version: parts[11].into(),
            title: parts[12].into(),
            headings: parts[13].into(),
        });
    }
    if out.windows(2).any(|pair| pair[0].md_path >= pair[1].md_path) {
        return Err(invalid);
    }
    Ok(out)
}

pub const UPDATING: &str = "The store is being updated or needs recovery. Retry shortly. If this persists, an add was interrupted or could not finish: stop all writers, run docrag clean-stages with the same roots and fix any problem it reports.";

pub fn publication(root: &Path) -> Result<Vec<u8>, String> {
    match fs::read(root.join(".publication")) {
        Ok(token) => Ok(token),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Vec::new()),
        Err(_) => Err(UPDATING.into()),
    }
}

pub fn snapshot<T>(root: &Path, read: impl FnMut() -> Result<T, String>) -> Result<T, String> {
    targeted_snapshot(root, &[] as &[&str], read)
}

// Compare logical slots across all versions, since a publication can also
// change latest flags in sibling manifests. Unrecognised journals fail closed.
fn pending_affects(root: &Path, paths: &[impl AsRef<str>]) -> bool {
    let pending = root.join(".pending.json");
    if paths.is_empty() {
        return pending.try_exists().unwrap_or(true);
    }
    let bytes = match fs::read(pending) {
        Ok(bytes) => bytes,
        Err(e) => return e.kind() != std::io::ErrorKind::NotFound,
    };
    let Ok(value) = serde_json::from_slice::<Value>(&bytes) else {
        return true;
    };
    let plans = value.as_array().map(Vec::as_slice).unwrap_or(std::slice::from_ref(&value));
    // The logical slot of a path (version dropped), folded; with `assets`, its figure folder, whose stem is
    // taken before folding with the writer's case-sensitive rule (`assets_stem`: `x.MD` keeps `x.MD_assets/`).
    let slot_of = |path: &str, assets: bool| {
        let normalized = path.trim_end_matches('/').replace('\\', "/");
        let parts: Vec<_> = normalized.splitn(5, '/').collect();
        (parts.len() == 5).then(|| {
            let name = parts[4].strip_suffix(".zst").unwrap_or(parts[4]);
            let name = if assets { format!("{}_assets/", name.strip_suffix(".md").unwrap_or(name)) } else { name.to_string() };
            unicase::UniCase::new(nfc(&format!("{}/{}/{}/{}", parts[0], parts[1], parts[2], name))).to_folded_case()
        })
    };
    let slot = |path: &str| slot_of(path, false);
    let requested: HashSet<_> = paths.iter().filter_map(|path| slot(path.as_ref())).collect();
    // Loose legacy text files above version depth cannot be publication targets.
    (requested.is_empty() && !paths.iter().all(|path| is_searchable_name(path.as_ref())))
        || plans.is_empty()
        || plans.iter().any(|plan| {
            let Some(md_path) = plan["row"]["md_path"].as_str() else {
                return true;
            };
            let (Some(doc), Some(assets)) = (slot(md_path), slot_of(md_path, true)) else {
                return true;
            };
            requested.contains(&doc) || requested.iter().any(|key| key.starts_with(&assets))
        })
}

/// How long a read waits for a publication to finish, or repeats because one landed while it ran. A publication
/// takes well under a second, so only an interrupted add, or adds without a pause, outlast this.
const UPDATE_WAIT: std::time::Duration = std::time::Duration::from_secs(5);

fn targeted_snapshot<T>(
    root: &Path,
    paths: &[impl AsRef<str>],
    mut read: impl FnMut() -> Result<T, String>,
) -> Result<T, String> {
    let started = std::time::Instant::now();
    loop {
        match snapshot_once(root, paths, &mut read) {
            Err(Moved) if started.elapsed() < UPDATE_WAIT => std::thread::sleep(std::time::Duration::from_millis(20)),
            Err(Moved) => return Err(UPDATING.into()),
            Ok(result) => return result,
        }
    }
}

/// The store changed, or is changing, under a read.
struct Moved;

fn snapshot_once<T>(
    root: &Path,
    paths: &[impl AsRef<str>],
    read: &mut impl FnMut() -> Result<T, String>,
) -> Result<Result<T, String>, Moved> {
    // Check the journal inside the two token reads. A writer publishes its
    // new token before removing the journal, even during crash recovery.
    let pending = || pending_affects(root, paths);
    let token = publication(root).map_err(|_| Moved)?;
    if pending() {
        return Err(Moved);
    }
    let result = read();
    if pending() || publication(root).ok() != Some(token) {
        return Err(Moved);
    }
    Ok(result)
}

#[derive(Default)]
struct Manifests {
    rows: HashMap<String, Arc<Meta>>,
    warnings: Vec<String>,
    damaged: BTreeMap<String, String>,
    uncertain: BTreeMap<String, String>,
}

impl Manifests {
    fn check(&self, rel: &str) -> Result<(), String> {
        if self.damaged.is_empty() {
            return Ok(());
        }
        let folder = rel.split('/').take(4).collect::<Vec<_>>().join("/");
        match self.damaged.get(&folder) {
            Some(error) => Err(error.clone()),
            None => Ok(()),
        }
    }
}

// Check coverage across the entire store, even for a read scoped to one version.
#[derive(Default)]
pub struct ManifestCoverage {
    files: HashSet<String>,
    folders: HashSet<String>,
    known: HashSet<String>,
    latest: HashMap<String, String>,
    uncertain: BTreeMap<String, String>,
}

impl ManifestCoverage {
    pub fn observe(&mut self, root: &Path, entry: &walkdir::DirEntry) {
        if entry.file_type().is_file() && is_searchable_name(&entry.file_name().to_string_lossy()) {
            self.files.insert(rel_of(root, entry.path()).unwrap());
        }
    }

    pub fn folder(&mut self, folder: &str, empty: bool) {
        self.folders.insert(folder.into());
        if empty {
            self.warn(&format!("{folder}/manifest.tsv"), "empty manifest");
        }
    }

    fn warn(&mut self, path: &str, reason: &str) {
        self.uncertain.insert(
            path.into(),
            format!("Incomplete manifest coverage at {path} ({reason}). Restore the manifest from backup and retry."),
        );
    }

    pub fn row(&mut self, m: &Meta) {
        self.files.remove(&m.md_path);
        let key = doc_key(m);
        self.known.insert(key.clone());
        if m.is_latest {
            if let Some(other) = self.latest.insert(key, m.md_path.clone()) {
                self.warn(&other, "conflicting latest versions");
                self.warn(&m.md_path, "conflicting latest versions");
            }
        }
    }

    pub fn finish(mut self, root: &Path) -> BTreeMap<String, String> {
        let managed = root.join(".docrag-owner").exists();
        let mut inferred = HashMap::new();
        for rel in std::mem::take(&mut self.files) {
            let folder = rel.split('/').take(4).collect::<Vec<_>>().join("/");
            let key = doc_key(&inferred_meta(&rel));
            let versioned = rel.split('/').count() >= 5;
            if self.folders.contains(&folder) || self.known.contains(&key) || (managed && versioned) {
                self.warn(&rel, "missing row");
            }
            if let Some(other) = inferred.insert(key, rel.clone()) {
                self.warn(&other, "ambiguous versions");
                self.warn(&rel, "ambiguous versions");
            }
        }
        self.uncertain
    }
}

fn load_all_manifests(md_root: &Path, filters: &Filters) -> Result<Manifests, String> {
    let root = fs::canonicalize(md_root).map_err(|e| format!("Check the store path and retry. {e}"))?;
    let roots = filters.roots(&root)?;
    load_manifests_at(&root, &roots)
}

pub fn history_folders(
    root: &Path,
    roots: &[PathBuf],
    warnings: &mut Vec<String>,
) -> std::collections::BTreeSet<String> {
    let mut folders = std::collections::BTreeSet::new();
    let mut tools = HashSet::new();
    for dir in roots {
        let rel = dir.strip_prefix(root).unwrap();
        if rel.components().count() >= 4 {
            // Inspect sibling version manifests for conflicting latest claims,
            // without walking their document trees.
            let tool = root.join(rel.components().take(3).collect::<PathBuf>());
            if !tools.insert(tool.clone()) {
                continue;
            }
            for entry in WalkDir::new(tool).min_depth(1).max_depth(1) {
                match entry {
                    Ok(e) if e.file_type().is_dir() && !is_hidden(&e.file_name().to_string_lossy()) => {
                        folders.insert(rel_of(root, e.path()).unwrap());
                    }
                    Err(e) => warnings.push(scan_warning(e)),
                    _ => (),
                }
            }
        }
    }
    folders
}

fn load_manifests_at(root: &Path, roots: &[PathBuf]) -> Result<Manifests, String> {
    let mut map = Manifests::default();
    let mut coverage = ManifestCoverage::default();
    let mut folders = history_folders(root, roots, &mut map.warnings);
    for entry in roots.iter().flat_map(|dir| walk(dir)) {
        let e = match entry {
            Ok(e)
                if e.file_name() == "manifest.tsv"
                    && e.path().strip_prefix(root).unwrap().components().count() == 5 =>
            {
                e
            }
            Ok(e) => {
                coverage.observe(root, &e);
                continue;
            }
            Err(e) => {
                map.warnings.push(scan_warning(e));
                continue;
            }
        };
        folders.insert(rel_of(root, e.path().parent().unwrap()).unwrap());
    }
    for folder in folders {
        let parsed = crate::manifest::load(root, &folder).and_then(|file| {
            let Some(file) = file else { return Ok(()) };
            coverage.folder(&folder, file.text.lines().nth(1).is_none());
            let selected;
            let rows = if roots.len() == 1 && roots[0].strip_prefix(root).unwrap().components().count() > 4 {
                let relative = rel_of(root, &roots[0]).unwrap();
                let sub = relative.splitn(5, '/').nth(4).unwrap();
                selected = if roots[0].is_dir() {
                    file.selected(&folder, &format!("{sub}/"), true)?
                } else {
                    file.selected(&folder, sub, false)?
                };
                &selected[..]
            } else {
                file.all(&folder)?
            };
            for m in rows {
                map.rows.insert(m.md_path.clone(), m.clone());
            }
            Ok(())
        });
        if let Err(reason) = parsed {
            let error =
                format!("Cannot read {folder}/manifest.tsv. {reason} Restore the manifest from backup and retry.");
            map.damaged.insert(folder, error);
        }
    }
    for m in map.rows.values() {
        coverage.row(m);
    }
    // A damaged folder already has a more specific error and refuses all reads.
    let mut uncertain = coverage.finish(root);
    uncertain.retain(|path, _| map.check(path).is_ok());
    map.uncertain = uncertain;
    for path in map.uncertain.keys() {
        if let Some(m) = map.rows.get_mut(path) {
            Arc::make_mut(m).is_latest = false;
        }
    }
    map.warnings.extend(map.uncertain.values().cloned());
    Ok(map)
}

/// Category/vendor/tool/version for files that are not in any manifest.
pub fn infer_meta(rel: &str) -> (String, String, String, String) {
    let parts: Vec<&str> = rel.trim_start_matches('/').split('/').collect();
    if parts.len() >= 5 {
        return (parts[0].into(), parts[1].into(), parts[2].into(), parts[3].into());
    }
    if matches!(parts[0], "internal" | "feedback") {
        return (parts[0].into(), "general".into(), "general".into(), "v1.0".into());
    }
    ("docs".into(), "general".into(), "general".into(), "v1.0".into())
}

/// Identity of a document across versions: category, vendor, tool and the path below the version folder.
pub fn doc_key(m: &Meta) -> String {
    let parts: Vec<&str> = m.md_path.split('/').collect();
    let path = parts.get(4..).filter(|p| !p.is_empty()).unwrap_or(&parts).join("/");
    let rest = path.strip_suffix(".zst").unwrap_or(&path);
    format!(
        "{}\t{}\t{}\t{}",
        m.category,
        m.vendor,
        m.tool,
        unicase::UniCase::new(rest).to_folded_case()
    )
}

/// A name in Unicode NFC, the form new documents are stored under (docs/STORE_FORMAT.md).
pub fn nfc(name: &str) -> std::borrow::Cow<'_, str> {
    use unicode_normalization::{is_nfc, UnicodeNormalization};
    if is_nfc(name) { name.into() } else { name.nfc().collect::<String>().into() }
}

/// [`doc_key`] for either form of an accented name: what the writer takes for one document. Reads that decide which
/// version is current keep `doc_key`, since an older store can hold both forms, each marked latest.
pub fn logical_key(m: &Meta) -> String {
    match nfc(&m.md_path) {
        std::borrow::Cow::Borrowed(_) => doc_key(m),
        std::borrow::Cow::Owned(md_path) => doc_key(&Meta { md_path, ..m.clone() }),
    }
}

// ---------- read commands ----------

pub fn local_ls(md_root: &Path, filters: &Filters, versions: &Versions) -> Result<Vec<String>, String> {
    snapshot(md_root, || {
        let root = fs::canonicalize(md_root).map_err(|e| e.to_string())?;
        let roots = filters.roots(&root)?;
        // Compute visibility once even when a wildcard expands to many documents.
        let mut eligible = HashMap::new();
        if !versions.all_versions || !versions.versions.is_empty() {
            let targets: std::collections::BTreeSet<_> = roots
                .iter()
                .filter_map(|p| {
                    let rel = p.strip_prefix(&root).unwrap();
                    if rel.components().count() < 3 {
                        return None;
                    }
                    if rel.iter().any(|s| s.to_string_lossy().ends_with("_assets")) {
                        Some(root.join(rel.components().take(4).collect::<PathBuf>()))
                    } else {
                        Some(p.clone())
                    }
                })
                .collect();
            let manifests = load_manifests_at(&root, &targets.into_iter().collect::<Vec<_>>())?;
            for (folder, error) in manifests.damaged {
                let dir = root.join(folder);
                if roots.iter().any(|p| p.starts_with(&dir) || dir.starts_with(p)) {
                    return Err(error);
                }
            }
            for row in manifests.rows.values() {
                let selected = versions.matches(row);
                let mut mark = |path: &str| {
                    for ancestor in Path::new(path).ancestors() {
                        if ancestor.components().count() < 4 {
                            break;
                        }
                        *eligible.entry(ancestor.to_owned()).or_insert(false) |= selected;
                    }
                };
                mark(&row.md_path);
                // The writer's `assets_stem`: `.md` is stripped case-sensitively, so `x.MD` keeps `x.MD_assets/`.
                let plain = row.md_path.strip_suffix(".zst").unwrap_or(&row.md_path);
                mark(&format!("{}_assets", plain.strip_suffix(".md").unwrap_or(plain)));
            }
        }
        let mut entries = Vec::new();
        for target in &roots {
            let relative = target.strip_prefix(&root).unwrap();
            if eligible.get(relative) == Some(&false) {
                continue;
            }
            if target.is_file() {
                entries.push(rel_of(&root, target).unwrap());
                continue;
            }
            for row in local_ls_inner(target, relative, &eligible)? {
                if roots.len() > 1 {
                    entries.push(format!("{}/{row}", rel_of(&root, target).unwrap()))
                } else {
                    entries.push(row)
                }
            }
        }
        Ok(entries)
    })
}

fn local_ls_inner(target: &Path, relative: &Path, eligible: &HashMap<PathBuf, bool>) -> Result<Vec<String>, String> {
    let mut entries = Vec::new();
    let failure = |e| {
        format!(
            "Cannot list {}. Check the directory and permissions and retry. {e}",
            relative.display()
        )
    };
    for entry in fs::read_dir(target).map_err(failure)? {
        let entry = entry.map_err(failure)?;
        let name = entry.file_name().to_string_lossy().into_owned();
        if is_hidden(&name) || (name == "manifest.tsv" && !entry.path().is_dir()) || entry.path().is_symlink() {
            continue;
        }
        let p = entry.path();
        if eligible.get(&relative.join(entry.file_name())) == Some(&false) {
            continue;
        }
        if p.is_dir() {
            if fs::read_dir(&p).is_err() {
                continue;
            }
            entries.push(format!("{name}/"));
        } else {
            entries.push(name);
        }
    }
    entries.sort();
    Ok(entries)
}

fn meta_for(manifests: &Manifests, rel: &str, content: &str) -> Meta {
    if let Some(m) = manifests.rows.get(rel) {
        return (**m).clone();
    }
    let mut m = inferred_meta(rel);
    m.raw_sha256 = sha256_hex(content.as_bytes());
    m.is_latest = !manifests.uncertain.contains_key(rel);
    m
}

fn inferred_meta(rel: &str) -> Meta {
    let (c, v, t, ver) = infer_meta(rel);
    Meta {
        md_path: rel.to_string(),
        priority: priority_of(&c),
        category: c,
        vendor: v,
        tool: t,
        version: ver,
        is_latest: true,
        ..Default::default()
    }
}

pub fn local_stats(md_root: &Path, originals: &Originals, paths: &[String]) -> Result<Vec<Value>, String> {
    targeted_snapshot(md_root, paths, || {
        Ok(paths.iter().map(|rel| local_stat(md_root, originals, rel)).collect())
    })
}

pub const MISSING_DOCUMENT: &str = "Document not found. Run docrag find to check the stored path.";

fn resolve_document(root: &Path, rel: &str) -> Option<(String, PathBuf)> {
    let name = rel.replace('\\', "/");
    if let Ok(path) = document(root, &name) {
        return Some((name, path));
    }
    let alias = match name.strip_suffix(".zst") {
        Some(plain) => plain.to_owned(),
        None => format!("{name}.zst"),
    };
    document(root, &alias).ok().map(|path| (alias, path))
}

// Only sibling versions can affect a document's latest flag. Probe the two
// storage spellings directly to preserve missing-row warnings on legacy stores.
fn target_manifests(md: &Path, rel: &str) -> Result<Manifests, String> {
    let mut map = Manifests::default();
    let parts: Vec<_> = rel.splitn(5, '/').collect();
    if parts.len() < 5 {
        return Ok(map);
    }
    let root = fs::canonicalize(md).map_err(|e| e.to_string())?;
    let tool = parts[..3].join("/");
    let mut coverage = ManifestCoverage::default();
    let relative = parts[4].strip_suffix(".zst").unwrap_or(parts[4]);
    for entry in fs::read_dir(root.join(&tool)).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let name = entry.file_name();
        let Some(version) = name.to_str() else { continue };
        if is_hidden(version) || !entry.file_type().is_ok_and(|ty| ty.is_dir()) {
            continue;
        }
        let folder = format!("{tool}/{version}");
        let parsed = crate::manifest::load(&root, &folder).and_then(|file| {
            let Some(file) = file else { return Ok(Vec::new()) };
            coverage.folder(&folder, file.text.lines().nth(1).is_none());
            file.selected(&folder, relative, false)
        });
        match parsed {
            Ok(rows) => {
                for row in rows {
                    map.rows.insert(row.md_path.clone(), row);
                }
            }
            Err(reason) => {
                let error =
                    format!("Cannot read {folder}/manifest.tsv. {reason} Restore the manifest from backup and retry.");
                map.damaged.insert(folder.clone(), error);
            }
        }
        for path in [format!("{folder}/{relative}"), format!("{folder}/{relative}.zst")] {
            if root.join(&path).is_file() {
                coverage.files.insert(path);
            }
        }
    }
    for row in map.rows.values() {
        coverage.row(row);
    }
    map.uncertain = coverage.finish(&root);
    for path in map.uncertain.keys() {
        if let Some(row) = map.rows.get_mut(path) {
            Arc::make_mut(row).is_latest = false;
        }
    }
    Ok(map)
}

// A missing file cannot be canonicalized. Check its version directory before
// consulting the manifest, and only offer a repair for the exact document.
fn missing_repair(md: &Path, originals: &Originals, rel: &str) -> Option<String> {
    let name = validate_name(rel, true).ok()?;
    let relative = name.splitn(5, '/').nth(4)?;
    let folder = name.strip_suffix(relative)?.strip_suffix('/')?;
    let root = fs::canonicalize(md).ok()?;
    safe_join(&root, folder).ok()?;
    let manifest = crate::manifest::load(&root, folder).ok()??;
    let rows = manifest.selected(folder, relative, false).ok()?;
    let plain = name.strip_suffix(".zst").unwrap_or(&name);
    let row = rows.iter().find(|m| {
        m.md_path.strip_suffix(".zst").unwrap_or(&m.md_path) == plain
    })?;
    Some(missing_markdown(md, originals, row))
}

fn local_stat(md_root: &Path, originals: &Originals, rel: &str) -> Value {
    let Some((normalized, path)) = resolve_document(md_root, rel) else {
        let error = missing_repair(md_root, originals, rel).unwrap_or_else(|| MISSING_DOCUMENT.into());
        return json!({"path": rel, "error": error});
    };
    let norm = normalized.as_str();
    let manifests = match target_manifests(md_root, norm) {
        Ok(m) => m,
        Err(e) => return json!({"path": norm, "error":e}),
    };
    let manifests = &manifests;
    let content = match manifests
        .check(norm)
        .and_then(|_| read_markdown(originals, &path, norm, manifests))
    {
        Ok(text) => text,
        Err(e) => return json!({"path": norm, "error":e}),
    };
    let m = meta_for(manifests, norm, &content);
    let key = logical_key(&m);
    let mut versions: Vec<(String, Value)> = manifests
        .rows
        .values()
        .filter(|o| logical_key(o) == key)
        .map(|o| {
            (
                o.md_path.clone(),
                json!({"version": o.version, "is_latest": o.is_latest, "path": o.md_path}),
            )
        })
        .collect();
    if !manifests.rows.contains_key(norm) {
        versions.push((
            m.md_path.clone(),
            json!({"version": m.version, "is_latest": m.is_latest, "path": m.md_path}),
        ));
    }
    versions.sort_by(|a, b| a.0.cmp(&b.0));
    let mut item = json!({
        "md_sha256": sha256_hex(content.as_bytes()),
        "path": norm, "raw_sha256": m.raw_sha256,
        "category": m.category, "vendor": m.vendor, "tool": m.tool, "version": m.version,
        "is_latest": m.is_latest, "versions": versions.into_iter().map(|v| v.1).collect::<Vec<_>>(),
        "docling_version": m.docling_version, "source_url": m.source_url, "source_version": m.source_version,
        "title": m.title, "lines": split_lines(&content).len(), "bytes": content.len(),
    });
    if originals.permits(&m) {
        item["raw_path"] = json!(m.raw_path);
    }
    if let Some(warning) = manifests.uncertain.get(norm) {
        item["warning"] = json!(warning);
    }
    item
}

/// An image link whose destination continues on the next line: `![alt](start-of-path` at the end of a line.
/// Where an image construct stands at the end of a line: in its alt text (bracket depth), its destination
/// (parenthesis depth, and whether it has started), an `<…>` destination, or a title (its closing quote).
#[derive(Clone, Copy)]
enum Construct {
    Alt(u32),
    /// The destination of a link nested in alt text at this depth, with its parenthesis depth.
    Inner { alt: u32, parens: u32 },
    Destination { depth: u32, started: bool },
    Angle,
    Title(u8),
}

/// Follow an image construct from `pos` as CommonMark pairs it: brackets in the alt text, then, if `(` follows at
/// once, the destination: an `<…>` form or parentheses by depth, then an optional title in quotes, whose
/// parentheses don't count. Ok(end) is where the construct ends on this line (an alt text not followed by `(` is no
/// inline image and ends there); Err(state) means it runs on to the next line. Bytes in inline code (`code`) are
/// text: a bracket or quote there delimits nothing. So is a `]` in a nested link's destination or in an autolink.
/// Where the syntax is unclear the construct is kept open: that can only withhold a citation, never lend one.
fn follow_construct(line: &str, mut pos: usize, mut state: Construct, code: &[bool]) -> Result<usize, Construct> {
    let b = line.as_bytes();
    while pos < b.len() {
        let c = b[pos];
        if code.get(pos).copied().unwrap_or(false) {
            pos += 1;
            continue;
        }
        // a line break before this line counts as the whitespace a title needs
        let after_space = pos == 0 || b[pos - 1].is_ascii_whitespace();
        match &mut state {
            _ if c == b'\\' => pos += 1,
            Construct::Alt(depth) => match c {
                b'[' => *depth += 1,
                b']' => {
                    *depth -= 1;
                    let opens = b.get(pos + 1) == Some(&b'(');
                    if *depth == 0 {
                        if !opens {
                            return Ok(pos + 1);
                        }
                        pos += 1;
                        state = Construct::Destination { depth: 1, started: false };
                    } else if opens {
                        pos += 1;
                        state = Construct::Inner { alt: *depth, parens: 1 };
                    }
                }
                b'<' => pos = autolink_end(b, pos).unwrap_or(pos),
                _ => {}
            },
            Construct::Inner { alt, parens } => match c {
                b'(' => *parens += 1,
                b')' => {
                    *parens -= 1;
                    if *parens == 0 {
                        state = Construct::Alt(*alt);
                    }
                }
                _ => {}
            },
            Construct::Destination { started: false, .. } if c.is_ascii_whitespace() => {}
            Construct::Destination { started: false, .. } if c == b'<' => state = Construct::Angle,
            Construct::Destination { depth, started } => {
                *started = true;
                match c {
                    b'(' => *depth += 1,
                    b')' => {
                        *depth -= 1;
                        if *depth == 0 {
                            return Ok(pos + 1);
                        }
                    }
                    b'"' | b'\'' if *depth == 1 && after_space => state = Construct::Title(c),
                    _ => {}
                }
            }
            // `<` can't occur inside an `<…>` destination: the destination is then plain text
            Construct::Angle if c == b'>' || c == b'<' => state = Construct::Destination { depth: 1, started: true },
            Construct::Angle => {}
            Construct::Title(quote) => {
                if c == *quote {
                    state = Construct::Destination { depth: 1, started: true };
                }
            }
        }
        pos += 1;
    }
    Err(state)
}

/// Text where `![` starts no image, within one line: an HTML comment (to its end or the line's) or an autolink.
/// Same pattern as `_LITERAL_SPANS` in 0.4's ingest.py.
/// Where a literal span can start, and the span itself anchored at that start (the writer's `_LITERAL_START` and
/// `_LITERAL_SPANS`).
fn literal_rx() -> &'static [Regex; 2] {
    static RX: std::sync::OnceLock<[Regex; 2]> = std::sync::OnceLock::new();
    RX.get_or_init(|| {
        [
            Regex::new(r"<!--|<[A-Za-z][A-Za-z0-9+.\-]{1,31}:").unwrap(),
            Regex::new(r"^(?:<!--.*?(?:-->|$)|<[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*>)").unwrap(),
        ]
    })
}

/// Whether the `![` at `at` is text, as the writer reads it (`_image_links`): escaped by an odd run of
/// backslashes, or inside one of the line's literal `spans`.
fn literal_at(line: &str, at: usize, spans: &[(usize, usize)]) -> bool {
    let escapes = line.as_bytes()[..at].iter().rev().take_while(|&&c| c == b'\\').count();
    let k = spans.partition_point(|s| s.1 <= at);
    escapes % 2 == 1 || spans.get(k).is_some_and(|s| s.0 < at)
}

/// The index of the `>` closing an autolink (`<scheme:…>`, no spaces) that opens at `at`.
fn autolink_end(b: &[u8], at: usize) -> Option<usize> {
    let rest = b.get(at + 1..)?;
    let scheme = rest.iter().take_while(|c| c.is_ascii_alphanumeric() || b"+.-".contains(c)).count();
    if !(2..=32).contains(&scheme) || !rest[0].is_ascii_alphabetic() || rest.get(scheme) != Some(&b':') {
        return None;
    }
    let len = rest[scheme..].iter().position(|&c| c == b'>' || c == b'<' || c <= b' ')?;
    (rest[scheme + len] == b'>').then_some(at + 1 + scheme + len)
}

/// Whether `line` starts a block that interrupts a paragraph, so no inline construct runs into it: an ATX heading, a
/// thematic break or setext underline, a list item, or the first line of a blockquote (`quoted` says the line above
/// was one). A line that may be a lazy continuation is not counted: missing a citation is safe, borrowing one is not.
fn starts_block(line: &str, quoted: bool) -> bool {
    let text = line.trim_start_matches(' ');
    if line.len() - text.len() > 3 {
        return false;
    }
    let rule = text.trim_end();
    let first = rule.chars().next().unwrap_or(' ');
    let breaks = "-*_=".contains(first)
        && rule.chars().all(|c| c == first || (first != '=' && (c == ' ' || c == '\t')))
        && (first == '=' || first == '-' || rule.chars().filter(|&c| c == first).count() >= 3);
    let item = |rest: &str| rest.starts_with([' ', '\t']) && !rest.trim().is_empty();
    let bullet = text.strip_prefix(['-', '*', '+']).is_some_and(item);
    let ordered = text.strip_prefix("1.").or_else(|| text.strip_prefix("1)")).is_some_and(item);
    is_heading(line) || breaks || bullet || ordered || (text.starts_with('>') && !quoted)
}

/// An ATX heading (`# …`): a block of its own, so no image construct runs into or out of it.
fn is_heading(line: &str) -> bool {
    let text = line.trim_start_matches(' ');
    let rest = text.trim_start_matches('#');
    line.len() - text.len() <= 3
        && (1..=6).contains(&(text.len() - rest.len()))
        && (rest.is_empty() || rest.starts_with([' ', '\t']))
}

fn image_rx() -> &'static Regex {
    static RX: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    RX.get_or_init(|| {
        Regex::new(r"!\[((?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])*)\]\((<[^<>]*>|[^)]*)\)").unwrap()
    })
}

/// `sub/x.md.zst` -> `sub/x_assets/`: the folder holding a document's own generated figures (0.4's `assets_stem`).
fn own_assets(doc_path: &str) -> String {
    let plain = doc_path.strip_suffix(".zst").unwrap_or(doc_path);
    format!("{}_assets/", plain.strip_suffix(".md").unwrap_or(plain))
}

/// Which bytes of a Markdown document are code, by the writer's rules in 0.4's ingest.py `_image_links`: fenced and
/// indented code blocks, and inline code spans (which may run across lines). Links whose `!` is code are text.
/// Leading columns, a tab counting to the next multiple of 4.
fn indent(line: &str) -> usize {
    let mut col = 0;
    for ch in line.chars() {
        match ch {
            ' ' => col += 1,
            '\t' => col += 4 - col % 4,
            _ => break,
        }
    }
    col
}

/// Where a list item's content starts, as (column, byte offset): `- x` 2, `1. x` 3, `-   x` 4, `-\tx` 4 (more
/// than 4 columns of gap, or none, count as 1). A tab widens the column but is one byte.
fn content_start(item: &str) -> (usize, usize) {
    let lead = item.len() - item.trim_start_matches(' ').len();
    let after = &item[lead..];
    let marker = if after.starts_with(['-', '+', '*']) {
        1
    } else {
        let digits = after.bytes().take_while(u8::is_ascii_digit).count();
        digits + 1
    };
    let start = lead + marker;
    let mut col = start;
    let mut gap = 0;
    for ch in item[start..].chars() {
        match ch {
            ' ' => col += 1,
            '\t' => col += 4 - col % 4,
            _ => break,
        }
        gap += 1;
    }
    if !item[start + gap..].is_empty() && (1..=4).contains(&(col - start)) {
        (col, start + gap)
    } else {
        (start + 1, start + gap.min(1))
    }
}

pub fn code_mask(text: &str) -> Vec<bool> {
    static RX: std::sync::OnceLock<[Regex; 7]> = std::sync::OnceLock::new();
    let [quote, fence, list, heading, ticks, rule_rx, setext] = RX.get_or_init(|| {
        [
            Regex::new(r"^(?: {0,3}>[ \t]?)*").unwrap(),
            Regex::new(r"^ {0,3}(`{3,}|~{3,})").unwrap(),
            Regex::new(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$)").unwrap(), // ASCII digits, as in CommonMark
            Regex::new(r"^ {0,3}#{1,6}(?:[ \t]|$)").unwrap(),
            Regex::new(r"`+").unwrap(),
            // a thematic break, or a setext underline under a paragraph line: either ends the block
            Regex::new(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$").unwrap(),
            Regex::new(r"^ {0,3}(?:=+|-+)[ \t]*$").unwrap(),
        ]
    });
    let mut mask = vec![false; text.len()];
    // Left to right, as CommonMark: an opening run honours a backslash escape (an odd run of backslashes takes its
    // first backtick); the span closes at the next run of the same length, where escapes do not apply. Unmatched
    // runs are literal text. Same rules as 0.4's ingest.py `_image_links`.
    let prose = |mask: &mut Vec<bool>, start: usize, end: usize| {
        let bytes = text.as_bytes();
        let raw: Vec<(usize, usize)> =
            ticks.find_iter(&text[start..end]).map(|m| (start + m.start(), start + m.end())).collect();
        let mut by_width: HashMap<usize, Vec<usize>> = HashMap::new();
        for (i, &(s, e)) in raw.iter().enumerate() {
            by_width.entry(e - s).or_default().push(i);
        }
        let (mut pos, mut i) = (start, 0);
        let mut scanned = start; // no literal span starts in [pos, scanned)
        let mut line_end: Option<usize> = None; // the end of the current line; positions only move forward
        let [start_rx, span_rx] = literal_rx();
        while i < raw.len() {
            let (at, run_end) = raw[i];
            if at < pos {
                i += 1;
                continue;
            }
            // A comment or autolink that starts first wins (CommonMark): backticks inside it open no code span.
            // Neither start token contains a backtick, so none straddles `at`.
            if let Some(lit) = start_rx.find_at(&text[..at], pos.max(scanned)) {
                let from = lit.start();
                let stop = match line_end {
                    Some(e) if e >= from => e,
                    _ => *line_end.insert(text[from..end].find('\n').map_or(end, |n| from + n)),
                };
                pos = span_rx.find(&text[from..stop]).map_or(from + 1, |m| (from + m.end()).max(from + 1));
                continue;
            }
            scanned = at;
            let slashes = bytes[pos..at].iter().rev().take_while(|&&b| b == b'\\').count();
            let s = at + slashes % 2;
            let later = by_width.get(&(run_end - s)).map_or(&[][..], |v| &v[..]);
            let k = later.partition_point(|&x| x <= i);
            if s == run_end || k == later.len() {
                i += 1;
                continue;
            }
            let j = later[k];
            mask[s..raw[j].1].fill(true);
            pos = raw[j].1;
            i = j + 1;
        }
    };
    let (mut start, mut offset) = (0, 0);
    // fence character, minimum length, quote depth, and the list content column it is read from
    let mut closing: Option<(char, usize, usize, usize)> = None;
    // list_col: the open list item's content column, or 0
    let (mut blank_before, mut list_col, mut in_code) = (true, 0usize, false);
    let mut depth_before = 0;
    for piece in text.split_inclusive('\n') {
        let end = offset + piece.len();
        let line = piece.trim_end_matches(['\n', '\r']);
        let prefix = quote.find(line).map_or(0, |m| m.end());
        let depth = line[..prefix].matches('>').count();
        let body = &line[prefix..];
        let mut blank = body.trim().is_empty();
        let mut fence_end = false;
        if closing.is_some_and(|(_, _, d, _)| depth < d) {
            closing = None; // leaving a quote also ends its unclosed fence
        }
        // a thematic break is never a list item; a setext underline is any `-` or `=` run under a paragraph line
        let thematic = closing.is_none() && rule_rx.is_match(body);
        let rule = thematic || (closing.is_none() && !blank_before && setext.is_match(body));
        let item = !rule && list.is_match(body);
        // inside a list item, fences are read from its content column
        let from = |col: usize| {
            if col > 0 && body.len() >= col && body.as_bytes()[..col].iter().all(|&b| b == b' ') { &body[col..] } else { body }
        };
        let inner = from(list_col);
        let fence_at = |text: &str| {
            fence
                .captures(text)
                .map(|c| c.get(1).unwrap())
                .filter(|m| !m.as_str().starts_with('`') || !text[m.end()..].contains('`'))
                .map(|m| (m.as_str().chars().next().unwrap(), m.as_str().len()))
        };
        // a fence opens here, read from the open item's column, or on the item's own line (`10. ~~~`) from its column
        let opened = fence_at(inner).map(|f| (f, body.len() - inner.len(), false)).or_else(|| {
            let (col, at) = if item { content_start(body) } else { (0, 0) };
            item.then(|| fence_at(&body[at..]).map(|f| (f, col, true))).flatten()
        });
        if let Some((ch, n, d, col)) = closing {
            let fenced = from(col);
            let rest = fenced.trim_start_matches(' ');
            let run = rest.chars().take_while(|&c| c == ch).count();
            if depth == d && fenced.len() - rest.len() <= 3 && run >= n && rest[run..].trim().is_empty() {
                closing = None;
                fence_end = true;
            }
            mask[offset..end].fill(true);
            start = end;
            blank = false;
        } else if !blank && (body.starts_with("    ") || body.starts_with('\t')) && (in_code || (blank_before && list_col == 0)) {
            prose(&mut mask, start, offset);
            mask[offset..end].fill(true);
            start = end;
            in_code = true;
        } else if let Some(((ch, n), col, on_marker)) = opened {
            if on_marker {
                list_col = col;
            }
            prose(&mut mask, start, offset);
            mask[offset..end].fill(true);
            closing = Some((ch, n, depth, col));
            if !on_marker && indent(body) < list_col {
                list_col = 0; // a fence left of the list item's content ends the list
            }
            start = end;
            in_code = false;
        } else if !blank {
            in_code = false;
            if item {
                list_col = content_start(body).0;
            } else if thematic && indent(body) < list_col {
                list_col = 0; // a thematic break left of the list item's content ends the list
            } else if blank_before && !body.starts_with([' ', '\t']) {
                list_col = 0; // an unindented paragraph after a blank line ends the list
            }
        }
        let html = body.trim_start_matches(' ');
        let heading_or_html = heading.is_match(body) || (body.len() - html.len() <= 3 && html.starts_with("<!--"));
        if start <= offset && (blank || heading_or_html || item || rule || depth != depth_before) {
            // Code spans never cross a paragraph: pair backticks within each block (a heading, an HTML line such
            // as a page marker, a list item, or entering or leaving a quote starts a new one; a heading or HTML
            // line also ends it, as does a thematic break or setext underline).
            prose(&mut mask, start, offset);
            start = offset;
            if blank || rule || (heading_or_html && !item) {
                prose(&mut mask, offset, end);
                start = end;
            }
        }
        depth_before = depth;
        // a heading is a whole block, so an indented line right after it starts code
        blank_before = blank || rule || fence_end || (closing.is_none() && heading.is_match(body));
        offset = end;
    }
    prose(&mut mask, start, text.len());
    mask
}

/// What grep needs to cite figures in one document, computed once per document.
pub struct FigureIndex<'a> {
    doc_path: &'a str,
    lines: &'a [&'a str],
    starts: Vec<usize>,
    code: Vec<bool>,
    owner: Vec<usize>,
    /// The nearest page marker at or above each line, so boundary checks stay linear.
    last_marker: Vec<Option<usize>>,
    /// Per line: the end of an image construct opened on an earlier line (0 when none), and where an image
    /// construct opens that runs on past the line. Text inside a construct that spans lines is never a figure.
    held: Vec<usize>,
    open_from: Vec<Option<usize>>,
    /// Per line: whether it shows any image outside code, and its figure if it shows exactly one of its own.
    shows: Vec<bool>,
    lone: Vec<Option<String>>,
    /// The nearest line at or above each line that shows an image, so lookups stay linear.
    last_image: Vec<Option<usize>>,
    /// The nearest code line at or above each line: a figure is never looked up across code.
    last_code: Vec<Option<usize>>,
    /// Per line: whether its paragraph holds image syntax this index doesn't fully parse on one line. Such a
    /// paragraph neither lends nor borrows a figure by proximity, so a misreading can only withhold a citation.
    tainted: Vec<bool>,
    /// Per line: whether a later line of its paragraph holds a character that could close an inline construct.
    closer_below: Vec<bool>,
}

/// Characters that end an inline construct a figure link could sit inside as text.
const CLOSERS: [char; 6] = [']', ')', '"', '\'', '>', '`'];

impl<'a> FigureIndex<'a> {
    pub fn new(doc_path: &'a str, text: &str, lines: &'a [&'a str]) -> Self {
        let starts = text.split_inclusive('\n').scan(0, |at, piece| {
            let start = *at;
            *at += piece.len();
            Some(start)
        });
        // a blockquote line belongs to the nearest line above that is not a quote (a figure's caption block)
        let mut owner = Vec::with_capacity(lines.len());
        for (i, line) in lines.iter().enumerate() {
            let quoted = line.trim_start().starts_with('>');
            owner.push(if quoted && i > 0 { owner[i - 1] } else { i });
        }
        let n = lines.len();
        let mut index = FigureIndex {
            doc_path,
            lines,
            starts: starts.collect(),
            code: code_mask(text),
            owner,
            last_marker: Vec::with_capacity(n),
            held: vec![0; n],
            open_from: vec![None; n],
            shows: vec![false; n],
            lone: vec![None; n],
            last_image: Vec::with_capacity(n),
            last_code: Vec::with_capacity(n),
            tainted: vec![false; n],
            closer_below: vec![false; n],
        };
        let mut code = None;
        for i in 0..n {
            if index.line_is_code(i) {
                code = Some(i);
            }
            index.last_code.push(code);
        }
        // Image constructs that run across lines, in one pass. A blank line or code ends the paragraph, and with
        // it any construct left open (the writer pairs links per block).
        let mut running: Option<Construct> = None;
        let (mut held, mut open_from) = (vec![0; n], vec![None; n]);
        let (mut quoted, mut block_code) = (false, false);
        for (i, line) in lines.iter().enumerate() {
            let code = index.code.get(index.starts[i]..).unwrap_or_default();
            // A code block (from its fence or indented start, on while the code runs across line breaks) ends the
            // paragraph. A line inside an inline code span, even one that wraps from the line above, does not.
            let wrapped = index.starts[i].checked_sub(1).is_some_and(|nl| index.code[nl]);
            let text = line.trim_start_matches(' ');
            block_code = index.line_is_code(i)
                && ((block_code && wrapped)
                    || text.starts_with("~~~")
                    || (text.starts_with("```") && !text.trim_start_matches('`').contains('`'))
                    || (line.len() - text.len() >= 4 && !wrapped));
            if line.trim().is_empty() || block_code {
                running = None;
                quoted = false;
                continue;
            }
            if starts_block(line, quoted) {
                running = None;
            }
            quoted = line.trim_start_matches(' ').starts_with('>');
            let heading = is_heading(line);
            let mut pos = 0;
            if let Some(state) = running.take() {
                match follow_construct(line, 0, state, code) {
                    Ok(end) => pos = end,
                    Err(state) => {
                        held[i] = line.len();
                        running = Some(state);
                        continue;
                    }
                }
                held[i] = pos;
            }
            while let Some(found) = line[pos..].find("![") {
                let at = pos + found;
                if code.get(at).copied().unwrap_or(true) {
                    pos = at + 2;
                    continue;
                }
                match follow_construct(line, at + 2, Construct::Alt(1), code) {
                    Ok(end) => pos = end,
                    Err(state) => {
                        open_from[i] = Some(at);
                        running = (!heading).then_some(state);
                        break;
                    }
                }
            }
        }
        index.held = held;
        index.open_from = open_from;
        let mut paragraph = 0;
        let mut unparsed = false;
        for (i, line) in lines.iter().enumerate() {
            if line.trim().is_empty() {
                index.tainted[paragraph..i].fill(unparsed);
                (paragraph, unparsed) = (i + 1, false);
            } else if !unparsed {
                unparsed = index.unparsed(i);
            }
        }
        index.tainted[paragraph.min(n)..].fill(unparsed);
        let mut below = false;
        for (i, line) in lines.iter().enumerate().rev() {
            if line.trim().is_empty() {
                below = false;
            } else {
                index.closer_below[i] = below;
                below |= line.contains(CLOSERS);
            }
        }
        let (mut marker, mut image) = (None, None);
        for (i, line) in lines.iter().enumerate() {
            if index.page(i).is_some() {
                marker = Some(i);
            }
            index.last_marker.push(marker);
            let mut found = if line.contains("![") || index.held[i] > 0 { index.images(i) } else { Vec::new() };
            index.shows[i] = !found.is_empty();
            if found.len() == 1 {
                index.lone[i] = found.remove(0).2;
            }
            if index.shows[i] {
                image = Some(i);
            }
            index.last_image.push(image);
        }
        index
    }

    /// Whether a page marker lies after line `from` and at or before line `to`.
    fn crosses_page(&self, from: usize, to: usize) -> bool {
        let (a, b) = (from.min(to), from.max(to));
        self.last_marker[b].is_some_and(|m| m > a)
    }

    /// Whether line `i` is part of an image construct that spans lines, or has an `![` outside code that no
    /// complete one-line image accounts for (a reference, an unfinished or an unusual link).
    fn unparsed(&self, i: usize) -> bool {
        let line = self.lines[i];
        if self.held[i] > 0 || self.open_from[i].is_some() {
            return true;
        }
        if !line.contains("![") {
            return false;
        }
        let code = self.code.get(self.starts[i]..).unwrap_or_default();
        let outside = |at: usize| !code.get(at).copied().unwrap_or(true);
        let opens = line.match_indices("![").filter(|&(at, _)| outside(at)).count();
        opens > image_rx().find_iter(line).filter(|m| outside(m.start())).count()
    }

    fn line_is_code(&self, i: usize) -> bool {
        let line = self.lines[i];
        !line.trim().is_empty() && self.code.get(self.starts[i]).copied().unwrap_or(false)
    }

    /// A `<!-- page: N -->` marker on line `i`, unless it is code.
    pub fn page(&self, i: usize) -> Option<u32> {
        page_marker(self.lines[i]).filter(|_| !self.line_is_code(i))
    }

    /// Every image link on line `i` outside code, as (start, end, citation note). The note is present only for
    /// the document's own figures: a link elsewhere (or a missing image) must never borrow a figure.
    fn images(&self, i: usize) -> Vec<(usize, usize, Option<String>)> {
        let line = self.lines[i];
        let own = own_assets(self.doc_path);
        let parent = Path::new(self.doc_path)
            .parent()
            .map(|p| p.to_string_lossy().replace('\\', "/"))
            .unwrap_or_default();
        // Only Markdown (converted or imported) has generated figures; a text file's link to one is just text.
        let lower = self.doc_path.to_ascii_lowercase();
        let markdown = lower.ends_with(".md") || lower.ends_with(".md.zst");
        let note = |cap: &str, img: &str| -> Option<String> {
            if !markdown {
                return None;
            }
            let decoded;
            let img = if let Some(encoded) = img.strip_prefix('<').and_then(|s| s.strip_suffix('>')) {
                decoded = crate::engine::pct_decode(encoded);
                decoded.as_str()
            } else {
                img
            };
            // Only a link relative to the document into its own figure folder, as the writer and the
            // converter produce them: any other image would cite something unrelated.
            if img.contains("://") || img.starts_with('/') || img.split('/').any(|s| s == "." || s == "..") {
                return None;
            }
            let full = if parent.is_empty() { img.to_string() } else { format!("{parent}/{img}") };
            let name = full.strip_prefix(&own)?;
            let digits = name.strip_prefix("fig_")?.strip_suffix(".png")?;
            if digits.len() < 3 || !digits.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            let cap = cap.replace(r"\]", "]").replace(r"\[", "[").replace(r"\\", "\\");
            Some(format!("[figure: {full} | {cap}]"))
        };
        let outside = |at: usize| !self.code.get(self.starts[i] + at).copied().unwrap_or(true);
        let mut found = Vec::new();
        let mut from = 0;
        if self.held[i] > 0 {
            // the rest of an image construct opened above; links after it still count
            from = self.held[i];
            found.push((0, from, None));
        }
        // A comment or autolink that starts inside inline code is code: skip it and resume one byte on (`<` is
        // ASCII), as the writer's `_image_links` does.
        let mut spans: Vec<(usize, usize)> = Vec::new();
        if line.contains('<') {
            let [start_rx, span_rx] = literal_rx();
            let mut pos = 0;
            while let Some(start) = start_rx.find_at(line, pos) {
                let at = start.start();
                pos = at + 1;
                if !outside(at) {
                    continue;
                }
                if let Some(m) = span_rx.find(&line[at..]) {
                    spans.push((at, at + m.end()));
                    pos = (at + m.end()).max(at + 1);
                }
            }
        }
        found.extend(image_rx().captures_iter(&line[from..]).filter_map(|c| {
            let whole = c.get(0)?;
            let at = from + whole.start();
            if !outside(at) {
                return None;
            }
            // Escaped, or inside an autolink or an HTML comment: text, as the writer reads it. It still keeps
            // its neighbours from lending a figure.
            let figure = if literal_at(line, at, &spans) { None } else { note(c.get(1)?.as_str(), c.get(2)?.as_str()) };
            Some((at, from + whole.end(), figure))
        }));
        // A reference-style image (`![alt][label]`) is an image docrag doesn't import: never a figure, but it
        // keeps its neighbours from lending theirs.
        static REFERENCE: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
        let reference = REFERENCE.get_or_init(|| {
            Regex::new(r"!\[(?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])*\]\[[^\]]*\]").unwrap()
        });
        // `found` is sorted with disjoint spans, and references come in order: one pass, as for openers below.
        let (mut references, mut k) = (Vec::new(), 0);
        for m in reference.find_iter(&line[from..]) {
            let (a, b) = (from + m.start(), from + m.end());
            while found.get(k).is_some_and(|f| f.1 <= a) {
                k += 1;
            }
            if outside(a) && found.get(k).is_none_or(|f| f.0 > a) {
                references.push((a, b, None));
            }
        }
        found.extend(references);
        found.sort_by_key(|f| f.0);
        // An image construct that runs on past this line can't be resolved here, so it is never a figure, but it
        // still keeps its neighbours from lending theirs (and a link that seemed complete inside it is not one).
        if let Some(at) = self.open_from[i] {
            found.retain(|f| f.1 <= at);
            found.push((at, line.len(), None));
        }
        // Any other `![` outside code is image syntax docrag doesn't parse (deeper nesting, a shortcut reference,
        // alt text running onto the next line): never a figure, and it must not borrow a neighbour's citation.
        // `found` is sorted and its spans are disjoint, so one pass finds the span each opener may fall in.
        let (mut blockers, mut k) = (Vec::new(), 0);
        for (a, _) in line.match_indices("![") {
            while found.get(k).is_some_and(|f| f.1 <= a) {
                k += 1;
            }
            if outside(a) && found.get(k).is_none_or(|f| f.0 > a) {
                blockers.push((a, a + 2, None));
            }
        }
        found.extend(blockers);
        found.sort_by_key(|f| f.0);
        found
    }

    /// The figure a line shows when it has exactly one image link and that link is one of the document's figures.
    fn single(&self, i: usize) -> Option<String> {
        self.lone[i].clone()
    }

    /// Where the first match outside code starts on line `idx`. grep also matches `\_` as `_`, so a match in the
    /// unescaped line is mapped back to its byte in the original line.
    fn match_at(&self, idx: usize, re: &Regex) -> Option<usize> {
        let line = self.lines[idx];
        let outside = |s: usize| !self.code.get(self.starts[idx] + s).copied().unwrap_or(false);
        if let Some(s) = re.find_iter(line).map(|m| m.start()).find(|&s| outside(s)) {
            return Some(s);
        }
        let mut unescaped = String::with_capacity(line.len());
        let mut origin = Vec::with_capacity(line.len() + 1);
        let mut rest = line.char_indices().peekable();
        while let Some((i, c)) = rest.next() {
            if c == '\\' && rest.peek().is_some_and(|&(_, n)| n == '_') {
                continue; // the backslash vanishes; the `_` keeps its own offset
            }
            for _ in 0..c.len_utf8() {
                origin.push(i);
            }
            unescaped.push(c);
        }
        origin.push(line.len());
        re.find_iter(&unescaped).map(|m| origin[m.start()]).find(|&s| outside(s))
    }

    /// The figure a match on line `idx` belongs to: the image link containing the match, the line's only image
    /// link, the image owning its caption block, or the only image link within three lines, without crossing code
    /// or a page marker. A match inside code, or inside an image link that isn't one of the document's figures,
    /// has no figure.
    pub fn near(&self, idx: usize, re: &Regex) -> Option<String> {
        if self.page(idx).is_some() {
            return None; // a page marker belongs to no figure
        }
        let at = self.match_at(idx, re)?;
        let mut images = self.images(idx);
        if let Some(i) = images.iter().position(|(s, e, _)| (*s..*e).contains(&at)) {
            return images.swap_remove(i).2;
        }
        if self.tainted[idx] {
            // In a paragraph with syntax this index may misread, a figure link may itself be text inside another
            // construct (alt or link text, a title, a destination, a code span, HTML). It cannot be when it starts
            // its line and nothing after it in the paragraph could close one: only then does it cite text after it.
            let line = self.lines[idx];
            let leads = |s: usize| {
                line[..s].trim_start_matches(|c: char| c.is_whitespace() || "->*+.)".contains(c) || c.is_ascii_digit())
                    .is_empty()
            };
            return match images.as_slice() {
                [(s, e, note)] if at >= *e && leads(*s) && !self.closer_below[idx] && !line[*e..].contains(CLOSERS) => {
                    note.clone()
                }
                _ => None,
            };
        }
        if !images.is_empty() {
            return if images.len() == 1 { images.remove(0).2 } else { None };
        }
        // The nearest image link decides, without crossing code or a page marker: a line showing a missing image
        // or several images ends the search with no figure rather than lending a farther one.
        // decide(k): None = keep looking past line k; Some(found) = stop here with `found`.
        let decide = |k: usize| -> Option<Option<String>> {
            if self.line_is_code(k) || self.crosses_page(k, idx) || self.tainted[k] {
                return Some(None);
            }
            if self.shows[k] { Some(self.single(k)) } else { None }
        };
        // A caption block (blockquote lines under a line) takes the nearest image above it within the block,
        // which may itself be a quoted image.
        let owner = self.owner[idx];
        if owner < idx {
            let barrier = self.last_code[idx - 1];
            if let Some(k) = self.last_image[idx - 1].filter(|&k| k >= owner && barrier.is_none_or(|c| c < k)) {
                if let Some(found) = decide(k) {
                    return found;
                }
            }
        }
        // Equally near figures above and below name none.
        let (mut up, mut down) = (true, true);
        for distance in 1..=3 {
            let mut near = Vec::new();
            for (open, line) in [(&mut up, idx.checked_sub(distance)), (&mut down, Some(idx + distance))] {
                if !*open {
                    continue;
                }
                match line.filter(|&k| k < self.lines.len()) {
                    None => *open = false,
                    Some(k) => {
                        if let Some(found) = decide(k) {
                            *open = false;
                            near.extend(found);
                        }
                    }
                }
            }
            if !near.is_empty() {
                near.dedup();
                return if near.len() == 1 { near.pop() } else { None };
            }
        }
        None
    }
}

pub struct GrepOpts<'a> {
    pub filters: &'a Filters,
    pub versions: &'a [String],
    pub all_versions: bool,
    pub ignore_case: bool,
    pub files_only: bool,
    pub count_only: bool,
    pub context: usize,
}

pub fn build_regex(pattern: &str, ignore_case: bool) -> Result<Regex, String> {
    RegexBuilder::new(pattern)
        .case_insensitive(ignore_case)
        .build()
        .map_err(|e| format!("invalid regex: {e}"))
}

pub fn passes_filters(m: &Meta, o: &GrepOpts) -> bool {
    o.filters.includes(&m.md_path) && version_selected(m, o.versions, o.all_versions)
}

pub fn version_selected(m: &Meta, versions: &[String], all: bool) -> bool {
    if versions.is_empty() {
        all || m.is_latest
    } else {
        version_matches(&m.version, versions)
    }
}

pub fn verify_digest(file: &Path, rel: &str, row: Option<&Meta>, digest: &str) -> Result<(), String> {
    let mismatch =
        || format!("Markdown checksum mismatch for {rel}. Re-ingest the original with the same relative name.");
    if row.is_some_and(|m| !m.md_sha256.is_empty() && m.md_sha256 != digest) {
        return Err(mismatch());
    }
    if !rel.ends_with(".zst") {
        let key = sha256_hex(rel.as_bytes());
        let checksum = file.with_file_name(format!(".plain-{key}.sha256"));
        match fs::read_to_string(checksum) {
            Ok(hash) if hash != digest => return Err(mismatch()),
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => return Err(e.to_string()),
            _ => {}
        }
    }
    Ok(())
}

pub fn checked_markdown(roots: Option<&Originals>, file: &Path, rel: &str, row: Option<&Meta>) -> Result<(String, String), String> {
    let read = || {
        let bytes = read_bytes_maybe_zst(file)?;
        let digest = sha256_hex(&bytes);
        verify_digest(file, rel, row, &digest)?;
        let text = String::from_utf8_lossy(&bytes).into_owned();
        Ok::<_, String>((text, digest))
    };
    read().map_err(|e| {
        let original = row.filter(|m| roots.is_some_and(|r| r.permits(m))).map(|m| m.raw_path.as_str()).unwrap_or("the original source folder");
        format!("Cannot read {rel}. Check storage and re-ingest {original} with the same version and relative name (use --name for a single file). {e}")
    })
}

fn read_markdown(originals: &Originals, file: &Path, rel: &str, manifests: &Manifests) -> Result<String, String> {
    checked_markdown(Some(originals), file, rel, manifests.rows.get(rel).map(Arc::as_ref)).map(|(text, _)| text)
}

#[derive(Default, Serialize, Deserialize)]
pub struct GrepResult {
    #[serde(default)]
    pub counts: crate::filters::Counts,
    pub matches: Vec<GrepMatch>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub searched_versions: Vec<String>,
    #[serde(default)]
    pub warnings: Vec<String>,
}

impl Originals {
    fn permits(&self, m: &Meta) -> bool {
        self.allowed.contains(&format!("{}/{}/{}", m.category, m.vendor, m.tool))
    }
}

#[derive(Debug, Clone)]
pub struct Originals {
    pub allowed: Vec<String>,
    pub raw: PathBuf,
    pub archive: PathBuf,
}

pub fn local_grep(md_root: &Path, originals: &Originals, pattern: &str, o: &GrepOpts) -> Result<GrepResult, String> {
    snapshot(md_root, || local_grep_inner(md_root, originals, pattern, o))
}

pub fn missing_markdown(md: &Path, originals: &Originals, m: &Meta) -> String {
    if !originals.permits(m) {
        return format!("Missing Markdown at {}. Ask the store maintainer to restore it.", m.md_path);
    }
    if m.docling_version.starts_with("markdown-images-") {
        return format!("Missing Markdown at {}. Import the original folder or archive with its images.", m.md_path);
    }
    let prefix = format!(
        "raw/{}/{}/{}/{}-{}/",
        m.category,
        m.vendor,
        m.tool,
        m.version,
        &m.raw_sha256[..12]
    );
    let name = m
        .raw_path
        .strip_prefix(&prefix)
        .unwrap_or_else(|| m.raw_path.splitn(5, '/').last().unwrap());
    let absolute = |path: &Path| std::path::absolute(path).unwrap_or_else(|_| path.to_owned());
    let original = absolute(&originals.raw).join(&m.raw_path[4..]);
    let quote = |s: &str| format!("'{}'", s.replace('\'', if cfg!(windows) { "''" } else { "'\\''" }));
    format!("Missing Markdown at {}. Restore it or run docrag add {} --name={} --category={} --vendor={} --tool={} --version={} --md={} --raw={} --archive={}{}{}",
        m.md_path, quote(&original.to_string_lossy()), quote(name), quote(&m.category), quote(&m.vendor),
        quote(&m.tool), quote(&m.version), quote(&absolute(md).to_string_lossy()), quote(&absolute(&originals.raw).to_string_lossy()),
        quote(&absolute(&originals.archive).to_string_lossy()),
        if m.is_latest { "" } else { " --not-latest" }, if m.md_path.ends_with(".zst") { "" } else { " --no-compress" })
}

fn local_grep_inner(md_root: &Path, originals: &Originals, pattern: &str, o: &GrepOpts) -> Result<GrepResult, String> {
    use rayon::prelude::*;
    let re = build_regex(pattern, o.ignore_case)?;
    let root_abs = fs::canonicalize(md_root).map_err(|e| format!("store error: {e}"))?;
    let roots = o.filters.roots(&root_abs)?;
    let manifests = load_manifests_at(&root_abs, &roots)?;
    let mut result = GrepResult::default();
    result.warnings.extend(manifests.damaged.values().cloned());
    for (path, warning) in &manifests.uncertain {
        if o.filters.includes(path) {
            result.warnings.push(warning.clone())
        }
    }
    let files: Vec<PathBuf> = roots
        .iter()
        .flat_map(|p| walk(p))
        .filter_map(|entry| entry.map_err(|e| result.warnings.push(scan_warning(e))).ok())
        .filter(|e| e.file_type().is_file() && is_searchable_name(&e.file_name().to_string_lossy()))
        .map(|e| e.into_path())
        .collect();
    type FileMatch = Result<(String, String, Option<GrepMatch>), String>;
    let results: Vec<FileMatch> = files
        .par_iter()
        .filter_map(|file| {
            let rel = rel_of(&root_abs, file)?;
            if let Err(e) = manifests.check(&rel) {
                return Some(Err(e));
            }
            if let Some(m) = manifests.rows.get(&rel) {
                if !passes_filters(m, o) {
                    return None;
                }
            }
            let content = match read_markdown(originals, file, &rel, &manifests) {
                Ok(text) => text,
                Err(e) => return Some(Err(e)),
            };
            let m = meta_for(&manifests, &rel, &content);
            if !passes_filters(&m, o) {
                return None;
            }
            let hit = grep_body(&re, &m, &content, o);
            Some(Ok((m.category, m.version, hit)))
        })
        .collect();
    // Compare the requested manifest subset with the walk, including
    // documents whose entire subdirectory has disappeared.
    let seen: std::collections::HashSet<_> = files.iter().collect();
    for m in manifests.rows.values() {
        if passes_filters(m, o) && !seen.contains(&root_abs.join(&m.md_path)) {
            result.warnings.push(missing_markdown(md_root, originals, m));
        }
    }
    let mut answered = false;
    for item in results {
        match item {
            Ok((category, version, hit)) => {
                *result.counts.entry(category).or_default() += 1;
                answered = true;
                if !o.versions.is_empty() && !result.searched_versions.contains(&version) {
                    result.searched_versions.push(version);
                }
                result.matches.extend(hit);
            }
            Err(e) => result.warnings.push(e),
        }
    }
    result.warnings.sort();
    result.warnings.dedup();
    if !answered && !result.warnings.is_empty() {
        return Err(format!("No files could be searched. {}", result.warnings.join("\n")));
    }
    result
        .matches
        .sort_by(|a, b| b.priority.total_cmp(&a.priority).then_with(|| a.path.cmp(&b.path)));
    Ok(result)
}

/// The page a `<!-- page: N -->` line marks.
fn page_marker(line: &str) -> Option<u32> {
    line.strip_prefix("<!-- page: ")?.strip_suffix(" -->")?.parse().ok()
}

pub fn grep_body(re: &Regex, m: &Meta, content: &str, o: &GrepOpts) -> Option<GrepMatch> {
    let rel = &m.md_path;
    let lines = split_lines(content);
    let mut out = Vec::new();
    let hits: Vec<bool> = lines
        .iter()
        .map(|line| re.is_match(line) || (line.contains(r"\_") && re.is_match(&line.replace(r"\_", "_"))))
        .collect();
    let matched = hits.iter().filter(|&&hit| hit).count();
    if matched > 0 && !o.files_only && !o.count_only {
        // Only Markdown has figures and code to tell apart: other text needs no index (it can be large), and
        // neither does Markdown with no image syntax and no page marker, whose answer the index can't change.
        let lower = rel.to_ascii_lowercase();
        let markdown = lower.ends_with(".md") || lower.ends_with(".md.zst");
        let figures = (markdown && (content.contains("![") || content.contains("<!--")))
            .then(|| FigureIndex::new(rel, content, &lines));
        let mut next = 0;
        let mut page = None;
        let mut scanned = 0;
        for (idx, hit) in hits.iter().enumerate() {
            if !hit {
                continue;
            }
            let start = next.max(idx.saturating_sub(o.context));
            next = idx.saturating_add(o.context).saturating_add(1).min(lines.len());
            for j in start..next {
                if hits[j] {
                    for (k, line) in lines.iter().enumerate().take(j + 1).skip(scanned) {
                        if let Some(n) = figures.as_ref().map_or_else(|| page_marker(line), |f| f.page(k)) {
                            page = Some(n);
                        }
                    }
                    scanned = j + 1;
                    let note = figures
                        .as_ref()
                        .and_then(|f| f.near(j, re))
                        .map(|f| format!(" {f}"))
                        .unwrap_or_default();
                    let marker = page.map(|n| format!(" [p.{n}]")).unwrap_or_default();
                    out.push(format!("{rel}:{}:{}{marker}{note}", j + 1, lines[j]));
                } else {
                    out.push(format!("{rel}-{}-{}", j + 1, lines[j]));
                }
            }
        }
    }
    if matched == 0 {
        return None;
    }
    if o.files_only {
        out = vec![rel.clone()];
    } else if o.count_only {
        out = vec![format!("{rel}:{matched}")];
    }
    Some(GrepMatch {
        md_sha256: sha256_hex(content.as_bytes()),
        path: rel.clone(),
        raw_sha256: m.raw_sha256.clone(),
        vendor: m.vendor.clone(),
        tool: m.tool.clone(),
        version: m.version.clone(),
        is_latest: m.is_latest,
        priority: m.priority,
        lines: out,
        match_count: matched,
        image_digest: m.docling_version.strip_prefix("markdown-images-").unwrap_or_default().to_string(),
    })
}

pub fn local_read(md_root: &Path, originals: &Originals, rel: &str, start: usize, end: usize) -> Result<Value, String> {
    targeted_snapshot(md_root, &[rel], || {
        local_read_inner(md_root, originals, rel, start, end)
    })
}

fn local_read_inner(md_root: &Path, originals: &Originals, rel: &str, start: usize, end: usize) -> Result<Value, String> {
    let Some((normalized, path)) = resolve_document(md_root, rel) else {
        let error = missing_repair(md_root, originals, rel).unwrap_or_else(|| MISSING_DOCUMENT.into());
        return Ok(json!({"path": rel, "error": error}));
    };
    let norm = normalized.as_str();
    let manifests = target_manifests(md_root, norm)?;
    manifests.check(norm)?;
    let content = read_markdown(originals, &path, norm, &manifests)?;
    let m = meta_for(&manifests, norm, &content);
    let all = split_lines(&content);
    let total = all.len();
    let s = start.max(1);
    let e = if end == 0 { total } else { end.max(s).min(total) };
    if s > total && (total > 0 || s > 1 || end != 0) {
        let unit = if total == 1 { "line" } else { "lines" };
        return Ok(json!({
            "path": norm, "raw_sha256": m.raw_sha256, "docling_version": m.docling_version, "md_sha256": sha256_hex(content.as_bytes()),
            "error": format!("The file has {total} {unit}. Choose a start line within the file."),
        }));
    }
    let lines: Vec<String> = (s..=e).map(|i| format!("{i}: {}", all[i - 1])).collect();
    let mut item = json!({
        "md_sha256": sha256_hex(content.as_bytes()),
        "path": norm, "raw_sha256": m.raw_sha256, "docling_version": m.docling_version, "vendor": m.vendor, "tool": m.tool, "version": m.version,
        "is_latest": m.is_latest, "start": s, "end": e, "total_lines": total, "lines": lines,
    });
    if let Some(warning) = manifests.uncertain.get(norm) {
        item["warning"] = json!(warning);
    }
    Ok(item)
}

pub type Listing = (Vec<Value>, Vec<String>, crate::filters::Counts);

pub fn local_find(
    md_root: &Path,
    originals: &Originals,
    query: &str,
    filters: &Filters,
    versions: &Versions,
) -> Result<Listing, String> {
    snapshot(md_root, || local_find_inner(md_root, originals, query, filters, versions))
}

fn local_find_inner(
    md_root: &Path,
    originals: &Originals,
    query: &str,
    filters: &Filters,
    versions: &Versions,
) -> Result<Listing, String> {
    let ql = query.to_lowercase();
    let manifests = load_all_manifests(md_root, filters)?;
    let mut warnings: Vec<_> = manifests.damaged.into_values().chain(manifests.warnings).collect();
    let mut counts = crate::filters::Counts::new();
    let mut rows: Vec<&Meta> = manifests
        .rows
        .values()
        .map(Arc::as_ref)
        .filter(|m| {
            if !filters.includes(&m.md_path) || !versions.matches(m) {
                return false;
            }
            *counts.entry(m.category.clone()).or_default() += 1;
            m.md_path.to_lowercase().contains(&ql)
                || m.title.to_lowercase().contains(&ql)
                || m.headings.to_lowercase().contains(&ql)
        })
        .collect();
    rows.sort_by(|a, b| a.md_path.cmp(&b.md_path));
    let items = rows.into_iter()
        .filter_map(|m| {
            let Ok(path) = document(md_root, &m.md_path) else {
                warnings.push(missing_markdown(md_root, originals, m));
                return None;
            };
            let digest = match checked_markdown(Some(originals), &path, &m.md_path, Some(m)) {
                Ok((_, digest)) => digest,
                Err(error) => {
                    warnings.push(error);
                    return None;
                }
            };
            Some(json!({"md_path": m.md_path, "md_sha256": digest, "raw_sha256": m.raw_sha256, "docling_version": m.docling_version, "vendor": m.vendor, "tool": m.tool,
                   "version": m.version, "is_latest": m.is_latest, "title": m.title}))
        })
        .collect();
    Ok((items, warnings, counts))
}

pub fn local_sources(md_root: &Path, filters: &Filters, versions: &Versions) -> Result<Listing, String> {
    snapshot(md_root, || local_sources_inner(md_root, filters, versions))
}

fn local_sources_inner(md_root: &Path, filters: &Filters, versions: &Versions) -> Result<Listing, String> {
    let mut counts: BTreeMap<(String, String, String, String), (usize, usize)> = BTreeMap::new();
    let manifests = load_all_manifests(md_root, filters)?;
    let warnings = manifests.damaged.into_values().chain(manifests.warnings).collect();
    for m in manifests
        .rows
        .values()
        .filter(|m| filters.includes(&m.md_path) && versions.matches(m))
    {
        let e = counts
            .entry((m.category.clone(), m.vendor.clone(), m.tool.clone(), m.version.clone()))
            .or_default();
        e.0 += usize::from(m.is_latest);
        e.1 += 1;
    }
    let items = counts
        .into_iter()
        .map(|((c, v, t, ver), (lat, n))| json!({"category": c, "vendor": v, "tool": t, "version": ver, "is_latest": lat == n, "latest_docs": lat, "docs": n}))
        .collect();
    Ok((items, warnings, Default::default()))
}

/// Reject names that could leave their folder. Returns the cleaned relative name.
pub fn clean_rel_name(name: &str) -> Result<String, String> {
    validate_name(name, false)
}

fn validate_name(name: &str, manifested: bool) -> Result<String, String> {
    let n = name.replace('\\', "/");
    let parts: Vec<&str> = n.split('/').collect();
    if parts.iter().any(|p| {
        if manifested {
            return p.is_empty() || p.starts_with('.') || p.contains('\0');
        }
        let base = p.split('.').next().unwrap_or("").trim_end().to_uppercase();
        let device = matches!(base.as_str(), "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$")
            || base
                .strip_prefix("COM")
                .or_else(|| base.strip_prefix("LPT"))
                .is_some_and(|x| x.chars().count() == 1 && "123456789¹²³".contains(x));
        device
            || p.is_empty()
            || p.trim() != *p
            || p.starts_with('.')
            || p.ends_with('.')
            || p.chars()
                .any(|c| c.is_control() || "<>:\"|?*\u{2028}\u{2029}".contains(c))
    }) {
        return Err(format!("invalid file name: {name}. Use a portable relative path."));
    }
    Ok(parts.join("/"))
}

pub fn component(name: &str) -> bool {
    clean_rel_name(name).is_ok_and(|s| !s.contains('/'))
}

#[test]
fn figure_read_stops_one_byte_past_the_remaining_budget() {
    let mut input = std::io::Cursor::new([0; 100]);
    assert_eq!(read_figure(&mut input, 7).unwrap_err(), image_limit_error());
    assert_eq!(input.position(), 8);
}

#[test]
fn snapshot_repeats_a_read_that_a_publication_overlapped() {
    let store = tempfile::tempdir().unwrap();
    let mut reads = 0;
    let result = snapshot(store.path(), || {
        reads += 1;
        if reads == 1 {
            fs::write(store.path().join(".publication"), b"next").unwrap();
            return Ok("mixed");
        }
        Ok("whole")
    });
    assert_eq!((result.unwrap(), reads), ("whole", 2));
}

#[test]
fn snapshot_waits_for_a_publication_but_not_for_ever() {
    let store = tempfile::tempdir().unwrap();
    let pending = store.path().join(".pending.json");
    fs::write(&pending, "[]").unwrap();
    std::thread::scope(|s| {
        s.spawn(|| {
            std::thread::sleep(std::time::Duration::from_millis(200));
            fs::remove_file(&pending).unwrap();
        });
        assert_eq!(snapshot(store.path(), || Ok("whole")).unwrap(), "whole");
    });
    fs::write(&pending, "[]").unwrap();
    assert_eq!(snapshot(store.path(), || Ok("mixed")).unwrap_err(), UPDATING);
}

pub fn owner_id(root: &Path) -> Option<String> {
    let marker = fs::read_to_string(root.join(".docrag-owner")).ok()?;
    let id = marker.strip_suffix('\n')?.strip_prefix("md ")?;
    (id.len() == 32 && id.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()))
        .then(|| id.to_owned())
}

/// Current stores have an ownership marker. Legacy stores have version manifests.
pub enum StoreIdentity {
    Managed(String),
    Legacy(fs::Metadata),
}

pub fn identify(root: &Path) -> Option<StoreIdentity> {
    fs::read_dir(root).ok()?;
    match root.join(".docrag-owner").try_exists().ok()? {
        true => owner_id(root).map(StoreIdentity::Managed),
        false => WalkDir::new(root)
            .max_depth(5)
            .into_iter()
            .filter_entry(|e| e.depth() == 0 || !is_hidden(&e.file_name().to_string_lossy()))
            .flatten()
            .filter(|e| e.depth() == 5 && e.file_type().is_file() && e.file_name() == "manifest.tsv")
            .any(|e| {
                let Some(folder) = e.path().parent().and_then(|p| rel_of(root, p)) else {
                    return false;
                };
                fs::read_to_string(e.path())
                    .ok()
                    .and_then(|text| parse_manifest(&text, &folder).ok())
                    .is_some_and(|rows| !rows.is_empty())
            })
            .then(|| fs::metadata(root).ok().map(StoreIdentity::Legacy))?,
    }
}

#[test]
fn store_identity_requires_an_owner_or_legacy_manifest() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let marker = root.join(".docrag-owner");
    let id = "0123456789abcdef0123456789abcdef";
    assert!(identify(root).is_none());
    fs::write(&marker, format!("raw {id}\n")).unwrap();
    assert!(identify(root).is_none());
    fs::write(&marker, format!("md {id}\n")).unwrap();
    assert!(matches!(identify(root), Some(StoreIdentity::Managed(owner)) if owner == id));
    fs::remove_file(marker).unwrap();
    let folder = root.join("docs/v/t/v1");
    fs::create_dir_all(&folder).unwrap();
    let manifest = folder.join("manifest.tsv");
    fs::write(&manifest, "unrelated").unwrap();
    assert!(identify(root).is_none());
    let header = "md_path\traw_path\traw_sha256\tcategory\tvendor\ttool\tversion\tis_latest\tpriority\tdocling_version\tsource_url\tsource_version\ttitle\theadings";
    let hash = id.repeat(2);
    fs::write(
        manifest,
        format!(
            "{header}\ndocs/v/t/v1/a.md\traw/v/t/v1-0123456789ab/a.md\t{hash}\tdocs\tv\tt\tv1\ttrue\t1.0\t\t\t\tA\t\n"
        ),
    )
    .unwrap();
    assert!(matches!(identify(root), Some(StoreIdentity::Legacy(_))));
}

pub fn original_bytes(
    md: &Path, roots: &Originals, rel: &str, limit: u64,
) -> Result<(String, Vec<u8>), String> {
    use crate::original::{bounded, MISSING};
    let scope = rel.split('/').take(3).collect::<Vec<_>>().join("/");
    if !roots.allowed.contains(&scope) {
        return Err(MISSING.into());
    }
    targeted_snapshot(md, &[rel], || {
        let (norm, _) = resolve_document(md, rel).ok_or(MISSING)?;
        let manifests = target_manifests(md, &norm).map_err(|_| MISSING)?;
        manifests.check(&norm).map_err(|_| MISSING)?;
        let m = manifests.rows.get(&norm).ok_or(MISSING)?;
        let hash = m.raw_sha256.get(..12).ok_or(MISSING)?;
        if scope != format!("{}/{}/{}", m.category, m.vendor, m.tool)
            || !norm.starts_with(&format!("{scope}/{}/", m.version)) {
            return Err(MISSING.into());
        }
        let raw = m.raw_path.strip_prefix("raw/").ok_or(MISSING)?;
        let name = raw.strip_prefix(&format!("{scope}/{}-{hash}/", m.version))
            .or_else(|| raw.strip_prefix(&format!("{}/{}/{}-{hash}/", m.vendor, m.tool, m.version)))
            .ok_or(MISSING)?;
        clean_rel_name(name).map_err(|_| MISSING)?;
        let path = safe_join(&roots.raw, raw).map_err(|_| MISSING)?;
        if !path.is_file() {
            return Err(MISSING.into());
        }
        let bytes = bounded(fs::File::open(path).map_err(|_| MISSING)?, limit)?;
        if sha256_hex(&bytes) != m.raw_sha256 {
            return Err(MISSING.into());
        }
        Ok((name.to_owned(), bytes))
    })
}
