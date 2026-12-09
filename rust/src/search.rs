//! Semantic search over the index `docrag-ingest` builds (on only with `search = true` in docrag.toml).
//! One index per manifest folder, in `<folder>/.docrag-index/`:
//!   meta.json    {"dim", "model", "signature"}
//!   chunks.tsv   md_path, start, end (1-based line range)
//!   vectors.f32  little-endian f32, one L2-normalised row per chunk
//! Queries are embedded here with the same model files the Python side used for the documents.

use crate::store;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs;
use std::path::Path;
#[cfg(feature = "onnx")]
use std::path::PathBuf;
use walkdir::WalkDir;

pub const INDEX_DIR: &str = ".docrag-index";
pub const DEFAULT_MODEL: &str = "bge-small-en-v1.5";
const HASH_DIM: usize = 256;

pub fn model_name() -> String {
    std::env::var("DOCRAG_EMBED_MODEL").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| DEFAULT_MODEL.to_string())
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
    let home = std::env::var("HOME").or_else(|_| std::env::var("USERPROFILE")).unwrap_or_else(|_| ".".into());
    PathBuf::from(home).join(".cache").join("fastembed")
}

impl Embedder {
    pub fn load() -> Result<Self, String> {
        match model_name().as_str() {
            "hash" => Ok(Embedder::Hash),
            #[cfg(not(feature = "onnx"))]
            DEFAULT_MODEL => Err("this docrag build has no local search model (static build); use a docrag server for search".into()),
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
            Embedder::Onnx(m) => m.embed(texts.to_vec(), Some(32)).map_err(|e| format!("embedding error: {e}"))?,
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
    for tok in lower.split(|c: char| !c.is_ascii_alphanumeric()).filter(|t| !t.is_empty()) {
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

fn walk_dirs(root: &Path) -> impl Iterator<Item = walkdir::DirEntry> {
    WalkDir::new(root)
        .sort_by_file_name()
        .into_iter()
        .filter_entry(|e| e.depth() == 0 || e.file_name() == INDEX_DIR || !store::is_hidden(&e.file_name().to_string_lossy()))
        .filter_map(|e| e.ok())
}

pub fn has_index(md_root: &Path) -> bool {
    walk_dirs(md_root).any(|e| e.file_type().is_dir() && e.file_name() == INDEX_DIR)
}

fn read_meta(dir: &Path) -> Option<Value> {
    serde_json::from_str(&fs::read_to_string(dir.join(INDEX_DIR).join("meta.json")).ok()?).ok()
}

pub struct SearchOpts<'a> {
    pub limit: usize,
    pub versions: &'a [String],
    pub all_versions: bool,
}

fn round6(x: f64) -> f64 {
    (x * 1e6 + 0.5).floor() / 1e6
}

/// Ranked hits from one local store.
pub fn local_search(md_root: &Path, query_vec: &[f32], o: &SearchOpts) -> Vec<Value> {
    let Ok(root_abs) = fs::canonicalize(md_root) else { return Vec::new() };
    let manifests = store::load_all_manifests(&root_abs);
    let model = model_name();
    let opts = store::GrepOpts {
        subdir: "", vendor: None, tool: None, versions: o.versions, all_versions: o.all_versions,
        ignore_case: false, files_only: false, count_only: false, context: 0,
    };
    let mut scored: Vec<(f64, String, usize, usize)> = Vec::new();
    for e in walk_dirs(&root_abs).filter(|e| e.file_type().is_dir() && e.file_name() == INDEX_DIR) {
        let dir = e.path();
        let Some(meta) = dir.parent().and_then(read_meta) else { continue };
        let dim = meta["dim"].as_u64().unwrap_or(0) as usize;
        if meta["model"] != json!(model) || dim != query_vec.len() {
            continue;
        }
        let (Ok(tsv), Ok(bin)) = (fs::read_to_string(dir.join("chunks.tsv")), fs::read(dir.join("vectors.f32"))) else { continue };
        for (i, line) in tsv.lines().skip(1).enumerate() {
            let f: Vec<&str> = line.split('\t').collect();
            if f.len() < 3 || (i + 1) * dim * 4 > bin.len() {
                continue;
            }
            let Some(m) = manifests.get(f[0]) else { continue };
            if !store::passes_filters(m, &opts) {
                continue;
            }
            let row = &bin[i * dim * 4..(i + 1) * dim * 4];
            let mut dot = 0f64;
            for (k, q) in query_vec.iter().enumerate() {
                let x = f32::from_le_bytes(row[k * 4..k * 4 + 4].try_into().unwrap());
                dot += (x as f64) * (*q as f64);
            }
            scored.push((round6(dot), f[0].to_string(), f[1].parse().unwrap_or(1), f[2].parse().unwrap_or(1)));
        }
    }
    scored.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.cmp(&b.1)).then_with(|| a.2.cmp(&b.2)));
    scored.truncate(o.limit);
    let mut texts: HashMap<String, String> = HashMap::new();
    scored
        .into_iter()
        .map(|(score, p, s, e)| {
            let text = texts.entry(p.clone()).or_insert_with(|| store::read_text_maybe_zst(&root_abs.join(&p)).unwrap_or_default());
            let lines = store::split_lines(text);
            let first = lines.iter().skip(s - 1).take(e + 1 - s).map(|l| l.trim()).find(|l| !l.is_empty()).unwrap_or("");
            let m = &manifests[&p];
            json!({"md_path": p, "start": s, "end": e, "score": score, "first_line": first,
                   "raw_sha256": m.raw_sha256, "vendor": m.vendor, "tool": m.tool, "version": m.version, "is_latest": m.is_latest})
        })
        .collect()
}
