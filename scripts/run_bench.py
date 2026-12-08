"""Head-to-head benchmark harness: Arm A (Docling MD + Bash/grep) vs Arm B (Docling MD + LanceDB).

Runs an OpenAI-compatible tool-calling agent (e.g. qwen4-35b-a3b on homeai) against both arms
on the exact same multi-hop eval suite, tracking accuracy, fact recall, turns, tokens, and latency.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from openai import OpenAI

from docrag.store import search_index

MD_ROOT = Path("corpus/md")
DB_DIR = Path("corpus/.lancedb")

# ---- Tool implementations (sandboxed to corpus/md) ----

def _safe_md_path(rel_path: str) -> Path:
    rel = rel_path.lstrip("/")
    if rel.startswith("corpus/md/"):
        rel = rel[len("corpus/md/"):]
    p = (MD_ROOT / rel).resolve()
    root = MD_ROOT.resolve()
    if root not in p.parents and p != root:
        raise ValueError(f"Path outside corpus/md: {rel_path}")
    return p


def tool_list_manifest(filter_text: str = "", max_rows: int = 40) -> str:
    manifest = MD_ROOT / "manifest.tsv"
    lines = manifest.read_text(encoding="utf-8").splitlines()
    header = lines[0]
    body = lines[1:]
    if filter_text:
        ft = filter_text.lower()
        body = [l for l in body if ft in l.lower()]
    shown = body[:max_rows]
    out = [header, *shown]
    if len(body) > max_rows:
        out.append(f"... ({len(body) - max_rows} more rows; narrow filter_text)")
    return "\n".join(out)


def tool_grep_md(pattern: str, subdir: str = "", max_matches: int = 40) -> str:
    import shutil

    target = _safe_md_path(subdir) if subdir else MD_ROOT
    if not target.exists():
        return f"Path not found: {subdir}"
    if shutil.which("rg"):
        cmd = ["rg", "-n", "-i", "--max-count", "4", pattern, str(target)]
    else:
        cmd = ["grep", "-rnEi", "-m", "4", "--include=*.md", pattern, str(target)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    lines = res.stdout.splitlines()
    if not lines:
        return "(no matches)"
    root_prefix = str(MD_ROOT.resolve()) + "/"
    rel_prefix = str(MD_ROOT) + "/"
    cleaned = [l.replace(root_prefix, "").replace(rel_prefix, "")[:240] for l in lines[:max_matches]]
    if len(lines) > max_matches:
        cleaned.append(f"... ({len(lines) - max_matches} more matches; narrow pattern or subdir)")
    return "\n".join(cleaned)


def tool_read_md(md_path: str, start_line: int = 1, end_line: int = 120) -> str:
    p = _safe_md_path(md_path)
    if not p.is_file():
        return f"File not found: {md_path}"
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    s = max(1, start_line)
    e = min(len(lines), max(s, min(end_line, s + 180)))
    numbered = [f"{i}: {lines[i - 1]}" for i in range(s, e + 1)]
    header = f"--- {md_path} (lines {s}-{e} of {len(lines)}) ---"
    return header + "\n" + "\n".join(numbered)


def tool_lancedb_search(
    queries: list[str],
    top_k: int = 6,
    vendor: str | None = None,
    tool: str | None = None,
    category: str | None = None,
) -> str:
    results = []
    for q in queries[:5]:
        hits = search_index(
            DB_DIR,
            q,
            top_k=min(top_k, 8),
            vendor=vendor or None,
            tool=tool or None,
            category=category or None,
        )
        results.append({"query": q, "hits": hits})
    return json.dumps(results, indent=1)


def tool_list_sources() -> str:
    manifest = MD_ROOT / "manifest.tsv"
    counts: dict[tuple[str, str, str, str], int] = {}
    for row in manifest.read_text(encoding="utf-8").splitlines()[1:]:
        p = row.split("\t")
        if len(p) >= 6:
            k = (p[2], p[3], p[4], p[5])
            counts[k] = counts.get(k, 0) + 1
    items = [
        {"category": k[0], "vendor": k[1], "tool": k[2], "version": k[3], "docs": v}
        for k, v in sorted(counts.items())
    ]
    return json.dumps(items, indent=1)


# ---- OpenAI tool schemas ----

BASH_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_manifest",
            "description": "List or filter documents in manifest.tsv (category, vendor, tool, version, md_path, title, headings).",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter_text": {"type": "string", "description": "Case-insensitive substring filter (e.g. 'session', 'ads1115', 'feedback')"},
                    "max_rows": {"type": "integer", "default": 40},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_md",
            "description": "Run case-insensitive ripgrep over canonical Markdown files under corpus/md.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex or literal search pattern"},
                    "subdir": {"type": "string", "description": "Optional relative subdir like 'docs/php' or 'internal' or 'feedback'"},
                    "max_matches": {"type": "integer", "default": 40},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_md",
            "description": "Read a line range from a Markdown file under corpus/md.",
            "parameters": {
                "type": "object",
                "properties": {
                    "md_path": {"type": "string", "description": "Relative path under corpus/md, e.g. 'docs/ti/tmp102/latest/tmp102.md'"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line": {"type": "integer", "default": 120},
                },
                "required": ["md_path"],
            },
        },
    },
]

LANCEDB_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_sources",
            "description": "List available corpora (category, vendor, tool, version, doc counts).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_docs",
            "description": "Hybrid BM25 + vector search over LanceDB (with exact-identifier guard and priority ranking: feedback > internal > docs). Pass 1-5 queries in a single batch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "queries": {"type": "array", "items": {"type": "string"}, "description": "List of 1-5 focused queries"},
                    "top_k": {"type": "integer", "default": 6},
                    "vendor": {"type": "string"},
                    "tool": {"type": "string"},
                    "category": {"type": "string"},
                },
                "required": ["queries"],
            },
        },
    },
    BASH_TOOLS[2],  # read_md
]

SYSTEM_BASE = (
    "You are a technical documentation research assistant. Answer the user's question with "
    "high precision using ONLY facts verified from the documentation tools provided.\n"
    "Rules:\n"
    "1. Priority hierarchy: `feedback/` overrides `internal/`, which overrides `docs/`. Always "
    "check if an internal memo or field feedback overrides a vendor spec.\n"
    "2. Multi-hop synthesis: Follow cross-references across all relevant articles before answering.\n"
    "3. Grounded citations: Cite the exact relative `md_path` (and line numbers when read) in "
    "square brackets for every factual claim, e.g. `[docs/ti/ads1115/latest/ads1115.md:120-140]`. "
    "Never guess or invent values."
)


def run_agent(
    client: OpenAI,
    model: str,
    arm: str,
    question: str,
    max_turns: int = 14,
) -> dict[str, Any]:
    tools = BASH_TOOLS if arm == "bash-grep" else LANCEDB_TOOLS
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_BASE},
        {"role": "user", "content": question},
    ]

    t0 = time.perf_counter()
    prompt_tokens = 0
    completion_tokens = 0
    tool_calls_count = 0
    turns = 0
    final_answer = ""

    for turn in range(1, max_turns + 1):
        turns = turn
        resp = client.chat.completions.create(
            model=model,
            temperature=0.0,
            max_tokens=2048,
            messages=messages,
            tools=tools,
            tool_choice="auto",
        )
        if resp.usage:
            prompt_tokens += resp.usage.prompt_tokens or 0
            completion_tokens += resp.usage.completion_tokens or 0

        msg = resp.choices[0].message
        if msg.tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [tc.model_dump() for tc in msg.tool_calls],
                }
            )
            for tc in msg.tool_calls:
                tool_calls_count += 1
                fn = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                try:
                    if fn == "list_manifest":
                        out = tool_list_manifest(**args)
                    elif fn == "grep_md":
                        out = tool_grep_md(**args)
                    elif fn == "read_md":
                        out = tool_read_md(**args)
                    elif fn == "list_sources":
                        out = tool_list_sources()
                    elif fn == "search_docs":
                        out = tool_lancedb_search(**args)
                    else:
                        out = f"Unknown tool: {fn}"
                except Exception as exc:
                    out = f"Tool error: {exc}"
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": out[:12000]})
        else:
            final_answer = (msg.content or "").strip()
            break

    elapsed = time.perf_counter() - t0
    return {
        "arm": arm,
        "turns": turns,
        "tool_calls": tool_calls_count,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "elapsed_s": round(elapsed, 2),
        "answer": final_answer,
    }


def grade_answer(answer: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Deterministic regex fact & trap checker + citation path ground-truth verifier."""
    facts_hit = []
    facts_missed = []
    for f in spec["required_facts"]:
        if re.search(f["pattern"], answer, re.IGNORECASE | re.DOTALL):
            facts_hit.append(f["id"])
        else:
            facts_missed.append(f["id"])

    traps_triggered = []
    for t in spec.get("forbidden_traps", []):
        if re.search(t["pattern"], answer, re.IGNORECASE | re.DOTALL):
            traps_triggered.append(t["id"])

    # Verify all cited .md paths actually exist under corpus/md
    cited_paths = set(re.findall(r"([a-zA-Z0-9_./-]+\.md)", answer))
    valid_cites = []
    invalid_cites = []
    for cp in sorted(cited_paths):
        norm = cp.lstrip("/")
        if norm.startswith("corpus/md/"):
            norm = norm[len("corpus/md/"):]
        if (MD_ROOT / norm).is_file():
            valid_cites.append(norm)
        else:
            invalid_cites.append(cp)

    total = len(spec["required_facts"])
    fact_acc = len(facts_hit) / total if total else 1.0
    passed = (len(facts_missed) == 0) and (len(traps_triggered) == 0) and (len(valid_cites) > 0) and (len(invalid_cites) == 0)
    return {
        "passed": passed,
        "fact_acc": round(fact_acc, 3),
        "facts_hit": len(facts_hit),
        "facts_total": total,
        "facts_missed": facts_missed,
        "traps_triggered": traps_triggered,
        "valid_cites": valid_cites,
        "invalid_cites": invalid_cites,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--eval", type=Path, default=Path("eval/questions.json"))
    ap.add_argument("--base-url", default="http://127.0.0.1:18764/v1")
    ap.add_argument("--model", default="qwen4-35b-a3b")
    ap.add_argument("--api-key", default="none")
    ap.add_argument("--arms", nargs="+", default=["bash-grep", "lancedb-hybrid"])
    ap.add_argument("--out", type=Path, default=Path("eval/results.json"))
    args = ap.parse_args()

    questions = json.loads(args.eval.read_text(encoding="utf-8"))
    client = OpenAI(base_url=args.base_url, api_key=args.api_key, timeout=180.0)

    results = []
    for arm in args.arms:
        print(f"\n================ ARM: {arm} ({args.model}) ================")
        for q in questions:
            run = run_agent(client, args.model, arm, q["question"])
            grade = grade_answer(run["answer"], q)
            rec = {"qid": q["id"], "category": q["category"], "hops": q["hops"], **run, **grade}
            results.append(rec)
            status = "PASS" if grade["passed"] else "FAIL"
            print(
                f"  [{status}] {q['id']:6s} ({q['hops']} hops) "
                f"facts={grade['facts_hit']}/{grade['facts_total']} "
                f"traps={len(grade['traps_triggered'])} "
                f"cites={len(grade['valid_cites'])}/{len(grade['valid_cites'])+len(grade['invalid_cites'])} "
                f"turns={run['turns']} tools={run['tool_calls']} "
                f"tok={run['prompt_tokens']}+{run['completion_tokens']} "
                f"wall={run['elapsed_s']}s"
            )
            if grade["facts_missed"] or grade["traps_triggered"] or grade["invalid_cites"]:
                print(f"         missed={grade['facts_missed']} traps={grade['traps_triggered']} bad_cites={grade['invalid_cites']}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")

    # Summary table
    print("\n================ SUMMARY ================")
    for arm in args.arms:
        sub = [r for r in results if r["arm"] == arm]
        n = len(sub)
        passes = sum(1 for r in sub if r["passed"])
        tot_hit = sum(r["facts_hit"] for r in sub)
        tot_facts = sum(r["facts_total"] for r in sub)
        avg_turns = sum(r["turns"] for r in sub) / n
        avg_tok = sum(r["prompt_tokens"] + r["completion_tokens"] for r in sub) / n
        avg_wall = sum(r["elapsed_s"] for r in sub) / n
        print(
            f"{arm:16s} | pass={passes}/{n} ({100*passes/n:.1f}%) | "
            f"facts={tot_hit}/{tot_facts} ({100*tot_hit/tot_facts:.1f}%) | "
            f"avg_turns={avg_turns:.1f} | avg_tok={avg_tok:.0f} | avg_wall={avg_wall:.1f}s"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
