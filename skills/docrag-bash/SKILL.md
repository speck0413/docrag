---
name: docrag-bash
description: Search and synthesize answers from Docling-converted technical documentation using only Bash tools (rg, sed, awk, manifest.tsv) with no vector database.
---

# Documentation Search (Markdown + Bash Mode)

All technical documentation has been converted to canonical Markdown under `corpus/md/` with:
- `corpus/md/manifest.tsv`: tab-separated catalog (`doc_id`, `priority`, `category`, `vendor`, `tool`, `version`, `md_path`, `raw_path`, `title`, `headings`).
- Folder layout: `docs/{vendor}/{tool}/{version}/`, `internal/` (priority 2.0), `feedback/` (priority 3.0).
- Extracted figures/diagrams are transcribed inline under `## Extracted Figures & Diagrams` and linked to `*_assets/fig_NNN.png`.

## Rules
1. **Priority order**: `feedback/` overrides `internal/`, which overrides `docs/`. Always check `feedback/` and `internal/` when answering hardware or policy questions.
2. **Start with `manifest.tsv` or `rg`**:
   - List relevant files with `rg -l -i "<pattern>" corpus/md`
   - Inspect matches with `rg -n -i -C 3 "<pattern>" <file>`
   - Read full sections with `sed -n '<start>,<end>p' <file>`
3. **Multi-hop questions**: Follow cross-references across articles (PHP pages, Rust chapters, datasheet tables, XLSX/CSV/DOCX/PPTX specs, internal memos, feedback notes) until every part of the question is verified.
4. **Grounded citations are mandatory**: Every factual claim must cite the exact Markdown file path and line range, e.g. `[docs/ti/ads1115/latest/ads1115.md:412-430]`. Never guess or rely on memory when the docs are present.
5. **Submit custom/discovered documentation**: Publish API dumps (e.g. `.NET` XML docs, OpenAPI, generated specs), files, folders, or inline notes so they are converted and immediately greppable:
   ```bash
   uv run docrag submit ./path/to/api-docs --vendor acme --tool dotnet-sdk --version 8.0
   echo "# API Note..." | uv run docrag submit --name OrderService.md --vendor acme --tool dotnet-sdk --version 8.0
   ```
   (Supports `--category docs|src|internal|feedback`; automatically uploads to `server_url` when `mode = "remote"` in `docrag.toml`.)
