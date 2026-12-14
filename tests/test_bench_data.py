"""scripts/bench_data.py: a snapshot of the benchmark stores rebuilds them exactly, and damage is caught."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from conftest import png_bytes
from docrag_ingest import cli, store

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
    fixture = tmp_path / "fixture"
    (fixture / "pins_assets").mkdir(parents=True)
    (fixture / "pins.md").write_text("# Pins\n\n![Bump map](pins_assets/fig_001.png)\n")
    (fixture / "pins_assets" / "fig_001.png").write_bytes(png_bytes(3))
    assert cli.main(["add", str(fixture), "--md", str(main / "md"), "--raw", str(main / "raw"),
                     "--archive", str(main / "archive"), "--category", "docs", "--vendor", "acme", "--tool", "pins",
                     "--version", "1", "--no-index"]) == 0
    assert (main / "md/docs/acme/pins/v1/pins_assets/fig_001.png").is_file()
    shutil.copytree(main, hard)
    store.ingest_file(hard / "md", hard / "raw", "heron.md", b"# Heron\n", opts("heron", "1"))
    # a later version in the hard store only: it clears the latest flag main's v2 row has
    store.ingest_file(hard / "md", hard / "raw", "spec.md", b"# Spec\n\nv3 says 1.8 V\n", opts("widget", "3"))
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
    assert sorted(e["store"] for e in entries) == ["hard"] * 3 + ["main"] * 5

    built = run("build", str(data), str(tmp_path / "stores"), cwd=tmp_path)
    assert built.returncode == 0, built.stderr
    assert "The stores match the benchmarked data." in built.stdout, built.stdout
    stores = tmp_path / "stores"
    assert rows(stores / "main") == rows(main) and rows(stores / "hard") == rows(hard)
    assert not list((stores / "main_plain").rglob("*.zst")) and (stores / "hard_originals").is_dir()

    for built, source in ((stores / "main", main), (stores / "hard", hard)):
        files = lambda root: {p.relative_to(root).as_posix(): p.read_bytes()  # noqa: E731
                              for p in root.rglob("*") if p.is_file()}
        assert files(built) == files(source)
    (data / "stores/main/md/docs/acme/pins/v1/pins_assets/fig_001.png").unlink()
    damaged = run("build", str(data), str(tmp_path / "stores2"), cwd=tmp_path)
    assert damaged.returncode != 0 and "don't match the snapshot" in damaged.stderr, damaged.stdout
    missing = run("fetch", str(tmp_path / "data3"), "--from", str(tmp_path / "nope.tar.zst"), cwd=tmp_path)
    assert missing.returncode != 0 and "not found" in missing.stderr and "Traceback" not in missing.stderr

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
