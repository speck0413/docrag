---
name: docrag-lancedb
description: Search and synthesize answers from Docling-converted technical documentation using embedded LanceDB hybrid search (BM25 + vector + exact-token guard + priority ranking) plus section reads.
---

# Documentation Search (LanceDB Hybrid Mode)

All technical documentation is indexed in `corpus/.lancedb` (built from canonical Markdown under `corpus/md/`, including VLM-transcribed figures/diagrams).

## Workflow
1. **Discover corpora**: `uv run docrag sources --json`
2. **Batch hybrid search**: Pass multiple focused sub-queries in ONE call:
   ```bash
   uv run docrag search --json -k 6 "query 1" "query 2" "query 3"
   ```
   Optional filters: `--vendor <v> --tool <t> --version <ver> --category <docs|internal|feedback>`
3. **Read full sections when needed**: Each hit returns `md_path` and `lines` (`start-end`). Use `sed -n '<start>,<end>p' corpus/md/<md_path>` to inspect surrounding tables or figures.
4. **Priority order**: `feedback/` (3.0) > `internal/` (2.0) > `docs/` (1.0).
5. **Grounded citations are mandatory**: Cite the exact `md_path:lines` (or `[D:<doc>#<chunk>]`) for every factual claim. Never guess or fabricate citations.
