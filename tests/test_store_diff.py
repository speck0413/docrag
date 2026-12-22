"""scripts/store_diff.py: a comparison that compared nothing must not look like a perfect match."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import zstandard

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "store_diff.py"


def diff(a: Path, b: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), "--a", str(a), "--b", str(b)], capture_output=True, text=True)


def test_an_empty_or_missing_store_is_an_error(tmp_path: Path):
    r = diff(tmp_path / "none", tmp_path / "nowhere")
    assert r.returncode == 1 and "No documents in" in r.stderr


def test_identical_and_one_sided_documents_are_counted(tmp_path: Path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.md.zst").write_bytes(zstandard.compress(b"one two\n"))
    (b / "same.md").write_bytes(b"one two\n")  # a plain copy compares with a compressed one
    (a / "differs.md").write_bytes(b"one two\n")
    (b / "differs.md").write_bytes(b"one\n")
    (b / "extra.md").write_bytes(b"x\n")
    r = diff(a, b)
    assert r.returncode == 0, r.stderr
    rows = [json.loads(line) for line in r.stdout.splitlines()]
    assert {"compared": 2, "identical": 1, "only_in_a": 0, "only_in_b": 1, "examples_only_in_b": ["extra.md"]} in rows
    assert [row["recall"] for row in rows if row.get("doc")] == [0.5]
