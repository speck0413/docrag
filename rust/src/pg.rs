//! Pure-Rust PostgreSQL backend for docrag (zero libpq C dependency — Windows/Linux/macOS).
//! Native LZ4 TOAST compression and pg_trgm regex acceleration. Auth is handled outside docrag.

use postgres::{Client, NoTls};
use regex::RegexBuilder;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeSet, HashMap};
use std::path::Path;

const SCHEMA_SQL: &str = include_str!("../../sql/schema.sql");

#[derive(Debug, Default, Deserialize, Clone)]
pub struct PgConfig {
    #[serde(default)]
    pub dsn: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GrepMatch {
    pub path: String,
    pub raw_sha256: String,
    pub vendor: String,
    pub tool: String,
    pub version: String,
    pub is_latest: bool,
    pub priority: f32,
    pub lines: Vec<String>,
    pub match_count: usize,
}

fn connect(dsn: &str) -> Result<Client, String> {
    Client::connect(dsn, NoTls).map_err(|e| format!("postgres connect: {e}"))
}

pub fn init_schema(dsn: &str) -> Result<(), String> {
    let mut client = connect(dsn)?;
    client.batch_execute(SCHEMA_SQL).map_err(|e| format!("schema init: {e}"))
}

pub fn pg_ls(dsn: &str, subdir: &str) -> Result<Vec<String>, String> {
    let mut client = connect(dsn)?;
    let prefix = if subdir.is_empty() || subdir == "." || subdir == "/" {
        String::new()
    } else {
        format!("{}/", subdir.trim_matches('/'))
    };
    let like = format!("{prefix}%");
    let rows = client
        .query("SELECT path FROM documents WHERE path LIKE $1 ORDER BY path ASC", &[&like])
        .map_err(|e| format!("pg_ls: {e}"))?;
    let mut entries = BTreeSet::new();
    for r in rows {
        let p: String = r.get(0);
        if let Some(rest) = p.strip_prefix(&prefix) {
            if let Some((dir, _)) = rest.split_once('/') {
                entries.insert(format!("{dir}/"));
            } else {
                entries.insert(rest.to_string());
            }
        }
    }
    Ok(entries.into_iter().collect())
}

pub fn pg_stat(dsn: &str, paths: &[String]) -> Result<Vec<serde_json::Value>, String> {
    let mut client = connect(dsn)?;
    let rows = client
        .query(
            "SELECT path, raw_path, raw_sha256, category, vendor, tool, version, is_latest, priority, \
                    docling_version, source_url, source_version, title, body_md \
             FROM documents WHERE path = ANY($1)",
            &[&paths],
        )
        .map_err(|e| format!("pg_stat: {e}"))?;
    let mut by_path = HashMap::new();
    for r in rows {
        let path: String = r.get(0);
        let vendor: String = r.get(4);
        let tool: String = r.get(5);
        let body: String = r.get(13);
        let vrows = client
            .query(
                "SELECT DISTINCT version, is_latest FROM documents WHERE vendor = $1 AND tool = $2 ORDER BY version ASC",
                &[&vendor, &tool],
            )
            .unwrap_or_default();
        let versions: Vec<serde_json::Value> = vrows
            .into_iter()
            .map(|vr| serde_json::json!({"version": vr.get::<_, String>(0), "is_latest": vr.get::<_, bool>(1)}))
            .collect();
        by_path.insert(
            path.clone(),
            serde_json::json!({
                "path": path,
                "raw_path": r.get::<_, String>(1),
                "raw_sha256": r.get::<_, String>(2),
                "category": r.get::<_, String>(3),
                "vendor": vendor,
                "tool": tool,
                "version": r.get::<_, String>(6),
                "is_latest": r.get::<_, bool>(7),
                "versions": versions,
                "priority": r.get::<_, f32>(8),
                "docling_version": r.get::<_, String>(9),
                "source_url": r.get::<_, String>(10),
                "source_version": r.get::<_, String>(11),
                "title": r.get::<_, String>(12),
                "lines": body.lines().count(),
                "bytes": body.len(),
            }),
        );
    }
    Ok(paths
        .iter()
        .map(|p| by_path.get(p).cloned().unwrap_or_else(|| serde_json::json!({"path": p, "error": "not found"})))
        .collect())
}

pub fn find_nearby_figure(doc_path: &str, lines: &[&str], idx: usize) -> Option<String> {
    let start = idx.saturating_sub(3);
    let end = (idx + 3).min(lines.len().saturating_sub(1));
    let parent = Path::new(doc_path).parent().map(|p| p.to_string_lossy().replace('\\', "/")).unwrap_or_default();
    for j in start..=end {
        let l = lines[j];
        if let Some(pos) = l.find("![") {
            let rest = &l[pos + 2..];
            if let Some(mid) = rest.find("](") {
                let cap = &rest[..mid];
                let after = &rest[mid + 2..];
                if let Some(end_p) = after.find(')') {
                    let rel_img = &after[..end_p];
                    let full = if parent.is_empty() || rel_img.starts_with("docs/") || rel_img.starts_with("internal/") || rel_img.starts_with("feedback/") {
                        rel_img.to_string()
                    } else {
                        format!("{parent}/{rel_img}")
                    };
                    return Some(format!("[figure: {full} | {cap}]"));
                }
            }
        }
    }
    None
}

#[allow(clippy::too_many_arguments)]
pub fn pg_grep(
    dsn: &str,
    patterns: &[String],
    vendor: Option<&str>,
    tool: Option<&str>,
    versions: &[String],
    all_versions: bool,
    subdir: &str,
    case_sensitive: bool,
    files_only: bool,
    count_only: bool,
    context: usize,
) -> Result<Vec<(String, Vec<GrepMatch>)>, String> {
    let mut client = connect(dsn)?;
    let mut out = Vec::new();
    let v_str = vendor.unwrap_or("");
    let t_str = tool.unwrap_or("");
    let sub_like = if subdir.is_empty() {
        String::new()
    } else {
        format!("{}/%", subdir.trim_end_matches('/'))
    };
    let lower_vers: Vec<String> = versions.iter().map(|s| s.to_ascii_lowercase()).collect();
    let has_vers = !lower_vers.is_empty();

    for pat in patterns {
        let re = RegexBuilder::new(pat)
            .case_insensitive(!case_sensitive)
            .build()
            .map_err(|e| format!("invalid regex: {e}"))?;
        let op = if case_sensitive { "~" } else { "~*" };
        let sql = format!(
            "SELECT path, raw_sha256, vendor, tool, version, is_latest, priority, body_md \
             FROM documents \
             WHERE body_md {op} $1 \
               AND ($2 = '' OR lower(vendor) = lower($2)) \
               AND ($3 = '' OR lower(tool) = lower($3)) \
               AND ($4 = '' OR path LIKE $4) \
               AND (($5 AND lower(version) = ANY($6)) OR (NOT $5 AND ($7 OR is_latest))) \
             ORDER BY priority DESC, path ASC"
        );
        let rows = client
            .query(&sql, &[pat, &v_str, &t_str, &sub_like, &has_vers, &lower_vers, &all_versions])
            .map_err(|e| format!("pg_grep query: {e}"))?;

        let mut matches = Vec::new();
        for row in rows {
            let doc_path: String = row.get(0);
            let sha: String = row.get(1);
            let ven: String = row.get(2);
            let tl: String = row.get(3);
            let ver: String = row.get(4);
            let is_lat: bool = row.get(5);
            let prio: f32 = row.get(6);
            let body: String = row.get(7);
            let lines: Vec<&str> = body.lines().collect();
            let mut hit_lines = Vec::new();
            let mut matched = 0usize;
            for (idx, line) in lines.iter().enumerate() {
                if re.is_match(line) {
                    matched += 1;
                    if files_only || count_only {
                        continue;
                    }
                    let start = idx.saturating_sub(context);
                    let end = (idx + context).min(lines.len().saturating_sub(1));
                    let fig_note = find_nearby_figure(&doc_path, &lines, idx);
                    for j in start..=end {
                        let sep = if j == idx { ':' } else { '-' };
                        if j == idx {
                            if let Some(ref fn_) = fig_note {
                                hit_lines.push(format!("{doc_path}{sep}{}{sep}{} {fn_}", j + 1, lines[j]));
                            } else {
                                hit_lines.push(format!("{doc_path}{sep}{}{sep}{}", j + 1, lines[j]));
                            }
                        } else {
                            hit_lines.push(format!("{doc_path}{sep}{}{sep}{}", j + 1, lines[j]));
                        }
                    }
                }
            }
            if matched > 0 {
                if files_only {
                    hit_lines.push(doc_path.clone());
                } else if count_only {
                    hit_lines.push(format!("{doc_path}:{matched}"));
                }
                matches.push(GrepMatch {
                    path: doc_path,
                    raw_sha256: sha,
                    vendor: ven,
                    tool: tl,
                    version: ver,
                    is_latest: is_lat,
                    priority: prio,
                    lines: hit_lines,
                    match_count: matched,
                });
            }
        }
        out.push((pat.clone(), matches));
    }
    Ok(out)
}

pub fn pg_read(dsn: &str, specs: &[(String, usize, usize)]) -> Result<Vec<serde_json::Value>, String> {
    let mut client = connect(dsn)?;
    let paths: Vec<String> = specs.iter().map(|(p, _, _)| p.clone()).collect();
    let rows = client
        .query(
            "SELECT path, raw_sha256, vendor, tool, version, is_latest, category, body_md FROM documents WHERE path = ANY($1)",
            &[&paths],
        )
        .map_err(|e| format!("pg_read query: {e}"))?;
    let mut by_path: HashMap<String, (String, String, String, String, bool, String, String)> = HashMap::new();
    for r in rows {
        by_path.insert(r.get(0), (r.get(1), r.get(2), r.get(3), r.get(4), r.get(5), r.get(6), r.get(7)));
    }
    let mut out = Vec::new();
    for (p, start, end) in specs {
        let Some((sha, vendor, tool, version, is_latest, category, body)) = by_path.get(p) else {
            out.push(serde_json::json!({"path": p, "error": "not found"}));
            continue;
        };
        let all: Vec<&str> = body.lines().collect();
        let total = all.len();
        let s = (*start).max(1);
        let e = if *end == 0 { total } else { (*end).max(s).min(total) };
        let mut lines = Vec::new();
        if s <= total {
            for i in s..=e {
                lines.push(format!("{i}: {}", all[i - 1]));
            }
        }
        out.push(serde_json::json!({
            "path": p, "raw_sha256": sha, "vendor": vendor, "tool": tool, "version": version,
            "is_latest": is_latest, "category": category,
            "start": s, "end": e, "total_lines": total, "lines": lines
        }));
    }
    Ok(out)
}

pub fn pg_sources(dsn: &str) -> Result<Vec<serde_json::Value>, String> {
    let mut client = connect(dsn)?;
    let rows = client
        .query(
            "SELECT category, vendor, tool, version, bool_or(is_latest), count(*) \
             FROM documents GROUP BY category, vendor, tool, version \
             ORDER BY category, vendor, tool, version",
            &[],
        )
        .map_err(|e| format!("pg_sources query: {e}"))?;
    Ok(rows
        .into_iter()
        .map(|r| {
            serde_json::json!({
                "category": r.get::<_, String>(0),
                "vendor": r.get::<_, String>(1),
                "tool": r.get::<_, String>(2),
                "version": r.get::<_, String>(3),
                "is_latest": r.get::<_, bool>(4),
                "docs": r.get::<_, i64>(5),
            })
        })
        .collect())
}

pub fn pg_find(dsn: &str, queries: &[String]) -> Result<Vec<(String, Vec<serde_json::Value>)>, String> {
    let mut client = connect(dsn)?;
    let mut out = Vec::new();
    for q in queries {
        let like = format!("%{q}%");
        let rows = client
            .query(
                "SELECT path, raw_path, raw_sha256, category, vendor, tool, version, is_latest, priority, title, headings \
                 FROM documents WHERE path ILIKE $1 OR title ILIKE $1 OR headings ILIKE $1 \
                 ORDER BY priority DESC, path ASC",
                &[&like],
            )
            .map_err(|e| format!("pg_find query: {e}"))?;
        let items: Vec<serde_json::Value> = rows
            .into_iter()
            .map(|r| {
                serde_json::json!({
                    "md_path": r.get::<_, String>(0),
                    "raw_path": r.get::<_, String>(1),
                    "raw_sha256": r.get::<_, String>(2),
                    "category": r.get::<_, String>(3),
                    "vendor": r.get::<_, String>(4),
                    "tool": r.get::<_, String>(5),
                    "version": r.get::<_, String>(6),
                    "is_latest": r.get::<_, bool>(7),
                    "priority": r.get::<_, f32>(8),
                    "title": r.get::<_, String>(9),
                    "headings": r.get::<_, String>(10),
                })
            })
            .collect();
        out.push((q.clone(), items));
    }
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
pub fn pg_upsert_doc(
    dsn: &str,
    path: &str,
    raw_path: &str,
    raw_sha256: &str,
    body_md: &str,
    category: &str,
    vendor: &str,
    tool: &str,
    version: &str,
    is_latest: bool,
    replace: bool,
    docling_version: &str,
    source_url: &str,
    source_version: &str,
) -> Result<serde_json::Value, String> {
    let mut client = connect(dsn)?;
    let sha = if raw_sha256.is_empty() {
        let mut h = Sha256::new();
        h.update(body_md.as_bytes());
        format!("{:x}", h.finalize())
    } else {
        raw_sha256.to_string()
    };

    if let Ok(existing) = client.query_opt("SELECT raw_sha256 FROM documents WHERE path = $1", &[&path]) {
        if let Some(row) = existing {
            let old_sha: String = row.get(0);
            if old_sha == sha {
                return Ok(serde_json::json!({
                    "status": "already_ingested", "path": path, "version": version, "raw_sha256": sha
                }));
            }
            if !replace {
                return Err(format!("{version} already exists at {path} with a different hash; pass --replace to overwrite"));
            }
        }
    }

    if is_latest {
        let _ = client.execute(
            "UPDATE documents SET is_latest = false WHERE category = $1 AND vendor = $2 AND tool = $3 AND version <> $4",
            &[&category, &vendor, &tool, &version],
        );
    }

    let heads: Vec<String> = body_md
        .lines()
        .filter_map(|l| {
            let t = l.trim();
            if t.starts_with('#') {
                Some(t.trim_start_matches('#').trim().to_string())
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
    let headings = heads.join(" | ");
    let prio: f32 = match category {
        "feedback" => 3.0,
        "internal" => 2.0,
        _ => 1.0,
    };

    client
        .execute(
            "INSERT INTO documents \
             (path, raw_path, raw_sha256, category, vendor, tool, version, is_latest, priority, docling_version, source_url, source_version, title, headings, body_md) \
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) \
             ON CONFLICT (path) DO UPDATE SET \
               raw_path=EXCLUDED.raw_path, raw_sha256=EXCLUDED.raw_sha256, category=EXCLUDED.category, \
               vendor=EXCLUDED.vendor, tool=EXCLUDED.tool, version=EXCLUDED.version, \
               is_latest=EXCLUDED.is_latest, priority=EXCLUDED.priority, \
               docling_version=EXCLUDED.docling_version, source_url=EXCLUDED.source_url, \
               source_version=EXCLUDED.source_version, title=EXCLUDED.title, headings=EXCLUDED.headings, \
               body_md=EXCLUDED.body_md, updated_at=now()",
            &[
                &path, &raw_path, &sha, &category, &vendor, &tool, &version, &is_latest, &prio,
                &docling_version, &source_url, &source_version, &title, &headings, &body_md,
            ],
        )
        .map_err(|e| format!("pg_upsert_doc: {e}"))?;

    Ok(serde_json::json!({
        "status": "ingested", "path": path, "raw_path": raw_path, "version": version,
        "is_latest": is_latest, "raw_sha256": sha
    }))
}
