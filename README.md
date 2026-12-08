# docrag

A minimal, Docling v2 + canonical Markdown + optional embedded LanceDB wrapper and benchmark harness for AI coding agents (`claude`, `agy`, `pi`, and `prism`).

## Design
1. **Docling v2 → Canonical Markdown + Extracted PNGs (`corpus/md/`)**: Converts PDF (with layout, tables, and extracted figure PNGs), HTML, DOCX, PPTX, XLSX, CSV, and Markdown into a single clean tree mirroring your `vendor/tool/version` taxonomy:
   - `docs/{vendor}/{tool}/{version}/`
   - `src/{vendor}/{tool}/{version}/`
   - `feedback/` (priority 3.0) > `internal/` (priority 2.0) > `docs/` (priority 1.0)
   - `user/{username}/{docs,src,feedback,internal,rules}/`
   - `rules/` (unindexed agent output preferences)
2. **Lazy or Eager VLM Image Transcription**: Transcribe extracted datasheet diagrams/pinouts/charts on demand via `docrag describe <png>` (cached beside the image) or at ingest time via any OpenAI-compatible VLM endpoint (`--vlm-url`). Retain the PNGs so multimodal agents can visually verify dense values.
3. **Zero-DB Bash/Grep Mode OR Optional Embedded LanceDB**:
   - **Mode A (Markdown + Bash/grep)**: Zero database, `zstd-3` compresses Markdown 4.25× at ~1.75 GB/s decompression.
   - **Mode B (LanceDB Hybrid)**: Disposable, rebuildable from `md/` without re-running Docling. Combines Tantivy BM25 FTS + ONNX `fastembed` vectors + exact-identifier guard + SQL taxonomy filters + single-file `.tar.zst` snapshots (`export`/`restore` with SHA-256 verification).
4. **Local or Collaborative Remote Server**: Controlled by `docrag.toml` next to the skill (`mode = "local" | "remote"`). `docrag serve` runs a threaded HTTP server for lock-free concurrent polling (`ETag`), remote `grep`, hybrid `search`, lazy `describe`, and serialized multi-user `upload`.

## Quick Start
```bash
uv sync
uv run docrag convert --raw corpus/raw --md corpus/md
uv run docrag index --md corpus/md --db corpus/.lancedb      # optional
uv run docrag search "I2C address ADDR SCL"
uv run docrag grep "session.use_strict_mode"
uv run docrag describe corpus/md/docs/ti/tmp102/latest/tmp102_assets/fig_005.png
uv run docrag serve --host 0.0.0.0 --port 8321
```

See [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md) for measured accuracy, cost, latency, and storage benchmarks across Claude Haiku and local `qwen4-35b-a3b`.
