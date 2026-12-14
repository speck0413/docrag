#!/usr/bin/env python3
"""Lay out a store's original files the way their owner had them, for the benchmark's `originals` arm.

    python3 scripts/make_originals_copy.py <store> <dest>

<store>/raw/{category}/{vendor}/{tool}/{version}-{hash}/{name} becomes <dest>/{category}/{vendor}/{tool}/{version}/{name},
the same folders as the Markdown store. A Markdown original keeps the figure folders it links to (they sat beside
it when it was ingested). Nothing converted is copied: PDFs, Office files and HTML stay as they are.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

HASH = re.compile(r"-[0-9a-f]{12}$")


def main(store: Path, dest: Path) -> None:
    if dest.exists():
        sys.exit(f"{dest} already exists; remove it or pick another folder.")
    raw = store / "raw"
    copied = 0
    for src in sorted(p for p in raw.rglob("*") if p.is_file()):
        parts = src.relative_to(raw).parts
        if len(parts) < 5:  # the writer's own files at the top of raw/ (".docrag-owner", ".owner.lock")
            continue
        version = HASH.sub("", parts[3])
        rel = Path(*parts[:3], version, *parts[4:])
        out = dest / rel
        if out.exists():
            sys.exit(f"two originals both map to {rel}; this store can't be laid out flat.")
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, out)
        copied += 1
        if src.suffix.lower() == ".md":
            text = src.read_text(encoding="utf-8", errors="replace")
            for folder in sorted(set(re.findall(r"\]\(<?([\w.\-]+_assets)/", text))):
                assets = store / "md" / rel.parent / folder
                if assets.is_dir() and not (out.parent / folder).exists():
                    shutil.copytree(assets, out.parent / folder)
    print(f"{copied} originals in {dest}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(Path(sys.argv[1]), Path(sys.argv[2]))
