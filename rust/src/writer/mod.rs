//! The writer: the same store, journal and locks as docrag 0.4's Python writer (its `store.py`), behind the
//! unchanged `docs/STORE_FORMAT.md`, so docrag continues a store 0.4 wrote, finishing its journalled publications
//! and honouring the same lock files.
//!
//! Core (this stream): locks, the format marker, root checks, ownership, the `.pending.json` journal and its
//! replay, stage cleanup and `init`. Every path given to these functions is already resolved (see `Roots`).

pub mod fs;
pub mod cli;
pub mod convert;
pub mod figtext;
pub mod init;
pub mod journal;
pub mod lock;
pub mod mdimages;
pub mod ownership;
pub mod pillow;
pub mod plan;
pub mod publish;
pub mod recover;
pub mod rows;
pub mod stop;
pub mod unpack;

use crate::writer::fs::Shown;
use std::fmt;
use std::io;
use std::path::{Path, PathBuf};

/// What a writer step can fail with. The variants mirror the Python exceptions the replay distinguishes.
#[derive(Debug)]
pub enum Error {
    /// A refusal or a damaged store (Python `ValueError`). The text is the whole message.
    Invalid(String),
    /// A name or path longer than the filesystem allows (Python `_PathLimit`, a permanent error).
    PathLimit(String),
    /// The same version exists with different content (exit code 3).
    Exists(String),
    /// A staged document could not be renamed in, and its figures were rolled back (Python `_RenameFailed`).
    RenameFailed(String, io::Error),
    /// A filesystem error (Python `OSError`).
    Io(io::Error),
}

pub type Result<T> = std::result::Result<T, Error>;

impl From<io::Error> for Error {
    fn from(e: io::Error) -> Self {
        Error::Io(e)
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Invalid(m) | Error::PathLimit(m) | Error::Exists(m) | Error::RenameFailed(m, _) => f.write_str(m),
            // As Python prints an OSError: `[Errno 2] No such file or directory: '<path>'`.
            Error::Io(e) => f.write_str(&fs::py_os_error(e, None)),
        }
    }
}

pub fn invalid<T>(msg: impl Into<String>) -> Result<T> {
    Err(Error::Invalid(msg.into()))
}

/// The three roots of a store, resolved (links followed, absolute) as Python's `Path.resolve()` gives them.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Roots {
    pub md: PathBuf,
    pub raw: PathBuf,
    pub archive: PathBuf,
}

impl Roots {
    /// Resolve the three paths as given (missing trailing parts are kept, as in Python's non-strict resolve).
    pub fn resolve(md: &Path, raw: &Path, archive: &Path) -> Result<Roots> {
        Ok(Roots { md: fs::resolve(md)?, raw: fs::resolve(raw)?, archive: fs::resolve(archive)? })
    }
}

/// Content of `md/.docrag-format`.
pub const FORMAT: &[u8] = b"0.4.0\n";

/// Write the format marker on a new store, or refuse a store of another format. Call under the writer lock
/// before any store mutation.
pub fn check_format(md: &Path) -> Result<()> {
    let marker = fs::contained(md, ".docrag-format")?;
    match fs::os::read(&marker) {
        Ok(version) if version == FORMAT => Ok(()),
        Ok(_) => invalid("Unknown store format. Use a writer matching this store."),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            fs::confirmed_missing(&marker, e)?; // never write the marker over one a share misreported
            fs::atomic_write(&marker, fs::Data::Bytes(FORMAT), "")
        }
        Err(e) => Err(e.into()),
    }
}

/// Refuse roots that overlap (one inside another).
pub fn separate_roots(roots: &Roots) -> Result<()> {
    let all = [fs::resolve(&roots.md)?, fs::resolve(&roots.raw)?, fs::resolve(&roots.archive)?];
    for (i, root) in all.iter().enumerate() {
        for other in &all[..i] {
            if root.starts_with(other) || other.starts_with(root) {
                return invalid(format!(
                    "Store roots overlap at {} and {}. Choose separate Markdown, raw and archive folders.",
                    root.shown(),
                    other.shown()
                ));
            }
        }
    }
    Ok(())
}

/// `separate_roots`, then an unclaimed ownership check.
pub fn validate_roots(roots: &Roots) -> Result<()> {
    separate_roots(roots)?;
    ownership::ownership(&Roots::resolve(&roots.md, &roots.raw, &roots.archive)?, false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_format_marker_is_written_once_and_checked() {
        let tmp = tempfile::tempdir().unwrap();
        check_format(tmp.path()).unwrap();
        assert_eq!(std::fs::read(tmp.path().join(".docrag-format")).unwrap(), FORMAT);
        check_format(tmp.path()).unwrap();
        std::fs::write(tmp.path().join(".docrag-format"), b"0.9.0\n").unwrap();
        assert_eq!(check_format(tmp.path()).unwrap_err().to_string(), "Unknown store format. Use a writer matching this store.");
    }

    #[test]
    fn overlapping_roots_are_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let t = tmp.path();
        let ok = Roots::resolve(&t.join("md"), &t.join("raw"), &t.join("archive")).unwrap();
        separate_roots(&ok).unwrap();
        let nested = Roots::resolve(&t.join("md"), &t.join("md/raw"), &t.join("archive")).unwrap();
        assert!(separate_roots(&nested).unwrap_err().to_string().starts_with("Store roots overlap at"));
        let same = Roots::resolve(&t.join("md"), &t.join("raw"), &t.join("raw")).unwrap();
        assert!(separate_roots(&same).is_err());
    }
}
