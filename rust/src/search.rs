//! Semantic search over the index `docrag-ingest` builds (on only with `search = true` in docrag.toml).
//! One index per manifest folder, in `<folder>/.docrag-index/`:
//!   meta.json    {"format", "dim", "model", "signature"}
//!   chunks.tsv   md_path, start, end (1-based line range)
//!   vectors.f32  little-endian f32, one L2-normalised row per chunk
//! Queries are embedded here with the same model files the Python side used for the documents.

use crate::filters::Filters;
use crate::manifest;
use crate::store;
use rayon::prelude::*;
use ring::digest;
use serde_json::{json, Value};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};
use std::fs;
use std::path::Path;
use std::path::PathBuf;
use std::sync::{Arc, LazyLock, Mutex};

pub const INDEX_DIR: &str = ".docrag-index";
pub const DEFAULT_MODEL: &str = "bge-small-en-v1.5";
const HASH_DIM: usize = 256;

pub fn model_name() -> String {
    std::env::var("DOCRAG_EMBED_MODEL")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| DEFAULT_MODEL.to_string())
}

pub enum Embedder {
    Hash,
    #[cfg(feature = "onnx")]
    Onnx(Box<fastembed::TextEmbedding>),
}

#[cfg(feature = "onnx")]
fn cache_dir() -> PathBuf {
    if let Ok(p) = std::env::var("FASTEMBED_CACHE_PATH") {
        return PathBuf::from(p);
    }
    let home = std::env::var("HOME")
        .or_else(|_| std::env::var("USERPROFILE"))
        .unwrap_or_else(|_| ".".into());
    PathBuf::from(home).join(".cache").join("fastembed")
}

impl Embedder {
    pub fn load() -> Result<Self, String> {
        match model_name().as_str() {
            "hash" => Ok(Embedder::Hash),
            #[cfg(not(feature = "onnx"))]
            DEFAULT_MODEL => {
                Err("This static build cannot run or serve local search. A search server needs the linux-x86_64-glibc or Windows bundle, or a build from source with the default features.".into())
            }
            #[cfg(feature = "onnx")]
            DEFAULT_MODEL => {
                let opts = fastembed::TextInitOptions::new(fastembed::EmbeddingModel::BGESmallENV15Q)
                    .with_cache_dir(cache_dir())
                    .with_show_download_progress(false);
                fastembed::TextEmbedding::try_new(opts)
                    .map(|m| Embedder::Onnx(Box::new(m)))
                    .map_err(|e| format!("embedding model error: {e}"))
            }
            other => Err(format!("unknown embedding model: {other}")),
        }
    }

    pub fn embed(&mut self, texts: &[String]) -> Result<Vec<Vec<f32>>, String> {
        let raw: Vec<Vec<f32>> = match self {
            Embedder::Hash => texts.iter().map(|t| hash_embed(t)).collect(),
            #[cfg(feature = "onnx")]
            Embedder::Onnx(m) => m
                .embed(texts, Some(32))
                .map_err(|e| format!("embedding error: {e}"))?,
        };
        Ok(raw.into_iter().map(normalise).collect())
    }
}

fn normalise(mut v: Vec<f32>) -> Vec<f32> {
    let n = v.iter().map(|x| (*x as f64) * (*x as f64)).sum::<f64>().sqrt();
    if n > 0.0 {
        for x in v.iter_mut() {
            *x = (*x as f64 / n) as f32;
        }
    }
    v
}

/// Deterministic bag-of-words embedding for offline tests (FNV-1a over ASCII-lowercased [a-z0-9]+ tokens).
fn hash_embed(text: &str) -> Vec<f32> {
    let mut v = vec![0f32; HASH_DIM];
    let lower = text.to_ascii_lowercase();
    for tok in lower
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|t| !t.is_empty())
    {
        let mut h: u64 = 0xcbf29ce484222325;
        for b in tok.bytes() {
            h ^= b as u64;
            h = h.wrapping_mul(0x100000001b3);
        }
        let i = (h % HASH_DIM as u64) as usize;
        v[i] += if h >> 63 == 0 { 1.0 } else { -1.0 };
    }
    v
}

const REBUILD: &str = "Missing, stale or incomplete search index. Run docrag-ingest index.";

#[derive(PartialEq)]
struct Stamp {
    paths: Vec<String>,
    files: Vec<(PathBuf, manifest::Stamp)>,
}

/// The vectors file, memory-mapped. Windows refuses to replace a file that has a live mapping, which would block the
/// writer from publishing a new index while a server runs, so there the file is read into memory instead.
#[cfg(not(windows))]
type Vectors = memmap2::Mmap;
#[cfg(windows)]
type Vectors = Vec<u8>;

struct Mapping {
    stamps: [manifest::Stamp; 3],
    data: Vectors,
}

fn index_stamps(dir: &Path) -> Result<[manifest::Stamp; 3], String> {
    let stamp = |name: &str| manifest::stamp(&dir.join(name)).map_err(|_| REBUILD);
    Ok([stamp("meta.json")?, stamp("chunks.tsv")?, stamp("vectors.f32")?])
}

fn vectors(dir: &Path) -> Result<Arc<Mapping>, String> {
    static CACHE: LazyLock<Mutex<HashMap<PathBuf, Arc<Mapping>>>> = LazyLock::new(Default::default);
    let mut cache = CACHE.lock().unwrap();
    let stamps = index_stamps(dir)?;
    if let Some(old) = cache.get(dir) {
        if old.stamps == stamps {
            return Ok(old.clone());
        }
    }
    #[cfg(windows)]
    let data = fs::read(dir.join("vectors.f32")).map_err(|_| REBUILD)?;
    #[cfg(not(windows))]
    let data = {
        let file = fs::File::open(dir.join("vectors.f32")).map_err(|_| REBUILD)?;
        // SAFETY: the store contract publishes immutable files by rename. The
        // writer never truncates or mutates an existing mapping.
        unsafe { memmap2::Mmap::map(&file) }.map_err(|_| REBUILD)?
    };
    if stamps != index_stamps(dir)? {
        return Err(REBUILD.into());
    }
    let entry = Arc::new(Mapping { stamps, data });
    if cache.len() >= 32 {
        cache.clear();
    }
    cache.insert(dir.to_owned(), entry.clone());
    Ok(entry)
}

// Both checksum and scoring scans release their completed windows. Pages
// shared with another reader can safely fault back from the immutable file.
fn release_pages(_bin: &Vectors, _start: usize, _len: usize) {
    #[cfg(target_os = "linux")]
    // SAFETY: the store publishes immutable vector files by rename.
    unsafe {
        let _ = _bin.unchecked_advise_range(memmap2::UncheckedAdvice::DontNeed, _start, _len);
    }
}

type Score = (f64, String, usize, usize);

fn retain_best(scores: &mut Vec<Score>, limit: usize) {
    scores.sort_by(|a, b| {
        b.0.total_cmp(&a.0)
            .then_with(|| a.1.cmp(&b.1))
            .then_with(|| a.2.cmp(&b.2))
    });
    scores.truncate(limit);
}

// A server serves one root. Probe metadata on every request, but only read the
// vector files again after publication or a change to the indexed inputs.
fn stamp(root: &Path, filters: &Filters) -> std::io::Result<Stamp> {
    let mut files = Vec::new();
    let mut record = |path: PathBuf| -> std::io::Result<()> {
        let info = manifest::stamp(&path)?;
        files.push((path, info));
        Ok(())
    };
    if root.join(".pending.json").try_exists()? {
        return Err(std::io::ErrorKind::WouldBlock.into());
    }
    if root.join(".publication").try_exists()? {
        record(root.join(".publication"))?;
    }
    let selected = filters.roots(root).map_err(std::io::Error::other)?;
    let roots = Filters::ancestors(root, &selected, 4);
    for entry in roots.iter().flat_map(|dir| store::walk(dir)) {
        let entry = entry?;
        if !entry.file_type().is_file() {
            continue;
        }
        if entry.file_name() == "manifest.tsv" && entry.path().strip_prefix(root).unwrap().components().count() == 5 {
            let index = entry.path().parent().unwrap().join(INDEX_DIR);
            if index.join(".publishing").try_exists()? {
                return Err(std::io::ErrorKind::WouldBlock.into());
            }
            for name in ["meta.json", "chunks.tsv", "vectors.f32"] {
                record(index.join(name))?;
            }
            record(entry.into_path())?;
        } else if store::is_searchable_name(&entry.file_name().to_string_lossy()) {
            record(entry.into_path())?;
        }
    }
    Ok(Stamp { paths: filters.paths.clone(), files })
}

pub fn server_ready(root: &Path, originals: &store::Originals, filters: &Filters) -> bool {
    static CACHE: std::sync::Mutex<Option<(Stamp, bool)>> = std::sync::Mutex::new(None);
    let mut cache = CACHE.lock().unwrap();
    let Ok(before) = stamp(root, filters) else {
        *cache = None;
        return false;
    };
    if let Some((last, ready)) = cache.as_ref() {
        if *last == before {
            return *ready;
        }
    }
    let ready = has_index(root, originals, filters);
    if stamp(root, filters).as_ref().ok() != Some(&before) {
        *cache = None;
        return false;
    }
    *cache = Some((before, ready));
    ready
}

pub fn has_index(root: &Path, originals: &store::Originals, filters: &Filters) -> bool {
    let supported = model_name() == "hash" || (cfg!(feature = "onnx") && model_name() == DEFAULT_MODEL);
    supported
        && local_search(
            root,
            originals,
            &[],
            &SearchOpts {
                filters,
                limit: 0,
                versions: &[],
                all_versions: true,
            },
        )
        .is_ok_and(|(_, warnings, _)| warnings.is_empty())
}

// Cache only verified document hashes, never the text. A changed manifest or
// index signature is still checked on every request, as is every returned hit.
fn document_digest(path: PathBuf, row: &store::Meta) -> Result<String, String> {
    type Entry = (manifest::Stamp, String);
    static CACHE: LazyLock<Mutex<HashMap<PathBuf, Entry>>> = LazyLock::new(Default::default);
    let info = manifest::stamp(&path).map_err(|_| REBUILD)?;
    let cached = CACHE.lock().unwrap().get(&path).cloned();
    if let Some((last, digest)) = cached {
        if last == info {
            store::verify_digest(&path, &row.md_path, Some(row), &digest)?;
            return Ok(digest);
        }
    }
    let (_, digest) = store::checked_markdown(None, &path, &row.md_path, Some(row))?;
    let mut cache = CACHE.lock().unwrap();
    if cache.len() >= 100_000 {
        cache.clear();
    }
    cache.insert(path, (info, digest.clone()));
    Ok(digest)
}

struct CheckedRow {
    meta: Arc<store::Meta>,
    digest: String,
    available: bool,
}

fn checked_rows(
    originals: &store::Originals,
    root: &Path,
    folder: &str,
    file: &manifest::Folder,
    index: &Value,
    opts: &store::GrepOpts,
    warnings: &mut Vec<String>,
) -> Result<HashMap<String, CheckedRow>, String> {
    let mut checked = HashMap::new();
    let rows = file.all(folder).map_err(|reason| {
        format!("Cannot read {folder}/manifest.tsv. {reason} Restore the manifest from backup and retry.")
    })?;

    // Verification is independent per document. Keep reduction in manifest
    // order for the signature, warnings and deterministic error selection.
    let verified: Vec<_> = rows
        .par_iter()
        .map(|m| {
            // The index signature covers the whole version. Use the signed
            // digest outside the selected tree without opening unrelated text.
            if !opts.filters.includes(&m.md_path) {
                return None;
            }
            store::document(root, &m.md_path)
                .ok()
                .map(|path| document_digest(path, m))
        })
        .collect();
    let mut signature = digest::Context::new(&digest::SHA256);
    for (m, result) in rows.iter().zip(verified) {
        let available = result.is_some();
        let digest = match result {
            Some(checked) => checked?,
            None => {
                if store::passes_filters(m, opts) {
                    warnings.push(store::missing_markdown(root, originals, m));
                }
                // Missing rows still contribute to the signed manifest.
                if m.md_sha256.is_empty() {
                    index["legacy_digests"][&m.md_path]
                        .as_str()
                        .ok_or_else(|| format!("{} {REBUILD}", store::missing_markdown(root, originals, m)))?
                        .to_owned()
                } else {
                    m.md_sha256.clone()
                }
            }
        };
        signature.update(format!("{}\t{}\t{}\t{digest}\n", m.md_path, m.raw_sha256, m.title).as_bytes());
        checked.insert(
            m.md_path.clone(),
            CheckedRow {
                meta: m.clone(),
                digest,
                available,
            },
        );
    }
    if index["signature"] != store::hex_digest(signature.finish()) {
        return Err(REBUILD.into());
    }
    Ok(checked)
}

pub struct SearchOpts<'a> {
    pub filters: &'a Filters,
    pub limit: usize,
    pub versions: &'a [String],
    pub all_versions: bool,
}

fn round6(x: f64) -> f64 {
    (x * 1e6 + 0.5).floor() / 1e6
}

/// Ranked hits from one local store.
pub fn local_search(md_root: &Path, originals: &store::Originals, query_vec: &[f32], o: &SearchOpts) -> Result<store::Listing, String> {
    store::snapshot(md_root, || search_snapshot(md_root, originals, query_vec, o))
}

// The heap root is the worst retained chunk. A final row number preserves
// the stable order of repeated path/start pairs in an index.
#[derive(Debug)]
struct Candidate<'a> {
    score: f64,
    path: &'a str,
    start: usize,
    end: usize,
    index: usize,
}

impl Ord for Candidate<'_> {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .score
            .total_cmp(&self.score)
            .then_with(|| self.path.cmp(other.path))
            .then_with(|| self.start.cmp(&other.start))
            .then_with(|| self.index.cmp(&other.index))
    }
}

impl PartialOrd for Candidate<'_> {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl PartialEq for Candidate<'_> {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other).is_eq()
    }
}
impl Eq for Candidate<'_> {}

fn score_chunks(
    tsv: &str,
    bin: &Vectors,
    dim: usize,
    rows: &HashMap<String, CheckedRow>,
    query_vec: &[f32],
    opts: &store::GrepOpts,
    limit: usize,
) -> Result<Vec<Score>, String> {
    const BLOCK: usize = 8192;
    let mut lines = tsv.lines();
    if lines.next() != Some("md_path\tstart\tend") {
        return Err(REBUILD.into());
    }
    let lines: Vec<_> = lines.collect();
    if lines.len() * dim * 4 != bin.len() {
        return Err(REBUILD.into());
    }

    let blocks = lines
        .par_chunks(BLOCK)
        .enumerate()
        .map(|(block, lines)| {
            let mut best = BinaryHeap::new();
            for (offset, line) in lines.iter().enumerate() {
                let i = block * BLOCK + offset;
                let (field, range) = line.split_once('\t').ok_or(REBUILD)?;
                let (start, end) = range.split_once('\t').ok_or(REBUILD)?;
                let start = start.parse::<usize>().map_err(|_| REBUILD)?;
                let end = end.parse::<usize>().map_err(|_| REBUILD)?;
                if start == 0 || end < start {
                    return Err(REBUILD);
                }
                let decoded: String;
                let path = if field.starts_with('"') {
                    decoded = serde_json::from_str(field).map_err(|_| REBUILD)?;
                    decoded.as_str()
                } else {
                    field
                };
                let checked = rows.get(path).ok_or(REBUILD)?;
                if !checked.available || query_vec.is_empty() || !store::passes_filters(&checked.meta, opts) {
                    continue;
                }
                let row = &bin[i * dim * 4..(i + 1) * dim * 4];
                let mut dot = 0f64;
                for (x, q) in row.as_chunks::<4>().0.iter().zip(query_vec) {
                    dot += f32::from_le_bytes(*x) as f64 * *q as f64;
                }
                let score = round6(dot);

                let candidate = Candidate {
                    score,
                    path: &checked.meta.md_path,
                    start,
                    end,
                    index: i,
                };
                if best.len() < limit {
                    best.push(candidate);
                } else if let Some(mut worst) = best.peek_mut() {
                    if candidate < *worst {
                        *worst = candidate;
                    }
                }
            }
            release_pages(bin, block * BLOCK * dim * 4, lines.len() * dim * 4);
            Ok::<_, &str>(best)
        })
        .collect::<Result<Vec<_>, _>>()?;
    let mut ranked: Vec<_> = blocks.into_iter().flatten().collect();
    ranked.sort_unstable();
    Ok(ranked
        .into_iter()
        .take(limit)
        .map(|c| (c.score, c.path.to_owned(), c.start, c.end))
        .collect())
}

struct IndexInput {
    folder: String,
    manifest: Arc<manifest::Folder>,
}

struct FolderResult {
    rows: HashMap<String, CheckedRow>,
    scores: Vec<Score>,
    warnings: Vec<String>,
}

fn search_folder(
    input: &IndexInput,
    originals: &store::Originals,
    root: &Path,
    model: &str,
    query_vec: &[f32],
    opts: &store::GrepOpts,
    limit: usize,
) -> Result<FolderResult, String> {
    let mut warnings = Vec::new();
    let dir = root.join(&input.folder).join(INDEX_DIR);
    let read = |name: &str| fs::read(dir.join(name)).map_err(|_| REBUILD);
    if dir.join(".publishing").exists() {
        return Err(REBUILD.into());
    }
    let metadata = read("meta.json")?;
    let meta: Value = serde_json::from_slice(&metadata).map_err(|_| REBUILD)?;
    let dim = if model == "hash" { HASH_DIM } else { 384 };
    // The writer supplies the ranges. Format 2 excludes page-marker-only chunks.
    if meta["format"] != 2 {
        return Err(REBUILD.into());
    }
    if meta["model"] != model || meta["dim"] != dim || (!query_vec.is_empty() && query_vec.len() != dim) {
        return Err("Incompatible search model. Rebuild the index with the configured model.".into());
    }
    let mapping = vectors(&dir)?;
    let bin = &mapping.data;
    let hashes = meta.get("chunks_sha256").is_some() || meta.get("vectors_sha256").is_some();
    let (valid, parsed) = rayon::join(
        || {
            let mut digest = digest::Context::new(&digest::SHA256);
            if hashes {
                for (i, window) in bin.chunks(8 << 20).enumerate() {
                    digest.update(window);
                    release_pages(bin, i * (8 << 20), window.len());
                }
            }
            !hashes || meta["vectors_sha256"] == store::hex_digest(digest.finish())
        },
        || -> Result<_, String> {
            let (rows, chunks) = rayon::join(
                || checked_rows(originals, root, &input.folder, &input.manifest, &meta, opts, &mut warnings),
                || -> Result<_, String> {
                    let tsv = String::from_utf8(read("chunks.tsv")?).map_err(|_| REBUILD)?;
                    if hashes && meta["chunks_sha256"] != store::sha256_hex(tsv.as_bytes()) {
                        return Err(REBUILD.into());
                    }
                    Ok(tsv)
                },
            );
            let rows = rows?;
            let tsv = chunks?;
            let scores = score_chunks(&tsv, bin, dim, &rows, query_vec, opts, limit)?;
            Ok((rows, scores))
        },
    );
    let (rows, scores) = parsed?;
    if !valid
        || metadata != read("meta.json")?
        || dir.join(".publishing").exists()
        || index_stamps(&dir)? != mapping.stamps
    {
        return Err(REBUILD.into());
    }
    Ok(FolderResult { rows, scores, warnings })
}

fn search_snapshot(md_root: &Path, originals: &store::Originals, query_vec: &[f32], o: &SearchOpts) -> Result<store::Listing, String> {
    let root_abs = fs::canonicalize(md_root).map_err(|e| e.to_string())?;
    let model = model_name();
    let opts = store::GrepOpts {
        filters: o.filters,
        versions: o.versions,
        all_versions: o.all_versions,
        ignore_case: false,
        files_only: false,
        count_only: false,
        context: 0,
    };
    let selected = o.filters.roots(&root_abs)?;
    let roots = Filters::ancestors(&root_abs, &selected, 4);
    let mut folders = Vec::new();
    for dir in &roots {
        let depth = 5 - dir.strip_prefix(&root_abs).unwrap().components().count();
        if depth == 1 {
            let folder = store::rel_of(&root_abs, dir).ok_or(REBUILD)?;
            let manifest = manifest::load(&root_abs, &folder)?.ok_or(REBUILD)?;
            folders.push(IndexInput { folder, manifest });
            continue;
        }
        for e in walkdir::WalkDir::new(dir)
            .max_depth(depth)
            .sort_by_file_name()
            .into_iter()
            .filter_entry(|e| e.depth() == 0 || !store::is_hidden(&e.file_name().to_string_lossy()))
        {
            // The full walk below records access errors as coverage warnings.
            let Ok(e) = e else { continue };
            if e.depth() == depth && e.file_name() == "manifest.tsv" {
                let folder = store::rel_of(&root_abs, e.path().parent().unwrap()).ok_or(REBUILD)?;
                let manifest = manifest::load(&root_abs, &folder)?.ok_or(REBUILD)?;
                folders.push(IndexInput { folder, manifest });
            }
        }
    }
    // Overlap the coverage walk and integrity checks. Collect in directory
    // order so scheduling never changes tie breaks or diagnostics.
    let (checked, (mut warnings, uncertain)) = rayon::join(
        || {
            folders
                .par_iter()
                .map(|input| search_folder(input, originals, &root_abs, &model, query_vec, &opts, o.limit))
                .collect::<Vec<_>>()
        },
        || {
            let mut coverage = store::ManifestCoverage::default();
            let mut scan = Vec::new();
            for entry in selected.iter().flat_map(|dir| store::walk(dir)) {
                match entry {
                    Ok(e) => coverage.observe(&root_abs, &e),
                    Err(e) => scan.push(store::scan_warning(e)),
                }
            }
            // Share the decoded manifest with the scoring pass. That pass
            // reports any parse errors, even for folders without hits.
            for input in &folders {
                if let Ok(rows) = input.manifest.all(&input.folder) {
                    coverage.folder(&input.folder, rows.is_empty());
                    for row in rows {
                        coverage.row(row);
                    }
                }
            }
            // Only the selected versions need indexes, but other manifests
            // can invalidate a latest claim in one of those versions.
            let mut history = store::history_folders(&root_abs, &selected, &mut scan);
            for input in &folders {
                history.remove(&input.folder);
            }
            for folder in history {
                if let Ok(Some(file)) = manifest::load(&root_abs, &folder) {
                    if let Ok(rows) = file.all(&folder) {
                        for row in rows {
                            coverage.row(row)
                        }
                    }
                }
            }
            (scan, coverage.finish(&root_abs))
        },
    );
    let mut manifests = HashMap::new();
    let mut scored = Vec::new();
    for result in checked {
        let FolderResult {
            rows,
            scores,
            warnings: notices,
        } = result?;
        manifests.extend(rows);
        scored.extend(scores);
        warnings.extend(notices);
    }
    let mut counts = crate::filters::Counts::new();
    for row in manifests.values() {
        if row.available && store::passes_filters(&row.meta, &opts) {
            *counts.entry(row.meta.category.clone()).or_default() += 1;
        }
    }
    for (path, warning) in uncertain {
        if !o.filters.includes(&path) {
            continue;
        }
        if manifests.contains_key(&path) {
            return Err(warning);
        }
        warnings.push(warning);
    }
    if folders.is_empty() && warnings.is_empty() {
        // A new store (docrag-ingest init, or a first conversion that failed and left empty version folders) has
        // nothing to index yet: no hits, not an index error. Only a marked store with no files at all: an unmounted
        // or unrelated folder, or Markdown that lost its manifest, still gets the error.
        let empty = fs::read(root_abs.join(".docrag-format")).is_ok_and(|v| v == b"0.4.0\n")
            && matches!(store::identify(&root_abs), Some(store::StoreIdentity::Managed(_)))
            && walkdir::WalkDir::new(&root_abs)
                .into_iter()
                .filter_entry(|e| e.depth() == 0 || !store::is_hidden(&e.file_name().to_string_lossy()))
                .all(|e| e.is_ok_and(|e| !e.file_type().is_file()));
        if empty {
            return Ok((Vec::new(), warnings, counts));
        }
        return Err(REBUILD.into());
    }
    if !warnings.is_empty() && counts.is_empty() {
        return Err(warnings.join("\n"));
    }
    retain_best(&mut scored, o.limit);
    let mut texts: HashMap<String, String> = HashMap::new();
    let results = scored
        .into_iter()
        .map(|(score, p, s, e)| {
            let CheckedRow { meta: m, digest, .. } = &manifests[&p];
            if !texts.contains_key(&p) {
                let (text, actual) = store::checked_markdown(None, &store::document(&root_abs, &p)?, &p, Some(m))?;
                if actual != *digest {
                    return Err(REBUILD.to_string());
                }
                texts.insert(p.clone(), text);
            }
            let text = &texts[&p];
            let lines = store::split_lines(text);
            if e > lines.len() { return Err(REBUILD.to_string()); }
            let first = lines.iter().skip(s - 1).take(e + 1 - s).map(|l| l.trim()).find(|l| !l.is_empty()).unwrap_or("");
            let mut hit = json!({"md_path": p, "start": s, "end": e, "score": score, "first_line": first,
                   "md_sha256": digest, "raw_sha256": m.raw_sha256, "vendor": m.vendor, "tool": m.tool, "version": m.version, "is_latest": m.is_latest});
            // identical Markdown can carry different imported figures, so federation keeps them apart
            if let Some(images) = m.docling_version.strip_prefix("markdown-images-") {
                hit["image_digest"] = json!(images);
            }
            Ok(hit)
        })
        .collect::<Result<Vec<_>, String>>()?;
    for input in folders {
        let path = root_abs.join(&input.folder).join("manifest.tsv");
        if fs::read_to_string(path).map_err(|_| REBUILD)? != input.manifest.text {
            return Err(REBUILD.into());
        }
    }
    Ok((results, warnings, counts))
}

#[test]
fn mapping_reused_until_index_changes() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    for name in ["meta.json", "chunks.tsv", "vectors.f32"] {
        fs::write(dir.join(name), b"test").unwrap();
    }
    let first = vectors(dir).unwrap();
    assert!(Arc::ptr_eq(&first, &vectors(dir).unwrap()));
    fs::write(dir.join("next"), b"new data").unwrap();
    fs::rename(dir.join("next"), dir.join("vectors.f32")).unwrap();
    let second = vectors(dir).unwrap();
    assert_eq!(&first.data[..], b"test");
    assert_eq!(&second.data[..], b"new data");
}

#[test]
fn parallel_top_k_matches_stable_full_sort() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let rows = ["b.md", "a.md"]
        .map(|path| {
            let meta = store::Meta {
                md_path: path.into(),
                is_latest: true,
                ..Default::default()
            };
            (
                path.to_string(),
                CheckedRow {
                    meta: Arc::new(meta),
                    digest: String::new(),
                    available: true,
                },
            )
        })
        .into_iter()
        .collect();
    let mut tsv = String::from("md_path\tstart\tend\n");
    let mut data = Vec::new();
    let mut reference = Vec::new();
    for i in 0..16_411 {
        let path = ["b.md", "a.md"][i % 2];
        let start = 1 + (i % 7);
        let end = i + 8;
        let value = (i % 13) as f32 / 13.0;
        data.extend(value.to_le_bytes());
        tsv.push_str(&format!("{path}\t{start}\t{end}\n"));
        reference.push((round6(value as f64), path.to_owned(), start, end));
    }
    fs::write(dir.join("chunks.tsv"), &tsv).unwrap();
    fs::write(dir.join("meta.json"), "{}").unwrap();
    fs::write(dir.join("vectors.f32"), data).unwrap();
    let mapping = vectors(dir).unwrap();
    let opts = store::GrepOpts {
        filters: &Filters::default(),
        versions: &[],
        all_versions: false,
        ignore_case: false,
        files_only: false,
        count_only: false,
        context: 0,
    };
    retain_best(&mut reference, usize::MAX);
    for k in [0, 1, 10, 2000, 20_000] {
        let got = score_chunks(&tsv, &mapping.data, 1, &rows, &[1.0], &opts, k).unwrap();
        assert_eq!(got, reference[..k.min(reference.len())]);
    }
}

#[test]
fn health_stamp_distinguishes_sibling_paths() {
    let tmp = tempfile::tempdir().unwrap();
    let folder = tmp.path().join("docs/v/t/v1");
    fs::create_dir_all(&folder).unwrap();
    let key = |name: &str| {
        fs::write(folder.join(name), b"text").unwrap();
        Filters::local(&format!("/docs/v/t/v1/{name}")).unwrap()
    };
    let a = key("a.md");
    let b = key("b.md");
    let first = stamp(tmp.path(), &a).unwrap();
    let second = stamp(tmp.path(), &b).unwrap();
    assert!(first.files == second.files);
    assert!(first != second);
}
