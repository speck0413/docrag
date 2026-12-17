//! The `docrag-ingest` commands in docrag, done by the Rust writer: `add`, `init`, `clean-stages`, `index`,
//! `onedrive` and `sharepoint` take docrag-ingest's arguments and answer with its stdout, stderr sentences and exit
//! codes (0 ok, 3 the version exists with different content, 1 any other error), so `ingest_command` can name
//! docrag itself and Python can go. `add` is also `writer-add`, the name `docrag ingest` hands over to.

use super::{check_format, init, publish, recover, validate_roots, Roots};
use crate::sync::{self, SyncCmd};
use std::path::{Path, PathBuf};

/// The store a maintenance command works on, as docrag-ingest takes it.
#[derive(clap::Args, Debug)]
pub struct Scope {
    #[arg(long, help = "Override md_dir in the selected store")]
    md: Option<String>,
    #[arg(long, help = "Override raw_dir in the selected store")]
    raw: Option<String>,
    #[arg(long, help = "Directory for replaced originals")]
    archive: Option<String>,
}

#[derive(clap::Subcommand)]
pub enum WriterCmd {
    /// Add files, folders or archives (.zip, .tar.gz, .tar.zst) of PDF, DOCX, PPTX, XLSX, HTML, CSV, MD, TXT
    #[command(hide = true, name = "add", alias = "writer-add")]
    Add(publish::AddArgs),
    /// Create an empty store (or confirm an existing one), so a server can start before the first document
    #[command(hide = true)]
    Init(Scope),
    /// Remove abandoned stages only after stopping all writers on every host
    #[command(hide = true, name = "clean-stages")]
    CleanStages(Scope),
    /// Build or refresh the search index of the whole store
    #[command(hide = true)]
    Index(Scope),
    /// Ingest new files from a OneDrive-synced SharePoint folder
    #[command(hide = true)]
    Onedrive {
        folder: PathBuf,
        #[arg(long, default_value_t = 10.0, help = "Skip files changed in the last N minutes")]
        debounce_minutes: f64,
        #[arg(long, default_value = "", help = "SharePoint URL of the synced folder, for source_url")]
        source_url_base: String,
        #[command(flatten)]
        common: sync::Common,
    },
    /// Pull a SharePoint file or folder via Microsoft Graph
    #[command(hide = true)]
    Sharepoint {
        url: String,
        #[arg(long)]
        tenant_id: String,
        #[arg(long)]
        client_id: String,
        #[arg(long, help = "Only the current version, not the history")]
        no_backfill: bool,
        #[command(flatten)]
        common: sync::Common,
    },
}

/// Run one command; returns the exit code.
pub fn run(cmd: WriterCmd, config: Option<&Path>) -> i32 {
    let scope = match cmd {
        WriterCmd::Add(a) => return publish::main(&a, config),
        WriterCmd::Onedrive { folder, debounce_minutes, source_url_base, common } => {
            return sync::run(SyncCmd::Onedrive { folder, debounce_minutes, source_url_base, common }, config, true);
        }
        WriterCmd::Sharepoint { url, tenant_id, client_id, no_backfill, common } => {
            return sync::run(SyncCmd::Sharepoint { url, tenant_id, client_id, no_backfill, common }, config, true);
        }
        WriterCmd::Init(s) => (Action::Init, s),
        WriterCmd::CleanStages(s) => (Action::CleanStages, s),
        WriterCmd::Index(s) => (Action::Index, s),
    };
    match maintain(scope.0, &scope.1, config) {
        Ok(code) => code,
        Err(e) => {
            eprintln!("docrag-ingest error: {e}");
            1
        }
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Action {
    Init,
    CleanStages,
    Index,
}

/// cli.py `_emit`: JSON with sorted keys, indented by two, ASCII only.
fn emit(v: serde_json::Value) {
    println!("{}", sync::py_dumps(&v, Some(2), true));
}

fn maintain(action: Action, s: &Scope, config: Option<&Path>) -> Result<i32, String> {
    let cfg = crate::engine::load_config(config)?;
    let target = crate::engine::destination(&cfg, s.md.as_deref(), s.raw.as_deref(), s.archive.as_deref())?;
    let crate::engine::Source::Local { md_dir: md, originals, .. } = target else {
        return Err("Set md_dir, raw_dir and archive_dir in [paths] of docrag.toml (--config or DOCRAG_CONFIG) or pass \
                    --md, --raw and --archive."
            .into());
    };
    let (raw, archive) = (originals.raw, originals.archive);
    let failed = |e: super::Error| init::message(&e);
    match action {
        Action::Init => {
            let store = init::init_store(&md, &raw, &archive).map_err(failed)?;
            emit(serde_json::json!({ "store": store.to_string_lossy() }));
        }
        Action::CleanStages => {
            let roots = Roots::resolve(&md, &raw, &archive).map_err(failed)?;
            let removed = recover::clean_stages(&roots).map_err(failed)?;
            emit(serde_json::json!({ "removed": removed }));
            let pending = roots.md.join(".pending.json");
            if pending.exists() || super::fs::maybe_present(&pending) {
                eprintln!("A publication remains journalled, so readers still refuse the store. Fix the problems \
                           reported above and run docrag-ingest clean-stages again.");
                return Ok(1);
            }
        }
        Action::Index => {
            if !md.is_dir() {
                return Err(format!("Store not found at {}. Check md_dir or pass --md with an existing store.", md.display()));
            }
            let roots = Roots::resolve(&md, &raw, &archive).map_err(failed)?;
            validate_roots(&roots).map_err(failed)?;
            {
                let _lock = super::lock::Lock::writer(&roots.md).map_err(failed)?;
                check_format(&roots.md).map_err(failed)?;
                recover::recover(&roots, recover::Recovery::default()).map_err(failed)?;
            }
            match publish::Indexer::of(&cfg, config) {
                publish::Indexer::Rust => {
                    let (rebuilt, fresh) = crate::indexer::refresh(&roots.md, &[])?;
                    emit(serde_json::json!({ "indexed": rebuilt, "up_to_date": fresh }));
                }
                // indexer = "python": the Python indexer builds the index, as docrag-ingest index does.
                publish::Indexer::Python { command, config } => {
                    let mut c = std::process::Command::new(&command[0]);
                    c.args(&command[1..]).arg("index").arg("--md").arg(&roots.md).arg("--raw").arg(&roots.raw);
                    c.arg("--archive").arg(&roots.archive).env("PYTHONIOENCODING", "utf-8");
                    if let Some(config) = config {
                        c.env("DOCRAG_CONFIG", config);
                    }
                    let status = c.status().map_err(|e| {
                        format!("Cannot run {} for the search index. Install docrag-ingest or set indexer = \"rust\". {e}",
                                command[0])
                    })?;
                    return Ok(status.code().unwrap_or(1));
                }
            }
        }
    }
    Ok(0)
}
