"""docrag's syncs (`docrag onedrive`, `docrag sharepoint`, `docrag add --from-github`): store rows, state files,
checkpoints and reports, and the store docrag 0.4's Python writer left for the same sources (a golden).

Microsoft Graph and the sign-in service are a fake on 127.0.0.1 (DOCRAG_GRAPH_URL, DOCRAG_LOGIN_URL); Git fixtures
are temporary repositories. No network, no user config."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import RUST, docrag, py_ingest, write_cfg
from core_helpers import Lock, manifests, text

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
        self.serves_current = False  # as docrag 0.4 believed: /versions/{newest}/content works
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
                    # Microsoft documents that the current version's content is served at the item only.
                    ver = path.split("/versions/")[1].split("/")[0] if "/versions/" in path else graph.versions[0]
                    if "/versions/" in path and ver == graph.versions[0] and not graph.serves_current:
                        return self.reply(400, {"error": "You cannot get the content of the current version."})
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
    r = rust(["sharepoint", "https://sp/Specs", "--tenant-id", "t", "--client-id", "c",
              "--vendor", "acme", "--tool", "board", *extra], cfg, graph.env(env))
    assert not any(s in r.stdout + r.stderr for s in SECRETS), r.stderr
    return r


def version_label(mtime: float) -> str:
    """The version of a synced file without one in its name: its modified time, UTC, to the minute."""
    return dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc).strftime("v%Y%m%d-%H%M")


def graph_owners(md):
    return json.loads((md / ".sharepoint_items.json").read_bytes())


def test_sharepoint_backfill_reservations_tokens_and_delta(tmp_path, env, graph):
    cfg, _ = setup_store(tmp_path, env)
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    assert sorted(row["path"] for row in report["ingested"]) == [
        "docs/acme/board/v1.0/a.md.zst", "docs/acme/board/v1.0/sub/b.md.zst",
        "docs/acme/board/v2.0/a.md.zst", "docs/acme/board/v2.0/sub/b.md.zst"]
    md = tmp_path / "md"
    rows = manifests(md)
    assert rows["docs/acme/board/v2.0/a.md.zst"]["is_latest"] == "true"
    assert rows["docs/acme/board/v1.0/a.md.zst"]["is_latest"] == "false"
    assert rows["docs/acme/board/v2.0/a.md.zst"]["source_url"] == "https://sp/a.md"
    # The files docrag 0.4 kept: reservations, checkpoint under its scope key, the private refresh token.
    assert graph_owners(md) == {"docs\tacme\tboard\ta.md": ["d", "i1"], "docs\tacme\tboard\tsub/b.md": ["d", "i2"]}
    scope = json.dumps(["https://sp/Specs", str(md.resolve()), "docs", "acme", "board", True])
    assert json.loads((md / ".sharepoint_delta.json").read_text()) == {scope: graph.base + "/graph/drives/d/items/root/delta?token=NEXT"}
    cache = md / f".sharepoint_tokens-{hashlib.sha256(json.dumps(['t', 'c']).encode()).hexdigest()}"
    assert cache.read_text() == "private1"
    if os.name != "nt":
        assert cache.stat().st_mode & 0o777 == 0o600
    assert {auth for _, auth in graph.requests} == {"Bearer secret1"}

    # The next run asks for the saved delta link, refreshes with the stored token and rotates it, and finds
    # everything published; an expired grant asks for a new sign-in.
    graph.requests.clear()
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["already_ingested"] == 4
    assert graph.grants[-1] == "refresh_token" and cache.read_text() == "private2"
    assert any(p.endswith("delta?token=NEXT") for p, _ in graph.requests)
    graph.revoked = True
    r = sp(cfg, env, graph)
    assert r.returncode == 1 and "sign in again" in r.stderr


def test_sharepoint_failure_keeps_old_checkpoint(tmp_path, env, graph):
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
def test_sharepoint_without_history(tmp_path, env, graph, backfill):
    cfg, _ = setup_store(tmp_path, env)
    flags = [] if backfill else ["--no-backfill"]
    for i, data in enumerate((b"a", b"a", b"b", b"a")):
        graph.single = data
        r = sp(cfg, env, graph, *flags)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        assert out["already_ingested"] == int(i == 1) and not out["conflicts"]
    rows = manifests(tmp_path / "md")
    assert len(rows) == 3
    assert [r["raw_sha256"] for r in rows.values() if r["is_latest"] == "true"] == [hashlib.sha256(b"a").hexdigest()]


def onedrive(cfg, env, folder, *extra):
    return rust(["onedrive", str(folder), "--vendor", "acme", "--tool", "pmic", *extra], cfg, env)


def test_onedrive_sync(tmp_path, env):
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
        f"docs/acme/pmic/{version_label(old)}/plain doc.md.zst",
        "docs/acme/pmic/v2.1/specs/pmic_v2.1.md.zst"])
    assert res["waiting"] == ["fresh.md"] and res["placeholders"] == ["online_only.md"]
    rows = manifests(tmp_path / "md")
    assert {m["source_url"] for m in rows.values()} == {(sync / n).resolve().as_uri() for n in ("specs/pmic_v2.1.md", "plain doc.md")}
    again = onedrive(cfg, env, sync)
    assert json.loads(again.stdout)["unchanged"] == 2
    # A broken copy is repaired with the same version.
    path = tmp_path / "md" / "docs/acme/pmic/v2.1/specs/pmic_v2.1.md.zst"
    path.write_bytes(b"broken")
    repair = json.loads(onedrive(cfg, env, sync).stdout)
    assert [row["path"] for row in repair["ingested"]] == ["docs/acme/pmic/v2.1/specs/pmic_v2.1.md.zst"]
    assert text(tmp_path / "md", "docs/acme/pmic/v2.1/specs/pmic_v2.1.md.zst").startswith("# PMIC")
    # A changed file without a version in its name gets a new time version; a same-minute change a suffix.
    (sync / "plain doc.md").write_text("# Plain 2\n", encoding="utf-8")
    os.utime(sync / "plain doc.md", (old, old))
    changed = json.loads(onedrive(cfg, env, sync).stdout)
    assert [row["version"] for row in changed["ingested"]] == [version_label(old) + "-2"]


def test_onedrive_errors(tmp_path, env):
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


def test_github_import(tmp_path, env):
    remote, git = git_fixture(tmp_path, env, GIT_HISTORY)
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md",
                    extra=f'github_base_url="{remote.parents[1].as_uri()}"\ngithub_token_env="TEST_GIT_SECRET"')
    secret = "never-store-this-token"
    env = dict(env, TEST_GIT_SECRET=secret)
    args = ["--from-github", "org/manual", "--vendor", "v", "--tool", "t"]

    def run(*extra, code=0):
        proc = rust(["add", *args, *extra], cfg, env)
        assert secret not in proc.stdout + proc.stderr
        assert proc.returncode == code, proc.stderr
        return json.loads(proc.stdout)["results"], proc.stderr

    tagged = ["--path", "docs", "--ref", "2.0", "--version", "ignored"]
    rows, _ = run(*tagged)
    assert sorted(r["path"] for r in rows) == ["docs/v/t/v2.0/docs/Guide.md.zst", "docs/v/t/v2.0/docs/a.md.zst"]
    text = str(rows[0]["warnings"])
    assert "Skipped 2" in text and "non-portable" in text
    assert "Skipped GitHub entry docs/guide.md because its name clashes with docs/Guide.md." in text
    # A rerun finds the import done; the default branch adds what changed and names what is gone upstream.
    assert {r["status"] for r in run(*tagged)[0]} == {"already_ingested"}
    rows, _ = run("--path", "docs", "--path", "other")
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


def test_github_images_and_replace(tmp_path, env):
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
        args = ["add", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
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


def test_github_import_reports_a_failed_index_refresh(tmp_path, env):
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
                    extra=f'github_base_url="{repo.parents[1].as_uri()}"')
    args = ["add", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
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
    assert rows[-1]["warning"].startswith("Document stored. Run docrag index to refresh search.")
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
def test_a_signal_stops_the_syncs(tmp_path, env):
    """SIGTERM stops a sync or GitHub import at its next file as it stops an add: docmill is killed, a
    publication that began finishes, temporary folders are removed, and a rerun adds the rest."""
    env = stopping_docmill(tmp_path, env)
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md")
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
    (Path(env["TMPDIR"]) / "docmill.pid").unlink()
    r = rust(["add", *args], cfg, env)
    assert r.returncode == 1, r.stdout + r.stderr
    message = [line for line in r.stderr.splitlines() if line.startswith("Add interrupted. Published ")]
    assert message and message[0].endswith(" of 3 files. Rerunning the same command skips files already in the "
                                           "store."), r.stderr
    assert stopped_cleanly(env, tmp_path / "md")
    assert all(row["status"] in ("ingested", "already_ingested") for row in json.loads(r.stdout)["results"])


def test_github_limits_before_download(tmp_path, env):
    files = "".join(f"M 100644 inline docs/{i}.md\ndata 6\nfile{i}\n" for i in range(5))
    big = "x" * (2 << 20)
    remote, _ = git_fixture(tmp_path, env, "commit refs/heads/main\ncommitter F <f@example.invalid> 1000000000 +0000\n"
                            "data 3\none\n" + files + f"M 100644 inline big/huge.md\ndata {len(big)}\n{big}\n\ndone\n")
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md",
                    extra=f'github_base_url="{remote.parents[1].as_uri()}"\nmax_upload_mb=1')
    proc = rust(["add", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--path", "big"], cfg, env)
    assert proc.returncode == 1 and "exceeds size limits" in proc.stderr
    assert not list((tmp_path / "md").rglob("*.md.zst"))


def test_sharepoint_pathless_delta_resolves_parents_once(tmp_path, env, graph):
    cfg, _ = setup_store(tmp_path, env)
    graph.pathless = True
    graph.files["i3"] = ("c.md", "Shared Documents/Specs/sub")
    r = sp(cfg, env, graph)
    assert r.returncode == 0, r.stderr
    paths = sorted(row["path"] for row in json.loads(r.stdout)["ingested"] if "/v2.0/" in row["path"])
    assert paths == ["docs/acme/board/v2.0/a.md.zst", "docs/acme/board/v2.0/sub/b.md.zst", "docs/acme/board/v2.0/sub/c.md.zst"]
    assert sum(p.endswith("/items/f-sub") for p, _ in graph.requests) == 1


def test_a_sync_waits_for_the_writer_lock(tmp_path, env):
    """The syncs take `md/.ingest.lock` with the OS lock every writer takes, so they wait for another writer."""
    cfg, _ = setup_store(tmp_path, env)
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "a.md").write_bytes(b"# A\n")
    first = onedrive(cfg, env, sync, "--debounce-minutes", "0")
    assert first.returncode == 0 and len(json.loads(first.stdout)["ingested"]) == 1, first.stderr
    with Lock(tmp_path / "md" / ".ingest.lock"):
        run = subprocess.Popen([str(RUST), "onedrive", str(sync), "--vendor", "acme", "--tool", "pmic",
                                "--debounce-minutes", "0"], cwd=cfg, env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
        time.sleep(1.5)
        assert run.poll() is None, run.communicate()
    out, err = run.communicate(timeout=120)
    assert run.returncode == 0 and json.loads(out)["unchanged"] == 1, err
    with Lock(tmp_path / "md" / ".ingest.lock", wait_s=0):
        pass


def test_syncs_match_the_python_writer(tmp_path, env, graph, golden):
    """The syncs leave the store docrag 0.4's Python writer left, byte for byte, with its reports, for OneDrive,
    SharePoint and GitHub (a golden). Only docrag's sign-in token cache is left out: the Python writer is given a
    token here, as the fake sign-in service cannot be named to it."""
    from test_writer_publish_rust import tree

    remote, _ = git_fixture(tmp_path, env, GIT_HISTORY)
    base = f'github_base_url="{remote.parents[1].as_uri()}"'
    sync = tmp_path / "OneDrive"
    (sync / "specs").mkdir(parents=True)
    (sync / "specs" / "pmic_v2.1.md").write_text("# PMIC\nfsw 2 MHz\n", encoding="utf-8")
    (sync / "plain doc.txt").write_text("plain\n", encoding="utf-8")
    old = 1_700_000_000
    for name in ("specs/pmic_v2.1.md", "plain doc.txt"):
        os.utime(sync / name, (old, old))
    github = ["--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--path", "docs", "--ref", "2.0"]

    def masked(data, root):
        """Run-specific text: the store path (as JSON writes it, and twice escaped: the SharePoint delta key is a
        JSON list kept as a JSON string), the fake Graph's port and the source folders' addresses."""
        quoted = json.dumps(str(root))[1:-1]
        for old_text, new_text in ((json.dumps(quoted)[1:-1], "STORE"), (quoted, "STORE"), (graph.base, "GRAPH"),
                                   (remote.parents[1].as_uri(), "GITHUB"), (sync.resolve().as_uri(), "ONEDRIVE")):
            data = data.replace(old_text.encode(), new_text.encode()) if isinstance(data, bytes) else \
                data.replace(old_text, new_text)
        return data

    def store(root):
        return {k: ("lock owner" if k.endswith(".lock") else masked(v[0], root) if isinstance(v[0], bytes) else v[0],
                    v[1]) for k, v in tree(root).items() if not k.startswith("md/.sharepoint_tokens")}

    def rust_side():
        root = tmp_path / "rs"
        root.mkdir()  # init never creates a store's parent folder
        cfg = write_cfg(tmp_path / "cfg-rs", md=root / "md", extra=base)
        got = [onedrive(cfg, env, sync), sp(cfg, env, graph), rust(["add", *github], cfg, env),
               rust(["add", *github, "--version", "again"], cfg, env)]
        for r in got:
            assert r.returncode == 0, r.stderr
        return {"outputs": [masked(r.stdout, root) for r in got], "store": store(root)}

    def python_side():
        from docrag_ingest import sharepoint
        from docrag_ingest import store as py_store

        root = tmp_path / "py"
        root.mkdir()
        cfg = write_cfg(tmp_path / "cfg-py", md=root / "md", extra=base)
        outputs = [py_ingest(["onedrive", str(sync), "--vendor", "acme", "--tool", "pmic"], cfg, env).stdout]
        real = sharepoint.GRAPH
        sharepoint.GRAPH = graph.base + "/graph"
        graph.serves_current = True  # 0.4 asked for every version by its ID
        try:
            with py_store.archive_directory(root / "archive"):
                result = sharepoint.pull_from_sharepoint(
                    "https://sp/Specs", token="secret1", md_root=root / "md", raw_root=root / "raw", category="docs",
                    vendor="acme", tool="board")
        finally:
            sharepoint.GRAPH = real
        outputs.append(json.dumps(result, indent=2, sort_keys=True) + "\n")  # as docrag-ingest printed it
        outputs += [py_ingest(["add", *github], cfg, env).stdout,
                    py_ingest(["add", *github, "--version", "again"], cfg, env).stdout]
        return {"outputs": [masked(o, root) for o in outputs], "store": store(root)}

    def portable(value):
        """On Windows file modes are not POSIX ones: compare the contents."""
        if os.name != "nt":
            return value
        return {"outputs": value["outputs"], "store": {k: v[0] for k, v in value["store"].items()}}

    got = rust_side()
    golden.check(got, python_side, normalize=portable)
    assert any(k.endswith(".sharepoint_items.json") for k in got["store"])
    assert any("/docs/v/t/v2.0/" in k for k in got["store"])


def test_sharepoint_refuses_only_the_item_whose_name_is_not_unicode(tmp_path, env, graph, golden):
    """A Graph item named with a lone surrogate (`\\udcff` in the JSON, which has no UTF-8 form): docrag 0.4
    refused that item alone and synced the others, keeping the checkpoint. docrag answers the same, store and
    report (a golden)."""
    from test_writer_publish_rust import tree

    graph.files = {"i1": ("bad\udcff.md", "Shared Documents/Specs"), "i2": ("ok.md", "Shared Documents/Specs")}
    graph.versions = ["1.0"]

    def store(root):
        quoted = json.dumps(json.dumps(str(root))[1:-1])[1:-1]
        return {k: ("lock owner" if k.endswith(".lock") else v[0].replace(quoted.encode(), b"STORE")
                    if isinstance(v[0], bytes) else v[0], v[1])
                for k, v in tree(root).items() if not k.startswith("md/.sharepoint_tokens")}

    def masked(text):
        return text.replace(graph.base, "GRAPH")

    root = tmp_path / "rs"
    root.mkdir()
    r = sp(write_cfg(tmp_path / "cfg-rs", md=root / "md"), env, graph)
    got = {"code": r.returncode, "output": masked(r.stdout), "store": store(root)}

    def python_side():
        from docrag_ingest import sharepoint
        from docrag_ingest import store as py_store

        root = tmp_path / "py"
        root.mkdir()
        real = sharepoint.GRAPH
        sharepoint.GRAPH = graph.base + "/graph"
        graph.serves_current = True  # 0.4 asked for every version by its ID
        try:
            with py_store.archive_directory(root / "archive"):
                result = sharepoint.pull_from_sharepoint(
                    "https://sp/Specs", token="secret1", md_root=root / "md", raw_root=root / "raw", category="docs",
                    vendor="acme", tool="board")
        finally:
            sharepoint.GRAPH = real
        # as docrag-ingest printed it, and its exit code for a result with errors
        return {"code": 1 if result["errors"] or result["conflicts"] else 0,
                "output": masked(json.dumps(result, indent=2, sort_keys=True) + "\n"), "store": store(root)}

    def portable(value):
        """On Windows file modes are not POSIX ones: compare the contents."""
        if os.name != "nt":
            return value
        return {**value, "store": {k: v[0] for k, v in value["store"].items()}}

    golden.check(got, python_side, normalize=portable)
    assert got["code"] == 1 and any(k.endswith("/ok.md.zst") for k in got["store"]), got
