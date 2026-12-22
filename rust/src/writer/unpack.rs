//! Archive unpacking for the writer: `.zip`, `.tar.gz`/`.tgz` and `.tar.zst`/`.tzst`.
//!
//! A port of docrag 0.4's `cli._unpack` (with `_members`, `_check_limits` and `_check_inodes`): the same limits,
//! checks, member names, member order and messages. The ZIP and TAR readers follow CPython's `zipfile` and
//! `tarfile` (3.13), so an archive that Python accepts unpacks to the same files here, and one it refuses is
//! refused here with the same sentence. Corrupt archives give "Cannot unpack archive. Check the archive and retry."
//! followed by a detail that names the problem.
//!
//! Known difference: sparse TAR members (GNU `S` headers or `GNU.sparse.*` PAX records) are refused here; Python
//! fills their holes.

use crate::writer::fs::Shown;
use std::collections::HashMap;
use std::fmt;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};

use crate::store;

/// Default `max_archive_files`.
pub const MAX_MEMBERS: u64 = 1_000_000;
/// Default `max_unpacked_gb`.
pub const MAX_GB: u64 = 64;
const MAX_RATIO: u128 = 1000;
/// Figures that Markdown members may link to; unpacked beside them but not returned (0.4's store.py IMAGE_EXTS).
pub(super) const IMAGE_EXTS: [&str; 6] = ["png", "jpg", "jpeg", "webp", "bmp", "gif"];
const ARCHIVE_ERROR: &str = "Cannot unpack archive. Check the archive and retry.";

#[derive(Clone, Copy, Debug)]
pub struct Limits {
    /// Most entries per archive, counting folders, links and skipped files.
    pub files: u64,
    /// Most unpacked bytes per archive, in GiB.
    pub gb: u64,
}

impl Default for Limits {
    fn default() -> Self {
        Limits { files: MAX_MEMBERS, gb: MAX_GB }
    }
}

/// Free space as the operating system reports it (tests substitute their own).
pub trait Space {
    /// Bytes available to this user on the file system holding `path`.
    fn free_bytes(&self, path: &Path) -> io::Result<u64>;
    /// `(total, available)` inodes, or `None` where the platform does not count them.
    fn inodes(&self, path: &Path) -> io::Result<Option<(u64, i64)>>;
}

pub struct SystemSpace;

impl Space for SystemSpace {
    #[cfg(unix)]
    fn free_bytes(&self, path: &Path) -> io::Result<u64> {
        let s = statvfs(path)?;
        Ok((s.f_bavail as u64).saturating_mul(s.f_frsize as u64))
    }

    #[cfg(windows)]
    fn free_bytes(&self, path: &Path) -> io::Result<u64> {
        use std::os::windows::ffi::OsStrExt;
        use windows_sys::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;
        let wide: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
        let mut free = 0u64;
        // SAFETY: a NUL-terminated path and a valid out pointer; the other outputs are optional.
        let ok = unsafe { GetDiskFreeSpaceExW(wide.as_ptr(), &mut free, std::ptr::null_mut(), std::ptr::null_mut()) };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(free)
    }

    #[cfg(unix)]
    fn inodes(&self, path: &Path) -> io::Result<Option<(u64, i64)>> {
        let s = statvfs(path)?;
        Ok(Some((s.f_files as u64, s.f_favail as i64)))
    }

    #[cfg(not(unix))]
    fn inodes(&self, _path: &Path) -> io::Result<Option<(u64, i64)>> {
        Ok(None)
    }
}

#[cfg(unix)]
fn statvfs(path: &Path) -> io::Result<libc::statvfs> {
    use std::os::unix::ffi::OsStrExt;
    let c = std::ffi::CString::new(path.as_os_str().as_bytes()).map_err(io::Error::other)?;
    let mut s = std::mem::MaybeUninit::<libc::statvfs>::zeroed();
    // SAFETY: a NUL-terminated path and a buffer of the right type.
    if unsafe { libc::statvfs(c.as_ptr(), s.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: statvfs filled it.
    Ok(unsafe { s.assume_init() })
}

/// One unpacked archive.
#[derive(Debug, Default)]
pub struct Unpacked {
    /// `(store-relative name, unpacked file)` of every member docrag converts, sorted by name.
    pub members: Vec<(String, PathBuf)>,
    /// Skipped links, one sentence each.
    pub warnings: Vec<String>,
}

/// Unpacks `archive` into `into` (created as needed) under the store-relative `prefix` ("" or ending in "/").
///
/// Every entry is counted and checked before the first file is written; figures are unpacked but not returned.
/// `roots` are the store folders (md/ and raw/) whose free inodes must also cover the batch; `reserved` carries
/// inode charges across the archives of one batch (start with an empty map).
pub fn unpack(
    archive: &Path,
    prefix: &str,
    into: &Path,
    limits: Limits,
    roots: &[PathBuf],
    reserved: &mut HashMap<u64, u64>,
    space: &dyn Space,
) -> Result<Unpacked, String> {
    let mut out = Unpacked::default();
    unpack_inner(archive, prefix, into, limits, roots, reserved, space, &mut out).map_err(|e| e.to_string())?;
    out.members.sort();
    Ok(out)
}

/// Free space the tests choose, so the space checks can be compared with docrag 0.4's.
struct Assumed {
    bytes: Option<u64>,
    inodes: Option<i64>,
}

impl Space for Assumed {
    fn free_bytes(&self, path: &Path) -> io::Result<u64> {
        self.bytes.map_or_else(|| SystemSpace.free_bytes(path), Ok)
    }

    fn inodes(&self, path: &Path) -> io::Result<Option<(u64, i64)>> {
        self.inodes.map_or_else(|| SystemSpace.inodes(path), |n| Ok(Some((u64::MAX, n))))
    }
}

/// `docrag writer-unpack`: `{"members": [[name, path], ...], "warnings": [...]}`.
#[allow(clippy::too_many_arguments)]
pub fn run_cli(
    archive: &Path,
    dest: &Path,
    prefix: &str,
    files: u64,
    gb: u64,
    roots: &[PathBuf],
    free_bytes: Option<u64>,
    free_inodes: Option<i64>,
) -> Result<String, String> {
    let space = Assumed { bytes: free_bytes, inodes: free_inodes };
    let done = unpack(archive, prefix, dest, Limits { files, gb }, roots, &mut HashMap::new(), &space)?;
    let members: Vec<_> = done.members.iter().map(|(n, p)| serde_json::json!([n, p.to_string_lossy()])).collect();
    Ok(serde_json::json!({"members": members, "warnings": done.warnings}).to_string())
}

// ---------------------------------------------------------------------------------------------------------------
// Errors

/// The three kinds of failure docrag 0.4 reported differently.
#[derive(Debug)]
enum Fail {
    /// A plain sentence (Python's ValueError).
    Value(String),
    /// A damaged or unsupported archive; the detail follows ARCHIVE_ERROR.
    Archive(String),
    Io(io::Error),
}

impl fmt::Display for Fail {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Fail::Value(s) => f.write_str(s),
            Fail::Archive(s) => write!(f, "{ARCHIVE_ERROR} {s}"),
            // docrag 0.4's messages for these (its OSError carries the file name; io::Error does not).
            Fail::Io(e) => match e.kind() {
                io::ErrorKind::PermissionDenied => f.write_str(
                    "Writers need write access to md/, raw/ and archive/. Check permissions for the requested path and retry.",
                ),
                io::ErrorKind::StorageFull => f.write_str("The disk holding the store is full. Free space and retry."),
                _ => write!(f, "{e}"),
            },
        }
    }
}

/// Carries an archive error through `Read`.
#[derive(Debug)]
struct Damaged(String);

impl fmt::Display for Damaged {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Damaged {}

fn damaged(msg: impl Into<String>) -> io::Error {
    io::Error::other(Damaged(msg.into()))
}

impl From<io::Error> for Fail {
    fn from(e: io::Error) -> Self {
        match e.get_ref().and_then(|r| r.downcast_ref::<Damaged>()) {
            Some(d) => Fail::Archive(d.0.clone()),
            None => Fail::Io(e),
        }
    }
}

type Res<T> = Result<T, Fail>;

// ---------------------------------------------------------------------------------------------------------------
// Python's formatting, for identical messages

/// `f"{n:,}"`.
fn commas(n: i128) -> String {
    let digits = n.unsigned_abs().to_string();
    let mut out = String::new();
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    if n < 0 {
        out.insert(0, '-');
    }
    out
}

/// Python's `ascii()` of the name that `bytes.decode("utf-8", "surrogateescape")` gives.
fn py_ascii(bytes: &[u8]) -> String {
    let mut chars: Vec<u32> = Vec::new();
    let mut rest = bytes;
    while !rest.is_empty() {
        match std::str::from_utf8(rest) {
            Ok(s) => {
                chars.extend(s.chars().map(|c| c as u32));
                break;
            }
            Err(e) => {
                let (good, bad) = rest.split_at(e.valid_up_to());
                chars.extend(std::str::from_utf8(good).unwrap_or_default().chars().map(|c| c as u32));
                let n = e.error_len().unwrap_or(bad.len());
                chars.extend(bad[..n].iter().map(|b| 0xdc00 + *b as u32));
                rest = &bad[n..];
            }
        }
    }
    py_ascii_chars(&chars)
}

/// Python's `ascii()` of a string given as code points (a lone surrogate among them, as Python strings may hold).
pub fn py_ascii_chars(chars: &[u32]) -> String {
    let quote = if chars.contains(&('\'' as u32)) && !chars.contains(&('"' as u32)) { '"' } else { '\'' };
    let mut out = String::from(quote);
    for &c in chars {
        match c {
            0x5c => out.push_str("\\\\"),
            0x09 => out.push_str("\\t"),
            0x0a => out.push_str("\\n"),
            0x0d => out.push_str("\\r"),
            c if c == quote as u32 => {
                out.push('\\');
                out.push(quote);
            }
            c if !(0x20..0x7f).contains(&c) && c < 0x100 => out.push_str(&format!("\\x{c:02x}")),
            c if (0x100..0x10000).contains(&c) => out.push_str(&format!("\\u{c:04x}")),
            c if c >= 0x10000 => out.push_str(&format!("\\U{c:08x}")),
            c => out.push(char::from_u32(c).unwrap_or('?')),
        }
    }
    out.push(quote);
    out
}

/// Python's `repr()` of bytes.
fn py_repr_bytes(bytes: &[u8]) -> String {
    let quote = if bytes.contains(&b'\'') && !bytes.contains(&b'"') { b'"' } else { b'\'' };
    let mut out = format!("b{}", quote as char);
    for &b in bytes {
        match b {
            b'\\' => out.push_str("\\\\"),
            b'\t' => out.push_str("\\t"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            b if b == quote => {
                out.push('\\');
                out.push(b as char);
            }
            0x20..0x7f => out.push(b as char),
            b => out.push_str(&format!("\\x{b:02x}")),
        }
    }
    out.push(quote as char);
    out
}

/// Python's `repr()` of a str (non-ASCII text kept, as Python keeps printable characters).
fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if c.is_control() => out.push_str(&format!("\\x{:02x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// `bytes.decode("utf-8")`, failing with Python's UnicodeDecodeError text.
fn decode_utf8(bytes: &[u8]) -> Res<String> {
    match std::str::from_utf8(bytes) {
        Ok(s) => Ok(s.to_owned()),
        Err(e) => {
            let start = e.valid_up_to();
            let (end, reason) = match e.error_len() {
                None => (bytes.len(), "unexpected end of data"),
                Some(n) if n == 1 && matches!(bytes[start], 0x80..=0xc1 | 0xf5..=0xff) => (start + 1, "invalid start byte"),
                Some(n) => (start + n, "invalid continuation byte"),
            };
            let at = if end - start == 1 {
                format!("byte 0x{:02x} in position {start}", bytes[start])
            } else {
                format!("bytes in position {start}-{}", end - 1)
            };
            Err(Fail::Value(format!("'utf-8' codec can't decode {at}: {reason}")))
        }
    }
}

const CP437_HIGH: &str = "ÇüéâäàåçêëèïîìÄÅÉæÆôöòûùÿÖÜ¢£¥₧ƒáíóúñÑªº¿⌐¬½¼¡«»░▒▓│┤╡╢╖╕╣║╗╝╜╛┐└┴┬├─┼╞╟╚╔╩╦╠═╬╧╨╤╥╙╘╒╓╫╪┘┌█▄▌▐▀αßΓπΣσµτΦΘΩδ∞φε∩≡±≥≤⌠⌡÷≈°∙·√ⁿ²■\u{a0}";

/// `bytes.decode("cp437")` (bytes below 0x80 are ASCII).
fn decode_cp437(bytes: &[u8]) -> String {
    let high: Vec<char> = CP437_HIGH.chars().collect();
    bytes.iter().map(|&b| if b < 0x80 { b as char } else { high[b as usize - 0x80] }).collect()
}

/// Python's `int(text, base)` for ASCII text: sign, `0o` prefix in base 8, underscores between digits.
fn py_int(text: &[u8], radix: u32) -> Option<i128> {
    let ws = |c: &u8| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c | 0x1c..=0x1f);
    let start = text.iter().position(|c| !ws(c))?;
    let end = text.iter().rposition(|c| !ws(c))? + 1;
    let mut s = &text[start..end];
    let neg = s.first() == Some(&b'-');
    if matches!(s.first(), Some(b'-' | b'+')) {
        s = &s[1..];
    }
    let mut prefixed = false;
    if radix == 8 && s.len() >= 2 && s[0] == b'0' && (s[1] | 0x20) == b'o' {
        s = &s[2..];
        prefixed = true;
    }
    if prefixed && s.first() == Some(&b'_') {
        s = &s[1..];
    }
    if s.is_empty() || s[0] == b'_' || s[s.len() - 1] == b'_' || s.windows(2).any(|w| w == b"__") {
        return None;
    }
    let mut n: i128 = 0;
    for &c in s.iter().filter(|c| **c != b'_') {
        let d = (c as char).to_digit(radix)?;
        n = n.saturating_mul(radix as i128).saturating_add(d as i128);
    }
    Some(if neg { -n } else { n })
}

// ---------------------------------------------------------------------------------------------------------------
// The archive walk (`_members`)

enum Pass {
    /// Names and sizes only; nothing is decompressed for ZIP files.
    Headers,
    /// Every member is read to its end and checked; files go to the callback with their data.
    Extract,
}

/// Called per member with its name (TAR names may not be UTF-8), declared size and, when extracting a file, its
/// data.
type OnMember<'a> = dyn FnMut(&[u8], i128, Option<&mut dyn Read>) -> Res<()> + 'a;

fn file_name(path: &Path) -> String {
    path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

fn check_limits(archive: &Path, count: u128, total: i128, limits: Limits) -> Res<()> {
    if count > limits.files as u128 || total > limits.gb as i128 * (1i128 << 30) {
        return Err(Fail::Value(format!(
            "{} is too large once unpacked. Split the archive and retry (limits: {} entries, {} GB).",
            file_name(archive),
            commas(limits.files as i128),
            limits.gb
        )));
    }
    Ok(())
}

fn unsafe_ratio(archive: &Path) -> Fail {
    Fail::Value(format!("Unsafe compression ratio in {}. Repack with less compression and retry.", file_name(archive)))
}

fn members(archive: &Path, limits: Limits, pass: Pass, warnings: &mut Vec<String>, on: &mut OnMember) -> Res<()> {
    let low = file_name(archive).to_lowercase();
    if low.ends_with(".zip") {
        return zip_members(archive, limits, pass, warnings, on);
    }
    let file = BufReader::new(File::open(archive)?);
    let stream: Box<dyn Read> = if low.ends_with(".tar.zst") || low.ends_with(".tzst") {
        Box::new(Zstd::new(file)?)
    } else {
        Box::new(Gzip::new(file))
    };
    let packed = fs::metadata(archive)?.len() as i128;
    let mut tar = Tar::new(stream);
    let mut total: i128 = 0;
    let mut count: u128 = 0;
    let check = |count: u128, total: i128| {
        check_limits(archive, count, total, limits)?;
        if total > (1i128 << 20).max(packed * MAX_RATIO as i128) { Err(unsafe_ratio(archive)) } else { Ok(()) }
    };
    while let Some(m) = tar.next()? {
        count += 1;
        total += m.size;
        check(count, total)?;
        match pass {
            Pass::Headers => on(&m.name, m.size, None)?,
            Pass::Extract if m.typ == SYMTYPE || m.typ == LNKTYPE => {
                let kind = if m.typ == SYMTYPE { "symbolic" } else { "hard" };
                let name = String::from_utf8_lossy(&m.name);
                warnings.push(format!("Skipped {kind} link {name} in {}.", file_name(archive)));
            }
            Pass::Extract if m.is_reg() => {
                let mut data = tar.data(m.size);
                on(&m.name, m.size, Some(&mut data))?;
            }
            Pass::Extract => {}
        }
    }
    tar.finish(&|padding| check(count, total + padding))
}

// ---------------------------------------------------------------------------------------------------------------
// `_unpack`

fn check_member_name(name: &str, archive: &Path) -> Res<String> {
    let rel = name.replace('\\', "/");
    let rel = rel.strip_prefix("./").unwrap_or(&rel).to_owned();
    // ntpath.splitdrive: "X:..." (any first character) or a UNC root, which also starts with "/".
    let drive = rel.chars().nth(1) == Some(':');
    if drive || rel.starts_with('/') || rel.split('/').any(|p| p == "..") {
        return Err(Fail::Value(format!(
            "invalid file name: {name} (in {}). Repack with relative names without parent references.",
            file_name(archive)
        )));
    }
    Ok(rel)
}

fn utf8_name(name: &[u8]) -> Res<String> {
    String::from_utf8(name.to_vec())
        .map_err(|_| Fail::Value(format!("The name {} is not valid UTF-8. Rename it and retry.", py_ascii(name))))
}

/// `store.ext_lower`.
fn ext_lower(name: &str) -> String {
    let base = name.rsplit('/').next().unwrap_or(name);
    match base.rfind('.') {
        Some(i) if i > 0 => base[i + 1..].to_lowercase(),
        _ => String::new(),
    }
}

fn clean(name: &str) -> Res<String> {
    store::clean_rel_name(name).map_err(Fail::Value)
}

/// The folder itself or its nearest ancestor that exists (Python: `next(p for p in (d, *d.parents) if p.exists())`).
fn existing(dir: &Path) -> PathBuf {
    dir.ancestors()
        .map(|p| if p.as_os_str().is_empty() { Path::new(".") } else { p })
        .find(|p| p.exists())
        .unwrap_or(Path::new("."))
        .to_path_buf()
}

/// `Path.resolve()` without requiring the path to exist.
fn resolve(path: &Path) -> io::Result<PathBuf> {
    let mut tail = Vec::new();
    let mut p = path.to_path_buf();
    loop {
        match p.canonicalize() {
            Ok(mut base) => {
                base.extend(tail.iter().rev());
                return Ok(base);
            }
            Err(e) => match (p.file_name().map(|n| n.to_owned()), p.parent()) {
                (Some(name), Some(parent)) => {
                    tail.push(name);
                    p = if parent.as_os_str().is_empty() { PathBuf::from(".") } else { parent.to_path_buf() };
                }
                _ => return Err(e),
            },
        }
    }
}

/// `store.contained`: the destination may not leave `root` through links.
fn contained(root: &Path, rel: &str) -> Res<PathBuf> {
    let mut path = root.to_path_buf();
    path.extend(rel.split('/'));
    let base = resolve(root)?;
    let resolved = resolve(&path)?;
    let mut expected = base.clone();
    expected.extend(rel.split('/'));
    if resolved != expected || !resolved.starts_with(&base) {
        return Err(Fail::Value(format!("Invalid destination {}. Remove links and retry.", path.shown())));
    }
    Ok(path)
}

#[cfg(unix)]
fn device(path: &Path) -> io::Result<u64> {
    use std::os::unix::fs::MetadataExt;
    Ok(fs::metadata(path)?.dev())
}

#[cfg(not(unix))]
fn device(_path: &Path) -> io::Result<u64> {
    Ok(0)
}

/// `_check_inodes`: staging and the store folders need an inode per entry (stores two), plus 10% (at least 64).
fn check_inodes(space: &dyn Space, staging: &Path, roots: &[PathBuf], entries: u64, reserved: &mut HashMap<u64, u64>) -> Res<()> {
    if space.inodes(staging)?.is_none() {
        return Ok(());
    }
    let mut needed = reserved.clone();
    for (i, dir) in std::iter::once(staging.to_path_buf()).chain(roots.iter().cloned()).enumerate() {
        let parent = existing(&dir);
        let charge = if i == 0 { entries } else { 2 * entries };
        let n = needed.entry(device(&parent)?).or_insert(0);
        *n += charge;
        let required = *n + 64.max((*n).div_ceil(10));
        if let Some((files, available)) = space.inodes(&parent)? {
            if files != 0 && 0 <= available && (available as u64) < required {
                return Err(Fail::Value(format!(
                    "Not enough free inodes on {}. Free at least {} inodes in total or split the archive and retry.",
                    parent.shown(),
                    commas(required as i128)
                )));
            }
        }
    }
    // Previously extracted files already count against the next statvfs reading.
    if let Some(n) = needed.get_mut(&device(staging)?) {
        *n -= entries;
    }
    reserved.extend(needed);
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn unpack_inner(
    archive: &Path,
    prefix: &str,
    into: &Path,
    limits: Limits,
    roots: &[PathBuf],
    reserved: &mut HashMap<u64, u64>,
    space: &dyn Space,
    out: &mut Unpacked,
) -> Res<()> {
    // TAR sizes are interleaved with payloads. Scan the bounded stream once before creating any files, then
    // reapply the limits during extraction.
    let mut expanded: i128 = 0;
    let mut entries: u64 = 0;
    members(archive, limits, Pass::Headers, &mut Vec::new(), &mut |name, size, _| {
        let name = utf8_name(name)?;
        check_member_name(&name, archive)?; // every entry, folders and links included
        expanded += size;
        // Include implicit parent folders, even if the archive omitted them.
        entries += 1 + format!("{prefix}{}", name.replace('\\', "/")).matches('/').count() as u64;
        Ok(())
    })?;
    let staging = existing(into);
    let required = expanded + (64i128 << 20).max((expanded + 9).div_euclid(10));
    if (space.free_bytes(&staging)? as i128) < required {
        return Err(Fail::Value(format!(
            "Not enough free space to unpack {}. Free at least {} bytes in total on {} or split the archive and retry.",
            file_name(archive),
            commas(required),
            staging.shown()
        )));
    }
    check_inodes(space, &staging, roots, entries, reserved)?;
    let Unpacked { members: found, warnings } = out;
    members(archive, limits, Pass::Extract, warnings, &mut |name, size, data| {
        let rel = check_member_name(&utf8_name(name)?, archive)?;
        if rel.split('/').any(|p| p.starts_with('.')) {
            return Ok(());
        }
        let ext = ext_lower(&rel);
        let ingest = store::INGEST_EXTS.contains(&ext.as_str());
        if !ingest && !IMAGE_EXTS.contains(&ext.as_str()) {
            return Ok(()); // unsupported types and hidden files such as .DS_Store
        }
        clean(&rel)?;
        let rel = clean(&format!("{prefix}{rel}"))?;
        let data = data.expect("files come with their data");
        let dest = contained(into, &rel).map_err(|e| too_long(e, archive, &rel))?;
        write_member(&dest, data, size, archive, &rel).map_err(|e| too_long(e, archive, &rel))?;
        if ingest {
            found.push((rel, dest));
        }
        Ok(())
    })
}

/// A name the file system cannot hold, as a sentence that names the member (cut to a readable length).
fn too_long(e: Fail, archive: &Path, rel: &str) -> Fail {
    // ENAMETOOLONG; ERROR_FILENAME_EXCED_RANGE, and ERROR_INVALID_NAME, which Windows gives an overlong component.
    let codes: &[i32] = if cfg!(windows) { &[206, 123] } else { NAME_TOO_LONG };
    match &e {
        Fail::Io(io) if io.raw_os_error().is_some_and(|c| codes.contains(&c)) => {
            let shown: String = rel.chars().take(200).collect();
            let more = if shown.len() < rel.len() { "…" } else { "" };
            Fail::Value(format!("The name of archive member {shown}{more} in {} is too long to store. Shorten it, \
                                 repack the archive and retry.", file_name(archive)))
        }
        _ => e,
    }
}

#[cfg(unix)]
const NAME_TOO_LONG: &[i32] = &[libc::ENAMETOOLONG];
#[cfg(not(unix))]
const NAME_TOO_LONG: &[i32] = &[];

fn write_member(dest: &Path, data: &mut dyn Read, size: i128, archive: &Path, rel: &str) -> Res<()> {
    let created = (|| {
        if let Some(parent) = dest.parent() {
            fs::create_dir_all(parent)?;
        }
        if dest.is_dir() {
            return Err(io::Error::from(io::ErrorKind::IsADirectory));
        }
        OpenOptions::new().write(true).create_new(true).open(dest)
    })();
    let mut file = match created {
        Ok(f) => f,
        Err(e) if matches!(
            e.kind(),
            io::ErrorKind::AlreadyExists | io::ErrorKind::NotADirectory | io::ErrorKind::IsADirectory
        ) =>
        {
            let name = file_name(archive);
            return Err(Fail::Value(if dest.is_file() {
                format!("Duplicate archive member {rel} in {name}. Rename or remove it and retry.")
            } else {
                format!("A file and folder share a name in {name} at {rel}. Rename one and repack the archive.")
            }));
        }
        Err(e) => return Err(e.into()),
    };
    let written = io::copy(data, &mut file)?;
    if written as i128 != size {
        return Err(Fail::Value(format!(
            "Incorrect member size in {}. Repack the archive and retry.",
            file_name(archive)
        )));
    }
    Ok(())
}

// ---------------------------------------------------------------------------------------------------------------
// gzip (Python's gzip.GzipFile: several members, zero padding between them)

enum GzState {
    Header,
    Body,
    Trailer,
    Done,
}

struct Gzip<R: BufRead> {
    inner: R,
    state: GzState,
    first: bool,
    inflate: flate2::Decompress,
    crc: crc32fast::Hasher,
    size: u64,
}

const GZ_EOF: &str = "Compressed file ended before the end-of-stream marker was reached";

impl<R: BufRead> Gzip<R> {
    fn new(inner: R) -> Self {
        Gzip {
            inner,
            state: GzState::Header,
            first: true,
            inflate: flate2::Decompress::new(false),
            crc: crc32fast::Hasher::new(),
            size: 0,
        }
    }

    fn byte(&mut self) -> io::Result<Option<u8>> {
        let b = self.inner.fill_buf()?.first().copied();
        if b.is_some() {
            self.inner.consume(1);
        }
        Ok(b)
    }

    fn exact(&mut self, n: usize) -> io::Result<Vec<u8>> {
        let mut buf = Vec::with_capacity(n);
        (&mut self.inner).take(n as u64).read_to_end(&mut buf)?;
        if buf.len() != n {
            return Err(damaged(GZ_EOF));
        }
        Ok(buf)
    }

    /// Returns false at the end of the file.
    fn header(&mut self) -> io::Result<bool> {
        if !self.first {
            // Members may be padded with zeros.
            while let Some(0) = self.inner.fill_buf()?.first() {
                self.inner.consume(1);
            }
        }
        self.first = false;
        let mut magic = Vec::new();
        (&mut self.inner).take(2).read_to_end(&mut magic)?;
        if magic.is_empty() {
            return Ok(false);
        }
        if magic != b"\x1f\x8b" {
            return Err(damaged(format!("Not a gzipped file ({})", py_repr_bytes(&magic))));
        }
        let head = self.exact(8)?;
        if head[0] != 8 {
            return Err(damaged("Unknown compression method"));
        }
        let flags = head[1];
        if flags & 4 != 0 {
            let len = self.exact(2)?;
            self.exact(u16::from_le_bytes([len[0], len[1]]) as usize)?;
        }
        for bit in [8u8, 16] {
            if flags & bit != 0 {
                while let Some(b) = self.byte()? {
                    if b == 0 {
                        break;
                    }
                }
            }
        }
        if flags & 2 != 0 {
            self.exact(2)?;
        }
        self.inflate = flate2::Decompress::new(false);
        self.crc = crc32fast::Hasher::new();
        self.size = 0;
        Ok(true)
    }
}

impl<R: BufRead> Read for Gzip<R> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if out.is_empty() {
            return Ok(0);
        }
        loop {
            match self.state {
                GzState::Done => return Ok(0),
                GzState::Header => {
                    self.state = if self.header()? { GzState::Body } else { GzState::Done };
                }
                GzState::Trailer => {
                    let t = self.exact(8)?;
                    let stored = u32::from_le_bytes([t[0], t[1], t[2], t[3]]);
                    let crc = std::mem::take(&mut self.crc).finalize();
                    if stored != crc {
                        return Err(damaged(format!("CRC check failed {stored:#x} != {crc:#x}")));
                    }
                    if u32::from_le_bytes([t[4], t[5], t[6], t[7]]) != self.size as u32 {
                        return Err(damaged("Incorrect length of data produced"));
                    }
                    self.state = GzState::Header;
                }
                GzState::Body => {
                    let input = self.inner.fill_buf()?;
                    let eof = input.is_empty();
                    let (before_in, before_out) = (self.inflate.total_in(), self.inflate.total_out());
                    let status = self
                        .inflate
                        .decompress(input, out, flate2::FlushDecompress::None)
                        .map_err(|e| damaged(format!("Error -3 while decompressing data: {}", e.message().unwrap_or("invalid data"))))?;
                    let used = (self.inflate.total_in() - before_in) as usize;
                    let made = (self.inflate.total_out() - before_out) as usize;
                    self.inner.consume(used);
                    self.crc.update(&out[..made]);
                    self.size += made as u64;
                    if status == flate2::Status::StreamEnd {
                        self.state = GzState::Trailer;
                    }
                    if made > 0 {
                        return Ok(made);
                    }
                    if eof && status != flate2::Status::StreamEnd {
                        return Err(damaged(GZ_EOF));
                    }
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------------------------------------------
// zstd (docrag 0.4's _ZstdReader: one or more complete frames)

struct Zstd<R: BufRead> {
    inner: R,
    raw: zstd::stream::raw::Decoder<'static>,
    /// The current frame is complete (or none has started).
    between: bool,
    started: bool,
}

impl<R: BufRead> Zstd<R> {
    fn new(inner: R) -> io::Result<Self> {
        Ok(Zstd { inner, raw: zstd::stream::raw::Decoder::new()?, between: true, started: false })
    }
}

impl<R: BufRead> Read for Zstd<R> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        use zstd::stream::raw::{InBuffer, Operation, OutBuffer};
        if out.is_empty() {
            return Ok(0);
        }
        loop {
            let input = self.inner.fill_buf()?;
            if input.is_empty() {
                if !self.started || !self.between {
                    return Err(damaged("Incomplete zstd frame."));
                }
                return Ok(0);
            }
            if self.between {
                self.raw.reinit()?;
            }
            self.started = true;
            let mut src = InBuffer::around(input);
            let mut dst = OutBuffer::around(out);
            let hint = self.raw.run(&mut src, &mut dst).map_err(|e| damaged(format!("zstd decompressor error: {e}")))?;
            let (used, made) = (src.pos(), dst.pos());
            self.inner.consume(used);
            self.between = hint == 0;
            if made > 0 {
                return Ok(made);
            }
        }
    }
}

// ---------------------------------------------------------------------------------------------------------------
// TAR (CPython tarfile in stream mode, with docrag 0.4's strict headers and end-marker checks)

const BLOCK: u64 = 512;
const REGTYPE: u8 = b'0';
const AREGTYPE: u8 = 0;
const LNKTYPE: u8 = b'1';
const SYMTYPE: u8 = b'2';
const DIRTYPE: u8 = b'5';
const CONTTYPE: u8 = b'7';
const SPARSE: u8 = b'S';
const SUPPORTED: &[u8] = b"\x0001234567LKS";

struct Member {
    name: Vec<u8>,
    size: i128,
    typ: u8,
    /// Start of this member's header (Python's TarInfo.offset).
    offset: u64,
}

impl Member {
    fn is_reg(&self) -> bool {
        matches!(self.typ, REGTYPE | AREGTYPE | CONTTYPE | SPARSE)
    }

    fn skips_data(&self) -> bool {
        self.is_reg() || !SUPPORTED.contains(&self.typ)
    }
}

/// Python's HeaderError subclasses, before TarFile.next turns them into an end or a ReadError.
enum HeaderErr {
    /// A zero block.
    Eof,
    /// Raised outside the header block itself (a negative size or a bad PAX record).
    Invalid(&'static str),
    Fail(Fail),
}

impl From<Fail> for HeaderErr {
    fn from(f: Fail) -> Self {
        HeaderErr::Fail(f)
    }
}

impl From<io::Error> for HeaderErr {
    fn from(e: io::Error) -> Self {
        HeaderErr::Fail(e.into())
    }
}

/// The largest GNU long-name or PAX header, and the most global PAX data kept (`_MAX_TAR_METADATA` in 0.4's cli.py).
const MAX_TAR_METADATA: i128 = 1 << 20;
/// The most long-name and PAX headers before one member (`_MAX_TAR_CHAIN` in 0.4's cli.py).
const MAX_TAR_CHAIN: usize = 32;
/// The longest `path` of a global PAX header, which every member after it would carry.
const MAX_GLOBAL_PATH: usize = 1 << 16;

/// A long-name or PAX header read, waiting for the member it applies to.
enum Chained {
    Long(Vec<u8>),
    /// A global header, already merged into the archive's.
    Global,
    Pax(Pax),
}

fn read_error(msg: &str) -> Fail {
    Fail::Archive(msg.to_owned())
}

fn sparse() -> Fail {
    Fail::Value("Cannot unpack sparse files from TAR archives. Repack the archive without sparse files and retry.".into())
}

struct Tar {
    src: Box<dyn Read>,
    pos: u64,
    /// Where the next header starts (Python's TarFile.offset).
    offset: u64,
    /// The keywords of the global PAX headers so far with their values' lengths, those lengths in all, and what the
    /// records say. Members apply only the last, so many keywords cost nothing per member.
    globals: HashMap<Vec<u8>, usize>,
    global_bytes: usize,
    global_pax: Pax,
}

/// `_block`: rounds up to whole blocks; negative counts are invalid.
fn block(count: i128) -> Result<u64, HeaderErr> {
    if count < 0 {
        return Err(HeaderErr::Invalid("invalid offset"));
    }
    let count = u64::try_from(count).unwrap_or(u64::MAX - BLOCK);
    Ok(count.div_ceil(BLOCK).saturating_mul(BLOCK))
}

fn nts(field: &[u8]) -> &[u8] {
    match field.iter().position(|b| *b == 0) {
        Some(i) => &field[..i],
        None => field,
    }
}

/// `nti`: an octal or base-256 number field.
fn nti(field: &[u8]) -> Option<i128> {
    if field[0] == 0o200 || field[0] == 0o377 {
        let mut n: i128 = 0;
        for b in &field[1..] {
            n = (n << 8) + *b as i128;
        }
        if field[0] == 0o377 {
            n = -((1i128 << (8 * (field.len() - 1))) - n);
        }
        return Some(n);
    }
    let s = nts(field);
    if !s.is_ascii() {
        return None;
    }
    if s.iter().all(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c | 0x1c..=0x1f)) {
        return Some(0);
    }
    py_int(s, 8)
}

fn rstrip_slashes(name: &mut Vec<u8>) {
    while name.last() == Some(&b'/') {
        name.pop();
    }
}

/// PAX records in order: (keyword, value).
type Records = Vec<(Vec<u8>, Vec<u8>)>;

/// What PAX records say about a member that matters here, the last record of a keyword counting.
#[derive(Clone, Default)]
struct Pax {
    path: Option<Vec<u8>>,
    size: Option<Vec<u8>>,
    /// Any `GNU.sparse.*` record.
    sparse: bool,
}

impl Pax {
    fn set(&mut self, records: Records) {
        for (key, value) in records {
            match key.as_slice() {
                b"path" => self.path = Some(value),
                b"size" => self.size = Some(value),
                k => self.sparse |= k.starts_with(b"GNU.sparse."),
            }
        }
    }

    fn apply(&self, m: &mut Member) -> Res<()> {
        if self.sparse {
            return Err(sparse());
        }
        if let Some(path) = &self.path {
            m.name = path.clone();
            rstrip_slashes(&mut m.name);
        }
        if let Some(size) = &self.size {
            m.size = py_int(size, 10).unwrap_or(0);
        }
        Ok(())
    }
}

/// Parses PAX extended header records ("<length> <keyword>=<value>\n").
fn pax_records(buf: &[u8]) -> Result<Records, HeaderErr> {
    let invalid = || HeaderErr::Invalid("invalid header");
    let mut records = Vec::new();
    let mut pos = 0;
    while pos < buf.len() && buf[pos] != 0 {
        let digits = buf[pos..].iter().take_while(|c| c.is_ascii_digit()).count();
        if digits == 0 || digits > 20 || buf.get(pos + digits) != Some(&b' ') {
            return Err(invalid());
        }
        let length: usize = std::str::from_utf8(&buf[pos..pos + digits])
            .ok()
            .and_then(|s| s.parse::<u128>().ok())
            .and_then(|n| usize::try_from(n).ok())
            .ok_or_else(invalid)?;
        if length < 5 || pos.checked_add(length).is_none_or(|end| end > buf.len()) {
            return Err(invalid());
        }
        let last = pos + length - 1;
        let start = pos + digits + 1;
        let kv = if start <= last { &buf[start..last] } else { &[][..] };
        let eq = kv.iter().position(|c| *c == b'=');
        match eq {
            Some(i) if i > 0 && buf[last] == b'\n' => records.push((kv[..i].to_vec(), kv[i + 1..].to_vec())),
            _ => return Err(invalid()),
        }
        pos += length;
    }
    Ok(records)
}

impl Tar {
    fn new(src: Box<dyn Read>) -> Self {
        Tar { src, pos: 0, offset: 0, globals: HashMap::new(), global_bytes: 0, global_pax: Pax::default() }
    }

    /// Reads up to `n` bytes (fewer only at the end of the stream).
    fn read_up_to(&mut self, n: u64) -> io::Result<Vec<u8>> {
        let mut buf = Vec::new();
        (&mut self.src).take(n).read_to_end(&mut buf)?;
        self.pos += buf.len() as u64;
        Ok(buf)
    }

    fn skip(&mut self, n: u64) -> io::Result<()> {
        let skipped = io::copy(&mut (&mut self.src).take(n), &mut io::sink())?;
        self.pos += skipped;
        Ok(())
    }

    /// The next member, or None after the first zero block.
    fn next(&mut self) -> Res<Option<Member>> {
        if self.offset != self.pos {
            if self.offset < self.pos {
                return Err(read_error("seeking backwards is not allowed"));
            }
            self.skip(self.offset - 1 - self.pos)?;
            if self.read_up_to(1)?.is_empty() {
                return Err(read_error("unexpected end of data"));
            }
        }
        match self.read_header(true) {
            Ok(m) => Ok(Some(m)),
            Err(HeaderErr::Eof) => Ok(None),
            Err(HeaderErr::Invalid(msg)) if self.offset == 0 => Err(read_error(msg)),
            Err(HeaderErr::Invalid(_)) => Ok(None),
            Err(HeaderErr::Fail(f)) => Err(f),
        }
    }

    /// `TarInfo._fromtarfile` with `_proc_member`: a member and the GNU long-name and PAX headers before it.
    ///
    /// Python recurses from each such header into the next one; this reads the chain in a loop, then applies the
    /// headers innermost first, as the recursion unwinds. An error past the first header of a chain is a
    /// ReadError, as Python's SubsequentHeaderError becomes one. Each header is at most `MAX_TAR_METADATA` bytes
    /// and a chain at most `MAX_TAR_CHAIN` long, checked before anything is buffered (as docrag 0.4 did).
    fn read_header(&mut self, dircheck: bool) -> Result<Member, HeaderErr> {
        let subsequent = |depth: usize, e: HeaderErr| match e {
            HeaderErr::Eof if depth > 0 => HeaderErr::Fail(read_error("end of file header")),
            HeaderErr::Invalid(msg) if depth > 0 => HeaderErr::Fail(read_error(msg)),
            e => e,
        };
        let mut chain: Vec<(Member, Chained)> = Vec::new();
        let mut m = loop {
            let depth = chain.len();
            let buf = self.read_up_to(BLOCK)?;
            let header_at = self.pos - buf.len() as u64;
            let mut m = self.parse_block(&buf, dircheck && depth == 0).map_err(|e| subsequent(depth, e))?;
            m.offset = header_at;
            if !matches!(m.typ, b'L' | b'K' | b'x' | b'g' | b'X') {
                break self.member(m).map_err(|e| subsequent(depth, e))?;
            }
            if m.size > MAX_TAR_METADATA {
                return Err(read_error(&format!("TAR long names and PAX headers are limited to {} MiB each. Repack \
                                                the archive and retry.", MAX_TAR_METADATA >> 20)).into());
            }
            if depth >= MAX_TAR_CHAIN {
                return Err(read_error(&format!("More than {MAX_TAR_CHAIN} TAR long-name or PAX headers precede one \
                                                member. Repack the archive and retry.")).into());
            }
            let chained = self.metadata(&m).map_err(|e| subsequent(depth, e))?;
            chain.push((m, chained));
        };
        while let Some((header, chained)) = chain.pop() {
            let depth = chain.len();
            m = self.apply(header, chained, m).map_err(|e| subsequent(depth, e))?;
        }
        Ok(m)
    }

    /// `TarInfo._frombuf`, strict: a damaged or missing header is an error, never an early end.
    fn parse_block(&self, buf: &[u8], dircheck: bool) -> Result<Member, HeaderErr> {
        let bad = || HeaderErr::Fail(read_error("Invalid or missing TAR header."));
        if buf.len() as u64 != BLOCK {
            return Err(bad());
        }
        if buf.iter().all(|b| *b == 0) {
            return Err(HeaderErr::Eof);
        }
        let chksum = nti(&buf[148..156]).ok_or_else(bad)?;
        let unsigned: i128 = 256 + buf[..148].iter().chain(&buf[156..]).map(|b| *b as i128).sum::<i128>();
        let signed: i128 = 256 + buf[..148].iter().chain(&buf[156..]).map(|b| *b as i8 as i128).sum::<i128>();
        if chksum != unsigned && chksum != signed {
            return Err(bad());
        }
        let mut size = 0;
        for (i, range) in [100..108, 108..116, 116..124, 124..136, 136..148, 329..337, 337..345].into_iter().enumerate() {
            let n = nti(&buf[range]).ok_or_else(bad)?;
            if i == 3 {
                size = n;
            }
        }
        let mut typ = buf[156];
        let mut name = nts(&buf[..100]).to_vec();
        let prefix = nts(&buf[345..500]);
        if dircheck && typ == AREGTYPE && name.ends_with(b"/") {
            typ = DIRTYPE;
        }
        if typ == SPARSE {
            return Err(sparse().into());
        }
        if typ == DIRTYPE {
            rstrip_slashes(&mut name);
        }
        if !prefix.is_empty() && !matches!(typ, b'L' | b'K' | SPARSE) {
            name = [prefix, b"/", &name].concat();
        }
        Ok(Member { name, size, typ, offset: 0 })
    }

    /// `_proc_gnulong` and `_proc_pax` before they read the next header: the header's data.
    fn metadata(&mut self, m: &Member) -> Result<Chained, HeaderErr> {
        let buf = self.read_up_to(block(m.size)?)?;
        if matches!(m.typ, b'L' | b'K') {
            return Ok(Chained::Long(buf));
        }
        let records = pax_records(&buf)?;
        if m.typ != b'g' {
            let mut local = self.global_pax.clone();
            local.set(records);
            return Ok(Chained::Pax(local));
        }
        for (key, value) in &records {
            if key == b"path" && value.len() > MAX_GLOBAL_PATH {
                return Err(HeaderErr::Fail(read_error("A TAR global PAX header names every member with an overlong \
                                                       path. Repack the archive and retry.")));
            }
            let keyword = if self.globals.contains_key(key) { 0 } else { key.len() };
            let before = self.globals.insert(key.clone(), value.len()).unwrap_or(0);
            self.global_bytes = self.global_bytes + keyword + value.len() - before;
        }
        self.global_pax.set(records);
        Ok(Chained::Global)
    }

    /// `_proc_gnulong` and `_proc_pax` after the next header: `header` applied to the member it precedes.
    fn apply(&mut self, header: Member, chained: Chained, mut next: Member) -> Result<Member, HeaderErr> {
        match chained {
            Chained::Long(buf) => {
                next.offset = header.offset;
                if header.typ == b'L' {
                    next.name = nts(&buf).to_vec();
                }
                if next.typ == DIRTYPE && next.name.ends_with(b"/") {
                    next.name.pop();
                }
            }
            Chained::Global => {
                if self.global_pax.sparse {
                    return Err(sparse().into());
                }
                if self.global_bytes as i128 > MAX_TAR_METADATA {
                    return Err(read_error(&format!("TAR global PAX headers are limited to {} MiB in all. Repack the \
                                                    archive and retry.", MAX_TAR_METADATA >> 20)).into());
                }
            }
            Chained::Pax(local) => {
                local.apply(&mut next)?;
                if let Some(size) = &local.size {
                    let mut offset = next.offset + BLOCK;
                    if next.skips_data() {
                        offset += block(py_int(size, 10).unwrap_or(0))?;
                    }
                    self.offset = offset;
                }
                next.offset = header.offset;
            }
        }
        Ok(next)
    }

    /// `_proc_builtin`: a member that is not a long-name or PAX header.
    fn member(&mut self, mut m: Member) -> Result<Member, HeaderErr> {
        let mut offset = self.pos;
        if m.skips_data() {
            offset += block(m.size)?;
        }
        self.offset = offset;
        self.global_pax.apply(&mut m)?;
        if m.typ == DIRTYPE {
            rstrip_slashes(&mut m.name);
        }
        Ok(m)
    }

    /// A member's data (`extractfile`).
    fn data(&mut self, size: i128) -> TarData<'_> {
        TarData { tar: self, left: u64::try_from(size).unwrap_or(0) }
    }

    /// After the members: the second zero block, then only zero padding, read to the end so that gzip and zstd
    /// check their checksums. `check` gets the bytes of padding read so far: padding is unpacked data too, and a
    /// small archive can hold any amount of it.
    fn finish(&mut self, check: &dyn Fn(i128) -> Res<()>) -> Res<()> {
        let mut error = if self.read_up_to(BLOCK)? == [0u8; BLOCK as usize] { "" } else { "Incomplete TAR end marker." };
        let mut padding = 0;
        loop {
            let chunk = self.read_up_to(65536)?;
            if chunk.is_empty() {
                break;
            }
            padding += chunk.len() as i128;
            check(padding)?;
            if (!(chunk.len() as u64).is_multiple_of(BLOCK) || chunk.iter().any(|b| *b != 0)) && error.is_empty() {
                error = "Invalid trailing TAR data.";
            }
        }
        if !error.is_empty() {
            return Err(read_error(error));
        }
        Ok(())
    }
}

struct TarData<'a> {
    tar: &'a mut Tar,
    left: u64,
}

impl Read for TarData<'_> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if self.left == 0 || out.is_empty() {
            return Ok(0);
        }
        let want = out.len().min(usize::try_from(self.left).unwrap_or(usize::MAX));
        let n = self.tar.src.read(&mut out[..want])?;
        if n == 0 {
            return Err(damaged("unexpected end of data"));
        }
        self.tar.pos += n as u64;
        self.left -= n as u64;
        Ok(n)
    }
}

// ---------------------------------------------------------------------------------------------------------------
// ZIP (CPython zipfile: central directory, local header checks, CRC on every member)

struct ZipEntry {
    orig: String,
    name: String,
    flags: u16,
    method: u16,
    crc: u32,
    csize: u64,
    size: u64,
    offset: i128,
    external: u32,
    end: Option<i128>,
}

impl ZipEntry {
    fn is_dir(&self) -> bool {
        self.name.ends_with('/') || (cfg!(windows) && self.name.ends_with('\\'))
    }
}

fn le16(b: &[u8], at: usize) -> u16 {
    u16::from_le_bytes([b[at], b[at + 1]])
}

fn le32(b: &[u8], at: usize) -> u32 {
    u32::from_le_bytes(b[at..at + 4].try_into().unwrap())
}

fn le64(b: &[u8], at: usize) -> u64 {
    u64::from_le_bytes(b[at..at + 8].try_into().unwrap())
}

fn read_at(f: &mut File, at: u64, n: usize) -> io::Result<Vec<u8>> {
    f.seek(SeekFrom::Start(at))?;
    let mut buf = Vec::with_capacity(n.min(1 << 20));
    f.take(n as u64).read_to_end(&mut buf)?;
    Ok(buf)
}

fn bad_zip(msg: impl Into<String>) -> Fail {
    Fail::Archive(msg.into())
}

/// `_sanitize_filename`.
fn sanitize(name: &str) -> String {
    let name = name.split('\0').next().unwrap_or_default();
    if cfg!(windows) { name.replace('\\', "/") } else { name.to_owned() }
}

/// `_EndRecData`: (central directory size, offset, end record location).
fn end_record(f: &mut File) -> Res<Option<(u64, u64, i128)>> {
    let size = f.seek(SeekFrom::End(0))?;
    if size < 22 {
        return Ok(None);
    }
    let data = read_at(f, size - 22, 22)?;
    let (rec, at) = if data.len() == 22 && data.starts_with(b"PK\x05\x06") && data.ends_with(b"\0\0") {
        (data, size - 22)
    } else {
        let start = size.saturating_sub(65535 + 22);
        let data = read_at(f, start, 65535 + 22)?;
        match data.windows(4).rposition(|w| w == b"PK\x05\x06") {
            Some(i) if data.len() - i >= 22 => (data[i..i + 22].to_vec(), start + i as u64),
            _ => return Ok(None),
        }
    };
    let (dir_size, dir_offset) = (le32(&rec, 12) as u64, le32(&rec, 16) as u64);
    end_record64(f, at, dir_size, dir_offset)
}

/// `_EndRecData64`.
fn end_record64(f: &mut File, at: u64, dir_size: u64, dir_offset: u64) -> Res<Option<(u64, u64, i128)>> {
    let Some(locator_at) = at.checked_sub(20) else {
        return Ok(Some((dir_size, dir_offset, at as i128)));
    };
    let loc = read_at(f, locator_at, 20)?;
    if loc.len() != 20 {
        return Ok(None);
    }
    if !loc.starts_with(b"PK\x06\x07") {
        return Ok(Some((dir_size, dir_offset, at as i128)));
    }
    let (diskno, reloff, disks) = (le32(&loc, 4), le64(&loc, 8), le32(&loc, 16));
    if diskno != 0 || disks > 1 {
        return Err(bad_zip("zipfiles that span multiple disks are not supported"));
    }
    let offset = locator_at as i128 - 56;
    if reloff as i128 > offset {
        return Err(bad_zip("Corrupt zip64 end of central directory locator"));
    }
    let mut extra = offset - reloff as i128;
    let mut rec = read_at(f, reloff, 56)?;
    if rec.len() != 56 {
        return Ok(None);
    }
    if !rec.starts_with(b"PK\x06\x06") && reloff as i128 != offset {
        extra = 0;
        rec = read_at(f, offset as u64, 56)?;
        if rec.len() != 56 {
            return Ok(None);
        }
    }
    if !rec.starts_with(b"PK\x06\x06") {
        return Err(bad_zip("Zip64 end of central directory record not found"));
    }
    let (sz, dir_size, dir_offset) = (le64(&rec, 4), le64(&rec, 40), le64(&rec, 48));
    if dir_offset as i128 + dir_size as i128 != reloff as i128 || sz as i128 + 12 != 56 + extra {
        return Err(bad_zip("Corrupt zip64 end of central directory record"));
    }
    Ok(Some((dir_size, dir_offset, offset - extra)))
}

/// `ZipFile._RealGetContents`.
fn zip_entries(f: &mut File) -> Res<Vec<ZipEntry>> {
    let Some((dir_size, dir_offset, location)) = end_record(f)? else {
        return Err(bad_zip("File is not a zip file"));
    };
    let concat = location - dir_size as i128 - dir_offset as i128;
    let start_dir = dir_offset as i128 + concat;
    if start_dir < 0 {
        return Err(bad_zip("Bad offset for central directory"));
    }
    let data = read_at(f, start_dir as u64, usize::try_from(dir_size).unwrap_or(usize::MAX))?;
    let take = |pos: usize, n: usize| &data[pos.min(data.len())..pos.saturating_add(n).min(data.len())];
    let mut entries = Vec::new();
    let mut pos = 0usize;
    let mut total = 0u64;
    while total < dir_size {
        let c = take(pos, 46);
        if c.len() != 46 {
            return Err(bad_zip("Truncated central directory"));
        }
        if !c.starts_with(b"PK\x01\x02") {
            return Err(bad_zip("Bad magic number for central directory"));
        }
        let (name_len, extra_len, comment_len) = (le16(c, 28) as usize, le16(c, 30) as usize, le16(c, 32) as usize);
        let flags = le16(c, 8);
        let raw = take(pos + 46, name_len);
        let name_crc = crc32fast::hash(raw);
        let orig = if flags & 0x800 != 0 { decode_utf8(raw)? } else { decode_cp437(raw) };
        let extra = take(pos + 46 + name_len, extra_len).to_vec();
        let extract_version = c[6];
        if extract_version > 63 {
            return Err(bad_zip(format!("zip file version {:.1}", extract_version as f64 / 10.0)));
        }
        let mut e = ZipEntry {
            name: sanitize(&orig),
            orig,
            flags,
            method: le16(c, 10),
            crc: le32(c, 16),
            csize: le32(c, 20) as u64,
            size: le32(c, 24) as u64,
            offset: le32(c, 42) as i128,
            external: le32(c, 38),
            end: None,
        };
        decode_extra(&mut e, &extra, name_crc)?;
        e.offset += concat;
        entries.push(e);
        total += 46 + name_len as u64 + extra_len as u64 + comment_len as u64;
        pos += 46 + name_len + extra_len + comment_len;
    }
    let mut order: Vec<usize> = (0..entries.len()).collect();
    order.sort_by_key(|i| entries[*i].offset);
    let mut end = start_dir;
    for i in order.into_iter().rev() {
        entries[i].end = Some(end);
        end = entries[i].offset;
    }
    Ok(entries)
}

/// `ZipInfo._decodeExtra`: ZIP64 sizes and offsets, and the Info-ZIP Unicode path.
fn decode_extra(e: &mut ZipEntry, mut extra: &[u8], name_crc: u32) -> Res<()> {
    while extra.len() >= 4 {
        let (tp, ln) = (le16(extra, 0), le16(extra, 2) as usize);
        if ln + 4 > extra.len() {
            return Err(bad_zip(format!("Corrupt extra field {tp:04x} (size={ln})")));
        }
        let mut data = &extra[4..ln + 4];
        if tp == 1 {
            let mut field = |name: &str| -> Res<u64> {
                if data.len() < 8 {
                    return Err(bad_zip(format!("Corrupt zip64 extra field. {name} not found.")));
                }
                let v = le64(data, 0);
                data = &data[8..];
                Ok(v)
            };
            if e.size == 0xFFFF_FFFF {
                e.size = field("File size")?;
            }
            if e.csize == 0xFFFF_FFFF {
                e.csize = field("Compress size")?;
            }
            if e.offset == 0xFFFF_FFFF {
                e.offset = field("Header offset")? as i128;
            }
        } else if tp == 0x7075 {
            if data.len() < 5 {
                return Err(bad_zip("Corrupt unicode path extra field (0x7075)"));
            }
            if data[0] == 1 && le32(data, 1) == name_crc {
                let name = std::str::from_utf8(&data[5..])
                    .map_err(|_| bad_zip("Corrupt unicode path extra field (0x7075): invalid utf-8 bytes"))?;
                if !name.is_empty() {
                    e.name = sanitize(name);
                }
            }
        }
        extra = &extra[ln + 4..];
    }
    Ok(())
}

/// `ZipFile.open` for reading: checks the local header and returns the member's checked data.
fn zip_open<'a>(f: &'a mut File, e: &ZipEntry) -> Res<ZipData<'a>> {
    if e.offset < 0 {
        return Err(bad_zip("Bad magic number for file header"));
    }
    let at = e.offset as u64;
    let head = read_at(f, at, 30)?;
    if head.len() != 30 {
        return Err(bad_zip("Truncated file header"));
    }
    if !head.starts_with(b"PK\x03\x04") {
        return Err(bad_zip("Bad magic number for file header"));
    }
    let (name_len, extra_len) = (le16(&head, 26) as usize, le16(&head, 28) as u64);
    let raw = read_at(f, at + 30, name_len)?;
    let data_at = at + 30 + raw.len() as u64 + extra_len;
    if e.flags & 0x20 != 0 {
        return Err(bad_zip("compressed patched data (flag bit 5)"));
    }
    if e.flags & 0x40 != 0 {
        return Err(bad_zip("strong encryption (flag bit 6)"));
    }
    let local = if le16(&head, 6) & 0x800 != 0 { decode_utf8(&raw)? } else { decode_cp437(&raw) };
    if local != e.orig {
        return Err(bad_zip(format!(
            "File name in directory {} and header {} differ.",
            py_repr(&e.orig),
            py_repr_bytes(&raw)
        )));
    }
    if let Some(end) = e.end {
        if data_at as i128 + e.csize as i128 > end && end != e.offset {
            return Err(bad_zip(format!("Overlapped entries: {} (possible zip bomb)", py_repr(&e.orig))));
        }
    }
    f.seek(SeekFrom::Start(data_at))?;
    let packed = Packed { file: f, left: e.csize };
    let source = match e.method {
        0 => Source::Stored(packed),
        8 => Source::Deflated { packed, inflate: flate2::Decompress::new(false), input: Vec::new(), at: 0 },
        12 => Source::Stream(Box::new(bzip2::read::BzDecoder::new(packed))),
        14 => Source::Stream(Box::new(lzma(packed, e.size)?)),
        _ => return Err(bad_zip("That compression method is not supported")),
    };
    Ok(ZipData { source, left: e.size, crc: crc32fast::Hasher::new(), expected: e.crc, name: e.name.clone(), eof: false, checked: false })
}

/// ZIP's LZMA: a 4-byte header (version, properties size), the 5 LZMA1 properties, then raw LZMA data.
fn lzma(mut packed: Packed<'_>, size: u64) -> Res<lzma_rust2::LzmaReader<Packed<'_>>> {
    let short = |e: io::Error| match Fail::from(e) {
        Fail::Io(e) if e.kind() == io::ErrorKind::UnexpectedEof => bad_zip("Compressed data ended before the LZMA properties."),
        other => other,
    };
    let mut head = [0u8; 4];
    packed.read_exact(&mut head).map_err(short)?;
    let props_size = u16::from_le_bytes([head[2], head[3]]) as usize;
    let mut props = vec![0u8; props_size];
    packed.read_exact(&mut props).map_err(short)?;
    if props_size != 5 {
        return Err(bad_zip("Invalid or unsupported options"));
    }
    // Matches cannot reach before the start of the member, so a dictionary larger than it is never used.
    let dict = u32::from_le_bytes([props[1], props[2], props[3], props[4]]).min(size.clamp(4096, u32::MAX as u64) as u32);
    lzma_rust2::LzmaReader::new_with_props(packed, size, props[0], dict, None)
        .map_err(|e| bad_zip(format!("Invalid or unsupported options: {e}")))
}

/// A member's compressed bytes (`_read2`): running out before `left` is EOFError.
struct Packed<'a> {
    file: &'a mut File,
    left: u64,
}

impl Read for Packed<'_> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if self.left == 0 || out.is_empty() {
            return Ok(0);
        }
        let want = out.len().min(usize::try_from(self.left).unwrap_or(usize::MAX));
        let got = self.file.read(&mut out[..want])?;
        if got == 0 {
            return Err(damaged(""));
        }
        self.left -= got as u64;
        Ok(got)
    }
}

enum Source<'a> {
    Stored(Packed<'a>),
    Deflated { packed: Packed<'a>, inflate: flate2::Decompress, input: Vec<u8>, at: usize },
    /// bzip2 and LZMA.
    Stream(Box<dyn Read + 'a>),
}

/// `ZipExtFile`: at most `size` bytes, the CRC checked at the end.
struct ZipData<'a> {
    source: Source<'a>,
    left: u64,
    crc: crc32fast::Hasher,
    expected: u32,
    name: String,
    eof: bool,
    checked: bool,
}

impl ZipData<'_> {
    /// Some output, or none at the end of the member's data.
    fn produce(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let made = match &mut self.source {
            Source::Stored(packed) => packed.read(out)?,
            Source::Stream(stream) => stream.read(out).map_err(|e| {
                if e.get_ref().is_some_and(|r| r.is::<Damaged>()) { e } else { damaged(format!("Invalid data stream: {e}")) }
            })?,
            Source::Deflated { packed, inflate, input, at } => loop {
                if *at >= input.len() && packed.left > 0 {
                    input.resize(packed.left.min(65536) as usize, 0);
                    let got = packed.read(input)?;
                    input.truncate(got);
                    *at = 0;
                }
                let (before_in, before_out) = (inflate.total_in(), inflate.total_out());
                let status = inflate
                    .decompress(&input[*at..], out, flate2::FlushDecompress::None)
                    .map_err(|e| damaged(format!("Error -3 while decompressing data: {}", e.message().unwrap_or("invalid data"))))?;
                *at += (inflate.total_in() - before_in) as usize;
                let made = (inflate.total_out() - before_out) as usize;
                if status == flate2::Status::StreamEnd {
                    self.eof = true;
                }
                if made > 0 || self.eof || (packed.left == 0 && *at >= input.len()) {
                    break made;
                }
            },
        };
        if made == 0 {
            self.eof = true;
        }
        Ok(made)
    }
}

impl Read for ZipData<'_> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if out.is_empty() {
            return Ok(0);
        }
        loop {
            if self.checked {
                return Ok(0);
            }
            if self.eof || self.left == 0 {
                self.eof = true;
                if self.crc.clone().finalize() != self.expected {
                    return Err(damaged(format!("Bad CRC-32 for file {}", py_repr(&self.name))));
                }
                self.checked = true;
                return Ok(0);
            }
            let want = out.len().min(usize::try_from(self.left).unwrap_or(usize::MAX));
            let n = self.produce(&mut out[..want])?;
            if n > 0 {
                self.crc.update(&out[..n]);
                self.left -= n as u64;
                return Ok(n);
            }
        }
    }
}

const S_IFMT: u32 = 0o170000;
const S_IFLNK: u32 = 0o120000;

fn zip_members(archive: &Path, limits: Limits, pass: Pass, warnings: &mut Vec<String>, on: &mut OnMember) -> Res<()> {
    let mut f = File::open(archive)?;
    let entries = zip_entries(&mut f)?;
    let count = entries.len() as u128;
    check_limits(archive, count, 0, limits)?;
    let mut total: i128 = 0;
    for e in &entries {
        if e.flags & 1 != 0 {
            return Err(Fail::Value("Cannot unpack encrypted ZIP files. Decrypt the archive and retry.".into()));
        }
        if e.size as u128 > MAX_RATIO * (e.csize as u128).max(1) {
            return Err(unsafe_ratio(archive));
        }
        total += e.size as i128;
        check_limits(archive, count, total, limits)?;
        if let Pass::Headers = pass {
            on(e.name.as_bytes(), e.size as i128, None)?;
            continue;
        }
        let mut data = zip_open(&mut f, e)?;
        if (e.external >> 16) & S_IFMT == S_IFLNK {
            warnings.push(format!("Skipped symbolic link {} in {}.", e.name, file_name(archive)));
        } else if !e.is_dir() {
            on(e.name.as_bytes(), e.size as i128, Some(&mut data))?;
        }
        // ZIP checks CRC only when read to completion, including skipped files.
        io::copy(&mut data, &mut io::sink())?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_formatting() {
        assert_eq!(commas(1_000_000), "1,000,000");
        assert_eq!(commas(999), "999");
        assert_eq!(commas(-1234), "-1,234");
        assert_eq!(py_ascii(b"bad\xffname.md"), "'bad\\udcffname.md'");
        assert_eq!(py_ascii("it's é".as_bytes()), "\"it's \\xe9\"");
        assert_eq!(py_repr_bytes(b"\x1fx"), "b'\\x1fx'");
        assert_eq!(decode_cp437(b"a\x80\xff"), "aÇ\u{a0}");
        let Err(Fail::Value(m)) = decode_utf8(b"ab\xff") else { panic!() };
        assert_eq!(m, "'utf-8' codec can't decode byte 0xff in position 2: invalid start byte");
        let Err(Fail::Value(m)) = decode_utf8(b"ab\xe2\x82") else { panic!() };
        assert_eq!(m, "'utf-8' codec can't decode bytes in position 2-3: unexpected end of data");
    }

    #[test]
    fn python_int_parsing() {
        assert_eq!(py_int(b" 17 ", 8), Some(15));
        assert_eq!(py_int(b"0o1_7", 8), Some(15));
        assert_eq!(py_int(b"-12", 10), Some(-12));
        assert_eq!(py_int(b"1__2", 10), None);
        assert_eq!(py_int(b"8", 8), None);
        assert_eq!(nti(b"0000012\0"), Some(10));
        assert_eq!(nti(b"\0\0\0\0\0\0\0\0"), Some(0));
        assert_eq!(nti(&[0o200, 0, 0, 0, 0, 0, 0, 1]), Some(1));
        assert_eq!(nti(&[0o377; 8]), Some(-1));
    }

    #[test]
    fn member_names() {
        let a = Path::new("x.zip");
        assert!(check_member_name("../a.md", a).is_err());
        assert!(check_member_name("/a.md", a).is_err());
        assert!(check_member_name("C:a.md", a).is_err());
        assert!(check_member_name("\\\\host\\share\\a.md", a).is_err());
        assert_eq!(check_member_name("./a\\b.md", a).unwrap(), "a/b.md");
        assert_eq!(ext_lower("dir.x/READ.ME.PDF"), "pdf");
        assert_eq!(ext_lower(".hidden"), "");
    }

    struct Fixed(u64, Option<i64>);

    impl Space for Fixed {
        fn free_bytes(&self, _: &Path) -> io::Result<u64> {
            Ok(self.0)
        }
        fn inodes(&self, _: &Path) -> io::Result<Option<(u64, i64)>> {
            Ok(self.1.map(|n| (1000, n)))
        }
    }

    fn tar_gz(dir: &Path, members: &[(&str, &[u8])]) -> PathBuf {
        let mut b = tar::Builder::new(Vec::new());
        for (name, data) in members {
            let mut h = tar::Header::new_ustar();
            h.set_size(data.len() as u64);
            h.set_mode(0o644);
            h.set_cksum();
            b.append_data(&mut h, name, *data).unwrap();
        }
        let raw = b.into_inner().unwrap();
        let mut gz = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        io::Write::write_all(&mut gz, &raw).unwrap();
        let path = dir.join("a.tar.gz");
        fs::write(&path, gz.finish().unwrap()).unwrap();
        path
    }

    #[test]
    fn free_space_is_checked_before_the_first_file() {
        let dir = tempfile::tempdir().unwrap();
        let archive = tar_gz(dir.path(), &[("a.md", b"0123456789"), ("b.md", b"0123456789")]);
        let into = dir.path().join("out");
        let run = |space: &dyn Space| unpack(&archive, "", &into, Limits::default(), &[], &mut HashMap::new(), space);
        let err = run(&Fixed((64 << 20) + 19, None)).unwrap_err();
        assert!(err.starts_with("Not enough free space to unpack a.tar.gz. Free at least 67,108,884 bytes"), "{err}");
        assert!(!into.exists());
        let err = run(&Fixed(1 << 30, Some(60))).unwrap_err();
        assert!(err.contains("Free at least 66 inodes"), "{err}");
        let done = run(&Fixed((64 << 20) + 20, Some(1000))).unwrap();
        assert_eq!(done.members.iter().map(|m| m.0.as_str()).collect::<Vec<_>>(), ["a.md", "b.md"]);
    }

    #[test]
    fn tar_end_marker_and_damage() {
        let dir = tempfile::tempdir().unwrap();
        let archive = tar_gz(dir.path(), &[("sub/a.md", b"x")]);
        let into = dir.path().join("out");
        let done = unpack(&archive, "p/", &into, Limits::default(), &[], &mut HashMap::new(), &SystemSpace).unwrap();
        assert_eq!(done.members, [("p/sub/a.md".to_owned(), into.join("p").join("sub").join("a.md"))]);
        let bytes = fs::read(&archive).unwrap();
        fs::write(&archive, &bytes[..bytes.len() - 1]).unwrap();
        let err = unpack(&archive, "", &dir.path().join("o2"), Limits::default(), &[], &mut HashMap::new(), &SystemSpace).unwrap_err();
        assert!(err.starts_with(ARCHIVE_ERROR), "{err}");
    }

    #[test]
    fn zstd_needs_complete_frames() {
        let mut empty = Zstd::new(&b""[..]).unwrap();
        assert!(empty.read(&mut [0; 16]).is_err());
        let frame = zstd::encode_all(&b"hello"[..], 3).unwrap();
        let mut two = Vec::new();
        Zstd::new(&[frame.clone(), frame.clone()].concat()[..]).unwrap().read_to_end(&mut two).unwrap();
        assert_eq!(two, b"hellohello");
        let mut cut = Vec::new();
        assert!(Zstd::new(&frame[..frame.len() - 1]).unwrap().read_to_end(&mut cut).is_err());
    }
}
