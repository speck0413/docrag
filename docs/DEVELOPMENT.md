# Developing docrag

![who owns what](architecture.png)

## Layout
| path | what |
|---|---|
| `rust/src/` | `docrag`, the one program. Reading: `store.rs` (manifests and files), `engine.rs` (config, federation, commands), `search.rs` (query side), `server.rs` (HTTP), `mcp.rs`, `main.rs` (CLI). Writing: `writer/` (`docrag add`, `init`, `clean-stages`: conversion through docmill, publication, journals, archives), `export/` (DoclingDocument JSON to Markdown and figures), `indexer.rs` (`docrag index`), `sync/` (SharePoint, OneDrive, GitHub), `handoff.rs` (`docrag ingest` and uploads run `docrag add`) |
| `docs/STORE_FORMAT.md` | the contract between writing and reading. Change it first |
| `tests/` | hermetic pytest suite that drives `docrag`; `tests/goldens/` holds docrag 0.4's answers |
| `plugin/` | Claude Code plugin: the skill and MCP config |
| `scripts/` | benchmark runner, grader, eval fixtures, `record_goldens.py` |

## Rules
- `docrag ingest` and server uploads run this program's own `docrag add` as a child:
  - stdout `{"results":[...]}`.
  - Exit codes: 0 ok, 3 exists with different content, 1 error.
- Keep `INGEST_EXTS` and `clean_rel_name` in one place (`store.rs`) for writing and reading.
- Search vectors must match. Index building and queries load `Qdrant/bge-small-en-v1.5-onnx-Q`, and tests use
  `DOCRAG_EMBED_MODEL=hash`.
- Writes happen under `md/.ingest.lock`. Conversion runs outside the lock in a staging folder and is swapped in.
- Stores stay byte-identical with docrag 0.4's, so citations do not move. The goldens in `tests/goldens/` hold
  the 0.4 Python writer's answers; `scripts/record_goldens.py` records them again from docrag 0.4's source.

## Reader errors

`POST /v1/grep` returns `matches` and a list of `warnings`. A readable file counts
even when it contains no match. If every eligible file fails, the server returns
500 with the repair diagnostics. Invalid patterns return 400. CLI and MCP include
warnings with the results. A pending publication blocks reads until the writer
finishes or recovers. See [store recovery](STORE_FORMAT.md#upgrade-from-030-and-recovery).

## Build and test
```bash
cargo build --release
uv sync                 # the tests' Python only; docrag needs none
uv run pytest tests -q
```
Tests never touch your config or the network:
- Each test gets its own store, ports and temp dir.
- When adding a feature, add a test to the matching file:
  - `test_contract*.py`: store format.
  - `test_handoff.py`: ingest in both modes.
  - `test_client.py`: local and remote parity, plus MCP.
  - `test_writer_*_rust.py`, `test_export_rust.py`, `test_index_rust.py`: writing, export and indexing, checked
    against the goldens where docrag 0.4 answered.
- Tests convert with a stand-in docmill. A test whose answer docrag 0.4 gave uses the `golden` fixture.

Many checks in `tests/test_release*.py` verify wording or configuration. Passing
them alone gives no evidence that a packaged binary runs. Check the extracted
bundle smoke tests on each platform before release.

## Benchmark

### Benchmark data
The stores and results are not in the repository: the vendors' files aren't ours to redistribute, and results
quote them. `scripts/bench_data.py` keeps them reproducible:
```bash
# after a benchmark run: pack both stores (originals, Markdown, figures, manifests) and the results
uv run python scripts/bench_data.py snapshot ~/bench-snapshots --hard /elsewhere/v4_hard
# on any machine: unpack a snapshot (checked against SHA256SUMS and every original's hash) ...
uv run python scripts/bench_data.py fetch /elsewhere/bench-data --from ~/bench-snapshots/docrag-bench-data-<date>.tar.zst
# ... or download the public originals listed in eval/corpus_sources.json instead (stops if a vendor revised one)
uv run python scripts/bench_data.py fetch /elsewhere/bench-data --download
# restore the main and hard stores (from a snapshot: exact, in seconds; from downloads: reconverted, about an
# hour), their plain and originals copies, and print the BENCH_* settings
uv run python scripts/bench_data.py build /elsewhere/bench-data /elsewhere/bench-stores
# put a snapshot's result files back into eval/ (for BENCH_REGRADE or the report)
uv run python scripts/bench_data.py restore-results ~/bench-snapshots/docrag-bench-data-<date>.tar.zst
```
- A snapshot restores the benchmarked stores byte for byte. With `--download`, the stores are reconverted by
  `docrag` with docmill (set `DOCRAG_DOCMILL` or put docmill on `PATH`) and the ACME fixtures come from their
  generators, so they are close, not identical.
- The scripts find docrag with `--docrag`, else `DOCRAG_BIN`, else the checkout's `target/release/docrag`.
- Keep snapshots private (they hold the vendors' files), with their `SHA256SUMS` line. Take a new one after
  every published run, and before deleting a store.

### Running it
```bash
# the v0.4.0 run, all four arms: no tools; plain tools on the original files; plain tools on an uncompressed copy
# of the Markdown; docrag serving the store itself (BENCH_STORE_MD, default corpus_v4/md)
python3 scripts/make_originals_copy.py corpus_v4 /elsewhere/v4_originals
BENCH_MD=/elsewhere/v4_plain BENCH_ORIGINALS=/elsewhere/v4_originals BENCH_ARMS=control,originals,native,docrag_mcp \
  BENCH_REPEATS=3 BENCH_OUT=eval/benchmark_v0.4.json uv run python scripts/run_v2_3arm_bench.py
```
- The originals arm sees what an agent without docrag would: PDFs (Claude's Read renders their pages), Office files
  it can't open, HTML and Markdown. It is asked to cite PDFs by page. A page citation verifies when that page's
  text (`pdftotext`, which must be installed) holds the value, or, for a figure-only value, when it is the page
  the drawing is on (from the store's `fig_N (p.M)` links). Office files are checked against their converted text.
- `BENCH_ARMS=docrag_cli` drives the `docrag` CLI through Bash instead of MCP. It runs in `dontAsk` permission
  mode, with only `Bash(docrag:*)` and Read allowed, against the same `docrag serve`. An unknown arm name is
  refused. Each result records the run's token `usage`.
- Without `ANTHROPIC_API_KEY` it runs without `--bare` and marks the results as not hermetic.
- Other knobs: `BENCH_MODELS`, `BENCH_QIDS` (question ids), `BENCH_DOCRAG` (binary), `BENCH_CODE_TREE` (recorded), `BENCH_SUITE` (a suite whose figure names match another converter's store).
- **Three suites:**
  - `eval/v2_benchmark_suite.json` (main).
  - `eval/heldout_suite.json` (held-out: never tune against its results).
  - `eval/hard_suite.json` (two multi-step questions in a junior engineer's words, with planted contradictions).
- **The hard suite** needs its own store:
  1. `cp -a corpus_v4 /elsewhere/v4_hard`.
  2. `uv run python scripts/setup_hard_fixtures.py /elsewhere/v4_hard` (needs `docrag` and docmill), which generates and ingests the fictional
     project's DOCX, XLSX, PPTX, PDF, CSV and notes. Rebuild from a fresh copy: the PDF isn't byte-reproducible.
  3. Make its plain and originals copies the same way as for the main store.
  4. Run with `BENCH_SUITE=eval/hard_suite.json BENCH_STORE_MD=/elsewhere/v4_hard/md`.

  Facts marked `"judgement": true` (verdicts such as "do these documents agree?") are graded on their value alone.
- `BENCH_MD=corpus_v4/md BENCH_RAW=corpus_v4/raw uv run python scripts/setup_v2_eval_fixtures.py` adds the
  private fixtures with `docrag` and docmill. One of them reuses the TMP102 datasheet's Figure 5: set `BENCH_TMP102_FIG` to that
  `fig_005.png` if it isn't at `corpus/md/docs/ti/tmp102/latest/tmp102_assets/`.
- Results stream to `<BENCH_OUT>.<time>.partial.jsonl` (git-ignored) while the run goes, so an interrupted run
  keeps what it finished; the file is removed once the full result is written.
- The native arm reads an uncompressed copy of the store (`zstd -d --rm` every `.zst` file, not only `.md.zst`: B3 reads a compressed CSV), and that copy must live
  outside the repository: the runner refuses otherwise, so the arm can't stumble on the answer key in `eval/`.
- Each result records `code_tree` (the git tree of the working copy, untracked files included, without
  `eval/benchmark_*.json`, or `BENCH_CODE_TREE`; benchmark from a clean checkout so it matches a commit) and the model IDs used, so a result names the code it measured.
- A run that fails to execute (timeout, error, no JSON) is marked `"failed": true`, left out of the summary table
  and counted in its own column; the runner warns and exits 1. Rerun those questions with `BENCH_QIDS` before publishing.
- The table's score is facts answered right and cited, as a % of all facts asked, with the count in brackets. The
  main suite asks 50 facts in 13 questions: 46 need a citation, and 4 are correct only as "not documented". Cost is
  per question.
- Results record the `docrag` binary's SHA-256 (`docrag_sha256`). To grade saved answers again after a grader change:
  `BENCH_REGRADE=eval/benchmark_v0.4.json` with the same `BENCH_MD`, `BENCH_ORIGINALS` and `BENCH_ARMS` as the run.
  A regrade records the SHA-256 of every file the answers cited (`corpus_sha256`) and refuses a later regrade
  against copies whose cited files differ, so a wrong corpus can't overwrite the scores.
- Results are written up in `BENCHMARK_REPORT.md`.

## Review council
```bash
scripts/council.py --base v0.3.0                      # production readiness, with special attention to changes since v0.3.0
scripts/council.py --members code,astra --question "Is the archive code safe?"
```
- **Needs:** `claude` and `codex` on PATH.
- **Members:**
  - `code`, Claude: correctness and safety.
  - `ops`, Claude: deploys from the docs alone.
  - `release`, Claude: release hygiene and evidence.
  - `astra`, Codex with `gpt-6.3-astra`: a full review.
- **How it runs:** each member works on a private git worktree of the current working tree, uncommitted changes included. Members may build and test there, but never touch your checkout.
- **Output:** reports and the chair's merged `verdict.md` go to `council/<timestamp>/`.

## Release

Verify the full commit pins for `astral-sh/setup-uv`, `actions/upload-artifact` and
`actions/download-artifact` against upstream releases when reviewing CI. A wrong
pin can break packaging or execute unintended code. In particular, download-artifact
runs in the release job with `contents: write`.

- Add a `## X.Y.Z` entry to CHANGELOG.md and check `Cargo.lock`.
- Merge the release branch to `main` before or with the tag: `/plugin marketplace add` installs the plugin from
  `main`, so `main` must carry the released plugin and docs.
- Push a tag `vX.Y.Z`. CI (`.github/workflows/release.yml`) runs the tests, then builds one bundle per platform
  and attaches it to a GitHub release:
  - Linux: static MUSL `.tar.zst` and `.tar.gz`, built with `--no-default-features` (no ONNX search model, no
    docmill), and `linux-x86_64-glibc`, built in Rocky Linux 9 with search, docmill, pdfium and Microsoft's ONNX
    Runtime beside the binary.
  - Windows: a `.zip`, with docmill, pdfium and ONNX Runtime.
  - docmill is built from `DOCMILL_COMMIT`, and its models are exported once and published as
    `docrag-<ver>-docling-models.tar.gz`.
- Pull requests test both Rust feature sets with locked dependencies and generated DOCX and native PDF fixtures.
  CI converts real documents with each extracted bundle's docmill and the release's models, and installs, serves
  and upgrades a server with `install.sh`. Tagged releases include `SHA256SUMS`.
- The `onnx` cargo feature (default on) is the local search model.
- Bump the version in `Cargo.toml`, `plugin/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json` together.
- Check the plugin with `claude plugin validate plugin` and `claude plugin validate .`.

## Tabled for later
See the roadmap in [AGENTS.md](../AGENTS.md): granite-docling v2 on extracted figures, and captions by default.
