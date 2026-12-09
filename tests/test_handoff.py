"""`docrag ingest` hands files to docrag-ingest: on this machine (standalone) or on the server (server mode)."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

from conftest import INGEST, docrag, write_cfg


def make_files(work: Path) -> Path:
    src = work / "in"
    (src / "sub").mkdir(parents=True)
    (src / "a.md").write_text("# Alpha\nVcc 3.3 V\n", encoding="utf-8")
    (src / "sub" / "b.txt").write_text("beta line\n", encoding="utf-8")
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
    raw = list((tmp_path / "server/store/raw/acme/widget").glob("v1.0-*/sub/b.txt"))
    assert len(raw) == 1 and raw[0].read_bytes() == b"beta line\n"
    # The server refreshed its search index (search = true), so search now works through it.
    assert srv.get("/v1/health")[1]["search"] is True
    assert "a.md.zst:1-2 # Alpha" in docrag(["search", "Vcc alpha"], client, env).stdout
    (src / "a.md").write_text("# Alpha\nchanged\n", encoding="utf-8")
    conflict = docrag(args(src / "a.md"), client, env)
    assert conflict.returncode == 3 and "pass --replace" in conflict.stderr
    assert docrag([*args(src / "a.md"), "--replace"], client, env).returncode == 0
    assert "changed" in docrag(["read", "docs/acme/widget/v1.0/a.md.zst"], client, env).stdout


def test_server_ingest_rejections(tmp_path: Path, env: dict, serve) -> None:
    (tmp_path / "ro/server/store/md").mkdir(parents=True)  # a read-only server needs an existing store
    ro = serve(server_store(tmp_path / "ro"))
    assert ro.post("/v1/ingest", upload("a.md", b"# A\n"))[0] == 403
    no_pipeline = serve(server_store(tmp_path / "np", allow_upload=True, ingest_command=[str(tmp_path / "nope")]))
    assert no_pipeline.get("/v1/health")[1]["ingest"] is False
    assert no_pipeline.post("/v1/ingest", upload("a.md", b"# A\n"))[0] == 503
    srv = serve(server_store(tmp_path / "ok", allow_upload=True))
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
    r = __import__("subprocess").run([*INGEST, "index", "--md", str(tmp_path / "server/store/md")], env=env,
                                     capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert srv.get("/v1/health")[1]["search"] is False  # an index on disk is not enough: search = false
    assert srv.post("/v1/search", {"query": "alpha"})[0] == 404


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
    assert srv.post("/v1/ingest", upload("big.txt", big))[0] == 413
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
