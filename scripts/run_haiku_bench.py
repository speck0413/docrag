"""Run the same head-to-head benchmark (bash-grep vs lancedb-hybrid) using Claude Haiku via `claude -p`.

Uses parallel workers so all 10 questions x 2 arms finish quickly.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from run_bench import grade_answer

BASH_SYS = (
    "You are a technical documentation research assistant. Answer the user's question using ONLY "
    "facts verified from the canonical Markdown documentation under `corpus/md/`.\n"
    "Allowed approach: use Bash (`grep`, `sed`, `head`, `cat`, `awk`) or Read/Grep ONLY inside `corpus/md/`.\n"
    "Do NOT use `docrag search` or touch `corpus/.lancedb` or `corpus/raw`.\n"
    "Rules:\n"
    "1. `corpus/md/manifest.tsv` lists every document (doc_id, priority, category, vendor, tool, version, md_path, raw_path, title, headings).\n"
    "2. Priority hierarchy: `feedback/` (3.0) overrides `internal/` (2.0), which overrides `docs/` (1.0).\n"
    "3. Cite the exact relative `md_path` (e.g. `[docs/ti/ads1115/latest/ads1115.md:120-140]`) for every factual claim.\n"
    "4. Never guess or rely on memory."
)

LANCE_SYS = (
    "You are a technical documentation research assistant. Answer the user's question using ONLY "
    "facts verified from the LanceDB index at `corpus/.lancedb` and reading matched sections in `corpus/md/`.\n"
    "Workflow:\n"
    "1. Run `uv run docrag sources --json` to see indexed corpora.\n"
    "2. Run `uv run docrag search --json -k 6 \"query 1\" \"query 2\" ...` (batch 1-5 queries per call; supports --vendor/--tool/--category).\n"
    "3. Read full sections with `sed -n '<start>,<end>p' corpus/md/<md_path>` when needed.\n"
    "4. Priority hierarchy: `feedback/` (3.0) overrides `internal/` (2.0), which overrides `docs/` (1.0).\n"
    "5. Cite the exact relative `md_path` (e.g. `[docs/ti/ads1115/latest/ads1115.md:120-140]`) for every factual claim.\n"
    "Do NOT run raw `grep` across `corpus/md/` — use `uv run docrag search` for discovery."
)


def run_one_haiku(q: dict[str, Any], arm: str, model: str) -> dict[str, Any]:
    sys_prompt = BASH_SYS if arm == "bash-grep" else LANCE_SYS
    t0 = time.perf_counter()
    cmd = [
        "claude",
        "-p",
        q["question"],
        "--model",
        model,
        "--system-prompt",
        sys_prompt,
        "--output-format",
        "json",
        "--allowedTools",
        "Bash,Read,Grep,Glob" if arm == "bash-grep" else "Bash,Read",
        "--permission-mode",
        "bypassPermissions",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    elapsed = time.perf_counter() - t0
    answer = ""
    cost_usd = 0.0
    turns = 0
    in_tok = 0
    out_tok = 0
    try:
        data = json.loads(proc.stdout)
        answer = data.get("result", "") or ""
        cost_usd = float(data.get("total_cost_usd", 0.0) or 0.0)
        turns = int(data.get("num_turns", 0) or 0)
        usage = data.get("usage", {}) or {}
        in_tok = int(usage.get("input_tokens", 0) or 0) + int(usage.get("cache_read_input_tokens", 0) or 0) + int(usage.get("cache_creation_input_tokens", 0) or 0)
        out_tok = int(usage.get("output_tokens", 0) or 0)
    except Exception:
        answer = proc.stdout.strip() or proc.stderr.strip()

    grade = grade_answer(answer, q)
    return {
        "qid": q["id"],
        "category": q["category"],
        "hops": q["hops"],
        "arm": arm,
        "model": model,
        "turns": turns,
        "prompt_tokens": in_tok,
        "completion_tokens": out_tok,
        "cost_usd": round(cost_usd, 5),
        "elapsed_s": round(elapsed, 2),
        "answer": answer,
        **grade,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--eval", type=Path, default=Path("eval/questions.json"))
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--arms", nargs="+", default=["bash-grep", "lancedb-hybrid"])
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", type=Path, default=Path("eval/results_haiku.json"))
    args = ap.parse_args()

    questions = json.loads(args.eval.read_text(encoding="utf-8"))
    jobs = [(q, arm) for arm in args.arms for q in questions]
    results: list[dict[str, Any]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(run_one_haiku, q, arm, args.model): (q["id"], arm) for q, arm in jobs}
        for fut in concurrent.futures.as_completed(futs):
            rec = fut.result()
            results.append(rec)
            status = "PASS" if rec["passed"] else "FAIL"
            print(
                f"  [{status}] {rec['arm']:14s} {rec['qid']:18s} "
                f"facts={rec['facts_hit']}/{rec['facts_total']} "
                f"cites={len(rec['valid_cites'])}/{len(rec['valid_cites'])+len(rec['invalid_cites'])} "
                f"turns={rec['turns']} cost=${rec['cost_usd']:.4f} wall={rec['elapsed_s']}s",
                flush=True,
            )
            if rec["facts_missed"] or rec["invalid_cites"]:
                print(f"         missed={rec['facts_missed']} bad_cites={rec['invalid_cites']}", flush=True)

    results.sort(key=lambda r: (r["arm"], r["qid"]))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")

    print("\n================ HAIKU SUMMARY ================")
    for arm in args.arms:
        sub = [r for r in results if r["arm"] == arm]
        n = len(sub)
        passes = sum(1 for r in sub if r["passed"])
        tot_hit = sum(r["facts_hit"] for r in sub)
        tot_facts = sum(r["facts_total"] for r in sub)
        tot_cost = sum(r["cost_usd"] for r in sub)
        avg_turns = sum(r["turns"] for r in sub) / n
        avg_wall = sum(r["elapsed_s"] for r in sub) / n
        print(
            f"{arm:16s} | pass={passes}/{n} ({100*passes/n:.1f}%) | "
            f"facts={tot_hit}/{tot_facts} ({100*tot_hit/tot_facts:.1f}%) | "
            f"avg_turns={avg_turns:.1f} | total_cost=${tot_cost:.4f} | avg_wall={avg_wall:.1f}s"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
