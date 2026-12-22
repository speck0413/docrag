"""scripts/bench_reconvert.py removes what the converter refuses, so it must first know the converter works."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from conftest import RUST, add
from contract_helpers import snapshot

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_reconvert.py"


def test_a_missing_docmill_changes_nothing(tmp_path: Path, env: dict[str, str]):
    page = tmp_path / "page.md"
    page.write_text("# Page\n")
    store = tmp_path / "store"
    assert add(store, [page], tmp_path, env).returncode == 0
    before = snapshot(store)
    r = subprocess.run([sys.executable, str(SCRIPT), str(store), "--docrag", str(RUST)],
                       env=env | {"DOCRAG_DOCMILL": str(tmp_path / "no-docmill")}, capture_output=True, text=True)
    assert r.returncode == 1 and "nothing was changed" in r.stderr, r.stderr
    assert snapshot(store) == before
