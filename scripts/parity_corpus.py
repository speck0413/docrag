#!/usr/bin/env python3
"""Whole-corpus export parity: run scripts/export_parity.py over many originals in parallel shards and merge the
results into OUT/summary.json (one row per input, plus the summed summary).

    uv run python scripts/parity_corpus.py --convert docmill --workers 12 --out /elsewhere/parity-dm \\
        --docrag target/release/docrag --list originals.txt

The list holds one original per line (or pass the files as arguments). Shards take every n-th line of the list;
each runs in OUT/shard-<k> with its own converted graphs, so an interrupted run resumes from the saved graphs.
DOCRAG_DOCMILL and HF_HUB_OFFLINE pass through. Exit status 1 when anything differs or fails.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run_shard(k: int, inputs: list[str], args) -> list[dict]:
    out = args.out / f"shard-{k}"
    out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(HERE / "export_parity.py"), "--out", str(out), "--convert", args.convert,
           "--docrag", str(args.docrag), *inputs]
    with (out / "log.jsonl").open("w", encoding="utf-8") as log, (out / "stderr.txt").open("w") as err:
        subprocess.run(cmd, stdout=log, stderr=err, check=False)
    rows = []
    for line in (out / "log.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if "summary" not in row:
            row["shard"] = k
            rows.append(row)
    done = {r["input"] for r in rows}
    rows += [{"input": i, "shard": k, "error": "the shard stopped before this input (see stderr.txt)"}
             for i in inputs if i not in done]
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("inputs", nargs="*")
    ap.add_argument("--list", type=Path, help="a file with one original per line")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--convert", choices=("docling", "docmill"), required=True)
    ap.add_argument("--docrag", type=Path, default=HERE.parent / "target/release/docrag")
    ap.add_argument("--workers", type=int, default=12)
    args = ap.parse_args()
    inputs = list(args.inputs)
    if args.list:
        inputs += [line for line in args.list.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not inputs:
        sys.exit("Give the originals as arguments or with --list.")
    args.out.mkdir(parents=True, exist_ok=True)
    args.docrag = args.docrag.resolve()
    n = max(1, min(args.workers, len(inputs)))
    shards = [inputs[k::n] for k in range(n)]  # strided, so a few large documents land in different shards
    t = time.time()
    rows: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(len(shards)) as pool:
        for part in pool.map(lambda ks: run_shard(ks[0], ks[1], args), enumerate(shards)):
            rows += part
    ok = [r for r in rows if "error" not in r]
    summary = {
        "converter": args.convert, "documents": len(rows), "errors": len(rows) - len(ok),
        "documents_identical": sum(bool(r["identical"]) for r in ok),
        "pages": sum(r["pages"] for r in ok), "pages_identical": sum(r["pages_identical"] for r in ok),
        "zst_identical": sum(bool(r["zst_identical"]) for r in ok),
        "figures": sum(r["figures"] for r in ok),
        "figure_sets_identical": sum(bool(r["figures_identical"]) for r in ok),
        "py_secs": round(sum(r["py_secs"] for r in ok), 1), "rs_secs": round(sum(r["rs_secs"] for r in ok), 1),
        "wall_secs": round(time.time() - t, 1), "workers": len(shards),
    }
    (args.out / "summary.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=1),
                                           encoding="utf-8")
    print(json.dumps({"summary": summary}))
    for r in rows:
        if "error" in r or not (r["identical"] and r["zst_identical"] and r["figures_identical"]):
            print(json.dumps(r))
    good = summary["documents"] == summary["documents_identical"] == summary["zst_identical"] \
        == summary["figure_sets_identical"]
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
