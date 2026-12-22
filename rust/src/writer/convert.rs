//! Conversion for the writer: run docmill (as docrag 0.4's `ingest._docmill` did), then write docrag's Markdown
//! and figures with the exporter (`crate::export`).

use crate::writer::fs::Shown;
use crate::export;
use serde_json::Value;
use std::collections::HashMap;
use std::path::Path;
use std::process::{Command, Stdio};

/// The DoclingDocument schema the exporter follows (docling-core's `CURRENT_VERSION`). docling-core accepts
/// an older minor version of the same major and records its own; Python's manifest then says this one.
const SCHEMA: (u64, u64, &str) = (1, 13, "1.13.0");

/// Why a document wasn't converted.
#[derive(Debug, PartialEq)]
pub enum Failure {
    /// docmill can't convert this document; it may well convert the next one.
    Document(String),
    /// docmill, its models or the disk: every document would fail, so a batch stops.
    Setup(String),
}

impl From<String> for Failure {
    fn from(reason: String) -> Self {
        Failure::Document(reason)
    }
}

/// Whether docmill's exit says that it can't work here at all: it didn't start (a missing library), its models or
/// resources aren't installed (its messages name the variables that point at them), or its disk is full.
fn setup_failure(code: i32, stderr: &str) -> bool {
    // 126 and 127: not executable, or a library is missing; 0xC0000135: a DLL is missing on Windows.
    matches!(code, 126 | 127 | -1073741515)
        || ["DOCMILL_MODELS", "DOCMILL_DOCLING_MODELS", "DOCMILL_DOCLING_RESOURCES", "No space left on device", "(os error 112)"]
            .iter()
            .any(|sign| stderr.contains(sign))
}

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

/// Wait for docmill, collecting the tail of its stderr. A termination signal to the writer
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
fn docmill(src: &Path, binary: &str) -> Result<Value, Failure> {
    let binary = std::env::var("DOCRAG_DOCMILL").ok().filter(|b| !b.is_empty()).unwrap_or_else(|| binary.to_owned());
    let output = crate::handoff::private_dir("docrag-docmill-").map_err(|e| Failure::Setup(format!("Cannot create a temporary folder. {e}")))?;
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
            return Err(Failure::Setup("Install docmill on PATH or set DOCRAG_DOCMILL to its executable.".into()))
        }
        Err(e) => return Err(Failure::Setup(format!("Cannot run {binary}. {e}"))),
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
        let reason = format!("docmill exited with status {code}. {tail}");
        return Err(if setup_failure(code, detail) { Failure::Setup(reason) } else { Failure::Document(reason) });
    }
    let name = src.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let graph = output.path().join(format!("{}.json", super::plan::stem(&name)));
    if !graph.is_file() {
        return Err(Failure::Document("docmill produced no JSON. Check the installed version.".into()));
    }
    let bytes = std::fs::read(&graph).map_err(|e| format!("Cannot read {}. {e}", graph.shown()))?;
    let mut doc: Value = serde_json::from_slice(&bytes).map_err(|e| format!("docmill wrote invalid JSON. {e}"))?;
    drop_docmill_meta(&mut doc);
    Ok(doc)
}

thread_local! {
    /// Set while this thread works on one document inside [`guarded`]; holds the panic's text and place.
    static GUARDED: std::cell::RefCell<Option<String>> = const { std::cell::RefCell::new(None) };
}

/// Run the conversion, export or image import of one document. A panic in it (a bug in docrag met by one odd
/// document) becomes that document's error, so the add reports it like any other failure instead of dying with a
/// Rust trace and no results.
pub fn guarded<T>(work: impl FnOnce() -> T) -> Result<T, String> {
    static HOOK: std::sync::Once = std::sync::Once::new();
    HOOK.call_once(|| {
        let usual = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |info| {
            let kept = GUARDED.with_borrow_mut(|slot| {
                let Some(text) = slot else { return false };
                let payload = info.payload();
                let what = payload.downcast_ref::<String>().map(String::as_str).or(payload.downcast_ref::<&str>().copied());
                *text = what.unwrap_or("unknown error").to_owned();
                if let Some(at) = info.location() {
                    let file = at.file().rsplit(['/', '\\']).next().unwrap_or_default();
                    *text += &format!(", {file}:{}", at.line());
                }
                true
            });
            if !kept {
                usual(info);
            }
        }));
    });
    let outer = GUARDED.replace(Some(String::new()));
    let done = std::panic::catch_unwind(std::panic::AssertUnwindSafe(work));
    let text = GUARDED.replace(outer).unwrap_or_default();
    done.map_err(|_| format!("docrag met an internal error on this document ({text}). Report this document and this \
                              message to the docrag maintainers."))
}

/// `ingest.convert_document` with `converter = "docmill"`: Markdown text and the manifest's `docling_version`.
/// Figures go to `stage/<stem>_assets/`, captioned by `caption` when given.
pub fn convert(src: &Path, stage: &Path, md_name: &str, docmill_binary: &str, caption: Option<&export::caption::Captioner>)
    -> Result<(String, String), Failure> {
    guarded(|| convert_document(src, stage, md_name, docmill_binary, caption))?
}

fn convert_document(src: &Path, stage: &Path, md_name: &str, docmill_binary: &str, caption: Option<&export::caption::Captioner>)
    -> Result<(String, String), Failure> {
    let mut doc = docmill(src, docmill_binary)?;
    let version = schema_version(&doc).map_err(Failure::Setup)?;
    // docling-core validates the document as Python loads it, before the PDF check.
    export::schema::validate(&mut doc)?;
    export::check::document(&doc)?;
    export::check::repaired(&doc)?;
    let pdf = super::plan::ext_lower(&src.to_string_lossy()) == "pdf";
    if pdf && doc["pages"].as_object().is_none_or(|p| p.is_empty()) {
        return Err("docmill returned no PDF pages. Check for encryption or damage and retry.".to_owned().into());
    }
    let ph = export::placeholder();
    // The words a PDF prints inside each figure (`_figure_text`). Without pdfium they cannot be read, and leaving
    // them out would change the Markdown, so a PDF that keeps a figure is then refused.
    let (figure_text, no_pdfium) = match pdf.then(|| super::figtext::read(src, &doc)) {
        Some(Ok(words)) => (words, None),
        Some(Err(e)) => (HashMap::new(), Some(e)),
        None => (HashMap::new(), None),
    };
    let text = export::export(&doc, stage, md_name, &export::Options { placeholder: &ph, figure_text: &figure_text, caption })
        // The exporter's operating system errors are the store's (a full disk, a lost share), not the document's.
        .map_err(|e| if e.contains("(os error ") { Failure::Setup(e) } else { Failure::Document(e) })?;
    if let Some(e) = no_pdfium {
        if stage.join(format!("{}_assets", export::assets_stem(md_name))).exists() {
            return Err(e.into());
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
    fn what_every_document_would_meet_is_a_setup_failure() {
        let models = "/opt/docling-models/heron.onnx is missing. Put docmill's Docling models in docling-models beside docmill, \
                      or set DOCMILL_DOCLING_MODELS to their folder.";
        assert!(setup_failure(1, models) && setup_failure(127, "libfoo.so: cannot open shared object file"));
        assert!(setup_failure(1, "write failed: No space left on device (os error 28)"));
        assert!(!setup_failure(1, "encrypted PDF") && !setup_failure(-11, ""));
        let missing = docmill(Path::new("a.html"), "/nowhere/docmill").unwrap_err();
        assert!(matches!(missing, Failure::Setup(m) if m.starts_with("Install docmill")));
    }

    #[test]
    fn stderr_keeps_only_its_tail() {
        let mut long: Vec<u8> = (0..STDERR_TAIL * 3 + 5).map(|i| (i % 251) as u8).collect();
        let kept = tail(&mut &long[..]);
        assert_eq!(kept, long.split_off(long.len() - STDERR_TAIL));
        assert_eq!(tail(&mut &b"short"[..]), b"short");
    }

    #[test]
    fn a_panic_becomes_the_documents_error() {
        let short: &[u8] = &[];
        let e = guarded(|| short[..std::hint::black_box(3)].len()).unwrap_err();
        assert!(e.starts_with("docrag met an internal error on this document (range end index 3 out of range"), "{e}");
        assert!(e.contains(", convert.rs:") && e.ends_with("to the docrag maintainers."), "{e}");
        assert_eq!(guarded(|| 7), Ok(7));
        assert_eq!(guarded(|| guarded(|| -> u8 { panic!("inner") }).is_err()), Ok(true)); // the guard nests
        assert!(guarded(|| -> u8 { panic!("after") }).unwrap_err().contains("(after, convert.rs:"));
    }

    #[test]
    fn docmill_metadata_is_dropped() {
        let mut doc = json!({"texts": [{"meta": {"docmill__label_rows": 2, "summary": "x"}}]});
        drop_docmill_meta(&mut doc);
        assert_eq!(doc, json!({"texts": [{"meta": {"summary": "x"}}]}));
    }
}
