//! Replay of `md/.pending.json` (Python `recover` and `_apply_plan`), and stage cleanup.

use crate::writer::fs::Shown;
use super::fs::{self as wfs, eio, Data};
use super::journal::{self, py_json, Plan};
use super::lock::Lock;
use super::ownership::ownership;
use super::rows::{doc_key, load_all_manifests, read_manifest, version_folders, write_manifest, Manifests, Row, Rows};
use super::{check_format, validate_roots, Error, Result, Roots};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Options of one replay. `Recovery::default()` is a plain recovery after a crash.
#[derive(Default)]
pub struct Recovery<'a> {
    /// The originals and archive copies were just installed and verified by this writer (a commit, not a
    /// recovery after a crash): skip their re-verification.
    pub archive_verified: bool,
    /// Snapshot of manifests to update in place (a batch keeps it between groups).
    pub manifests: Option<&'a mut Manifests>,
    /// The plans just journalled (saves reading the journal back).
    pub payload: Option<&'a [Plan]>,
    /// For clean-stages: receives the stages of plans that stay journalled, instead of an error.
    pub protected: Option<&'a mut BTreeSet<PathBuf>>,
    /// Receives the `md_path` of every document whose manifest was written.
    pub confirmed: Option<&'a mut BTreeSet<String>>,
}

pub const UNUSED_ORIGINALS: &str = ".unused-originals.json";

fn clean(name: &str) -> Result<String> {
    crate::store::clean_rel_name(name).map_err(Error::Invalid)
}

fn raw_rel(raw_path: &str) -> &str {
    raw_path.get(4..).unwrap_or_default()
}

fn is_zst(path: &Path) -> bool {
    path.extension().is_some_and(|e| e == "zst")
}

/// The version folder of a row: md joined with the first four parts of its path.
fn version_folder(md: &Path, row: &Row) -> PathBuf {
    md.join(row.md_path.split('/').take(4).collect::<Vec<_>>().join("/"))
}

/// Python `_permanent_path_error`: a name the filesystem can never take, so retrying cannot help.
fn permanent(error: &Error) -> bool {
    let io = match error {
        Error::PathLimit(_) => return true,
        Error::RenameFailed(_, e) | Error::Io(e) => e,
        _ => return false,
    };
    #[cfg(unix)]
    let codes = [libc::ENAMETOOLONG, libc::EILSEQ, libc::EINVAL];
    #[cfg(windows)]
    let codes = [123, 87]; // ERROR_INVALID_NAME, ERROR_INVALID_PARAMETER (Python maps both to EINVAL)
    wfs::os_code(io).is_some_and(|c| codes.contains(&c))
}

/// Replay the journal, if any, under the writer lock. Retains every stage until all manifests are durable.
pub fn recover(roots: &Roots, r: Recovery) -> Result<()> {
    validate_roots(roots)?;
    let md = &roots.md;
    let pending = md.join(".pending.json");
    let marked: Vec<(Plan, bool)> = match r.payload {
        Some(payload) => {
            if payload.is_empty() {
                return Err(Error::Invalid(journal::INVALID_JOURNAL.into()));
            }
            for plan in payload {
                journal::validate_plan(plan)?;
            }
            payload.iter().map(|plan| (plan.clone(), false)).collect()
        }
        None => match journal::read_marked(md)? {
            Some(plans) => plans,
            None => {
                sweep_unused(roots, None, &[])?;
                return Ok(());
            }
        },
    };
    let (plans, non_utf8): (Vec<Plan>, Vec<bool>) = marked.into_iter().unzip();
    ownership(roots, true)?;
    let mut own = Manifests::new();
    let manifests = r.manifests.unwrap_or(&mut own);
    let mut confirmed = r.confirmed;
    let archive_verified = r.archive_verified;
    let mut applied: BTreeMap<PathBuf, Vec<String>> = BTreeMap::new();
    let mut dirty: BTreeSet<PathBuf> = BTreeSet::new();
    let mut latest: BTreeMap<PathBuf, BTreeMap<String, String>> = BTreeMap::new();
    let mut retired: Vec<Row> = Vec::new();
    let mut dropped: Vec<Row> = Vec::new(); // rows of plans rolled back here: their new originals were never published
    let mut stages: Vec<PathBuf> = Vec::new();
    let mut waiting: Vec<Plan> = Vec::new();
    let mut hold_all = false; // a manifest could not be written: keep the whole transaction journalled
    let mut failure: Option<Error> = None;
    for (plan, &bad) in plans.iter().zip(&non_utf8) {
        let row = &plan.row;
        if bad && !archive_verified {
            eprintln!("Warning: Skipped {} in the pending journal because it contains invalid UTF-8. Rename the \
                       original and ingest it again.", row.md_path);
            continue;
        }
        let folder = version_folder(md, row);
        let attempt = (|| -> Result<PathBuf> {
            if !archive_verified {
                journal::check_plan_paths(roots, plan)?;
            }
            if !manifests.contains_key(&folder) {
                let rel = row.md_path.split('/').take(4).collect::<Vec<_>>().join("/");
                let rows = read_manifest(&wfs::contained(md, &format!("{rel}/manifest.tsv"))?, true)?;
                manifests.insert(folder.clone(), rows);
            }
            apply_plan(roots, plan, archive_verified, manifests.get_mut(&folder).unwrap())
        })();
        let exc = match attempt {
            Ok(stage) => {
                stages.push(stage);
                applied.entry(folder.clone()).or_default().push(row.md_path.clone());
                dirty.insert(folder.clone());
                if row.is_latest {
                    latest.entry(wfs::parent(&folder)).or_default().insert(doc_key(row), row.md_path.clone());
                }
                if let Some(old) = &plan.old {
                    if !old.raw_path.is_empty() && old.raw_path != row.raw_path {
                        retired.push(old.clone());
                    }
                }
                continue;
            }
            Err(e @ (Error::PathLimit(_) | Error::Io(_) | Error::Damaged(_) | Error::RenameFailed(..))) => e,
            Err(e) => return Err(e),
        };
        let is_permanent = permanent(&exc);
        let cause_missing = match &exc {
            Error::RenameFailed(_, cause) | Error::Io(cause) | Error::Damaged(cause) => cause.kind() == io::ErrorKind::NotFound,
            _ => false,
        };
        if matches!(exc, Error::RenameFailed(..)) && !cause_missing && untouched(md, plan) {
            // Its own rollback succeeded, and the stage confirms it (a share can misreport a lookup, so the
            // rollback's own checks are not enough): nothing of this plan is in place.
            stages.push(md.join(&plan.stage));
            dropped.push(row.clone());
            if is_permanent {
                eprintln!("Warning: Skipped {} in the pending journal. {exc} Restore missing files or shorten the path \
                           and ingest the document again.", row.md_path);
            }
            if archive_verified || !is_permanent {
                failure = Some(exc); // Never report success to the submitting writer.
            }
            continue;
        }
        if !is_permanent && !cause_missing {
            return Err(exc); // Preserve the journal for transient storage failures.
        }
        if is_permanent && untouched(md, plan) {
            // The stage still holds the document and figures it would move in, so nothing was published: dropping
            // the plan is a complete rollback.
            eprintln!("Warning: Skipped {} in the pending journal. {exc} Restore missing files or shorten the path and \
                       ingest the document again.", row.md_path);
            dropped.push(row.clone());
            if archive_verified {
                failure = Some(exc);
            }
            continue;
        }
        if matches!(exc, Error::Damaged(_)) && untouched(md, plan) {
            // A power cut can empty staged files that were never synced (docrag before 0.5.1). The stage still holds
            // every file it would move in and no old figures were moved aside, so nothing was published. The
            // original was checked against the journal, so it stays in raw/ for adding the document again.
            stages.push(md.join(&plan.stage));
            eprintln!("Warning: Dropped the pending plan for {} because its staged files are damaged. {exc} Nothing of \
                       it was published. Add the document again; its original is kept at {}.",
                      row.md_path, roots.raw.join(raw_rel(&row.raw_path)).shown());
            if archive_verified {
                failure = Some(exc);
            }
            continue;
        }
        if cause_missing && stage_gone(md, plan) && unpublished(md, plan) {
            eprintln!("Warning: Rolled back the pending plan for {} because its stage is gone. Restore the source and \
                       ingest the document again.", row.md_path);
            dropped.push(row.clone());
            if archive_verified {
                failure = Some(exc);
            }
            continue;
        }
        // Anything else may be partly published (a document, figures or another version's manifest) and nothing
        // here can prove otherwise, so the whole plan stays journalled for the operator.
        waiting.push(plan.clone());
        eprintln!("Warning: {} remains journalled. {exc} Fix the problem (restore missing files, or restore the whole \
                   store from its latest backup if a stage is gone), then run docrag clean-stages.", row.md_path);
        if archive_verified {
            failure = Some(exc);
        }
    }

    for (tool, winners) in &latest {
        for folder in version_folders(tool)? {
            if !manifests.contains_key(&folder) {
                let name = folder.file_name().unwrap_or_default().to_string_lossy().into_owned();
                let rows = read_manifest(&wfs::contained(tool, &format!("{name}/manifest.tsv"))?, true)?;
                manifests.insert(folder.clone(), rows);
            }
            let rows = manifests.get_mut(&folder).unwrap();
            for (path, m) in rows.iter_mut() {
                if m.is_latest && winners.get(&doc_key(m)).is_some_and(|w| w != path) {
                    m.is_latest = false;
                    dirty.insert(folder.clone());
                }
            }
        }
    }
    for folder in &dirty {
        match write_manifest(folder, &manifests[folder]) {
            Ok(()) => {
                if let Some(c) = confirmed.as_deref_mut() {
                    c.extend(applied.get(folder).into_iter().flatten().cloned());
                }
            }
            Err(e @ (Error::PathLimit(_) | Error::Io(_))) => {
                if !permanent(&e) {
                    return Err(e);
                }
                // The on-disk manifest may still reference an old original. Never retire originals against a
                // snapshot that failed to publish.
                retired.clear();
                // Documents, figures and other manifests may be in place while this one isn't (it may only clear
                // an older version's latest flag). Keep the whole transaction and every stage journalled, as after
                // a crash, so readers refuse it and a replay finishes the job once the folder is fixed.
                hold_all = true;
                let affected: Vec<&str> = plans.iter().map(|p| p.row.md_path.as_str()).collect();
                eprintln!("Warning: Cannot publish {}/manifest.tsv, so {} remain journalled. {e} Fix the folder, then \
                           run docrag clean-stages.", folder.shown(), affected.join(", "));
                if archive_verified {
                    failure = Some(e);
                }
            }
            Err(e) => return Err(e),
        }
    }
    if !retired.is_empty() {
        // Earlier writers could leave multiple rows pointing to one original.
        match load_all_manifests(md, Some(manifests)) {
            Err(error @ (Error::Invalid(_) | Error::PathLimit(_) | Error::Io(_))) => {
                for old in &retired {
                    eprintln!("Cannot verify all references. Keeping {}. Check the manifests. {error}", old.raw_path);
                }
            }
            Err(e) => return Err(e),
            Ok(all) => {
                let referenced: BTreeSet<&str> = all.values().map(|m| m.raw_path.as_str()).collect();
                for old in &retired {
                    if referenced.contains(old.raw_path.as_str()) {
                        continue;
                    }
                    match retire_raw(&roots.raw, old) {
                        Err(e @ (Error::Io(_) | Error::PathLimit(_))) => {
                            if !permanent(&e) {
                                return Err(e);
                            }
                            eprintln!("Warning: Cannot retire {} for {}. Check the archive and remove the unused \
                                       original manually. {e}", old.raw_path, old.md_path);
                        }
                        other => other?,
                    }
                }
            }
        }
    }
    if hold_all {
        waiting = plans.clone();
        stages.clear();
    } else if !dropped.is_empty() {
        // Recorded before the journal changes, so a crash after it still leads a later recovery to them.
        note_unused(md, &dropped)?;
    }
    wfs::atomic_write(&md.join(".publication"), Data::Bytes(wfs::token_hex(16).as_bytes()), "")?;
    if !waiting.is_empty() {
        if waiting.len() != plans.len() {
            wfs::atomic_write(&pending, Data::Bytes(&py_json(&waiting)), "")?;
        }
    } else {
        wfs::os::remove_file(&pending)?;
    }
    if !dropped.is_empty() && !hold_all {
        // Only now that the journal no longer names them: a rolled-back plan's original is removed unless a row or
        // a still-journalled plan uses it (a failure before this point leaves every original its replay needs).
        sweep_unused(roots, Some(manifests), &waiting)?;
    }
    for stage in stages {
        let _ = fs::remove_dir_all(stage);
    }
    if !waiting.is_empty() {
        match r.protected {
            None => {
                return Err(Error::Io(eio("Publication remains journalled. Fix the problems reported above, then run \
                                          docrag clean-stages.")))
            }
            Some(protected) => protected.extend(waiting.iter().map(|p| md.join(&p.stage))),
        }
    }
    match failure {
        Some(e) => Err(e),
        None => Ok(()),
    }
}

/// The checked stage folder of a plan (Python `_pending_stage`).
pub fn pending_stage(md: &Path, plan: &Plan) -> Result<PathBuf> {
    let folder = version_folder(md, &plan.row);
    let stage = wfs::contained(md, &plan.stage)?;
    let invalid = || Error::Invalid("Invalid pending stage. Check the store before retrying.".into());
    let name = stage.file_name().unwrap_or_default().to_string_lossy();
    if stage.parent() != Some(folder.as_path())
        || !name.starts_with(".ingest-stage.")
        || fs::symlink_metadata(&stage).is_ok_and(|m| m.file_type().is_symlink())
        || plan.old.as_ref().is_some_and(|old| !old.raw_path.is_empty() && !old.raw_path.starts_with("raw/"))
    {
        return Err(invalid());
    }
    if !wfs::os::metadata(&stage)?.is_dir() {
        return Err(invalid());
    }
    Ok(stage)
}

/// Whether a plan provably changed nothing in place: its stage still holds the document (the rename that commits
/// it hasn't happened) and the figures it would swap in, and no old figures were moved aside.
fn untouched(md: &Path, plan: &Plan) -> bool {
    let stage = md.join(&plan.stage);
    (|| -> Result<bool> {
        if !stage.join(".doc").is_file() {
            return Ok(false);
        }
        if plan.figures {
            if wfs::exists(&stage.join(".old-assets"))? {
                return Ok(false);
            }
            let staged = stage.join(format!("{}_assets", assets_stem(&plan.row.md_path)));
            if !staged.is_dir() && plan.figure_set != figure_set(&staged)? {
                return Ok(false); // new figures were due but aren't in the stage: they may have moved in
            }
        }
        Ok(true)
    })()
    .unwrap_or(false)
}

/// A failed lookup alone is inconclusive on a share: confirm absence with a successful parent listing.
fn stage_gone(md: &Path, plan: &Plan) -> bool {
    wfs::journal_absent(&md.join(&plan.stage))
}

/// With the stage gone, whether the destination proves the plan never published: a replacement in place that
/// moved no figures, whose path still holds the old, different text.
fn unpublished(md: &Path, plan: &Plan) -> bool {
    if plan.figures {
        return false;
    }
    let row = &plan.row;
    (|| -> Result<bool> {
        let dest = wfs::contained(md, &clean(&row.md_path)?)?;
        let Some(old) = plan.old.as_ref().filter(|old| old.md_path == row.md_path) else { return Ok(false) };
        if old.md_sha256.is_empty() || old.md_sha256 == row.md_sha256 {
            return Ok(false);
        }
        Ok(staged_digest(&dest, is_zst(&dest))? == old.md_sha256)
    })()
    .unwrap_or(false)
}

/// Sort folder entries as Python sorts paths (case-insensitively on Windows).
fn sorted_entries(folder: &Path) -> io::Result<Vec<PathBuf>> {
    let mut entries: Vec<PathBuf> = wfs::os::read_dir(folder)?.map(|e| e.map(|e| e.path())).collect::<io::Result<_>>()?;
    entries.sort_by_key(|p| {
        let name = p.file_name().unwrap_or_default().to_string_lossy().into_owned();
        if cfg!(windows) { name.to_lowercase() } else { name }
    });
    Ok(entries)
}

/// One digest for the figures in a folder (names and bytes); an absent folder is the empty set.
pub fn figure_set(folder: &Path) -> Result<String> {
    let mut text = String::new();
    if wfs::is_dir(folder)? {
        for f in sorted_entries(folder)? {
            if wfs::is_file(&f)? {
                let name = f.file_name().unwrap_or_default().to_string_lossy().into_owned();
                text.push_str(&format!("{name}:{}\n", wfs::file_hash(&f)?));
            }
        }
    }
    Ok(wfs::sha256_hex(text.as_bytes()))
}

/// sha256 of a staged document's text, as `md_sha256` records it ("" when a compressed stage is not exactly one
/// complete zstd frame: a cut frame can still yield all of its text).
pub fn staged_digest(doc: &Path, compressed: bool) -> Result<String> {
    if !compressed {
        return Ok(wfs::file_hash(doc)?);
    }
    use zstd::stream::raw::{Decoder, InBuffer, Operation, OutBuffer};
    let mut file = wfs::os::open(doc)?;
    let mut decoder = Decoder::new()?;
    let mut ctx = ring::digest::Context::new(&ring::digest::SHA256);
    let mut chunk = [0u8; 1 << 10];
    let mut out = vec![0u8; 1 << 17];
    let mut done = false;
    loop {
        let n = file.read(&mut chunk)?;
        if n == 0 {
            break;
        }
        if done {
            return Ok(String::new()); // data after the frame
        }
        let mut input = InBuffer::around(&chunk[..n]);
        loop {
            let mut output = OutBuffer::around(&mut out[..]);
            let Ok(hint) = decoder.run(&mut input, &mut output) else { return Ok(String::new()) };
            let produced = output.pos();
            ctx.update(&out[..produced]);
            if hint == 0 {
                done = true;
                if input.pos() < n {
                    return Ok(String::new());
                }
                break;
            }
            if input.pos() == n && produced < out.len() {
                break;
            }
        }
    }
    Ok(if done { wfs::hex(ctx.finish().as_ref()) } else { String::new() })
}

/// `.plain-<sha256 of md_path>.sha256` beside an uncompressed document.
pub fn plain_checksum(path: &Path, md_path: &str) -> Result<PathBuf> {
    let name = format!(".plain-{}.sha256", wfs::sha256_hex(md_path.as_bytes()));
    let up = wfs::parent(path);
    wfs::check_names(&up, &name)?;
    wfs::contained(&up, &name)
}

/// The figure folder stem of a Markdown name (`sub/x.md.zst` -> `x`).
pub fn assets_stem(md_name: &str) -> String {
    let base = md_name.rsplit('/').next().unwrap_or(md_name);
    let base = base.strip_suffix(".zst").unwrap_or(base);
    base.strip_suffix(".md").unwrap_or(base).to_string()
}

/// Verify a prior archive copy, or stage an immutable copy of the original before publication: `(temporary,
/// destination)` to rename in with `publish_original`, or `None` when the archive already holds it read-only.
/// The caller discards the temporary afterwards.
pub fn prepare_archive(roots: &Roots, old: &Row) -> Result<Option<(PathBuf, PathBuf)>> {
    let rel = clean(raw_rel(&old.raw_path))?;
    let original = wfs::contained(&roots.raw, &rel)?;
    wfs::check_names(&roots.archive, &rel)?;
    let dest = wfs::contained(&roots.archive, &rel)?;
    if wfs::plain_exists(&original)? && !original.is_file() {
        return Err(Error::Invalid(format!("Invalid original {}. Restore the file before replacing.", original.shown())));
    }
    let mut source = original.clone();
    if dest.is_file() && wfs::file_hash(&dest)? == old.raw_sha256 {
        if wfs::os::metadata(&dest)?.permissions().readonly() {
            return Ok(None);
        }
        source = dest.clone();
    } else if !original.is_file() {
        return Err(Error::Io(wfs::errno_enoent("Missing original. Restore it from backup before replacing.", &original)));
    }
    Ok(Some((wfs::prepare_write(&dest, Data::File(&source), &old.raw_sha256)?, dest)))
}

fn apply_plan(roots: &Roots, plan: &Plan, archive_verified: bool, rows: &mut Rows) -> Result<PathBuf> {
    let (md, row) = (&roots.md, &plan.row);
    if !archive_verified {
        let original = wfs::contained(&roots.raw, &clean(raw_rel(&row.raw_path))?)?;
        if wfs::file_hash(&original)? != row.raw_sha256 {
            return Err(Error::Invalid(
                "Interrupted ingest. Restore the original or retry with the original raw directory.".into(),
            ));
        }
    }
    let rel = clean(&row.md_path)?;
    let stage = pending_stage(md, plan)?;
    let dest = wfs::contained(md, &rel)?;
    match &plan.old {
        Some(old) if old.raw_path.is_empty() => {
            let prior = clean(&old.md_path)?;
            let backup = wfs::contained(&roots.archive, &format!(".unmanifested/{}/{prior}", old.raw_sha256))?;
            if wfs::file_hash(&backup)? != old.raw_sha256 {
                return Err(Error::Invalid(format!("Invalid backup {}. Restore it before retrying.", backup.shown())));
            }
        }
        Some(old) if old.raw_path != row.raw_path && !archive_verified => {
            // Recheck the archive after a crash before removing the prior original.
            if let Some((tmp, target)) = prepare_archive(roots, old)? {
                let published = wfs::publish_original(&tmp, &target);
                let _ = wfs::discard_write(&tmp);
                published?;
            }
        }
        _ => {}
    }
    wfs::os::create_dir_all(wfs::parent(&dest))?;
    let assets = wfs::parent(&dest).join(format!("{}_assets", assets_stem(&row.md_path)));
    let assets_name = assets.file_name().unwrap_or_default().to_owned();
    let doc = stage.join(".doc");
    // The .doc rename commits the document. Until then, the prior file is untouched and the presence of
    // .old-assets identifies a moved figure set.
    if wfs::plain_exists(&doc)? {
        // Publish only the Markdown the plan staged: a truncated or altered stage stays journalled for the operator.
        if !row.md_sha256.is_empty() && staged_digest(&doc, is_zst(&dest))? != row.md_sha256 {
            return Err(Error::Damaged(wfs::errno_enoent("Staged Markdown changed", &doc)));
        }
        let new = stage.join(&assets_name);
        let backup = stage.join(".old-assets");
        // Publish only the figures the plan staged: a damaged or altered stage stays journalled for the operator.
        if plan.figures && !plan.figure_set.is_empty() {
            let staged = if wfs::plain_exists(&new)? {
                &new
            } else if wfs::plain_exists(&backup)? || !plan.had_assets {
                &assets // an earlier attempt already moved the staged figures into place (or there are none)
            } else {
                &new // nothing was staged and the old figures are untouched: the empty set
            };
            if figure_set(staged)? != plan.figure_set {
                return Err(Error::Damaged(wfs::errno_enoent("Staged figures changed", &new)));
            }
        }
        let installed = (|| -> io::Result<()> {
            if plan.figures {
                if plan.had_assets && !wfs::plain_exists(&backup)? {
                    wfs::os::rename(&assets, &backup)?;
                }
                match wfs::os::rename(&new, &assets) {
                    Err(e) if e.kind() == io::ErrorKind::NotFound => {} // none, or an earlier attempt installed them
                    other => other?,
                }
                // Commit the document only over exactly the staged figures (a lookup can be misreported).
                if !plan.figure_set.is_empty() {
                    let set = figure_set(&assets).map_err(|e| match e {
                        Error::Io(e) => e,
                        other => eio(other.to_string()),
                    })?;
                    if set != plan.figure_set {
                        return Err(wfs::errno_eio(format!("The figures installed at {} are not the staged ones", assets.shown())));
                    }
                }
            }
            wfs::os::rename(&doc, &dest)
        })();
        if let Err(exc) = installed {
            // A rename can succeed and still fail: if the document is gone from the stage, leave everything in
            // place; the replay checks and finishes it.
            let committed = wfs::exists(&doc).map(|present| !present).unwrap_or(true);
            if committed {
                return Err(exc.into());
            }
            if plan.figures && (wfs::plain_exists(&backup)? || !plan.had_assets) {
                if wfs::plain_exists(&assets)? && !wfs::plain_exists(&new)? {
                    wfs::os::rename(&assets, &new)?;
                }
                if wfs::plain_exists(&backup)? {
                    wfs::os::rename(&backup, &assets)?;
                }
            }
            return Err(Error::RenameFailed(
                format!("Cannot publish {}. Check the destination and retry. {exc}", row.md_path),
                exc,
            ));
        }
    } else {
        // A lost stage file during replacement must not bind the new original to the previous Markdown, which can
        // still occupy the same path. An earlier attempt may have renamed it into place: it must still be exactly
        // the staged document.
        wfs::os::metadata(&dest)?;
        if !row.md_sha256.is_empty() && staged_digest(&dest, is_zst(&dest))? != row.md_sha256 {
            return Err(Error::Io(wfs::errno_enoent("Missing staged Markdown", &doc)));
        }
        // The Markdown can be identical when only figures change, so the published figures must be the staged ones
        // too; otherwise the new row would describe figures that were lost with the stage.
        if plan.figures && !plan.figure_set.is_empty() && figure_set(&assets)? != plan.figure_set {
            return Err(Error::Io(wfs::errno_enoent("Missing staged figures", &stage.join(&assets_name))));
        }
    }
    if !is_zst(&dest) {
        let digest = wfs::file_hash(&dest)?;
        wfs::atomic_write(&plain_checksum(&dest, &row.md_path)?, Data::Bytes(digest.as_bytes()), "")?;
    }
    if let Some(old) = plan.old.as_ref().filter(|old| old.md_path != row.md_path) {
        let prior = wfs::contained(md, &old.md_path)?;
        // The old spelling's row goes only once the old file is confirmed gone; a misreported "not found" keeps the
        // plan journalled, and the next replay removes it.
        let mut doomed = Vec::new();
        if !is_zst(&prior) {
            doomed.push(plain_checksum(&prior, &old.md_path)?);
        }
        doomed.push(prior);
        for path in doomed {
            match wfs::os::remove_file(&path) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => wfs::confirmed_missing(&path, e)?,
                other => other?,
            }
        }
        rows.remove(&old.md_path);
    }
    rows.insert(row.md_path.clone(), row.clone());
    Ok(stage)
}

/// Add rolled-back plans' rows to `md/.unused-originals.json` before the journal stops naming them.
fn note_unused(md: &Path, rows: &[Row]) -> Result<()> {
    let path = md.join(UNUSED_ORIGINALS);
    let mut listed: Vec<serde_json::Value> = match wfs::os::read(&path) {
        Ok(bytes) => serde_json::from_slice(&bytes).map_err(|e| Error::Invalid(format!(
            "Cannot read {}. Check the file and retry. {e}",
            path.shown()
        )))?,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            wfs::confirmed_missing(&path, e)?;
            Vec::new()
        }
        Err(e) => return Err(e.into()),
    };
    for row in rows {
        let value = serde_json::to_value(row).expect("JSON of a row");
        if !listed.contains(&value) {
            listed.push(value);
        }
    }
    wfs::atomic_write(&path, Data::Bytes(&py_json(&listed)), "")
}

/// Remove the originals listed in `md/.unused-originals.json` that no row and no journalled plan uses, then the
/// list. Under the writer lock once the journal is settled.
fn sweep_unused(roots: &Roots, manifests: Option<&Manifests>, waiting: &[Plan]) -> Result<()> {
    let path = roots.md.join(UNUSED_ORIGINALS);
    let bytes = match wfs::os::read(&path) {
        Ok(b) => b,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            wfs::confirmed_missing(&path, e)?;
            return Ok(());
        }
        Err(e) => return Err(e.into()),
    };
    let rows: Vec<Row> = match serde_json::from_slice(&bytes) {
        Ok(rows) => rows,
        Err(e) => {
            eprintln!("Warning: Cannot read {}, so unused originals stay in raw/. Remove the file once checked. {e}",
                      path.shown());
            return Ok(());
        }
    };
    let mut referenced: BTreeSet<String> = match load_all_manifests(&roots.md, manifests) {
        Ok(all) => all.into_values().map(|m| m.raw_path).collect(),
        Err(error @ (Error::Invalid(_) | Error::PathLimit(_) | Error::Io(_))) => {
            eprintln!("Cannot verify all references, so unused originals stay in raw/. Check the manifests. {error}");
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    referenced.extend(waiting.iter().map(|p| p.row.raw_path.clone()));
    let mut kept = Vec::new();
    for row in rows {
        if row.raw_path.is_empty() || referenced.contains(&row.raw_path) {
            continue;
        }
        match remove_unpublished_raw(&roots.raw, &row) {
            Err(Error::Io(e)) => {
                eprintln!("Warning: Cannot remove the unused original {}. The next write retries. {e}", row.raw_path);
                kept.push(row);
            }
            other => other?,
        }
    }
    if kept.is_empty() {
        wfs::os::remove_file(&path)?;
        Ok(())
    } else {
        wfs::atomic_write(&path, Data::Bytes(&py_json(&kept)), "")
    }
}

/// The raw folder prefix of a row's own original: `category/vendor/tool/version-<sha12>/`.
fn own_raw_prefix(row: &Row) -> String {
    let sha12: String = row.raw_sha256.chars().take(12).collect();
    format!("{}/{}/{}/{}-{sha12}/", row.category, row.vendor, row.tool, row.version)
}

/// Delete the original of a plan that never published (nothing to archive: no row ever named it).
fn remove_unpublished_raw(raw: &Path, row: &Row) -> Result<()> {
    let rel = clean(raw_rel(&row.raw_path))?;
    if !rel.starts_with(&own_raw_prefix(row)) {
        return Ok(());
    }
    Ok(wfs::remove_file_confirmed(&wfs::contained(raw, &rel)?)?)
}

/// Remove an original that no row names any more (the archive holds its copy), then its empty folders.
pub fn retire_raw(raw: &Path, old: &Row) -> Result<()> {
    let rel = clean(raw_rel(&old.raw_path))?;
    let original = wfs::contained(raw, &rel)?;
    if !rel.starts_with(&own_raw_prefix(old)) {
        return Ok(()); // A legacy path can be shared across categories.
    }
    // A misreported "not found" keeps the journal, and replay retries.
    wfs::remove_file_confirmed(&original)?;
    let mut d = wfs::parent(&original);
    while d != raw {
        if wfs::os::remove_dir(&d).is_err() {
            break;
        }
        d = wfs::parent(&d);
    }
    Ok(())
}

fn stage_name(name: &str) -> bool {
    let Some(tail) = name.strip_prefix(".ingest-stage.") else { return false };
    (tail.len() == 8 && tail.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_'))
        || super::rows::is_hex(tail, 32)
}

/// Remove abandoned version-level stages whose lease is free (never one in `protected`). Under the writer lock,
/// after replay.
pub fn remove_stages(md: &Path, protected: &BTreeSet<PathBuf>) -> Result<usize> {
    fn subdirs(folder: &Path) -> Vec<(String, PathBuf)> {
        let Ok(entries) = wfs::os::read_dir(folder) else { return Vec::new() }; // os.walk skips unreadable folders
        let mut out: Vec<(String, PathBuf)> = entries
            .flatten()
            // The type comes with the listing: a stat for each document of a large version folder would cost every
            // add a round trip per document on a share. A link is no folder here.
            .filter(|e| e.file_type().is_ok_and(|t| t.is_dir()))
            .map(|e| (e.file_name().to_string_lossy().into_owned(), e.path()))
            .collect();
        out.sort();
        out
    }
    let mut removed = 0;
    let mut level = vec![md.to_path_buf()];
    for _ in 0..4 {
        level = level
            .iter()
            .flat_map(|f| subdirs(f))
            .filter(|(name, _)| !name.starts_with('.'))
            .map(|(_, path)| path)
            .collect();
    }
    for parent in level {
        for (name, stage) in subdirs(&parent) {
            if !stage_name(&name) || protected.contains(&stage) {
                continue;
            }
            let invalid = || Error::Invalid(format!(
                "Invalid stage owner in {}. Stop writers and check the stage before retrying.",
                stage.shown()
            ));
            // Creation and transfer to the journal both require the writer lock. Probe without creating files or
            // modifying the previous owner's data.
            let batch = stage.join(".batch");
            let leader = match wfs::os::read(wfs::contained(&stage, ".batch")?) {
                Ok(bytes) => {
                    let leader = String::from_utf8(bytes).map_err(|_| invalid())?;
                    let (prefix, owner) = leader.rsplit_once('/').unwrap_or(("", &leader));
                    let owner_ok = owner.strip_prefix(".ingest-stage.").is_some_and(|t| super::rows::is_hex(t, 32));
                    if !owner_ok || prefix.split('/').count() != 4 {
                        return Err(invalid());
                    }
                    clean(prefix)?;
                    leader
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    if wfs::maybe_present(&batch) {
                        continue; // a share misreported it: the owner can't be established, so keep the stage
                    }
                    let rel = stage.strip_prefix(md).unwrap_or(&stage);
                    rel.components().map(|c| c.as_os_str().to_string_lossy()).collect::<Vec<_>>().join("/")
                }
                Err(_) => continue,
            };
            let marker = wfs::contained(md, &format!("{leader}/.lock"))?;
            match Lock::probe(&marker) {
                Ok(Some(lease)) => drop(lease),
                Ok(None) => continue, // Busy: a live writer holds it.
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    if wfs::maybe_present(&marker) {
                        continue; // a share misreported the lock: a live writer may hold it
                    }
                    // Older stages and writers killed between mkdir and lock.
                }
                Err(_) => continue, // Ownership could not be established.
            }
            match fs::remove_dir_all(&stage) {
                Ok(()) => removed += 1,
                Err(e) if e.kind() == io::ErrorKind::NotFound => {} // The converter already discarded its failed stage.
                Err(e) => return Err(e.into()),
            }
        }
    }
    Ok(removed)
}

/// Lock, check the format, replay and remove abandoned stages (Python `recover_add`, run before an add).
pub fn recover_add(roots: &Roots) -> Result<()> {
    let _lock = Lock::writer(&roots.md)?;
    check_format(&roots.md)?;
    recover(roots, Recovery::default())?;
    remove_stages(&roots.md, &BTreeSet::new())?;
    Ok(())
}

fn temp_name(name: &str) -> bool {
    name.strip_prefix(".stage-").is_some_and(|t| super::rows::is_hex(t, 32))
}

/// Offline maintenance (Python `clean_stages`): replay, claim, remove abandoned stages, temporaries and empty
/// version folders. Returns how many it removed. Other hosts must also have stopped their writers.
pub fn clean_stages(roots: &Roots) -> Result<usize> {
    wfs::os::metadata(&roots.md)?;
    validate_roots(roots)?;
    if !roots.md.join(".docrag-format").is_file() {
        return Err(Error::Invalid("Choose an existing 0.4.0 store before cleaning stages.".into()));
    }
    let _lock = Lock::acquire(&roots.md.join(".ingest.lock"), Duration::ZERO)?;
    check_format(&roots.md)?;
    let mut protected = BTreeSet::new();
    recover(roots, Recovery { protected: Some(&mut protected), ..Recovery::default() })?;
    ownership(roots, true)?;
    let mut removed = remove_stages(&roots.md, &protected)?;
    for root in [&roots.md, &roots.raw, &roots.archive] {
        let pattern = if *root == roots.md { "md" } else if *root == roots.raw { "raw" } else { "" };
        let mut candidates = Vec::new();
        let mut stack = vec![(root.to_path_buf(), Vec::<String>::new())];
        while let Some((folder, parts)) = stack.pop() {
            let Ok(entries) = wfs::os::read_dir(&folder) else { continue };
            if !pattern.is_empty() && !parts.is_empty() && !parts.iter().any(|p| p.starts_with('.')) {
                let version_like = parts.len() < 4 || {
                    let v = &parts[3];
                    (v.starts_with('v') || v.starts_with('V'))
                        && (pattern == "md"
                            || v.rsplit_once('-').is_some_and(|(_, sha)| super::rows::is_hex(sha, 12)))
                };
                if version_like {
                    candidates.push(folder.clone());
                }
            }
            let mut dirs = Vec::new();
            for entry in entries.flatten() {
                let name = entry.file_name().to_string_lossy().into_owned();
                let path = entry.path();
                let Ok(meta) = fs::symlink_metadata(&path) else { continue };
                if meta.is_dir() {
                    if !name.starts_with('.') || name == ".docrag-index" || name == ".unmanifested" {
                        dirs.push((path, name));
                    }
                } else if temp_name(&name) && !meta.is_dir() {
                    let rel = path.strip_prefix(root).unwrap_or(&path);
                    let rel = rel.components().map(|c| c.as_os_str().to_string_lossy()).collect::<Vec<_>>().join("/");
                    let file = wfs::contained(root, &rel)?;
                    if cfg!(windows) {
                        wfs::set_mode(&file, 0o600)?;
                    }
                    wfs::os::remove_file(&file)?;
                    removed += 1;
                }
            }
            dirs.sort();
            for (path, name) in dirs.into_iter().rev() {
                let mut sub = parts.clone();
                sub.push(name);
                stack.push((path, sub));
            }
        }
        for folder in candidates.iter().rev() {
            if wfs::os::read_dir(folder)?.next().is_none() {
                wfs::os::remove_dir(folder)?;
                removed += 1;
            }
        }
    }
    Ok(removed)
}

/// The rows a store's journal would publish, for tests and diagnostics.
#[cfg(test)]
pub(crate) fn journalled(md: &Path) -> Vec<String> {
    journal::read_marked(md).unwrap().unwrap_or_default().into_iter().map(|(p, _)| p.row.md_path).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::writer::journal::encode;
    use crate::writer::rows::test_row;

    fn store() -> (tempfile::TempDir, Roots) {
        let tmp = tempfile::tempdir().unwrap();
        for r in ["md", "raw", "archive"] {
            fs::create_dir(tmp.path().join(r)).unwrap();
        }
        let roots = Roots::resolve(&tmp.path().join("md"), &tmp.path().join("raw"), &tmp.path().join("archive")).unwrap();
        check_format(&roots.md).unwrap();
        (tmp, roots)
    }

    /// A staged plan for `name` with Markdown `text`, its original installed under raw/.
    fn staged(roots: &Roots, name: &str, text: &[u8], original: &[u8]) -> Plan {
        let md_path = format!("docs/acme/widget/v1.0/{name}");
        let mut row = test_row(&md_path, 'a');
        row.raw_sha256 = wfs::sha256_hex(original);
        row.raw_path = format!("raw/docs/acme/widget/v1.0-{}/{name}.src", &row.raw_sha256[..12]);
        row.md_sha256 = wfs::sha256_hex(text);
        let stage = format!("docs/acme/widget/v1.0/.ingest-stage.{}", wfs::token_hex(16));
        fs::create_dir_all(roots.md.join(&stage)).unwrap();
        fs::write(roots.md.join(&stage).join(".doc"), text).unwrap();
        wfs::atomic_write(&roots.raw.join(&row.raw_path[4..]), Data::Bytes(original), &row.raw_sha256).unwrap();
        Plan { stage, row, old: None, figures: false, had_assets: false, figure_set: String::new() }
    }

    #[test]
    fn a_journal_is_replayed_and_removed() {
        let (_tmp, roots) = store();
        let plan = staged(&roots, "a.md", b"# A\n", b"A original");
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&plan))).unwrap();
        recover(&roots, Recovery::default()).unwrap();
        assert!(!roots.md.join(".pending.json").exists() && !roots.md.join(&plan.stage).exists());
        assert_eq!(fs::read(roots.md.join(&plan.row.md_path)).unwrap(), b"# A\n");
        let rows = read_manifest(&roots.md.join("docs/acme/widget/v1.0/manifest.tsv"), true).unwrap();
        assert_eq!(rows.values().collect::<Vec<_>>(), vec![&plan.row]);
        let checksum = plain_checksum(&roots.md.join(&plan.row.md_path), &plan.row.md_path).unwrap();
        assert_eq!(fs::read_to_string(checksum).unwrap(), plan.row.md_sha256);
        assert!(roots.raw.join(".docrag-owner").exists(), "replay claims the store");
        assert_eq!(fs::read(roots.md.join(".publication")).unwrap().len(), 32);
    }

    #[test]
    fn a_new_latest_version_clears_the_older_flag() {
        let (_tmp, roots) = store();
        let first = staged(&roots, "a.md", b"# A\n", b"one");
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&first))).unwrap();
        recover(&roots, Recovery::default()).unwrap();
        let mut second = staged(&roots, "a.md", b"# A2\n", b"two");
        fs::remove_dir_all(roots.md.join(&second.stage)).unwrap();
        second.stage = second.stage.replace("v1.0", "v2.0");
        second.row.md_path = second.row.md_path.replace("v1.0", "v2.0");
        second.row.version = "v2.0".into();
        fs::create_dir_all(roots.md.join(&second.stage)).unwrap();
        fs::write(roots.md.join(&second.stage).join(".doc"), b"# A2\n").unwrap();
        second.row.raw_path = second.row.raw_path.replace("v1.0-", "v2.0-");
        wfs::atomic_write(&roots.raw.join(&second.row.raw_path[4..]), Data::Bytes(b"two"), &second.row.raw_sha256).unwrap();
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&second))).unwrap();
        recover(&roots, Recovery::default()).unwrap();
        let v1 = read_manifest(&roots.md.join("docs/acme/widget/v1.0/manifest.tsv"), true).unwrap();
        assert!(!v1.values().next().unwrap().is_latest);
        let v2 = read_manifest(&roots.md.join("docs/acme/widget/v2.0/manifest.tsv"), true).unwrap();
        assert!(v2.values().next().unwrap().is_latest);
    }

    #[test]
    fn a_damaged_original_or_journal_is_refused() {
        let (_tmp, roots) = store();
        let plan = staged(&roots, "a.md", b"# A\n", b"A original");
        fs::write(roots.md.join(".pending.json"), b"{broken").unwrap();
        assert_eq!(recover(&roots, Recovery::default()).unwrap_err().to_string(), journal::INVALID_JOURNAL);
        let original = roots.raw.join(&plan.row.raw_path[4..]);
        wfs::set_mode(&original, 0o600).unwrap();
        fs::write(&original, b"changed").unwrap();
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&plan))).unwrap();
        let err = recover(&roots, Recovery::default()).unwrap_err().to_string();
        assert!(err.starts_with("Interrupted ingest."), "{err}");
        assert!(roots.md.join(".pending.json").exists(), "the journal stays for the operator");
    }

    #[test]
    fn a_lost_stage_keeps_the_plan_journalled() {
        let (_tmp, roots) = store();
        let plan = staged(&roots, "a.md", b"# A\n", b"A original");
        fs::remove_dir_all(roots.md.join(&plan.stage)).unwrap();
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&plan))).unwrap();
        let err = recover(&roots, Recovery::default()).unwrap_err().to_string();
        assert!(err.starts_with("Publication remains journalled."), "{err}");
        assert_eq!(journalled(&roots.md), vec![plan.row.md_path.clone()]);
        let mut protected = BTreeSet::new();
        recover(&roots, Recovery { protected: Some(&mut protected), ..Default::default() }).unwrap();
        assert_eq!(protected, BTreeSet::from([roots.md.join(&plan.stage)]));
    }

    #[test]
    fn a_damaged_stage_is_dropped_only_when_nothing_of_it_was_published() {
        let (_tmp, roots) = store();
        // A power cut before docrag 0.5.1 synced its stages: the journal names a document that is empty now.
        let good = staged(&roots, "good.md", b"# Good\n", b"good original");
        let bad = staged(&roots, "bad.md", b"# Bad\n", b"bad original");
        fs::write(roots.md.join(&bad.stage).join(".doc"), b"").unwrap();
        fs::write(roots.md.join(".pending.json"), encode(&[bad.clone(), good.clone()])).unwrap();
        recover(&roots, Recovery::default()).unwrap();
        assert!(!roots.md.join(".pending.json").exists() && !roots.md.join(&bad.stage).exists());
        let rows = read_manifest(&roots.md.join("docs/acme/widget/v1.0/manifest.tsv"), true).unwrap();
        assert_eq!(rows.values().collect::<Vec<_>>(), vec![&good.row]);
        assert!(!roots.md.join(&bad.row.md_path).exists());
        assert_eq!(fs::read(roots.raw.join(&bad.row.raw_path[4..])).unwrap(), b"bad original", "kept for adding it again");

        // Old figures moved aside: the plan is partly in place, so it waits for the operator.
        let mut part = staged(&roots, "part.md", b"# Part\n", b"part original");
        part.figures = true;
        fs::create_dir(roots.md.join(&part.stage).join(".old-assets")).unwrap();
        fs::write(roots.md.join(&part.stage).join(".doc"), b"").unwrap();
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&part))).unwrap();
        assert!(recover(&roots, Recovery::default()).unwrap_err().to_string().starts_with("Publication remains journalled."));
        assert_eq!(journalled(&roots.md), [part.row.md_path]);
    }

    #[test]
    fn staged_digests_need_exactly_one_complete_frame() {
        let tmp = tempfile::tempdir().unwrap();
        let text = "line\n".repeat(50_000);
        let frame = zstd::encode_all(text.as_bytes(), 3).unwrap();
        let doc = tmp.path().join("d.zst");
        fs::write(&doc, &frame).unwrap();
        assert_eq!(staged_digest(&doc, true).unwrap(), wfs::sha256_hex(text.as_bytes()));
        fs::write(&doc, &frame[..frame.len() - 3]).unwrap();
        assert_eq!(staged_digest(&doc, true).unwrap(), "");
        fs::write(&doc, [&frame[..], &frame[..]].concat()).unwrap();
        assert_eq!(staged_digest(&doc, true).unwrap(), "");
        fs::write(&doc, b"plain").unwrap();
        assert_eq!(staged_digest(&doc, true).unwrap(), "");
        assert_eq!(staged_digest(&doc, false).unwrap(), wfs::sha256_hex(b"plain"));
        assert_eq!(figure_set(&tmp.path().join("none")).unwrap(), wfs::sha256_hex(b""));
        assert_eq!(assets_stem("sub/x.md.zst"), "x");
        assert_eq!(assets_stem("x.csv.zst"), "x.csv");
    }

    #[test]
    fn only_abandoned_stages_are_removed() {
        let (_tmp, roots) = store();
        let version = roots.md.join("docs/acme/widget/v1.0");
        let free = version.join(format!(".ingest-stage.{}", wfs::token_hex(16)));
        let held = version.join(format!(".ingest-stage.{}", wfs::token_hex(16)));
        let other = version.join(".not-a-stage");
        for d in [&free, &held, &other] {
            fs::create_dir_all(d).unwrap();
        }
        fs::write(held.join(".lock"), b"").unwrap();
        let lease = Lock::probe(&held.join(".lock")).unwrap().unwrap();
        let removed = remove_stages(&roots.md, &BTreeSet::new()).unwrap();
        assert_eq!(removed, 1);
        assert!(!free.exists() && held.exists() && other.exists());
        drop(lease);
        fs::write(free.parent().unwrap().join("x"), b"").unwrap();
        fs::create_dir_all(&free).unwrap();
        fs::write(free.join(".batch"), b"../../escape").unwrap();
        assert!(remove_stages(&roots.md, &BTreeSet::new()).unwrap_err().to_string().starts_with("Invalid stage owner"));
    }

    #[test]
    fn a_document_that_cannot_be_renamed_in_is_rolled_back() {
        let (_tmp, roots) = store();
        let plan = staged(&roots, "a.md", b"# A\n", b"A original");
        let original = roots.raw.join(&plan.row.raw_path[4..]);
        // The original goes through commit as a prepared temporary, as the publish stream hands it over.
        let tmp = wfs::prepare_write(&original, Data::File(&original), &plan.row.raw_sha256).unwrap();
        fs::remove_file(&original).unwrap_or_else(|_| {
            wfs::set_mode(&original, 0o600).unwrap();
            fs::remove_file(&original).unwrap()
        });
        fs::create_dir_all(roots.md.join(&plan.row.md_path).join("occupied")).unwrap();
        let mut originals = vec![(tmp, original.clone())];
        let err = journal::commit(&roots, std::slice::from_ref(&plan), &mut originals, None, None).unwrap_err();
        assert!(matches!(err, Error::RenameFailed(..)), "{err}");
        assert!(err.to_string().starts_with("Cannot publish docs/acme/widget/v1.0/a.md. Check the destination and retry."));
        assert!(!roots.md.join(".pending.json").exists() && !roots.md.join(&plan.stage).exists());
        assert!(!original.exists(), "the unpublished original is swept");
        assert!(!roots.md.join(UNUSED_ORIGINALS).exists());
        assert!(read_manifest(&roots.md.join("docs/acme/widget/v1.0/manifest.tsv"), true).unwrap().is_empty());
    }

    #[test]
    fn an_impossible_name_is_dropped_from_the_journal() {
        let (_tmp, roots) = store();
        let mut plan = staged(&roots, "a.md", b"# A\n", b"A original");
        plan.row.md_path = format!("docs/acme/widget/v1.0/{}.md", "n".repeat(300));
        let original = roots.raw.join(&plan.row.raw_path[4..]);
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&plan))).unwrap();
        recover(&roots, Recovery::default()).unwrap();
        assert!(!roots.md.join(".pending.json").exists());
        assert!(!original.exists() && !roots.md.join(UNUSED_ORIGINALS).exists());
        // As in Python, the dropped plan's stage is left to the abandoned-stage cleanup.
        assert_eq!(remove_stages(&roots.md, &BTreeSet::new()).unwrap(), 1);
    }

    #[test]
    fn a_plan_without_a_stage_rolls_back_only_when_the_old_text_proves_it() {
        let (_tmp, roots) = store();
        let first = staged(&roots, "a.md", b"# old\n", b"old original");
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&first))).unwrap();
        recover(&roots, Recovery::default()).unwrap();
        let mut second = staged(&roots, "a.md", b"# new\n", b"new original");
        second.old = Some(first.row.clone());
        fs::remove_dir_all(roots.md.join(&second.stage)).unwrap();
        fs::write(roots.md.join(".pending.json"), encode(std::slice::from_ref(&second))).unwrap();
        recover(&roots, Recovery::default()).unwrap();
        // The destination still holds the old, different text: nothing was published, so the plan is dropped.
        assert!(!roots.md.join(".pending.json").exists());
        let rows = read_manifest(&roots.md.join("docs/acme/widget/v1.0/manifest.tsv"), true).unwrap();
        assert_eq!(rows.values().collect::<Vec<_>>(), vec![&first.row]);
        assert!(!roots.raw.join(&second.row.raw_path[4..]).exists());
        assert!(roots.raw.join(&first.row.raw_path[4..]).exists());
    }

    #[test]
    fn only_names_the_filesystem_can_never_take_are_permanent() {
        // Python `_permanent_path_error`: too long, an illegal byte sequence or an invalid name (Windows reports the
        // last two as ERROR_INVALID_NAME or ERROR_INVALID_PARAMETER, which Python maps to EINVAL).
        #[cfg(unix)]
        let (permanent_codes, transient) = ([libc::ENAMETOOLONG, libc::EILSEQ, libc::EINVAL], [libc::EIO, libc::ENOENT, libc::EACCES, libc::ENOSPC]);
        #[cfg(windows)]
        let (permanent_codes, transient) = ([123, 87], [2, 3, 5, 112]);
        for code in permanent_codes {
            assert!(permanent(&Error::Io(io::Error::from_raw_os_error(code))), "{code}");
            assert!(permanent(&Error::RenameFailed("Cannot publish x.md.".into(), io::Error::from_raw_os_error(code))));
            // An error that names its file keeps its code.
            let named = wfs::py_errno(io::ErrorKind::InvalidInput, code, "bad name", Some(Path::new("x")));
            assert!(permanent(&Error::Io(named)), "{code}");
        }
        for code in transient {
            assert!(!permanent(&Error::Io(io::Error::from_raw_os_error(code))), "{code}");
        }
        assert!(permanent(&Error::PathLimit("Destination name exceeds the filesystem limit of 255.".into())));
        assert!(!permanent(&Error::Io(eio("interrupted"))));
        assert!(!permanent(&Error::Invalid("Invalid pending stage.".into())));
    }
}
