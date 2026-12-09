---
name: docrag-bash
description: Read, grep, inspect images, and (when enabled) upload to the shared documentation filesystem via `docrag` (local/NFS, HTTP, in-memory, or Postgres).
---

Use `docrag` like standard Bash filesystem tools (all commands accept single or batch args and are unlimited by default):

- `docrag ls [dir1 dir2 ...]` — browse folders/files (`feedback/` > `internal/` > `docs/{vendor}/{tool}/{version}/`)
- `docrag sources` — list indexed `category/vendor/tool/version` corpora
- `docrag find "q1" "q2"` — find files by path/title
- `docrag stat path1 path2` — inspect `vendor`, `tool`, `version`, `is_latest`, `lines`, `sha256`
- `docrag grep "p1" "p2" [--vendor v] [--tool t] [--version ver | --all-versions] [-l | -c] [-C N]` — regex grep (targets `latest` by default)
- `docrag read "path1:1-80" "path2"` — read line ranges or full file (prints `[vendor/tool version (latest|superseded)]` header)
- `docrag image img1.png img2.png` — resolve/fetch raw figure PNGs so you inspect diagrams directly (no cached VLM descriptions)
- `docrag upload file1.md --vendor v --tool t --version ver [--not-latest]` — publish new/updated docs with required metadata (off unless `allow_upload = true` in `docrag.toml`)

## Mandatory Grounding & Version Rules
1. **Target `latest` by default**: Only query an older version (`--version <ver>`) when the user explicitly requests it; never silently mix specs across two versions.
2. **Check overrides first**: `user/*/feedback` > `user/*/internal` > `feedback/` > `internal/` > `docs/`. Always check `feedback/` and `internal/` before finalizing vendor-doc answers.
3. **Inspect figures directly**: When a relevant section links a figure PNG (pinout, timing diagram, schematic, chart), fetch it with `docrag image` and read it directly instead of guessing.
4. **Full provenance citations are mandatory**: Every factual claim must cite `[<path>:<lines> | <vendor>/<tool> <version> (latest|superseded)]`. Never cite bare IDs or short filenames.
5. **No fabrication**: Any claim not backed by a retrieved document must be explicitly tagged `[GK]` (general knowledge).
