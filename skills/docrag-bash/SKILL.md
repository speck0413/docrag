---
name: docrag-bash
description: Search, read, transcribe figures, and submit documentation through the zero-DB Rust `docrag` CLI (local or remote HTTP via `docrag.toml`), using batched multi-pattern greps.
---

# Documentation Search & Publishing (`docrag` — Zero-DB Mode)

All documentation is accessed **exclusively** through `docrag` (which reads `docrag.toml` in the workspace and runs either locally or against a collaborative remote server over HTTP).

## Commands (ALL operations support single OR batch in one call!)
- **Discover corpora / find files (single or batch)**:
  ```bash
  docrag sources
  docrag find "opcache" "fiber" "stream-wrapper"
  ```
- **Batched multi-pattern grep (ALWAYS batch 2–6 patterns in ONE call for multi-hop questions!)**:
  ```bash
  docrag grep "DREQ_ADC" "DMA_IRQ_0" "ADC_AVDD" "96 cycles" --vendor rpi -C 2
  ```
  - Supports `--vendor <v>`, `--tool <t>`, `--subdir <rel>`, `-C <context_lines>`, `--per-file <N>` (default 10), `-n <max_count>`.
  - If a file prints `... (+K more matches)`, either narrow the pattern or raise `--per-file`.
- **Read exact line ranges (single or batch `path:start-end`)**:
  ```bash
  docrag read "docs/rpi/rp2040/latest/rp2040_p076_100.md:1090-1135" "docs/rpi/rp2040/latest/rp2040_p051_075.md:620-660"
  ```
- **Lazy-transcribe extracted figure PNGs (single or batch, cached after first call)**:
  ```bash
  docrag describe docs/ti/tmp102/latest/tmp102_assets/fig_005.png docs/ti/ads1115/latest/ads1115_assets/fig_007.png
  ```
- **Submit custom/discovered docs (one or more files/folders, `--text`, or stdin — immediately greppable for all users)**:
  ```bash
  docrag submit ./exported-api-docs ./extra_notes.md --vendor acme --tool dotnet-sdk --version 8.0
  echo "# Note..." | docrag submit --name OrderService.md --category internal
  ```

## Rules
1. **Batch every operation aggressively**: Pass multiple patterns to `docrag grep`, multiple `path:start-end` specs to `docrag read`, multiple queries to `docrag find`, and multiple images to `docrag describe` in a single call instead of spending 1 turn per item.
2. **Priority hierarchy**: `feedback/` (3.0) overrides `internal/` (2.0), which overrides `docs/` (1.0).
3. **Grounded citations are mandatory**: Cite the exact relative path and line/page numbers (e.g. `[docs/rpi/rp2040/latest/rp2040_p076_100.md:1098-1127]`). Never guess.
