//! `init`: create an empty store or confirm an existing one (Python `init_store`), and the hidden
//! `docrag writer-store` command that exposes the core to tests and operators.

use super::Result;
use std::path::Path;

/// Create an empty store, or confirm an existing one, so a server can start before the first document. The three
/// paths are checked as given, before any link is followed or any file is opened for writing. Returns the
/// resolved md root.
pub fn init_store(md: &Path, raw: &Path, archive: &Path) -> Result<std::path::PathBuf> {
    todo!("{} {} {}", md.display(), raw.display(), archive.display())
}
