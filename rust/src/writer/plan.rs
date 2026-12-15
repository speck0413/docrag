//! Where a document goes and what its manifest row says: the naming, manifest and staging rules of `store.py`
//! (`clean_rel_name`, `md_name_for`, `markdown_names`, `doc_key`, manifests, `stage_markdown`), ported to Rust
//! for the Rust writer. The rules are the contract in docs/STORE_FORMAT.md; Python and Rust must agree byte for
//! byte, which `tests/test_writer_publish_rust.py` checks.

use crate::store::{self, Meta};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};

pub const MANIFEST_COLS: [&str; 15] = [
    "md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version", "is_latest", "priority",
    "docling_version", "source_url", "source_version", "title", "headings", "md_sha256",
];

/// Python's `str.isspace`, which `strip`, `split` and the regex `\s` use (Rust's `char::is_whitespace` leaves
/// out U+001C to U+001F).
pub fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python's `str.casefold`, as the store compares names.
pub fn fold(s: &str) -> String {
    unicase::UniCase::new(s).to_folded_case()
}

/// `store.ext_lower`: the lowercase extension of the last component, "" for none (a leading dot is no extension).
pub fn ext_lower(name: &str) -> String {
    let base = name.rsplit('/').next().unwrap_or(name);
    match base.rfind('.') {
        Some(i) if i > 0 => base[i + 1..].to_lowercase(),
        _ => String::new(),
    }
}

/// `pathlib.PurePath.stem` of the last component.
pub fn stem(rel: &str) -> &str {
    let name = rel.rsplit('/').next().unwrap_or(rel);
    match name.rfind('.') {
        Some(i) if i > 0 && i < name.len() - 1 => &name[..i],
        _ => name,
    }
}

/// `store.md_name_for`: text keeps its own name, anything else becomes `<stem>.md`.
pub fn md_name_for(rel: &str, compress: bool) -> String {
    let z = if compress { ".zst" } else { "" };
    if store::TEXT_EXTS.contains(&ext_lower(rel).as_str()) {
        return format!("{rel}{z}");
    }
    let stem = match rel.rfind('.') {
        Some(i) if !rel[i..].contains('/') => &rel[..i],
        _ => rel,
    };
    format!("{stem}.md{z}")
}

pub use crate::export::assets_stem;

/// `store.check_utf8` has no Rust counterpart: a `&str` is UTF-8.
pub fn check_opts(category: &str, vendor: &str, tool: &str, version: &str) -> Result<(), String> {
    store::check_version(version)?;
    for (what, v) in [("category", category), ("vendor", vendor), ("tool", tool), ("version", version)] {
        if !store::component(v) {
            return Err(format!("invalid {what}: {v}"));
        }
    }
    Ok(())
}

/// The name of the original below its `raw/.../{version}-{sha12}/` folder.
pub fn source_name(m: &Meta) -> String {
    let prefix = format!("raw/{}/{}/{}/{}-{}/", m.category, m.vendor, m.tool, m.version, &m.raw_sha256[..12.min(m.raw_sha256.len())]);
    match m.raw_path.strip_prefix(&prefix) {
        Some(rest) => rest.to_owned(),
        None => m.raw_path.splitn(5, '/').last().unwrap_or_default().to_owned(),
    }
}

/// The path below the version folder (`md_path.split("/", 4)[-1]`).
pub fn below_version(md_path: &str) -> &str {
    md_path.splitn(5, '/').last().unwrap_or_default()
}

/// Identity of a document across versions: category, vendor, tool and the case-folded path below the version.
pub fn doc_key(m: &Meta) -> String {
    let parts: Vec<&str> = m.md_path.split('/').collect();
    let rest = if parts.len() > 4 { parts[4..].join("/") } else { parts.join("/") };
    let rest = rest.strip_suffix(".zst").unwrap_or(&rest);
    format!("{}\t{}\t{}\t{}", m.category, m.vendor, m.tool, fold(rest))
}

/// A dict in insertion order, as the Python naming code iterates its dicts.
#[derive(Default)]
struct Ordered {
    keys: Vec<String>,
    values: HashMap<String, String>,
}

impl Ordered {
    fn set(&mut self, key: String, value: String) {
        if !self.values.contains_key(&key) {
            self.keys.push(key.clone());
        }
        self.values.insert(key, value);
    }
    fn setdefault(&mut self, key: String, value: String) -> String {
        if let Some(v) = self.values.get(&key) {
            return v.clone();
        }
        self.set(key, value.clone());
        value
    }
    fn values(&self) -> impl Iterator<Item = &String> {
        self.keys.iter().map(|k| &self.values[k])
    }
}

/// `store._check_nesting`: no document may sit where another one of its version needs a folder.
fn check_nesting(names: &[String]) -> Result<(), String> {
    let mut stored = Ordered::default();
    for name in names {
        for path in [name.clone(), format!("{name}.zst")] {
            stored.setdefault(fold(&path), name.clone());
        }
    }
    for name in names {
        let parts: Vec<&str> = name.split('/').collect();
        for i in 1..parts.len() {
            if let Some(other) = stored.values.get(&fold(&parts[..i].join("/"))) {
                return Err(format!("{other} and {name} would need the same path as a document and as a folder. \
                                    Rename one of them and retry."));
            }
        }
    }
    Ok(())
}

/// `store.markdown_names`: the uncompressed Markdown path for each source name, respecting earlier versions.
pub fn markdown_names(names: &[String], rows: &[Meta], version: &str, replace_single: bool) -> Result<BTreeMap<String, String>, String> {
    let names: std::collections::BTreeSet<&String> = names.iter().collect();
    let folded: HashSet<String> = names.iter().map(|n| fold(n)).collect();
    if folded.len() != names.len() {
        return Err("Source names differ only by case. Rename one and retry.".into());
    }
    let mut previous: HashMap<String, String> = HashMap::new();
    let mut owners: HashMap<String, (String, String)> = HashMap::new();
    let mut stored_paths = Ordered::default();
    let target = if version.is_empty() { String::new() } else { store::norm_ver(version).to_lowercase() };
    let mut existing: HashMap<String, String> = HashMap::new();
    for m in rows {
        let rel = source_name(m);
        let path = below_version(&m.md_path);
        let path = path.strip_suffix(".zst").unwrap_or(path).to_owned();
        if m.version.to_lowercase() == target {
            if folded.contains(&fold(&rel)) && !names.contains(&rel) {
                return Err("The source path differs only by case. Use its stored spelling.".into());
            }
            existing.entry(rel.clone()).or_insert_with(|| path.clone());
            stored_paths.set(fold(&path), path.clone());
        }
        if m.is_latest || !owners.contains_key(&fold(&path)) {
            owners.insert(fold(&path), (fold(&rel), path.clone()));
        }
        if m.is_latest || !previous.contains_key(&fold(&rel)) {
            previous.insert(fold(&rel), fold(&path));
        }
    }
    let mut groups: BTreeMap<String, Vec<&String>> = BTreeMap::new();
    for rel in &names {
        groups.entry(fold(&md_name_for(rel, false))).or_default().push(rel);
    }
    let mut result: BTreeMap<String, String> = BTreeMap::new();
    for (base, group) in &groups {
        for rel in group {
            if let Some(path) = existing.get(*rel) {
                result.insert((*rel).clone(), path.clone());
                continue;
            }
            let old = previous.get(&fold(rel));
            let path = if let Some(owner) = old.and_then(|o| owners.get(o)).filter(|owner| owner.0 == fold(rel)) {
                owner.1.clone()
            } else if (group.len() > 1 && !store::TEXT_EXTS.contains(&ext_lower(rel).as_str()))
                || (owners.contains_key(base) && !(replace_single && names.len() == 1))
            {
                let mut path = format!("{rel}.md");
                if let Some(owner) = owners.get(&fold(&path)) {
                    if owner.0 != fold(rel) {
                        return Err(format!("Markdown name collision at {path}. Rename {rel} and retry."));
                    }
                    path = owner.1.clone();
                }
                path
            } else if let Some(owner) = owners.get(base) {
                owner.1.clone()
            } else {
                md_name_for(rel, false)
            };
            result.insert((*rel).clone(), path);
        }
    }
    if result.values().collect::<HashSet<_>>().len() != result.len() {
        return Err("Several originals need the same Markdown name. Rename one and retry.".into());
    }
    if result.values().map(|p| fold(p)).collect::<HashSet<_>>().len() != result.len()
        || result.values().any(|p| stored_paths.values.get(&fold(p)).is_some_and(|s| s != p))
    {
        return Err("Markdown paths differ only by case. Rename one and retry.".into());
    }
    // `x.MD` and `x.MD.md` both keep figures in `x.MD_assets/`: refuse before anything is installed.
    let all: Vec<String> = stored_paths.values().cloned().chain(result.values().cloned()).collect();
    let mut figures = Ordered::default();
    for path in &all {
        let folder = match path.rsplit_once('/') {
            Some((dir, _)) => format!("{dir}/{}_assets", assets_stem(path)),
            None => format!("{}_assets", assets_stem(path)),
        };
        let other = figures.setdefault(fold(&folder), path.clone());
        if fold(&other) != fold(path) {
            return Err(format!("{other} and {path} would share the figure folder {folder}. Rename one of them and retry."));
        }
    }
    let mut unique = Ordered::default();
    for path in &all {
        unique.set(fold(path), path.clone());
    }
    check_nesting(&unique.values().cloned().collect::<Vec<_>>())?;
    Ok(result)
}

// ---------- manifests ----------

fn clean(s: &str) -> String {
    s.replace(['\t', '\n', '\r'], " ")
}

/// `store.manifest_text`: header, then one row per document sorted by `md_path`.
pub fn manifest_text(rows: &BTreeMap<String, Meta>, legacy: bool) -> String {
    let cols = if legacy { &MANIFEST_COLS[..14] } else { &MANIFEST_COLS[..] };
    let mut out = cols.join("\t") + "\n";
    for m in rows.values() {
        let mut fields = vec![
            m.md_path.clone(), m.raw_path.clone(), m.raw_sha256.clone(), m.category.clone(), m.vendor.clone(),
            m.tool.clone(), m.version.clone(), if m.is_latest { "true" } else { "false" }.into(),
            format!("{:.1}", m.priority), clean(&m.docling_version), clean(&m.source_url), clean(&m.source_version),
            clean(&m.title), clean(&m.headings),
        ];
        if !legacy {
            fields.push(m.md_sha256.clone());
        }
        out += &fields.join("\t");
        out.push('\n');
    }
    out
}

/// A "not found" counts only when a listing of the parent agrees (a share can misreport one lookup); a missing
/// parent counts once its own absence is confirmed the same way (`store._confirmed_missing`).
pub fn confirmed_missing(path: &Path) -> io::Result<()> {
    let (Some(parent), Some(name)) = (path.parent(), path.file_name()) else { return Ok(()) };
    match fs::read_dir(parent) {
        Ok(entries) => {
            for e in entries {
                if e?.file_name() == name {
                    return Err(io::Error::other(format!(
                        "{} was reported missing but is listed. Check the storage and retry", path.display())));
                }
            }
            Ok(())
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            if parent.parent().is_some() && confirmed_missing(parent).is_err() {
                // Listed above: misreported, or just created by another writer. Decide on what it holds now.
                if fs::read_dir(parent)?.any(|e| e.is_ok_and(|e| e.file_name() == name)) {
                    return Err(io::Error::other(format!(
                        "{} was reported missing but is listed. Check the storage and retry", path.display())));
                }
            }
            Ok(())
        }
        Err(e) => Err(e),
    }
}

/// `store.read_manifest(confirm=True)` for the version folder `folder` (category/vendor/tool/version below md).
pub fn read_manifest(path: &Path, folder: &str) -> Result<BTreeMap<String, Meta>, String> {
    let bytes = match fs::read(path) {
        Ok(b) => b,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            confirmed_missing(path).map_err(|e| e.to_string())?;
            return Ok(BTreeMap::new());
        }
        Err(e) => return Err(format!("Cannot read {}. Check the storage and retry. {e}", path.display())),
    };
    let invalid = || format!("Invalid manifest {}. Restore it from backup before writing.", path.display());
    let text = String::from_utf8(bytes).map_err(|_| invalid())?;
    let parsed = store::parse_manifest(&text, folder).map_err(|_| invalid())?;
    let rows: BTreeMap<String, Meta> = parsed.into_iter().map(|m| (m.md_path.clone(), m)).collect();
    let legacy = !text.starts_with(&(MANIFEST_COLS.join("\t") + "\n"));
    if manifest_text(&rows, legacy) != text {
        return Err(invalid());
    }
    Ok(rows)
}

/// `store.version_folders`: the visible version folders of a tool, every answer confirmed.
pub fn version_folders(tool: &Path) -> Result<Vec<PathBuf>, String> {
    let entries = match fs::read_dir(tool) {
        Ok(e) => e,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            confirmed_missing(tool).map_err(|e| e.to_string())?;
            return Ok(vec![]);
        }
        Err(e) if e.raw_os_error() == Some(20) => return Ok(vec![]), // ENOTDIR
        Err(e) => return Err(format!("Cannot list {}. Check the storage and retry. {e}", tool.display())),
    };
    let mut out = Vec::new();
    for e in entries {
        let e = e.map_err(|e| format!("Cannot list {}. Check the storage and retry. {e}", tool.display()))?;
        let name = e.file_name();
        if name.to_string_lossy().starts_with('.') {
            continue;
        }
        let path = tool.join(&name);
        match fs::metadata(&path) {
            Ok(m) if m.is_dir() => out.push(path),
            Ok(_) => {}
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                if fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_symlink()) {
                    continue; // a dangling symlink is no version folder
                }
                return Err(format!("{} was listed but then reported missing. Check that the store's storage is \
                                    reachable, then retry the command", path.display()));
            }
            Err(err) => return Err(format!("Cannot read {}. Check the storage and retry. {err}", path.display())),
        }
    }
    out.sort();
    Ok(out)
}

/// `store.contained`: `root/rel`, refusing a path that a link would redirect.
pub fn contained(root: &Path, rel: &str) -> Result<PathBuf, String> {
    let path = root.join(rel);
    let bad = || format!("Invalid destination {}. Remove links and retry.", path.display());
    let base = root.canonicalize().map_err(|_| bad())?;
    let mut cur = base.clone();
    for part in rel.split('/') {
        if part.is_empty() || part == "." || part == ".." {
            return Err(bad());
        }
        cur.push(part);
        if fs::symlink_metadata(&cur).is_ok_and(|m| m.file_type().is_symlink()) {
            return Err(bad());
        }
    }
    Ok(path)
}

/// `store.tool_manifests`: every version's manifest of one tool, by version folder.
pub fn tool_manifests(md: &Path, tool_rel: &str) -> Result<BTreeMap<PathBuf, BTreeMap<String, Meta>>, String> {
    let tool = md.join(tool_rel);
    let mut out = BTreeMap::new();
    for folder in version_folders(&tool)? {
        let name = folder.file_name().unwrap().to_string_lossy().into_owned();
        let path = contained(&tool, &format!("{name}/manifest.tsv"))?;
        out.insert(folder, read_manifest(&path, &format!("{tool_rel}/{name}"))?);
    }
    Ok(out)
}

pub fn tool_rows(md: &Path, tool_rel: &str) -> Result<Vec<Meta>, String> {
    Ok(tool_manifests(md, tool_rel)?.into_values().flat_map(|rows| rows.into_values()).collect())
}

/// `store.version_folder`: the existing spelling of the version, or the normalised new one.
pub fn version_folder(md: &Path, tool_rel: &str, version: &str) -> Result<PathBuf, String> {
    let ver = store::norm_ver(version);
    let tool = md.join(tool_rel);
    let aliases: Vec<String> = version_folders(&tool)?
        .iter()
        .filter_map(|d| d.file_name().map(|n| n.to_string_lossy().into_owned()))
        .filter(|n| n.to_lowercase() == ver.to_lowercase())
        .collect();
    if aliases.len() > 1 {
        return Err("Duplicate version folders differ only by case. Reconcile them before writing.".into());
    }
    contained(&tool, aliases.first().unwrap_or(&ver))
}

// ---------- staged Markdown ----------

pub struct Staged {
    pub title: String,
    pub headings: String,
    /// Invalid UTF-8 was replaced.
    pub replaced: bool,
    pub md_sha256: String,
}

/// `HEADING_RX.match(line.strip())`: `#{1,6}`, whitespace, then text; returns the stripped text.
fn heading(line: &str) -> Option<String> {
    let s = line.trim_matches(py_space);
    let hashes = s.len() - s.trim_start_matches('#').len();
    if hashes == 0 {
        return None;
    }
    // `#{1,6}\s+` backtracks over the hashes, so a run of more than six never matches.
    if hashes > 6 {
        return None;
    }
    let rest = &s[hashes..];
    let text = rest.trim_start_matches(py_space);
    if text.len() == rest.len() || text.is_empty() {
        return None;
    }
    let text = text.trim_matches(py_space);
    (!text.is_empty()).then(|| text.to_owned())
}

/// `store.stage_markdown`: write the document (zstd level 3 with a checksum, or plain), line by line, and collect
/// its title, first ten headings and SHA-256. Invalid UTF-8 is replaced, as Python decodes it.
pub fn stage_markdown(dest: &Path, data: &[u8], rel_name: &str, compress: bool) -> Result<Staged, String> {
    let fail = |e: io::Error| format!("Cannot write {}: {e}", dest.display());
    let file = fs::File::create(dest).map_err(fail)?;
    let mut out: Box<dyn Write> = if compress {
        let mut enc = zstd::stream::Encoder::new(file, 3).map_err(fail)?;
        enc.include_checksum(true).map_err(fail)?;
        Box::new(enc.auto_finish())
    } else {
        Box::new(io::BufWriter::new(file))
    };
    let mut digest = ring::digest::Context::new(&ring::digest::SHA256);
    let mut heads: Vec<String> = Vec::new();
    let mut replaced = false;
    for raw in data.split_inclusive(|&b| b == b'\n') {
        let line = match std::str::from_utf8(raw) {
            Ok(s) => std::borrow::Cow::Borrowed(s),
            Err(_) => {
                replaced = true;
                String::from_utf8_lossy(raw)
            }
        };
        digest.update(line.as_bytes());
        out.write_all(line.as_bytes()).map_err(fail)?;
        // Python reads at most 65536 characters at a time and looks for a heading only in a line's first piece.
        if heads.len() < 10 {
            let first: String = line.chars().take(65536).collect();
            if first.trim_start_matches(py_space).starts_with('#') {
                if let Some(h) = heading(&line) {
                    heads.push(h);
                }
            }
        }
    }
    out.flush().map_err(fail)?;
    drop(out);
    let title = heads.first().map(String::as_str).unwrap_or_else(|| stem(rel_name)).chars().take(120).collect();
    Ok(Staged { title, headings: heads.join(" | "), replaced, md_sha256: store::hex_digest(digest.finish()) })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(md: &str, raw: &str, latest: bool) -> Meta {
        let sha = "a".repeat(64);
        let parts: Vec<&str> = md.split('/').collect();
        Meta {
            md_path: md.into(),
            raw_path: format!("raw/{}/{}/{}/{}-{}/{raw}", parts[0], parts[1], parts[2], parts[3], &sha[..12]),
            raw_sha256: sha,
            category: parts[0].into(),
            vendor: parts[1].into(),
            tool: parts[2].into(),
            version: parts[3].into(),
            is_latest: latest,
            priority: 1.0,
            ..Default::default()
        }
    }

    #[test]
    fn names_follow_python() {
        assert_eq!(md_name_for("a/report.pdf", true), "a/report.md.zst");
        assert_eq!(md_name_for("notes.txt", false), "notes.txt");
        assert_eq!(md_name_for("x.d/noext", false), "x.d/noext.md");
        assert_eq!(ext_lower(".hidden"), "");
        assert_eq!(stem("a/b.tar.gz"), "b.tar");
        let names = |inputs: &[&str], rows: &[Meta]| {
            markdown_names(&inputs.iter().map(|s| s.to_string()).collect::<Vec<_>>(), rows, "1", false)
        };
        let got = names(&["r.pdf", "r.docx", "r.md"], &[]).unwrap();
        assert_eq!(got["r.pdf"], "r.pdf.md");
        assert_eq!(got["r.docx"], "r.docx.md");
        assert_eq!(got["r.md"], "r.md");
        // An old conversion owns report.md: a new Markdown sibling uses report.md.md.
        let old = [row("docs/v/t/v0/report.md.zst", "report.pdf", true)];
        assert_eq!(names(&["report.md"], &old).unwrap()["report.md"], "report.md.md");
        assert_eq!(names(&["report.pdf"], &old).unwrap()["report.pdf"], "report.md");
        assert!(names(&["A.pdf", "a.pdf"], &[]).unwrap_err().contains("differ only by case"));
        assert!(names(&["a.md", "a.md/b.md"], &[]).unwrap_err().contains("as a document and as a folder"));
    }

    #[test]
    fn headings_match_the_python_pattern() {
        assert_eq!(heading("## Title  \n").as_deref(), Some("Title"));
        assert_eq!(heading("#######  x"), None);
        assert_eq!(heading("#x"), None);
        assert_eq!(heading("#  "), None);
        assert_eq!(heading("  #\tTab\x1f"), Some("Tab".into()));
    }
}
