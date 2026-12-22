//! Filesystem helpers shared by the writer: confirmed lookups (a share can misreport one "not found"), path
//! containment, filesystem name limits, and atomic writes through `.stage-<hex>` temporaries.

use super::{Error, Result};
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};

/// Bytes to write, or a file to copy them from.
pub enum Data<'a> {
    Bytes(&'a [u8]),
    File(&'a Path),
}

/// A path in a message, as docrag 0.4 printed it: Python's `str(Path)`, which on Windows writes every separator as
/// `\` (a store path joined from `docs/acme/widget` would otherwise show both kinds).
pub trait Shown {
    fn shown(&self) -> String;
}

impl Shown for Path {
    fn shown(&self) -> String {
        let text = self.display().to_string();
        if cfg!(windows) { text.replace('/', "\\") } else { text }
    }
}

/// An I/O error with a plain message (Python `OSError(errno.EIO, ...)`).
pub fn eio(msg: impl Into<String>) -> io::Error {
    io::Error::other(msg.into())
}


/// `str(OSError)` as Python prints an operating system error: `[Errno 28] No space left on device`, with
/// `: '<path>'` when the path is known (`[WinError 5] Access is denied` on Windows). An error from `os` already
/// names its file(s). Errors docrag made itself keep their own sentence.
pub fn py_os_error(e: &io::Error, path: Option<&Path>) -> String {
    if let Some(named) = e.get_ref().and_then(|inner| inner.downcast_ref::<Named>()) {
        return named.to_string();
    }
    let Some(code) = e.raw_os_error() else { return e.to_string() };
    let (head, message) = os_message(code, false);
    match path {
        Some(path) => format!("{head} {message}: {}", py_repr(&path.shown())),
        None => format!("{head} {message}"),
    }
}

/// Python's `[Errno N]` (or `[WinError N]`) and the system's sentence for an error code. On Windows, Python's
/// `open()` reports the C runtime's errno, where its `os` functions report the Windows error (`crt`).
fn os_message(code: i32, crt: bool) -> (String, String) {
    if cfg!(windows) && crt {
        // The C runtime's mapping of the Windows errors a file open meets (_dosmaperr), and its sentences.
        let (errno, text) = match code {
            2 | 3 | 15 | 18 => (2, "No such file or directory"),
            4 => (24, "Too many open files"),
            5 | 19 | 32 | 33 | 65 | 82 | 108 => (13, "Permission denied"),
            80 | 183 => (17, "File exists"),
            112 => (28, "No space left on device"),
            _ => (22, "Invalid argument"),
        };
        return (format!("[Errno {errno}]"), text.into());
    }
    let message = io::Error::from_raw_os_error(code).to_string();
    let message = message.strip_suffix(&format!(" (os error {code})")).unwrap_or(&message).to_string();
    if cfg!(windows) {
        (format!("[WinError {code}]"), message.trim_end_matches('.').to_string())
    } else {
        (format!("[Errno {code}]"), message)
    }
}

/// An operating system error with the file(s) Python's `OSError` names for the same call: its text is
/// `str(OSError)`, `[Errno 13] Permission denied: '<path>'` (a rename: `'<from>' -> '<to>'`).
#[derive(Debug)]
struct Named {
    code: i32,
    crt: bool,
    /// docrag's own sentence in place of the system's (Python `OSError(errno.EIO, "...")`).
    message: Option<String>,
    path: Option<PathBuf>,
    path2: Option<PathBuf>,
}

impl std::fmt::Display for Named {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match &self.message {
            Some(message) => write!(f, "[Errno {}] {message}", self.code)?,
            None => {
                let (head, message) = os_message(self.code, self.crt);
                write!(f, "{head} {message}")?;
            }
        }
        if let Some(path) = &self.path {
            write!(f, ": {}", py_repr(&path.shown()))?;
        }
        match &self.path2 {
            Some(to) => write!(f, " -> {}", py_repr(&to.shown())),
            None => Ok(()),
        }
    }
}

impl std::error::Error for Named {}

fn naming(e: io::Error, crt: bool, path: &Path, path2: Option<&Path>) -> io::Error {
    match e.raw_os_error() {
        Some(code) => io::Error::new(e.kind(), Named { code, crt, message: None, path: Some(path.into()), path2: path2.map(Into::into) }),
        None => e,
    }
}

/// Python `OSError(errno.EIO, message)` (`[Errno 5] message`), or with a file
/// `FileNotFoundError(errno.ENOENT, message, path)` (`[Errno 2] message: '<path>'`).
pub fn py_errno(kind: io::ErrorKind, code: i32, message: impl Into<String>, path: Option<&Path>) -> io::Error {
    io::Error::new(kind, Named { code, crt: true, message: Some(message.into()), path: path.map(Into::into), path2: None })
}

/// `[Errno 5] message`: Python `OSError(errno.EIO, message)`.
pub fn errno_eio(message: impl Into<String>) -> io::Error {
    py_errno(io::ErrorKind::Other, 5, message, None)
}

/// `[Errno 2] message: '<path>'`: Python `FileNotFoundError(errno.ENOENT, message, path)`.
pub fn errno_enoent(message: impl Into<String>, path: &Path) -> io::Error {
    py_errno(io::ErrorKind::NotFound, 2, message, Some(path))
}

/// The operating system's error code of `e`, named or not.
pub fn os_code(e: &io::Error) -> Option<i32> {
    e.raw_os_error().or_else(|| e.get_ref()?.downcast_ref::<Named>().map(|n| n.code))
}

/// The file an operating system error names (Python's `OSError.filename`).
pub fn filename(e: &io::Error) -> Option<&Path> {
    e.get_ref()?.downcast_ref::<Named>()?.path.as_deref()
}

/// The standard library's file operations, with errors that name their file as the Python call docrag 0.4 made
/// does (`Path.read_bytes`, `os.replace`, `Path.mkdir`, ...), so messages print what 0.4 printed.
pub mod os {
    use super::naming;
    use std::fs;
    use std::io;
    use std::path::Path;

    /// `Path.read_bytes()`.
    pub fn read(path: impl AsRef<Path>) -> io::Result<Vec<u8>> {
        let path = path.as_ref();
        fs::read(path).map_err(|e| naming(e, true, path, None))
    }

    /// `Path.write_bytes()`.
    pub fn write(path: impl AsRef<Path>, data: impl AsRef<[u8]>) -> io::Result<()> {
        let path = path.as_ref();
        fs::write(path, data).map_err(|e| naming(e, true, path, None))
    }

    /// `open(path, "rb")`.
    pub fn open(path: impl AsRef<Path>) -> io::Result<fs::File> {
        let path = path.as_ref();
        fs::File::open(path).map_err(|e| naming(e, true, path, None))
    }

    /// `open(path, "wb")`.
    pub fn create(path: impl AsRef<Path>) -> io::Result<fs::File> {
        let path = path.as_ref();
        fs::File::create(path).map_err(|e| naming(e, true, path, None))
    }

    /// `open(path, "xb")`.
    pub fn create_new(path: impl AsRef<Path>) -> io::Result<fs::File> {
        let path = path.as_ref();
        fs::OpenOptions::new().write(true).create_new(true).open(path).map_err(|e| naming(e, true, path, None))
    }

    /// `Path.stat()`.
    pub fn metadata(path: impl AsRef<Path>) -> io::Result<fs::Metadata> {
        let path = path.as_ref();
        fs::metadata(path).map_err(|e| naming(e, false, path, None))
    }

    /// `os.listdir()`.
    pub fn read_dir(path: impl AsRef<Path>) -> io::Result<fs::ReadDir> {
        let path = path.as_ref();
        #[cfg(test)]
        super::synced::note_listing();
        fs::read_dir(path).map_err(|e| naming(e, false, path, None))
    }

    /// `Path.mkdir()`.
    pub fn create_dir(path: impl AsRef<Path>) -> io::Result<()> {
        let path = path.as_ref();
        fs::create_dir(path).map_err(|e| naming(e, false, path, None))
    }

    /// `Path.mkdir(parents=True, exist_ok=True)`: the error names the folder that could not be made.
    pub fn create_dir_all(path: impl AsRef<Path>) -> io::Result<()> {
        let path = path.as_ref();
        let made = match fs::create_dir(path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => match path.parent().filter(|p| !p.as_os_str().is_empty()) {
                Some(up) => {
                    create_dir_all(up)?;
                    fs::create_dir(path)
                }
                None => Err(e),
            },
            other => other,
        };
        match made {
            Err(e) if !path.is_dir() => Err(naming(e, false, path, None)),
            _ => Ok(()),
        }
    }

    /// `Path.unlink()`.
    pub fn remove_file(path: impl AsRef<Path>) -> io::Result<()> {
        let path = path.as_ref();
        fs::remove_file(path).map_err(|e| naming(e, false, path, None))
    }

    /// `Path.rmdir()`.
    pub fn remove_dir(path: impl AsRef<Path>) -> io::Result<()> {
        let path = path.as_ref();
        fs::remove_dir(path).map_err(|e| naming(e, false, path, None))
    }

    /// `os.replace(from, to)`: the error names both.
    pub fn rename(from: impl AsRef<Path>, to: impl AsRef<Path>) -> io::Result<()> {
        let (from, to) = (from.as_ref(), to.as_ref());
        fs::rename(from, to).map_err(|e| naming(e, false, from, Some(to)))
    }
}

/// Python's `repr()` of a string: single quotes unless it holds one and no double quote, backslashes and control
/// characters escaped.
fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => out.push_str(&format!("\\x{:02x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn name_of(path: &Path) -> String {
    path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

/// The parent folder, with Python's conventions: `.` for a bare name, the root for the root.
pub fn parent(path: &Path) -> PathBuf {
    match path.parent() {
        Some(p) if p.as_os_str().is_empty() => PathBuf::from("."),
        Some(p) => p.to_path_buf(),
        None => path.to_path_buf(),
    }
}

/// Python's non-strict `Path.resolve()`: absolute, links followed as far as the path exists, the rest kept.
pub fn resolve(path: &Path) -> Result<PathBuf> {
    let abs = if path.is_absolute() { path.to_path_buf() } else { std::env::current_dir()?.join(path) };
    Ok(follow(&abs, 0)?)
}

fn follow(abs: &Path, depth: usize) -> io::Result<PathBuf> {
    let mut out = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::Prefix(_) | Component::RootDir => out.push(comp.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(name) => {
                let next = out.join(name);
                match fs::symlink_metadata(&next) {
                    Ok(m) if m.file_type().is_symlink() => {
                        if depth >= 40 {
                            return Err(eio(format!("Too many levels of links at {}. Remove the loop and retry.", next.shown())));
                        }
                        let target = fs::read_link(&next)?;
                        out = follow(&out.join(target), depth + 1)?;
                    }
                    _ => out = next,
                }
            }
        }
    }
    Ok(out)
}

/// `root/rel`, refused when a link leads it anywhere else.
pub fn contained(root: &Path, rel: &str) -> Result<PathBuf> {
    let path = root.join(rel);
    let base = resolve(root)?;
    let resolved = resolve(&path)?;
    if resolved != base.join(rel) || !resolved.starts_with(&base) {
        return Err(Error::Invalid(format!("Invalid destination {}. Remove links and retry.", path.shown())));
    }
    Ok(path)
}

#[cfg(unix)]
fn pathconf(path: &Path, name: libc::c_int) -> i64 {
    use std::os::unix::ffi::OsStrExt;
    let Ok(c) = std::ffi::CString::new(path.as_os_str().as_bytes()) else { return -1 };
    // SAFETY: a valid NUL-terminated path; pathconf only reads it.
    unsafe { libc::pathconf(c.as_ptr(), name) as i64 }
}

#[cfg(windows)]
fn windows_path_limit() -> i64 {
    use std::sync::OnceLock;
    use windows_sys::Win32::System::Registry::{RegGetValueW, HKEY_LOCAL_MACHINE, RRF_RT_REG_DWORD};
    static LIMIT: OnceLock<i64> = OnceLock::new();
    *LIMIT.get_or_init(|| {
        let key: Vec<u16> = "SYSTEM\\CurrentControlSet\\Control\\FileSystem\0".encode_utf16().collect();
        let value: Vec<u16> = "LongPathsEnabled\0".encode_utf16().collect();
        let mut data: u32 = 0;
        let mut size = std::mem::size_of::<u32>() as u32;
        // SAFETY: NUL-terminated wide strings and a DWORD-sized output buffer.
        let status = unsafe {
            RegGetValueW(HKEY_LOCAL_MACHINE, key.as_ptr(), value.as_ptr(), RRF_RT_REG_DWORD, std::ptr::null_mut(),
                         (&mut data as *mut u32).cast(), &mut size)
        };
        if status == 0 && data == 1 { 32767 } else { 260 }
    })
}

/// Check each component of `rel` below `root` against the filesystem's name and path limits before anything
/// probes or creates it.
pub fn check_names(root: &Path, rel: &str) -> Result<()> {
    let root = std::path::absolute(root)?;
    #[cfg(windows)]
    let (mut limit, mut path_limit, mut parent): (i64, i64, Option<PathBuf>) = (255, windows_path_limit(), None);
    #[cfg(unix)]
    let (mut limit, mut path_limit, mut parent) = {
        let mut p = root.clone();
        while !p.exists() {
            match p.parent() {
                Some(up) => p = up.to_path_buf(),
                None => break,
            }
        }
        let limits = (pathconf(&p, libc::_PC_NAME_MAX), pathconf(&p, libc::_PC_PATH_MAX));
        (limits.0, limits.1, (p == root).then_some(p))
    };
    let size = |value: &str| -> i64 {
        if cfg!(windows) { value.encode_utf16().count() as i64 } else { value.len() as i64 }
    };
    let text = root.to_string_lossy();
    let mut length = size(text.trim_end_matches(std::path::MAIN_SEPARATOR));
    for name in rel.split('/') {
        length += 1 + size(name);
        if 0 < path_limit && path_limit <= length {
            // PATH_MAX includes the terminating NUL.
            return Err(Error::PathLimit(format!(
                "Destination path exceeds the filesystem limit of {path_limit}. \
                 Shorten the source path or move the store closer to the filesystem root and retry."
            )));
        }
        if 0 < limit && limit < size(name) {
            return Err(Error::PathLimit(format!(
                "Destination name exceeds the filesystem limit of {limit}. Shorten the source name or version and retry."
            )));
        }
        // Descendants of a new directory inherit its filesystem. Existing subdirectories may be mount points
        // with a different component limit.
        if let Some(p) = parent.take() {
            let next = p.join(name);
            if next.is_dir() {
                #[cfg(unix)]
                {
                    limit = pathconf(&next, libc::_PC_NAME_MAX);
                    path_limit = pathconf(&next, libc::_PC_PATH_MAX);
                }
                parent = Some(next);
            }
        }
    }
    let _ = (&mut limit, &mut path_limit);
    Ok(())
}

/// What folders held when first asked about, so that a batch confirms the absence of each of its documents from one
/// listing of a large version folder instead of listing it again for every document.
#[derive(Default)]
pub struct Listings(std::cell::RefCell<std::collections::HashMap<PathBuf, std::collections::HashSet<String>>>);

impl Listings {
    /// [`lookup`], its "not found" confirmed by the kept listing. A kept listing that disagrees may be old, and a
    /// folder that can't be listed decides nothing: both are looked at afresh.
    pub fn lookup(&self, path: &Path) -> io::Result<Option<fs::Metadata>> {
        match fs::metadata(path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound && self.lacks(path) => Ok(None),
            Ok(m) => Ok(Some(m)),
            Err(_) => lookup(path),
        }
    }

    pub fn exists(&self, path: &Path) -> io::Result<bool> {
        Ok(self.lookup(path)?.is_some())
    }

    pub fn is_file(&self, path: &Path) -> io::Result<bool> {
        Ok(self.lookup(path)?.is_some_and(|m| m.is_file()))
    }

    fn lacks(&self, path: &Path) -> bool {
        let up = parent(path);
        let mut kept = self.0.borrow_mut();
        if !kept.contains_key(&up) {
            let names = os::read_dir(&up)
                .and_then(|entries| entries.map(|e| Ok(e?.file_name().to_string_lossy().into_owned())).collect());
            let Ok(names) = names else { return false };
            kept.insert(up.clone(), names);
        }
        !kept[&up].contains(&name_of(path))
    }

    /// Forget every listing: a publication changed the folders.
    pub fn clear(&self) {
        self.0.borrow_mut().clear();
    }
}

fn listed(folder: &Path, name: &str) -> io::Result<bool> {
    for entry in os::read_dir(folder)? {
        if entry?.file_name().to_string_lossy() == name {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Accept a "not found" for `path` only when a listing of its parent agrees; a missing parent folder counts as
/// absence too, once its own absence is confirmed the same way. Otherwise an error, so recovery keeps everything
/// journalled.
/// `_lookup_error` is the "not found" being checked (Python keeps it as the cause, which its message leaves out).
pub fn confirmed_missing(path: &Path, _lookup_error: io::Error) -> io::Result<()> {
    let up = parent(path);
    let name = name_of(path);
    let misreported = || errno_eio(format!("{} was reported missing but is listed. Check the storage and retry", path.shown()));
    match listed(&up, &name) {
        Ok(true) => Err(misreported()),
        Ok(false) => Ok(()),
        Err(missing) if missing.kind() == io::ErrorKind::NotFound => {
            if up.parent().is_some() && confirmed_missing(&up, missing).is_err() {
                // The folder is listed above it: misreported, or just created by another writer (a new store).
                // One more look settles either case: decide on what the folder holds now.
                if listed(&up, &name)? {
                    return Err(misreported());
                }
            }
            Ok(())
        }
        Err(e) => Err(e),
    }
}

/// After a "not found": whether the file may exist anyway (its folder lists it, or cannot be listed).
pub fn maybe_present(path: &Path) -> bool {
    match listed(&parent(path), &name_of(path)) {
        Ok(found) => found,
        Err(e) => e.kind() != io::ErrorKind::NotFound,
    }
}

/// `stat` that never trusts a lone "not found": `None` only when a listing agrees (or for a dangling link).
pub fn lookup(path: &Path) -> io::Result<Option<fs::Metadata>> {
    match fs::metadata(path) {
        Ok(m) => Ok(Some(m)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            if fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink()) {
                return Ok(None);
            }
            confirmed_missing(path, e)?;
            Ok(None)
        }
        Err(e) if e.kind() == io::ErrorKind::NotADirectory => Ok(None),
        Err(e) => Err(e),
    }
}

pub fn exists(path: &Path) -> io::Result<bool> {
    Ok(lookup(path)?.is_some())
}

pub fn is_dir(path: &Path) -> io::Result<bool> {
    Ok(lookup(path)?.is_some_and(|m| m.is_dir()))
}

pub fn is_file(path: &Path) -> io::Result<bool> {
    Ok(lookup(path)?.is_some_and(|m| m.is_file()))
}

/// Python `Path.exists()`: false for a missing path, an error only for other failures.
pub fn plain_exists(path: &Path) -> io::Result<bool> {
    match fs::metadata(path) {
        Ok(_) => Ok(true),
        Err(e) if matches!(e.kind(), io::ErrorKind::NotFound | io::ErrorKind::NotADirectory) => Ok(false),
        Err(e) => Err(e),
    }
}

/// Whether the journal is confirmed gone; any doubt keeps the stages it may need.
pub fn journal_absent(pending: &Path) -> bool {
    matches!(plain_exists(pending), Ok(false)) && matches!(listed(&parent(pending), &name_of(pending)), Ok(false))
}

/// sha256 of a file, lowercase hex.
pub fn file_hash(path: &Path) -> io::Result<String> {
    let mut file = os::open(path)?;
    let mut ctx = ring::digest::Context::new(&ring::digest::SHA256);
    let mut buf = vec![0u8; 1 << 16];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        ctx.update(&buf[..n]);
    }
    Ok(hex(ctx.finish().as_ref()))
}

pub fn sha256_hex(data: &[u8]) -> String {
    hex(ring::digest::digest(&ring::digest::SHA256, data).as_ref())
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// `n` random bytes as lowercase hex (Python `secrets.token_hex(n)`).
pub fn token_hex(n: usize) -> String {
    use ring::rand::SecureRandom;
    let mut bytes = vec![0u8; n];
    ring::rand::SystemRandom::new().fill(&mut bytes).expect("the system random source failed");
    hex(&bytes)
}

/// Check an atomic write of `path` and return its same-folder temporary path.
pub fn check_write(path: &Path) -> Result<PathBuf> {
    let up = parent(path);
    let tmp = up.join(format!(".stage-{}", token_hex(16)));
    check_names(&up, &name_of(path))?;
    check_names(&up, &name_of(&tmp))?;
    Ok(tmp)
}

#[cfg(unix)]
fn mode_of(m: &fs::Metadata) -> u32 {
    use std::os::unix::fs::PermissionsExt;
    m.permissions().mode()
}

#[cfg(windows)]
fn mode_of(m: &fs::Metadata) -> u32 {
    if m.permissions().readonly() { 0o444 } else { 0o666 }
}

/// Python `Path.chmod(mode)`: the permission bits on Unix, the read-only attribute on Windows.
pub fn set_mode(path: &Path, mode: u32) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(mode))
    }
    #[cfg(windows)]
    {
        let mut perms = fs::metadata(path)?.permissions();
        perms.set_readonly(mode & 0o200 == 0);
        fs::set_permissions(path, perms)
    }
}

/// Write `data` to a new temporary beside `path`, synced. With `digest` (an original), the copy is verified
/// against it and made read-only. The caller renames or discards the temporary.
pub fn prepare_write(path: &Path, data: Data, digest: &str) -> Result<PathBuf> {
    let tmp = check_write(path)?;
    os::create_dir_all(parent(path))?;
    let mut file = os::create_new(&tmp)?;
    let written = (|| -> io::Result<u32> {
        let mode = mode_of(&file.metadata()?) & 0o444;
        if !digest.is_empty() && cfg!(unix) {
            // Keep staging private even when repairing a more restrictive original.
            set_mode(&tmp, 0o600)?;
        }
        match data {
            Data::File(source) => {
                io::copy(&mut os::open(source)?, &mut file)?;
            }
            Data::Bytes(bytes) => file.write_all(bytes)?,
        }
        file.flush()?;
        #[cfg(test)]
        synced::note(path); // named as the file it becomes
        file.sync_all()?;
        Ok(mode)
    })();
    drop(file);
    let mut mode = match written {
        Ok(mode) => mode,
        Err(e) => {
            let _ = discard_write(&tmp);
            return Err(e.into());
        }
    };
    if !digest.is_empty() {
        let verified = (|| -> io::Result<()> {
            if file_hash(&tmp)? != digest {
                return Err(eio(format!("Original verification failed for {}. Check the disk and retry.", path.shown())));
            }
            if let Data::File(source) = data {
                mode &= mode_of(&os::metadata(source)?);
            }
            set_mode(&tmp, mode)
        })();
        if let Err(e) = verified {
            let _ = discard_write(&tmp);
            return Err(e.into());
        }
    }
    Ok(tmp)
}

/// Put a file's bytes on the disk, so that a power cut can't leave it empty behind a journal that names it.
pub fn sync_file(path: &Path) -> io::Result<()> {
    #[cfg(test)]
    synced::note(path);
    // Windows flushes only through a handle that can write.
    fs::OpenOptions::new().read(true).write(cfg!(windows)).open(path)?.sync_all()
}

/// Put a folder's entries on the disk where the platform can (Windows has no such call, and some network
/// filesystems refuse it: the journalled files themselves are synced either way).
pub fn sync_dir(path: &Path) {
    #[cfg(test)]
    synced::note(path);
    if cfg!(unix) {
        let _ = fs::File::open(path).and_then(|f| f.sync_all());
    }
}

/// The files and folders this thread synced, in order, and how many folders it listed.
#[cfg(test)]
pub mod synced {
    use std::path::{Path, PathBuf};
    thread_local! {
        static PATHS: std::cell::RefCell<Vec<PathBuf>> = const { std::cell::RefCell::new(Vec::new()) };
        static LISTINGS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    }

    pub fn note_listing() {
        LISTINGS.set(LISTINGS.get() + 1);
    }

    /// How many folder listings this thread made since the last call.
    pub fn take_listings() -> usize {
        LISTINGS.replace(0)
    }

    pub fn note(path: &Path) {
        PATHS.with(|p| p.borrow_mut().push(path.into()));
    }

    pub fn take() -> Vec<PathBuf> {
        PATHS.with(|p| std::mem::take(&mut *p.borrow_mut()))
    }
}

/// Remove a temporary from `prepare_write` if it is still there.
pub fn discard_write(tmp: &Path) -> io::Result<()> {
    if plain_exists(tmp)? {
        set_mode(tmp, 0o600)?;
        os::remove_file(tmp)?;
    }
    Ok(())
}

/// Rename a prepared original into place, keeping it read-only.
pub fn publish_original(tmp: &Path, path: &Path) -> io::Result<()> {
    if plain_exists(path)? {
        set_mode(tmp, mode_of(&os::metadata(tmp)?) & mode_of(&os::metadata(path)?) & 0o444)?;
        if cfg!(windows) {
            set_mode(path, 0o600)?;
        }
    }
    os::rename(tmp, path)
}

/// Replace `path` with `data` atomically (with `digest`: an original, verified and read-only).
pub fn atomic_write(path: &Path, data: Data, digest: &str) -> Result<()> {
    let tmp = prepare_write(path, data, digest)?;
    let done = if digest.is_empty() { os::rename(&tmp, path) } else { publish_original(&tmp, path) };
    match done {
        Ok(()) => Ok(discard_write(&tmp)?),
        Err(e) => {
            let _ = discard_write(&tmp);
            Err(e.into())
        }
    }
}

/// Remove a file, accepting "not found" only when confirmed. On Windows a read-only file is made writable first.
pub fn remove_file_confirmed(path: &Path) -> io::Result<()> {
    if cfg!(windows) && exists(path)? {
        set_mode(path, 0o600)?;
    }
    match os::remove_file(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => confirmed_missing(path, e),
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_in_messages_use_the_platform_separator_as_python_printed_them() {
        let path = Path::new("store").join("md").join("docs/acme/widget").join("v1/manifest.tsv");
        let want = if cfg!(windows) { r"store\md\docs\acme\widget\v1\manifest.tsv" } else { "store/md/docs/acme/widget/v1/manifest.tsv" };
        assert_eq!(path.shown(), want);
    }

    #[cfg(unix)]
    #[test]
    fn os_errors_read_as_python_prints_them() {
        let full = io::Error::from_raw_os_error(libc::ENOSPC);
        assert_eq!(py_os_error(&full, None), "[Errno 28] No space left on device");
        let denied = io::Error::from_raw_os_error(libc::EACCES);
        assert_eq!(py_os_error(&denied, Some(Path::new("/s/it's"))), "[Errno 13] Permission denied: \"/s/it's\"");
        assert_eq!(py_os_error(&denied, Some(Path::new("/s/a\tb"))), "[Errno 13] Permission denied: '/s/a\\tb'");
        assert_eq!(py_os_error(&eio("Could not read it."), None), "Could not read it.");
    }

    #[test]
    fn contained_refuses_a_link_out_of_the_root() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("root");
        fs::create_dir_all(root.join("a")).unwrap();
        assert!(contained(&root, "a/b.md").is_ok());
        assert!(contained(&root, "new/folder/x").is_ok());
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(tmp.path(), root.join("out")).unwrap();
            std::os::unix::fs::symlink(tmp.path().join("nowhere"), root.join("dangling")).unwrap();
            for rel in ["out/x", "dangling", "dangling/x"] {
                let err = contained(&root, rel).unwrap_err().to_string();
                assert!(err.starts_with("Invalid destination") && err.ends_with("Remove links and retry."), "{err}");
            }
        }
    }

    #[test]
    fn resolve_follows_links_and_keeps_missing_parts() {
        let tmp = tempfile::tempdir().unwrap();
        let real = resolve(tmp.path()).unwrap();
        assert_eq!(resolve(&tmp.path().join("x/../y/z")).unwrap(), real.join("y/z"));
        #[cfg(unix)]
        {
            fs::create_dir(real.join("target")).unwrap();
            std::os::unix::fs::symlink("target", real.join("link")).unwrap();
            assert_eq!(resolve(&real.join("link/new")).unwrap(), real.join("target/new"));
            assert_eq!(resolve(&real.join("link/..")).unwrap(), real);
        }
    }

    #[test]
    fn names_over_the_filesystem_limit_are_refused() {
        let tmp = tempfile::tempdir().unwrap();
        assert!(check_names(tmp.path(), "a/b/c").is_ok());
        let long = "x".repeat(300);
        let err = check_names(tmp.path(), &format!("a/{long}")).unwrap_err();
        assert!(matches!(err, Error::PathLimit(_)), "{err}");
        let deep = vec!["y".repeat(200); 40].join("/");
        assert!(matches!(check_names(tmp.path(), &deep).unwrap_err(), Error::PathLimit(m) if m.contains("path exceeds")));
    }

    /// Names below `root` whose path (`root`, then `\` and a name for each) is `units` UTF-16 units long.
    #[cfg(windows)]
    fn windows_rel(root: &Path, units: i64) -> String {
        let mut room = units - root.to_string_lossy().trim_end_matches('\\').encode_utf16().count() as i64;
        let mut names = Vec::new();
        while room > 0 {
            let mut cost = room.min(201); // a separator and up to 200 units
            if room - cost == 1 {
                cost -= 1; // never leave a part too short for a separator and one unit
            }
            names.push("é".repeat(cost as usize - 1)); // one UTF-16 unit, two UTF-8 bytes
            room -= cost;
        }
        names.join("/")
    }

    #[cfg(windows)]
    #[test]
    fn windows_limits_count_utf16_units() {
        let tmp = tempfile::tempdir().unwrap();
        let root = std::path::absolute(tmp.path()).unwrap();
        // A name: at most 255 UTF-16 units, whatever its UTF-8 length. '𝄞' is two units (four bytes).
        assert!(check_names(&root, &"é".repeat(255)).is_ok());
        assert!(check_names(&root, &"\u{1D11E}".repeat(127)).is_ok());
        let err = check_names(&root, &"\u{1D11E}".repeat(128)).unwrap_err();
        assert!(matches!(&err, Error::PathLimit(m) if m.contains("name exceeds the filesystem limit of 255")), "{err}");
        // A path: under MAX_PATH (260), or 32767 with long paths enabled, the terminating NUL included.
        let limit = windows_path_limit();
        assert!(limit == 260 || limit == 32767, "{limit}");
        assert!(check_names(&root, &windows_rel(&root, limit - 1)).is_ok());
        let err = check_names(&root, &windows_rel(&root, limit)).unwrap_err();
        assert!(matches!(&err, Error::PathLimit(m) if m.contains(&format!("path exceeds the filesystem limit of {limit}"))), "{err}");
    }

    #[cfg(unix)]
    #[test]
    fn errors_name_their_files_as_python_does() {
        let tmp = tempfile::tempdir().unwrap();
        let gone = tmp.path().join("gone");
        let err = os::read(&gone).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::NotFound);
        assert_eq!(filename(&err), Some(gone.as_path()));
        assert_eq!(os_code(&err), Some(libc::ENOENT));
        assert_eq!(py_os_error(&err, None), format!("[Errno 2] No such file or directory: '{}'", gone.display()));
        fs::create_dir(tmp.path().join("dir")).unwrap();
        let err = os::rename(tmp.path().join("f"), tmp.path().join("dir")).unwrap_err();
        assert_eq!(py_os_error(&err, None), format!("[Errno 2] No such file or directory: '{}' -> '{}'",
                                                    tmp.path().join("f").display(), tmp.path().join("dir").display()));
        // mkdir -p names the folder that could not be made.
        fs::write(tmp.path().join("file"), b"").unwrap();
        let err = os::create_dir_all(tmp.path().join("file/a/b")).unwrap_err();
        assert_eq!(filename(&err), Some(tmp.path().join("file/a/b").as_path())); // ENOTDIR: no parent is tried
        if unsafe { libc::geteuid() } != 0 {
            let locked = tmp.path().join("locked");
            fs::create_dir(&locked).unwrap();
            set_mode(&locked, 0o555).unwrap();
            let err = os::create_dir_all(locked.join("a/b")).unwrap_err();
            set_mode(&locked, 0o755).unwrap();
            assert_eq!(filename(&err), Some(locked.join("a").as_path()));
        }
        os::create_dir_all(tmp.path().join("x/y/z")).unwrap();
        os::create_dir_all(tmp.path().join("x/y/z")).unwrap();
        assert_eq!(errno_eio("Check it.").to_string(), "[Errno 5] Check it.");
        assert_eq!(errno_enoent("Missing staged Markdown", Path::new("/s/.doc")).to_string(),
                   "[Errno 2] Missing staged Markdown: '/s/.doc'");
        assert_eq!(Error::Io(io::Error::from_raw_os_error(libc::EIO)).to_string(), "[Errno 5] Input/output error");
    }

    #[test]
    fn a_missing_file_is_confirmed_by_its_listing() {
        let tmp = tempfile::tempdir().unwrap();
        let file = tmp.path().join("f");
        assert!(confirmed_missing(&file, io::Error::from(io::ErrorKind::NotFound)).is_ok());
        assert!(confirmed_missing(&tmp.path().join("gone/deeper/f"), io::Error::from(io::ErrorKind::NotFound)).is_ok());
        fs::write(&file, b"").unwrap();
        // A "not found" for a listed file is a misreport: an error, never absence.
        assert!(confirmed_missing(&file, io::Error::from(io::ErrorKind::NotFound)).unwrap_err().to_string().contains("reported missing but is listed"));
        assert!(maybe_present(&file) && !maybe_present(&tmp.path().join("other")));
        assert!(!journal_absent(&file) && journal_absent(&tmp.path().join("other")));
    }

    #[test]
    fn a_batch_confirms_absences_from_one_listing() {
        let tmp = tempfile::tempdir().unwrap();
        let listings = Listings::default();
        synced::take_listings();
        for i in 0..50 {
            assert!(!listings.exists(&tmp.path().join(format!("{i}"))).unwrap());
        }
        assert_eq!(synced::take_listings(), 1);
        // A file that appeared since is found (its lookup decides), and one that went is confirmed gone afresh.
        fs::write(tmp.path().join("new"), b"").unwrap();
        assert!(listings.is_file(&tmp.path().join("new")).unwrap());
        listings.clear();
        assert!(!listings.exists(&tmp.path().join("1")).unwrap());
        fs::remove_file(tmp.path().join("new")).unwrap();
        synced::take_listings();
        assert!(!listings.exists(&tmp.path().join("new")).unwrap());
        assert_eq!(synced::take_listings(), 1);
        assert!(!listings.exists(&tmp.path().join("no/folder/x")).unwrap());
    }

    #[test]
    fn atomic_writes_of_originals_are_verified_and_read_only() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("sub/orig.pdf");
        let digest = sha256_hex(b"bytes");
        atomic_write(&path, Data::Bytes(b"bytes"), &digest).unwrap();
        assert_eq!(fs::read(&path).unwrap(), b"bytes");
        assert!(fs::metadata(&path).unwrap().permissions().readonly());
        let err = atomic_write(&tmp.path().join("bad"), Data::Bytes(b"other"), &digest).unwrap_err();
        assert!(err.to_string().contains("Original verification failed"));
        let left: Vec<_> = fs::read_dir(tmp.path()).unwrap().map(|e| e.unwrap().file_name()).collect();
        assert_eq!(left, vec![std::ffi::OsString::from("sub")]); // no temporary left behind
        atomic_write(&tmp.path().join("plain"), Data::Bytes(b"a"), "").unwrap();
        atomic_write(&tmp.path().join("plain"), Data::Bytes(b"b"), "").unwrap();
        assert_eq!(fs::read(tmp.path().join("plain")).unwrap(), b"b");
        assert_eq!(token_hex(16).len(), 32);
    }
}
