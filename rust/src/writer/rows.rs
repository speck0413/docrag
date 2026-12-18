//! Manifest rows as the writer reads and writes them (`manifest.tsv` per version folder), byte for byte as
//! docrag 0.4's Python writer did.

use crate::writer::fs::Shown;
use super::fs::{self as wfs, Data};
use super::{Error, Result};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub const MANIFEST_COLS: [&str; 15] = [
    "md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version", "is_latest", "priority",
    "docling_version", "source_url", "source_version", "title", "headings", "md_sha256",
];

/// One manifest row (Python `Meta`). Serialised with Python's field names and order: the journal stores rows
/// as JSON objects that both writers read.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Row {
    pub md_path: String,
    #[serde(default)]
    pub raw_path: String,
    #[serde(default)]
    pub raw_sha256: String,
    #[serde(default = "default_category")]
    pub category: String,
    #[serde(default = "default_general")]
    pub vendor: String,
    #[serde(default = "default_general")]
    pub tool: String,
    #[serde(default = "default_version")]
    pub version: String,
    #[serde(default = "default_true")]
    pub is_latest: bool,
    #[serde(default = "default_priority")]
    pub priority: f64,
    #[serde(default)]
    pub docling_version: String,
    #[serde(default)]
    pub source_url: String,
    #[serde(default)]
    pub source_version: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub headings: String,
    #[serde(default)]
    pub md_sha256: String,
}

fn default_category() -> String {
    "docs".into()
}
fn default_general() -> String {
    "general".into()
}
fn default_version() -> String {
    "v1.0".into()
}
fn default_true() -> bool {
    true
}
fn default_priority() -> f64 {
    1.0
}

impl Row {
    /// A row with Python's defaults.
    pub fn new(md_path: &str) -> Row {
        Row {
            md_path: md_path.into(),
            raw_path: String::new(),
            raw_sha256: String::new(),
            category: default_category(),
            vendor: default_general(),
            tool: default_general(),
            version: default_version(),
            is_latest: true,
            priority: 1.0,
            docling_version: String::new(),
            source_url: String::new(),
            source_version: String::new(),
            title: String::new(),
            headings: String::new(),
            md_sha256: String::new(),
        }
    }
}

/// The rows of one version folder, by `md_path` (sorted as the manifest is written).
pub type Rows = BTreeMap<String, Row>;
/// Version folder (absolute, under the resolved md root) to its rows: the snapshot a publication writes over.
pub type Manifests = BTreeMap<PathBuf, Rows>;

pub fn priority_of(category: &str) -> f64 {
    match category {
        "feedback" => 3.0,
        "internal" => 2.0,
        _ => 1.0,
    }
}

/// Identity of a document across versions: category, vendor, tool and the path below the version folder.
pub fn doc_key(m: &Row) -> String {
    let parts: Vec<&str> = m.md_path.split('/').collect();
    let path = parts.get(4..).filter(|p| !p.is_empty()).unwrap_or(&parts).join("/");
    let rest = path.strip_suffix(".zst").unwrap_or(&path);
    format!("{}\t{}\t{}\t{}", m.category, m.vendor, m.tool, unicase::UniCase::new(rest).to_folded_case())
}

/// Lowercase hex of exactly `n` digits.
pub fn is_hex(s: &str, n: usize) -> bool {
    s.len() == n && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Python `parse_manifest` (including the v0.3.0 layout with unescaped tabs).
pub fn parse_manifest(text: &str) -> Vec<Row> {
    let lines: Vec<&str> = text.lines().collect();
    let Some(head) = lines.first() else { return Vec::new() };
    let cols: Vec<&str> = head.split('\t').collect();
    let idx = |name: &str| cols.iter().position(|c| *c == name);
    let records: Vec<Vec<String>> = if (cols == MANIFEST_COLS || cols == MANIFEST_COLS[..14])
        && lines[1..].iter().any(|l| l.matches('\t').count() != cols.len() - 1)
    {
        // v0.3.0 did not escape tabs or line breaks in either path.
        let rx = regex::Regex::new(r"(?s)(.*?)\t(raw/.*?)\t([0-9a-f]{64}\t[^\n]*)\n").unwrap();
        let body = text.split_once('\n').map(|(_, b)| b).unwrap_or("");
        rx.captures_iter(body)
            .map(|c| {
                let mut v = vec![c[1].to_string(), c[2].to_string()];
                v.extend(c[3].split('\t').map(String::from));
                v
            })
            .collect()
    } else {
        lines[1..].iter().filter(|l| !l.trim().is_empty()).map(|l| l.split('\t').map(String::from).collect()).collect()
    };
    let mut out = Vec::new();
    for parts in records {
        let get = |name: &str, default: &str| -> String {
            idx(name).and_then(|i| parts.get(i)).cloned().unwrap_or_else(|| default.to_string())
        };
        let md_path = get("md_path", "");
        if md_path.is_empty() {
            continue;
        }
        out.push(Row {
            md_path,
            raw_path: get("raw_path", ""),
            raw_sha256: get("raw_sha256", ""),
            category: get("category", "docs"),
            vendor: get("vendor", "general"),
            tool: get("tool", "general"),
            version: get("version", "v1.0"),
            is_latest: !matches!(get("is_latest", "true").to_lowercase().as_str(), "false" | "0" | "no"),
            priority: get("priority", "1.0").parse().unwrap_or(1.0),
            docling_version: get("docling_version", ""),
            source_url: get("source_url", ""),
            source_version: get("source_version", ""),
            title: get("title", ""),
            headings: get("headings", ""),
            md_sha256: get("md_sha256", ""),
        });
    }
    out
}

fn clean(s: &str) -> String {
    s.replace(['\t', '\n', '\r'], " ")
}

/// The manifest text for `rows` (`legacy`: without the md_sha256 column).
pub fn manifest_text(rows: &Rows, legacy: bool) -> String {
    let cols = if legacy { &MANIFEST_COLS[..14] } else { &MANIFEST_COLS[..] };
    let mut out = cols.join("\t");
    out.push('\n');
    for m in rows.values() {
        let mut fields = vec![
            m.md_path.clone(), m.raw_path.clone(), m.raw_sha256.clone(), m.category.clone(), m.vendor.clone(),
            m.tool.clone(), m.version.clone(), (if m.is_latest { "true" } else { "false" }).into(),
            format!("{:.1}", m.priority), clean(&m.docling_version), clean(&m.source_url), clean(&m.source_version),
            clean(&m.title), clean(&m.headings),
        ];
        if !legacy {
            fields.push(m.md_sha256.clone());
        }
        out.push_str(&fields.join("\t"));
        out.push('\n');
    }
    out
}

/// Python `clean_rel_name(name, manifested=True)`.
pub fn manifested_name(name: &str) -> Result<String> {
    let n = name.replace('\\', "/");
    if n.split('/').any(|p| p.is_empty() || p.starts_with('.') || p.contains('\0')) {
        return Err(Error::Invalid(format!("Invalid manifest path {name}. Restore the manifest.")));
    }
    Ok(n)
}

/// Read and validate one manifest. With `confirm` (recovery), a missing manifest is accepted only when a
/// listing agrees.
pub fn read_manifest(path: &Path, confirm: bool) -> Result<Rows> {
    let bytes = match wfs::os::read(path) {
        Ok(b) => b,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            if confirm {
                wfs::confirmed_missing(path, e)?;
            }
            return Ok(Rows::new());
        }
        Err(e) => return Err(e.into()),
    };
    let invalid = || Error::Invalid(format!("Invalid manifest {}. Restore it from backup before writing.", path.shown()));
    let text = String::from_utf8(bytes).map_err(|_| invalid())?;
    let parsed = parse_manifest(&text);
    let count = parsed.len();
    let rows: Rows = parsed.into_iter().map(|m| (m.md_path.clone(), m)).collect();
    let header = MANIFEST_COLS.join("\t");
    if rows.len() != count || manifest_text(&rows, !text.starts_with(&header)) != text {
        return Err(invalid());
    }
    let folder: Vec<String> =
        wfs::parent(path).components().map(|c| c.as_os_str().to_string_lossy().into_owned()).collect();
    for m in rows.values() {
        let prefix = format!("{}/{}/{}/{}", m.category, m.vendor, m.tool, m.version);
        let wanted: Vec<&str> = prefix.split('/').collect();
        let sha12: String = m.raw_sha256.chars().take(12).collect();
        let raw = format!("{}/{}/{}-{sha12}/", m.vendor, m.tool, m.version);
        let tail = &folder[folder.len().saturating_sub(wanted.len())..];
        let raw_path = manifested_name(&m.raw_path);
        let bad = crate::store::clean_rel_name(&m.category).map_err(Error::Invalid)?.contains('/')
            || tail != wanted.as_slice()
            || !manifested_name(&m.md_path)?.starts_with(&format!("{prefix}/"))
            || !is_hex(&m.raw_sha256, 64)
            || !{
                let r = raw_path?;
                r.starts_with(&format!("raw/{raw}")) || r.starts_with(&format!("raw/{}/{raw}", m.category))
            }
            || (!m.md_sha256.is_empty() && !is_hex(&m.md_sha256, 64))
            || m.priority != priority_of(&m.category);
        if bad {
            return Err(Error::Invalid(format!("Invalid row in {}. Restore the manifest before writing.", path.shown())));
        }
    }
    Ok(rows)
}

/// Atomically replace `folder/manifest.tsv`.
pub fn write_manifest(folder: &Path, rows: &Rows) -> Result<()> {
    wfs::atomic_write(&folder.join("manifest.tsv"), Data::Bytes(manifest_text(rows, false).as_bytes()), "")
}

fn listed_missing(path: &Path, _lookup_error: io::Error) -> Error {
    Error::Io(wfs::errno_eio(format!(
        "{} was listed but then reported missing. Check that the store's storage is reachable, then retry the command",
        path.shown()
    )))
}

/// The version folders of a tool, every answer confirmed: a missing tool folder must be confirmed by a listing,
/// and a listed entry that then looks missing is an error.
pub fn version_folders(tool: &Path) -> Result<Vec<PathBuf>> {
    let entries = match wfs::os::read_dir(tool) {
        Ok(e) => e,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            wfs::confirmed_missing(tool, e)?;
            return Ok(Vec::new());
        }
        Err(e) if e.kind() == io::ErrorKind::NotADirectory => return Ok(Vec::new()),
        Err(e) => return Err(e.into()),
    };
    let mut folders = Vec::new();
    for entry in entries {
        let name = entry?.file_name();
        if name.to_string_lossy().starts_with('.') {
            continue;
        }
        let path = tool.join(&name);
        match wfs::os::metadata(&path) {
            Ok(m) if m.is_dir() => folders.push(path),
            Ok(_) => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                if fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_symlink()) {
                    continue; // a dangling symlink is no version folder
                }
                return Err(listed_missing(&path, e));
            }
            Err(e) => return Err(e.into()),
        }
    }
    folders.sort();
    Ok(folders)
}

/// Every version manifest of a tool, read with confirmation (the snapshot a publication writes over).
pub fn tool_manifests(tool: &Path) -> Result<Manifests> {
    let mut out = Manifests::new();
    for folder in version_folders(tool)? {
        let name = folder.file_name().unwrap_or_default().to_string_lossy().into_owned();
        let rows = read_manifest(&wfs::contained(tool, &format!("{name}/manifest.tsv"))?, true)?;
        out.insert(folder, rows);
    }
    Ok(out)
}

/// Visible subfolders in name order, not following links. A listed entry that then looks missing is an error.
fn real_subfolders(folder: &Path) -> Result<Vec<PathBuf>> {
    let mut names: Vec<_> = wfs::os::read_dir(folder)?.map(|e| e.map(|e| e.file_name())).collect::<io::Result<_>>()?;
    names.sort();
    let mut out = Vec::new();
    for name in names {
        if name.to_string_lossy().starts_with('.') {
            continue;
        }
        let path = folder.join(&name);
        match fs::symlink_metadata(&path) {
            Ok(m) if m.is_dir() => out.push(path),
            Ok(_) => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Err(listed_missing(&path, e)),
            Err(e) => return Err(e.into()),
        }
    }
    Ok(out)
}

/// Every row in the store (`depth` 4 below md), taking folders found in `cached` from there. Every answer is
/// confirmed: the ownership scan and the retirement of originals trust it to be complete.
pub fn load_all_manifests(md: &Path, cached: Option<&Manifests>) -> Result<BTreeMap<String, Row>> {
    let mut out = BTreeMap::new();
    if let Err(e) = wfs::os::metadata(md) {
        if e.kind() == io::ErrorKind::NotFound {
            wfs::confirmed_missing(md, e)?; // a misreported root must not hide every manifest
            return Ok(out);
        }
        return Err(e.into());
    }
    let mut folders = vec![wfs::resolve(md)?];
    for _ in 0..4 {
        let mut next = Vec::new();
        for folder in &folders {
            next.extend(real_subfolders(folder)?);
        }
        folders = next;
    }
    for d in folders {
        match cached.and_then(|c| c.get(&d)) {
            Some(rows) => out.extend(rows.iter().map(|(k, v)| (k.clone(), v.clone()))),
            None => out.extend(read_manifest(&d.join("manifest.tsv"), true)?),
        }
    }
    Ok(out)
}

#[cfg(test)]
pub(crate) fn test_row(md_path: &str, sha: char) -> Row {
    let mut m = Row::new(md_path);
    let parts: Vec<&str> = md_path.split('/').collect();
    (m.category, m.vendor, m.tool, m.version) = (parts[0].into(), parts[1].into(), parts[2].into(), parts[3].into());
    m.raw_sha256 = sha.to_string().repeat(64);
    m.raw_path = format!("raw/{}/{}/{}-{}/{}", m.vendor, m.tool, m.version, &m.raw_sha256[..12], parts[4..].join("/"));
    m.priority = priority_of(&m.category);
    m
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manifests_round_trip_and_reject_edits() {
        let tmp = tempfile::tempdir().unwrap();
        let folder = tmp.path().join("docs/acme/widget/v1.0");
        let mut rows = Rows::new();
        for mut m in [test_row("docs/acme/widget/v1.0/b.md.zst", 'b'), test_row("docs/acme/widget/v1.0/a.md", 'a')] {
            m.title = "T\twith tab".into();
            rows.insert(m.md_path.clone(), m);
        }
        write_manifest(&folder, &rows).unwrap();
        let text = fs::read_to_string(folder.join("manifest.tsv")).unwrap();
        assert!(text.starts_with("md_path\traw_path\t") && text.contains("\ttrue\t1.0\t\t\t\tT with tab\t"), "{text}");
        assert!(text.find("/a.md\t").unwrap() < text.find("/b.md.zst\t").unwrap());
        let mut back = read_manifest(&folder.join("manifest.tsv"), true).unwrap();
        for m in rows.values_mut() {
            m.title = clean(&m.title);
        }
        assert_eq!(back, rows);
        assert_eq!(load_all_manifests(tmp.path(), None).unwrap().len(), 2);
        back.get_mut("docs/acme/widget/v1.0/a.md").unwrap().priority = 2.0;
        fs::write(folder.join("manifest.tsv"), manifest_text(&back, false)).unwrap();
        assert!(read_manifest(&folder.join("manifest.tsv"), true).unwrap_err().to_string().starts_with("Invalid row in"));
        fs::write(folder.join("manifest.tsv"), text.replace("\ttrue\t", "\tyes\t")).unwrap();
        assert!(read_manifest(&folder.join("manifest.tsv"), true).unwrap_err().to_string().starts_with("Invalid manifest"));
        assert!(load_all_manifests(tmp.path(), None).is_err());
        assert!(read_manifest(&tmp.path().join("nothing/manifest.tsv"), true).unwrap().is_empty());
        assert_eq!(version_folders(&tmp.path().join("docs/acme/widget")).unwrap(), vec![folder]);
    }

    #[test]
    fn doc_keys_fold_case_and_compression() {
        let a = test_row("docs/acme/widget/v1.0/Sub/A.md.zst", 'a');
        let b = test_row("docs/acme/widget/v2.0/sub/a.md", 'b');
        assert_eq!(doc_key(&a), doc_key(&b));
        assert!(serde_json::to_string(&Row::new("x")).unwrap().starts_with(r#"{"md_path":"x","raw_path":"#));
    }
}
