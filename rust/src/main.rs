mod mcp;
mod memdb;
mod pg;

use base64::Engine as _;
use clap::{CommandFactory, Parser, Subcommand};
use mcp::McpBackend;
use memdb::{load_all_manifests, parse_manifest_tsv, ManifestMeta, MemDb};
use pg::{find_nearby_figure, GrepMatch, PgConfig};
use rayon::prelude::*;
use regex::RegexBuilder;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs;
use std::io::{self, IsTerminal, Read, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, RwLock};
use std::time::Instant;
use walkdir::WalkDir;

#[derive(Debug, Default, Deserialize, Clone)]
struct Config {
    #[serde(default)]
    mode: String, // "local" | "remote" | "postgres"
    #[serde(default)]
    server_url: String,
    #[serde(default)]
    allow_upload: bool,
    #[serde(default)]
    paths: PathsConfig,
    #[serde(default)]
    postgres: PgConfig,
    #[serde(default)]
    sources: Vec<SourceConfig>,
}

#[derive(Debug, Default, Deserialize, Clone)]
struct PathsConfig {
    #[serde(default)]
    raw_dir: String,
    #[serde(default)]
    md_dir: String,
}

#[derive(Debug, Default, Deserialize, Clone)]
struct SourceConfig {
    #[serde(default)]
    name: String,
    #[serde(rename = "type", default)]
    kind: String, // "local" | "remote" | "postgres"
    #[serde(default)]
    md_dir: String,
    #[serde(default)]
    raw_dir: String,
    #[serde(default)]
    url: String,
    #[serde(default)]
    dsn: String,
}

#[derive(Debug, Clone)]
enum ResolvedSource {
    Local { name: String, md_dir: PathBuf, raw_dir: PathBuf },
    Remote { name: String, url: String },
    Postgres { name: String, dsn: String },
}

impl ResolvedSource {
    fn name(&self) -> &str {
        match self {
            ResolvedSource::Local { name, .. } => name,
            ResolvedSource::Remote { name, .. } => name,
            ResolvedSource::Postgres { name, .. } => name,
        }
    }
}

#[derive(Parser)]
#[command(name = "docrag", version, about = "Zero-auth federated documentation store CLI, HTTP server, and stdio MCP server")]
struct Cli {
    /// Path to docrag.toml (defaults to ./docrag.toml if present)
    #[arg(long, global = true)]
    config: Option<PathBuf>,

    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// List directories and files under the doc store (like `ls`, single or batch)
    Ls {
        subdirs: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Show provenance metadata (raw_path, raw_sha256, version, is_latest, all versions, lines) for 1+ paths
    Stat {
        #[arg(required = true)]
        paths: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Parallel native regex grep (1+ batched patterns, unlimited, targets latest unless --version/--all-versions)
    Grep {
        #[arg(required = true)]
        patterns: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
        #[arg(long, default_value = "")]
        subdir: String,
        #[arg(long)]
        vendor: Option<String>,
        #[arg(long)]
        tool: Option<String>,
        /// Filter to one or more versions (repeatable or comma-separated)
        #[arg(short = 'V', long = "version", value_delimiter = ',')]
        versions: Vec<String>,
        #[arg(long)]
        all_versions: bool,
        /// Show line numbers (accepted for grep parity; always enabled)
        #[arg(short = 'n', long = "line-number")]
        line_number: bool,
        /// Case-insensitive matching (accepted for grep parity; default on)
        #[arg(short = 'i', long = "ignore-case")]
        ignore_case: bool,
        /// Extended regex (accepted for grep parity; always enabled)
        #[arg(short = 'E', long = "extended-regexp")]
        extended_regexp: bool,
        /// Case-sensitive matching
        #[arg(short = 's', long = "case-sensitive")]
        case_sensitive: bool,
        #[arg(short = 'l', long)]
        files_with_matches: bool,
        #[arg(short = 'c', long)]
        count: bool,
        #[arg(short = 'C', long, default_value_t = 0)]
        context: usize,
    },
    /// Read 1+ files or line ranges: `docrag read path:120-180 path2`
    Read {
        #[arg(required = true)]
        specs: Vec<String>,
        #[arg(long, default_value_t = 1)]
        start: usize,
        /// End line (0 = read to EOF)
        #[arg(long, default_value_t = 0)]
        end: usize,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// List indexed corpora across configured sources
    Sources {
        #[arg(long)]
        md: Option<PathBuf>,
        #[arg(long, default_value = "")]
        filter: String,
        #[arg(long)]
        json: bool,
    },
    /// Find files by 1+ path/title/heading substrings
    Find {
        #[arg(required = true)]
        queries: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Resolve or fetch raw figure PNGs for direct visual inspection
    Image {
        #[arg(required = true)]
        images: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
        #[arg(short = 'o', long)]
        out_dir: Option<PathBuf>,
    },
    /// Upload new/updated docs with required --version (disabled unless allow_upload = true in docrag.toml)
    #[command(alias = "submit")]
    Upload {
        sources: Vec<PathBuf>,
        #[arg(long)]
        name: Option<String>,
        #[arg(long)]
        text: Option<String>,
        #[arg(long, default_value = "docs")]
        category: String,
        #[arg(long)]
        vendor: String,
        #[arg(long)]
        tool: String,
        #[arg(long)]
        version: String,
        /// Mark this upload as superseded rather than latest
        #[arg(long)]
        not_latest: bool,
        /// Replace an existing upload with the same version and a different hash (archives old original)
        #[arg(long)]
        replace: bool,
        /// Write plain .md instead of .md.zst
        #[arg(long)]
        no_compress: bool,
        #[arg(long)]
        raw: Option<PathBuf>,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Initialize PostgreSQL schema (LZ4 TOAST + pg_trgm)
    InitDb {
        #[arg(long)]
        dsn: Option<String>,
    },
    /// Run collaborative HTTP server (filesystem or --memory native in-RAM DB with zstd snapshot)
    Serve {
        #[arg(long, default_value = "corpus/raw")]
        raw: PathBuf,
        #[arg(long, default_value = "corpus/md")]
        md: PathBuf,
        #[arg(long, default_value = "127.0.0.1")]
        host: String,
        #[arg(long, default_value_t = 8321)]
        port: u16,
        /// Load entire store into in-memory DB (single-digit ms grep + atomic zstd snapshot)
        #[arg(long)]
        memory: bool,
        /// Snapshot file path for --memory mode
        #[arg(long)]
        snapshot: Option<PathBuf>,
    },
    /// Run read-only stdio JSON-RPC 2.0 MCP server
    Mcp {
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Optional hybrid semantic search (visible only when a LanceDB index is present)
    #[command(hide = true)]
    Search {
        query: String,
        #[arg(long, default_value_t = 10)]
        limit: usize,
        #[arg(long)]
        md: Option<PathBuf>,
    },
}

fn load_cfg(path: Option<&Path>) -> Config {
    let p = path.unwrap_or_else(|| Path::new("docrag.toml"));
    if let Ok(s) = fs::read_to_string(p) {
        toml::from_str(&s).unwrap_or_default()
    } else {
        Config::default()
    }
}

fn resolve_sources(cfg: &Config, md_override: Option<&Path>, raw_override: Option<&Path>) -> Vec<ResolvedSource> {
    if let Some(md) = md_override {
        let raw = raw_override
            .map(PathBuf::from)
            .unwrap_or_else(|| md.parent().unwrap_or(Path::new(".")).join("raw"));
        return vec![ResolvedSource::Local {
            name: "local".to_string(),
            md_dir: md.to_path_buf(),
            raw_dir: raw,
        }];
    }
    if !cfg.sources.is_empty() {
        let mut out = Vec::new();
        for (i, s) in cfg.sources.iter().enumerate() {
            let name = if s.name.is_empty() { format!("source-{}", i + 1) } else { s.name.clone() };
            match s.kind.as_str() {
                "remote" if !s.url.is_empty() => {
                    out.push(ResolvedSource::Remote { name, url: s.url.trim_end_matches('/').to_string() });
                }
                "postgres" if !s.dsn.is_empty() => {
                    out.push(ResolvedSource::Postgres { name, dsn: s.dsn.clone() });
                }
                _ => {
                    let md_dir = PathBuf::from(if s.md_dir.is_empty() { "corpus/md" } else { &s.md_dir });
                    let raw_dir = PathBuf::from(if s.raw_dir.is_empty() {
                        md_dir.parent().unwrap_or(Path::new(".")).join("raw").to_string_lossy().to_string()
                    } else {
                        s.raw_dir.clone()
                    });
                    out.push(ResolvedSource::Local { name, md_dir, raw_dir });
                }
            }
        }
        return out;
    }
    if cfg.mode == "postgres" && !cfg.postgres.dsn.is_empty() {
        return vec![ResolvedSource::Postgres { name: "postgres".to_string(), dsn: cfg.postgres.dsn.clone() }];
    }
    if cfg.mode == "remote" && !cfg.server_url.is_empty() {
        return vec![ResolvedSource::Remote {
            name: "remote".to_string(),
            url: cfg.server_url.trim_end_matches('/').to_string(),
        }];
    }
    let md_dir = PathBuf::from(if cfg.paths.md_dir.is_empty() { "corpus/md" } else { &cfg.paths.md_dir });
    let raw_dir = raw_override.map(PathBuf::from).unwrap_or_else(|| {
        if cfg.paths.raw_dir.is_empty() {
            md_dir.parent().unwrap_or(Path::new(".")).join("raw")
        } else {
            PathBuf::from(&cfg.paths.raw_dir)
        }
    });
    vec![ResolvedSource::Local { name: "local".to_string(), md_dir, raw_dir }]
}

fn has_lancedb_index(sources: &[ResolvedSource]) -> bool {
    for src in sources {
        if let ResolvedSource::Local { md_dir, .. } = src {
            if md_dir.join(".lancedb").is_dir() || md_dir.parent().map(|p| p.join(".lancedb").is_dir()).unwrap_or(false) {
                return true;
            }
            if let Ok(entries) = fs::read_dir(md_dir) {
                for e in entries.flatten() {
                    if e.path().is_dir() && e.path().join(".lancedb").is_dir() {
                        return true;
                    }
                }
            }
        }
    }
    false
}

fn norm_ver(ver: &str) -> String {
    let t = ver.trim();
    if t.starts_with('v') || t.starts_with('V') {
        t.to_string()
    } else {
        format!("v{t}")
    }
}

fn safe_join(root: &Path, rel: &str) -> Result<PathBuf, String> {
    let clean = rel.trim_start_matches('/').trim_start_matches('\\');
    let root_abs = fs::canonicalize(root).map_err(|e| format!("root error: {e}"))?;
    let target = root_abs.join(clean);
    let target_abs = fs::canonicalize(&target).map_err(|e| format!("not found ({rel}): {e}"))?;
    if target_abs == root_abs || target_abs.starts_with(&root_abs) {
        Ok(target_abs)
    } else {
        Err("path escapes md root".to_string())
    }
}

fn read_text_maybe_zst(path: &Path) -> Result<String, String> {
    if path.extension().and_then(|s| s.to_str()).map(|s| s.eq_ignore_ascii_case("zst")).unwrap_or(false) {
        let f = fs::File::open(path).map_err(|e| format!("open error: {e}"))?;
        let mut dec = zstd::stream::read::Decoder::new(f).map_err(|e| format!("zstd error: {e}"))?;
        let mut s = String::new();
        dec.read_to_string(&mut s).map_err(|e| format!("zstd read error: {e}"))?;
        Ok(s)
    } else {
        fs::read_to_string(path).map_err(|e| format!("read error: {e}"))
    }
}

fn is_searchable_file(p: &Path) -> bool {
    let name = p.file_name().and_then(|s| s.to_str()).unwrap_or("");
    if name.starts_with('.') || name == "manifest.tsv" {
        return false;
    }
    let ext = p.extension().and_then(|s| s.to_str()).map(|s| s.to_ascii_lowercase());
    match ext.as_deref() {
        Some("md" | "csv" | "txt") => true,
        Some("zst") => {
            let stem = p.file_stem().and_then(|s| s.to_str()).unwrap_or("");
            let inner = Path::new(stem).extension().and_then(|s| s.to_str()).map(|s| s.to_ascii_lowercase());
            matches!(inner.as_deref(), Some("md" | "csv" | "txt"))
        }
        _ => false,
    }
}

fn infer_meta(rel: &str) -> (String, String, String, String) {
    let parts: Vec<&str> = rel.trim_start_matches('/').split('/').collect();
    match parts.as_slice() {
        ["feedback", ..] => ("feedback".into(), "general".into(), "general".into(), "v1.0".into()),
        ["internal", ..] => ("internal".into(), "general".into(), "general".into(), "v1.0".into()),
        [c, v, t, ver, ..] if *c == "docs" || *c == "src" => ((*c).into(), (*v).into(), (*t).into(), (*ver).into()),
        _ => ("docs".into(), "general".into(), "general".into(), "v1.0".into()),
    }
}

fn local_ls(md_root: &Path, subdir: &str) -> Result<Vec<String>, String> {
    let target = if subdir.is_empty() || subdir == "." || subdir == "/" {
        fs::canonicalize(md_root).map_err(|e| e.to_string())?
    } else {
        safe_join(md_root, subdir)?
    };
    let mut entries = Vec::new();
    let Ok(rd) = fs::read_dir(&target) else {
        return Ok(entries);
    };
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if name.starts_with('.') || name == "manifest.tsv" {
            continue;
        }
        let p = entry.path();
        if p.is_dir() {
            // Skip unreadable folders silently
            if fs::read_dir(&p).is_err() {
                continue;
            }
            entries.push(format!("{name}/"));
        } else {
            entries.push(name);
        }
    }
    entries.sort();
    Ok(entries)
}

fn local_stat(md_root: &Path, rel: &str) -> serde_json::Value {
    let Ok(p) = safe_join(md_root, rel) else {
        return serde_json::json!({"path": rel, "error": "not found"});
    };
    let Ok(content) = read_text_maybe_zst(&p) else {
        return serde_json::json!({"path": rel, "error": "unreadable"});
    };
    let root_abs = fs::canonicalize(md_root).unwrap_or_else(|_| md_root.to_path_buf());
    let manifests = load_all_manifests(&root_abs);
    let norm = rel.trim_start_matches('/');
    let meta = manifests.get(norm);

    let (cat, ven, tool, ver, is_lat, raw_path, raw_sha, dl_ver, s_url, s_ver, title) = if let Some(m) = meta {
        (
            m.category.clone(), m.vendor.clone(), m.tool.clone(), m.version.clone(),
            m.is_latest, m.raw_path.clone(), m.raw_sha256.clone(), m.docling_version.clone(),
            m.source_url.clone(), m.source_version.clone(), m.title.clone(),
        )
    } else {
        let (c, v, t, vr) = infer_meta(norm);
        let mut h = Sha256::new();
        h.update(content.as_bytes());
        (c, v, t, vr, true, String::new(), format!("{:x}", h.finalize()), String::new(), String::new(), String::new(), String::new())
    };

    let mut ver_map: BTreeMap<String, bool> = BTreeMap::new();
    for m in manifests.values() {
        if m.vendor == ven && m.tool == tool {
            ver_map
                .entry(m.version.clone())
                .and_modify(|v| *v = *v || m.is_latest)
                .or_insert(m.is_latest);
        }
    }
    ver_map.entry(ver.clone()).or_insert(is_lat);
    let versions: Vec<serde_json::Value> = ver_map
        .into_iter()
        .map(|(v, lat)| serde_json::json!({"version": v, "is_latest": lat}))
        .collect();

    serde_json::json!({
        "path": norm, "raw_path": raw_path, "raw_sha256": raw_sha,
        "category": cat, "vendor": ven, "tool": tool, "version": ver,
        "is_latest": is_lat, "versions": versions,
        "docling_version": dl_ver, "source_url": s_url, "source_version": s_ver,
        "title": title, "lines": content.lines().count(), "bytes": content.len(),
    })
}

#[allow(clippy::too_many_arguments)]
fn local_grep(
    md_root: &Path,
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

    let root_abs = fs::canonicalize(md_root).map_err(|e| format!("md root error: {e}"))?;
    let target = if subdir.is_empty() {
        root_abs.clone()
    } else {
        match safe_join(md_root, subdir) {
            Ok(p) => p,
            Err(_) => return Ok(Vec::new()),
        }
    };
    let manifests = load_all_manifests(&root_abs);

    let files: Vec<PathBuf> = WalkDir::new(&target)
        .into_iter()
        .filter_map(|e| e.ok()) // silently skips unreadable folders
        .filter(|e| e.file_type().is_file())
        .map(|e| e.into_path())
        .filter(|p| is_searchable_file(p))
        .collect();

    let mut matches: Vec<GrepMatch> = files
        .par_iter()
        .filter_map(|file| {
            let rel = file.strip_prefix(&root_abs).ok()?.to_string_lossy().replace('\\', "/");
            let meta = manifests.get(&rel);
            let (cat, ven, tl, ver, is_lat, prio, sha_opt) = if let Some(m) = meta {
                (
                    m.category.as_str(), m.vendor.as_str(), m.tool.as_str(), m.version.as_str(),
                    m.is_latest, m.priority, Some(m.raw_sha256.clone()),
                )
            } else {
                let (c, v, t, vr) = infer_meta(&rel);
                let pr = match c.as_str() { "feedback" => 3.0, "internal" => 2.0, _ => 1.0 };
                // Check filters against inferred strings
                if let Some(fv) = vendor { if !v.eq_ignore_ascii_case(fv) { return None; } }
                if let Some(ft) = tool { if !t.eq_ignore_ascii_case(ft) { return None; } }
                if !versions.is_empty() && !versions.iter().any(|x| vr.eq_ignore_ascii_case(x)) { return None; }
                let content = read_text_maybe_zst(file).ok()?;
                let mut h = Sha256::new();
                h.update(content.as_bytes());
                let sha = format!("{:x}", h.finalize());
                return run_grep_on_body(&re, &rel, &sha, &v, &t, &vr, true, pr, &content, files_only, count_only, context);
            };
            let _ = cat;
            if let Some(fv) = vendor { if !ven.eq_ignore_ascii_case(fv) { return None; } }
            if let Some(ft) = tool { if !tl.eq_ignore_ascii_case(ft) { return None; } }
            if !versions.is_empty() {
                if !versions.iter().any(|x| ver.eq_ignore_ascii_case(x)) { return None; }
            } else if !all_versions && !is_lat {
                return None;
            }
            let content = read_text_maybe_zst(file).ok()?;
            let sha = sha_opt.filter(|s| !s.is_empty()).unwrap_or_else(|| {
                let mut h = Sha256::new();
                h.update(content.as_bytes());
                format!("{:x}", h.finalize())
            });
            run_grep_on_body(&re, &rel, &sha, ven, tl, ver, is_lat, prio, &content, files_only, count_only, context)
        })
        .collect();

    matches.sort_by(|a, b| b.priority.total_cmp(&a.priority).then_with(|| a.path.cmp(&b.path)));
    Ok(matches)
}

#[allow(clippy::too_many_arguments)]
fn run_grep_on_body(
    re: &regex::Regex,
    rel: &str,
    sha: &str,
    ven: &str,
    tl: &str,
    ver: &str,
    is_lat: bool,
    prio: f32,
    content: &str,
    files_only: bool,
    count_only: bool,
    context: usize,
) -> Option<GrepMatch> {
    let lines: Vec<&str> = content.lines().collect();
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
            let fig_note = find_nearby_figure(rel, &lines, idx);
            for j in s..=e {
                let sep = if j == idx { ':' } else { '-' };
                if j == idx {
                    if let Some(ref fn_) = fig_note {
                        hit_lines.push(format!("{rel}{sep}{}{sep}{} {fn_}", j + 1, lines[j]));
                    } else {
                        hit_lines.push(format!("{rel}{sep}{}{sep}{}", j + 1, lines[j]));
                    }
                } else {
                    hit_lines.push(format!("{rel}{sep}{}{sep}{}", j + 1, lines[j]));
                }
            }
        }
    }
    if matched == 0 {
        return None;
    }
    if files_only {
        hit_lines.push(rel.to_string());
    } else if count_only {
        hit_lines.push(format!("{rel}:{matched}"));
    }
    Some(GrepMatch {
        path: rel.to_string(),
        raw_sha256: sha.to_string(),
        vendor: ven.to_string(),
        tool: tl.to_string(),
        version: ver.to_string(),
        is_latest: is_lat,
        priority: prio,
        lines: hit_lines,
        match_count: matched,
    })
}

fn local_read(md_root: &Path, rel: &str, start: usize, end: usize) -> serde_json::Value {
    let Ok(p) = safe_join(md_root, rel) else {
        return serde_json::json!({"path": rel, "error": "not found"});
    };
    let Ok(content) = read_text_maybe_zst(&p) else {
        return serde_json::json!({"path": rel, "error": "unreadable"});
    };
    let root_abs = fs::canonicalize(md_root).unwrap_or_else(|_| md_root.to_path_buf());
    let manifests = load_all_manifests(&root_abs);
    let norm = rel.trim_start_matches('/');
    let (ven, tl, ver, is_lat, sha) = if let Some(m) = manifests.get(norm) {
        (m.vendor.clone(), m.tool.clone(), m.version.clone(), m.is_latest, m.raw_sha256.clone())
    } else {
        let (_, v, t, vr) = infer_meta(norm);
        (v, t, vr, true, String::new())
    };
    let all: Vec<&str> = content.lines().collect();
    let total = all.len();
    let s = start.max(1);
    let e = if end == 0 { total } else { end.max(s).min(total) };
    let mut out = Vec::new();
    if s <= total {
        for i in s..=e {
            out.push(format!("{i}: {}", all[i - 1]));
        }
    }
    serde_json::json!({
        "path": norm, "raw_sha256": sha, "vendor": ven, "tool": tl, "version": ver,
        "is_latest": is_lat, "start": s, "end": e, "total_lines": total, "lines": out,
    })
}

fn write_folder_manifest(folder_dir: &Path, rows: &BTreeMap<String, ManifestMeta>) -> Result<(), String> {
    fs::create_dir_all(folder_dir).map_err(|e| e.to_string())?;
    let mut out = String::from(
        "md_path\traw_path\traw_sha256\tcategory\tvendor\ttool\tversion\tis_latest\tpriority\tdocling_version\tsource_url\tsource_version\ttitle\theadings\n",
    );
    for m in rows.values() {
        out.push_str(&format!(
            "{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{:.1}\t{}\t{}\t{}\t{}\t{}\n",
            m.md_path, m.raw_path, m.raw_sha256, m.category, m.vendor, m.tool, m.version,
            m.is_latest, m.priority, m.docling_version, m.source_url, m.source_version,
            m.title.replace('\t', " "), m.headings.replace('\t', " ")
        ));
    }
    let mp = folder_dir.join("manifest.tsv");
    let tmp = folder_dir.join(format!(".manifest.tsv.tmp.{}", std::process::id()));
    fs::write(&tmp, out).map_err(|e| e.to_string())?;
    fs::rename(&tmp, &mp).map_err(|e| e.to_string())
}

fn set_readonly(path: &Path) {
    if let Ok(meta) = fs::metadata(path) {
        let mut perms = meta.permissions();
        perms.set_readonly(true);
        let _ = fs::set_permissions(path, perms);
    }
}

#[allow(clippy::too_many_arguments)]
fn local_upload_one(
    raw_root: &Path,
    md_root: &Path,
    category: &str,
    vendor: &str,
    tool: &str,
    version: &str,
    is_latest: bool,
    replace: bool,
    compress: bool,
    filename: &str,
    data: &[u8],
) -> Result<serde_json::Value, String> {
    let ver = norm_ver(version);
    let mut h = Sha256::new();
    h.update(data);
    let sha = format!("{:x}", h.finalize());
    let sha12 = &sha[..12];

    let folder_dir = md_root.join(category);
    fs::create_dir_all(&folder_dir).map_err(|e| e.to_string())?;
    let mp = folder_dir.join("manifest.tsv");
    let mut rows: BTreeMap<String, ManifestMeta> = BTreeMap::new();
    if let Ok(text) = fs::read_to_string(&mp) {
        for m in parse_manifest_tsv(&text) {
            rows.insert(m.md_path.clone(), m);
        }
    }

    let md_sub = if category == "feedback" || category == "internal" {
        PathBuf::from(category).join(&ver)
    } else {
        PathBuf::from(category).join(vendor).join(tool).join(&ver)
    };
    let stem = Path::new(filename).file_stem().and_then(|s| s.to_str()).unwrap_or(filename);
    let ext = Path::new(filename).extension().and_then(|s| s.to_str()).unwrap_or("").to_ascii_lowercase();
    let md_name = if ext == "md" || ext == "csv" || ext == "txt" {
        if compress { format!("{filename}.zst") } else { filename.to_string() }
    } else if compress {
        format!("{stem}.md.zst")
    } else {
        format!("{stem}.md")
    };
    let md_rel = md_sub.join(&md_name).to_string_lossy().replace('\\', "/");

    // Check existing same version + filename
    let existing_old_raw: Option<String> = if let Some(ex) = rows.get(&md_rel) {
        if ex.raw_sha256 == sha {
            return Ok(serde_json::json!({
                "status": "already_ingested", "path": md_rel, "raw_path": ex.raw_path, "version": ver, "raw_sha256": sha
            }));
        }
        if !replace {
            if io::stdin().is_terminal() {
                eprint!("{ver} already exists — replace it? [y/N]: ");
                let _ = io::stderr().flush();
                let mut ans = String::new();
                let _ = io::stdin().read_line(&mut ans);
                if !matches!(ans.trim().to_ascii_lowercase().as_str(), "y" | "yes") {
                    return Err(format!("{ver} already exists — aborted"));
                }
            } else {
                return Err(format!("{ver} already exists with a different hash; pass --replace to overwrite"));
            }
        }
        Some(ex.raw_path.clone())
    } else {
        None
    };

    // Write immutable original: raw/{vendor}/{tool}/v{ver}-{sha12}/{filename}
    let raw_sub = if category == "feedback" || category == "internal" {
        PathBuf::from(category).join(format!("{ver}-{sha12}"))
    } else {
        PathBuf::from(vendor).join(tool).join(format!("{ver}-{sha12}"))
    };
    let raw_dest = raw_root.join(&raw_sub).join(filename);
    if let Some(p) = raw_dest.parent() {
        fs::create_dir_all(p).map_err(|e| e.to_string())?;
    }
    fs::write(&raw_dest, data).map_err(|e| e.to_string())?;
    set_readonly(&raw_dest);
    let raw_rel = PathBuf::from("raw").join(&raw_sub).join(filename).to_string_lossy().replace('\\', "/");

    // Write derived Markdown atomically
    let md_dest = md_root.join(&md_rel);
    if let Some(p) = md_dest.parent() {
        fs::create_dir_all(p).map_err(|e| e.to_string())?;
    }
    let body_text = String::from_utf8_lossy(data).into_owned();
    let tmp_md = md_dest.with_file_name(format!(".{md_name}.tmp.{}", std::process::id()));
    if compress {
        let compressed = zstd::stream::encode_all(body_text.as_bytes(), 3).map_err(|e| e.to_string())?;
        fs::write(&tmp_md, compressed).map_err(|e| e.to_string())?;
    } else {
        fs::write(&tmp_md, body_text.as_bytes()).map_err(|e| e.to_string())?;
    }
    fs::rename(&tmp_md, &md_dest).map_err(|e| e.to_string())?;

    // Flip old latest -> superseded when publishing a new latest
    if is_latest {
        for m in rows.values_mut() {
            if m.category == category && m.vendor == vendor && m.tool == tool && m.version != ver {
                m.is_latest = false;
            }
        }
    }

    let heads: Vec<String> = body_text
        .lines()
        .filter_map(|l| {
            let t = l.trim();
            if t.starts_with('#') { Some(t.trim_start_matches('#').trim().to_string()) } else { None }
        })
        .take(10)
        .collect();
    let title = heads.first().cloned().unwrap_or_else(|| stem.to_string());
    let prio = match category { "feedback" => 3.0, "internal" => 2.0, _ => 1.0 };

    rows.insert(
        md_rel.clone(),
        ManifestMeta {
            md_path: md_rel.clone(),
            raw_path: raw_rel.clone(),
            raw_sha256: sha.clone(),
            category: category.to_string(),
            vendor: vendor.to_string(),
            tool: tool.to_string(),
            version: ver.clone(),
            is_latest,
            priority: prio,
            docling_version: String::new(),
            source_url: String::new(),
            source_version: String::new(),
            title,
            headings: heads.join(" | "),
        },
    );
    write_folder_manifest(&folder_dir, &rows)?;

    // On replace: archive old original directory to archive/ (read-only, never searched)
    if let Some(old_raw) = existing_old_raw {
        if !old_raw.is_empty() && old_raw != raw_rel {
            let stripped = old_raw.strip_prefix("raw/").unwrap_or(&old_raw);
            let old_file = raw_root.join(stripped);
            if let Some(old_dir) = old_file.parent() {
                if old_dir.is_dir() {
                    let archive_root = raw_root.parent().unwrap_or(Path::new(".")).join("archive");
                    let rel_dir = old_dir.strip_prefix(raw_root).unwrap_or(Path::new(stripped));
                    let arch_dest = archive_root.join(rel_dir);
                    if let Some(p) = arch_dest.parent() {
                        let _ = fs::create_dir_all(p);
                    }
                    let _ = fs::rename(old_dir, &arch_dest);
                }
            }
        }
    }

    Ok(serde_json::json!({
        "status": "ingested", "path": md_rel, "raw_path": raw_rel,
        "version": ver, "is_latest": is_latest, "raw_sha256": sha
    }))
}

// --- Federated Execution Engine (shared by CLI and MCP) ---

struct Engine {
    sources: Vec<ResolvedSource>,
}

impl Engine {
    fn federated(&self) -> bool {
        self.sources.len() > 1
    }

    fn ls(&self, subdirs: &[String]) -> Result<String, String> {
        let dirs: Vec<String> = if subdirs.is_empty() { vec!["".to_string()] } else { subdirs.to_vec() };
        let multi_dir = dirs.len() > 1;
        let mut out = Vec::new();
        for sub in &dirs {
            if multi_dir {
                out.push(format!("=== {} ===", if sub.is_empty() { "." } else { sub }));
            }
            let mut entries = BTreeSet::new();
            for src in &self.sources {
                let res = match src {
                    ResolvedSource::Local { md_dir, .. } => local_ls(md_dir, sub).unwrap_or_default(),
                    ResolvedSource::Postgres { dsn, .. } => pg::pg_ls(dsn, sub).unwrap_or_default(),
                    ResolvedSource::Remote { url, .. } => {
                        let enc = sub.replace('/', "%2F").replace(' ', "%20");
                        ureq::get(&format!("{url}/v1/ls?subdir={enc}"))
                            .call()
                            .ok()
                            .and_then(|r| r.into_json::<serde_json::Value>().ok())
                            .and_then(|v| {
                                v["entries"].as_array().map(|a| {
                                    a.iter().filter_map(|x| x.as_str().map(String::from)).collect()
                                })
                            })
                            .unwrap_or_default()
                    }
                };
                for e in res {
                    entries.insert(e);
                }
            }
            for e in entries {
                out.push(e);
            }
        }
        Ok(out.join("\n"))
    }

    fn stat(&self, paths: &[String]) -> Result<String, String> {
        let mut by_path: HashMap<String, serde_json::Value> = HashMap::new();
        for src in &self.sources {
            let items: Vec<serde_json::Value> = match src {
                ResolvedSource::Local { md_dir, .. } => paths.iter().map(|p| local_stat(md_dir, p)).collect(),
                ResolvedSource::Postgres { dsn, .. } => pg::pg_stat(dsn, paths).unwrap_or_default(),
                ResolvedSource::Remote { url, .. } => {
                    ureq::post(&format!("{url}/v1/stat"))
                        .send_json(serde_json::json!({"paths": paths}))
                        .ok()
                        .and_then(|r| r.into_json::<serde_json::Value>().ok())
                        .and_then(|v| v["items"].as_array().cloned())
                        .unwrap_or_default()
                }
            };
            for mut it in items {
                if it.get("error").is_none() {
                    if let Some(p) = it["path"].as_str().map(String::from) {
                        if self.federated() {
                            it["source"] = serde_json::json!(src.name());
                        }
                        by_path.entry(p).or_insert(it);
                    }
                }
            }
        }
        let ordered: Vec<serde_json::Value> = paths
            .iter()
            .map(|p| by_path.get(p).cloned().unwrap_or_else(|| serde_json::json!({"path": p, "error": "not found"})))
            .collect();
        Ok(serde_json::to_string_pretty(&ordered).unwrap_or_default())
    }

    #[allow(clippy::too_many_arguments)]
    fn grep(
        &self,
        patterns: &[String],
        subdir: &str,
        vendor: Option<&str>,
        tool: Option<&str>,
        versions: &[String],
        all_versions: bool,
        case_sensitive: bool,
        files_only: bool,
        count_only: bool,
        context: usize,
    ) -> Result<String, String> {
        let multi_pat = patterns.len() > 1;
        let mut out_blocks = Vec::new();
        let src_count = self.sources.len();

        for pat in patterns {
            if multi_pat {
                out_blocks.push(format!("=== {pat} ==="));
            }
            // Collect matches across all sources, deduping by raw_sha256 (collapsing identical originals & merging labels)
            let mut by_sha: HashMap<String, (GrepMatch, Vec<String>)> = HashMap::new();
            let mut order: Vec<String> = Vec::new();

            for src in &self.sources {
                let sname = src.name().to_string();
                let res: Vec<GrepMatch> = match src {
                    ResolvedSource::Local { md_dir, .. } => {
                        local_grep(md_dir, pat, subdir, vendor, tool, versions, all_versions, case_sensitive, files_only, count_only, context)?
                    }
                    ResolvedSource::Postgres { dsn, .. } => {
                        pg::pg_grep(dsn, &[pat.clone()], vendor, tool, versions, all_versions, subdir, case_sensitive, files_only, count_only, context)
                            .unwrap_or_default()
                            .into_iter()
                            .flat_map(|(_, m)| m)
                            .collect()
                    }
                    ResolvedSource::Remote { url, .. } => {
                        let payload = serde_json::json!({
                            "pattern": pat, "subdir": subdir, "vendor": vendor, "tool": tool,
                            "versions": versions, "all_versions": all_versions,
                            "case_sensitive": case_sensitive, "files_only": files_only,
                            "count_only": count_only, "context": context,
                        });
                        ureq::post(&format!("{url}/v1/grep"))
                            .send_json(payload)
                            .ok()
                            .and_then(|r| r.into_json::<serde_json::Value>().ok())
                            .and_then(|v| serde_json::from_value::<Vec<GrepMatch>>(v["matches"].clone()).ok())
                            .unwrap_or_default()
                    }
                };
                for m in res {
                    let fresh = if m.is_latest { "latest" } else { "superseded" };
                    let label = if self.federated() {
                        format!("{sname} | {}/{} {} ({fresh})", m.vendor, m.tool, m.version)
                    } else {
                        format!("{}/{} {} ({fresh})", m.vendor, m.tool, m.version)
                    };
                    let key = if m.raw_sha256.is_empty() { m.path.clone() } else { m.raw_sha256.clone() };
                    if let Some((_, labels)) = by_sha.get_mut(&key) {
                        if !labels.contains(&label) {
                            labels.push(label);
                        }
                    } else {
                        order.push(key.clone());
                        by_sha.insert(key, (m, vec![label]));
                    }
                }
            }

            let mut deduped: Vec<(GrepMatch, Vec<String>)> = order.into_iter().filter_map(|k| by_sha.remove(&k)).collect();
            deduped.sort_by(|a, b| b.0.priority.total_cmp(&a.0.priority).then_with(|| a.0.path.cmp(&b.0.path)));

            let total_matches: usize = deduped.iter().map(|(m, _)| m.match_count).sum();
            let total_files = deduped.len();
            let src_word = if src_count == 1 { "source" } else { "sources" };
            let file_word = if total_files == 1 { "file" } else { "files" };
            let match_word = if total_matches == 1 { "match" } else { "matches" };
            out_blocks.push(format!("{total_matches} {match_word} in {total_files} {file_word} across {src_count} {src_word}"));

            for (m, labels) in deduped {
                let tag = format!("[{}]", labels.join(", "));
                for line in m.lines {
                    out_blocks.push(format!("{tag} {line}"));
                }
            }
        }
        Ok(out_blocks.join("\n"))
    }

    fn read(&self, specs: &[String], default_start: usize, default_end: usize) -> Result<String, String> {
        let mut parsed: Vec<(String, usize, usize)> = Vec::new();
        for sp in specs {
            if let Some((p_part, r_part)) = sp.rsplit_once(':') {
                if let Some((a, b)) = r_part.split_once('-') {
                    if let (Ok(s), Ok(e)) = (a.parse::<usize>(), b.parse::<usize>()) {
                        parsed.push((p_part.to_string(), s, e));
                        continue;
                    }
                } else if let Ok(s) = r_part.parse::<usize>() {
                    parsed.push((p_part.to_string(), s, s + 80));
                    continue;
                }
            }
            parsed.push((sp.clone(), default_start, default_end));
        }

        let mut out = Vec::new();
        for (p, s, e) in &parsed {
            let mut found: Option<(String, serde_json::Value)> = None;
            for src in &self.sources {
                let it = match src {
                    ResolvedSource::Local { md_dir, .. } => local_read(md_dir, p, *s, *e),
                    ResolvedSource::Postgres { dsn, .. } => {
                        pg::pg_read(dsn, &[(p.clone(), *s, *e)])
                            .ok()
                            .and_then(|mut v| v.pop())
                            .unwrap_or_else(|| serde_json::json!({"path": p, "error": "not found"}))
                    }
                    ResolvedSource::Remote { url, .. } => {
                        let enc = p.replace('/', "%2F").replace(' ', "%20");
                        ureq::get(&format!("{url}/v1/read?path={enc}&start={s}&end={e}"))
                            .call()
                            .ok()
                            .and_then(|r| r.into_json::<serde_json::Value>().ok())
                            .unwrap_or_else(|| serde_json::json!({"path": p, "error": "not found"}))
                    }
                };
                if it.get("error").is_none() {
                    found = Some((src.name().to_string(), it));
                    break;
                }
            }
            if let Some((sname, it)) = found {
                let ven = it["vendor"].as_str().unwrap_or("general");
                let tl = it["tool"].as_str().unwrap_or("general");
                let ver = it["version"].as_str().unwrap_or("v1.0");
                let fresh = if it["is_latest"].as_bool().unwrap_or(true) { "latest" } else { "superseded" };
                let tag = if self.federated() {
                    format!(" [{sname} | {ven}/{tl} {ver} ({fresh})]")
                } else {
                    format!(" [{ven}/{tl} {ver} ({fresh})]")
                };
                out.push(format!(
                    "--- {}{tag} (lines {}-{} of {}) ---",
                    it["path"].as_str().unwrap_or(p),
                    it["start"].as_u64().unwrap_or(1),
                    it["end"].as_u64().unwrap_or(0),
                    it["total_lines"].as_u64().unwrap_or(0)
                ));
                if let Some(lines) = it["lines"].as_array() {
                    for l in lines {
                        if let Some(ls) = l.as_str() {
                            out.push(ls.to_string());
                        }
                    }
                }
            } else {
                out.push(format!("--- {p} ERROR: not found ---"));
            }
        }
        Ok(out.join("\n"))
    }

    fn find(&self, queries: &[String]) -> Result<String, String> {
        let multi = queries.len() > 1;
        let mut out = Vec::new();
        for q in queries {
            if multi {
                out.push(format!("=== {q} ==="));
            }
            let ql = q.to_ascii_lowercase();
            let mut by_sha: HashMap<String, (serde_json::Value, Vec<String>)> = HashMap::new();
            let mut order: Vec<String> = Vec::new();

            for src in &self.sources {
                let sname = src.name().to_string();
                let items: Vec<serde_json::Value> = match src {
                    ResolvedSource::Local { md_dir, .. } => {
                        let root_abs = fs::canonicalize(md_dir).unwrap_or_else(|_| md_dir.clone());
                        let manifests = load_all_manifests(&root_abs);
                        let mut v: Vec<serde_json::Value> = manifests
                            .values()
                            .filter(|m| {
                                m.md_path.to_ascii_lowercase().contains(&ql)
                                    || m.title.to_ascii_lowercase().contains(&ql)
                                    || m.headings.to_ascii_lowercase().contains(&ql)
                            })
                            .map(|m| {
                                serde_json::json!({
                                    "md_path": m.md_path, "raw_sha256": m.raw_sha256,
                                    "vendor": m.vendor, "tool": m.tool, "version": m.version,
                                    "is_latest": m.is_latest, "priority": m.priority, "title": m.title,
                                })
                            })
                            .collect();
                        v.sort_by(|a, b| a["md_path"].as_str().cmp(&b["md_path"].as_str()));
                        v
                    }
                    ResolvedSource::Postgres { dsn, .. } => {
                        pg::pg_find(dsn, &[q.clone()]).unwrap_or_default().into_iter().flat_map(|(_, v)| v).collect()
                    }
                    ResolvedSource::Remote { url, .. } => {
                        let enc = q.replace(' ', "%20");
                        ureq::get(&format!("{url}/v1/find?q={enc}"))
                            .call()
                            .ok()
                            .and_then(|r| r.into_json::<serde_json::Value>().ok())
                            .and_then(|v| v["items"].as_array().cloned())
                            .unwrap_or_default()
                    }
                };
                for it in items {
                    let md_p = it["md_path"].as_str().unwrap_or("").to_string();
                    let sha = it["raw_sha256"].as_str().unwrap_or("").to_string();
                    let ven = it["vendor"].as_str().unwrap_or("general");
                    let tl = it["tool"].as_str().unwrap_or("general");
                    let ver = it["version"].as_str().unwrap_or("v1.0");
                    let fresh = if it["is_latest"].as_bool().unwrap_or(true) { "latest" } else { "superseded" };
                    let label = if self.federated() {
                        format!("{sname} | {ven}/{tl} {ver} ({fresh})")
                    } else {
                        format!("{ven}/{tl} {ver} ({fresh})")
                    };
                    let key = if sha.is_empty() { md_p } else { sha };
                    if let Some((_, labels)) = by_sha.get_mut(&key) {
                        if !labels.contains(&label) {
                            labels.push(label);
                        }
                    } else {
                        order.push(key.clone());
                        by_sha.insert(key, (it, vec![label]));
                    }
                }
            }
            for k in order {
                if let Some((it, labels)) = by_sha.remove(&k) {
                    let md_p = it["md_path"].as_str().unwrap_or("");
                    let title = it["title"].as_str().unwrap_or("");
                    out.push(format!("[{}] {}\t{}", labels.join(", "), md_p, title));
                }
            }
        }
        Ok(out.join("\n"))
    }

    fn sources(&self, filter: &str, as_json: bool) -> Result<String, String> {
        let mut all = Vec::new();
        for src in &self.sources {
            let sname = src.name().to_string();
            let mut items: Vec<serde_json::Value> = match src {
                ResolvedSource::Local { md_dir, .. } => {
                    let root_abs = fs::canonicalize(md_dir).unwrap_or_else(|_| md_dir.clone());
                    let manifests = load_all_manifests(&root_abs);
                    let mut counts: BTreeMap<(String, String, String, String), (bool, usize)> = BTreeMap::new();
                    for m in manifests.values() {
                        let e = counts
                            .entry((m.category.clone(), m.vendor.clone(), m.tool.clone(), m.version.clone()))
                            .or_insert((false, 0));
                        e.0 = e.0 || m.is_latest;
                        e.1 += 1;
                    }
                    counts
                        .into_iter()
                        .map(|((c, v, t, ver), (lat, docs))| {
                            serde_json::json!({"category": c, "vendor": v, "tool": t, "version": ver, "is_latest": lat, "docs": docs})
                        })
                        .collect()
                }
                ResolvedSource::Postgres { dsn, .. } => pg::pg_sources(dsn).unwrap_or_default(),
                ResolvedSource::Remote { url, .. } => {
                    ureq::get(&format!("{url}/v1/sources"))
                        .call()
                        .ok()
                        .and_then(|r| r.into_json::<serde_json::Value>().ok())
                        .and_then(|v| v["sources"].as_array().cloned())
                        .unwrap_or_default()
                }
            };
            for it in &mut items {
                if self.federated() {
                    it["source"] = serde_json::json!(sname);
                }
            }
            all.extend(items);
        }
        let ft = filter.to_ascii_lowercase();
        let filtered: Vec<serde_json::Value> = all
            .into_iter()
            .filter(|it| ft.is_empty() || it.to_string().to_ascii_lowercase().contains(&ft))
            .collect();
        if as_json {
            Ok(serde_json::to_string_pretty(&filtered).unwrap_or_default())
        } else {
            let lines: Vec<String> = filtered
                .iter()
                .map(|it| {
                    let fresh = if it["is_latest"].as_bool().unwrap_or(true) { "latest" } else { "superseded" };
                    let prefix = it["source"].as_str().map(|s| format!("[{s}] ")).unwrap_or_default();
                    format!(
                        "{prefix}{:10} {}/{}/{} ({fresh}, {} docs)",
                        it["category"].as_str().unwrap_or("docs"),
                        it["vendor"].as_str().unwrap_or("general"),
                        it["tool"].as_str().unwrap_or("general"),
                        it["version"].as_str().unwrap_or("v1.0"),
                        it["docs"].as_u64().unwrap_or(0)
                    )
                })
                .collect();
            Ok(lines.join("\n"))
        }
    }

    fn fetch_image_bytes(&self, rel: &str) -> Result<(PathBuf, Vec<u8>), String> {
        for src in &self.sources {
            match src {
                ResolvedSource::Local { md_dir, .. } => {
                    if let Ok(p) = safe_join(md_dir, rel) {
                        if let Ok(bytes) = fs::read(&p) {
                            return Ok((p, bytes));
                        }
                    }
                }
                ResolvedSource::Remote { url, .. } => {
                    let enc = rel.replace('/', "%2F").replace(' ', "%20");
                    if let Ok(resp) = ureq::get(&format!("{url}/v1/image?path={enc}")).call() {
                        let mut bytes = Vec::new();
                        if resp.into_reader().read_to_end(&mut bytes).is_ok() && !bytes.is_empty() {
                            let dest = std::env::temp_dir().join("docrag_images");
                            let _ = fs::create_dir_all(&dest);
                            let fname = Path::new(rel).file_name().and_then(|s| s.to_str()).unwrap_or("figure.png");
                            let out_p = dest.join(fname);
                            let _ = fs::write(&out_p, &bytes);
                            return Ok((out_p, bytes));
                        }
                    }
                }
                ResolvedSource::Postgres { .. } => {}
            }
        }
        Err(format!("image not found: {rel}"))
    }
}

impl McpBackend for Engine {
    fn has_lancedb(&self) -> bool {
        has_lancedb_index(&self.sources)
    }

    fn call_tool(&self, name: &str, args: &serde_json::Value) -> Result<Vec<serde_json::Value>, String> {
        let str_arr = |k: &str| -> Vec<String> {
            args[k]
                .as_array()
                .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                .unwrap_or_default()
        };
        match name {
            "ls" => Ok(vec![serde_json::json!({"type": "text", "text": self.ls(&str_arr("subdirs"))?})]),
            "sources" => Ok(vec![serde_json::json!({"type": "text", "text": self.sources("", false)?})]),
            "find" => Ok(vec![serde_json::json!({"type": "text", "text": self.find(&str_arr("queries"))?})]),
            "stat" => Ok(vec![serde_json::json!({"type": "text", "text": self.stat(&str_arr("paths"))?})]),
            "grep" => {
                let text = self.grep(
                    &str_arr("patterns"),
                    args["subdir"].as_str().unwrap_or(""),
                    args["vendor"].as_str(),
                    args["tool"].as_str(),
                    &str_arr("versions"),
                    args["all_versions"].as_bool().unwrap_or(false),
                    args["case_sensitive"].as_bool().unwrap_or(false),
                    args["files_only"].as_bool().unwrap_or(false),
                    args["count_only"].as_bool().unwrap_or(false),
                    args["context"].as_u64().unwrap_or(0) as usize,
                )?;
                Ok(vec![serde_json::json!({"type": "text", "text": text})])
            }
            "read" => {
                let text = self.read(
                    &str_arr("specs"),
                    args["start"].as_u64().unwrap_or(1) as usize,
                    args["end"].as_u64().unwrap_or(0) as usize,
                )?;
                Ok(vec![serde_json::json!({"type": "text", "text": text})])
            }
            "image" => {
                let mut content = Vec::new();
                for rel in str_arr("images") {
                    let (_, bytes) = self.fetch_image_bytes(&rel)?;
                    let b64 = base64::engine::general_purpose::STANDARD.encode(&bytes);
                    content.push(serde_json::json!({"type": "text", "text": format!("Figure: {rel}")}));
                    content.push(serde_json::json!({"type": "image", "data": b64, "mimeType": "image/png"}));
                }
                Ok(content)
            }
            "search" if self.has_lancedb() => {
                let q = args["query"].as_str().unwrap_or("");
                let lim = args["limit"].as_u64().unwrap_or(10);
                let out = run_lancedb_search(&self.sources, q, lim as usize)?;
                Ok(vec![serde_json::json!({"type": "text", "text": out})])
            }
            _ => Err(format!("unknown tool: {name}")),
        }
    }
}

fn run_lancedb_search(sources: &[ResolvedSource], query: &str, limit: usize) -> Result<String, String> {
    // Delegate to optional Python lancedb helper if installed, fusing across sources via RRF
    let md_dirs: Vec<String> = sources
        .iter()
        .filter_map(|s| match s {
            ResolvedSource::Local { md_dir, .. } => Some(md_dir.to_string_lossy().to_string()),
            _ => None,
        })
        .collect();
    let mut cmd = Command::new("uv");
    cmd.args(["run", "python", "-m", "docrag.search_lancedb", query, "--limit", &limit.to_string()]);
    for d in md_dirs {
        cmd.args(["--md", &d]);
    }
    let out = cmd.output().map_err(|e| format!("lancedb search error: {e}"))?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).to_string());
    }
    Ok(String::from_utf8_lossy(&out.stdout).to_string())
}

// --- HTTP Server (Zero Auth, --memory or filesystem) ---

fn respond_json(req: tiny_http::Request, code: u16, val: serde_json::Value, etag: Option<&str>) {
    let body = serde_json::to_string(&val).unwrap_or_else(|_| "{}".to_string());
    let mut resp = tiny_http::Response::from_string(body)
        .with_status_code(code)
        .with_header(tiny_http::Header::from_bytes("Content-Type", "application/json").unwrap());
    if let Some(e) = etag {
        resp = resp.with_header(tiny_http::Header::from_bytes("ETag", e).unwrap());
    }
    let _ = req.respond(resp);
}

fn run_serve_memory(raw_root: PathBuf, md_root: PathBuf, snapshot: Option<PathBuf>, host: String, port: u16) -> Result<(), String> {
    let t0 = Instant::now();
    let snap_path = snapshot.unwrap_or_else(|| md_root.with_file_name("store.docrag.zst"));
    let db = if snap_path.is_file() {
        let loaded = MemDb::load_snapshot(&snap_path)?;
        eprintln!("docrag (memory) restored {} docs in {:.2}s", loaded.len(), t0.elapsed().as_secs_f64());
        loaded
    } else {
        let loaded = MemDb::load_from_md_dir(&md_root)?;
        let _ = loaded.save_snapshot(&snap_path);
        eprintln!("docrag (memory) loaded {} docs in {:.2}s", loaded.len(), t0.elapsed().as_secs_f64());
        loaded
    };
    let addr = format!("{host}:{port}");
    let server = tiny_http::Server::http(&addr).map_err(|e| format!("bind error: {e}"))?;
    println!("docrag listening on http://{addr}");
    let shared = Arc::new(RwLock::new(db));
    let snap_arc = Arc::new(snap_path);

    for mut req in server.incoming_requests() {
        let shared = Arc::clone(&shared);
        let snap_arc = Arc::clone(&snap_arc);
        let raw_root = raw_root.clone();
        let md_root = md_root.clone();
        std::thread::spawn(move || {
            let url = req.url().to_string();
            let (path, query) = url.split_once('?').unwrap_or((&url, ""));
            let method = req.method().as_str().to_string();
            let qparam = |key: &str| -> String {
                for kv in query.split('&') {
                    if let Some((k, v)) = kv.split_once('=') {
                        if k == key {
                            return v.replace("%2F", "/").replace("%2f", "/").replace("%20", " ");
                        }
                    }
                }
                String::new()
            };
            match (method.as_str(), path) {
                ("GET", "/v1/health") => {
                    let db = shared.read().unwrap();
                    respond_json(req, 200, serde_json::json!({"ok": true, "mode": "memory", "docs": db.len(), "etag": db.etag()}), None);
                }
                ("GET", "/v1/manifest") => {
                    let db = shared.read().unwrap();
                    let etag = db.etag();
                    respond_json(req, 200, serde_json::json!({"etag": etag, "manifest": db.manifest_tsv()}), Some(&etag));
                }
                ("GET", "/v1/sources") => {
                    let db = shared.read().unwrap();
                    respond_json(req, 200, serde_json::json!({"sources": db.sources()}), None);
                }
                ("GET", "/v1/ls") => {
                    let db = shared.read().unwrap();
                    respond_json(req, 200, serde_json::json!({"entries": db.ls(&qparam("subdir"))}), None);
                }
                ("GET", "/v1/find") => {
                    let db = shared.read().unwrap();
                    respond_json(req, 200, serde_json::json!({"items": db.find(&qparam("q"))}), None);
                }
                ("POST", "/v1/stat") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let db = shared.read().unwrap();
                    let items: Vec<serde_json::Value> = v["paths"]
                        .as_array()
                        .map(|a| a.iter().map(|p| db.stat(p.as_str().unwrap_or(""))).collect())
                        .unwrap_or_default();
                    respond_json(req, 200, serde_json::json!({"items": items}), None);
                }
                ("GET", "/v1/image") => {
                    let p = qparam("path");
                    match safe_join(&md_root, &p).and_then(|img| fs::read(&img).map_err(|e| e.to_string())) {
                        Ok(bytes) => {
                            let resp = tiny_http::Response::from_data(bytes)
                                .with_header(tiny_http::Header::from_bytes("Content-Type", "image/png").unwrap());
                            let _ = req.respond(resp);
                        }
                        Err(e) => respond_json(req, 404, serde_json::json!({"error": e}), None),
                    }
                }
                ("GET", "/v1/read") => {
                    let p = qparam("path");
                    let s = qparam("start").parse().unwrap_or(1);
                    let e = qparam("end").parse().unwrap_or(0);
                    let db = shared.read().unwrap();
                    respond_json(req, 200, db.read(&p, s, e), None);
                }
                ("POST", "/v1/grep") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let pat = v["pattern"].as_str().unwrap_or("");
                    let subdir = v["subdir"].as_str().unwrap_or("");
                    let vendor = v["vendor"].as_str();
                    let tool = v["tool"].as_str();
                    let versions: Vec<String> = v["versions"]
                        .as_array()
                        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                        .unwrap_or_default();
                    let all_ver = v["all_versions"].as_bool().unwrap_or(false);
                    let cs = v["case_sensitive"].as_bool().unwrap_or(false);
                    let fo = v["files_only"].as_bool().unwrap_or(false);
                    let co = v["count_only"].as_bool().unwrap_or(false);
                    let ctx = v["context"].as_u64().unwrap_or(0) as usize;
                    let db = shared.read().unwrap();
                    match db.grep(pat, subdir, vendor, tool, &versions, all_ver, cs, fo, co, ctx) {
                        Ok(matches) => respond_json(req, 200, serde_json::json!({"matches": matches}), None),
                        Err(e) => respond_json(req, 400, serde_json::json!({"error": e}), None),
                    }
                }
                ("POST", "/v1/upload") => {
                    let mut body = String::new();
                    let _ = req.as_reader().read_to_string(&mut body);
                    let v: serde_json::Value = serde_json::from_str(&body).unwrap_or_default();
                    let category = v["category"].as_str().unwrap_or("docs");
                    let vendor = v["vendor"].as_str().unwrap_or("general");
                    let tool = v["tool"].as_str().unwrap_or("general");
                    let version = v["version"].as_str().unwrap_or("v1.0");
                    let is_latest = v["is_latest"].as_bool().unwrap_or(true);
                    let replace = v["replace"].as_bool().unwrap_or(false);
                    let filename = v["filename"].as_str().unwrap_or("uploaded.md");
                    let b64 = v["content_b64"].as_str().unwrap_or("");
                    let Ok(bytes) = base64::engine::general_purpose::STANDARD.decode(b64) else {
                        respond_json(req, 400, serde_json::json!({"error": "invalid base64"}), None);
                        return;
                    };
                    let mut h = Sha256::new();
                    h.update(&bytes);
                    let sha = format!("{:x}", h.finalize());
                    let ver = norm_ver(version);
                    let raw_rel = format!("raw/{vendor}/{tool}/{ver}-{}/{filename}", &sha[..12]);
                    let md_rel = if category == "feedback" || category == "internal" {
                        format!("{category}/{ver}/{filename}")
                    } else {
                        format!("{category}/{vendor}/{tool}/{ver}/{filename}")
                    };
                    let _ = &raw_root;
                    let mut db = shared.write().unwrap();
                    match db.upsert(
                        &md_rel, &raw_rel, &sha, category, vendor, tool, &ver, is_latest, replace,
                        "", "", "", &String::from_utf8_lossy(&bytes),
                    ) {
                        Ok(res) => {
                            let _ = db.save_snapshot(&snap_arc);
                            respond_json(req, 200, res, None);
                        }
                        Err(e) => respond_json(req, 409, serde_json::json!({"error": e}), None),
                    }
                }
                _ => respond_json(req, 404, serde_json::json!({"error": "not found"}), None),
            }
        });
    }
    Ok(())
}

fn main() {
    // Dynamic subcommand visibility (Section 12): unhide `search` ONLY when a LanceDB index exists
    let raw_args: Vec<String> = std::env::args().collect();
    let cfg_arg = raw_args
        .windows(2)
        .find(|w| w[0] == "--config")
        .map(|w| PathBuf::from(&w[1]));
    let pre_cfg = load_cfg(cfg_arg.as_deref());
    let pre_sources = resolve_sources(&pre_cfg, None, None);
    let show_search = has_lancedb_index(&pre_sources);

    let mut cmd = Cli::command();
    if show_search {
        cmd = cmd.mut_subcommand("search", |sub| sub.hide(false));
    }
    let matches = cmd.get_matches();
    let cli = match <Cli as clap::FromArgMatches>::from_arg_matches(&matches) {
        Ok(c) => c,
        Err(e) => e.exit(),
    };

    let cfg = load_cfg(cli.config.as_deref());

    let res: Result<(), String> = match cli.cmd {
        Cmd::InitDb { dsn } => {
            let d = dsn.unwrap_or_else(|| cfg.postgres.dsn.clone());
            if d.is_empty() {
                Err("provide --dsn or set [postgres] dsn in docrag.toml".into())
            } else {
                pg::init_schema(&d).map(|_| println!("{}", serde_json::json!({"ok": true, "initialized": "postgres"})))
            }
        }
        Cmd::Ls { subdirs, md } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            eng.ls(&subdirs).map(|s| if !s.is_empty() { println!("{s}"); })
        }
        Cmd::Stat { paths, md } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            eng.stat(&paths).map(|s| println!("{s}"))
        }
        Cmd::Grep {
            patterns, md, subdir, vendor, tool, versions, all_versions,
            line_number: _, ignore_case: _, extended_regexp: _, case_sensitive,
            files_with_matches, count, context,
        } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            eng.grep(
                &patterns, &subdir, vendor.as_deref(), tool.as_deref(), &versions,
                all_versions, case_sensitive, files_with_matches, count, context,
            )
            .map(|s| println!("{s}"))
        }
        Cmd::Read { specs, start, end, md } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            eng.read(&specs, start, end).map(|s| println!("{s}"))
        }
        Cmd::Find { queries, md } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            eng.find(&queries).map(|s| if !s.is_empty() { println!("{s}"); })
        }
        Cmd::Sources { md, filter, json } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            eng.sources(&filter, json).map(|s| if !s.is_empty() { println!("{s}"); })
        }
        Cmd::Image { images, md, out_dir } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            (|| -> Result<(), String> {
                for rel in &images {
                    let (p, bytes) = eng.fetch_image_bytes(rel)?;
                    if let Some(ref od) = out_dir {
                        fs::create_dir_all(od).map_err(|e| e.to_string())?;
                        let fname = Path::new(rel).file_name().and_then(|s| s.to_str()).unwrap_or("figure.png");
                        let dest = od.join(fname);
                        fs::write(&dest, bytes).map_err(|e| e.to_string())?;
                        println!("{}", dest.display());
                    } else {
                        println!("{}", p.display());
                    }
                }
                Ok(())
            })()
        }
        Cmd::Upload {
            sources, name, text, category, vendor, tool, version, not_latest, replace, no_compress, raw, md,
        } => {
            if !cfg.allow_upload {
                Err("uploads are disabled in docrag.toml (set `allow_upload = true` on authorized uploader machines)".into())
            } else {
                let is_latest = !not_latest;
                let mut files: Vec<(String, Vec<u8>)> = Vec::new();
                if !sources.is_empty() {
                    for s in &sources {
                        if s.is_file() {
                            let fname = if files.is_empty() {
                                name.clone().unwrap_or_else(|| s.file_name().unwrap().to_string_lossy().to_string())
                            } else {
                                s.file_name().unwrap().to_string_lossy().to_string()
                            };
                            match fs::read(s) {
                                Ok(b) => files.push((fname, b)),
                                Err(e) => { eprintln!("docrag error: {e}"); std::process::exit(1); }
                            }
                        } else {
                            eprintln!("docrag error: source not found: {}", s.display());
                            std::process::exit(1);
                        }
                    }
                } else {
                    let body = text.unwrap_or_else(|| {
                        let mut buf = String::new();
                        let _ = io::stdin().read_to_string(&mut buf);
                        buf
                    });
                    if body.trim().is_empty() {
                        eprintln!("docrag error: provide source paths, --text, or pipe stdin");
                        std::process::exit(1);
                    }
                    files.push((name.unwrap_or_else(|| "uploaded.md".into()), body.into_bytes()));
                }

                let resolved = resolve_sources(&cfg, md.as_deref(), raw.as_deref());
                let target = resolved.first().cloned().unwrap();
                let mut results = Vec::new();
                let mut err_opt = None;
                for (fname, data) in files {
                    let r = match &target {
                        ResolvedSource::Local { md_dir, raw_dir, .. } => {
                            local_upload_one(raw_dir, md_dir, &category, &vendor, &tool, &version, is_latest, replace, !no_compress, &fname, &data)
                        }
                        ResolvedSource::Postgres { dsn, .. } => {
                            let ver = norm_ver(&version);
                            let mut h = Sha256::new();
                            h.update(&data);
                            let sha = format!("{:x}", h.finalize());
                            let raw_rel = format!("raw/{vendor}/{tool}/{ver}-{}/{fname}", &sha[..12]);
                            let md_rel = if category == "feedback" || category == "internal" {
                                format!("{category}/{ver}/{fname}")
                            } else {
                                format!("{category}/{vendor}/{tool}/{ver}/{fname}")
                            };
                            pg::pg_upsert_doc(
                                dsn, &md_rel, &raw_rel, &sha, &String::from_utf8_lossy(&data),
                                &category, &vendor, &tool, &ver, is_latest, replace, "", "", "",
                            )
                        }
                        ResolvedSource::Remote { url, .. } => {
                            let payload = serde_json::json!({
                                "category": category, "vendor": vendor, "tool": tool,
                                "version": version, "is_latest": is_latest, "replace": replace,
                                "filename": fname,
                                "content_b64": base64::engine::general_purpose::STANDARD.encode(&data),
                            });
                            match ureq::post(&format!("{url}/v1/upload")).send_json(payload) {
                                Ok(resp) => resp.into_json::<serde_json::Value>().map_err(|e| e.to_string()),
                                Err(ureq::Error::Status(_, resp)) => Err(resp.into_string().unwrap_or_else(|_| "upload rejected".into())),
                                Err(e) => Err(e.to_string()),
                            }
                        }
                    };
                    match r {
                        Ok(v) => results.push(v),
                        Err(e) => { err_opt = Some(e); break; }
                    }
                }
                if let Some(e) = err_opt {
                    Err(e)
                } else {
                    println!("{}", serde_json::to_string_pretty(&serde_json::json!({"results": results})).unwrap());
                    Ok(())
                }
            }
        }
        Cmd::Serve { raw, md, host, port, memory: _, snapshot } => {
            run_serve_memory(raw, md, snapshot, host, port)
        }
        Cmd::Mcp { md } => {
            let eng = Engine { sources: resolve_sources(&cfg, md.as_deref(), None) };
            mcp::run_stdio_mcp(&eng)
        }
        Cmd::Search { query, limit, md } => {
            let sources = resolve_sources(&cfg, md.as_deref(), None);
            if !has_lancedb_index(&sources) {
                Err("unknown command: search".into())
            } else {
                run_lancedb_search(&sources, &query, limit).map(|s| println!("{s}"))
            }
        }
    };

    if let Err(e) = res {
        eprintln!("docrag error: {e}");
        std::process::exit(1);
    }
}
