"""Compare the Python search index builder with the Rust one (`docrag index-build`) on copies of a store.

Copies the chosen version folders of STORE_MD (all by default) twice under OUT, builds each copy's index with
one builder, and compares per folder: chunks.tsv bytes, meta.json apart from vectors_sha256, and vectors.f32
(identical rows, the smallest cosine between matching rows, the largest difference in any component). The hash
model must match byte for byte; ONNX models may differ in the last bits.

    uv run python scripts/index_parity.py --md STORE_MD --out /tmp/ip [--model bge-small-en-v1.5] [FOLDER ...]

Prints one JSON line per folder, then a summary. Exit status 1 when chunks or metadata differ, or vectors differ
beyond --tolerance (default 1e-5 in any component).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from docrag_ingest import search  # noqa: E402


def copy_store(src: Path, dest: Path, folders: list[str]) -> None:
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    shutil.copy2(src / ".docrag-format", dest / ".docrag-format")
    for folder in folders:
        shutil.copytree(src / folder, dest / folder, ignore=shutil.ignore_patterns(search.INDEX_DIR, ".index-*"))


def main() -> int:
    import numpy as np

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("folders", nargs="*", help="version folders (category/vendor/tool/version); default all")
    ap.add_argument("--md", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--docrag", type=Path, help="docrag program (default: DOCRAG_BIN or target/release/docrag)")
    ap.add_argument("--model", default="hash", help="hash (default) or bge-small-en-v1.5")
    ap.add_argument("--tolerance", type=float, default=1e-5)
    args = ap.parse_args()
    binary = args.docrag or os.environ.get("DOCRAG_BIN") or Path(__file__).resolve().parents[1] / "target/release/docrag"
    os.environ["DOCRAG_BIN"] = str(Path(binary).resolve())
    os.environ["DOCRAG_EMBED_MODEL"] = args.model
    folders = args.folders or sorted(p.parent.relative_to(args.md).as_posix() for p in args.md.glob("*/*/*/*/manifest.tsv"))
    secs = {}
    for side, indexer in (("py", "python"), ("rs", "rust")):
        copy_store(args.md, args.out / side, folders)
        t = time.perf_counter()
        search.index_store(args.out / side, indexer)
        secs[side] = round(time.perf_counter() - t, 1)
    rows = []
    for folder in folders:
        a, b = (args.out / side / folder / search.INDEX_DIR for side in ("py", "rs"))
        meta_a, meta_b = (json.loads((d / "meta.json").read_bytes()) for d in (a, b))
        va = np.frombuffer((a / "vectors.f32").read_bytes(), dtype="<f4").reshape(-1, meta_a["dim"])
        vb = np.frombuffer((b / "vectors.f32").read_bytes(), dtype="<f4").reshape(-1, meta_b["dim"])
        row = {"folder": folder, "chunks": len(va),
               "chunks_identical": (a / "chunks.tsv").read_bytes() == (b / "chunks.tsv").read_bytes(),
               "meta_identical": {k: v for k, v in meta_a.items() if k not in ("vectors_sha256", "indexer")}
               == {k: v for k, v in meta_b.items() if k not in ("vectors_sha256", "indexer")},
               "vectors_bytes_identical": (a / "vectors.f32").read_bytes() == (b / "vectors.f32").read_bytes()}
        if va.shape == vb.shape and len(va):
            row["rows_identical"] = int(np.sum(np.all(va == vb, axis=1)))
            row["min_cosine"] = float(np.min(np.sum(va.astype(np.float64) * vb, axis=1)))
            row["max_abs_diff"] = float(np.max(np.abs(va - vb)))
        row["ok"] = (row["chunks_identical"] and row["meta_identical"] and va.shape == vb.shape
                     and row.get("max_abs_diff", 0.0) <= args.tolerance)
        rows.append(row)
        print(json.dumps(row), flush=True)
    summary = {"folders": len(rows), "ok": sum(r["ok"] for r in rows), "chunks": sum(r["chunks"] for r in rows),
               "chunks_identical": sum(r["chunks_identical"] for r in rows),
               "vectors_bytes_identical": sum(r["vectors_bytes_identical"] for r in rows),
               "min_cosine": min((r["min_cosine"] for r in rows if "min_cosine" in r), default=None),
               "max_abs_diff": max((r["max_abs_diff"] for r in rows if "max_abs_diff" in r), default=None),
               "model": args.model, "py_secs": secs["py"], "rs_secs": secs["rs"]}
    print(json.dumps({"summary": summary}), flush=True)
    return 0 if summary["ok"] == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
