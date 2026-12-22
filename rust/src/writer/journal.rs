//! `md/.pending.json`: the publication journal (docs/STORE_FORMAT.md). A publication installs its originals,
//! writes the journal (one plan per document), then replays it (`recover`). Any writer, Python or Rust, finishes a
//! journal it finds before writing anything else.
//!
//! The timeout-cleanup contract (AGENTS.md): when `DOCRAG_WRITER_TMP` is set, a writer records the stage it is
//! about to create in `$DOCRAG_WRITER_TMP/stage` (`StageRegistration`) and withdraws it before the plan is
//! journalled, so `docrag` may delete only an unpublished stage after a timed-out writer exits.

use crate::writer::fs::Shown;
use super::fs::{self as wfs, Data};
use super::recover::{self, assets_stem, pending_stage, plain_checksum, Recovery};
use super::rows::{doc_key, is_hex, tool_manifests, Manifests, Row};
use super::{Error, Result, Roots};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, Write};
use std::path::{Path, PathBuf};

/// One document's publication, as journalled (Python `dict(stage=..., row=..., old=..., figures=..., had_assets=...,
/// figure_set=...)`, in that key order).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    /// The stage folder, relative to md: `category/vendor/tool/version/.ingest-stage.<32 hex>`.
    pub stage: String,
    /// The row this publication writes.
    pub row: Row,
    /// The row it replaces (same version and name), if any.
    pub old: Option<Row>,
    /// Whether the document's `<stem>_assets/` folder is replaced by the stage's.
    pub figures: bool,
    /// Whether that folder existed when the plan was made.
    pub had_assets: bool,
    /// `figure_set` of the staged figures ("" when `figures` is false).
    #[serde(default)]
    pub figure_set: String,
}

pub const INVALID_JOURNAL: &str =
    "Invalid md/.pending.json. Stop writers and restore the journal from backup before retrying.";

/// JSON as Python's `json.dumps` writes it (`", "` and `": "` separators, non-ASCII escaped).
pub fn py_json<T: Serialize + ?Sized>(value: &T) -> Vec<u8> {
    struct Py;
    impl serde_json::ser::Formatter for Py {
        fn begin_array_value<W: ?Sized + Write>(&mut self, w: &mut W, first: bool) -> io::Result<()> {
            if first { Ok(()) } else { w.write_all(b", ") }
        }
        fn begin_object_key<W: ?Sized + Write>(&mut self, w: &mut W, first: bool) -> io::Result<()> {
            if first { Ok(()) } else { w.write_all(b", ") }
        }
        fn begin_object_value<W: ?Sized + Write>(&mut self, w: &mut W) -> io::Result<()> {
            w.write_all(b": ")
        }
        fn write_string_fragment<W: ?Sized + Write>(&mut self, w: &mut W, fragment: &str) -> io::Result<()> {
            for c in fragment.chars() {
                if c.is_ascii() {
                    w.write_all(&[c as u8])?;
                } else {
                    let mut units = [0u16; 2];
                    for unit in c.encode_utf16(&mut units) {
                        write!(w, "\\u{unit:04x}")?;
                    }
                }
            }
            Ok(())
        }
    }
    let mut out = Vec::new();
    let mut ser = serde_json::Serializer::with_formatter(&mut out, Py);
    value.serialize(&mut ser).expect("JSON of plain data");
    out
}

/// Check a plan's fields the way the Python replay does (Python `_validate_plan`).
pub fn validate_plan(plan: &Plan) -> Result<()> {
    let (row, old) = (&plan.row, &plan.old);
    let ok = is_hex(&row.raw_sha256, 64)
        && (row.md_sha256.is_empty() || is_hex(&row.md_sha256, 64))
        && row.md_path.starts_with(&format!("{}/{}/{}/{}/", row.category, row.vendor, row.tool, row.version))
        && old.as_ref().is_none_or(|old| {
            old.md_path.strip_suffix(".zst").unwrap_or(&old.md_path) == row.md_path.strip_suffix(".zst").unwrap_or(&row.md_path)
        });
    if ok { Ok(()) } else { Err(Error::Invalid(INVALID_JOURNAL.into())) }
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Payload {
    Many(Vec<Plan>),
    One(Box<Plan>),
}

/// Replace each lone UTF-16 surrogate escape (`\udcff`: a name an old Python writer took from undecodable bytes)
/// with `marker`. `None` when there is none.
fn mark_lone_surrogates(text: &str, marker: &str) -> Option<String> {
    let hex_at = |i: usize| -> Option<u32> {
        let digits = text.get(i..i + 4)?;
        digits.bytes().all(|b| b.is_ascii_hexdigit()).then(|| u32::from_str_radix(digits, 16).ok()).flatten()
    };
    let (bytes, mut out, mut last, mut i, mut found) = (text.as_bytes(), String::new(), 0, 0, false);
    while i + 1 < bytes.len() {
        if bytes[i] != b'\\' {
            i += 1;
            continue;
        }
        if bytes[i + 1] != b'u' {
            i += 2; // any other escape, including an escaped backslash
            continue;
        }
        let code = hex_at(i + 2)?;
        let paired = (0xD800..0xDC00).contains(&code)
            && text.get(i + 6..i + 8) == Some("\\u")
            && hex_at(i + 8).is_some_and(|low| (0xDC00..0xE000).contains(&low));
        if paired {
            i += 12;
        } else if (0xD800..0xE000).contains(&code) {
            out.push_str(&text[last..i]);
            out.push_str(marker);
            found = true;
            i += 6;
            last = i;
        } else {
            i += 6;
        }
    }
    found.then(|| out + &text[last..])
}

/// Parse journal bytes: a list of plans, or one plan (a single-document Python publication). Each plan comes with
/// whether it held a lone surrogate (an old writer's non-UTF-8 name, replaced by a marker), which the replay skips.
pub fn decode_marked(bytes: &[u8]) -> Result<Vec<(Plan, bool)>> {
    let invalid = || Error::Invalid(INVALID_JOURNAL.into());
    let text = std::str::from_utf8(bytes).map_err(|_| invalid())?;
    let marker = format!("<invalid UTF-8 {}>", wfs::token_hex(8));
    let marked = mark_lone_surrogates(text, &marker);
    let plans = match serde_json::from_str::<Payload>(marked.as_deref().unwrap_or(text)) {
        Ok(Payload::Many(plans)) => plans,
        Ok(Payload::One(plan)) => vec![*plan],
        Err(_) => return Err(invalid()),
    };
    if plans.is_empty() {
        return Err(invalid());
    }
    let mut out = Vec::new();
    for plan in plans {
        validate_plan(&plan)?;
        let bad = marked.is_some() && String::from_utf8_lossy(&py_json(&plan)).contains(&marker);
        out.push((plan, bad));
    }
    Ok(out)
}

/// The journal's plans, each with its lone-surrogate mark (see `decode_marked`): `Ok(None)` when it is confirmed
/// absent; an error for a damaged journal.
pub fn read_marked(md: &Path) -> Result<Option<Vec<(Plan, bool)>>> {
    let pending = md.join(".pending.json");
    match wfs::os::read(&pending) {
        Ok(bytes) => decode_marked(&bytes).map(Some),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            // A transient miss must not let cleanup remove journalled stages.
            wfs::confirmed_missing(&pending, e)?;
            Ok(None)
        }
        Err(e) => Err(e.into()),
    }
}

/// The journal bytes for `plans` (a JSON list, as Python writes a batch).
pub fn encode(plans: &[Plan]) -> Vec<u8> {
    let mut out = b"[".to_vec();
    for (i, plan) in plans.iter().enumerate() {
        if i > 0 {
            out.push(b',');
        }
        out.extend(py_json(plan));
    }
    out.push(b']');
    out
}

/// Check the paths used by replay, including both sides of directory renames (Python `_check_plan_paths`).
pub fn check_plan_paths(roots: &Roots, plan: &Plan) -> Result<()> {
    let (md, raw, row) = (&roots.md, &roots.raw, &plan.row);
    wfs::check_names(md, &row.md_path)?;
    let dest = wfs::contained(md, &crate::store::clean_rel_name(&row.md_path).map_err(Error::Invalid)?)?;
    if dest.extension().is_none_or(|e| e != "zst") {
        wfs::check_write(&plain_checksum(&dest, &row.md_path)?)?;
    }
    let Some(raw_rel) = row.raw_path.strip_prefix("raw/") else {
        return Err(Error::Invalid("Invalid pending original. Check the store before retrying.".into()));
    };
    let rel = crate::store::clean_rel_name(raw_rel).map_err(Error::Invalid)?;
    wfs::check_names(raw, &rel)?;
    wfs::check_write(&raw.join(&rel))?;
    if let Some(old) = &plan.old {
        wfs::check_names(md, &old.md_path)?;
        if old.md_path != row.md_path && !old.md_path.ends_with(".zst") {
            plain_checksum(&md.join(&old.md_path), &old.md_path)?;
        }
        if old.raw_path != row.raw_path {
            let rel = match old.raw_path.get(4..) {
                Some(r) if !old.raw_path.is_empty() => r.to_string(),
                _ => format!(".unmanifested/{}/{}", old.raw_sha256, old.md_path),
            };
            if !old.raw_path.is_empty() {
                wfs::check_names(raw, &rel)?;
            }
            wfs::check_names(&roots.archive, &rel)?;
            wfs::check_write(&roots.archive.join(&rel))?;
        }
    }
    wfs::check_names(md, &format!("{}/.doc", plan.stage))?;
    let stage = pending_stage(md, plan)?;
    wfs::check_write(&stage.parent().unwrap_or(md).join("manifest.tsv"))?;
    if plan.figures {
        let assets = wfs::parent(&dest).join(format!("{}_assets", assets_stem(&row.md_path)));
        let name = assets.file_name().unwrap_or_default().to_string_lossy().into_owned();
        let (new, backup) = (stage.join(&name), stage.join(".old-assets"));
        for folder in [&assets, &new, &backup] {
            wfs::check_names(&wfs::parent(folder), &folder.file_name().unwrap_or_default().to_string_lossy())?;
        }
        for (source, target) in [(&new, &assets), (&assets, &backup)] {
            if source.is_dir() {
                for figure in wfs::os::read_dir(source)? {
                    let figure = figure?.file_name().to_string_lossy().into_owned();
                    wfs::check_names(source, &figure)?;
                    wfs::check_names(target, &figure)?;
                }
            }
        }
    }
    Ok(())
}

/// Every check before a journal is written (Python `_check_publication`).
fn check_publication(roots: &Roots, plans: &[Plan], manifests: Option<&Manifests>) -> Result<()> {
    wfs::check_write(&roots.md.join(".pending.json"))?;
    wfs::check_write(&roots.md.join(".publication"))?;
    let mut latest: BTreeMap<PathBuf, BTreeSet<String>> = BTreeMap::new();
    for plan in plans {
        validate_plan(plan)?;
        check_plan_paths(roots, plan)?;
        if plan.row.is_latest {
            let tool = roots.md.join(plan.row.md_path.split('/').take(3).collect::<Vec<_>>().join("/"));
            latest.entry(tool).or_default().insert(doc_key(&plan.row));
        }
    }
    for (tool, keys) in latest {
        let loaded;
        let history = match manifests {
            Some(m) => m,
            None => {
                loaded = tool_manifests(&tool)?;
                &loaded
            }
        };
        for (folder, rows) in history {
            if rows.values().any(|m| m.is_latest && keys.contains(&doc_key(m))) {
                wfs::check_write(&folder.join("manifest.tsv"))?;
            }
        }
    }
    Ok(())
}

/// After a failed install or journal write: remove the originals this publication installed, which no journal
/// names, so none is left without a row. If the journal may exist (a rename can succeed and still fail), it names
/// them and its replay finishes the publication: keep them.
fn take_back(pending: &Path, installed: &[PathBuf]) {
    if !matches!(wfs::exists(pending), Ok(false)) {
        return;
    }
    for path in installed {
        if let Err(e) = wfs::remove_file_confirmed(path) {
            eprintln!("Warning: Cannot remove the unused original {}. Remove it manually. {e}", path.shown());
        }
    }
}

/// Commit prepared originals and stages under the writer lock (Python `_commit`): check every path, install the
/// originals (`(prepared temporary, destination)`; the list is emptied once they are in place), write the journal,
/// then replay it. `manifests` is the caller's snapshot of the affected tools, updated in place; `confirmed`
/// receives the `md_path` of every document whose manifest was written.
pub fn commit(
    roots: &Roots,
    plans: &[Plan],
    originals: &mut Vec<(PathBuf, PathBuf)>,
    manifests: Option<&mut Manifests>,
    confirmed: Option<&mut BTreeSet<String>>,
) -> Result<()> {
    if std::env::var_os("DOCRAG_EXPECTED_STORE_ID").is_some() {
        super::ownership::ownership(roots, false)?;
    }
    check_publication(roots, plans, manifests.as_deref())?;
    // The stages' files are on the disk already (the publish step synced them); so must the stages' names be.
    let folders: BTreeSet<PathBuf> = plans.iter().map(|p| wfs::parent(&roots.md.join(&p.stage))).collect();
    folders.iter().for_each(|folder| wfs::sync_dir(folder));
    let pending = roots.md.join(".pending.json");
    let mut installed = Vec::new();
    let written = (|| -> Result<()> {
        for (prepared, path) in originals.iter() {
            if !wfs::exists(path)? {
                installed.push(path.clone());
            }
            wfs::publish_original(prepared, path)?;
        }
        originals.clear();
        wfs::atomic_write(&pending, Data::Bytes(&encode(plans)), "")
    })();
    if let Err(e) = written {
        take_back(&pending, &installed);
        return Err(e);
    }
    recover::recover(roots, Recovery { archive_verified: true, manifests, payload: Some(plans), protected: None, confirmed })
}

/// A stage recorded in `$DOCRAG_WRITER_TMP/stage` while it is in conversion. Create it before the stage folder,
/// `withdraw` it before journalling; dropping it withdraws it too.
pub struct StageRegistration {
    file: Option<PathBuf>,
}

impl StageRegistration {
    /// Record `stage` (relative to md) when `DOCRAG_WRITER_TMP` is set; a no-op otherwise.
    pub fn register(stage: &str) -> Result<StageRegistration> {
        let Some(job) = std::env::var_os("DOCRAG_WRITER_TMP") else { return Ok(StageRegistration { file: None }) };
        let file = PathBuf::from(job).join("stage");
        wfs::os::write(&file, stage.as_bytes())?;
        Ok(StageRegistration { file: Some(file) })
    }

    pub fn withdraw(&mut self) -> Result<()> {
        if let Some(file) = self.file.take() {
            wfs::os::remove_file(file)?;
        }
        Ok(())
    }
}

impl Drop for StageRegistration {
    fn drop(&mut self) {
        if let Some(file) = self.file.take() {
            let _ = wfs::os::remove_file(file);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use crate::writer::rows::test_row;

    fn decode(bytes: &[u8]) -> Result<Vec<Plan>> {
        Ok(decode_marked(bytes)?.into_iter().map(|(plan, _)| plan).collect())
    }

    #[test]
    fn journals_are_written_as_python_writes_them() {
        let mut row = test_row("docs/acme/widget/v1.0/caf\u{e9}.md.zst", 'a');
        row.title = "Caf\u{e9} \u{1f600}".into();
        let plan = Plan {
            stage: "docs/acme/widget/v1.0/.ingest-stage.0123456789abcdef0123456789abcdef".into(),
            row,
            old: None,
            figures: false,
            had_assets: false,
            figure_set: String::new(),
        };
        let text = String::from_utf8(encode(std::slice::from_ref(&plan))).unwrap();
        assert!(text.starts_with(r#"[{"stage": "docs/acme/widget/v1.0/.ingest-stage."#), "{text}");
        assert!(text.contains("\"title\": \"Caf\\u00e9 \\ud83d\\ude00\"") && text.contains(r#""priority": 1.0, "#), "{text}");
        assert!(text.contains("caf\\u00e9.md.zst"), "{text}");
        assert!(text.ends_with(r#""old": null, "figures": false, "had_assets": false, "figure_set": ""}]"#), "{text}");
        assert_eq!(decode(text.as_bytes()).unwrap(), vec![plan.clone()]);
        assert_eq!(decode(&py_json(&plan)).unwrap(), vec![plan.clone()]); // one plan, as a single Python add writes it
        for bad in [&b"[]"[..], b"{}", b"not json", br#"[{"stage": 1}]"#] {
            assert_eq!(decode(bad).unwrap_err().to_string(), INVALID_JOURNAL);
        }
        let mut moved = plan.clone();
        moved.row.version = "v2.0".into();
        assert!(validate_plan(&moved).is_err());
    }

    #[test]
    fn lone_surrogates_are_marked_and_pairs_kept() {
        assert_eq!(mark_lone_surrogates(r#"["a😀b", "\\udcff"]"#, "X"), None);
        assert_eq!(mark_lone_surrogates(r#"["bad\udcff.md", "\ud800x"]"#, "X").unwrap(), r#"["badX.md", "Xx"]"#);
        let good = py_json(&test_row("docs/a/b/v1/good.md.zst", 'a'));
        let plan = |row: &str| format!(r#"{{"stage": "docs/a/b/v1/.ingest-stage.x", "row": {row}, "old": null, "figures": false, "had_assets": false}}"#);
        let bad = String::from_utf8(good.clone()).unwrap().replace("good", "bad\\udcff");
        let journal = format!("[{}, {}]", plan(&bad), plan(&String::from_utf8(good).unwrap()));
        let marks: Vec<bool> = decode_marked(journal.as_bytes()).unwrap().into_iter().map(|(_, bad)| bad).collect();
        assert_eq!(marks, vec![true, false]);
    }

    #[test]
    fn a_registration_is_withdrawn() {
        let tmp = tempfile::tempdir().unwrap();
        std::env::set_var("DOCRAG_WRITER_TMP", tmp.path());
        let mut reg = StageRegistration::register("docs/a/b/v1/.ingest-stage.x").unwrap();
        std::env::remove_var("DOCRAG_WRITER_TMP");
        assert_eq!(fs::read_to_string(tmp.path().join("stage")).unwrap(), "docs/a/b/v1/.ingest-stage.x");
        reg.withdraw().unwrap();
        assert!(!tmp.path().join("stage").exists());
        assert!(StageRegistration::register("x").unwrap().file.is_none());
    }
}
