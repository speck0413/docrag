//! `docrag add`, ported from docrag 0.4's Python writer (`docrag-ingest add`: cli.py `_execute`, ingest.py
//! `ingest_path`, store.py `ingest_file`/`_ingest_once`) and still writing its store byte for byte (the goldens in
//! tests/goldens/): stdout `{"results": [...]}`, exit codes (0 ok, 3 the version exists with different content, 1
//! any other error), Markdown, manifests and read-only originals, versions and latest per document, `--replace`
//! archiving the replaced original. Locks, the journal and its replay are in `lock.rs`, `journal.rs`, `recover.rs`.
//!
//! Several documents publish in groups of up to 500 with one journal each (`Batch`, 0.4's store.py `PublicationBatch`),
//! named against one snapshot; a snapshot that goes stale is retried once, then documents publish one at a time.
//! Unlike 0.4, a document the store refuses doesn't end an add of several: the rest are added, and every refusal is
//! reported at the end ([`Progress`]).
//!
//! `--from-github` runs the GitHub import (`sync::github`) with this writer; the syncs call [`add_handed`].
//!
//! Every document that is not plain text converts with docmill (`convert.rs`).
//! A Markdown file's linked images are imported as Python imports them (`mdimages`, re-encoded by `pillow`).
//! A PDF that keeps a figure needs pdfium (`figtext`), so the static build and a missing library refuse it.

use crate::writer::fs::Shown;
use super::journal::{self, Plan, StageRegistration};
use super::lock::{Lock, WRITER_WAIT};
use super::ownership::ownership;
use super::recover::{self, Recovery};
use super::rows::{self, Row};
use super::{check_format, convert, fs as wfs, mdimages, plan, refused, stop, Error, Result, Roots};
use crate::handoff::office_lock;
use crate::store::{self, nfc};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, IsTerminal, Read, Write};
use std::path::{Path, PathBuf};

/// The arguments of `docrag add`.
#[derive(clap::Args, Debug)]
#[command(disable_version_flag = true)]
pub struct AddArgs {
    /// Files, folders or archives to add
    pub paths: Vec<PathBuf>,
    /// Import a GitHub repository (OWNER/REPO) at one commit instead of local files
    #[arg(long = "from-github", value_name = "OWNER/REPO")]
    pub from_github: Option<String>,
    /// Branch, tag or commit for --from-github (default: the default branch)
    #[arg(long = "ref")]
    pub git_ref: Option<String>,
    /// Subfolder of the repository for --from-github (repeatable)
    #[arg(long = "path", value_name = "SUBFOLDER")]
    pub path: Vec<String>,
    /// Store a single file under this relative name
    #[arg(long)]
    pub name: Option<String>,
    /// Regenerate Markdown and figures even for unchanged originals
    #[arg(long)]
    pub reconvert: bool,
    /// Add as an older version, not the latest
    #[arg(long = "not-latest")]
    pub not_latest: bool,
    /// Replace a version that exists with different content (the old original is archived)
    #[arg(long)]
    pub replace: bool,
    /// Markdown store (default: md_dir in docrag.toml)
    #[arg(long)]
    pub md: Option<String>,
    /// Originals store (default: raw_dir in docrag.toml)
    #[arg(long)]
    pub raw: Option<String>,
    /// Folder for replaced originals (default: archive_dir in docrag.toml)
    #[arg(long)]
    pub archive: Option<String>,
    #[arg(long, default_value = "docs")]
    pub category: String,
    #[arg(long)]
    pub vendor: String,
    #[arg(long)]
    pub tool: String,
    /// Version folder of the documents (for example 1.0)
    #[arg(long = "version")]
    pub doc_version: Option<String>,
    /// Store plain .md instead of .md.zst
    #[arg(long = "no-compress")]
    pub no_compress: bool,
    /// OpenAI-compatible vision model URL for figure captions (with --caption-model)
    #[arg(long = "caption-url", default_value = "")]
    pub caption_url: String,
    /// Vision model name for figure captions
    #[arg(long = "caption-model", default_value = "")]
    pub caption_model: String,
    /// Refresh the search index (default: search in docrag.toml)
    #[arg(long, conflicts_with = "no_index")]
    pub index: bool,
    /// Do not touch the search index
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
    /// `--caption-url` and `--caption-model`, when captions are on.
    caption: Option<(String, String)>,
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

/// Refuse the document being added; a batch goes on with the others.
fn refuse<T>(msg: impl Into<String>) -> Result<T> {
    Err(refused(msg.into()))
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
    let bytes = match wfs::os::read(&path) {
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
    let data = wfs::os::read(path).ok()?;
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
        match wfs::os::read(sum) {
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
            not_link(&assets) && not_link(&fig) && fig.is_file() && wfs::os::read(&fig).is_ok_and(|b| store::complete_png(&b))
        });
    }
    if !zst {
        return wfs::file_hash(path).is_ok_and(|d| checksum_matches(path, row, &d, true));
    }
    match wfs::os::read(path).ok().and_then(|data| one_frame(&data)) {
        Some(text) => checksum_matches(path, row, &wfs::sha256_hex(&text), false),
        None => false,
    }
}

// ---------- publication in groups (store.PublicationBatch) ----------

/// Documents per publication (0.4's store.py `PUBLICATION_SIZE`). A crash loses at most one unpublished group of
/// conversions; each publication rewrites the version's whole manifest once.
const PUBLICATION_SIZE: usize = 500;

/// The error a batch step returns when another writer published since its snapshot (`store.BatchChanged`).
pub const BATCH_CHANGED: &str = "A concurrent writer changed the store. Retry the add.";

fn batch_changed<T>() -> Result<T> {
    invalid(BATCH_CHANGED)
}

fn is_batch_changed(e: &Error) -> bool {
    matches!(e, Error::Invalid(m) if m == BATCH_CHANGED)
}

/// `store.PublicationBatch`: distinct documents prepared outside the lock against one naming snapshot, then
/// published with one journal per group.
struct Batch {
    token: Option<Vec<u8>>,
    owners: BTreeMap<String, Vec<String>>,
    /// The folded names SharePoint reserves in this tool.
    reserved: std::collections::BTreeSet<String>,
    manifests: rows::Manifests,
    names: BTreeMap<String, String>,
    folders: BTreeMap<String, PathBuf>,
    by_source: std::collections::HashMap<String, Vec<Row>>,
    by_slot: std::collections::HashMap<String, Vec<Row>>,
    plans: Vec<Plan>,
    /// The `md_path` of every document whose manifest was written by the last commit.
    confirmed: std::collections::BTreeSet<String>,
    /// Prepared originals and archive copies, `(temporary, destination)`, installed by the commit.
    originals: Vec<(PathBuf, PathBuf)>,
    /// What the version folders held at the group's first look, for confirming that names are free.
    listings: wfs::Listings,
    /// The first stage's lease; the group's other stages name that stage in their `.batch`.
    lease: Option<Lock>,
}

impl Batch {
    fn new(roots: &Roots, o: &Opts, inputs: &[String]) -> Result<Batch> {
        let md = &roots.md;
        plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(Error::Invalid)?;
        wfs::check_names(md, &format!("{}/{}", o.tool_rel(), store::norm_ver(&o.version)))?;
        let _lock = Lock::writer(md)?;
        check_format(md)?;
        recover::recover(roots, Recovery::default())?;
        let owners = graph_owners(md)?;
        let tool = wfs::contained(md, &o.tool_rel())?;
        let prefix = format!("{}\t{}\t{}\t", o.category, o.vendor, o.tool);
        let reserved = owners.keys().filter_map(|k| k.strip_prefix(&prefix)).map(plan::fold).collect();
        let manifests = rows::tool_manifests(&tool)?;
        let history: Vec<Row> = manifests.values().flat_map(|r| r.values().cloned()).collect();
        let names = if inputs.is_empty() {
            BTreeMap::new()
        } else {
            plan::markdown_names(inputs, &history, &o.version, false).map_err(Error::Invalid)?
        };
        let folders: BTreeMap<String, PathBuf> = manifests
            .keys()
            .map(|f| (f.file_name().unwrap_or_default().to_string_lossy().to_lowercase(), f.clone()))
            .collect();
        if folders.len() != manifests.len() {
            return invalid("Duplicate version folders differ only by case. Reconcile them before writing.");
        }
        let mut batch = Batch {
            token: Self::generation(md)?,
            owners,
            reserved,
            manifests,
            names,
            folders,
            by_source: Default::default(),
            by_slot: Default::default(),
            plans: Vec::new(),
            confirmed: Default::default(),
            originals: Vec::new(),
            listings: Default::default(),
            lease: None,
        };
        if !inputs.is_empty() {
            // A folder import reserves its single version before releasing the snapshot lock.
            batch.version_folder(md, &tool, &o.version)?;
        }
        for row in history {
            batch.by_source.entry(plan::fold(&plan::source_name(&row))).or_default().push(row.clone());
            batch.by_slot.entry(plan::fold(below(&row.md_path))).or_default().push(row);
        }
        Ok(batch)
    }

    /// The `.publication` token: a publication by any writer changes it.
    fn generation(md: &Path) -> Result<Option<Vec<u8>>> {
        let path = md.join(".publication");
        match wfs::os::read(&path) {
            Ok(b) => Ok(Some(b)),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                // A misreported marker would make a concurrent publication look like no change.
                wfs::confirmed_missing(&path, e)?;
                Ok(None)
            }
            Err(e) => Err(e.into()),
        }
    }

    fn check(&self, md: &Path) -> Result<()> {
        if Self::generation(md)? != self.token { batch_changed() } else { Ok(()) }
    }

    fn version_folder(&mut self, md: &Path, tool: &Path, version: &str) -> Result<PathBuf> {
        self.check(md)?;
        let ver = store::norm_ver(version);
        let key = ver.to_lowercase();
        if !self.folders.contains_key(&key) {
            let folder = wfs::contained(tool, &ver)?;
            wfs::os::create_dir_all(&folder)?;
            self.folders.insert(key.clone(), folder.clone());
            self.manifests.insert(folder, rows::Rows::new());
        }
        Ok(self.folders[&key].clone())
    }

    /// The snapshot rows that can decide `rel`'s name: those of the same source and those in the same slot.
    fn relevant(&self, md: &Path, rel: &str, name: &str) -> Result<Vec<Row>> {
        self.check(md)?;
        let mut out = self.by_source.get(&plan::fold(rel)).cloned().unwrap_or_default();
        out.extend(self.by_slot.get(&plan::fold(name)).cloned().unwrap_or_default());
        Ok(out)
    }

    /// Publish the prepared group with one journal. Whatever happens, the group's temporaries go, and its stages
    /// too unless a journal now names them.
    fn finish(&mut self, roots: &Roots) -> Result<()> {
        self.confirmed.clear();
        let mut committing = false;
        let outcome = self.commit_group(roots, &mut committing);
        self.lease = None;
        for (tmp, _) in self.originals.drain(..) {
            let _ = wfs::discard_write(&tmp);
        }
        if !committing || wfs::journal_absent(&roots.md.join(".pending.json")) {
            for plan in &self.plans {
                let _ = fs::remove_dir_all(roots.md.join(&plan.stage));
            }
        }
        self.plans.clear();
        self.listings.clear();
        outcome
    }

    fn commit_group(&mut self, roots: &Roots, committing: &mut bool) -> Result<()> {
        let md = &roots.md;
        let _lock = Lock::writer_to_publish(md)?;
        check_format(md)?;
        recover::recover(roots, Recovery::default())?;
        self.check(md)?;
        if graph_owners(md)? != self.owners {
            return batch_changed();
        }
        if self.plans.is_empty() {
            return Ok(());
        }
        ownership(roots, true)?;
        for plan in &self.plans {
            let dest = wfs::contained(md, &plan.row.md_path)?;
            if dest.is_dir() {
                return invalid(format!("Destination collision at {}. Rename the folder and retry.", dest.shown()));
            }
        }
        self.lease = None;
        *committing = true;
        journal::commit(roots, &self.plans, &mut self.originals, Some(&mut self.manifests), Some(&mut self.confirmed))?;
        // Later groups hold distinct inputs named against this same snapshot.
        self.token = Self::generation(md)?;
        self.plans.clear();
        Ok(())
    }
}

/// Publish `files` (0.4's cli.py `publish`): with a batch in groups of [`PUBLICATION_SIZE`], one journal each,
/// otherwise one document at a time. `results` gets each published group's rows, `progress` the files dealt with, and
/// `current` names what was being added when it fails. A document refused on its own account is recorded and the
/// others go on, except a lone file, whose refusal is the add's own.
#[allow(clippy::too_many_arguments)]
fn publish_files(roots: &Roots, o: &Opts, files: &[(String, PathBuf)], inputs: &[String], mut batch: Option<&mut Batch>,
                 image_root: &dyn Fn(&str, &Path) -> Option<PathBuf>, results: &mut Vec<Value>, progress: &mut Progress,
                 current: &mut String) -> Result<()> {
    let names = match &batch {
        Some(b) => b.names.clone(),
        None => plan::markdown_names(inputs, &history(roots, o)?, &o.version, o.replace).map_err(Error::Invalid)?,
    };
    while progress.done < files.len() {
        let start = progress.done;
        let interval = if batch.is_some() { PUBLICATION_SIZE } else { 1 };
        let group = &files[start..(start + interval).min(files.len())];
        let mut completed = Vec::new();
        let mut refusals = Vec::new();
        let mut outcome = Ok(());
        for (rel, path) in group {
            if let Err(e) = stop::check() {
                outcome = Err(e);
                break;
            }
            current.clone_from(rel);
            let opts = Opts { markdown_name: names[rel].clone(), ..o.clone() };
            match ingest_path(roots, rel, path, image_root(rel, path).as_deref(), &opts, batch.as_deref_mut()) {
                Ok(res) => completed.push(res),
                Err(e) if files.len() > 1 && e.one_document() => {
                    refusals.push(Refusal { sentence: unfinished(&e, &roots.md, rel), exists: matches!(e, Error::Exists(_)) });
                }
                Err(e) => {
                    outcome = Err(e);
                    break;
                }
            }
        }
        // 0.4's cli.py `flush`: publish what was prepared, even when a document failed or a signal arrived.
        let flushed = match batch.as_deref_mut() {
            Some(b) => b.finish(roots).inspect_err(|e| {
                let confirmed = &b.confirmed;
                if is_batch_changed(e) {
                    completed.clear();
                    refusals.clear(); // the group is prepared again
                } else {
                    let failed: Vec<String> = completed
                        .iter()
                        .filter(|r| r["status"] == "ingested" && !r["path"].as_str().is_some_and(|p| confirmed.contains(p)))
                        .filter_map(|r| r["path"].as_str().map(str::to_owned))
                        .collect();
                    *current = if failed.is_empty() { "the add".into() } else { failed.join(", ") };
                    completed.retain(|r| r["status"] == "already_ingested"
                        || r["path"].as_str().is_some_and(|p| confirmed.contains(p)));
                }
            }),
            None => Ok(()),
        };
        if std::env::var("DOCRAG_REPORT_PROGRESS").as_deref() == Ok("1") {
            for res in &completed {
                eprintln!("docrag result: {}", ascii(&res.to_string()));
            }
        }
        results.extend(completed);
        progress.refusals.append(&mut refusals);
        flushed?;
        stop::check()?;
        outcome?;
        progress.done += group.len();
    }
    Ok(())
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
    /// Whether `m`'s original has this document's name, in either Unicode form (`rel` is NFC).
    fn is_source(&self, m: &Row) -> bool {
        nfc(&plan::source_name(m)) == self.rel
    }

    fn same_source(&self, m: &Row) -> bool {
        !m.raw_path.is_empty() && m.raw_sha256 == self.sha && self.is_source(m)
    }

    /// `select_name` in `_ingest_once`.
    fn select_name(&self, o: &Opts, rows: &[Row], ver: &str, allow_replace: bool, batch: Option<&Batch>) -> Result<String> {
        let prefix = format!("{}\t{}\t{}\t", o.category, o.vendor, o.tool);
        let loaded;
        let owners = match batch {
            Some(b) => &b.owners,
            None => {
                loaded = graph_owners(&self.roots.md)?;
                &loaded
            }
        };
        if let Some((drive, item)) = &o.graph_identity {
            if owners.get(&format!("{prefix}{}", o.markdown_name)) != Some(&vec![drive.clone(), item.clone()]) {
                return refuse("SharePoint identity changed. Check the reservations and retry.");
            }
            return Ok(o.markdown_name.clone());
        }
        // The complete batch was named against this locked generation.
        let mut selected = match batch {
            Some(_) => o.markdown_name.clone(),
            None => plan::markdown_names(&[self.rel.to_owned()], rows, ver, allow_replace)
                .map_err(refused)?
                .remove(self.rel)
                .unwrap_or_default(),
        };
        // Keep a batch's disambiguated name unless history now assigns it elsewhere.
        if batch.is_none()
            && o.markdown_name == format!("{}.md", self.rel)
            && !rows.iter().any(|m| {
                plan::fold(&plan::source_name(m)) == plan::fold(self.rel)
                    || rows::doc_key(m) == format!("{prefix}{}", plan::fold(&o.markdown_name))
            })
        {
            selected = o.markdown_name.clone();
        }
        let reserved = match batch {
            Some(b) => b.reserved.contains(&plan::fold(&selected)),
            None => owners.keys().any(|k| k.strip_prefix(&prefix).is_some_and(|k| plan::fold(k) == plan::fold(&selected))),
        };
        if reserved
            && !rows.iter().any(|m| {
                m.version == ver
                    && rows::doc_key(m) == format!("{prefix}{}", plan::fold(&selected))
                    && self.is_source(m)
                    && m.raw_sha256 == self.sha
            })
        {
            return refuse("SharePoint owns this document. Sync it through SharePoint or choose a different name.");
        }
        Ok(selected)
    }

    fn ingest_once(&self, o: &Opts, mut batch: Option<&mut Batch>) -> Result<Once> {
        let md = &self.roots.md;
        let raw = &self.roots.raw;
        let convert_body = !store::TEXT_EXTS.contains(&self.ext.as_str()) || !o.image_digest.is_empty();
        let tool = wfs::contained(md, &o.tool_rel())?;
        // Resolve aliases under the publication lock, including mixed-case legacy folders.
        let (md_name, ver, name, replacing, md_rel, raw_rel, dest, assets, stage) = {
            let _lock = Lock::writer(md)?;
            check_format(md)?;
            recover::recover(self.roots, Recovery::default())?;
            let folder = match batch.as_deref_mut() {
                Some(b) => b.version_folder(md, &tool, &o.version)?,
                None => plan::version_folder(&tool, &o.version)?,
            };
            let ver = folder.file_name().unwrap().to_string_lossy().into_owned();
            let history = match batch.as_deref() {
                Some(b) => b.relevant(md, self.rel, &o.markdown_name)?,
                None => rows::tool_manifests(&tool)?.into_values().flat_map(|r| r.into_values()).collect::<Vec<_>>(),
            };
            let name = self.select_name(o, &history, &ver, o.replace, batch.as_deref())?;
            let replacing = o.replace && history.iter().any(|m| below(&m.md_path) == name);
            let md_name = store::clean_rel_name(&name).map_err(refused)? + if o.compress { ".zst" } else { "" };
            let md_rel = format!("{}/{ver}/{md_name}", o.tool_rel());
            // An original already stored under the other form of its name stays where it is.
            let folder_rel = format!("raw/{}/{ver}-{}/", o.tool_rel(), &self.sha[..12]);
            let raw_rel = history
                .iter()
                .find(|m| m.version == ver && self.same_source(m) && m.raw_path.starts_with(&folder_rel))
                .map_or_else(|| format!("{folder_rel}{}", self.rel), |m| m.raw_path.clone());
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
            if batch.is_none() {
                wfs::os::create_dir_all(&folder)?;
            }
            (md_name, ver, name, replacing, md_rel, raw_rel, dest, assets, stage)
        };
        let assets_name = assets.file_name().unwrap().to_string_lossy().into_owned();

        // `current()`: the published row this document replaces, checked under the writer lock.
        let shared = batch.as_deref();
        let own = wfs::Listings::default();
        let listings = shared.map_or(&own, |b| &b.listings);
        let current = || -> Result<std::result::Result<Option<Row>, ()>> {
            check_format(md)?;
            recover::recover(self.roots, Recovery::default())?;
            own.clear();
            let all: Vec<Row> = match shared {
                Some(b) => b.relevant(md, self.rel, &name)?,
                None => rows::tool_manifests(&tool)?.into_values().flat_map(|r| r.into_values()).collect(),
            };
            if self.select_name(o, &all, &ver, replacing, shared)? != name {
                return Ok(Err(()));
            }
            let rows: BTreeMap<&str, &Row> = all.iter().filter(|m| m.version == ver).map(|m| (m.md_path.as_str(), m)).collect();
            wfs::contained(md, &md_rel)?;
            let plain = unzst(&md_rel);
            if rows.keys().map(|k| unzst(k)).any(|p| plan::fold(p) == plan::fold(plain) && nfc(p) != nfc(plain)) {
                return refuse("The document path differs only by case. Use its stored spelling.");
            }
            if rows.values().map(|m| plan::source_name(m)).any(|s| nfc(&s) != self.rel && plan::fold(&s) == plan::fold(self.rel)) {
                return refuse("The source path differs only by case. Use its stored spelling.");
            }
            let sources: Vec<&str> = rows.iter().filter(|(_, m)| self.is_source(m)).map(|(k, _)| unzst(k)).collect();
            if !sources.is_empty() && !sources.contains(&plain) {
                return refuse("The source changed Markdown names during conversion. Retry the add.");
            }
            let mut matches: Vec<Row> = rows.iter().filter(|(k, _)| unzst(k) == plain).map(|(_, m)| (*m).clone()).collect();
            // Both storage spellings occupy the same logical document slot.
            for key in [plain.to_owned(), format!("{plain}.zst")] {
                if key != md_rel && key.ends_with(".zst") && wfs::check_names(md, &key).is_err() {
                    continue; // No compressed sibling can exist at this length.
                }
                let other = wfs::contained(md, &key)?;
                if !rows.contains_key(key.as_str()) && listings.is_file(&other)? {
                    let mut found = Row::new(&key);
                    found.raw_sha256 = wfs::file_hash(&other)?;
                    matches.push(found);
                }
            }
            if matches.len() > 1 {
                return refuse("Both compression forms exist. Reconcile the duplicate entries first.");
            }
            if dest.exists() && !dest.is_file() {
                return refuse(format!("Destination collision at {}. Move the directory first.", dest.shown()));
            }
            if let Some(m) = matches.first() {
                let prior = wfs::contained(md, &m.md_path)?;
                if prior.exists() && !prior.is_file() {
                    return refuse(format!("Destination collision at {}. Move the directory first.", prior.shown()));
                }
            }
            let figured = matches.first().is_some_and(|m| !m.docling_version.is_empty());
            if (convert_body || figured) && listings.exists(&assets)? {
                let unrelated = || -> io::Result<bool> {
                    for f in wfs::os::read_dir(&assets)? {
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
                    return refuse(format!("Figure folder collision at {}. Move unrelated files first.", assets.shown()));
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
                    return refuse(format!("Cannot import {} over a document with figures because some linked images \
                                            are missing. Import the original folder or archive with all its images.",
                                           self.rel));
                }
            }
            let Some(m) = m.as_ref().filter(|m| self.same_source(m)) else { return Ok(false) };
            if o.image_digest.is_empty() && m.docling_version.starts_with(IMPORTED) {
                if o.reconvert || !readable(m) {
                    return refuse(format!("Cannot rebuild {} from Markdown alone. Import the original folder or \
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
            match shared.and_then(|b| b.plans.first()) {
                // The first prepared stage lives until the whole group commits: share its lease.
                Some(first) => {
                    wfs::atomic_write(&stage.join(".batch"), wfs::Data::Bytes(first.stage.as_bytes()), "")?;
                    None
                }
                None => Some(Lock::acquire(&stage.join(".lock"), WRITER_WAIT)?),
            }
        };
        let mut docling_version = String::new();
        let converted: Vec<u8>;
        let mut in_memory: &[u8];
        let mut from_file;
        let body: &mut dyn io::BufRead = if convert_body {
            stop::check()?;
            let captioner = o.caption.as_ref().map(|(url, model)| crate::export::caption::Captioner { url, model });
            let (text, version) = match self.linked {
                Some(linked) if !o.image_digest.is_empty() => {
                    linked.convert(&stage, &md_name, &self.src_name).map_err(|e| match e {
                        Error::Invalid(_) => refused(e),
                        e => e,
                    })?
                }
                _ => convert::convert(self.snapshot, &stage, &md_name, &o.docmill, captioner.as_ref()).map_err(|failure| {
                    if stop::stopping() {
                        return stop::interrupted();
                    }
                    let (reason, setup) = match failure {
                        convert::Failure::Document(reason) => (reason, false),
                        convert::Failure::Setup(reason) => (reason, true),
                    };
                    let reason = reason.split_whitespace().collect::<Vec<_>>().join(" ");
                    let error = Error::Invalid(format!("Cannot convert {}. Check the document and retry. {reason}", self.rel));
                    if setup { error } else { refused(error) }
                })?,
            };
            if let Ok(figures) = wfs::os::read_dir(stage.join(&assets_name)) {
                for f in figures {
                    let f = f?;
                    wfs::check_names(&assets, &f.file_name().to_string_lossy())?;
                    wfs::sync_file(&f.path())?;
                }
                wfs::sync_dir(&stage.join(&assets_name));
            }
            docling_version = version;
            converted = text.into_bytes();
            in_memory = &converted;
            &mut in_memory
        } else {
            // A text file is copied as it streams in, never held whole, as Python copies it.
            from_file = io::BufReader::new(wfs::os::open(self.snapshot)?);
            &mut from_file
        };
        let staged = plan::stage_markdown(&stage.join(".doc"), body, self.rel, o.compress)?;
        // The journal is synced, so what it names must be on the disk first: after a power cut a replay would find an
        // empty document. `stage_markdown` synced the document.
        wfs::sync_dir(&stage);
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
            } else if !prior.raw_path.is_empty() {
                // Correcting an older version doesn't make it the latest again (0.4 did); --not-latest still demotes.
                row.is_latest = prior.is_latest && o.is_latest;
            }
        }
        wfs::os::create_dir_all(wfs::parent(&dest))?;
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
                    if shared.is_none() {
                        wfs::publish_original(tmp, path)?;
                    }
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
            had_assets: figures && listings.exists(&assets)?,
            figure_set: if figures { recover::figure_set(&stage.join(&assets_name))? } else { String::new() },
        };
        registration.withdraw()?;
        let archived = old.as_ref().is_some_and(|p| !p.raw_path.is_empty() && p.raw_path != raw_rel);
        match batch {
            // The group publishes it later, with one journal (`PublicationBatch.finish`).
            Some(b) => {
                if let Some(pair) = archive.filter(|_| archived) {
                    cleanup.temporaries.retain(|t| *t != pair.0);
                    b.originals.push(pair);
                }
                cleanup.temporaries.retain(|t| *t != prepared);
                b.originals.push((prepared, original));
                if b.plans.is_empty() {
                    b.lease = lease;
                }
                cleanup.stage = None;
                b.plans.push(plan);
            }
            None => {
                drop(lease);
                cleanup.published = true;
                journal::commit(self.roots, std::slice::from_ref(&plan), &mut vec![(prepared, original)], None, None)?;
            }
        }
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
    Ok(wfs::os::metadata(path)?.permissions().mode())
}

#[cfg(not(unix))]
fn mode_of(path: &Path) -> io::Result<u32> {
    Ok(if wfs::os::metadata(path)?.permissions().readonly() { 0o444 } else { 0o666 })
}

/// `store.prepare_archive`: verify an earlier archive copy, or stage a read-only copy of the replaced original.
fn prepare_archive(roots: &Roots, old: &Row, cleanup: &mut Cleanup) -> Result<Option<(PathBuf, PathBuf)>> {
    let rel = store::clean_rel_name(&old.raw_path[4..]).map_err(Error::Invalid)?;
    let original = wfs::contained(&roots.raw, &rel)?;
    wfs::check_names(&roots.archive, &rel)?;
    let dest = wfs::contained(&roots.archive, &rel)?;
    if original.exists() && !original.is_file() {
        return refuse(format!("Invalid original {}. Restore the file before replacing.", original.shown()));
    }
    let mut source = original.clone();
    if dest.is_file() && wfs::file_hash(&dest)? == old.raw_sha256 {
        if mode_of(&dest)? & 0o222 == 0 {
            return Ok(None);
        }
        source = dest.clone();
    } else if !original.is_file() {
        return Err(refused(wfs::errno_enoent("Missing original. Restore it from backup before replacing.", &original)));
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
        for f in wfs::os::read_dir(assets)? {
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
        None if marker != old.docling_version => match wfs::os::read_dir(new) {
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
            wfs::os::create_dir_all(&folder)?;
            wfs::atomic_write(&dest, wfs::Data::File(figure), &digest)?;
        }
    }
    Ok(())
}

/// A file or image of the input that can't be read or used is that document's problem alone, as long as its folder is
/// still there (an input share that went away would fail every file).
fn source_error(e: Error, src: &Path) -> Error {
    let own = match &e {
        Error::Invalid(_) | Error::PathLimit(_) => true,
        Error::Io(io) => matches!(io.kind(), io::ErrorKind::NotFound | io::ErrorKind::PermissionDenied) && wfs::parent(src).is_dir(),
        _ => false,
    };
    if own { refused(e) } else { e }
}

/// `store.ingest_file` + `ingest.ingest_path` for one file: snapshot the source, check its name, publish it.
/// A Markdown file's image links resolve against `image_root` (none for a file added on its own).
fn ingest_path(roots: &Roots, rel: &str, src: &Path, image_root: Option<&Path>, o: &Opts, mut batch: Option<&mut Batch>)
               -> Result<Value> {
    let snapshot_dir = crate::handoff::private_dir("docrag-source-")?;
    let snapshot = snapshot_dir.path().join(src.file_name().unwrap_or_default());
    {
        // A new file (default permissions), so the original keeps only the permissions both allow, as Python's
        // copyfile and chmod give it.
        let mut out = fs::File::create_new(&snapshot)?;
        io::copy(&mut wfs::os::open(src).map_err(|e| source_error(e.into(), src))?, &mut out)?;
        drop(out); // not synced: it only has to live as long as this process
        let mode = mode_of(&snapshot)? & mode_of(src).map_err(|e| source_error(e.into(), src))? & 0o666;
        wfs::set_mode(&snapshot, mode)?;
    }
    let linked = if plan::ext_lower(rel) == "md" {
        mdimages::linked_images(&snapshot, src, image_root, snapshot_dir.path()).map_err(|e| source_error(e, src))?
    } else {
        None
    };
    let mut o = o.clone();
    if let Some(l) = &linked {
        o.image_digest = l.marker.clone();
        o.missing_images = l.missing;
    }
    let image_warnings = linked.as_ref().map(|l| l.warnings.clone()).unwrap_or_default();
    let rel = nfc(&store::clean_rel_name(rel).map_err(refused)?).into_owned();
    let ext = plan::ext_lower(&rel);
    if !store::INGEST_EXTS.contains(&ext.as_str()) {
        let kinds: Vec<&str> = store::INGEST_EXTS.iter().copied().chain(store::ARCHIVE_SUFFIXES).collect();
        return refuse(format!("{rel} has an unsupported file type. Choose one of {}.", kinds.join(", ")));
    }
    plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(Error::Invalid)?;
    super::validate_roots(roots)?;
    wfs::check_names(&roots.md, &format!("{}/{}", o.tool_rel(), store::norm_ver(&o.version)))?;
    let sha = wfs::file_hash(&snapshot)?;
    let folders: Vec<&str> = rel.split('/').collect();
    let folders = &folders[..folders.len() - 1];
    if folders.iter().any(|p| p.to_lowercase() == "manifest.tsv") {
        return refuse("Reserved manifest folder. Rename the manifest.tsv directory.");
    }
    if folders.iter().any(|p| p.to_lowercase().ends_with("_assets")) {
        return refuse("Reserved figure folder. Rename the _assets directory.");
    }
    let src_name = src.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let doc = Doc { roots, rel: &rel, snapshot: &snapshot, sha, ext, linked: linked.as_ref(), src_name };
    let mut retry = o.clone();
    loop {
        match doc.ingest_once(&retry, batch.as_deref_mut())? {
            // 0.4's cli.py puts a Markdown file's image warnings on its own result.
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

// ---------- the command (0.4's cli.py) ----------

/// Where `collect` unpacks archives, and the limits it applies (0.4's cli.py `_collect`'s `unzip_dir` and `limits`).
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
        Ok(done.members.into_iter().filter(|(rel, _)| !office_lock(rel)).collect())
    }
}

/// The files to add, as (name to store it under, file): a file keeps its name (or `--name`), a folder is walked in
/// name order and keeps its subfolders, and an archive is unpacked with its members under its own folder (0.4's cli.py
/// `_collect`).
fn collect(paths: &[PathBuf], name: Option<&str>, roots: &Roots, unzip: &mut Unzip, errors: &mut Vec<String>,
           warnings: &mut Vec<String>) -> Result<Vec<(String, PathBuf)>> {
    if name.is_some() && (paths.len() != 1 || !paths[0].is_file()) {
        return invalid("--name needs exactly one file. Check the file path or omit --name for folders and batches.");
    }
    let utf8 = |p: &Path| -> Result<String> {
        p.to_str().map(str::to_owned).ok_or_else(|| {
            Error::Invalid(format!("The name {} is not valid UTF-8. Rename it and retry.", p.shown()))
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
                                            input folder and retry.", root.shown()));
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
                if wanted && !office_lock(&fname) && e.file_type().is_file() {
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
            return invalid(format!("File or folder not found: {}. Check the path and retry.", p.shown()));
        }
    }
    Ok(out)
}

/// 0.4's cli.py `_naming_inputs`: a renamed single file is named knowing its converted siblings.
fn naming_inputs(files: &[(String, PathBuf)]) -> Vec<String> {
    let mut names: Vec<String> = files.iter().map(|(rel, _)| rel.clone()).collect();
    let [(rel, src)] = files else { return names };
    let src_name = nfc(&src.file_name().unwrap_or_default().to_string_lossy()).into_owned();
    let rel_name = rel.rsplit('/').next().unwrap_or(rel);
    if src_name != rel_name || store::TEXT_EXTS.contains(&plan::ext_lower(rel).as_str()) {
        return names;
    }
    let base = plan::md_name_for(&src_name, false);
    let Ok(entries) = wfs::os::read_dir(wfs::parent(src)) else { return names };
    for other in entries.flatten() {
        let other_name = nfc(&other.file_name().to_string_lossy()).into_owned();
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
    /// Other files refused before that, one sentence each.
    refusals: Vec<String>,
}

/// The reason 0.4's cli.py gives for a failed add of `current` into the store at `md`: an operating system error names
/// its file, else Python's fallbacks apply (the store folder and the document).
fn describe(e: &Error, md: &Path, current: &str) -> String {
    match e {
        Error::Io(io) if io.kind() == io::ErrorKind::StorageFull => {
            format!("The disk holding {} is full. Free space and retry.", wfs::filename(io).unwrap_or(md).shown())
        }
        Error::Io(io) if io.kind() == io::ErrorKind::PermissionDenied => {
            format!("Writers need write access to md/, raw/ and archive/. Check permissions for {} and retry. {}",
                    wfs::filename(io).map_or_else(|| current.to_string(), |p| p.shown()), wfs::py_os_error(io, None))
        }
        Error::Io(io) => wfs::py_os_error(io, None),
        Error::Refused(e) => describe(e, md, current),
        other => other.to_string(),
    }
}

/// `Could not finish <current>. <reason>.` in one line: line breaks become spaces, tabs stay, as Python printed it.
fn unfinished(e: &Error, md: &Path, current: &str) -> String {
    let message = format!("Could not finish {current}. {}.", describe(e, md, current).trim_end_matches('.'));
    message.lines().collect::<Vec<_>>().join(" ")
}

/// How far an add of several files has come.
#[derive(Default)]
struct Progress {
    /// Files dealt with: published, already in the store, or refused.
    done: usize,
    /// The files refused on their own account, as reported at the end.
    refusals: Vec<Refusal>,
}

struct Refusal {
    sentence: String,
    exists: bool,
}

/// The add itself (0.4's cli.py `_execute`, the `add` branch), filling `results` and `warnings` as it goes.
fn execute(a: &AddArgs, config: Option<&Path>, results: &mut Vec<Value>, warnings: &mut Vec<String>, started: &mut bool) -> std::result::Result<(), Failure> {
    let fail = |message: String| Failure { exists: false, interrupted: false, message, refusals: Vec::new() };
    let cfg = crate::engine::load_config(config).map_err(fail)?;
    let source = crate::engine::destination(&cfg, a.md.as_deref(), a.raw.as_deref(), a.archive.as_deref()).map_err(fail)?;
    let crate::engine::Source::Local { md_dir, originals, .. } = source else {
        return Err(fail("Set md_dir, raw_dir and archive_dir in [paths] of docrag.toml (--config or DOCRAG_CONFIG) \
                         or pass --md, --raw and --archive.".into()));
    };
    if !cfg.categories.iter().any(|c| nfc(c) == nfc(&a.category)) {
        let list = if cfg.categories.is_empty() { "none".into() } else { cfg.categories.join(", ") };
        return Err(fail(format!("Unknown category '{}'. Configured categories: {list}. Pass --category with a configured \
                                 name or add it to categories above [paths] in docrag.toml.", a.category)));
    }
    // Before any file is collected an error reaches 0.4's cli.py `main`, which words it as `init::message` does.
    let wrap = |e: Error| Failure { exists: matches!(e, Error::Exists(_)), interrupted: false, message: super::init::message(&e), refusals: Vec::new() };
    let roots = Roots::resolve(&md_dir, &originals.raw, &originals.archive).map_err(wrap)?;
    super::validate_roots(&roots).map_err(wrap)?;
    let index = if a.index { true } else if a.no_index { false } else { cfg.search };
    if a.caption_url.is_empty() != a.caption_model.is_empty() {
        return Err(fail("Pass --caption-url and --caption-model together.".into()));
    }
    let docmill = docmill_path(&cfg);
    let Some(version) = a.doc_version.clone().filter(|_| a.git_ref.is_none() && a.path.is_empty() && !a.paths.is_empty()) else {
        return Err(fail("Supply input paths and --version, or use --from-github with optional --ref and --path.".into()));
    };
    let [category, vendor, tool] = plan::stored_scope(&roots.md, &a.category, &a.vendor, &a.tool).map_err(wrap)?;
    let version = plan::stored_version(&roots.md.join(&category).join(&vendor).join(&tool), &version).map_err(wrap)?;
    let o = Opts {
        category,
        vendor,
        tool,
        version,
        is_latest: !a.not_latest,
        replace: a.replace,
        compress: !a.no_compress,
        reconvert: a.reconvert,
        markdown_name: String::new(),
        docmill,
        caption: (!a.caption_url.is_empty()).then(|| (a.caption_url.clone(), a.caption_model.clone())),
        source_url: String::new(),
        source_version: String::new(),
        graph_identity: None,
        image_digest: String::new(),
        missing_images: false,
    };
    *started = true;
    let mut files: Vec<(String, PathBuf)> = Vec::new();
    let mut current = "the add".to_owned();
    let mut progress = Progress::default();
    let outcome = (|| -> Result<()> {
        plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(Error::Invalid)?;
        let mut errors = Vec::new();
        // Unpacked members live until the last of them is published.
        let unzip_dir = crate::handoff::private_dir("docrag-unzip-")?;
        let limits = super::unpack::Limits { files: cfg.max_archive_files, gb: cfg.max_unpacked_gb };
        let mut unzip = Unzip { dir: unzip_dir.path(), limits, reserved: Default::default(), next: 0 };
        files = collect(&a.paths, a.name.as_deref(), &roots, &mut unzip, &mut errors, warnings)?;
        // 0.4's cli.py: a Markdown file's images are looked up beside it, in the folder or archive it came from; a file
        // given on its own brings none, even with --name subfolders.
        let image_root = |rel: &str, path: &Path| -> Option<PathBuf> {
            if a.paths.iter().any(|p| p == path) {
                None
            } else if let Ok(inner) = path.strip_prefix(unzip_dir.path()) {
                inner.components().next().map(|c| unzip_dir.path().join(c))
            } else {
                a.paths.iter().find(|p| path.strip_prefix(p).is_ok_and(|inner| nfc(&inner.to_string_lossy().replace('\\', "/")) == rel)).cloned()
            }
        };
        let mut seen = std::collections::HashSet::new();
        if !files.iter().all(|(rel, _)| seen.insert(rel.clone())) {
            return invalid("Duplicate input paths. Rename one file or remove repeated inputs and retry.");
        }
        // The stored names, before anything compares them.
        let given = files.len();
        for (rel, _) in &mut files {
            if let std::borrow::Cow::Owned(name) = nfc(rel) {
                *rel = name;
            }
        }
        if files.iter().map(|(rel, _)| rel).collect::<std::collections::HashSet<_>>().len() != given {
            return invalid("Source names differ only in how their accents are encoded. Rename one and retry.");
        }
        let inputs = if a.name.is_some() && !o.replace { naming_inputs(&files) } else { files.iter().map(|(r, _)| r.clone()).collect() };
        if !files.is_empty() {
            recover::recover_add(&roots)?;
        }
        if files.len() > 1 {
            // Retry a stale snapshot once. Under sustained contention, make progress one document at a time with
            // individual locked checks.
            let mut done = false;
            for _ in 0..2 {
                let attempt = Batch::new(&roots, &o, &inputs)
                    .and_then(|mut batch| publish_files(&roots, &o, &files, &inputs, Some(&mut batch), &image_root, results, &mut progress, &mut current));
                match attempt {
                    Ok(()) => {
                        done = true;
                        break;
                    }
                    Err(e) if is_batch_changed(&e) => continue,
                    Err(e) => return Err(e),
                }
            }
            if !done {
                publish_files(&roots, &o, &files, &inputs, None, &image_root, results, &mut progress, &mut current)?;
            }
        } else if !files.is_empty() {
            publish_files(&roots, &o, &files, &inputs, None, &image_root, results, &mut progress, &mut current)?;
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
        refresh_indexes(&roots, results);
        if !before && stop::stopping() {
            // 0.4: the signal raises KeyboardInterrupt inside the refresh, which skips printing the results, and
            // `main` reports it.
            *started = false;
            return Err(Failure { exists: false, interrupted: true,
                                 message: "Add interrupted. Rerun the command to skip published files.".into(),
                                 refusals: Vec::new() });
        }
    }
    let published = results.iter().filter(|r| r["status"] == "ingested").count();
    let count = format!("Published {published} of {} files. Rerunning the same command skips files already in the store.",
                        files.len());
    let all_exist = progress.refusals.iter().all(|r| r.exists);
    let mut refusals: Vec<String> = progress.refusals.into_iter().map(|r| r.sentence).collect();
    match outcome {
        Ok(()) => match refusals.pop() {
            None => Ok(()),
            Some(last) => Err(Failure { exists: all_exist, interrupted: false, message: format!("{last} {count}"), refusals }),
        },
        Err(e) if stop::is_interrupted(&e) => {
            Err(Failure { exists: false, interrupted: true, message: format!("Add interrupted. {count}"), refusals })
        }
        Err(e) if files.is_empty() => Err(wrap(e)),
        Err(e) => {
            let exists = matches!(e, Error::Exists(_));
            let mut message = unfinished(&e, &md_dir, &current);
            if files.len() > 1 {
                message += &format!(" {count}");
            }
            Err(Failure { exists, interrupted: false, message, refusals })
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

/// 0.4's ingest.py `refresh_indexes`: refresh each affected version folder once, after the add. A stored document
/// survives an index failure: the failure becomes a warning on the folder's last result.
pub fn refresh_indexes(roots: &Roots, results: &mut [Value]) {
    let mut last: BTreeMap<String, usize> = BTreeMap::new();
    for (i, r) in results.iter().enumerate() {
        if let Some(path) = r["path"].as_str() {
            last.insert(path.split('/').take(4).collect::<Vec<_>>().join("/"), i);
        }
    }
    let failed: Vec<(usize, String)> = last
        .iter()
        .filter_map(|(folder, &i)| crate::indexer::refresh(&roots.md, std::slice::from_ref(folder)).err().map(|e| (i, e)))
        .collect();
    for (i, error) in failed {
        let note = format!("Document stored. Run docrag index to refresh search. {error}");
        let row = results[i].as_object_mut().unwrap();
        let joined = match row.get("warning").and_then(Value::as_str) {
            Some(w) => format!("{w} {note}"),
            None => note,
        };
        row.insert("warning".into(), joined.into());
    }
}

/// One file a sync hands to the writer in this process, as 0.4's `docrag-ingest add FILE --name REL` gets it.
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
    pub docmill: &'a str,
    /// `--caption-url` and `--caption-model`, when captions are on.
    pub caption: Option<(&'a str, &'a str)>,
}

impl Handed<'_> {
    fn opts(&self) -> Opts {
        Opts {
            category: self.category.to_owned(),
            vendor: self.vendor.to_owned(),
            tool: self.tool.to_owned(),
            version: self.version.to_owned(),
            is_latest: self.is_latest,
            replace: self.replace,
            compress: self.compress,
            reconvert: self.reconvert,
            markdown_name: self.markdown_name.to_owned(),
            docmill: self.docmill.to_owned(),
            caption: self.caption.map(|(u, m)| (u.to_owned(), m.to_owned())),
            source_url: self.source_url.to_owned(),
            source_version: self.source_version.to_owned(),
            graph_identity: self.graph_identity.map(|(d, i)| (d.to_owned(), i.to_owned())),
            image_digest: String::new(),
            missing_images: false,
        }
    }
}

/// Publish one handed-over file. Returns its result row, or whether it failed because the version exists (exit
/// 3) and the sentence 0.4's `docrag-ingest add` reports.
pub fn add_handed(roots: &Roots, h: &Handed) -> std::result::Result<Value, (bool, String)> {
    let mut o = Opts { markdown_name: String::new(), ..h.opts() };
    plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(|e| (false, e))?;
    o.version = plan::stored_version(&roots.md.join(o.tool_rel()), h.version).map_err(|e| (false, sync_error(&e)))?;
    let rel = nfc(h.rel);
    let files = vec![(rel.clone().into_owned(), h.path.to_path_buf())];
    let mut current = "the add";
    let outcome = (|| -> Result<Value> {
        let inputs = if o.replace { vec![rel.clone().into_owned()] } else { naming_inputs(&files) };
        recover::recover_add(roots)?;
        let rows = history(roots, &o)?;
        let names = plan::markdown_names(&inputs, &rows, &o.version, o.replace).map_err(Error::Invalid)?;
        current = h.rel;
        let name = if h.markdown_name.is_empty() { names[rel.as_ref()].clone() } else { h.markdown_name.to_owned() };
        ingest_path(roots, h.rel, h.path, h.image_root, &Opts { markdown_name: name, ..o.clone() }, None)
    })();
    outcome.map_err(|e| {
        let message = format!("Could not finish {current}. {}.", describe(&e, &roots.md, current).trim_end_matches('.'));
        (matches!(e, Error::Exists(_)), message.split_whitespace().collect::<Vec<_>>().join(" "))
    })
}

/// A sync's publication groups (0.4: one `PublicationBatch` per sync run, `_sync_batches`): each file is
/// prepared against one naming snapshot, and the prepared ones are published [`PUBLICATION_SIZE`] at a time with one
/// journal. A step that finds another writer's publication since the snapshot fails with [`BATCH_CHANGED`]; the
/// sync then starts over (`_retry_sync`).
pub struct SyncBatch {
    roots: Roots,
    batch: Batch,
    /// Publishing a group failed: the end of the sync must not submit it again.
    publishing: bool,
}

/// A failed document as a sync reports it (0.4's sharepoint.py: `f"{rel}: {exc}"`, the exception's own text).
fn sync_error(e: &Error) -> String {
    match e {
        e if is_batch_changed(e) => BATCH_CHANGED.to_owned(),
        other => other.to_string(),
    }
}

impl SyncBatch {
    /// The snapshot of one tool (`PublicationBatch(md, raw, IngestOpts(category, vendor, tool, "1"), [])`).
    pub fn new(roots: &Roots, category: &str, vendor: &str, tool: &str) -> std::result::Result<SyncBatch, String> {
        let o = Opts {
            category: category.to_owned(),
            vendor: vendor.to_owned(),
            tool: tool.to_owned(),
            version: "1".into(),
            is_latest: true,
            replace: false,
            compress: true,
            reconvert: false,
            markdown_name: String::new(),
            docmill: String::new(),
            caption: None,
            source_url: String::new(),
            source_version: String::new(),
            graph_identity: None,
            image_digest: String::new(),
            missing_images: false,
        };
        let batch = Batch::new(roots, &o, &[]).map_err(|e| sync_error(&e))?;
        Ok(SyncBatch { roots: roots.clone(), batch, publishing: false })
    }

    /// Under the writer lock, before reserving SharePoint items: no publication since the snapshot, and the
    /// reservations are the snapshot's (`_reserve_items`).
    pub fn check_owners(&self) -> std::result::Result<(), String> {
        self.batch.check(&self.roots.md).map_err(|e| sync_error(&e))?;
        if graph_owners(&self.roots.md).map_err(|e| sync_error(&e))? != self.batch.owners {
            return Err(BATCH_CHANGED.into());
        }
        Ok(())
    }

    /// Record a reservation the sync has just written to `.sharepoint_items.json`.
    pub fn reserve(&mut self, key: &str, drive: &str, item: &str) {
        self.batch.owners.insert(key.to_owned(), vec![drive.to_owned(), item.to_owned()]);
    }

    /// Prepare one file for the current group (0.4's ingest.py `ingest_path` with `o.batch`), named `h.markdown_name`.
    /// Returns its result row, or whether the version exists and the reason, as the sync reports it.
    pub fn add(&mut self, h: &Handed) -> std::result::Result<Value, (bool, String)> {
        let mut o = h.opts();
        plan::check_opts(&o.category, &o.vendor, &o.tool, &o.version).map_err(|e| (false, e))?;
        o.version = plan::stored_version(&self.roots.md.join(o.tool_rel()), h.version).map_err(|e| (false, sync_error(&e)))?;
        ingest_path(&self.roots, h.rel, h.path, h.image_root, &o, Some(&mut self.batch)).map_err(|e| (matches!(e, Error::Exists(_)), sync_error(&e)))
    }

    /// `flush_if_full`: publish the group once it holds [`PUBLICATION_SIZE`] documents.
    pub fn flush_if_full(&mut self) -> std::result::Result<(), String> {
        if self.batch.plans.len() >= PUBLICATION_SIZE {
            self.publishing = true;
            self.batch.finish(&self.roots).map_err(|e| sync_error(&e))?;
            self.publishing = false;
        }
        Ok(())
    }

    /// The end of the sync: publish the last group, and check even an unchanged snapshot, but never resubmit a
    /// group whose publication failed.
    pub fn finish(mut self) -> std::result::Result<(), String> {
        if self.publishing {
            return Ok(());
        }
        self.batch.finish(&self.roots).map_err(|e| sync_error(&e))
    }
}

/// `docrag add`: returns the exit code.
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
    // One line per refused file, then the last or stopping one: `handoff` passes them all on.
    for refusal in outcome.as_ref().err().map_or(&[][..], |f| &f.refusals) {
        eprintln!("docrag error: {refusal}");
    }
    match outcome {
        Ok(()) => 0,
        Err(f) if f.interrupted => {
            eprintln!("{}", f.message.split_whitespace().collect::<Vec<_>>().join(" "));
            1
        }
        Err(f) => {
            eprintln!("docrag error: {}", f.message);
            if f.exists { store::EXIT_EXISTS } else { 1 }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn staged_files_are_on_the_disk_before_the_journal_names_them() {
        let tmp = tempfile::tempdir().unwrap();
        let t = tmp.path();
        for r in ["md", "raw", "archive", "in"] {
            fs::create_dir(t.join(r)).unwrap();
        }
        let roots = Roots::resolve(&t.join("md"), &t.join("raw"), &t.join("archive")).unwrap();
        fs::write(t.join("in/a.md"), "# A\n![x](x.png)\n").unwrap();
        let mut png = png::Encoder::new(fs::File::create(t.join("in/x.png")).unwrap(), 1, 1);
        png.set_color(png::ColorType::Grayscale);
        png.write_header().unwrap().write_image_data(&[7]).unwrap();
        wfs::synced::take();
        let added = add_handed(&roots, &Handed {
            path: &t.join("in/a.md"), rel: "a.md", category: "docs", vendor: "v", tool: "t", version: "1", is_latest: true,
            replace: false, reconvert: false, compress: true, markdown_name: "", source_url: "", source_version: "",
            graph_identity: None, image_root: Some(&t.join("in")), docmill: "", caption: None,
        });
        assert_eq!(added.unwrap()["status"], "ingested");
        let synced = wfs::synced::take();
        let at = |end: &str| synced.iter().position(|p| p.to_string_lossy().replace('\\', "/").ends_with(end))
            .unwrap_or_else(|| panic!("{end} was not synced: {synced:?}"));
        let stage = synced.iter().position(|p| p.file_name().is_some_and(|n| n.to_string_lossy().starts_with(".ingest-stage.")));
        for staged in [at("/.doc"), at("/a_assets/fig_001.png"), stage.unwrap(), at("/v1")] {
            assert!(staged < at("/.pending.json"), "{synced:?}");
        }
    }

    #[cfg(unix)]
    #[test]
    fn failures_read_as_cli_py_words_them() {
        let full = Error::Io(io::Error::from_raw_os_error(libc::ENOSPC));
        // 0.4's cli.py: `exc.filename or md`; a failed write names no file, so the store folder as given.
        assert_eq!(describe(&full, Path::new("store/md"), "a.pdf"), "The disk holding store/md is full. Free space and retry.");
        let denied = Error::Io(io::Error::from_raw_os_error(libc::EACCES));
        assert_eq!(describe(&denied, Path::new("md"), "a.pdf"),
                   "Writers need write access to md/, raw/ and archive/. Check permissions for a.pdf and retry. \
                    [Errno 13] Permission denied");
        assert_eq!(sync_error(&Error::Io(io::Error::from_raw_os_error(libc::EIO))), "[Errno 5] Input/output error");
        assert_eq!(sync_error(&Error::Invalid(BATCH_CHANGED.into())), BATCH_CHANGED);
    }
}
