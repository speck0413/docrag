#!/usr/bin/env python3
"""Hermetic 3-arm benchmark over eval/v2_benchmark_suite.json.

  control     no tools at all
  native      Read/Grep/Glob over corpus_large/md (no Bash, no web, no docrag)
  docrag_mcp  only the read-only `docrag mcp` server, backed by a local `docrag serve`

Every arm runs `claude --bare` (no CLAUDE.md, memory, hooks or plugins) with `--strict-mcp-config`
(no MCP server except the one the arm names), from an empty folder unless the arm reads files, and
with the same base instructions; the docrag arm adds the docrag skill. `--bare` authenticates only
with ANTHROPIC_API_KEY. Grading is deterministic (scripts/grader.py).
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
from grader import build_json_instruction, grade_structured  # noqa: E402

DOCRAG = REPO / "target" / "release" / "docrag"
MD_ROOT = Path(os.environ.get("BENCH_MD") or REPO / "corpus_large" / "md")
SKILL_TEXT = (REPO / "plugin" / "skills" / "docrag" / "SKILL.md").read_text(encoding="utf-8")
PORT = 18330
BASE = ("Answer the question using only what you can verify with the tools you have. "
        "Use NOT_DOCUMENTED for any fact you cannot find. Follow the JSON output schema exactly.")
ARMS = ("control", "native", "docrag_mcp")
CONFIGS = [("haiku (medium)", "haiku", "medium"), ("sonnet (low)", "sonnet", "low")]
if os.environ.get("BENCH_MODELS"):
    CONFIGS = [c for c in CONFIGS if c[1] in os.environ["BENCH_MODELS"].split(",")]
# --bare (no CLAUDE.md, memory, hooks, plugins) needs ANTHROPIC_API_KEY. Without one, fall back to the signed-in
# account and only local settings of the empty run folder; results are then marked not fully hermetic.
BARE = bool(os.environ.get("ANTHROPIC_API_KEY"))


def main() -> None:
    if not BARE:
        print("warning: ANTHROPIC_API_KEY not set; running without --bare (not fully hermetic)", flush=True)
    work = Path(tempfile.mkdtemp(prefix="docrag-bench-"))
    empty = work / "empty"
    empty.mkdir()
    no_mcp = work / "no_mcp.json"
    no_mcp.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    cfg = work / "docrag.toml"
    cfg.write_text(f'mode = "remote"\nserver_url = "http://127.0.0.1:{PORT}"\n', encoding="utf-8")
    docrag_mcp = work / "docrag_mcp.json"
    docrag_mcp.write_text(json.dumps({"mcpServers": {"docrag": {
        "command": str(DOCRAG), "args": ["--config", str(cfg), "mcp"]}}}), encoding="utf-8")

    srv = subprocess.Popen([str(DOCRAG), "serve", "--md", str(MD_ROOT), "--host", "127.0.0.1", "--port", str(PORT)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, cwd=empty)
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/v1/health", timeout=1)
            break
        except OSError:
            time.sleep(0.25)
    else:
        srv.terminate()
        sys.exit("docrag serve did not start")

    qs = json.loads((REPO / "eval" / "v2_benchmark_suite.json").read_text(encoding="utf-8"))

    def run_one(label: str, model: str, effort: str, arm: str, q: dict) -> dict:
        cmd = ["claude", *(["--bare"] if BARE else ["--setting-sources", "local"]), "-p", q["question"] + build_json_instruction(q), "--model", model,
               "--effort", effort, "--output-format", "json", "--permission-mode", "bypassPermissions",
               "--strict-mcp-config"]
        if arm == "control":
            cwd, cmd = empty, cmd + ["--tools", "", "--mcp-config", str(no_mcp), "--system-prompt", BASE]
        elif arm == "native":
            cwd, cmd = MD_ROOT, cmd + ["--tools", "Read,Grep,Glob", "--mcp-config", str(no_mcp), "--system-prompt", BASE]
        else:
            cwd, cmd = empty, cmd + ["--tools", "", "--mcp-config", str(docrag_mcp),
                                     "--system-prompt", BASE + "\n\n" + SKILL_TEXT]
        t0 = time.perf_counter()
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)
        wall = round(time.perf_counter() - t0, 2)
        try:
            d = json.loads(proc.stdout)
            ans, cost, turns = d.get("result") or "", float(d.get("total_cost_usd") or 0), int(d.get("num_turns") or 0)
        except ValueError:
            ans, cost, turns = proc.stdout.strip() or proc.stderr.strip(), 0.0, 0
        return {"model": label, "arm": arm, "qid": q["id"], "bucket": q["bucket"], "variant": q["variant"],
                "turns": turns, "cost_usd": round(cost, 4), "wall_s": wall, "answer": ans,
                **grade_structured(ans, q, md_root=MD_ROOT)}

    results = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(run_one, lbl, m, eff, arm, q) for lbl, m, eff in CONFIGS for arm in ARMS for q in qs]
            for fut in concurrent.futures.as_completed(futs):
                r = fut.result()
                results.append(r)
                print(f"  [{r['model']:14s} | {r['arm']:10s}] {r['qid']:30s} cited={r['right_and_cited']}/"
                      f"{r['facts_total']} raw={r['total_right']}/{r['facts_total']} forb={len(r['forbidden_hit'])} "
                      f"wall={r['wall_s']:5.1f}s", flush=True)
    finally:
        srv.terminate()
        srv.wait(timeout=5)

    results.sort(key=lambda r: (r["model"], r["arm"], r["qid"]))
    out = REPO / "eval" / f"results_v2_3arm_{'bare' if BARE else 'oauth'}.json"
    out.write_text(json.dumps({"hermetic": BARE, "md_root": str(MD_ROOT), "results": results}, indent=2), encoding="utf-8")
    buckets = sorted({q["bucket"] for q in qs})
    print("\n| Model | Arm | Right & cited | Right uncited | Trap hits | " + " | ".join(buckets) + " | Avg wall | Cost |")
    print("|---|---|---:|---:|---:|" + "---:|" * len(buckets) + "---:|---:|")
    for lbl, _, _ in CONFIGS:
        for arm in ARMS:
            sub = [r for r in results if r["model"] == lbl and r["arm"] == arm]
            if not sub:
                continue
            tot = sum(r["facts_total"] for r in sub)
            rc = sum(r["right_and_cited"] for r in sub)
            cells = []
            for b in buckets:
                bs = [r for r in sub if r["bucket"] == b]
                cells.append(f"{sum(r['right_and_cited'] for r in bs)}/{sum(r['facts_total'] for r in bs)}")
            print(f"| {lbl} | `{arm}` | {rc}/{tot} ({100 * rc / tot:.1f}%) | {sum(r['right_uncited'] for r in sub)} | "
                  f"{sum(len(r['forbidden_hit']) for r in sub)} | " + " | ".join(cells) +
                  f" | {sum(r['wall_s'] for r in sub) / len(sub):.1f}s | ${sum(r['cost_usd'] for r in sub):.4f} |")


if __name__ == "__main__":
    main()
