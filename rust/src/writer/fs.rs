//! Filesystem helpers shared by the writer: confirmed lookups (a share can misreport one "not found"), path
//! containment, filesystem name limits, and atomic writes through `.stage-<hex>` temporaries.

use super::{Error, Result};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};

/// Bytes to write, or a file to copy them from.
pub enum Data<'a> {
    Bytes(&'a [u8]),
    File(&'a Path),
}

/// Python's non-strict `Path.resolve()`: absolute, links followed as far as the path exists, the rest kept.
pub fn resolve(path: &Path) -> Result<PathBuf> {
    todo!("{}", path.display())
}

/// `root/rel`, refused when a link leads it anywhere else.
pub fn contained(root: &Path, rel: &str) -> Result<PathBuf> {
    todo!("{} {rel}", root.display())
}

/// Check each component of `rel` below `root` against the filesystem's name and path limits before anything
/// probes or creates it.
pub fn check_names(root: &Path, rel: &str) -> Result<()> {
    todo!("{} {rel}", root.display())
}

/// Accept a "not found" for `path` only when a listing of its parent agrees; otherwise an error, so recovery
/// keeps everything journalled.
pub fn confirmed_missing(path: &Path, err: io::Error) -> Result<()> {
    todo!("{} {err}", path.display())
}

/// After a "not found": whether the file may exist anyway (its folder lists it, or cannot be listed).
pub fn maybe_present(path: &Path) -> bool {
    todo!("{}", path.display())
}

/// `stat` that never trusts a lone "not found": `None` only when a listing agrees (or for a dangling link).
pub fn lookup(path: &Path) -> Result<Option<fs::Metadata>> {
    todo!("{}", path.display())
}

pub fn exists(path: &Path) -> Result<bool> {
    Ok(lookup(path)?.is_some())
}

pub fn is_dir(path: &Path) -> Result<bool> {
    Ok(lookup(path)?.is_some_and(|m| m.is_dir()))
}

pub fn is_file(path: &Path) -> Result<bool> {
    Ok(lookup(path)?.is_some_and(|m| m.is_file()))
}

/// Whether the journal is confirmed gone; any doubt keeps the stages it may need.
pub fn journal_absent(pending: &Path) -> bool {
    todo!("{}", pending.display())
}

/// sha256 of a file, lowercase hex.
pub fn file_hash(path: &Path) -> io::Result<String> {
    todo!("{}", path.display())
}

/// `n` random bytes as lowercase hex (Python `secrets.token_hex(n)`).
pub fn token_hex(n: usize) -> String {
    todo!("{n}")
}

/// Check an atomic write of `path` and return its same-folder temporary path.
pub fn check_write(path: &Path) -> Result<PathBuf> {
    todo!("{}", path.display())
}

/// Write `data` to a new temporary beside `path`, synced. With `digest` (an original), the copy is verified
/// against it and made read-only. The caller renames or discards the temporary.
pub fn prepare_write(path: &Path, data: Data, digest: &str) -> Result<PathBuf> {
    todo!("{} {digest} {}", path.display(), matches!(data, Data::Bytes(_)))
}

/// Remove a temporary from `prepare_write` if it is still there.
pub fn discard_write(tmp: &Path) -> io::Result<()> {
    todo!("{}", tmp.display())
}

/// Rename a prepared original into place, keeping it read-only.
pub fn publish_original(tmp: &Path, path: &Path) -> io::Result<()> {
    todo!("{} {}", tmp.display(), path.display())
}

/// Replace `path` with `data` atomically (with `digest`: an original, verified and read-only).
pub fn atomic_write(path: &Path, data: Data, digest: &str) -> Result<()> {
    todo!("{} {digest} {}", path.display(), matches!(data, Data::Bytes(_)))
}

/// Remove a file, accepting "not found" only when confirmed. On Windows a read-only file is made writable first.
pub fn remove_file_confirmed(path: &Path) -> Result<()> {
    todo!("{}", path.display())
}

#[allow(dead_code)]
fn _unused(_: File, _: OpenOptions, _: &mut dyn Read, _: &mut dyn Write, _: Component, _: Error) {}
