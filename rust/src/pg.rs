//! Pure-Rust PostgreSQL backend for docrag (zero libpq C dependency — Windows/Linux/macOS).
//! Emulates ripgrep/read/find/sources/submit with native LZ4 TOAST, pg_trgm regex, and RLS.

use postgres::{Client, NoTls};
use regex::RegexBuilder;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::path::Path;

const SCHEMA_SQL: &str = include_str!("../../sql/schema.sql");

#[derive(Debug, Default, Deserialize, Clone)]
pub struct PgConfig {
    #[serde(default)]
    pub dsn: String,
    #[serde(default)]
    pub user: String,
    #[serde(default)]
    pub groups: Vec<String>,
    #[serde(default)]
    pub role: String,
}

fn connect(cfg: &PgConfig) -> Result<Client, String> {
    let mut client = Client::connect(&cfg.dsn, NoTls).map_err(|e| format!("postgres connect: {e}"))?;
    let user = if cfg.user.is_empty() { "anonymous" } else { &cfg.user };
    let role = if cfg.role.is_empty() { "reader" } else { &cfg.role };
    let groups = cfg.groups.join(",");
    client
        .query_one("SELECT set_config('app.user', $1, false)", &[&user])
        .map_err(|e| e.to_string())?;
    client
        .query_one("SELECT set_config('app.groups', $1, false)", &[&groups])
        .map_err(|e| e.to_string())?;
    client
        .query_one("SELECT set_config('app.role', $1, false)", &[&role])
        .map_err(|e| e.to_string())?;
    Ok(client)
}

pub fn init_schema(dsn: &str) -> Result<(), String> {
    let mut client = Client::connect(dsn, NoTls).map_err(|e| format!("postgres connect: {e}"))?;
    client.batch_execute(SCHEMA_SQL).map_err(|e| format!("schema init: {e}"))
}

pub fn pg_grep(
    cfg: &PgConfig,
    patterns: &[String],
    vendor: Option<&str>,
    tool: Option<&str>,
    subdir: &str,
    context: usize,
    per_file: usize,
    max_matches: usize,
) -> Result<Vec<(String, Vec<String>)>, String> {
    let mut client = connect(cfg)?;
    let mut out = Vec::new();
    let v_str = vendor.unwrap_or("");
    let t_str = tool.unwrap_or("");
    let sub_like = if subdir.is_empty() {
        String::new()
    } else {
        format!("{}/%", subdir.trim_end_matches('/'))
    };

    for pat in patterns {
        let re = RegexBuilder::new(pat)
            .case_insensitive(true)
            .build()
            .map_err(|e| format!("invalid regex: {e}"))?;

        let rows = client
            .query(
                "SELECT path, body_md FROM documents \
                 WHERE body_md ~* $1 \
                   AND ($2 = '' OR vendor = $2) \
                   AND ($3 = '' OR tool = $3) \
                   AND ($4 = '' OR path LIKE $4) \
                 ORDER BY priority DESC, path ASC LIMIT 200",
                &[pat, &v_str, &t_str, &sub_like],
            )
            .map_err(|e| format!("pg_grep query: {e}"))?;

        let mut hits = Vec::new();
        for row in rows {
            let doc_path: String = row.get(0);
            let body: String = row.get(1);
            let lines: Vec<&str> = body.lines().collect();
            let mut matched = 0usize;
            let mut extra = 0usize;
            for (idx, line) in lines.iter().enumerate() {
                if re.is_match(line) {
                    if per_file == 0 || matched < per_file {
                        let start = idx.saturating_sub(context);
                        let end = (idx + context).min(lines.len().saturating_sub(1));
                        for j in start..=end {
                            let sep = if j == idx { ':' } else { '-' };
                            hits.push(format!("{doc_path}{sep}{}{sep}{}", j + 1, lines[j]));
                        }
                        matched += 1;
                    } else {
                        extra += 1;
                    }
                }
            }
            if extra > 0 {
                hits.push(format!("{doc_path}:... (+{extra} more matches; narrow pattern or raise --per-file)"));
            }
            if max_matches > 0 && hits.len() >= max_matches {
                break;
            }
        }
        if max_matches > 0 {
            hits.truncate(max_matches);
        }
        out.push((pat.clone(), hits));
    }
    Ok(out)
}

pub fn pg_read(cfg: &PgConfig, specs: &[(String, usize, usize)]) -> Result<Vec<serde_json::Value>, String> {
    let mut client = connect(cfg)?;
    let paths: Vec<String> = specs.iter().map(|(p, _, _)| p.clone()).collect();
    let rows = client
        .query("SELECT path, body_md FROM documents WHERE path = ANY($1)", &[&paths])
        .map_err(|e| format!("pg_read query: {e}"))?;
    let mut by_path: HashMap<String, String> = HashMap::new();
    for r in rows {
        by_path.insert(r.get(0), r.get(1));
    }

    let mut out = Vec::new();
    for (p, start, end) in specs {
        let Some(body) = by_path.get(p) else {
            out.push(serde_json::json!({"path": p, "error": "not found or access denied"}));
            continue;
        };
        let all: Vec<&str> = body.lines().collect();
        let total = all.len();
        let s = (*start).max(1);
        let e = (*end).max(s).min(s + 200).min(total);
        let mut lines = Vec::new();
        if s <= total {
            for i in s..=e {
                lines.push(format!("{i}: {}", all[i - 1]));
            }
        }
        out.push(serde_json::json!({
            "path": p, "start": s, "end": e, "total_lines": total, "lines": lines
        }));
    }
    Ok(out)
}

pub fn pg_sources(cfg: &PgConfig) -> Result<Vec<serde_json::Value>, String> {
    let mut client = connect(cfg)?;
    let rows = client
        .query(
            "SELECT category, vendor, tool, version, count(*) \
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
                "docs": r.get::<_, i64>(4),
            })
        })
        .collect())
}

pub fn pg_find(cfg: &PgConfig, queries: &[String]) -> Result<Vec<(String, Vec<String>)>, String> {
    let mut client = connect(cfg)?;
    let mut out = Vec::new();
    for q in queries {
        let like = format!("%{q}%");
        let rows = client
            .query(
                "SELECT id, priority, category, vendor, tool, version, path, title, headings \
                 FROM documents WHERE path ILIKE $1 OR title ILIKE $1 OR headings ILIKE $1 \
                 ORDER BY priority DESC, path ASC LIMIT 40",
                &[&like],
            )
            .map_err(|e| format!("pg_find query: {e}"))?;
        let lines: Vec<String> = rows
            .into_iter()
            .map(|r| {
                format!(
                    "{}\t{:.1}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}",
                    r.get::<_, i64>(0),
                    r.get::<_, f32>(1),
                    r.get::<_, String>(2),
                    r.get::<_, String>(3),
                    r.get::<_, String>(4),
                    r.get::<_, String>(5),
                    r.get::<_, String>(6),
                    r.get::<_, String>(6),
                    r.get::<_, String>(7),
                    r.get::<_, String>(8),
                )
            })
            .collect();
        out.push((q.clone(), lines));
    }
    Ok(out)
}

pub fn pg_upsert_doc(
    cfg: &PgConfig,
    path: &str,
    body_md: &str,
    category: &str,
    vendor: &str,
    tool: &str,
    version: &str,
    visibility: &str,
    allowed_users: &[String],
    allowed_groups: &[String],
) -> Result<serde_json::Value, String> {
    let mut client = connect(cfg)?;
    let mut h = Sha256::new();
    h.update(body_md.as_bytes());
    let sha = format!("{:x}", h.finalize());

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
    let mut prio: f32 = match category {
        "feedback" => 3.0,
        "internal" => 2.0,
        _ => 1.0,
    };
    if path.starts_with("user/") {
        prio *= 10.0;
    }

    client
        .execute(
            "INSERT INTO documents \
             (path, category, vendor, tool, version, priority, visibility, allowed_users, allowed_groups, sha256, title, headings, body_md) \
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) \
             ON CONFLICT (path) DO UPDATE SET \
               category=EXCLUDED.category, vendor=EXCLUDED.vendor, tool=EXCLUDED.tool, version=EXCLUDED.version, \
               priority=EXCLUDED.priority, visibility=EXCLUDED.visibility, allowed_users=EXCLUDED.allowed_users, \
               allowed_groups=EXCLUDED.allowed_groups, sha256=EXCLUDED.sha256, title=EXCLUDED.title, \
               headings=EXCLUDED.headings, body_md=EXCLUDED.body_md, updated_at=now()",
            &[
                &path, &category, &vendor, &tool, &version, &prio, &visibility,
                &allowed_users, &allowed_groups, &sha, &title, &headings, &body_md,
            ],
        )
        .map_err(|e| format!("pg_upsert_doc: {e}"))?;

    Ok(serde_json::json!({"path": path, "sha256": &sha[..16], "visibility": visibility}))
}
