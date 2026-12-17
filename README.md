# docrag

A documentation store for AI agents. Datasheets, specs, Office files and notes are converted to Markdown once.
After that, agents work with them the way they work with code: `grep`, `read`, figures as PNGs, and citations
back to the original page.

It comes as two programs:

| | language | does |
|---|---|---|
| `docrag` | Rust, one file (the Linux glibc build adds `libonnxruntime.so.1` beside it) | reads the store: CLI, MCP server, HTTP server |
| `docrag-ingest` | Python (Docling) | writes the store: converts documents, keeps originals and versions, builds the search index |

By default `docrag` never writes the store. Its `ingest` command hands each file to `docrag-ingest`, either on the
same machine or on the server. The two programs share only the on-disk format ([docs/STORE_FORMAT.md](docs/STORE_FORMAT.md))
and the command-line contract of `docrag-ingest add`.

During 0.5.0 `docrag` can also write the store itself, as an experiment: with `writer = "rust"` in `docrag.toml`,
`docrag ingest`, uploads and the syncs publish without Python (docmill conversions only). Either writer may write a
store: they take the same locks, so they exclude each other, and each finishes the other's interrupted work.
Try it on stores you can rebuild.

## Two ways to run it

**Standalone.** Everything runs on one computer, pointed at a store on a local disk or a network share.
- Readers need only `docrag`.
- Whoever adds documents also installs `docrag-ingest`.
- Access is whatever the folder permissions allow.

**Server.** `docrag serve` owns the store, and clients reach it over HTTP. They need no access to the share and no Python.
- Uploads (`docrag ingest` on a client) are converted by `docrag-ingest` on the server.
- The server accepts them only if its own config says `allow_upload = true`.
- There is no login and no TLS: run it behind your own proxy or network rules.

Both modes use the same `docrag.toml` ([example](docrag.toml)).

![who owns what](docs/architecture.png)

**Contributing / agents:** [AGENTS.md](AGENTS.md) · **License:** MIT

**Guides:** [user guide](docs/USER_GUIDE.md) · [deployment](docs/DEPLOYMENT.md) · [development](docs/DEVELOPMENT.md) · [store format](docs/STORE_FORMAT.md)

0.4.0 changes Markdown output. Figure links now use percent-encoded destinations in
angle brackets (`(<…>)`). PDFs can also include `> [text in figure, from the PDF: …]`
(or, in stores docmill wrote before 0.5.0, `read by OCR: …` for a scanned figure) lines after a figure. Update parsers and grep filters accordingly. The 0.4.0 benchmark
(BENCHMARK_REPORT.md) ran on a corpus converted with this release.

## Install

Download the bundle for your platform from the GitHub release. It contains the `docrag` binary, the
`docrag-ingest` wheel (in `python/`), the docs, the Claude Code plugin and an example config.
- **Linux with search** (`linux-x86_64-glibc`, `.tar.gz` or `.tar.zst`): for glibc 2.34 or later, such as Rocky,
  RHEL and Alma Linux 9, Ubuntu 22.04 and Debian 12. Keep `libonnxruntime.so.1` and `libpdfium.so` beside `docrag`.
  Both Linux bundles hold `install.sh`, which installs a server into a folder you own and lists the few root steps for IT; see
  [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#a-server-in-your-own-folder-with-the-fewest-root-steps-linux).
- **Linux, static** (`linux-x86_64`, `.tar.gz` or `.tar.zst`): runs on any distribution. It cannot run semantic search
  locally, but it can search through a docrag server.
- **Windows** (`.zip`).
- **Without Python** (each platform, `-no-python` in the name; experimental in 0.5.0): the same bundle minus
  the wheel, for a store written by the Rust writer in `docrag` with docmill. On Linux, `install.sh --no-python
  --docmill PATH` sets it up; see [deployment](docs/DEPLOYMENT.md#without-python-the-rust-writer-experimental).
  The steps below for machines that add documents are then not needed.

Download `SHA256SUMS` alongside the bundle. Before unpacking, run
`sha256sum --check --ignore-missing SHA256SUMS` on Linux and confirm the bundle says `OK`.
On Windows, run these PowerShell commands in the download folder, adjusting the filename for the release.

```powershell
$file = 'docrag-0.5.0-windows-x86_64.zip'
$hash = (Get-FileHash -Algorithm SHA256 $file -ErrorAction Stop).Hash
if ((Get-Content SHA256SUMS -ErrorAction Stop) -notcontains "$hash  $file") { throw 'Checksum mismatch' }
```

Put the binary on `PATH` so the Claude Code
plugin can launch `docrag`. On machines that add documents, follow these steps.

From the extracted bundle, run `python3 -m venv .venv` with Python 3.11 through 3.13 (for example `python3.13`, `python3.12` or `python3.11`).
Where the system Python is 3.14 or later, install 3.13 with `uv python install 3.13` and use that.
Activate it with `source .venv/bin/activate` on Linux or `.\.venv\Scripts\Activate.ps1` in PowerShell.

On Linux x86-64, install the pinned CPU packages first. Both steps use the bundled
constraints from `uv.lock`.

```bash
python -m pip install -c constraints.txt --extra-index-url https://download.pytorch.org/whl/cpu torch torchvision
python -m pip install -c constraints.txt python/*.whl
```

On Windows, run only the second command with the exact wheel filename.
For optional features, quote the exact wheel path with `[search]` or `[captions]` appended.

`docrag` and `docrag-ingest` use `--config`, then `DOCRAG_CONFIG`, then `./docrag.toml`. Put global keys above `[paths]`.
Relative store paths in the config resolve from its folder. Command-line paths resolve from the working directory.
For Linux GPU installation, see [deployment](docs/DEPLOYMENT.md#linux-gpu-installation).
The example config sets all three required write paths, with `raw/` and `archive/` next to `md/`. For upgrades see [store recovery](docs/STORE_FORMAT.md#before-upgrading-to-040).

From source:

```bash
# readers and agents: the docrag binary from the GitHub release for your platform, or
cargo install --path .
# whoever converts documents (and the server in server mode):
uv sync --locked --extra search       # activate .venv to put docrag-ingest on PATH
```

## Reading

```bash
docrag sources                                   # every category/vendor/tool/version
docrag ls docs/ti
docrag find "timing requirements" /docs/ti/tmp102         # by path, title or heading
docrag grep -e "0\.0625" -e "I2C address" -C 2         # regex, case-sensitive unless -i; latest versions only
docrag grep "UVLO" --all-versions /docs
docrag read docs/ti/tmp102/vA/datasheet.md.zst:120-180
docrag stat docs/ti/tmp102/vA/datasheet.md.zst      # hash, version, latest or not, other versions (original path if permitted)
docrag image docs/ti/tmp102/vA/datasheet_assets/fig_005.png
```

- Output is never truncated. `grep` starts with a match count; with several `-e` patterns, each pattern's
  results follow a `=== pattern ===` line.
- `image` prints two tab-separated columns. Cite the store path in the first and open the local PNG in the second.
- A hit near a figure ends with `[figure: <png> | <caption>]`. `<!-- page: N -->` markers give the page in the original.
- `feedback/` outranks `internal/`, which outranks vendor `docs/`. The `src` category holds source documentation at the same priority as `docs`.

Use the same paths on `grep`, `find`, `search`, `ls` and `sources`. Separate them by spaces
or commas (MCP takes one comma-separated `paths` string). Slashes at either end are optional.
Quote `'/*/ti/tps22916'` to match one category level. `/` and `.` use the default scope.
Use `paths = ["/docs", "/firmware"]` under `[paths]` or each source to set defaults.
Missing defaults warn and drop out. With none left, the whole source is included.
For typed paths such as `/docs,/internal`, docrag searches existing paths and warns about any missing ones. If none exist, the command fails.
Exact citations on `read`, `stat` and `image` bypass path defaults within selected stores.
Check the scope before drawing conclusions. Widen it with `--unscoped --with-supplemental`
or name a supplemental store directly, for example `docrag grep thermal notes::/internal`.

**Several stores at once.** List them as `[[sources]]`. Results are merged, and a document found in two places
at the same path with identical original and Markdown hashes is shown once by grep with both labels. Different conversions require a source-qualified read. Keep the `source::path` prefix when following a citation with `read`, `image` or `stat`. CLI and MCP results name unavailable servers. If no source answers, the command fails and MCP returns `isError`.

When one store needs recovery or returns HTTP 5xx, federated `grep`, `find`, `sources`,
`read` and `stat` keep results from healthy stores, name the failed source and exit 1.
MCP returns the partial results with `isError`. This includes stores selected with
`--with-supplemental`. Retry after recovery or narrow the query to a healthy source.

**MCP.** `docrag mcp` is a read-only stdio server with the same tools. It never offers ingest.
Help and MCP list `search` for a ready local index or any configured remote source,
including supplemental stores. They check remote availability only when you run a search. Figures come back as images.
- Claude Code: `/plugin marketplace add speck0413/docrag` then `/plugin install docrag@docrag-marketplace`.
- The plugin bundles the skill in [plugin/skills/docrag](plugin/skills/docrag/SKILL.md). Point `DOCRAG_CONFIG` at your `docrag.toml`.
- For a team server, fill in [templates/server-marketplace](templates/server-marketplace/README.md) instead: a
  marketplace whose plugin names the server, says when to use it and which categories, tools and versions it
  holds, and connects to its host and port with no per-user config.

## Adding documents

```bash
docrag-ingest init --md /mnt/share/md --raw /mnt/share/raw --archive /mnt/share/archive   # a new, empty store (/mnt/share must exist): a server starts on it
docrag ingest datasheet.pdf specs/ --vendor ti --tool tmp102 --version A          # needs allow_upload = true
docrag-ingest add datasheet.pdf --md /mnt/share/md --raw /mnt/share/raw --archive /mnt/share/archive --vendor ti --tool tmp102 --version A   # same, directly
docrag ingest bundle.zip --category internal --vendor acme --tool widget --version 2026-12                      # a zip is ingested like a folder
```

- **Originals:** kept byte for byte and read-only under `raw/`. A folder keeps its subfolders. Supported: PDF, DOCX, PPTX, XLSX, HTML, CSV, Markdown, text, and `.zip`, `.tar.gz` and `.tar.zst` archives of these. Remote folders use one `.tar.zst` for ordinary files and separate uploads for archives.
- **Remote size limit:** 1 GB per file or archive by default (`max_upload_mb`). The server answers 413 above it.
- **Server queue:** at most 4 conversions run at once (`max_conversions`). Up to 16 more wait. Retry HTTP 503 later.
- **Unchanged files:** retries check the original name and bytes, repair missing Markdown and linked figures,
  and refresh stale indexes when enabled. Use `--reconvert` on `docrag ingest` or `docrag-ingest add`
  to regenerate intact output. A change of format still requires `--replace` to replace an existing document.
  For Markdown with linked images, reimport the original folder or archive with its images.
  To repair a standalone document from a folder, use the writer's `--name` option to preserve its original relative path,
  for example `docrag-ingest add /backup/manual.pdf --name specs/manual.pdf --vendor ti --tool tmp102 --version A`.
- **Changed files:** different content under an existing version stops with exit code 3.
  - `--replace` replaces it and archives the old original. Shared 0.3.0 originals also remain in `raw/`.
  - On a terminal you are asked instead.
- **Versions:** `--version A` creates `vA`. Version filters ignore case and an optional `v` prefix. A new version becomes the latest *for that document only*. `--not-latest` adds an older version.
- **Writer-only options:** `docrag-ingest add`, `onedrive` and `sharepoint` accept `--ocr` and paired caption options. `--caption-url/--caption-model` (use the captions extra) add machine captions to figures from a local OpenAI-compatible vision model. They are marked unverified, and the skill tells agents to read the PNG.
- **SharePoint** (on the machine holding the store):
  - `docrag-ingest onedrive ./synced --vendor acme --tool widget` ingests files that changed more than 10 minutes ago.
  - `docrag-ingest sharepoint URL --tenant-id TENANT --client-id CLIENT --vendor acme --tool widget` pulls through Microsoft Graph with a device-code sign-in. It backfills version history and tracks folder changes. Scheduled runs reuse a private refresh token. See [Entra registration and revocation](docs/DEPLOYMENT.md#sharepoint-and-onedrive-optional-on-the-machine-holding-the-store).

### PDF conversion

Docling's standard pipeline: a layout model plus TableFormer in accurate mode, about 2 seconds per page on CPU.
- `--ocr` handles scanned PDFs.
- Each page gets a `<!-- page: N -->` marker.
- Figures of at least 96×96 px are saved as PNGs where they appear. Searchable PDF labels can lose spatial relationships. Always check the PNG. Table rows are preserved as exported.
- Office and HTML files go through Docling's own parsers.

Vision-language models (granite-docling) were evaluated and set aside for now. On CPU they are 25–75× slower, and
they turn sub-bullets into minus signs. Using them for the extracted figures is a possible future step.

## Semantic search (optional)

Set `search = true` and install the wheel with the search extra.
- `docrag-ingest index` builds the index. Ingest keeps it current from then on.
- `docrag search "how do I wake it from shutdown"` finds passages by meaning.
- Python embeds the documents and Rust embeds the query, using the same model files (bge-small-en-v1.5, ONNX).
- With `search = false`, standalone search prints an enablement hint and MCP omits local search.
  A remote client can still search if its server offers a ready index.

## Tests

```bash
uv sync --extra dev --extra search --extra captions && cargo build --release && uv run pytest tests
```

The suite is hermetic:
- Every test builds its own store in a temp folder.
- Servers bind 127.0.0.1 on free ports.
- Search uses an offline test embedder.
- Nothing reads your config or the network.

What it covers:
- The store contract (Python writes, Rust reads).
- Local and server answers being identical.
- The hand-off in both modes, federation and MCP.
- SharePoint logic, concurrency, and the benchmark grader.
- Docling conversion for DOCX, PPTX, XLSX and HTML, CSV text handling, and ZIP, tar.gz and `.tar.zst` archives.
- A separate production-PDF CI job runs `tests/production_pdf.py` with the layout and TableFormer models before packaging.

A generated PDF exercises Docling’s native PDF pipeline without downloading layout or OCR models.

`scripts/run_v2_3arm_bench.py` compares answers with no tools, with plain file tools, and with docrag only. Every arm
runs `claude -p --strict-mcp-config` (with `--bare` when `ANTHROPIC_API_KEY` is set), and `scripts/grader.py` grades
them deterministically.

[BENCHMARK_REPORT.md](BENCHMARK_REPORT.md) has the v0.4.0 results: three suites, Haiku and Sonnet, 3 runs each.
Scores are facts answered right and cited; the comparison is plain file tools on an uncompressed Markdown copy.

| Suite | Haiku | Sonnet |
|---|---|---|
| Main (13 questions) | docrag 89% against 87% | 94% against 93% |
| Held-out (6 questions) | 100% against 100% | 100% against 100% |
| Hard (2 multi-step questions, 6 planted contradictions) | 96% against 87% | 96% against 89% |

docrag cost less per question than plain file tools in every suite. Its lead on the hard questions comes from finding documents the
question doesn't name, and from surfacing contradictions between them. The suites are small. Plain tools can't
read a default (compressed) store at all.
