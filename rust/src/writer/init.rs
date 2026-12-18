//! `init`: create an empty store or confirm an existing one (Python `init_store`), and the hidden
//! `docrag writer-store` command that exposes the core to tests and operators.

use crate::writer::fs::Shown;
use super::fs::{self as wfs};
use super::lock::Lock;
use super::ownership::ownership;
use super::recover::{self, Recovery};
use super::{check_format, separate_roots, validate_roots, Error, Result, Roots, FORMAT};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

fn is_symlink(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink())
}

/// An unmarked root may hold only what an interrupted init or first add leaves behind, each checked by type and
/// contents, never opened for writing: anything else may be someone's files.
fn only_leftovers(role: &str, root: &Path, held: bool) -> Result<bool> {
    let lock_text = regex::bytes::Regex::new(r"^(?: host=\S* pid=\d+ time=[0-9.e+-]+)?$").unwrap();
    // Held by another writer on Windows: its first byte (the space) is locked, so check the text after it.
    let held_text = regex::bytes::Regex::new(r"^(?:host=\S* pid=\d+ time=[0-9.e+-]+)?$").unwrap();
    let lock_ok = |path: &Path| -> Result<bool> {
        let (text, skipped) = super::lock::read_text(path)?;
        Ok(if skipped { &held_text } else { &lock_text }.is_match(&text))
    };
    for entry in wfs::os::read_dir(root)? {
        let path = entry?.path();
        let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
        let plain = path.is_file() && !is_symlink(&path);
        let ok = if name.strip_prefix(".stage-").is_some_and(|t| super::rows::is_hex(t, 32)) {
            plain
        } else if name == if role == "md" { ".ingest.lock" } else { ".owner.lock" } {
            // The md lock this init holds is its own (and Windows refuses to read its locked byte).
            plain && ((held && role == "md") || lock_ok(&path)?)
        } else if role == "md" && name == ".docrag-format" {
            plain && wfs::os::read(&path)? == FORMAT
        } else if role == "md" && name == ".claim.json" {
            plain
        } else {
            false
        };
        if !ok {
            return Ok(false);
        }
    }
    Ok(true)
}

fn refuse_foreign(roots: &[(&str, &Path); 3], held: bool) -> Result<()> {
    for (role, root) in roots {
        if root.is_dir() && !wfs::plain_exists(&root.join(".docrag-owner"))? && !only_leftovers(role, root, held)? {
            return Err(Error::Invalid(format!(
                "{} already holds files but no docrag store. Choose an empty folder for a new store; on a new disk, \
                 use a folder inside it, not its top level (which holds lost+found).",
                root.shown()
            )));
        }
    }
    Ok(())
}

/// Create an empty store, or confirm an existing one, so a server can start before the first document. The three
/// paths are checked as given, before any link is followed or any file is opened for writing. Returns the
/// resolved md root.
pub fn init_store(md: &Path, raw: &Path, archive: &Path) -> Result<PathBuf> {
    let given = [("md", md), ("raw", raw), ("archive", archive)];
    separate_roots(&Roots { md: md.into(), raw: raw.into(), archive: archive.into() })?;
    for (_, root) in given {
        if is_symlink(root) && !root.exists() {
            return Err(Error::Invalid(format!("{} links to a missing folder. Mount or create it, then retry.", root.shown())));
        }
        let parent = wfs::parent(root);
        if !parent.is_dir() {
            // Never make a store's parents: a missing parent is more likely an unmounted share than a new store.
            return Err(Error::Invalid(format!("{} does not exist. Mount or create it, then retry.", parent.shown())));
        }
        if root.exists() && !root.is_dir() {
            return Err(Error::Invalid(format!("{} is not a folder. Choose an empty folder for a new store.", root.shown())));
        }
    }
    refuse_foreign(&given, false)?;
    for (_, root) in given {
        match wfs::os::create_dir(root) {
            Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e.into()),
            _ => {}
        }
    }
    wfs::os::metadata(md)?; // md is resolved strictly: it exists now
    let roots = Roots::resolve(md, raw, archive)?;
    validate_roots(&roots)?;
    let _lock = Lock::writer(&roots.md)?;
    // Again under the lock, just before the claim: a check that misread a share earlier cannot let a folder with
    // someone's files through.
    refuse_foreign(&given, true)?;
    check_format(&roots.md)?;
    recover::recover(&roots, Recovery::default())?;
    ownership(&roots, true)?;
    Ok(roots.md)
}

/// The message for a failed writer command, as docrag 0.4's writer worded it: an operating system error names its
/// file, else 0.4's fallbacks apply.
pub fn message(e: &Error) -> String {
    match e {
        Error::Io(io) if io.kind() == io::ErrorKind::PermissionDenied => format!(
            "Writers need write access to md/, raw/ and archive/. Check permissions for {} and retry.",
            wfs::filename(io).map_or_else(|| "the requested path".into(), |p| p.shown())
        ),
        Error::Io(io) if io.kind() == io::ErrorKind::StorageFull => format!(
            "The disk holding {} is full. Free space and retry.",
            wfs::filename(io).map_or_else(|| "the store".into(), |p| p.shown())
        ),
        Error::Io(io) => super::fs::py_os_error(io, None),
        other => other.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn init_claims_only_empty_folders_and_is_repeatable() {
        let tmp = tempfile::tempdir().unwrap();
        let t = tmp.path();
        fs::create_dir(t.join("store")).unwrap();
        let (md, raw, archive) = (t.join("store/md"), t.join("store/raw"), t.join("store/archive"));
        let store = init_store(&md, &raw, &archive).unwrap();
        assert_eq!(store, fs::canonicalize(&md).unwrap());
        let owner = fs::read(md.join(".docrag-owner")).unwrap();
        assert_eq!(fs::read(raw.join(".docrag-owner")).unwrap(), [b"raw".as_slice(), &owner[2..]].concat());
        assert_eq!(fs::read(md.join(".docrag-format")).unwrap(), FORMAT);
        init_store(&md, &raw, &archive).unwrap();
        assert_eq!(fs::read(md.join(".docrag-owner")).unwrap(), owner);

        let other = t.join("other/md");
        fs::create_dir_all(&other).unwrap();
        fs::write(other.join("notes.md"), b"someone's notes\n").unwrap();
        let err = init_store(&other, &t.join("other/raw"), &t.join("other/archive")).unwrap_err().to_string();
        assert!(err.contains("already holds files but no docrag store"), "{err}");
        assert!(!t.join("other/raw").exists());
        let gone = init_store(&t.join("gone/share/md"), &t.join("gone/share/raw"), &t.join("gone/share/archive"));
        assert!(gone.unwrap_err().to_string().ends_with("does not exist. Mount or create it, then retry."));
        assert!(!t.join("gone").exists());
        let lock = t.join("planted/md");
        fs::create_dir_all(&lock).unwrap();
        fs::write(lock.join(".ingest.lock"), b"my build lock\n").unwrap();
        assert!(init_store(&lock, &t.join("planted/raw"), &t.join("planted/archive")).is_err());
        assert_eq!(fs::read(lock.join(".ingest.lock")).unwrap(), b"my build lock\n");
        let staged = t.join("staged/md");
        fs::create_dir_all(&staged).unwrap();
        fs::write(staged.join(format!(".stage-{}", "0".repeat(32))), b"").unwrap();
        init_store(&staged, &t.join("staged/raw"), &t.join("staged/archive")).unwrap();
    }

    #[test]
    fn a_lock_another_writer_holds_is_a_leftover() {
        // On Windows its locked first byte cannot be read; the owner text after it still is.
        let tmp = tempfile::tempdir().unwrap();
        let raw = tmp.path().join("raw");
        let _held = Lock::acquire(&raw.join(".owner.lock"), std::time::Duration::ZERO).unwrap();
        assert!(only_leftovers("raw", &raw, false).unwrap());
        let md = tmp.path().join("md");
        let _md = Lock::acquire(&md.join(".ingest.lock"), std::time::Duration::ZERO).unwrap();
        assert!(only_leftovers("md", &md, false).unwrap());
    }
}
