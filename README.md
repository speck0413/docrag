# docrag

Zero-auth, federated documentation store CLI, HTTP server, and stdio MCP server in **both Rust and Python** (verified byte-for-byte command parity across Windows / Linux / macOS).

Turns PDFs, HTML, DOCX, PPTX, XLSX, CSV, and Markdown into canonical `zstd`-compressed Markdown + raw figure PNGs via **Docling v2** (`TableFormerMode.ACCURATE` + provenance page markers + optional ingest-only captions), then exposes familiar read-only Unix filesystem tools (`ls`, `find`, `grep`, `read`, `stat`, `image`, `sources`) via CLI or `docrag mcp`.

> Authentication and authorization are handled **outside** `docrag` (OS/NFS folder permissions for filesystem stores, or one `docrag` server per user group behind your deployment's auth, federated via `[[sources]]`).

---

## Benchmarks

See [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md) for the full v0.2.0 53-fact effort matrix and the v0.3.0 **hermetic 3-arm deterministic benchmark** (`control` vs `native` vs `docrag_mcp` with `--tools ""` + `--strict-mcp-config`, exact normalized field matching, wrong-value checks, and file-backed citation verification):

| Model | Arm | Right & Cited (50) | Forbidden | Private (19) | Image (23) | Public (6) | Not-in-Docs (2) | Avg Wall | Cost |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **haiku (medium)** | `control` | 2/50 (4.0%) | 0 | 0/19 | 0/23 | 0/6 | 2/2 | 7.4s | $0.1423 |
| **haiku (medium)** | `native` | 29/50 (58.0%) | 0 | 13/19 | 11/23 | 3/6 | 2/2 | 18.5s | $0.2988 |
| **haiku (medium)** | `docrag_mcp` | **31/50 (62.0%)** | 0 | **15/19** | 10/23 | 4/6 | 2/2 | 22.8s | **$0.0975** |
| **sonnet (low)** | `control` | 2/50 (4.0%) | 0 | 0/19 | 0/23 | 0/6 | 2/2 | 6.0s | $0.9240 |
| **sonnet (low)** | `native` | 41/50 (82.0%) | 0 | 15/19 | 22/23 | 2/6 | 2/2 | 15.4s | $2.7975 |
| **sonnet (low)** | `docrag_mcp` | **34/50 (68.0%)** | 0 | 13/19 | 17/23 | 2/6 | 2/2 | **14.1s** | **$0.6799** |

---

## Storage Layout & Federation (`docrag.toml`)

- **Immutable originals (read-only):** `raw/{vendor}/{tool}/v{ver}-{sha12}/<filename>`
- **Derived Markdown + figures:** `md/docs/{vendor}/{tool}/v{ver}/<doc>.md.zst` + `<stem>_assets/fig_NNN.png`
- **Per-folder manifests:** each top-level folder (`docs/`, `internal/`, `feedback/`, `src/`) holds its own `manifest.tsv`; the root contains only top-level directories, and unreadable folders are skipped silently.
- **Federated sources (`[[sources]]`):** combine local/NFS paths, remote `docrag serve` servers, and Postgres DSNs; identical originals are deduplicated by `raw_sha256` with merged version labels.
- **Optional LanceDB (`pip install docrag[lancedb]`):** `docrag search` is hidden from `--help` and `docrag mcp` unless a `.lancedb` index is actually present.

---

## CLI & MCP Commands (100% Rust + Python Parity)

```bash
# Browse & inspect
docrag ls [dir1 dir2 ...]
docrag sources [--json]
docrag find "q1" "q2"
docrag stat path1 path2

# Search & read (latest by default; unlimited output with summary header & figure paths)
docrag grep -n -i -E "p1" "p2" [--vendor v] [--tool t] [--version v1 --version v2 | --all-versions] [-s] [-l | -c] [-C N]
docrag read "path1:120-180" "path2"
docrag image docs/ti/tps22916/rev-d/tps22916_assets/fig_052.png

# Read-only stdio MCP server (for Claude plugin / chat apps without a shell; returns PNGs as MCP image content)
docrag mcp

# Controlled upload (gated by allow_upload = true; same hash = no-op; different hash requires --replace & archives old original)
docrag upload ./spec.md --vendor acme --tool sdk --version 2.0 [--not-latest] [--replace]

# Servers & DB setup
docrag serve --memory --md ./md --snapshot ./store.docrag.zst --host 0.0.0.0 --port 8321
docrag init-db --dsn postgresql://...

# Docling v2 & SharePoint ingest (uploader machine only)
uv run docrag ingest ./datasheet.pdf --md ./md --vendor ti --tool tmp102 --version 1.0
uv run docrag ingest --from-onedrive ~/SharePointSync --debounce-minutes 10 --md ./md
uv run docrag ingest --from-sharepoint "https://contoso.sharepoint.com/..." --tenant-id ... --client-id ... --md ./md
```

---

## Verification & Parity Tests

```bash
cargo build --release
uv sync --extra dev
uv run pytest tests/test_parity.py -v
```
