#!/usr/bin/env python3
"""Reconvert a copy of a benchmark store with another converter, for the docmill-default gate (AGENTS.md: the
whole-corpus benchmark within 1% of Docling).

    uv run python scripts/bench_reconvert.py /elsewhere/stores-docmill/main --converter docmill --workers 12

STORE is a store folder (md/, raw/, archive/), normally a copy made by `scripts/bench_data.py build`: it is changed
in place. Every document a converter reads (PDF, DOCX, PPTX, XLSX, HTML) is ingested again from its own original
under raw/ with `docrag-ingest add --reconvert --converter X`, under the same category, vendor, tool, version, name
and latest flag. Markdown and CSV originals are not converted by either converter and stay as they are, so the
two stores differ only in the converter's output. Large groups are split into shards that run in parallel
(conversion runs outside the writer's lock; publication is serialized by it). DOCRAG_DOCMILL passes through.
Writes STORE/../<name>-reconvert.json with every docrag-ingest result and exits 1 if any document failed.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
CONVERTED = (".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm")


def main() -> int:
    from docrag_ingest import store as docstore

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("store", type=Path)
    ap.add_argument("--converter", choices=("docling", "docmill"), required=True)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--shard", type=int, default=250, help="documents per docrag-ingest call")
    args = ap.parse_args()
    root = args.store.resolve()
    if not (root / "md").is_dir() or not (root / "raw").is_dir():
        sys.exit(f"{root} is not a store (no md/ or raw/). Give a copy made by scripts/bench_data.py build.")
    groups: dict[tuple, list[tuple[str, Path]]] = {}
    for m in docstore.load_all_manifests(root / "md").values():
        name = m.raw_path.split("/", 5)[5]
        if not name.lower().endswith(CONVERTED):
            continue
        original = root / "raw" / m.raw_path.split("/", 1)[1]
        groups.setdefault((m.category, m.vendor, m.tool, m.version, m.is_latest), []).append((name, original))
    jobs = []  # each call passes its group's latest flag (--not-latest), so the order of calls doesn't matter
    for key in sorted(groups):
        files = sorted(groups[key])
        jobs += [(key, files[i:i + args.shard]) for i in range(0, len(files), args.shard)]
    env = dict(os.environ, HF_HUB_OFFLINE="1")

    def run(job) -> dict:
        (category, vendor, tool, version, latest), files = job
        with tempfile.TemporaryDirectory(prefix="bench-reconvert-") as tmp:
            folder = Path(tmp) / "in"
            for name, original in files:
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, folder / name)
            cmd = [sys.executable, "-m", "docrag_ingest", "add", str(folder), "--md", str(root / "md"),
                   "--raw", str(root / "raw"), "--archive", str(root / "archive"), "--category", category,
                   "--vendor", vendor, "--tool", tool, "--version", version, "--converter", args.converter,
                   "--reconvert", "--no-index"] + ([] if latest else ["--not-latest"])
            t = time.time()
            r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        try:
            results = json.loads(r.stdout)["results"]
        except (ValueError, KeyError):
            results = []
        return {"group": f"{category}/{vendor}/{tool}/{version}", "files": len(files), "exit": r.returncode,
                "secs": round(time.time() - t, 1), "results": results, "stderr": r.stderr.strip()[-4000:]}

    t = time.time()
    out = []
    # groups with few files (the PDFs) first, so the long ones don't wait at the end
    jobs.sort(key=lambda j: len(j[1]))
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        for res in pool.map(run, jobs):
            print(f"{res['group']}: {res['files']} file(s), exit {res['exit']}, {res['secs']} s", flush=True)
            out.append(res)
    failed = [r for r in out if r["exit"] != 0]
    report = {"store": str(root), "converter": args.converter, "documents": sum(len(j[1]) for j in jobs),
              "calls": len(jobs), "failed_calls": len(failed), "wall_secs": round(time.time() - t, 1), "calls_detail": out}
    dest = root.parent / f"{root.name}-reconvert.json"
    dest.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "calls_detail"}))
    for r in failed:
        print(f"{r['group']} failed: {r['stderr'][-600:]}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
