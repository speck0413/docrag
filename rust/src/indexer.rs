//! `docrag index-build`: one version folder's `chunks.tsv` and `vectors.f32`, the build loop of `search.py`
//! `index_folder` in Rust (phase 2 of the Rust writer). The Python writer runs it with `indexer = "rust"` and
//! still checks freshness, signs `meta.json` and publishes under the store lock (docs/STORE_FORMAT.md).
//!
//! The chunking must stay identical to `search.py` `chunk_ranges` (AGENTS.md rule 3).
use crate::{manifest, search, store};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::fs;
use std::io::Write;
use std::path::Path;
use std::sync::OnceLock;

const CHUNK_LINES: usize = 40;
/// Texts embedded per call, as `search.py` flushes them.
const BATCH: usize = 256;

/// Python's `str.isspace`, used by `strip()` and regex `\s` on the Python side.
fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

fn page_marker() -> &'static Regex {
    static RX: OnceLock<Regex> = OnceLock::new();
    RX.get_or_init(|| Regex::new(r"<!--[\s\x1c-\x1f]*page:[\s\x1c-\x1f]*[0-9]+[\s\x1c-\x1f]*-->").unwrap())
}

/// `search.py` `_is_heading`: one to six `#` after leading whitespace, then a space or tab.
fn is_heading(line: &str) -> bool {
    let t = line.trim_start_matches(py_space);
    let n = t.len() - t.trim_start_matches('#').len();
    (1..=6).contains(&n) && t[n..].starts_with([' ', '\t'])
}

/// `search.py` `chunk_ranges`: a new chunk at every heading and after 40 lines; chunks holding only whitespace
/// and page markers are dropped. 1-based inclusive line ranges.
pub fn chunk_ranges(lines: &[&str]) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut start = 0;
    for (i, line) in lines.iter().enumerate() {
        if i > start && (is_heading(line) || i - start >= CHUNK_LINES) {
            out.push((start, i - 1));
            start = i;
        }
    }
    if start < lines.len() {
        out.push((start, lines.len() - 1));
    }
    out.into_iter()
        .filter(|&(s, e)| lines[s..=e].iter().any(|l| !page_marker().replace_all(l, "").trim_matches(py_space).is_empty()))
        .map(|(s, e)| (s + 1, e + 1))
        .collect()
}

/// Python's `json.dumps(s)`: ASCII only, `\uXXXX` escapes in lowercase hex.
fn py_json_string(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out += "\\\"",
            '\\' => out += "\\\\",
            '\n' => out += "\\n",
            '\r' => out += "\\r",
            '\t' => out += "\\t",
            '\u{8}' => out += "\\b",
            '\u{c}' => out += "\\f",
            ' '..='~' => out.push(c),
            _ => {
                let mut units = [0u16; 2];
                for u in c.encode_utf16(&mut units) {
                    out += &format!("\\u{u:04x}");
                }
            }
        }
    }
    out + "\""
}

/// Build `folder`'s (`category/vendor/tool/version`) chunks and vectors into `out`. Returns the SHA-256 of each
/// document's decoded text, by store path, for the signature the writer computes.
pub fn build(md_root: &Path, folder: &str, out: &Path) -> Result<Map<String, Value>, String> {
    let manifest = manifest::load(md_root, folder)
        .map_err(|e| format!("Cannot read {folder}/manifest.tsv. {e}"))?
        .ok_or_else(|| format!("No manifest.tsv in {folder}. Check the folder and retry."))?;
    let mut rows: Vec<_> = manifest.all(folder).map_err(|e| format!("Cannot read {folder}/manifest.tsv. {e}"))?.to_vec();
    rows.sort_by(|a, b| a.md_path.cmp(&b.md_path));
    let mut embedder = search::Embedder::load()?;
    let dim = if search::model_name() == "hash" { search::HASH_DIM } else { 384 };
    let fail = |e: std::io::Error| format!("Cannot write the index in {}: {e}", out.display());
    let mut chunks = std::io::BufWriter::new(fs::File::create(out.join("chunks.tsv")).map_err(fail)?);
    let mut vectors = std::io::BufWriter::new(fs::File::create(out.join("vectors.f32")).map_err(fail)?);
    chunks.write_all(b"md_path\tstart\tend\n").map_err(fail)?;
    let mut digests = Map::new();
    let mut texts: Vec<String> = Vec::new();
    let mut flush = |texts: &mut Vec<String>, vectors: &mut dyn Write| -> Result<(), String> {
        if texts.is_empty() {
            return Ok(());
        }
        let embedded = embedder.embed(texts)?;
        if embedded.len() != texts.len() || embedded.iter().any(|v| v.len() != dim) {
            return Err("Unexpected embedding dimensions. Check the search model and retry.".into());
        }
        for v in embedded {
            for x in v {
                vectors.write_all(&x.to_le_bytes()).map_err(fail)?;
            }
        }
        texts.clear();
        Ok(())
    };
    for m in &rows {
        let file = store::document(md_root, &m.md_path)?;
        let (text, _) = store::checked_markdown(None, &file, &m.md_path, Some(m))?;
        digests.insert(m.md_path.clone(), json!(store::sha256_hex(text.as_bytes())));
        let lines = store::split_lines(&text);
        let path = if m.md_path.contains(['\r', '\n', '\t']) { py_json_string(&m.md_path) } else { m.md_path.clone() };
        for (start, end) in chunk_ranges(&lines) {
            chunks.write_all(format!("{path}\t{start}\t{end}\n").as_bytes()).map_err(fail)?;
            texts.push(format!("{}\n{}", m.title, lines[start - 1..end].join("\n")));
            if texts.len() == BATCH {
                flush(&mut texts, &mut vectors)?;
            }
        }
    }
    flush(&mut texts, &mut vectors)?;
    chunks.into_inner().map_err(|e| fail(e.into_error()))?.sync_all().map_err(fail)?;
    vectors.into_inner().map_err(|e| fail(e.into_error()))?.sync_all().map_err(fail)?;
    Ok(digests)
}

/// `docrag index-build --md ROOT FOLDER --out DIR`: prints `{"digests": {...}}`.
pub fn run(md_root: &Path, folder: &str, out: &Path) -> Result<(), String> {
    let digests = build(md_root, folder, out)?;
    println!("{}", json!({ "digests": digests }));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn chunks_match_search_py() {
        let text = "# A\nx\n<!-- page: 2 -->\n\n## B\n<!--page:3-->\n \n#nope\n";
        assert_eq!(chunk_ranges(&store::split_lines(text)), vec![(1, 4), (5, 8)]);
        let mut long: Vec<String> = (0..85).map(|i| format!("line {i}")).collect();
        long.extend(["<!-- page: 2 -->".into(), "\u{a0}".into()]);
        let long: Vec<&str> = long.iter().map(String::as_str).collect();
        assert_eq!(chunk_ranges(&long[..40]), vec![(1, 40)]);
        assert_eq!(chunk_ranges(&long), vec![(1, 40), (41, 80), (81, 87)]);
        let tail: Vec<&str> = long[..40].iter().chain(&long[85..]).copied().collect();
        assert_eq!(chunk_ranges(&tail), vec![(1, 40)]); // a chunk of only a page marker and space is dropped
        assert!(is_heading("\u{1f}  ### x") && !is_heading("####### x") && !is_heading("#x"));
    }

    #[test]
    fn json_strings_match_python() {
        assert_eq!(py_json_string("a\tb\u{e9}\u{1f600}\"\\\u{1}"), r#""a\tb\u00e9\ud83d\ude00\"\\\u0001""#);
    }
}
