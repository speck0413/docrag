//! Replay of `md/.pending.json` (Python `recover` and `_apply_plan`), and stage cleanup.

use super::journal::Plan;
use super::rows::{Manifests, Row};
use super::{Result, Roots};
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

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

/// Replay the journal, if any, under the writer lock. Retains every stage until all manifests are durable.
pub fn recover(roots: &Roots, r: Recovery) -> Result<()> {
    todo!("{roots:?} {}", r.archive_verified)
}

/// One digest for the figures in a folder (names and bytes); an absent folder is the empty set.
pub fn figure_set(folder: &Path) -> Result<String> {
    todo!("{}", folder.display())
}

/// sha256 of a staged document's text, as `md_sha256` records it ("" when a compressed stage is not exactly one
/// complete zstd frame).
pub fn staged_digest(doc: &Path, compressed: bool) -> Result<String> {
    todo!("{} {compressed}", doc.display())
}

/// `<name>.plain-<sha256 of md_path>.sha256` beside an uncompressed document.
pub fn plain_checksum(path: &Path, md_path: &str) -> PathBuf {
    todo!("{} {md_path}", path.display())
}

/// The figure folder stem of a Markdown name (`a.md.zst` -> `a`).
pub fn assets_stem(md_name: &str) -> String {
    todo!("{md_name}")
}

/// Remove an original that no row names any more (the archive holds its copy).
pub fn retire_raw(raw: &Path, old: &Row) -> Result<()> {
    todo!("{} {old:?}", raw.display())
}

/// Remove abandoned version-level stages whose lease is free (never one in `protected`). Under the writer lock,
/// after replay.
pub fn remove_stages(md: &Path, protected: &BTreeSet<PathBuf>) -> Result<usize> {
    todo!("{} {}", md.display(), protected.len())
}

/// Lock, check the format, replay and remove abandoned stages (Python `recover_add`, run before an add).
pub fn recover_add(roots: &Roots) -> Result<()> {
    todo!("{roots:?}")
}

/// Offline maintenance (Python `clean_stages`): replay, claim, remove abandoned stages, temporaries and empty
/// version folders. Returns how many it removed.
pub fn clean_stages(roots: &Roots) -> Result<usize> {
    todo!("{roots:?}")
}
