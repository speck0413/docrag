# docrag

Zero-vector-DB documentation filesystem CLI & collaborative server in **both Rust and Python** (100% command parity, Windows / Linux / macOS).

Turns PDFs, HTML, DOCX, PPTX, XLSX, CSV, and Markdown into canonical `zstd`-compressed Markdown + raw figure PNGs via **Docling v2**, then lets AI agents (`claude`, `agy`, `pi`, `prism`) interact with the knowledge base exactly like a standard Unix filesystem (`ls`, `find`, `grep`, `read`, `stat`, `image`, `upload`)—locally on NFS, in a pure-Rust in-memory server, or backed by PostgreSQL with Row-Level Security (RLS).

---

## Why Zero Vector DB?

Benchmarked on **12,005 real documents / 177 MB raw** (11,919 PHP 8.4 HTML pages + 615-page RP2040 PDF + **1,371-page RP2350 PDF** + **real TI TPS22916 DSBGA PDF** + 50,000-row CSV + 8,000-row XLSX + 80-section DOCX + 50-slide PPTX + WLCSP bump map) across **7 breaking-point questions / 53 graded facts** (`B1`–`B7`, zero cached VLM descriptions — raw PNGs inspected via `docrag image`):

| Model (Effort) | Total (53) | Acc | B5 WLCSP (3) | B6 Real TI DSBGA (6) | B7 1,371p RP2350 (8) | Avg Wall |
|---|---:|---:|---:|---:|---:|---:|
| **Claude Sonnet 5.5 (Low)** | **52/53** | **98.1%** | 3/3 | **6/6** | **8/8** | **21.4s** |
| **Gemini 4 Hydrogen (High)** | **52/53** | **98.1%** | 3/3 | **6/6** | **8/8** | 44.3s |
| **Gemini 4 Hydrogen (Medium)** | **51/53** | **96.2%** | 3/3 | 5/6 | **8/8** | 25.5s |
| **Claude Haiku (High)** | **51/53** | **96.2%** | 3/3 | **6/6** | **8/8** | 46.0s |
| **Claude Haiku (Medium)** | **50/53** | **94.3%** | 3/3 | **6/6** | **8/8** | 35.2s |
| **`qwen4-35b-a3b` (Low)** *(local)* | **50/53** | **94.3%** | 3/3 | 5/6 | **8/8** | 144.8s |
| **`qwen4-35b-a3b` (Medium)** *(local)* | **50/53** | **94.3%** | 3/3 | **6/6** | **8/8** | 263.3s |
| **`qwen4-35b-a3b` (High)** *(local)* | **49/53** | **92.5%** | 3/3 | 4/6 | **8/8** | 182.6s |
| **Gemini 4 Hydrogen (Low)** | 46/53 | 86.8% | 3/3 | 0/6 | **8/8** | 17.2s |
| **Claude Haiku (Low)** | 45/53 | 84.9% | 3/3 | 1/6 | **8/8** | 27.1s |

- **Pure-Rust `--memory` server profile (11,948 docs / 165 MB raw)**: loads into **25.2 MB RAM** and flushes a **5.8 MB single-file `zstd` snapshot** in **0.21s** (28× smaller than raw); full-corpus HTTP RAM grep runs in **10 ms**.
- See [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md) for all per-question (`B1`–`B7`) measurements.

---

## Backends (Configured via `docrag.toml`)

1. **Local / NFS (`mode = "local"`)**: Zero server. Mount an NFS/SMB share read-only for readers and read-write for select uploaders. [scripts/ingest_md.py](scripts/ingest_md.py) writes `zstd-3` `.md.zst` files (4.25× smaller) using atomic `os.replace()` + NFS-safe `mkdir` locks; `docrag` transparently greps/reads `.md.zst`.
2. **Pure-Rust In-Memory Server (`docrag serve --memory`)**: Loads the entire store into RAM with `RwLock`, parallel `rayon` regex grep, per-row RLS, and atomic single-file `store.docrag.zst` flush/restore on upload. Clients connect with `mode = "remote"`.
3. **PostgreSQL (`mode = "postgres"`)**: Single `documents` table ([sql/schema.sql](sql/schema.sql)) with native **LZ4 TOAST compression**, **`pg_trgm` GIN index** for fast `~*` regex grep, and **Row-Level Security (RLS)** enforcing per-row `public`/`private`, `allowed_users[]`, `allowed_groups[]`, and write roles. Pure-Rust `postgres` crate (zero `libpq` C dependency) + Python `psycopg[binary]`.

---

## Folder Taxonomy & Version Priority

```text
md/
├── manifest.tsv
├── docs/{vendor}/{tool}/{version}/     # Priority 1.0 (is_latest tracked per vendor/tool)
│   └── <doc>_assets/fig_001.png        # Raw PNGs — inspected directly by AI (no cached VLM bias)
├── src/{vendor}/{tool}/{version}/      # Priority 1.0
├── internal/                           # Priority 2.0 (overrides vendor docs)
├── feedback/                           # Priority 3.0 (overrides internal + vendor docs)
└── user/{username}/{docs,src,internal,feedback}/   # Priority 10–30x
```

---

## CLI Commands (100% Parity in Rust & Python)

All commands accept **single or batch arguments** and are **unlimited by default** (matching standard Unix tools—output budgeting is left to the agent harness):

```bash
# Browse & inspect
docrag ls [dir1 dir2 ...]
docrag sources [--json]
docrag find "q1" "q2"
docrag stat path1 path2

# Search & read (targets is_latest=true by default unless --version / --all-versions)
docrag grep "p1" "p2" "p3" [--vendor v] [--tool t] [--version ver | --all-versions] [-l | -c] [-C N]
docrag read "path1:1-80" "path2"       # reads to EOF by default; prints [vendor/tool version (latest|superseded)]

# Raw figure inspection (no cached VLM descriptions)
docrag image docs/ti/tmp102/latest/tmp102_assets/fig_005.png

# Controlled upload (NO raw write command; disabled unless allow_upload = true in docrag.toml)
docrag upload ./spec.md --vendor acme --tool sdk --version 2.1 [--not-latest] [--visibility private --allow-group security]

# Servers & DB setup
docrag init-db --dsn postgresql://...
docrag serve --memory --md ./md --snapshot ./store.docrag.zst --host 0.0.0.0 --port 8321
```

---

## Quick Start

### Rust binary (Windows / Linux / macOS — ~5 MB, zero dependencies)
```bash
cargo build --release
# Binary: target/release/docrag (or target\release\docrag.exe on Windows)
```
Prebuilt binaries for Linux (`x86_64`), Windows (`x86_64`), and macOS (`arm64`) are configured in [.github/workflows/release.yml](.github/workflows/release.yml).

### Python CLI & Docling v2 Ingestion
```bash
uv sync
# Ingest any PDF/HTML/DOCX/PPTX/XLSX/CSV/MD into NFS (.md.zst) or directly into Postgres (--pg-dsn)
uv run python scripts/ingest_md.py ./datasheet.pdf --md ./md --vendor ti --tool tmp102 --version rev-h
uv run docrag grep "TMP102" "ADS1115" --md ./md
```

### Agent Skills
Drop [skills/docrag-bash/SKILL.md](skills/docrag-bash/SKILL.md) (and optionally [skills/docrag-ingest/SKILL.md](skills/docrag-ingest/SKILL.md)) alongside [docrag.toml](docrag.toml) in your `claude`, `agy`, `pi`, or `prism` workspace.
