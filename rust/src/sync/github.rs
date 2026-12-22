//! Shallow, non-interactive GitHub imports at one commit (port of 0.4's `github.py` and the `--from-github` branch of
//! 0.4's `docrag-ingest add`). Git never receives credentials on argv: a token travels in Git's environment config.

use crate::writer::fs::Shown;
use super::{fold, ingest, locked, quote, IngestError, IngestFile, SyncOpts, IMAGE_EXTS};
use crate::store;
use base64::Engine as _;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

pub struct Args {
    pub repo: String,
    pub git_ref: Option<String>,
    pub paths: Vec<String>,
    pub version: Option<String>,
    pub is_latest: bool,
    pub replace: bool,
    pub reconvert: bool,
}

pub struct Checkout {
    pub files: Vec<(String, PathBuf)>,
    /// `<base>/<owner>/<repo>/blob/`: a file's source address is this, the commit and its quoted path.
    pub prefix: String,
    pub commit: String,
    pub paths: Vec<String>,
    pub version: String,
    /// Names of files whose content is in Git LFS, left out.
    pub lfs: Vec<String>,
}

/// A Git LFS pointer: the repository holds this short text, and the LFS server the file.
fn is_lfs_pointer(path: &Path) -> bool {
    std::fs::read(path).is_ok_and(|text| text.starts_with(b"version https://git-lfs.github.com/spec/"))
}

/// The most LFS files one warning names.
const LFS_NAMED: usize = 50;

fn lfs_warning(names: &[String]) -> String {
    let more = names.len().saturating_sub(LFS_NAMED);
    let more = if more > 0 { format!(" and {more} more") } else { String::new() };
    format!("Skipped {} files kept in Git LFS, because the repository holds only pointers to them: {}{more}. To import \
             them, clone the repository, run git lfs pull and add the cloned folder with docrag add.",
            names.len(), names[..names.len().min(LFS_NAMED)].join(", "))
}

/// The parts of `urllib.parse.urlsplit` the base address check needs.
struct Url {
    scheme: String,
    netloc: String,
    path: String,
    username: bool,
    hostname: bool,
    query: bool,
    fragment: bool,
}

fn urlsplit(url: &str) -> Url {
    let (scheme, rest) = match url.split_once(':') {
        Some((s, rest)) if !s.is_empty() && s.chars().next().is_some_and(|c| c.is_ascii_alphabetic())
            && s.chars().all(|c| c.is_ascii_alphanumeric() || "+-.".contains(c)) => (s.to_ascii_lowercase(), rest),
        _ => (String::new(), url),
    };
    let (rest, fragment) = rest.split_once('#').map_or((rest, ""), |(a, b)| (a, b));
    let (rest, query) = rest.split_once('?').map_or((rest, ""), |(a, b)| (a, b));
    let (netloc, path) = match rest.strip_prefix("//") {
        Some(after) => after.find('/').map_or((after, ""), |i| (&after[..i], &after[i..])),
        None => ("", rest),
    };
    let host = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let host = if host.starts_with('[') { host.split(']').next().unwrap_or("").trim_start_matches('[') } else { host.split(':').next().unwrap_or("") };
    Url {
        scheme,
        netloc: netloc.to_string(),
        path: path.to_string(),
        username: netloc.contains('@'),
        hostname: !host.is_empty(),
        query: !query.is_empty(),
        fragment: !fragment.is_empty(),
    }
}

fn word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn unquote(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            if let (Some(h), Some(l)) = ((b[i + 1] as char).to_digit(16), (b[i + 2] as char).to_digit(16)) {
                out.push((h * 16 + l) as u8);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// The folder a `file:` URL path names, as Python's `url2pathname` reads it: on Windows `/C:/srv` is `C:/srv`.
fn file_url_path(path: &str, windows: bool) -> PathBuf {
    let path = unquote(path);
    let b = path.as_bytes();
    if windows && b.len() >= 3 && b[0] == b'/' && b[1].is_ascii_alphabetic() && b[2] == b':' {
        return PathBuf::from(&path[1..]);
    }
    PathBuf::from(path)
}

struct Git {
    root: PathBuf,
    env: Vec<(String, String)>,
    remove: Vec<String>,
}

impl Git {
    fn command(&self, args: &[&str]) -> Command {
        let mut c = Command::new("git");
        c.arg("-c").arg("http.followRedirects=false").args(args).current_dir(&self.root);
        for key in &self.remove {
            c.env_remove(key);
        }
        for (k, v) in &self.env {
            c.env(k, v);
        }
        c
    }

    fn run(&self, args: &[&str]) -> Result<String, String> {
        let failed = || format!("Git {} failed. Check the repository, ref and access settings.", args[0]);
        let out = self.command(args).stdin(Stdio::null()).output().map_err(|_| failed())?;
        if !out.status.success() {
            return Err(failed());
        }
        String::from_utf8(out.stdout).map(|s| s.trim_matches('\n').to_string()).map_err(|_| failed())
    }
}

pub fn checkout(root: &Path, args: &Args, cfg: &crate::engine::Config, warnings: &mut Vec<String>) -> Result<Checkout, String> {
    let repo = &args.repo;
    let parts: Vec<&str> = repo.split('/').collect();
    if parts.len() != 2
        || parts.iter().any(|p| p.is_empty() || p.starts_with('.') || !p.chars().all(|c| word(c) || c == '.' || c == '-'))
    {
        return Err("Supply a GitHub repository as OWNER/REPO.".into());
    }
    let base = if cfg.github_base_url.is_empty() { "https://github.com" } else { cfg.github_base_url.as_str() };
    let base = base.trim_end_matches('/').to_string();
    let parsed = urlsplit(&base);
    if !(parsed.scheme == "https" || parsed.scheme == "file")
        || parsed.username
        || parsed.query
        || parsed.fragment
        || (parsed.scheme == "https" && !parsed.hostname)
        || (parsed.scheme == "file" && !parsed.netloc.is_empty())
    {
        return Err("Set github_base_url to an HTTPS address without credentials or a local file URL.".into());
    }
    let url = format!("{base}/{repo}");
    let reference = args.git_ref.clone().unwrap_or_else(|| "HEAD".into());
    if reference.starts_with('-')
        || reference.is_empty()
        || !reference.chars().all(|c| word(c) || "./+-".contains(c))
        || reference.contains("..")
    {
        return Err("Pass a branch, tag or commit as --ref.".into());
    }
    let paths = args
        .paths
        .iter()
        .map(|p| store::clean_rel_name(p.trim_matches('/')))
        .collect::<Result<Vec<_>, _>>()?;
    if args.paths.iter().any(|p| p.starts_with('/') || p.contains('\\') || p.contains('[')) {
        return Err("Use repository-relative folders without patterns for --path.".into());
    }

    let mut env = vec![
        ("GIT_TERMINAL_PROMPT".to_string(), "0".to_string()),
        ("GIT_CONFIG_NOSYSTEM".to_string(), "1".to_string()),
        ("GIT_CONFIG_GLOBAL".to_string(), if cfg!(windows) { "nul" } else { "/dev/null" }.to_string()),
    ];
    let mut remove: Vec<String> = std::env::vars_os()
        .filter_map(|(k, _)| k.into_string().ok())
        .filter(|k| k.starts_with("GIT_"))
        .collect();
    if !cfg.github_token_env.is_empty() {
        let key = &cfg.github_token_env;
        let token = std::env::var(key).ok().filter(|t| !t.is_empty())
            .ok_or("Set the environment variable named by github_token_env and retry.")?;
        remove.push(key.clone());
        if parsed.scheme == "https" {
            let secret = base64::engine::general_purpose::STANDARD.encode(format!("x-access-token:{token}"));
            env.push(("GIT_CONFIG_COUNT".into(), "1".into()));
            env.push(("GIT_CONFIG_KEY_0".into(), format!("http.{base}/.extraHeader")));
            env.push(("GIT_CONFIG_VALUE_0".into(), format!("Authorization: Basic {secret}")));
        }
    }
    let git = Git { root: root.to_path_buf(), env, remove };

    std::fs::create_dir(root).map_err(|e| format!("Cannot create {}. Free space and retry. {e}", root.shown()))?;
    git.run(&["init", "-q"])?;
    let mut remote = format!("{url}.git");
    if parsed.scheme == "file" && file_url_path(&parsed.path, cfg!(windows)).join(repo).is_dir() {
        remote = url.clone();
    }
    git.run(&["remote", "add", "origin", &remote])?;
    let tag_ref = format!("refs/tags/{reference}");
    let tag = args.git_ref.is_some() && !git.run(&["ls-remote", "--tags", "--refs", "origin", &tag_ref])?.is_empty();
    git.run(&["fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", if tag { &tag_ref } else { &reference }])?;
    let commit = git.run(&["rev-parse", "FETCH_HEAD^{commit}"])?;
    let version = match (&args.version, tag) {
        (_, true) => reference.clone(),
        (Some(v), false) => v.clone(),
        (None, false) => git.run(&["rev-parse", "--short", &commit])?,
    };
    // Without -l: in a blob-less clone, asking for sizes downloads every blob. Count and filter first.
    let mut tree_args = vec!["--literal-pathspecs", "ls-tree", "-rz", commit.as_str(), "--"];
    tree_args.extend(paths.iter().map(String::as_str));
    let listing = git.run(&tree_args)?;
    let entries: Vec<&str> = listing.split('\0').filter(|e| !e.is_empty()).collect();
    if entries.len() as u64 > cfg.max_archive_files {
        return Err("Too many GitHub files. Narrow --path and retry.".into());
    }
    let mut skipped = 0;
    let mut files = Vec::new();
    let mut blobs = Vec::new();
    let mut used: HashMap<String, String> = HashMap::new();
    let mut folders: HashSet<String> = HashSet::new();
    let mut clashes = Vec::new();
    for entry in entries {
        let Some((info, name)) = entry.split_once('\t') else { continue };
        let fields: Vec<&str> = info.split_whitespace().collect();
        let [mode, _, oid] = fields[..] else { continue };
        let ext = super::ext_lower(name);
        if !matches!(mode, "100644" | "100755")
            || !(store::INGEST_EXTS.contains(&ext.as_str()) || IMAGE_EXTS.contains(&ext.as_str()))
            || name.split('/').any(store::is_hidden)
        {
            skipped += 1;
            continue;
        }
        let Ok(rel) = store::clean_rel_name(name) else {
            skipped += 1;
            continue;
        };
        // Two entries that clean to one name (or a file and a folder of that name) can't both be stored: keep the
        // first and report the rest, like any other entry that can't be imported.
        let key = fold(&rel);
        let segments: Vec<&str> = key.split('/').collect();
        let parents: Vec<String> = (1..segments.len()).map(|i| segments[..i].join("/")).collect();
        if used.contains_key(&key) || folders.contains(&key) || parents.iter().any(|p| used.contains_key(p)) {
            let other = used.get(&key).or_else(|| parents.iter().find_map(|p| used.get(p))).map_or("a folder", String::as_str);
            clashes.push(format!("Skipped GitHub entry {name} because its name clashes with {other}."));
            continue;
        }
        used.insert(key, name.to_string());
        folders.extend(parents);
        let dest = root.join(&rel);
        blobs.push((oid.to_string(), dest.clone()));
        if store::INGEST_EXTS.contains(&ext.as_str()) {
            files.push((store::nfc(&rel).into_owned(), dest));
        }
    }
    if skipped > 0 {
        warnings.push(format!("Skipped {skipped} unsupported, hidden or non-portable GitHub entries."));
    }
    warnings.extend(clashes);
    let blobs = sized(&git, blobs, cfg)?;
    // Read exactly the objects we sized. A checkout can apply filters and
    // line-ending conversions even with the user's Git configuration disabled.
    let error = || "Cannot read a GitHub file. Check the repository and retry.".to_string();
    let mut child = git
        .command(&["cat-file", "--batch"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| error())?;
    let mut lfs = Vec::new();
    let result = (|| -> Result<(), String> {
        let mut stdin = child.stdin.take().ok_or_else(error)?;
        let mut stdout = BufReader::new(child.stdout.take().ok_or_else(error)?);
        for (oid, size, dest) in &blobs {
            if let Some(parent) = dest.parent() {
                std::fs::create_dir_all(parent).map_err(|e| format!("Cannot create {}. Free space and retry. {e}", parent.shown()))?;
            }
            stdin.write_all(format!("{oid}\n").as_bytes()).and_then(|_| stdin.flush()).map_err(|_| error())?;
            let mut header = String::new();
            stdout.read_line(&mut header).map_err(|_| error())?;
            if header != format!("{oid} blob {size}\n") {
                return Err(error());
            }
            let mut out = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(dest)
                .map_err(|e| format!("Cannot write {}. Free space and retry. {e}", dest.shown()))?;
            let copied = std::io::copy(&mut (&mut stdout).take(*size), &mut out).map_err(|_| error())?;
            let mut newline = [0u8; 1];
            if copied != *size || stdout.read_exact(&mut newline).is_err() || newline[0] != b'\n' {
                return Err(error());
            }
            drop(out);
            if *size <= 1024 && is_lfs_pointer(dest) {
                // Left out as a file the repository does not have: a linked image is then a missing image.
                std::fs::remove_file(dest).map_err(|e| format!("Cannot remove {}. Check permissions and retry. {e}", dest.shown()))?;
                lfs.push(dest.strip_prefix(root).unwrap_or(dest).to_string_lossy().replace('\\', "/"));
            }
        }
        Ok(())
    })();
    let _ = child.kill();
    let _ = child.wait();
    result?;
    if !lfs.is_empty() {
        let skipped: HashSet<&str> = lfs.iter().map(String::as_str).collect();
        files.retain(|(name, _)| !skipped.contains(name.as_str()));
        warnings.push(lfs_warning(&lfs));
    }
    Ok(Checkout { files, prefix: format!("{url}/blob/"), commit, paths, version, lfs })
}

/// Sizes of the selected blobs, one at a time: in a blob-less clone each check downloads that blob, so stop at
/// the first one that breaks a limit instead of fetching the whole selection first.
fn sized(git: &Git, blobs: Vec<(String, PathBuf)>, cfg: &crate::engine::Config) -> Result<Vec<(String, u64, PathBuf)>, String> {
    let (limit_one, limit_all) = (cfg.max_upload_mb.saturating_mul(1 << 20), cfg.max_unpacked_gb.saturating_mul(1 << 30));
    let error = || "Cannot read a GitHub file. Check the repository and retry.".to_string();
    let mut child = git
        .command(&["cat-file", "--batch-check"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| error())?;
    let result = (|| {
        let mut stdin = child.stdin.take().ok_or_else(error)?;
        let mut stdout = BufReader::new(child.stdout.take().ok_or_else(error)?);
        let mut out = Vec::new();
        let mut total = 0u64;
        for (oid, dest) in blobs {
            stdin.write_all(format!("{oid}\n").as_bytes()).and_then(|_| stdin.flush()).map_err(|_| error())?;
            let mut line = String::new();
            stdout.read_line(&mut line).map_err(|_| error())?;
            let answer: Vec<&str> = line.split_whitespace().collect();
            let size = match answer[..] {
                [o, "blob", size] if o == oid => size.parse::<u64>().map_err(|_| error())?,
                _ => return Err(error()),
            };
            total = total.saturating_add(size);
            if size > limit_one || total > limit_all {
                return Err("GitHub selection exceeds size limits. Narrow --path and retry.".into());
            }
            out.push((oid, size, dest));
        }
        Ok(out)
    })();
    let _ = child.kill();
    let _ = child.wait();
    result
}

pub fn removed(rows: &[store::Meta], files: &[(String, PathBuf)], lfs: &[String], prefix: &str, paths: &[String]) -> Vec<String> {
    let present: HashSet<&str> = files.iter().map(|(name, _)| name).chain(lfs).map(String::as_str).collect();
    let mut previous: Vec<String> = rows
        .iter()
        .filter(|row| row.source_url.starts_with(prefix))
        .map(|row| store::nfc(&super::source_name(row)).into_owned())
        .filter(|name| !present.contains(name.as_str()))
        .collect();
    previous.sort();
    previous.dedup();
    previous
        .into_iter()
        .filter(|name| paths.is_empty() || paths.iter().any(|p| name.starts_with(&format!("{p}/"))))
        .map(|name| format!("Removed upstream: {name}. The stored copy was kept."))
        .collect()
}

/// 0.4's `docrag-ingest add --from-github`: check out, then hand each file over with its provenance. Prints the
/// results (also the completed ones of a failed import), as the Python command does.
pub fn import(args: &Args, cfg: &crate::engine::Config, o: &SyncOpts) -> Result<(), IngestError> {
    let failed = IngestError::Failed;
    if let Some(v) = &args.version {
        store::check_version(v).map_err(failed)?;
    }
    super::prepare(o).map_err(failed)?;
    let td = tempfile::Builder::new()
        .prefix("docrag-unzip-")
        .tempdir()
        .map_err(|e| failed(format!("Cannot create a temporary folder. Free space and retry. {e}")))?;
    let repo = td.path().join("repo");
    let mut warnings = Vec::new();
    let mut results: Vec<Value> = Vec::new();
    let mut total = 0;
    let outcome = (|| -> Result<(), IngestError> {
        let co = checkout(&repo, args, cfg, &mut warnings).map_err(failed)?;
        let rows = locked(o, || super::tool_rows(&o.md, &o.category, &o.vendor, &o.tool)).map_err(failed)?;
        warnings.extend(removed(&rows, &co.files, &co.lfs, &co.prefix, &co.paths));
        if co.version.contains(',') {
            return Err(failed("Choose a version without commas. The -V filter separates versions with commas.".into()));
        }
        if !store::component(&co.version) {
            return Err(failed(format!("invalid version: {}", co.version)));
        }
        let names = super::markdown_names(co.files.iter().map(|(rel, _)| rel.as_str()), &rows, &co.version).map_err(failed)?;
        total = co.files.len();
        for (rel, path) in &co.files {
            // The address has the name as the repository spells it, not the stored NFC form.
            let given = path.strip_prefix(&repo).map_or_else(|_| rel.clone(), |p| p.to_string_lossy().replace('\\', "/"));
            let source_url = format!("{}{}/{}", co.prefix, co.commit, quote(&given, "/"));
            let file = IngestFile {
                is_latest: args.is_latest,
                markdown_name: &names[rel],
                source_url: &source_url,
                source_version: &co.commit,
                image_root: Some(&repo),
                replace: args.replace,
                reconvert: args.reconvert,
                ..IngestFile::new(path, rel, &co.version)
            };
            match ingest(&file, o) {
                Ok(res) => results.push(res),
                Err(e @ IngestError::Interrupted(_)) => return Err(e),
                Err(e) if co.files.len() > 1 => {
                    let published = results.iter().filter(|r| r["status"] == "ingested").count();
                    let message = format!("{} Published {published} of {} files. Rerunning the same command skips files already in the store.",
                        e.message(), co.files.len());
                    return Err(match e {
                        IngestError::Exists(_) => IngestError::Exists(message),
                        _ => IngestError::Failed(message),
                    });
                }
                Err(e) => return Err(e),
            }
        }
        if co.files.is_empty() && warnings.is_empty() {
            let exts: Vec<String> = store::INGEST_EXTS.iter().map(|e| format!(".{e}")).collect();
            warnings.push(format!("Found no supported files to add. Supported types: {} and their archives.", exts.join(", ")));
        }
        Ok(())
    })();
    // As 0.4's docrag-ingest add: a signal before the refresh reports what was published, with the results; one during
    // the refresh ends the import without them (KeyboardInterrupt raised inside the refresh).
    let stopped = crate::writer::stop::stopping();
    let outcome = if stopped {
        let published = results.iter().filter(|r| r["status"] == "ingested").count();
        Err(IngestError::Interrupted(format!("Add interrupted. Published {published} of {total} files. Rerunning the \
                                              same command skips files already in the store.")))
    } else {
        outcome
    };
    let index = super::refresh_index(o, &mut results);
    if !stopped && crate::writer::stop::stopping() {
        return Err(super::interrupted());
    }
    if !warnings.is_empty() {
        match results.first_mut() {
            Some(first) => {
                let mut all: Vec<Value> = warnings.iter().map(|w| json!(w)).collect();
                all.extend(first["warnings"].as_array().cloned().unwrap_or_default());
                first["warnings"] = json!(all);
            }
            None => results.push(json!({"status": "skipped", "warnings": warnings})),
        }
    }
    println!("{}", super::py_dumps(&json!({"results": results}), Some(2), true));
    outcome?;
    index.map(|_| ()).map_err(failed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn base_addresses() {
        let ok = |u: &str| {
            let p = urlsplit(u);
            (p.scheme == "https" || p.scheme == "file") && !p.username && !p.query && !p.fragment
                && (p.scheme != "https" || p.hostname) && (p.scheme != "file" || p.netloc.is_empty())
        };
        assert!(ok("https://github.com"));
        assert!(ok("file:///srv/git"));
        assert!(!ok("https://user@github.com"));
        assert!(!ok("http://github.com"));
        assert!(!ok("https://github.com?x=1"));
        assert!(!ok("file://host/srv"));
        assert!(!ok("https:///path"));
    }

    #[test]
    fn file_url_paths() {
        assert_eq!(file_url_path("/C:/Users/a%20b", true), PathBuf::from("C:/Users/a b"));
        assert_eq!(file_url_path("/srv/git", true), PathBuf::from("/srv/git"));
        assert_eq!(file_url_path("/C:/x", false), PathBuf::from("/C:/x"));
    }
}
