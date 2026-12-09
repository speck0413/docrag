"""3-Model Batched Benchmark against the 100% pure-Rust in-memory DB server (`docrag serve --memory`)
serving all 11,948 docs (165 MB raw -> 25.2 MB RAM -> 5.8 MB zstd snapshot) on 127.0.0.1:18324.

All 3 models (Claude Haiku, Gemini 4 Hydrogen Low, qwen4-35b-a3b) use ONLY batched Rust `docrag`:
  docrag --config docrag.mem.toml grep "p1" "p2" "p3" ... [--vendor ...] [-C 2] [--per-file 15]
  docrag --config docrag.mem.toml read "path1:start-end" "path2:start-end" ...
  docrag --config docrag.mem.toml find "q1" "q2" ...
  docrag --config docrag.mem.toml sources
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

BIN = "./target/release/docrag"
CFG = "docrag.mem.toml"

SYS = (
    "You are a technical documentation research assistant. Access all documentation EXCLUSIVELY "
    "through `./target/release/docrag --config docrag.mem.toml` (do NOT touch local `corpus*` files directly).\n"
    "Use `docrag` like standard Bash filesystem tools (batch multiple args in one call):\n"
    "  ./target/release/docrag --config docrag.mem.toml ls [dir1 dir2 ...]\n"
    "  ./target/release/docrag --config docrag.mem.toml sources\n"
    "  ./target/release/docrag --config docrag.mem.toml find \"q1\" \"q2\"\n"
    "  ./target/release/docrag --config docrag.mem.toml stat path1 path2\n"
    "  ./target/release/docrag --config docrag.mem.toml grep \"p1\" \"p2\" [--vendor v] [-l|-c] [-C N]\n"
    "  ./target/release/docrag --config docrag.mem.toml read \"path1:a-b\" \"path2\"\n"
    "  ./target/release/docrag --config docrag.mem.toml image img_rel_path   (fetches raw PNG path so you can open and inspect it directly)\n"
    "Cite every factual claim as `[path:lines | vendor/tool version]`. Never guess."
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


def run_haiku(q: dict[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            "claude", "-p", q["question"],
            "--model", "haiku",
            "--system-prompt", SYS,
            "--output-format", "json",
            "--allowedTools", "Bash,Read",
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
    return {"model": "haiku", "qid": q["id"], "turns": turns, "cost_usd": round(cost, 4), "wall_s": wall, **grade(ans, q)}


def run_gemini(q: dict[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            "agy", "-p", f"{SYS}\n\nQuestion:\n{q['question']}",
            "--model", "Gemini 4 Hydrogen (Low)",
            "--output-format", "json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ],
        capture_output=True, text=True, timeout=240,
    )
    wall = round(time.perf_counter() - t0, 2)
    ans, turns = "", 0
    try:
        raw = proc.stdout.strip()
        d = json.loads(raw[raw.rfind("{"):] if "{" in raw else raw)
        ans = d.get("response", "") or ""
        turns = int(d.get("num_turns", 0) or 0)
    except Exception:
        ans = proc.stdout.strip() or proc.stderr.strip()
    return {"model": "gemini-hydrogen-low", "qid": q["id"], "turns": turns, "wall_s": wall, **grade(ans, q)}


def _exec_rust(argv: list[str]) -> str:
    proc = subprocess.run([BIN, "--config", CFG, *argv], capture_output=True, text=True, timeout=30)
    return (proc.stdout or proc.stderr)[:14000]


def run_qwen4(q: dict[str, Any], *, max_turns: int = 16, trace: bool = False) -> dict[str, Any]:
    client = OpenAI(base_url="http://127.0.0.1:18764/v1", api_key="none", timeout=180.0)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "docrag_sources",
                "description": "List indexed corpora on the Rust in-memory server.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "docrag_find",
                "description": "Batch find documents by 1-6 path/title substrings in ONE call.",
                "parameters": {
                    "type": "object",
                    "properties": {"queries": {"type": "array", "items": {"type": "string"}}},
                    "required": ["queries"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "docrag_grep",
                "description": "Batch parallel regex grep across 11,948 docs in ONE call. ALWAYS pass 2-6 patterns together!",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "patterns": {"type": "array", "items": {"type": "string"}},
                        "vendor": {"type": "string"},
                        "context": {"type": "integer", "default": 1},
                        "per_file": {"type": "integer", "default": 15},
                    },
                    "required": ["patterns"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "docrag_read",
                "description": "Batch read 1-6 line ranges in ONE call using 'path:start-end' strings.",
                "parameters": {
                    "type": "object",
                    "properties": {"specs": {"type": "array", "items": {"type": "string"}}},
                    "required": ["specs"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "docrag_image",
                "description": "Fetch a raw figure PNG from the doc store so you can inspect it visually.",
                "parameters": {
                    "type": "object",
                    "properties": {"image_path": {"type": "string"}},
                    "required": ["image_path"],
                },
            },
        },
    ]
    msgs: list[dict[str, Any]] = [{"role": "system", "content": SYS}, {"role": "user", "content": q["question"]}]
    t0 = time.perf_counter()
    turns = 0
    ans = ""
    for turn in range(1, max_turns + 1):
        turns = turn
        resp = client.chat.completions.create(
            model="qwen4-35b-a3b", temperature=0.0, max_tokens=2048, messages=msgs, tools=tools, tool_choice="auto"
        )
        msg = resp.choices[0].message
        if msg.tool_calls:
            msgs.append({"role": "assistant", "content": msg.content or "", "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
            pending_images: list[tuple[str, str]] = []
            for tc in msg.tool_calls:
                args = json.loads(tc.function.arguments or "{}")
                fn = tc.function.name
                if fn == "docrag_image":
                    import base64

                    rel = args.get("image_path", "")
                    local_png = _exec_rust(["image", rel]).strip().splitlines()[0]
                    p = Path(local_png)
                    if p.is_file():
                        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                        pending_images.append((rel, b64))
                        out = f"Fetched image {rel} -> attached for visual inspection."
                    else:
                        out = f"Failed to fetch image {rel}: {local_png}"
                    msgs.append({"role": "tool", "tool_call_id": tc.id, "content": out})
                    continue
                if fn == "docrag_sources":
                    argv = ["sources"]
                elif fn == "docrag_find":
                    argv = ["find", *list(args.get("queries", []))[:6]]
                elif fn == "docrag_grep":
                    argv = ["grep", *list(args.get("patterns", []))[:8], "-C", str(args.get("context", 1))]
                    if args.get("vendor"):
                        argv += ["--vendor", args["vendor"]]
                elif fn == "docrag_read":
                    argv = ["read", *list(args.get("specs", []))[:6]]
                else:
                    argv = ["sources"]
                out = _exec_rust(argv)
                if trace:
                    print(f"    t{turn:02d} {fn}({json.dumps(args)[:120]}) -> {len(out)} chars", flush=True)
                msgs.append({"role": "tool", "tool_call_id": tc.id, "content": out})
            if pending_images:
                content_parts: list[dict[str, Any]] = [{"type": "text", "text": "Inspect the fetched raw diagram PNG(s) carefully:"}]
                for rel, b64 in pending_images:
                    content_parts.append({"type": "text", "text": f"Image: {rel}"})
                    content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
                msgs.append({"role": "user", "content": content_parts})
        else:
            ans = (msg.content or "").strip()
            break

    # Final-turn synthesis guard: never throw away gathered evidence if max_turns is hit
    if not ans:
        msgs.append({"role": "user", "content": "Stop searching. Synthesize your final cited answer now using the evidence already gathered."})
        resp = client.chat.completions.create(
            model="qwen4-35b-a3b", temperature=0.0, max_tokens=2048, messages=msgs
        )
        ans = (resp.choices[0].message.content or "").strip()
        turns += 1

    wall = round(time.perf_counter() - t0, 2)
    return {"model": "qwen4-35b-a3b", "qid": q["id"], "turns": turns, "wall_s": wall, **grade(ans, q)}


def main() -> None:
    qs = json.loads(Path("eval/breaking_questions.json").read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []

    def run_qwen_all() -> list[dict[str, Any]]:
        out = []
        for q in qs:
            r = run_qwen4(q)
            print(f"  [qwen4-35b-a3b      ] {r['qid']:26s} facts={r['facts_hit']:2d}/{r['facts_total']:2d} ({r['fact_pct']:5.1f}%) turns={r['turns']:2d} wall={r['wall_s']:5.1f}s missed={r['missed']}", flush=True)
            out.append(r)
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(run_qwen_all)]
        for q in qs:
            futs.append(ex.submit(run_haiku, q))
            futs.append(ex.submit(run_gemini, q))
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            if isinstance(res, list):
                results.extend(res)
            else:
                results.append(res)
                print(f"  [{res['model']:19s}] {res['qid']:26s} facts={res['facts_hit']:2d}/{res['facts_total']:2d} ({res['fact_pct']:5.1f}%) turns={res['turns']:2d} wall={res['wall_s']:5.1f}s missed={res['missed']}", flush=True)

    results.sort(key=lambda r: (r["model"], r["qid"]))
    Path("eval/results_3model_memdb.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    print("\n=== 3-MODEL RUST IN-MEMORY DB (BATCHED) SUMMARY (11,948 docs / 165 MB) ===")
    for model in ("haiku", "gemini-hydrogen-low", "qwen4-35b-a3b"):
        sub = [r for r in results if r["model"] == model]
        h = sum(r["facts_hit"] for r in sub)
        t = sum(r["facts_total"] for r in sub)
        turns = sum(r["turns"] for r in sub) / len(sub)
        wall = sum(r["wall_s"] for r in sub) / len(sub)
        cost = sum(r.get("cost_usd", 0.0) for r in sub)
        extra = f" | cost=${cost:.4f}" if cost > 0 else ""
        print(f"{model:20s} | facts={h:2d}/{t:2d} ({100*h/t:5.1f}%) | avg_turns={turns:4.1f} | avg_wall={wall:5.1f}s{extra}")


if __name__ == "__main__":
    main()
