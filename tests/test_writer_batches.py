"""How `docrag add` deals with several files at once and with older versions, where docrag 0.5.1 departs from 0.4:
one refused document no longer keeps the others out, a corrected old version doesn't become the latest, and a large
version folder isn't listed or looked through again for every document."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import conftest
import pytest
from conftest import RUST, docrag, write_cfg
from handoff_helpers import fake_docmill, runs


def add(store, files, cwd, env, *, version="1", extra=None):
    return conftest.add(store, files, cwd, env, vendor="v", tool="t", version=version, extra=extra)


def write(folder: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    return folder


def rows(store: Path) -> dict[str, list[str]]:
    """The manifest rows of a store's v/t tool: version/name -> columns."""
    out = {}
    for manifest in store.glob("md/docs/v/t/*/manifest.tsv"):
        for line in manifest.read_text().splitlines()[1:]:
            cols = line.split("\t")
            out[cols[0].split("/", 3)[3].removesuffix(".zst")] = cols
    return out


def latest(store: Path) -> dict[str, bool]:
    return {name: cols[7] == "true" for name, cols in rows(store).items()}


def added(run) -> list[str]:
    return [row["path"].split("/", 4)[4].removesuffix(".zst") for row in json.loads(run.stdout)["results"]]


def errors(run) -> list[str]:
    return [line.removeprefix("docrag error: ") for line in run.stderr.splitlines() if line.startswith("docrag error: ")]


def test_replacing_a_version_keeps_its_latest_flag(tmp_path, env):
    source = tmp_path / "a.md"

    def put(text, version, *extra):
        source.write_text(text)
        r = add(tmp_path, [source], tmp_path, env, version=version, extra=list(extra))
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)["results"][0]["is_latest"]

    assert put("token one", "1") and put("token two", "2")
    assert not put("token one, corrected", "1", "--replace")
    assert latest(tmp_path) == {"v1/a.md": False, "v2/a.md": True}
    found = docrag(["grep", "token", "--md", str(tmp_path / "md")], tmp_path, env).stdout
    assert "token two" in found and "corrected" not in found
    assert put("token two, corrected", "2", "--replace")  # the latest version stays the latest
    assert latest(tmp_path) == {"v1/a.md": False, "v2/a.md": True}
    assert not put("token two again", "2", "--replace", "--not-latest")  # unless the add says otherwise
    assert latest(tmp_path) == {"v1/a.md": False, "v2/a.md": False}


@pytest.mark.skipif(os.name == "nt", reason="Windows can't hold a file named `3: note.md`")
def test_a_refused_document_does_not_keep_the_others_out(tmp_path, env):
    log = fake_docmill(tmp_path / "docmill", env)
    docs = write(tmp_path / "docs", {"1.md": "one", "2.html": "bad\n", "3: note.md": "three", "4.md": "four", "5.html": "five\n",
                                     "sub/~$6.docx": "lock", "sub/7.md": "seven"})
    assert add(tmp_path, [write(tmp_path / "old", {"4.md": "older"}) / "4.md"], tmp_path, env).returncode == 0
    r = add(tmp_path, [docs], tmp_path, env)
    assert r.returncode == 1 and added(r) == ["1.md", "5.md", "sub/7.md"], r.stderr
    said = errors(r)
    assert len(said) == 3, r.stderr
    assert said[0] == "Could not finish 2.html. Cannot convert 2.html. Check the document and retry. docmill exited with status 1. " \
                      "broken document."
    assert said[1] == "Could not finish 3: note.md. invalid file name: 3: note.md. Use a portable relative path."
    assert said[2].startswith("Could not finish 4.md. v1 of 4.md already exists") and said[2].endswith(
        " Published 3 of 6 files. Rerunning the same command skips files already in the store.")
    assert set(rows(tmp_path)) == {"v1/1.md", "v1/4.md", "v1/5.md", "v1/sub/7.md"}
    assert not [run for run in runs(log) if "~$" in json.dumps(run)]  # Office's lock file is no document
    # `docrag ingest` passes every sentence on.
    cfg = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    r = docrag(["ingest", str(docs), "--vendor", "v", "--tool", "t", "--version", "1"], cfg, env)
    assert r.returncode == 1 and all(f"Could not finish {name}." in r.stderr for name in ("2.html", "3: note.md", "4.md"))
    # Once fixed, the same command finishes the import.
    (docs / "2.html").write_text("two\n")
    (docs / "3: note.md").rename(docs / "3 note.md")
    r = add(tmp_path, [docs], tmp_path, env, extra=["--replace"])
    assert r.returncode == 0 and len(rows(tmp_path)) == 6, r.stderr


def test_only_conflicts_exit_3_and_the_rest_is_added(tmp_path, env):
    assert add(tmp_path, [write(tmp_path / "old", {"a.md": "old a", "c.md": "old c"})], tmp_path, env).returncode == 0
    new = write(tmp_path / "new", {"a.md": "new a", "b.md": "new b", "c.md": "new c", "d.md": "new d"})
    r = add(tmp_path, [new], tmp_path, env)
    assert r.returncode == 3 and added(r) == ["b.md", "d.md"]
    assert [e.split(". ")[0] for e in errors(r)] == ["Could not finish a.md", "Could not finish c.md"]


def test_an_uploaded_archive_reports_every_refused_member(tmp_path, env, serve):
    fake_docmill(tmp_path / "docmill", env)
    store = write_cfg(tmp_path / "server", md=tmp_path / "server/md", allow_upload=True)
    conftest.empty_store(tmp_path / "server/md", env)
    server = serve(store)
    client = write_cfg(tmp_path / "client", url=server.url, allow_upload=True)
    with zipfile.ZipFile(tmp_path / "docs.zip", "w") as z:
        for name, text in {"a.md": "a", "b.html": "bad\n", "c.html": "bad\n", "d.md": "d", "~$e.docx": "lock"}.items():
            z.writestr(name, text)
    r = docrag(["ingest", str(tmp_path / "docs.zip"), "--vendor", "v", "--tool", "t", "--version", "1"], client, env)
    assert r.returncode == 1 and added(r) == ["a.md", "d.md"], r.stderr
    assert "Could not finish b.html." in r.stderr and "Could not finish c.html." in r.stderr
    assert "Published 2 of 4 files." in r.stderr


@pytest.mark.parametrize("setup", ["no docmill", "no models"])
def test_a_setup_failure_stops_at_once(tmp_path, env, setup):
    log = tmp_path / "runs.log"
    if setup == "no docmill":
        env["DOCRAG_DOCMILL"] = str(tmp_path / "nowhere" / "docmill")
        reason = "Install docmill on PATH"
    else:
        # docmill's own sentence.
        fake = tmp_path / "docmill.py"
        fake.write_text(f"#!{sys.executable}\nimport sys\nopen({str(log)!r}, 'a').write('run\\n')\n"
                        "sys.exit(\"heron.onnx is missing. Put docmill's Docling models in docling-models beside docmill, or "
                        "set DOCMILL_DOCLING_MODELS to their folder.\")\n")
        fake.chmod(0o700)
        if os.name == "nt":
            (tmp_path / "docmill.cmd").write_text(f'@"{sys.executable}" "{fake}" %*')
            fake = tmp_path / "docmill.cmd"
        env["DOCRAG_DOCMILL"] = str(fake)
        reason = "DOCMILL_DOCLING_MODELS"
    docs = write(tmp_path / "docs", {"a.md": "a", **{f"b{i}.html": "x\n" for i in range(20)}})
    r = add(tmp_path, [docs], tmp_path, env)
    assert r.returncode == 1 and added(r) == ["a.md"]
    said, = errors(r)
    assert "b0.html" in said and reason in said and "Published 1 of 21 files" in said
    assert not log.exists() or log.read_text() == "run\n"


@pytest.mark.skipif(os.name == "nt", reason="holds the lock with flock and sends POSIX signals")
def test_a_signal_ends_the_wait_for_another_writer(tmp_path, env):
    import fcntl

    source = tmp_path / "a.md"
    source.write_text("a")
    assert add(tmp_path, [source], tmp_path, env).returncode == 0
    with open(tmp_path / "md/.ingest.lock", "r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        p = subprocess.Popen([RUST, "add", str(source), "--md", str(tmp_path / "md"), "--raw", str(tmp_path / "raw"), "--archive",
                              str(tmp_path / "archive"), "--vendor", "v", "--tool", "t", "--version", "2"],
                             cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                p.wait(2)  # waiting for the lock
            start = time.monotonic()
            p.send_signal(signal.SIGINT)
            _, err = p.communicate(timeout=60)
        finally:
            p.kill()
    assert p.returncode == 1 and "Add interrupted." in err and time.monotonic() - start < 20
    assert set(rows(tmp_path)) == {"v1/a.md"}


@pytest.mark.skipif(not shutil.which("strace"), reason="counts system calls with strace")
def test_an_add_does_not_go_through_the_version_folder_per_document(tmp_path, env):
    """On a share every stat and every listing is a round trip: 0.5.0 made one stat per stored document on every add,
    and listed the whole version folder about four times for each new document of a batch."""
    docs = write(tmp_path / "docs", {f"d{i}.md": f"# {i}" for i in range(60)})
    assert add(tmp_path, [docs], tmp_path, env).returncode == 0

    def trace(*paths):
        log = tmp_path / "strace.log"
        args = ["add", *map(str, paths), "--md", str(tmp_path / "md"), "--raw", str(tmp_path / "raw"), "--archive",
                str(tmp_path / "archive"), "--vendor", "v", "--tool", "t", "--version", "1", "--no-index"]
        r = subprocess.run(["strace", "-f", "-o", log, "-e", "trace=%file", RUST, *args], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=120)
        if r.returncode:
            pytest.skip(f"strace can't trace here: {r.stderr[-200:]}")
        calls = log.read_text().splitlines()
        folder = re.escape(str(tmp_path / "md/docs/v/t/v1"))
        return (sum(bool(re.search(folder + r"/d\d+\.md", c)) for c in calls),
                sum(bool(re.search("open.*\"" + folder + "\".*O_DIRECTORY", c)) for c in calls))

    one = write(tmp_path / "one", {"new.md": "new"})
    touched, _ = trace(one / "new.md")
    assert touched == 0
    few, many = (write(tmp_path / f"{n}", {f"{n}-{i}.md": f"{i}" for i in range(n)}) for n in (5, 40))
    listings = [trace(folder)[1] for folder in (few, many)]
    assert listings[1] <= listings[0] + 2, listings
