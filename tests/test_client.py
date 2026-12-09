"""The Rust client: the same answers from a local store and through a server, federation, MCP and figures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import docrag, write_cfg

W = "docs/acme/widget"
COMMANDS = [
    ["ls"], ["ls", W, "internal"], ["sources"], ["sources", "--json"], ["find", "widget", "policy"],
    ["stat", f"{W}/v1.0/ds.md.zst", "docs/nope.md"], ["grep", "Pitch"], ["grep", "-i", "PITCH", "-C", "1"],
    ["grep", "Vcc", "--all-versions"], ["grep", "-c", "e", "--vendor", "acme"], ["grep", "-l", "Vcc", "--subdir", W],
    ["grep", "Vcc", "Shutdown"], ["read", f"{W}/v2.0/ds.md.zst:3-5", f"{W}/v1.0/my notes.txt.zst:1"],
]


@pytest.fixture
def both(corpus: Path, serve) -> tuple[Path, Path]:
    """(local client folder, remote client folder) over the same store."""
    local = write_cfg(corpus / "local", md=corpus / "store/md")
    srv = serve(write_cfg(corpus / "server", md=corpus / "store/md"))
    return local, write_cfg(corpus / "remote", url=srv.url)


@pytest.mark.parametrize("args", COMMANDS, ids=lambda a: " ".join(a))
def test_local_and_server_answer_the_same(both: tuple[Path, Path], env: dict, args: list[str]) -> None:
    a, b = (docrag(args, c, env) for c in both)
    assert (a.returncode, a.stdout) == (b.returncode, b.stdout)
    assert a.stdout.strip()


def test_federation_dedupes_and_warns(corpus: Path, env: dict, serve) -> None:
    srv = serve(write_cfg(corpus / "server", md=corpus / "store/md"))
    extra = (f'[[sources]]\nname = "srv"\ntype = "remote"\nurl = "{srv.url}"\n'
             f'[[sources]]\nname = "loc"\nmd_dir = {json.dumps(str(corpus / "store/md"))}\n'
             '[[sources]]\nname = "dead"\ntype = "remote"\nurl = "http://127.0.0.1:9"\n')
    c = write_cfg(corpus / "fed", extra=extra)
    r = docrag(["grep", "Pitch"], c, env)
    assert r.returncode == 0
    assert r.stderr.startswith("docrag warning: source 'dead' unreachable:")
    lines = r.stdout.splitlines()
    assert lines[0] == "2 matches in 1 file across 3 sources"
    assert lines[1].startswith("[srv | acme/widget v2.0 (latest), loc | acme/widget v2.0 (latest)] ")


def test_bad_regex_through_server_is_an_error(both: tuple[Path, Path], env: dict) -> None:
    r = docrag(["grep", "("], both[1], env)
    assert r.returncode == 1 and "invalid regex" in r.stderr


def test_remote_figures_keep_their_store_path(both: tuple[Path, Path], env: dict, tmp_path: Path) -> None:
    """Two figures with the same file name in different folders must not overwrite each other."""
    figs = [f"{W}/v1.0/ds_assets/fig_001.png", f"{W}/v2.0/ds_assets/fig_001.png"]
    paths = docrag(["image", *figs], both[1], env).stdout.splitlines()
    assert len(set(paths)) == 2
    assert [Path(p).read_bytes() for p in paths] == [b"\x89PNG fake v1.0", b"\x89PNG fake v2.0"]
    out = docrag(["image", *figs, "-o", str(tmp_path / "out")], both[1], env).stdout.splitlines()
    assert out == [str(tmp_path / "out" / f) for f in figs]


def test_config_errors(tmp_path: Path, env: dict) -> None:
    (tmp_path / "docrag.toml").write_text("this is = = not toml", encoding="utf-8")
    r = docrag(["ls"], tmp_path, env)
    assert r.returncode == 1 and "docrag.toml" in r.stderr
    missing = docrag(["--config", str(tmp_path / "nope.toml"), "ls"], tmp_path, env)
    assert missing.returncode == 1


def mcp(c: Path, env: dict, *reqs: dict) -> list[dict]:
    lines = "\n".join(json.dumps({"jsonrpc": "2.0", "id": i, **r}) for i, r in enumerate(reqs, 1)) + "\n"
    return [json.loads(l) for l in docrag(["mcp"], c, env, stdin=lines).stdout.splitlines()]


def test_mcp_tools_and_calls(corpus: Path, env: dict) -> None:
    c = write_cfg(corpus / "m", md=corpus / "store/md")
    tools, grep, image, unknown = mcp(
        c, env, {"method": "tools/list"},
        {"method": "tools/call", "params": {"name": "grep", "arguments": {"patterns": ["Pitch"]}}},
        {"method": "tools/call", "params": {"name": "image", "arguments": {"images": [f"{W}/v2.0/ds_assets/fig_001.png"]}}},
        {"method": "tools/call", "params": {"name": "ingest", "arguments": {}}},
    )
    names = [t["name"] for t in tools["result"]["tools"]]
    assert names == ["ls", "sources", "find", "stat", "grep", "read", "image"]  # no search (off), never ingest
    assert grep["result"]["content"][0]["text"].startswith("2 matches in 1 file")
    assert image["result"]["content"][1]["mimeType"] == "image/png"
    assert unknown["result"]["isError"] is True


def test_mcp_offers_search_only_when_on_and_indexed(corpus: Path, env: dict) -> None:
    from conftest import ingest

    on = write_cfg(corpus / "on", md=corpus / "store/md", search=True)
    assert "search" not in [t["name"] for t in mcp(on, env, {"method": "tools/list"})[0]["result"]["tools"]]
    assert ingest(["index", "--md", str(corpus / "store/md")], corpus, env).returncode == 0
    assert "search" in [t["name"] for t in mcp(on, env, {"method": "tools/list"})[0]["result"]["tools"]]


def test_broken_pipe_is_quiet(corpus: Path, env: dict) -> None:
    import subprocess

    from conftest import RUST

    c = write_cfg(corpus / "p", md=corpus / "store/md")
    p = subprocess.Popen([str(RUST), "grep", "-C", "50", "e"], cwd=c, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdout.close()
    assert p.wait(timeout=30) == 0 and b"panicked" not in p.stderr.read()
