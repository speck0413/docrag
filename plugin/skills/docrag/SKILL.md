---
name: docrag
description: Answer questions from the team's documentation store with `docrag` (CLI or the `docrag` MCP tools) - grep, read, figures, versions and citations - and add documents when ingest is enabled.
---

`docrag` works like `ls`, `grep` and `cat` over a store of Markdown converted from the original documents.
Every command takes several arguments at once, and output is never truncated.

## Layout
`{feedback|internal|docs}/{vendor}/{tool}/{version}/{file}.md[.zst]`. Figures sit next to their document in
`{stem}_assets/fig_NNN.png`. `<!-- page: N -->` markers give the page in the original.
Priority: `feedback/` overrides `internal/`, which overrides `docs/`.

## Commands (MCP tools have the same names)
- `docrag sources` - every category/vendor/tool/version, latest or superseded
- `docrag ls [dir ...]` - browse folders
- `docrag find "q1" "q2"` - files whose path, title or headings contain the text
- `docrag grep "p1" "p2" [-i] [-l | -c] [-C N] [--vendor v] [--tool t] [--subdir d] [-V 1.0 -V 2.0 | --all-versions]`
  - Regex, case-sensitive unless `-i`. Searches the latest version of each document unless you name versions.
  - Output starts with a match-count summary. A hit near a figure ends with `[figure: <png> | <caption>]`.
- `docrag read path:120-180 path:42 path` - a range, one line, or the whole file, with line numbers
- `docrag stat path ...` - `raw_path`, `raw_sha256`, version, `is_latest` and every other version of the document
- `docrag image fig.png ...` - the PNG (a local path from the CLI; the image itself over MCP)

## Figures
1. Captions only help you find figures. Read every number, dimension, pin or connection from the PNG with `docrag image`.
2. Captions marked `[figure caption - <model>, unverified]` were machine-written. If one disagrees with the PNG, use the PNG and say they disagree.
3. Show the arithmetic for derived values (for example pitch = ball diameter + gap), with min/nom/max where the drawing gives them.
4. If a figure is too unclear to read with confidence, say so and give its page.

## Citations, versions and overrides
1. Cite as `[<md_path>:<lines> | <raw_path> p.<page> | <vendor>/<tool> <version> (latest|superseded)]`. Get `raw_path` from `docrag stat`.
2. Copy values exactly, with units, and quote the source line. Cite only lines you read in this session.
3. Check `feedback/` and `internal/` before answering from vendor docs. When they disagree, cite both and say which wins.
4. When several versions are in scope, give the version with every value and never merge values across versions.
5. If the store does not state something, say so. Mark anything from general knowledge `[GK]`.
6. End with a `Sources` list.

## Adding documents (only when `docrag --help` lists `ingest`)
`docrag ingest <files or folders> --vendor v --tool t --version 1.0 [--category internal|feedback] [--not-latest]`
- Supported: PDF, DOCX, PPTX, XLSX, HTML, CSV, Markdown, text. The original is kept byte for byte.
- Re-ingesting identical content does nothing. Different content under an existing version exits with code 3.
  **Never pass `--replace` unless the user said yes to replacing that version in this conversation.**
