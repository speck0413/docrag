"""`docrag ingest` hands files to docrag-ingest: on this machine (standalone) or on the server (server mode)."""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import pytest

from conftest import INGEST, docrag, empty_store, write_cfg


def make_files(work: Path) -> Path:
    src = work / "in"
    (src / "sub").mkdir(parents=True)
    (src / "a.md").write_text("# Alpha\nVcc 3.3 V\n", encoding="utf-8")
    (src / "sub" / "b.txt").write_bytes(b"beta line\n")
    (src / ".hidden.md").write_text("# hidden\n", encoding="utf-8")
    (src / "skip.exe").write_bytes(b"MZ")
    return src


def args(*paths: Path, version: str = "1.0") -> list[str]:
    return ["ingest", *map(str, paths), "--vendor", "acme", "--tool", "widget", "--version", version]


# ---------- standalone ----------

def test_standalone_ingest_runs_docrag_ingest_here(tmp_path: Path, env: dict) -> None:
    c = write_cfg(tmp_path, md=tmp_path / "store/md", allow_upload=True)
    src = make_files(tmp_path)
    r = docrag(args(src), c, env)
    assert r.returncode == 0, r.stderr
    results = json.loads(r.stdout)["results"]
    assert [x["path"] for x in results] == ["docs/acme/widget/v1.0/a.md.zst", "docs/acme/widget/v1.0/sub/b.txt.zst"]
    again = json.loads(docrag(args(src), c, env).stdout)["results"]
    assert {x["status"] for x in again} == {"already_ingested"}
    (src / "a.md").write_text("# Alpha\nVcc 5 V\n", encoding="utf-8")
    conflict = docrag(args(src / "a.md"), c, env)  # stdin is not a terminal: no prompt, exit 3
    assert conflict.returncode == 3 and "pass --replace" in conflict.stderr
    assert conflict.stdout == ""  # nothing was published, so no empty result list
    folder = docrag(args(src), c, env)  # the folder path through the writer behaves the same
    assert folder.returncode == 3 and '"results": []' not in folder.stdout
    assert docrag([*args(src / "a.md"), "--replace"], c, env).returncode == 0
    assert "5 V" in docrag(["grep", "Vcc"], c, env).stdout


def test_ingest_hidden_without_permission_or_pipeline(tmp_path: Path, env: dict) -> None:
    store = tmp_path / "store/md"
    assert " ingest " not in docrag(["--help"], write_cfg(tmp_path / "a", md=store), env).stdout
    missing = write_cfg(tmp_path / "b", md=store, allow_upload=True, ingest_command=[str(tmp_path / "nope")])
    assert " ingest " not in docrag(["--help"], missing, env).stdout
    assert " ingest " in docrag(["--help"], write_cfg(tmp_path / "c", md=store, allow_upload=True), env).stdout


def test_ingest_name_rules(tmp_path: Path, env: dict) -> None:
    c = write_cfg(tmp_path, md=tmp_path / "store/md", allow_upload=True)
    src = make_files(tmp_path)
    bad = docrag([*args(src / "a.md"), "--name", "../escape.md"], c, env)
    assert bad.returncode == 1 and "invalid file name" in bad.stderr
    two = docrag([*args(src / "a.md", src / "sub" / "b.txt"), "--name", "x.md"], c, env)
    assert two.returncode == 1 and "--name needs exactly one file" in two.stderr
    assert not (tmp_path / "escape.md").exists() and not (tmp_path / "store/escape.md").exists()


# ---------- server mode ----------

def server_store(tmp_path: Path, **kw) -> Path:
    empty_store(tmp_path / "server/store/md")
    return write_cfg(tmp_path / "server", md=tmp_path / "server/store/md", **kw)


def upload(name: str, data: bytes, **kw) -> dict:
    return {"filename": name, "content_b64": base64.b64encode(data).decode(), "vendor": "acme", "tool": "widget",
            "version": "1.0", **kw}


def test_server_ingest_from_client(tmp_path: Path, env: dict, serve) -> None:
    srv = serve(server_store(tmp_path, allow_upload=True, search=True))
    assert srv.get("/v1/health") == (200, {"ok": True, "ingest": True, "search": False})
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True, ingest_command=None)
    src = make_files(tmp_path)
    r = docrag(args(src), client, env)
    assert r.returncode == 0, r.stderr
    assert [x["status"] for x in json.loads(r.stdout)["results"]] == ["ingested", "ingested"]
    raw = list((tmp_path / "server/store/raw/docs/acme/widget").glob("v1.0-*/sub/b.txt"))
    assert len(raw) == 1 and raw[0].read_bytes() == b"beta line\n"
    forced = docrag(args(src / "a.md") + ["--reconvert"], client, env)
    assert json.loads(forced.stdout)["results"][0]["status"] == "ingested"
    # The server refreshed its search index (search = true), so search now works through it.
    assert srv.get("/v1/health")[1]["search"] is True
    assert "a.md.zst:1-2 # Alpha" in docrag(["search", "Vcc alpha"], client, env).stdout
    (src / "a.md").write_text("# Alpha\nchanged\n", encoding="utf-8")
    conflict = docrag(args(src / "a.md"), client, env)
    assert conflict.returncode == 3 and "pass --replace" in conflict.stderr
    assert docrag([*args(src / "a.md"), "--replace"], client, env).returncode == 0
    assert "changed" in docrag(["read", "docs/acme/widget/v1.0/a.md.zst"], client, env).stdout


def test_init_lets_a_server_start_on_a_new_store(tmp_path: Path, env: dict, serve) -> None:
    from conftest import RUST, ingest
    import subprocess

    cfg = write_cfg(tmp_path / "server", md=tmp_path / "server/store/md", allow_upload=True)
    (tmp_path / "server/store").mkdir()
    refused = subprocess.run([str(RUST), "serve", "--port", "0"], cwd=cfg, env=env, capture_output=True, text=True,
                             timeout=60, stdin=subprocess.DEVNULL)
    assert refused.returncode and "run docrag-ingest init on the machine that writes it" in refused.stderr
    first = ingest(["init"], cfg, env)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout) == {"store": str((tmp_path / "server/store/md").resolve())}
    owner = (tmp_path / "server/store/md/.docrag-owner").read_bytes()
    for role in ("raw", "archive"):
        assert (tmp_path / f"server/store/{role}/.docrag-owner").read_bytes() == role.encode() + owner[2:]
    assert (tmp_path / "server/store/md/.docrag-format").read_bytes() == b"0.4.0\n"
    assert ingest(["init"], cfg, env).returncode == 0  # again: the same store, the same ID
    assert (tmp_path / "server/store/md/.docrag-owner").read_bytes() == owner
    srv = serve(cfg)
    assert srv.get("/v1/health") == (200, {"ok": True, "ingest": True, "search": False})
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True, ingest_command=None)
    listed = docrag(["ls"], client, env)
    assert listed.returncode == 0, listed.stderr
    r = docrag(args(make_files(tmp_path) / "a.md"), client, env)
    assert r.returncode == 0, r.stderr
    assert "Vcc 3.3 V" in docrag(["grep", "Vcc"], client, env).stdout
    assert ingest(["init"], cfg, env).returncode == 0  # a store with documents is confirmed, not changed
    assert (tmp_path / "server/store/md/.docrag-owner").read_bytes() == owner
    nested = ingest(["init", "--md", str(tmp_path / "n/md"), "--raw", str(tmp_path / "n/md/raw"),
                     "--archive", str(tmp_path / "n/archive")], cfg, env)
    assert nested.returncode == 1 and "Store roots overlap" in nested.stderr and not (tmp_path / "n").exists()
    srv.stop()
    empty = write_cfg(tmp_path / "empty", md=tmp_path / "empty/store/md", search=True)
    (tmp_path / "empty/store").mkdir()
    assert ingest(["init"], empty, env).returncode == 0
    (tmp_path / "staged/md").mkdir(parents=True)  # a writer killed before its first rename left its stage file
    (tmp_path / "staged/md" / (".stage-" + "0" * 32)).write_bytes(b"")
    assert ingest(["init"], write_cfg(tmp_path / "staged", md=tmp_path / "staged/md"), env).returncode == 0

    unrelated = tmp_path / "unrelated/md"  # a folder with other files is never adopted as a store
    unrelated.mkdir(parents=True)
    (unrelated / "random.txt").write_text("not a store\n")
    other = write_cfg(tmp_path / "unrelated", md=unrelated)
    adopted = ingest(["init"], other, env)
    assert adopted.returncode == 1 and "already holds files but no docrag store" in adopted.stderr
    assert sorted(p.name for p in unrelated.iterdir()) == ["random.txt"] and not (tmp_path / "unrelated/raw").exists()
    gone = write_cfg(tmp_path / "gone", md=tmp_path / "gone/share/store/md")  # the share is not mounted
    missing = ingest(["init"], gone, env)
    assert missing.returncode == 1 and "does not exist. Mount or create it" in missing.stderr
    assert not (tmp_path / "gone/share").exists()
    (tmp_path / "dangling").mkdir()
    (tmp_path / "dangling/md").symlink_to(tmp_path / "nowhere")
    dangling = ingest(["init"], write_cfg(tmp_path / "dangling", md=tmp_path / "dangling/md"), env)
    assert dangling.returncode == 1 and "links to a missing folder" in dangling.stderr
    dot = tmp_path / "dot/md"  # hidden files count too
    (dot / ".git").mkdir(parents=True)
    (dot / ".env").write_text("SECRET=1\n")
    hidden = ingest(["init"], write_cfg(tmp_path / "dot", md=dot), env)
    assert hidden.returncode == 1 and "already holds files but no docrag store" in hidden.stderr
    assert sorted(p.name for p in dot.iterdir()) == [".env", ".git"]
    (tmp_path / "arch").mkdir()  # the archive root is checked as given, before its link is followed
    (tmp_path / "arch/archive").symlink_to(tmp_path / "absent")
    linked = ingest(["init", "--archive", str(tmp_path / "arch/archive")],
                    write_cfg(tmp_path / "arch", md=tmp_path / "arch/md"), env)
    assert linked.returncode == 1 and "links to a missing folder" in linked.stderr
    assert not (tmp_path / "absent").exists() and not (tmp_path / "arch/md").exists()
    (tmp_path / "bad/md").mkdir(parents=True)
    (tmp_path / "bad/md/.docrag-format").write_bytes(b"garbage")
    bad = ingest(["init"], write_cfg(tmp_path / "bad", md=tmp_path / "bad/md"), env)
    assert bad.returncode == 1 and "already holds files but no docrag store" in bad.stderr


def test_init_never_writes_over_files_it_did_not_make(tmp_path: Path, monkeypatch) -> None:
    from docrag_ingest import store

    roots = tmp_path / "md", tmp_path / "raw", tmp_path / "archive"
    roots[0].mkdir()
    (roots[0] / "notes.md").write_text("someone's notes\n")
    real = Path.is_dir
    misread = []

    calls = []

    def flaky(path):  # a share misreports the folder once, in the first emptiness check: the one under the lock
        if path == roots[0]:  # must still refuse
            calls.append(path)
            if len(calls) == 2:
                misread.append(path)
                return False
        return real(path)

    monkeypatch.setattr(Path, "is_dir", flaky)
    with pytest.raises(ValueError, match="already holds files but no docrag store"):
        store.init_store(*roots)
    assert misread and not (roots[0] / ".docrag-owner").exists() and not (roots[0] / ".docrag-format").exists()
    monkeypatch.undo()
    for planted in ({".ingest.lock": b"my build lock\n"}, {".stage-" + "0" * 32: None}):
        md = tmp_path / f"p{len(planted[next(iter(planted))] or b'')}" / "md"
        md.mkdir(parents=True)
        for name, data in planted.items():
            (md / name).write_bytes(data) if data is not None else (md / name).mkdir()
        with pytest.raises(ValueError, match="already holds files but no docrag store"):
            store.init_store(md, md.parent / "raw", md.parent / "archive")
        if ".ingest.lock" in planted:
            assert (md / ".ingest.lock").read_bytes() == b"my build lock\n"  # never opened for writing
    custom = tmp_path / "custom"  # a direct caller's own archive gets the archive marker
    (custom / "store").mkdir(parents=True)
    store.init_store(custom / "store/md", custom / "store/raw", custom / "elsewhere")
    assert (custom / "elsewhere/.docrag-owner").read_bytes().startswith(b"archive ")
    assert not (custom / "store/archive").exists()


def test_search_on_a_new_store_asks_for_the_first_index(tmp_path: Path, env: dict) -> None:
    from conftest import ingest

    (tmp_path / "blank/md").mkdir(parents=True)  # an unmounted mount point: empty, unmarked
    blank = write_cfg(tmp_path / "blank", md=tmp_path / "blank/md", search=True)
    r = docrag(["search", "Vcc"], blank, env)
    assert r.returncode == 1 and "docrag-ingest index" in r.stderr
    fresh = write_cfg(tmp_path / "fresh", md=tmp_path / "fresh/store/md", search=True)
    (tmp_path / "fresh/store").mkdir()
    assert ingest(["init"], fresh, env).returncode == 0
    r = docrag(["search", "Vcc"], fresh, env)  # loud until a document is indexed, never a silent empty answer
    assert r.returncode == 1 and "0 results" not in r.stdout and "has no documents yet" in r.stderr
    assert "has no documents yet" not in docrag(["search", "Vcc"], blank, env).stderr  # unmarked: not a new store


def test_server_ingest_rejections(tmp_path: Path, env: dict, serve) -> None:
    ro = serve(server_store(tmp_path / "ro"))
    assert ro.post("/v1/ingest", upload("a.md", b"# A\n"))[0] == 403
    client = write_cfg(tmp_path / "client", url=ro.url, allow_upload=True)
    result = docrag(args(make_files(tmp_path) / "a.md"), client, env)
    assert result.returncode == 1 and not result.stdout and "allow_upload" in result.stderr
    no_pipeline = serve(server_store(tmp_path / "np", allow_upload=True, ingest_command=[str(tmp_path / "nope")]))
    assert no_pipeline.get("/v1/health")[1]["ingest"] is False
    assert no_pipeline.post("/v1/ingest", upload("a.md", b"# A\n"))[0] == 503
    no_pipeline.stop()  # the operator sees it at startup, not only through /v1/health
    assert "uploads are enabled but unavailable" in no_pipeline.proc.stderr.read()
    if os.name != "nt":  # a writer without execute permission can't run, so it doesn't count
        plain = tmp_path / "plain-writer"
        plain.write_text("#!/bin/sh\n")
        plain.chmod(0o644)
        stuck = serve(server_store(tmp_path / "nx", allow_upload=True, ingest_command=[str(plain)]))
        assert stuck.get("/v1/health")[1]["ingest"] is False
        if os.geteuid() != 0:  # root may run anything with an execute bit, as Linux allows
            plain.chmod(0o601)  # executable by others only, not by this account
            others = serve(server_store(tmp_path / "ox", allow_upload=True, ingest_command=[str(plain)]))
            assert others.get("/v1/health")[1]["ingest"] is False
    srv = serve(server_store(tmp_path / "ok", allow_upload=True))
    code, body = srv.post("/v1/ingest", upload("a.md", b"A", version="Q4,2026"))
    assert code == 400 and "without commas" in body["error"]
    assert srv.post("/v1/ingest", upload("../a.md", b"# A\n"))[0] == 400
    assert srv.post("/v1/ingest", upload(".a.md", b"# A\n"))[0] == 400
    assert srv.post("/v1/ingest", upload("a.exe", b"MZ"))[0] == 415
    assert srv.post("/v1/ingest", {**upload("a.md", b"# A\n"), "vendor": ""})[0] == 400
    assert srv.post("/v1/ingest", {**upload("a.md", b""), "content_b64": "!!"})[0] == 400
    assert srv.post("/v1/ingest", upload("a.md", b"# A\n"))[0] == 200
    code, body = srv.post("/v1/ingest", upload("a.md", b"# B\n"))
    assert code == 409 and "already exists" in body["error"]
    assert not (tmp_path / "ok/server/store/a.md").exists()


def test_search_off_on_server_by_default(tmp_path: Path, env: dict, serve) -> None:
    srv = serve(server_store(tmp_path, allow_upload=True))
    assert srv.post("/v1/ingest", upload("a.md", b"# A\nalpha\n"))[0] == 200
    r = __import__("subprocess").run([*INGEST, "index", "--config", str(tmp_path / "server/docrag.toml")], env=env,
                                     capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert srv.get("/v1/health")[1]["search"] is False  # an index on disk is not enough: search = false
    assert srv.post("/v1/search", {"query": "alpha"})[0] == 404
    direct = write_cfg(tmp_path / "direct", url=srv.url)
    result = docrag(["search", "alpha"], direct, env)
    output = result.stdout + result.stderr
    assert result.returncode == 1 and f"search is off on {srv.url}" in output
    assert "server_url" not in output
    remote = f'[[sources]]\nname="central"\ntype="remote"\nurl="{srv.url}"\n'
    for local in ("", '[[sources]]\nname="indexed"\nmd_dir="../server/store/md"'):
        client = write_cfg(tmp_path / "client", search=True, extra=remote + local)
        result = docrag(["search", "alpha"], client, env)
        output = result.stdout + result.stderr
        assert result.returncode == 1 and "search is off on central" in output
        assert "Set search = true on the central server" in output
        assert "unreachable" not in output.lower() and "Retry when available" not in output
        if local:
            assert "indexed::" in result.stdout
            write_cfg(client, search=False, extra=remote + local)
            disabled = docrag(["search", "alpha"], client, env)
            assert "Set search = true in docrag.toml" in disabled.stderr
            assert "Set search = true on the central server" in disabled.stderr


def test_zip_is_ingested_like_a_folder(tmp_path: Path, env: dict, serve) -> None:
    import zipfile

    z = tmp_path / "bundle.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("specs/a.md", "# Alpha\nVcc 3.3 V\n")
        zf.writestr("notes.txt", "beta\n")
        zf.writestr("tool.exe", "MZ")  # unsupported: skipped
    srv = serve(server_store(tmp_path, allow_upload=True))
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True, ingest_command=None)
    r = docrag(args(z), client, env)
    assert r.returncode == 0, r.stderr
    assert [x["path"] for x in json.loads(r.stdout)["results"]] == [
        "docs/acme/widget/v1.0/notes.txt.zst", "docs/acme/widget/v1.0/specs/a.md.zst"]
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../escape.md", "# x\n")
    bad = docrag(args(evil), client, env)
    assert bad.returncode == 1 and "invalid file name" in bad.stderr
    assert not list(tmp_path.rglob("escape.md"))


def test_upload_size_limit(tmp_path: Path, env: dict, serve) -> None:
    srv = serve(server_store(tmp_path, allow_upload=True, extra="max_upload_mb = 1"))
    big = b"x" * (1024 * 1024 + 1)
    status, body = srv.post("/v1/ingest", upload("big.txt", big))
    assert status == 413 and "max_upload_mb" in body["error"]
    assert "streaming" not in body["error"] and ".." not in body["error"]
    f = tmp_path / "big.txt"
    f.write_bytes(big)
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True, ingest_command=None, extra="max_upload_mb = 1")
    r = docrag(args(f), client, env)
    assert r.returncode == 1 and "larger than max_upload_mb" in r.stderr


def test_folder_upload_is_packed_and_tar_archives_unpack(tmp_path: Path, env: dict, serve) -> None:
    import tarfile

    srv = serve(server_store(tmp_path, allow_upload=True))
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True, ingest_command=None)
    folder = tmp_path / "manuals"
    (folder / "sub").mkdir(parents=True)
    (folder / "top.md").write_text("# Top\n")
    (folder / "sub" / "deep.txt").write_text("deep\n")
    (folder / ".hidden.md").write_text("# no\n")
    r = docrag(args(folder), client, env)
    assert r.returncode == 0, r.stderr
    assert sorted(x["path"] for x in json.loads(r.stdout)["results"]) == [
        "docs/acme/widget/v1.0/sub/deep.txt.zst", "docs/acme/widget/v1.0/top.md.zst"]
    tgz = tmp_path / "more.tar.gz"
    with tarfile.open(tgz, "w:gz") as t:
        t.add(folder / "top.md", arcname="gz/top.md")
    r = docrag(args(tgz), client, env)
    assert r.returncode == 0, r.stderr
    assert [x["path"] for x in json.loads(r.stdout)["results"]] == ["docs/acme/widget/v1.0/gz/top.md.zst"]


def test_conversions_queue_beyond_max_conversions(tmp_path: Path, serve) -> None:
    import concurrent.futures

    log = tmp_path / "spans.txt"
    wrapper = tmp_path / "slow_ingest.py"  # records when each conversion runs, then hands over to docrag-ingest
    wrapper.write_text(
        "import sys, time, runpy\n"
        f"log = {str(log)!r}\n"
        "t0 = time.time(); time.sleep(0.3)\n"
        "try:\n"
        "    sys.argv = ['docrag-ingest', *sys.argv[1:]]; runpy.run_module('docrag_ingest', run_name='__main__')\n"
        "finally:\n"
        "    open(log, 'a').write(f'{t0} {time.time()}\\n')\n")
    srv = serve(server_store(tmp_path, allow_upload=True, ingest_command=[sys.executable, str(wrapper)],
                             extra="max_conversions = 1"))
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        codes = list(ex.map(lambda i: srv.post("/v1/ingest", upload(f"q{i}.md", f"# Q{i}\n".encode()))[0], range(4)))
    assert codes == [200, 200, 200, 200]
    spans = sorted(tuple(map(float, ln.split())) for ln in log.read_text().splitlines())
    assert len(spans) == 4
    assert all(a_end <= b_start for (_, a_end), (b_start, _) in zip(spans, spans[1:])), spans  # never two at once


def test_malformed_and_chunked(tmp_path, serve):
    import http.client
    from urllib.parse import quote
    srv = serve(server_store(tmp_path, allow_upload=True, search=True, extra="max_upload_mb=1"))
    for route, data in [("grep", {}), ("grep", {"pattern": 4}), ("grep", {"pattern": "a", "context": -1}),
                        ("search", {"query": []}), ("stat", {"paths": [1]}), ("ingest", {"filename": "a.md"})]:
        assert srv.post("/v1/" + route, data)[0] == 400
    assert srv.post("/v1/ingest", upload("bad\udcff.md", b"x"))[0] == 400
    metadata = upload("a.md", b"")
    del metadata["content_b64"]
    assert srv.post("/v1/ingest", metadata)[0] == 400
    assert srv.post("/v1/ingest", upload("empty.md", b""))[0] == 200
    for route, body, headers, expected in [
        ("grep", [b"{"], {}, 400),
        ("grep", [b" " * 1048577], {}, 413),
        # Leave more chunks to send after crossing the server's limit.
        ("grep", [b" " * 1048576] + [b"x"] * 64, {}, 413),
        ("ingest", [b" " * 1500000], {}, 413),
        ("ingest", [b"x" * 1048576, b"x"], {"X-Docrag-Metadata": quote(json.dumps(metadata))}, 413),
        ("ingest", [b"x"], {"X-Docrag-Metadata": quote(json.dumps(metadata)).replace("a.md", "bad%FF.md")}, 400),
        ("ingest", [b"small"], {"X-Docrag-Metadata": quote(json.dumps(metadata))}, 200),
    ]:
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        try:
            conn.request("POST", "/v1/" + route, body=body, headers=headers, encode_chunked=True)
        except ConnectionError:
            # The server can reject the request before the final chunk is sent (Windows reports this as
            # ConnectionAbortedError, others as a broken pipe or a reset).
            pass
        assert conn.getresponse().status == expected
        conn.close()
    assert not list((tmp_path / "tmp").glob("docrag-upload-*"))


def test_folder_mixed_archives_and_failure_cleanup(tmp_path, env, serve):
    import zipfile
    import tarfile
    folder = make_files(tmp_path)
    with zipfile.ZipFile(folder / "sub/bundle.zip", "w") as z:
        z.writestr("z.md", "zip")
    with tarfile.open(folder / "bundle.tar.gz", "w:gz") as t:
        t.add(folder / "a.md", arcname="t.md")
    srv = serve(server_store(tmp_path, allow_upload=True))
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True)
    local = write_cfg(tmp_path / "local", md=tmp_path / "local/md", allow_upload=True)
    for c in (client, local):
        r = docrag(args(folder), c, env)
        assert sorted(row["path"].split("v1.0/")[1] for row in json.loads(r.stdout)["results"]) == [
            "a.md.zst", "sub/b.txt.zst", "sub/z.md.zst", "t.md.zst"]
    for suffix in (".zip", ".tar.zst", ".tar.gz"):
        bad = tmp_path / ("bad" + suffix)
        bad.write_bytes(b"broken")
        for c in (local, client):
            r = docrag(args(bad), c, env)
            assert r.returncode == 1 and "archive" in r.stderr and "Traceback" not in r.stderr
    assert docrag(args(folder, tmp_path / "missing"), client, env).returncode == 1
    assert not list((tmp_path / "tmp").glob("docrag-*"))


def test_archive_limits_and_absolute(tmp_path, monkeypatch):
    import pytest
    import zipfile
    from docrag_ingest import cli
    z = tmp_path / "x.zip"
    for name in ("/abs.md", "C:/abs.md", r"\\host\share\abs.md"):
        with zipfile.ZipFile(z, "w") as f:
            f.writestr(name, b"bad")
        with pytest.raises(ValueError, match="invalid file.*Repack"):
            cli._unpack(z, "", tmp_path / "out")
    for count, size in [(1_000_001, 0), (1, 64 * 1024**3 + 1)]:
        with pytest.raises(ValueError, match="too large"):
            cli._check_limits(z, count, size, (cli.MAX_MEMBERS, cli.MAX_GB))


def test_handoff_contract_and_unknown_outcome(tmp_path, env):
    from conftest import free_port
    src = make_files(tmp_path) / "a.md"
    local = write_cfg(tmp_path / "local", md=tmp_path / "md", allow_upload=True,
                      ingest_command=[sys.executable, "-c", "print('{}')"])
    assert "Invalid ingest results" in docrag(args(src), local, env).stderr
    remote = write_cfg(tmp_path / "remote", url=f"http://127.0.0.1:{free_port()}", allow_upload=True)
    err = docrag(args(src), remote, env).stderr  # refused: nothing was sent, so the outcome is known
    assert "nothing was uploaded" in err and "outcome unknown" not in err


def test_large_streamed_file_and_explicit_empty(tmp_path, env, serve):
    server = serve(server_store(tmp_path, allow_upload=True))
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    for name, data in (("big.txt", b"sensor\n" * 400000), ("zero.md", b"")):
        file = tmp_path / name
        file.write_bytes(data)
        r = docrag(args(file), client, env)
        assert r.returncode == 0, r.stderr
        raw = json.loads(r.stdout)["results"][0]["raw_path"]
        assert (tmp_path / "server/store" / raw).read_bytes() == data
    assert not list((tmp_path / "tmp").glob("docrag-*"))
    assert server.get("/v1/read?path=x.md&start=bad")[0] == 400
    assert server.get("/v1/find")[0] == 400


def test_explicit_config_unicode_and_single_conflict(tmp_path, env):
    folder = write_cfg(tmp_path / "cfg", md=tmp_path / "md", allow_upload=True, search=True)
    (tmp_path / "docrag.toml").write_text("unknown=true")
    env.update(PYTHONIOENCODING="cp1252", DOCRAG_CONFIG=str(tmp_path / "missing"))
    src = tmp_path / "café.md"
    src.write_bytes(b"hello")
    cmd = ["--config", str(folder / "docrag.toml"), *args(src)]
    r = docrag(cmd, tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["results"][0]["path"].endswith("café.md.zst")
    assert list((tmp_path / "md").rglob("meta.json"))
    src.write_bytes(b"changed")
    conflict = docrag(cmd, tmp_path, env)
    assert conflict.returncode == 3
    assert conflict.stderr.count("already exists") == conflict.stderr.count("--replace") == 1
    assert len(conflict.stderr.splitlines()) == 1


def test_local_indexed_folder_uses_one_writer(tmp_path, env):
    log = tmp_path / "calls"
    wrapper = tmp_path / "count.py"
    wrapper.write_text("from docrag_ingest.cli import main\n"
                       f"with open({str(log)!r}, 'a') as f: f.write('add\\n')\n"
                       "raise SystemExit(main())\n")
    config = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, search=True,
                       ingest_command=[sys.executable, str(wrapper)])
    extra = tmp_path / "extra.txt"
    extra.write_text("extra")
    result = docrag(args(make_files(tmp_path), extra), config, env)
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)["results"]) == 3
    assert log.read_text().splitlines() == ["add"]


def test_interactive_archive_requires_batch_consent(tmp_path, env):
    import os
    import subprocess
    import zipfile
    import pytest
    from conftest import RUST
    pty = pytest.importorskip("pty")
    archive = tmp_path / "docs.zip"
    c = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    for text in ("old", "new"):
        with zipfile.ZipFile(archive, "w") as z:
            for name in ("a.md", "b.md"):
                z.writestr(name, text + name)
        if text == "old":
            assert docrag(args(archive), c, env).returncode == 0
    for answer, expected in ((b"n\n", 3), (b"y\n", 0)):
        master, slave = pty.openpty()
        try:
            os.write(master, answer)
            r = subprocess.run([RUST, *args(archive)], stdin=slave, capture_output=True, env=env, cwd=c, timeout=30)
            assert r.returncode == expected and b"ALL conflicting documents in docs.zip" in r.stderr
        finally:
            os.close(master)
            os.close(slave)
        assert "2 matches" in docrag(["grep", "new" if not expected else "old"], c, env).stdout


def test_batch_conflict_reports_completed_rows(tmp_path, env):
    from conftest import add
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    a.write_bytes(b"one")
    b.write_bytes(b"two")
    assert add(tmp_path, [b], tmp_path, env).returncode == 0
    b.write_bytes(b"changed")
    result = add(tmp_path, [a, b], tmp_path, env, extra=["--index"])
    assert result.returncode == 3 and "--replace" in result.stderr
    assert "Published 1 of 2 files" in result.stderr and "Rerunning" in result.stderr
    row, = json.loads(result.stdout)["results"]
    assert row["path"].endswith("/a.md.zst") and (tmp_path / row["raw_path"]).read_bytes() == b"one"
    assert list((tmp_path / "md").rglob("vectors.f32"))


def test_source_raw_override(tmp_path, env):
    source = tmp_path / "a.md"
    source.write_bytes(b"original")
    cfg = write_cfg(tmp_path, allow_upload=True, extra='[[sources]]\nmd_dir="team/md"\nraw_dir="team/raw"\narchive_dir="team/archive"')
    result = docrag(args(source) + ["--raw", "custom"], cfg, env)
    assert result.returncode == 0, result.stderr
    assert next((tmp_path / "custom").rglob("a.md")).read_bytes() == b"original"
    assert not (tmp_path / "team/raw").exists()


def test_conversion_and_unpack_errors(tmp_path, env):
    pdf = tmp_path / "broken.pdf"
    pdf.write_bytes(b"%PDF-1.4\ntruncated")
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    for path, reason in ((pdf, "Cannot convert"), (Path(__file__).parent / "fixtures/encrypted.zip", "Decrypt")):
        result = docrag(args(path), cfg, dict(env, HF_HUB_OFFLINE="1"))
        assert result.returncode == 1 and reason in result.stderr, result.stderr
        assert "Traceback" not in result.stderr


def test_batch_partial_results(tmp_path, env):
    for search in (False, True):
        cfg = write_cfg(tmp_path / str(search), md=tmp_path / str(search) / "md", search=search, allow_upload=True)
        first, second = cfg / "a.md", cfg / "b.md"
        first.write_text("alpha")
        second.write_text("beta")
        assert docrag(args(second), cfg, env).returncode == 0
        second.write_text("changed")
        result = docrag(args(first, second), cfg, env)
        assert result.returncode == 3 and "pass --replace" in result.stderr
        rows = json.loads(result.stdout)["results"]
        assert len(rows) == 1 and rows[0]["path"].endswith("/a.md.zst")
        invalid = cfg / "bad.exe"
        invalid.write_text("bad")
        result = docrag(args(first, invalid), cfg, env)
        assert result.returncode == 1 and json.loads(result.stdout)["results"][0]["status"] == "already_ingested"


def test_remote_batch_partial_results(tmp_path, env, serve):
    empty_store(tmp_path / "md")
    server = serve(write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True))
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    folder = make_files(tmp_path)
    second = folder / "sub/b.txt"
    assert docrag(args(second) + ["--name", "sub/b.txt"], client, env).returncode == 0
    second.write_text("changed")
    result = docrag(args(folder), client, env)
    assert result.returncode == 3
    assert json.loads(result.stdout)["results"][0]["path"].endswith("/a.md.zst")


def test_conversion_deadline_with_progress(tmp_path, env, serve):
    # b.txt stalls in short sleeps, like conversion work between Python steps: Windows runs the CTRL_BREAK
    # handler only after a sleep returns, so one long sleep would outlast the grace period and lose a.md.
    writer = tmp_path / "writer.py"
    writer.write_text("""import sys, time
from docrag_ingest import cli
from docrag_ingest import ingest
original = ingest.ingest_path
def slow(md, raw, rel, *args, **kw):
    if rel.endswith("b.txt"):
        for _ in range(600):
            time.sleep(0.1)
    return original(md, raw, rel, *args, **kw)
ingest.ingest_path = slow
sys.exit(cli.main())
""")
    empty_store(tmp_path / "md")
    server = serve(write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True,
                             ingest_command=[sys.executable, str(writer)], extra="conversion_timeout_secs = 15"))
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    result = docrag(args(make_files(tmp_path)), client, env)
    assert result.returncode == 1 and "timed out after 15 s" in result.stderr, result.stderr
    assert "cannot run" not in result.stderr and "conversion_timeout_secs" in result.stderr
    assert result.stdout, result.stderr
    assert json.loads(result.stdout)["results"][0]["path"].endswith("/a.md.zst"), result.stderr


def test_conversion_timeout_config_and_writer_progress(tmp_path, env):
    from conftest import ingest
    cfg = write_cfg(tmp_path, md=tmp_path / "md", extra="conversion_timeout_secs = 0")
    for cmd, argv in ((docrag, ["ls"]), (ingest, ["index"])):
        r = cmd(argv, cfg, env)
        assert r.returncode == 1 and "conversion_timeout_secs" in r.stderr
    write_cfg(tmp_path, md=tmp_path / "md", extra="conversion_timeout_secs = 12")
    source = make_files(tmp_path)
    r = ingest(["add", *args(source)[1:]], cfg, dict(env, DOCRAG_REPORT_PROGRESS="1"))
    assert r.returncode == 0
    assert [json.loads(l.removeprefix("docrag-ingest result: ")) for l in r.stderr.splitlines()] == json.loads(r.stdout)["results"]


def test_folder_symlinks_skipped_with_and_without_search(tmp_path, env):
    import pytest
    folder = make_files(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("outside")
    try:
        (folder / "link.md").symlink_to(outside)
    except OSError:
        pytest.skip("Symlinks unavailable")
    for search in (True, False):
        root = tmp_path / str(search)
        cfg = write_cfg(root, md=root / "md", search=search, allow_upload=True)
        result = docrag(args(folder), cfg, env)
        assert result.returncode == 0 and len(json.loads(result.stdout)["results"]) == 2
        assert not list(root.rglob("link.md"))


def test_upload_preflight_hints(tmp_path, env):
    cfg = write_cfg(tmp_path, url="http://127.0.0.1:0", allow_upload=True, extra="max_upload_mb = 1")
    big = tmp_path / "big.md"
    big.write_bytes(bytes(1024**2 + 1))
    result = docrag(args(big), cfg, env)
    assert result.returncode and "Split the upload" in result.stderr and "max_upload_mb" in result.stderr
    folder = tmp_path / "many"
    folder.mkdir()
    cfg = write_cfg(tmp_path, url="http://127.0.0.1:0", allow_upload=True, extra="max_archive_files = 2")
    for i in range(3):
        (folder / f"{i}.md").touch()
    result = docrag(args(folder), cfg, env)
    assert result.returncode and "Folder" in result.stderr and "max_archive_files (2)" in result.stderr and "Split" in result.stderr


def test_interactive_folder_keeps_both_extensions(tmp_path, env):
    import os
    import subprocess
    import pytest
    from conftest import RUST

    pty = pytest.importorskip("pty")
    folder = tmp_path / "input"
    folder.mkdir()
    for name in ("report.docx", "report.pdf"):
        (folder / name).write_bytes(b"fake")
    wrapper = tmp_path / "writer.py"
    wrapper.write_text("from docrag_ingest import cli, ingest\n"
                       "ingest.convert_document = lambda src, *a, **kw: (src.name, 'fake')\n"
                       "raise SystemExit(cli.main())\n")
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, ingest_command=[sys.executable, str(wrapper)])
    master, slave = pty.openpty()
    try:
        result = subprocess.run([RUST, *args(folder)], stdin=slave, capture_output=True, env=env, cwd=cfg, timeout=30)
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode == 0, result.stderr
    assert {Path(r["path"]).name for r in json.loads(result.stdout)["results"]} == {
        "report.docx.md.zst", "report.pdf.md.zst"}


def test_timeout_cleans_unpacked_source_and_stage(tmp_path, env, serve):
    import zipfile

    writer = tmp_path / "writer.py"
    writer.write_text("""import os, signal, time
from pathlib import Path
from docrag_ingest import cli, ingest

def stall(src, stage, *args, **kwargs):
    job = Path(os.environ["DOCRAG_WRITER_TMP"])
    assert src.parent.parent == job
    assert list(job.glob("docrag-unzip-*"))
    assert (job / "stage").read_text().endswith(stage.name)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
    (Path(__file__).parent / "started").touch()
    time.sleep(60)

ingest.convert_document = stall
raise SystemExit(cli.main())
""")
    md = tmp_path / "md"
    empty_store(md)
    server = serve(write_cfg(tmp_path, md=md, allow_upload=True,
                             ingest_command=[sys.executable, str(writer)], extra="conversion_timeout_secs = 2"))
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    archive = tmp_path / "docs.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("slow.pdf", b"converter input")
    result = docrag(args(archive), client, env)
    assert (tmp_path / "started").exists() and "timed out" in result.stderr
    # The writer ignores the stop request inside a native call, so it is killed: nothing is published or reported.
    assert "0 completed results" in result.stderr and not list(md.rglob("*.md.zst"))
    assert not list(md.rglob(".ingest-stage.*"))
    assert not list(Path(env["TMPDIR"]).glob("docrag-writer-*"))


def test_inaccessible_folder_preserves_readable_results(tmp_path, env):
    import os
    import subprocess
    import pytest
    from conftest import RUST, add

    pty = pytest.importorskip("pty")
    folder = make_files(tmp_path)
    blocked = folder / "sub"
    blocked.chmod(0)
    try:
        if os.access(blocked, os.R_OK):
            pytest.skip("This account can read mode-000 folders")
        direct = add(tmp_path / "direct", [folder], tmp_path, env)
        cfg = write_cfg(tmp_path, md=tmp_path / "interactive/md", allow_upload=True)
        master, slave = pty.openpty()
        try:
            interactive = subprocess.run([RUST, *args(folder)], stdin=slave, capture_output=True,
                                         text=True, env=env, cwd=cfg, timeout=30)
        finally:
            os.close(master)
            os.close(slave)
        for result in (direct, interactive):
            assert result.returncode == 1 and str(blocked) in result.stderr
            assert [r["path"] for r in json.loads(result.stdout)["results"]] == ["docs/acme/widget/v1.0/a.md.zst"]
    finally:
        blocked.chmod(0o755)


def test_force_reconvert_preserves_conflict_rules(tmp_path, env):
    src = tmp_path / "a.md"
    src.write_text("one")
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    for flags, status in [([], "ingested"), ([], "already_ingested"), (["--reconvert"], "ingested")]:
        result = docrag(args(src) + flags, cfg, env)
        assert result.returncode == 0 and json.loads(result.stdout)["results"][0]["status"] == status
    src.write_text("two")
    assert docrag(args(src) + ["--reconvert"], cfg, env).returncode == 3


def test_stalled_request_bodies_release_workers(tmp_path, serve):
    import http.client
    import socket
    from contextlib import ExitStack
    from urllib.parse import quote

    server = serve(server_store(tmp_path, allow_upload=True, extra="max_conversions=1"))
    metadata = upload("slow.md", b"")
    del metadata["content_b64"]
    with ExitStack() as stack:
        clients = []
        for route in ["grep"] * 8 + ["ingest"]:
            sock = stack.enter_context(socket.create_connection(("127.0.0.1", server.port), timeout=16))
            header = "X-Docrag-Metadata: " + quote(json.dumps(metadata)) + "\r\n" if route == "ingest" else ""
            sock.sendall((f"POST /v1/{route} HTTP/1.1\r\nHost: localhost\r\n{header}"
                          "Content-Length: 500000\r\nConnection: close\r\n\r\nx").encode())
            clients.append(sock)
        for sock in clients:
            response = http.client.HTTPResponse(sock)
            response.begin()
            assert response.status == 408
            response.read()
        assert server.get("/v1/ls")[0] == 200
        assert server.post("/v1/ingest", upload("ok.md", b"text"))[0] == 200
        assert not list((tmp_path / "server/store").rglob("slow.md"))


def test_grace_allows_slow_publication_recovery(tmp_path, env, serve):
    import os
    import pytest
    if os.name != "posix":
        pytest.skip("Exercises POSIX SIGTERM delivery")
    writer = tmp_path / "writer.py"
    writer.write_text("""import time
from docrag_ingest import cli, store
recover = store.recover
def slow(md, raw, **kwargs):
    if (md / '.pending.json').exists():
        if not getattr(slow, 'started', False):
            slow.started = True
            time.sleep(60)
        else:
            time.sleep(3)
    return recover(md, raw, **kwargs)
store.recover = slow
raise SystemExit(cli.main())
""")
    server = serve(server_store(tmp_path, allow_upload=True, ingest_command=[sys.executable, str(writer)],
                                extra="conversion_timeout_secs=2"))
    status, result = server.post("/v1/ingest", upload("slow.md", b"finish me"))
    assert status == 500 and "timed out" in result["error"]
    assert not (tmp_path / "server/store/md/.pending.json").exists()
    assert server.get("/v1/find?q=slow")[1]["items"][0]["md_path"].endswith("/slow.md.zst")


def test_keep_alive_across_idle_accepts(tmp_path, serve):
    import http.client
    import time
    server = serve(server_store(tmp_path))
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        connection.connect()
        original = connection.sock
        for delay in (0, 5.3, 5.3):
            time.sleep(delay)
            connection.request("GET", "/v1/health")
            response = connection.getresponse()
            assert response.status == 200 and json.loads(response.read())["ok"]
            assert connection.sock is original
    finally:
        connection.close()


def test_slow_drip_deadline(tmp_path, serve):
    import http.client
    import select
    import socket
    server = serve(server_store(tmp_path))
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
        sock.sendall(b"POST /v1/grep HTTP/1.1\r\nHost: localhost\r\nContent-Length: 50\r\n\r\n")
        for _ in range(10):
            try:
                sock.sendall(b" ")
            except (BrokenPipeError, ConnectionResetError):
                break  # The deadline response may already be waiting.
            if select.select([sock], [], [], 2)[0]:
                break
        else:
            raise AssertionError("No deadline after 20 seconds")
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == 408


def test_mid_batch_disk_full_and_retry(tmp_path, env, monkeypatch, capsys):
    import errno
    from docrag_ingest import cli, ingest, store

    cfg = write_cfg(tmp_path, md=tmp_path / "md")
    paths = [tmp_path / f"{i}.md" for i in range(3)]
    for path in paths:
        path.write_bytes(b"sample")
    args = ["--config", str(cfg / "docrag.toml"), "add", *map(str, paths),
            "--vendor", "v", "--tool", "t", "--version", "1"]
    real = ingest.ingest_path

    def fail(md, raw, rel, *args, **kwargs):
        if rel == "1.md":
            raise OSError(errno.ENOSPC, "No space left on device", str(raw))
        return real(md, raw, rel, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ingest, "ingest_path", fail)
        assert cli.main(args) == 1
    out, error = capsys.readouterr()
    assert "Published 1 of 3 files" in error and "Rerunning the same command skips" in error
    assert f"The disk holding {tmp_path / 'raw'} is full" in error and "1.md" in error
    assert len(json.loads(out)["results"]) == len(store.load_all_manifests(tmp_path / "md")) == 1
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["status"] == "already_ingested"


def test_batch_conversion_failure_reports_progress(tmp_path, env, monkeypatch, capsys):
    import errno
    from docrag_ingest import cli, ingest

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left", "conversion-output")

    monkeypatch.setattr(ingest, "convert_document", fail)
    cfg = write_cfg(tmp_path, md=tmp_path / "md")
    first, second = tmp_path / "first.txt", tmp_path / "second.pdf"
    first.write_bytes(b"ok")
    second.write_bytes(b"sample")
    args = ["--config", str(cfg / "docrag.toml"), "add", str(first), str(second),
            "--vendor", "v", "--tool", "t", "--version", "1"]
    assert cli.main(args) == 1
    error = capsys.readouterr().err
    assert "The disk holding conversion-output is full." in error
    assert "second.pdf" in error and "Published 1 of 2 files" in error


def test_remote_multiple_files_report_progress(tmp_path, env, serve):
    server = serve(server_store(tmp_path, allow_upload=True))
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    a.write_bytes(b"new")
    b.write_bytes(b"old")
    assert docrag(args(b), client, env).returncode == 0
    b.write_bytes(b"changed")
    result = docrag(args(a, b), client, env)
    assert result.returncode == 3 and "Published 1 of 2 files" in result.stderr


def test_http_rejections_have_no_empty_results(tmp_path, env, serve):
    srv = serve(server_store(tmp_path, allow_upload=True, extra="max_upload_mb=1"))
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True)
    path = client / "test.md"
    path.write_bytes(b"x" * (1024**2 + 1))
    large = docrag(args(path), client, env)
    assert large.returncode == 1 and large.stderr and not large.stdout
    path.write_text("small")
    unknown = docrag([*args(path), "--category", "unknown"], client, env)
    assert unknown.returncode == 1 and "Unknown category" in unknown.stderr and not unknown.stdout
    assert "server operator" in unknown.stderr
    assert "Upload too large" in large.stderr and "max_upload_mb" in large.stderr
    assert "outcome unknown" not in large.stderr
    missing = serve(server_store(tmp_path / "missing", allow_upload=True, ingest_command=["no-such-docrag-writer"]))
    write_cfg(client, url=missing.url, allow_upload=True)
    path.write_bytes(b"x" * (4 << 20))
    result = docrag(args(path), client, env)
    assert result.returncode == 1 and "not installed on this server" in result.stderr
    assert "outcome unknown" not in result.stderr


def test_interactive_folder_batches_and_prompts_only_for_conflicts(tmp_path, env):
    import os
    import subprocess
    import pytest
    from conftest import RUST
    pty = pytest.importorskip("pty")
    src = make_files(tmp_path)
    wrapper = tmp_path / "writer.py"
    wrapper.write_text("from docrag_ingest.cli import main\n"
                       "with open('calls', 'a') as log: log.write('add\\n')\n"
                       "raise SystemExit(main())\n")
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, ingest_command=[sys.executable, str(wrapper)])
    for i, answer in enumerate((b"", b"n\n", b"y\n"), 1):
        master, slave = pty.openpty()
        try:
            os.write(master, answer)
            r = subprocess.run([RUST, *args(src)], stdin=slave, capture_output=True, env=env, cwd=cfg, timeout=15)
        finally:
            os.close(master)
            os.close(slave)
        assert r.returncode == (3 if answer == b"n\n" else 0), r.stderr
        assert r.stderr.count(b"[y/N]") == bool(answer)
        assert (cfg / "calls").read_text().splitlines() == ["add"] * i
        (src / "sub/b.txt").write_text("changed")
    assert "changed" in docrag(["grep", "changed"], cfg, env).stdout


def test_handoff_dash_values(tmp_path, env):
    cfg = write_cfg(tmp_path, allow_upload=True, extra='categories=["-docs"]')
    (cfg / "x.md").write_text("dash")
    result = docrag(["ingest", "x.md", "--md=-md", "--raw=-raw", "--archive=-archive", "--name=-file.md", "--vendor=-v",
                     "--tool=-tool", "--version=-version", "--category=-docs"], cfg, env)
    assert result.returncode == 0, result.stderr
    assert next((cfg / "-raw/-docs/-v/-tool").rglob("-file.md")).read_text() == "dash"


def test_archive_upload_checks_store_inodes(tmp_path, env, serve):
    import zipfile

    wrapper = tmp_path / "writer.py"
    wrapper.write_text("""from docrag_ingest import cli
from types import SimpleNamespace
cli.shutil.disk_usage = lambda path: SimpleNamespace(free=1 << 30)
cli.os.statvfs = lambda path: SimpleNamespace(f_files=1000, f_favail=80 if path.name == 'md' else 1000)
raise SystemExit(cli.main())
""")
    cfg = server_store(tmp_path, allow_upload=True, ingest_command=[sys.executable, str(wrapper)],
                       extra="max_archive_files=40")
    archive = tmp_path / "empty.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for i in range(36):
            z.writestr(f"{i}.md", b"")
    result = docrag(args(archive), cfg, env)
    assert result.returncode == 1 and "free inodes" in result.stderr
    server = serve(cfg)
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    result = docrag(args(archive), client, env)
    assert result.returncode == 1 and "free inodes" in result.stderr
    assert not list((cfg / "store").rglob("*.md.zst"))


def test_conversion_stdout_is_private_even_on_partial_failure(tmp_path, env):
    wrapper = tmp_path / "noisy.py"
    wrapper.write_text("""import os, sys, logging
from docrag_ingest import cli, ingest
logger = logging.getLogger('table')
logger.addHandler(logging.StreamHandler(sys.stdout))
def convert(src, *args, **kwargs):
    logger.warning("table warning")
    print("printed noise")
    os.write(1, b"native noise\\n")
    if src.name == "bad.pdf":
        raise ValueError("broken table")
    return "Weather stations", "fake"
ingest.convert_document = convert
raise SystemExit(cli.main())
""")
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, ingest_command=[sys.executable, str(wrapper)])
    for name in ("table.pdf", "second.pdf", "bad.pdf"):
        (tmp_path / name).write_bytes(b"fake")
    for paths, code in [(("table.pdf",), 0), (("second.pdf", "bad.pdf"), 1)]:
        result = docrag(args(*paths), cfg, env)
        assert result.returncode == code, result.stderr
        row, = json.loads(result.stdout)["results"]
        assert row["path"].endswith(paths[0].replace(".pdf", ".md.zst"))
        assert all(noise in result.stderr for noise in ("table warning", "printed noise", "native noise"))
        assert "Weather stations" in docrag(["read", row["path"]], cfg, env).stdout


def test_failed_writer_retains_progress_when_stdout_is_incomplete(tmp_path, env):
    wrapper = tmp_path / "failed.py"
    wrapper.write_text("""import json, sys, os
assert os.environ['DOCRAG_REPORT_PROGRESS'] == '1'
print("docrag-ingest result:", json.dumps(dict(status="ingested", path="a.md", raw_sha256="a"*64)), file=sys.stderr)
print('{"results":[')
sys.exit(1)
""")
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, ingest_command=[sys.executable, str(wrapper)])
    result = docrag(args(wrapper), cfg, env)
    assert result.returncode == 1 and json.loads(result.stdout)["results"][0]["path"] == "a.md"
    assert "docrag-ingest result:" not in result.stderr


def test_missing_ingest_file_guidance(tmp_path, env):
    from conftest import ingest

    for url in (None, "http://127.0.0.1:1"):
        cfg = write_cfg(tmp_path, md=None if url else tmp_path / "md", url=url, allow_upload=True)
        for flags in ([], ["--name", "x.md"]):
            command = [*args("missing.md"), *flags]
            result = docrag(command, cfg, env)
            assert result.returncode == 1 and "Check the" in result.stderr
            if not url:
                result = ingest(["add", *command[1:]], cfg, env)
                assert result.returncode == 1 and "Check the" in result.stderr


def test_upload_handoff_refuses_swapped_roots(tmp_path, env, serve):
    wrapper = tmp_path / "swap.py"
    wrapper.write_text("""
import os
from pathlib import Path
from docrag_ingest import cli
root = Path("store")
assert os.environ["DOCRAG_EXPECTED_STORE_ID"] == (root / "md/.docrag-owner").read_text().split()[1]
root.rename("offline")
root.mkdir()
raise SystemExit(cli.main())
""")
    server = serve(server_store(tmp_path, allow_upload=True, ingest_command=[sys.executable, str(wrapper)]))
    code, body = server.post("/v1/ingest", upload("a.md", b"hello"))
    assert code == 500 and "mount" in body["error"]
    live = tmp_path / "server/store"
    assert not list(live.iterdir())
    empty_store(live / "md")
    assert server.get("/v1/health")[0] == 503


def test_tar_link_warnings_through_handoff(tmp_path, env):
    import tarfile

    bundle = tmp_path / "links.tar.gz"
    with tarfile.open(bundle, "w:gz") as tar:
        for name, kind in (("symbol.md", tarfile.SYMTYPE), ("hard.md", tarfile.LNKTYPE)):
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = "missing.md"
            tar.addfile(info)
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    result = docrag(args(bundle), cfg, env)
    assert result.returncode == 0, result.stderr
    row, = json.loads(result.stdout)["results"]
    assert row == {"status": "skipped", "warnings": [
        "Skipped symbolic link symbol.md in links.tar.gz.",
        "Skipped hard link hard.md in links.tar.gz.",
    ]}
    assert not (tmp_path / "md").exists()


def test_ingest_without_config(tmp_path, env):
    for flags in ([], ["--md", "md", "--raw", "raw", "--archive", "archive"]):
        result = docrag([*args(tmp_path / "file.md"), *flags], tmp_path, env)
        assert result.returncode == 1 and "Create docrag.toml" in result.stderr
        assert all(key in result.stderr for key in ("allow_upload = true", "[paths]", "md_dir", "raw_dir", "archive_dir"))


def test_legacy_server_requires_ownership_before_upload(tmp_path, env, serve):
    from conftest import add
    root = tmp_path / "store"
    original = tmp_path / "manual.md"
    original.write_text("legacy")
    assert add(root, [original], tmp_path, env).returncode == 0
    for path in ("md", "raw", "archive"):
        (root / path / ".docrag-owner").unlink()
    (root / "md/.docrag-format").unlink()
    cfg = write_cfg(tmp_path, md=root / "md", allow_upload=True)
    srv = serve(cfg)
    assert not srv.get("/v1/health")[1]["ingest"]
    assert "legacy" in docrag(["grep", "legacy"], write_cfg(tmp_path / "client", url=srv.url), env).stdout
    code, body = srv.post("/v1/ingest", upload("new.md", b"new"))
    assert code == 403 and "docrag-ingest add" in body["error"] and "restart" in body["error"]
    assert not (root / "md/.docrag-owner").exists()
    assert add(root, [original], tmp_path, env).returncode == 0
    assert srv.post("/v1/ingest", upload("new.md", b"new"))[0] == 403
    assert serve(cfg).post("/v1/ingest", upload("new.md", b"new"))[0] == 200


def test_markdown_http_images(tmp_path, env, serve):
    from conftest import png_bytes
    srv = serve(server_store(tmp_path, allow_upload=True))
    client = write_cfg(tmp_path / "client", url=srv.url, allow_upload=True, ingest_command=None)
    src = tmp_path / "folder"
    (src / "figures").mkdir(parents=True)
    doc = src / "note.md"
    doc.write_text("![circuit](figures/board.png)")
    (src / "figures/board.png").write_bytes(png_bytes())
    single = docrag(args(doc), client, env)
    assert single.returncode == 0 and "Missing image" in single.stdout
    packed = docrag(args(src, version="2"), client, env)
    assert packed.returncode == 0 and "Missing image" not in packed.stdout
    assert "note_assets/fig_001.png" in docrag(["grep", "circuit"], client, env).stdout
    assert docrag(["image", "docs/acme/widget/v2/note_assets/fig_001.png"], client, env).returncode == 0


def test_port_zero_reports_the_bound_port(tmp_path: Path, env: dict) -> None:
    import subprocess
    import urllib.request

    from conftest import RUST

    md = tmp_path / "store/md"
    md.mkdir(parents=True)
    empty_store(md)
    work = write_cfg(tmp_path / "work", md=md)
    proc = subprocess.Popen([str(RUST), "serve", "--port", "0"], cwd=work, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    try:
        line = proc.stdout.readline()
        port = int(line.rsplit(":", 1)[1])
        assert port > 0, line
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=10) as r:
            assert json.loads(r.read())["ok"] is True
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_onnx_runtime_telemetry_is_off(tmp_path, env):
    """ONNX Runtime reports usage to Microsoft unless ORT_DISABLE_TELEMETRY is set: both programs set it (the writer
    also inherits it from docrag) and keep an operator's own value."""
    import subprocess

    writer = tmp_path / "writer.py"
    writer.write_text("import json, os, sys\n"
                      "open(sys.argv[0] + '.seen', 'w').write(os.environ.get('ORT_DISABLE_TELEMETRY', 'unset'))\n"
                      "print(json.dumps({'results': []}))\n")
    empty_store(tmp_path / "md")
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, ingest_command=[sys.executable, "-S", str(writer)])
    clean = {k: v for k, v in env.items() if k != "ORT_DISABLE_TELEMETRY"}
    for given, expected in ((None, "1"), ("0", "0")):
        run_env = clean if given is None else dict(clean, ORT_DISABLE_TELEMETRY=given)
        docrag(args(make_files(tmp_path / str(given))), cfg, run_env)
        assert (tmp_path / "writer.py.seen").read_text() == expected
    script = "import os, docrag_ingest; print(os.environ['ORT_DISABLE_TELEMETRY'])"
    assert subprocess.check_output([sys.executable, "-c", script], env=clean, text=True).strip() == "1"


def test_remote_folder_with_repetitive_log(tmp_path, env, serve):
    """A folder that compresses past the writer's 1000:1 bomb guard (a repetitive log) ingests remotely as it does
    locally: the client sends it stored."""
    folder = tmp_path / "logs"
    folder.mkdir()
    (folder / "run.txt").write_text("2026-12-14 tick OK\n" * 120_000 + "LASTLINE\n")  # about 2.3 MB
    (folder / "notes.md").write_text("# Notes\nshort\n")
    empty_store(tmp_path / "md")
    server = serve(write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True))
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    result = docrag(args(folder), client, env)
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)["results"]) == 2
    assert "LASTLINE" in docrag(["grep", "LASTLINE"], client, env).stdout


@pytest.mark.skipif(os.name != "nt", reason="PATHEXT lookup is Windows only")
def test_a_writer_named_with_its_extension_is_found_on_path(tmp_path: Path, env: dict, serve) -> None:
    bin_dir = tmp_path / "writer-bin"
    bin_dir.mkdir()
    (bin_dir / "fakewriter.exe").write_bytes(b"MZ")
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    srv = serve(server_store(tmp_path / "s", allow_upload=True, ingest_command=["fakewriter.exe"]))
    assert srv.get("/v1/health")[1]["ingest"] is True
