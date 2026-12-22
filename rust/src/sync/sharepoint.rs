//! SharePoint as an ingest source (port of 0.4's `sharepoint.py`; runs only on the uploader machine).
//!
//! 8a  OneDrive-synced folder: ingest files that have been stable for N minutes; a new hash is a new version.
//! 8b  Microsoft Graph pull: delegated device-code sign-in (Sites.Selected), version-history backfill, and a
//!     delta token so later runs only see what changed. Subfolders are kept as subfolders of the version folder.
//!
//! A failed request is reported for that file (or fails the run for the share itself) and the delta checkpoint is
//! kept, so the next run goes over everything after it again. A revision the store already holds is not downloaded
//! again ([`stored`]).

use crate::writer::fs::Shown;
use super::graph::{graph_base, graph_download, lone_surrogate, Session};
use crate::writer::unpack::py_ascii_chars;
use super::{fold, locked, py_dumps, quote, IngestError, IngestFile, SyncOpts};
use crate::writer::publish::{SyncBatch, BATCH_CHANGED};
use crate::store::{self, Meta};
use base64::Engine as _;
use serde_json::{json, Map, Value};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

fn ext_ok(name: &str) -> bool {
    let base = name.rsplit('/').next().unwrap_or(name);
    !base.starts_with("~$") && store::INGEST_EXTS.contains(&super::ext_lower(name).as_str())
}

/// `VER_IN_NAME_RX` of 0.4's `sharepoint.py`: `v2.1` or `rev-B` after a start, `_`, `-` or a space, and before
/// `_`, `-`, a space, `.` or the end.
pub fn version_in_name(stem: &str) -> Option<String> {
    let chars: Vec<char> = stem.chars().collect();
    let sep = |c: char| c == '_' || c == '-' || c.is_whitespace();
    let ends = |at: usize| at == chars.len() || sep(chars[at]) || chars[at] == '.';
    for start in 0..chars.len() {
        if start > 0 && !sep(chars[start - 1]) {
            continue;
        }
        let rest = &chars[start..];
        let lower: Vec<char> = rest.iter().take(3).map(|c| c.to_ascii_lowercase()).collect();
        if lower.first() == Some(&'v') {
            // v\d+(?:\.\d+)*, backing off to an earlier group when the full run is not followed by a separator.
            let mut i = 1;
            let mut cuts = Vec::new();
            while i < rest.len() && rest[i].is_numeric() {
                i += 1;
            }
            if i > 1 {
                cuts.push(i);
                while i + 1 < rest.len() && rest[i] == '.' && rest[i + 1].is_numeric() {
                    i += 1;
                    while i < rest.len() && rest[i].is_numeric() {
                        i += 1;
                    }
                    cuts.push(i);
                }
                if let Some(&end) = cuts.iter().rev().find(|&&end| ends(start + end)) {
                    return Some(rest[..end].iter().collect());
                }
            }
        }
        if lower == ['r', 'e', 'v'] {
            let mut i = 3;
            if i < rest.len() && (rest[i] == '_' || rest[i] == '-') {
                i += 1;
            }
            let from = i;
            while i < rest.len() && rest[i].is_ascii_alphanumeric() {
                i += 1;
            }
            if i > from && ends(start + i) {
                return Some(rest[..i].iter().collect());
            }
        }
    }
    None
}

/// `v<YYYYMMDD-HHMM>` in UTC for a modification time in seconds.
fn utc_label(mtime: f64) -> String {
    let secs = mtime.floor() as i64;
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!("v{year:04}{month:02}{day:02}-{:02}{:02}", rem / 3600, rem % 3600 / 60)
}

/// Version from the file name (v2.1, rev-B) if it has one, else the modified time (UTC, to the minute).
pub fn version_label(name: &str, mtime: f64) -> String {
    let stem = Path::new(name).file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    version_in_name(&stem).unwrap_or_else(|| utc_label(mtime))
}

fn file_hash(path: &Path) -> Result<String, String> {
    hash_file(path, |_| ())
}

/// The file's SHA-256; `also` sees the same bytes.
fn hash_file(path: &Path, mut also: impl FnMut(&[u8])) -> Result<String, String> {
    let mut f = fs::File::open(path).map_err(|e| format!("Cannot read {}. {e}", path.shown()))?;
    let mut ctx = ring::digest::Context::new(&ring::digest::SHA256);
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = std::io::Read::read(&mut f, &mut buf).map_err(|e| format!("Cannot read {}. {e}", path.shown()))?;
        if n == 0 {
            break;
        }
        ctx.update(&buf[..n]);
        also(&buf[..n]);
    }
    Ok(store::hex_digest(ctx.finish()))
}

/// `Path.resolve()` for a path that may not exist yet.
fn resolve(path: &Path) -> PathBuf {
    let absolute = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let mut existing = absolute.as_path();
    let mut rest = Vec::new();
    while !existing.exists() {
        match (existing.parent(), existing.file_name()) {
            (Some(parent), Some(name)) => {
                rest.push(name.to_os_string());
                existing = parent;
            }
            _ => return absolute,
        }
    }
    let mut out = plain(fs::canonicalize(existing).unwrap_or_else(|_| existing.to_path_buf()));
    out.extend(rest.iter().rev());
    out
}

/// Without Windows' verbatim prefix, as Python prints a resolved path.
fn plain(path: PathBuf) -> PathBuf {
    let s = path.to_string_lossy();
    if let Some(unc) = s.strip_prefix(r"\\?\UNC\") {
        return PathBuf::from(format!(r"\\{unc}"));
    }
    match s.strip_prefix(r"\\?\") {
        Some(local) => PathBuf::from(local),
        None => path,
    }
}

/// `Path.as_uri()` of an absolute path.
fn file_uri(path: &Path) -> String {
    let s = path.to_string_lossy().replace('\\', "/");
    if s.starts_with('/') {
        format!("file://{}", quote(&s, "/"))
    } else {
        format!("file:///{}", quote(&s, "/:"))
    }
}

fn check_input_folder(folder: &Path, o: &SyncOpts) -> Result<(), String> {
    let source = resolve(folder);
    for root in [&o.md, &o.raw, &o.archive] {
        let root = resolve(root);
        if root.starts_with(&source) {
            return Err(format!("Store folder {} is inside the input tree. Move the store outside the input folder and retry.", root.shown()));
        }
    }
    Ok(())
}

/// Files under `root` in name order, skipping dot entries and links; unreadable folders become errors.
fn walk_files(root: &Path, dir: &Path, errors: &mut Vec<String>, out: &mut Vec<(Result<String, String>, PathBuf)>) {
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(_) => {
            errors.push(format!("Cannot scan {}. Check folder access and retry.", dir.shown()));
            return;
        }
    };
    let mut listed: Vec<(std::ffi::OsString, fs::DirEntry)> = entries.flatten().map(|e| (e.file_name(), e)).collect();
    listed.sort_by(|a, b| a.0.as_encoded_bytes().cmp(b.0.as_encoded_bytes()));
    let mut folders = Vec::new();
    for (name, entry) in listed {
        if name.as_encoded_bytes().starts_with(b".") {
            continue;
        }
        let path = entry.path();
        match entry.file_type() {
            Ok(t) if t.is_symlink() => {}
            Ok(t) if t.is_dir() => folders.push(path),
            Ok(_) => {
                let rel = path.strip_prefix(root).unwrap_or(&path);
                let rel = match rel.to_str() {
                    Some(s) => Ok(s.replace('\\', "/")),
                    None => Err(format!("The name {:?} is not valid UTF-8. Rename it and retry.", rel.to_string_lossy())),
                };
                out.push((rel, path));
            }
            Err(_) => errors.push(format!("Cannot scan {}. Check folder access and retry.", path.shown())),
        }
    }
    for folder in folders {
        walk_files(root, &folder, errors, out);
    }
}

fn ext_of_path(rel: &Result<String, String>, path: &Path) -> bool {
    match rel {
        Ok(rel) => ext_ok(rel),
        Err(_) => path.file_name().map(|n| ext_ok(&n.to_string_lossy())).unwrap_or(false),
    }
}

/// Figure names (`fig_NNN.png`) the Markdown links in `folder`.
fn linked_figures(text: &str, folder: &str) -> BTreeSet<String> {
    static LINK: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let rx = LINK.get_or_init(|| regex::Regex::new(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?").unwrap());
    rx.captures_iter(text)
        .filter_map(|c| {
            let target = percent_decode(&c[1]).ok()?;
            let (dir, name) = target.rsplit_once('/')?;
            let digits = name.strip_prefix("fig_")?.strip_suffix(".png")?;
            (dir == folder && digits.len() >= 3 && digits.bytes().all(|b| b.is_ascii_digit())).then(|| name.to_string())
        })
        .collect()
}

/// `urllib.parse.unquote(s, errors="strict")`: malformed escapes stay as they are, invalid UTF-8 is an error.
fn percent_decode(s: &str) -> Result<String, ()> {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            if let (Some(h), Some(l)) = ((b[i + 1] as char).to_digit(16), (b[i + 2] as char).to_digit(16)) {
                out.push((h * 16 + l) as u8);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8(out).map_err(|_| ())
}

fn decompressed(path: &Path) -> Option<Vec<u8>> {
    let data = fs::read(path).ok()?;
    if path.extension().is_some_and(|e| e == "zst") {
        zstd::stream::decode_all(&data[..]).ok()
    } else {
        Some(data)
    }
}

/// Port of `store.readable_markdown`: the stored Markdown is complete, matches its checksum, and its figures exist.
fn readable_markdown(path: &Path, row: &Meta) -> bool {
    if !path.is_file() {
        return false;
    }
    let zst = path.extension().is_some_and(|e| e == "zst");
    let plain_sum = path.with_file_name(format!(".plain-{}.sha256", store::sha256_hex(row.md_path.as_bytes())));
    let Some(data) = decompressed(path) else { return false };
    let digest = store::sha256_hex(&data);
    let matches = |retry: bool| {
        if !row.md_sha256.is_empty() && row.md_sha256 != digest {
            return false;
        }
        if !zst {
            match fs::read(&plain_sum) {
                Ok(sum) => return sum == digest.as_bytes(),
                Err(_) if retry && row.md_sha256.is_empty() => return row.docling_version.is_empty() && digest == row.raw_sha256,
                Err(_) => {}
            }
        }
        true
    };
    if row.docling_version.is_empty() {
        return matches(true);
    }
    if !matches(false) || (row.md_sha256.is_empty() && !zst && !plain_sum.is_file()) {
        return false;
    }
    let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let assets = format!("{}_assets", crate::export::assets_stem(&name));
    let dir = path.with_file_name(&assets);
    let text = String::from_utf8_lossy(&data);
    linked_figures(&text, &assets).iter().all(|figure| {
        let png = dir.join(figure);
        !dir.is_symlink() && !png.is_symlink() && fs::read(&png).is_ok_and(|b| store::complete_png(&b))
    })
}

fn mtime(meta: &fs::Metadata) -> f64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or_default()
}

fn push(out: &mut Value, key: &str, v: Value) {
    out[key].as_array_mut().expect("report list").push(v);
}

fn finish(out: &mut Value, o: &SyncOpts, touched: &[Value]) -> Result<(), String> {
    // A signal during the sync or its index refresh ends it without a report, as docrag 0.4's KeyboardInterrupt.
    if crate::writer::stop::stopping() {
        return Err(super::INTERRUPTED.into());
    }
    let warnings = super::refresh_index(o, &mut touched.to_vec())?;
    if crate::writer::stop::stopping() {
        return Err(super::INTERRUPTED.into());
    }
    if !warnings.is_empty() {
        out["warnings"] = json!(warnings);
    }
    Ok(())
}

/// 8a. Mark the synced library "Always keep on this device", or ingest reads placeholder files.
pub fn sync_onedrive_folder(sync_dir: &Path, o: &SyncOpts, debounce_minutes: f64, source_url_base: &str, now: Option<f64>) -> Result<Value, String> {
    if !sync_dir.is_dir() {
        return Err(format!("OneDrive folder not found at {}. Check the synced folder and retry.", sync_dir.shown()));
    }
    check_input_folder(sync_dir, o)?;
    super::prepare(o)?;
    let now = now.unwrap_or_else(|| {
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_secs_f64()
    });
    super::retry_sync(|| onedrive_once(sync_dir, o, debounce_minutes, source_url_base, now))
}

fn onedrive_once(sync_dir: &Path, o: &SyncOpts, debounce_minutes: f64, source_url_base: &str, now: f64) -> Result<Value, String> {
    let mut out = json!({"ingested": [], "unchanged": 0, "waiting": [], "placeholders": [], "errors": [], "conflicts": []});
    let mut errors = Vec::new();
    let mut found = Vec::new();
    walk_files(sync_dir, sync_dir, &mut errors, &mut found);
    for e in errors {
        push(&mut out, "errors", json!(e));
    }
    let mut order: Vec<String> = Vec::new();
    let mut paths: HashMap<String, Option<PathBuf>> = HashMap::new();
    for (rel, path) in found {
        if !ext_of_path(&rel, &path) {
            continue;
        }
        let rel = match rel.and_then(|r| store::clean_rel_name(&r)) {
            Ok(rel) => store::nfc(&rel).into_owned(),
            Err(e) => {
                push(&mut out, "errors", json!(e));
                continue;
            }
        };
        match paths.entry(rel) {
            std::collections::hash_map::Entry::Occupied(mut slot) => {
                push(&mut out, "errors", json!(format!("Several files map to {}. Rename one and retry.", slot.key())));
                slot.insert(None);
            }
            std::collections::hash_map::Entry::Vacant(slot) => {
                order.push(slot.key().clone());
                slot.insert(Some(path));
            }
        }
    }
    let batch = super::batch(o)?;
    let rows = locked(o, || super::tool_rows(&o.md, &o.category, &o.vendor, &o.tool))?;
    let known: HashMap<(String, String), &Meta> =
        rows.iter().filter(|m| m.is_latest).map(|m| ((store::logical_key(m), m.source_url.clone()), m)).collect();
    let versions: HashSet<(String, String)> = rows.iter().map(|m| (store::logical_key(m), m.version.clone())).collect();
    let live: Vec<&String> = order.iter().filter(|r| paths[*r].is_some()).collect();
    let names = super::markdown_names(live.iter().map(|s| s.as_str()), &rows, "")?;
    let mut touched = Vec::new();
    super::with_batches(batch, |batch| {
        for rel in live {
            let p = paths[rel].as_ref().unwrap();
            let result = (|| -> Result<Option<Value>, IngestError> {
                let failed = IngestError::Failed;
                let st = fs::metadata(p).map_err(|e| failed(format!("Cannot read {}. {e}", p.shown())))?;
                if st.len() == 0 {
                    push(&mut out, "placeholders", json!(rel));
                    return Ok(None);
                }
                if now - mtime(&st) < debounce_minutes * 60.0 {
                    push(&mut out, "waiting", json!(rel));
                    return Ok(None);
                }
                let url = if source_url_base.is_empty() {
                    file_uri(&resolve(p))
                } else {
                    // The file's address has its name as it is on the disk, not the stored NFC form.
                    let given = p.strip_prefix(sync_dir).map_or_else(|_| rel.clone(), |r| r.to_string_lossy().replace('\\', "/"));
                    format!("{}/{}", source_url_base.trim_end_matches('/'), quote(&given, "/"))
                };
                let key = format!("{}\t{}\t{}\t{}", o.category, o.vendor, o.tool, fold(&names[rel]));
                let current = known.get(&(key.clone(), url.clone())).copied();
                let digest = match current {
                    Some(_) => Some(file_hash(p).map_err(failed)?),
                    None => None,
                };
                let same = current.filter(|m| digest.as_deref() == Some(m.raw_sha256.as_str()));
                if let Some(m) = same {
                    let original = o.raw.join(&m.raw_path[4..]);
                    if original.is_file()
                        && file_hash(&original).ok().as_deref() == Some(m.raw_sha256.as_str())
                        && readable_markdown(&o.md.join(&m.md_path), m)
                    {
                        if o.index {
                            touched.push(json!({"path": m.md_path}));
                        }
                        out["unchanged"] = json!(out["unchanged"].as_u64().unwrap_or(0) + 1);
                        return Ok(None);
                    }
                }
                let name = p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
                let mut ver = match same {
                    Some(m) => m.version.clone(),
                    None => version_label(&name, mtime(&st)),
                };
                // A restored file can have its old timestamp. Preserve each change even within a minute.
                let stem = p.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
                if same.is_none() && version_in_name(&stem).is_none() {
                    let base = ver.clone();
                    let mut sequence = 1;
                    while versions.contains(&(key.clone(), ver.clone())) {
                        sequence += 1;
                        ver = format!("{base}-{sequence}");
                    }
                }
                let file = IngestFile {
                    is_latest: true,
                    markdown_name: &names[rel],
                    source_url: &url,
                    source_version: &ver,
                    ..IngestFile::new(p, rel, &ver)
                };
                super::ingest_batched(&file, o, batch).map(Some)
            })();
            match result {
                Ok(Some(res)) => {
                    touched.push(res.clone());
                    push(&mut out, "ingested", res);
                    if let Some(b) = batch.as_mut() {
                        b.flush_if_full()?;
                    }
                }
                Ok(None) => {}
                Err(IngestError::Exists(e)) => push(&mut out, "conflicts", json!(format!("{rel}: {e}"))),
                Err(IngestError::Failed(e)) if e == BATCH_CHANGED => return Err(e),
                Err(IngestError::Failed(e)) => push(&mut out, "errors", json!(format!("{rel}: {e}"))),
                Err(IngestError::Interrupted(e)) => return Err(e),
            }
        }
        Ok(())
    })?;
    finish(&mut out, o, &touched)?;
    Ok(out)
}

/// Versions of one document and the original hash of each one's latest row (None: superseded).
type History = Vec<(String, Option<String>)>;

/// Graph drive item with the fields the sync adds: its path below the selection and its source address.
struct Item {
    id: String,
    rel: String,
    source: String,
    /// The hash Graph gives of the item's current content.
    hash: Option<Hash>,
    /// The store reserved this item's document before this run, so its rows are this item's revisions.
    known: bool,
}

/// A content hash as Graph gives it: SHA-256 (uppercase hex) or, for SharePoint and OneDrive for Business,
/// QuickXorHash (base64).
enum Hash {
    Sha256(String),
    QuickXor(String),
}

impl Hash {
    fn of(item: &Value) -> Option<Hash> {
        let hash = |key: &str| item["file"]["hashes"][key].as_str().filter(|s| !s.is_empty());
        hash("sha256Hash").map(|h| Hash::Sha256(h.to_lowercase())).or_else(|| hash("quickXorHash").map(|h| Hash::QuickXor(h.into())))
    }
}

/// Microsoft's QuickXorHash: a 160-bit circular XOR, each byte 11 bits on from the one before, then the length in the
/// last 64 bits.
#[derive(Default)]
struct QuickXor {
    bits: [u8; 20],
    len: u64,
}

impl QuickXor {
    fn update(&mut self, data: &[u8]) {
        for &b in data {
            let shift = (self.len % 160 * 11 % 160) as usize;
            let spread = (b as u16) << (shift % 8);
            self.bits[shift / 8] ^= spread as u8;
            self.bits[(shift / 8 + 1) % 20] ^= (spread >> 8) as u8;
            self.len += 1;
        }
    }

    fn finish(mut self) -> String {
        for (b, n) in self.bits[12..].iter_mut().zip(self.len.to_le_bytes()) {
            *b ^= n;
        }
        base64::engine::general_purpose::STANDARD.encode(self.bits)
    }
}

/// One revision Graph lists for an item. `id` is None when Graph lists none (or `--no-backfill`): the current content.
#[derive(Clone, PartialEq)]
struct Revision {
    id: Option<String>,
    size: Option<u64>,
    modified: Option<String>,
}

impl Revision {
    const CURRENT: Revision = Revision { id: None, size: None, modified: None };

    fn of(v: &Value) -> Revision {
        Revision {
            id: v["id"].as_str().filter(|s| !s.is_empty()).map(String::from),
            size: v["size"].as_u64(),
            modified: v["lastModifiedDateTime"].as_str().map(String::from),
        }
    }
}

/// The revisions of the item at `address`, oldest first, the last one current; `newest_only` asks for that one alone.
fn revisions(session: &Session, address: &str, newest_only: bool) -> Result<Vec<Revision>, String> {
    let mut all = Vec::new();
    let mut next = Some(format!("{address}/versions"));
    while let Some(page_url) = next {
        let page = session.json(&page_url)?;
        all.extend(page["value"].as_array().into_iter().flatten().map(Revision::of));
        next = page["@odata.nextLink"].as_str().filter(|s| !s.is_empty()).map(String::from);
        if newest_only && !all.is_empty() {
            all.truncate(1);
            break;
        }
    }
    if all.is_empty() {
        all.push(Revision::CURRENT);
    }
    all.reverse(); // Graph lists newest first
    Ok(all)
}

/// The stored row that already holds this revision, so it needs no download: a row of the document the store had
/// reserved for this drive and item ID, whose original is on disk unchanged and whose Markdown is complete. Which
/// content it is must be certain, or a changed original would stay hidden:
/// - an older revision is known by its version ID and size (Graph never changes one);
/// - the current content by the hash Graph gives of it (it can change under the same version ID while someone is
///   editing). Without a hash it is always downloaded.
fn stored<'r>(o: &SyncOpts, rows: &[&'r Meta], it: &Item, revision: &Revision, current: bool) -> Option<&'r Meta> {
    if !it.known || (current && it.hash.is_none()) {
        return None;
    }
    let row = rows.iter().find(|m| match &revision.id {
        Some(id) => m.source_version == *id && m.version.eq_ignore_ascii_case(&store::norm_ver(id)),
        None => m.is_latest,
    })?;
    if current && !row.is_latest {
        return None; // publishing it again makes it the latest
    }
    let original = o.raw.join(row.raw_path.get(4..)?);
    let size = fs::metadata(&original).ok().filter(|m| m.is_file())?.len();
    if !current && revision.size != Some(size) {
        return None;
    }
    let mut quick = QuickXor::default();
    let sha = hash_file(&original, |data| if current { quick.update(data) }).ok()?;
    let same = match it.hash.as_ref().filter(|_| current) {
        None => true,
        Some(Hash::Sha256(h)) => *h == sha,
        Some(Hash::QuickXor(h)) => *h == quick.finish(),
    };
    (same && sha == row.raw_sha256 && readable_markdown(&o.md.join(&row.md_path), row)).then_some(*row)
}

fn has(v: &Value, key: &str) -> bool {
    v.as_object().is_some_and(|m| m.contains_key(key))
}

fn id_of(v: &Value) -> Option<String> {
    v["id"].as_str().filter(|s| !s.is_empty()).map(String::from)
}

/// Resolve drive-relative Graph paths, including pathless delta references.
fn item_path(item: &Value, drive: &str, session: &Session, parents: &mut HashMap<String, Option<String>>) -> Result<String, String> {
    if has(item, "root") {
        return Ok(String::new());
    }
    let empty = Value::Object(Map::new());
    let reference = if item["parentReference"].is_object() { &item["parentReference"] } else { &empty };
    if reference["driveId"].as_str().unwrap_or(drive) != drive {
        return Err("Unexpected parent drive.".into());
    }
    let parent = match reference["path"].as_str().filter(|p| !p.is_empty()) {
        Some(path) => {
            let path = percent_decode(path).map_err(|_| "The parent path is not valid UTF-8. Rename the folder and retry.".to_string())?;
            let Some((prefix, parent)) = path.split_once(':') else {
                return Err("Invalid parent path.".into());
            };
            if prefix.rsplit('/').next() != Some("root") || (!parent.is_empty() && !parent.starts_with('/')) {
                return Err("Invalid parent path.".into());
            }
            parent.trim_matches('/').to_string()
        }
        None => {
            let parent_id = reference["id"].as_str().filter(|s| !s.is_empty());
            let Some(parent_id) = parent_id.filter(|id| !matches!(parents.get(*id), Some(None))) else {
                return Err("Missing or circular parent reference.".into());
            };
            if !parents.contains_key(parent_id) {
                parents.insert(parent_id.to_string(), None);
                let folder = session.json(&format!("{}/drives/{drive}/items/{}", graph_base(), quote(parent_id, "")))?;
                if !folder.is_object() || folder["id"].as_str().unwrap_or(parent_id) != parent_id {
                    return Err("Unexpected parent identity.".into());
                }
                let path = item_path(&folder, drive, session, parents)?;
                parents.insert(parent_id.to_string(), Some(path));
            }
            parents[parent_id].clone().unwrap_or_default()
        }
    };
    let name = item["name"].as_str().ok_or("'name'")?;
    Ok(format!("{parent}/{name}").trim_start_matches('/').to_string())
}

/// 8b. Pull a SharePoint file or folder; on a folder, later runs only see changes (delta token).
/// The caller has run [`super::prepare`] (before signing in, which keeps its token in md/).
pub fn pull_from_sharepoint(url: &str, session: &Session, o: &SyncOpts, backfill: bool, state_path: Option<&Path>) -> Result<Value, String> {
    let state_file = state_path.map(Path::to_path_buf).unwrap_or_else(|| o.md.join(".sharepoint_delta.json"));
    let _lock = super::lock(&state_file.with_extension("lock"))?;
    super::retry_sync(|| pull(url, session, o, backfill, &state_file))
}

/// Whether two addresses are on the same server.
fn same_server(a: &str, b: &str) -> bool {
    match (url::Url::parse(a), url::Url::parse(b)) {
        (Ok(a), Ok(b)) => a.origin() == b.origin(),
        _ => false,
    }
}

fn save_state(o: &SyncOpts, state_file: &Path, state: &Map<String, Value>) -> Result<(), String> {
    let text = py_dumps(&Value::Object(state.clone()), Some(2), false);
    locked(o, || super::atomic_write(state_file, text.as_bytes()))
}

fn pull(url: &str, session: &Session, o: &SyncOpts, backfill: bool, state_file: &Path) -> Result<Value, String> {
    let graph = graph_base();
    let md = plain(fs::canonicalize(&o.md).map_err(|e| format!("Cannot open {}. {e}", o.md.shown()))?);
    let scope = py_dumps(&json!([url, md.to_string_lossy(), o.category, o.vendor, o.tool, backfill]), None, false);
    let root = session.json(&format!("{graph}/shares/{}/driveItem", super::graph::share_id(url)))?;
    let drive = root["parentReference"]["driveId"]
        .as_str()
        .ok_or("Microsoft Graph returned no drive for the shared item. Check the SharePoint address and retry.")?
        .to_string();
    let mut state: Map<String, Value> = match fs::read(state_file) {
        Ok(data) => serde_json::from_slice(&data)
            .map_err(|e| format!("Cannot read {}. Restore it from backup or remove it to sync everything again. {e}", state_file.shown()))?,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound
            && !state_file.parent().is_some_and(|d| super::listed(d, &state_file.file_name().unwrap_or_default().to_string_lossy())) => Map::new(),
        Err(e) => return Err(format!("Cannot read {}. Check the storage and retry. {e}", state_file.shown())),
    };

    let mut out = json!({"ingested": [], "already_ingested": 0, "errors": [], "conflicts": [], "skipped": []});
    let mut items: Vec<Value> = Vec::new();
    let mut next_token = None;
    let folder = has(&root, "folder");
    if folder {
        let mut latest: Vec<Value> = Vec::new();
        let mut at: HashMap<String, usize> = HashMap::new();
        let root_id = root["id"].as_str().ok_or("Microsoft Graph returned no ID for the shared folder. Retry the sync.")?;
        let start = format!("{graph}/drives/{drive}/items/{root_id}/delta");
        let mut next = Some(state.get(&scope).and_then(Value::as_str).map_or_else(|| start.clone(), String::from));
        let mut restarts = 0;
        while let Some(page_url) = next {
            let page = match session.json(&page_url) {
                // The delta link expired: list everything again, from where Graph says or else from the start. The
                // token goes to Graph's own server only.
                Err(e) if e.code == Some(410) && restarts < 2 => {
                    restarts += 1;
                    if state.remove(&scope).is_some() {
                        save_state(o, state_file, &state)?;
                    }
                    (latest, at, items) = Default::default();
                    let given = e.location.filter(|to| restarts == 1 && same_server(to, &graph));
                    next = Some(given.unwrap_or_else(|| start.clone()));
                    continue;
                }
                page => page?,
            };
            for item in page["value"].as_array().into_iter().flatten() {
                // A later page can rename or delete an item seen earlier.
                if let Some(id) = id_of(item) {
                    match at.get(&id) {
                        Some(&i) => latest[i] = item.clone(),
                        None => {
                            at.insert(id, latest.len());
                            latest.push(item.clone());
                        }
                    }
                } else if has(item, "file") && !has(item, "deleted") {
                    items.push(item.clone());
                }
            }
            next_token = page["@odata.deltaLink"].as_str().filter(|s| !s.is_empty()).map(String::from);
            next = match next_token {
                Some(_) => None,
                None => page["@odata.nextLink"].as_str().filter(|s| !s.is_empty()).map(String::from),
            };
        }
        items.extend(latest.into_iter().filter(|it| has(it, "file") && !has(it, "deleted")));
    } else {
        items.push(root.clone());
    }

    let mut resolved = Vec::new();
    let mut parents: HashMap<String, Option<String>> = HashMap::new();
    for it in items {
        let name = it["name"].as_str().unwrap_or("").to_string();
        if !ext_ok(&name) {
            push(&mut out, "skipped", json!(name));
            continue;
        }
        let attempt = (|| -> Result<Item, String> {
            let id = id_of(&it).ok_or("Missing item ID.")?;
            let mut rel = name.clone();
            if folder {
                let root_id = id_of(&root).ok_or("Missing item ID.")?;
                if !parents.contains_key(&root_id) {
                    let path = item_path(&root, &drive, session, &mut parents)?;
                    parents.insert(root_id.clone(), Some(path));
                }
                let prefix = parents[&root_id].clone().unwrap_or_default();
                let prefix = if prefix.is_empty() { prefix } else { prefix + "/" };
                let path = item_path(&it, &drive, session, &mut parents)?;
                rel = path.strip_prefix(&prefix).ok_or("Parent outside the selected folder.")?.to_string();
            }
            if rel.chars().any(|c| lone_surrogate(c).is_some()) {
                // Python's check_utf8 in clean_rel_name: its ascii() shows the surrogate.
                let chars: Vec<u32> = rel.chars().map(|c| lone_surrogate(c).unwrap_or(c as u32)).collect();
                return Err(format!("The name {} is not valid UTF-8. Rename it and retry.", py_ascii_chars(&chars)));
            }
            let rel = store::nfc(&store::clean_rel_name(&rel)?).into_owned();
            let source = it["webUrl"].as_str().filter(|s| !s.is_empty()).unwrap_or(url).to_string();
            Ok(Item { id, rel, source, hash: Hash::of(&it), known: false })
        })();
        match attempt {
            Ok(item) => resolved.push(item),
            Err(e) => {
                let id = it["id"].as_str().unwrap_or("None");
                push(&mut out, "errors", json!(format!("Cannot resolve the parent or identity of {name} ({id}). Check Graph access and retry. The checkpoint was not advanced. {e}")));
            }
        }
    }

    let mut errors = Vec::new();
    let mut batch = super::batch(o)?;
    let (items, names, rows) = reserve_items(o, resolved, &drive, &mut errors, batch.as_mut())?;
    for e in errors {
        push(&mut out, "errors", json!(e));
    }
    let originals: HashMap<(String, String), String> =
        rows.iter().map(|m| ((store::logical_key(m), m.version.to_lowercase()), super::source_name(m))).collect();
    let mut by_key: HashMap<String, Vec<&Meta>> = HashMap::new();
    for m in &rows {
        by_key.entry(store::logical_key(m)).or_default().push(m);
    }
    let mut histories: Option<HashMap<String, History>> = None;
    let mut staged: HashMap<(String, String), Value> = HashMap::new();
    let mut touched = Vec::new();
    let td = tempfile::Builder::new()
        .prefix("docrag-sp-")
        .tempdir()
        .map_err(|e| format!("Cannot create a temporary folder. Free space and retry. {e}"))?;
    super::with_batches(batch, |batch| {
        for it in &items {
            let rel = &it.rel;
            let key = format!("{}\t{}\t{}\t{}", o.category, o.vendor, o.tool, fold(&names[rel]));
            let address = format!("{graph}/drives/{drive}/items/{}", it.id);
            let listing = if backfill { revisions(session, &address, false) } else { Ok(vec![Revision::CURRENT]) };
            let mut vers = match listing {
                Ok(vers) => vers,
                Err(e) => {
                    push(&mut out, "errors", json!(format!("{rel}: Cannot list versions. Check Graph access and retry. {e}")));
                    continue;
                }
            };
            let (mut i, mut changes) = (0, 0);
            while i < vers.len() {
                if crate::writer::stop::stopping() {
                    return Err(super::INTERRUPTED.into());
                }
                let last = i + 1 == vers.len();
                let revision = vers[i].clone();
                let vid = &revision.id;
                let have = by_key.get(&key).and_then(|rows| stored(o, rows, it, &revision, last));
                if let Some(row) = have {
                    // The same revision seen twice is compared below, by its content.
                    if let std::collections::hash_map::Entry::Vacant(slot) = staged.entry((key.clone(), row.version.to_lowercase())) {
                        slot.insert(json!(row.raw_sha256));
                        out["already_ingested"] = json!(out["already_ingested"].as_u64().unwrap_or(0) + 1);
                        touched.push(json!({"path": row.md_path}));
                        i += 1;
                        continue;
                    }
                }
                // Graph serves the current content at the item only, not under its version ID.
                let content = match vid {
                    Some(v) if !last => format!("{address}/versions/{v}/content"),
                    _ => format!("{address}/content"),
                };
                let mut label = vid.clone().unwrap_or_else(|| "current".into());
                let file_name = rel.rsplit('/').next().unwrap_or(rel);
                let src = td.path().join(file_name);
                let mut digest = String::new();
                let attempt = (|| -> Result<Value, IngestError> {
                    let failed = IngestError::Failed;
                    graph_download(&content, session, &src).map_err(failed)?;
                    if last && vid.is_some() {
                        // The item address names no version. The bytes are this revision's only if it is still the
                        // newest, unchanged, after the download: else go on with what Graph lists now.
                        if revisions(session, &address, true).map_err(failed)?.last() != Some(&revision) {
                            changes += 1;
                            if changes > 3 {
                                return Err(failed("The document keeps changing in SharePoint. Retry the sync later.".into()));
                            }
                            let now = revisions(session, &address, false).map_err(failed)?;
                            // Go on at this revision, or at the first one not seen when it is gone.
                            let from = now.iter().position(|v| v.id == *vid).unwrap_or(0);
                            let seen: Vec<Option<String>> = vers[..i].iter().map(|v| v.id.clone()).collect();
                            vers.truncate(i);
                            vers.extend(now.into_iter().skip(from).filter(|v| !seen.contains(&v.id)));
                            if vers.len() == i {
                                return Err(failed("The newest version was removed in SharePoint during the sync. Retry the sync.".into()));
                            }
                            return Ok(json!("changed"));
                        }
                    }
                    if vid.is_none() {
                        // No Graph revision (including --no-backfill). Reuse the current
                        // label for retries, even for versions created by older writers.
                        digest = file_hash(&src).map_err(failed)?;
                        let all = histories.get_or_insert_with(|| {
                            let mut h: HashMap<String, History> = HashMap::new();
                            for m in &rows {
                                let entry = h.entry(store::logical_key(m)).or_default();
                                let sha = m.is_latest.then(|| m.raw_sha256.clone());
                                match entry.iter_mut().find(|(v, _)| v == &m.version) {
                                    Some(slot) => slot.1 = sha,
                                    None => entry.push((m.version.clone(), sha)),
                                }
                            }
                            h
                        });
                        let history = all.entry(key.clone()).or_default();
                        label = match history.iter().find(|(_, sha)| sha.as_deref() == Some(digest.as_str())) {
                            Some((version, _)) => version.clone(),
                            None => {
                                let base = format!("v{}", &digest[..12]);
                                let mut label = base.clone();
                                let mut seq = 1;
                                while history.iter().any(|(v, _)| v == &label) {
                                    seq += 1;
                                    label = format!("{base}-{seq}");
                                }
                                label
                            }
                        };
                    }
                    // Graph lists old revisions under the new name after a rename.
                    let slot = (key.clone(), store::norm_ver(&label).to_lowercase());
                    if let Some(previous) = staged.get(&slot) {
                        if previous.as_str() != Some(file_hash(&src).map_err(failed)?.as_str()) {
                            return Err(IngestError::Exists("Graph returned conflicting revisions. Check the history and retry.".into()));
                        }
                        return Ok(Value::Null);
                    }
                    let original = originals.get(&slot).cloned().unwrap_or_else(|| rel.clone());
                    let file = IngestFile {
                        is_latest: last,
                        markdown_name: &names[rel],
                        source_url: &it.source,
                        source_version: &label,
                        graph_identity: Some((&drive, &it.id)),
                        ..IngestFile::new(&src, &original, &label)
                    };
                    let res = super::ingest_batched(&file, o, batch)?;
                    staged.insert(slot, res["raw_sha256"].clone());
                    Ok(res)
                })();
                let _ = fs::remove_file(&src);
                if matches!(&attempt, Ok(Value::String(_))) {
                    continue; // `vers` was listed again
                }
                i += 1;
                match attempt {
                    Ok(Value::Null) => out["already_ingested"] = json!(out["already_ingested"].as_u64().unwrap_or(0) + 1),
                    Ok(res) => {
                        if vid.is_none() {
                            // Delta pages may contain the same item more than once.
                            let history = histories.as_mut().unwrap().entry(key.clone()).or_default();
                            for entry in history.iter_mut() {
                                entry.1 = None;
                            }
                            match history.iter_mut().find(|(v, _)| v == &label) {
                                Some(entry) => entry.1 = Some(digest.clone()),
                                None => history.push((label.clone(), Some(digest.clone()))),
                            }
                        }
                        touched.push(res.clone());
                        if res["status"] == "ingested" {
                            push(&mut out, "ingested", res);
                        } else {
                            out["already_ingested"] = json!(out["already_ingested"].as_u64().unwrap_or(0) + 1);
                        }
                        if let Some(b) = batch.as_mut() {
                            b.flush_if_full()?;
                        }
                    }
                    Err(IngestError::Exists(e)) => push(&mut out, "conflicts", json!(format!("{rel} {label}: {e}"))),
                    Err(IngestError::Failed(e)) if e == BATCH_CHANGED => return Err(e),
                    Err(IngestError::Failed(e)) => push(&mut out, "errors", json!(format!("{rel} {label}: {e}"))),
                    Err(IngestError::Interrupted(e)) => return Err(e),
                }
            }
        }
        Ok(())
    })?;
    finish(&mut out, o, &touched)?;
    // Save the delta token only after everything above was ingested, so a failed run is retried in full.
    let empty = |key: &str| out[key].as_array().is_none_or(|v| v.is_empty());
    if let Some(next) = next_token {
        if empty("conflicts") && empty("errors") && empty("warnings") {
            state.insert(scope, json!(next));
            save_state(o, state_file, &state)?;
        }
    }
    Ok(out)
}

/// Reserve each document key for its Graph item before downloading (a failed sync may already have published
/// versions). Returns the accepted items, their Markdown names and the tool's rows.
/// Accepted items, their Markdown names and the tool's rows.
type Reserved = (Vec<Item>, HashMap<String, String>, Vec<Meta>);

fn reserve_items(o: &SyncOpts, items: Vec<Item>, drive: &str, errors: &mut Vec<String>, mut batch: Option<&mut SyncBatch>) -> Result<Reserved, String> {
    let prefix = format!("{}\t{}\t{}\t", o.category, o.vendor, o.tool);
    let mut items = Some(items);
    locked(o, || {
        if let Some(b) = batch.as_deref() {
            b.check_owners()?;
        }
        let items = items.take().unwrap_or_default();
        let rows = super::tool_rows(&o.md, &o.category, &o.vendor, &o.tool)?;
        let mut names = match super::markdown_names(items.iter().map(|it| it.rel.as_str()), &rows, "") {
            Ok(names) => names,
            Err(e) => {
                errors.push(format!("{e} The checkpoint was not advanced."));
                return Ok((Vec::new(), HashMap::new(), rows));
            }
        };
        let mut owners = super::graph_owners(&o.md)?;
        let mut by_id: HashMap<String, BTreeSet<String>> = HashMap::new();
        for (key, (d, id)) in &owners {
            if key.starts_with(&prefix) && d == drive {
                by_id.entry(id.clone()).or_default().insert(key.clone());
            }
        }
        let mut sources: HashMap<String, HashSet<String>> = HashMap::new();
        let mut source_keys: HashMap<String, HashSet<String>> = HashMap::new();
        for row in &rows {
            let key = store::logical_key(row);
            sources.entry(key.clone()).or_default().insert(row.source_url.clone());
            source_keys.entry(fold(&super::source_name(row))).or_default().insert(key);
        }
        let reserved: HashMap<String, (String, String)> = owners
            .iter()
            .filter(|(k, _)| k.starts_with(&prefix))
            .map(|(k, pair)| (format!("{prefix}{}", fold(&k[prefix.len()..])), pair.clone()))
            .collect();
        let mut groups: Vec<(String, Vec<Item>)> = Vec::new();
        let mut group_at: HashMap<String, usize> = HashMap::new();
        for item in items {
            let key = format!("{prefix}{}", names[&item.rel]);
            match group_at.get(&key) {
                Some(&at) => groups[at].1.push(item),
                None => {
                    group_at.insert(key.clone(), groups.len());
                    groups.push((key, vec![item]));
                }
            }
        }
        let mut owner_at: HashMap<String, usize> = owners.iter().enumerate().map(|(i, (k, _))| (k.clone(), i)).collect();
        let mut accepted = Vec::new();
        let mut changed = false;
        for (key, mut group) in groups {
            let item = &group[0];
            let identity = (drive.to_string(), item.id.clone());
            let previous = by_id.get(&item.id).cloned().unwrap_or_default();
            let folded = format!("{prefix}{}", fold(&key[prefix.len()..]));
            let differs = |k: &str| reserved.get(k).is_some_and(|pair| *pair != identity);
            // A move retains the logical key so publication supersedes exactly
            // this item's history. Never merge two previously separate histories.
            let single_source = sources.get(&folded).is_some_and(|s| s.len() == 1 && s.contains(&item.source));
            if previous.len() > 1
                || group.iter().any(|it| it.id != item.id)
                || differs(&folded)
                || source_keys.get(&fold(&item.rel)).is_some_and(|keys| keys.iter().any(|k| differs(k)))
                || (!reserved.contains_key(&folded) && sources.contains_key(&folded) && (!previous.is_empty() || !single_source))
            {
                errors.push(format!("Conflicting SharePoint items at {}. Choose distinct destinations and retry. The checkpoint was not advanced.", item.rel));
                continue;
            }
            if let Some(first) = previous.iter().next() {
                names.insert(item.rel.clone(), first[prefix.len()..].to_string());
                group.iter_mut().for_each(|it| it.known = true);
            } else {
                if let Some(b) = batch.as_deref_mut() {
                    b.reserve(&key, drive, &item.id);
                }
                match owner_at.get(&key) {
                    Some(&at) => owners[at].1 = identity,
                    None => {
                        owner_at.insert(key.clone(), owners.len());
                        owners.push((key, identity));
                    }
                }
                changed = true;
            }
            accepted.extend(group);
        }
        if changed {
            let map: Map<String, Value> = owners.iter().map(|(k, (d, i))| (k.clone(), json!([d, i]))).collect();
            super::atomic_write(&o.md.join(".sharepoint_items.json"), py_dumps(&Value::Object(map), None, false).as_bytes())?;
        }
        Ok((accepted, names, rows))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quick_xor_hash_matches_microsofts() {
        let hash = |data: &[u8]| {
            let mut h = QuickXor::default();
            data.chunks(7).for_each(|c| h.update(c));
            h.finish()
        };
        assert_eq!(hash(b""), "AAAAAAAAAAAAAAAAAAAAAAAAAAA=");
        assert_eq!(hash(b"J"), "SgAAAAAAAAAAAAAAAQAAAAAAAAA=");
        // The definition over more than one turn of the ring: byte i at bit 11 * i mod 160.
        let data: Vec<u8> = (0..500u32).map(|i| (i * 37 % 251) as u8).collect();
        let mut bits = [false; 160];
        for (i, b) in data.iter().enumerate() {
            for k in 0..8 {
                bits[(11 * i + k) % 160] ^= b >> k & 1 == 1;
            }
        }
        for k in 0..64 {
            bits[96 + k] ^= data.len() >> k & 1 == 1;
        }
        let bytes: Vec<u8> = bits.chunks(8).map(|c| c.iter().enumerate().map(|(k, on)| (*on as u8) << k).sum()).collect();
        assert_eq!(hash(&data), base64::engine::general_purpose::STANDARD.encode(bytes));
    }

    #[test]
    fn a_large_library_is_reserved_in_linear_time() {
        // Each item was looked for among all before it, twice, under the writer lock: a minute for these.
        let tmp = tempfile::tempdir().unwrap();
        let o = SyncOpts::for_test(tmp.path());
        super::super::prepare(&o).unwrap();
        let items = || -> Vec<Item> {
            (0..100_000)
                .map(|i| Item { id: format!("id{i}"), rel: format!("file{i:06}.md"), source: String::new(), hash: None, known: false })
                .collect()
        };
        let start = std::time::Instant::now();
        let mut errors = Vec::new();
        let (accepted, names, _) = reserve_items(&o, items(), "d", &mut errors, None).unwrap();
        assert!(errors.is_empty() && accepted.len() == 100_000 && names.len() == 100_000);
        assert!(!accepted[0].known && accepted[99_999].rel == "file099999.md");
        assert!(start.elapsed().as_secs() < 25, "{:?}", start.elapsed());
        // The next run knows them as this drive's items.
        assert!(reserve_items(&o, items(), "d", &mut errors, None).unwrap().0.iter().all(|it| it.known));
    }

    #[test]
    fn version_labels() {
        assert_eq!(version_label("pmic_v2.1.pdf", 0.0), "v2.1");
        assert_eq!(version_label("board rev-B.docx", 0.0), "rev-B");
        assert_eq!(version_label("plain.docx", 0.0), "v19700101-0000");
        assert_eq!(version_label("x_v2.1a.pdf", 0.0), "v2");
        assert_eq!(version_in_name("x_v2.1.a"), Some("v2.1".into()));
        assert_eq!(version_in_name("a revB2 x"), Some("revB2".into()));
        assert_eq!(version_in_name("rev_"), None);
        assert_eq!(version_in_name("x-V3_y"), Some("V3".into()));
        assert_eq!(version_label("a.md", 1_700_000_000.0), "v20231114-2213");
    }

    #[test]
    fn decoding_and_figures() {
        assert_eq!(percent_decode("/drives/d/root:/Shared%20Documents").unwrap(), "/drives/d/root:/Shared Documents");
        assert!(percent_decode("%ff").is_err());
        assert_eq!(percent_decode("%zz%4").unwrap(), "%zz%4");
        let text = "![a](x_assets/fig_001.png) ![b](<x_assets/fig_0002.png>) ![c](y_assets/fig_003.png)";
        assert_eq!(linked_figures(text, "x_assets").into_iter().collect::<Vec<_>>(), ["fig_0002.png", "fig_001.png"]);
    }
}
