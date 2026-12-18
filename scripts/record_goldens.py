#!/usr/bin/env python3
"""Record tests/goldens/ from docrag 0.4's Python writer, as they were made.

docrag 0.4 wrote stores with a Python program, `docrag-ingest` (src/docrag_ingest/), which 0.5.0 replaced with the
Rust writer inside docrag. The tests that compared the two writers at run time now compare the Rust writer with the
Python writer's recorded answers: stores (every file, mode and byte, figures by pixels), stdout, exit codes and
error sentences. This script records them again from the last commit that has the Python writer:

    python3 scripts/record_goldens.py [--commit 60253f9] [--python-dir DIR] [pytest arguments]

1. It extracts the commit's Python writer (src/, pyproject.toml, uv.lock) into DIR (default: a folder in the
   system's temporary directory) with `git archive`, and builds its environment with `uv sync --frozen` (Docling,
   docling-core, Pillow, pypdfium2, pytest; this downloads packages the first time).
2. It runs this checkout's tests (default: all of tests/) with that environment's Python and
   DOCRAG_RECORD_GOLDENS=DIR/src. In that mode a test that uses the `golden` fixture runs the Python writer for
   each answer, asserts that this checkout's Rust writer (target/release/docrag: run `cargo build --release`
   first) gives the same answer, and keeps the Python one.
3. At the end, pytest writes the answers of every passing golden test into tests/goldens/<module>.json (other
   tests' entries in a file are kept). Temporary folders are written as <tmp>; long or binary content as its
   SHA-256 and size.

The goldens committed with 0.5.0 were recorded on Linux x86-64 from commit 60253f9 with Python 3.12 and the
packages its uv.lock pins. On Windows the same command records into tests/goldens/windows/ only the answers that
differ from the Linux ones (docrag 0.4's Windows paths, Pillow's zlib, ...); tests/conftest.py reads them in their
place on Windows. CI records them on windows-latest:

    gh workflow run release.yml --ref <branch> -f record_goldens=true

and uploads tests/goldens/windows as the artifact windows-goldens, to commit. Review `git diff tests/goldens` after recording: a change there is a change in what the
Rust writer is held to.
"""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def main() -> int:
    if os.name != "nt":
        os.umask(0o002)  # the umask tests/conftest.py runs under, since the goldens record modes
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--commit", default="60253f9", help="commit with the Python writer (default 60253f9)")
    parser.add_argument("--python-dir", type=Path, default=Path(tempfile.gettempdir()) / "docrag-python-writer")
    args, pytest_args = parser.parse_known_args()
    folder = args.python_dir.resolve()
    if not (folder / "src" / "docrag_ingest").is_dir():
        folder.mkdir(parents=True, exist_ok=True)
        archive = subprocess.run(["git", "-C", str(REPO), "archive", args.commit, "src", "pyproject.toml", "uv.lock",
                                  "README.md", "LICENSE"], check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:  # Python's tar: Windows has no GNU tar on PATH
            tar.extractall(folder, filter="data")
    subprocess.run(["uv", "sync", "--frozen", "--extra", "dev", "--extra", "search", "--extra", "captions"],
                   cwd=folder, check=True)
    python = folder / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    rust = REPO / "target" / "release" / ("docrag.exe" if os.name == "nt" else "docrag")
    if not rust.exists():
        sys.exit(f"Build {rust} first: cargo build --release")
    env = {**os.environ, "DOCRAG_RECORD_GOLDENS": str(folder / "src")}
    return subprocess.run([str(python), "-m", "pytest", "-p", "no:cacheprovider", *(pytest_args or ["tests"])],
                          cwd=REPO, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
