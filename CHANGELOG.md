# Changelog

## 0.5.1

2026-12-22

Fixes from a review of the whole project. The store format gains one rule (names are stored in Unicode NFC);
existing stores need no change. The planned `docrag correct` and weak-spot context are not in this release.

- **Adding documents**
  - One bad file no longer keeps the rest of a folder or archive out. Everything else is added and every refused
    file is listed with its reason. The exit code is 3 if all of them exist with different content, else 1. A
    missing docmill, a full disk and store errors still stop at once. Office lock files (`~$...`) are skipped.
  - `--replace` on an older version no longer makes it the latest.
  - A power cut during an add can no longer leave a journal that names empty files, which blocked the store. A
    store already stuck this way recovers with `docrag clean-stages` when nothing of the damaged document was
    published; its original stays in `raw/`.
  - A table cell over 65,000 characters, or an animated PNG with an empty first frame, no longer stops the whole
    add. An internal error on one document is reported as that document's error.
  - Accented names in NFC and NFD form (macOS) are one document. New names are stored as NFC and existing ones stay
    as they are. Where a store already holds both forms marked latest, the next new version corrects that.
  - Ctrl-C and SIGTERM end the wait for another writer. A file system without file locks is reported at once instead
    of "Busy lock" after ten minutes.
  - Adds to large version folders no longer look at every stored document (8,000 files: 13 s of CPU, was 48 s).
  - Markdown that starts with a byte order mark gets its title and headings. Backslashes in image titles and paths
    are read as in 0.4 again. Markdown with much namespaced XML and an image link no longer takes minutes.
  - Archives: padding after a TAR's end counts towards the limits, many global PAX keywords no longer slow
    unpacking, and a member name too long for the disk is named.
- **Reading**
  - Reads during an add wait for it, or run again, for up to 5 seconds instead of failing with "The store is being
    updated".
  - The grep tool over MCP always shows where a match is: of a line too long for the preview it shows the part around
    the match.
  - MCP: input that is not UTF-8 is that request's error instead of the end of the server, and null arguments mean none.
  - The server lets 256 reads wait their turn (was 16), and a read's body deadline starts when its turn comes.
- **SharePoint, GitHub and the index**
  - The newest version of each SharePoint file is downloaded from the address Microsoft documents for it; Graph's
    documentation says the one used before does not serve the current version.
  - SharePoint downloads have no total time limit, an expired access token is renewed during the run, an expired
    delta link starts a new listing, and 429, 503 and 504 answers are waited for.
  - Versions the store already holds are not downloaded again, so one failing file no longer means downloading the
    whole library on every run.
  - GitHub imports skip Git LFS pointers with a warning that names the files, instead of storing the pointer text or
    failing on a linked image.
  - `docrag index` goes on after a folder that fails, names each failure and exits 1.
- **Installing**
  - `install.sh` checks that the new version accepts your `docrag.toml` before it switches over. A 0.4 upgrade that
    kept a removed key ended with "Start it" and a server that could not start.
  - "Still running" names the processes and `docrag mcp`, which an open Claude Code session starts, and no longer
    counts the shell that started install.sh. On Debian and Ubuntu the curl step names apt-get.
  - The models archive holds root's files, and the manual steps unpack it with `--no-same-owner`: before, a root
    install gave the models to user ID 1001.
- **Benchmark scripts:** `bench_reconvert.py` checks that docmill works before it removes what docmill refuses, and
  `store_diff.py` counts what it compared and fails when that is nothing.

## 0.5.0

2026-12-18

docrag is one program. The Python writer is gone: `docrag` converts with docmill and writes, indexes and serves
the store. The store format is unchanged. The entries after the first describe the steps of the port; the opt-in
keys and hidden commands they name are gone.

- **One program, no Python.** `docrag-ingest`, its wheel, `constraints.txt`, torch and Docling (Python) are removed.
  - The writer commands are public: `docrag add`, `init`, `clean-stages`, `index`, `onedrive` and `sharepoint`,
    with the arguments, output and exit codes `docrag-ingest` had. `docrag ingest` and server uploads run
    `docrag add` from the same program. Messages start with `docrag error:` and `docrag warning:`.
  - Conversion is docmill with the release's Docling models (`docrag-<ver>-docling-models.tar.gz`). Against
    Docling on the 0.5.0 corpus: HTML 11919/11919, DOCX 1544/1544, PPTX 592/592, XLSX 332/332, PDF 299/301.
  - Removed config keys `writer` (above `[paths]`), `ingest_command`, `converter`, `exporter` and `indexer` are
    refused with a sentence saying to remove them. `writer = true` under `[paths]` stays. Removed flags:
    `--converter` and `--ocr`. Removed hidden commands: `writer-add`, `writer-store`, `export-md`, `index-build`
    and the `writer-sync-*` and `writer-import-github` aliases.
  - Bundles: the `-no-python` bundles are now the bundles, under the plain names. `linux-x86_64-glibc` and
    `windows-x86_64` carry docmill, pdfium and ONNX Runtime; the static `linux-x86_64` carries no docmill.
  - `install.sh` upgrades a 0.4 install: it removes only the venv and `bin/docrag-ingest` it made and the
    `docrag.toml` lines it wrote for them, adds `docmill_binary`, downloads the models, and keeps the store.
    `--no-python` is gone; `--docmill PATH` remains for a docmill of your own. It also updates the two comments
    it wrote that named `docrag-ingest` (the `search` line in `docrag.toml`, the first line of `env.sh`).
  - `install.sh`: a first install that stops while getting the models (offline, a wrong
    `DOCRAG_DOCLING_MODELS_URL`, a damaged archive) can be run again, and that run finishes it, store included.
    On a writer host with no font where docling-parse looks, `--check` and `IT-REQUEST.txt` name the font
    package (advice: `--check` still passes).
  - Parity with docrag 0.4's writer is tested against committed goldens (`tests/goldens`, recorded by
    `scripts/record_goldens.py`). Python remains only as the test harness.
- **Fixed (Windows): paths in messages use backslashes**, as 0.4 printed them. Writer, sync, index and export
  messages mixed separators (`<md>\docs/acme/widget\v1/manifest.tsv`). Paths on Linux are unchanged.
- **Six more differences from 0.4's writer closed**, each checked against 0.4 itself (goldens recorded from it):
  - Operating system errors name their file, as Python's did: `[Errno 13] Permission denied: '<path>'`, a
    rename names both paths, and Windows prints `[WinError N]`. This fixes the next four messages.
  - A lost stage during recovery: the warning names the stage.
  - A read-only `md/` or version folder: the permission message names the refused file, not the document.
  - Another storage mounted while a document converts: 0.4's error, naming the stage file.
  - `md/.publication` replaced by a folder: 0.4's message.
  - A misread ownership marker: the store was already checked again under the owner lock as in 0.4; the message
    now reads as 0.4's ("... was reported missing but is listed. Check the storage and retry").
  - A OneDrive or SharePoint item whose name holds a lone surrogate is refused alone, with 0.4's sentence; the
    other items sync and the checkpoint is not advanced. Before, the whole Graph answer was refused.
- **Benchmark** (BENCHMARK_REPORT.md): 0.5.0 scores 95.0% of 540 facts against 0.4.0's 94.3%, over the main,
  held-out and hard suites with Haiku and Sonnet, 3 runs each; no suite or model is lower. The stores were
  converted again from the same originals: 11,928 of 11,934 documents have identical Markdown.
- **Docs for one program.** README, `docs/USER_GUIDE.md`, `DEPLOYMENT.md`, `DEVELOPMENT.md`, `STORE_FORMAT.md`,
  `docrag.toml` and `AGENTS.md` describe one Rust program, and `docs/architecture.png` is redrawn for it
  (`scripts/draw_architecture.py`). The user guide says that docmill, as docrag runs it, reads no text from
  scanned pages (no OCR). Unmeasured figures are gone (granite-docling's speed-up, snapshot restore times). The
  main benchmark suite's B5 and B6 name the figures `docrag add` writes for the Markdown fixtures.
- **Release review fixes.**
  - "Search is off" now says to restart: a server reads `search` only at start, so its answer is "Search is off on
    this server. Set search = true in its docrag.toml, run docrag index, then restart the server.", and a client
    names the server to restart. A local search that is off also says to restart `docrag mcp` if it is running.
    `DEPLOYMENT.md` says to restart the service after turning search on.
  - `DEPLOYMENT.md`: the Windows model step creates `docling-models` before `tar -C` unpacks into it; standalone
    writers need `allow_upload = true` only for `docrag ingest`, not for `docrag add`; "Operating 0.4" is now
    "Operating 0.5". The README opens with 0.5's changes and upgrade note instead of 0.4.0's.
  - `pyproject.toml` sets `requires-python = ">=3.12"` (in a `[project]` that is never built), so `uv sync` on a
    newer Python no longer rewrites `uv.lock`.

- **Markdown export in Rust (phase 1), off by default.** With `exporter = "rust"` in `docrag.toml` the writer
  hands the converted document to `docrag export-md`, which writes the stored Markdown (page markers, figure
  links, captions, figure text), the figure PNGs and the `.md.zst`. The Markdown is byte-identical to the Python
  exporter's, and figures have the same pixels; the 615-page RP2040 datasheet takes 2.6 s instead of
  6.7 minutes (measured, Docling JSON). The serializer is a copy of
  docmill's, with four fixes, each as docling-core does it: an unmarked item in a numbered list is numbered;
  captions and footnotes are written only with their table or picture, without their own formatting, link or
  line breaks; blocks inside a list item (code, tables, paragraphs, a sub-list next to them) are indented
  under the item instead of flush left, at any depth (a block directly in a nested list too); and a table inside
  a table cell is flattened to its cells' text.
- **Figure captions in Rust.** `--caption-url` and `--caption-model` now work with `exporter = "rust"`,
  `writer = "rust"` and the Rust syncs instead of being refused. The Rust side asks the vision model exactly as
  the Python writer's openai client does (same request and prompt, 120 s timeouts, two retries on a connection
  failure, timeout or 408/409/429/5xx answer, honouring `retry-after`), and writes the same caption or the same
  `> [figure caption failed: ...]` line, so captioned stores are byte-identical (`tests/test_captions.py`). The
  captions extra (openai) is needed only by the Python exporter.
- `scripts/export_parity.py` compares the two exporters on any documents, byte for byte.
- **Installs without Python, off by default.** Every platform also ships a `-no-python` bundle (no wheel, no
  `constraints.txt`), and `install.sh --no-python --docmill PATH` installs a server whose writer is the Rust
  writer in `docrag`: no Python, uv or pip, the store created with `docrag init`, and `docrag.toml`
  with `writer`, `exporter` and `indexer` set to `"rust"` and `converter = "docmill"`. Service, permissions,
  `--check`, `IT-REQUEST.txt` and all-or-nothing upgrades are as for the Python writer. A bundle that carries a
  `docmill` beside `docrag` installs it as `bin/docmill`, and the glibc and Windows ones carry pdfium as the
  full bundles do (`install.sh --no-python` installs `libpdfium.so` too). Release CI smoke-tests each one (add, grep, search
  where the build has it, serve) and on Linux installs, serves, adds and upgrades it with every Python, pip and
  uv on `PATH` replaced by a stand-in that fails.
- **docmill in the bundles, converting as Docling.** The glibc and Windows `-no-python` bundles carry docmill,
  built from one pinned commit (`DOCMILL_COMMIT` in the release workflow) with Docling's own pipeline: the heron
  layout and TableFormer models as ONNX, and docling-parse, whose resources and licences (with docmill's crates and
  the C libraries it links) ship beside it in `docling-parse-resources/` and `DOCMILL_NOTICES.txt`. The models
  (about 360 MB to download, 390 MB unpacked) are exported in release CI from the original Hugging Face weights, checked against
  `docling-models.sums`, and published beside the bundles as `docrag-<ver>-docling-models.tar.gz`;
  `install.sh --no-python` downloads and verifies them (`DOCRAG_DOCLING_MODELS_URL` for an offline copy) and
  `--docmill` may be left out. Both exporters write docmill's documents with Docling's settings, so words docmill's
  OCR reads in a figure are no longer listed. The Rust exporter now also writes links, checkboxes, headings in
  table cells, chart tables, hidden sheets, link paths, table column alignment, and inline groups and heading
  children in lists as docling-core does. Measured end to end against Docling on the 0.5.0 corpus: HTML, DOCX,
  PPTX and XLSX all identical, PDF 299 of 301 (the two RP2040 and RP2350 datasheets differ, accepted). The models
  are exported without constant folding, so any x86-64 machine makes the same bytes. The static `linux-x86_64` bundle is
  unchanged: no docmill.
- **Every docrag-ingest command in docrag**, done by the Rust writer: `docrag add` (also `writer-add`), `init`,
  `clean-stages`, `index`, `onedrive` and `sharepoint` take the same arguments and answer with the same output and
  exit codes (hidden while experimental). With `ingest_command = ["docrag"]`, `docrag ingest` needs no Python. The
  Rust add publishes several files in groups of up to 500 with one journal and one manifest rewrite each, as the
  Python writer does, instead of one per document; the Rust OneDrive and SharePoint syncs do the same, one
  snapshot per run, starting over when another writer publishes meanwhile, as `docrag-ingest`'s syncs do.
  `converter = "docling"` (the default) converts with docmill in
  the Rust writer, which says so once on stderr; the manifest names docmill's schema as before. Failures read as
  docrag-ingest words them: a full disk names the store folder, operating system errors read `[Errno N] ...`, index
  scan warnings start with `docrag-ingest warning:`, and a caption server's broken JSON gives Python's
  `json.loads` error.
- **Fixed (Windows): concurrent adds to a new store could fail** with "Invalid destination ...\.claim.json (or
  .docrag-owner). Remove links and retry." On Windows, Python's `Path.resolve()` of a file or folder another
  writer is creating, replacing or deleting at that moment can answer in another form (a kept `\\?\` prefix,
  or `C:\$Extend\$Deleted\...` for a folder being removed), which was taken for a link. The writer no longer
  asks Windows for final paths: the containment check looks at each part with `lstat` and refuses links and
  `..`, and the store's roots are resolved by following links with `lstat`, as the Rust writer already did.
- **Search index in Rust, off by default.** With `indexer = "rust"`, `docrag index-build` refreshes the search
  index with no Python: it decides which indexes are stale, builds them, signs `meta.json` and publishes under
  the same locks as the Python writer. `meta.json` now records the builder (`"indexer"`), and a full
  `docrag index-build` or `docrag-ingest index` rebuilds every index the other builder made, so the two builders'
  vectors never mix within an index. An `add` refreshes only the version folders it touches (see Known limits).
  Chunks are identical; with the test `hash` model the vectors are too.
  `scripts/index_parity.py` compares the two builders on copies of a store.
- **Archive unpacking in Rust**, used by the Rust add. The hidden `docrag writer-unpack` unpacks `.zip`, `.tar.gz`
  and `.tar.zst` with the writer's limits and checks and lists the same members, warnings and errors as
  docrag-ingest (`tests/test_unpack_rust.py` compares them on hostile archives). Fixed in docrag-ingest: with
  current Python 3.13 the strict TAR header check never ran, so a damaged later header followed by zero blocks
  ended the archive early instead of failing; and on Python 3.11 a damaged LZMA member in a ZIP now gives the
  "Cannot unpack archive" message instead of a bare "Invalid data stream".
- **Publishing in Rust (add), off by default.** With `writer = "rust"`, `docrag ingest` and uploads run
  `docrag writer-add` instead of `docrag-ingest add`: same arguments, results and exit codes, and a store
  byte-identical to Python's (names, versions, latest, manifests, read-only originals, `--replace` archiving).
  docmill conversions only (`converter = "docling"` converts with docmill too). It unpacks archives, refreshes the
  search index of each touched version folder (in
  process with `indexer = "rust"`), and `docrag ingest --from-github` publishes through it in process.
  `docrag-ingest onedrive` and `sharepoint` keep the Python writer; their Rust ports are the hidden, experimental
  `docrag writer-sync-onedrive` and `writer-sync-sharepoint`.
  SIGTERM or Ctrl+C stops it as it stops Python: docmill is killed, a publication already begun finishes, and it
  exits 1 with "Add interrupted. Published N of M files." The Rust syncs and `--from-github` stop the same way at
  their next file and remove their temporary folders, and a signal during the final index refresh is reported.
- **The Rust writer adds PDFs whose figures carry text.** It reads the words a PDF prints inside each figure
  (`> [text in figure, from the PDF: …]`) as the Python writer does, with the same pdfium library: the one in the
  pypdfium2 wheel `uv.lock` pins (5.15.2, pdfium 159.0.8149.0), loaded at run time. The Windows and glibc bundles
  carry it beside `docrag` (`pdfium.dll`, `libpdfium.so`; `install.sh` installs it), and `DOCRAG_PDFIUM` names
  another copy. Stores are byte-identical to Python's, on test PDFs and on six real datasheets and reports with 363
  figures that carry text (measured with docmill). The static `linux-x86_64` bundle cannot load a library, so
  there a PDF that keeps a figure is still refused with a plain message.
- **The Rust exporter refuses what docling-core refuses**, with the same reason: a reference that does not
  resolve (a child, parent, caption, footnote or table cell), an inconsistent tree, a table over 1,000,000 cells
  or tables over 5,000,000 cells in all. Nesting deeper than 256 levels is refused instead of cut off. Before,
  such a document could be published empty or with a table missing.
- **The Rust writer checks docmill's output against docling-core's model** (`rust/src/export/schema.rs`, driven by
  docling-core's JSON schema in `rust/src/export/docling_core.json`): every item type's required fields, types,
  unknown fields, labels, patterns and bounds, and the checks docling-core makes in code (MIME types, table cell
  offsets, track times, key-value links, custom meta names, field items). Values pydantic converts (`"3"` or `3.0`
  for 3, `"yes"` for true) are converted the same way. A text item without `text`, for example, was published
  before; now both writers refuse it. `tests/test_export_rust.py` checks over 2,700 changed documents against
  `DoclingDocument.model_validate`.
- **Rust exporter parity fixes:** an item with no page location is left out of paged Markdown as Python leaves it
  out, and item `meta` (summary, description, keywords, topics, classification, molecule, custom fields) is
  written as docling-core writes it.
- **Rust writer fixes:** a text, Markdown or CSV file streams into the store instead of being read whole; only the
  last 64 KiB of docmill's error output is kept; and an image link inside inline code or a code block is left
  alone with Python's warning instead of refusing the file.
- **The Rust writer imports Markdown with its linked images** (folders, archives, `--from-github`) as Python
  does: the same links imported, figures renamed, Markdown rewritten, warnings, refusals and `--replace` rules,
  and the same figure files byte for byte. It decodes PNG, JPEG (baseline, progressive, arithmetic, lossless),
  GIF, BMP and WebP as Pillow does and writes Pillow's PNG with the same zlib (`tests/test_writer_images_rust.py`).
  Known limits: a damaged WebP whose bitstream libwebp still decodes can come out with different pixels, and a
  Python whose Pillow uses another zlib build (some Linux distributions' zlib-ng) writes different PNG bytes.
- **TAR metadata is bounded** in both writers: a GNU long name or PAX header over 1 MiB, more than 32 of them
  before one member, or global PAX data over 1 MiB in all is refused before it is read into memory.

### Known limits and upgrading

- **Upgrade every writer host together.** Stop docrag 0.4's `docrag-ingest` and any scheduled syncs on every
  host first. docrag 0.5 finishes 0.4's journals and stages, and the store stays byte-identical for the same
  converted documents.
- New conversions use docmill. Documents already in the store keep their Markdown and citations; reconverting
  one of the two differing PDFs (RP2040, RP2350 datasheets) can move its citations.
- docrag refuses, with a plain message, documents docling-core quietly rewrites as it reads them: a list item
  outside a list, picture or table `annotations`, and schema versions before 1.11. Report such a document and the
  message to the docrag maintainers.
- The exporter refuses item `meta` it does not write yet (`language`, `entities`, `tabular_chart`, `code`, more
  than one custom field, and meta inside lists, inline groups, table cells or on groups in paged Markdown).
- The MIME types the check accepts are Python 3.13's built-in table. Error reasons name the first failure only,
  where pydantic lists all of them.
- The static `linux-x86_64` bundle refuses a PDF that keeps a figure (it cannot load pdfium); use the glibc
  bundle. Install `libpdfium.so` (or `pdfium.dll`) with `docrag`: without it such PDFs are refused too, with a
  message saying where the library goes.
- An index docrag 0.4 built is rebuilt by docrag at the next full `docrag index` (an `add` rebuilds only the
  version folders it touches).
- PDF text in fonts the file does not embed is drawn with a font installed on the host when docmill renders pages
  for the layout model. Without one (minimal server images), that text is missing from the page image and layout
  can change, as it does in Docling on the same host. Install DejaVu Sans on writer hosts (docs/DEPLOYMENT.md).
- The syncs have no per-file timeout.
- Tested with the docmill the bundles carry (commit ec98d55, `docling` feature).

## 0.4.2

2026-12-15

Markdown output is unchanged from 0.4.0, so the 0.4.0 benchmark stands. The store format is unchanged too: `init`
writes the same markers as a first `add`.

- **A new server starts on an empty store.** `docrag-ingest init` creates an empty store (or confirms an
  existing one), with the same format and ownership markers the first `add` writes. The server still refuses a
  folder with no store, such as an unmounted share, and now says to run `docrag-ingest init` on the machine
  that writes the store.
- **`init` only makes new stores.** It refuses a folder that already holds other files (hidden ones included;
  on a new disk use a folder inside it, not its top level), a link to a missing folder, and a missing parent
  folder. It cannot tell an empty mount point from a new folder, so check that a share is mounted before
  running it.
- **`install.sh` creates the store on its first run only,** so the service starts before the first document. A
  later run never creates store folders or a store, because only the person at the machine can tell a store
  that was never made from one whose disk is not mounted. It exits 1 and prints the exact command to create
  it, for a first install that stopped early or a 0.4.1 install with no documents yet.
- **Search on a new store** says it has no documents yet, until the first one is added and indexed. It never
  answers with a silent empty result.
- **Known limits:** the 0.4.1 limits still apply, including the open `install.sh` upgrade edge cases. Also:
  - `init` in an unmarked folder that holds a hand-made `.claim.json` or `.ingest.lock` with unusual contents can
    replace those files (only under an injected disk error, for the lock). Run `init` on new, empty folders.
  - On a new server with search on and no documents, `/v1/search` answers HTTP 500 with "no documents yet", and a
    federated search with a new, empty member reports partial results.

## 0.4.1

2026-12-15

Markdown output, the store format and search are unchanged from 0.4.0, so the 0.4.0 benchmark stands.

- **`install.sh` in the Linux bundles** installs a server into a folder you own without root: the programs,
  the Python writer, the store, models, temporary files and an editable `start.sh` that the service runs.
  `--check` reports what is missing, and every step that needs root is written to `IT-REQUEST.txt`
  (at most installing Python, creating the folder, and enabling the service). Re-running it upgrades and keeps
  `start.sh`, `env.sh` and `docrag.toml`. See docs/DEPLOYMENT.md.
- **A docmill writer without Docling or torch.** `install.sh --docmill PATH` installs the writer's requirements
  except Docling, torch and torchvision (about 400 MB instead of 3 GB) and sets `converter = "docmill"`.
  Asking such a writer for a Docling conversion says plainly what to change. `docling-core`, which the writer
  imports directly, is now a declared dependency.
- **Upgrading with install.sh:** stop the service, any server started with `start.sh`, and any writer first;
  install.sh refuses while a program from the folder runs. Then run the new bundle's `install.sh` on the same
  folder. It reuses the first install's choices and keeps `start.sh`, `env.sh` and `docrag.toml`.
- **Upgrades are all or nothing.** The new reader, library and writer are staged, checked (checksums, and the
  writer must report the reader's version) and switched over together. A failure, Ctrl-C, hang-up or kill at
  any point leaves, or on the next run puts back, the whole previous version, before anything else is checked.
  The install record changes with the programs, and kept files are written whole. One install.sh runs per folder.
- **Folders and records:** it installs only into a new or empty folder, or one it made (never a copy), refuses
  folders it can't list, paths with spaces or quotes, and damaged records, and checks the record again under
  its lock. It refuses root and keeps files private (umask 027).
- **Root steps for IT** come in one request in `IT-REQUEST.txt`, including the system unit's text and, for a
  system service, a sudoers rule so you can start, stop and restart it (and so upgrade) yourself. `--check`
  exits 1 while anything is missing or left for IT (a firewall step alone doesn't count), including a user
  service manager, which `su` and `sudo -iu` don't start. A stopped first run prints the exact command to repeat.
- **The services:** upgrades go ahead only when systemd confirms the service is stopped, a failed user-service
  registration is reported, and another folder's `docrag.service` is never taken over. Mounts go in a systemd
  drop-in, which upgrades keep.
- **The writer wrapper and `start.sh`** run only from their own folder and need `env.sh`. The wrapper keeps a
  configuration and temporary folder passed to it (so `docrag --config … ingest` limits and timeout cleanup
  hold); `start.sh` always uses the folder's own settings. Uploads stay off unless `--allow-upload` is given.
- **docmill installs** are for evaluation, and `--docmill` may name a new path on upgrades.
- `docrag ingest` passes the writer the configuration it loaded, also one found in the working folder, so the
  writer's limits always match the reader's.
- `/v1/health` reports `"ingest": true` only when this account may run the writer. On Windows, an
  `ingest_command` named with its extension (`docrag-ingest.exe`) is now found on `PATH`.
- **Known limits in 0.4.1:**
  - `install.sh` is new: use it for fresh installs. Before upgrading a server with it, rehearse on a pilot host.
    A later patch will fix the upgrade edge cases still open: a retry after an interrupted upgrade whose
    recorded settings were edited by hand. (Still open in 0.4.2.)
  - An MCP `grep` over a very large number of matches builds every match before trimming the preview, so it can
    use a lot of memory (about 220 MiB for a million matches). Narrow the pattern or paths. (Since 0.4.0.)
  - `docrag ingest archive.zip --name notes.md` against a server stores the archive under that name instead of
    unpacking it, as it does locally. Only matters with uploads on, which is off by default. (Since 0.4.0.)

## 0.4.0

2026-12-14

Stop every 0.3.0 writer before upgrading. Never delete a live lock, even if an older
writer suggests it. Back up the store and upgrade both programs together. See
docs/STORE_FORMAT.md for the new format marker, category-specific originals,
persistent locks and recovery. Existing 0.3.0 stores remain readable.
Before writing, set `md_dir`, `raw_dir` and `archive_dir` in the selected local store
or pass `--md`, `--raw` and `--archive`. Point each path at its existing directory.
Rename sources that contain commas, colons or whitespace.

0.4.0 changes Markdown output. Figure links now use percent-encoded destinations in
angle brackets (`(<…>)`). PDFs can also include `> [text in figure, from the PDF: …]`
(or `read by OCR: …` for a scanned figure) lines after a figure. Update parsers and grep filters accordingly. The 0.4.0 benchmark
(BENCHMARK_REPORT.md) ran on a corpus converted with this release.

### Server plugins
- `templates/server-marketplace` (also in each bundle) is a fill-in-the-blanks Claude Code marketplace for one
  server: its name, URL, default scope, coverage table, version policy and when to use it. Installing it gives
  agents a skill and an MCP server for that server with no per-user config.

### Reading and importing at scale

- Use path arguments on grep, find, search, ls and sources. These replace the category,
  vendor, tool and source read flags. v0.3.0's `--subdir` is now a path argument.
  For example, `docrag grep -e Pitch -e Package /docs,notes::/internal` searches two trees.
  With `-e`, give every pattern its own `-e` and use positional arguments for paths. Find takes one positional query. A whole `*` matches
  one path segment. MCP and HTTP use a comma-separated `paths` string.
- Choose ingest categories with the global `categories` list. Feedback and internal keep
  their priorities. Read defaults use `paths` under `[paths]` or each `[[sources]]`.
  Missing defaults warn and are dropped, falling back to the whole store if necessary.
  A mistyped path shows available choices. Remote sources require an explicit remote type
  and URL. Mark a separate local write destination with `[paths]` `writer = true`.
- Results show scope, skipped supplemental sources and version selection. Use `--unscoped`
  to ignore defaults, `--with-supplemental` to include supplemental stores, or `name::/path`
  to select one. Search discovery includes supplemental indexes. Listings, find, grep and
  search default to latest versions. Broad searches over 50,000 documents show counts
  and a narrowing tip. Change `warn_unscoped_docs` or set it to zero to disable the note.
- Targeted manifest reads, an LRU cache, directory pruning, parallel grep and memory-mapped
  parallel search reduce work on large stores. Batch imports share publication and indexing work.
- Archive defaults rise to 1,000,000 entries and 64 GiB expanded per archive. Set
  `max_archive_files` and `max_unpacked_gb` to lower them. Ratio checks and a free-space
  preflight apply before extraction. HTTP upload errors no longer emit empty result lists.
  Streaming uploads, conversion deadlines and partial results help diagnose interrupted batches.
  `docrag serve --port 0` prints the port it actually bound.
  Recovery publishes a journalled document only if its staged Markdown and figures are the ones the plan recorded;
  a damaged stage, including a compressed one cut short, stays journalled for the operator, and so do documents whose
  manifest can't be written, until `docrag-ingest clean-stages` succeeds: the whole publication, including other
  versions' latest flags and a replaced document's checksum, stays journalled until every write has succeeded.
  Recovery never acts on a single "not found": a missing journal or manifest must be confirmed by a
  listing, and a document is committed only over exactly its staged figures. The same holds for batch
  snapshots (folders, archives, SharePoint), the version folders that latest flags are reset in, and the
  writer's check of the journal before it removes a stage, stage cleanup's check of a live writer's lock,
  `clean-stages`' final journal check and the SharePoint delta checkpoint.
- Code spans, HTML comments and autolinks are read left to right, first one wins: a `<!--` inside an inline
  code span, or a backtick inside an earlier comment, no longer hides a later image on its line; latest-only
  `ls` hides a superseded `x.MD_assets/` folder.
- Inline code spans end at thematic breaks (including spaced ones such as `- - -`) and setext underlines
  (including `--`), so a backtick above one can't hide an image below it. A thematic break is never a list
  item. A thematic break or code fence left of the list item's content column ends the list, and a fence at that
  column, or on the marker's own line (`10. ~~~`), is a fence inside the item (ordered markers use ASCII
  digits only, and a tab after a marker never crashes grep), so an indented example image after
  it stays code, as does one right after a closing code fence. grep stays linear on lines with many
  comments.
- A folder import or OneDrive sync stops with an error when a listed file can't be read, or a listed entry
  turns out to be a folder whose type couldn't be read, instead of skipping it. If installing originals or writing
  the journal fails (a full disk), the originals just installed are taken back, unless the journal was written
  and names them, so none is left without a row. An I/O error right after a document's rename keeps its
  figures in place for the replay; a plan rolled back before it removes its unused new original, once the journal no longer names it; the
  original is first listed in `md/.unused-originals.json`, so a crash in between doesn't leave it behind. A later document that would nest under a stored one
  (`a.md.zst/b.md` after `a.md`) is refused with a plain sentence. Two documents that would share a figure folder
  (`x.MD` and `x.MD.md`) are refused before anything is installed; a batch whose
  document names would nest (`a.md` beside `a.md.zst/b.md`) is refused before anything is created; a
  replaced original is removed from `raw/` only once confirmed gone, otherwise the journal keeps it.
- A change between plain and compressed Markdown removes the old copy before dropping its row; concurrent
  first adds to a new store recheck ownership under the owner lock instead of failing.
  Recovery drops a plan only when nothing of it can be in place (see STORE_FORMAT.md); a lost stage after
  publication began, or a rollback that itself fails, stays journalled for a restore from backup. `clean-stages` exits 1 while
  anything stays journalled.
- A client upload to a server that refuses the connection says nothing was uploaded, instead of
  "Upload outcome unknown". A header picture no longer takes a body figure's place.

### New sources and original files

- Import Markdown files with their linked images, and pull a GitHub repository or chosen subfolders with
  `docrag-ingest add --from-github OWNER/REPO [--ref R] [--path SUB ...]` (`github_base_url`,
  `github_token_env` for private repositories and Enterprise). The file count is checked before anything is
  downloaded, and sizes only for the files that will be imported.
  Imported figures are numbered by link position, so supplying a missing image later keeps every other number.
  A published imported figure never changes silently: changing one needs `--replace`, which first archives the
  old figures (restoring a deleted figure counts as a change), and an import missing some of a document's images
  is refused. Grep cites only a document's own figures outside code, picking the one nearest the match. Back up the whole store: imported
  figures can't be rebuilt from `raw/`. A Markdown file added on its own brings no images; add its folder instead.
- Grep page and figure citations: a stray backtick no longer hides later page markers and figures (code spans end at
  their paragraph or quote, as in CommonMark, and escaped backticks are text), and quoted, wrapped and empty image
  links, alt text with brackets, page-marker lines and `.MD` files cite the right figure or none. Reference-style
  images (`![alt][label]`) are left as they are, with a warning. Image syntax docrag doesn't parse (deeper bracket
  nesting, shortcut references, alt text across lines, and titles or `<…>` destinations that run onto the next
  line) never borrows a neighbouring figure's citation; inline code inside alt text or a title is text (even when the
  span wraps), as is a `]` in a link or autolink nested in alt text, and a heading,
  list item, blockquote or thematic break ends any image syntax left open. Figures equally near above and below a
  match name none, and so does a paragraph holding image syntax that isn't a complete one-line image. A code span closes at a backtick even after a backslash (`` `C:\` ``), as in CommonMark.
- PDF figures: a picture that spans two pages is placed once, on its first page, and no longer displaces the
  next picture, and a literal `<!-- image -->` in a document no longer takes a picture's place; a header picture (Docling's furniture layer) is listed under Figures on its own page.
- Markdown import follows CommonMark for escaped images (`\![…](…)`) and images inside autolinks or HTML comments:
  all are text, for the writer and for grep's citations.
- Imported Markdown images keep their title as searchable text in parentheses after the rewritten link.
  Documents already imported keep their old text until imported again.
- Warnings from an archive (such as a skipped link) no longer replace its documents' own warnings, and an input with
  no supported files says so.
- Agents can fetch an original file, or render one PDF page as a PNG, with `docrag original <doc> [--page N] --out FILE`
  (also on MCP and HTTP). This is off by default: grant it per category, vendor or tool with `allow_originals`.
- Grep hits in PDFs show their page number.
- Experimental converter choice: `converter = "docmill"` or `--converter docmill` uses the Rust docmill binary
  (`docmill_binary` or `DOCRAG_DOCMILL`). Docling stays the default.
  docmill is a separate project and docrag does not ship it.
  Operators must build or obtain the **full** binary from the docmill project.
  The docmill converter is experimental and unsupported for production in 0.4.0.
  docmill's own `docmill__*` metadata is dropped, and words its OCR reads inside a figure are listed under it.
- The benchmark adds plain tools on the original files, a held-out suite and a hard multi-step suite with
  planted contradictions (BENCHMARK_REPORT.md).

### Upgrade notes

- `docrag image` now prints two tab-separated columns per figure in local and remote mode.
  Cite the first column (store path) and open the second (local file).

- A hard kill, including a forced exit after a conversion timeout, can leave temporary
  `.stage-*` originals under `raw/`. A later add does not remove these files.
  These copies consume disk space proportional to the size of the interrupted batch.
  Stop all writers on every host and run `docrag-ingest clean-stages` with the same store configuration.

- An unmarked legacy store serves reads only. For the one-time ownership migration, stop writers,
  verify the separate Markdown, raw and archive roots, and run `docrag-ingest add` locally once
  with an unchanged original and its original metadata and relative name. Restart the server
  to enable uploads. See [deployment](docs/DEPLOYMENT.md#server).
- Set a non-empty `md_dir` for each local `[[sources]]` entry. Use versions without commas for new ingests.

- Create a new store with `docrag-ingest add` before starting `serve`. The server requires an existing store.
- Version folders preserve the original spelling as in 0.3.0. Filters and retries treat `1`, `V1` and `v1` as equivalent.
- `read` and `stat` exit with code 1 for missing paths and still print the remaining results.
- Use `--reconvert` to regenerate Markdown and figures for an unchanged original.

- Move global keys such as `allow_upload` and `search` above `[paths]`. Both programs
  accept the deprecated 0.3.0 placement with a warning. Remove duplicate settings.
- Relative store paths now resolve from the config folder. Check paths before upgrading.
- Rebuild older search indexes with `docrag-ingest index`. Signatures now include converted text, and index
  format 2 drops chunks that hold only page markers; the reader refuses format-1 indexes and says to rebuild.
- `docrag-ingest` supports Python 3.11 to 3.13 (CPU PyTorch has no 3.14 wheel yet).
- Replacement copies a shared 0.3.0 original into `archive/` and leaves it in `raw/` for
  other categories. Existing manifested device names such as `aux.md` remain readable
  where supported. Use portable names for new ingests.
- Store roots must be disjoint. Replacing unmanifested Markdown needs explicit consent
  and saves a read-only copy under `archive/.unmanifested/`.
- Ingest rejects incomplete conversions and path collisions, preserves read permissions
  and verifies archive copies before replacement.
- Batch uploads refresh each affected index once. If indexing fails after storage,
  the result includes a warning and a repair command.
- Federated reads, find, search and grep distinguish different conversions of the same original.
- Install the bundled wheel with constraints.txt. Linux x86-64 uses CPU PyTorch.
  The static Linux reader needs a search-capable remote server for semantic search.
- New `linux-x86_64-glibc` bundle with local semantic search, built on Rocky Linux 9 for glibc 2.34 or later.
  It ships Microsoft's ONNX Runtime 1.31.0 as `libonnxruntime.so.1`, to keep beside `docrag`.
  docs/DEPLOYMENT.md has a Rocky Linux 9 install.
- A remote client sends a folder that compresses past the writer's 1000:1 guard (a repetitive log) stored, as raw
  zstd blocks, so it ingests remotely as it does locally.
- ONNX Runtime's usage telemetry to Microsoft is turned off: both programs set `ORT_DISABLE_TELEMETRY=1` unless it is
  already set.
- Verify downloads against SHA256SUMS. BENCHMARK_REPORT.md has the v0.4.0 benchmark (n=3, Haiku and Sonnet).

## 0.3.0

This release split the Rust reader from the Python ingestion tool. It introduced
per-version manifests, replacement with archived originals, archive uploads and
a conversion queue. Readers gained federated queries, an MCP server and a Claude
Code plugin. The writer added OneDrive and SharePoint imports. Platform bundles
shipped under the MIT license.
