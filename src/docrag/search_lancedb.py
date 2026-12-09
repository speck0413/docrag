"""Optional LanceDB hybrid search with Reciprocal Rank Fusion (RRF) across federated sources."""

from __future__ import annotations

import argparse
from pathlib import Path


def search_lancedb_rrf(md_dirs: list[Path], query: str, limit: int = 10, k: int = 60) -> str:
    import lancedb

    from .embed import embed_texts

    qvec = embed_texts([query])[0]
    fused: dict[str, tuple[float, dict]] = {}
    for md_dir in md_dirs:
        candidates = [md_dir / ".lancedb", md_dir.parent / ".lancedb"]
        if md_dir.is_dir():
            for child in md_dir.iterdir():
                if child.is_dir() and (child / ".lancedb").is_dir():
                    candidates.append(child / ".lancedb")
        for db_dir in candidates:
            if not db_dir.is_dir():
                continue
            db = lancedb.connect(str(db_dir))
            if "chunks" not in db.table_names():
                continue
            tbl = db.open_table("chunks")
            rows = tbl.search(qvec).limit(limit * 2).to_list()
            for rank, row in enumerate(rows, 1):
                key = f"{row.get('md_path', '')}:{row.get('start_line', 0)}-{row.get('end_line', 0)}"
                rrf = 1.0 / (k + rank)
                if key in fused:
                    fused[key] = (fused[key][0] + rrf, fused[key][1])
                else:
                    fused[key] = (rrf, row)

    ranked = sorted(fused.values(), key=lambda x: -x[0])[:limit]
    lines = []
    for score, row in ranked:
        snippet = str(row.get("text", "")).replace("\n", " ")[:240]
        lines.append(f"[{row.get('vendor', 'general')}/{row.get('tool', 'general')} {row.get('version', '')}] {row.get('md_path', '')}:{row.get('start_line', 1)}-{row.get('end_line', 1)} (rrf={score:.4f}) {snippet}")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--md", action="append", type=Path, default=[])
    a = ap.parse_args()
    print(search_lancedb_rrf(a.md, a.query, limit=a.limit))
