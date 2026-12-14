# docrag benchmark (v0.4.0, 2026-12-13)

**Finding:** with docrag, agents answered and cited at least as many facts as with plain file tools in every suite,
at lower cost per question:
- **Main suite** (13 questions, 50 facts): Haiku 89% against 87%, Sonnet 94% against 93%.
- **Held-out suite** (6 questions, written while tuning and never shown to it): 100% for docrag and for plain tools
  on the Markdown, for both models.
- **Hard suite** (2 multi-step questions in a junior engineer's words, with six planted contradictions): Haiku 96%
  against 87%, Sonnet 96% against 89%. docrag's lead is in finding documents the question doesn't name: the meeting
  notes, and the site feedback that overrides an internal policy.

Plain tools here means Read, Grep and Glob over an uncompressed copy of the same converted Markdown. Plain tools on
the original files (PDF, Office) did worse in every suite, partly because they can't open Office files.

The suites are small, so treat one- or two-fact differences as noise (see Limits).

## What the score means
**Score** is the share of facts answered right *and* cited: the answer gives the value and points to the line, page
or drawing that states it. A fact that is correct only as "not documented" needs no citation, and neither does a
verdict such as "do these documents agree?" (its evidence is the question's other facts, each cited on its own).
Every question ran 3 times per model and run type.

| Suite | File | Questions | Facts per run | What it tests |
|---|---|---:|---:|---|
| Main | `eval/v2_benchmark_suite.json` | 13 | 50 | Drawings and pinouts (23 facts), private documents with versions, overrides, notes and a 50k-row CSV (19), a public datasheet (6), facts not in the docs (2) |
| Held-out | `eval/heldout_suite.json` | 6 | 12 | Untouched parts of the same store: datasheet tables, a drawing, an Excel row, a version change, an absent fact |
| Hard | `eval/hard_suite.json` | 2 | 28 | 6–7 dependent steps each, 21 cited facts across 9 project documents and 4 vendor datasheets, 7 verdicts on 6 planted contradictions |

## Results

### Main suite (150 facts per model and run type)

| Model | Run type | **Score** | Range of the 3 runs | Right, cited or not | Cost per question | Time per question |
|---|---|---:|---:|---:|---:|---:|
| Haiku | No tools | 7% | 6–8% | 7% | $0.0005 | 4 s |
| Haiku | Plain tools on the originals | 87% | 78–92% | 88% | $0.0040 | 13 s |
| Haiku | Plain tools on the Markdown | 87% | 82–90% | 89% | $0.0037 | 12 s |
| Haiku | **docrag** | **89%** | 88–90% | 92% | **$0.0025** | 12 s |
| Sonnet | No tools | 3% | 0–4% | 3% | $0.0244 | 12 s |
| Sonnet | Plain tools on the originals | 81% | 76–88% | 90% | $0.0429 | 11 s |
| Sonnet | Plain tools on the Markdown | 93% | 90–94% | 95% | $0.0296 | 9 s |
| Sonnet | **docrag** | **94%** | 94–94% | 96% | **$0.0251** | 10 s |

By area (score; docrag, then the better plain-tools run):
- **Haiku:**
  - drawings 66/69 against 65/69;
  - private documents 45/57 against 45/57;
  - public datasheet 17/18 against 18/18.
- **Sonnet:**
  - drawings 66/69 against 66/69;
  - private documents 51/57 against 49/57;
  - public datasheet 18/18 against 18/18.

"Not in the docs" was right in every run of every tool run type. No run used a trap value (a superseded version, an
overridden value, or a caption that disagrees with its drawing).

### Held-out suite (36 facts per model and run type)

| Model | Plain tools on the originals | Plain tools on the Markdown | **docrag** |
|---|---:|---:|---:|
| Haiku | 72% · $0.0020 | 100% · $0.0019 | **100% · $0.0014** |
| Sonnet | 75% · $0.0184 | 100% · $0.0200 | **100% · $0.0149** |

### Hard suite (84 facts per model and run type)

| Model | Run type | **Score** | Range of the 3 runs | Cost per question | Model turns | Time |
|---|---|---:|---:|---:|---:|---:|
| Haiku | Plain tools on the originals | 36% | 32–39% | $0.019 | 25 | 56 s |
| Haiku | Plain tools on the Markdown | 87% | 82–89% | $0.019 | 21 | 63 s |
| Haiku | **docrag** | **96%** | 96–96% | **$0.016** | 17 | 55 s |
| Sonnet | Plain tools on the originals | 30% | 29–32% | $0.151 | 15 | 28 s |
| Sonnet | Plain tools on the Markdown | 89% | 82–93% | $0.186 | 19 | 35 s |
| Sonnet | **docrag** | **96%** | 96–96% | **$0.129** | 14 | 31 s |

**Contradictions surfaced.** A contradiction counts only when every fact on both sides is right and cited, and the
verdict is right:

| Contradiction | Haiku Markdown | Haiku docrag | Sonnet Markdown | Sonnet docrag |
|---|---:|---:|---:|---:|
| The spec gives the temperature chip address 0x49; the as-built strap and both datasheets put it at 0x48, colliding with the measuring chip | 3/3 | 1/3 | 3/3 | 3/3 |
| The test report says 0 readings missing after the fix; the unit log shows 37 on its first day back | 3/3 | 3/3 | 3/3 | 3/3 |
| The internal policy says log every 60 s; site feedback, which overrides it, says 15 s | 1/3 | 3/3 | 1/3 | 3/3 |
| Meeting notes say the power switch became the output-discharge version; the BOM ordered one without discharge | 1/3 | 3/3 | 1/3 | 2/3 |
| The firmware waits 250 µs after switching on; the datasheet's turn-on time is 1,700 µs | 3/3 | 3/3 | 3/3 | 3/3 |
| The spec runs the converter at 500 SPS, which isn't a setting; the nearest below is 475 | 1/3 | 2/3 | 0/3 | 1/3 |
| **All six** | **12/18** | **15/18** | **11/18** | **15/18** |

Plain tools on the originals surfaced only the test-report contradiction, because the spec, BOM and deck are Office
files their Read tool can't open. With docrag, Haiku found every address fact in all three runs but twice answered
"do the two chips share an address?" with the shared address (0x48) instead of yes, so that verdict counts as wrong.
The other misses with docrag, for both models, were right answers cited to the wrong line (the converter's nearest
real speed, and once the switch's discharge feature). Trap values: none with docrag; Sonnet with plain tools on the Markdown used one
overridden logging interval.

## Reading it
- **docrag finds what the question doesn't name.** In the hard suite, plain tools on the Markdown often answered "not
  documented" for the meeting notes and the logging policies. The junior wording doesn't grep to them, and they sit
  in other categories (`internal/`, `feedback/`). With docrag, the facts from those documents were found in every
  run.
- **Cost.** docrag is cheaper per question than both plain-tools run types in the main and hard suites. On one-line
  lookups (the held-out suite) it is cheaper too, by a few hundredths of a cent; the floor there is docrag's tool
  definitions and skill text (about 1,100 tokens by a cl100k count, an estimate) on every call.
- **Without documents, the models know almost nothing here.** The no-tools run type gets only the "not documented"
  facts.
- **Grading rules matter.** Over this release the grader gained rules that every run type benefits from equally:
  - count words ("96 clock cycles" for 96);
  - units in a table column or header;
  - hex and binary addresses;
  - citations of a drawing's text block;
  - a bracketed explanation after a value;
  - yes/no read from the first word.

  Each was a correct, properly cited answer marked wrong. Plain tools on the Markdown gained the most. Earlier
  versions of this report overstated docrag's lead. Every number here is regraded with the final grader. To test any
  rule, regrade with `BENCH_REGRADE`.

## MCP or the command line through the agent's shell
Cloudflare's "Code Mode" proposes having agents write code against an API instead of calling MCP tools. The
nearest test without adding a sandbox to docrag is a run type where the agent drives the `docrag` CLI in its own
shell: Bash allowed only for plain `docrag ...` commands, plus Read to view the figure PNGs that `docrag image`
downloads, with the same skill text and the same server, 3 runs per question
(`eval/benchmark_v0.4_cli.json`, `eval/benchmark_v0.4_hard_cli.json`). The CLI runs used an earlier build
(`aa72a15a…`, recorded in the files) than the MCP runs (`aa070fbe…`, see Setup). Since then the reader's
rules for which figure a grep hit cites became stricter (only the document's own figures, never from code):

| Suite | Model | MCP | CLI through Bash |
|---|---|---|---|
| Main | Haiku | 89% · $0.0025 · 6.2 turns | 88% · $0.0046 · 11.5 turns |
| Main | Sonnet | 94% · $0.0251 · 4.6 turns | 93% · $0.0374 · 7.1 turns |
| Hard | Haiku | 96% · $0.0162 · 16.7 turns | 99% · $0.0188 · 19.8 turns |
| Hard | Sonnet | 96% · $0.1285 · 13.8 turns | 96% · $0.1519 · 15.7 turns |

The CLI reached about the same accuracy, but took more turns and cost 16–84% more. MCP stays the recommended
interface. The CLI works for agents that have a shell.

An earlier CLI run was lower: the shell refused piped commands, and `docrag image` printed only a temporary file
path, which agents then cited. The run above told the agent about the shell rule, and `docrag image` now prints the
store path beside the local file.

## The converters: Docling and docmill
docmill 0.3.0 release candidate 2 was tested as the experimental `converter = "docmill"` in two builds: default
(`901ed0ad…`, run with `DOCMILL_MODELS` set so it does OCR) and full (`528ce8c6…`, layout and OCR models built in).
Each build converted the whole corpus. The same docrag binary as the Docling results above (`aa070fbe…`) served each
store over MCP, with this release's writer. The suites are the same, with figure names mapped to each store. The
result files stay outside the repository, beside the docmill stores that regrading needs.

| Suite (MCP) | Haiku: Docling / default / full | Sonnet: Docling / default / full |
|---|---|---|
| Main | 89% / 90% / 92% | 94% / 94% / 94% |
| Held-out | 100% / 94% / 97% | 100% / 94% / 100% |
| Hard | 96% / 96% / 95% | 96% / 100% / 98% |
| Contradictions found (of 18) | 15 / 15 / 14 | 15 / 18 / 16 |
| Cost per question, main | $0.0025 / $0.0031 / $0.0030 | $0.0251 / $0.0225 / $0.0239 |

- **Answers:** both builds are within run-to-run noise of Docling. The hard-suite trap hits were Haiku answering
  "the documents agree" on H1, as on Docling. The held-out misses were single runs on the ADS1115 pin-1 drawing,
  which docmill renders with dot stipple where the PDF has hatching.
- **Speed:** on the docmill re-evaluation kit, the default build converts the 232-file battery about 36× faster
  than Docling and the full build about 10× faster (the kit shared the machine with a Rust build, so treat these
  as lower bounds). The two RP2040/RP2350 datasheets convert 97× and 11× faster.
- **New in rc2:** OCR of scanned pages and of words in raster figures (the scanned C83472 catalog went from 91 to
  about 10,000 words), and code listings as code blocks again (RP2040: 214 default and 219 full of Docling's 222).
  The rc1 table cells, CJK text, Latin-1 HTML and PHP-page fixes hold.
- **Fixed in docrag while testing:** docling-core printed docmill's private `docmill__*` metadata into the
  Markdown (about 500 stray `[2]` and `True` lines per store, rc1 included); the writer now drops it. OCR words in a
  scanned figure are listed as `> [text in figure, read by OCR: …]`.
- **Still wrong:** one RP2040 table (p.142) is fragmented, the pin-1 hatching renders as stipple, and speaker notes
  need docmill's `--speaker-notes`, which docrag doesn't pass.

Docling stays the default. docmill matches it on answers and is much faster, but it is a young, unpublished
project. See `docs/DEPLOYMENT.md`.

## Setup
- **Code under test.** The docrag binary is recorded by SHA-256 (`docrag_sha256`) in each result file. The docrag
  (MCP) runs of all three suites used binary `aa070fbe…` (code tree `ea6f798d…`), re-run after the reader change
  that corrected grep's page citations after a stray backtick (the binary before it cited the wrong page on about
  1,760 lines of the RP2350 datasheet). The release code changes only rarer Markdown cases: grep over every line of
  every document, all versions, in both benchmark stores gives the same output from `aa070fbe…` and from
  the final 0.4.0 reader built locally (`9a5595ea…`) on all but one of about 557,000 lines: a caption between two
  RP2350 figures (p.968) that the old reader cited to the wrong figure now names none. The council 31 reader
  (`819e592b…`) gives the same output as `9a5595ea…` on every image, figure, table, rule and backtick line of
  both stores (about 101,000 lines, 934 figure citations). The plain-tools and no-tools runs used the same runner and instructions and don't run docrag
  code; they come from the earlier run (`eval/benchmark_v0.4_native_plain.json`,
  `eval/benchmark_v0.4_heldout_plain.json`, and the plain-tools rows of `eval/benchmark_v0.4_hard.json`). The
  skill text is unchanged. Every result file records the
  grader that graded it (`regraded_with_grader_sha256`), the shipped `scripts/grader.py`.
- **Corpus:** every eval original converted with this release's Docling conversion, plus fixtures. The writer
  changed afterwards only in Markdown image import, GitHub import and repair, none of which these stores used for
  their PDF and Office documents. As a check, the release writer reconverted the TMP102 datasheet and reproduced
  the stored Markdown and every figure byte for byte:
  - The main and held-out suites use the RP2040, RP2350, ADS1115, TMP102 and TPS22916 datasheets, the enterprise
    Office documents, a 50k-row CSV, the PHP manual, and the fixtures from `scripts/setup_v2_eval_fixtures.py`.
  - The hard suite adds a fictional battery-logger project from `scripts/setup_hard_fixtures.py`: a design spec in
    two issues (DOCX), a five-sheet BOM (XLSX), a returns review (PPTX), a test report (PDF), a unit log (CSV),
    meeting notes, an internal policy and site feedback.
- **Models:** Claude Haiku 5.5 (medium effort) and Claude Sonnet 5.5 (low effort). Model IDs are recorded per run.
- **Run types:**
  - No tools.
  - Plain tools on the Markdown: Read, Grep and Glob over an uncompressed copy of the store.
  - Plain tools on the originals: the same tools over the original files, in the same category/vendor/tool/version
    folders. PDFs are cited by page.
  - docrag: only the read-only `docrag mcp` tools, backed by `docrag serve` on the compressed store.

  Every run type gets the same base instructions. docrag also gets the plugin's skill text, as a user with the
  plugin would.
- **Cost:** the `total_cost_usd` that `claude -p` reports for each run, averaged per question.
- **Grading** (`scripts/grader.py`, the same for every run type; its docstring lists every rule):
  - Exact values after unit normalisation. Hedges ("5 or 10", "about 4.7k") are wrong, and trap values are flagged.
  - A citation counts only if the cited lines, page or drawing contain the value.

## Limits
- **Small suites.** 21 questions in all. The same code varies by about 2 points between runs, so compare run types,
  and don't read the scores as general accuracy figures.
- **Tuning and the held-out check.** docrag's skill and tool text were tuned over several rounds against the main
  suite. The held-out suite was written by the tuning agent but never shown its results. The hard suite was written
  separately, by an agent that didn't see the skill or tool text. The grader was corrected after the held-out answers
  were seen (the rules above), so the held-out check is no longer fully blind.
- **Partly outside the repository.** The B3 questions use the fictional ACME fixtures and the vendors' datasheets.
  `scripts/bench_data.py` restores both stores byte for byte from the snapshot below, or rebuilds them closely
  from public downloads and the fixture scripts.
- **Not hermetic.** Runs used `claude -p` on a signed-in account without `--bare` (`"hermetic": false`). No docrag
  plugin or skill was installed at user level, and every run type used `--strict-mcp-config`.
- **The answer key is in the repository.** The plain-tools copies live outside the repository and their agents are
  never told its path; no answer mentions `eval/`.
- **Instructions differ by run type.** Part of docrag's result may come from its skill text. That is how the product
  ships, but it isn't a tools-only comparison.
- **Citation checks are a proxy.** A cited line can contain the value without the answer having read it.

## Files
The question suites are in the repository. The result files below are no longer tracked: they hold generated
answers and quoted corpus text. Earlier copies remain readable in the repository's history (up to commit
`441a0ce`), which was not rewritten. The current files are kept, with every original of both stores, in a snapshot
(`docrag-bench-data-20261214.tar.zst`, SHA-256 `9f7aee56…`) that `scripts/bench_data.py` unpacks, verifies and
restores the stores from byte for byte; the public originals are also listed with their URLs and hashes in
`eval/corpus_sources.json` (see "Benchmark data" in `docs/DEVELOPMENT.md`). Available on request.
- **Main suite:**
  - `eval/benchmark_v0.4.json` (docrag);
  - `eval/benchmark_v0.4_native_plain.json` (no tools, and plain tools on the Markdown and the originals).
- **Held-out:** `eval/benchmark_v0.4_heldout.json` (docrag) and `eval/benchmark_v0.4_heldout_plain.json`.
- **Hard:** `eval/benchmark_v0.4_hard.json` (all run types).
- **CLI through Bash:** `eval/benchmark_v0.4_cli.json` (main) and `eval/benchmark_v0.4_hard_cli.json` (hard).
- **Runner, regrading and store preparation:** "Benchmark" in `docs/DEVELOPMENT.md`.
