mod engine;
mod handoff;
mod mcp;
mod search;
mod server;
mod store;

use base64::Engine as _;
use clap::{CommandFactory, FromArgMatches, Parser, Subcommand};
use engine::{Engine, GrepArgs, RemoteErr, Source};
use handoff::{AddOpts, Ingester, Outcome};
use serde_json::{json, Value};
use std::io::{self, IsTerminal, Write};
use std::path::{Path, PathBuf};
use store::EXIT_EXISTS;

#[derive(Parser)]
#[command(name = "docrag", version, about = "Documentation store for AI agents: grep, read, figures and citations over local folders and docrag servers")]
struct Cli {
    /// Path to docrag.toml (default: ./docrag.toml if present)
    #[arg(long, global = true)]
    config: Option<PathBuf>,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// List folders and files (like `ls`)
    Ls {
        subdirs: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Provenance of 1+ files: raw_path, raw_sha256, version, is_latest, other versions
    Stat {
        #[arg(required = true)]
        paths: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Regex grep (latest versions unless --version/--all-versions); output is never truncated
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
        /// One or more versions (repeat or comma-separate)
        #[arg(short = 'V', long = "version", value_delimiter = ',')]
        versions: Vec<String>,
        #[arg(long)]
        all_versions: bool,
        /// Ignore case
        #[arg(short = 'i', long)]
        ignore_case: bool,
        /// Line numbers (always shown)
        #[arg(short = 'n', long = "line-number")]
        _line_number: bool,
        /// Extended regex (always on)
        #[arg(short = 'E', long = "extended-regexp")]
        _extended: bool,
        /// Only list matching files
        #[arg(short = 'l', long)]
        files_with_matches: bool,
        /// Only count matches per file
        #[arg(short = 'c', long)]
        count: bool,
        /// Lines of context
        #[arg(short = 'C', long, default_value_t = 0)]
        context: usize,
    },
    /// Read files or line ranges: `docrag read path:120-180 path:42 path`
    Read {
        #[arg(required = true)]
        specs: Vec<String>,
        #[arg(long, default_value_t = 1)]
        start: usize,
        /// Last line (0 = end of file)
        #[arg(long, default_value_t = 0)]
        end: usize,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// List category/vendor/tool/version corpora
    Sources {
        #[arg(long)]
        md: Option<PathBuf>,
        #[arg(long, default_value = "")]
        filter: String,
        #[arg(long)]
        json: bool,
    },
    /// Find files by path, title or heading substring
    Find {
        #[arg(required = true)]
        queries: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Print the local path of figure PNGs (remote figures are downloaded first)
    Image {
        #[arg(required = true)]
        images: Vec<String>,
        #[arg(long)]
        md: Option<PathBuf>,
        #[arg(short = 'o', long)]
        out_dir: Option<PathBuf>,
    },
    /// Add documents (PDF, Office, HTML, CSV, Markdown, text) via docrag-ingest, here or on the server
    #[command(hide = true)]
    Ingest {
        #[arg(required = true)]
        paths: Vec<PathBuf>,
        /// Store a single file under this name
        #[arg(long)]
        name: Option<String>,
        #[arg(long, default_value = "docs", value_parser = ["docs", "src", "internal", "feedback"])]
        category: String,
        #[arg(long)]
        vendor: String,
        #[arg(long)]
        tool: String,
        #[arg(long)]
        version: String,
        /// Add as an older version, not the latest
        #[arg(long)]
        not_latest: bool,
        /// Replace a version that exists with different content (the old original is archived)
        #[arg(long)]
        replace: bool,
        #[arg(long)]
        md: Option<PathBuf>,
        #[arg(long)]
        raw: Option<PathBuf>,
    },
    /// Semantic search for passages by meaning
    #[command(hide = true)]
    Search {
        query: String,
        #[arg(long, default_value_t = 10)]
        limit: usize,
        #[arg(short = 'V', long = "version", value_delimiter = ',')]
        versions: Vec<String>,
        #[arg(long)]
        all_versions: bool,
        #[arg(long)]
        md: Option<PathBuf>,
    },
    /// Serve a local store over HTTP
    Serve {
        #[arg(long)]
        md: Option<PathBuf>,
        #[arg(long)]
        raw: Option<PathBuf>,
        #[arg(long, default_value = "127.0.0.1")]
        host: String,
        #[arg(long, default_value_t = 8321)]
        port: u16,
    },
    /// Read-only MCP server on stdio
    Mcp {
        #[arg(long)]
        md: Option<PathBuf>,
    },
}

impl mcp::McpBackend for Engine {
    fn has_search(&self) -> bool {
        Engine::has_search(self)
    }

    fn call_tool(&self, name: &str, a: &Value) -> Result<Vec<Value>, String> {
        let list = |k: &str| -> Vec<String> {
            a[k].as_array().map(|x| x.iter().filter_map(|v| v.as_str().map(String::from)).collect()).unwrap_or_default()
        };
        let text = |t: String| Ok(vec![json!({"type": "text", "text": t})]);
        match name {
            "ls" => text(self.ls(&list("subdirs"))),
            "sources" => text(self.sources_list("", false)),
            "find" => text(self.find(&list("queries"))),
            "stat" => text(self.stat(&list("paths"))),
            "grep" => text(self.grep(
                &list("patterns"),
                &GrepArgs {
                    subdir: a["subdir"].as_str().unwrap_or("").to_string(),
                    vendor: a["vendor"].as_str().map(String::from),
                    tool: a["tool"].as_str().map(String::from),
                    versions: list("versions"),
                    all_versions: a["all_versions"].as_bool().unwrap_or(false),
                    ignore_case: a["ignore_case"].as_bool().unwrap_or(false),
                    files_only: a["files_only"].as_bool().unwrap_or(false),
                    count_only: a["count_only"].as_bool().unwrap_or(false),
                    context: a["context"].as_u64().unwrap_or(0) as usize,
                },
            )?),
            "read" => text(self.read(&list("specs"), a["start"].as_u64().unwrap_or(1) as usize, a["end"].as_u64().unwrap_or(0) as usize)),
            "image" => {
                let mut content = Vec::new();
                for rel in list("images") {
                    let (_, bytes) = self.image(&rel)?;
                    content.push(json!({"type": "text", "text": format!("Figure: {rel}")}));
                    content.push(json!({"type": "image", "data": base64::engine::general_purpose::STANDARD.encode(&bytes), "mimeType": "image/png"}));
                }
                Ok(content)
            }
            "search" if Engine::has_search(self) => text(self.search(
                a["query"].as_str().unwrap_or(""),
                a["limit"].as_u64().unwrap_or(10) as usize,
                &list("versions"),
                a["all_versions"].as_bool().unwrap_or(false),
            )?),
            _ => Err(format!("unknown tool: {name}")),
        }
    }
}

enum Fail {
    Msg(String),
    Exists(String),
}

impl From<String> for Fail {
    fn from(s: String) -> Self {
        Fail::Msg(s)
    }
}

/// Ask on the terminal whether to replace an existing version; never asks when not interactive.
fn confirm_replace(what: &str) -> bool {
    if !io::stdin().is_terminal() {
        return false;
    }
    eprint!("{what}. Replace it? [y/N]: ");
    let _ = io::stderr().flush();
    let mut ans = String::new();
    let _ = io::stdin().read_line(&mut ans);
    matches!(ans.trim().to_lowercase().as_str(), "y" | "yes")
}

/// Ingest each file: through `docrag-ingest` on this machine (local store) or the server (remote store).
fn run_ingest(target: &Source, ingester: &Ingester, files: Vec<(String, PathBuf)>, o: &AddOpts, max_bytes: u64) -> Result<Vec<Value>, Fail> {
    if matches!(target, Source::Remote { .. }) {
        for (rel, path) in &files {
            let size = std::fs::metadata(path).map(|m| m.len()).unwrap_or(0);
            if size > max_bytes {
                return Err(Fail::Msg(format!("{rel} is larger than max_upload_mb ({} MB)", max_bytes / 1024 / 1024)));
            }
        }
    }
    let mut results = Vec::new();
    for (rel, path) in files {
        let mut replace = o.replace;
        loop {
            let outcome = match target {
                Source::Local { md_dir, raw_dir, .. } => {
                    ingester.add(md_dir, raw_dir, &rel, &path, &AddOpts { replace, ..*o }, false)
                }
                Source::Remote { url, .. } => {
                    let data = std::fs::read(&path).map_err(|e| format!("{}: {e}", path.display()))?;
                    let body = json!({
                        "filename": rel, "content_b64": base64::engine::general_purpose::STANDARD.encode(&data),
                        "category": o.category, "vendor": o.vendor, "tool": o.tool, "version": o.version,
                        "is_latest": o.is_latest, "replace": replace,
                    });
                    match engine::remote_post(url, "/v1/ingest", body) {
                        Ok(v) => Outcome::Done(v["results"].as_array().cloned().unwrap_or_default()),
                        Err(RemoteErr::Rejected(409, e)) => Outcome::Exists(e),
                        Err(RemoteErr::Rejected(_, e)) | Err(RemoteErr::Unreachable(e)) => Outcome::Failed(e),
                    }
                }
            };
            match outcome {
                Outcome::Done(res) => {
                    results.extend(res);
                    break;
                }
                Outcome::Exists(e) if !replace && confirm_replace(&e) => replace = true,
                Outcome::Exists(e) => return Err(Fail::Exists(format!("{e}; pass --replace to replace it"))),
                Outcome::Failed(e) => return Err(Fail::Msg(format!("{rel}: {e}"))),
            }
        }
    }
    Ok(results)
}

fn tempdir_for_upload() -> PathBuf {
    std::env::temp_dir().join(format!("docrag-pack-{}", std::process::id()))
}

/// Print a line; exit quietly if the reader went away (e.g. `docrag grep ... | head`).
fn emit(s: &str) {
    let mut out = io::stdout().lock();
    if writeln!(out, "{s}").and_then(|_| out.flush()).is_err() {
        std::process::exit(0);
    }
}

fn config_arg(args: &[String]) -> Option<PathBuf> {
    args.iter().enumerate().find_map(|(i, a)| {
        if a == "--config" {
            args.get(i + 1).map(PathBuf::from)
        } else {
            a.strip_prefix("--config=").map(PathBuf::from)
        }
    })
}

fn main() {
    // Commands whose backend is missing are hidden, never listed as "not enabled".
    let args: Vec<String> = std::env::args().collect();
    let pre_cfg = engine::load_config(config_arg(&args).as_deref()).unwrap_or_default();
    let pre_sources = engine::resolve_sources(&pre_cfg, None, None);
    let pre_ingester = Ingester::new(&pre_cfg.ingest_command);
    let mut cmd = Cli::command();
    let can_ingest = pre_cfg.allow_upload
        && match pre_sources.first() {
            Some(Source::Local { .. }) => pre_ingester.available(),
            Some(Source::Remote { .. }) => true, // the server answers whether it takes uploads
            None => false,
        };
    if can_ingest {
        cmd = cmd.mut_subcommand("ingest", |s| s.hide(false));
    }
    let wants_search = args.iter().any(|a| matches!(a.as_str(), "--help" | "-h" | "help" | "search")) || args.len() == 1;
    if wants_search && (Engine { sources: pre_sources, search: pre_cfg.search }).has_search() {
        cmd = cmd.mut_subcommand("search", |s| s.hide(false));
    }
    let cli = match Cli::from_arg_matches(&cmd.get_matches()) {
        Ok(c) => c,
        Err(e) => e.exit(),
    };
    let cfg = match engine::load_config(cli.config.as_deref()) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("docrag error: {e}");
            std::process::exit(1);
        }
    };
    let eng = |md: Option<&Path>| Engine { sources: engine::resolve_sources(&cfg, md, None), search: cfg.search };
    let ingester = Ingester::new(&cfg.ingest_command);
    let print = |s: String| {
        if !s.is_empty() {
            emit(&s);
        }
    };

    let res: Result<(), Fail> = (|| -> Result<(), Fail> {
        match cli.cmd {
            Cmd::Ls { subdirs, md } => print(eng(md.as_deref()).ls(&subdirs)),
            Cmd::Stat { paths, md } => print(eng(md.as_deref()).stat(&paths)),
            Cmd::Grep { patterns, md, subdir, vendor, tool, versions, all_versions, ignore_case, files_with_matches, count, context, .. } => {
                let a = GrepArgs { subdir, vendor, tool, versions, all_versions, ignore_case, files_only: files_with_matches, count_only: count, context };
                emit(&eng(md.as_deref()).grep(&patterns, &a)?);
            }
            Cmd::Read { specs, start, end, md } => print(eng(md.as_deref()).read(&specs, start, end)),
            Cmd::Find { queries, md } => print(eng(md.as_deref()).find(&queries)),
            Cmd::Sources { md, filter, json } => print(eng(md.as_deref()).sources_list(&filter, json)),
            Cmd::Image { images, md, out_dir } => {
                let e = eng(md.as_deref());
                for rel in &images {
                    let (p, bytes) = e.image(rel)?;
                    match &out_dir {
                        Some(od) => {
                            let dest = od.join(store::clean_rel_name(rel.trim_start_matches('/'))?);
                            std::fs::create_dir_all(dest.parent().unwrap()).map_err(|e| e.to_string())?;
                            std::fs::write(&dest, bytes).map_err(|e| e.to_string())?;
                            emit(&dest.display().to_string());
                        }
                        None => emit(&p.display().to_string()),
                    }
                }
            }
            Cmd::Ingest { paths, name, category, vendor, tool, version, not_latest, replace, md, raw } => {
                if !cfg.allow_upload {
                    return Err(Fail::Msg("ingest is disabled in docrag.toml (allow_upload = false)".into()));
                }
                let target = engine::resolve_sources(&cfg, md.as_deref(), raw.as_deref()).remove(0);
                if matches!(target, Source::Local { .. }) && !ingester.available() {
                    return Err(Fail::Msg(format!("{} is not installed (pip install docrag-ingest)", ingester.cmd[0])));
                }
                // To a server, each folder goes up as one compressed archive (tar.zst) that the server unpacks.
                let packed = tempdir_for_upload();
                let files = if matches!(target, Source::Remote { .. }) {
                    handoff::pack_folders(&paths, name.as_deref(), &packed)?
                } else {
                    handoff::collect_files(&paths, name.as_deref())?
                };
                let o = AddOpts {
                    category: &category, vendor: &vendor, tool: &tool, version: &version,
                    is_latest: !not_latest, replace, index: cfg.search,
                };
                let results = run_ingest(&target, &ingester, files, &o, cfg.max_upload_bytes());
                let _ = std::fs::remove_dir_all(&packed);
                let results = results?;
                emit(&serde_json::to_string_pretty(&json!({"results": results})).unwrap());
            }
            Cmd::Search { query, limit, versions, all_versions, md } => {
                let e = eng(md.as_deref());
                if !e.has_search() {
                    return Err(Fail::Msg("unrecognized subcommand 'search'".into()));
                }
                emit(&e.search(&query, limit, &versions, all_versions)?);
            }
            Cmd::Serve { md, raw, host, port } => {
                let Source::Local { md_dir, raw_dir, .. } = engine::resolve_sources(&cfg, md.as_deref(), raw.as_deref()).remove(0) else {
                    return Err(Fail::Msg("serve needs a local store (paths.md_dir or --md)".into()));
                };
                let cfg_server = server::ServerCfg {
                    md: md_dir, raw: raw_dir, allow_upload: cfg.allow_upload, search: cfg.search, ingester,
                    max_upload_bytes: cfg.max_upload_bytes(), pool: server::Pool::new(cfg.max_conversions),
                };
                server::run(cfg_server, &host, port)?;
            }
            Cmd::Mcp { md } => mcp::run_stdio_mcp(&eng(md.as_deref()))?,
        }
        Ok(())
    })();

    match res {
        Ok(()) => {}
        Err(Fail::Msg(e)) => {
            eprintln!("docrag error: {e}");
            std::process::exit(1);
        }
        Err(Fail::Exists(e)) => {
            eprintln!("docrag error: {e}");
            std::process::exit(EXIT_EXISTS);
        }
    }
}
