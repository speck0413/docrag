# AGENTS.md: rules for working on docrag

Read this before changing anything. It applies to people and coding agents alike. Background is in
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md), and the contract is [docs/STORE_FORMAT.md](docs/STORE_FORMAT.md).

## What docrag is
A documentation store for AI agents. Documents are converted to Markdown once, and agents then `grep` and `read`
them with citations back to the original page. They also get figures as PNGs, versions, and an optional semantic search.

## Architecture (one diagram: docs/architecture.png)
| part | owns | never |
|---|---|---|
| `docrag` (Rust, `rust/src/`) | every read: CLI, MCP (`docrag mcp`), HTTP server (`docrag serve`), federation of several stores, the query side of search; `docrag ingest` *hands files over*, and with `writer = "rust"` (0.5.0, experimental) publishes them itself (below) | writes `md/` (except timeout cleanup and the Rust writer below), `raw/`, `archive/` or the index |
| `docrag-ingest` (Python, `src/docrag_ingest/`) | the default writer: Docling conversion, originals, manifests, versions and latest, replace and archive, archive unpacking, search index, SharePoint/OneDrive | serves readers, or speaks HTTP or MCP |
| the store on disk | the contract, in `docs/STORE_FORMAT.md` | n/a |

- **Timeout cleanup exception.** After the timed-out writer exits, Rust may delete only the
  unpublished stage folder that the writer registered for that run under `md/`. The writer
  withdraws registration before journalling. Rust must never delete a pending publication.
- **The only link between the two programs** is the `docrag-ingest add` command line:
  - stdout `{"results":[...]}`.
  - Exit codes: 0 ok, 3 exists with different content, 1 error.
  - Rust never imports, embeds or links Python.
- **Writer-helper exception (0.5.0, opt-in).** The writer may run two `docrag` subcommands:
  - `exporter = "rust"`: `docrag export-md`, DoclingDocument JSON to Markdown and figures, written only into a
    private folder the writer names and then publishes. Byte-identical to the Python exporter
    (`scripts/export_parity.py`).
  - `indexer = "rust"`: `docrag index-build` refreshes `.docrag-index/` itself: freshness, build, signature and
    publication under the Python writer's lock files (`md/.ingest.lock`, `<folder>/.docrag-index.lock`).
    Chunks are identical; `meta.json` `indexer` records the builder, and the other builder rebuilds, so bge
    vectors from the two never mix.
- **Rust writer (0.5.0, experimental, opt-in).** With `writer = "rust"`, `docrag ingest`, uploads and the Rust
  syncs publish with `docrag writer-add` instead of `docrag-ingest add` (docmill conversions only). During 0.5.0
  either writer may write a store: both take the same lock files with the same lock kind, so they exclude each
  other, and each replays and finishes the other's journals (`.pending.json`, `.claim.json`) and stages. The store
  either writes is byte-identical (`tests/test_writer_publish_rust.py`, `tests/test_contract.py`). Python stays the
  default until the switch to one program (Roadmap).
- **Modes** are chosen by external config (`docrag.toml`), never by separate builds or code forks:
  - **standalone** (default): a local or shared store.
  - **client:** `mode = "remote"`.
  - **server:** `docrag serve`.
- **Features are switched in config and off by default:**
  - `allow_upload`, `search` and captions (`--caption-url`).
  - Limits: `max_upload_mb` (1024) and `max_conversions` (4).

## In scope
- Converting documentation to faithful, citable Markdown: PDF, DOCX, PPTX, XLSX, HTML, CSV, MD, TXT, plus
  `.zip`, `.tar.gz` and `.tar.zst` archives of them. Figures are saved as PNGs.
- Versions, latest per document, priorities (feedback 3 > internal 2 > other 1), and archiving replaced originals.
- Read tools for agents (CLI, MCP, HTTP) that give the same answers locally and remotely.
- Optional semantic search over the same Markdown.
- Pulling from SharePoint/OneDrive and importing GitHub repositories at a specific commit.
- Reading originals with `original` only for category/vendor/tool entries in `allow_originals` (empty by default).
- Experimental conversion with an operator-supplied docmill binary. Docling remains the default.
- Easy deployment: one download per platform, one config file.

## Out of scope (do not add)
- **Authentication, authorisation, TLS, users and roles.** Put a proxy or network rules in front of the server.
- **A database server.** The store is plain files on disk or a share.
- **Answer generation or an LLM inside docrag.** Agents do the reasoning; docrag gives them sources.
- **Editing documents in place.** Change the original and ingest it again. The one planned exception is the
  admin correction in the roadmap, which publishes a new version and never rewrites an existing one.
- **A web UI.**
- **Vision-language conversion by default.** granite-docling was evaluated and tabled; captions stay opt-in.

## Rules
1. **Format first.** A change to the layout or manifest starts in `docs/STORE_FORMAT.md`, then Python (writer),
   then Rust (reader), then a test in `tests/test_contract.py`.
2. **YAGNI.** Build only what a user asked for or a test needs. Leave no dead flags, compatibility shims or
   speculative options.
3. **Keep these the same on both sides:**
   - `INGEST_EXTS`, the archive suffixes and `clean_rel_name` (`store.py`/`store.rs`).
   - The search model and chunking (`search.py`/`search.rs`).
4. **Tests are hermetic.**
   - Each test makes its own temp store, binds `127.0.0.1` on free ports, and uses `DOCRAG_EMBED_MODEL=hash`.
   - Tests never read the user's config or the network.
   - Every behaviour change gets a test.
5. **Safety on write:**
   - Originals are byte-identical and read-only.
   - Publication runs under `md/.ingest.lock` with atomic renames. Keep persistent OS lock files and replay `.pending.json` before writing.
   - Archives reject `..` and absolute paths, and enforce configurable `max_unpacked_gb` (64 GiB) and
     `max_archive_files` (1,000,000 entries), plus compression ratio limits. Before extraction,
     check free staging space for declared expanded bytes plus 10% (at least 64 MiB extra).
6. **Errors are plain sentences** that say what to do next (for example "pass --replace to replace it").
7. **Versions move together:** `Cargo.toml`, `pyproject.toml`, `src/docrag_ingest/__init__.py`,
   `plugin/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`.
8. **Git:** never commit to `main` directly when a branch is in use. Never commit corpora (`corpus*/`) or results
   with secrets.

## How to grow it
| you want to… | do this |
|---|---|
| support a new input format | add the extension to both `INGEST_EXTS`, convert it in `ingest.py` (Docling first), add a case to `tests/test_ingest_units.py` |
| add a read command | implement it in `engine.rs` (local and federated), expose it in `main.rs`, `mcp.rs` and `server.rs`, and add a parity case to `tests/test_client.py` |
| add a config key | `engine.rs` `Config` (Rust) and/or `cli.py` (Python), document it in `docrag.toml` and `docs/DEPLOYMENT.md`, default it to off or safe |
| add a document source (another sync) | a module in `src/docrag_ingest/` that calls `ingest_path`, a subcommand in `cli.py`, and a fake-backed test |
| change the server API | `server.rs`, plus the client side in `main.rs`/`engine.rs`; keep local and remote answers identical |

## Build, test, release
```bash
uv sync --extra dev --extra search --extra captions && cargo build --release && uv run pytest tests -q
```
- **Releases:** push a tag `vX.Y.Z`. CI tests, then publishes one bundle per platform:
  - Contents: binary, Python wheel, docs, plugin, example config, license. Smoke-test extracted bundles and publish `SHA256SUMS`.
  - Linux (`.tar.zst` and `.tar.gz`) comes twice: `linux-x86_64`, a static MUSL build without the local ONNX
    search model, and `linux-x86_64-glibc`, built on Rocky Linux 9 with search and Microsoft's ONNX Runtime
    library beside the binary (glibc 2.34 or later).
  - Windows uses `.zip`. CI tests both Rust feature sets. Build before pytest so it exercises that binary.
- **Before a release, run the review council:** `scripts/council.py --base <last tag>`.
  - **Members:** three independent reviewers, all Claude Opus, on code, ops and release. Each works on its own
    snapshot of the working tree, and Claude Opus chairs.
  - **Severity by risk:** likelihood in real use times harm. Cases that need forced faults, injected errors or
    planted files are nits, never blockers.
  - **Output:** a merged `council/<time>/verdict.md` (gitignored).
  - **Rule:** don't tag a release that the verdict calls NOT READY for production.

## Roadmap (agreed direction, not yet built)
- **One program, converting with docmill:** merge back into a single `docrag` with no Python, using docmill
  (ours) for conversion. docmill replaces the earlier docling.rs plan: it is owned by us, so there is no
  outside-project stability wait. Config still picks standalone (default), client or server.
  - **Now:** `install.sh --docmill` runs the Python writer without Docling or torch.
  - **Gate for making docmill the default:** whole-corpus benchmark scores within 1% of Docling.
  - **Then:** port the writer (publication and recovery, Markdown export from DoclingDocument JSON, archives,
    index building, syncs) to Rust behind the same `docs/STORE_FORMAT.md`, with byte-identical Markdown so
    citations do not move.
  - The port keeps `docrag-ingest init`'s behaviour (`store.init_store`): claim only empty roots, recheck
    them under the `md/` lock, and never create missing parent folders.
- **Admin corrections (0.5.1, after the port):** an admin corrects a document's Markdown with a CLI command
  (`docrag correct`), published as a new version marked as a correction (who, when, why), keeping the original
  conversion and its page citations. A later new original warns that the previous version had corrections.
  Designed format-first in `docs/STORE_FORMAT.md`, Rust only. A browser editor comes later with the web UI.
- **Weak-spot context for agents (0.5.1, with corrections):** the writer keeps the converter's confidence per page
  and per element (Docling's confidence report: layout, OCR, parse and table scores and grade), plus known weak
  constructs (scanned pages, complex tables, formulas, charts). Read tools expose it (a `stat` field, a command
  listing low-confidence pages, and MCP guidance on what to double-check) without changing the Markdown, so an
  agent can help a user review those spots and an admin can correct them (`docrag correct`).
- Tabled for later: granite-docling v2 on extracted figures, and captions by default.
