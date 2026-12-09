"""Shared parameterized Rust + Python parity test suite (Section 13).

Every test runs against BOTH the pure-Rust binary (`./target/release/docrag`)
and the Python CLI (`uv run docrag`), plus a direct stdout diff test verifying
byte-for-byte parity on the same fixture store.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RUST_BIN = REPO / "target" / "release" / ("docrag.exe" if os.name == "nt" else "docrag")
PY_CMD = [sys.executable, "-m", "docrag.cli"]

# Minimal 1x1 valid PNG bytes
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1sAAAAASUVORK5CYII="
)


def _cmd(impl: str, *args: str) -> list[str]:
    if impl == "rust":
        assert RUST_BIN.is_file(), f"Rust binary not built: {RUST_BIN}"
        return [str(RUST_BIN), *args]
    return [*PY_CMD, *args]


def _run(impl: str, *args: str, cwd: Path | None = None, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _cmd(impl, *args),
        cwd=cwd or REPO,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _make_store(tmp_path: Path, impl: str = "python") -> tuple[Path, Path, Path]:
    raw_dir = tmp_path / "raw"
    md_dir = tmp_path / "md"
    cfg = tmp_path / "docrag.toml"
    cfg.write_text(
        f'mode = "local"\nallow_upload = true\n\n[paths]\nraw_dir = "{raw_dir.as_posix()}"\nmd_dir = "{md_dir.as_posix()}"\n',
        encoding="utf-8",
    )
    # Upload v1.0
    v1 = tmp_path / "spec_v1.md"
    v1.write_text("# Widget Spec\n<!-- page: 1 -->\nPull-up resistor is 10 kOhm.\n", encoding="utf-8")
    r1 = _run(impl, "--config", str(cfg), "upload", str(v1), "--name", "spec.md", "--vendor", "acme", "--tool", "widget", "--version", "1.0")
    assert r1.returncode == 0, r1.stderr

    # Upload v2.0 (latest — flips v1.0 to superseded)
    v2 = tmp_path / "spec_v2.md"
    v2.write_text(
        "# Widget Spec\n<!-- page: 4 -->\nPull-up resistor is 4.7 kOhm.\n"
        "![fig_001 (p.4): Package outline](spec_assets/fig_001.png)\n"
        "Bump pitch is 0.4 mm.\n",
        encoding="utf-8",
    )
    r2 = _run(impl, "--config", str(cfg), "upload", str(v2), "--name", "spec.md", "--vendor", "acme", "--tool", "widget", "--version", "2.0")
    assert r2.returncode == 0, r2.stderr

    # Place a real PNG figure next to v2.0
    fig = md_dir / "docs" / "acme" / "widget" / "v2.0" / "spec_assets" / "fig_001.png"
    fig.parent.mkdir(parents=True, exist_ok=True)
    fig.write_bytes(TINY_PNG)
    return raw_dir, md_dir, cfg


@pytest.mark.parametrize("impl", ["rust", "python"])
def test_upload_disabled_by_default(tmp_path: Path, impl: str) -> None:
    cfg = tmp_path / "docrag.toml"
    cfg.write_text(f'mode = "local"\nallow_upload = false\n[paths]\nmd_dir = "{(tmp_path / "md").as_posix()}"\n')
    r = _run(impl, "--config", str(cfg), "upload", "--text", "hello", "--vendor", "a", "--tool", "b", "--version", "1.0")
    assert r.returncode != 0
    assert "disabled" in r.stderr.lower()


@pytest.mark.parametrize("impl", ["rust", "python"])
def test_storage_layout_upload_noop_and_replace_archive(tmp_path: Path, impl: str) -> None:
    raw_dir, md_dir, cfg = _make_store(tmp_path, impl)

    # Root must NOT have manifest.tsv (per-folder manifests only)
    assert not (md_dir / "manifest.tsv").exists()
    assert (md_dir / "docs" / "manifest.tsv").is_file()

    # Original stored under raw/acme/widget/v1.0-<sha12>/spec.md and is read-only
    v1_dirs = list((raw_dir / "acme" / "widget").glob("v1.0-*"))
    assert len(v1_dirs) == 1
    orig_file = v1_dirs[0] / "spec.md"
    assert orig_file.is_file()
    assert not (orig_file.stat().st_mode & stat.S_IWUSR)

    # Same version + same hash -> no-op ("already_ingested")
    v1_again = tmp_path / "spec_v1.md"
    r_same = _run(impl, "--config", str(cfg), "upload", str(v1_again), "--name", "spec.md", "--vendor", "acme", "--tool", "widget", "--version", "1.0", "--not-latest")
    assert r_same.returncode == 0
    assert json.loads(r_same.stdout)["results"][0]["status"] == "already_ingested"

    # Same version + different hash WITHOUT --replace -> fails
    v1_diff = tmp_path / "spec_v1_diff.md"
    v1_diff.write_text("# Widget Spec\nPull-up resistor is 8.2 kOhm.\n", encoding="utf-8")
    r_fail = _run(impl, "--config", str(cfg), "upload", str(v1_diff), "--name", "spec.md", "--vendor", "acme", "--tool", "widget", "--version", "1.0", "--not-latest")
    assert r_fail.returncode != 0
    assert "replace" in r_fail.stderr.lower()

    # Same version + different hash WITH --replace -> succeeds & archives old original
    r_rep = _run(impl, "--config", str(cfg), "upload", str(v1_diff), "--name", "spec.md", "--vendor", "acme", "--tool", "widget", "--version", "1.0", "--not-latest", "--replace")
    assert r_rep.returncode == 0, r_rep.stderr
    assert json.loads(r_rep.stdout)["results"][0]["status"] == "ingested"
    archived = list((tmp_path / "archive" / "acme" / "widget").glob("v1.0-*"))
    assert len(archived) == 1


@pytest.mark.parametrize("impl", ["rust", "python"])
def test_version_selection_flags_and_figure_grep(tmp_path: Path, impl: str) -> None:
    _, _, cfg = _make_store(tmp_path, impl)

    # Default grep returns latest (v2.0) ONLY + summary header + figure annotation
    r_def = _run(impl, "--config", str(cfg), "grep", "-n", "-i", "-E", "resistor")
    assert r_def.returncode == 0, r_def.stderr
    assert "1 match in 1 file across 1 source" in r_def.stdout
    assert "4.7 kOhm" in r_def.stdout
    assert "10 kOhm" not in r_def.stdout
    assert "[acme/widget v2.0 (latest)]" in r_def.stdout
    assert "[figure: docs/acme/widget/v2.0/spec_assets/fig_001.png | fig_001 (p.4): Package outline]" in r_def.stdout

    # --version v1.0 returns ONLY superseded v1.0
    r_v1 = _run(impl, "--config", str(cfg), "grep", "--version", "v1.0", "resistor")
    assert "10 kOhm" in r_v1.stdout
    assert "4.7 kOhm" not in r_v1.stdout
    assert "(superseded)" in r_v1.stdout

    # Repeatable --version v1.0 --version v2.0 returns BOTH
    r_both = _run(impl, "--config", str(cfg), "grep", "--version", "v1.0", "--version", "v2.0", "resistor")
    assert "10 kOhm" in r_both.stdout and "4.7 kOhm" in r_both.stdout

    # --all-versions returns BOTH
    r_all = _run(impl, "--config", str(cfg), "grep", "--all-versions", "resistor")
    assert "2 matches in 2 files across 1 source" in r_all.stdout

    # -s case-sensitive
    r_cs = _run(impl, "--config", str(cfg), "grep", "-s", "RESISTOR")
    assert "0 matches in 0 files" in r_cs.stdout

    # stat shows real raw_path, raw_sha256, and all versions
    r_st = _run(impl, "--config", str(cfg), "stat", "docs/acme/widget/v2.0/spec.md.zst")
    assert r_st.returncode == 0
    st = json.loads(r_st.stdout)[0]
    assert st["is_latest"] is True
    assert st["raw_path"].startswith("raw/acme/widget/v2.0-")
    assert len(st["raw_sha256"]) == 64
    assert len(st["versions"]) == 2


@pytest.mark.parametrize("impl", ["rust", "python"])
def test_federated_dedupe_by_sha256(tmp_path: Path, impl: str) -> None:
    # Build two separate stores containing the EXACT SAME original bytes under different version labels
    s1 = tmp_path / "s1"
    s2 = tmp_path / "s2"
    for root, ver in ((s1, "1.0"), (s2, "1.0-mirror")):
        c = root / "cfg.toml"
        root.mkdir()
        c.write_text(f'mode = "local"\nallow_upload = true\n[paths]\nraw_dir = "{(root / "raw").as_posix()}"\nmd_dir = "{(root / "md").as_posix()}"\n')
        f = root / "same.md"
        f.write_text("# Shared Spec\nUniqueTokenXYZ = 42\n", encoding="utf-8")
        assert _run(impl, "--config", str(c), "upload", str(f), "--vendor", "acme", "--tool", "shared", "--version", ver).returncode == 0

    fed_cfg = tmp_path / "fed.toml"
    fed_cfg.write_text(
        f'[[sources]]\nname = "alpha"\ntype = "local"\nmd_dir = "{(s1 / "md").as_posix()}"\n\n'
        f'[[sources]]\nname = "beta"\ntype = "local"\nmd_dir = "{(s2 / "md").as_posix()}"\n'
    )
    r = _run(impl, "--config", str(fed_cfg), "grep", "UniqueTokenXYZ")
    assert r.returncode == 0, r.stderr
    # Collapsed into 1 file across 2 sources, listing BOTH labels!
    assert "1 match in 1 file across 2 sources" in r.stdout
    assert "alpha | acme/shared v1.0 (latest)" in r.stdout
    assert "beta | acme/shared v1.0-mirror (latest)" in r.stdout


@pytest.mark.parametrize("impl", ["rust", "python"])
def test_mcp_stdio_and_lancedb_visibility(tmp_path: Path, impl: str) -> None:
    _, md_dir, cfg = _make_store(tmp_path, impl)

    # Without .lancedb: `search` must NOT appear in --help or MCP tools/list
    r_help = _run(impl, "--config", str(cfg), "--help")
    assert "search" not in r_help.stdout.lower().split("commands:")[-1]

    mcp_in = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "image", "arguments": {"images": ["docs/acme/widget/v2.0/spec_assets/fig_001.png"]}}}),
    ]) + "\n"
    r_mcp = _run(impl, "--config", str(cfg), "mcp", input_text=mcp_in)
    assert r_mcp.returncode == 0, r_mcp.stderr
    resps = [json.loads(line) for line in r_mcp.stdout.splitlines() if line.strip()]
    tool_names = [t["name"] for t in resps[1]["result"]["tools"]]
    assert "grep" in tool_names and "image" in tool_names
    assert "upload" not in tool_names
    assert "search" not in tool_names
    # MCP image tool returns actual MCP image content
    img_content = resps[2]["result"]["content"]
    assert any(c.get("type") == "image" and c.get("mimeType") == "image/png" and len(c.get("data", "")) > 20 for c in img_content)

    # Create .lancedb dir -> `search` now appears in --help AND MCP tools/list
    (md_dir / ".lancedb").mkdir()
    r_mcp2 = _run(impl, "--config", str(cfg), "mcp", input_text=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n")
    tool_names2 = [t["name"] for t in json.loads(r_mcp2.stdout.strip())["result"]["tools"]]
    assert "search" in tool_names2


def test_rust_python_exact_stdout_parity(tmp_path: Path) -> None:
    """Direct diff test: Rust and Python CLIs must produce identical output on the same store."""
    _, _, cfg = _make_store(tmp_path, "python")
    commands = [
        ("ls",),
        ("ls", "docs/acme/widget"),
        ("sources",),
        ("find", "Widget"),
        ("stat", "docs/acme/widget/v2.0/spec.md.zst"),
        ("grep", "resistor"),
        ("grep", "--all-versions", "resistor"),
        ("grep", "-l", "--all-versions", "resistor"),
        ("grep", "-c", "--all-versions", "resistor"),
        ("read", "docs/acme/widget/v2.0/spec.md.zst:1-5"),
    ]
    for args in commands:
        rr = _run("rust", "--config", str(cfg), *args)
        rp = _run("python", "--config", str(cfg), *args)
        assert rr.returncode == 0 and rp.returncode == 0, f"failed on {args}: rust={rr.stderr} py={rp.stderr}"
        if args[0] == "stat":
            assert json.loads(rr.stdout) == json.loads(rp.stdout), f"stat mismatch: {rr.stdout} vs {rp.stdout}"
        else:
            assert rr.stdout == rp.stdout, f"stdout parity mismatch on {args}:\nRUST:\n{rr.stdout}\nPY:\n{rp.stdout}"
