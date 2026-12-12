# docrag

A documentation store for AI agents. Datasheets, specs, Office files and notes are converted to Markdown once.
After that, agents work with them the way they work with code: `grep`, `read`, figures as PNGs, and citations
back to the original page.

It comes as two programs:

| | language | does |
|---|---|---|
| `docrag` | Rust, one file, no dependencies | reads the store: CLI, MCP server, HTTP server |
| `docrag-ingest` | Python (Docling) | writes the store: converts documents, keeps originals and versions, builds the search index |

`docrag` never writes the store. Its `ingest` command hands each file to `docrag-ingest`, either on the same
machine or on the server. The two programs share only the on-disk format ([docs/STORE_FORMAT.md](docs/STORE_FORMAT.md))
and the command-line contract of `docrag-ingest add`.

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

## Install

Download the bundle for your platform from the GitHub release. It contains the `docrag` binary, the
`docrag-ingest` wheel (in `python/`), the docs, the Claude Code plugin and an example config.
- **Linux** (`.tar.zst`, or `.tar.gz`): a static build that runs on any distribution. Local semantic search isn't included;
  search through a docrag server still works.
- **Windows** (`.zip`).

From source:

```bash
# readers and agents: the docrag binary from the GitHub release for your platform, or
cargo install --path .
# whoever converts documents (and the server in server mode):
pip install docrag-ingest            # add [search] for semantic search
```

## Reading

```bash
docrag sources                                   # every category/vendor/tool/version
docrag ls docs/ti
docrag find tmp102 "timing requirements"         # by path, title or heading
docrag grep "0\.0625" "I2C address" -C 2         # regex, case-sensitive unless -i; latest versions only
docrag grep "UVLO" -V 1.0 -V 2.0                 # or --all-versions; also --vendor --tool --subdir -l -c
docrag read docs/ti/tmp102/vA/tmp102.md.zst:120-180 other.md.zst:42
docrag stat docs/ti/tmp102/vA/tmp102.md.zst      # original file, hash, version, latest or not, other versions
docrag image docs/ti/tmp102/vA/tmp102_assets/fig_005.png
```

- Output is never truncated. `grep` starts with a match count.
- A hit near a figure ends with `[figure: <png> | <caption>]`. `<!-- page: N -->` markers give the page in the original.
- `feedback/` outranks `internal/`, which outranks vendor `docs/`.

**Several stores at once.** List them as `[[sources]]`. Results are merged, and a document found in two places
(same original hash) is shown once with both labels. An unreachable server prints a warning and the others still answer.

**MCP.** `docrag mcp` is a read-only stdio server with the same tools. It adds `search` only when search is on,
and it never offers ingest. Figures come back as images.
- Claude Code: `/plugin install docrag --marketplace speck0413/docrag`.
- The plugin bundles the skill in [plugin/skills/docrag](plugin/skills/docrag/SKILL.md). Point `DOCRAG_CONFIG` at your `docrag.toml`.

## Adding documents

```bash
docrag ingest datasheet.pdf specs/ --vendor ti --tool tmp102 --version A          # needs allow_upload = true
docrag-ingest add datasheet.pdf --md /mnt/share/md --vendor ti --tool tmp102 --version A   # same, directly
docrag ingest bundle.zip --category internal --version 2026-12                      # a zip is ingested like a folder
```

- **Originals:** kept byte for byte and read-only under `raw/`. A folder keeps its subfolders. Supported: PDF, DOCX, PPTX, XLSX, HTML, CSV, Markdown, text, and `.zip`, `.tar.gz` and `.tar.zst` archives of these. A folder sent to a server is packed into one `.tar.zst` first.
- **Size limit:** 1 GB per file or archive by default (`max_upload_mb`). The server answers 413 above it.
- **Server queue:** at most 4 conversions run at once (`max_conversions`). Further uploads wait their turn.
- **Unchanged files:** ingesting the same file again does nothing.
- **Changed files:** different content under an existing version stops with exit code 3.
  - `--replace` replaces it and moves the old original to `archive/`.
  - On a terminal you are asked instead.
- **Versions:** a new version becomes the latest *for that document only*. `--not-latest` adds an older version.
- **Captions (off by default):** `--caption-url/--caption-model` (install `docrag-ingest[captions]`) add machine captions to figures from a local OpenAI-compatible vision model. They are marked unverified, and the skill tells agents to read the PNG.
- **SharePoint** (on the machine holding the store):
  - `docrag-ingest onedrive <synced folder>` ingests files that changed more than 10 minutes ago.
  - `docrag-ingest sharepoint <url> --tenant-id .. --client-id ..` pulls through Microsoft Graph with a device-code sign-in. It backfills version history, and later runs only see changes.

### PDF conversion

Docling's standard pipeline: a layout model plus TableFormer in accurate mode, about 2 seconds per page on CPU.
- `--ocr` handles scanned PDFs.
- Each page gets a `<!-- page: N -->` marker.
- Figures of at least 96×96 px are saved as PNGs where they appear.
- Office and HTML files go through Docling's own parsers.

Vision-language models (granite-docling) were evaluated and set aside for now. On CPU they are 25–75× slower, and
they turn sub-bullets into minus signs. Using them for the extracted figures is a possible future step.

## Semantic search (optional)

Set `search = true` and install `docrag-ingest[search]`.
- `docrag-ingest index` builds the index. Ingest keeps it current from then on.
- `docrag search "how do I wake it from shutdown"` finds passages by meaning.
- Python embeds the documents and Rust embeds the query, using the same model files (bge-small-en-v1.5, ONNX).
- With `search = false` the command and the MCP tool don't exist, even if an index is on disk.

## Tests

```bash
uv sync --extra dev && cargo build --release && uv run pytest tests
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
- SharePoint logic, concurrency, a real Docling DOCX conversion, and the benchmark grader.

The slow PDF test runs with `DOCRAG_TEST_PDF=1`.

`scripts/run_v2_3arm_bench.py` compares answers with no tools, with plain file tools, and with docrag only. Every arm
runs `claude --bare --strict-mcp-config`, and `scripts/grader.py` grades them deterministically.
[BENCHMARK_REPORT.md](BENCHMARK_REPORT.md) holds results from earlier versions.
