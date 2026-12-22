//! Persistent, OS-released lock files, the same as docrag 0.4's `Lock`: `flock(LOCK_EX)` on Unix and a
//! one-byte `LockFileEx` region at offset 0 on Windows (what `msvcrt.locking(LK_NBLCK, 1)` takes). The file is
//! never deleted; the lock goes with the process.

use crate::writer::fs::Shown;
use super::{fs as wfs, Error, Result};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::Path;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// How long a writer waits for another writer (Python `Lock(wait_s=600)`).
pub const WRITER_WAIT: Duration = Duration::from_secs(600);

/// A held lock. Dropping it releases the lock.
#[derive(Debug)]
pub struct Lock {
    _held: File, // closing it releases the lock
}

#[cfg(unix)]
fn try_lock(file: &File) -> io::Result<()> {
    use std::os::unix::io::AsRawFd;
    #[cfg(test)]
    if let Some(code) = tests::FAULT.with(std::cell::Cell::take) {
        return Err(io::Error::from_raw_os_error(code));
    }
    // SAFETY: a valid open descriptor.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

#[cfg(windows)]
fn try_lock(file: &File) -> io::Result<()> {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Storage::FileSystem::{LockFileEx, LOCKFILE_EXCLUSIVE_LOCK, LOCKFILE_FAIL_IMMEDIATELY};
    use windows_sys::Win32::System::IO::OVERLAPPED;
    // SAFETY: a zeroed OVERLAPPED is offset 0; one byte, as msvcrt.locking takes it.
    let mut overlapped: OVERLAPPED = unsafe { std::mem::zeroed() };
    let ok = unsafe {
        LockFileEx(file.as_raw_handle() as _, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, &mut overlapped)
    };
    if ok != 0 { Ok(()) } else { Err(io::Error::last_os_error()) }
}

/// Whether `e` says that another handle holds the lock (or that a signal cut the call short), so waiting can help.
/// Some network filesystems report a held lock as "permission denied". Any other error (say, a filesystem without
/// file locks) will not go away.
fn busy(e: &io::Error) -> bool {
    #[cfg(unix)]
    let codes = [libc::EWOULDBLOCK, libc::EAGAIN, libc::EACCES, libc::EINTR];
    #[cfg(windows)]
    let codes = [33, 997]; // ERROR_LOCK_VIOLATION, ERROR_IO_PENDING
    e.raw_os_error().is_some_and(|code| codes.contains(&code))
}

/// Whether `e` is Windows refusing a read of a byte range another handle has locked (ERROR_LOCK_VIOLATION): the
/// lock byte of a lock file some writer holds. Never true on Unix, where `flock` does not block reads.
pub fn held_elsewhere(e: &io::Error) -> bool {
    cfg!(windows) && e.raw_os_error() == Some(33)
}

/// A lock file's owner text, from byte 1 on when another writer holds byte 0 (as Python's busy message reads it),
/// and whether that byte was skipped.
pub fn read_text(path: &Path) -> io::Result<(Vec<u8>, bool)> {
    match fs::read(path) {
        Ok(text) => Ok((text, false)),
        Err(e) if held_elsewhere(&e) => {
            let mut file = File::open(path)?;
            file.seek(SeekFrom::Start(1))?;
            let mut text = Vec::new();
            file.read_to_end(&mut text)?;
            Ok((text, true))
        }
        Err(e) => Err(e),
    }
}

#[cfg(unix)]
fn hostname() -> String {
    let mut buf = [0u8; 256];
    // SAFETY: the buffer is writable for its length.
    if unsafe { libc::gethostname(buf.as_mut_ptr().cast(), buf.len()) } != 0 {
        return String::new();
    }
    let end = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
    String::from_utf8_lossy(&buf[..end]).split_whitespace().collect()
}

#[cfg(windows)]
fn hostname() -> String {
    std::env::var("COMPUTERNAME").unwrap_or_default().split_whitespace().collect()
}

impl Lock {
    /// Open (creating it and its parent folders) and lock `path`, waiting up to `wait`. Records
    /// ` host=<name> pid=<pid> time=<seconds>` in the file, as Python does. A termination signal ends the wait.
    pub fn acquire(path: &Path, wait: Duration) -> Result<Lock> {
        Self::take(path, wait, &super::stop::stopping)
    }

    fn take(path: &Path, wait: Duration, stopping: &dyn Fn() -> bool) -> Result<Lock> {
        let up = wfs::parent(path);
        fs::create_dir_all(&up)?;
        if path.is_dir() {
            return Err(Error::Invalid(format!(
                "Legacy lock {}. Stop writers on all hosts before removing the directory.",
                path.shown()
            )));
        }
        let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        let mut file = match OpenOptions::new().read(true).write(true).create(true).truncate(false).open(wfs::contained(&up, &name)?) {
            Ok(file) => file,
            // Named, as Python's OSError names its file.
            Err(e) if e.kind() == io::ErrorKind::PermissionDenied => {
                return Err(Error::Invalid(format!(
                    "Writers need write access to md/, raw/ and archive/. Check permissions for {} and retry. {}",
                    path.shown(),
                    wfs::py_os_error(&e, Some(path))
                )))
            }
            Err(e) => return Err(e.into()),
        };
        let deadline = Instant::now() + wait;
        while let Err(e) = try_lock(&file) {
            if !busy(&e) {
                return Err(Error::Invalid(format!(
                    "Cannot lock {}. {}. Keep the store on a filesystem with file locks and retry.",
                    path.shown(),
                    wfs::py_os_error(&e, None)
                )));
            }
            if stopping() {
                return Err(super::stop::interrupted());
            }
            if Instant::now() >= deadline {
                let mut owner = Vec::new();
                let _ = file.seek(SeekFrom::Start(1)).and_then(|_| file.read_to_end(&mut owner));
                return Err(Error::Invalid(format!(
                    "Busy lock {} {}. Check the writer and retry.",
                    path.shown(),
                    String::from_utf8_lossy(&owner)
                )));
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        let time = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0);
        file.set_len(0)?;
        file.seek(SeekFrom::Start(0))?;
        file.write_all(format!(" host={} pid={} time={time}", hostname(), std::process::id()).as_bytes())?;
        file.flush()?;
        Ok(Lock { _held: file })
    }

    /// `md/.ingest.lock`, the writer lock that serialises every store mutation.
    pub fn writer(md: &Path) -> Result<Lock> {
        Lock::acquire(&md.join(".ingest.lock"), WRITER_WAIT)
    }

    /// [`Lock::writer`] for publishing documents that are already prepared: after a termination signal they are
    /// still published, so the signal doesn't end this wait.
    pub fn writer_to_publish(md: &Path) -> Result<Lock> {
        Lock::take(&md.join(".ingest.lock"), WRITER_WAIT, &|| false)
    }

    /// Lock an existing file without creating it or writing to it (a stage's `.lock` lease). `Ok(None)` when
    /// another process holds it.
    pub fn probe(path: &Path) -> io::Result<Option<Lock>> {
        let file = OpenOptions::new().read(true).write(true).open(path)?;
        match try_lock(&file) {
            Ok(()) => Ok(Some(Lock { _held: file })),
            Err(e) if busy(&e) => Ok(None),
            Err(e) => Err(e),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(unix)]
    thread_local! {
        /// The error the next lock call on this thread reports.
        pub static FAULT: std::cell::Cell<Option<i32>> = const { std::cell::Cell::new(None) };
    }

    #[cfg(unix)]
    #[test]
    fn only_a_held_lock_is_waited_for() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join(".ingest.lock");
        for code in [libc::EAGAIN, libc::EACCES, libc::EINTR] {
            FAULT.set(Some(code));
            drop(Lock::acquire(&path, Duration::from_secs(5)).unwrap()); // taken at the second try
        }
        // A filesystem without file locks: at once, not "Busy lock" after ten minutes.
        FAULT.set(Some(libc::ENOTSUP));
        let start = Instant::now();
        let err = Lock::acquire(&path, WRITER_WAIT).unwrap_err().to_string();
        assert!(start.elapsed() < Duration::from_secs(5));
        assert!(err.starts_with(&format!("Cannot lock {}. [Errno ", path.shown())), "{err}");
        assert!(err.ends_with("Keep the store on a filesystem with file locks and retry."), "{err}");
        FAULT.set(Some(libc::ENOLCK));
        assert!(Lock::probe(&path).is_err());
    }

    #[test]
    fn a_signal_ends_the_wait_but_not_for_prepared_work() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join(".ingest.lock");
        let held = Lock::acquire(&path, Duration::ZERO).unwrap();
        let start = Instant::now();
        let err = Lock::take(&path, WRITER_WAIT, &|| true).unwrap_err();
        assert!(matches!(err, Error::Io(e) if e.kind() == io::ErrorKind::Interrupted));
        assert!(start.elapsed() < Duration::from_secs(5));
        drop(held);
        Lock::take(&path, WRITER_WAIT, &|| true).unwrap(); // a free lock needs no wait
    }

    #[test]
    fn a_second_lock_waits_then_reports_the_owner() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("md/.ingest.lock");
        let held = Lock::acquire(&path, Duration::ZERO).unwrap();
        let text = fs::read_to_string(&path).unwrap();
        let rx = regex::Regex::new(r"^ host=\S* pid=\d+ time=[0-9.e+-]+$").unwrap();
        assert!(rx.is_match(&text), "{text}");
        let err = Lock::acquire(&path, Duration::from_millis(200)).unwrap_err().to_string();
        assert!(err.starts_with(&format!("Busy lock {} host=", path.shown())) && err.ends_with("Check the writer and retry."), "{err}");
        assert!(Lock::probe(&path).unwrap().is_none());
        drop(held);
        assert!(Lock::probe(&path).unwrap().is_some());
        let again = Lock::acquire(&path, Duration::ZERO).unwrap();
        drop(again);
        fs::remove_file(&path).unwrap();
        fs::create_dir(&path).unwrap();
        assert!(Lock::acquire(&path, Duration::ZERO).unwrap_err().to_string().starts_with("Legacy lock"));
    }
}
