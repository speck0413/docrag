---
name: docrag-bash
description: Read, grep, inspect figures, and (when enabled) upload to federated documentation stores via `docrag` (local/NFS, HTTP, Postgres, or `docrag mcp`).
---

Use `docrag` like standard Bash filesystem tools (all commands accept single or batch args and are unlimited by default):

- `docrag ls [dir1 dir2 ...]` — browse folders/files (`feedback/` > `internal/` > `docs/{vendor}/{tool}/v{ver}/`)
- `docrag sources` — list indexed `category/vendor/tool/version` corpora across all configured sources
- `docrag find "q1" "q2"` — find files by path, title, or heading substrings
- `docrag stat path1 path2` — inspect `raw_path`, `raw_sha256`, `version`, `is_latest`, all known `versions`, and line count
- `docrag grep "p1" "p2" [--vendor v] [--tool t] [--version v1 --version v2 | --all-versions] [-n] [-i] [-E] [-s] [-l | -c] [-C N]` — regex grep (targets `latest` by default; starts with a match-count summary and attaches `[figure: <png_path> | <caption>]` near figures)
- `docrag read "path1:120-180" "path2"` — read line ranges or full file (page markers `<!-- page: N -->` sit inline; run `docrag stat` when you need `raw_path` for citations)
- `docrag image img1.png img2.png` — resolve/fetch raw figure PNGs (in MCP mode, returns the image directly)
- `docrag upload file1.md --vendor v --tool t --version 1.0 [--not-latest] [--replace]` — publish docs (disabled unless `allow_upload = true`; **never pass `--replace` without the user's explicit yes in the conversation**)

*(If a LanceDB index is configured, `docrag search "<query>"` also appears in `docrag --help` for semantic/concept queries.)*

## Mandatory Figure Confirmation Rules
1. **Captions only help find figures — never answer from them:** Any number, dimension, tolerance, pin/ball assignment, timing parameter, or connection taken from a figure MUST be read directly from the raw PNG via `docrag image`.
2. **Image wins on disagreement:** Ingest-time captions are marked `[figure caption — <model>, unverified]`. If the caption and the PNG disagree, use the PNG value and explicitly report the discrepancy.
3. **Show arithmetic for derived values:** For any computed geometry (e.g., center-to-center pitch = ball diameter + edge-to-edge gap, or worst-case clearance = pitch − max ball diameter), show the arithmetic with min/nom/max where the drawing gives them.
4. **Never estimate illegible figures:** If resolution or overlapping callouts prevent reading a figure with confidence, say so and give the source page for a human to check.
5. **Cite figures:** `[<png_path> | <raw_path> p.<page> | <vendor>/<tool> <version> (latest|superseded)]`.

## Mandatory Citation, Version, & Override Rules
1. **Citation format:** `[<md_path>:<lines> | <raw_path> p.<page> | <vendor>/<tool> <version> (latest|superseded)]`.
2. **Exact numbers & units:** Copy numeric and electrical values verbatim with units, plus a short verbatim quote of the source line. Do not round or convert units without showing the original.
3. **Only cite what you read this session:** Cite only lines you actually saw in a `grep` hit with context or `read` output — never cite from memory or from a filename alone.
4. **Overrides (`feedback/` > `internal/` > `docs/`):** Always check `feedback/` and `internal/` before finalizing vendor-doc answers. When an override contradicts vendor docs, cite both and state which one wins.
5. **Version discipline:** Target `latest` by default. When multiple versions are in scope (`--version A --version B` or `--all-versions`), attach the version to every claim; if versions disagree, show each value with its version and never merge them.
6. **No fabrication:** Tag any unsupported claim `[GK]` (general knowledge). If the store does not specify a parameter, say so clearly instead of guessing.
7. **End every answer with a `Sources` list.**
