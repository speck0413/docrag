//! Read-only access to a local store: manifests, ls/stat/grep/read/find/sources.
//! The store is written only by the Python `docrag-ingest` (format: docs/STORE_FORMAT.md).
//!
//! Layout:
//!   raw/{vendor}/{tool}/{version}-{sha12}/{name}                original bytes, read-only
//!   md/{category}/{vendor}/{tool}/{version}/{name}.md[.zst]     Markdown
//!   md/{category}/{vendor}/{tool}/{version}/manifest.tsv        one manifest per version folder
//! A folder the process cannot read is skipped silently, manifest included.

use regex::{Regex, RegexBuilder};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use walkdir::WalkDir;

pub const CATEGORIES: [&str; 4] = ["docs", "src", "internal", "feedback"];
/// Text files in the store that grep, read and stat work on (`.zst`-compressed or not).
pub const TEXT_EXTS: [&str; 3] = ["md", "txt", "csv"];
/// File types `docrag-ingest` accepts (used to pick files out of folders before handing them over).
pub const INGEST_EXTS: [&str; 9] = ["pdf", "html", "htm", "docx", "pptx", "xlsx", "csv", "md", "txt"];
/// Archives `docrag-ingest` unpacks like a folder (.zip, .tar.gz/.tgz, .tar.zst/.tzst).
pub const ARCHIVE_SUFFIXES: [&str; 5] = [".zip", ".tar.gz", ".tgz", ".tar.zst", ".tzst"];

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
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GrepMatch {
    pub path: String,
    pub raw_sha256: String,
    pub vendor: String,
    pub tool: String,
    pub version: String,
    pub is_latest: bool,
    pub priority: f64,
    pub lines: Vec<String>,
    pub match_count: usize,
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
    let mut h = Sha256::new();
    h.update(data);
    format!("{:x}", h.finalize())
}

/// Lines exactly as Rust's `str::lines` splits them (the Python CLI mirrors this).
pub fn split_lines(text: &str) -> Vec<&str> {
    text.lines().collect()
}

pub fn read_text_maybe_zst(path: &Path) -> Result<String, String> {
    let bytes = fs::read(path).map_err(|e| format!("read error: {e}"))?;
    let is_zst = path.extension().and_then(|s| s.to_str()).map(|s| s.eq_ignore_ascii_case("zst")).unwrap_or(false);
    let data = if is_zst {
        let mut dec = zstd::stream::read::Decoder::new(&bytes[..]).map_err(|e| format!("zstd error: {e}"))?;
        let mut out = Vec::new();
        dec.read_to_end(&mut out).map_err(|e| format!("zstd error: {e}"))?;
        out
    } else {
        bytes
    };
    Ok(String::from_utf8_lossy(&data).into_owned())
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
    let clean = rel.trim_start_matches(['/', '\\']);
    let root_abs = fs::canonicalize(root).map_err(|e| format!("root error: {e}"))?;
    let target = fs::canonicalize(root_abs.join(clean)).map_err(|_| format!("not found: {rel}"))?;
    if target.starts_with(&root_abs) {
        Ok(target)
    } else {
        Err("path escapes the store".to_string())
    }
}

/// Walk `root` depth-first in name order, skipping dot entries and unreadable folders.
fn walk(root: &Path) -> impl Iterator<Item = walkdir::DirEntry> {
    WalkDir::new(root)
        .sort_by_file_name()
        .into_iter()
        .filter_entry(|e| e.depth() == 0 || !is_hidden(&e.file_name().to_string_lossy()))
        .filter_map(|e| e.ok())
}

fn rel_of(root_abs: &Path, p: &Path) -> Option<String> {
    Some(p.strip_prefix(root_abs).ok()?.to_string_lossy().replace('\\', "/"))
}

// ---------- manifests ----------

pub fn parse_manifest(text: &str) -> Vec<Meta> {
    let mut lines = text.lines();
    let Some(header) = lines.next() else { return Vec::new() };
    let cols: Vec<&str> = header.split('\t').collect();
    let idx = |name: &str| cols.iter().position(|c| *c == name);
    let names = [
        "md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version", "is_latest", "priority",
        "docling_version", "source_url", "source_version", "title", "headings",
    ];
    let ix: Vec<Option<usize>> = names.iter().map(|n| idx(n)).collect();
    let mut out = Vec::new();
    for line in lines {
        if line.trim().is_empty() {
            continue;
        }
        let parts: Vec<&str> = line.split('\t').collect();
        let get = |k: usize, default: &str| -> String {
            ix[k].and_then(|i| parts.get(i)).map(|s| s.to_string()).unwrap_or_else(|| default.to_string())
        };
        let md_path = get(0, "");
        if md_path.is_empty() {
            continue;
        }
        let lat = get(7, "true").to_ascii_lowercase();
        out.push(Meta {
            md_path,
            raw_path: get(1, ""),
            raw_sha256: get(2, ""),
            category: get(3, "docs"),
            vendor: get(4, "general"),
            tool: get(5, "general"),
            version: get(6, "v1.0"),
            is_latest: !matches!(lat.as_str(), "false" | "0" | "no"),
            priority: get(8, "1.0").parse().unwrap_or(1.0),
            docling_version: get(9, ""),
            source_url: get(10, ""),
            source_version: get(11, ""),
            title: get(12, ""),
            headings: get(13, ""),
        });
    }
    out
}

pub fn read_manifest(path: &Path) -> BTreeMap<String, Meta> {
    let mut rows = BTreeMap::new();
    if let Ok(text) = fs::read_to_string(path) {
        for m in parse_manifest(&text) {
            rows.insert(m.md_path.clone(), m);
        }
    }
    rows
}

/// Every readable manifest.tsv under `md_root` (any depth), keyed by md_path.
pub fn load_all_manifests(md_root: &Path) -> HashMap<String, Meta> {
    let mut map = HashMap::new();
    let Ok(root_abs) = fs::canonicalize(md_root) else { return map };
    for e in walk(&root_abs) {
        if e.file_type().is_file() && e.file_name() == "manifest.tsv" {
            for m in read_manifest(e.path()).into_values() {
                map.insert(m.md_path.clone(), m);
            }
        }
    }
    map
}

/// Category/vendor/tool/version for files that are not in any manifest.
pub fn infer_meta(rel: &str) -> (String, String, String, String) {
    let parts: Vec<&str> = rel.trim_start_matches('/').split('/').collect();
    if parts.len() >= 5 && CATEGORIES.contains(&parts[0]) {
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
    let rest = match parts.iter().position(|p| *p == m.version) {
        Some(i) => parts[i + 1..].join("/"),
        None => parts.last().copied().unwrap_or("").to_string(),
    };
    format!("{}\t{}\t{}\t{}", m.category, m.vendor, m.tool, rest)
}

// ---------- read commands ----------

pub fn local_ls(md_root: &Path, subdir: &str) -> Result<Vec<String>, String> {
    let target = if matches!(subdir, "" | "." | "/") {
        fs::canonicalize(md_root).map_err(|e| e.to_string())?
    } else {
        safe_join(md_root, subdir)?
    };
    let mut entries = Vec::new();
    let Ok(rd) = fs::read_dir(&target) else { return Ok(entries) };
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if is_hidden(&name) || name == "manifest.tsv" {
            continue;
        }
        let p = entry.path();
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

fn meta_for(manifests: &HashMap<String, Meta>, rel: &str, content: &str) -> Meta {
    if let Some(m) = manifests.get(rel) {
        return m.clone();
    }
    let (c, v, t, ver) = infer_meta(rel);
    Meta {
        md_path: rel.to_string(),
        raw_sha256: sha256_hex(content.as_bytes()),
        priority: priority_of(&c),
        category: c,
        vendor: v,
        tool: t,
        version: ver,
        is_latest: true,
        ..Default::default()
    }
}

pub fn local_stat(md_root: &Path, rel: &str) -> Value {
    let norm = rel.trim_start_matches('/');
    let Ok(content) = safe_join(md_root, rel).and_then(|p| read_text_maybe_zst(&p)) else {
        return json!({"path": norm, "error": "not found"});
    };
    let manifests = load_all_manifests(md_root);
    let m = meta_for(&manifests, norm, &content);
    let key = doc_key(&m);
    let mut versions: Vec<(String, Value)> = manifests
        .values()
        .filter(|o| doc_key(o) == key)
        .map(|o| (o.md_path.clone(), json!({"version": o.version, "is_latest": o.is_latest, "path": o.md_path})))
        .collect();
    if versions.is_empty() {
        versions.push((m.md_path.clone(), json!({"version": m.version, "is_latest": m.is_latest, "path": m.md_path})));
    }
    versions.sort_by(|a, b| a.0.cmp(&b.0));
    json!({
        "path": norm, "raw_path": m.raw_path, "raw_sha256": m.raw_sha256,
        "category": m.category, "vendor": m.vendor, "tool": m.tool, "version": m.version,
        "is_latest": m.is_latest, "versions": versions.into_iter().map(|v| v.1).collect::<Vec<_>>(),
        "docling_version": m.docling_version, "source_url": m.source_url, "source_version": m.source_version,
        "title": m.title, "lines": split_lines(&content).len(), "bytes": content.len(),
    })
}

fn image_rx() -> &'static Regex {
    static RX: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    RX.get_or_init(|| Regex::new(r"!\[([^\]]*)\]\(([^)]+)\)").unwrap())
}

fn figure_note_at(doc_path: &str, line: &str) -> Option<String> {
    let c = image_rx().captures(line)?;
    let (cap, img) = (c.get(1)?.as_str(), c.get(2)?.as_str());
    let parent = Path::new(doc_path).parent().map(|p| p.to_string_lossy().replace('\\', "/")).unwrap_or_default();
    let full = if parent.is_empty() || CATEGORIES.iter().any(|c| img.starts_with(&format!("{c}/"))) {
        img.to_string()
    } else {
        format!("{parent}/{img}")
    };
    Some(format!("[figure: {full} | {cap}]"))
}

/// Figure a hit belongs to: the image above a caption blockquote the hit sits in, else any image within 3 lines.
pub fn find_nearby_figure(doc_path: &str, lines: &[&str], idx: usize) -> Option<String> {
    let mut j = idx;
    while lines[j].trim_start().starts_with('>') && j > 0 {
        j -= 1;
    }
    if j < idx {
        if let Some(n) = figure_note_at(doc_path, lines[j]) {
            return Some(n);
        }
    }
    let start = idx.saturating_sub(3);
    let end = (idx + 3).min(lines.len() - 1);
    (start..=end).find_map(|k| figure_note_at(doc_path, lines[k]))
}

pub struct GrepOpts<'a> {
    pub subdir: &'a str,
    pub vendor: Option<&'a str>,
    pub tool: Option<&'a str>,
    pub versions: &'a [String],
    pub all_versions: bool,
    pub ignore_case: bool,
    pub files_only: bool,
    pub count_only: bool,
    pub context: usize,
}

pub fn build_regex(pattern: &str, ignore_case: bool) -> Result<Regex, String> {
    RegexBuilder::new(pattern).case_insensitive(ignore_case).build().map_err(|e| format!("invalid regex: {e}"))
}

pub fn passes_filters(m: &Meta, o: &GrepOpts) -> bool {
    if let Some(v) = o.vendor {
        if !m.vendor.eq_ignore_ascii_case(v) {
            return false;
        }
    }
    if let Some(t) = o.tool {
        if !m.tool.eq_ignore_ascii_case(t) {
            return false;
        }
    }
    if !o.versions.is_empty() {
        version_matches(&m.version, o.versions)
    } else {
        o.all_versions || m.is_latest
    }
}

pub fn local_grep(md_root: &Path, pattern: &str, o: &GrepOpts) -> Result<Vec<GrepMatch>, String> {
    use rayon::prelude::*;
    let re = build_regex(pattern, o.ignore_case)?;
    let root_abs = fs::canonicalize(md_root).map_err(|e| format!("store error: {e}"))?;
    let target = if o.subdir.is_empty() {
        root_abs.clone()
    } else {
        match safe_join(md_root, o.subdir) {
            Ok(p) => p,
            Err(_) => return Ok(Vec::new()),
        }
    };
    let manifests = load_all_manifests(md_root);
    let files: Vec<PathBuf> = walk(&target)
        .filter(|e| e.file_type().is_file() && is_searchable_name(&e.file_name().to_string_lossy()))
        .map(|e| e.into_path())
        .collect();
    let mut matches: Vec<GrepMatch> = files
        .par_iter()
        .filter_map(|file| {
            let rel = rel_of(&root_abs, file)?;
            if let Some(m) = manifests.get(&rel) {
                if !passes_filters(m, o) {
                    return None;
                }
            }
            let content = read_text_maybe_zst(file).ok()?;
            let m = meta_for(&manifests, &rel, &content);
            if !passes_filters(&m, o) {
                return None;
            }
            grep_body(&re, &m, &content, o)
        })
        .collect();
    matches.sort_by(|a, b| b.priority.total_cmp(&a.priority).then_with(|| a.path.cmp(&b.path)));
    Ok(matches)
}

pub fn grep_body(re: &Regex, m: &Meta, content: &str, o: &GrepOpts) -> Option<GrepMatch> {
    let rel = &m.md_path;
    let lines = split_lines(content);
    let mut out = Vec::new();
    let mut matched = 0usize;
    for (idx, line) in lines.iter().enumerate() {
        if !re.is_match(line) {
            continue;
        }
        matched += 1;
        if o.files_only || o.count_only {
            continue;
        }
        let s = idx.saturating_sub(o.context);
        let e = (idx + o.context).min(lines.len() - 1);
        for j in s..=e {
            if j == idx {
                match find_nearby_figure(rel, &lines, idx) {
                    Some(f) => out.push(format!("{rel}:{}:{} {f}", j + 1, lines[j])),
                    None => out.push(format!("{rel}:{}:{}", j + 1, lines[j])),
                }
            } else {
                out.push(format!("{rel}-{}-{}", j + 1, lines[j]));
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
        path: rel.clone(),
        raw_sha256: m.raw_sha256.clone(),
        vendor: m.vendor.clone(),
        tool: m.tool.clone(),
        version: m.version.clone(),
        is_latest: m.is_latest,
        priority: m.priority,
        lines: out,
        match_count: matched,
    })
}

pub fn local_read(md_root: &Path, rel: &str, start: usize, end: usize) -> Value {
    let norm = rel.trim_start_matches('/');
    let Ok(content) = safe_join(md_root, rel).and_then(|p| read_text_maybe_zst(&p)) else {
        return json!({"path": norm, "error": "not found"});
    };
    let manifests = load_all_manifests(md_root);
    let m = meta_for(&manifests, norm, &content);
    let all = split_lines(&content);
    let total = all.len();
    let s = start.max(1);
    let e = if end == 0 { total } else { end.max(s).min(total) };
    let lines: Vec<String> = if s <= total { (s..=e).map(|i| format!("{i}: {}", all[i - 1])).collect() } else { Vec::new() };
    json!({
        "path": norm, "raw_sha256": m.raw_sha256, "vendor": m.vendor, "tool": m.tool, "version": m.version,
        "is_latest": m.is_latest, "start": s, "end": e, "total_lines": total, "lines": lines,
    })
}

pub fn local_find(md_root: &Path, query: &str) -> Vec<Value> {
    let ql = query.to_lowercase();
    let manifests = load_all_manifests(md_root);
    let mut rows: Vec<&Meta> = manifests
        .values()
        .filter(|m| {
            m.md_path.to_lowercase().contains(&ql) || m.title.to_lowercase().contains(&ql) || m.headings.to_lowercase().contains(&ql)
        })
        .collect();
    rows.sort_by(|a, b| a.md_path.cmp(&b.md_path));
    rows.into_iter()
        .map(|m| {
            json!({"md_path": m.md_path, "raw_sha256": m.raw_sha256, "vendor": m.vendor, "tool": m.tool,
                   "version": m.version, "is_latest": m.is_latest, "title": m.title})
        })
        .collect()
}

pub fn local_sources(md_root: &Path) -> Vec<Value> {
    let mut counts: BTreeMap<(String, String, String, String), (bool, usize)> = BTreeMap::new();
    for m in load_all_manifests(md_root).values() {
        let e = counts.entry((m.category.clone(), m.vendor.clone(), m.tool.clone(), m.version.clone())).or_insert((false, 0));
        e.0 |= m.is_latest;
        e.1 += 1;
    }
    counts
        .into_iter()
        .map(|((c, v, t, ver), (lat, n))| json!({"category": c, "vendor": v, "tool": t, "version": ver, "is_latest": lat, "docs": n}))
        .collect()
}

/// Reject names that could leave their folder. Returns the cleaned relative name.
pub fn clean_rel_name(name: &str) -> Result<String, String> {
    let n = name.replace('\\', "/");
    let parts: Vec<&str> = n.split('/').collect();
    if parts.is_empty() || parts.iter().any(|p| p.is_empty() || *p == "." || *p == ".." || p.starts_with('.') || p.contains('\0')) {
        return Err(format!("invalid file name: {name}"));
    }
    Ok(parts.join("/"))
}
