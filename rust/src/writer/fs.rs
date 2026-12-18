//! Filesystem helpers shared by the writer: confirmed lookups (a share can misreport one "not found"), path
//! containment, filesystem name limits, and atomic writes through `.stage-<hex>` temporaries.

use super::{Error, Result};
use std::fs::{self, OpenOptions};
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

/// A "not found" error with a plain message (Python `FileNotFoundError(errno.ENOENT, ...)`).
pub fn not_found(msg: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::NotFound, msg.into())
}

/// `str(OSError)` as Python prints an operating system error: `[Errno 28] No space left on device`, with
/// `: '<path>'` when the path is known (`[WinError 5] Access is denied` on Windows). Errors docrag made itself keep
/// their own sentence.
pub fn py_os_error(e: &io::Error, path: Option<&Path>) -> String {
    let Some(code) = e.raw_os_error() else { return e.to_string() };
    let message = io::Error::from_raw_os_error(code).to_string();
    let message = message.strip_suffix(&format!(" (os error {code})")).unwrap_or(&message);
    let (kind, message) = if cfg!(windows) { ("WinError", message.trim_end_matches('.')) } else { ("Errno", message) };
    match path {
        Some(path) => format!("[{kind} {code}] {message}: {}", py_repr(&path.to_string_lossy())),
        None => format!("[{kind} {code}] {message}"),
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

fn listed(folder: &Path, name: &str) -> io::Result<bool> {
    for entry in fs::read_dir(folder)? {
        if entry?.file_name().to_string_lossy() == name {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Accept a "not found" for `path` only when a listing of its parent agrees; a missing parent folder counts as
/// absence too, once its own absence is confirmed the same way. Otherwise an error, so recovery keeps everything
/// journalled.
pub fn confirmed_missing(path: &Path, err: io::Error) -> io::Result<()> {
    let up = parent(path);
    let name = name_of(path);
    let misreported = || eio(format!("{} was reported missing but is listed. Check the storage and retry ({err})", path.shown()));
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
    let mut file = fs::File::open(path)?;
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
    fs::create_dir_all(parent(path))?;
    let mut file = OpenOptions::new().write(true).create_new(true).open(&tmp)?;
    let written = (|| -> io::Result<u32> {
        let mode = mode_of(&file.metadata()?) & 0o444;
        if !digest.is_empty() && cfg!(unix) {
            // Keep staging private even when repairing a more restrictive original.
            set_mode(&tmp, 0o600)?;
        }
        match data {
            Data::File(source) => {
                io::copy(&mut fs::File::open(source)?, &mut file)?;
            }
            Data::Bytes(bytes) => file.write_all(bytes)?,
        }
        file.flush()?;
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
                mode &= mode_of(&fs::metadata(source)?);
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

/// Remove a temporary from `prepare_write` if it is still there.
pub fn discard_write(tmp: &Path) -> io::Result<()> {
    if plain_exists(tmp)? {
        set_mode(tmp, 0o600)?;
        fs::remove_file(tmp)?;
    }
    Ok(())
}

/// Rename a prepared original into place, keeping it read-only.
pub fn publish_original(tmp: &Path, path: &Path) -> io::Result<()> {
    if plain_exists(path)? {
        set_mode(tmp, mode_of(&fs::metadata(tmp)?) & mode_of(&fs::metadata(path)?) & 0o444)?;
        if cfg!(windows) {
            set_mode(path, 0o600)?;
        }
    }
    fs::rename(tmp, path)
}

/// Replace `path` with `data` atomically (with `digest`: an original, verified and read-only).
pub fn atomic_write(path: &Path, data: Data, digest: &str) -> Result<()> {
    let tmp = prepare_write(path, data, digest)?;
    let done = if digest.is_empty() { fs::rename(&tmp, path) } else { publish_original(&tmp, path) };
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
    match fs::remove_file(path) {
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

    #[test]
    fn a_missing_file_is_confirmed_by_its_listing() {
        let tmp = tempfile::tempdir().unwrap();
        let file = tmp.path().join("f");
        assert!(confirmed_missing(&file, not_found("x")).is_ok());
        assert!(confirmed_missing(&tmp.path().join("gone/deeper/f"), not_found("x")).is_ok());
        fs::write(&file, b"").unwrap();
        // A "not found" for a listed file is a misreport: an error, never absence.
        assert!(confirmed_missing(&file, not_found("x")).unwrap_err().to_string().contains("reported missing but is listed"));
        assert!(maybe_present(&file) && !maybe_present(&tmp.path().join("other")));
        assert!(!journal_absent(&file) && journal_absent(&tmp.path().join("other")));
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
