"""Run Gemini 4 Hydrogen (Medium, High) and Claude Sonnet 5.5 (Low) across all 5 breaking-point
questions (B1-B5, including hint-free WLCSP bump-map visual geometry) against the live Rust
`--memory` server on 127.0.0.1:18324."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from run_3model_memdb_bench import SYS, grade

MODELS = [
    "Gemini 4 Hydrogen (Medium)",
    "Gemini 4 Hydrogen (High)",
    "Claude Sonnet 5.5 (Low)",
]


def run_agy_model(model: str, q: dict[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            "agy", "-p", f"{SYS}\n\nQuestion:\n{q['question']}",
            "--model", model,
            "--output-format", "json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ],
        capture_output=True, text=True, timeout=300,
    )
    wall = round(time.perf_counter() - t0, 2)
    ans = ""
    try:
        raw = proc.stdout.strip()
        d = json.loads(raw[raw.rfind("{"):] if "{" in raw else raw)
        ans = d.get("response", "") or ""
    except Exception:
        ans = proc.stdout.strip() or proc.stderr.strip()
    return {"model": model, "qid": q["id"], "wall_s": wall, **grade(ans, q), "answer_preview": ans[:300]}


def main() -> None:
    qs = json.loads(Path("eval/breaking_questions.json").read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(run_agy_model, m, q) for m in MODELS for q in qs]
        for fut in concurrent.futures.as_completed(futs):
            r = fut.result()
            results.append(r)
            print(
                f"  [{r['model']:26s}] {r['qid']:26s} "
                f"facts={r['facts_hit']:2d}/{r['facts_total']:2d} ({r['fact_pct']:5.1f}%) "
                f"wall={r['wall_s']:5.1f}s missed={r['missed']}",
                flush=True,
            )

    results.sort(key=lambda r: (r["model"], r["qid"]))
    Path("eval/results_effort_matrix.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    print("\n=== EFFORT MATRIX SUMMARY (11,949 docs / 165 MB, 39 facts incl. B5 bump map) ===")
    for m in MODELS:
        sub = [r for r in results if r["model"] == m]
        h = sum(r["facts_hit"] for r in sub)
        t = sum(r["facts_total"] for r in sub)
        wall = sum(r["wall_s"] for r in sub) / len(sub)
        b5 = next((r for r in sub if r["qid"] == "B5_bump_map_pitch"), None)
        b5_str = f"B5={b5['facts_hit']}/{b5['facts_total']}" if b5 else ""
        print(f"{m:28s} | facts={h:2d}/{t:2d} ({100*h/t:5.1f}%) | avg_wall={wall:5.1f}s | {b5_str}")


if __name__ == "__main__":
    main()
