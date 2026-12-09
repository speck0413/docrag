//! Hand-off to the Python ingestion pipeline. This binary never writes the store: `docrag ingest`
//! (standalone) and the server's `/v1/ingest` (server mode) both run `docrag-ingest add` for each file.
//!
//! Contract with `docrag-ingest` (src/docrag_ingest/cli.py):
//!   stdout  {"results": [result, ...]} as JSON (a zip gives one result per file in it)
//!   exit 0  done; 3 the version exists with different content (rerun with --replace); anything else failed

use crate::store::{can_ingest, EXIT_EXISTS};
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

pub struct Ingester {
    /// Program and leading arguments, from `ingest_command` in docrag.toml (default `docrag-ingest`).
    pub cmd: Vec<String>,
}

pub struct AddOpts<'a> {
    pub category: &'a str,
    pub vendor: &'a str,
    pub tool: &'a str,
    pub version: &'a str,
    pub is_latest: bool,
    pub replace: bool,
    /// Refresh the search index of the folder written to (`search = true`).
    pub index: bool,
}

pub enum Outcome {
    Done(Vec<Value>),
    Exists(String),
    Failed(String),
}

fn on_path(program: &str) -> bool {
    if program.contains('/') || program.contains('\\') {
        return Path::new(program).is_file();
    }
    let exts: Vec<String> = if cfg!(windows) {
        std::env::var("PATHEXT").unwrap_or(".EXE;.CMD;.BAT".into()).split(';').map(|e| e.to_lowercase()).collect()
    } else {
        vec![String::new()]
    };
    std::env::var_os("PATH")
        .map(|paths| std::env::split_paths(&paths).any(|d| exts.iter().any(|e| d.join(format!("{program}{e}")).is_file())))
        .unwrap_or(false)
}

/// Files to hand over, as (name to store it under, file): a file keeps its name (or `--name`),
/// a folder is walked and keeps its subfolders.
pub fn collect_files(paths: &[PathBuf], name: Option<&str>) -> Result<Vec<(String, PathBuf)>, String> {
    if name.is_some() && (paths.len() != 1 || !paths[0].is_file()) {
        return Err("--name needs exactly one file".into());
    }
    let mut out = Vec::new();
    for p in paths {
        if p.is_file() {
            let n = name.map(String::from).unwrap_or_else(|| p.file_name().unwrap().to_string_lossy().into_owned());
            out.push((n, p.clone()));
        } else if p.is_dir() {
            let walker = walkdir::WalkDir::new(p)
                .sort_by_file_name()
                .into_iter()
                .filter_entry(|e| e.depth() == 0 || !e.file_name().to_string_lossy().starts_with('.'));
            for e in walker.filter_map(|e| e.ok()) {
                if e.file_type().is_file() && can_ingest(&e.file_name().to_string_lossy()) {
                    let rel = e.path().strip_prefix(p).unwrap().to_string_lossy().replace('\\', "/");
                    out.push((rel, e.into_path()));
                }
            }
        } else {
            return Err(format!("not found: {}", p.display()));
        }
    }
    Ok(out)
}

/// Like `collect_files`, but each folder becomes one `<folder>.tar.zst` in `tmp` (zstd: fast and small), so an
/// upload is one request per folder. Paths inside keep the folder's layout, exactly as a local ingest would.
pub fn pack_folders(paths: &[PathBuf], name: Option<&str>, tmp: &Path) -> Result<Vec<(String, PathBuf)>, String> {
    let mut out = Vec::new();
    for p in paths {
        if !p.is_dir() {
            out.extend(collect_files(std::slice::from_ref(p), name)?);
            continue;
        }
        let files = collect_files(std::slice::from_ref(p), None)?;
        if files.is_empty() {
            continue;
        }
        let base = p.canonicalize().ok().and_then(|c| c.file_name().map(|n| n.to_string_lossy().into_owned()));
        let archive = format!("{}.tar.zst", base.unwrap_or_else(|| "folder".into()));
        std::fs::create_dir_all(tmp).map_err(|e| e.to_string())?;
        let dest = tmp.join(format!("{}-{archive}", out.len()));
        let pack = || -> std::io::Result<()> {
            let enc = zstd::Encoder::new(std::fs::File::create(&dest)?, 3)?.auto_finish();
            let mut tar = tar::Builder::new(enc);
            for (rel, f) in &files {
                tar.append_path_with_name(f, rel)?;
            }
            tar.into_inner()?;
            Ok(())
        };
        pack().map_err(|e| format!("{}: {e}", p.display()))?;
        out.push((archive, dest));
    }
    Ok(out)
}

impl Ingester {
    pub fn new(cmd: &[String]) -> Self {
        Ingester { cmd: if cmd.is_empty() { vec!["docrag-ingest".to_string()] } else { cmd.to_vec() } }
    }

    pub fn available(&self) -> bool {
        on_path(&self.cmd[0])
    }

    /// Ingest one file. With `quiet`, Docling's progress output is captured (server); otherwise it is shown.
    pub fn add(&self, md: &Path, raw: &Path, name: &str, file: &Path, o: &AddOpts, quiet: bool) -> Outcome {
        let mut c = Command::new(&self.cmd[0]);
        c.args(&self.cmd[1..]);
        c.arg("add").arg(file).arg("--name").arg(name).arg("--md").arg(md).arg("--raw").arg(raw);
        c.args(["--category", o.category, "--vendor", o.vendor, "--tool", o.tool, "--version", o.version]);
        if !o.is_latest {
            c.arg("--not-latest");
        }
        if o.replace {
            c.arg("--replace");
        }
        c.arg(if o.index { "--index" } else { "--no-index" });
        c.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(if quiet { Stdio::piped() } else { Stdio::inherit() });
        let out = match c.output() {
            Ok(o) => o,
            Err(e) => return Outcome::Failed(format!("cannot run {}: {e}", self.cmd[0])),
        };
        let stderr = String::from_utf8_lossy(&out.stderr);
        let last_error = stderr
            .lines()
            .rev()
            .find_map(|l| l.strip_prefix("docrag-ingest error: "))
            .map(String::from)
            .unwrap_or_else(|| format!("{} failed ({})", self.cmd[0], out.status));
        match out.status.code() {
            Some(0) => match serde_json::from_slice::<Value>(&out.stdout) {
                Ok(v) => Outcome::Done(v["results"].as_array().cloned().unwrap_or_default()),
                Err(e) => Outcome::Failed(format!("unreadable output from {}: {e}", self.cmd[0])),
            },
            Some(EXIT_EXISTS) => Outcome::Exists(if quiet {
                last_error
            } else {
                format!("{} of {name} already exists with different content", o.version)
            }),
            _ => Outcome::Failed(last_error),
        }
    }
}
