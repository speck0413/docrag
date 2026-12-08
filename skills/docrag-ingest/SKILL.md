---
name: docrag-ingest
description: Ingest new files (PDF, HTML, DOCX, PPTX, XLSX, CSV, MD) into the local Markdown documentation store using the minimal Docling v2 script, then search with batched grep.
---

# Ingest New Documents (`ingest_md.py`)

Use the minimal ~70-line Docling v2 script to convert any file or folder into canonical Markdown + extracted figure PNGs + `manifest.tsv` (no server, no vector DB):

```bash
uv run python scripts/ingest_md.py <file_or_folder> \
  --md ./md \
  --category docs \
  --vendor <vendor> \
  --tool <tool> \
  --version <version>
```

- Unchanged files are skipped automatically by SHA-256 hash.
- Add `--ocr` only for scanned (non-digital) PDFs.
- Use `--category feedback` (priority 3.0) or `--category internal` (priority 2.0) for notes that override vendor docs.
- Once ingested, search immediately with batched `docrag`:
  ```bash
  docrag sources --md ./md
  docrag grep "pattern1" "pattern2" "pattern3" --md ./md -C 2
  docrag read "docs/<vendor>/<tool>/<version>/file.md:1-120" --md ./md
  ```
