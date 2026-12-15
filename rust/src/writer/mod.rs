//! The Rust writer: the same store, journal and locks as the Python writer (`src/docrag_ingest/store.py`), behind
//! the unchanged `docs/STORE_FORMAT.md`. Both writers may run against one store: they exclude each other through
//! the same lock files and finish each other's journalled publications.
//!
//! Core (this stream): locks, the format marker, root checks, ownership, the `.pending.json` journal and its
//! replay, stage cleanup and `init`. Every path given to these functions is already resolved (see `Roots`).

pub mod fs;
pub mod convert;
pub mod init;
pub mod journal;
pub mod lock;
pub mod ownership;
pub mod plan;
pub mod publish;
pub mod recover;
pub mod rows;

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
            Error::Io(e) => write!(f, "{e}"),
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
    todo!("{}", md.display())
}

/// Refuse roots that overlap (one inside another).
pub fn separate_roots(roots: &Roots) -> Result<()> {
    todo!("{roots:?}")
}

/// `separate_roots`, then an unclaimed ownership check.
pub fn validate_roots(roots: &Roots) -> Result<()> {
    todo!("{roots:?}")
}
