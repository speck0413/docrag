# docling-rag: Head-to-Head Benchmark & Architecture Report (2026-12-08)

## Question
1. Can Docling v2 + embedded LanceDB (or Docling v2 Markdown + Bash `grep` alone, with **no database**) achieve **>90% accuracy** on multi-hop technical documentation questions (up to 8+ cross-referenced articles, priority overrides, semantic-gap symptoms, and image-locked datasheet facts) using cheap models (`qwen4-35b-a3b` on `homeai` and Claude Haiku)?
2. What is the real storage footprint (with `zstd` compression), hardware class requirement (ThinkPad X1 Carbon Gen 13), and multi-user collaborative architecture that fits naturally into **Prism**?

## Corpus & Ingestion Measurements

### 1. Multi-Format Eval Corpus (317 docs across 7 formats)
- **HTML**: 197 interrelated PHP 8.4 manual pages (3.1 MB raw → 1.4 MB MD)
- **PDF**: TI `tmp102.pdf` (1.1 MB) + TI `ads1115.pdf` (2.6 MB) — 66 figures extracted, 51 transcribed via `qwen4-35b-a3b` VLM on `homeai`
- **Markdown**: 112 Rust Book chapters (1.5 MB)
- **Office / Tabular**: `.docx`, `.pptx`, `.xlsx`, `.csv` + `internal/` (priority 2.0) + `feedback/` (priority 3.0)
- **Footprint**:
  - `corpus/raw`: **8.3 MB** (7.55 MB actual)
  - `corpus/md`: **6.2 MB** (**2.45 MB** Markdown text + **2.62 MB** extracted PNGs = **0.67× raw**)
  - `corpus/.lancedb`: **7.2 MB** (2,567 chunks × 384d `BAAI/bge-small-en-v1.5` ONNX, built in **91.0s** on 8 CPU threads)
  - **`zstd-3` on Markdown**: 2.57 MB → **0.60 MB (4.25× smaller)**, compress **6.6 ms**, decompress **1.5 ms (1,748 MB/s)**
  - Snapshot `export`/`restore` (`.tar.zst` + SHA-256 verification): passed round-trip.

### 2. Large-Scale Stress Tests (~166 MB)
- **Heavy Office/CSV (Docling v2, 12s total)**:
  - `enterprise_bom_and_limits.xlsx` (8,000 rows, 3 sheets): 252.6 KB → 682.4 KB MD in **1.87s**
  - `lot_characterization_50k.csv` (50,000 rows): 3.27 MB → 8.94 MB MD in **6.10s** *(note: keep large raw CSVs native/zstd rather than Markdown-padded tables)*
  - `platform_rev3_master_spec.docx` (80 sections + register tables): 38.3 KB → 34.4 KB MD in **0.28s**
  - `platform_rev3_qual_deck.pptx` (50 slides): 76.4 KB → 13.2 KB MD in **0.14s**
- **Full PHP 8.4 Manual (11,926 HTML files, 155 MB)**:
  - Plain GNU `grep -rnEi` across all 11,926 files: **0.568s** (Rust `rg` ~50–80 ms).
- **650-page RP2040 Datasheet PDF (6.5 MB)**:
  - Docling v2 `TableFormer` CPU conversion ran >5 min on 16-core Ryzen — confirming heavy multi-hundred-page PDF ingestion belongs on the central server, not a thin laptop.

## Head-to-Head Eval Results (10 Multi-Hop Questions, 55 Audited Facts)

*(All answers audited manually; initial regex false-negatives on `Q3_img_pinout` Markdown table formatting `| 1 | SCL |` were verified and confirmed correct.)*

| Model | Arm | Audited Fact Accuracy | Avg Turns | Avg Wall | Avg Tokens / Cost |
|---|---|---:|---:|---:|---:|
| **Claude Haiku** | `bash-grep` (no DB) | **55/55 (100.0%)** | 7.6 | 24.4s | **$0.0125 / q** ($0.1254 total) |
| **Claude Haiku** | `lancedb-hybrid` | **55/55 (100.0%)** | **5.8 (-24%)** | **22.1s (-9%)** | **$0.0103 / q (-18%)** ($0.1030 total) |
| **`qwen4-35b-a3b`** (`homeai`) | `bash-grep` (no DB) | **55/55 (100.0%)** | 7.1 | 34.1s | **45,023 tok / q** ($0 local) |
| **`qwen4-35b-a3b`** (`homeai`) | `lancedb-hybrid` | **55/55 (100.0%)** | **5.1 (-28%)** | **31.1s (-9%)** | 62,538 tok / q ($0 local) |

## Key Findings (Facts)
1. **A vector database is NOT required to clear >90% accuracy.** Both `qwen4-35b-a3b` and Claude Haiku achieved **100% (55/55) audited fact accuracy** using **Docling v2 Markdown + `manifest.tsv` + `grep`/`sed` alone** — including 5–8 hop chains, semantic-gap symptom queries (`Q9_semantic_symptom`), image-locked datasheet facts, and `feedback/` > `internal/` > `docs/` overrides.
2. **What LanceDB actually buys you:** **24–28% fewer agent turns** and **~18% lower Haiku API cost** ($0.0103 vs $0.0125/q), at the expense of maintaining an embedding model + `.lancedb` index.
3. **Two-layer image handling is essential:** Docling v2 extracts figures/pinouts/curves as PNGs, and `qwen4-35b-a3b` VLM transcription makes them searchable by `grep` and LanceDB. Crucially, `qwen4` misread a small `5kΩ` glyph in `tmp102_assets/fig_005.png` as `6 kΩ` — and **because we kept the PNG next to the Markdown**, Claude Haiku opened `fig_005.png` directly, caught the OCR error, cross-checked the prose (`5-kΩ`), and flagged the discrepancy.
4. **Compression:** `zstd-3` compresses Docling Markdown **4.25×** at **1,748 MB/s** decompression — near-zero read overhead.

## Recommended Production Shape (Prism Expansion)
- **100% Pure Rust binary (`docrag` / `docrag.exe`)**:
  - **Linux**: `3.7 MB` stripped LTO binary; native parallel `rayon`+`regex` grep across all **11,948 docs (61 MB MD)** in **0.02s (20 ms)** (28× faster than GNU `grep`).
  - **Windows 11 VM**: compiled cleanly (`docrag.exe`, **3.72 MB**, zero warnings, zero DLL/Python dependencies) and passed `serve` → `submit` → `sources` → `grep` → `read` over `127.0.0.1:18322` loopback.

## 3-Model Remote Loopback Benchmark (`127.0.0.1:18321`, 11,948 Docs / 165 MB, 36 Facts)

100% of every model's commands routed through `docrag --config docrag.remote.toml` over HTTP loopback (zero direct filesystem access):

| Model | Arm | Facts (of 36) | Avg Turns | Avg Wall | Notes |
|---|---|---:|---:|---:|---|
| **Claude Haiku** | `remote-grep` (zero DB) | **33/36 (91.7%)** | 9.2 | 29.6s | Cleared >90% with zero DB |
| **Claude Haiku** | `remote-lancedb` | **33/36 (91.7%)** | 10.2 | 28.6s | Identical accuracy |
| **Gemini 4 Hydrogen (Low)** | `remote-grep` (zero DB) | **33/36 (91.7%)** | — | **14.2s** | **2× faster than Haiku**, zero DB |
| **Gemini 4 Hydrogen (Low)** | `remote-lancedb` | **33/36 (91.7%)** | — | 16.9s | Slower than `remote-grep` |
| **`qwen4-35b-a3b`** (`homeai`) | `remote-grep` (zero DB) | 21/36 (58.3%) | 9.2 | 40.2s | Hit 14-turn cap on 50-page `B1_rp2040` |
| **`qwen4-35b-a3b`** (`homeai`) | `remote-lancedb` | **34/36 (94.4%)** | **6.0** | 45.8s | **13/13 (100%)** on 50-page `B1_rp2040` |

*Operational takeaway:* On Claude Haiku and Gemini 4 Hydrogen, **pure remote grep (`docrag` Rust binary, zero DB) already clears >90% (91.7%) and is faster than LanceDB on Gemini (14.2s vs 16.9s)**. Local `qwen4-35b-a3b` hit our 14-turn cap on the 50-page 12-hop RP2040 question under `remote-grep` (needs either a higher turn cap or batched multi-pattern `docrag grep "p1" "p2" "p3"` so it can run 3–5 greps per turn!).

## Rust Native In-Memory DB (`docrag serve --memory`) Profile & 3-Model Batched Parity

- **Profile on all 11,948 docs (165 MB raw)**:
  - Loaded 11,948 docs into **25.2 MB RAM** and flushed a **5.8 MB single-file `zstd` snapshot** in **0.21s** (28× smaller than raw).
  - 4-pattern batched HTTP grep over the 615-page RP2040 datasheet in RAM: **0.00s (<10 ms)**.
  - Full-corpus HTTP grep across all 11,948 docs in RAM: **0.01s (10 ms)**.
  - Enforces identical Row-Level Security (RLS) to PostgreSQL.

| Model | Backend | Facts (of 36) | Avg Turns | Avg Wall | Notes |
|---|---|---:|---:|---:|---|
| **Claude Haiku** | Rust `--memory` (batched) | **35/36 (97.2%)** | **6.5 (-29%)** | 29.1s ($0.0617) | `B1` dropped 17 → **8 turns**; `B3` jumped 7/9 → **9/9** |
| **Gemini 4 Hydrogen (Low)** | Rust `--memory` (batched) | **35/36 (97.2%)** | — | **14.3s** | **2× faster than Haiku**; `B3` jumped 7/9 → **9/9** |
| **`qwen4-35b-a3b`** (`homeai`) | Rust `--memory` (batched) | **34/36 (94.4%)** | **6.5** | 69.5s ($0 local) | **`B1` 13/13 (100%, 10 turns)**; `B2` 9/9; `B4` 5/5; `B3` 7/9 (grepped `R44` instead of `U11` in BOM) |


