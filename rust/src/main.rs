mod filters;
mod manifest;
use filters::Filters;
mod engine;
mod export;
mod indexer;
mod handoff;
mod mcp;
mod search;
mod server;
mod store;
mod original;
mod sync;
mod writer;

use base64::Engine as _;
use clap::{CommandFactory, FromArgMatches, Parser, Subcommand};
use engine::{Engine, GrepArgs, RemoteErr, Source};
use handoff::{AddOpts, Ingester, Outcome};
use serde_json::{json, Value};
use std::io::{self, IsTerminal, Write};
use std::path::{Path, PathBuf};
use store::EXIT_EXISTS;

#[derive(Parser)]
#[command(
    name = "docrag",
    version,
    about = "Documentation store for AI agents: grep, read, figures and citations over local folders and docrag servers"
)]
struct Cli {
    /// Path to docrag.toml (default: DOCRAG_CONFIG or ./docrag.toml if present)
    #[arg(long, global = true)]
    config: Option<PathBuf>,
    #[command(flatten)]
    selection: filters::Selection,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// List folders and files (like `ls`)
    Ls {
        #[command(flatten)]
        versions: filters::Versions,
        #[command(flatten)]
        filters: Filters,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
    },
    /// Provenance of 1+ files: raw_path, raw_sha256, version, is_latest, other versions
    Stat {
        #[arg(required = true)]
        paths: Vec<String>,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
    },
    /// Regex grep (latest versions unless --version/--all-versions); output is never truncated
    Grep {
        #[arg(required_unless_present = "extra")]
        pattern: Option<String>,
        /// Regular expression (repeatable). With -e all positional arguments are paths.
        #[arg(short = 'e', value_name = "PATTERN")]
        extra: Vec<String>,
        #[command(flatten)]
        filters: Filters,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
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
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
    },
    /// List category/vendor/tool/version corpora
    Sources {
        #[command(flatten)]
        versions: filters::Versions,
        #[command(flatten)]
        filters: Filters,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
        #[arg(long, default_value = "")]
        filter: String,
        #[arg(long)]
        json: bool,
    },
    /// Find files by path, title or heading substring
    Find {
        #[command(flatten)]
        versions: filters::Versions,
        query: String,
        #[command(flatten)]
        filters: Filters,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
    },
    /// Save an allowed original, or one PDF page as PNG
    #[command(hide = true)]
    Original {
        path: String,
        #[arg(long)]
        page: Option<usize>,
        #[arg(long)]
        out: PathBuf,
    },
    /// Print one row per figure. Cite the store path before the tab and open the local file after it.
    Image {
        #[arg(required = true)]
        images: Vec<String>,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
        #[arg(short = 'o', long)]
        out_dir: Option<PathBuf>,
    },
    /// Add documents (PDF, Office, HTML, CSV, Markdown, text) via docrag-ingest, here or on the server
    #[command(hide = true)]
    Ingest {
        /// Override the converter locally. Remote servers choose their own.
        #[arg(long, value_parser = ["docling", "docmill"])]
        converter: Option<String>,
        #[arg(required_unless_present = "from_github")]
        paths: Vec<PathBuf>,
        #[arg(long, conflicts_with_all = ["paths", "name"])]
        from_github: Option<String>,
        #[arg(long = "ref", requires = "from_github")]
        git_ref: Option<String>,
        #[arg(long = "path", requires = "from_github")]
        folders: Vec<String>,
        /// Store a single file under this name
        #[arg(long)]
        name: Option<String>,
        #[arg(long, default_value = "docs")]
        category: String,
        #[arg(long)]
        vendor: String,
        #[arg(long)]
        tool: String,
        #[arg(long, required_unless_present = "from_github")]
        version: Option<String>,
        /// Add as an older version, not the latest
        #[arg(long)]
        not_latest: bool,
        /// Replace a version that exists with different content (the old original is archived)
        #[arg(long)]
        replace: bool,
        /// Regenerate Markdown and figures even for unchanged originals
        #[arg(long)]
        reconvert: bool,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<String>,
        #[arg(long)]
        raw: Option<String>,
        #[arg(long)]
        archive: Option<String>,
    },
    /// Semantic search for passages by meaning (remote availability checked on use)
    #[command(hide = true)]
    Search {
        query: String,
        #[command(flatten)]
        filters: Filters,
        #[arg(long, default_value_t = 10)]
        limit: usize,
        #[arg(short = 'V', long = "version", value_delimiter = ',')]
        versions: Vec<String>,
        #[arg(long)]
        all_versions: bool,
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
    },
    /// Serve a local store over HTTP
    Serve {
        /// Markdown store to serve (defaults to paths.md_dir)
        #[arg(long)]
        md: Option<String>,
        /// Original files for uploads
        #[arg(long)]
        raw: Option<String>,
        /// Archive for originals replaced by uploads (defaults to paths.archive_dir)
        #[arg(long)]
        archive: Option<String>,
        #[arg(long, default_value = "127.0.0.1")]
        host: String,
        #[arg(long, default_value_t = 8321)]
        port: u16,
    },
    /// Read-only MCP server on stdio
    Mcp {
        #[arg(long, help = "Use this local Markdown store directory instead of configured sources")]
        md: Option<PathBuf>,
    },
    /// Refresh the search index of a store's version folders (the writer calls this with indexer = "rust")
    #[command(hide = true, name = "index-build")]
    IndexBuild {
        /// Markdown store root
        #[arg(long)]
        md: PathBuf,
        /// Version folders inside it (category/vendor/tool/version); all of them when none is given
        folders: Vec<String>,
    },
    /// Check DoclingDocument JSON files as the Rust writer checks docmill's output, one JSON line per file (tests)
    #[command(hide = true, name = "check-docling")]
    CheckDocling { files: Vec<PathBuf> },
    /// Write docrag's Markdown and figures for one DoclingDocument JSON (the writer calls this with exporter = "rust")
    #[command(hide = true, name = "export-md")]
    ExportMd {
        /// DoclingDocument JSON with embedded pictures
        graph: PathBuf,
        /// Folder that receives <stem>_assets/ with the figures
        #[arg(long)]
        stage: PathBuf,
        /// Store name of the Markdown (for example sub/x.md.zst); figure links use its stem
        #[arg(long)]
        name: String,
        /// Markdown file to write; a .zst name is compressed as the store compresses it
        #[arg(long)]
        out: PathBuf,
        /// JSON object of picture references to the words the PDF prints inside them
        #[arg(long)]
        figure_text: Option<PathBuf>,
        /// List the words of each picture's text children (docmill's OCR) when the PDF gave none
        #[arg(long)]
        ocr_words: bool,
        /// OpenAI-compatible vision model URL for figure captions (with --caption-model)
        #[arg(long, default_value = "", requires = "caption_model")]
        caption_url: String,
        /// Vision model name for figure captions
        #[arg(long, default_value = "", requires = "caption_url")]
        caption_model: String,
    },
    /// The Rust writer's store core: init, recover, clean-stages, commit (0.5.0, beside the Python writer)
    #[command(hide = true, name = "writer-store")]
    WriterStore {
        action: writer::init::Action,
        /// Markdown root
        #[arg(long)]
        md: PathBuf,
        /// Originals root
        #[arg(long)]
        raw: PathBuf,
        /// Archive root
        #[arg(long)]
        archive: PathBuf,
        /// For commit: JSON file {"plans": [...], "sources": [original file per plan]}
        #[arg(long)]
        plans: Option<PathBuf>,
    },
    /// Unpack one .zip, .tar.gz or .tar.zst with the writer's limits and print its members as JSON
    #[command(hide = true, name = "writer-unpack")]
    WriterUnpack {
        archive: PathBuf,
        /// Staging folder that receives the members
        dest: PathBuf,
        /// Store folder of the archive ("" or ending in "/")
        #[arg(long, default_value = "")]
        prefix: String,
        #[arg(long, default_value_t = writer::unpack::MAX_MEMBERS)]
        max_archive_files: u64,
        #[arg(long, default_value_t = writer::unpack::MAX_GB)]
        max_unpacked_gb: u64,
        /// Store folders (md/, raw/) whose free inodes must also cover the members
        #[arg(long)]
        root: Vec<PathBuf>,
        /// Tests: free bytes to assume instead of asking the file system
        #[arg(long, hide = true)]
        test_free_bytes: Option<u64>,
        /// Tests: free inodes to assume instead of asking the file system
        #[arg(long, hide = true)]
        test_free_inodes: Option<i64>,
    },
    /// Writer syncs: writer-sync-onedrive, writer-sync-sharepoint, writer-import-github (hidden)
    #[command(flatten)]
    Sync(sync::SyncCmd),
    /// docrag-ingest's commands done by the Rust writer: add (also writer-add), init, clean-stages, index,
    /// onedrive, sharepoint; same arguments, output and exit codes
    #[command(flatten)]
    Writer(writer::cli::WriterCmd),
}

struct McpClient {
    engine: Engine,
    defaults: filters::Selection,
}

impl mcp::McpBackend for McpClient {
    fn has_originals(&self) -> bool { self.engine.has_originals() }

    fn has_search(&self) -> bool {
        self.engine.has_search()
    }

    fn call_tool(&self, name: &str, a: &Value) -> Result<Vec<Value>, String> {
        if name == "image" && a["images"].as_array().is_some_and(|v| v.len() > mcp::MAX_IMAGES) {
            return Err(format!("Ask for at most {} figures per call.", mcp::MAX_IMAGES));
        }
        let list = |k: &str| -> Vec<String> {
            a[k].as_array()
                .map(|x| x.iter().filter_map(|v| v.as_str().map(String::from)).collect())
                .unwrap_or_default()
        };
        let text = |t: String| Ok(vec![json!({"type": "text", "text": t})]);
        let paths = |(output, failed): (String, bool)| if failed { Err(output) } else { text(output) };
        let versions: filters::Versions = serde_json::from_value(a.clone()).map_err(|e| e.to_string())?;
        let filters = Filters::parse(a["paths"].as_str().unwrap_or_default());
        let mut selection: filters::Selection = serde_json::from_value(a.clone()).map_err(|e| e.to_string())?;
        selection.unscoped = a["unscoped"].as_bool().unwrap_or(self.defaults.unscoped);
        selection.with_supplemental = a["with_supplemental"]
            .as_bool()
            .unwrap_or(self.defaults.with_supplemental);
        let specs = match name {
            "stat" => list("paths"),
            "read" => list("specs"),
            "image" => list("images"),
            "original" => vec![a["path"].as_str().unwrap_or_default().to_owned()],
            _ => filters.paths.clone(),
        };
        let engine = match name {
            "read" | "stat" => self.engine.select_citations(&selection, &specs),
            _ => self.engine.select(&selection, &specs)?,
        };
        let answer = |a: engine::Answer| {
            let failed = a.failed;
            paths((a.text(), failed))
        };
        match name {
            "ls" => answer(engine.ls(&filters, &versions)?),
            "sources" => answer(engine.sources_list("", false, &filters, &versions)?),
            "find" => answer(engine.find(&list("queries"), &filters, &versions)?),
            "stat" => paths(engine.stat(&list("paths"))?),
            "grep" => answer(engine.grep(
                &list("patterns"),
                &GrepArgs {
                    filters,
                    versions: list("versions"),
                    all_versions: a["all_versions"].as_bool().unwrap_or(false),
                    ignore_case: a["ignore_case"].as_bool().unwrap_or(false),
                    files_only: a["files_only"].as_bool().unwrap_or(false),
                    count_only: a["count_only"].as_bool().unwrap_or(false),
                    preview: !a["full"].as_bool().unwrap_or(false),
                    context: a["context"].as_u64().unwrap_or(0) as usize,
                },
            )?),
            "read" => paths(engine.read(
                &list("specs"),
                a["start"].as_u64().unwrap_or(1) as usize,
                a["end"].as_u64().unwrap_or(0) as usize,
            )?),
            "original" => {
                let path = &specs[0];
                let page = a["page"].as_u64().map(|n| n as usize);
                let file = engine.original(path, page, if page.is_some() { original::LIMIT } else { original::BLOB })?;
                let data = base64::engine::general_purpose::STANDARD.encode(&file.bytes);
                let content = if page.is_some() {
                    json!({"type":"image", "data":data, "mimeType":"image/png"})
                } else {
                    json!({"type":"resource","resource":{"uri":format!("docrag:///{}", engine::pct_encode(path)),
                        "mimeType":"application/octet-stream","blob":data}})
                };
                Ok(vec![json!({"type":"text","text":format!("{} ({} bytes)",file.name,file.bytes.len())}), content])
            }
            "image" => {
                let mut content = Vec::new();
                let mut remaining = store::IMAGE_BYTES;
                for rel in &specs {
                    let bytes = engine.image(rel, remaining)?.bytes;
                    remaining -= bytes.len();
                    content.push(json!({"type": "text", "text": format!("Cite this path for visual evidence, including comparisons and calculations: {rel}")}));
                    content.push(json!({"type": "image", "data": base64::engine::general_purpose::STANDARD.encode(&bytes), "mimeType": "image/png"}));
                }
                Ok(content)
            }
            "search" => answer(engine.search(
                a["query"].as_str().unwrap_or(""),
                a["limit"].as_u64().unwrap_or(10) as usize,
                &list("versions"),
                a["all_versions"].as_bool().unwrap_or(false),
                &filters,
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
fn confirm_replace(what: &str, rel: &str, path: &Path) -> bool {
    if !io::stdin().is_terminal() {
        return false;
    }
    if store::is_archive(rel) || store::is_archive(&path.to_string_lossy()) {
        eprint!("{what}. Replace ALL conflicting documents in {rel}? [y/N]: ");
    } else {
        eprint!("{what}. Replace it? [y/N]: ");
    }
    let _ = io::stderr().flush();
    let mut ans = String::new();
    let _ = io::stdin().read_line(&mut ans);
    matches!(ans.trim().to_lowercase().as_str(), "y" | "yes")
}

fn emit_results(rows: &[Value]) {
    emit(&serde_json::to_string_pretty(&json!({"results": rows})).unwrap());
}

/// Ingest each file: through `docrag-ingest` on this machine (local store) or the server (remote store).
fn run_ingest(
    target: &Source,
    ingester: &Ingester,
    files: Vec<(String, PathBuf)>,
    o: &AddOpts,
    max_bytes: u64,
) -> Result<Vec<Value>, Fail> {
    if matches!(target, Source::Remote { .. }) {
        for (rel, path) in &files {
            let size = std::fs::metadata(path).map(|m| m.len()).unwrap_or(0);
            if size > max_bytes {
                return Err(Fail::Msg(format!(
                    "{rel} is larger than max_upload_mb ({} MB). Split the upload or raise max_upload_mb on both client and server.",
                    max_bytes / 1024 / 1024
                )));
            }
        }
    }
    let total = files.len();
    let ordinary = total > 1 && files.iter().all(|(rel, _)| !store::is_archive(rel));
    let failure = |error: String, rows: &[Value]| {
        if !ordinary {
            return error;
        }
        let published = rows.iter().filter(|r| r["status"] == "ingested").count();
        format!("{error} Published {published} of {total} files. Rerunning the same command skips files already in the store.")
    };
    let mut results = Vec::new();
    for (rel, path) in files {
        let mut replace = o.replace;
        loop {
            let outcome = match target {
                Source::Local { md_dir, originals, .. } => ingester.add(
                    md_dir,
                    originals,
                    Some(&rel),
                    std::slice::from_ref(&path),
                    &AddOpts { replace, ..*o },
                    false,
                ),
                Source::Remote { url, .. } => {
                    let data = std::fs::File::open(&path).map_err(|e| {
                        if !results.is_empty() {
                            emit_results(&results);
                        }
                        failure(format!("{}: {e}", path.display()), &results)
                    })?;
                    let body = json!({
                        "filename": rel,
                        "category": o.category, "vendor": o.vendor, "tool": o.tool, "version": o.version,
                        "is_latest": o.is_latest, "replace": replace, "reconvert": o.reconvert,
                    });
                    match engine::remote_upload(url, body, data) {
                        Ok(v) => handoff::results(v),
                        Err(RemoteErr::Rejected(409, e, rows)) => Outcome::Exists(e, rows),
                        Err(RemoteErr::Rejected(_, e, rows)) => Outcome::Failed(e, rows),
                        Err(RemoteErr::Unreachable(e)) => Outcome::Failed(format!("Upload outcome unknown. Check docrag find and docrag stat for the version and original hash before retrying. {e}"), vec![]),
                    }
                }
            };
            match outcome {
                Outcome::Done(res) => {
                    results.extend(res);
                    break;
                }
                Outcome::Exists(e, _) if !replace && confirm_replace(&e, &rel, &path) => replace = true,
                Outcome::Exists(e, rows) => {
                    results.extend(rows);
                    if !results.is_empty() {
                        emit_results(&results);
                    }
                    return Err(Fail::Exists(failure(e, &results)));
                }
                Outcome::Failed(e, rows) => {
                    results.extend(rows);
                    if !results.is_empty() {
                        emit_results(&results);
                    }
                    return Err(Fail::Msg(failure(format!("{rel}: {e}"), &results)));
                }
            }
        }
    }
    Ok(results)
}

/// Print a line; exit quietly if the reader went away (e.g. `docrag grep ... | head`).
fn emit(s: &str) {
    let mut out = io::stdout().lock();
    if writeln!(out, "{s}").and_then(|_| out.flush()).is_err() {
        std::process::exit(0);
    }
}

fn config_arg(args: &[String]) -> Option<PathBuf> {
    let mut configs = args.iter().enumerate().take_while(|(_, a)| *a != "--").filter_map(|(i, a)| {
        if a == "--config" {
            args.get(i + 1).map(PathBuf::from)
        } else {
            a.strip_prefix("--config=").map(PathBuf::from)
        }
    });
    let config = configs.next();
    if configs.next().is_some() {
        eprintln!("docrag error: Pass --config only once, before or after the subcommand.");
        std::process::exit(1);
    }
    config
}

fn main() {
    // ONNX Runtime sends usage telemetry to Microsoft unless this is set (the glibc bundle's library and the
    // writer's Python package both do). Set before any thread starts; the writer inherits it.
    if std::env::var_os("ORT_DISABLE_TELEMETRY").is_none() {
        std::env::set_var("ORT_DISABLE_TELEMETRY", "1");
    }
    let args: Vec<String> = std::env::args().collect();
    let config = engine::load_config(config_arg(&args).as_deref());
    let pre_cfg = config.clone().unwrap_or_default();
    let destination = engine::destination(&pre_cfg, None, None, None);
    let pre_ingester = Ingester::for_config(&pre_cfg);
    let mut cmd = Cli::command();
    let can_ingest = pre_cfg.allow_upload
        && match destination {
            Ok(Source::Remote { .. }) => true,
            _ => pre_ingester.available(),
        };
    if can_ingest {
        cmd = cmd.mut_subcommand("ingest", |s| s.hide(false));
    }
    let wants_search = args.iter().any(|a| matches!(a.as_str(), "--help" | "-h" | "help")) || args.len() == 1;
    if wants_search && Engine::new(&pre_cfg, None).has_originals() {
        cmd = cmd.mut_subcommand("original", |s| s.hide(false));
    }
    if wants_search && Engine::new(&pre_cfg, None).has_search() {
        cmd = cmd.mut_subcommand("search", |s| s.hide(false));
    }
    // The read-selection flags are global for the read commands; serve and ingest refuse them, so hide them there.
    for name in ["serve", "ingest"] {
        cmd = cmd.mut_subcommand(name, |s| {
            [("unscoped", "unscoped"), ("with_supplemental", "with-supplemental")].into_iter().fold(s, |s, (id, long)| {
                s.arg(clap::Arg::new(id).long(long).action(clap::ArgAction::SetTrue).hide(true))
            })
        });
    }
    let mut cli = match Cli::from_arg_matches(&cmd.get_matches()) {
        Ok(c) => c,
        Err(e) => e.exit(),
    };
    if let Cmd::Writer(cmd) = cli.cmd {
        std::process::exit(writer::cli::run(cmd, cli.config.as_deref()));
    }
    // Pure functions of their files for the writer: no configuration or network.
    if let Cmd::ExportMd { graph, stage, name, out, figure_text, ocr_words, caption_url, caption_model } = &cli.cmd {
        let captioner = export::caption::Captioner { url: caption_url, model: caption_model };
        let caption = (!caption_url.is_empty()).then_some(&captioner);
        if let Err(e) = export::run(graph, stage, name, out, figure_text.as_deref(), *ocr_words, caption) {
            eprintln!("docrag error: {e}");
            std::process::exit(1);
        }
        return;
    }
    if let Cmd::CheckDocling { files } = &cli.cmd {
        print!("{}", export::schema::check_files(files));
        return;
    }
    if let Cmd::Sync(cmd) = cli.cmd {
        std::process::exit(sync::run(cmd, cli.config.as_deref(), false));
    }
    if let Cmd::WriterStore { action, md, raw, archive, plans } = &cli.cmd {
        std::process::exit(writer::init::run(*action, md, raw, archive, plans.as_deref()));
    }
    if let Cmd::IndexBuild { md, folders } = &cli.cmd {
        if let Err(e) = indexer::run(md, folders) {
            eprintln!("docrag error: {e}");
            std::process::exit(1);
        }
        return;
    }
    if let Cmd::WriterUnpack { archive, dest, prefix, max_archive_files, max_unpacked_gb, root, test_free_bytes, test_free_inodes } = &cli.cmd {
        match writer::unpack::run_cli(archive, dest, prefix, *max_archive_files, *max_unpacked_gb, root, *test_free_bytes, *test_free_inodes) {
            Ok(text) => println!("{text}"),
            Err(e) => {
                eprintln!("docrag error: {e}");
                std::process::exit(1);
            }
        }
        return;
    }
    match &mut cli.cmd {
        Cmd::Grep { filters, .. } | Cmd::Find { filters, .. } | Cmd::Ls { filters, .. }
        | Cmd::Sources { filters, .. } | Cmd::Search { filters, .. } => filters.paths.retain(|p| !p.is_empty()),
        _ => {}
    }
    let missing_config = cli.config.is_none()
        && std::env::var_os("DOCRAG_CONFIG").is_none()
        && !Path::new("docrag.toml").exists();
    if missing_config && matches!(cli.cmd, Cmd::Ingest { .. }) {
        eprintln!("Create docrag.toml with allow_upload = true above [paths]. Under [paths], set md_dir, raw_dir and archive_dir to separate store directories.");
        std::process::exit(1);
    }
    if missing_config && !args.iter().any(|a| a == "--md" || a.starts_with("--md="))
    {
        let example = if matches!(cli.cmd, Cmd::Serve { .. }) { "docrag serve --md /store/md" } else { "docrag sources --md /store/md" };
        eprintln!(
            "No configuration at {}. Set DOCRAG_CONFIG, pass --config FILE before or after the subcommand, or pass --md after it (for example, {example}).",
            std::env::current_dir().unwrap_or_default().join("docrag.toml").display()
        );
        std::process::exit(1);
    }
    let cfg = match config {
        Ok(c) => c,
        Err(e) => {
            eprintln!("docrag error: {e}");
            std::process::exit(1);
        }
    };
    if matches!(cli.cmd, Cmd::Serve { .. } | Cmd::Ingest { .. })
        && (cli.selection.unscoped || cli.selection.with_supplemental)
    {
        eprintln!(
            "Use --with-supplemental and --unscoped on read commands. Select a store for ingest or serve with --md."
        );
        std::process::exit(1);
    }
    let eng = |md: Option<&Path>, specs: &[String]| Engine::new(&cfg, md).select(&cli.selection, specs);
    let citations = |md: Option<&Path>, specs: &[String]| Engine::new(&cfg, md).select_citations(&cli.selection, specs);
    let answer = |a: engine::Answer| {
        if !a.body.is_empty() {
            emit(&a.body);
        }
        eprintln!("{}", a.scope);
        if let Some(note) = a.note {
            eprintln!("{note}");
        }
        if a.failed {
            std::process::exit(1);
        }
    };
    let mut ingester = Ingester::for_config(&cfg);
    // The writer gets the configuration this run loaded, also one found in the working folder, so its limits
    // hold even when the writer's own environment names another (an installed writer's env.sh, for example).
    ingester.config = cli.config.clone().or_else(|| cfg.config_path.as_deref().and_then(|p| std::path::absolute(p).ok()));
    ingester.timeout_secs = cfg.conversion_timeout_secs;
    let print = |s: String| {
        if !s.is_empty() {
            emit(&s);
        }
    };

    let print_paths = |(output, failed): (String, bool)| {
        print(output);
        if failed {
            std::process::exit(1);
        }
    };
    let res: Result<(), Fail> = (|| -> Result<(), Fail> {
        if !cfg.allow_upload && matches!(&cli.cmd, Cmd::Serve { md: None, .. })
            && !cfg.paths.writer && cfg.sources.len() > 1
        {
            return Err(Fail::Msg("Choose one destination with --md or a single-source config.".into()));
        }
        match cli.cmd {
            Cmd::Ls { filters, md, versions } => answer(eng(md.as_deref(), &filters.paths)?.ls(&filters, &versions)?),
            Cmd::Stat { paths, md } => print_paths(citations(md.as_deref(), &paths).stat(&paths)?),
            Cmd::Grep {
                filters,
                pattern,
                extra,
                md,
                versions,
                all_versions,
                ignore_case,
                files_with_matches,
                count,
                context,
                ..
            } => {
                let mut filters = filters;
                let mut patterns = extra;
                if let Some(first) = pattern {
                    if patterns.is_empty() {
                        patterns.push(first);
                    } else {
                        filters.paths.splice(..0, Filters::parse(&first).paths);
                    }
                }
                let a = GrepArgs {
                    filters,
                    versions,
                    all_versions,
                    ignore_case,
                    files_only: files_with_matches,
                    count_only: count,
                    preview: false,
                    context,
                };
                answer(eng(md.as_deref(), &a.filters.paths)?.grep(&patterns, &a)?);
            }
            Cmd::Read { specs, start, end, md } => print_paths(citations(md.as_deref(), &specs).read(&specs, start, end)?),
            Cmd::Find {
                filters,
                query,
                md,
                versions,
            } => answer(eng(md.as_deref(), &filters.paths)?.find(&[query], &filters, &versions)?),
            Cmd::Sources {
                filters,
                md,
                filter,
                json,
                versions,
            } => answer(eng(md.as_deref(), &filters.paths)?.sources_list(&filter, json, &filters, &versions)?),
            Cmd::Image { images, md, out_dir } => {
                let e = eng(md.as_deref(), &images)?;
                for rel in &images {
                    let figure = e.image(rel, store::IMAGE_BYTES)?;
                    let (p, bytes) = (figure.path, figure.bytes);
                    let local = match &out_dir {
                        Some(od) => {
                            let name = rel.replace("::", "/");
                            let dest = od.join(store::figure_output_name(&name)?);
                            std::fs::create_dir_all(od).map_err(|e| e.to_string())?;
                            let parent = dest.parent().unwrap();
                            let mut part = od.clone();
                            for component in parent.strip_prefix(od).unwrap().components() {
                                part.push(component);
                                if part.is_symlink() {
                                    return Err("Choose an output folder without links.".to_string().into());
                                }
                            }
                            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
                            if !parent
                                .canonicalize()
                                .map_err(|e| e.to_string())?
                                .starts_with(od.canonicalize().map_err(|e| e.to_string())?)
                            {
                                return Err("Choose an output folder without links outside it.".to_string().into());
                            }
                            let mut tmp = tempfile::NamedTempFile::new_in(parent).map_err(|e| e.to_string())?;
                            tmp.write_all(&bytes).map_err(|e| e.to_string())?;
                            tmp.persist(&dest).map_err(|e| e.to_string())?;
                            dest
                        }
                        None if p.as_os_str().is_empty() => {
                            let mut tmp = tempfile::Builder::new()
                                .prefix("docrag-")
                                .suffix(".png")
                                .tempfile()
                                .map_err(|e| e.to_string())?;
                            tmp.write_all(&bytes).map_err(|e| e.to_string())?;
                            let (_, path) = tmp.keep().map_err(|e| e.to_string())?;
                            path
                        }
                        None => p,
                    };
                    emit(&format!("{rel}\t{}", local.display()));
                }
            }
            Cmd::Original { path, page, out } => {
                let file = eng(None, std::slice::from_ref(&path))?.original(&path, page, original::LIMIT)?;
                std::fs::File::create_new(&out).and_then(|mut f| f.write_all(&file.bytes))
                    .map_err(|e| format!("Choose a new writable output file. {e}"))?;
                print(format!("{} ({} bytes)", file.name, file.bytes.len()));
            }
            Cmd::Ingest {
                converter,
                from_github, git_ref, folders,
                paths,
                name,
                category,
                vendor,
                tool,
                version,
                not_latest,
                replace,
                reconvert,
                md,
                raw,
                archive,
            } => {
                if !cfg.allow_upload {
                    return Err(Fail::Msg("ingest is disabled in docrag.toml (allow_upload = false). Set allow_upload = true to enable it.".into()));
                }
                if let Some(v) = &version { store::check_version(v)?; }
                let version = version.unwrap_or_default();
                let target = engine::destination(&cfg, md.as_deref(), raw.as_deref(), archive.as_deref())?;
                if converter.is_some() && matches!(target, Source::Remote { .. }) {
                    return Err(Fail::Msg("Set converter on the remote server instead.".into()));
                }
                ingester.converter = converter;
                if matches!(target, Source::Local { .. }) && !ingester.available() {
                    return Err(Fail::Msg(format!(
                        "{} is not installed (install the wheel in python/)",
                        ingester.cmd[0]
                    )));
                }
                if matches!(target, Source::Local { .. }) {
                    engine::check_category(&cfg.categories, &category, false)?;
                }
                if let Some(repo) = from_github {
                    if matches!(target, Source::Remote { .. }) {
                        return Err(Fail::Msg("Run GitHub imports on the writer host with a local store.".into()));
                    }
                    ingester.github_args.push(format!("--from-github={repo}"));
                    if let Some(r) = git_ref { ingester.github_args.push(format!("--ref={r}")); }
                    ingester.github_args.extend(folders.iter().map(|p| format!("--path={p}")));
                }
                let o = AddOpts {
                    category: &category,
                    vendor: &vendor,
                    tool: &tool,
                    version: &version,
                    is_latest: !not_latest,
                    replace,
                    reconvert,
                    index: cfg.search,
                };
                let mut errors = Vec::new();
                let results = match &target {
                    // The writer prompts per document in a folder. Direct archives
                    // retain the client's explicit all-conflicts confirmation.
                    Source::Local { md_dir, originals, .. } if paths.is_empty() || replace || !io::stdin().is_terminal()
                        || paths.iter().any(|p| p.is_dir()) => {
                        match ingester.add(md_dir, originals, name.as_deref(), &paths, &o, false) {
                            Outcome::Done(rows) => rows,
                            Outcome::Exists(e, rows) => {
                                if !rows.is_empty() {
                                    emit_results(&rows);
                                }
                                return Err(Fail::Exists(e));
                            }
                            Outcome::Failed(e, rows) => {
                                if !rows.is_empty() {
                                    emit_results(&rows);
                                }
                                return Err(Fail::Msg(e));
                            }
                        }
                    }
                    Source::Local { .. } => {
                        let files = handoff::collect_files(&paths, name.as_deref(), &mut errors)?;
                        run_ingest(&target, &ingester, files, &o, cfg.max_upload_bytes())?
                    }
                    Source::Remote { .. } => {
                        let packed = handoff::private_dir("docrag-pack-").map_err(|e| e.to_string())?;
                        let files = handoff::pack_folders(&paths, name.as_deref(), packed.path(), &mut errors, &cfg)?;
                        run_ingest(&target, &ingester, files, &o, cfg.max_upload_bytes())?
                    }
                };
                emit_results(&results);
                if !errors.is_empty() {
                    return Err(Fail::Msg(format!(
                        "Folder scan incomplete. Check permissions and retry. {}",
                        errors.join(" | ")
                    )));
                }
            }
            Cmd::Search {
                filters,
                query,
                limit,
                versions,
                all_versions,
                md,
            } => {
                let e = eng(md.as_deref(), &filters.paths)?;
                answer(e.search(&query, limit, &versions, all_versions, &filters)?);
            }
            Cmd::Serve { md, raw, archive, host, port } => {
                let target = if cfg.allow_upload {
                    engine::destination(&cfg, md.as_deref(), raw.as_deref(), archive.as_deref())?
                } else {
                    for (key, value) in [("md", &md), ("raw", &raw), ("archive", &archive)] {
                        if value.as_deref().is_some_and(|path| path.trim().is_empty()) {
                            return Err(Fail::Msg(format!("Pass --{key} with a non-empty path.")));
                        }
                    }
                    let selected = md.as_deref().map(Path::new)
                        .or_else(|| cfg.paths.writer.then(|| Path::new(&cfg.paths.md_dir)));
                    let raw = raw.as_deref().map(Path::new).or_else(|| {
                        (md.is_none() && cfg.paths.writer && !cfg.paths.raw_dir.is_empty())
                            .then(|| Path::new(&cfg.paths.raw_dir))
                    });
                    let mut source = engine::resolve_sources(&cfg, selected, raw).remove(0);
                    if let Source::Local { originals, .. } = &mut source {
                        if let Some(path) = archive {
                            originals.archive = path.into();
                        } else if md.is_none() && cfg.paths.writer && !cfg.paths.archive_dir.is_empty() {
                            originals.archive = cfg.paths.archive_dir.clone().into();
                        }
                    }
                    source
                };
                let Source::Local { md_dir, originals, .. } = target else {
                    return Err(Fail::Msg("serve needs a local store (paths.md_dir or --md)".into()));
                };
                let cfg_server = server::ServerCfg {
                    md: md_dir,
                    originals,
                    categories: cfg.categories.clone(),
                    warn_unscoped_docs: cfg.warn_unscoped_docs,
                    allow_upload: cfg.allow_upload,
                    search: cfg.search,
                    ingester,
                    max_upload_bytes: cfg.max_upload_bytes(),
                    max_conversions: cfg.max_conversions,
                };
                server::run(cfg_server, &host, port)?;
            }
            Cmd::ExportMd { .. } | Cmd::CheckDocling { .. } | Cmd::IndexBuild { .. } | Cmd::WriterUnpack { .. } | Cmd::Sync(_) | Cmd::Writer(_) => unreachable!("handled before configuration"),
            Cmd::WriterStore { .. } => unreachable!("handled before configuration"),
            Cmd::Mcp { md } => {
                let engine = Engine::new(&cfg, md.as_deref());

                mcp::run_stdio_mcp(&McpClient {
                    engine,
                    defaults: cli.selection.clone(),
                })?;
            }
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
