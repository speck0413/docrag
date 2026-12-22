//! A bounded cache of immutable version manifests. Index only the first column
//! for point lookups. Decode headings and provenance when a row is requested.
use crate::store::{nfc, parse_manifest, publication, Meta};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock, Mutex, OnceLock};
use unicase::UniCase;

#[derive(PartialEq, Eq, Clone)]
pub struct Stamp {
    len: u64,
    modified: std::time::SystemTime,
    #[cfg(unix)]
    identity: (u64, u64),
    #[cfg(windows)]
    created: u64,
}

pub fn stamp(path: &Path) -> std::io::Result<Stamp> {
    #[cfg(unix)]
    use std::os::unix::fs::MetadataExt;
    #[cfg(windows)]
    use std::os::windows::fs::MetadataExt;
    let m = fs::symlink_metadata(path)?;
    if !m.is_file() {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    Ok(Stamp {
        len: m.len(),
        modified: m.modified()?,
        #[cfg(unix)]
        identity: (m.dev(), m.ino()),
        #[cfg(windows)]
        created: m.creation_time(),
    })
}

type Rows = Result<Vec<Arc<Meta>>, &'static str>;
type Slots = HashMap<String, Vec<std::ops::Range<usize>>>;

pub struct Folder {
    pub text: String,
    stamp: Stamp,
    token: Vec<u8>,
    visited: std::sync::atomic::AtomicBool,
    slots: OnceLock<Option<Slots>>,
    parsed: OnceLock<Rows>,
}

fn shared(rows: Vec<Meta>) -> Vec<Arc<Meta>> {
    rows.into_iter().map(Arc::new).collect()
}

fn slot(rel: &str) -> &str {
    rel.strip_suffix(".zst").unwrap_or(rel)
}

impl Folder {
    pub fn all(&self, folder: &str) -> Result<&[Arc<Meta>], &'static str> {
        self.parsed
            .get_or_init(|| parse_manifest(&self.text, folder).map(shared))
            .as_deref()
            .map_err(|e| *e)
    }

    /// The rows of one document (`relative`, in either storage and Unicode form and any case), or of a subtree.
    pub fn selected(&self, folder: &str, relative: &str, subtree: bool) -> Rows {
        let Some((header, body)) = self.text.split_once('\n') else {
            return Err("Invalid manifest.");
        };
        if !self.text.ends_with('\n') {
            return Err("Invalid manifest.");
        }
        let prefix = format!("{folder}/");
        let relative = if subtree { relative.into() } else { nfc(slot(relative)) };
        let wanted = UniCase::new(slot(&relative));
        let mut selection = format!("{header}\n");
        // Avoid allocating a store-sized lookup table for one-shot CLI reads.
        let first = subtree || !self.visited.swap(true, std::sync::atomic::Ordering::Relaxed);
        let folded = wanted.to_folded_case();
        let matches = |key: UniCase<&str>| {
            if subtree {
                key.to_folded_case().starts_with(&folded)
            } else {
                key == wanted || (!key.is_ascii() && UniCase::new(nfc(&key).as_ref()) == wanted)
            }
        };
        let scan = || {
            let mut slots = Slots::new();
            let mut offset = header.len() + 1;
            let mut prev = "";
            let tabs = header.matches('\t').count();
            for line in body.split_inclusive('\n') {
                // Legacy unescaped delimiters need the full record decoder.
                if memchr::memchr_iter(b'\t', line.as_bytes()).count() != tabs {
                    return None;
                }
                let path = line.split_once('\t')?.0;
                if path <= prev {
                    return None;
                }
                prev = path;
                let key = UniCase::new(slot(path.strip_prefix(&prefix)?));
                if first {
                    if matches(key) {
                        selection.push_str(line);
                    }
                    continue;
                }
                let end = offset + line.len();
                slots.entry(UniCase::new(nfc(&key)).to_folded_case()).or_default().push(offset..end);
                offset = end;
            }
            Some(slots)
        };
        let initial;
        let slots = if first {
            let mut scan = scan;
            initial = scan();
            &initial
        } else {
            self.slots.get_or_init(scan)
        };
        let Some(slots) = slots else {
            return Ok(self
                .all(folder)?
                .iter()
                .filter(|m| matches(UniCase::new(slot(&m.md_path[prefix.len()..]))))
                .cloned()
                .collect());
        };
        if let Some(ranges) = slots.get(&wanted.to_folded_case()) {
            for range in ranges {
                selection.push_str(&self.text[range.clone()]);
            }
        }
        parse_manifest(&selection, folder).map(shared)
    }
}

pub fn load(root: &Path, folder: &str) -> Result<Option<Arc<Folder>>, &'static str> {
    const ERROR: &str = "Unreadable manifest.";
    type Entries = std::collections::VecDeque<(PathBuf, Arc<Folder>)>;
    static CACHE: LazyLock<Mutex<Entries>> = LazyLock::new(Default::default);
    let path = root.join(folder).join("manifest.tsv");
    let before = match stamp(&path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        other => other.map_err(|_| ERROR)?,
    };
    let token = publication(root).map_err(|_| ERROR)?;
    {
        let mut cache = CACHE.lock().unwrap();
        if let Some(i) = cache.iter().position(|(p, _)| p == &path) {
            let (_, entry) = cache.remove(i).unwrap();
            if entry.stamp == before && entry.token == token {
                cache.push_back((path, entry.clone()));
                return Ok(Some(entry));
            }
        }
    }
    let text = fs::read_to_string(&path).map_err(|_| ERROR)?;
    if stamp(&path).ok() != Some(before.clone()) {
        return Err(ERROR);
    }
    let entry = Arc::new(Folder {
        text,
        stamp: before,
        token,
        visited: Default::default(),
        slots: OnceLock::new(),
        parsed: OnceLock::new(),
    });
    // Budget by TSV bytes, allowing additional space for decoded rows and keys.
    const LIMIT: usize = 64 << 20;
    if entry.text.len() <= LIMIT {
        let mut cache = CACHE.lock().unwrap();
        cache.retain(|(p, _)| p != &path);
        let mut bytes = entry.text.len() + cache.iter().map(|(_, f)| f.text.len()).sum::<usize>();
        while cache.len() >= 128 || bytes > LIMIT {
            bytes -= cache.pop_front().unwrap().1.text.len();
        }
        cache.push_back((path, entry.clone()));
    }
    Ok(Some(entry))
}

#[test]
fn publication_invalidates_unchanged_manifest() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let folder = "docs/vendor/tool/v1";
    fs::create_dir_all(root.join(folder)).unwrap();
    fs::write(root.join(folder).join("manifest.tsv"), b"header\n").unwrap();
    let read = || load(root, folder).unwrap().unwrap();
    let first = read();
    assert!(Arc::ptr_eq(&first, &read()));
    fs::write(root.join(".publication"), b"published").unwrap();
    assert!(!Arc::ptr_eq(&first, &read()));
}

#[test]
fn hot_manifest_survives_capacity_eviction() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let read = |i| {
        let folder = format!("docs/v/t/v{i}");
        let path = root.join(&folder);
        if !path.exists() {
            fs::create_dir_all(&path).unwrap();
            fs::write(path.join("manifest.tsv"), b"header\n").unwrap();
        }
        load(root, &folder).unwrap().unwrap()
    };
    let cold = read(0);
    let hot = read(1);
    for i in 2..140 {
        read(i);
        assert!(Arc::ptr_eq(&hot, &read(1)));
    }
    assert!(!Arc::ptr_eq(&cold, &read(0)));
}
