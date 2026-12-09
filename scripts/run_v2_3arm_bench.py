#!/usr/bin/env python3
"""Hermetic 3-arm benchmark runner (Sections 13 & 14):
  1. control:     cwd=/tmp/hermetic_empty, --tools "" (zero tools, zero internet, zero files)
  2. native:      cwd=corpus_large/md, --tools "Read,Grep,Glob" (no Bash, no web, no docrag)
  3. docrag_mcp:  cwd=/tmp/hermetic_empty, --tools "" + --strict-mcp-config (ONLY Rust `docrag mcp`,
                  zero Bash, zero internet, zero local filesystem; figures returned as MCP image content)

Uses deterministic structured JSON grading + wrong-value checks + citation verification (`scripts/grader.py`).
"""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, "scripts")
from grader import build_json_instruction, grade_structured

REPO = Path("/home/speck/Documents/projects/docling-rag")
SKILL_TEXT = (REPO / "skills" / "docrag-bash" / "SKILL.md").read_text(encoding="utf-8")


def main() -> None:
    empty_dir = Path("/tmp/hermetic_empty")
    empty_dir.mkdir(parents=True, exist_ok=True)

    # Start pure-Rust --memory HTTP server on 18330 serving all 12,010 docs (including new v2 fixtures)
    snap = Path("/tmp/v2_bench_store.docrag.zst")
    snap.unlink(missing_ok=True)
    srv = subprocess.Popen(
        [str(REPO / "target/release/docrag"), "serve", "--memory", "--md", str(REPO / "corpus_large/md"), "--snapshot", str(snap), "--host", "127.0.0.1", "--port", "18330"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    for _ in range(80):
        try:
            urllib.request.urlopen("http://127.0.0.1:18330/v1/health", timeout=1)
            break
        except Exception:
            time.sleep(0.25)

    # Config & strict MCP config pointing ONLY to Rust `docrag mcp` backed by 127.0.0.1:18330
    cfg_p = Path("/tmp/docrag_v2_hermetic.toml")
    cfg_p.write_text('mode = "remote"\nserver_url = "http://127.0.0.1:18330"\nallow_upload = false\n', encoding="utf-8")
    mcp_cfg = Path("/tmp/docrag_v2_mcp.json")
    mcp_cfg.write_text(json.dumps({
        "mcpServers": {
            "docrag": {
                "command": str(REPO / "target/release/docrag"),
                "args": ["--config", str(cfg_p), "mcp"],
            }
        }
    }), encoding="utf-8")

    qs = json.loads((REPO / "eval/v2_benchmark_suite.json").read_text(encoding="utf-8"))
    md_root = REPO / "corpus_large/md"

    def run_one(model_label: str, model: str, effort: str, arm: str, q: dict) -> dict:
        prompt = q["question"] + build_json_instruction(q)
        cmd = [
            "claude", "-p", prompt,
            "--model", model,
            "--effort", effort,
            "--output-format", "json",
            "--permission-mode", "bypassPermissions",
        ]
        if arm == "control":
            cwd = empty_dir
            cmd += ["--tools", "", "--system-prompt", "Answer strictly from your own knowledge. No tools are available. Use NOT_DOCUMENTED if unsure."]
        elif arm == "native":
            cwd = md_root
            cmd += ["--tools", "Read,Grep,Glob", "--system-prompt", "Search the local documentation files in this directory using Read, Grep, and Glob only. Cite exact relative paths and follow the JSON output schema."]
        else:  # docrag_mcp (100% hermetic docrag-only!)
            cwd = empty_dir
            cmd += [
                "--tools", "",
                "--mcp-config", str(mcp_cfg),
                "--strict-mcp-config",
                "--system-prompt",
                "You ONLY have access to the `docrag` MCP tools (ls, sources, find, stat, grep, read, image). "
                "Follow these rules strictly:\n\n" + SKILL_TEXT,
            ]

        t0 = time.perf_counter()
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=240)
        wall = round(time.perf_counter() - t0, 2)
        ans, cost, turns = "", 0.0, 0
        try:
            d = json.loads(proc.stdout)
            ans = d.get("result", "") or ""
            cost = float(d.get("total_cost_usd", 0.0) or 0.0)
            turns = int(d.get("num_turns", 0) or 0)
        except Exception:
            ans = proc.stdout.strip() or proc.stderr.strip()
        g = grade_structured(ans, q, md_root=md_root)
        return {
            "model": model_label, "arm": arm, "qid": q["id"], "bucket": q["bucket"], "variant": q["variant"],
            "turns": turns, "cost_usd": round(cost, 4), "wall_s": wall, "answer": ans, **g,
        }

    results = []
    configs = [
        ("haiku (medium)", "haiku", "medium"),
        ("sonnet (low)", "sonnet", "low"),
    ]
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = [
                ex.submit(run_one, lbl, m, eff, arm, q)
                for lbl, m, eff in configs
                for arm in ("control", "native", "docrag_mcp")
                for q in qs
            ]
            for fut in concurrent.futures.as_completed(futs):
                r = fut.result()
                results.append(r)
                print(
                    f"  [{r['model']:14s} | {r['arm']:10s}] {r['qid']:30s} "
                    f"cited={r['right_and_cited']}/{r['facts_total']} raw={r['total_right']}/{r['facts_total']} "
                    f"forb={len(r['forbidden_hit'])} wall={r['wall_s']:5.1f}s",
                    flush=True,
                )
    finally:
        srv.terminate()
        srv.wait(timeout=5)
        snap.unlink(missing_ok=True)
        cfg_p.unlink(missing_ok=True)
        mcp_cfg.unlink(missing_ok=True)

    results.sort(key=lambda r: (r["model"], r["arm"], r["qid"]))
    (REPO / "eval/results_v2_3arm_hermetic.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    print("\n=== HERMETIC 3-ARM BENCHMARK SUMMARY (50 Structured Facts, Exact Match + Citation Verification) ===")
    buckets = ["private", "image", "public", "not_in_docs"]
    print("| Model | Arm | Right & Cited (50) | Right Uncited | Forbidden Hits | Private (19) | Image (23) | Public (6) | Not-in-Docs (2) | Avg Wall | Cost |")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for lbl, _, _ in configs:
        for arm in ("control", "native", "docrag_mcp"):
            sub = [r for r in results if r["model"] == lbl and r["arm"] == arm]
            rc = sum(r["right_and_cited"] for r in sub)
            ru = sum(r["right_uncited"] for r in sub)
            tot = sum(r["facts_total"] for r in sub)
            fb = sum(len(r["forbidden_hit"]) for r in sub)
            w = sum(r["wall_s"] for r in sub) / len(sub)
            c = sum(r["cost_usd"] for r in sub)
            b_cells = []
            for b in buckets:
                bs = [r for r in sub if r["bucket"] == b]
                brc = sum(r["right_and_cited"] for r in bs)
                bt = sum(r["facts_total"] for r in bs)
                b_cells.append(f"{brc}/{bt}")
            print(f"| **{lbl}** | `{arm}` | **{rc}/{tot} ({100*rc/tot:.1f}%)** | {ru} | {fb} | " + " | ".join(b_cells) + f" | {w:.1f}s | ${c:.4f} |")


if __name__ == "__main__":
    main()
