"""The Rust syncs (`docrag writer-sync-onedrive`, `writer-sync-sharepoint`, `writer-import-github`) against the
Python ones: same store rows, same state files, and either program continues what the other started.

Microsoft Graph and the sign-in service are a fake on 127.0.0.1 (DOCRAG_GRAPH_URL, DOCRAG_LOGIN_URL); Git fixtures
are temporary repositories. No network, no user config."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import RUST, docrag, ingest, write_cfg
from docrag_ingest import sharepoint, store

SECRETS = ("private1", "private2", "private3", "secret1", "secret2", "secret3")


class FakeGraph:
    """Graph and the Entra sign-in service. Two files in a folder, each with two revisions (newest first)."""

    def __init__(self):
        self.files = {"i1": ("a.md", "Shared Documents/Specs"), "i2": ("b.md", "Shared Documents/Specs/sub")}
        self.versions = ["2.0", "1.0"]
        self.fail_on = None
        self.single = None  # bytes: share one file without history instead of the folder
        self.revoked = False
        self.pathless = False
        self.requests = []
        self.grants = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server = server
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def env(self, env):
        return dict(env, DOCRAG_GRAPH_URL=self.base + "/graph", DOCRAG_LOGIN_URL=self.base + "/login")

    def _handler(self):
        graph = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body, kind="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                if self.path.endswith("/devicecode"):
                    return self.reply(200, {"device_code": "device", "message": "sign in", "interval": 0})
                grant = form["grant_type"][0]
                graph.grants.append(grant)
                if grant.endswith("device_code"):
                    return self.reply(200, {"refresh_token": "private1", "access_token": "secret1"})
                if graph.revoked:
                    return self.reply(400, {"error": "invalid_grant", "error_description": "private2"})
                n = int(form["refresh_token"][0].removeprefix("private")) + 1
                self.reply(200, {"refresh_token": f"private{n}", "access_token": f"secret{n}"})

            def do_GET(self):
                graph.requests.append((self.path, self.headers.get("Authorization")))
                path = urllib.parse.urlsplit(self.path).path.removeprefix("/graph")
                if path.startswith("/shares/"):
                    if graph.single is not None:
                        return self.reply(200, {"id": "id", "name": "doc.md", "parentReference": {"driveId": "d"}})
                    return self.reply(200, {"id": "root", "name": "Specs", "folder": {},
                                            "parentReference": {"driveId": "d", "path": "/drives/d/root:/Shared Documents"}})
                if path == "/drives/d/items/f-sub":  # a folder looked up by ID (pathless delta references)
                    return self.reply(200, {"id": "f-sub", "name": "sub", "parentReference": {"driveId": "d", "id": "root"}})
                if path.endswith("/delta"):
                    def parent(p):
                        if not graph.pathless:
                            return {"path": f"/drives/d/root:/{p}"}
                        return {"driveId": "d", "id": "f-sub" if p.endswith("/sub") else "root"}
                    return self.reply(200, {"value": [
                        {"id": i, "name": n, "file": {}, "webUrl": f"https://sp/{n}",
                         "parentReference": parent(p)} for i, (n, p) in graph.files.items()],
                        "@odata.deltaLink": graph.base + "/graph/drives/d/items/root/delta?token=NEXT"})
                if path.endswith("/versions"):
                    return self.reply(200, {"value": [] if graph.single is not None else [{"id": v} for v in graph.versions]})
                if path.endswith("/content"):
                    item = path.split("/items/")[1].split("/")[0]
                    if graph.single is not None:
                        return self.reply(200, graph.single, "application/octet-stream")
                    ver = path.split("/versions/")[1].split("/")[0]
                    if graph.fail_on == f"{item}@{ver}":
                        return self.reply(503, {"error": "down"})
                    return self.reply(200, f"# {item} {ver}\n".encode(), "text/markdown")
                self.reply(404, {"error": path})

        return Handler

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def graph():
    g = FakeGraph()
    yield g
    g.close()


def rust(args, cwd, env):
    return subprocess.run([str(RUST), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
                          stdin=subprocess.DEVNULL)


def setup_store(tmp_path, env):
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md")
    return cfg, ["--vendor", "acme", "--tool", "board"]


def sp(cfg, env, graph, *extra):
    r = rust(["writer-sync-sharepoint", "https://sp/Specs", "--tenant-id", "t", "--client-id", "c",
              "--vendor", "acme", "--tool", "board", *extra], cfg, graph.env(env))
    assert not any(s in r.stdout + r.stderr for s in SECRETS), r.stderr
    return r


def python_pull(tmp_path, graph, monkeypatch, **kw):
    monkeypatch.setattr(sharepoint, "GRAPH", graph.base + "/graph")
    return sharepoint.pull_from_sharepoint("https://sp/Specs", token="secret1", md_root=tmp_path / "md",
                                           raw_root=tmp_path / "raw", category="docs", vendor="acme", tool="board", **kw)


def test_rust_sharepoint_backfill_reservations_tokens_and_delta(tmp_path, env, graph, monkeypatch):
    cfg, _ = setup_store(tmp_path, env)
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    assert sorted(row["path"] for row in report["ingested"]) == [
        "docs/acme/board/v1.0/a.md.zst", "docs/acme/board/v1.0/sub/b.md.zst",
        "docs/acme/board/v2.0/a.md.zst", "docs/acme/board/v2.0/sub/b.md.zst"]
    md = tmp_path / "md"
    rows = store.load_all_manifests(md)
    assert rows["docs/acme/board/v2.0/a.md.zst"].is_latest and not rows["docs/acme/board/v1.0/a.md.zst"].is_latest
    assert rows["docs/acme/board/v2.0/a.md.zst"].source_url == "https://sp/a.md"
    # The same files Python keeps: reservations, checkpoint under Python's scope key, the private refresh token.
    assert store.graph_owners(md) == {"docs\tacme\tboard\ta.md": ["d", "i1"], "docs\tacme\tboard\tsub/b.md": ["d", "i2"]}
    scope = json.dumps(["https://sp/Specs", str(md.resolve()), "docs", "acme", "board", True])
    assert json.loads((md / ".sharepoint_delta.json").read_text()) == {scope: graph.base + "/graph/drives/d/items/root/delta?token=NEXT"}
    cache = md / f".sharepoint_tokens-{store.sha256_hex(json.dumps(['t', 'c']).encode())}"
    assert cache.read_text() == "private1"
    if os.name != "nt":
        assert cache.stat().st_mode & 0o777 == 0o600
    assert {auth for _, auth in graph.requests} == {"Bearer secret1"}

    # Python continues from Rust's checkpoint: it asks for the saved delta link and finds everything published.
    graph.requests.clear()
    again = python_pull(tmp_path, graph, monkeypatch)
    assert any(p.endswith("delta?token=NEXT") for p, _ in graph.requests)
    assert not again["ingested"] and again["already_ingested"] == 4 and not again["errors"]

    # Rust refreshes with the stored token and rotates it; an expired grant asks for a new sign-in.
    graph.requests.clear()
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["already_ingested"] == 4
    assert graph.grants[-1] == "refresh_token" and cache.read_text() == "private2"
    assert any(p.endswith("delta?token=NEXT") for p, _ in graph.requests)
    graph.revoked = True
    r = sp(cfg, env, graph)
    assert r.returncode == 1 and "sign in again" in r.stderr


def test_python_checkpoint_is_continued_by_rust(tmp_path, env, graph, monkeypatch):
    cfg, _ = setup_store(tmp_path, env)
    first = python_pull(tmp_path, graph, monkeypatch)
    assert len(first["ingested"]) == 4
    graph.requests.clear()
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    assert any(p.endswith("delta?token=NEXT") for p, _ in graph.requests)
    report = json.loads(r.stdout)
    assert not report["ingested"] and report["already_ingested"] == 4


def test_rust_sharepoint_failure_keeps_old_checkpoint(tmp_path, env, graph):
    cfg, _ = setup_store(tmp_path, env)
    graph.fail_on = "i2@2.0"
    r = sp(cfg, env, graph)
    assert r.returncode == 1 and "Sync incomplete" in r.stderr
    report = json.loads(r.stdout)
    assert len(report["ingested"]) == 3 and "sub/b.md 2.0" in report["errors"][0]
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()  # the next run starts over
    graph.fail_on = None
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["already_ingested"] == 3
    assert (tmp_path / "md/.sharepoint_delta.json").is_file()


@pytest.mark.parametrize("backfill", [True, False])
def test_rust_sharepoint_without_history(tmp_path, env, graph, backfill):
    cfg, _ = setup_store(tmp_path, env)
    flags = [] if backfill else ["--no-backfill"]
    for i, data in enumerate((b"a", b"a", b"b", b"a")):
        graph.single = data
        r = sp(cfg, env, graph, *flags)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        assert out["already_ingested"] == int(i == 1) and not out["conflicts"]
    rows = store.load_all_manifests(tmp_path / "md")
    assert len(rows) == 3
    assert [r.raw_sha256 for r in rows.values() if r.is_latest] == [store.sha256_hex(b"a")]


def onedrive(cfg, env, folder, *extra):
    return rust(["writer-sync-onedrive", str(folder), "--vendor", "acme", "--tool", "pmic", *extra], cfg, env)


def test_rust_onedrive_sync_and_python_continues(tmp_path, env):
    cfg, _ = setup_store(tmp_path, env)
    sync = tmp_path / "OneDrive"
    (sync / "specs").mkdir(parents=True)
    (sync / "specs" / "pmic_v2.1.md").write_text("# PMIC\nfsw 2 MHz\n", encoding="utf-8")
    (sync / "fresh.md").write_text("# Fresh\n", encoding="utf-8")
    (sync / "online_only.md").write_bytes(b"")  # a OneDrive placeholder that was never downloaded
    (sync / "notes.exe").write_bytes(b"MZ")
    (sync / "plain doc.md").write_text("# Plain\n", encoding="utf-8")
    old = time.time() - 3600
    for name in ("specs/pmic_v2.1.md", "plain doc.md"):
        os.utime(sync / name, (old, old))
    r = onedrive(cfg, env, sync)
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout)
    assert sorted(row["path"] for row in res["ingested"]) == sorted([
        f"docs/acme/pmic/{sharepoint.version_label('plain doc.md', old)}/plain doc.md.zst",
        "docs/acme/pmic/v2.1/specs/pmic_v2.1.md.zst"])
    assert res["waiting"] == ["fresh.md"] and res["placeholders"] == ["online_only.md"]
    rows = store.load_all_manifests(tmp_path / "md")
    assert {m.source_url for m in rows.values()} == {(sync / n).resolve().as_uri() for n in ("specs/pmic_v2.1.md", "plain doc.md")}
    again = onedrive(cfg, env, sync)
    assert json.loads(again.stdout)["unchanged"] == 2
    # Python sees the same rows as unchanged: the same source addresses and names.
    py = sharepoint.sync_onedrive_folder(sync, md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs",
                                         vendor="acme", tool="pmic")
    assert py["unchanged"] == 2 and not py["ingested"]
    # A broken copy is repaired with the same version.
    path = tmp_path / "md" / "docs/acme/pmic/v2.1/specs/pmic_v2.1.md.zst"
    path.write_bytes(b"broken")
    repair = json.loads(onedrive(cfg, env, sync).stdout)
    assert [row["path"] for row in repair["ingested"]] == ["docs/acme/pmic/v2.1/specs/pmic_v2.1.md.zst"]
    assert store.read_text_maybe_zst(path).startswith("# PMIC")
    # A changed file without a version in its name gets a new time version; a same-minute change a suffix.
    (sync / "plain doc.md").write_text("# Plain 2\n", encoding="utf-8")
    os.utime(sync / "plain doc.md", (old, old))
    changed = json.loads(onedrive(cfg, env, sync).stdout)
    assert [row["version"] for row in changed["ingested"]] == [sharepoint.version_label("plain doc.md", old) + "-2"]


def test_python_onedrive_is_continued_by_rust(tmp_path, env):
    cfg, _ = setup_store(tmp_path, env)
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "a.md").write_bytes(b"source")
    py = sharepoint.sync_onedrive_folder(sync, md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs",
                                         vendor="acme", tool="pmic", debounce_minutes=0)
    assert len(py["ingested"]) == 1
    r = onedrive(cfg, env, sync, "--debounce-minutes", "0")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["unchanged"] == 1


def test_rust_onedrive_errors(tmp_path, env):
    cfg, _ = setup_store(tmp_path, env)
    r = onedrive(cfg, env, tmp_path / "missing")
    assert r.returncode == 1 and "Check the synced folder" in r.stderr
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "bad_assets").mkdir()
    (sync / "bad_assets/c.md").write_text("in a reserved folder")
    (sync / "ok.md").write_text("fine")
    r = onedrive(cfg, env, sync, "--debounce-minutes", "0")
    assert r.returncode == 1 and "Sync incomplete" in r.stderr
    report = json.loads(r.stdout)
    assert report["errors"] and all(e.startswith("bad_assets/c.md: ") for e in report["errors"])
    assert [Path(row["path"]).name for row in report["ingested"]] == ["ok.md.zst"]


def git_fixture(tmp_path, env, script):
    remote = tmp_path / "host/org/manual.git"
    remote.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main"], cwd=remote, env=clean, check=True)
    subprocess.run(["git", "-c", "core.protectNTFS=false", "-c", "core.ignorecase=false", "fast-import", "--quiet"],
                   cwd=remote, env=clean, check=True, input=script.encode())
    return remote, lambda *a: subprocess.check_output(["git", *a], cwd=remote, env=clean).decode().strip()


GIT_HISTORY = """commit refs/heads/main
mark :1
committer Fixture <test@example.invalid> 1000000000 +0000
data 3
one
M 100644 inline docs/a.md
data 5
hello
M 100644 inline docs/v2: notes.md
data 3
bad
M 100644 inline docs/x.bin
data 3
bin
M 100644 inline docs/Guide.md
data 6
upper
M 100644 inline docs/guide.md
data 6
lower
M 100644 inline other/extra.txt
data 5
extra
M 100644 inline root.md
data 4
root

reset refs/tags/2.0
from :1

commit refs/heads/main
committer Fixture <test@example.invalid> 1000000001 +0000
data 3
two
from :1
D docs/a.md
M 100644 inline docs/b.md
data 5
world

done
"""


def test_rust_github_import_matches_python(tmp_path, env):
    remote, git = git_fixture(tmp_path, env, GIT_HISTORY)
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md",
                    extra=f'github_base_url="{remote.parents[1].as_uri()}"\ngithub_token_env="TEST_GIT_SECRET"')
    secret = "never-store-this-token"
    env = dict(env, TEST_GIT_SECRET=secret)
    args = ["--from-github", "org/manual", "--vendor", "v", "--tool", "t"]

    def run(*extra, python=False, code=0):
        proc = ingest(["add", *args, *extra], cfg, env) if python else rust(["writer-import-github", *args, *extra], cfg, env)
        assert secret not in proc.stdout + proc.stderr
        assert proc.returncode == code, proc.stderr
        return json.loads(proc.stdout)["results"], proc.stderr

    tagged = ["--path", "docs", "--ref", "2.0", "--version", "ignored"]
    rows, _ = run(*tagged)
    assert sorted(r["path"] for r in rows) == ["docs/v/t/v2.0/docs/Guide.md.zst", "docs/v/t/v2.0/docs/a.md.zst"]
    text = str(rows[0]["warnings"])
    assert "Skipped 2" in text and "non-portable" in text
    assert "Skipped GitHub entry docs/guide.md because its name clashes with docs/Guide.md." in text
    # Python sees Rust's import as done, and the other way round.
    assert {r["status"] for r in run(*tagged, python=True)[0]} == {"already_ingested"}
    rows, _ = run("--path", "docs", "--path", "other", python=True)
    assert len(rows) == 3 and "Removed upstream: docs/a.md" in str(rows)
    assert {r["status"] for r in run("--path", "docs", "--path", "other")[0]} == {"already_ingested"}
    sha = git("rev-parse", "HEAD")
    stat = json.loads(docrag(["stat", f"docs/v/t/v{sha[:7]}/docs/b.md.zst"], cfg, env).stdout)[0]
    assert stat["source_version"] == sha and stat["source_url"].endswith(f"/org/manual/blob/{sha}/docs/b.md")
    assert len(run("--ref", sha, "--version", "3")[0]) == 4
    _, err = run("--ref", "missing", code=1)
    assert "Git fetch failed" in err
    settings = cfg / "docrag.toml"
    settings.write_text("max_archive_files=1\n" + settings.read_text())
    _, err = run(code=1)
    assert "Narrow --path" in err
    assert not any(secret.encode() in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())


def test_rust_github_images_and_replace(tmp_path, env):
    from conftest import png_bytes
    from PIL import Image

    repo = tmp_path / "host/org/manual"
    repo.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                        *args], cwd=repo, env=clean)

    git("init", "-q", "-b", "main")
    (repo / ".gitattributes").write_bytes(b"*.md text eol=crlf\n")
    (repo / "a.md").write_bytes(b"![plot](plot.png)\n")
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md", extra=f'github_base_url="{repo.parents[1].as_uri()}"')
    for red in (10, 50):
        (repo / "plot.png").write_bytes(png_bytes(red))
        git("add", ".")
        git("commit", "-qm", str(red))
        args = ["writer-import-github", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
        if red == 50:  # a changed image never silently rewrites a published figure
            refused = rust(args, cfg, env)
            assert refused.returncode == 3 and "published figure fig_001.png" in refused.stderr, refused.stderr
            args.append("--replace")
        proc = rust(args, cfg, env)
        assert proc.returncode == 0, proc.stderr
        row, = json.loads(proc.stdout)["results"]
        assert (tmp_path / row["raw_path"]).read_bytes() == git("show", "HEAD:a.md")
        with Image.open(next((tmp_path / "md").rglob("fig_001.png"))) as image:
            assert image.getpixel((0, 0))[0] == red


def test_rust_github_import_reports_a_failed_index_refresh(tmp_path, env):
    """As Python's add: the documents stay stored and the refresh failure is a warning on the folder's last row."""
    repo = tmp_path / "host/org/manual"
    repo.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))

    def commit(name: str):
        (repo / name).write_text(f"# {name}\nflow text\n")
        for args in (["add", "."], ["commit", "-qm", name]):
            subprocess.check_call(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                                  cwd=repo, env=clean)

    subprocess.check_call(["git", "init", "-q", "-b", "main"], cwd=repo, env=clean)
    commit("a.md")
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md", search=True,
                    extra=f'github_base_url="{repo.parents[1].as_uri()}"\nwriter = "rust"\nindexer = "rust"')
    args = ["writer-import-github", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
    proc = rust(args, cfg, env)
    assert proc.returncode == 0 and "warning" not in proc.stdout, proc.stdout + proc.stderr
    index = tmp_path / "md/docs/v/t/v1/.docrag-index"
    assert index.is_dir()
    for f in index.iterdir():
        f.unlink()
    index.rmdir()
    index.write_text("not a folder")
    commit("b.md")
    proc = rust(args, cfg, env)
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)["results"]
    assert [r["status"] for r in rows] == ["already_ingested", "ingested"]
    assert rows[-1]["warning"].startswith("Document stored. Run docrag-ingest index to refresh search.")
    assert "is not a folder" in rows[-1]["warning"]


def stopping_docmill(tmp_path, env) -> dict:
    """The publish tests' fake docmill: a document reading `signal SIGTERM` sends it to the writer, then hangs."""
    import sys

    from test_writer_publish_rust import FAKE

    program = tmp_path / "fake-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + FAKE)
    program.chmod(0o700)
    return dict(env, DOCRAG_DOCMILL=str(program))


def stopped_cleanly(env, root: Path) -> bool:
    """docmill was killed, and no stage, journal or temporary checkout was left behind."""
    pid = int((Path(env["TMPDIR"]) / "docmill.pid").read_text())
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        pass
    leftovers = [p for pat in (".ingest-stage.*", ".stage-*", ".pending.json") for p in root.rglob(pat)]
    return not leftovers and not list(Path(env["TMPDIR"]).glob("docrag-*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery")
def test_a_signal_stops_the_rust_syncs(tmp_path, env):
    """SIGTERM stops a Rust sync or GitHub import at its next file as it stops an add: docmill is killed, a
    publication that began finishes, temporary folders are removed, and a rerun adds the rest."""
    env = stopping_docmill(tmp_path, env)
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md", extra='writer = "rust"\nconverter = "docmill"')
    sync = tmp_path / "OneDrive"
    sync.mkdir()
    old = time.time() - 3600
    for name, text in (("a.md", "# A\n"), ("b.html", "signal SIGTERM\n"), ("c.md", "# C\n")):
        (sync / name).write_text(text)
        os.utime(sync / name, (old, old))
    r = onedrive(cfg, env, sync)
    assert r.returncode == 1 and r.stdout == "", r.stdout + r.stderr
    assert "Add interrupted. Rerun the command to skip published files." in r.stderr.splitlines(), r.stderr
    assert stopped_cleanly(env, tmp_path / "md")
    (sync / "b.html").write_text("B\n")
    os.utime(sync / "b.html", (old, old))
    assert onedrive(cfg, env, sync).returncode == 0

    repo = tmp_path / "host/org/manual"
    repo.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))
    for name, text in (("a.md", "# A\n"), ("b.html", "signal SIGTERM\n"), ("c.md", "# C\n")):
        (repo / name).write_text(text)
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "x"]):
        subprocess.check_call(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                              cwd=repo, env=clean)
    settings = cfg / "docrag.toml"
    settings.write_text(f'github_base_url="{repo.parents[1].as_uri()}"\n' + settings.read_text())
    args = ["--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
    for command in (["writer-import-github"], ["writer-add"]):
        (Path(env["TMPDIR"]) / "docmill.pid").unlink()
        r = rust([*command, *args], cfg, env)
        assert r.returncode == 1, r.stdout + r.stderr
        message = [line for line in r.stderr.splitlines() if line.startswith("Add interrupted. Published ")]
        assert message and message[0].endswith(" of 3 files. Rerunning the same command skips files already in the "
                                               "store."), r.stderr
        assert stopped_cleanly(env, tmp_path / "md")
        assert all(row["status"] in ("ingested", "already_ingested") for row in json.loads(r.stdout)["results"])


def test_rust_github_limits_before_download(tmp_path, env):
    files = "".join(f"M 100644 inline docs/{i}.md\ndata 6\nfile{i}\n" for i in range(5))
    big = "x" * (2 << 20)
    remote, _ = git_fixture(tmp_path, env, "commit refs/heads/main\ncommitter F <f@example.invalid> 1000000000 +0000\n"
                            "data 3\none\n" + files + f"M 100644 inline big/huge.md\ndata {len(big)}\n{big}\n\ndone\n")
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md",
                    extra=f'github_base_url="{remote.parents[1].as_uri()}"\nmax_upload_mb=1')
    proc = rust(["writer-import-github", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--path", "big"], cfg, env)
    assert proc.returncode == 1 and "exceeds size limits" in proc.stderr
    assert not list((tmp_path / "md").rglob("*.md.zst"))


def test_rust_sharepoint_pathless_delta_resolves_parents_once(tmp_path, env, graph):
    cfg, _ = setup_store(tmp_path, env)
    graph.pathless = True
    graph.files["i3"] = ("c.md", "Shared Documents/Specs/sub")
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    paths = sorted(row["path"] for row in json.loads(r.stdout)["ingested"] if "/v2.0/" in row["path"])
    assert paths == ["docs/acme/board/v2.0/a.md.zst", "docs/acme/board/v2.0/sub/b.md.zst", "docs/acme/board/v2.0/sub/c.md.zst"]
    assert sum(p.endswith("/items/f-sub") for p, _ in graph.requests) == 1


def test_rust_sync_waits_for_the_python_writer_lock(tmp_path, env):
    """The syncs take `md/.ingest.lock` through the Rust writer's lock: the same file and OS lock as Python's."""
    cfg, _ = setup_store(tmp_path, env)
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "a.md").write_bytes(b"# A\n")
    py = sharepoint.sync_onedrive_folder(sync, md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs",
                                         vendor="acme", tool="pmic", debounce_minutes=0)
    assert len(py["ingested"]) == 1
    with store.Lock(tmp_path / "md" / ".ingest.lock"):
        run = subprocess.Popen([str(RUST), "writer-sync-onedrive", str(sync), "--vendor", "acme", "--tool", "pmic",
                                "--debounce-minutes", "0"], cwd=cfg, env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
        time.sleep(1.5)
        assert run.poll() is None, run.communicate()
    out, err = run.communicate(timeout=120)
    assert run.returncode == 0 and json.loads(out)["unchanged"] == 1, err
    with store.Lock(tmp_path / "md" / ".ingest.lock", wait_s=0):
        pass


def test_rust_writer_syncs_match_the_python_writer(tmp_path, env, graph):
    """writer = "rust": the syncs publish in process (ingest_command is `false`, so any hand-off to docrag-ingest
    fails) and leave the store the Python writer leaves, byte for byte, for OneDrive, SharePoint and GitHub."""
    from test_writer_publish_rust import tree

    remote, _ = git_fixture(tmp_path, env, GIT_HISTORY)
    base = f'github_base_url="{remote.parents[1].as_uri()}"'
    roots = {w: tmp_path / w for w in ("py", "rs")}
    for root in roots.values():
        root.mkdir()  # init never creates a store's parent folder
    cfgs = {"py": write_cfg(tmp_path / "cfg-py", md=roots["py"] / "md", extra=base),
            "rs": write_cfg(tmp_path / "cfg-rs", md=roots["rs"] / "md", ingest_command=["false"],
                            extra=base + '\nwriter = "rust"')}
    sync = tmp_path / "OneDrive"
    (sync / "specs").mkdir(parents=True)
    (sync / "specs" / "pmic_v2.1.md").write_text("# PMIC\nfsw 2 MHz\n", encoding="utf-8")
    (sync / "plain doc.txt").write_text("plain\n", encoding="utf-8")
    old = time.time() - 3600
    for name in ("specs/pmic_v2.1.md", "plain doc.txt"):
        os.utime(sync / name, (old, old))
    github = ["--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--path", "docs", "--ref", "2.0"]

    def outputs(w):
        cfg = cfgs[w]
        got = [onedrive(cfg, env, sync), sp(cfg, env, graph)]
        got.append(rust(["writer-import-github", *github], cfg, env))
        # `docrag writer-add --from-github` (what `docrag ingest --from-github` runs with writer = "rust") too.
        got.append(rust(["writer-add" if w == "rs" else "writer-import-github", *github, "--version", "again"], cfg, env))
        for r in got:
            assert r.returncode == 0, r.stderr
        return [r.stdout.replace(str(roots[w]), "STORE") for r in got]

    assert outputs("py") == outputs("rs")
    trees = []
    for root in roots.values():
        # The store path as JSON writes it, and twice escaped: the SharePoint delta key is a JSON list kept as a
        # JSON string, so a Windows path's backslashes are doubled once more there.
        quoted = json.dumps(str(root))[1:-1]
        forms = [json.dumps(quoted)[1:-1].encode(), quoted.encode()]

        def masked(data: bytes, forms=forms) -> bytes:
            for form in forms:
                data = data.replace(form, b"STORE")
            return data

        trees.append({k: ("lock owner" if k.endswith(".lock") else
                          masked(v[0]) if isinstance(v[0], bytes) else v[0], v[1])
                      for k, v in tree(root).items()})
    assert trees[0].keys() == trees[1].keys()
    for key in trees[0]:
        assert trees[0][key] == trees[1][key], key
    assert any(k.endswith(".sharepoint_items.json") for k in trees[0])
    assert any("/docs/v/t/v2.0/" in k for k in trees[0])
