//! Conversion for the Rust writer: run the operator's docmill binary (`ingest._docmill`), then write docrag's
//! Markdown and figures with the Rust exporter (`crate::export`), as the Python writer does with
//! `converter = "docmill"` and `exporter = "rust"`.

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

/// Wait for docmill or `docrag-ingest index`, collecting its stderr. A termination signal to the writer kills it (Python's
/// `subprocess.run` does that when the writer unwinds) and reports `Interrupted`.
pub(super) fn wait_unless_stopped(mut child: std::process::Child) -> std::io::Result<std::process::Output> {
    let mut stderr = child.stderr.take();
    let reader = std::thread::spawn(move || {
        let mut text = Vec::new();
        if let Some(s) = stderr.as_mut() {
            let _ = std::io::Read::read_to_end(s, &mut text);
        }
        text
    });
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
    let bytes = std::fs::read(&graph).map_err(|e| format!("Cannot read {}. {e}", graph.display()))?;
    let mut doc: Value = serde_json::from_slice(&bytes).map_err(|e| format!("docmill wrote invalid JSON. {e}"))?;
    drop_docmill_meta(&mut doc);
    Ok(doc)
}

/// `ingest.convert_document` with `converter = "docmill"`: Markdown text and the manifest's `docling_version`.
/// Figures go to `stage/<stem>_assets/`.
pub fn convert(src: &Path, stage: &Path, md_name: &str, docmill_binary: &str) -> Result<(String, String), String> {
    let doc = docmill(src, docmill_binary)?;
    let version = schema_version(&doc)?;
    // docling-core validates the document as Python loads it, before the PDF check.
    export::check::document(&doc)?;
    let pdf = super::plan::ext_lower(&src.to_string_lossy()) == "pdf";
    if pdf && doc["pages"].as_object().is_none_or(|p| p.is_empty()) {
        return Err("docmill returned no PDF pages. Check for encryption or damage and retry.".into());
    }
    let ph = export::placeholder();
    let none = HashMap::new();
    let text = export::export(&doc, stage, md_name, &export::Options { placeholder: &ph, figure_text: &none, ocr_words: true })?;
    if pdf && stage.join(format!("{}_assets", export::assets_stem(md_name))).exists() {
        // The Python writer adds the words a PDF prints inside each figure (pdfium's text layer); Rust cannot
        // read them yet, and leaving them out would change the Markdown.
        return Err("The Rust writer cannot yet add a PDF with figures, because it cannot read the text a PDF prints \
                    inside them. Add this PDF with writer = \"python\" in docrag.toml."
            .into());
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
    fn docmill_metadata_is_dropped() {
        let mut doc = json!({"texts": [{"meta": {"docmill__label_rows": 2, "summary": "x"}}]});
        drop_docmill_meta(&mut doc);
        assert_eq!(doc, json!({"texts": [{"meta": {"summary": "x"}}]}));
    }
}
