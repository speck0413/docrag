# docrag benchmark (v0.3.0, 2026-12-09)

**Setup**
- **Suite:** `eval/v2_benchmark_suite.json`, 13 questions and 50 facts.
  - Buckets: private enterprise docs, figure-only values, public datasheets, not-in-docs.
  - Variants: version, override and caption-vs-image traps.
- **Model:** Claude Haiku, medium effort, one run per question and arm.
- **Arms:**
  - `control`: no tools.
  - `native`: Read/Grep/Glob on the Markdown folder.
  - `docrag_mcp`: only the read-only `docrag mcp` tools, backed by `docrag serve`.
- **Isolation:** every arm runs from an empty folder (except `native`, which runs in the store), with `--strict-mcp-config`.
- **Grading** (`scripts/grader.py`):
  - Exact values after unit normalisation. Hedged answers count as wrong, and trap values are flagged.
  - A citation counts only if the cited **lines** contain the value. Figure-only facts may cite their PNG.

**Caveats for this run**
- No `ANTHROPIC_API_KEY` was available, so the arms ran on the signed-in account without `--bare`. That isn't
  fully hermetic: user-level CLAUDE.md and memory may have been loaded in every arm alike.
  - Rerun with the key set for the hermetic result.
- The store was the existing `corpus_large/md` conversion. The re-ingest with the v0.3 pipeline
  (`corpus_v3/`, originals kept) was still running.
  - Rerun with `BENCH_MD=corpus_v3/md` once it finishes.
- n = 1 per question: differences of a fact or two are noise.

## Results: right and cited (out of 50)

| arm | right & cited | right, citation not verified | trap values | figure facts (23) | private (19) | public (6) | not in docs (2) | avg time | cost |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| control | 2 (4%) | 0 | 0 | 0 | 0 | 0 | 2 | 7.3 s | $0.007 |
| native | 34 (68%) | 9 | 0 | 19 | 11 | 2 | 2 | 14.7 s | $0.048 |
| docrag_mcp | 34 (68%) | 11 | 0 | 16 | 14 | 2 | 2 | 23.1 s | $0.086 |

Per question (right & cited, plus how many more were right but uncited):

| question | control | native | docrag |
|---|---|---|---|
| B1 RP2040 ADC/DMA/PIO (public) | 0/6 | 2/6 (+4) | 2/6 (+4) |
| B3 LOT47 failure, colleague wording (private) | 0/4 | 0/4 (+1) | 2/4 (+1) |
| B3 LOT47 failure, expert wording (private) | 0/4 | 0/4 (+1) | 1/4 |
| B5 WLCSP bump map (figure) | 0/3 | 3/3 | 3/3 |
| B6 TPS22916 ball drawing, colleague (figure) | 0/6 | 5/6 (+1) | 4/6 (+2) |
| B6 TPS22916 ball drawing, expert (figure) | 0/6 | 5/6 | 5/6 (+1) |
| B7 RP2350 packages (figure) | 0/5 | 4/5 (+1) | 2/5 (+3) |
| C1 caption vs image, TMP102 (figure) | 0/3 | 2/3 (+1) | 2/3 |
| M1 meeting-notes prose | 0/3 | 3/3 | 3/3 |
| N1 not in the docs | 2/2 | 2/2 | 2/2 |
| O1 feedback overrides internal | 0/2 | 2/2 | 2/2 |
| V1 latest version only | 0/2 | 2/2 | 2/2 |
| V2 two versions side by side | 0/4 | 4/4 | 4/4 |

## Reading it

- **Without documents the model knows almost nothing here.** Control gets only the two "not documented" facts.
- **docrag ties plain file tools overall** (34 vs 34). It leads on private enterprise documents (14 vs 11), where
  versions, overrides and Office originals matter. It trails on figure facts (16 vs 19), mostly RP2350 package
  drawings, where it found the right values but cited lines that don't state them (+3 uncited).
- **No trap values in any arm:** superseded versions, overridden policies and the wrong caption were all avoided.
- **docrag costs more per question** ($0.086 vs $0.048) because its answers read more context. The native arm here had
  the Markdown folder on local disk, which is the best case for plain tools; docrag's advantage is serving the same
  answers to clients without the files, plus versions and citations to originals.
- **Next:** the hermetic rerun on the re-ingested store, n ≥ 3 per question, and the Sonnet configuration.

Raw answers and grades: `eval/benchmark_v0.3_haiku.json`. Earlier reports (before v0.3) are in git history; they were graded with the older, looser grader.
