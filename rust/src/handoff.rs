//! Hand-off to the writer: `docrag ingest` (standalone) and the server's `/v1/ingest` (server mode) both run this
//! program's own `docrag add` as a child process for each upload, so a conversion can be timed out and its stage
//! cleaned up (AGENTS.md, timeout cleanup exception) without stopping the caller.
//!
//! Contract with `docrag add` (writer/publish.rs):
//!   stdout  {"results": [result, ...]} as JSON (a zip gives one result per file in it)
//!   exit 0  done; 3 the version exists with different content (rerun with --replace); anything else failed

use crate::store::{can_ingest, EXIT_EXISTS};
use serde_json::Value;
use std::io::IsTerminal;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

pub struct Ingester {
    /// Program and leading arguments: this program (tests name a stand-in).
    pub cmd: Vec<String>,
    pub config: Option<PathBuf>,
    pub github_args: Vec<String>,
    pub timeout_secs: u64,
    pub expected_store_id: Option<String>,
}

pub struct AddOpts<'a> {
    pub category: &'a str,
    pub vendor: &'a str,
    pub tool: &'a str,
    pub version: &'a str,
    pub is_latest: bool,
    pub replace: bool,
    pub reconvert: bool,
    /// Refresh the search index of the folder written to (`search = true`).
    pub index: bool,
}

pub enum Outcome {
    Done(Vec<Value>),
    Exists(String, Vec<Value>),
    Failed(String, Vec<Value>),
}

pub fn private_dir(prefix: &str) -> std::io::Result<tempfile::TempDir> {
    let mut builder = tempfile::Builder::new();
    builder.prefix(prefix);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        builder.permissions(std::fs::Permissions::from_mode(0o700));
    }
    builder.tempdir()
}

pub fn results(mut v: Value) -> Outcome {
    match v["results"].as_array_mut() {
        Some(rows)
            if rows.iter().all(|r| {
                (r["status"] == "skipped" && r["warnings"].as_array().is_some_and(|w| !w.is_empty() && w.iter().all(Value::is_string)))
                    || matches!(r["status"].as_str(), Some("ingested" | "already_ingested"))
                    && r["path"].is_string()
                    && r["raw_sha256"].is_string()
            }) =>
        {
            Outcome::Done(std::mem::take(rows))
        }
        _ => Outcome::Failed(
            "Invalid ingest results. Check the writer version and verify with docrag stat.".into(),
            vec![],
        ),
    }
}

pub fn partial(v: Value) -> Vec<Value> {
    match results(v) {
        Outcome::Done(rows) => rows,
        _ => vec![],
    }
}

/// Whether the last component names the lock file Office keeps beside an open document (`~$report.docx`): a few bytes
/// with the document's extension that no converter can read.
pub fn office_lock(rel: &str) -> bool {
    rel.rsplit('/').next().is_some_and(|name| name.starts_with("~$"))
}

/// Files to hand over, as (name to store it under, file): a file keeps its name (or `--name`),
/// a folder is walked and keeps its subfolders.
pub fn collect_files(paths: &[PathBuf], name: Option<&str>, errors: &mut Vec<String>) -> Result<Vec<(String, PathBuf)>, String> {
    if name.is_some() && (paths.len() != 1 || !paths[0].is_file()) {
        return Err("--name needs exactly one file. Check the file path or omit --name for folders and batches.".into());
    }
    let mut out = Vec::new();
    let invalid = "The file name is not valid UTF-8. Rename it and retry.";
    for p in paths {
        if p.is_file() {
            let original = p.file_name().and_then(|n| n.to_str()).ok_or(invalid)?;
            out.push((name.unwrap_or(original).to_owned(), p.clone()));
        } else if p.is_dir() {
            let walker = walkdir::WalkDir::new(p)
                .sort_by_file_name()
                .into_iter()
                .filter_entry(|e| e.depth() == 0 || !e.file_name().to_string_lossy().starts_with('.'));
            for entry in walker {
                let e = match entry {
                    Ok(e) => e,
                    Err(err) => {
                        errors.push(err.to_string());
                        continue;
                    }
                };
                if e.file_type().is_file() && !office_lock(&e.file_name().to_string_lossy()) && (can_ingest(&e.file_name().to_string_lossy())
                    || matches!(e.path().extension().and_then(|s| s.to_str()).unwrap_or("").to_ascii_lowercase().as_str(),
                        "png" | "jpg" | "jpeg" | "webp" | "bmp" | "gif")) {
                    let rel = e.path().strip_prefix(p).unwrap().to_str().ok_or(invalid)?.replace('\\', "/");
                    out.push((rel, e.into_path()));
                }
            }
        } else {
            return Err(format!("File or folder not found: {}. Check the path and retry.", p.display()));
        }
    }
    Ok(out)
}

/// Compression ratio above which a packed folder is sent stored: well under the writer's 1000:1 limit.
const STORED_ABOVE_RATIO: u64 = 100;

/// A zstd frame of raw (stored) blocks: valid zstd that any decoder reads, expanding about 1:1.
struct StoredZstd<W: std::io::Write> {
    out: W,
    block: Vec<u8>,
}

impl<W: std::io::Write> StoredZstd<W> {
    const BLOCK: usize = 128 << 10; // the largest block, with a 128 KiB window

    fn new(mut out: W) -> std::io::Result<Self> {
        // magic number; frame header: no content size, checksum or dictionary; window 2^(10+7) = 128 KiB
        out.write_all(&[0x28, 0xB5, 0x2F, 0xFD, 0x00, 7 << 3])?;
        Ok(StoredZstd { out, block: Vec::with_capacity(Self::BLOCK) })
    }

    fn emit(&mut self, last: bool) -> std::io::Result<()> {
        // block header: last-block bit, type 0 (raw), 21-bit size, little-endian
        let header = (self.block.len() as u32) << 3 | last as u32;
        self.out.write_all(&header.to_le_bytes()[..3])?;
        self.out.write_all(&self.block)?;
        self.block.clear();
        Ok(())
    }

    fn finish(mut self) -> std::io::Result<W> {
        self.emit(true)?;
        self.out.flush()?;
        Ok(self.out)
    }
}

impl<W: std::io::Write> std::io::Write for StoredZstd<W> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        let n = buf.len().min(Self::BLOCK - self.block.len());
        self.block.extend_from_slice(&buf[..n]);
        if self.block.len() == Self::BLOCK {
            self.emit(false)?;
        }
        Ok(n)
    }

    fn flush(&mut self) -> std::io::Result<()> {
        self.out.flush()
    }
}

/// Pack ordinary files together. Submit archives separately to avoid nested extraction.
pub fn pack_folders(paths: &[PathBuf], name: Option<&str>, tmp: &Path, errors: &mut Vec<String>, cfg: &crate::engine::Config) -> Result<Vec<(String, PathBuf)>, String> {
    if name.is_some() {
        return collect_files(paths, name, errors);
    }
    let mut out = Vec::new();
    for p in paths {
        if !p.is_dir() {
            out.extend(collect_files(std::slice::from_ref(p), name, errors)?);
            continue;
        }
        let files = collect_files(std::slice::from_ref(p), None, errors)?;
        let (archives, files): (Vec<_>, Vec<_>) = files.into_iter().partition(|(rel, _)| crate::store::is_archive(rel));
        let mut remaining = cfg.max_unpacked_gb << 30;
        for (i, (_, file)) in files.iter().enumerate() {
            let size = file.metadata().map_err(|e| format!("Check {} and retry. {e}", file.display()))?.len();
            if i as u64 >= cfg.max_archive_files || size > remaining {
                return Err(format!("Folder {} exceeds max_archive_files ({}) or max_unpacked_gb ({}). Split it into smaller batches.",
                                   p.display(), cfg.max_archive_files, cfg.max_unpacked_gb));
            }
            remaining -= size;
        }
        out.extend(archives);
        if files.is_empty() {
            continue;
        }
        let base = p
            .canonicalize()
            .ok()
            .and_then(|c| c.file_name().map(|n| n.to_string_lossy().into_owned()));
        let archive = format!("{}.tar.zst", base.unwrap_or_else(|| "folder".into()));
        std::fs::create_dir_all(tmp).map_err(|e| e.to_string())?;
        let dest = tmp.join(format!("{}-{archive}", out.len()));
        let pack = || -> std::io::Result<()> {
            let mut enc = zstd::Encoder::new(std::fs::File::create_new(&dest)?, 3)?;
            enc.include_checksum(true)?;
            let mut tar = tar::Builder::new(enc);
            for (rel, f) in &files {
                tar.append_path_with_name(f, rel)?;
            }
            tar.into_inner()?.finish()?;
            // The writer refuses archives that expand past 1000:1 (a bomb guard), so very repetitive files (logs)
            // are sent stored instead: still zstd, in raw blocks.
            let unpacked: u64 = files.iter().filter_map(|(_, f)| f.metadata().ok()).map(|m| m.len()).sum();
            if unpacked > (1 << 20).max(std::fs::metadata(&dest)?.len().saturating_mul(STORED_ABOVE_RATIO)) {
                let mut tar = tar::Builder::new(StoredZstd::new(std::fs::File::create(&dest)?)?);
                for (rel, f) in &files {
                    tar.append_path_with_name(f, rel)?;
                }
                tar.into_inner()?.finish()?;
            }
            Ok(())
        };
        pack().map_err(|e| format!("{}: {e}", p.display()))?;
        out.push((archive, dest));
    }
    Ok(out)
}

impl Ingester {
    /// `docrag add` of this same program.
    pub fn new() -> Self {
        let exe = std::env::current_exe().map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|_| "docrag".into());
        Ingester { cmd: vec![exe], config: None, github_args: Vec::new(), timeout_secs: 3600, expected_store_id: None }
    }

    /// A single renamed upload or a local batch with its original names.
    pub fn add(
        &self,
        md: &Path,
        originals: &crate::store::Originals,
        name: Option<&str>,
        files: &[PathBuf],
        o: &AddOpts,
        quiet: bool,
    ) -> Outcome {
        let mut c = Command::new(&self.cmd[0]);
        c.args(&self.cmd[1..]);
        if let Some(config) = &self.config {
            c.env("DOCRAG_CONFIG", config);
        }
        if let Some(id) = &self.expected_store_id {
            c.env("DOCRAG_EXPECTED_STORE_ID", id);
        }
        c.arg("add").args(files).args(&self.github_args);
        if let Some(name) = name {
            c.arg(format!("--name={name}"));
        }
        for (key, path) in [("--md=", md), ("--raw=", &originals.raw), ("--archive=", &originals.archive)] {
            let mut arg = std::ffi::OsString::from(key);
            arg.push(path);
            c.arg(arg);
        }
        c.arg(format!("--category={}", o.category))
            .arg(format!("--vendor={}", o.vendor))
            .arg(format!("--tool={}", o.tool));
        if !o.version.is_empty() {
            c.arg(format!("--version={}", o.version));
        }
        if !o.is_latest {
            c.arg("--not-latest");
        }
        if o.reconvert {
            c.arg("--reconvert");
        }
        if o.replace {
            c.arg("--replace");
        }
        c.arg(if o.index { "--index" } else { "--no-index" });
        c.stdout(Stdio::piped());
        if !quiet && !o.replace && std::io::stdin().is_terminal() && files.iter().any(|p| p.is_dir()) {
            c.stdin(Stdio::inherit()).stderr(Stdio::inherit());
        } else {
            c.stdin(Stdio::null()).stderr(Stdio::piped()).env("DOCRAG_REPORT_PROGRESS", "1");
        }
        let result = if quiet {
            timed_output(&mut c, md, std::time::Duration::from_secs(self.timeout_secs))
        } else {
            c.output().map(|out| (out, false))
        };
        let (out, timed_out) = match result {
            Ok(o) => o,
            Err(e) => return Outcome::Failed(format!("cannot run {}: {e}", self.cmd[0]), vec![]),
        };
        let stderr = String::from_utf8_lossy(&out.stderr);
        if !quiet {
            for line in stderr.lines().filter(|line| {
                !line.starts_with("docrag error: ") && !line.starts_with("docrag result: ")
            }) {
                eprintln!("{line}");
            }
        }
        // One line for each document it refused.
        let errors: Vec<&str> = stderr.lines().filter_map(|l| l.strip_prefix("docrag error: ")).collect();
        let error = if errors.is_empty() { format!("{} failed ({})", self.cmd[0], out.status) } else { errors.join("\n") };
        let parsed = serde_json::from_slice::<Value>(&out.stdout);
        let completed_rows = || {
            let completed: Vec<Value> = stderr
                .lines()
                .filter_map(|line| line.strip_prefix("docrag result: "))
                .filter_map(|row| serde_json::from_str(row).ok())
                .collect();
            partial(serde_json::json!({"results": completed}))
        };
        if timed_out {
            let rows = parsed.map(partial).unwrap_or_else(|_| completed_rows());
            return Outcome::Failed(format!(
                "Conversion timed out after {} s. {} completed results. Check docrag stat before retrying with a smaller upload or raise conversion_timeout_secs.",
                self.timeout_secs, rows.len()), rows);
        }
        if out.status.success() {
            return match parsed {
                Ok(v) => results(v),
                Err(e) => Outcome::Failed(format!("unreadable output from {}: {e}", self.cmd[0]), vec![]),
            };
        }
        let rows = match parsed.map(results) {
            Ok(Outcome::Done(rows)) => rows,
            _ => completed_rows(),
        };
        match out.status.code() {
            Some(EXIT_EXISTS) => Outcome::Exists(error, rows),
            _ => Outcome::Failed(error, rows),
        }
    }
}

fn terminate(child: &mut std::process::Child, job: &Path) -> std::io::Result<std::process::ExitStatus> {
    // The child has not been reaped, so its process ID cannot be reused here.
    #[cfg(unix)]
    unsafe {
        libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
    }
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::Console::{GenerateConsoleCtrlEvent, CTRL_BREAK_EVENT};
        GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, child.id());
    }
    let start = std::time::Instant::now();
    // A registered stage is still in conversion. After withdrawal the writer
    // may need to finish a journalled publication under the store lock: a
    // writer that withdraws its stage within the short grace (it stopped the
    // conversion and now publishes what it prepared) gets the long one.
    let grace = || if job.join("stage").is_file() { 2 } else { 30 };
    while start.elapsed() < std::time::Duration::from_secs(grace()) {
        if let Some(status) = child.try_wait()? {
            return Ok(status);
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    child.kill()?;
    child.wait()
}

// Only the current job's unpublished conversion stage is disposable. Python
// withdraws the registration before committing a replayable journal.
fn discard_stage(md: &Path, job: &Path) {
    let Ok(rel) = std::fs::read_to_string(job.join("stage")) else { return };
    let Ok(root) = md.canonicalize() else { return };
    let mut path = root;
    let mut parts = rel.split('/');
    for _ in 0..4 {
        let Some(part) = parts.next() else { return };
        if !crate::store::component(part) {
            return;
        }
        path.push(part);
        if path.canonicalize().ok().as_ref() != Some(&path) {
            return;
        }
    }
    let Some(name) = parts.next() else { return };
    let Some(suffix) = name.strip_prefix(".ingest-stage.") else { return };
    if parts.next().is_none() && suffix.len() == 32
        && suffix.bytes().all(|c| c.is_ascii_hexdigit())
    {
        let stage = path.join(name);
        if stage.is_dir() && !stage.is_symlink() {
            if let Err(e) = std::fs::remove_dir_all(&stage) {
                eprintln!("Cannot remove {}. Stop writers and run docrag clean-stages. {e}", stage.display());
            }
        }
    }
}

// A worker must reclaim its slot even if a converter stalls. Spool both
// streams so a full pipe (or a grandchild holding it open) cannot block wait.
fn timed_output(command: &mut Command, md: &Path, timeout: std::time::Duration) -> std::io::Result<(std::process::Output, bool)> {
    use std::io::{Read, Seek};
    let job = private_dir("docrag-writer-")?;
    for key in ["TMPDIR", "TMP", "TEMP", "DOCRAG_WRITER_TMP"] {
        command.env(key, job.path());
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(windows_sys::Win32::System::Threading::CREATE_NEW_PROCESS_GROUP);
    }
    let mut stdout = tempfile::tempfile()?;
    let mut stderr = tempfile::tempfile()?;
    let mut child = command
        .stdout(stdout.try_clone()?)
        .stderr(stderr.try_clone()?)
        .spawn()?;
    let started = std::time::Instant::now();
    let (status, timed_out) = loop {
        if let Some(status) = child.try_wait()? {
            break (status, false);
        }
        if started.elapsed() >= timeout {
            let status = terminate(&mut child, job.path())?;
            discard_stage(md, job.path());
            break (status, true);
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    };
    let read = |file: &mut std::fs::File| -> std::io::Result<Vec<u8>> {
        file.rewind()?;
        let mut bytes = Vec::new();
        file.read_to_end(&mut bytes)?;
        Ok(bytes)
    };
    Ok((
        std::process::Output {
            status,
            stdout: read(&mut stdout)?,
            stderr: read(&mut stderr)?,
        },
        timed_out,
    ))
}

#[cfg(all(test, unix))]
#[test]
fn hung_conversion_is_reaped() {
    let mut command = Command::new("sleep");
    command.arg("60");
    let (_, timed_out) = timed_output(&mut command, &std::env::temp_dir(), std::time::Duration::from_millis(10)).unwrap();
    assert!(timed_out);
}

#[cfg(all(test, unix))]
#[test]
fn timeout_keeps_completed_rows() {
    let tmp = private_dir("docrag-timeout-").unwrap();
    let mut writer = Ingester {
        cmd: vec![
            "sh".into(),
            "-c".into(),
            r#"echo 'docrag result: {"status":"ingested","path":"a.md","raw_sha256":"abc"}' >&2; exec sleep 60"#.into(),
        ],
        ..Ingester::new()
    };
    writer.timeout_secs = 1;
    let opts = AddOpts {
        category: "docs",
        vendor: "v",
        tool: "t",
        version: "1",
        is_latest: true,
        replace: false,
        reconvert: false,
        index: false,
    };
    let originals = crate::store::Originals { allowed: vec![], raw: tmp.path().join("raw"), archive: tmp.path().join("archive") };
    let Outcome::Failed(error, rows) = writer.add(tmp.path(), &originals, None, &[], &opts, true) else {
        panic!("expected conversion timeout");
    };
    assert!(error.contains("timed out after 1 s") && error.contains("conversion_timeout_secs"));
    assert_eq!(rows[0]["path"], "a.md");
}

#[cfg(all(test, unix))]
#[test]
fn deadline_signals_writer_and_removes_only_its_temporary_files() {
    let md = private_dir("docrag-timeout-").unwrap();
    let version = md.path().join("docs/v/t/v1");
    let other = version.join(".ingest-stage.abcdefgh");
    std::fs::create_dir_all(&other).unwrap();
    for action in ["exit 0", ":"] {
        let mut command = Command::new("sh");
        command.current_dir(md.path()).arg("-c").arg(format!(r#"
            trap 'echo terminated; {action}' TERM
            echo "$TMPDIR"
            mkdir "$TMPDIR/docrag-unzip-a" "$TMPDIR/docrag-source-b"
            printf docs/v/t/v1/.ingest-stage.1234567890abcdef1234567890abcdef > "$DOCRAG_WRITER_TMP/stage"
            mkdir docs/v/t/v1/.ingest-stage.1234567890abcdef1234567890abcdef
            while true; do sleep 0.05; done
        "#));
        let (out, timeout) = timed_output(&mut command, md.path(), std::time::Duration::from_secs(1)).unwrap();
        assert!(timeout);
        let stdout = String::from_utf8(out.stdout).unwrap();
        assert!(stdout.contains("terminated"));
        assert_eq!(out.status.success(), action == "exit 0");
        assert!(!Path::new(stdout.lines().next().unwrap()).exists());
        assert!(!version.join(".ingest-stage.1234567890abcdef1234567890abcdef").exists());
        assert!(other.is_dir());
    }
}

#[cfg(all(test, unix))]
#[test]
fn publication_gets_time_to_finish_after_termination() {
    let md = private_dir("docrag-timeout-").unwrap();
    let mut command = Command::new("sh");
    command.arg("-c").arg(
        "trap 'sleep 3; echo published; exit 0' TERM; while true; do sleep 0.05; done",
    );
    let (out, timed_out) = timed_output(&mut command, md.path(), std::time::Duration::from_secs(1)).unwrap();
    assert!(timed_out && out.status.success());
    assert_eq!(out.stdout, b"published\n");
}

#[cfg(all(test, unix))]
#[test]
fn a_writer_that_withdraws_its_stage_gets_time_to_publish() {
    // Stopped in a conversion (stage registered), it withdraws the stage and then publishes what it prepared,
    // which takes longer than the short grace (Windows' fsyncs can).
    let md = private_dir("docrag-timeout-").unwrap();
    let mut command = Command::new("sh");
    command.arg("-c").arg(
        r#"printf docs/v/t/v1/.ingest-stage.1234567890abcdef1234567890abcdef > "$DOCRAG_WRITER_TMP/stage"
        trap 'rm "$DOCRAG_WRITER_TMP/stage"; sleep 3; echo published; exit 1' TERM
        while true; do sleep 0.05; done"#,
    );
    let (out, timed_out) = timed_output(&mut command, md.path(), std::time::Duration::from_secs(1)).unwrap();
    assert!(timed_out);
    assert_eq!(out.stdout, b"published\n");
}

#[test]
fn folder_limits_apply_before_packing() {
    let tmp = tempfile::tempdir().unwrap();
    let source = tmp.path().join("input");
    let dest = tmp.path().join("packed");
    std::fs::create_dir(&source).unwrap();
    let file = std::fs::File::create(source.join("test.md")).unwrap();
    file.set_len((1 << 30) + 1).unwrap();
    let cfg = toml::from_str("max_unpacked_gb = 1").unwrap();
    let result = pack_folders(&[source], None, &dest, &mut vec![], &cfg);
    assert!(result.unwrap_err().contains("max_unpacked_gb (1)"));
    assert!(!dest.exists());
}

#[test]
fn malformed_writer_results_are_refused() {
    // The child `docrag add` always prints rows this accepts; anything else is refused, never half-read.
    let row = serde_json::json!({"status": "ingested", "path": "docs/v/t/v1/a.md", "raw_sha256": "ab"});
    let skipped = serde_json::json!({"status": "skipped", "warnings": ["Skipped a link."]});
    match results(serde_json::json!({"results": [row.clone(), skipped]})) {
        Outcome::Done(rows) => assert_eq!(rows.len(), 2),
        _ => panic!("refused valid rows"),
    }
    for bad in [
        serde_json::json!({}),
        serde_json::json!({"results": {}}),
        serde_json::json!({"results": [{"status": "ingested", "path": "a.md"}]}),
        serde_json::json!({"results": [{"status": "skipped", "warnings": []}]}),
        serde_json::json!({"results": [{"status": "skipped", "warnings": [1]}]}),
        serde_json::json!({"results": [row, {"status": "unknown", "path": "b.md", "raw_sha256": "cd"}]}),
    ] {
        match results(bad.clone()) {
            Outcome::Failed(message, rows) => {
                assert_eq!(message, "Invalid ingest results. Check the writer version and verify with docrag stat.");
                assert!(rows.is_empty() && partial(bad).is_empty());
            }
            _ => panic!("accepted {bad}"),
        }
    }
}
