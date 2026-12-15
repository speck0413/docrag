#!/usr/bin/env python3
"""The docmill-default gate (AGENTS.md: whole-corpus benchmark scores within 1% of Docling): compare result files of
scripts/run_v2_3arm_bench.py, run on a Docling store and on the same store reconverted with docmill.

    uv run python scripts/bench_gap.py main=/r/docling_main.json:/r/docmill_main.json \\
        heldout=/r/docling_heldout.json:/r/docmill_heldout.json hard=/r/docling_hard.json:/r/docmill_hard.json

For each suite and model, and overall: the score (facts right and cited, as a share of facts asked, failed runs
left out), the gap in percentage points (docmill minus Docling), and the questions whose cited facts differ.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path


def tally(path: Path) -> dict:
    out: dict = defaultdict(lambda: {"cited": 0, "facts": 0, "failed": 0, "q": defaultdict(lambda: [0, 0])})
    for r in json.loads(path.read_text(encoding="utf-8"))["results"]:
        t = out[r["model"]]
        if r["failed"]:
            t["failed"] += 1
            continue
        t["cited"] += r["right_and_cited"]
        t["facts"] += r["facts_total"]
        t["q"][r["qid"]][0] += r["right_and_cited"]
        t["q"][r["qid"]][1] += r["facts_total"]
    return out


def pct(t: dict) -> float:
    return 100 * t["cited"] / t["facts"] if t["facts"] else float("nan")


def main() -> int:
    if len(sys.argv) < 2:
        sys.exit("Give suite=DOCLING.json:DOCMILL.json pairs.")
    total = {"docling": [0, 0], "docmill": [0, 0]}
    print("| Suite | Model | Docling | docmill | Gap (points) | Questions that differ (Docling -> docmill) |")
    print("|---|---|---:|---:|---:|---|")
    for arg in sys.argv[1:]:
        suite, pair = arg.split("=", 1)
        a, b = (tally(Path(p)) for p in pair.split(":", 1))
        for model in sorted(set(a) | set(b)):
            x, y = a[model], b[model]
            total["docling"][0] += x["cited"]
            total["docling"][1] += x["facts"]
            total["docmill"][0] += y["cited"]
            total["docmill"][1] += y["facts"]
            diff = [f"{q} {x['q'][q][0]}->{y['q'][q][0]}/{x['q'][q][1]}" for q in sorted(set(x["q"]) | set(y["q"]))
                    if x["q"][q][0] != y["q"][q][0]]
            failed = f" (failed runs {x['failed']}/{y['failed']})" if x["failed"] or y["failed"] else ""
            print(f"| {suite} | {model} | {pct(x):.1f}% ({x['cited']}/{x['facts']}) | {pct(y):.1f}% "
                  f"({y['cited']}/{y['facts']}) | {pct(y) - pct(x):+.1f}{failed} | {', '.join(diff) or '-'} |")
    d, m = (100 * c / f for c, f in total.values())
    print(f"| all | both | {d:.1f}% ({total['docling'][0]}/{total['docling'][1]}) | {m:.1f}% "
          f"({total['docmill'][0]}/{total['docmill'][1]}) | {m - d:+.1f} | |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
