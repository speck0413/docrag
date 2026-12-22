# docrag store format

The writer is `docrag add` (with `docrag init`, `clean-stages`, `index` and the syncs), and this file is the
contract it and the reader follow. `docrag ingest` and server uploads run `docrag add` as a child; beyond that
child's own writes, they may only remove a timed-out child's registered, unpublished stage.

The format is unchanged from docrag 0.4, whose Python writer (`docrag-ingest`) wrote it: docrag 0.5 reads and
continues 0.4 stores, replays their journals (`md/.pending.json`, `md/.claim.json`) and stages, and writes the
store 0.4 would have written, byte for byte, for the same converted documents. The persistent OS lock files
(`md/.ingest.lock`, stage `.lock`, `.owner.lock`, `<folder>/.docrag-index.lock`) keep the same names and lock kind
(`flock` on Unix, `LockFileEx` on Windows). `tests/test_contract*.py` checks this contract, and `tests/goldens`
holds docrag 0.4's answers.

## Before upgrading to 0.4.0

**Stop all older writers on every host, including scheduled syncs. Never follow a 0.3.0
prompt to delete a live lock.** Back up the store and upgrade all writers together.
0.4.0 readers still read unmarked 0.3.0 stores. The first write creates
`md/.docrag-format` containing `0.4.0` and a newline under the persistent
`md/.ingest.lock` file. Writers refuse unknown markers. A 0.3.0 writer expects
a directory there and cannot acquire its lock over the file, but it cannot understand
the marker or change its old removal advice. Never downgrade writers in place.

New originals include the category in their path. Old shared originals remain in
raw after an archive copy. Replacement verifies the archive copy before recording
publication and retires owned figures even when changing to text. Reserve
`manifest.tsv` as a directory name anywhere below a version.

## Directory ownership

Each store owns its Markdown, originals and archive roots exclusively. Before upgrading,
stop writers and split any shared originals and archives into independent copies, one
pair per store. Configure separate raw_dir and archive_dir paths for each store. Verify each manifest against its copy before resuming.

The first publication, or `docrag init` on empty folders, assigns an unmarked store a random 32-digit lowercase hex ID.
Each root has a hidden `.docrag-owner` file containing its role (`md`, `raw` or
`archive`), a space, the ID and a newline. Initial claims use persistent `.owner.lock`
files in raw and archive under the Markdown writer lock. A mismatch blocks publication,
recovery and cleanup. Preserve markers when moving or restoring the whole store.
An empty store made by `init` has the format and ownership markers and no documents; readers list it as empty.
Servers started without ownership markers serve reads only until a local add claims the roots and the server restarts (`init` refuses a folder that already holds documents).
The server passes the validated owner ID to the writer for managed uploads.
All three markers must match that ID before publication. An upload with an expected ID cannot claim roots.
Only a completely unmarked triple can be claimed. During the initial claim,
`md/.claim.json` records the ID and resolved roots before
any marker is published. Retry with those same roots to complete missing markers
under the locks. Remove the claim journal only after all three markers match.
Without this journal all three roles and IDs must match once any marker exists.
Before claiming an unmarked legacy store, the writer
checks each manifested original against the proposed raw directory. Never copy an ID into another live store.

To move a store, stop readers and writers on all hosts, run clean-stages with
the old roots, and back up the complete store. Move all three directories,
including hidden files and locks. Retire the old
locations, update md_dir, raw_dir and archive_dir on every host, and verify the original
hashes against the manifests before restarting. If a marker is missing, restore
the matching roots from backup. Do not generate replacements or delete markers.

## Read paths

A scope starts at the Markdown root. Each comma-separated path names a category,
vendor, tool, version, nested folder or document in the tree below. A whole segment
`*` consumes one level. Leading and trailing slashes are optional. A source name
and `::` select a store before resolving the path. These selectors change neither
the stored names nor the latest-version rule. Use direct citations for names with commas.

## Folders

```
raw/{category}/{vendor}/{tool}/{version}-{sha12}/{name}                 original file, byte for byte, read-only
archive/{category}/{vendor}/{tool}/{version}-{sha12}/{name}             originals replaced with --replace (never searched)
md/{category}/{vendor}/{tool}/{version}/{name}.md[.zst]       Markdown (zstd-compressed unless --no-compress)
md/{category}/{vendor}/{tool}/{version}/{stem}_assets/fig_NNN.png   figures of a converted document
md/{category}/{vendor}/{tool}/{version}/manifest.tsv          one row per document in this folder
md/{category}/{vendor}/{tool}/{version}/.docrag-index/        search index (only with search = true)
```

- Local writers require explicit md_dir, raw_dir and archive_dir paths or their command-line equivalents. All three resolved roots must be disjoint.
- The top-level `categories` array in docrag.toml allows writes by exact name. It defaults to
  `["docs", "src", "internal", "feedback"]`. Readers accept all valid categories on disk.
  Like vendor and tool, each name must be one nonempty portable path component (`clean_rel_name`).
  Use lowercase where possible. No slash or backslash, leading or trailing whitespace or dot,
  control characters, U+2028/U+2029, or `<>:"|?*`. The stem before the first dot, trimmed on
  the right and uppercased, cannot be CON, PRN, AUX, NUL, CONIN$, CONOUT$, or COM/LPT followed
  by a digit 1–9 or ¹, ², ³.
- Only exact `feedback` (3.0) and `internal` (2.0) have override priority. Every other category,
  including owner-defined names, has priority 1.0. Configuration cannot change priorities.
- `version` excludes commas on ingest because `-V` separates versions with commas. It preserves the first supplied spelling, adding `v` when neither `v` nor `V` is present.
  `A` becomes `vA`. Comparisons ignore case and the optional prefix (`1` == `V1` == `v1`).
  Later writes reuse the existing folder spelling.
- `.md`, `.txt` and `.csv` originals are stored as text under their own name (`notes.txt` → `notes.txt.zst`).
  Everything else is converted: `report.pdf` → `report.md.zst` plus `report_assets/`.
  When siblings would have the same Markdown path, keep the input extension
  on each converted file, e.g. `report.pdf.md.zst`, `report.docx.md.zst`
  and `report.pdf_assets/`. Text keeps its own name. Existing manifest names
  take precedence across versions, even after a sibling disappears. If an old
  conversion already owns `report.md`, a new Markdown sibling uses `report.md.md`.
  A source already present in the target version keeps its own Markdown path.
  Writers recheck ownership across all versions under the publication lock and retry conversion
  if a concurrent publication changes the name or figure directory.
  An explicit single-file replacement can still change the source format.
- `read` and `stat` accept text documents with or without the final `.zst` suffix and return the stored path.
  `image` accepts only a figure PNG path.
- A file may sit in a subfolder of the version folder (`.../v1.0/sub/x.md.zst`).
- Readers skip every file or folder whose name starts with `.`, and any folder they cannot read.

## manifest.tsv

UTF-8, tab-separated, `\n` line ends, one header row, rows sorted by `md_path`. Tabs and newlines inside values are written as spaces.

| column | meaning |
|---|---|
| `md_path` | path of the Markdown below `md/` |
| `raw_path` | `raw/...` path of the original |
| `raw_sha256` | SHA-256 of the original bytes (hex) |
| `category`, `vendor`, `tool`, `version` | as in the path |
| `is_latest` | `true` or `false` |
| `priority` | one decimal place (`3.0`) |
| `docling_version` | Docling version, `docmill/schema-<version>`, Markdown image digest marker, or empty for unconverted text |
| `source_url`, `source_version` | where it came from (GitHub, SharePoint or OneDrive), if known |
| `title` | first Markdown heading, else the file stem; at most 120 characters |
| `headings` | first 10 headings joined with ` \| ` |
| `md_sha256` | lowercase SHA-256 of the published UTF-8 Markdown before compression. Older manifests omit this final column and upgraded legacy rows may leave it empty. |

`is_latest` is per document. A document is identified by category, vendor, tool and its path below the version
folder. Compare this relative path with Unicode case folding after removing the final storage suffix `.zst`.
Before folding, writers bring names to Unicode NFC, so the two encodings of an accented name (NFC, one character for
`é`, and NFD, `e` and a combining accent, as macOS writes it) name one document. New documents, and new category,
vendor, tool and version folders, are stored under the NFC form. Stored names never change: an add uses an existing
folder in either form, and a retry or replacement within a version keeps the document's stored spelling. Two inputs
of one add that differ only in form are rejected like names that differ only in case. Originals are never altered.
Stores written before docrag 0.5.1 can hold both forms of a name, each marked latest. Readers answer them as before,
as separate documents without a warning, except that `stat` lists the versions of both forms. The next add that
publishes the document as latest, in either form, clears the flag of every other row of both.
The version is component four. Adding a new latest version marks only that document's other versions `false`.
Replacing a document within its version keeps its flag (an add marked not latest still clears it).

Across versions, a case-only source rename keeps the established Markdown spelling (in NFC), including subfolders.
The original retains its supplied name. Within one version or input batch, case-only collisions are rejected.
Readers validate the category priority and the lowercase digest prefix in each original path.
A Markdown file with no manifest row remains readable by path. Readers warn when a manifest
omits a file or is empty, or when inferred metadata conflicts with another version.
Only a lone legacy file without a manifest can be inferred to be latest. Conflicting explicit
latest claims require repair before either version can be treated as current.
Replacing one requires explicit consent. Its stored bytes (including any compression)
are preserved read-only under `archive/.unmanifested/{sha256}/{md_path}` before publication.
Existing 0.3.0 manifest entries with punctuation, whitespace, trailing dots or device names such as `aux.md` remain readable on
filesystems supporting them. New ingests must use portable names.
The old writer left TSV delimiters in paths unescaped. Recover these paths using the raw/ prefix
and digest field. In chunks.tsv encode paths containing tabs or CR/LF as JSON string literals
(ordinary paths always begin with a category).

## Markdown integrity

Write new compressed documents as one zstd frame with its frame checksum enabled.
Read, index and search verify the manifest digest when present for both storage
forms. Legacy rows remain readable. Re-ingest the intact original with
`--replace` to repair damaged Markdown. This also regenerates legacy rows
that lack the manifest digest. An unchanged retry requires the same relative original name,
including its extension, and all linked conversion figures. Use `--reconvert` to regenerate
even intact output. Changing the original still requires replacement consent.

For each new uncompressed document the writer puts the lowercase SHA-256 of the
published bytes (ASCII, no newline) in `.plain-<key>.sha256` beside the document.
The key is the lowercase SHA-256 of the UTF-8 `md_path`. This hidden file publishes
under the same journal as the document. A retry can detect truncation without
reconverting a healthy PDF. Older stores without checksums remain readable.
For legacy plain text compare the original hash on retry. Regenerate legacy plain
conversions on the next ingest to establish their checksums.

## Markdown conventions

- `<!-- page: N -->` before the content of page N of the original (paginated formats).
- `![fig_NNN (p.N): caption](<stem_assets/fig_NNN.png>)` where the figure appears.
- An optional machine caption follows the link and any extracted text as a blockquote:
  `> [figure caption — <model>, unverified, p.N]` then `> text` lines.
- Readers cite a figure beside a match only for a link to the document's own
  `{stem}_assets/fig_NNN.png` outside code (fences, indented blocks and inline code, by the
  writer's rules). A match inside a figure link cites it, and a line with exactly one figure link cites
  that one. A line with no link takes the nearest figure link within three lines, looking no further than
  code, a page marker, a line with several links or image syntax that spans lines; it names none rather
  than guess, including when equally near figures lie above and below. A paragraph (lines between blank
  lines) holding image syntax that isn't a complete one-line image, such as a reference image or a link
  that spans lines, neither lends nor takes a figure this way, and there a line cites its one figure only
  for text after a link that starts the line. An escaped `\![`, or one inside an autolink or an HTML
  comment opened on its line, is text for writer and reader alike. An image inside an HTML comment that
  opened on an earlier line is not recognised as commented out: it is imported and cited like any other.
  Code spans, comments and autolinks are read from left to right and the one that starts first wins: a
  `<!--` or autolink that starts inside an inline code span is code, and a backtick inside an earlier
  comment or autolink opens no code span. An inline code span never crosses a block boundary: a blank
  line, a heading, an HTML line, a list item, a change of quote depth, a thematic break (three or more
  `*`, `-` or `_`, spaces allowed between them, such as `***` or `- - -`) or a setext underline (any run of
  `-` or `=` under a paragraph line, such as `--`). A thematic break is never a list item. A thematic break
  or code fence that starts left of the open list item's content column (2 for `- x`, 3 for `1. x`, 4 for
  `10. x`, `-   x` or `-<tab>x`; ordered markers use ASCII digits only) ends the list, and a fence inside a list item, including one on the marker's own line (`10. ~~~`), is read from that column, so an indented line after it is code; so is an indented line right after a
  closing code fence. Writer and reader scan the same way. A link to any other image is never offered as a figure citation.

## Writing safely

- `docrag add` converts into a dot-named staging folder, then takes the lock `md/.ingest.lock` (an OS file lock)
  for the quick bookkeeping: original, Markdown, figures, manifest and superseding.
- Files are replaced by rename, so a reader sees the old or the new file, never a partial one.

## Search index (`.docrag-index/`)

Built by `docrag index`, and refreshed by `docrag add` when `search = true`.

- `meta.json`: `{"format": 2, "dim": N, "model": "<name>", "signature": "<sha256>", "indexer": "rust"}`.
  - `indexer` names the builder: `rust` for docrag 0.5, `python` (or absent) for docrag 0.4's writer. docrag treats
    an index it did not build as stale and rebuilds it, so one index never mixes the two builders' vectors.
    Readers ignore it.
  - The signature is the SHA-256 of the manifest rows as `md_path\traw_sha256\ttitle\tmd_sha256\n`, sorted by `md_path`.
  - For legacy rows without `md_sha256`, `meta.json` includes `legacy_digests`, a map from
    `md_path` to decoded Markdown SHA-256. This lets readers verify the full signature
    when a document is missing. Readers exclude missing documents and report gaps in the requested scope.
  - Hash the decoded Markdown as UTF-8. Rebuild older indexes with `docrag index` before searching.
- `chunks.tsv`: a header row, then `md_path\tstart\tend` (1-based, inclusive line range).
  - A chunk starts at every Markdown heading (1 to 6 `#` and a space, leading spaces allowed) and after 40 lines.
  - Format 2 drops chunks containing only whitespace or `<!-- page: N -->` markers. Rebuild earlier indexes with `docrag index`.
- `vectors.f32`: little-endian float32, one L2-normalised row of `dim` values per chunk.
  - Writers may stream consecutive batches in chunk order. File hashes cover the complete byte streams.
  - The embedded text is the document title, a newline, then the chunk's lines.
- `model`: `bge-small-en-v1.5`, the ONNX files `Qdrant/bge-small-en-v1.5-onnx-Q/model_optimized.onnx` for both
  building and queries; `hash` is a 256-dimension test embedder.
  - Search reports incompatible, stale or incomplete indexes. Run `docrag index` to rebuild.

## Upgrade from 0.3.0 and recovery

- All categories require a single vendor, tool and version component. Document paths use slash separators
  (backslashes are normalized). Reject empty, dot-prefixed or whitespace-padded components, trailing periods,
  control characters, Unicode line separators, Windows device names and characters `<>:"|?*`. Directory names
  ending in `_assets` are reserved for figures. Move legacy documents out of such folders before replacing figures.
- Figure destinations use percent-encoded UTF-8 (slashes preserved), with an angle-bracket Markdown destination.
  Escape backslashes and square brackets in captions. Readers also accept plain 0.3.0 destinations.
  A PDF link may be followed by `> [text in figure, from the PDF: label · label]`. A figure without a text layer
  may instead be followed by `> [text in figure, read by OCR: word · word]` when the converter's OCR read words in it
  (docmill conversions before docrag 0.5.0 only; from 0.5.0 docmill documents are exported as Docling's, without it).
  Use labels for discovery only. Inspect the PNG to verify associations, connections and values.
- Existing manifest paths remain authoritative. Legacy `raw/vendor/tool/version-hash/name` originals may be
  shared, so replacement archives a copy and leaves the shared file in place. No bulk migration is required.
  If both compression forms exist in one version, reconcile the duplicates before updating that document.
  Unchanged retries retain the stored spelling.
- Stop older writers before upgrading. Persistent lock files record host, PID and time. The OS releases
  locks on exit. Use a filesystem supporting advisory locks and atomic renames. For an old directory lock,
  verify that all writers on all hosts have stopped before removing it (including .docrag-index.lock).
  Reject names that cannot be encoded as UTF-8 before staging. Verify the full manifest
  can be encoded before journalling. Replay skips legacy plans with invalid UTF-8 and
  warns the operator to rename and reimport those originals. Run clean-stages to
  remove abandoned stages after stopping writers.
  Before journalling, check component and full path lengths on the destination filesystem,
  including temporary files, checksums, figures, originals, archives and manifests.
  Replay drops a plan only when nothing of it can be in place: its stage still holds the unrenamed
  document and unmoved figures (after its own rollback, too), or, with the stage confirmed missing, it is
  a replacement in place that moved no figures and whose path still holds the old, different text. Every other failure keeps the plan, and with a manifest that can't
  be written the whole transaction, journalled: readers refuse until a replay finishes or the operator
  restores the whole store from its latest backup.
  If a source is missing but its stage may still exist, replay publishes the other plans and
  keeps the waiting plans in the journal. Cleanup preserves their stages. Restore access to
  the missing files and rerun cleanup before writing new documents.
  Restore missing originals or shorten the input path and ingest the affected document again.
  If a document rename fails, restore its previous figures and omit that plan from publication; if
  restoring them fails too, keep the plan journalled.
  Writers sync the staged Markdown and figures to the disk before they write the journal that names them, so
  a power cut can't leave the journal without its files. (Before docrag 0.5.1 it could.) If staged files are damaged
  all the same, replay drops that plan when its stage still holds everything it would move in, so nothing of it was
  published. It keeps the plan's original in `raw/` for adding the document again. Otherwise the plan stays journalled.
  A private stage and `md/.pending.json` allow the next add with the same roots to finish interrupted publication.
  When recovery rolls back a plan for any other reason, it first lists that plan's new original in `md/.unused-originals.json`
  (a JSON list of manifest rows). Then it updates the journal. After that, and again at the start of every later
  recovery, it removes each listed original that no manifest row and no journalled plan uses, then the list.
  Readers ignore the file.
  The journal uses store-relative paths. Replay checks the published original against the recorded
  SHA-256 so hosts can mount the same share at different paths.
  Fix reported storage errors and retry. Do not delete pending stages. After stopping all writers on all hosts,
  run `docrag clean-stages` to replay pending work and remove abandoned
  `.ingest-stage.*` conversion directories and `.stage-<32 hex digits>` temporary files.
  Cleanup also prunes empty raw and Markdown version folders and their empty tool, vendor and category folders under the publication lock.
  The next add replays pending work under the writer lock and removes abandoned conversion
  stages. The writer holds an OS lock on the first stage's private `.lock` from creation
  until publication takes over under the writer lock. Later stages in that group record
  the first stage's store-relative path in `.batch` under the writer lock at creation.
  Cleanup probes the shared lock before removing any member. A standalone stage uses its own lock.
  New conversion stages use 32 random hex digits after `.ingest-stage.`. The server writer
  registers this path in its private job directory before creating it and withdraws the
  registration before journalling. Cleanup also recognizes older eight-character suffixes.
  Conversion happens outside the publication lock, so never run cleanup during conversion. Each file publishes atomically,
  and a batch can journal several prepared documents together as a JSON array of publication plans.
  Folder, archive and sync imports publish every 500 files, holding one lock descriptor
  per group, so a crash loses at most one group of conversions. Each publication
  rewrites the version's manifest: about 1 s at 100,000 rows, about 100 s over a
  100k-file import into one version. Reruns skip unchanged files.
  Replay applies the plans in order and writes each affected manifest once before clearing the journal.
  Direct read, stat and image requests check the pending plans and can serve unrelated
  documents. Requests for the affected document (including other versions and compression
  aliases), broad queries and unreadable journals still require recovery. On read-only servers, have a writer host run recovery using the same store roots.
  Before removing the journal the writer atomically replaces `md/.publication` with
  a fresh random token. Readers compare the token around a read to detect a whole
  transaction that started and finished during the request. Older stores have no token.
- Index files publish by atomic replacement under the folder lock, with meta.json last. A `.publishing` marker makes an interrupted refresh unavailable until rebuilt. New metadata includes
  SHA-256 fields `chunks_sha256` and `vectors_sha256`. Readers check both and the manifest signature,
  rechecking metadata after reading. Indexes with the old signature are stale.
  Delta checkpoints are keyed by source, destination and history mode. The first sync after upgrade starts from the source instead of using an unscoped checkpoint.


## SharePoint identity

Before importing Graph data, the writer reserves each document key in
`md/.sharepoint_items.json` under the publication lock. The JSON object maps
tab-separated category, vendor, tool and logical Markdown path to [drive ID, item ID].
Preserve it with the store, including when a sync fails before checkpointing.
A different item at a reserved path requires a distinct destination. For stores predating
these reservations, verify the old source URLs and document histories before resuming sync.
Within a category, vendor and tool, a drive and item ID keeps its first logical Markdown
path across moves and renames, including spelling changes. New revisions record the new
original name and source URL. Existing revisions keep their original names. Conflicting
destinations or multiple paths for one identity require reconciliation before checkpointing.

`source_version` is Graph's version ID. A sync does not download a revision again when the
key was reserved for that drive and item ID before the run, the row names the same version ID,
the original on disk still matches `raw_sha256` and the Markdown is complete. An older version
must also have the size Graph lists. The current version (also with `--no-backfill`, which has no
version ID) must be the latest row, and its original must match the hash Graph gives of the
item's current content; without that hash it is downloaded and compared.

## Original access and linked figures

Readers resolve an original only from a manifested document in an explicitly
allowed category/vendor/tool. Check the raw path against the row's namespace
and verify SHA-256 before returning bytes or rendering pages. Never search
archive or accept a caller-supplied filesystem path. PDF pages are one-based.

Markdown with imported local images uses the same staged figure directory
and relative figure links as converted documents. A nonempty docling_version
of markdown-images followed by a digest identifies this conversion and its
input images. The original Markdown bytes are preserved. Figures are numbered
by position: `fig_NNN` is the NNN-th distinct local raster link in the text
(links in code are not counted), whether or not its image was supplied, so a
later import that supplies a missing image keeps every other figure's number.
A rewritten link carries no title; a title the link had follows it as plain
text in parentheses, with ``\ ` * _ [ ] < > ! ( )`` backslash-escaped, so it stays searchable.
A writer refuses an import that would leave a document with figures missing
some of its linked images (a partial reimport, or a replacement by a lone
file or an incomplete folder). A published imported figure never changes silently: an
import that would change one is refused unless `--replace` is given, and then
the writer first copies every old figure, read-only, to
`archive/{category}/{vendor}/{tool}/{version}-{sha12}/{stem}_assets/{old docling_version}/fig_NNN.png`
beside the archived original. A missing link may not name the document's own
`{stem}_assets/` folder, so it can never resolve to a generated figure. GitHub imports use
repository-relative names, source_url at the immutable commit and the full
commit ID in source_version.
