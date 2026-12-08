"""Tiny CLI helper for ranked Tantivy BM25 search over corpus_large/.lancedb_fts."""

from __future__ import annotations

import argparse
import json
import lancedb


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("queries", nargs="+")
    ap.add_argument("--vendor", default=None)
    ap.add_argument("-k", "--top-k", type=int, default=6)
    args = ap.parse_args()

    db = lancedb.connect("corpus_large/.lancedb_fts")
    tbl = db.open_table("chunks")
    out = []
    for q in args.queries[:5]:
        sq = tbl.search(q, query_type="fts")
        if args.vendor:
            sq = sq.where(f"vendor = '{args.vendor}'")
        rows = sq.limit(args.top_k).to_list()
        out.append({
            "query": q,
            "hits": [
                {
                    "md_path": r["md_path"],
                    "lines": f"{r['line_start']}-{r['line_end']}",
                    "title": r["title"],
                    "snippet": r["text"][:360],
                }
                for r in rows
            ],
        })
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
