//! The writer's commands: `add`, `init`, `clean-stages`, `index`, `onedrive` and `sharepoint`. They keep the
//! arguments, stdout, stderr sentences and exit codes of docrag 0.4's `docrag-ingest` (0 ok, 3 the version exists
//! with different content, 1 any other error). `docrag ingest` and the server hand uploads to `add`.

use crate::writer::fs::Shown;
use super::{check_format, init, publish, recover, validate_roots, Roots};
use crate::sync::{self, SyncCmd};
use std::path::{Path, PathBuf};

/// The store a maintenance command works on.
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
    #[command(name = "add")]
    Add(publish::AddArgs),
    /// Create an empty store (or confirm an existing one), so a server can start before the first document
    Init(Scope),
    /// Remove abandoned stages only after stopping all writers on every host
    #[command(name = "clean-stages")]
    CleanStages(Scope),
    /// Build or refresh the search index of the whole store
    Index(Scope),
    /// Ingest new files from a OneDrive-synced SharePoint folder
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
            return sync::run(SyncCmd::Onedrive { folder, debounce_minutes, source_url_base, common }, config);
        }
        WriterCmd::Sharepoint { url, tenant_id, client_id, no_backfill, common } => {
            return sync::run(SyncCmd::Sharepoint { url, tenant_id, client_id, no_backfill, common }, config);
        }
        WriterCmd::Init(s) => (Action::Init, s),
        WriterCmd::CleanStages(s) => (Action::CleanStages, s),
        WriterCmd::Index(s) => (Action::Index, s),
    };
    match maintain(scope.0, &scope.1, config) {
        Ok(code) => code,
        Err(e) => {
            eprintln!("docrag error: {e}");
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

/// 0.4's cli.py `_emit`: JSON with sorted keys, indented by two, ASCII only.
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
                           reported above and run docrag clean-stages again.");
                return Ok(1);
            }
        }
        Action::Index => {
            if !md.is_dir() {
                return Err(format!("Store not found at {}. Check md_dir or pass --md with an existing store.", md.shown()));
            }
            let roots = Roots::resolve(&md, &raw, &archive).map_err(failed)?;
            validate_roots(&roots).map_err(failed)?;
            {
                let _lock = super::lock::Lock::writer(&roots.md).map_err(failed)?;
                check_format(&roots.md).map_err(failed)?;
                recover::recover(&roots, recover::Recovery::default()).map_err(failed)?;
            }
            let (rebuilt, fresh) = crate::indexer::refresh(&roots.md, &[])?;
            emit(serde_json::json!({ "indexed": rebuilt, "up_to_date": fresh }));
        }
    }
    Ok(0)
}
