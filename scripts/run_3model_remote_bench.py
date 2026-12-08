"""3-Model Breaking-Point Benchmark — 100% of commands routed through `docrag --config docrag.remote.toml`
over HTTP 127.0.0.1:18321 loopback against the 11,948-doc / 165 MB corpus.

Models:
  1. Claude Haiku (`claude -p --model haiku`)
  2. Gemini 4 Hydrogen (Low) (`agy -p --model "Gemini 4 Hydrogen (Low)"`)
  3. qwen4-35b-a3b (`http://127.0.0.1:18764/v1` on homeai)

Arms:
  - remote-grep: `docrag --config docrag.remote.toml sources|grep|read` (ZERO DB)
  - remote-lancedb: `docrag --config docrag.remote.toml sources|search|read` (LanceDB FTS)
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from openai import OpenAI

CFG = "docrag.remote.toml"

REMOTE_GREP_SYS = (
    "You are a technical documentation research assistant. You MUST access all documentation "
    "EXCLUSIVELY through `uv run docrag --config docrag.remote.toml` commands (which talk to "
    "the remote docrag server over HTTP). Do NOT read or grep any local files under `corpus*` directly.\n"
    "Allowed commands:\n"
    "  uv run docrag --config docrag.remote.toml sources [--filter <text>]\n"
    "  uv run docrag --config docrag.remote.toml grep \"<pattern>\" [--vendor rpi|php|acme] [-n 40]\n"
    "  uv run docrag --config docrag.remote.toml read <md_path> --start <N> --end <M>\n"
    "Cite every exact relative path and page/line number. Never guess."
)

REMOTE_LANCE_SYS = (
    "You are a technical documentation research assistant. You MUST access all documentation "
    "EXCLUSIVELY through `uv run docrag --config docrag.remote.toml` commands (which talk to "
    "the remote docrag server over HTTP). Do NOT read or grep any local files under `corpus*` directly.\n"
    "Allowed commands:\n"
    "  uv run docrag --config docrag.remote.toml sources\n"
    "  uv run docrag --config docrag.remote.toml search --bm25-only --json -k 6 [--vendor rpi|php|acme] \"q1\" \"q2\" ...\n"
    "  uv run docrag --config docrag.remote.toml read <md_path> --start <N> --end <M>\n"
    "  uv run docrag --config docrag.remote.toml grep \"<pattern>\" --vendor acme   (only for exact 50k CSV rows)\n"
    "Cite every exact relative path and page/line number. Never guess."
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


def run_claude_haiku(q: dict[str, Any], arm: str) -> dict[str, Any]:
    sys_p = REMOTE_GREP_SYS if arm == "remote-grep" else REMOTE_LANCE_SYS
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            "claude", "-p", q["question"],
            "--model", "haiku",
            "--system-prompt", sys_p,
            "--output-format", "json",
            "--allowedTools", "Bash",
            "--permission-mode", "bypassPermissions",
        ],
        capture_output=True, text=True, timeout=240,
    )
    wall = round(time.perf_counter() - t0, 2)
    ans, cost, turns = "", 0.0, 0
    try:
        d = json.loads(proc.stdout)
        ans = d.get("result", "") or ""
        cost = float(d.get("total_cost_usd", 0.0) or 0.0)
        turns = int(d.get("num_turns", 0) or 0)
    except Exception:
        ans = proc.stdout.strip() or proc.stderr.strip()
    return {"model": "haiku", "arm": arm, "qid": q["id"], "turns": turns, "cost_usd": round(cost, 4), "wall_s": wall, **grade(ans, q)}


def run_gemini_hydrogen(q: dict[str, Any], arm: str) -> dict[str, Any]:
    sys_p = REMOTE_GREP_SYS if arm == "remote-grep" else REMOTE_LANCE_SYS
    prompt = f"{sys_p}\n\nQuestion:\n{q['question']}"
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            "agy", "-p", prompt,
            "--model", "Gemini 4 Hydrogen (Low)",
            "--output-format", "json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ],
        capture_output=True, text=True, timeout=240,
    )
    wall = round(time.perf_counter() - t0, 2)
    ans, turns, tot_tok = "", 0, 0
    try:
        # agy may emit non-JSON prefix lines before final JSON object
        raw = proc.stdout.strip()
        jstart = raw.rfind("{")
        d = json.loads(raw[jstart:] if jstart >= 0 else raw)
        ans = d.get("response", "") or ""
        turns = int(d.get("num_turns", 0) or 0)
        tot_tok = int((d.get("usage") or {}).get("total_tokens", 0) or 0)
    except Exception:
        ans = proc.stdout.strip() or proc.stderr.strip()
    return {"model": "gemini-hydrogen-low", "arm": arm, "qid": q["id"], "turns": turns, "tokens": tot_tok, "wall_s": wall, **grade(ans, q)}


def _exec_docrag(argv: list[str]) -> str:
    proc = subprocess.run(["uv", "run", "docrag", "--config", CFG, *argv], capture_output=True, text=True, timeout=60)
    return (proc.stdout or proc.stderr)[:12000]


def run_qwen4(q: dict[str, Any], arm: str) -> dict[str, Any]:
    client = OpenAI(base_url="http://127.0.0.1:18764/v1", api_key="none", timeout=180.0)
    grep_tools = [
        {"type": "function", "function": {"name": "docrag_sources", "description": "Remote docrag sources", "parameters": {"type": "object", "properties": {"filter_text": {"type": "string"}}}}},
        {"type": "function", "function": {"name": "docrag_grep", "description": "Remote docrag grep over 11,948 docs", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "vendor": {"type": "string"}, "max_count": {"type": "integer", "default": 35}}, "required": ["pattern"]}}},
        {"type": "function", "function": {"name": "docrag_read", "description": "Remote docrag read line range", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer", "default": 1}, "end": {"type": "integer", "default": 120}}, "required": ["path"]}}},
    ]
    lance_tools = [
        grep_tools[0],
        {"type": "function", "function": {"name": "docrag_search", "description": "Remote docrag LanceDB FTS batch search (1-5 queries)", "parameters": {"type": "object", "properties": {"queries": {"type": "array", "items": {"type": "string"}}, "vendor": {"type": "string"}, "top_k": {"type": "integer", "default": 6}}, "required": ["queries"]}}},
        grep_tools[2],
        grep_tools[1],
    ]
    tools = grep_tools if arm == "remote-grep" else lance_tools
    sys_p = REMOTE_GREP_SYS if arm == "remote-grep" else REMOTE_LANCE_SYS
    msgs: list[dict[str, Any]] = [{"role": "system", "content": sys_p}, {"role": "user", "content": q["question"]}]
    t0 = time.perf_counter()
    turns, tot_tok = 0, 0
    ans = ""
    for turn in range(1, 15):
        turns = turn
        resp = client.chat.completions.create(model="qwen4-35b-a3b", temperature=0.0, max_tokens=2048, messages=msgs, tools=tools, tool_choice="auto")
        if resp.usage:
            tot_tok += (resp.usage.prompt_tokens or 0) + (resp.usage.completion_tokens or 0)
        msg = resp.choices[0].message
        if msg.tool_calls:
            msgs.append({"role": "assistant", "content": msg.content or "", "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
            for tc in msg.tool_calls:
                args = json.loads(tc.function.arguments or "{}")
                fn = tc.function.name
                if fn == "docrag_sources":
                    argv = ["sources"] + (["--filter", args["filter_text"]] if args.get("filter_text") else [])
                elif fn == "docrag_grep":
                    argv = ["grep", args["pattern"], "-n", str(args.get("max_count", 35))] + (["--vendor", args["vendor"]] if args.get("vendor") else [])
                elif fn == "docrag_read":
                    argv = ["read", args["path"], "--start", str(args.get("start", 1)), "--end", str(args.get("end", 120))]
                elif fn == "docrag_search":
                    argv = ["search", "--bm25-only", "--json", "-k", str(args.get("top_k", 6))] + (["--vendor", args["vendor"]] if args.get("vendor") else []) + list(args["queries"][:5])
                else:
                    argv = ["sources"]
                msgs.append({"role": "tool", "tool_call_id": tc.id, "content": _exec_docrag(argv)})
        else:
            ans = (msg.content or "").strip()
            break
    wall = round(time.perf_counter() - t0, 2)
    return {"model": "qwen4-35b-a3b", "arm": arm, "qid": q["id"], "turns": turns, "tokens": tot_tok, "wall_s": wall, **grade(ans, q)}


def main() -> None:
    qs = json.loads(Path("eval/breaking_questions.json").read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []

    def run_qwen_all() -> list[dict[str, Any]]:
        out = []
        for arm in ("remote-grep", "remote-lancedb"):
            for q in qs:
                r = run_qwen4(q, arm)
                print(f"  [qwen4         | {arm:14s}] {r['qid']:26s} facts={r['facts_hit']:2d}/{r['facts_total']:2d} ({r['fact_pct']:5.1f}%) turns={r['turns']:2d} wall={r['wall_s']:5.1f}s missed={r['missed']}", flush=True)
                out.append(r)
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = []
        # Run qwen4 sequentially on 1 worker (shared local GPU) while Haiku + Gemini run in parallel!
        futs.append(ex.submit(run_qwen_all))
        for arm in ("remote-grep", "remote-lancedb"):
            for q in qs:
                futs.append(ex.submit(run_claude_haiku, q, arm))
                futs.append(ex.submit(run_gemini_hydrogen, q, arm))

        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            if isinstance(res, list):
                results.extend(res)
            else:
                results.append(res)
                print(f"  [{res['model']:13s} | {res['arm']:14s}] {res['qid']:26s} facts={res['facts_hit']:2d}/{res['facts_total']:2d} ({res['fact_pct']:5.1f}%) turns={res['turns']:2d} wall={res['wall_s']:5.1f}s missed={res['missed']}", flush=True)

    results.sort(key=lambda r: (r["model"], r["arm"], r["qid"]))
    Path("eval/results_3model_remote.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    print("\n================ 3-MODEL REMOTE LOOPBACK SUMMARY (11,948 docs / 165 MB) ================")
    for model in ("haiku", "gemini-hydrogen-low", "qwen4-35b-a3b"):
        for arm in ("remote-grep", "remote-lancedb"):
            sub = [r for r in results if r["model"] == model and r["arm"] == arm]
            if not sub:
                continue
            h = sum(r["facts_hit"] for r in sub)
            t = sum(r["facts_total"] for r in sub)
            turns = sum(r["turns"] for r in sub) / len(sub)
            wall = sum(r["wall_s"] for r in sub) / len(sub)
            print(f"{model:20s} | {arm:14s} | facts={h:2d}/{t:2d} ({100*h/t:5.1f}%) | avg_turns={turns:4.1f} | avg_wall={wall:5.1f}s")


if __name__ == "__main__":
    main()
