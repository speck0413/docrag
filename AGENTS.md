# AGENTS.md: rules for working on docrag

Read this before changing anything. It applies to people and coding agents alike. Background is in
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md), and the contract is [docs/STORE_FORMAT.md](docs/STORE_FORMAT.md).

## What docrag is
A documentation store for AI agents. Documents are converted to Markdown once, and agents then `grep` and `read`
them with citations back to the original page. They also get figures as PNGs, versions, and an optional semantic search.

## Architecture (one diagram: docs/architecture.png)
| part | owns | never |
|---|---|---|
| `docrag` (Rust, `rust/src/`) | every read: CLI, MCP (`docrag mcp`), HTTP server (`docrag serve`), federation of several stores, the query side of search; `docrag ingest` only *hands files over* | writes `md/` (except timeout cleanup below), `raw/`, `archive/` or the index |
| `docrag-ingest` (Python, `src/docrag_ingest/`) | every write: Docling conversion, originals, manifests, versions and latest, replace and archive, archive unpacking, search index, SharePoint/OneDrive | serves readers, or speaks HTTP or MCP |
| the store on disk | the contract, in `docs/STORE_FORMAT.md` | n/a |

- **Timeout cleanup exception.** After the timed-out writer exits, Rust may delete only the
  unpublished stage folder that the writer registered for that run under `md/`. The writer
  withdraws registration before journalling. Rust must never delete a pending publication.
- **The only link between the two programs** is the `docrag-ingest add` command line:
  - stdout `{"results":[...]}`.
  - Exit codes: 0 ok, 3 exists with different content, 1 error.
  - Rust never imports, embeds or links Python.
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
- **Editing documents in the store.** Change the original and ingest it again.
- **A web UI, for now.** A read-only citation viewer is a long-term roadmap item; nothing else is planned.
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
uv sync --extra dev --extra search && cargo build --release && uv run pytest tests -q
```
- **Releases:** push a tag `vX.Y.Z`. CI tests, then publishes one bundle per platform:
  - Contents: binary, Python wheel, docs, plugin, example config, license. Smoke-test extracted bundles and publish `SHA256SUMS`.
  - Linux (`.tar.zst` and `.tar.gz`) comes twice: `linux-x86_64`, a static MUSL build without the local ONNX
    search model, and `linux-x86_64-glibc`, built on Rocky Linux 9 with search and Microsoft's ONNX Runtime
    library beside the binary (glibc 2.34 or later).
  - Windows uses `.zip`. CI tests both Rust feature sets. Build before pytest so it exercises that binary.
- **Before a release, run the review council:** `scripts/council.py --base <last tag>`.
  - **Members:** four independent reviewers, Claude on code, ops and release, plus GPT-6.3-Astra in Codex. Each works on its own snapshot of the working tree.
  - **Output:** a merged `council/<time>/verdict.md` (gitignored).
  - **Rule:** don't tag a release that the verdict calls NOT READY for production.

## Roadmap (agreed direction, not yet built)
- **Current work: one program, converting with docmill (0.5.0).** Merge back into a single `docrag` with no Python, using docmill
  (ours) for conversion. docmill replaces the earlier docling.rs plan: it is owned by us, so there is no
  outside-project stability wait. Config still picks standalone (default), client or server.
  - **Clients are already Rust only** (0.4.x): `mode = "remote"` reads, MCP and `docrag ingest` uploads
    use the single `docrag` binary on Linux and Windows, with no Python. Python runs only where the store
    is written (the server or a standalone store).
  - **Now:** `install.sh --docmill` runs the Python writer without Docling or torch.
  - **Gate for making docmill the default:** whole-corpus benchmark scores within 1% of Docling.
  - **Then:** port the writer (publication and recovery, Markdown export from DoclingDocument JSON, archives,
    index building, syncs) to Rust behind the same `docs/STORE_FORMAT.md`, with byte-identical Markdown so
    citations do not move.
- **Long term, after the Rust migration: retrieval quality and citations** (agreed 2026-12-15, from a survey
  of 2025-2026 retrieval designs). Roughly in this order; each change is judged by the evaluation set:
  1. **An in-house evaluation set:** 100-300 real questions over mixed technical data and prose, with the
     expected document and page. No public benchmark covers this kind of corpus.
  2. **Citations that carry the quote** (and the figure number for a figure), not only the page.
  3. **An `outline` read command:** headings and figures with pages per document, built at ingest.
  4. **Agent-friendly results:** default caps and paging on grep, a concise mode, replies under 25k tokens.
  5. **Positions beside the Markdown:** page boxes for figures and blocks, written by the writer (docmill
     natively). A format change, so it starts in `docs/STORE_FORMAT.md`.
  6. **A content class per document** (reference data or prose), from measurements such as table share and
     identifier density, not from an LLM. It shapes chunking first, and search weighting if the evaluation
     shows a gain.
  7. **Keyword (BM25) search beside semantic search,** only if the evaluation shows a gain.
  8. **Opt-in, each measured first:** OCR for bitmap-only diagrams, a stronger small embedding model, a CPU
     reranker.
  9. **A read-only citation viewer in `docrag serve`:** a citation opens the original with the quote (or the
     figure's box) highlighted. PDF first, then Office files through a PDF copy made at ingest, then
     spreadsheets as a highlighted cell range. Permissive licences only (no AGPL viewers). It needs
     decisions on serving originals (`allow_originals`) and archived versions.
  - **Not planned:** LLM-built knowledge graphs (GraphRAG and the like), LLM-written summaries, page-image
    retrieval by default, and whole documents stuffed into context. None handles document versions, and
    each needs an LLM or a GPU inside docrag.
- Tabled for later: granite-docling v2 on extracted figures, and captions by default.
