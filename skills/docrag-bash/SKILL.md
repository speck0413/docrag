---
name: docrag-bash
description: Read, grep, and write the shared documentation filesystem via `docrag` (local/NFS, remote HTTP, in-memory, or Postgres).
---

Use `docrag` like standard Bash filesystem tools (batch multiple arguments in one call):

- `docrag sources` — list `category/vendor/tool/version` folders (`feedback/` > `internal/` > `docs/`)
- `docrag find "q1" "q2"` — find files by path/title
- `docrag grep "p1" "p2" "p3" [--vendor v] [-C 2] [--per-file 10]` — regex grep (`path:line:text`)
- `docrag read "path1:1-80" "path2:120-200"` — read line ranges
- `docrag describe img1.png img2.png` — transcribe extracted figure PNGs on demand
- `docrag submit file1.md dir1/ --vendor v --tool t` — publish new docs (or pipe stdin with `--name`)

Cite every factual claim as `[path:line-range]`. Never guess.
