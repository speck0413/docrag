//! `docrag index-build`: the search index writer of `search.py` (`index_store`, `index_folder`) in Rust, for
//! `indexer = "rust"`. It decides whether a version folder's index is fresh, builds `chunks.tsv` and
//! `vectors.f32`, signs `meta.json` and publishes the three files under the store lock (docs/STORE_FORMAT.md).
//!
//! `meta.json` records the builder (`"indexer": "rust"`; absent means Python). An index built by the other
//! builder is stale, so Python and Rust vectors never mix in one store's index (owner decision, 2026-12-15).
//! The chunking must stay identical to `search.py` `chunk_ranges` (AGENTS.md rule 3).
//!
//! The lock files are the Python writer's (`store.Lock`): `md/.ingest.lock` and `<folder>/.docrag-index.lock`,
//! an OS lock on the file (flock on Unix, a byte-range lock covering byte 0 on Windows).
use crate::{search, store};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

/// The index format this writer produces (search.py `INDEX_FORMAT`).
const INDEX_FORMAT: u64 = 2;
/// The value this builder writes as `meta.json` `indexer`.
const BUILDER: &str = "rust";
/// How long to wait for a lock another writer holds (search.py `store.Lock`).
const LOCK_WAIT: Duration = Duration::from_secs(600);

const CHUNK_LINES: usize = 40;
/// Texts embedded per call, as `search.py` flushes them.
const BATCH: usize = 256;

/// Python's `str.isspace`, used by `strip()` and regex `\s` on the Python side.
fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

fn page_marker() -> &'static Regex {
    static RX: OnceLock<Regex> = OnceLock::new();
    RX.get_or_init(|| Regex::new(r"<!--[\s\x1c-\x1f]*page:[\s\x1c-\x1f]*[0-9]+[\s\x1c-\x1f]*-->").unwrap())
}

/// `search.py` `_is_heading`: one to six `#` after leading whitespace, then a space or tab.
fn is_heading(line: &str) -> bool {
    let t = line.trim_start_matches(py_space);
    let n = t.len() - t.trim_start_matches('#').len();
    (1..=6).contains(&n) && t[n..].starts_with([' ', '\t'])
}

/// `search.py` `chunk_ranges`: a new chunk at every heading and after 40 lines; chunks holding only whitespace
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

/// A held writer lock: `store.Lock` in Python. Released when dropped (the OS releases it if the process dies).
struct Lock(fs::File);

impl Drop for Lock {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}

fn lock(path: &Path) -> Result<Lock, String> {
    if path.is_dir() {
        return Err(format!("Legacy lock {}. Stop writers on all hosts before removing the directory.", path.display()));
    }
    let mut file = fs::OpenOptions::new()
        .read(true)
        .append(true)
        .create(true)
        .open(path)
        .map_err(|e| format!("Cannot open the lock {}: {e}. Check the folder's permissions and retry.", path.display()))?;
    let deadline = Instant::now() + LOCK_WAIT;
    loop {
        match file.try_lock() {
            Ok(()) => break,
            Err(fs::TryLockError::WouldBlock) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(100)),
            Err(fs::TryLockError::WouldBlock) => {
                let owner = fs::read(path).map(|b| String::from_utf8_lossy(b.get(1..).unwrap_or_default()).into_owned());
                return Err(format!("Busy lock {} {}. Check the writer and retry.", path.display(), owner.unwrap_or_default()));
            }
            Err(fs::TryLockError::Error(e)) => {
                return Err(format!("Cannot lock {}: {e}. Check the folder's permissions and retry.", path.display()))
            }
        }
    }
    let host = std::env::var("HOSTNAME").or_else(|_| std::env::var("COMPUTERNAME")).unwrap_or_default();
    let time = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64());
    // The owner note a busy-lock message shows, as the Python writer writes it.
    let _ = file.set_len(0).and_then(|()| write!(file, " host={host} pid={} time={time}", std::process::id())).and_then(|()| file.flush());
    Ok(Lock(file))
}

/// `store.check_format`, run under the store lock before the first write.
fn check_format(root: &Path) -> Result<(), String> {
    const FORMAT: &[u8] = b"0.4.0\n";
    let marker = root.join(".docrag-format");
    match fs::read(&marker) {
        Ok(version) if version == FORMAT => Ok(()),
        Ok(_) => Err("Unknown store format. Use a writer matching this store.".into()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => publish(root, ".docrag-format", Source::Bytes(FORMAT)),
        Err(e) => Err(format!("Cannot read {}: {e}. Check storage and retry.", marker.display())),
    }
}

enum Source<'a> {
    Bytes(&'a [u8]),
    File(&'a Path),
}

/// `store.atomic_write`: a synced copy in the same folder, then an atomic rename over `name`.
fn publish(dir: &Path, name: &str, data: Source) -> Result<(), String> {
    let mut token = [0u8; 16];
    ring::rand::SecureRandom::fill(&ring::rand::SystemRandom::new(), &mut token).map_err(|_| "No system randomness. Retry.".to_string())?;
    let tmp = dir.join(format!(".stage-{}", token.iter().map(|b| format!("{b:02x}")).collect::<String>()));
    let written = (|| {
        let mut f = fs::OpenOptions::new().write(true).create_new(true).open(&tmp)?;
        match data {
            Source::Bytes(b) => f.write_all(b)?,
            Source::File(p) => {
                std::io::copy(&mut fs::File::open(p)?, &mut f)?;
            }
        }
        f.sync_all()?;
        fs::rename(&tmp, dir.join(name))
    })();
    if written.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    written.map_err(|e| format!("Cannot write {}: {e}. Check free space and permissions, then retry.", dir.join(name).display()))
}

/// The index folder of a version folder; it must be a real folder, not a link out of the store.
fn index_dir(folder: &Path) -> Result<PathBuf, String> {
    let dir = folder.join(search::INDEX_DIR);
    match fs::symlink_metadata(&dir) {
        Ok(m) if !m.is_dir() => Err(format!("{} is not a folder. Remove it and retry.", dir.display())),
        Ok(_) => Ok(dir),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            fs::create_dir(&dir).map_err(|e| format!("Cannot create {}: {e}. Check permissions and retry.", dir.display()))?;
            Ok(dir)
        }
        Err(e) => Err(format!("Cannot read {}: {e}. Check storage and retry.", dir.display())),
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

/// SHA-256 of each document's decoded text, by store path (search.py `snapshot`).
fn snapshot(root: &Path, rows: &[store::Meta]) -> Result<BTreeMap<String, String>, String> {
    rows.iter().map(|m| Ok((m.md_path.clone(), store::sha256_hex(read(root, m)?.as_bytes())))).collect()
}

/// search.py `_signature` (the one readers check, docs/STORE_FORMAT.md).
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

/// search.py's freshness test, plus the builder: an index the other builder made is stale.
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
    let fail = |e: std::io::Error| format!("Cannot write the index in {}: {e}", out.display());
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

/// search.py `index_folder`: (re)build `folder`'s index if it is missing, stale or built by Python, and publish
/// it under the store lock, `meta.json` last. The caller holds the folder's index lock. Returns whether it was
/// rebuilt.
fn index_folder(root: &Path, folder: &str, embedder: &mut Option<search::Embedder>) -> Result<bool, String> {
    interrupted(root)?;
    let (manifest, rows) = rows(root, folder)?;
    let dir = store::safe_join(root, folder)?;
    if fresh(&dir.join(search::INDEX_DIR), &rows, &snapshot(root, &rows)?) {
        return Ok(false);
    }
    let embedder = match embedder {
        Some(e) => e,
        None => embedder.insert(search::Embedder::load()?),
    };
    let tmp = tempfile::Builder::new()
        .prefix(".index-")
        .tempdir_in(&dir)
        .map_err(|e| format!("Cannot create a folder in {}: {e}. Check permissions and retry.", dir.display()))?;
    let digests = build(root, &rows, embedder, tmp.path())?;
    let (tsv, vectors) = (tmp.path().join("chunks.tsv"), tmp.path().join("vectors.f32"));
    let hash = |p: &Path| file_hash(p).map_err(|e| format!("Cannot read {}: {e}", p.display()));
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
    let _store = lock(&root.join(".ingest.lock"))?;
    let changed = || "Documents changed during indexing. Retry the index command.".to_string();
    interrupted(root).map_err(|_| changed())?;
    let same_manifest = rows_of(root, folder).is_some_and(|now| now == manifest);
    if !same_manifest || snapshot(root, &rows).ok().as_ref() != Some(&digests) {
        return Err(changed());
    }
    let dest = index_dir(&dir)?;
    publish(&dest, ".publishing", Source::Bytes(b""))?;
    publish(&dest, "chunks.tsv", Source::File(&tsv))?;
    publish(&dest, "vectors.f32", Source::File(&vectors))?;
    publish(&dest, "meta.json", Source::Bytes(Value::Object(meta).to_string().as_bytes()))?;
    fs::remove_file(dest.join(".publishing")).map_err(|e| format!("Cannot finish {}: {e}. Retry the index command.", dest.display()))?;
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
            Err(e) => eprintln!("docrag warning: {}", store::scan_warning(e)),
        }
    }
    out
}

/// `docrag index-build --md ROOT [FOLDER...]`: refresh the named version folders' indexes, or every one in the
/// store. Prints `{"rebuilt": [...], "fresh": N}`.
pub fn run(md_root: &Path, only: &[String]) -> Result<(), String> {
    let root = md_root
        .canonicalize()
        .map_err(|e| format!("Cannot open the store {}: {e}. Check --md and retry.", md_root.display()))?;
    {
        let _store = lock(&root.join(".ingest.lock"))?;
        check_format(&root)?;
    }
    let list = if only.is_empty() { folders(&root) } else { only.to_vec() };
    let mut embedder = None;
    let (mut rebuilt, mut fresh) = (Vec::new(), 0);
    for folder in &list {
        let missing = || format!("No manifest.tsv in {folder}. Check the folder and retry.");
        let dir = store::safe_join(&root, folder).map_err(|_| missing())?;
        if folder.split('/').count() != 4 || !dir.join("manifest.tsv").is_file() {
            return Err(missing());
        }
        let _folder = lock(&dir.join(".docrag-index.lock"))?;
        if index_folder(&root, folder, &mut embedder)? {
            rebuilt.push(folder.clone());
        } else {
            fresh += 1;
        }
    }
    println!("{}", json!({ "rebuilt": rebuilt, "fresh": fresh }));
    Ok(())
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
