"""scripts/bench_data.py: a snapshot of the benchmark stores rebuilds them exactly, and damage is caught. The
stores are written by docrag add."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from conftest import REPO, add, png_bytes
from units_helpers import manifests

SCRIPT = REPO / "scripts" / "bench_data.py"


def run(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd, capture_output=True, text=True,
                          timeout=600)


def rows(root: Path) -> set:
    return {(m["md_path"], m["raw_sha256"], m["is_latest"]) for m in manifests(root / "md").values()}


def test_snapshot_fetch_build_and_restore(tmp_path: Path, env: dict) -> None:
    main, hard = tmp_path / "main", tmp_path / "hard"

    def put(store: Path, name: str, data: bytes, tool: str, version: str) -> None:
        src = tmp_path / "src" / name
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(data)
        r = add(store, [src], tmp_path, env, tool=tool, version=version, extra=["--name", name, "--no-index"])
        assert r.returncode == 0, r.stderr

    put(main, "spec.md", b"# Spec\n\nv1 says 5 V\n", "widget", "1")
    put(main, "spec.md", b"# Spec\n\nv2 says 3.3 V\n", "widget", "2")
    put(main, "notes.md", b"# Notes\n", "board", "A")
    put(main, "sub/deep.md", b"# Deep\n", "board", "A")
    fixture = tmp_path / "fixture"
    (fixture / "pins_assets").mkdir(parents=True)
    (fixture / "pins.md").write_text("# Pins\n\n![Bump map](pins_assets/fig_001.png)\n")
    (fixture / "pins_assets" / "fig_001.png").write_bytes(png_bytes(3))
    r = add(main, [fixture], tmp_path, env, tool="pins", version="1", extra=["--no-index"])
    assert r.returncode == 0, r.stderr
    assert (main / "md/docs/acme/pins/v1/pins_assets/fig_001.png").is_file()
    shutil.copytree(main, hard)
    put(hard, "heron.md", b"# Heron\n", "heron", "1")
    # a later version in the hard store only: it clears the latest flag main's v2 row has
    put(hard, "spec.md", b"# Spec\n\nv3 says 1.8 V\n", "widget", "3")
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
