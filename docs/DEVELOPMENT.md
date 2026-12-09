# Developing docrag

![who owns what](architecture.png)

## Layout
| path | what |
|---|---|
| `rust/src/` | `docrag`, read-only. `store.rs` (reads manifests and files), `engine.rs` (config, federation, commands), `search.rs` (query side), `server.rs` (HTTP), `mcp.rs`, `handoff.rs` (runs `docrag-ingest add`), `main.rs` (CLI) |
| `src/docrag_ingest/` | `docrag-ingest`, the only writer. `store.py` (layout, manifests, versions, lock), `ingest.py` (Docling), `search.py` (index builder), `sharepoint.py`, `vision.py` (optional captions), `cli.py` |
| `docs/STORE_FORMAT.md` | the contract between the two. Change it first, then both sides |
| `tests/` | hermetic pytest suite that drives both programs |
| `plugin/` | Claude Code plugin: the skill and MCP config |
| `scripts/` | benchmark runner, grader, eval fixtures |

## Rules
- Only Python writes the store, and Rust never imports or links Python. The only link between them is the
  `docrag-ingest add` command:
  - stdout `{"results":[...]}`.
  - Exit codes: 0 ok, 3 exists with different content, 1 error.
- Keep `INGEST_EXTS` and `clean_rel_name` the same in `store.py` and `store.rs`.
- Search vectors must match. Both sides load `Qdrant/bge-small-en-v1.5-onnx-Q`, and tests use
  `DOCRAG_EMBED_MODEL=hash`.
- Writes happen under `md/.ingest.lock`. Conversion runs outside the lock in a staging folder and is swapped in.

## Build and test
```bash
uv sync --extra dev --extra search
cargo build --release
uv run pytest tests -q                 # about 15 s; DOCRAG_TEST_PDF=1 adds a slow real-PDF conversion
```
Tests never touch your config or the network:
- Each test gets its own store, ports and temp dir.
- When adding a feature, add a test to the matching file:
  - `test_contract.py`: store format.
  - `test_handoff.py`: ingest in both modes.
  - `test_client.py`: local and remote parity, plus MCP.
  - `test_ingest_units.py`: the Python units.

## Benchmark
```bash
ANTHROPIC_API_KEY=... uv run python scripts/run_v2_3arm_bench.py     # all arms, haiku + sonnet
BENCH_MODELS=haiku BENCH_MD=corpus_v3/md uv run python scripts/run_v2_3arm_bench.py
```
- Without the key it runs without `--bare` and marks the results as not hermetic.
- `scripts/setup_v2_eval_fixtures.py` builds the private fixtures.
- Results are written up in `BENCHMARK_REPORT.md`.

## Release
- Push a tag `vX.Y.Z`. CI (`.github/workflows/release.yml`) runs the tests, then builds one bundle per platform
  and attaches it to a GitHub release:
  - Linux: a static MUSL `.tar.zst`, built with `--no-default-features` (no ONNX search model).
  - Windows: a `.zip`.
- The `onnx` cargo feature (default on) is the local search model.
- Bump the version in `Cargo.toml`, `pyproject.toml`, `src/docrag_ingest/__init__.py` and `plugin/.claude-plugin/plugin.json` together.
- Check the plugin with `claude plugin validate plugin` and `claude plugin validate .`.

## Tabled for later
See the roadmap in [AGENTS.md](../AGENTS.md): one `docrag` program via docling.rs (pilot first), granite-docling v2
on extracted figures, and captions by default.
