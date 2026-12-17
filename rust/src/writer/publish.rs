//! `docrag writer-add`: the Rust port of `docrag-ingest add` (cli.py `_execute`, ingest.py `ingest_path`, store.py
//! `ingest_file`/`_ingest_once`). Same arguments, same stdout `{"results": [...]}`, same exit codes (0 ok, 3 the
//! version exists with different content, 1 any other error), and the same store, byte for byte: Markdown,
//! manifests and read-only originals, versions and latest per document, `--replace` archiving the replaced
//! original. Locks, the journal and its replay are core's (`lock.rs`, `journal.rs`, `recover.rs`).
//!
//! Documents publish one at a time (Python's fallback when a batch snapshot goes stale): the store comes out the
//! same as from Python's batches, with one journal per document.
//!
//! `--from-github` runs the GitHub import (`sync::github`) with this writer; the syncs call [`add_handed`].
//!
//! A Markdown file's linked images are imported as Python imports them (`mdimages`, re-encoded by `pillow`).
//!
//! Not yet here (each refused with a plain sentence): Docling conversion (docmill only), figure captions, and PDFs
//! whose figures carry text.

use super::journal::{self, Plan, StageRegistration};
use super::lock::{Lock, WRITER_WAIT};
use super::ownership::ownership;
use super::recover::{self, Recovery};
use super::rows::{self, Row};
use super::{check_format, convert, fs as wfs, mdimages, plan, stop, Error, Result, Roots};
use crate::store;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, IsTerminal, Read, Write};
use std::path::{Path, PathBuf};

/// The arguments of `docrag-ingest add`.
#[derive(clap::Args, Debug)]
#[command(disable_version_flag = true)]
pub struct AddArgs {
    pub paths: Vec<PathBuf>,
    #[arg(long = "from-github")]
    pub from_github: Option<String>,
    #[arg(long = "ref")]
    pub git_ref: Option<String>,
    #[arg(long = "path")]
    pub path: Vec<String>,
    /// Store a single file under this relative name
    #[arg(long)]
    pub name: Option<String>,
    #[arg(long)]
    pub reconvert: bool,
    #[arg(long = "not-latest")]
    pub not_latest: bool,
    #[arg(long)]
    pub replace: bool,
    #[arg(long)]
    pub md: Option<String>,
    #[arg(long)]
    pub raw: Option<String>,
    #[arg(long)]
    pub archive: Option<String>,
    #[arg(long, default_value = "docs")]
    pub category: String,
    #[arg(long)]
    pub vendor: String,
    #[arg(long)]
    pub tool: String,
    #[arg(long = "version")]
    pub doc_version: Option<String>,
    #[arg(long = "no-compress")]
    pub no_compress: bool,
    #[arg(long, value_parser = ["docling", "docmill"])]
    pub converter: Option<String>,
    #[arg(long)]
    pub ocr: bool,
    #[arg(long = "caption-url", default_value = "")]
    pub caption_url: String,
    #[arg(long = "caption-model", default_value = "")]
    pub caption_model: String,
    #[arg(long, conflicts_with = "no_index")]
    pub index: bool,
    #[arg(long = "no-index")]
    pub no_index: bool,
}

/// One add's settings for every file (Python `IngestOpts`).
#[derive(Clone)]
struct Opts {
    category: String,
    vendor: String,
    tool: String,
    version: String,
    is_latest: bool,
    replace: bool,
    compress: bool,
    reconvert: bool,
    markdown_name: String,
    docmill: String,
    /// Provenance a sync hands over with one file (empty for a local add).
    source_url: String,
    source_version: String,
    /// The SharePoint drive and item that reserved `markdown_name`.
    graph_identity: Option<(String, String)>,
    /// `markdown-images-<sha256>` of the images a Markdown file brings ("" for none), and whether a raster image it
    /// links is missing.
    image_digest: String,
    missing_images: bool,
}

impl Opts {
    fn tool_rel(&self) -> String {
        format!("{}/{}/{}", self.category, self.vendor, self.tool)
    }
}

fn invalid<T>(msg: impl Into<String>) -> Result<T> {
    Err(Error::Invalid(msg.into()))
}

fn exists_message(ver: &str, rel: &str) -> String {
    format!("{ver} of {rel} already exists with a different source name or content. To replace it, pass --replace")
}

/// `store.ask_replace`: only a person at a console is asked.
fn ask_replace(ver: &str, rel: &str) -> bool {
    if !io::stdin().is_terminal() {
        return false;
    }
    eprint!("{ver} of {rel} already exists — replace it? [y/N]: ");
    let _ = io::stderr().flush();
    let mut ans = String::new();
    let _ = io::stdin().read_line(&mut ans);
    matches!(ans.trim().to_lowercase().as_str(), "y" | "yes")
}

/// `store.graph_owners`: SharePoint's reserved document keys (`md/.sharepoint_items.json`).
fn graph_owners(md: &Path) -> Result<BTreeMap<String, Vec<String>>> {
    let path = wfs::contained(md, ".sharepoint_items.json")?;
    let bytes = match fs::read(&path) {
        Ok(b) => b,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            wfs::confirmed_missing(&path, e)?;
            return Ok(BTreeMap::new());
        }
        Err(e) => return Err(e.into()),
    };
    let bad = || Error::Invalid("Invalid SharePoint identities. Restore .sharepoint_items.json from backup and retry.".into());
    let owners: BTreeMap<String, Vec<String>> = serde_json::from_slice(&bytes).map_err(|_| bad())?;
    if owners.values().any(|pair| pair.len() != 2 || pair.iter().any(String::is_empty)) {
        return Err(bad());
    }
    Ok(owners)
}

fn below(md_path: &str) -> &str {
    let rest = plan::below_version(md_path);
    rest.strip_suffix(".zst").unwrap_or(rest)
}

fn unzst(path: &str) -> &str {
    path.strip_suffix(".zst").unwrap_or(path)
}

// ---------- reading what is published (store.readable_markdown) ----------

/// Decode a stored document: exactly one complete zstd frame for `.zst`, checked against its row.
fn read_text_maybe_zst(path: &Path, row: &Row) -> Option<String> {
    let data = fs::read(path).ok()?;
    let data = if path.extension().is_some_and(|e| e == "zst") { one_frame(&data)? } else { data };
    if !checksum_matches(path, row, &wfs::sha256_hex(&data), false) {
        return None;
    }
    Some(String::from_utf8_lossy(&data).into_owned())
}

/// The text of exactly one complete zstd frame with nothing after it.
fn one_frame(data: &[u8]) -> Option<Vec<u8>> {
    let size = zstd::zstd_safe::find_frame_compressed_size(data).ok()?;
    if size != data.len() {
        return None;
    }
    let mut out = Vec::new();
    zstd::stream::read::Decoder::new(data).ok()?.single_frame().read_to_end(&mut out).ok()?;
    Some(out)
}

/// `store.checksum_matches`.
fn checksum_matches(path: &Path, row: &Row, digest: &str, retry: bool) -> bool {
    if !row.md_sha256.is_empty() && row.md_sha256 != digest {
        return false;
    }
    if path.extension().is_none_or(|e| e != "zst") {
        let Ok(sum) = recover::plain_checksum(path, &row.md_path) else { return false };
        match fs::read(sum) {
            Ok(saved) => return saved == digest.as_bytes(),
            Err(_) if retry && row.md_sha256.is_empty() => return row.docling_version.is_empty() && digest == row.raw_sha256,
            Err(_) => {}
        }
    }
    true
}

fn not_link(path: &Path) -> bool {
    !fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink())
}

/// `store.readable_markdown`: the published document is complete and matches its row (with its figures).
fn readable_markdown(path: &Path, row: &Row) -> bool {
    if !path.is_file() {
        return false;
    }
    let zst = path.extension().is_some_and(|e| e == "zst");
    if !row.docling_version.is_empty() {
        let Some(text) = read_text_maybe_zst(path, row) else { return false };
        if row.md_sha256.is_empty() && !zst && !recover::plain_checksum(path, &row.md_path).is_ok_and(|p| p.is_file()) {
            return false;
        }
        let name = path.file_name().unwrap().to_string_lossy();
        let assets = path.with_file_name(format!("{}_assets", plan::assets_stem(&name)));
        let folder = assets.file_name().unwrap().to_string_lossy().into_owned();
        return mdimages::linked_figures(&text, &folder).iter().all(|name| {
            let fig = assets.join(name);
            not_link(&assets) && not_link(&fig) && fig.is_file() && fs::read(&fig).is_ok_and(|b| store::complete_png(&b))
        });
    }
    if !zst {
        return wfs::file_hash(path).is_ok_and(|d| checksum_matches(path, row, &d, true));
    }
    match fs::read(path).ok().and_then(|data| one_frame(&data)) {
        Some(text) => checksum_matches(path, row, &wfs::sha256_hex(&text), false),
        None => false,
    }
}

// ---------- one document (store._ingest_once) ----------

enum Once {
    Done(Value),
    /// A concurrent publication changed the name: discard the stage and name it again.
    NameChanged,
}

struct Doc<'a> {
    roots: &'a Roots,
    rel: &'a str,
    snapshot: &'a Path,
    sha: String,
    ext: String,
    /// The images a Markdown file links (Python's Markdown `convert`), and the file's own name.
    linked: Option<&'a mdimages::Linked>,
    src_name: String,
}

impl Doc<'_> {
    fn same_source(&self, m: &Row) -> bool {
        !m.raw_path.is_empty() && m.raw_sha256 == self.sha && plan::source_name(m) == self.rel
    }

    /// `select_name` in `_ingest_once` (no batch).
    fn select_name(&self, o: &Opts, rows: &[Row], ver: &str, allow_replace: bool) -> Result<String> {
        let prefix = format!("{}\t{}\t{}\t", o.category, o.vendor, o.tool);
        let owners = graph_owners(&self.roots.md)?;
        if let Some((drive, item)) = &o.graph_identity {
            if owners.get(&format!("{prefix}{}", o.markdown_name)) != Some(&vec![drive.clone(), item.clone()]) {
                return invalid("SharePoint identity changed. Check the reservations and retry.");
            }
            return Ok(o.markdown_name.clone());
        }
        let mut selected = plan::markdown_names(&[self.rel.to_owned()], rows, ver, allow_replace)
            .map_err(Error::Invalid)?
            .remove(self.rel)
            .unwrap_or_default();
        // Keep a batch's disambiguated name unless history now assigns it elsewhere.
        if o.markdown_name == format!("{}.md", self.rel)
            && !rows.iter().any(|m| {
                plan::fold(&plan::source_name(m)) == plan::fold(self.rel)
                    || rows::doc_key(m) == format!("{prefix}{}", plan::fold(&o.markdown_name))
            })
        {
            selected = o.markdown_name.clone();
        }
        let reserved = owners.keys().any(|k| k.strip_prefix(&prefix).is_some_and(|k| plan::fold(k) == plan::fold(&selected)));
        if reserved
            && !rows.iter().any(|m| {
                m.version == ver
                    && rows::doc_key(m) == format!("{prefix}{}", plan::fold(&selected))
                    && plan::source_name(m) == self.rel
                    && m.raw_sha256 == self.sha
            })
        {
            return invalid("SharePoint owns this document. Sync it through SharePoint or choose a different name.");
        }
        Ok(selected)
    }

    fn ingest_once(&self, o: &Opts) -> Result<Once> {
        let md = &self.roots.md;
        let raw = &self.roots.raw;
        let convert_body = !store::TEXT_EXTS.contains(&self.ext.as_str()) || !o.image_digest.is_empty();
        let tool = wfs::contained(md, &o.tool_rel())?;
        // Resolve aliases under the publication lock, including mixed-case legacy folders.
        let (md_name, ver, name, replacing, md_rel, raw_rel, dest, assets, stage) = {
            let _lock = Lock::writer(md)?;
            check_format(md)?;
            recover::recover(self.roots, Recovery::default())?;
            let folder = plan::version_folder(&tool, &o.version)?;
            let ver = folder.file_name().unwrap().to_string_lossy().into_owned();
            let history = rows::tool_manifests(&tool)?.into_values().flat_map(|r| r.into_values()).collect::<Vec<_>>();
            let name = self.select_name(o, &history, &ver, o.replace)?;
            let replacing = o.replace && history.iter().any(|m| below(&m.md_path) == name);
            let md_name = store::clean_rel_name(&name).map_err(Error::Invalid)? + if o.compress { ".zst" } else { "" };
            let md_rel = format!("{}/{ver}/{md_name}", o.tool_rel());
            let raw_rel = format!("raw/{}/{ver}-{}/{}", o.tool_rel(), &self.sha[..12], self.rel);
            wfs::check_names(md, &md_rel)?;
            wfs::check_names(raw, &raw_rel[4..])?;
            let dest = wfs::contained(md, &md_rel)?;
            let assets = wfs::parent(&dest).join(format!("{}_assets", plan::assets_stem(&md_name)));
            let assets_name = assets.file_name().unwrap().to_string_lossy().into_owned();
            if !o.compress {
                wfs::check_write(&recover::plain_checksum(&dest, &md_rel)?)?;
            }
            if convert_body {
                wfs::check_names(&wfs::parent(&dest), &assets_name)?;
            }
            let stage = folder.join(format!(".ingest-stage.{}", wfs::token_hex(16)));
            let stage_name = stage.file_name().unwrap().to_string_lossy().into_owned();
            wfs::check_names(&folder, &format!("{stage_name}/.lock"))?;
            if convert_body {
                wfs::check_names(&folder, &format!("{stage_name}/{assets_name}"))?;
            }
            fs::create_dir_all(&folder)?;
            (md_name, ver, name, replacing, md_rel, raw_rel, dest, assets, stage)
        };
        let assets_name = assets.file_name().unwrap().to_string_lossy().into_owned();

        // `current()`: the published row this document replaces, checked under the writer lock.
        let current = || -> Result<std::result::Result<Option<Row>, ()>> {
            check_format(md)?;
            recover::recover(self.roots, Recovery::default())?;
            let all: Vec<Row> = rows::tool_manifests(&tool)?.into_values().flat_map(|r| r.into_values()).collect();
            if self.select_name(o, &all, &ver, replacing)? != name {
                return Ok(Err(()));
            }
            let rows: BTreeMap<&str, &Row> = all.iter().filter(|m| m.version == ver).map(|m| (m.md_path.as_str(), m)).collect();
            wfs::contained(md, &md_rel)?;
            let plain = unzst(&md_rel);
            if rows.keys().map(|k| unzst(k)).any(|p| plan::fold(p) == plan::fold(plain) && p != plain) {
                return invalid("The document path differs only by case. Use its stored spelling.");
            }
            if rows.values().map(|m| plan::source_name(m)).any(|s| s != self.rel && plan::fold(&s) == plan::fold(self.rel)) {
                return invalid("The source path differs only by case. Use its stored spelling.");
            }
            let sources: Vec<&str> = rows.iter().filter(|(_, m)| plan::source_name(m) == self.rel).map(|(k, _)| unzst(k)).collect();
            if !sources.is_empty() && !sources.contains(&plain) {
                return invalid("The source changed Markdown names during conversion. Retry the add.");
            }
            let mut matches: Vec<Row> = rows.iter().filter(|(k, _)| unzst(k) == plain).map(|(_, m)| (*m).clone()).collect();
            // Both storage spellings occupy the same logical document slot.
            for key in [plain.to_owned(), format!("{plain}.zst")] {
                if key != md_rel && key.ends_with(".zst") && wfs::check_names(md, &key).is_err() {
                    continue; // No compressed sibling can exist at this length.
                }
                let other = wfs::contained(md, &key)?;
                if !rows.contains_key(key.as_str()) && wfs::is_file(&other)? {
                    let mut found = Row::new(&key);
                    found.raw_sha256 = wfs::file_hash(&other)?;
                    matches.push(found);
                }
            }
            if matches.len() > 1 {
                return invalid("Both compression forms exist. Reconcile the duplicate entries first.");
            }
            if dest.exists() && !dest.is_file() {
                return invalid(format!("Destination collision at {}. Move the directory first.", dest.display()));
            }
            if let Some(m) = matches.first() {
                let prior = wfs::contained(md, &m.md_path)?;
                if prior.exists() && !prior.is_file() {
                    return invalid(format!("Destination collision at {}. Move the directory first.", prior.display()));
                }
            }
            let figured = matches.first().is_some_and(|m| !m.docling_version.is_empty());
            if (convert_body || figured) && wfs::exists(&assets)? {
                let unrelated = || -> io::Result<bool> {
                    for f in fs::read_dir(&assets)? {
                        let f = f?.path();
                        let n = f.file_name().unwrap().to_string_lossy().into_owned();
                        let digits = n.strip_prefix("fig_").and_then(|n| n.strip_suffix(".png")).unwrap_or("");
                        if !not_link(&f) || !f.is_file() || digits.len() < 3 || !digits.bytes().all(|b| b.is_ascii_digit()) {
                            return Ok(true);
                        }
                    }
                    Ok(false)
                };
                if !not_link(&assets) || !assets.is_dir() || !figured || unrelated()? {
                    return invalid(format!("Figure folder collision at {}. Move unrelated files first.", assets.display()));
                }
            }
            Ok(Ok(matches.into_iter().next()))
        };
        let readable = |m: &Row| wfs::contained(md, &m.md_path).is_ok_and(|p| readable_markdown(&p, m));
        let intact = |m: &Option<Row>| -> Result<bool> {
            // A document with figures never loses them to an import that lacks some of its images: a partial
            // reimport of the same Markdown, or a replacement (lone file or partial folder) of a figured document.
            if let Some(m) = m {
                if m.docling_version.starts_with(IMPORTED) && o.missing_images
                    && ((!o.image_digest.is_empty() && o.image_digest != m.docling_version) || !self.same_source(m))
                {
                    return invalid(format!("Cannot import {} over a document with figures because some linked images \
                                            are missing. Import the original folder or archive with all its images.",
                                           self.rel));
                }
            }
            let Some(m) = m.as_ref().filter(|m| self.same_source(m)) else { return Ok(false) };
            if o.image_digest.is_empty() && m.docling_version.starts_with(IMPORTED) {
                if o.reconvert || !readable(m) {
                    return invalid(format!("Cannot rebuild {} from Markdown alone. Import the original folder or \
                                            archive with its images.", self.rel));
                }
                return Ok(true);
            }
            Ok(!o.reconvert
                && (o.image_digest.is_empty() || o.image_digest == m.docling_version)
                && (!m.md_sha256.is_empty() || !o.replace)
                && readable(m))
        };
        let unchanged = |ex: &Row| -> Result<Value> {
            ownership(self.roots, true)?;
            let original = wfs::contained(raw, &ex.raw_path[4..])?;
            if !original.exists() || wfs::file_hash(&original)? != self.sha {
                wfs::atomic_write(&original, wfs::Data::File(self.snapshot), &self.sha)?;
            } else {
                let mode = mode_of(&original)?;
                if mode & 0o222 != 0 {
                    wfs::set_mode(&original, mode & 0o444)?;
                }
            }
            Ok(json!({"status": "already_ingested", "path": ex.md_path, "version": ver, "raw_sha256": self.sha,
                      "raw_path": ex.raw_path}))
        };

        let ex = {
            let _lock = Lock::writer(md)?;
            let Ok(ex) = current()? else { return Ok(Once::NameChanged) };
            if intact(&ex)? {
                return Ok(Once::Done(unchanged(ex.as_ref().unwrap())?));
            }
            ex
        };
        if let Some(e) = &ex {
            if !self.same_source(e) && !o.replace && !ask_replace(&ver, self.rel) {
                if e.raw_path.is_empty() {
                    return Err(Error::Exists(format!(
                        "Unmanifested document {} already exists. To archive and replace it, pass --replace.", e.md_path)));
                }
                return Err(Error::Exists(exists_message(&ver, self.rel)));
            }
        }

        let stage_rel = format!("{}/{ver}/{}", o.tool_rel(), stage.file_name().unwrap().to_string_lossy());
        let mut registration = StageRegistration::register(&stage_rel)?;
        let mut cleanup = Cleanup { stage: None, temporaries: Vec::new(), pending: md.join(".pending.json"), published: false };
        let lease = {
            let _lock = Lock::writer(md)?;
            create_private_dir(&stage)?;
            cleanup.stage = Some(stage.clone());
            Lock::acquire(&stage.join(".lock"), WRITER_WAIT)?
        };
        let mut docling_version = String::new();
        let converted: Vec<u8>;
        let mut in_memory: &[u8];
        let mut from_file;
        let body: &mut dyn io::BufRead = if convert_body {
            stop::check()?;
            let (text, version) = match self.linked {
                Some(linked) if !o.image_digest.is_empty() => linked.convert(&stage, &md_name, &self.src_name)?,
                _ => convert::convert(self.snapshot, &stage, &md_name, &o.docmill).map_err(|reason| {
                    if stop::stopping() {
                        return stop::interrupted();
                    }
                    let reason = reason.split_whitespace().collect::<Vec<_>>().join(" ");
                    Error::Invalid(format!("Cannot convert {}. Check the document and retry. {reason}", self.rel))
                })?,
            };
            if let Ok(figures) = fs::read_dir(stage.join(&assets_name)) {
                for f in figures {
                    wfs::check_names(&assets, &f?.file_name().to_string_lossy())?;
                }
            }
            docling_version = version;
            converted = text.into_bytes();
            in_memory = &converted;
            &mut in_memory
        } else {
            // A text file is copied as it streams in, never held whole, as Python copies it.
            from_file = io::BufReader::new(fs::File::open(self.snapshot)?);
            &mut from_file
        };
        let staged = plan::stage_markdown(&stage.join(".doc"), body, self.rel, o.compress).map_err(|e| Error::Io(wfs::eio(e)))?;
        let mut row = Row {
            md_path: md_rel.clone(),
            raw_path: raw_rel.clone(),
            raw_sha256: self.sha.clone(),
            category: o.category.clone(),
            vendor: o.vendor.clone(),
            tool: o.tool.clone(),
            version: ver.clone(),
            is_latest: o.is_latest,
            priority: rows::priority_of(&o.category),
            docling_version: docling_version.clone(),
            source_url: o.source_url.clone(),
            source_version: o.source_version.clone(),
            title: staged.title,
            headings: staged.headings,
            md_sha256: staged.md_sha256,
        };
        stop::check()?;
        {
            let _lock = Lock::writer(md)?;
            recover::recover(self.roots, Recovery::default())?;
            ownership(self.roots, true)?;
        }
        let original = wfs::contained(raw, &raw_rel[4..])?;
        let prepared = wfs::prepare_write(&original, wfs::Data::File(self.snapshot), &self.sha)?;
        cleanup.temporaries.push(prepared.clone());
        let mut archive = match &ex {
            Some(e) if !e.raw_path.is_empty() && e.raw_path != raw_rel => prepare_archive(self.roots, e, &mut cleanup)?,
            _ => None,
        };
        // The last stop before publishing: from here a signal waits until the document is published.
        stop::check()?;
        let _lock = Lock::writer(md)?;
        let Ok(old) = current()? else { return Ok(Once::NameChanged) };
        if intact(&old)? {
            return Ok(Once::Done(unchanged(old.as_ref().unwrap())?));
        }
        if let Some(prior) = &old {
            if !self.same_source(prior) && !o.replace && old != ex {
                return Err(Error::Exists(exists_message(&ver, self.rel)));
            }
            if self.same_source(prior) {
                row.is_latest = prior.is_latest;
                if o.image_digest.is_empty() || o.image_digest == prior.docling_version {
                    row.source_url = prior.source_url.clone();
                    row.source_version = prior.source_version.clone();
                }
            }
        }
        fs::create_dir_all(wfs::parent(&dest))?;
        if let Some(prior) = &old {
            if prior.raw_path.is_empty() {
                let rel = format!(".unmanifested/{}/{}", prior.raw_sha256, prior.md_path);
                wfs::check_names(&self.roots.archive, &rel)?;
                let backup = wfs::contained(&self.roots.archive, &rel)?;
                wfs::atomic_write(&backup, wfs::Data::File(&wfs::contained(md, &prior.md_path)?), &prior.raw_sha256)?;
            } else if prior.raw_path != raw_rel {
                // A concurrent replace may have changed which original needs archiving.
                if ex.as_ref().is_none_or(|e| e.raw_path != prior.raw_path) {
                    archive = prepare_archive(self.roots, prior, &mut cleanup)?;
                }
                if let Some((tmp, path)) = &archive {
                    wfs::publish_original(tmp, path)?;
                }
            }
        }
        if let Some(prior) = old.as_ref().filter(|m| m.docling_version.starts_with(IMPORTED)) {
            keep_imported_figures(self.roots, self.rel, prior, &assets, &stage.join(&assets_name), o.replace,
                                  &docling_version)?;
        }
        let figures = convert_body || old.as_ref().is_some_and(|m| !m.docling_version.is_empty());
        let plan = Plan {
            stage: stage_rel,
            row: row.clone(),
            old: old.clone(),
            figures,
            had_assets: figures && wfs::exists(&assets)?,
            figure_set: if figures { recover::figure_set(&stage.join(&assets_name))? } else { String::new() },
        };
        registration.withdraw()?;
        drop(lease);
        cleanup.published = true;
        journal::commit(self.roots, std::slice::from_ref(&plan), &mut vec![(prepared, original)], None, None)?;
        drop(cleanup);
        let mut result = Map::new();
        if staged.replaced {
            result.insert("warning".into(), "Invalid UTF-8 bytes were replaced. Save the source as UTF-8 and ingest again.".into());
        }
        result.insert("status".into(), "ingested".into());
        result.insert("path".into(), md_rel.into());
        result.insert("raw_path".into(), raw_rel.into());
        result.insert("version".into(), ver.into());
        result.insert("is_latest".into(), row.is_latest.into());
        result.insert("raw_sha256".into(), self.sha.clone().into());
        Ok(Once::Done(Value::Object(result)))
    }
}

/// What an attempt leaves behind on every exit: its unpublished stage (or the stage of a publication whose
/// journal is already gone) and its prepared temporaries.
struct Cleanup {
    stage: Option<PathBuf>,
    temporaries: Vec<PathBuf>,
    pending: PathBuf,
    published: bool,
}

impl Drop for Cleanup {
    fn drop(&mut self) {
        for tmp in &self.temporaries {
            let _ = wfs::discard_write(tmp);
        }
        if let Some(stage) = &self.stage {
            if !self.published || wfs::journal_absent(&self.pending) {
                let _ = fs::remove_dir_all(stage);
            }
        }
    }
}

fn create_private_dir(path: &Path) -> io::Result<()> {
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(path)
}

#[cfg(unix)]
fn mode_of(path: &Path) -> io::Result<u32> {
    use std::os::unix::fs::PermissionsExt;
    Ok(fs::metadata(path)?.permissions().mode())
}

#[cfg(not(unix))]
fn mode_of(path: &Path) -> io::Result<u32> {
    Ok(if fs::metadata(path)?.permissions().readonly() { 0o444 } else { 0o666 })
}

/// `store.prepare_archive`: verify an earlier archive copy, or stage a read-only copy of the replaced original.
fn prepare_archive(roots: &Roots, old: &Row, cleanup: &mut Cleanup) -> Result<Option<(PathBuf, PathBuf)>> {
    let rel = store::clean_rel_name(&old.raw_path[4..]).map_err(Error::Invalid)?;
    let original = wfs::contained(&roots.raw, &rel)?;
    wfs::check_names(&roots.archive, &rel)?;
    let dest = wfs::contained(&roots.archive, &rel)?;
    if original.exists() && !original.is_file() {
        return invalid(format!("Invalid original {}. Restore the file before replacing.", original.display()));
    }
    let mut source = original.clone();
    if dest.is_file() && wfs::file_hash(&dest)? == old.raw_sha256 {
        if mode_of(&dest)? & 0o222 == 0 {
            return Ok(None);
        }
        source = dest.clone();
    } else if !original.is_file() {
        return Err(Error::Io(wfs::not_found(format!(
            "Missing original. Restore it from backup before replacing.: '{}'", original.display()))));
    }
    let tmp = wfs::prepare_write(&dest, wfs::Data::File(&source), &old.raw_sha256)?;
    cleanup.temporaries.push(tmp.clone());
    Ok(Some((tmp, dest)))
}

/// The `docling_version` of a Markdown file imported with its images.
const IMPORTED: &str = "markdown-images-";

/// `store.keep_imported_figures`: figures imported with Markdown exist only in md/, so a published one never
/// changes silently: changing one needs --replace, which first archives every old figure beside the archived
/// original. A published figure that is gone from disk (the stored Markdown still links it) can't be compared, so
/// supplying it again counts as a change too.
fn keep_imported_figures(roots: &Roots, rel: &str, old: &Row, assets: &Path, new: &Path, replacing: bool,
                         marker: &str) -> Result<()> {
    let mut present: Vec<PathBuf> = Vec::new();
    if wfs::is_dir(assets)? {
        for f in fs::read_dir(assets)? {
            present.push(f?.path());
        }
    }
    present.sort();
    let name_of = |p: &Path| p.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let mut changed = std::collections::BTreeSet::new();
    for f in &present {
        let fresh = new.join(name_of(f));
        if !fresh.is_file() || wfs::file_hash(&fresh)? != wfs::file_hash(f)? {
            changed.insert(name_of(f));
        }
    }
    // Verified against its checksum; missing or damaged Markdown can't say what was published.
    let text = wfs::contained(&roots.md, &old.md_path).ok().and_then(|p| read_text_maybe_zst(&p, old));
    match text {
        // Without the stored Markdown, only the recorded image digest says which images were published.
        None if marker != old.docling_version => match fs::read_dir(new) {
            Ok(entries) if new.is_dir() => {
                for e in entries {
                    changed.insert(e?.file_name().to_string_lossy().into_owned());
                }
            }
            _ => {
                changed.insert("(all figures)".into());
            }
        },
        None => {}
        Some(text) => {
            let have: std::collections::BTreeSet<String> = present.iter().map(|p| name_of(p)).collect();
            let folder = name_of(assets);
            changed.extend(mdimages::linked_figures(&text, &folder).into_iter().filter(|n| !have.contains(n)));
        }
    }
    let Some(first) = changed.first() else { return Ok(()) }; // unchanged, or a completed import that only adds figures
    if !replacing {
        return Err(Error::Exists(format!("Importing {rel} would change its published figure {first}. To archive the \
                                          old figures and replace them, pass --replace, or import it as a new version.")));
    }
    let dir = old.raw_path[4..].rsplit_once('/').map_or("", |(d, _)| d);
    let rel = store::clean_rel_name(&format!("{dir}/{}/{}", name_of(assets), old.docling_version)).map_err(Error::Invalid)?;
    wfs::check_names(&roots.archive, &rel)?;
    let folder = wfs::contained(&roots.archive, &rel)?;
    for figure in &present {
        let dest = folder.join(name_of(figure));
        let digest = wfs::file_hash(figure)?;
        if !(dest.is_file() && wfs::file_hash(&dest)? == digest) {
            fs::create_dir_all(&folder)?;
            wfs::atomic_write(&dest, wfs::Data::File(figure), &digest)?;
        }
    }
    Ok(())
}

/// `store.ingest_file` + `ingest.ingest_path` for one file: snapshot the source, check its name, publish it.
/// A Markdown file's image links resolve against `image_root` (none for a file added on its own).
fn ingest_path(roots: &Roots, rel: &str, src: &Path, image_root: Option<&Path>, o: &Opts) -> Result<Value> {
    let snapshot_dir = crate::handoff::private_dir("docrag-source-")?;
    let snapshot = snapshot_dir.path().join(src.file_name().unwrap_or_default());
    {
        // A new file (default permissions), so the original keeps only the permissions both allow, as Python's
        // copyfile and chmod give it.
        let mut out = fs::File::create_new(&snapshot)?;
        io::copy(&mut fs::File::open(src)?, &mut out)?;
        out.sync_all()?;
        let mode = mode_of(&snapshot)? & mode_of(src)? & 0o666;
        wfs::set_mode(&snapshot, mode)?;
    }
    let linked = if plan::ext_lower(rel) == "md" {
        mdimages::linked_images(&snapshot, src, image_root, snapshot_dir.path())?
    } else {
        None
    };
    let mut o = o.clone();
    if let Some(l) = &linked {
        o.image_digest = l.marker.clone();
        o.missing_images = l.missing;
    }
    let image_warnings = linked.as_ref().map(|l| l.warnings.clone()).unwrap_or_default();
    let rel = store::clean_rel_name(rel).map_err(Error::Invalid)?;
    let ext = plan::ext_lower(&rel);
    if !store::INGEST_EXTS.contains(&ext.as_str()) {
        let kinds: Vec<&str> = store::INGEST_EXTS.iter().copied().chain(store::ARCHIVE_SUFFIXES).collect();
        return invalid(format!("{rel} has an unsupported file type. Choose one of {}.", kinds.join(", ")));
    }
    plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(Error::Invalid)?;
    super::validate_roots(roots)?;
    wfs::check_names(&roots.md, &format!("{}/{}", o.tool_rel(), store::norm_ver(&o.version)))?;
    let sha = wfs::file_hash(&snapshot)?;
    let folders: Vec<&str> = rel.split('/').collect();
    let folders = &folders[..folders.len() - 1];
    if folders.iter().any(|p| p.to_lowercase() == "manifest.tsv") {
        return invalid("Reserved manifest folder. Rename the manifest.tsv directory.");
    }
    if folders.iter().any(|p| p.to_lowercase().ends_with("_assets")) {
        return invalid("Reserved figure folder. Rename the _assets directory.");
    }
    let src_name = src.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let doc = Doc { roots, rel: &rel, snapshot: &snapshot, sha, ext, linked: linked.as_ref(), src_name };
    let mut retry = o.clone();
    loop {
        match doc.ingest_once(&retry)? {
            // cli.py puts a Markdown file's image warnings on its own result.
            Once::Done(mut v) => {
                if !image_warnings.is_empty() {
                    if !v["warnings"].is_array() {
                        v["warnings"] = json!([]);
                    }
                    if let Some(all) = v["warnings"].as_array_mut() {
                        all.extend(image_warnings.into_iter().map(Value::from));
                    }
                }
                return Ok(v);
            }
            // A concurrent publication is never an implicit format replacement.
            Once::NameChanged => {
                retry.replace = false;
                retry.markdown_name = String::new();
            }
        }
    }
}

// ---------- the command (cli.py) ----------

/// Where `collect` unpacks archives, and the limits it applies (cli.py `_collect`'s `unzip_dir` and `limits`).
struct Unzip<'a> {
    dir: &'a Path,
    limits: super::unpack::Limits,
    /// Inode charges shared by the archives of one batch.
    reserved: std::collections::HashMap<u64, u64>,
    next: usize,
}

impl Unzip<'_> {
    /// Unpack one archive stored as `rel` into its own numbered folder; members keep `rel`'s folder as prefix.
    fn unpack(&mut self, archive: &Path, rel: &str, roots: &Roots, warnings: &mut Vec<String>) -> Result<Vec<(String, PathBuf)>> {
        let prefix = rel.rsplit_once('/').map(|(dir, _)| format!("{dir}/")).unwrap_or_default();
        let into = self.dir.join(self.next.to_string());
        self.next += 1;
        let store_roots = [roots.md.clone(), roots.raw.clone()];
        let done = super::unpack::unpack(archive, &prefix, &into, self.limits, &store_roots, &mut self.reserved,
                                         &super::unpack::SystemSpace)
            .map_err(Error::Invalid)?;
        warnings.extend(done.warnings);
        Ok(done.members)
    }
}

/// The files to add, as (name to store it under, file): a file keeps its name (or `--name`), a folder is walked in
/// name order and keeps its subfolders, and an archive is unpacked with its members under its own folder (cli.py
/// `_collect`).
fn collect(paths: &[PathBuf], name: Option<&str>, roots: &Roots, unzip: &mut Unzip, errors: &mut Vec<String>,
           warnings: &mut Vec<String>) -> Result<Vec<(String, PathBuf)>> {
    if name.is_some() && (paths.len() != 1 || !paths[0].is_file()) {
        return invalid("--name needs exactly one file. Check the file path or omit --name for folders and batches.");
    }
    let utf8 = |p: &Path| -> Result<String> {
        p.to_str().map(str::to_owned).ok_or_else(|| {
            Error::Invalid(format!("The name {} is not valid UTF-8. Rename it and retry.", p.display()))
        })
    };
    let mut out = Vec::new();
    for p in paths {
        let file_name = utf8(Path::new(p.file_name().unwrap_or_default()))?;
        if p.is_file() && store::is_archive(&file_name) {
            let rel = name.map(str::to_owned).unwrap_or(file_name);
            out.extend(unzip.unpack(p, &rel, roots, warnings)?);
        } else if p.is_file() {
            out.push((name.map(str::to_owned).unwrap_or(file_name), p.clone()));
        } else if p.is_dir() {
            let source = wfs::resolve(p)?;
            for root in [&roots.md, &roots.raw, &roots.archive] {
                if root.starts_with(&source) {
                    return invalid(format!("Store folder {} is inside the input tree. Move the store outside the \
                                            input folder and retry.", root.display()));
                }
            }
            let mut found = Vec::new();
            let walker = walkdir::WalkDir::new(p).sort_by_file_name().into_iter().filter_entry(|e| {
                e.depth() == 0 || !(e.file_name().to_string_lossy().starts_with('.') || e.path_is_symlink() && e.file_type().is_dir())
            });
            for entry in walker {
                let e = match entry {
                    Ok(e) => e,
                    Err(err) => {
                        errors.push(err.to_string());
                        continue;
                    }
                };
                if e.depth() == 0 || e.file_type().is_dir() {
                    continue;
                }
                let fname = e.file_name().to_string_lossy();
                let wanted = store::INGEST_EXTS.contains(&plan::ext_lower(&fname).as_str()) || store::is_archive(&fname);
                if wanted && e.file_type().is_file() {
                    let rel = utf8(e.path().strip_prefix(p).unwrap())?.replace('\\', "/");
                    found.push((rel, e.into_path()));
                }
            }
            found.sort();
            for (rel, f) in found {
                if store::is_archive(&rel) {
                    out.extend(unzip.unpack(&f, &rel, roots, warnings)?);
                } else {
                    out.push((rel, f));
                }
            }
        } else {
            return invalid(format!("File or folder not found: {}. Check the path and retry.", p.display()));
        }
    }
    Ok(out)
}

/// cli.py `_naming_inputs`: a renamed single file is named knowing its converted siblings.
fn naming_inputs(files: &[(String, PathBuf)]) -> Vec<String> {
    let mut names: Vec<String> = files.iter().map(|(rel, _)| rel.clone()).collect();
    let [(rel, src)] = files else { return names };
    let src_name = src.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let rel_name = rel.rsplit('/').next().unwrap_or(rel);
    if src_name != rel_name || store::TEXT_EXTS.contains(&plan::ext_lower(rel).as_str()) {
        return names;
    }
    let base = plan::md_name_for(&src_name, false);
    let Ok(entries) = fs::read_dir(wfs::parent(src)) else { return names };
    for other in entries.flatten() {
        let other_name = other.file_name().to_string_lossy().into_owned();
        let path = other.path();
        if path != *src
            && store::INGEST_EXTS.contains(&plan::ext_lower(&other_name).as_str())
            && plan::md_name_for(&other_name, false) == base
            && not_link(&path)
            && path.is_file()
        {
            names.push(match rel.rsplit_once('/') {
                Some((dir, _)) => format!("{dir}/{other_name}"),
                None => other_name,
            });
            break;
        }
    }
    names
}

/// `store.history`: the tool's published rows, after any interrupted publication.
fn history(roots: &Roots, o: &Opts) -> Result<Vec<Row>> {
    plan::check_opts(&o.category, &o.vendor, &o.tool, "1").map_err(Error::Invalid)?;
    let _lock = Lock::writer(&roots.md)?;
    if !wfs::journal_absent(&roots.md.join(".pending.json")) {
        check_format(&roots.md)?;
        recover::recover(roots, Recovery::default())?;
    }
    let tool = wfs::contained(&roots.md, &o.tool_rel())?;
    Ok(rows::tool_manifests(&tool)?.into_values().flat_map(|r| r.into_values()).collect())
}

/// Python's `json.dumps(..., ensure_ascii=True)`: every non-ASCII character as `\uXXXX` (surrogate pairs above
/// the BMP). Only strings hold non-ASCII text, so the escapes land inside them.
fn ascii(json: &str) -> String {
    let mut out = String::with_capacity(json.len());
    for c in json.chars() {
        if c.is_ascii() {
            out.push(c);
        } else {
            let mut units = [0u16; 2];
            for u in c.encode_utf16(&mut units) {
                out += &format!("\\u{u:04x}");
            }
        }
    }
    out
}

/// A failure of the whole add, as `main` reports it.
struct Failure {
    exists: bool,
    /// Stopped by a signal: the message is reported without the error prefix, as Python does.
    interrupted: bool,
    message: String,
}

fn describe(e: &Error) -> String {
    match e {
        Error::Io(io) if io.raw_os_error() == Some(28) => "The disk holding the store is full. Free space and retry.".into(),
        Error::Io(io) if io.kind() == io::ErrorKind::PermissionDenied => {
            format!("Writers need write access to md/, raw/ and archive/. Check permissions for the requested path and retry. {io}")
        }
        other => other.to_string(),
    }
}

/// The add itself (cli.py `_execute`, the `add` branch), filling `results` and `warnings` as it goes.
fn execute(a: &AddArgs, config: Option<&Path>, results: &mut Vec<Value>, warnings: &mut Vec<String>, started: &mut bool) -> std::result::Result<(), Failure> {
    let fail = |message: String| Failure { exists: false, interrupted: false, message };
    let cfg = crate::engine::load_config(config).map_err(fail)?;
    let source = crate::engine::destination(&cfg, a.md.as_deref(), a.raw.as_deref(), a.archive.as_deref()).map_err(fail)?;
    let crate::engine::Source::Local { md_dir, originals, .. } = source else {
        return Err(fail("Set md_dir, raw_dir and archive_dir in [paths] of docrag.toml (--config or DOCRAG_CONFIG) \
                         or pass --md, --raw and --archive.".into()));
    };
    if !cfg.categories.contains(&a.category) {
        let list = if cfg.categories.is_empty() { "none".into() } else { cfg.categories.join(", ") };
        return Err(fail(format!("Unknown category '{}'. Configured categories: {list}. Pass --category with a configured \
                                 name or add it to categories above [paths] in docrag.toml.", a.category)));
    }
    let wrap = |e: Error| Failure { exists: matches!(e, Error::Exists(_)), interrupted: false, message: describe(&e) };
    let roots = Roots::resolve(&md_dir, &originals.raw, &originals.archive).map_err(wrap)?;
    super::validate_roots(&roots).map_err(wrap)?;
    let index = if a.index { true } else if a.no_index { false } else { cfg.search };
    if a.caption_url.is_empty() != a.caption_model.is_empty() {
        return Err(fail("Pass --caption-url and --caption-model together.".into()));
    }
    let converter = a.converter.clone().or(cfg.converter.clone()).unwrap_or_else(|| "docling".into());
    if converter == "docmill" && a.ocr {
        return Err(fail("--ocr is for --converter docling. docmill runs its own OCR on pages without a text layer.".into()));
    }
    if !a.caption_url.is_empty() {
        return Err(fail("Figure captions need writer = \"python\". Drop --caption-url or the writer setting.".into()));
    }
    let docmill = docmill_path(&cfg);
    let Some(version) = a.doc_version.clone().filter(|_| a.git_ref.is_none() && a.path.is_empty() && !a.paths.is_empty()) else {
        return Err(fail("Supply input paths and --version, or use --from-github with optional --ref and --path.".into()));
    };
    let o = Opts {
        category: a.category.clone(),
        vendor: a.vendor.clone(),
        tool: a.tool.clone(),
        version,
        is_latest: !a.not_latest,
        replace: a.replace,
        compress: !a.no_compress,
        reconvert: a.reconvert,
        markdown_name: String::new(),
        docmill,
        source_url: String::new(),
        source_version: String::new(),
        graph_identity: None,
        image_digest: String::new(),
        missing_images: false,
    };
    *started = true;
    let mut files: Vec<(String, PathBuf)> = Vec::new();
    let mut current = "the add".to_owned();
    let outcome = (|| -> Result<()> {
        plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(Error::Invalid)?;
        let mut errors = Vec::new();
        // Unpacked members live until the last of them is published.
        let unzip_dir = crate::handoff::private_dir("docrag-unzip-")?;
        let limits = super::unpack::Limits { files: cfg.max_archive_files, gb: cfg.max_unpacked_gb };
        let mut unzip = Unzip { dir: unzip_dir.path(), limits, reserved: Default::default(), next: 0 };
        files = collect(&a.paths, a.name.as_deref(), &roots, &mut unzip, &mut errors, warnings)?;
        let mut seen = std::collections::HashSet::new();
        if !files.iter().all(|(rel, _)| seen.insert(rel.clone())) {
            return invalid("Duplicate input paths. Rename one file or remove repeated inputs and retry.");
        }
        check_converter(&files, &converter)?;
        let inputs = if a.name.is_some() && !o.replace { naming_inputs(&files) } else { files.iter().map(|(r, _)| r.clone()).collect() };
        if !files.is_empty() {
            recover::recover_add(&roots)?;
            let rows = history(&roots, &o)?;
            let names = plan::markdown_names(&inputs, &rows, &o.version, o.replace).map_err(Error::Invalid)?;
            for (rel, path) in &files {
                stop::check()?;
                current = rel.clone();
                let opts = Opts { markdown_name: names[rel].clone(), ..o.clone() };
                // A single file has no accompanying assets, even if --name has subfolders.
                let image_root = if a.paths.contains(path) {
                    None
                } else if let Ok(inner) = path.strip_prefix(unzip_dir.path()) {
                    inner.components().next().map(|c| unzip_dir.path().join(c))
                } else {
                    a.paths.iter().find(|p| p.join(rel) == *path).cloned()
                };
                let res = ingest_path(&roots, rel, path, image_root.as_deref(), &opts)?;
                if std::env::var("DOCRAG_REPORT_PROGRESS").as_deref() == Ok("1") {
                    eprintln!("docrag-ingest result: {}", ascii(&res.to_string()));
                }
                results.push(res);
            }
        }
        if !errors.is_empty() {
            return invalid(format!("Folder scan incomplete. Check permissions and retry. {}", errors.join(" | ")));
        }
        if files.is_empty() && warnings.is_empty() {
            let kinds: Vec<String> = store::INGEST_EXTS.iter().map(|e| format!(".{e}")).collect();
            warnings.push(format!("Found no supported files to add. Supported types: {} and their archives.", kinds.join(", ")));
        }
        Ok(())
    })();
    if index {
        let before = stop::stopping();
        refresh_indexes(&roots, results, &Indexer::of(&cfg, config));
        if !before && stop::stopping() {
            // cli.py: the signal raises KeyboardInterrupt inside the refresh, which skips printing the results, and
            // `main` reports it.
            *started = false;
            return Err(Failure { exists: false, interrupted: true,
                                 message: "Add interrupted. Rerun the command to skip published files.".into() });
        }
    }
    match outcome {
        Ok(()) => Ok(()),
        Err(e) if stop::is_interrupted(&e) => {
            let published = results.iter().filter(|r| r["status"] == "ingested").count();
            Err(Failure {
                exists: false,
                interrupted: true,
                message: format!("Add interrupted. Published {published} of {} files. Rerunning the same command skips \
                                  files already in the store.", files.len()),
            })
        }
        Err(e) if files.is_empty() => Err(wrap(e)),
        Err(e) => {
            let exists = matches!(e, Error::Exists(_));
            let reason = describe(&e);
            let published = results.iter().filter(|r| r["status"] == "ingested").count();
            let mut message = format!("Could not finish {current}. {}.", reason.trim_end_matches('.'));
            if files.len() > 1 {
                message += &format!(" Published {published} of {} files. Rerunning the same command skips files already \
                                     in the store.", files.len());
            }
            Err(Failure { exists, interrupted: false, message: message.split_whitespace().collect::<Vec<_>>().join(" ") })
        }
    }
}

/// The docmill program docrag.toml names (relative to the config file), or `docmill` on PATH.
pub fn docmill_path(cfg: &crate::engine::Config) -> String {
    match &cfg.docmill_binary {
        Some(b) => {
            let base = cfg.config_path.as_deref().and_then(|p| std::path::absolute(p).ok()).map(|p| wfs::parent(&p));
            base.map(|d| d.join(b)).unwrap_or_else(|| b.into()).to_string_lossy().into_owned()
        }
        None => "docmill".into(),
    }
}

/// The Rust writer converts with docmill only.
fn check_converter(files: &[(String, PathBuf)], converter: &str) -> Result<()> {
    let any_converted = files.iter().any(|(rel, _)| !store::TEXT_EXTS.contains(&plan::ext_lower(rel).as_str()));
    if any_converted && converter != "docmill" {
        return invalid("The Rust writer converts with docmill. Set converter = \"docmill\" in docrag.toml or pass \
                        --converter docmill, or use writer = \"python\" for Docling.");
    }
    Ok(())
}

/// Who refreshes the search index after an add: `docrag index-build`'s code in this process (`indexer = "rust"`),
/// or `docrag-ingest index` (the Python indexer).
pub enum Indexer {
    Rust,
    Python { command: Vec<String>, config: Option<PathBuf> },
}

impl Indexer {
    pub fn of(cfg: &crate::engine::Config, config: Option<&Path>) -> Indexer {
        if cfg.indexer.as_deref() == Some("rust") {
            return Indexer::Rust;
        }
        let command = if cfg.ingest_command.is_empty() { vec!["docrag-ingest".to_owned()] } else { cfg.ingest_command.clone() };
        let config = config.map(Path::to_path_buf).or_else(|| cfg.config_path.as_deref().and_then(|p| std::path::absolute(p).ok()));
        Indexer::Python { command, config }
    }

    /// Refresh the index of each version folder. The Python indexer refreshes every stale folder of the store.
    fn refresh(&self, roots: &Roots, folders: &[String]) -> std::result::Result<(), String> {
        match self {
            Indexer::Rust => crate::indexer::refresh(&roots.md, folders).map(|_| ()),
            Indexer::Python { command, config } => {
                let mut c = std::process::Command::new(&command[0]);
                c.args(&command[1..]).arg("index").arg("--md").arg(&roots.md).arg("--raw").arg(&roots.raw);
                c.arg("--archive").arg(&roots.archive);
                c.env("PYTHONIOENCODING", "utf-8").stdin(std::process::Stdio::null());
                if let Some(config) = config {
                    c.env("DOCRAG_CONFIG", config);
                }
                // A signal stops the refresh, as it stops the Python writer's in-process one; the add reports it.
                c.stdout(std::process::Stdio::null()).stderr(std::process::Stdio::piped());
                let out = c.spawn().and_then(super::convert::wait_unless_stopped);
                if stop::stopping() {
                    return Ok(());
                }
                let out = out.map_err(|e| format!("Cannot run {} for the search index. Install docrag-ingest or set \
                                                   indexer = \"rust\". {e}", command[0]))?;
                if out.status.success() {
                    return Ok(());
                }
                let stderr = String::from_utf8_lossy(&out.stderr);
                Err(stderr.lines().rev().find_map(|l| l.strip_prefix("docrag-ingest error: ")).map(str::to_owned)
                    .unwrap_or_else(|| format!("{} index failed ({}).", command[0], out.status)))
            }
        }
    }
}

/// ingest.py `refresh_indexes`: refresh each affected version folder once, after the add. A stored document
/// survives an index failure: the failure becomes a warning on the folder's last result.
pub fn refresh_indexes(roots: &Roots, results: &mut [Value], indexer: &Indexer) {
    let mut last: BTreeMap<String, usize> = BTreeMap::new();
    for (i, r) in results.iter().enumerate() {
        if let Some(path) = r["path"].as_str() {
            last.insert(path.split('/').take(4).collect::<Vec<_>>().join("/"), i);
        }
    }
    let failed: Vec<(usize, String)> = match indexer {
        Indexer::Rust => last
            .iter()
            .filter_map(|(folder, &i)| indexer.refresh(roots, std::slice::from_ref(folder)).err().map(|e| (i, e)))
            .collect(),
        Indexer::Python { .. } if last.is_empty() => Vec::new(),
        Indexer::Python { .. } => match indexer.refresh(roots, &[]) {
            Ok(()) => Vec::new(),
            Err(e) => last.values().map(|&i| (i, e.clone())).collect(),
        },
    };
    for (i, error) in failed {
        let note = format!("Document stored. Run docrag-ingest index to refresh search. {error}");
        let row = results[i].as_object_mut().unwrap();
        let joined = match row.get("warning").and_then(Value::as_str) {
            Some(w) => format!("{w} {note}"),
            None => note,
        };
        row.insert("warning".into(), joined.into());
    }
}

/// One file a sync hands to the writer in this process, as `docrag-ingest add FILE --name REL` gets it.
pub struct Handed<'a> {
    pub path: &'a Path,
    pub rel: &'a str,
    pub category: &'a str,
    pub vendor: &'a str,
    pub tool: &'a str,
    pub version: &'a str,
    pub is_latest: bool,
    pub replace: bool,
    pub reconvert: bool,
    pub compress: bool,
    /// Empty: the writer names it.
    pub markdown_name: &'a str,
    pub source_url: &'a str,
    pub source_version: &'a str,
    pub graph_identity: Option<(&'a str, &'a str)>,
    /// Folder that a Markdown file's image links resolve against.
    pub image_root: Option<&'a Path>,
    pub converter: &'a str,
    pub docmill: &'a str,
}

/// Publish one handed-over file. Returns its result row, or whether it failed because the version exists (exit
/// 3) and the sentence `docrag-ingest add` reports.
pub fn add_handed(roots: &Roots, h: &Handed) -> std::result::Result<Value, (bool, String)> {
    let o = Opts {
        category: h.category.to_owned(),
        vendor: h.vendor.to_owned(),
        tool: h.tool.to_owned(),
        version: h.version.to_owned(),
        is_latest: h.is_latest,
        replace: h.replace,
        compress: h.compress,
        reconvert: h.reconvert,
        markdown_name: String::new(),
        docmill: h.docmill.to_owned(),
        source_url: h.source_url.to_owned(),
        source_version: h.source_version.to_owned(),
        graph_identity: h.graph_identity.map(|(d, i)| (d.to_owned(), i.to_owned())),
        image_digest: String::new(),
        missing_images: false,
    };
    plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(|e| (false, e))?;
    let files = vec![(h.rel.to_owned(), h.path.to_path_buf())];
    let mut current = "the add";
    let outcome = (|| -> Result<Value> {
        check_converter(&files, h.converter)?;
        let inputs = if o.replace { vec![h.rel.to_owned()] } else { naming_inputs(&files) };
        recover::recover_add(roots)?;
        let rows = history(roots, &o)?;
        let names = plan::markdown_names(&inputs, &rows, &o.version, o.replace).map_err(Error::Invalid)?;
        current = h.rel;
        let name = if h.markdown_name.is_empty() { names[h.rel].clone() } else { h.markdown_name.to_owned() };
        ingest_path(roots, h.rel, h.path, h.image_root, &Opts { markdown_name: name, ..o.clone() })
    })();
    outcome.map_err(|e| {
        let message = format!("Could not finish {current}. {}.", describe(&e).trim_end_matches('.'));
        (matches!(e, Error::Exists(_)), message.split_whitespace().collect::<Vec<_>>().join(" "))
    })
}

/// `docrag writer-add`: returns the exit code.
pub fn main(a: &AddArgs, config: Option<&Path>) -> i32 {
    if a.from_github.is_some() {
        return crate::sync::github_add(a, config);
    }
    stop::install();
    let mut results = Vec::new();
    let mut warnings = Vec::new();
    let mut started = false;
    let outcome = execute(a, config, &mut results, &mut warnings, &mut started);
    if started {
        if !warnings.is_empty() {
            if let Some(first) = results.first_mut().and_then(Value::as_object_mut) {
                let mut all: Vec<Value> = warnings.iter().map(|w| Value::from(w.as_str())).collect();
                if let Some(Value::Array(own)) = first.get("warnings") {
                    all.extend(own.iter().cloned());
                }
                first.insert("warnings".into(), Value::Array(all));
            } else {
                results.push(json!({"status": "skipped", "warnings": warnings}));
            }
        }
        let text = serde_json::to_string_pretty(&json!({"results": results})).unwrap();
        let mut out = io::stdout().lock();
        let _ = writeln!(out, "{}", ascii(&text)).and_then(|_| out.flush());
    }
    match outcome {
        Ok(()) => 0,
        Err(f) if f.interrupted => {
            eprintln!("{}", f.message.split_whitespace().collect::<Vec<_>>().join(" "));
            1
        }
        Err(f) => {
            eprintln!("docrag-ingest error: {}", f.message);
            if f.exists { store::EXIT_EXISTS } else { 1 }
        }
    }
}
