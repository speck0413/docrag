"""Breaking-point head-to-head on the 11,948-doc / 165 MB corpus:
Arm A: bash-grep only (grep/sed/manifest over corpus_large/md)
Arm B: lancedb-fts (LanceDB Tantivy BM25 over 16,652 chunks + read_md + CSV grep)
Runs Claude Haiku in parallel across all 4 brutal breaking-point questions (36 facts).
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

MD_ROOT = Path("corpus_large/md")
DB_DIR = Path("corpus_large/.lancedb_fts")

BASH_SYS = (
    "You are a technical documentation research assistant working on a 11,948-document store "
    "under `corpus_large/md/` (11,919 PHP 8.4 manual files, 615-page RP2040 datasheet split into "
    "25-page `.md` files under `docs/rpi/rp2040/latest/`, and heavy enterprise DOCX/PPTX/XLSX/CSV "
    "under `docs/acme/enterprise-suite/rev3/`).\n"
    "Use ONLY Bash (`grep`, `sed`, `awk`, `head`, `ls`) or Read/Grep inside `corpus_large/md/`.\n"
    "Do NOT touch `corpus_large/.lancedb_fts` or `corpus_large/raw`.\n"
    "Cite every exact `.md` / `.csv` relative path and page/line number. Never guess."
)

LANCE_SYS = (
    "You are a technical documentation research assistant working on a 11,948-document store "
    "indexed in LanceDB FTS (`corpus_large/.lancedb_fts`) over `corpus_large/md/`.\n"
    "Use `uv run python scripts/fts_query.py \"query 1\" \"query 2\" ...` (accepts 1-5 queries in "
    "one call, optional `--vendor rpi|php|acme`, returns ranked top-6 chunks with md_path & line "
    "ranges) to locate relevant sections quickly, then read sections with `sed -n '<s,e>p' corpus_large/md/<path>` "
    "(and `grep` only for exact rows inside the 50,000-row CSV if needed).\n"
    "Cite every exact `.md` / `.csv` relative path and page/line number. Never guess."
)


def grade(answer: str, q: dict[str, Any]) -> dict[str, Any]:
    hit, missed = [], []
    for f in q["required_facts"]:
        if re.search(f["pattern"], answer, re.IGNORECASE | re.DOTALL):
            hit.append(f["id"])
        else:
            missed.append(f["id"])
    return {
        "facts_hit": len(hit),
        "facts_total": len(q["required_facts"]),
        "fact_pct": round(100.0 * len(hit) / len(q["required_facts"]), 1),
        "missed": missed,
    }


def run_one(q: dict[str, Any], arm: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    cmd = [
        "claude", "-p", q["question"],
        "--model", "haiku",
        "--system-prompt", BASH_SYS if arm == "bash-grep" else LANCE_SYS,
        "--output-format", "json",
        "--allowedTools", "Bash,Read,Grep,Glob" if arm == "bash-grep" else "Bash,Read",
        "--permission-mode", "bypassPermissions",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    wall = round(time.perf_counter() - t0, 2)
    answer, cost, turns = "", 0.0, 0
    try:
        d = json.loads(proc.stdout)
        answer = d.get("result", "") or ""
        cost = float(d.get("total_cost_usd", 0.0) or 0.0)
        turns = int(d.get("num_turns", 0) or 0)
    except Exception:
        answer = proc.stdout.strip() or proc.stderr.strip()

    g = grade(answer, q)
    return {"arm": arm, "qid": q["id"], "turns": turns, "cost_usd": round(cost, 4), "wall_s": wall, **g, "answer": answer}


def main() -> None:
    qs = json.loads(Path("eval/breaking_questions.json").read_text(encoding="utf-8"))
    jobs = [(q, arm) for arm in ("bash-grep", "lancedb-fts") for q in qs]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(run_one, q, arm) for q, arm in jobs]
        for fut in concurrent.futures.as_completed(futs):
            r = fut.result()
            results.append(r)
            print(
                f"  [{r['arm']:11s}] {r['qid']:26s} "
                f"facts={r['facts_hit']:2d}/{r['facts_total']:2d} ({r['fact_pct']:5.1f}%) "
                f"turns={r['turns']:2d} cost=${r['cost_usd']:.4f} wall={r['wall_s']:5.1f}s "
                f"missed={r['missed']}",
                flush=True,
            )

    results.sort(key=lambda r: (r["arm"], r["qid"]))
    Path("eval/results_breaking_haiku.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print("\n=== BREAKING-POINT SUMMARY (11,948 docs / 165 MB, Claude Haiku) ===")
    for arm in ("bash-grep", "lancedb-fts"):
        sub = [r for r in results if r["arm"] == arm]
        h = sum(r["facts_hit"] for r in sub)
        t = sum(r["facts_total"] for r in sub)
        c = sum(r["cost_usd"] for r in sub)
        turns = sum(r["turns"] for r in sub) / len(sub)
        wall = sum(r["wall_s"] for r in sub) / len(sub)
        print(f"{arm:12s} | facts={h}/{t} ({100*h/t:.1f}%) | avg_turns={turns:.1f} | cost=${c:.4f} | avg_wall={wall:.1f}s")


if __name__ == "__main__":
    main()
