//! Pure-Rust in-memory document database:
//! - Parallel `rayon` regex grep directly in RAM (single-digit ms across 12k+ docs)
//! - Single-file `zstd`-compressed atomic snapshot flush & restore
//! - Per-folder manifest hydration (silently skips unreadable folders)
//! - Explicit version selection (latest by default, repeatable --version, --all-versions)
//! - Auth is handled outside docrag (one server per user group).

use crate::pg::{find_nearby_figure, GrepMatch};
use rayon::prelude::*;
use regex::RegexBuilder;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs;
use std::io::{Read, Write};
use std::path::Path;
use walkdir::WalkDir;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DocRow {
    pub id: u64,
    pub path: String,
    #[serde(default)]
    pub raw_path: String,
    #[serde(default)]
    pub raw_sha256: String,
    pub category: String,
    pub vendor: String,
    pub tool: String,
    pub version: String,
    #[serde(default = "default_true")]
    pub is_latest: bool,
    pub priority: f32,
    #[serde(default)]
    pub docling_version: String,
    #[serde(default)]
    pub source_url: String,
    #[serde(default)]
    pub source_version: String,
    pub title: String,
    pub headings: String,
    pub body_md: String,
}

pub fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Default)]
pub struct ManifestMeta {
    pub md_path: String,
    pub raw_path: String,
    pub raw_sha256: String,
    pub category: String,
    pub vendor: String,
    pub tool: String,
    pub version: String,
    pub is_latest: bool,
    pub priority: f32,
    pub docling_version: String,
    pub source_url: String,
    pub source_version: String,
    pub title: String,
    pub headings: String,
}

pub fn parse_manifest_tsv(text: &str) -> Vec<ManifestMeta> {
    let mut lines = text.lines();
    let Some(header) = lines.next() else {
        return Vec::new();
    };
    let cols: Vec<&str> = header.split('\t').collect();
    let idx = |name: &str| cols.iter().position(|c| *c == name);

    let i_md = idx("md_path");
    let i_raw = idx("raw_path");
    let i_sha = idx("raw_sha256");
    let i_cat = idx("category");
    let i_ven = idx("vendor");
    let i_tool = idx("tool");
    let i_ver = idx("version");
    let i_lat = idx("is_latest");
    let i_prio = idx("priority");
    let i_dl = idx("docling_version");
    let i_surl = idx("source_url");
    let i_sver = idx("source_version");
    let i_title = idx("title");
    let i_heads = idx("headings");

    let mut out = Vec::new();
    for line in lines {
        if line.trim().is_empty() {
            continue;
        }
        let parts: Vec<&str> = line.split('\t').collect();
        let get = |i: Option<usize>| i.and_then(|k| parts.get(k)).copied().unwrap_or("").to_string();
        let md_path = get(i_md);
        if md_path.is_empty() {
            continue;
        }
        let is_latest = match get(i_lat).to_ascii_lowercase().as_str() {
            "false" | "0" | "no" => false,
            _ => true,
        };
        let priority = get(i_prio).parse::<f32>().unwrap_or(1.0);
        out.push(ManifestMeta {
            md_path,
            raw_path: get(i_raw),
            raw_sha256: get(i_sha),
            category: get(i_cat),
            vendor: get(i_ven),
            tool: get(i_tool),
            version: get(i_ver),
            is_latest,
            priority,
            docling_version: get(i_dl),
            source_url: get(i_surl),
            source_version: get(i_sver),
            title: get(i_title),
            headings: get(i_heads),
        });
    }
    out
}

/// Load all per-folder `manifest.tsv` files under `md_root` (silently skipping unreadable dirs).
pub fn load_all_manifests(md_root: &Path) -> HashMap<String, ManifestMeta> {
    let mut map = HashMap::new();
    let Ok(entries) = fs::read_dir(md_root) else {
        return map;
    };
    // Legacy root manifest.tsv (fallback only)
    let root_m = md_root.join("manifest.tsv");
    if let Ok(text) = fs::read_to_string(&root_m) {
        for m in parse_manifest_tsv(&text) {
            map.insert(m.md_path.clone(), m);
        }
    }
    // Per-folder manifests (authoritative — override root if present)
    for entry in entries.flatten() {
        let p = entry.path();
        if !p.is_dir() {
            continue;
        }
        let name = entry.file_name().to_string_lossy().to_string();
        if name.starts_with('.') {
            continue;
        }
        let mp = p.join("manifest.tsv");
        if let Ok(text) = fs::read_to_string(&mp) {
            for m in parse_manifest_tsv(&text) {
                map.insert(m.md_path.clone(), m);
            }
        }
    }
    map
}

#[derive(Debug, Default, Serialize, Deserialize)]
pub struct MemDb {
    next_id: u64,
    docs: BTreeMap<String, DocRow>,
}

impl MemDb {
    pub fn len(&self) -> usize {
        self.docs.len()
    }

    pub fn total_bytes(&self) -> usize {
        self.docs.values().map(|d| d.body_md.len()).sum()
    }

    pub fn etag(&self) -> String {
        let mut h = Sha256::new();
        for (k, d) in &self.docs {
            h.update(k.as_bytes());
            h.update(d.raw_sha256.as_bytes());
            h.update(if d.is_latest { b"1" } else { b"0" });
        }
        format!("{:x}", h.finalize())[..16].to_string()
    }

    /// Atomic single-file zstd-3 flush to disk (write temp -> flush -> sync -> rename).
    pub fn save_snapshot(&self, snap_path: &Path) -> Result<u64, String> {
        if let Some(parent) = snap_path.parent() {
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let tmp = snap_path.with_extension("zst.tmp");
        let file = fs::File::create(&tmp).map_err(|e| e.to_string())?;
        let mut enc = zstd::stream::write::Encoder::new(file, 3).map_err(|e| e.to_string())?;
        serde_json::to_writer(&mut enc, self).map_err(|e| e.to_string())?;
        let mut inner = enc.finish().map_err(|e| e.to_string())?;
        inner.flush().map_err(|e| e.to_string())?;
        let _ = inner.sync_all();
        drop(inner);
        fs::rename(&tmp, snap_path).map_err(|e| e.to_string())?;
        Ok(fs::metadata(snap_path).map(|m| m.len()).unwrap_or(0))
    }

    pub fn load_snapshot(snap_path: &Path) -> Result<Self, String> {
        let file = fs::File::open(snap_path).map_err(|e| e.to_string())?;
        let dec = zstd::stream::read::Decoder::new(file).map_err(|e| e.to_string())?;
        serde_json::from_reader(dec).map_err(|e| e.to_string())
    }

    /// Hydrate in-memory DB from a canonical `md/` directory (handles `.md`, `.md.zst`, `.csv`, `.txt`).
    pub fn load_from_md_dir(md_root: &Path) -> Result<Self, String> {
        let root_abs = fs::canonicalize(md_root).map_err(|e| e.to_string())?;
        let manifests = load_all_manifests(&root_abs);

        let files: Vec<std::path::PathBuf> = WalkDir::new(&root_abs)
            .into_iter()
            .filter_map(|e| e.ok()) // silently skips unreadable folders
            .filter(|e| e.file_type().is_file())
            .map(|e| e.into_path())
            .filter(|p| {
                let ext = p.extension().and_then(|s| s.to_str()).map(|s| s.to_ascii_lowercase());
                matches!(ext.as_deref(), Some("md" | "csv" | "txt" | "zst"))
            })
            .collect();

        let rows: Vec<DocRow> = files
            .par_iter()
            .filter_map(|p| {
                let rel = p.strip_prefix(&root_abs).ok()?.to_string_lossy().replace('\\', "/");
                if rel.starts_with('.') || rel.ends_with("/manifest.tsv") || rel == "manifest.tsv" {
                    return None;
                }
                let body = if p.extension().and_then(|s| s.to_str()).map(|s| s.eq_ignore_ascii_case("zst")).unwrap_or(false) {
                    let f = fs::File::open(p).ok()?;
                    let mut dec = zstd::stream::read::Decoder::new(f).ok()?;
                    let mut s = String::new();
                    dec.read_to_string(&mut s).ok()?;
                    s
                } else {
                    fs::read_to_string(p).ok()?
                };
                if let Some(meta) = manifests.get(&rel) {
                    let mut row = make_row(
                        0,
                        &rel,
                        &meta.raw_path,
                        &meta.raw_sha256,
                        if meta.category.is_empty() { "docs" } else { &meta.category },
                        if meta.vendor.is_empty() { "general" } else { &meta.vendor },
                        if meta.tool.is_empty() { "general" } else { &meta.tool },
                        if meta.version.is_empty() { "v1.0" } else { &meta.version },
                        meta.is_latest,
                        &meta.docling_version,
                        &meta.source_url,
                        &meta.source_version,
                        &body,
                    );
                    if !meta.title.is_empty() {
                        row.title = meta.title.clone();
                    }
                    if !meta.headings.is_empty() {
                        row.headings = meta.headings.clone();
                    }
                    Some(row)
                } else {
                    let parts: Vec<&str> = rel.split('/').collect();
                    let (cat, vendor, tool, ver) = match parts.as_slice() {
                        ["feedback", ..] => ("feedback", "general", "general", "v1.0"),
                        ["internal", ..] => ("internal", "general", "general", "v1.0"),
                        [c, v, t, ver, ..] if *c == "docs" || *c == "src" => (*c, *v, *t, *ver),
                        _ => ("docs", "general", "general", "v1.0"),
                    };
                    Some(make_row(0, &rel, "", "", cat, vendor, tool, ver, true, "", "", "", &body))
                }
            })
            .collect();

        let mut db = MemDb::default();
        for mut r in rows {
            db.next_id += 1;
            r.id = db.next_id;
            db.docs.insert(r.path.clone(), r);
        }
        Ok(db)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn upsert(
        &mut self,
        path: &str,
        raw_path: &str,
        raw_sha256: &str,
        category: &str,
        vendor: &str,
        tool: &str,
        version: &str,
        is_latest: bool,
        replace: bool,
        docling_version: &str,
        source_url: &str,
        source_version: &str,
        body_md: &str,
    ) -> Result<serde_json::Value, String> {
        let sha = if raw_sha256.is_empty() {
            let mut h = Sha256::new();
            h.update(body_md.as_bytes());
            format!("{:x}", h.finalize())
        } else {
            raw_sha256.to_string()
        };
        if let Some(existing) = self.docs.get(path) {
            if existing.raw_sha256 == sha {
                return Ok(serde_json::json!({
                    "status": "already_ingested", "path": path, "version": version, "raw_sha256": sha
                }));
            }
            if !replace {
                return Err(format!("{version} already exists at {path} with a different hash; pass --replace to overwrite"));
            }
        }
        if is_latest {
            for d in self.docs.values_mut() {
                if d.category == category && d.vendor == vendor && d.tool == tool && d.version != version {
                    d.is_latest = false;
                }
            }
        }
        let id = self.docs.get(path).map(|d| d.id).unwrap_or_else(|| {
            self.next_id += 1;
            self.next_id
        });
        let row = make_row(
            id, path, raw_path, &sha, category, vendor, tool, version, is_latest,
            docling_version, source_url, source_version, body_md,
        );
        self.docs.insert(path.to_string(), row);
        Ok(serde_json::json!({
            "status": "ingested", "path": path, "raw_path": raw_path, "version": version,
            "is_latest": is_latest, "raw_sha256": sha
        }))
    }

    pub fn ls(&self, subdir: &str) -> Vec<String> {
        let prefix = if subdir.is_empty() || subdir == "." || subdir == "/" {
            String::new()
        } else {
            format!("{}/", subdir.trim_matches('/'))
        };
        let mut entries = BTreeSet::new();
        for d in self.docs.values() {
            if let Some(rest) = d.path.strip_prefix(&prefix) {
                if let Some((dir, _)) = rest.split_once('/') {
                    entries.insert(format!("{dir}/"));
                } else {
                    entries.insert(rest.to_string());
                }
            }
        }
        entries.into_iter().collect()
    }

    pub fn stat(&self, path: &str) -> serde_json::Value {
        let norm = path.trim_start_matches('/');
        let Some(d) = self.docs.get(norm) else {
            return serde_json::json!({"path": norm, "error": "not found"});
        };
        let mut ver_map: BTreeMap<String, bool> = BTreeMap::new();
        for other in self.docs.values() {
            if other.vendor == d.vendor && other.tool == d.tool {
                ver_map
                    .entry(other.version.clone())
                    .and_modify(|v| *v = *v || other.is_latest)
                    .or_insert(other.is_latest);
            }
        }
        let versions: Vec<serde_json::Value> = ver_map
            .into_iter()
            .map(|(v, lat)| serde_json::json!({"version": v, "is_latest": lat}))
            .collect();
        serde_json::json!({
            "path": d.path,
            "raw_path": d.raw_path,
            "raw_sha256": d.raw_sha256,
            "category": d.category,
            "vendor": d.vendor,
            "tool": d.tool,
            "version": d.version,
            "is_latest": d.is_latest,
            "versions": versions,
            "priority": d.priority,
            "docling_version": d.docling_version,
            "source_url": d.source_url,
            "source_version": d.source_version,
            "lines": d.body_md.lines().count(),
            "bytes": d.body_md.len(),
            "title": d.title,
        })
    }

    #[allow(clippy::too_many_arguments)]
    pub fn grep(
        &self,
        pattern: &str,
        subdir: &str,
        vendor: Option<&str>,
        tool: Option<&str>,
        versions: &[String],
        all_versions: bool,
        case_sensitive: bool,
        files_only: bool,
        count_only: bool,
        context: usize,
    ) -> Result<Vec<GrepMatch>, String> {
        let re = RegexBuilder::new(pattern)
            .case_insensitive(!case_sensitive)
            .build()
            .map_err(|e| format!("invalid regex: {e}"))?;
        let sub_prefix = if subdir.is_empty() {
            String::new()
        } else {
            format!("{}/", subdir.trim_matches('/'))
        };

        let candidates: Vec<&DocRow> = self
            .docs
            .values()
            .filter(|d| sub_prefix.is_empty() || d.path.starts_with(&sub_prefix))
            .filter(|d| vendor.map(|v| d.vendor.eq_ignore_ascii_case(v)).unwrap_or(true))
            .filter(|d| tool.map(|t| d.tool.eq_ignore_ascii_case(t)).unwrap_or(true))
            .filter(|d| {
                if !versions.is_empty() {
                    versions.iter().any(|v| d.version.eq_ignore_ascii_case(v))
                } else if all_versions {
                    true
                } else {
                    d.is_latest
                }
            })
            .collect();

        let mut matches: Vec<GrepMatch> = candidates
            .par_iter()
            .filter_map(|d| {
                let lines: Vec<&str> = d.body_md.lines().collect();
                let mut hit_lines = Vec::new();
                let mut matched = 0usize;
                for (idx, line) in lines.iter().enumerate() {
                    if re.is_match(line) {
                        matched += 1;
                        if files_only || count_only {
                            continue;
                        }
                        let s = idx.saturating_sub(context);
                        let e = (idx + context).min(lines.len().saturating_sub(1));
                        let fig_note = find_nearby_figure(&d.path, &lines, idx);
                        for j in s..=e {
                            let sep = if j == idx { ':' } else { '-' };
                            if j == idx {
                                if let Some(ref fn_) = fig_note {
                                    hit_lines.push(format!("{}{sep}{}{sep}{} {fn_}", d.path, j + 1, lines[j]));
                                } else {
                                    hit_lines.push(format!("{}{sep}{}{sep}{}", d.path, j + 1, lines[j]));
                                }
                            } else {
                                hit_lines.push(format!("{}{sep}{}{sep}{}", d.path, j + 1, lines[j]));
                            }
                        }
                    }
                }
                if matched == 0 {
                    return None;
                }
                if files_only {
                    hit_lines.push(d.path.clone());
                } else if count_only {
                    hit_lines.push(format!("{}:{matched}", d.path));
                }
                Some(GrepMatch {
                    path: d.path.clone(),
                    raw_sha256: d.raw_sha256.clone(),
                    vendor: d.vendor.clone(),
                    tool: d.tool.clone(),
                    version: d.version.clone(),
                    is_latest: d.is_latest,
                    priority: d.priority,
                    lines: hit_lines,
                    match_count: matched,
                })
            })
            .collect();

        matches.sort_by(|a, b| b.priority.total_cmp(&a.priority).then_with(|| a.path.cmp(&b.path)));
        Ok(matches)
    }

    pub fn read(&self, path: &str, start: usize, end: usize) -> serde_json::Value {
        let norm = path.trim_start_matches('/');
        let Some(d) = self.docs.get(norm) else {
            return serde_json::json!({"path": norm, "error": "not found"});
        };
        let all: Vec<&str> = d.body_md.lines().collect();
        let total = all.len();
        let s = start.max(1);
        let e = if end == 0 { total } else { end.max(s).min(total) };
        let mut lines = Vec::new();
        if s <= total {
            for i in s..=e {
                lines.push(format!("{i}: {}", all[i - 1]));
            }
        }
        serde_json::json!({
            "path": norm, "raw_sha256": d.raw_sha256, "vendor": d.vendor, "tool": d.tool,
            "version": d.version, "is_latest": d.is_latest, "category": d.category,
            "start": s, "end": e, "total_lines": total, "lines": lines
        })
    }

    pub fn find(&self, query: &str) -> Vec<serde_json::Value> {
        let ql = query.to_ascii_lowercase();
        let mut rows: Vec<&DocRow> = self
            .docs
            .values()
            .filter(|d| {
                d.path.to_ascii_lowercase().contains(&ql)
                    || d.title.to_ascii_lowercase().contains(&ql)
                    || d.headings.to_ascii_lowercase().contains(&ql)
            })
            .collect();
        rows.sort_by(|a, b| b.priority.total_cmp(&a.priority).then_with(|| a.path.cmp(&b.path)));
        rows.into_iter()
            .map(|d| {
                serde_json::json!({
                    "md_path": d.path, "raw_path": d.raw_path, "raw_sha256": d.raw_sha256,
                    "category": d.category, "vendor": d.vendor, "tool": d.tool,
                    "version": d.version, "is_latest": d.is_latest, "priority": d.priority,
                    "title": d.title, "headings": d.headings,
                })
            })
            .collect()
    }

    pub fn sources(&self) -> Vec<serde_json::Value> {
        let mut counts: BTreeMap<(String, String, String, String), (bool, usize)> = BTreeMap::new();
        for d in self.docs.values() {
            let e = counts
                .entry((d.category.clone(), d.vendor.clone(), d.tool.clone(), d.version.clone()))
                .or_insert((false, 0));
            e.0 = e.0 || d.is_latest;
            e.1 += 1;
        }
        counts
            .into_iter()
            .map(|((cat, ven, tl, ver), (lat, docs))| {
                serde_json::json!({"category": cat, "vendor": ven, "tool": tl, "version": ver, "is_latest": lat, "docs": docs})
            })
            .collect()
    }

    pub fn manifest_tsv(&self) -> String {
        let mut out = String::from(
            "md_path\traw_path\traw_sha256\tcategory\tvendor\ttool\tversion\tis_latest\tpriority\tdocling_version\tsource_url\tsource_version\ttitle\theadings\n",
        );
        for d in self.docs.values() {
            out.push_str(&format!(
                "{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{:.1}\t{}\t{}\t{}\t{}\t{}\n",
                d.path, d.raw_path, d.raw_sha256, d.category, d.vendor, d.tool, d.version,
                d.is_latest, d.priority, d.docling_version, d.source_url, d.source_version,
                d.title, d.headings
            ));
        }
        out
    }
}

#[allow(clippy::too_many_arguments)]
fn make_row(
    id: u64,
    path: &str,
    raw_path: &str,
    raw_sha256: &str,
    category: &str,
    vendor: &str,
    tool: &str,
    version: &str,
    is_latest: bool,
    docling_version: &str,
    source_url: &str,
    source_version: &str,
    body_md: &str,
) -> DocRow {
    let sha = if raw_sha256.is_empty() {
        let mut h = Sha256::new();
        h.update(body_md.as_bytes());
        format!("{:x}", h.finalize())
    } else {
        raw_sha256.to_string()
    };
    let heads: Vec<String> = body_md
        .lines()
        .filter_map(|l| {
            let t = l.trim();
            if t.starts_with('#') {
                Some(t.trim_start_matches('#').trim().replace('\t', " "))
            } else {
                None
            }
        })
        .take(10)
        .collect();
    let title = heads
        .first()
        .cloned()
        .unwrap_or_else(|| Path::new(path).file_stem().and_then(|s| s.to_str()).unwrap_or(path).to_string());
    let priority: f32 = match category {
        "feedback" => 3.0,
        "internal" => 2.0,
        _ => 1.0,
    };
    DocRow {
        id,
        path: path.to_string(),
        raw_path: raw_path.to_string(),
        raw_sha256: sha,
        category: category.to_string(),
        vendor: vendor.to_string(),
        tool: tool.to_string(),
        version: version.to_string(),
        is_latest,
        priority,
        docling_version: docling_version.to_string(),
        source_url: source_url.to_string(),
        source_version: source_version.to_string(),
        title,
        headings: heads.join(" | "),
        body_md: body_md.to_string(),
    }
}
