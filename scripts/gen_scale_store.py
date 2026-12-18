"""Build a fresh synthetic store with docrag add and the offline hash model.

The docrag program is --docrag (default: DOCRAG_BIN or this checkout's target/release/docrag).
"""

import argparse
import os
import random
import subprocess
import time
from pathlib import Path


def generate(folder: Path, count: int, vendors: int, tools: int):
    rng = random.Random(7)
    words = ("voltage current register clock reset pin package thermal timing interface bus sensor power "
             "supply ground enable status control output input mode default range limit typical maximum").split()
    for i in range(count):
        target = folder
        if vendors:
            target /= f"vendor{i % vendors:03d}"
            target /= f"tool{(i // vendors) % tools:02d}"
        target.mkdir(parents=True, exist_ok=True)
        body = [f"# Document {i}", "", f"Unique token: TOK{i:07d}", ""]
        for s in range(12):
            body.append(f"## Section {s}")
            body.append(" ".join(rng.choice(words) for _ in range(60)) + f" value {rng.randint(1, 999)} mV.")
        (target / f"doc{i:06d}.md").write_text("\n".join(body) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("documents", type=int, help="documents per category")
    parser.add_argument("--categories", type=int, default=1)
    parser.add_argument("--vendors", type=int, default=0, help="optional vendor subdirectories")
    parser.add_argument("--tools", type=int, default=20)
    parser.add_argument("--docrag", type=Path, help="docrag program (default: DOCRAG_BIN or target/release/docrag)")
    args = parser.parse_args()
    if min(args.documents, args.categories, args.tools) < 1 or args.vendors < 0:
        parser.error("Choose positive counts or zero vendors for flat inputs.")
    docrag = (args.docrag or Path(os.environ.get("DOCRAG_BIN") or Path(__file__).resolve().parents[1] / "target" /
                                  "release" / ("docrag.exe" if os.name == "nt" else "docrag"))).resolve()
    if not docrag.is_file():
        parser.error(f"{docrag} not found. Build it (cargo build --release) or pass --docrag.")
    args.out.mkdir(parents=True)
    names = [f"cat{i:02d}" for i in range(args.categories)]
    (args.out / "docrag.toml").write_text(
        f'categories = {names!r}\nsearch = true\n[paths]\nmd_dir = "md"\nraw_dir = "raw"\narchive_dir = "archive"\n', encoding="utf-8")
    generate(args.out / "input", args.documents, args.vendors, args.tools)

    def run(*cmd):
        start = time.monotonic()
        subprocess.run([str(docrag), *cmd, "--config", "docrag.toml"],
                       cwd=args.out, stdout=subprocess.DEVNULL, check=True,
                       env=dict(os.environ, DOCRAG_EMBED_MODEL="hash"))
        print(*cmd, f"{time.monotonic() - start:.2f} s", flush=True)

    for name in names:
        run("add", "input", "--category", name, "--vendor", "v", "--tool", "t", "--version", "1", "--no-index")
    run("index")


if __name__ == "__main__":
    main()
