"""scripts/bench_data.py: a snapshot of the benchmark stores rebuilds them exactly, and damage is caught."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from docrag_ingest import store

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_data.py"


def run(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd, capture_output=True, text=True,
                          timeout=600)


def rows(root: Path) -> set:
    return {(m.md_path, m.raw_sha256, m.is_latest) for m in store.load_all_manifests(root / "md").values()}


def test_snapshot_fetch_build_and_restore(tmp_path: Path) -> None:
    main, hard = tmp_path / "main", tmp_path / "hard"
    opts = lambda tool, version, **kw: store.IngestOpts("docs", "acme", tool, version, **kw)  # noqa: E731
    store.ingest_file(main / "md", main / "raw", "spec.md", b"# Spec\n\nv1 says 5 V\n", opts("widget", "1"))
    store.ingest_file(main / "md", main / "raw", "spec.md", b"# Spec\n\nv2 says 3.3 V\n", opts("widget", "2"))
    store.ingest_file(main / "md", main / "raw", "notes.md", b"# Notes\n", opts("board", "A"))
    store.ingest_file(main / "md", main / "raw", "sub/deep.md", b"# Deep\n", opts("board", "A"))
    shutil.copytree(main, hard)
    store.ingest_file(hard / "md", hard / "raw", "heron.md", b"# Heron\n", opts("heron", "1"))
    results = tmp_path / "results"
    results.mkdir()
    (results / "benchmark_x.json").write_text('{"score": 1}\n')

    snap = tmp_path / "snap"
    made = run("snapshot", str(snap), "--main", str(main), "--hard", str(hard), "--results", str(results),
               cwd=tmp_path)
    assert made.returncode == 0, made.stderr
    archive = next(snap.glob("docrag-bench-data-*.tar.zst"))
    assert archive.name in (snap / "SHA256SUMS").read_text()

    data = tmp_path / "data"
    fetched = run("fetch", str(data), "--from", str(archive), cwd=tmp_path)
    assert fetched.returncode == 0, fetched.stderr
    entries = json.loads((data / "index.json").read_text())["entries"]
    assert sorted(e["store"] for e in entries) == ["hard"] + ["main"] * 4

    built = run("build", str(data), str(tmp_path / "stores"), cwd=tmp_path)
    assert built.returncode == 0, built.stderr
    assert "The stores match the benchmarked data." in built.stdout, built.stdout
    stores = tmp_path / "stores"
    assert rows(stores / "main") == rows(main) and rows(stores / "hard") == rows(hard)
    assert not list((stores / "main_plain").rglob("*.zst")) and (stores / "hard_originals").is_dir()

    restored = tmp_path / "restored"
    restored.mkdir()
    back = run("restore-results", str(archive), "--to", str(restored), cwd=tmp_path)
    assert back.returncode == 0, back.stderr
    assert (restored / "benchmark_x.json").read_text() == '{"score": 1}\n'

    damaged = bytearray(archive.read_bytes())
    damaged[len(damaged) // 2] ^= 0xFF
    archive.write_bytes(bytes(damaged))
    refused = run("fetch", str(tmp_path / "data2"), "--from", str(archive), cwd=tmp_path)
    assert refused.returncode != 0 and "SHA256SUMS" in refused.stderr
