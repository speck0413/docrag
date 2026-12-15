//! `md/.pending.json`: the publication journal (docs/STORE_FORMAT.md). A publication installs its originals,
//! writes the journal (one plan per document), then replays it (`recover`). Any writer, Python or Rust, finishes a
//! journal it finds before writing anything else.
//!
//! The timeout-cleanup contract (AGENTS.md): when `DOCRAG_WRITER_TMP` is set, a writer records the stage it is
//! about to create in `$DOCRAG_WRITER_TMP/stage` (`StageRegistration`) and withdraws it before the plan is
//! journalled, so `docrag` may delete only an unpublished stage after a timed-out writer exits.

use super::rows::{Manifests, Row};
use super::{Result, Roots};
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;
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

/// Check a plan's fields the way the Python replay does (Python `_validate_plan`).
pub fn validate_plan(plan: &Plan) -> Result<()> {
    todo!("{plan:?}")
}

/// The journal's plans: `Ok(None)` when it is confirmed absent; an error for a damaged journal.
pub fn read(md: &Path) -> Result<Option<Vec<Plan>>> {
    todo!("{}", md.display())
}

/// The journal bytes for `plans` (a JSON list, as Python writes a batch).
pub fn encode(plans: &[Plan]) -> Vec<u8> {
    todo!("{}", plans.len())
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
    todo!("{roots:?} {} {} {} {}", plans.len(), originals.len(), manifests.is_some(), confirmed.is_some())
}

/// A stage recorded in `$DOCRAG_WRITER_TMP/stage` while it is in conversion. Create it before the stage folder,
/// `withdraw` it before journalling; dropping it withdraws it too.
pub struct StageRegistration {
    file: Option<PathBuf>,
}

impl StageRegistration {
    /// Record `stage` (relative to md) when `DOCRAG_WRITER_TMP` is set; a no-op otherwise.
    pub fn register(stage: &str) -> Result<StageRegistration> {
        todo!("{stage}")
    }

    pub fn withdraw(&mut self) -> Result<()> {
        todo!("{:?}", self.file)
    }
}
