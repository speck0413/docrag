//! `init`: create an empty store or confirm an existing one (Python `init_store`), and the hidden
//! `docrag writer-store` command that exposes the core to tests and operators.

use super::fs::{self as wfs, Data};
use super::journal::{self, Plan};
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
    for entry in fs::read_dir(root)? {
        let path = entry?.path();
        let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
        let plain = path.is_file() && !is_symlink(&path);
        let ok = if name.strip_prefix(".stage-").is_some_and(|t| super::rows::is_hex(t, 32)) {
            plain
        } else if name == if role == "md" { ".ingest.lock" } else { ".owner.lock" } {
            // The md lock this init holds is its own (and Windows refuses to read its locked byte).
            plain && ((held && role == "md") || lock_ok(&path)?)
        } else if role == "md" && name == ".docrag-format" {
            plain && fs::read(&path)? == FORMAT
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
                root.display()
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
            return Err(Error::Invalid(format!("{} links to a missing folder. Mount or create it, then retry.", root.display())));
        }
        let parent = wfs::parent(root);
        if !parent.is_dir() {
            // Never make a store's parents: a missing parent is more likely an unmounted share than a new store.
            return Err(Error::Invalid(format!("{} does not exist. Mount or create it, then retry.", parent.display())));
        }
        if root.exists() && !root.is_dir() {
            return Err(Error::Invalid(format!("{} is not a folder. Choose an empty folder for a new store.", root.display())));
        }
    }
    refuse_foreign(&given, false)?;
    for (_, root) in given {
        match fs::create_dir(root) {
            Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e.into()),
            _ => {}
        }
    }
    fs::metadata(md)?; // md is resolved strictly: it exists now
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

/// What `docrag writer-store` does.
#[derive(Clone, Copy, Debug, PartialEq, Eq, clap::ValueEnum)]
pub enum Action {
    /// Create an empty store or confirm an existing one (prints {"store": <md>}).
    Init,
    /// Finish a journalled publication and remove abandoned stages, as every add does first.
    Recover,
    /// Offline maintenance: replay, then remove abandoned stages and temporaries (prints {"removed": n}).
    CleanStages,
    /// Publish prepared stages: --plans names a JSON file {"plans": [...], "sources": [original file per plan]}.
    Commit,
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Publication {
    plans: Vec<Plan>,
    sources: Vec<PathBuf>,
}

/// Python's message for a failed writer command (`docrag-ingest` `main`; an operating system error does not name
/// its file here, so Python's fallbacks apply).
pub fn message(e: &Error) -> String {
    match e {
        Error::Io(io) if io.kind() == io::ErrorKind::PermissionDenied => {
            "Writers need write access to md/, raw/ and archive/. Check permissions for the requested path and retry.".into()
        }
        Error::Io(io) if io.kind() == io::ErrorKind::StorageFull => {
            "The disk holding the store is full. Free space and retry.".into()
        }
        Error::Io(io) => super::fs::py_os_error(io, None),
        other => other.to_string(),
    }
}

fn commit(roots: &Roots, plans: Option<&Path>) -> Result<()> {
    let Some(file) = plans else { return Err(Error::Invalid("Pass --plans with the publication to commit.".into())) };
    let publication: Publication = serde_json::from_slice(&fs::read(file)?)
        .map_err(|e| Error::Invalid(format!("Invalid publication {}. Check the file and retry. {e}", file.display())))?;
    if publication.plans.len() != publication.sources.len() {
        return Err(Error::Invalid("Give one source file per plan.".into()));
    }
    validate_roots(roots)?;
    let _lock = Lock::writer(&roots.md)?;
    check_format(&roots.md)?;
    recover::recover(roots, Recovery::default())?;
    ownership(roots, true)?;
    let mut originals = Vec::new();
    for (plan, source) in publication.plans.iter().zip(&publication.sources) {
        journal::validate_plan(plan)?;
        let rel = plan.row.raw_path.strip_prefix("raw/").unwrap_or_default();
        let dest = wfs::contained(&roots.raw, &crate::store::clean_rel_name(rel).map_err(Error::Invalid)?)?;
        let prepared = wfs::prepare_write(&dest, Data::File(source), &plan.row.raw_sha256);
        match prepared {
            Ok(tmp) => originals.push((tmp, dest)),
            Err(e) => {
                for (tmp, _) in &originals {
                    let _ = wfs::discard_write(tmp);
                }
                return Err(e);
            }
        }
    }
    let result = journal::commit(roots, &publication.plans, &mut originals, None, None);
    for (tmp, _) in &originals {
        let _ = wfs::discard_write(tmp);
    }
    result
}

/// Run `docrag writer-store`; returns the exit code.
pub fn run(action: Action, md: &Path, raw: &Path, archive: &Path, plans: Option<&Path>) -> i32 {
    let done = (|| -> Result<i32> {
        if action == Action::Init {
            let store = init_store(md, raw, archive)?;
            println!("{}", serde_json::json!({ "store": store.to_string_lossy() }));
            return Ok(0);
        }
        let roots = Roots::resolve(md, raw, archive)?;
        match action {
            Action::Init => unreachable!(),
            Action::Recover => {
                validate_roots(&roots)?;
                recover::recover_add(&roots)?;
            }
            Action::Commit => commit(&roots, plans)?,
            Action::CleanStages => {
                let removed = recover::clean_stages(&roots)?;
                println!("{}", serde_json::json!({ "removed": removed }));
                let pending = roots.md.join(".pending.json");
                if pending.exists() || wfs::maybe_present(&pending) {
                    eprintln!("A publication remains journalled, so readers still refuse the store. Fix the problems \
                               reported above and run docrag writer-store clean-stages again.");
                    return Ok(1);
                }
            }
        }
        Ok(0)
    })();
    match done {
        Ok(code) => code,
        Err(e) => {
            eprintln!("docrag error: {}", message(&e));
            if matches!(e, Error::Exists(_)) { crate::store::EXIT_EXISTS } else { 1 }
        }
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
