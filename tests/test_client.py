"""The Rust client: the same answers from a local store and through a server, federation, MCP and figures."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from conftest import docrag, png_bytes, write_cfg

W = "docs/acme/widget"
COMMANDS = [
    ["read", f"{W}/v1.0/my notes.txt:9-9"], ["stat", f"{W}/v1.0/my notes.txt"],
    ["grep", "Pitch", "/docs,/missing"], ["read", f"{W}/v1.0/my notes.txt"],
    ["grep", "Pitch", "/*/acme/widget,/internal/"],
    ["find", "ds", "/docs"], ["ls", "/*/*/widget"],
    ["sources", "/internal", "/docs/acme"],
    ["grep", "Pitch", f"/{W}/v2.0/ds.md"],
    ["read", f"{W}/v1.0/ds.md:1-2"], ["stat", f"{W}/v2.0/ds.md"],
    ["ls", W + "/v1.0"], ["ls", W + "/v1.0", "--all-versions"],
    ["find", "ds.md", "-V", "1.0"], ["sources", "--all-versions"],
    ["ls"], ["ls", W, "internal"], ["sources"], ["sources", "--json"], ["find", "widget", "/docs"],
    ["stat", f"{W}/v1.0/ds.md.zst", "docs/nope.md"], ["grep", "Pitch"], ["grep", "-i", "PITCH", "-C", "1"],
    ["grep", "Vcc", "--all-versions"], ["grep", "-c", "e", "/*/acme"], ["grep", "-l", "Vcc", W],
    ["grep", "-e", "Vcc", "-e", "Shutdown"], ["read", f"{W}/v2.0/ds.md.zst:3-5", f"{W}/v1.0/my notes.txt.zst:1"],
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
    assert (a.returncode, a.stdout, a.stderr) == (b.returncode, b.stdout, b.stderr)
    assert a.stdout.strip()


def test_federation_dedupes_and_warns(corpus: Path, env: dict, serve) -> None:
    srv = serve(write_cfg(corpus / "server", md=corpus / "store/md"))
    extra = (f'[[sources]]\nname = "srv"\ntype = "remote"\nurl = "{srv.url}"\n'
             f'[[sources]]\nname = "loc"\nmd_dir = {json.dumps(str(corpus / "store/md"))}\n'
             '[[sources]]\nname = "dead"\ntype = "remote"\nurl = "http://127.0.0.1:9"\n')
    c = write_cfg(corpus / "fed", extra=extra)
    r = docrag(["grep", "Pitch"], c, env)
    assert r.returncode == 1
    assert r.stderr.startswith("docrag warning: source 'dead' unreachable:")
    lines = r.stdout.splitlines()
    assert "Partial results" in lines.pop(0)
    assert lines[0] == "2 matches in 1 file across 2 sources"
    assert lines[1].startswith("[srv | acme/widget v2.0 (latest), loc | acme/widget v2.0 (latest)] ")


def test_bad_regex_through_server_is_an_error(both: tuple[Path, Path], env: dict) -> None:
    r = docrag(["grep", "("], both[1], env)
    assert r.returncode == 1 and "invalid regex" in r.stderr


@pytest.mark.parametrize("remote", [False, True])
def test_image_citation_and_local_file(corpus, serve, env, tmp_path, remote):
    md = corpus / "store/md"
    cfg = write_cfg(corpus / "local", md=md)
    if remote:
        cfg = write_cfg(corpus / "remote", url=serve(cfg).url)
    figs = [f"{W}/v1.0/ds_assets/fig_001.png", f"{W}/v2.0/ds_assets/fig_001.png"]
    out = tmp_path / "out"
    for extra in ([], ["-o", str(out)]):
        result = docrag(["image", *figs, *extra], cfg, env)
        assert result.returncode == 0, result.stderr
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        assert [cite for cite, _ in rows] == figs
        assert [Path(local).read_bytes() for _, local in rows] == [png_bytes(1), png_bytes(2)]
        if extra:
            assert [Path(local) for _, local in rows] == [out / f for f in figs]


def test_config_errors(tmp_path: Path, env: dict) -> None:
    (tmp_path / "docrag.toml").write_text("this is = = not toml", encoding="utf-8")
    r = docrag(["ls"], tmp_path, env)
    assert r.returncode == 1 and "docrag.toml" in r.stderr
    missing = docrag(["--config", str(tmp_path / "nope.toml"), "ls"], tmp_path, env)
    assert missing.returncode == 1


def mcp(c: Path, env: dict, *reqs: dict) -> list[dict]:
    lines = "\n".join(json.dumps({"jsonrpc": "2.0", "id": i, **r}) for i, r in enumerate(reqs, 1)) + "\n"
    return [json.loads(l) for l in docrag(["mcp"], c, env, stdin=lines).stdout.splitlines()]


@pytest.mark.parametrize("remote", [False, True])
def test_image_limits(corpus, serve, env, remote):
    from PIL import Image, PngImagePlugin

    md = corpus / "store/md"
    cfg = write_cfg(corpus / "local", md=md)
    small = f"{W}/v2.0/ds_assets/fig_001.png"
    large = f"{W}/v2.0/ds_assets/fig_002.png"
    oversized = f"{W}/v2.0/ds_assets/fig_003.png"
    # Two valid PNGs of just over 6 MiB each exceed the combined budget.
    info = PngImagePlugin.PngInfo()
    info.add_text("padding", "x" * (6 << 20))
    Image.new("RGB", (1, 1)).save(md / large, pnginfo=info)
    with (md / oversized).open("wb") as f:
        f.truncate((12 << 20) + 1)

    limit = "The PNG limit is 12 MiB total. Ask for fewer or smaller figures per call."
    if remote:
        srv = serve(cfg)
        assert srv.get("/v1/image?path=" + oversized) == (413, {"error": limit})
        cfg = write_cfg(corpus / "remote", url=srv.url)
    ok, count, total, single = mcp(cfg, env, *(
        scope_call("image", images=paths)
        for paths in ([small] * 8, [small] * 9, [large] * 2, [oversized])
    ))
    assert len(ok["result"]["content"]) == 16
    for reply, message in [(count, "Ask for at most 8 figures per call."), (total, limit), (single, limit)]:
        assert reply["result"] == {"isError": True, "content": [{"type": "text", "text": message}]}
    assert limit in docrag(["image", oversized], cfg, env).stderr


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
    assert image["result"]["content"][0]["text"].endswith(f"{W}/v2.0/ds_assets/fig_001.png")
    assert unknown["result"]["isError"] is True


def test_mcp_offers_search_only_when_on_and_indexed(corpus: Path, env: dict) -> None:
    from conftest import ingest

    on = write_cfg(corpus / "on", md=corpus / "store/md", search=True)
    assert "search" not in [t["name"] for t in mcp(on, env, {"method": "tools/list"})[0]["result"]["tools"]]
    assert ingest(["index"], write_cfg(corpus, md=corpus / "store/md"), env).returncode == 0
    assert "search" in [t["name"] for t in mcp(on, env, {"method": "tools/list"})[0]["result"]["tools"]]


def test_broken_pipe_is_quiet(corpus: Path, env: dict) -> None:
    import subprocess

    from conftest import RUST

    c = write_cfg(corpus / "p", md=corpus / "store/md")
    p = subprocess.Popen([str(RUST), "grep", "-C", "50", "e"], cwd=c, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdout.close()
    assert p.wait(timeout=30) == 0 and b"panicked" not in p.stderr.read()


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_citations(corpus, serve, env, reverse):
    from conftest import add, ingest
    store = corpus / "second"
    folder = corpus / "other"
    (folder / "ds_assets").mkdir(parents=True)
    (folder / "ds.md").write_text("# Other Datasheet\nVcc 42 V\n![fig_001](ds_assets/fig_001.png)\n")
    (folder / "ds_assets/fig_001.png").write_bytes(png_bytes(9))
    assert add(store, [folder], corpus, env, version="2.0").returncode == 0
    path = f"{W}/v2.0/ds.md.zst"
    fig = f"{W}/v2.0/ds_assets/fig_001.png"
    png = store / "md" / fig
    png.write_bytes(png_bytes(3))  # the exact bytes the test compares
    assert ingest(["index"], write_cfg(store, md=store / "md"), env).returncode == 0
    srv = serve(write_cfg(corpus / "s", md=store / "md", search=True))
    sources = [f'[[sources]]\nname="a"\nmd_dir={json.dumps(str(corpus / "store/md"))}\n',
               f'[[sources]]\nname="b"\ntype="remote"\nurl="{srv.url}"\n']
    c = write_cfg(corpus / "fed", search=True, extra="".join(sources[::-1] if reverse else sources))
    for cmd in (["grep", "Vcc"], ["find", "Datasheet"], ["search", "Vcc"]):
        out = docrag(cmd, c, env).stdout
        assert "b::" + path in out
        if cmd[0] == "grep":
            assert "b::" + fig in out
        if cmd[0] == "search":
            assert "Partial search" in out and "a:" in out
    for cmd in ("read", "stat"):
        assert "Ambiguous" in docrag([cmd, path], c, env).stdout
    assert "Ambiguous" in docrag(["image", fig], c, env).stderr
    assert "42 V" in docrag(["read", "b::" + path + ":2"], c, env).stdout
    st = json.loads(docrag(["stat", "b::" + path], c, env).stdout)[0]
    assert st["source"] == "b" and st["versions"][0]["path"] == "b::" + path
    cite, local = docrag(["image", "b::" + fig], c, env).stdout.rstrip().split("\t")
    assert cite == "b::" + fig and Path(local).read_bytes() == png.read_bytes()
    resp = mcp(c, env, {"method": "tools/call", "params": {"name": "read", "arguments": {"specs": ["b::" + path]}}})
    assert "42 V" in resp[0]["result"]["content"][0]["text"]


def test_direct_hidden_and_wrong_types(corpus, both, env):
    md = corpus / "store/md"
    hidden = md / ".stage/private.md"
    hidden.parent.mkdir()
    hidden.write_text("secret")
    paths = [".stage/private.md", f"{W}/v2.0/manifest.tsv"]
    try:
        (md / "alias.md").symlink_to(hidden)
        paths.append("alias.md")
    except OSError:
        pass
    for c in both:
        for p in paths:
            assert "not found" in docrag(["read", p], c, env).stdout
            assert "not found" in docrag(["stat", p], c, env).stdout
            assert docrag(["image", p], c, env).returncode
            assert "secret" not in docrag(["grep", "secret", p], c, env).stdout
        assert docrag(["image", f"{W}/v2.0/ds.md.zst"], c, env).returncode
        reply = mcp(c, env, {"method": "tools/call", "params": {"name": "read", "arguments": {"specs": paths}}})
        assert "secret" not in str(reply)


def test_context_and_escaped_identifiers(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    (md / "a.md").write_text("before\nUVLO\\_THRESH\nUVLO_THRESH\nafter\n")
    out = docrag(["grep", "-C", "2", "UVLO_THRESH"], write_cfg(tmp_path, md=md), env).stdout
    summary, header, *rows = out.splitlines()
    assert summary.startswith("2 matches") and header.endswith("] a.md")
    assert rows == ["-1-before", r":2:UVLO\_THRESH", ":3:UVLO_THRESH", "-4-after"]


def test_grouped_grep_citations(corpus, env):
    path = f"{W}/v2.0/ds.md.zst"
    for prefix, config in [
        ("", write_cfg(corpus / "local", md=corpus / "store/md")),
        ("team::", write_cfg(corpus, extra="""
[[sources]]
name="team"
md_dir="store/md"
[[sources]]
name="mirror"
md_dir="store/md"
""")),
    ]:
        cli = docrag(["grep", "Pitch"], config, env).stdout
        reply = mcp(config, env, scope_call("grep", patterns=["Pitch"]))[0]["result"]
        assert reply["content"][0]["text"].startswith(cli)
        _, header, first, last = cli.splitlines()
        assert header.endswith(f"] {prefix}{path}")
        assert first.startswith(":4:Pitch") and last.startswith(":9:> Pitch")
        assert f"[figure: {prefix}{W}/v2.0/ds_assets/fig_001.png" in last
        assert "9: > Pitch" in docrag(["read", f"{prefix}{path}:9"], config, env).stdout


def test_compact_mcp_guidance(corpus, env):
    from conftest import REPO

    config = write_cfg(corpus, url="http://127.0.0.1:1")
    tools = mcp(config, env, {"method": "tools/list"})[0]["result"]["tools"]
    skill = (REPO / "plugin/skills/docrag/SKILL.md").read_text(encoding="utf-8")
    assert len(json.dumps(tools, separators=(",", ":"))) + len(skill) < 5000
    for term in ("path:start-end", "PNG", "source::", "--replace", "unscoped", "with_supplemental"):
        assert term in skill
    grep = next(t for t in tools if t["name"] == "grep")
    assert ":line:" in grep["description"]
    # Show the different JSON shapes together to avoid array-valued path filters.
    description = grep["description"]
    example, _ = json.JSONDecoder().raw_decode(description, description.index("{"))
    assert isinstance(example["patterns"], list) and isinstance(example["paths"], str)
    assert "notes::/internal" in grep["inputSchema"]["properties"]["paths"]["description"]


def test_shipped_config_and_missing(tmp_path, env):
    from conftest import REPO, ingest
    from docrag_ingest import cli
    for cmd in (["ls"], ["sources"], ["grep", "x"]):
        r = docrag(cmd, tmp_path, env)
        assert r.returncode and str(tmp_path / "docrag.toml") in r.stderr
    config = tmp_path / "example.toml"
    config.write_text((REPO / "docrag.toml").read_text().replace("= false", "= true").replace("# max_", "max_"))
    e = dict(env, DOCRAG_CONFIG=str(config))
    assert cli._load_config(config)["search"]
    (tmp_path / "a.md").write_text("example")
    args = ["a.md", "--vendor", "v", "--tool", "t", "--version", "1"]
    assert docrag(["ingest", *args], tmp_path, e).returncode == 0
    assert "example" in docrag(["search", "example"], tmp_path, e).stdout
    assert ingest(["add", *args], tmp_path, e).returncode == 0
    for text in ('[paths]\nserch=true', 'wrong=1', 'max_conversions=0', 'max_upload_mb=-1', 'mode="bad"',
                 'mode="remote"', '[[sources]]\ntype="file"', '[[sources]]\nname="../bad"',
                 '[[sources]]\nname="s"\n[[sources]]\nname="s"'):
        config.write_text(text)
        assert docrag(["ls"], tmp_path, e).returncode
        with pytest.raises(ValueError):
            cli._load_config(config)


def test_federated_different_conversions_of_identical_bytes(tmp_path, env):
    from docrag_ingest import store

    opts = store.IngestOpts("docs", "v", "t", "1")
    sources = []
    for name in ("east", "west"):
        root = tmp_path / name
        sources.append(f'[[sources]]\nname="{name}"\nmd_dir={json.dumps(str(root / "md"))}')
        row = store.ingest_file(root / "md", root / "raw", "a.pdf", b"identical", opts,
                                lambda *_: (f"shared\nmarker {name}", "test"))
    config = write_cfg(tmp_path, extra="\n".join(sources))
    path = row["path"]
    found = docrag(["find", "a.md"], config, env).stdout
    assert "east::" + path in found and "west::" + path in found
    for args in (["read", path + ":1"], ["stat", path]):
        assert "Ambiguous" in docrag(args, config, env).stdout
    grep = docrag(["grep", "marker"], config, env).stdout
    assert "2 matches in 2 files" in grep
    for name in ("east", "west"):
        assert f"{name}::{path}:2:marker {name}" in grep
        assert "marker " + name in docrag(["read", name + "::" + path], config, env).stdout


def test_config_paths_across_working_directories(tmp_path, env):
    from conftest import ingest
    config = write_cfg(tmp_path / "cfg", md=Path("store/md"), allow_upload=True) / "docrag.toml"
    env["DOCRAG_CONFIG"] = str(config)
    args = ["a.md", "--vendor", "v", "--tool", "t", "--version", "1"]
    (tmp_path / "a.md").write_text("some content")
    assert ingest(["add", *args], tmp_path, env).returncode == 0
    assert json.loads(docrag(["ingest", *args], tmp_path, env).stdout)["results"][0]["status"] == "already_ingested"
    assert list((config.parent / "store/raw").rglob("a.md"))
    assert "v/t/v1" in mcp(tmp_path, env, {"method": "tools/call", "params": {"name": "sources",
                          "arguments": {}}})[0]["result"]["content"][0]["text"]
    config.write_text('[[sources]]\nmd_dir="store/md"\n')
    assert "some content" in docrag(["grep", "some"], tmp_path, env).stdout
    assert not (tmp_path / "store").exists()


def test_missing_store_and_actionable_hints(tmp_path, env):
    assert "DOCRAG_CONFIG" in docrag(["--config", "docrag.toml", "sources"], tmp_path, env).stderr
    c = write_cfg(tmp_path, md=tmp_path / "absent")
    for command in (["ls"], ["sources"], ["find", "abc"], ["grep", "abc"], ["read", "doc.md"]):
        result = docrag(command, c, env)
        assert result.returncode == 1 and str(tmp_path / "absent") in result.stderr and "md_dir" in result.stderr
        assert "unreachable" not in result.stderr.lower()
    scoped = docrag(["ls", "docs"], c, env)
    assert scoped.returncode == 1 and "No store at md_dir" in scoped.stderr and "mount" in scoped.stderr
    assert "unreachable" not in scoped.stderr.lower()
    error = mcp(c, env, {"method": "tools/call", "params": {"name": "sources", "arguments": {}}})[0]["result"]
    assert error["isError"] and "absent" in error["content"][0]["text"]
    (tmp_path / "absent").mkdir()
    assert "docrag ingest" in docrag(["sources"], c, env).stdout
    assert json.loads(docrag(["sources", "--json"], c, env).stdout) == []
    assert "allow_upload = true" in docrag(["ingest", "a.md", "--vendor", "v", "--tool", "t",
                                           "--version", "1"], c, env).stderr


def test_duplicate_chunk_cannot_outvote_best_hit(tmp_path, env):
    from docrag_ingest import search, store
    md = tmp_path / "md"
    for name, text in [("w", b"# W\nI2C address other words"), ("x", b"# W\nI2C address other words"),
                       ("best", b"# I2C address")]:
        store.ingest_file(md, tmp_path / "raw", name + ".md", text, store.IngestOpts("docs", "v", "t", "1"))
    search.index_store(md)
    lines = docrag(["search", "I2C address"], write_cfg(tmp_path, md=md, search=True), env).stdout.splitlines()
    assert len(lines) == 4 and "best.md" in lines[1]
    assert "w.md" in lines[2] and "x.md" in lines[3]


def test_busy_server_is_not_a_missing_document(tmp_path, env):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Busy(BaseHTTPRequestHandler):
        def do_GET(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"Queue full. Retry later."}')

        do_POST = do_GET

    with HTTPServer(("127.0.0.1", 0), Busy) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            config = write_cfg(tmp_path, url=url)
            for cmd in (["ls"], ["find", "a"], ["read", "a.md"], ["sources"], ["stat", "a.md"], ["image", "a.png"]):
                r = docrag(cmd, config, env)
                assert r.returncode and "HTTP 503" in r.stderr and "Retry later" in r.stderr and "not found" not in r.stdout
            config = write_cfg(tmp_path, extra=f'[[sources]]\nmd_dir="."\n[[sources]]\ntype="remote"\nurl="{url}"')
            result = docrag(["find", "a"], config, env)
            assert "Incomplete federated results" in result.stderr
            assert "Partial results" in result.stdout and "HTTP 503" in result.stdout and "Queue full" in result.stdout
        finally:
            server.shutdown()
            thread.join()


def test_cached_health_invalidates_on_publication(tmp_path, env, serve):
    import os
    from docrag_ingest import search, store
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1")
    store.ingest_file(md, tmp_path / "raw", "x.md", b"first", opts)
    search.index_store(md)
    srv = serve(write_cfg(tmp_path, md=md, search=True))
    vectors = next(md.rglob("vectors.f32"))
    def ready():
        return srv.get("/v1/health")[1]["search"]
    assert ready()
    if os.name != "nt":
        os.utime(vectors, ns=(1000000000, vectors.stat().st_mtime_ns))
        assert ready() and vectors.stat().st_atime_ns == 1000000000
    for marker in (md / ".pending.json", vectors.parent / ".publishing"):
        marker.touch()
        assert not ready()
        marker.unlink()
        assert ready()
    store.ingest_file(md, tmp_path / "raw", "y.md", b"second", opts)
    assert not ready()
    search.index_store(md)
    assert ready()
    vectors.write_bytes(b"")
    assert not ready()


@pytest.mark.parametrize("partial", [False, True])
def test_unreachable_coverage_cli_and_mcp(tmp_path, env, partial):
    from conftest import free_port
    extra = f'[[sources]]\nname="down"\ntype="remote"\nurl="http://127.0.0.1:{free_port()}"\n'
    if partial:
        (tmp_path / "md").mkdir()
        extra += '[[sources]]\nname="up"\nmd_dir="md"'
    cfg = write_cfg(tmp_path, extra=extra)
    for cmd in (["grep", "absent"], ["find", "absent"], ["ls"], ["stat", "x.md"],
                ["read", "x.md"], ["sources"], ["sources", "--json"]):
        r = docrag(cmd, cfg, env)
        assert r.returncode == 1
        assert "Partial results" in r.stdout if partial else "No source answered" in r.stderr
        assert "down (unreachable" in (r.stdout if partial else r.stderr)
    call = {"method": "tools/call", "params": {"name": "grep", "arguments": {"patterns": ["absent"]}}}
    result = mcp(cfg, env, call)[0]["result"]
    assert result["isError"]
    assert ("Partial results" if partial else "No source answered") in result["content"][0]["text"]


def test_identical_files_keep_citations(tmp_path, env):
    from docrag_ingest import store, search
    md = tmp_path / "md"
    for name in ["b.md", "c.md"]:
        store.ingest_file(md, tmp_path / "raw", name, b"shared", store.IngestOpts("docs", "v", "t", "1"))
    search.index_store(md)
    cfg = write_cfg(tmp_path, md=md, search=True)
    for command in (["grep", "-l", "shared"], ["find", ".md"], ["search", "shared"]):
        output = docrag(command, cfg, env).stdout
        assert "b.md" in output and "c.md" in output


def test_warm_search_skips_superseded_text_and_checks_changes(tmp_path, env):
    import os
    import subprocess
    from conftest import RUST
    from docrag_ingest import search, store

    md = tmp_path / "md"
    for v in ("1", "2"):
        store.ingest_file(md, tmp_path / "raw", "a.md", v.encode(),
                          store.IngestOpts("docs", "v", "t", v, compress=False))
    search.index_store(md)
    old = md / "docs/v/t/v1/a.md"
    cfg = write_cfg(tmp_path, md=md, search=True)
    with subprocess.Popen([RUST, "mcp"], cwd=cfg, env=env, text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as proc:
        def query():
            params = {"name": "search", "arguments": {"query": "2"}}
            print(json.dumps({"id": 1, "method": "tools/call", "params": params}), file=proc.stdin, flush=True)
            return json.loads(proc.stdout.readline())["result"]
        try:
            assert not query()["isError"]
            os.utime(old, ns=(1000000000, old.stat().st_mtime_ns))
            assert not query()["isError"]
            if os.name != "nt":
                assert old.stat().st_atime_ns == 1000000000
            old.write_bytes(b"stale")
            assert query()["isError"]
        finally:
            proc.stdin.close()


def test_missing_local_store_reports_partial_coverage(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    (md / "note.md").write_text("answer")
    cfg = write_cfg(tmp_path, extra='[[sources]]\nname="one"\nmd_dir="md"\n[[sources]]\nname="two"\nmd_dir="missing"')
    result = docrag(["grep", "answer"], cfg, env)
    assert result.returncode == 1 and "one::note.md" in result.stdout
    assert "Partial results" in result.stdout and "two" in result.stdout
    call = {"method": "tools/call", "params": {"name": "grep", "arguments": {"patterns": ["answer"]}}}
    reply = mcp(cfg, env, call)[0]["result"]
    scope, = [line for line in result.stderr.splitlines() if line.startswith("Scope:")]
    assert reply["isError"] and reply["content"][0]["text"] == result.stdout + scope
    md.rename(tmp_path / "moved")
    assert docrag(["grep", "answer"], cfg, env).returncode != 0
    reply = mcp(cfg, env, call)[0]["result"]
    assert reply["isError"] and "No source answered" in reply["content"][0]["text"]


def test_mcp_invalid_arguments(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    cfg = write_cfg(tmp_path, md=md)
    bad = [("grep", {"pattern": "x"}), ("grep", {"patterns": "x"}), ("grep", {"patterns": ["x", 1]}),
           ("grep", {"patterns": ["x"], "context": -1}), ("read", {}), ("image", {"images": []}),
           ("find", {"queries": [False]}), ("stat", None), ("search", {"query": 1}), ("ls", {"paths": ["x"]})]
    replies = mcp(cfg, env, *[{"method": "tools/call", "params": {"name": n, "arguments": a}} for n, a in bad])
    assert len(replies) == len(bad) and all(r["result"]["isError"] for r in replies)


def test_missing_local_index(corpus, env):
    cfg = write_cfg(corpus, md=corpus / "store/md", search=True)
    result = docrag(["search", "Pitch"], cfg, env)
    assert result.returncode == 1 and "Run docrag-ingest index" in result.stderr
    assert "unreachable" not in result.stderr.lower()


def test_disabled_search_and_missing_index_store(tmp_path, env):
    from conftest import ingest
    cfg = write_cfg(tmp_path, md=tmp_path / "md")
    r = ingest(["index"], cfg, env)
    assert r.returncode == 1 and "Check md_dir" in r.stderr and "Errno" not in r.stderr
    (tmp_path / "md").mkdir()
    r = docrag(["search", "x"], cfg, env)
    assert r.returncode == 1 and r.stderr.startswith("docrag error: Enable search")
    (cfg / "docrag.toml").rename(cfg / "custom.toml")
    r = docrag(["--config", "custom.toml", "search", "x"], cfg, env)
    assert "Enable search in custom.toml" in r.stderr


def test_server_lost_store(tmp_path, serve):
    md = tmp_path / "md"
    from conftest import empty_store
    empty_store(md)
    server = serve(write_cfg(tmp_path, md=md, allow_upload=True))
    moved = md.rename(tmp_path / "away")
    for route in ("health", "ls", "sources", "find?q=x"):
        code, body = server.get("/v1/" + route)
        assert code == 503 and body["ok"] is False and "md_dir" in body["error"]
    assert not md.exists()
    md.mkdir()
    assert server.get("/v1/health")[0] == 503
    md.rmdir()
    moved.rename(md)
    assert server.get("/v1/health")[1]["ok"]


def test_legacy_global_settings_and_help(tmp_path, env):
    from conftest import INGEST, ingest
    config = tmp_path / "docrag.toml"
    (tmp_path / "md").mkdir()
    config.write_text('[paths]\nmd_dir="md"\nraw_dir="raw"\narchive_dir="archive"\nallow_upload=true\nsearch=true\ningest_command=' + json.dumps(INGEST))
    for run, args in ((docrag, ["ls"]), (ingest, ["index"])):
        result = run(args, tmp_path, env)
        assert result.returncode == 0, result.stderr
        for key in ("search", "allow_upload"):
            assert f"Move {key} above [paths]" in result.stderr
        assert "DOCRAG_CONFIG" in run(["--help"], tmp_path, env).stdout
    (tmp_path / "legacy.md").write_text("needle")
    uploaded = docrag(["ingest", "legacy.md", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
    assert uploaded.returncode == 0 and "needle" in docrag(["search", "needle"], tmp_path, env).stdout
    help_text = docrag(["serve", "--help"], tmp_path, env).stdout
    assert "Markdown store" in help_text and "Original files" in help_text
    config.write_text('search=false\n' + config.read_text())
    for run, args in ((docrag, ["ls"]), (ingest, ["index"])):
        assert "Duplicate search" in run(args, tmp_path, env).stderr


def damaged_pair(tmp_path):
    from docrag_ingest import store
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1")
    good, bad = [store.ingest_file(md, tmp_path / "raw", name, b"needle", opts)
                 for name in ("good.md", "sub/bad.md")]
    (md / bad["path"]).write_bytes(b"broken")
    return write_cfg(tmp_path, md=md, extra='allow_originals=["docs/v/t"]'), good, bad


def test_grep_partial_and_stat_diagnostic(tmp_path, env):
    cfg, good, bad = damaged_pair(tmp_path)
    result = docrag(["grep", "needle"], cfg, env)
    assert result.returncode == 0 and good["path"] in result.stdout
    assert "Warning" in result.stdout and bad["raw_path"] in result.stdout
    call = {"method": "tools/call", "params": {"name": "grep", "arguments": {"patterns": ["needle"]}}}
    reply = mcp(cfg, env, call)[0]["result"]
    assert not reply.get("isError") and (result.stdout + result.stderr).strip() == reply["content"][0]["text"].strip()
    rows = json.loads(docrag(["stat", bad["path"], good["path"]], cfg, env).stdout)
    assert bad["raw_path"] in rows[0]["error"] and rows[1]["raw_path"] == good["raw_path"]
    assert bad["raw_path"] in docrag(["read", bad["path"]], cfg, env).stderr
    assert docrag(["ls", "../outside"], cfg, env).returncode == 1


def test_http_partial_grep_and_ls_errors(tmp_path, env, serve):
    cfg, good, bad = damaged_pair(tmp_path)
    srv = serve(cfg)
    remote = write_cfg(tmp_path / "client", url=srv.url)
    for pattern in ("needle", "absent"):
        status, data = srv.post("/v1/grep", {"pattern": pattern})
        assert status == 200 and len(data["matches"]) == int(pattern == "needle")
        assert bad["raw_path"] in data["warnings"][0]
        assert bad["raw_path"] in docrag(["grep", pattern], remote, env).stdout
    pending = tmp_path / "md/.pending.json"
    pending.touch()
    for status, error in (srv.get("/v1/read?path=" + good["path"]),
                          srv.post("/v1/stat", {"paths": [good["path"]]}),
                          srv.post("/v1/grep", {"pattern": "needle"})):
        assert status >= 500 and "needs recovery" in error["error"]
    pending.unlink()
    assert srv.get("/v1/ls?paths=../outside")[0] == 400
    assert srv.post("/v1/grep", {"pattern": "["})[0] == 400
    (tmp_path / "md" / good["path"]).write_bytes(b"broken")
    status, data = srv.post("/v1/grep", {"pattern": "needle"})
    assert status == 500 and bad["raw_path"] in data["error"]


def test_grep_keeps_other_sources_when_one_is_corrupt(tmp_path, env):
    cfg, good, bad = damaged_pair(tmp_path)
    (cfg / "md" / good["path"]).write_bytes(b"broken")
    healthy = tmp_path / "healthy"
    healthy.mkdir()
    (healthy / "manual.md").write_text("needle")
    cfg = write_cfg(tmp_path, extra='allow_originals=["docs/v/t"]\n[[sources]]\nname="one"\nmd_dir="md"\n[[sources]]\nname="two"\nmd_dir="healthy"')
    result = docrag(["grep", "needle"], cfg, env)
    assert result.returncode == 1 and "two::manual.md" in result.stdout
    assert result.stdout.count("Partial results") == 1
    assert bad["raw_path"] in result.stdout and "Warning from one" in result.stdout


def test_damaged_manifest_listing_parity(corpus, both, env):
    (corpus / "store/md" / W / "v1.0/manifest.tsv").write_bytes(b"broken")
    for command in (["find", "ds.md"], ["sources"], ["sources", "--json"]):
        local, remote = (docrag(command, client, env) for client in both)
        assert local.returncode == remote.returncode == 0
        assert local.stdout == remote.stdout
        assert "v2.0" in local.stdout and "v1.0/manifest.tsv" in local.stdout


def test_config_error_names_key(tmp_path, env):
    for key, value in (("mode", '"bad"'), ("max_upload_mb", 0), ("max_archive_files", 0), ("max_unpacked_gb", 0), ("max_conversions", 257)):
        cfg = write_cfg(tmp_path, extra=f"{key} = {value}")
        result = docrag(["ls"], cfg, env)
        assert result.returncode == 1 and f"Set {key} " in result.stderr


def test_read_command_md_help(tmp_path, env):
    cfg = write_cfg(tmp_path, md=tmp_path / "md", search=True)
    for command in ("ls", "stat", "read", "grep", "find", "sources", "image", "search", "mcp"):
        help_text = docrag([command, "--help"], cfg, env).stdout
        assert "--md" in help_text and "local Markdown store directory" in help_text


@pytest.mark.parametrize("uploads", [False, True])
def test_server_requires_existing_store(tmp_path, env, uploads):
    md = tmp_path / "missing/md"
    cfg = write_cfg(tmp_path, md=md, allow_upload=uploads)
    result = docrag(["serve", "--port", "0"], cfg, env)
    assert result.returncode == 1 and "md_dir" in result.stderr and "mount" in result.stderr
    assert "docrag-ingest init" in result.stderr and not md.parent.exists()


def test_first_run_sources_and_missing_path_exit(tmp_path, env):
    md = tmp_path / "md"
    cfg = write_cfg(tmp_path, md=md)
    first = docrag(["sources"], cfg, env)
    assert first.returncode == 1 and "ingest a document first" in first.stderr and "unreachable" not in first.stderr
    md.mkdir()
    (md / "ok.md").write_text("ERROR: not found")
    for cmd in ("read", "stat"):
        result = docrag([cmd, "absent.md", "ok.md"], cfg, env)
        assert result.returncode == 1 and "absent.md" in result.stdout and "ok.md" in result.stdout
        assert docrag([cmd, "ok.md"], cfg, env).returncode == 0


@pytest.mark.parametrize("remote", [False, True])
def test_missing_markdown_coverage(tmp_path, env, serve, remote):
    from docrag_ingest import search, store
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1")
    good, bad = [store.ingest_file(md, tmp_path / "raw", name, b"needle", opts)["path"]
                 for name in ("good.md", "sub/bad.md")]
    search.index_store(md)
    cfg = write_cfg(tmp_path, md=md, search=True, extra='allow_originals=["docs/v/t"]')
    if remote:
        server = serve(cfg)
        cfg = write_cfg(tmp_path / "client", url=server.url)
    (md / bad).unlink()
    listing = docrag(["find", "bad.md"], cfg, env)
    assert "Missing Markdown" in listing.stdout and listing.stdout.count(bad) == 1
    repair = listing.stdout.split("run docrag-ingest ", 1)[1].splitlines()[0]
    for path in (bad, bad.removesuffix(".zst")):
        read = docrag(["read", path], cfg, env)
        assert read.returncode == 1 and repair in read.stdout
        stat = docrag(["stat", path], cfg, env)
        assert stat.returncode == 1 and repair in json.loads(stat.stdout)[0]["error"]
    for cmd in ("grep", "search"):
        result = docrag([cmd, "needle"], cfg, env)
        assert result.returncode == 0 and good in result.stdout and bad in result.stdout
        assert "Missing Markdown" in result.stdout and str(tmp_path / "archive") in result.stdout
        assert bad not in docrag([cmd, "needle", "-V", "2"], cfg, env).stdout
    assert bad not in docrag(["grep", "needle", "/*/other"], cfg, env).stdout
    (md / bad).parent.rmdir()
    result = docrag(["grep", "needle", "docs/v/t/v1/sub"], cfg, env)
    assert result.returncode == 1 and bad in result.stderr
    (md / good).unlink()
    for cmd in ("grep", "search"):
        result = docrag([cmd, "needle"], cfg, env)
        assert result.returncode == 1 and good in result.stderr and bad in result.stderr


@pytest.mark.parametrize("uploads", [False, True])
@pytest.mark.parametrize("contents", ["empty", "unrelated"])
def test_server_rejects_unmarked_directory(tmp_path, env, uploads, contents):
    md = tmp_path / "md"
    md.mkdir()
    if contents == "unrelated":
        (md / "manual.md").write_text("ordinary folder")
    cfg = write_cfg(tmp_path, md=md, allow_upload=uploads)
    result = docrag(["serve", "--port", "0"], cfg, env)
    assert result.returncode == 1 and "docrag-ingest init" in result.stderr and "mount" in result.stderr
    assert not (md / ".docrag-owner").exists()


def test_figure_and_scope(tmp_path, env):
    md = tmp_path / "md"
    (md / "docs").mkdir(parents=True)
    (md / "docs/note.md").write_text(
        "![Temperature](note_assets/fig_001.png)\n\nAdjacent\n![Pressure](note_assets/fig_002.png)\n"
    )
    cfg = write_cfg(tmp_path, md=md)
    for pattern in ("Pressure", "Adjacent"):
        result = docrag(["grep", pattern], cfg, env)
        assert "fig_002.png | Pressure" in result.stdout and "fig_001" not in result.stdout
        for scope in (".", "./", "/", "./docs/", "docs"):
            scoped = docrag(["grep", pattern, scope], cfg, env)
            assert scoped.returncode == 0 and scoped.stdout == result.stdout
    for scope in ("../", "absent", "docs/*.md"):
        assert docrag(["grep", "Pressure", scope], cfg, env).returncode == 1


@pytest.mark.parametrize("remote", [False, True])
def test_disjoint_listings(tmp_path, env, serve, remote):
    from docrag_ingest import store
    for vendor in ("a", "b"):
        base = tmp_path / vendor
        store.ingest_file(base / "md", base / "raw", "doc.md", b"hello", store.IngestOpts("docs", vendor, "t", "1"))
    first = 'md_dir="a/md"'
    if remote:
        srv = serve(write_cfg(tmp_path / "a", md=tmp_path / "a/md"))
        first = f'type="remote"\nurl="{srv.url}"'
    cfg = write_cfg(tmp_path, extra=f'[[sources]]\nname="a"\n{first}\n[[sources]]\nname="b"\nmd_dir="b/md"')
    for vendor in ("a", "b"):
        result = docrag(["ls", "docs/" + vendor], cfg, env)
        assert result.returncode == 0 and result.stdout.strip() == "t/" and result.stderr.startswith("Scope:")
        hit = docrag(["grep", "hello", "docs/" + vendor], cfg, env)
        assert hit.returncode == 0 and vendor + "::docs/" + vendor in hit.stdout
    assert docrag(["ls", "docs/absent"], cfg, env).returncode == 1
    assert docrag(["grep", "hello", "docs/absent"], cfg, env).returncode == 1
    if not remote:
        (tmp_path / "a/md").rename(tmp_path / "offline")
        assert "Partial results" in docrag(["ls", "docs/b"], cfg, env).stderr


def test_unsuccessful_paths_keep_batch_results(tmp_path, env):
    cfg, good, bad = damaged_pair(tmp_path)
    for cmd, key, path in (("stat", "paths", bad["path"]), ("read", "specs", "missing.md"), ("read", "specs", bad["path"])):
        paths = [path, good["path"]]
        result = docrag([cmd, *paths], cfg, env)
        assert result.returncode == 1 and all(p in result.stdout for p in paths)
        call = {"method": "tools/call", "params": {"name": cmd, "arguments": {key: paths}}}
        reply = mcp(cfg, env, call)[0]["result"]
        assert reply["isError"] and reply["content"][0]["text"] == result.stdout.rstrip()
    other = tmp_path / "other"
    other.mkdir()
    for root, content in ((tmp_path / "md", "one"), (other, "two")):
        (root / "shared.md").write_text(content)
    cfg = write_cfg(tmp_path, extra='[[sources]]\nname="a"\nmd_dir="md"\n[[sources]]\nname="b"\nmd_dir="other"')
    for cmd in ("stat", "read"):
        result = docrag([cmd, "shared.md", "a::shared.md"], cfg, env)
        assert result.returncode == 1 and "Ambiguous" in result.stdout and "a::shared.md" in result.stdout


def test_index_and_search_warn_on_inaccessible_vendor(tmp_path, env):
    import os
    from conftest import ingest
    from docrag_ingest import search, store
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("Needs unprivileged POSIX directory permissions")
    md = tmp_path / "md"
    for vendor in ("good", "blocked"):
        store.ingest_file(md, tmp_path / "raw", "x.md", b"needle", store.IngestOpts("docs", vendor, "t", "1"))
    search.index_store(md)
    cfg = write_cfg(tmp_path, md=md, search=True)
    blocked = md / "docs/blocked"
    blocked.chmod(0)
    try:
        result = ingest(["index"], cfg, env)
        assert result.returncode == 0 and "blocked" in result.stderr and "warning" in result.stderr
        for command in (["search", "needle"], ["grep", "needle"], ["find", "x.md"], ["sources"]):
            result = docrag(command, cfg, env)
            assert result.returncode == 0 and "good" in result.stdout, result.stderr
            assert "blocked" in result.stdout and "scan incomplete" in result.stdout
    finally:
        blocked.chmod(0o700)


@pytest.mark.parametrize("name", ["nested/file name.md", "-file name.md"])
def test_missing_warning_repairs_nested_source(tmp_path, env, name):
    import shlex
    from conftest import ingest
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "custom originals"
    archive = tmp_path / "custom history"
    with store.archive_directory(archive):
        row = store.ingest_file(md, raw, name, b"needle", store.IngestOpts("internal", "v", "t", "1"))
    cfg = write_cfg(tmp_path, extra='allow_originals=["internal/v/t"]\n[paths]\nmd_dir="md"\nraw_dir="custom originals"\narchive_dir="custom history"')
    (md / row["path"]).unlink()
    warning = docrag(["find", "file name"], cfg, env).stdout
    assert "--name" in warning and "--replace" not in warning and str(raw) in warning
    read = docrag(["read", row["path"]], cfg, env)
    assert read.returncode == 1
    command = read.stdout.split("run docrag-ingest ", 1)[1].splitlines()[0]
    assert command in warning
    args = shlex.split(command)
    options = dict(arg.split("=", 1) for arg in args[2:] if "=" in arg)
    assert options == {"--name": name, "--category": "internal", "--vendor": "v", "--tool": "t",
                       "--version": "v1", "--md": str(md), "--raw": str(raw), "--archive": str(archive)}
    repaired = ingest(args, tmp_path / "tmp", env)
    assert repaired.returncode == 0, repaired.stderr
    assert (md / row["path"]).exists() and list(store.load_all_manifests(md)) == [row["path"]]


def test_read_prefers_available_copy_over_repair(tmp_path, env):
    from docrag_ingest import store

    for name in ("broken", "healthy"):
        root = tmp_path / name
        row = store.ingest_file(root / "md", root / "raw", "file.md", b"needle",
                                store.IngestOpts("docs", "v", "t", "1", compress=False))
    path = row["path"]
    (tmp_path / "broken/md" / path).unlink()
    cfg = write_cfg(tmp_path, extra='''allow_originals=["docs/v/t"]
[[sources]]
name="broken"
md_dir="broken/md"
[[sources]]
name="healthy"
md_dir="healthy/md"''')
    read = docrag(["read", path], cfg, env)
    assert read.returncode == 0 and "healthy::" in read.stdout and "needle" in read.stdout
    missing = docrag(["read", "broken::" + path + ".zst"], cfg, env)
    assert missing.returncode == 1 and "docrag-ingest add" in missing.stdout and "--no-compress" in missing.stdout
    unknown = docrag(["read", path + ".unknown.md"], cfg, env)
    assert "Run docrag find" in unknown.stdout and "docrag-ingest add" not in unknown.stdout


def test_implicit_remote_failure_names_server_url(tmp_path, env):
    from conftest import free_port
    client = write_cfg(tmp_path, url=f"http://127.0.0.1:{free_port()}")
    result = docrag(["sources"], client, env)
    assert result.returncode == 1 and "Check server_url" in result.stderr


def test_missing_grep_version_parity(both, env):
    for client in both:
        missing = docrag(["grep", "Vcc", "-V", "missing"], client, env)
        assert missing.returncode == 1 and "Version not found" in missing.stderr
        miss = docrag(["grep", "absent", "-V", "1.0"], client, env)
        assert miss.returncode == 0 and "0 matches" in miss.stdout


def test_accept_recovers_from_descriptor_exhaustion(corpus, serve):
    import select
    import socket
    import sys
    if sys.platform != "linux":
        pytest.skip("Uses Linux prlimit to lower only the server's descriptor limit")
    import resource

    server = serve(write_cfg(corpus / "server", md=corpus / "store/md"))
    proc = server.proc
    limits = resource.prlimit(proc.pid, resource.RLIMIT_NOFILE)
    resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, (40, limits[1]))
    sockets = []
    try:
        for _ in range(60):
            sockets.append(socket.create_connection(("127.0.0.1", server.port), timeout=3))
        assert select.select([proc.stderr], [], [], 5)[0]
        assert "Cannot accept HTTP connection" in proc.stderr.readline()
        assert proc.poll() is None
    finally:
        for sock in sockets:
            sock.close()
        if proc.poll() is None:
            resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, limits)
    assert server.get("/v1/health")[0] == 200


def test_server_rejects_truncated_png(corpus, both, env):
    rel = f"{W}/v2.0/ds_assets/fig_001.png"
    (corpus / "store/md" / rel).write_bytes(png_bytes()[:-1])
    assert docrag(["image", rel], both[1], env).returncode == 1


def test_filtered_search_parity_and_image_alias(corpus, env, serve):
    from docrag_ingest import search
    md = corpus / "store/md"
    search.index_store(md)
    local = write_cfg(corpus / "local", md=md, search=True)
    server = serve(write_cfg(corpus / "server", md=md, search=True))
    remote = write_cfg(corpus / "remote", url=server.url)
    args = ["search", "Pitch", "/docs/acme/widget"]
    a, b = (docrag(args, cfg, env) for cfg in (local, remote))
    assert a.stdout == b.stdout and W in a.stdout and "internal" not in a.stdout
    alias = f"{W}/v1.0/ds.md"
    result = docrag(["image", alias, "--out-dir", "images"], remote, env)
    assert result.returncode == 1 and "figure PNG" in result.stderr
    assert not (remote / "images").exists()


def test_warm_manifest_and_mapping_refresh(tmp_path, env):
    import os
    import subprocess
    from conftest import RUST
    from docrag_ingest import search, store

    md = tmp_path / "md"
    cfg = write_cfg(tmp_path, md=md, search=True)
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)

    def publish(text):
        store.ingest_file(md, tmp_path / "raw", "x.md", text, opts)
        search.index_store(md)

    publish(b"# first")
    with subprocess.Popen([RUST, "mcp"], cwd=cfg, env=env, text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as proc:
        def call(name, **args):
            params = {"name": name, "arguments": args}
            print(json.dumps({"id": 1, "method": "tools/call", "params": params}), file=proc.stdin, flush=True)
            return json.loads(proc.stdout.readline())["result"]

        try:
            for text in ("first", "later"):
                if text == "later":
                    publish(b"# later")
                assert text in str(call("read", specs=["docs/v/t/v1/x.md"]))
                assert text in str(call("stat", paths=["docs/v/t/v1/x.md"]))
                assert text in str(call("search", query=text, paths="/docs/v/t"))
            manifest = md / "docs/v/t/v1/manifest.tsv"
            before = manifest.stat()
            new = tmp_path / "new"
            new.write_bytes(manifest.read_bytes().replace(b"later", b"other"))
            os.utime(new, ns=(before.st_atime_ns, before.st_mtime_ns))
            new.replace(manifest)
            assert "other" in str(call("stat", paths=["docs/v/t/v1/x.md"]))
            assert call("search", query="later")["isError"]
        finally:
            proc.stdin.close()


def test_federated_filter_union(tmp_path, env):
    from docrag_ingest import store
    for vendor in ("one", "two"):
        folder = tmp_path / vendor
        store.ingest_file(folder / "md", folder / "raw", "hello.md", b"hello",
                          store.IngestOpts("docs", vendor, "t", "1"))
    cfg = write_cfg(tmp_path, extra='[[sources]]\nname="a"\nmd_dir="one/md"\n[[sources]]\nname="b"\nmd_dir="two/md"')
    r = docrag(["grep", "hello", "/docs/one,/docs/two"], cfg, env)
    assert "a::docs/one" in r.stdout and "b::docs/two" in r.stdout
    r = docrag(["ls", "/docs/two"], cfg, env)
    assert r.stdout.strip() == "t/"
    r = docrag(["find", "hello", "/docs/one,/docs/missing"], cfg, env)
    assert not r.returncode and "a::docs/one" in r.stdout and "b::docs/two" not in r.stdout
    assert "Warning" in r.stderr and "one, two" in r.stderr


def scope_call(name, **args):
    return {"method": "tools/call", "params": {"name": name, "arguments": args}}


def test_default_and_supplemental_scope(corpus, env):
    from docrag_ingest import search

    md = corpus / "store/md"
    search.index_store(md)
    config = write_cfg(corpus, search=True, extra='''
warn_unscoped_docs=2
[[sources]]
name="primary"
md_dir="store/md"
paths=["/docs/acme/widget"]
[[sources]]
name="extra"
md_dir="store/md"
paths=["/internal"]
supplemental=true
''')
    pattern = "Vcc|Shutdown"
    r = docrag(["grep", pattern], config, env)
    assert "primary::" in r.stdout and "Shutdown" not in r.stdout and "3.3 V" not in r.stdout
    assert "primary (paths /docs/acme/widget)" in r.stderr
    assert "Skipped supplemental sources: extra." in r.stderr
    assert "Searched 3 documents in 1 category (docs 3)" in r.stderr
    for args in (["--with-supplemental"], ["primary::/,extra::/"], ["primary::/", "extra::/"]):
        r = docrag(["grep", pattern, *args], config, env)
        assert "extra::internal" in r.stdout and "primary::docs" in r.stdout and "Skipped" not in r.stderr
        assert "Searched 4 documents in 2 categories (docs 3, internal 1)" in r.stderr
    r = docrag(["grep", pattern, "extra::/"], config, env)
    assert "Shutdown" in r.stdout and "Vcc" not in r.stdout and "Searched" not in r.stderr
    r = docrag(["grep", pattern, "--unscoped"], config, env)
    assert "primary::internal" in r.stdout and "3.3 V" not in r.stdout and "extra::" not in r.stdout
    assert "3.3 V" in docrag(["grep", pattern, "--unscoped", "--all-versions"], config, env).stdout
    assert "primary, extra" in docrag(["ls", "absent::/"], config, env).stderr
    assert "not found" in docrag(["find", "Policy", "/internal"], config, env).stderr
    policy = "internal/acme/policy/v1.0/policy.md"
    for cmd in ("read", "stat"):
        assert not docrag([cmd, policy], config, env).returncode
        assert not docrag([cmd, "extra::" + policy], config, env).returncode
    assert not docrag(["image", "extra::" + W + "/v2.0/ds_assets/fig_001.png"], config, env).returncode
    calls = [scope_call("find", queries=["Policy"]), scope_call("find", queries=["Policy"], paths="extra::/"),
             scope_call("sources", with_supplemental=True), scope_call("ls", unscoped=True)]
    results = [r["result"]["content"][0]["text"] for r in mcp(config, env, *calls)]
    assert "policy.md" not in results[0] and "Skipped supplemental" in results[0]
    assert "extra::internal" in results[1] and "[extra]" in results[2] and "internal/" in results[3]


def test_single_store_default_scope(corpus, env):
    c = write_cfg(corpus, md=corpus / "store/md")
    p = c / "docrag.toml"
    base = p.read_text()
    p.write_text(base + 'paths=["/docs/acme/widget"]\n')
    for args in (["ls"], ["find", "policy"], ["sources"], ["grep", "Shutdown"]):
        r = docrag(args, c, env)
        assert r.returncode == 0 and "internal" not in r.stdout and "paths /docs" in r.stderr
        assert "internal" in docrag([*args, "--unscoped"], c, env).stdout
    assert "v1.0/ds.md" not in docrag(["find", "ds.md"], c, env).stdout
    assert "v1.0/ds.md" in docrag(["find", "ds.md", "-V", "1.0"], c, env).stdout
    for path, available in (("bogus", "internal"), ("docs/bogus", "acme"), ("docs/acme/bogus", "widget")):
        p.write_text(base + f'paths=["/{path}"]\n')
        result = docrag(["sources"], c, env)
        assert not result.returncode and "bogus" in result.stderr and available in result.stderr
        assert "internal" in result.stdout
    p.write_text(base + 'supplemental=true\n')
    assert "--with-supplemental" in docrag(["ls"], c, env).stderr
    assert "docs/" in docrag(["ls", "--with-supplemental"], c, env).stdout


SCOPE_COMMANDS = [
    ("grep", ["Pitch"], dict(patterns=["Pitch"])),
    ("search", ["Pitch"], dict(query="Pitch")),
    ("find", ["ds"], dict(queries=["ds"])),
    ("ls", [], {}),
    ("sources", [], {}),
]


def check_scope_interfaces(c, env, warn):
    answers = []
    for name, args, params in SCOPE_COMMANDS:
        for narrowed in (False, True):
            flags = ["/docs"] if narrowed else []
            r = docrag([name, *args, *flags], c, env)
            assert not r.returncode and "Scope: default" in r.stderr and "Scope:" not in r.stdout
            assert ("Searched 4 documents" in r.stderr) == (warn and not narrowed and name in ("grep", "find", "search"))
            call = scope_call(name, **params, **({"paths": "/docs"} if narrowed else {}))
            result = mcp(c, env, call)[0]["result"]
            assert not result["isError"] and result["content"][0]["text"] == (r.stdout + r.stderr).strip()
            answers.append((r.stdout, r.stderr))
    return answers


def test_scope_warning_local(corpus, env):
    from docrag_ingest import search

    md = corpus / "store/md"
    search.index_store(md)
    for threshold in (3, 4, 5, 0):
        c = write_cfg(corpus, md=md, search=True, extra=f"warn_unscoped_docs={threshold}")
        check_scope_interfaces(c, env, threshold == 3)
    c = write_cfg(corpus, md=md, search=True, extra="warn_unscoped_docs=1")
    for flags in ([W], ["/*/acme"], ["/*/*/widget"]):
        assert "Searched" not in docrag(["grep", "Pitch", *flags], c, env).stderr


def test_scope_warning_http_and_remote(corpus, env, serve):
    from docrag_ingest import search

    md = corpus / "store/md"
    search.index_store(md)
    setting = "warn_unscoped_docs=3"
    server = write_cfg(corpus / "srv", md=md, search=True, extra=setting)
    with (server / "docrag.toml").open("a") as out:
        out.write('paths=["/internal"]\n')
    srv = serve(server)
    local = write_cfg(corpus / "loc", md=md, search=True, extra=setting)
    remote = write_cfg(corpus / "rem", url=srv.url, extra=setting)
    expected = check_scope_interfaces(local, env, True)
    assert check_scope_interfaces(remote, env, True) == expected
    for i, (name, _, _) in enumerate(SCOPE_COMMANDS):
        for narrowed in (False, True):
            route = f"/v1/{name}"
            if name in ("grep", "search"):
                body = {"pattern" if name == "grep" else "query": "Pitch"}
                if narrowed:
                    body["paths"] = "/docs"
                status, data = srv.post(route, body)
            else:
                status, data = srv.get(route + "?q=ds" + ("&paths=/docs" if narrowed else ""))
            assert status == 200
            assert [data["scope"]] + ([data["note"]] if "note" in data else []) == expected[2*i + narrowed][1].splitlines()
    for c in (local, remote):
        with (c / "docrag.toml").open("a") as out:
            out.write(("[paths]\n" if c == remote else "") + 'paths=["/docs"]\n')
        check_scope_interfaces(c, env, False)
        assert "Shutdown" in docrag(["grep", "Shutdown", "--unscoped"], c, env).stdout


def test_custom_category_server_upload(corpus, env, serve):
    import base64
    srv = serve(write_cfg(corpus / "srv", md=corpus / "store/md", allow_upload=True,
                          extra='categories=["firmware","docs"]'))
    body = dict(filename="board.md", vendor="v", tool="t", version="1", category="boards",
                content_b64=base64.b64encode(b"new firmware").decode())
    status, data = srv.post("/v1/ingest", body)
    assert status == 400 and "Configured categories: firmware, docs." in data["error"]
    assert "Ask the server operator to add it" in data["error"]  # a client can't edit the server's config
    body["category"] = "firmware"
    assert srv.post("/v1/ingest", body)[0] == 200
    client = write_cfg(corpus / "rem", url=srv.url, extra='categories=["docs"]')
    assert "firmware" in docrag(["sources"], client, env).stdout
    assert "new firmware" in docrag(["grep", "new", "/firmware"], client, env).stdout


def test_scoped_discovery_and_mcp_selection(corpus, env):
    from docrag_ingest import search

    md = corpus / "store/md"
    search.index_store(md)
    (md / "internal/acme/policy/v1.0/.docrag-index/meta.json").write_bytes(b"invalid")
    cfg = write_cfg(corpus, search=True, extra='''
[[sources]]
name="main"
md_dir="store/md"
paths=["/docs"]
[[sources]]
name="notes"
md_dir="store/md"
paths=["/internal"]
supplemental=true
''')
    tools = mcp(cfg, env, {"method": "tools/list"})[0]["result"]["tools"]
    assert "search" in {t["name"] for t in tools}
    requests = [scope_call("sources", paths="notes::/"), scope_call("sources"), scope_call("sources", paths="notes::/")]
    stdin = "".join(json.dumps({"id": i, **r}) + "\n" for i, r in enumerate(requests))
    result = docrag(["mcp"], cfg, env, stdin=stdin)
    outputs = [json.loads(line)["result"]["content"][0]["text"] for line in result.stdout.splitlines()]
    assert "notes (paths /internal" in outputs[0] == outputs[2]
    assert "main (paths /docs" in outputs[1] and "Skipped supplemental" in outputs[1]


def test_federated_scoped_remote(corpus, env, serve):
    md = corpus / "store/md"
    srv = serve(write_cfg(corpus / "srv", md=md))
    config = write_cfg(corpus, extra=f'''
warn_unscoped_docs=3
[[sources]]
name="main"
md_dir="store/md"
paths=["/docs/acme"]
[[sources]]
name="notes"
type="remote"
url="{srv.url}"
supplemental=true
paths=["/feedback","/internal"]
''')
    for name, args, _ in (SCOPE_COMMANDS[i] for i in (0, 2, 3, 4)):
        response = docrag([name, *args, "--with-supplemental"], config, env)
        assert not response.returncode and "notes (paths /internal" in response.stderr and "/feedback" in response.stderr
        assert ("Searched 4 documents" in response.stderr) == (name in ("grep", "find"))
    assert "notes::internal" in docrag(["grep", "Shutdown", "notes::/"], config, env).stdout
    mixed = docrag(["grep", "Shutdown|Pitch", "main::/docs,notes::/internal"], config, env)
    assert "main::docs" in mixed.stdout and "notes::internal" in mixed.stdout
    assert "widget" in docrag(["sources", "notes::/", "--unscoped"], config, env).stdout
    srv.stop()
    assert "unreachable" not in docrag(["grep", "Pitch"], config, env).stderr
    down = docrag(["grep", "Pitch", "notes::/internal"], config, env)
    assert down.returncode and "No source answered" in down.stderr and "not found" not in down.stderr


def test_listing_versions_with_scope(corpus, env):
    config = write_cfg(corpus, md=corpus / "store/md")
    with (corpus / "docrag.toml").open("a") as out:
        out.write('paths=["/docs"]\n')
    for selection in ([], ["--unscoped"]):
        listing = docrag(["ls", W + "/v1.0", *selection], config, env)
        assert "ds.md" not in listing.stdout and "ds_assets" not in listing.stdout and "my notes" in listing.stdout
        assert not docrag(["ls", W + "/v1.0/ds_assets", *selection], config, env).stdout
        assert "2 docs" in docrag(["sources", *selection], config, env).stdout
        for history in (["--all-versions"], ["--version", "1.0"]):
            listing = docrag(["ls", W + "/v1.0", *selection, *history], config, env)
            assert "ds.md" in listing.stdout and "ds_assets" in listing.stdout
            assert "3 docs" in docrag(["sources", *selection, *history], config, env).stdout
    assert docrag(["ls", W, "-V", "2.0"], config, env).stdout.strip() == "v2.0/"
    calls = [scope_call("ls", paths=W + "/v1.0", versions=["1.0"]), scope_call("sources", all_versions=True)]
    ls, sources = mcp(config, env, *calls)
    assert "ds.md" in str(ls) and "3 docs" in str(sources)


def test_write_commands_refuse_read_selection(tmp_path, env):
    c = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    result = docrag(["ingest", "x.md", "--unscoped", "--vendor", "v", "--tool", "t", "--version", "1"], c, env)
    assert result.returncode and "read commands" in result.stderr
    for cmd, shown in (("serve", False), ("ingest", False), ("grep", True), ("mcp", True)):
        help_text = docrag([cmd, "--help"], c, env).stdout
        assert ("--unscoped" in help_text) is shown and ("--with-supplemental" in help_text) is shown, cmd


@pytest.mark.parametrize("value", ["-1", "false", "0.5"])
def test_warning_config_rejects_invalid_threshold(tmp_path, env, value):
    from conftest import ingest
    c = write_cfg(tmp_path, md=tmp_path / "md", extra=f"warn_unscoped_docs={value}")
    for r in (docrag(["sources"], c, env), ingest(["index"], c, env)):
        assert r.returncode and "Set warn_unscoped_docs to a nonnegative integer" in r.stderr


@pytest.mark.parametrize("source", [
    'url="http://127.0.0.1:1"',
    'type="local"\nurl="http://127.0.0.1:1"',
    'type="remote"\nurl="http://127.0.0.1:1"\nmd_dir="md"',
    'type="remote"\nurl="http://127.0.0.1:1"\nraw_dir="raw"',
])
def test_contradictory_sources_never_write(tmp_path, env, source):
    from conftest import ingest
    cfg = write_cfg(tmp_path, allow_upload=True, extra='[[sources]]\nname="team"\n' + source)
    (tmp_path / "x.md").write_text("do not publish")
    args = ["x.md", "--vendor", "v", "--tool", "t", "--version", "1"]
    for r in (docrag(["sources"], cfg, env), docrag(["ingest", *args], cfg, env),
              ingest(["add", *args, "--md", "md"], cfg, env)):
        assert r.returncode and "remote" in r.stderr and not r.stdout
    assert not any((tmp_path / p).exists() for p in ("corpus", "md", "raw"))


def test_explicit_writer_destination(tmp_path, env):
    from conftest import ingest
    (tmp_path / "x.md").write_text("publish here")
    args = ["x.md", "--vendor", "v", "--tool", "t", "--version", "1"]
    extra = '[paths]\nmd_dir="local/md"\nraw_dir="local/raw"\narchive_dir="local/archive"\n[[sources]]\nname="other"\nmd_dir="other/md"'
    cfg = write_cfg(tmp_path, allow_upload=True, extra=extra)
    for r in (docrag(["ls"], cfg, env), docrag(["ingest", *args], cfg, env), ingest(["add", *args], cfg, env)):
        assert r.returncode and "writer" in r.stderr
    assert not (tmp_path / "local").exists()
    write_cfg(tmp_path, allow_upload=True, extra=extra.replace("[paths]", "[paths]\nwriter=true"))
    assert docrag(["ingest", *args], cfg, env).returncode == 0
    assert "already_ingested" in ingest(["add", *args], cfg, env).stdout
    assert (cfg / "local/md/docs/v/t/v1/x.md.zst").is_file()
    assert not (cfg / "other").exists()


def test_deployment_defaults(corpus, env):
    import tomllib
    from conftest import REPO
    from docrag_ingest import search
    search.index_store(corpus / "store/md")
    example = (REPO / "docs/DEPLOYMENT.md").read_text(encoding="utf-8").split("## Configure categories")[1]
    config = tomllib.loads(example.split("```toml\n")[1].split("```")[0])
    notes = next(src for src in config["sources"] if src["name"] == "notes")
    # Use the documented notes paths with a local copy and no feedback yet.
    cfg = write_cfg(corpus, search=True, extra='[[sources]]\nname="notes"\nmd_dir="store/md"\n'
                    f'supplemental=true\npaths={json.dumps(notes["paths"])}')
    for name, args, params in SCOPE_COMMANDS:
        r = docrag([name, *args, "notes::/"], cfg, env)
        assert not r.returncode and "/feedback" in r.stderr and "paths /internal" in r.stderr
        assert "widget" not in r.stdout
        reply = mcp(cfg, env, scope_call(name, paths="notes::/", **params))[0]["result"]
        assert not reply["isError"] and "/feedback" in str(reply)
    assert docrag(["sources", "notes::/feedback"], cfg, env).returncode


def test_document_paths_and_root_aliases(corpus, env):
    from docrag_ingest import search
    md = corpus / "store/md"
    search.index_store(md)
    cfg = write_cfg(corpus, md=md, search=True, extra="warn_unscoped_docs=1")
    doc = f"/{W}/v2.0/ds.md"
    for name, args, params in SCOPE_COMMANDS:
        r = docrag([name, *args, doc], cfg, env)
        assert not r.returncode and r.stdout and "internal" not in r.stdout and doc in r.stderr
        m = mcp(cfg, env, scope_call(name, paths=doc, **params))[0]["result"]
        assert not m["isError"] and m["content"][0]["text"] == (r.stdout + r.stderr).strip()
        missing = docrag([name, *args, doc, f"/{W}/absent"], cfg, env)
        assert not missing.returncode and missing.stdout == r.stdout
        assert "Warning" in missing.stderr and W in missing.stderr and "v2.0" in missing.stderr
        if name in ("grep", "find", "search"):
            for root in (".", "/", "./"):
                assert "Searched 4 documents" in docrag([name, *args, root], cfg, env).stderr
    old = doc.replace("v2.0", "v1.0")
    assert "3.3 V" not in docrag(["grep", "Vcc", old], cfg, env).stdout
    assert "3.3 V" in docrag(["grep", "Vcc", old, "-V", "1.0"], cfg, env).stdout
    args = ["grep", "-e", "Pitch", "-e", "Shutdown", "-e", "Vcc"]
    r = docrag([*args, "/*/acme/widget,/internal", W], cfg, env)
    assert r.stdout == docrag(args, cfg, env).stdout and r.stdout.count("===") == 6


def test_supplemental_only_index(corpus, env):
    from docrag_ingest import search
    search.index_store(corpus / "store/md")
    (corpus / "empty").mkdir()
    cfg = write_cfg(corpus, search=True, extra='''[[sources]]
name="main"
md_dir="empty"
[[sources]]
name="notes"
md_dir="store/md"
supplemental=true''')
    assert " search " in docrag(["--help"], cfg, env).stdout
    tools, hit = mcp(cfg, env, {"method": "tools/list"}, scope_call("search", paths="notes::/docs", query="Pitch"))
    for tool in tools["result"]["tools"]:
        if tool["name"] in {cmd for cmd, _, _ in SCOPE_COMMANDS}:
            paths = tool["inputSchema"]["properties"]["paths"]
            assert paths["type"] == "string" and "notes::/internal" in paths["description"]
    assert any(t["name"] == "search" for t in tools["result"]["tools"])
    assert not hit["result"]["isError"] and "notes::docs" in str(hit)


def test_missing_local_paths_and_mixed_selection(corpus, env):
    cfg = write_cfg(corpus, extra='''[[sources]]
name="team"
md_dir="store/md"
[[sources]]
name="notes"
md_dir="store/md"
supplemental=true''')
    r = docrag(["grep", "Pitch|Shutdown", "/docs,notes::/internal"], cfg, env)
    assert "team |" in r.stdout and "notes |" in r.stdout and "notes::internal" in r.stdout
    (corpus / "store/md").rename(corpus / "offline")
    for name, args, _ in SCOPE_COMMANDS:
        r = docrag([name, *args, "/docs"], cfg, env)
        assert r.returncode and "No store at md_dir" in r.stderr and "not found" not in r.stderr
        assert "unreachable" not in r.stderr.lower() and "Check the path and mount" in r.stderr


def test_wildcard_documents_and_scoped_counts(corpus, env):
    from docrag_ingest import search

    md = corpus / "store/md"
    search.index_store(md)
    cfg = write_cfg(corpus, md=md, search=True, extra="warn_unscoped_docs=1")
    wildcard = f"/{W}/v1.0/*"
    listing = docrag(["ls", wildcard], cfg, env)
    assert "my notes" in listing.stdout and "ds.md" not in listing.stdout and "ds_assets" not in listing.stdout
    assert "ds.md" in docrag(["ls", wildcard, "-V", "1.0"], cfg, env).stdout
    with (cfg / "docrag.toml").open("a") as f:
        f.write(f'paths=["/{W}/v2.0/ds.md", "/missing"]\n')
    for cmd in (["grep", "Pitch"], ["find", "ds"], ["search", "Pitch"]):
        hit = docrag(cmd, cfg, env)
        assert hit.returncode == 0 and "ds.md" in hit.stdout
        assert "/missing" in hit.stderr and "Searched" not in hit.stderr
        assert "Searched 4 documents" in docrag([*cmd, "--unscoped", "/"], cfg, env).stderr
    assert docrag(["grep", "Pitch", f"{W}/v2.0/ds.md.zst"], cfg, env).returncode == 0


@pytest.mark.parametrize("spec", ["../outside", "/docs/**", "/docs/a?", "/docs//x"])
def test_invalid_path_config_both_programs(tmp_path, env, spec):
    from conftest import ingest
    cfg = write_cfg(tmp_path, extra=f'[paths]\nmd_dir="md"\npaths=["{spec}"]')
    for result in (docrag(["ls"], cfg, env), ingest(["index"], cfg, env)):
        assert result.returncode and spec in result.stderr and "slash" in result.stderr


def test_path_suggestions_capped(tmp_path, env):
    md = tmp_path / "md"
    for i in range(24):
        (md / "docs" / f"vendor{i:02d}").mkdir(parents=True)
    cfg = write_cfg(tmp_path, md=md)
    r = docrag(["sources", "/docs/nope"], cfg, env)
    assert r.returncode and "/docs" in r.stderr and r.stderr.count("vendor") == 20


@pytest.mark.parametrize("remote", [False, True])
def test_exact_citations_and_skipped_sources(corpus, env, serve, remote):
    import urllib.request

    doc = f"{W}/v2.0/ds.md"
    fig = f"{W}/v2.0/ds_assets/fig_001.png"
    source = 'md_dir="../store/md"'
    if remote:
        server = write_cfg(corpus / "server", md=corpus / "store/md")
        with (server / "docrag.toml").open("a") as out:
            out.write('paths=["/internal"]\n')
        srv = serve(server)
        source = f'type="remote"\nurl="{srv.url}"'
        assert srv.get("/v1/read?path=" + doc)[1]["lines"]
        assert srv.post("/v1/stat", {"paths": [doc]})[1]["items"][0]["raw_sha256"]
        with urllib.request.urlopen(srv.url + "/v1/image?path=" + fig, timeout=5) as response:
            assert response.read() == png_bytes(2)

    commands = [("read", "specs", doc), ("stat", "paths", doc), ("image", "images", fig)]
    for supplemental in (False, True):
        cfg = write_cfg(corpus / "client", extra=f'''[[sources]]
name="manuals"
{source}
paths=["/internal"]
supplemental={str(supplemental).lower()}''')
        calls = []
        for cmd, key, path in commands:
            if supplemental:
                missed = docrag([cmd, path], cfg, env)
                error = missed.stdout + missed.stderr
                assert missed.returncode and "outside the default scope" in error
                assert "manuals (paths /internal)" in error and "--with-supplemental" in error
                calls.append(scope_call(cmd, **{key: [path]}))
                assert not docrag([cmd, path, "--with-supplemental"], cfg, env).returncode
                path = "manuals::" + path
            result = docrag([cmd, path], cfg, env)
            assert result.returncode == 0, result
            if cmd == "image":
                cite, local = result.stdout.rstrip().split("\t")
                assert cite == path and Path(local).read_bytes() == png_bytes(2)
            calls.append(scope_call(cmd, **{key: [path]}))
        answers = [r["result"] for r in mcp(cfg, env, *calls)]
        assert len(answers) == len(calls)
        for i, answer in enumerate(answers):
            if supplemental and i % 2 == 0:
                assert answer["isError"] and "--with-supplemental" in answer["content"][0]["text"]
            else:
                assert not answer["isError"]


def test_remote_discovery_makes_no_connections(tmp_path, env):
    import socket
    import subprocess
    from conftest import RUST

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        cfg = write_cfg(tmp_path, extra=f'''[[sources]]
name="remote"
type="remote"
url="http://127.0.0.1:{port}"
paths=["/docs"]
supplemental=true''')
        def run(command, data=""):
            return subprocess.run([RUST, command], input=data, text=True, capture_output=True,
                                  cwd=cfg, env=env, check=True, timeout=5).stdout
        assert " search " in run("--help")
        tools = json.loads(run("mcp", '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'))["result"]["tools"]
        assert "checked on use" in next(t["description"] for t in tools if t["name"] == "search")
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.accept()


def test_global_config_position(corpus, env):
    from conftest import ingest

    cfg = write_cfg(corpus / "config", md=corpus / "store/md")
    flag = ["--config", str(cfg / "docrag.toml")]
    cwd = corpus / "empty"
    cwd.mkdir()
    missing = docrag(["ls"], cwd, env)
    assert missing.returncode and "--config FILE before or after" in missing.stderr
    for run, command in ((docrag, "ls"), (ingest, "clean-stages")):
        for args in ([*flag, command], [command, *flag]):
            result = run(args, cwd, env)
            assert not result.returncode, result.stderr
    for command in ("add", "clean-stages", "index", "onedrive", "sharepoint"):
        assert "--config" in ingest([command, "--help"], cwd, env).stdout


@pytest.mark.parametrize("mode", ["", 'mode="remote"\n'])
def test_remote_with_local_sources_requires_explicit_writer(tmp_path, env, mode):
    from conftest import ingest

    (tmp_path / "x.md").write_text("local")
    args = ["x.md", "--vendor", "v", "--tool", "t", "--version", "1"]
    remote = mode + 'server_url="http://127.0.0.1:1"\n'
    source = '[[sources]]\nname="notes"\nmd_dir="notes/md"\nsupplemental=true'
    local = '[paths]\nmd_dir="local/md"\nraw_dir="local/raw"\narchive_dir="local/archive"\n'
    for combination in (source, local, local + source):
        cfg = write_cfg(tmp_path, allow_upload=True, extra=remote + combination)
        for result in (docrag(["ingest", *args], cfg, env), ingest(["add", *args], cfg, env)):
            assert result.returncode == 1 and "writer = true" in result.stderr
        assert not (cfg / "local").exists() and not (cfg / "notes").exists()
    cfg = write_cfg(tmp_path, allow_upload=True, extra=remote + local + 'writer=true\n' + source)
    assert docrag(["ingest", *args], cfg, env).returncode == 0
    assert "already_ingested" in ingest(["add", *args], cfg, env).stdout
    assert (cfg / "local/md/docs/v/t/v1/x.md.zst").is_file() and not (cfg / "notes").exists()


def test_health_cache_separates_siblings(tmp_path, env, serve):
    from docrag_ingest import search, store

    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1")
    good, bad = [store.ingest_file(md, tmp_path / "raw", name, b"ok", opts)["path"]
                 for name in ("good.md", "bad.md")]
    search.index_store(md)
    (md / bad).write_bytes(b"broken")
    srv = serve(write_cfg(tmp_path, md=md, search=True))
    for path, expected in ((good, True), (bad, False), (good, True)):
        assert srv.get("/v1/health?paths=/" + path)[1]["search"] is expected


def test_supplemental_only_citation_round_trip(corpus, env):
    cfg = write_cfg(corpus, extra='[[sources]]\nname="notes"\nmd_dir="store/md"\nsupplemental=true')
    result = docrag(["grep", "Shutdown", "notes::/internal"], cfg, env)
    citation = "notes::internal/acme/policy/v1.0/policy.md.zst:2"
    assert citation in result.stdout
    assert "Shutdown" in docrag(["read", citation], cfg, env).stdout


@pytest.mark.parametrize("cmd,key,marker", [("stat", "paths", "raw_sha256"), ("read", "specs", "5 V")])
def test_batch_unknown_source_keeps_good_citations(corpus, env, cmd, key, marker):
    cfg = write_cfg(corpus, extra='[[sources]]\nname="team"\nmd_dir="store/md"')
    good = f"team::{W}/v2.0/ds.md"
    batch = ["typo::abc", good]
    result = docrag([cmd, *batch], cfg, env)
    assert result.returncode == 1 and "Unknown source 'typo'" in result.stdout and marker in result.stdout
    assert docrag([cmd, good, good], cfg, env).returncode == 0
    reply = mcp(cfg, env, scope_call(cmd, **{key: batch}))[0]["result"]
    text = reply["content"][0]["text"]
    assert reply["isError"] and marker in text and "Unknown source 'typo'" in text


def test_find_empty_and_root_scope(corpus, env):
    cfg = write_cfg(corpus, md=corpus / "store/md", extra="warn_unscoped_docs=1")
    assert docrag(["find", "nonexistent-title"], cfg, env).stdout == "0 matches\n"
    for paths in ("/", ".", "/,/docs", "/docs,."):
        result = docrag(["grep", "Pitch", paths], cfg, env)
        assert result.returncode == 0 and "Searched" in result.stderr


@pytest.mark.parametrize("section", ["", "[paths]", "[[sources]]"])
def test_writer_names_unknown_key(tmp_path, env, section):
    from conftest import ingest
    cfg = write_cfg(tmp_path, extra=section + "\nserch=true")
    result = ingest(["index"], cfg, env)
    assert result.returncode == 1 and "serch" in result.stderr


def test_serve_requires_one_store(tmp_path, env):
    cfg = write_cfg(tmp_path, extra='''[[sources]]
name="notes"
md_dir="missing"
supplemental=true
[[sources]]
name="team"
md_dir="team"''')
    result = docrag(["serve"], cfg, env)
    assert result.returncode == 1 and "Choose one destination with --md" in result.stderr
    selected = docrag(["serve", "--md", "missing"], cfg, env)
    assert selected.returncode and "Choose one destination" not in selected.stderr


def test_duplicate_global_config_rejected(tmp_path, env):
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    (cfg / "x.md").write_text("hello")
    result = docrag(["--config", "docrag.toml", "ingest", "--config=other.toml", "x.md",
                     "--vendor", "v", "--tool", "t", "--version", "1"], cfg, env)
    assert result.returncode and result.stderr.startswith("docrag error: Pass --config only once")
    assert not (cfg / "md").exists()


def test_stat_keeps_healthy_store_during_recovery(corpus, env):
    bad = corpus / "broken"
    bad.mkdir()
    (bad / ".pending.json").touch()
    cfg = write_cfg(corpus, extra='''[[sources]]
name="bad"
md_dir="broken"
[[sources]]
name="good"
md_dir="store/md"''')
    path = f"{W}/v1.0/ds.md.zst"
    for paths in ([path], ["bad::" + path, "good::" + path]):
        result = docrag(["stat", *paths], cfg, env)
        assert result.returncode == 1 and "needs recovery" in result.stderr
        healthy = json.loads(result.stdout)[-1]
        assert healthy["path"] == "good::" + path and "bad" in healthy["warning"]


def test_text_citations_misses_and_ranges(corpus, env):
    cfg = write_cfg(corpus, md=corpus / "store/md")
    path = f"{W}/v1.0/my notes.txt"
    for command in ("read", "stat"):
        plain = docrag([command, path], cfg, env)
        assert plain.returncode == 0 and plain.stdout == docrag([command, path + ".zst"], cfg, env).stdout
        miss = docrag([command, "absent.txt"], cfg, env)
        assert miss.returncode == 1 and "docrag find" in miss.stdout
    past = docrag(["read", path + ":9-9"], cfg, env)
    assert past.returncode == 1 and "file has 2 lines" in past.stdout and "9-2" not in past.stdout


def test_typed_paths_keep_matches_warn_for_each_miss(corpus, env):
    cfg = write_cfg(corpus, md=corpus / "store/md")
    for valid in ("", "/docs,"):
        result = docrag(["grep", "Pitch", valid + "/missing,/wrong"], cfg, env)
        assert result.returncode == (0 if valid else 1)
        assert "/missing" in result.stderr and "docs" in result.stderr and "--unscoped" not in result.stderr
        assert all(line == line.rstrip() for line in result.stderr.splitlines())
        if valid:
            assert "Pitch" in result.stdout and "/wrong" in result.stderr and "Warning" in result.stderr


@pytest.mark.parametrize("remote", [False, True])
def test_federated_partial_recovery(corpus, env, serve, remote):
    bad = corpus / "broken"
    bad.mkdir()
    if remote:
        from conftest import empty_store
        empty_store(bad)
        srv = serve(write_cfg(corpus / "server", md=bad))
        endpoint = f'type="remote"\nurl="{srv.url}"'
    else:
        endpoint = 'md_dir="broken"'
    (bad / ".pending.json").touch()
    path = f"{W}/v2.0/ds.md.zst"
    for supplemental in (False, True):
        cfg = write_cfg(corpus, extra=f'''[[sources]]
name="bad"
{endpoint}
supplemental={str(supplemental).lower()}
[[sources]]
name="good"
md_dir="store/md"''')
        flags = ["--with-supplemental"] if supplemental else []
        for cmd in (["grep", "Vcc"], ["find", "ds.md"], ["sources"], ["sources", "--json"],
                    ["read", path], ["grep", "Vcc", "/docs"]):
            result = docrag(flags + cmd, cfg, env)
            assert result.returncode == 1 and "good" in result.stdout, result
            note = next(line for line in (result.stdout + result.stderr).splitlines() if "Partial results" in line)
            assert "bad" in note and "needs recovery" in note
            assert ("HTTP 5" in note) == remote
        reply = mcp(cfg, env, scope_call("grep", patterns=["Vcc"], with_supplemental=supplemental))[0]["result"]
        assert reply["isError"] and "good::" in reply["content"][0]["text"]


@pytest.mark.parametrize("args", [
    ["--config=a", "--config=b", "clean-stages"],
    ["clean-stages", "--config", "a", "--config=b"],
    ["--config=a", "clean-stages", "--config", "b"],
])
def test_ingest_repeated_config(tmp_path, env, args):
    from conftest import ingest
    result = ingest(args, tmp_path, env)
    assert result.returncode and "Pass --config only once" in result.stderr


@pytest.mark.parametrize("remote", [False, True])
def test_federated_range_resolves_identity_first(tmp_path, env, serve, remote):
    from docrag_ingest import store

    sources = []
    for name, data in (("short", b"one"), ("long", b"one\ntwo")):
        root = tmp_path / name
        md = root / "md"
        row = store.ingest_file(md, root / "raw", "x.md", data, store.IngestOpts("docs", "v", "t", "1"))
        endpoint = f'md_dir={json.dumps(str(md))}'
        if remote:
            server = serve(write_cfg(root, md=md))
            endpoint = f'type="remote"\nurl="{server.url}"'
        sources.append(f'[[sources]]\nname="{name}"\n{endpoint}')
    cfg = write_cfg(tmp_path, extra="\n".join(sources))
    path = row["path"]
    for spec in (path, path + ":2-2", path + ":4-4"):
        result = docrag(["read", spec], cfg, env)
        assert result.returncode == 1 and "Ambiguous path" in result.stdout and "two" not in result.stdout
    assert "2: two" in docrag(["read", "long::" + path + ":2-2"], cfg, env).stdout
    assert "1 line" in docrag(["read", "short::" + path + ":2-2"], cfg, env).stdout


def test_grep_warns_once_per_missing_source(corpus, env):
    config = write_cfg(corpus, extra='''[[sources]]
name="missing"
md_dir="gone"
[[sources]]
name="good"
md_dir="store/md"''')
    result = docrag(["grep", "-e", "Vcc", "-e", "Pitch"], config, env)
    assert result.returncode == 1 and result.stdout.count("across 1 source") == 2
    assert result.stdout.startswith("Partial results")
    assert result.stderr.count("local source 'missing'") == result.stdout.count("Partial results") == 1
    assert "unreachable" not in (result.stdout + result.stderr).lower()


@pytest.mark.parametrize("blank", ["", "   "])
@pytest.mark.parametrize("section,key", [
    ("[paths]", "md_dir"), ("[paths]", "raw_dir"), ("[paths]", "archive_dir"), ("", "server_url"),
    ("[[sources]]", "md_dir"), ("[[sources]]", "raw_dir"), ('[[sources]]\ntype="remote"', "url"),
    ("[[sources]]", "paths"), ("[paths]", "paths"),
])
def test_explicit_blank_paths_rejected_before_defaults(tmp_path, env, section, key, blank):
    from conftest import ingest

    value = json.dumps([blank] if key == "paths" else blank)
    cfg = write_cfg(tmp_path, allow_upload=True, extra=f"{section}\n{key}={value}")
    (cfg / "a.md").write_text("must stay out")
    args = ["a.md", "--vendor", "v", "--tool", "t", "--version", "1"]
    for result in (docrag(["ls"], cfg, env), docrag(["ingest", *args], cfg, env),
                   ingest(["add", *args, "--md", "override"], cfg, env)):
        assert result.returncode == 1 and key in result.stderr, result
        assert "Traceback" not in result.stderr
    assert not (cfg / "corpus").exists() and not (cfg / "override").exists()


@pytest.mark.parametrize("remote", [False, True])
def test_empty_scope_segments_do_not_select_extra_sources(corpus, env, serve, remote):
    endpoint = 'md_dir="store/md"'
    if remote:
        server = serve(write_cfg(corpus / "srv", md=corpus / "store/md"))
        endpoint = f'type="remote"\nurl="{server.url}"'
        assert server.post("/v1/grep", {"pattern": "Pitch", "paths": "/docs, ,,"}) == server.post(
            "/v1/grep", {"pattern": "Pitch", "paths": "/docs"})
    cfg = write_cfg(corpus, extra=f'[[sources]]\nname="team"\n{endpoint}\n[[sources]]\nname="other"\nmd_dir="store/md"')
    for path in ("team::/docs,", ",,team::/docs, ,team::/docs"):
        r = docrag(["grep", "Pitch", path], cfg, env)
        assert not r.returncode and "team::" in r.stdout and "other" not in r.stdout + r.stderr
        reply = mcp(cfg, env, scope_call("grep", patterns=["Pitch"], paths=path))[0]["result"]
        assert not reply["isError"] and reply["content"][0]["text"] == (r.stdout + r.stderr).strip()


def test_grep_e_makes_every_positional_a_path(corpus, env):
    cfg = write_cfg(corpus, md=corpus / "store/md")
    for args in (["-e", "Pitch", "-e", "Shutdown", "docs"], ["docs", "-e", "Pitch", "-e", "Shutdown"]):
        result = docrag(["grep", *args], cfg, env)
        assert result.returncode == 0 and result.stdout.count("===") == 4
        assert "docs/acme" in result.stdout and "internal/" not in result.stdout and "/docs" in result.stderr
    assert docrag(["grep", "-e", "Pitch", "missing"], cfg, env).returncode == 1


def test_missing_sources_warn_once_across_queries_and_citations(corpus, env):
    from docrag_ingest import search

    search.index_store(corpus / "store/md")
    cfg = write_cfg(corpus, search=True, extra='''[[sources]]
name="offline"
md_dir="gone"
paths=["docs"]
[[sources]]
name="missing"
md_dir="absent"
[[sources]]
name="up"
md_dir="store/md"''')
    path = f"{W}/v2.0/ds.md.zst"
    for command in (["grep", "-e", "Pitch", "-e", "Vcc"], ["ls"], ["find", "ds"], ["sources"],
                    ["search", "Pitch"], ["read", path, path], ["stat", path, path]):
        result = docrag(command, cfg, env)
        output = result.stdout + result.stderr
        assert result.returncode == 1 and result.stdout, result
        assert output.count("Partial results") == 1, result
        note = next(line for line in output.splitlines() if "Partial results" in line)
        assert "offline (Cannot open md_dir" in note and "missing (Cannot open md_dir" in note, result
    for call in (scope_call("find", queries=["ds", "notes"]), scope_call("grep", patterns=["Pitch", "Vcc"])):
        result = mcp(cfg, env, call)[0]["result"]
        assert result["isError"] and result["content"][0]["text"].count("Partial results") == 1
    image = f"{W}/v2.0/ds_assets/fig_001.png"
    assert docrag(["image", image], cfg, env).returncode == 1
    assert mcp(cfg, env, scope_call("image", images=[image]))[0]["result"]["isError"]


def original_fixture(tmp_path):
    from conftest import REPO
    from docrag_ingest import store
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "acme", "widget", "1")
    pdf = (REPO / "tests/fixtures/stations.pdf").read_bytes()
    store.ingest_file(md, tmp_path / "raw", "map.pdf", pdf, opts, convert=lambda *_: ("map", "test"))
    store.ingest_file(md, tmp_path / "raw", "a.txt", b"original", opts)
    return write_cfg(tmp_path / "local", md=md, extra=f'allow_originals=["{W}"]')


def test_original_policy_limits(tmp_path, env):
    import base64
    import io
    from PIL import Image
    from docrag_ingest import store
    local = original_fixture(tmp_path)
    path = f"{W}/v1/map.md"
    for rule in ("", "internal/acme/widget", "docs/other/widget", "docs/acme/other"):
        cfg = write_cfg(tmp_path / "denied", md=tmp_path / "md", extra=f'allow_originals=["{rule}"]' if rule else "")
        assert "raw_path" not in docrag(["stat", path], cfg, env).stdout
        errors = [docrag(["original", x, "--out", "no"], cfg, env).stderr for x in (path, path + "missing")]
        assert errors[0] == errors[1] and "unavailable" in errors[0] and not (cfg / "no").exists()
    store.ingest_file(tmp_path / "md", tmp_path / "raw", "large.txt", b"a" * (2**20+1),
                      store.IngestOpts("docs", "acme", "widget", "1"))
    page, zero, far, blob, large = [v["result"] for v in mcp(local, env,
        *(scope_call("original", path=path, page=i) for i in (1, 0, 999)),
        *(scope_call("original", path=f"{W}/v1/{name}.txt") for name in ("a", "large")))]
    with Image.open(io.BytesIO(base64.b64decode(page["content"][1]["data"]))) as image:
        assert max(image.size) <= 1600 and image.format == "PNG"
    assert zero["isError"] and far["isError"] and large["isError"]
    assert base64.b64decode(blob["content"][1]["resource"]["blob"]) == b"original"


def test_original_parity(tmp_path, env, serve):
    local = original_fixture(tmp_path)
    srv = serve(local)
    remote = write_cfg(tmp_path / "remote", url=srv.url)
    for n, spec in enumerate((["map.md", "--page", "1"], ["a.txt"], ["map.md", "--page", "999"])):
        args = ["original", f"{W}/v1/{spec[0]}", *spec[1:], "--out", str(n)]
        a, b = (docrag(args, cfg, env) for cfg in (local, remote))
        assert (a.returncode, a.stdout, a.stderr) == (b.returncode, b.stdout, b.stderr)
        if n < 2:
            assert (local / str(n)).read_bytes() == (remote / str(n)).read_bytes()
    denied = serve(write_cfg(tmp_path / "off", md=tmp_path / "md"))
    assert denied.get(f"/v1/original?path={W}/v1/a.txt") == denied.get("/v1/original?path=absent")


def test_grep_preview_and_source_pages(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    (md / "big.md").write_text("needle value\n" * 3000)
    (md / "rare.md").write_text("<!-- page: 8 -->\nneedle A\n<!-- page: 9 -->\nneedle B\n")
    cfg = write_cfg(tmp_path, md=md)
    calls = [scope_call("grep", patterns=["needle"], context=2, full=full) for full in (False, True)]
    preview, full = [r["result"]["content"][0]["text"] for r in mcp(cfg, env, *calls)]
    assert "3002 matches" in preview and "Preview only" in preview and len(preview) < 5500
    assert ":2:needle A [p.8]" in preview and ":4:needle B [p.9]" in preview
    assert "Preview only" not in full and ":3000:needle value" in full
    cli = docrag(["grep", "-C", "2", "needle"], cfg, env)
    assert full.strip() == (cli.stdout + cli.stderr).strip()


def test_denied_original_diagnostics(tmp_path, env):
    original_fixture(tmp_path)
    cfg = write_cfg(tmp_path / "private", md=tmp_path / "md")
    path = f"{W}/v1/map.md.zst"
    for missing in (False, True):
        file = tmp_path / "md" / path
        file.unlink() if missing else file.write_bytes(b"corrupt")
        for cmd in (["read", path], ["stat", path], ["grep", "map"]):
            proc = docrag(cmd, cfg, env)
            assert "map.pdf" not in proc.stdout + proc.stderr


def test_preview_diversity(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    (md / "log.csv").write_text("ID,normal\n" * 1500 + "ID,exception with a note\n")
    (md / "manual.md").write_text("![ID drawing](manual_assets/fig_001.png)\n" * 500
                                  + "![ID drawing](manual_assets/fig_002.png)\n")
    cfg = write_cfg(tmp_path, md=md)
    result, = mcp(cfg, env, scope_call("grep", patterns=["ID"]))
    text = result["result"]["content"][0]["text"]
    assert "exception with a note" in text and "fig_002.png" in text and "Preview only" in text


def test_original_federation_and_integrity(tmp_path, env):
    from docrag_ingest import store
    for name in ("one", "two"):
        root = tmp_path / name
        row = store.ingest_file(root / "md", root / "raw", "a.md", name.encode(),
                                store.IngestOpts("docs", "acme", "widget", "1"))
    cfg = write_cfg(tmp_path, extra=f'''allow_originals=["{W}"]
[[sources]]
name="one"
md_dir="one/md"
[[sources]]
name="two"
md_dir="two/md"''')
    path = row["path"]
    assert "Ambiguous" in docrag(["original", path, "--out", "a"], cfg, env).stderr
    assert docrag(["original", "two::" + path, "--out", "a"], cfg, env).returncode == 0
    assert (cfg / "a").read_bytes() == b"two"
    source = root / row["raw_path"]
    source.chmod(0o600)
    source.write_bytes(b"changed")
    assert "unavailable" in docrag(["original", "two::" + path, "--out", "b"], cfg, env).stderr
    assert not (cfg / "b").exists()


def test_mcp_file_preview_preserves_counts(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    for i in range(190):
        (md / f"entry-{i:03}.md").write_text("needle")
    cfg = write_cfg(tmp_path, md=md)
    results = mcp(cfg, env, *(scope_call("grep", patterns=["needle"], files_only=True, full=full)
                              for full in (False, True)))
    preview, full = [row["result"]["content"][0]["text"] for row in results]
    assert "190 matches in 190 files" in preview and "Preview only" in preview
    assert len(preview) < len(full) and "entry-189.md" in full


def test_scoped_batch_shares_preview_budget(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    (md / "manual.md").write_text("".join(f"term{i} value {j}\n" for i in range(4) for j in range(500)))
    cfg = write_cfg(tmp_path, md=md)
    calls = [scope_call("grep", paths="manual.md", patterns=[f"term{i}" for i in range(4)], full=full)
             for full in (False, True)]
    preview, full = [r["result"]["content"][0]["text"] for r in mcp(cfg, env, *calls)]
    assert preview.count("Preview only") == 4 and len(preview) < 7000
    for i in range(4):
        assert f"term{i} value 0" in preview and f"term{i} value 499" in full


@pytest.mark.parametrize("remote", [False, True])
def test_federated_linked_images(tmp_path, env, serve, remote):
    from docrag_ingest import store
    from docrag_ingest import search
    from docrag_ingest.ingest import ingest_path

    sources = []
    for color, name in enumerate(("east", "west")):
        root = tmp_path / name
        root.mkdir()
        doc = root / "note.md"
        doc.write_bytes(b"![plot](plot.png)")
        (root / "plot.png").write_bytes(png_bytes(color))
        row = ingest_path(root / "md", root / "raw", doc.name, doc, store.IngestOpts("docs", "v", "t", "1"),
                          image_root=root, warnings=[])
        search.index_store(root / "md")
        endpoint = f'md_dir={json.dumps(str(root / "md"))}'
        if remote:
            server = serve(write_cfg(root, md=root / "md", search=True))
            endpoint = f'type="remote"\nurl="{server.url}"'
        sources.append(f'[[sources]]\nname="{name}"\n{endpoint}')
    cfg = write_cfg(tmp_path, search=True, extra="\n".join(sources))
    path = row["path"]
    found = docrag(["find", "note.md"], cfg, env).stdout
    for name in ("east", "west"):
        assert name + "::" + path in found
        assert "fig_001.png" in docrag(["read", name + "::" + path], cfg, env).stdout
    for args in (["read", path], ["read", path + ":9"], ["stat", path]):
        result = docrag(args, cfg, env)
        assert result.returncode == 1 and "Ambiguous path" in result.stdout
    hits = docrag(["grep", "plot"], cfg, env).stdout
    for name in ("east", "west"):  # same Markdown, different figures: never merged into one source's figure
        assert f"{name}::{path.rsplit('/', 1)[0]}/note_assets/fig_001.png" in hits, hits
    found = docrag(["search", "plot"], cfg, env).stdout
    for name in ("east", "west"):  # one hit per figure set, each with its own source
        assert f"{name}::{path}:1" in found, found


def test_missing_default_paths_name_the_source(corpus, env):
    config = write_cfg(corpus, extra='[[sources]]\nname="primary"\nmd_dir="store/md"\npaths=["/absent"]\n')
    r = docrag(["grep", "Vcc"], config, env)
    assert "Warning: ignoring default /absent for primary." in r.stderr
    assert "Warning: no default paths remain for primary, so its default scope no longer applies." in r.stderr and "Vcc" in r.stdout


def test_server_marketplace_template_fills_in_to_a_working_plugin(tmp_path: Path, env: dict, serve) -> None:
    """templates/server-marketplace: once every blank is filled in, the files parse, the plugin's MCP server starts
    from .mcp.json, and its docrag.toml reads that server within the default scope."""
    import shutil
    import subprocess

    from conftest import RUST
    from docrag_ingest import store

    md, raw = tmp_path / "server/md", tmp_path / "server/raw"
    store.ingest_file(md, raw, "a.md", b"WIDGETFACT\n", store.IngestOpts("docs", "acme", "widget", "1", compress=False))
    store.ingest_file(md, raw, "b.md", b"OTHERFACT\n", store.IngestOpts("docs", "other", "thing", "1", compress=False))
    srv = serve(write_cfg(tmp_path / "server", md=md))

    template = Path(__file__).resolve().parents[1] / "templates/server-marketplace"
    market = tmp_path / "market"
    shutil.copytree(template, market)
    blanks = {"MARKETPLACE_NAME": "acme-docs", "OWNER": "ACME firmware team", "PLUGIN_NAME": "docrag-acme-widgets",
              "SERVER_NAME": "ACME widget docs", "SERVER_URL": srv.url, "SOURCE_NAME": "acme",
              "WHEN_TO_USE": "questions about ACME widgets", "WHEN_NOT_TO_USE": "other vendors",
              "SCOPE_PATHS": '"/docs/acme/widget"', "ALLOW_UPLOAD": "false", "CATEGORY": "docs", "VENDOR": "acme",
              "TOOL": "widget", "CONTENTS": "manuals", "VERSIONS": "v1", "VERSION_POLICY": "Latest unless named."}
    files = [p for p in market.rglob("*") if p.is_file() and p.name != "README.md"]
    for path in files:
        text = path.read_text()
        for key, value in blanks.items():
            text = text.replace("{{" + key + "}}", value)
        assert "{{" not in text, path
        path.write_text(text)
    assert not set(re.findall(r"\{\{([A-Z_]+)\}\}", (template / "README.md").read_text())) - set(blanks)

    plugin = market / "plugins/docrag-server"
    manifest = json.loads((market / ".claude-plugin/marketplace.json").read_text())
    assert manifest["plugins"][0]["name"] == "docrag-acme-widgets"
    assert json.loads((plugin / ".claude-plugin/plugin.json").read_text())["name"] == "docrag-acme-widgets"
    assert "name: docrag-acme-widgets\n" in (plugin / "skills/docrag-server/SKILL.md").read_text()
    server = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["docrag-acme-widgets"]
    args = [a.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)) for a in server["args"]]
    assert server["command"] == "docrag"

    found = docrag(["--config", str(plugin / "docrag.toml"), "grep", "FACT"], tmp_path, env)
    assert found.returncode == 0, found.stderr
    assert "docs/acme/widget/v1/a.md:1:WIDGETFACT" in found.stdout and "OTHERFACT" not in found.stdout
    assert "Scope: acme (paths /docs/acme/widget)" in found.stderr
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
    listed = subprocess.run([str(RUST), *args], cwd=tmp_path, env=env, input=request, capture_output=True,
                            text=True, timeout=60)
    assert "grep" in {tool["name"] for tool in json.loads(listed.stdout.splitlines()[0])["result"]["tools"]}
