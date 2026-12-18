//! Conversion for the Rust writer: run the operator's docmill binary (`ingest._docmill`), then write docrag's
//! Markdown and figures with the Rust exporter (`crate::export`), as the Python writer does with
//! `converter = "docmill"` and `exporter = "rust"`.

use crate::writer::fs::Shown;
use crate::export;
use serde_json::Value;
use std::collections::HashMap;
use std::path::Path;
use std::process::{Command, Stdio};

/// The DoclingDocument schema the exporter follows (docling-core's `CURRENT_VERSION`). docling-core accepts
/// an older minor version of the same major and records its own; Python's manifest then says this one.
const SCHEMA: (u64, u64, &str) = (1, 13, "1.13.0");

/// `ingest._drop_docmill_meta`: docmill's own metadata keys are not part of the document.
fn drop_docmill_meta(node: &mut Value) {
    match node {
        Value::Object(map) => {
            if let Some(Value::Object(meta)) = map.get_mut("meta") {
                meta.retain(|k, _| !k.starts_with("docmill__"));
            }
            map.values_mut().for_each(drop_docmill_meta);
        }
        Value::Array(items) => items.iter_mut().for_each(drop_docmill_meta),
        _ => {}
    }
}

/// The schema version docling-core would record for this document, or an error for one it refuses.
fn schema_version(doc: &Value) -> Result<&'static str, String> {
    let given = doc["version"].as_str().unwrap_or(SCHEMA.2);
    let mut parts = given.split('.').map(|p| p.parse::<u64>());
    match (parts.next(), parts.next()) {
        (Some(Ok(major)), Some(Ok(minor))) if major == SCHEMA.0 && minor <= SCHEMA.1 => Ok(SCHEMA.2),
        _ => Err(format!("Doc version {given} incompatible with SDK schema version {}. Install a docmill that \
                          writes schema {} or older.", SCHEMA.2, SCHEMA.2)),
    }
}

/// How much of a child's stderr is kept: its last 64 KiB, far more than the 2,000 characters a message quotes.
const STDERR_TAIL: usize = 64 * 1024;

/// Read `from` to its end, keeping only its last `STDERR_TAIL` bytes, so a chatty child cannot fill memory.
fn tail(from: &mut impl std::io::Read) -> Vec<u8> {
    let mut kept = std::collections::VecDeque::with_capacity(STDERR_TAIL);
    let mut buf = [0u8; 8192];
    while let Ok(n) = from.read(&mut buf) {
        if n == 0 {
            break;
        }
        kept.extend(&buf[..n]);
        let extra = kept.len().saturating_sub(STDERR_TAIL);
        kept.drain(..extra);
    }
    kept.into()
}

/// Wait for docmill or `docrag-ingest index`, collecting the tail of its stderr. A termination signal to the writer
/// kills it (Python's `subprocess.run` does that when the writer unwinds) and reports `Interrupted`.
pub(super) fn wait_unless_stopped(mut child: std::process::Child) -> std::io::Result<std::process::Output> {
    let mut stderr = child.stderr.take();
    let reader = std::thread::spawn(move || stderr.as_mut().map(tail).unwrap_or_default());
    let status = loop {
        if let Some(status) = child.try_wait()? {
            break status;
        }
        if super::stop::stopping() {
            let _ = child.kill();
            let _ = child.wait();
            return Err(std::io::Error::new(std::io::ErrorKind::Interrupted, "Add interrupted."));
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    Ok(std::process::Output { status, stdout: Vec::new(), stderr: reader.join().unwrap_or_default() })
}

/// `ingest._docmill`: the DoclingDocument JSON docmill writes for `src`.
fn docmill(src: &Path, binary: &str) -> Result<Value, String> {
    let binary = std::env::var("DOCRAG_DOCMILL").ok().filter(|b| !b.is_empty()).unwrap_or_else(|| binary.to_owned());
    let output = crate::handoff::private_dir("docrag-docmill-").map_err(|e| format!("Cannot create a temporary folder. {e}"))?;
    let src = std::path::absolute(src).map_err(|e| e.to_string())?;
    let run = Command::new(&binary)
        .arg("convert")
        .arg(&src)
        .args(["--to", "json", "--image-export-mode", "embedded", "-o"])
        .arg(output.path())
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .and_then(wait_unless_stopped);
    let run = match run {
        Ok(r) => r,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Err("Install docmill on PATH or set DOCRAG_DOCMILL to its executable.".into())
        }
        Err(e) => return Err(format!("Cannot run {binary}. {e}")),
    };
    if !run.status.success() {
        let detail = String::from_utf8_lossy(&run.stderr);
        let detail = detail.trim();
        let tail: String = detail.chars().rev().take(2000).collect::<Vec<_>>().into_iter().rev().collect();
        #[cfg(unix)]
        let code = {
            use std::os::unix::process::ExitStatusExt;
            run.status.code().or(run.status.signal().map(|s| -s)).unwrap_or(1)
        };
        #[cfg(not(unix))]
        let code = run.status.code().unwrap_or(1);
        return Err(format!("docmill exited with status {code}. {tail}"));
    }
    let name = src.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let graph = output.path().join(format!("{}.json", super::plan::stem(&name)));
    if !graph.is_file() {
        return Err("docmill produced no JSON. Check the installed version.".into());
    }
    let bytes = std::fs::read(&graph).map_err(|e| format!("Cannot read {}. {e}", graph.shown()))?;
    let mut doc: Value = serde_json::from_slice(&bytes).map_err(|e| format!("docmill wrote invalid JSON. {e}"))?;
    drop_docmill_meta(&mut doc);
    Ok(doc)
}

/// `ingest.convert_document` with `converter = "docmill"`: Markdown text and the manifest's `docling_version`.
/// Figures go to `stage/<stem>_assets/`, captioned by `caption` when given.
pub fn convert(src: &Path, stage: &Path, md_name: &str, docmill_binary: &str, caption: Option<&export::caption::Captioner>)
    -> Result<(String, String), String> {
    let mut doc = docmill(src, docmill_binary)?;
    let version = schema_version(&doc)?;
    // docling-core validates the document as Python loads it, before the PDF check.
    export::schema::validate(&mut doc)?;
    export::check::document(&doc)?;
    export::check::repaired(&doc)?;
    let pdf = super::plan::ext_lower(&src.to_string_lossy()) == "pdf";
    if pdf && doc["pages"].as_object().is_none_or(|p| p.is_empty()) {
        return Err("docmill returned no PDF pages. Check for encryption or damage and retry.".into());
    }
    let ph = export::placeholder();
    // The words a PDF prints inside each figure (`_figure_text`). Without pdfium they cannot be read, and leaving
    // them out would change the Markdown, so a PDF that keeps a figure is then refused.
    let (figure_text, no_pdfium) = match pdf.then(|| super::figtext::read(src, &doc)) {
        Some(Ok(words)) => (words, None),
        Some(Err(e)) => (HashMap::new(), Some(e)),
        None => (HashMap::new(), None),
    };
    let text = export::export(&doc, stage, md_name, &export::Options { placeholder: &ph, figure_text: &figure_text, caption })?;
    if let Some(e) = no_pdfium {
        if stage.join(format!("{}_assets", export::assets_stem(md_name))).exists() {
            return Err(e);
        }
    }
    Ok((text, format!("docmill/schema-{version}")))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn schema_versions_follow_docling_core() {
        assert_eq!(schema_version(&json!({"version": "1.2.0"})).unwrap(), "1.13.0");
        assert_eq!(schema_version(&json!({"version": "1.13.0"})).unwrap(), "1.13.0");
        assert!(schema_version(&json!({"version": "1.14.0"})).is_err());
        assert!(schema_version(&json!({"version": "2.0.0"})).is_err());
    }

    #[test]
    fn stderr_keeps_only_its_tail() {
        let mut long: Vec<u8> = (0..STDERR_TAIL * 3 + 5).map(|i| (i % 251) as u8).collect();
        let kept = tail(&mut &long[..]);
        assert_eq!(kept, long.split_off(long.len() - STDERR_TAIL));
        assert_eq!(tail(&mut &b"short"[..]), b"short");
    }

    #[test]
    fn docmill_metadata_is_dropped() {
        let mut doc = json!({"texts": [{"meta": {"docmill__label_rows": 2, "summary": "x"}}]});
        drop_docmill_meta(&mut doc);
        assert_eq!(doc, json!({"texts": [{"meta": {"summary": "x"}}]}));
    }
}
