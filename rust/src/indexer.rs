//! `docrag index`: the search index writer, ported from docrag 0.4's `search.py` (`index_store`, `index_folder`).
//! It decides whether a version folder's index is fresh, builds `chunks.tsv` and `vectors.f32`, signs `meta.json`
//! and publishes the three files under the store lock (docs/STORE_FORMAT.md).
//!
//! `meta.json` records the builder (`"indexer": "rust"`; absent means docrag 0.4's Python indexer). An index 0.4
//! built is stale, so 0.4's and docrag's vectors never mix in one store's index (owner decision, 2026-12-15).
//! The chunking must stay identical to `search.rs` (AGENTS.md rule 3), as 0.4's `chunk_ranges` chunked.
//!
//! The lock files are those docrag 0.4 used: `md/.ingest.lock` and `<folder>/.docrag-index.lock`, taken through
//! `writer::lock` (flock on Unix, byte 0 with LockFileEx on Windows).
use crate::writer::fs::Shown;
use crate::writer::fs::{self as wfs, Data};
use crate::writer::lock::{Lock, WRITER_WAIT};
use crate::{search, store, writer};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

/// The index format this writer produces (0.4's search.py `INDEX_FORMAT`).
const INDEX_FORMAT: u64 = 2;
/// The value this builder writes as `meta.json` `indexer`.
const BUILDER: &str = "rust";

const CHUNK_LINES: usize = 40;
/// Texts embedded per call, as 0.4's `search.py` flushes them.
const BATCH: usize = 256;

/// Python's `str.isspace`, used by `strip()` and regex `\s` on docrag 0.4's Python side.
fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

fn page_marker() -> &'static Regex {
    static RX: OnceLock<Regex> = OnceLock::new();
    RX.get_or_init(|| Regex::new(r"<!--[\s\x1c-\x1f]*page:[\s\x1c-\x1f]*[0-9]+[\s\x1c-\x1f]*-->").unwrap())
}

/// 0.4's `search.py` `_is_heading`: one to six `#` after leading whitespace, then a space or tab.
fn is_heading(line: &str) -> bool {
    let t = line.trim_start_matches(py_space);
    let n = t.len() - t.trim_start_matches('#').len();
    (1..=6).contains(&n) && t[n..].starts_with([' ', '\t'])
}

/// 0.4's `search.py` `chunk_ranges`: a new chunk at every heading and after 40 lines; chunks holding only whitespace
/// and page markers are dropped. 1-based inclusive line ranges.
pub fn chunk_ranges(lines: &[&str]) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut start = 0;
    for (i, line) in lines.iter().enumerate() {
        if i > start && (is_heading(line) || i - start >= CHUNK_LINES) {
            out.push((start, i - 1));
            start = i;
        }
    }
    if start < lines.len() {
        out.push((start, lines.len() - 1));
    }
    out.into_iter()
        .filter(|&(s, e)| lines[s..=e].iter().any(|l| !page_marker().replace_all(l, "").trim_matches(py_space).is_empty()))
        .map(|(s, e)| (s + 1, e + 1))
        .collect()
}

/// Python's `json.dumps(s)`: ASCII only, `\uXXXX` escapes in lowercase hex.
fn py_json_string(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out += "\\\"",
            '\\' => out += "\\\\",
            '\n' => out += "\\n",
            '\r' => out += "\\r",
            '\t' => out += "\\t",
            '\u{8}' => out += "\\b",
            '\u{c}' => out += "\\f",
            ' '..='~' => out.push(c),
            _ => {
                let mut units = [0u16; 2];
                for u in c.encode_utf16(&mut units) {
                    out += &format!("\\u{u:04x}");
                }
            }
        }
    }
    out + "\""
}

/// A held lock on one of docrag 0.4's Python writer's lock files (core's `writer::lock`, the same file and OS lock as
/// `store.Lock`), waiting up to 600 s.
fn lock(path: &Path) -> Result<Lock, String> {
    Lock::acquire(path, WRITER_WAIT).map_err(|e| e.to_string())
}

/// `store.atomic_write`: a synced copy in the same folder, then an atomic rename over `name`.
fn publish(dir: &Path, name: &str, data: Data) -> Result<(), String> {
    let path = dir.join(name);
    wfs::atomic_write(&path, data, "")
        .map_err(|e| format!("Cannot write {}: {e}. Check free space and permissions, then retry.", path.shown()))
}

/// The index folder of a version folder; it must be a real folder, not a link out of the store.
fn index_dir(folder: &Path) -> Result<PathBuf, String> {
    let dir = folder.join(search::INDEX_DIR);
    match fs::symlink_metadata(&dir) {
        Ok(m) if !m.is_dir() => Err(format!("{} is not a folder. Remove it and retry.", dir.shown())),
        Ok(_) => Ok(dir),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            fs::create_dir(&dir).map_err(|e| format!("Cannot create {}: {e}. Check permissions and retry.", dir.shown()))?;
            Ok(dir)
        }
        Err(e) => Err(format!("Cannot read {}: {e}. Check storage and retry.", dir.shown())),
    }
}

fn interrupted(root: &Path) -> Result<(), String> {
    if root.join(".pending.json").try_exists().unwrap_or(true) {
        return Err("Interrupted ingest. Retry the add before indexing.".into());
    }
    Ok(())
}

/// One version folder's manifest, as bytes and as rows sorted by store path.
fn rows(root: &Path, folder: &str) -> Result<(Vec<u8>, Vec<store::Meta>), String> {
    let path = store::safe_join(root, &format!("{folder}/manifest.tsv"))?;
    let text = match fs::read(&path) {
        Ok(t) => t,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Err(format!("No manifest.tsv in {folder}. Check the folder and retry."))
        }
        Err(e) => return Err(format!("Cannot read {folder}/manifest.tsv. {e}")),
    };
    let mut rows = std::str::from_utf8(&text)
        .map_err(|_| "Invalid manifest.")
        .and_then(|t| store::parse_manifest(t, folder))
        .map_err(|e| format!("Cannot read {folder}/manifest.tsv. {e}"))?;
    rows.sort_by(|a, b| a.md_path.cmp(&b.md_path));
    Ok((text, rows))
}

/// A document's decoded text, checked against its manifest row.
fn read(root: &Path, m: &store::Meta) -> Result<String, String> {
    let file = store::document(root, &m.md_path)?;
    Ok(store::checked_markdown(None, &file, &m.md_path, Some(m))?.0)
}

/// SHA-256 of each document's decoded text, by store path (0.4's search.py `snapshot`).
fn snapshot(root: &Path, rows: &[store::Meta]) -> Result<BTreeMap<String, String>, String> {
    rows.iter().map(|m| Ok((m.md_path.clone(), store::sha256_hex(read(root, m)?.as_bytes())))).collect()
}

/// 0.4's search.py `_signature` (the one readers check, docs/STORE_FORMAT.md).
fn signature(rows: &[store::Meta], digests: &BTreeMap<String, String>) -> String {
    let s: String = rows.iter().map(|m| format!("{}\t{}\t{}\t{}\n", m.md_path, m.raw_sha256, m.title, digests[&m.md_path])).collect();
    store::sha256_hex(s.as_bytes())
}

fn legacy_digests(rows: &[store::Meta], digests: &BTreeMap<String, String>) -> Map<String, Value> {
    rows.iter().filter(|m| m.md_sha256.is_empty()).map(|m| (m.md_path.clone(), json!(digests[&m.md_path]))).collect()
}

fn file_hash(path: &Path) -> std::io::Result<String> {
    let mut ctx = ring::digest::Context::new(&ring::digest::SHA256);
    let mut f = fs::File::open(path)?;
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = std::io::Read::read(&mut f, &mut buf)?;
        if n == 0 {
            break;
        }
        ctx.update(&buf[..n]);
    }
    Ok(store::hex_digest(ctx.finish()))
}

fn dimension() -> usize {
    if search::model_name() == "hash" {
        search::HASH_DIM
    } else {
        384
    }
}

/// 0.4's search.py's freshness test, plus the builder: an index the other builder made is stale.
fn fresh(dir: &Path, rows: &[store::Meta], digests: &BTreeMap<String, String>) -> bool {
    let Some(meta) = fs::read(dir.join("meta.json")).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok()) else {
        return false;
    };
    meta["format"] == INDEX_FORMAT
        && meta["model"] == search::model_name()
        && meta.get("indexer").and_then(Value::as_str).unwrap_or("python") == BUILDER
        && meta["signature"] == signature(rows, digests)
        && meta.get("legacy_digests").cloned().unwrap_or_else(|| json!({})) == Value::Object(legacy_digests(rows, digests))
        && !dir.join(".publishing").exists()
        && file_hash(&dir.join("chunks.tsv")).is_ok_and(|h| meta["chunks_sha256"] == h)
        && file_hash(&dir.join("vectors.f32")).is_ok_and(|h| meta["vectors_sha256"] == h)
        && meta["dim"] == dimension()
}

/// Build the chunks and vectors of `rows` into `out`. Returns each document's digest.
fn build(root: &Path, rows: &[store::Meta], embedder: &mut search::Embedder, out: &Path) -> Result<BTreeMap<String, String>, String> {
    let dim = dimension();
    let fail = |e: std::io::Error| format!("Cannot write the index in {}: {e}", out.shown());
    let mut chunks = std::io::BufWriter::new(fs::File::create(out.join("chunks.tsv")).map_err(fail)?);
    let mut vectors = std::io::BufWriter::new(fs::File::create(out.join("vectors.f32")).map_err(fail)?);
    chunks.write_all(b"md_path\tstart\tend\n").map_err(fail)?;
    let mut digests = BTreeMap::new();
    let mut texts: Vec<String> = Vec::new();
    let mut flush = |texts: &mut Vec<String>, vectors: &mut dyn Write| -> Result<(), String> {
        if texts.is_empty() {
            return Ok(());
        }
        let embedded = embedder.embed(texts)?;
        if embedded.len() != texts.len() || embedded.iter().any(|v| v.len() != dim) {
            return Err("Unexpected embedding dimensions. Check the search model and retry.".into());
        }
        for v in embedded {
            for x in v {
                vectors.write_all(&x.to_le_bytes()).map_err(fail)?;
            }
        }
        texts.clear();
        Ok(())
    };
    for m in rows {
        let text = read(root, m)?;
        digests.insert(m.md_path.clone(), store::sha256_hex(text.as_bytes()));
        let lines = store::split_lines(&text);
        let path = if m.md_path.contains(['\r', '\n', '\t']) { py_json_string(&m.md_path) } else { m.md_path.clone() };
        for (start, end) in chunk_ranges(&lines) {
            chunks.write_all(format!("{path}\t{start}\t{end}\n").as_bytes()).map_err(fail)?;
            texts.push(format!("{}\n{}", m.title, lines[start - 1..end].join("\n")));
            if texts.len() == BATCH {
                flush(&mut texts, &mut vectors)?;
            }
        }
    }
    flush(&mut texts, &mut vectors)?;
    chunks.into_inner().map_err(|e| fail(e.into_error()))?.sync_all().map_err(fail)?;
    vectors.into_inner().map_err(|e| fail(e.into_error()))?.sync_all().map_err(fail)?;
    Ok(digests)
}

/// Why a folder was not indexed.
enum Stop {
    /// A fault of this folder: the other folders can still be indexed.
    Folder(String),
    /// Every folder would fail alike: no search model, a store waiting for recovery or held by another writer.
    Store(String),
}

impl From<String> for Stop {
    fn from(e: String) -> Self {
        Stop::Folder(e)
    }
}

/// 0.4's search.py `index_folder`: (re)build `folder`'s index if it is missing, stale or built by 0.4, and publish
/// it under the store lock, `meta.json` last. The caller holds the folder's index lock. Returns whether it was
/// rebuilt.
fn index_folder(root: &Path, folder: &str, embedder: &mut Option<search::Embedder>) -> Result<bool, Stop> {
    interrupted(root).map_err(Stop::Store)?;
    let (manifest, rows) = rows(root, folder)?;
    let dir = store::safe_join(root, folder)?;
    if fresh(&dir.join(search::INDEX_DIR), &rows, &snapshot(root, &rows)?) {
        return Ok(false);
    }
    let embedder = match embedder {
        Some(e) => e,
        None => embedder.insert(search::Embedder::load().map_err(Stop::Store)?),
    };
    let tmp = tempfile::Builder::new()
        .prefix(".index-")
        .tempdir_in(&dir)
        .map_err(|e| format!("Cannot create a folder in {}: {e}. Check permissions and retry.", dir.shown()))?;
    let digests = build(root, &rows, embedder, tmp.path())?;
    let (tsv, vectors) = (tmp.path().join("chunks.tsv"), tmp.path().join("vectors.f32"));
    let hash = |p: &Path| file_hash(p).map_err(|e| format!("Cannot read {}: {e}", p.shown()));
    let mut meta = Map::new();
    meta.insert("format".into(), json!(INDEX_FORMAT));
    meta.insert("dim".into(), json!(dimension()));
    meta.insert("model".into(), json!(search::model_name()));
    meta.insert("signature".into(), json!(signature(&rows, &digests)));
    meta.insert("chunks_sha256".into(), json!(hash(&tsv)?));
    meta.insert("vectors_sha256".into(), json!(hash(&vectors)?));
    let legacy = legacy_digests(&rows, &digests);
    if !legacy.is_empty() {
        meta.insert("legacy_digests".into(), Value::Object(legacy));
    }
    meta.insert("indexer".into(), json!(BUILDER));
    let _store = lock(&root.join(".ingest.lock")).map_err(Stop::Store)?;
    let changed = || "Documents changed during indexing. Retry the index command.".to_string();
    interrupted(root).map_err(|_| changed())?;
    let same_manifest = rows_of(root, folder).is_some_and(|now| now == manifest);
    if !same_manifest || snapshot(root, &rows).ok().as_ref() != Some(&digests) {
        return Err(changed().into());
    }
    let dest = index_dir(&dir)?;
    publish(&dest, ".publishing", Data::Bytes(b""))?;
    publish(&dest, "chunks.tsv", Data::File(&tsv))?;
    publish(&dest, "vectors.f32", Data::File(&vectors))?;
    publish(&dest, "meta.json", Data::Bytes(Value::Object(meta).to_string().as_bytes()))?;
    fs::remove_file(dest.join(".publishing")).map_err(|e| format!("Cannot finish {}: {e}. Retry the index command.", dest.shown()))?;
    Ok(true)
}

/// The manifest bytes now, for the recheck under the store lock.
fn rows_of(root: &Path, folder: &str) -> Option<Vec<u8>> {
    rows(root, folder).ok().map(|(text, _)| text)
}

/// Version folders (`category/vendor/tool/version` holding a manifest) of the store, in name order.
fn folders(root: &Path) -> Vec<String> {
    let mut out = Vec::new();
    for entry in store::walk(root) {
        match entry {
            Ok(e) if e.depth() == 4 && e.file_type().is_dir() && e.path().join("manifest.tsv").is_file() => {
                out.extend(store::rel_of(root, e.path()))
            }
            Ok(_) => {}
            // As 0.4's search.py `index_store` warns: the writer's prefix and Python's text of the error.
            Err(e) => eprintln!("docrag warning: Store scan incomplete. Check permissions and retry. {}", os_error_text(&e)),
        }
    }
    out
}

/// `str(OSError)` for an unreadable folder, as Python prints the error `os.walk` hands to `onerror`:
/// `[Errno 13] Permission denied: '/store/md/docs'`.
fn os_error_text(e: &walkdir::Error) -> String {
    match e.io_error() {
        Some(io) => wfs::py_os_error(io, e.path()),
        None => e.to_string(),
    }
}

/// Refresh the named version folders' indexes (every one when `only` is empty); returns the rebuilt folders and
/// the number found fresh. The writer calls this after an add (0.4's search.py `refresh_folder`). A folder that
/// fails (a damaged document, say) does not keep the others from their index: the error, given after them all, names
/// each failed folder. (0.4 stopped at the first, which left the rest of the store without search.)
pub fn refresh(md_root: &Path, only: &[String]) -> Result<(Vec<String>, usize), String> {
    let root = md_root
        .canonicalize()
        .map_err(|e| format!("Cannot open the store {}: {e}. Check --md and retry.", md_root.shown()))?;
    {
        let _store = lock(&root.join(".ingest.lock"))?;
        // As 0.4's search.py `index_store`: `store.check_format` writes the marker on a store that has none.
        writer::check_format(&root).map_err(|e| e.to_string())?;
    }
    let list = if only.is_empty() { folders(&root) } else { only.to_vec() };
    let mut embedder = None;
    let (mut rebuilt, mut fresh, mut failed) = (Vec::new(), 0, Vec::new());
    let mut one = |folder: &str| -> Result<bool, Stop> {
        let missing = || format!("No manifest.tsv in {folder}. Check the folder and retry.");
        let dir = store::safe_join(&root, folder).map_err(|_| missing())?;
        if folder.split('/').count() != 4 || !dir.join("manifest.tsv").is_file() {
            return Err(missing().into());
        }
        let _folder = lock(&dir.join(".docrag-index.lock"))?;
        index_folder(&root, folder, &mut embedder)
    };
    for folder in &list {
        match one(folder) {
            Ok(true) => rebuilt.push(folder.clone()),
            Ok(false) => fresh += 1,
            Err(Stop::Folder(e)) => failed.push((folder, e)),
            Err(Stop::Store(e)) => return Err(e),
        }
    }
    match &failed[..] {
        [] => Ok((rebuilt, fresh)),
        [(_, only)] if list.len() == 1 => Err(only.clone()),
        _ => {
            let each: Vec<String> = failed.iter().map(|(folder, e)| format!("{folder}: {e}")).collect();
            Err(format!("Could not index {} of {} folders; the others are up to date. Fix these and run docrag index \
                         again. {}", failed.len(), list.len(), each.join(" | ")))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn chunks_match_search_py() {
        let text = "# A\nx\n<!-- page: 2 -->\n\n## B\n<!--page:3-->\n \n#nope\n";
        assert_eq!(chunk_ranges(&store::split_lines(text)), vec![(1, 4), (5, 8)]);
        let mut long: Vec<String> = (0..85).map(|i| format!("line {i}")).collect();
        long.extend(["<!-- page: 2 -->".into(), "\u{a0}".into()]);
        let long: Vec<&str> = long.iter().map(String::as_str).collect();
        assert_eq!(chunk_ranges(&long[..40]), vec![(1, 40)]);
        assert_eq!(chunk_ranges(&long), vec![(1, 40), (41, 80), (81, 87)]);
        let tail: Vec<&str> = long[..40].iter().chain(&long[85..]).copied().collect();
        assert_eq!(chunk_ranges(&tail), vec![(1, 40)]); // a chunk of only a page marker and space is dropped
        assert!(is_heading("\u{1f}  ### x") && !is_heading("####### x") && !is_heading("#x"));
    }

    #[test]
    fn json_strings_match_python() {
        assert_eq!(py_json_string("a\tb\u{e9}\u{1f600}\"\\\u{1}"), r#""a\tb\u00e9\ud83d\ude00\"\\\u0001""#);
    }
}
