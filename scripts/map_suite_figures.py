#!/usr/bin/env python3
"""Map a suite's figure names from one converter's store to another's, for scripts/run_v2_3arm_bench.py
(BENCH_SUITE): docmill numbers a document's figures differently from Docling.

    uv run python scripts/map_suite_figures.py eval/v2_benchmark_suite.json --from /stores/docling/main/md \\
        --to /stores/docmill/main/md --out /elsewhere/v2_benchmark_suite.docmill.json

For every figure a fact names (a path suffix such as `tps22916_assets/fig_052.png`), find the Markdown file in
--from that links it and the page its link names (`![fig_052 (p.24): caption](...)`), then the same Markdown file in --to
and the figures it links on that page. The one whose pixels are closest (both scaled to 128x128 grey) replaces the
name. A figure linked from a document that is the same in both stores (an unconverted Markdown fixture) keeps
its name, and so does one with no counterpart on that page (the fact then can't be cited by figure in the
other store, which is a real difference). Prints the mapping with each distance; check it by eye.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

LINK = re.compile(r"!\[(fig_\d+) \(p\.(\d+)\)[^\]\n]*\]\(<?([^)<>]+?)>?\)")


def read_md(path: Path) -> str:
    if path.suffix == ".zst":
        import zstandard

        return zstandard.ZstdDecompressor().stream_reader(path.read_bytes()).read().decode("utf-8")
    return path.read_text(encoding="utf-8")


def figures(md: Path) -> list[tuple[str, int, Path]]:
    """(link path, page, PNG file) for every figure link of a Markdown file."""
    return [(m[3], int(m[2]), md.parent / m[3]) for m in LINK.finditer(read_md(md))]


def pixels(path: Path):
    from PIL import Image

    with Image.open(path) as im:
        return list(im.convert("L").resize((128, 128)).tobytes())


def distance(a: Path, b: Path) -> float:
    x, y = pixels(a), pixels(b)
    return sum(abs(p - q) for p, q in zip(x, y)) / len(x) / 255


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("suite", type=Path)
    ap.add_argument("--from", dest="src", type=Path, required=True, help="md/ of the store the suite names")
    ap.add_argument("--to", dest="dst", type=Path, required=True, help="md/ of the other converter's store")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    suite = json.loads(args.suite.read_text(encoding="utf-8"))
    names = sorted({f for q in suite for fact in q["facts"] for f in fact.get("figures", [])})
    mapping: dict[str, str] = {}
    for name in names:
        hits = [(md, link, page, png) for md in sorted(args.src.rglob("*.md*")) if md.suffix in (".md", ".zst")
                and (md.parent / name.split("/")[0]).is_dir()
                for link, page, png in figures(md) if link == name or link.endswith("/" + name)]
        same = [h for h in hits if (args.dst / h[0].relative_to(args.src)).is_file()
                and (args.dst / h[0].relative_to(args.src)).read_bytes() == h[0].read_bytes()]
        if same:  # an unconverted document (a Markdown fixture) links it: the name means the same in both stores
            print(f"{name}: linked from {same[0][0].relative_to(args.src)}, which is the same in both stores; kept")
            continue
        if len(hits) != 1:
            print(f"{name}: {len(hits)} links in --from, kept as is", file=sys.stderr)
            continue
        md, link, page, png = hits[0]
        other = args.dst / md.relative_to(args.src)
        if not other.is_file():
            print(f"{name}: {other} missing in --to, kept as is", file=sys.stderr)
            continue
        cands = [(distance(png, p), lk) for lk, pg, p in figures(other) if pg == page and p.is_file()]
        if not cands:
            print(f"{name} (p.{page}): no figure on that page in --to, kept as is")
            continue
        cands.sort()
        mapping[name] = name.rsplit("/", 1)[0] + "/" + cands[0][1].rsplit("/", 1)[-1]
        print(f"{name} (p.{page}) -> {mapping[name]}  distance {cands[0][0]:.3f}; "
              f"others on the page: {[(round(d, 3), lk.rsplit('/', 1)[-1]) for d, lk in cands[1:]]}")
    for q in suite:
        for fact in q["facts"]:
            if fact.get("figures"):
                fact["figures"] = [mapping.get(f, f) for f in fact["figures"]]
    args.out.write_text(json.dumps(suite, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.out} ({len(mapping)} of {len(names)} figure names mapped).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
