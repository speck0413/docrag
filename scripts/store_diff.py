#!/usr/bin/env python3
"""Where do two converters' stores of the same originals differ? Per converted document: word recall (share of
store A's words, as a multiset, that store B also has), and counts of Markdown constructs on each side.

    uv run python scripts/store_diff.py --a /stores/docling/main/md --b /stores/docmill/main/md --out diff.json

Constructs: headings, table rows, code fences, list items, figure links, page markers. Prints totals per
document type and the documents with the lowest word recall; --out keeps every row.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

WORD = re.compile(r"\w+", re.U)
CONSTRUCTS = {
    "headings": re.compile(r"^#{1,6} ", re.M),
    "table_rows": re.compile(r"^\|.*\|\s*$", re.M),
    "code_fences": re.compile(r"^```", re.M),
    "list_items": re.compile(r"^\s*(?:[-*+]|\d+[.)]) ", re.M),
    "figures": re.compile(r"^!\[fig_\d+", re.M),
    "pages": re.compile(r"^<!-- page: \d+ -->$", re.M),
}


def text(p: Path) -> str:
    import zstandard

    return zstandard.ZstdDecompressor().stream_reader(p.read_bytes()).read().decode("utf-8", "replace")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--a", type=Path, required=True)
    ap.add_argument("--b", type=Path, required=True)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--worst", type=int, default=25)
    args = ap.parse_args()
    rows = []
    for pa in sorted(args.a.rglob("*.md.zst")):
        rel = pa.relative_to(args.a).as_posix()
        pb = args.b / rel
        if not pb.is_file():
            rows.append({"doc": rel, "missing_in_b": True})
            continue
        ta, tb = text(pa), text(pb)
        if ta == tb:
            continue
        wa, wb = Counter(WORD.findall(ta.lower())), Counter(WORD.findall(tb.lower()))
        n = sum(wa.values())
        row = {"doc": rel, "words_a": n, "words_b": sum(wb.values()),
               "recall": round(sum((wa & wb).values()) / n, 4) if n else 1.0}
        for k, rx in CONSTRUCTS.items():
            row[k] = [len(rx.findall(ta)), len(rx.findall(tb))]
        rows.append(row)
    by_kind: dict = {}
    for r in rows:
        kind = "php" if "/php/manual/" in r["doc"] else r["doc"]
        t = by_kind.setdefault(kind, {"docs": 0, "missing": 0, "words_a": 0, "words_b": 0, "kept": 0.0,
                                      **{k: [0, 0] for k in CONSTRUCTS}})
        t["docs"] += 1
        if r.get("missing_in_b"):
            t["missing"] += 1
            continue
        t["words_a"] += r["words_a"]
        t["words_b"] += r["words_b"]
        t["kept"] += r["recall"] * r["words_a"]
        for k in CONSTRUCTS:
            t[k][0] += r[k][0]
            t[k][1] += r[k][1]
    for kind, t in sorted(by_kind.items()):
        t["word_recall"] = round(t.pop("kept") / t["words_a"], 4) if t["words_a"] else None
        print(json.dumps({kind: t}))
    worst = sorted((r for r in rows if "recall" in r), key=lambda r: r["recall"])[:args.worst]
    for r in worst:
        print(json.dumps({k: r[k] for k in ("doc", "recall", "words_a", "words_b", "table_rows", "code_fences",
                                            "list_items", "headings")}))
    if args.out:
        args.out.write_text(json.dumps({"by_kind": by_kind, "rows": rows}, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
