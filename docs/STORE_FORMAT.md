# docrag store format

The Python `docrag-ingest` is the only writer. The Rust `docrag` client and server only read.
This file is the contract between them; `tests/test_contract.py` checks it.

## Folders

```
raw/{vendor}/{tool}/{version}-{sha12}/{name}                 original file, byte for byte, read-only
archive/{vendor}/{tool}/{version}-{sha12}/{name}             originals replaced with --replace (never searched)
md/{category}/{vendor}/{tool}/{version}/{name}.md[.zst]       Markdown (zstd-compressed unless --no-compress)
md/{category}/{vendor}/{tool}/{version}/{stem}_assets/fig_NNN.png   figures of a converted document
md/{category}/{vendor}/{tool}/{version}/manifest.tsv          one row per document in this folder
md/{category}/{vendor}/{tool}/{version}/.docrag-index/        search index (only with search = true)
```

- `raw/` and `archive/` sit next to `md/` unless configured otherwise.
- `category` is one of `docs`, `src`, `internal`, `feedback`. Priority: `feedback` 3.0, `internal` 2.0, everything else 1.0.
- `version` always starts with `v` (`1.0` is stored as `v1.0`). Versions compare case-insensitively, `v` optional.
- `.md`, `.txt` and `.csv` originals are stored as text under their own name (`notes.txt` → `notes.txt.zst`).
  Everything else is converted: `report.pdf` → `report.md.zst` plus `report_assets/`.
- A file may sit in a subfolder of the version folder (`.../v1.0/sub/x.md.zst`).
- Readers skip every file or folder whose name starts with `.`, and any folder they cannot read.

## manifest.tsv

UTF-8, tab-separated, `\n` line ends, one header row, rows sorted by `md_path`. Tabs and newlines inside values are written as spaces.

| column | meaning |
|---|---|
| `md_path` | path of the Markdown below `md/` |
| `raw_path` | `raw/...` path of the original |
| `raw_sha256` | SHA-256 of the original bytes (hex) |
| `category`, `vendor`, `tool`, `version` | as in the path |
| `is_latest` | `true` or `false` |
| `priority` | one decimal place (`3.0`) |
| `docling_version` | Docling version that converted it (empty for text originals) |
| `source_url`, `source_version` | where it came from (SharePoint), if known |
| `title` | first Markdown heading, else the file stem; at most 120 characters |
| `headings` | first 10 headings joined with ` \| ` |

`is_latest` is per document. A document is identified by category, vendor, tool and its path below the version
folder; adding a new latest version marks only that document's other versions `false`.

A Markdown file with no manifest row is still readable; its metadata is taken from its path.

## Markdown conventions

- `<!-- page: N -->` before the content of page N of the original (paginated formats).
- `![fig_NNN (p.N): caption](stem_assets/fig_NNN.png)` where the figure appears.
- An optional machine caption follows directly as a blockquote:
  `> [figure caption — <model>, unverified, p.N]` then `> text` lines.

## Writing safely

- `docrag-ingest` converts into a dot-named staging folder, then takes the lock `md/.ingest.lock` (a directory)
  for the quick bookkeeping: original, Markdown, figures, manifest and superseding.
- Files are replaced by rename, so a reader sees the old or the new file, never a partial one.

## Search index (`.docrag-index/`)

Built by `docrag-ingest index`, and refreshed by ingest when `search = true`.

- `meta.json`: `{"dim": N, "model": "<name>", "signature": "<sha256>"}`.
  - The signature is the SHA-256 of the manifest rows as `md_path\traw_sha256\ttitle\n`, sorted by `md_path`.
  - It is used to tell whether the index is stale.
- `chunks.tsv`: a header row, then `md_path\tstart\tend` (1-based, inclusive line range).
  - A chunk starts at every Markdown heading (1 to 6 `#` and a space, leading spaces allowed) and after 40 lines.
  - Blank chunks are dropped.
- `vectors.f32`: little-endian float32, one L2-normalised row of `dim` values per chunk.
  - The embedded text is the document title, a newline, then the chunk's lines.
- `model`: `bge-small-en-v1.5`, the ONNX files `Qdrant/bge-small-en-v1.5-onnx-Q/model_optimized.onnx` in both
  languages; `hash` is a 256-dimension test embedder.
  - The reader ignores an index built with a different model.
