//! Manifest rows as the writer reads and writes them (`manifest.tsv` per version folder), byte for byte as the
//! Python writer does.

use super::Result;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

pub const MANIFEST_COLS: [&str; 15] = [
    "md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version", "is_latest", "priority",
    "docling_version", "source_url", "source_version", "title", "headings", "md_sha256",
];

/// One manifest row (Python `Meta`). Serialised with Python's field names and order: the journal stores rows
/// as JSON objects that both writers read.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Row {
    pub md_path: String,
    #[serde(default)]
    pub raw_path: String,
    #[serde(default)]
    pub raw_sha256: String,
    #[serde(default = "default_category")]
    pub category: String,
    #[serde(default = "default_general")]
    pub vendor: String,
    #[serde(default = "default_general")]
    pub tool: String,
    #[serde(default = "default_version")]
    pub version: String,
    #[serde(default = "default_true")]
    pub is_latest: bool,
    #[serde(default = "default_priority")]
    pub priority: f64,
    #[serde(default)]
    pub docling_version: String,
    #[serde(default)]
    pub source_url: String,
    #[serde(default)]
    pub source_version: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub headings: String,
    #[serde(default)]
    pub md_sha256: String,
}

fn default_category() -> String {
    "docs".into()
}
fn default_general() -> String {
    "general".into()
}
fn default_version() -> String {
    "v1.0".into()
}
fn default_true() -> bool {
    true
}
fn default_priority() -> f64 {
    1.0
}

impl Row {
    /// A row with Python's defaults.
    pub fn new(md_path: &str) -> Row {
        todo!("{md_path}")
    }
}

/// The rows of one version folder, by `md_path` (sorted as the manifest is written).
pub type Rows = BTreeMap<String, Row>;
/// Version folder (absolute, under the resolved md root) to its rows: the snapshot a publication writes over.
pub type Manifests = BTreeMap<PathBuf, Rows>;

pub fn priority_of(category: &str) -> f64 {
    todo!("{category}")
}

/// Identity of a document across versions: category, vendor, tool and the path below the version folder.
pub fn doc_key(m: &Row) -> String {
    todo!("{m:?}")
}

/// Python `parse_manifest` (including the v0.3.0 layout with unescaped tabs).
pub fn parse_manifest(text: &str) -> Vec<Row> {
    todo!("{text}")
}

/// The manifest text for `rows` (`legacy`: without the md_sha256 column).
pub fn manifest_text(rows: &Rows, legacy: bool) -> String {
    todo!("{} {legacy}", rows.len())
}

/// Read and validate one manifest. With `confirm` (recovery), a missing manifest is accepted only when a
/// listing agrees.
pub fn read_manifest(path: &Path, confirm: bool) -> Result<Rows> {
    todo!("{} {confirm}", path.display())
}

/// Atomically replace `folder/manifest.tsv`.
pub fn write_manifest(folder: &Path, rows: &Rows) -> Result<()> {
    todo!("{} {}", folder.display(), rows.len())
}

/// The version folders of a tool, every answer confirmed.
pub fn version_folders(tool: &Path) -> Result<Vec<PathBuf>> {
    todo!("{}", tool.display())
}

/// Every version manifest of a tool, read with confirmation (the snapshot a publication writes over).
pub fn tool_manifests(tool: &Path) -> Result<Manifests> {
    todo!("{}", tool.display())
}

/// Every row in the store (`depth` 4 below md), taking folders found in `cached` from there.
pub fn load_all_manifests(md: &Path, cached: Option<&Manifests>) -> Result<BTreeMap<String, Row>> {
    todo!("{} {}", md.display(), cached.is_some())
}
