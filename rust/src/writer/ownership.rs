//! Store ownership: `.docrag-owner` markers in md, raw and archive (`<role> <32 hex>\n`), the first claim through
//! `md/.claim.json`, the `.owner.lock` files of raw and archive, and `DOCRAG_EXPECTED_STORE_ID`.

use crate::writer::fs::Shown;
use super::fs::{self as wfs, Data};
use super::journal::py_json;
use super::lock::{Lock, WRITER_WAIT};
use super::rows::{is_hex, load_all_manifests};
use super::{Error, Result, Roots};
use std::collections::BTreeMap;
use std::io;
use std::path::{Path, PathBuf};

const ROLES: [&str; 3] = ["md", "archive", "raw"];

struct Check<'a> {
    roots: [(&'static str, &'a Path); 3],
    markers: Vec<PathBuf>,
    journal: PathBuf,
    paths: BTreeMap<String, String>,
}

impl Check<'_> {
    /// The missing roles and the owner line (`<32 hex>\n`, empty when no root is claimed yet).
    fn run(&self) -> Result<(Vec<&'static str>, Vec<u8>)> {
        let mut values: BTreeMap<&str, Vec<u8>> = BTreeMap::new();
        for ((role, _), marker) in self.roots.iter().zip(&self.markers) {
            #[cfg(test)]
            let read = if tests::misread(role) { Err(io::ErrorKind::NotFound.into()) } else { wfs::os::read(marker) };
            #[cfg(not(test))]
            let read = wfs::os::read(marker);
            match read {
                Ok(v) => {
                    values.insert(role, v);
                }
                // A missing marker gets claimed: never over a misreported one.
                Err(e) if e.kind() == io::ErrorKind::NotFound => wfs::confirmed_missing(marker, e)?,
                Err(e) => return Err(e.into()),
            }
        }
        if let Ok(expected) = std::env::var("DOCRAG_EXPECTED_STORE_ID") {
            if !is_hex(&expected, 32)
                || ROLES.iter().any(|role| values.get(role).map(Vec::as_slice) != Some(format!("{role} {expected}\n").as_bytes()))
            {
                return Err(Error::Invalid("Store ownership mismatch. Restore the expected storage mount and retry.".into()));
            }
        }
        let claim = match wfs::os::read(&self.journal) {
            Ok(v) => Some(v),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                wfs::confirmed_missing(&self.journal, e)?;
                None
            }
            Err(e) => return Err(e.into()),
        };
        let missing = |values: &BTreeMap<&str, Vec<u8>>| ROLES.iter().copied().filter(|r| !values.contains_key(r)).collect();
        if let Some(claim) = claim {
            let parsed: Option<serde_json::Value> = serde_json::from_slice(&claim).ok();
            let id = parsed.as_ref().and_then(|v| v.get("id")).and_then(|v| v.as_str()).unwrap_or("");
            let roots: Option<BTreeMap<String, String>> =
                parsed.as_ref().and_then(|v| v.get("roots")).and_then(|v| serde_json::from_value(v.clone()).ok());
            if roots.as_ref() == Some(&self.paths) && is_hex(id, 32) {
                let owner = format!("{id}\n").into_bytes();
                if values.iter().all(|(role, value)| *value == [role.as_bytes(), b" ", &owner].concat()) {
                    return Ok((missing(&values), owner));
                }
            }
            return Err(Error::Invalid("Store ownership mismatch. Retry the first claim with its original roots and markers.".into()));
        }
        if values.is_empty() {
            return Ok((ROLES.to_vec(), Vec::new()));
        }
        let owner = values.get("md").map(|v| v.get(3..).unwrap_or_default().to_vec()).unwrap_or_default();
        let well_formed = owner.len() == 33
            && owner.ends_with(b"\n")
            && std::str::from_utf8(&owner[..32]).is_ok_and(|s| is_hex(s, 32));
        if !well_formed
            || ROLES.iter().any(|role| values.get(role).map(Vec::as_slice) != Some(&[role.as_bytes(), b" ", &owner].concat()[..]))
        {
            let [(_, md), (_, archive), (_, raw)] = self.roots;
            return Err(Error::Invalid(format!(
                "Store ownership mismatch between Markdown {}, raw {} and archive {}. Restore the original raw and \
                 archive directories with their markers, or give each new store separate raw and archive directories.",
                md.shown(),
                raw.shown(),
                archive.shown()
            )));
        }
        Ok((Vec::new(), owner))
    }

    fn again(&self) -> Result<(Vec<&'static str>, Vec<u8>)> {
        match self.run() {
            // One more look: another writer may have been creating the store meanwhile.
            Err(Error::Io(_)) => self.run(),
            other => other,
        }
    }
}

/// Check that md, raw and archive belong to one store. With `claim` (only under md's writer lock), write the
/// missing markers, through `.claim.json` so an interrupted first claim can be finished.
pub fn ownership(roots: &Roots, claim: bool) -> Result<()> {
    let list = [("md", roots.md.as_path()), ("archive", roots.archive.as_path()), ("raw", roots.raw.as_path())];
    let check = Check {
        roots: list,
        markers: list.iter().map(|(_, root)| wfs::contained(root, ".docrag-owner")).collect::<Result<_>>()?,
        journal: wfs::contained(&roots.md, ".claim.json")?,
        paths: list.iter().map(|(role, root)| (role.to_string(), root.to_string_lossy().into_owned())).collect(),
    };
    let missing = match check.again() {
        Ok((missing, _)) => missing,
        Err(e @ (Error::Invalid(_) | Error::Io(_))) => {
            // An unlocked preflight may have observed the first writer between marker renames (as a mismatch, or as
            // a file listed but not yet readable): check again under the owner lock.
            let owner_lock = roots.raw.join(".owner.lock");
            if claim || std::env::var_os("DOCRAG_EXPECTED_STORE_ID").is_some() || !owner_lock.is_file() {
                return Err(e);
            }
            let _held = Lock::acquire(&owner_lock, WRITER_WAIT)?;
            check.run()?;
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    if !claim || (missing.is_empty() && !wfs::plain_exists(&check.journal)?) {
        return Ok(());
    }
    let mut order = [roots.archive.clone(), roots.raw.clone()];
    order.sort();
    let _locks = order.iter().map(|root| Lock::acquire(&root.join(".owner.lock"), WRITER_WAIT)).collect::<Result<Vec<_>>>()?;
    let (missing, mut owner) = check.run()?;
    if !missing.is_empty() {
        for m in load_all_manifests(&roots.md, None)?.values() {
            let original = wfs::contained(&roots.raw, m.raw_path.get(4..).unwrap_or_default())?;
            if !original.is_file() || wfs::file_hash(&original)? != m.raw_sha256 {
                return Err(Error::Invalid(format!(
                    "Store ownership mismatch between Markdown {}, raw {} and archive {}. Restore {} or select the \
                     original raw directory.",
                    roots.md.shown(),
                    roots.raw.shown(),
                    roots.archive.shown(),
                    original.shown()
                )));
            }
        }
    }
    if owner.is_empty() {
        let id = wfs::token_hex(16);
        owner = format!("{id}\n").into_bytes();
        let paths: Vec<(&str, &str)> = list.iter().map(|(role, _)| (*role, check.paths[*role].as_str())).collect();
        let record = serde_json::json!({ "id": id, "roots": ordered(&paths) });
        wfs::atomic_write(&check.journal, Data::Bytes(&py_json(&record)), "")?;
    }
    let mut sorted = missing;
    sorted.sort(); // Reserve the shared archive first.
    for role in sorted {
        let marker = &check.markers[ROLES.iter().position(|r| *r == role).unwrap()];
        wfs::atomic_write(marker, Data::Bytes(&[role.as_bytes(), b" ", &owner].concat()), "")?;
    }
    match wfs::os::remove_file(&check.journal) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => Err(e.into()),
        _ => Ok(()),
    }
}

/// A JSON object with keys in the given order (Python dict order).
fn ordered(pairs: &[(&str, &str)]) -> serde_json::Value {
    let mut map = serde_json::Map::new();
    for (k, v) in pairs {
        map.insert(k.to_string(), serde_json::Value::String(v.to_string()));
    }
    serde_json::Value::Object(map)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;
    use std::fs;

    thread_local! {
        /// How many more reads of md's marker report "not found" while its folder lists it (a share's misread).
        static MISREADS: Cell<u32> = const { Cell::new(0) };
    }

    pub fn misread(role: &str) -> bool {
        role == "md" && MISREADS.with(|left| left.get() > 0 && { left.set(left.get() - 1); true })
    }

    #[test]
    fn a_misread_marker_is_checked_again_then_under_the_owner_lock() {
        // docrag 0.4's test_ownership_preflight_rechecks_a_misread_marker_under_the_lock: the unlocked check can
        // see a marker listed but not yet readable while another writer claims the store. One misread is settled
        // by the second look, two by the look under raw's owner lock; three fail, naming the marker.
        let tmp = tempfile::tempdir().unwrap();
        let roots = store(tmp.path());
        ownership(&roots, true).unwrap();
        for misreads in [1, 2] {
            MISREADS.with(|left| left.set(misreads));
            ownership(&roots, false).unwrap();
            assert_eq!(MISREADS.with(Cell::get), 0);
        }
        MISREADS.with(|left| left.set(3));
        let err = ownership(&roots, false).unwrap_err().to_string();
        let marker = roots.md.join(".docrag-owner");
        assert_eq!(err, format!("[Errno 5] {} was reported missing but is listed. Check the storage and retry", marker.shown()));
        // Without raw's owner lock (no writer has claimed this store yet) there is no third look.
        fs::remove_file(roots.raw.join(".owner.lock")).unwrap();
        MISREADS.with(|left| left.set(2));
        assert!(ownership(&roots, false).is_err());
        MISREADS.with(|left| left.set(0));
    }

    fn store(t: &Path) -> Roots {
        for r in ["md", "raw", "archive"] {
            fs::create_dir_all(t.join(r)).unwrap();
        }
        Roots::resolve(&t.join("md"), &t.join("raw"), &t.join("archive")).unwrap()
    }

    #[test]
    fn a_claim_marks_every_root_with_one_id() {
        let tmp = tempfile::tempdir().unwrap();
        let roots = store(tmp.path());
        ownership(&roots, false).unwrap();
        assert!(!roots.md.join(".docrag-owner").exists());
        ownership(&roots, true).unwrap();
        let md = fs::read(roots.md.join(".docrag-owner")).unwrap();
        assert!(md.starts_with(b"md ") && md.len() == 36);
        assert_eq!(fs::read(roots.raw.join(".docrag-owner")).unwrap(), [b"raw".as_slice(), &md[2..]].concat());
        assert_eq!(fs::read(roots.archive.join(".docrag-owner")).unwrap(), [b"archive".as_slice(), &md[2..]].concat());
        assert!(!roots.md.join(".claim.json").exists());
        ownership(&roots, true).unwrap();
        assert_eq!(fs::read(roots.md.join(".docrag-owner")).unwrap(), md);
        // Another store's raw folder is refused.
        let other = tempfile::tempdir().unwrap();
        let foreign = store(other.path());
        ownership(&foreign, true).unwrap();
        let swapped = Roots { raw: foreign.raw.clone(), ..roots.clone() };
        assert!(ownership(&swapped, false).unwrap_err().to_string().starts_with("Store ownership mismatch between Markdown"));
    }

    #[test]
    fn an_interrupted_first_claim_is_finished_only_with_its_roots() {
        let tmp = tempfile::tempdir().unwrap();
        let roots = store(tmp.path());
        let id = "0123456789abcdef0123456789abcdef";
        let paths = [("md", roots.md.to_str().unwrap()), ("archive", roots.archive.to_str().unwrap()), ("raw", roots.raw.to_str().unwrap())];
        fs::write(roots.md.join(".claim.json"), py_json(&serde_json::json!({"id": id, "roots": ordered(&paths)}))).unwrap();
        fs::write(roots.archive.join(".docrag-owner"), format!("archive {id}\n")).unwrap();
        ownership(&roots, true).unwrap();
        assert_eq!(fs::read_to_string(roots.md.join(".docrag-owner")).unwrap(), format!("md {id}\n"));
        assert_eq!(fs::read_to_string(roots.raw.join(".docrag-owner")).unwrap(), format!("raw {id}\n"));
        assert!(!roots.md.join(".claim.json").exists());
        let tmp2 = tempfile::tempdir().unwrap();
        let elsewhere = store(tmp2.path());
        fs::write(elsewhere.md.join(".claim.json"), py_json(&serde_json::json!({"id": id, "roots": ordered(&paths)}))).unwrap();
        assert!(ownership(&elsewhere, true).unwrap_err().to_string().contains("Retry the first claim with its original roots"));
    }
}
