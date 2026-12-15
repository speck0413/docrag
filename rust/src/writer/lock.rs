//! Persistent, OS-released lock files, compatible with the Python writer's `Lock`: `flock(LOCK_EX)` on Unix and a
//! one-byte `LockFileEx` region at offset 0 on Windows (what `msvcrt.locking(LK_NBLCK, 1)` takes). The file is
//! never deleted; the lock goes with the process.

use super::Result;
use std::fs::File;
use std::path::Path;
use std::time::Duration;

/// How long a writer waits for another writer (Python `Lock(wait_s=600)`).
pub const WRITER_WAIT: Duration = Duration::from_secs(600);

/// A held lock. Dropping it releases the lock.
pub struct Lock {
    file: File,
}

impl Lock {
    /// Open (creating it and its parent folders) and lock `path`, waiting up to `wait`. Records
    /// ` host=<name> pid=<pid> time=<seconds>` in the file, as Python does.
    pub fn acquire(path: &Path, wait: Duration) -> Result<Lock> {
        todo!("{} {wait:?}", path.display())
    }

    /// `md/.ingest.lock`, the writer lock that serialises every store mutation.
    pub fn writer(md: &Path) -> Result<Lock> {
        Lock::acquire(&md.join(".ingest.lock"), WRITER_WAIT)
    }

    /// Lock an existing file without creating it or writing to it (a stage's `.lock` lease). `Ok(None)` when
    /// another process holds it.
    pub fn probe(path: &Path) -> std::io::Result<Option<Lock>> {
        todo!("{}", path.display())
    }

    pub fn file(&self) -> &File {
        &self.file
    }
}
