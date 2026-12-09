//! Pure-Rust in-memory document database with:
//! - Same taxonomy, priority, and Row-Level Security (RLS) parity as PostgreSQL
//! - Parallel `rayon` regex grep directly in RAM (single-digit ms across 12k+ docs)
//! - Single-file `zstd`-compressed atomic snapshot flush & restore (SQLite-like durability)

use rayon::prelude::*;
use regex::RegexBuilder;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs;
use std::io::{Read, Write};
use std::path::Path;
use walkdir::WalkDir;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DocRow {
    pub id: u64,
    pub path: String,
    pub category: String,
    pub vendor: String,
    pub tool: String,
    pub version: String,
    #[serde(default = "default_true")]
    pub is_latest: bool,
    pub priority: f32,
    pub visibility: String, // "public" | "private"
    pub allowed_users: Vec<String>,
    pub allowed_groups: Vec<String>,
    pub sha256: String,
    pub title: String,
    pub headings: String,
    pub body_md: String,
}

pub fn default_true() -> bool { true }

#[derive(Debug, Default, Serialize, Deserialize)]
pub struct MemDb {
    next_id: u64,
    docs: BTreeMap<String, DocRow>,
}

#[derive(Debug, Clone, Default)]
pub struct CallerCtx {
    pub user: String,
    pub groups: Vec<String>,
    pub role: String, // "reader" | "writer" | "admin"
}

impl CallerCtx {
    pub fn can_read(&self, d: &DocRow) -> bool {
        if self.role == "admin" || d.visibility == "public" {
            return true;
        }
        if !self.user.is_empty() && d.allowed_users.iter().any(|u| u == &self.user) {
            return true;
        }
        self.groups.iter().any(|g| d.allowed_groups.iter().any(|ag| ag == g))
    }

    pub fn can_write(&self, path: &str) -> bool {
        if self.role == "admin" || self.role == "writer" {
            return true;
        }
        !self.user.is_empty() && path.starts_with(&format!("user/{}/", self.user))
    }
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
            h.update(d.sha256.as_bytes());
        }
        format!("{:x}", h.finalize())[..16].to_string()
    }

    /// Atomic single-file zstd-3 flush to disk (write temp -> flush -> rename).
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

    /// Restore from single-file zstd snapshot.
    pub fn load_snapshot(snap_path: &Path) -> Result<Self, String> {
        let file = fs::File::open(snap_path).map_err(|e| e.to_string())?;
        let dec = zstd::stream::read::Decoder::new(file).map_err(|e| e.to_string())?;
        serde_json::from_reader(dec).map_err(|e| e.to_string())
    }

    /// Hydrate in-memory DB from a canonical `md/` directory (handles `.md`, `.md.zst`, `.csv`, `.txt`).
    pub fn load_from_md_dir(md_root: &Path) -> Result<Self, String> {
        let root_abs = fs::canonicalize(md_root).map_err(|e| e.to_string())?;
        let files: Vec<std::path::PathBuf> = WalkDir::new(&root_abs)
            .into_iter()
            .filter_map(|e| e.ok())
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
                if rel.starts_with('.') || rel == "manifest.tsv" {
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
                let parts: Vec<&str> = rel.split('/').collect();
                let (cat, vendor, tool, ver) = match parts.as_slice() {
                    ["feedback", ..] => ("feedback", "general", "general", "latest"),
                    ["internal", ..] => ("internal", "general", "general", "latest"),
                    [c, v, t, ver, ..] if *c == "docs" || *c == "src" => (*c, *v, *t, *ver),
                    _ => ("docs", "general", "general", "latest"),
                };
                Some(make_row(0, &rel, cat, vendor, tool, ver, "public", &[], &[], &body))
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

    pub fn upsert(
        &mut self,
        caller: &CallerCtx,
        path: &str,
        category: &str,
        vendor: &str,
        tool: &str,
        version: &str,
        is_latest: bool,
        visibility: &str,
        allowed_users: &[String],
        allowed_groups: &[String],
        body_md: &str,
    ) -> Result<serde_json::Value, String> {
        if !caller.can_write(path) {
            return Err("access denied by RLS write policy".to_string());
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
        let mut row = make_row(id, path, category, vendor, tool, version, visibility, allowed_users, allowed_groups, body_md);
        row.is_latest = is_latest;
        let sha_short = row.sha256[..16].to_string();
        self.docs.insert(path.to_string(), row);
        Ok(serde_json::json!({"path": path, "version": version, "is_latest": is_latest, "sha256": sha_short, "visibility": visibility}))
    }

    pub fn ls(&self, caller: &CallerCtx, subdir: &str) -> Vec<String> {
        let prefix = if subdir.is_empty() || subdir == "." || subdir == "/" {
            String::new()
        } else {
            format!("{}/", subdir.trim_matches('/'))
        };
        let mut entries = std::collections::BTreeSet::new();
        for d in self.docs.values().filter(|d| caller.can_read(d)) {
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

    pub fn stat(&self, caller: &CallerCtx, path: &str) -> serde_json::Value {
        let norm = path.trim_start_matches('/');
        let Some(d) = self.docs.get(norm) else {
            return serde_json::json!({"path": norm, "error": "not found"});
        };
        if !caller.can_read(d) {
            return serde_json::json!({"path": norm, "error": "not found or access denied"});
        }
        serde_json::json!({
            "path": d.path,
            "category": d.category,
            "vendor": d.vendor,
            "tool": d.tool,
            "version": d.version,
            "is_latest": d.is_latest,
            "priority": d.priority,
            "visibility": d.visibility,
            "lines": d.body_md.lines().count(),
            "bytes": d.body_md.len(),
            "sha256": d.sha256,
            "title": d.title,
        })
    }

    pub fn grep(
        &self,
        caller: &CallerCtx,
        pattern: &str,
        subdir: &str,
        version: Option<&str>,
        all_versions: bool,
        files_only: bool,
        count_only: bool,
        context: usize,
        per_file: usize,
        max_matches: usize,
    ) -> Result<Vec<String>, String> {
        let re = RegexBuilder::new(pattern)
            .case_insensitive(true)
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
            .filter(|d| caller.can_read(d))
            .filter(|d| sub_prefix.is_empty() || d.path.starts_with(&sub_prefix))
            .filter(|d| {
                if let Some(v) = version {
                    d.version.eq_ignore_ascii_case(v)
                } else if all_versions {
                    true
                } else {
                    d.is_latest
                }
            })
            .collect();

        let mut hits: Vec<(f32, String)> = candidates
            .par_iter()
            .flat_map_iter(|d| {
                let mut local = Vec::new();
                let lines: Vec<&str> = d.body_md.lines().collect();
                let mut matched = 0usize;
                let mut extra = 0usize;
                for (idx, line) in lines.iter().enumerate() {
                    if re.is_match(line) {
                        if files_only {
                            local.push((d.priority, d.path.clone()));
                            return local;
                        }
                        if count_only {
                            matched += 1;
                            continue;
                        }
                        if per_file == 0 || matched < per_file {
                            let s = idx.saturating_sub(context);
                            let e = (idx + context).min(lines.len().saturating_sub(1));
                            for j in s..=e {
                                let sep = if j == idx { ':' } else { '-' };
                                local.push((d.priority, format!("{}{sep}{}{sep}{}", d.path, j + 1, lines[j])));
                            }
                            matched += 1;
                        } else {
                            extra += 1;
                        }
                    }
                }
                if count_only {
                    if matched > 0 {
                        local.push((d.priority, format!("{}:{matched}", d.path)));
                    }
                    return local;
                }
                if extra > 0 {
                    local.push((
                        d.priority,
                        format!("{}:... (+{extra} more matches; narrow pattern or raise --per-file)", d.path),
                    ));
                }
                local
            })
            .collect();

        hits.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
        if max_matches > 0 {
            hits.truncate(max_matches);
        }
        Ok(hits.into_iter().map(|(_, s)| s).collect())
    }

    pub fn read(&self, caller: &CallerCtx, path: &str, start: usize, end: usize) -> serde_json::Value {
        let norm = path.trim_start_matches('/');
        let Some(d) = self.docs.get(norm) else {
            return serde_json::json!({"path": norm, "error": "not found"});
        };
        if !caller.can_read(d) {
            return serde_json::json!({"path": norm, "error": "not found or access denied"});
        }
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
            "path": norm, "vendor": d.vendor, "tool": d.tool, "version": d.version,
            "is_latest": d.is_latest, "category": d.category,
            "start": s, "end": e, "total_lines": total, "lines": lines
        })
    }

    pub fn manifest_tsv(&self, caller: &CallerCtx) -> String {
        let mut out = String::from("doc_id\tpriority\tcategory\tvendor\ttool\tversion\tmd_path\traw_path\ttitle\theadings\n");
        for d in self.docs.values().filter(|d| caller.can_read(d)) {
            out.push_str(&format!(
                "{}\t{:.1}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\n",
                d.id, d.priority, d.category, d.vendor, d.tool, d.version, d.path, d.path, d.title, d.headings
            ));
        }
        out
    }
}

fn make_row(
    id: u64,
    path: &str,
    category: &str,
    vendor: &str,
    tool: &str,
    version: &str,
    visibility: &str,
    allowed_users: &[String],
    allowed_groups: &[String],
    body_md: &str,
) -> DocRow {
    let mut h = Sha256::new();
    h.update(body_md.as_bytes());
    let sha256 = format!("{:x}", h.finalize());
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
    let mut priority: f32 = match category {
        "feedback" => 3.0,
        "internal" => 2.0,
        _ => 1.0,
    };
    if path.starts_with("user/") {
        priority *= 10.0;
    }
    DocRow {
        id,
        path: path.to_string(),
        category: category.to_string(),
        vendor: vendor.to_string(),
        tool: tool.to_string(),
        version: version.to_string(),
        is_latest: true,
        priority,
        visibility: visibility.to_string(),
        allowed_users: allowed_users.to_vec(),
        allowed_groups: allowed_groups.to_vec(),
        sha256,
        title,
        headings: heads.join(" | "),
        body_md: body_md.to_string(),
    }
}
