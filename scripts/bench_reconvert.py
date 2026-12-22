#!/usr/bin/env python3
"""Reconvert a copy of a benchmark store with docmill, for the docmill gate (AGENTS.md: the whole-corpus benchmark
within 1% of Docling). The benchmarked stores were converted with Docling by docrag 0.4; this gives the same store
as docmill converts it.

    uv run python scripts/bench_reconvert.py /elsewhere/stores-docmill/main --workers 12 [--docrag <program>]

STORE is a store folder (md/, raw/, archive/), normally a copy made by `scripts/bench_data.py build`: it is changed
in place. Every document a converter reads (PDF, DOCX, PPTX, XLSX, HTML) is converted again from its own original
under raw/ by the real writer (`docrag add`; --docrag, default DOCRAG_BIN or this checkout's target/release/docrag),
under the same category, vendor, tool, version, name and latest flag. Markdown and CSV originals are converted by
neither converter and stay as they are, so the two stores differ only in the converter's output.

Publishing into one big version folder rewrites its manifest for every document (about 3 s a page for the
11,919-page PHP manual), so each shard of documents is ingested into its own fresh store under
STORE/../.reconvert-<name>/ in parallel, and the results are then moved into STORE: each document's Markdown and
`<stem>_assets/` replace the old ones, and its manifest row replaces the old row (rows stay sorted by md_path).
That is the layout the writer would leave; only the route is shorter. A document the converter refuses is dropped
from its shard (the rest go on) and removed from STORE, as a store made with that converter would lack it; the
report lists it. DOCRAG_DOCMILL passes through. Writes
STORE/../<name>-reconvert.json with every docrag add result and exits 1 if any document failed.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONVERTED = (".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm")


def assets_of(md: Path) -> Path:
    name = md.name.removesuffix(".zst").removesuffix(".md")
    return md.with_name(name + "_assets")


def read_manifest(path: Path) -> tuple[str, dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[0], {line.split("\t", 1)[0]: line for line in lines[1:] if line}


def manifest_rows(md: Path) -> list[dict]:
    """Every row of the version manifests (md/<category>/<vendor>/<tool>/<version>/manifest.tsv) as named columns."""
    rows = []
    for manifest in sorted(md.glob("*/*/*/*/manifest.tsv")):
        if not any(part.startswith(".") for part in manifest.relative_to(md).parts):
            header, lines = read_manifest(manifest)
            rows += [dict(zip(header.split("\t"), line.split("\t"))) for line in lines.values()]
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("store", type=Path)
    ap.add_argument("--docrag", type=Path, help="docrag program (default: DOCRAG_BIN or target/release/docrag)")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--shard", type=int, default=100, help="documents per docrag add call")
    args = ap.parse_args()
    docrag = (args.docrag or Path(os.environ.get("DOCRAG_BIN") or REPO / "target" / "release" /
                                  ("docrag.exe" if os.name == "nt" else "docrag"))).resolve()
    if not docrag.is_file():
        sys.exit(f"{docrag} not found. Build it (cargo build --release) or pass --docrag, then retry.")
    root = args.store.resolve()
    if not (root / "md").is_dir() or not (root / "raw").is_dir():
        sys.exit(f"{root} is not a store (no md/ or raw/). Give a copy made by scripts/bench_data.py build.")
    work = root.parent / f".reconvert-{root.name}"
    if work.exists():
        sys.exit(f"{work} exists from an earlier run. Delete it, start again from a fresh copy of the store.")
    groups: dict[tuple, list[tuple[str, Path, str]]] = {}
    for m in manifest_rows(root / "md"):
        name = m["raw_path"].split("/", 5)[5]
        if name.lower().endswith(CONVERTED):
            groups.setdefault((m["category"], m["vendor"], m["tool"], m["version"], m["is_latest"] == "true"),
                              []).append((name, root / "raw" / m["raw_path"].split("/", 1)[1], m["md_path"]))
    # A missing docmill or missing models makes docrag refuse every document, which must not empty the store.
    with tempfile.TemporaryDirectory(prefix="bench-reconvert-") as tmp:
        stores = [arg for d in ("md", "raw", "archive") for arg in (f"--{d}", f"{tmp}/{d}")]
        for d in ("md", "raw", "archive"):
            Path(tmp, d).mkdir()
        r = subprocess.run([str(docrag), "add", str(REPO / "tests" / "fixtures" / "stations.pdf"), *stores, "--vendor", "v",
                            "--tool", "t", "--version", "1", "--no-index"], capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"docrag can't convert a test PDF, so nothing was changed. Check docmill and its models.\n{r.stderr.strip()}")
    jobs = []
    for key in sorted(groups):
        files = sorted(groups[key])
        jobs += [(key, files[i:i + args.shard]) for i in range(0, len(files), args.shard)]
    jobs.sort(key=lambda j: len(j[1]))  # the single large PDFs first, so they don't hold up the end
    env = dict(os.environ)

    def run(k: int) -> dict:
        (category, vendor, tool, version, latest), files = jobs[k]
        dest = work / str(k)
        for d in ("md", "raw", "archive"):
            (dest / d).mkdir(parents=True)
        with tempfile.TemporaryDirectory(prefix="bench-reconvert-") as tmp:
            folder = Path(tmp) / "in"
            for name, original, _ in files:
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, folder / name)
            cmd = [str(docrag), "add", str(folder), "--md", str(dest / "md"),
                   "--raw", str(dest / "raw"), "--archive", str(dest / "archive"), "--category", category,
                   "--vendor", vendor, "--tool", tool, "--version", version,
                   "--no-index"] + ([] if latest else ["--not-latest"])
            t = time.time()
            refused: dict[str, str] = {}  # name -> why
            while True:  # the writer stops at the first file it can't convert: drop that file and go on
                r = subprocess.run(cmd, env=env, capture_output=True, text=True)
                bad = re.search(r"Could not finish (.+?)\. ", r.stderr)
                if r.returncode == 0 or not bad or not (folder / bad[1]).is_file():
                    break
                refused[bad[1]] = r.stderr.strip()[-1000:]
                (folder / bad[1]).unlink()
        try:
            results = json.loads(r.stdout)["results"]
        except (ValueError, KeyError):
            results = []
        return {"job": k, "group": f"{category}/{vendor}/{tool}/{version}", "files": len(files), "exit": r.returncode,
                "secs": round(time.time() - t, 1), "refused": refused, "results": results,
                "stderr": r.stderr.strip()[-4000:]}

    t = time.time()
    out = []
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        for res in pool.map(run, range(len(jobs))):
            print(f"{res['group']} #{res['job']}: {res['files']} file(s), exit {res['exit']}, {res['secs']} s",
                  flush=True)
            out.append(res)
    convert_secs = round(time.time() - t, 1)

    # Move the shards' output into the store, one version folder (and manifest) at a time.
    moved, missing = 0, []
    refused_paths = {md_path: r["job"] for r in out for name, _, md_path in jobs[r["job"]][1]
                     if name in r["refused"]}
    by_folder: dict[Path, list[tuple[int, str]]] = {}
    for k, (_, files) in enumerate(jobs):
        for _, _, md_path in files:
            by_folder.setdefault((root / "md" / md_path).parent, []).append((k, md_path))
    for folder, docs in sorted(by_folder.items()):
        manifest = next(p for p in [folder, *folder.parents] if (p / "manifest.tsv").is_file()) / "manifest.tsv"
        header, rows = read_manifest(manifest)
        shard_rows: dict[int, dict[str, str]] = {}
        for k, md_path in docs:
            src = work / str(k) / "md" / md_path
            if k not in shard_rows:
                shard_manifest = work / str(k) / "md" / manifest.relative_to(root / "md")
                shard_header, shard_rows[k] = read_manifest(shard_manifest) if shard_manifest.is_file() else ("", {})
                if shard_header.count("\t") > header.count("\t"):  # a legacy manifest without md_sha256
                    pad = "\t" * (shard_header.count("\t") - header.count("\t"))
                    header, rows = shard_header, {p: line + pad for p, line in rows.items()}
            dst = root / "md" / md_path
            if refused_paths.get(md_path) == k:  # the converter can't read it: a store made with it lacks it
                dst.unlink()
                if assets_of(dst).is_dir():
                    shutil.rmtree(assets_of(dst))
                rows.pop(md_path, None)
                continue
            if not src.is_file() or md_path not in shard_rows[k]:
                missing.append(md_path)
                continue
            dst.unlink()
            shutil.copy2(src, dst)
            if assets_of(dst).is_dir():
                shutil.rmtree(assets_of(dst))
            if assets_of(src).is_dir():
                shutil.copytree(assets_of(src), assets_of(dst))
            rows[md_path] = shard_rows[k][md_path]
            moved += 1
        tmp = manifest.with_name(".manifest.tsv.tmp")
        tmp.write_text("\n".join([header, *(rows[p] for p in sorted(rows))]) + "\n", encoding="utf-8")
        os.replace(tmp, manifest)
    failed = [r for r in out if r["exit"] != 0]
    report = {"store": str(root), "converter": "docmill", "documents": sum(len(j[1]) for j in jobs),
              "moved": moved, "refused": sorted(refused_paths), "missing": missing, "calls": len(jobs), "failed_calls": len(failed),
              "convert_wall_secs": convert_secs, "wall_secs": round(time.time() - t, 1), "calls_detail": out}
    (root.parent / f"{root.name}-reconvert.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("calls_detail", "missing")}
                     | {"missing": len(missing)}))
    for r in failed:
        print(f"{r['group']} #{r['job']} failed: {r['stderr'][-600:]}", file=sys.stderr)
    if not failed and not missing and work.exists():
        shutil.rmtree(work)
    return 1 if failed or missing else 0


if __name__ == "__main__":
    sys.exit(main())
