//! Where a document goes and what its manifest row says: the naming and staging rules of 0.4's `store.py`
//! (`md_name_for`, `markdown_names`, `source_name`, `version_folder`, `stage_markdown`), ported to Rust for the
//! writer. Manifest rows themselves are `rows.rs` (core). The rules are the contract in
//! docs/STORE_FORMAT.md; Python and Rust must agree byte for byte, which `tests/test_writer_publish_rust.py`
//! checks.

use super::rows::{self, Row as Meta};
use super::{fs as wfs, Result as WResult};
use crate::store::{self, nfc};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};

/// Python's `str.isspace`, which `strip`, `split` and the regex `\s` use (Rust's `char::is_whitespace` leaves
/// out U+001C to U+001F).
pub fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python's `str.casefold`, as the store compares names, and one form for each accented name (0.4 told NFC from NFD).
pub fn fold(s: &str) -> String {
    unicase::UniCase::new(nfc(s)).to_folded_case()
}

/// The name a category, vendor, tool or version folder below `parent` has or gets: an existing folder in either
/// Unicode form, else NFC. A version folder is found in any case, as `version_folder` finds it.
fn stored_folder(parent: &Path, name: &str, any_case: bool) -> WResult<String> {
    if name.is_ascii() || !store::component(name) {
        return Ok(name.to_owned());
    }
    let key = |s: &str| if any_case { nfc(s).to_lowercase() } else { nfc(s).into_owned() };
    let mut found = Vec::new();
    match wfs::os::read_dir(parent) {
        Ok(entries) => {
            for entry in entries {
                let entry = entry?.file_name().to_string_lossy().into_owned();
                if key(&entry) == key(name) {
                    found.push(entry);
                }
            }
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => wfs::confirmed_missing(parent, e)?,
        Err(e) => return Err(e.into()),
    }
    // An older store can hold both forms: the one asked for, then.
    Ok(found.iter().find(|f| *f == name).or(found.first()).cloned().unwrap_or_else(|| nfc(name).into_owned()))
}

/// Category, vendor and tool as this store spells them.
pub fn stored_scope(md: &Path, category: &str, vendor: &str, tool: &str) -> WResult<[String; 3]> {
    let category = stored_folder(md, category, false)?;
    let vendor = stored_folder(&md.join(&category), vendor, false)?;
    let tool = stored_folder(&md.join(&category).join(&vendor), tool, false)?;
    Ok([category, vendor, tool])
}

/// A version of that tool as this store spells it.
pub fn stored_version(tool: &Path, version: &str) -> WResult<String> {
    if version.is_ascii() || !store::component(version) { Ok(version.to_owned()) } else { stored_folder(tool, &store::norm_ver(version), true) }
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

/// `store.markdown_names`: the uncompressed Markdown path for each source name (in NFC), respecting earlier versions.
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
        let stored = source_name(m);
        let rel = nfc(&stored).into_owned();
        let path = below_version(&m.md_path);
        let path = path.strip_suffix(".zst").unwrap_or(path).to_owned();
        if m.version.to_lowercase() == target {
            if folded.contains(&fold(&rel)) && !names.contains(&rel) {
                return Err("The source path differs only by case. Use its stored spelling.".into());
            }
            if stored == rel || !existing.contains_key(&rel) {
                existing.insert(rel.clone(), path.clone()); // an older store can hold both forms: NFC first
            }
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
            // Earlier versions lend their spelling in NFC; within this version the stored name stays.
            let path = nfc(&path).into_owned();
            let path = stored_paths.values.get(&fold(&path)).filter(|s| nfc(s) == path).cloned().unwrap_or(path);
            result.insert((*rel).clone(), path);
        }
    }
    if result.values().collect::<HashSet<_>>().len() != result.len() {
        return Err("Several originals need the same Markdown name. Rename one and retry.".into());
    }
    if result.values().map(|p| fold(p)).collect::<HashSet<_>>().len() != result.len()
        || result.values().any(|p| stored_paths.values.get(&fold(p)).is_some_and(|s| nfc(s) != nfc(p)))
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

/// `store.version_folder`: the existing spelling of the version under `tool`, or the normalised new one. Call
/// under the writer lock.
pub fn version_folder(tool: &Path, version: &str) -> WResult<PathBuf> {
    let ver = store::norm_ver(version);
    let aliases: Vec<String> = rows::version_folders(tool)?
        .iter()
        .filter_map(|d| d.file_name().map(|n| n.to_string_lossy().into_owned()))
        .filter(|n| n.to_lowercase() == ver.to_lowercase())
        .collect();
    if aliases.len() > 1 {
        return super::invalid("Duplicate version folders differ only by case. Reconcile them before writing.");
    }
    wfs::contained(tool, aliases.first().unwrap_or(&ver))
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

/// How much of a line `stage_markdown` holds at once: 4 bytes for each of the 65,536 characters Python reads at a
/// time, so a piece always holds the start of a line that Python looks at for a heading.
const PIECE: usize = 4 * 65536;

/// How many bytes at the end of `piece` begin a UTF-8 character that the next piece completes.
fn split_char(piece: &[u8]) -> usize {
    for back in 1..=piece.len().min(3) {
        let b = piece[piece.len() - back];
        if b & 0xC0 != 0x80 {
            let need = match b {
                0xC2..=0xDF => 2,
                0xE0..=0xEF => 3,
                0xF0..=0xF4 => 4,
                _ => 1,
            };
            return if need > back { back } else { 0 };
        }
    }
    0
}

/// `store.stage_markdown`: write the document (zstd level 3 with a checksum, or plain), streaming it in pieces of at
/// most `PIECE` bytes, and collect its title, first ten headings and SHA-256. Invalid UTF-8 is replaced, as Python
/// decodes it. Only a heading line is held whole, as Python holds it. Errors are Python's: opening `dest` names
/// it, a failed read or write names no file. The file is synced: the journal that names it must never outlive it.
pub fn stage_markdown(dest: &Path, data: &mut dyn io::BufRead, rel_name: &str, compress: bool) -> io::Result<Staged> {
    let file = super::fs::os::create(dest)?;
    // Never flushed before the end: a flush would close a zstd block early, and Python's frame has none.
    enum Out {
        Zstd(zstd::stream::Encoder<'static, fs::File>),
        Plain(io::BufWriter<fs::File>),
    }
    let mut out = if compress {
        let mut enc = zstd::stream::Encoder::new(file, 3)?;
        enc.include_checksum(true)?;
        Out::Zstd(enc)
    } else {
        Out::Plain(io::BufWriter::new(file))
    };
    let mut digest = ring::digest::Context::new(&ring::digest::SHA256);
    let mut heads: Vec<String> = Vec::new();
    let mut replaced = false;
    let mut emit = |raw: &[u8], out: &mut Out| -> io::Result<String> {
        let text = match std::str::from_utf8(raw) {
            Ok(s) => s.to_owned(),
            Err(_) => {
                replaced = true;
                String::from_utf8_lossy(raw).into_owned()
            }
        };
        digest.update(text.as_bytes());
        match out {
            Out::Zstd(w) => w.write_all(text.as_bytes()),
            Out::Plain(w) => w.write_all(text.as_bytes()),
        }
        ?;
        Ok(text)
    };
    let mut start = true;
    let mut at_top = true;
    let mut carry: Vec<u8> = Vec::new();
    loop {
        let mut piece = std::mem::take(&mut carry);
        let room = PIECE - piece.len();
        let got = io::Read::take(&mut *data, room as u64).read_until(b'\n', &mut piece)?;
        if piece.is_empty() {
            break;
        }
        let whole = piece.ends_with(b"\n");
        if !whole && got == room {
            carry = piece.split_off(piece.len() - split_char(&piece));
        }
        let text = emit(&piece, &mut out)?;
        // Python reads at most 65536 characters at a time and looks for a heading only in a line's first piece.
        // A byte order mark (Windows editors write one) is not part of the first line's text.
        let text = match text.strip_prefix('\u{feff}') {
            Some(rest) if at_top => rest.to_owned(),
            _ => text,
        };
        at_top = false;
        let first: String = text.chars().take(65536).collect();
        if start && heads.len() < 10 && first.trim_start_matches(py_space).starts_with('#') {
            let mut line = text;
            if !whole {
                let mut rest = std::mem::take(&mut carry);
                data.read_until(b'\n', &mut rest)?;
                line += &emit(&rest, &mut out)?;
            }
            if let Some(h) = heading(&line) {
                heads.push(h);
            }
            start = true;
        } else {
            start = whole;
        }
    }
    match out {
        Out::Zstd(w) => w.finish().map(drop),
        Out::Plain(mut w) => w.flush(),
    }
    ?;
    wfs::sync_file(dest)?;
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
            docling_version: String::new(),
            source_url: String::new(),
            source_version: String::new(),
            title: String::new(),
            headings: String::new(),
            md_sha256: String::new(),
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
    fn a_byte_order_mark_hides_no_heading() {
        let tmp = tempfile::tempdir().unwrap();
        let dest = tmp.path().join("doc");
        let text = "\u{feff}# Real Title\nx\n\u{feff}# Not a heading\n";
        let staged = stage_markdown(&dest, &mut text.as_bytes(), "a.md", false).unwrap();
        assert_eq!((staged.title.as_str(), staged.headings.as_str()), ("Real Title", "Real Title"));
        assert_eq!(fs::read(&dest).unwrap(), text.as_bytes()); // stored as given
        assert_eq!(staged.md_sha256, wfs::sha256_hex(text.as_bytes()));
        assert_eq!(wfs::synced::take(), [dest]);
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
