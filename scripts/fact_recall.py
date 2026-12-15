#!/usr/bin/env python3
"""Deterministic companion to the agent benchmark: are the suites' expected values still in the converted text?

    uv run python scripts/fact_recall.py --a /stores/docling/main/md --b /stores/docmill/main/md \\
        eval/v2_benchmark_suite.json eval/heldout_suite.json

For every expected value of every fact (facts that are right only as "not documented" are left out), it lists the
converted documents (Markdown, and CSV kept as text) of store A that contain the value, ignoring case and runs of
white space, and checks the same documents in store B. A fact is kept when B still states every one of A's hits
for at least one of its values; the gap is the share of A's facts that B loses. Verdicts ("judgement": true),
values shorter than three characters and values found in more than five documents of A are left out (they
match almost anywhere); a fact with a "source" counts only that document. Figures are not compared: a value only drawn in a figure is
covered by the agent benchmark, not here. Prints one line per lost fact and a JSON summary per suite.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

WS = re.compile(r"\s+")
MAX_DOCS = 5


def norm(s: str) -> str:
    return WS.sub(" ", s).strip().lower()


def load(root: Path) -> dict[str, str]:
    import zstandard

    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file() or "_assets" in p.parent.name or p.name.startswith("."):
            continue
        name = p.relative_to(root).as_posix()
        if name.endswith(".zst"):
            text = zstandard.ZstdDecompressor().stream_reader(p.read_bytes()).read().decode("utf-8", "replace")
            name = name[:-4]
        elif p.suffix in (".md", ".csv"):
            text = p.read_text(encoding="utf-8", errors="replace")
        else:
            continue
        out[name] = norm(text)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("suites", nargs="+", type=Path)
    ap.add_argument("--a", type=Path, required=True, help="md/ of the reference store (Docling)")
    ap.add_argument("--b", type=Path, required=True, help="md/ of the store compared (docmill)")
    ap.add_argument("--out", type=Path, help="write the rows and summaries here as JSON")
    args = ap.parse_args()
    a, b = load(args.a), load(args.b)
    report = {}
    for suite_path in args.suites:
        rows = []
        for q in json.loads(suite_path.read_text(encoding="utf-8")):
            for fact in q["facts"]:
                if fact.get("expect_not_documented") or fact.get("judgement"):
                    continue
                values = [norm(v) for v in fact.get("expected", []) if len(norm(v)) >= 3]
                hits = {v: [n for n, t in a.items() if v in t] for v in values}
                source = fact.get("source", "").split(":")[0].removesuffix(".zst")
                if source:  # the suite names the document that states it
                    hits = {v: [n for n in h if n == source] for v, h in hits.items()}
                # a value found in many documents is generic ("yes", "100"): it says nothing about this fact
                found = {v: h for v, h in hits.items() if 0 < len(h) <= MAX_DOCS}
                if not found:
                    continue  # nowhere in A's text (a figure-only value or a judgement): not comparable here
                kept = {v: [n for n in h if v in b.get(n, "")] for v, h in found.items()}
                row = {"question": q["id"], "fact": fact["id"],
                       "kept": any(len(kept[v]) == len(h) for v, h in found.items()),
                       "a_docs": sorted({n for h in found.values() for n in h})[:5],
                       "lost_in": sorted({n for v, h in found.items() for n in h if n not in kept[v]})[:5]}
                rows.append(row)
                if not row["kept"]:
                    print(f"{suite_path.name} {q['id']}/{fact['id']}: lost in {row['lost_in']}")
        n = len(rows)
        kept = sum(r["kept"] for r in rows)
        report[suite_path.name] = {"facts_in_text": n, "kept": kept,
                                   "gap_pct": round(100 * (n - kept) / n, 2) if n else None, "rows": rows}
        print(json.dumps({suite_path.name: {k: v for k, v in report[suite_path.name].items() if k != "rows"}}))
    total = sum(r["facts_in_text"] for r in report.values())
    kept = sum(r["kept"] for r in report.values())
    print(json.dumps({"overall": {"facts_in_text": total, "kept": kept,
                                  "gap_pct": round(100 * (total - kept) / total, 2) if total else None}}))
    if args.out:
        args.out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
