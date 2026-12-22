"""docrag's writer commands (`docrag add`, `init`, `clean-stages`, `index`, `onedrive`) take docrag 0.4's
`docrag-ingest` arguments and give its stdout, exit codes and sentences (recorded in tests/goldens/). Also the add's
publication in groups (one journal per up to 500 documents, as store.PublicationBatch) and docmill as the only
converter."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

from conftest import docrag, py_ingest, write_cfg
from test_writer_publish_rust import ARGS, FAKE, same_stores, setup, tree, write  # noqa: F401 (fixture)


def roots(store: Path) -> list[str]:
    return ["--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive")]


def run(tmp_path, env, writer, args, cwd=None):
    """One writer command on that writer's own store: docrag (rs), or docrag-ingest (py, while recording)."""
    full = [*args, *roots(tmp_path / writer)]
    return (py_ingest if writer == "py" else docrag)(full, cwd or tmp_path, env)


def masked(tmp_path, text, w):
    for path in (str((tmp_path / w).resolve()), str(tmp_path / w)):
        # JSON escapes the backslashes of a Windows path.
        text = text.replace(json.dumps(path)[1:-1], "STORE").replace(path, "STORE")
    return text


def portable(value):
    """On Windows the store path in an answer is STORE\\md: compare it with forward slashes."""
    return json.loads(json.dumps(value).replace("\\\\\\\\", "/").replace("\\\\", "/")) if os.name == "nt" else value


def same(tmp_path, env, golden, args, code=0):
    """Run one command with docrag; it must answer (exit code and stdout) as docrag-ingest did. Returns stdout."""
    def answer(w):
        r = run(tmp_path, env, w, args)
        assert r.returncode == code, r.stderr
        return {"code": r.returncode, "stdout": masked(tmp_path, r.stdout, w)}

    got = answer("rs")
    golden.check(got, lambda: answer("py"), normalize=portable)
    return got["stdout"]


def test_writer_commands_answer_as_docrag_ingest(setup, golden):
    tmp_path, env = setup
    for w in ("py", "rs"):
        (tmp_path / w).mkdir()
    out = same(tmp_path, env, golden, ["init"])
    assert json.loads(out) == {"store": os.path.join("STORE", "md")} and out.startswith('{\n  "store"')
    assert same(tmp_path, env, golden, ["init"]) == out  # an existing store is confirmed
    docs = write(tmp_path / "docs", {"a.html": "A\ntext\n", "b.txt": "# B\n", "c.md": "# C\n"})
    same(tmp_path, env, golden, ["add", str(docs), *ARGS, "--version", "1", "--no-index"])
    same(tmp_path, env, golden, ["add", str(docs), *ARGS, "--version", "1", "--name", "x.txt"], code=1)
    same_stores(tmp_path, golden)
    out = same(tmp_path, env, golden, ["index"])
    assert json.loads(out) == {"indexed": ["docs/acme/widget/v1"], "up_to_date": 0}
    assert json.loads(same(tmp_path, env, golden, ["index"])) == {"indexed": [], "up_to_date": 1}
    # An abandoned stage (a writer killed mid-conversion) goes, with the empty folders around it.
    for w in ("py", "rs") if golden.recording else ("rs",):
        (tmp_path / w / "md/docs/acme/widget/v1" / (".ingest-stage." + "0" * 32)).mkdir()
        (tmp_path / w / "md/docs/acme/gone/v9").mkdir(parents=True)
    assert json.loads(same(tmp_path, env, golden, ["clean-stages"]))["removed"] >= 3
    # Failures: the same sentence after the same prefix.
    nowhere = roots(tmp_path / "nowhere")
    for args in (["index", *nowhere], ["clean-stages", *nowhere]):
        rs = docrag(args, tmp_path, env)
        assert rs.returncode == 1 and rs.stderr.startswith("docrag error: "), rs.stderr

        def python(args=args):
            py = py_ingest(args, tmp_path, env)
            assert py.returncode == 1
            return py.stderr

        if args[0] == "index":
            golden.check(rs.stderr, python, normalize=portable)


def test_onedrive_answers_as_docrag_ingest(setup, golden):
    """`docrag onedrive` publishes what `docrag-ingest onedrive` published, with its report."""
    tmp_path, env = setup
    sync = write(tmp_path / "sync", {"spec.html": "Spec\nbody\n", "notes.txt": "# N\n"})
    for w in ("py", "rs"):
        (tmp_path / w).mkdir()
    for f in sync.iterdir():
        os.utime(f, (1_700_000_000, 1_700_000_000))
    out = same(tmp_path, env, golden, ["onedrive", str(sync), *ARGS, "--source-url-base", "https://sp/x", "--no-index"])
    assert [r["status"] for r in json.loads(out)["ingested"]] == ["ingested", "ingested"]
    same_stores(tmp_path, golden)
    r = docrag(["onedrive", str(tmp_path / "missing"), *ARGS, *roots(tmp_path / "rs")], tmp_path, env)
    assert r.returncode == 1 and r.stderr.startswith("docrag error: OneDrive folder not found"), r.stderr


LOGGING = r'''
import os, sys
from pathlib import Path
manifest = Path(os.environ["WATCH"])
with open(os.environ["LOG"], "a") as log:
    log.write(f"{len(manifest.read_text().splitlines()) if manifest.exists() else 0}\n")
'''


def logging_docmill(tmp_path, env) -> None:
    """The publish tests' fake docmill, writing to $LOG the manifest lines of $WATCH it sees before each conversion."""
    fake = tmp_path / "logging-docmill.py"
    fake.write_text(f"#!{sys.executable}\n" + LOGGING + FAKE)
    fake.chmod(0o700)
    if os.name == "nt":
        wrapper = tmp_path / "logging-docmill.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{fake}" %*')
        fake = wrapper
    env["DOCRAG_DOCMILL"] = str(fake)


def logged(tmp_path, env, w, watch, log, args):
    """Run one command with $WATCH and $LOG set for writer `w`; returns the run and the log."""
    env = dict(env, WATCH=str(tmp_path / w / watch), LOG=str(tmp_path / f"{w}-{log}.log"))
    r = run(tmp_path, env, w, args)
    return r, (tmp_path / f"{w}-{log}.log").read_text()


def test_an_add_publishes_in_groups_as_python_does(setup, golden):
    """Every document of a group is converted before any is published, and the group then publishes at once (one
    journal, one manifest rewrite): no conversion sees an earlier document of its group in the manifest."""
    tmp_path, env = setup
    logging_docmill(tmp_path, env)
    docs = write(tmp_path / "docs", {f"d{i}.html": f"Doc {i}\ntext\n" for i in range(4)})
    args = ["add", str(docs), *ARGS, "--version", "1", "--no-index"]

    def answer(w):
        r, log = logged(tmp_path, env, w, "md/docs/acme/widget/v1/manifest.tsv", "1", args)
        return {"code": r.returncode, "stdout": masked(tmp_path, r.stdout, w), "log": log}

    got = answer("rs")
    assert got["code"] == 0 and got["log"] == "0\n" * 4, got
    golden.check(got, lambda: answer("py"), normalize=portable)
    same_stores(tmp_path, golden)
    # A failing document is named in the error, and the group's others are published. docrag 0.4 stopped there, so one
    # bad file kept everything after it out of the store, on every rerun.
    more = write(tmp_path / "more", {"e1.html": "E1\n", "e2.html": "bad document\n", "e3.html": "E3\n"})
    args = ["add", str(more), *ARGS, "--version", "2", "--no-index"]

    def failed(w):
        r, _ = logged(tmp_path, env, w, "md/docs/acme/widget/v2/manifest.tsv", "2", args)
        return {"code": r.returncode, "stdout": masked(tmp_path, r.stdout, w), "error": r.stderr.splitlines()[-1]}

    got = failed("rs")
    was = golden.depart(lambda: failed("py"))
    assert got["code"] == was["code"] == 1 and got["error"] == was["error"].replace("Published 1 of 3", "Published 2 of 3"), got
    assert [row["raw_path"].rsplit("/", 1)[1] for row in json.loads(got["stdout"])["results"]] == ["e1.html", "e3.html"]
    was = golden.depart(lambda: tree(tmp_path / "py"))
    v2 = {k for k in tree(tmp_path / "rs") if "/v2/" in k and k.endswith(".zst")}
    assert v2 == {f"md/docs/acme/widget/v2/{name}.md.zst" for name in ("e1", "e3")} and not v2 <= was.keys()


def test_docmill_is_the_only_converter(setup, golden):
    """docrag converts with docmill and records docmill's schema in the manifest: the store equals docrag-ingest's
    with `converter = "docmill"`. The flags that chose a converter in docrag 0.4 (`--converter`, `--ocr`) are gone."""
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {"a.html": "A\nfigure here\n", "b.html": "B\n", "c.txt": "# C\n"})
    out = same(tmp_path, env, golden, ["add", str(docs), *ARGS, "--version", "1", "--no-index"])
    assert len(json.loads(out)["results"]) == 3
    store = same_stores(tmp_path, golden)
    assert "\tdocmill/schema-" in store["md/docs/acme/widget/v1/manifest.tsv"][0].decode()
    for flag in (["--converter", "docling"], ["--ocr"]):
        r = docrag(["add", str(docs / "c.txt"), *flag, *ARGS, "--version", "2", *roots(tmp_path / "rs")], tmp_path,
                   env)
        assert r.returncode == 2 and f"unexpected argument '{flag[0]}'" in r.stderr, r.stderr
    assert not (tmp_path / "rs/md/docs/acme/widget/v2").exists()


def test_failures_are_worded_as_docrag_ingest_words_them(setup, golden):
    """A store path left empty, and a folder the index cannot read: the same sentences, prefix and error text."""
    tmp_path, env = setup
    write_cfg(tmp_path / "empty")
    doc = write(tmp_path / "docs", {"a.txt": "A\n"}) / "a.txt"
    args = ["add", str(doc), *ARGS, "--version", "1"]
    rs = docrag(args, tmp_path / "empty", env)
    assert rs.returncode == 1 and "in docrag.toml (--config or DOCRAG_CONFIG) or pass --md" in rs.stderr, rs.stderr
    golden.check(rs.stderr, lambda: py_ingest(args, tmp_path / "empty", env).stderr)

    if os.name == "nt" or os.geteuid() == 0:
        golden.stop_here()
        return  # a folder cannot be made unreadable to its owner there

    def warnings(w):
        (tmp_path / w).mkdir()
        assert run(tmp_path, env, w, ["add", str(doc), *ARGS, "--version", "1", "--no-index"]).returncode == 0
        locked = tmp_path / w / "md/docs/locked"
        locked.mkdir()
        locked.chmod(0)
        try:
            r = run(tmp_path, env, w, ["index"], cwd=tmp_path / "empty")
        finally:
            locked.chmod(0o700)
        assert r.returncode == 0, r.stderr
        return [line.replace(str((tmp_path / w).resolve()), "STORE") for line in r.stderr.splitlines()
                if "warning" in line]

    assert golden.check(warnings("rs"), lambda: warnings("py")) == [
        "docrag warning: Store scan incomplete. Check permissions and retry. "
        "[Errno 13] Permission denied: 'STORE/md/docs/locked'"]


def test_a_onedrive_sync_publishes_in_groups_as_python_does(setup, golden):
    """`docrag onedrive` prepares the run's documents against one snapshot and publishes them together (one journal,
    as sharepoint.py's PublicationBatch), so no conversion sees an earlier document of the run in the manifest. A
    failing document is reported as Python's sync reported it (the reason alone), and the others still publish."""
    tmp_path, env = setup
    logging_docmill(tmp_path, env)
    sync = write(tmp_path / "sync", {**{f"d{i}.html": f"Doc {i}\ntext\n" for i in range(3)}, "e.html": "bad document\n"})
    for f in sync.iterdir():
        os.utime(f, (1_700_000_000, 1_700_000_000))
    # The version of a file without one in its name: its modified time, UTC, to the minute.
    version = dt.datetime.fromtimestamp(1_700_000_000, tz=dt.timezone.utc).strftime("v%Y%m%d-%H%M")
    args = ["onedrive", str(sync), *ARGS, "--source-url-base", "https://sp/x", "--no-index"]

    def answer(w):
        (tmp_path / w).mkdir()
        r, log = logged(tmp_path, env, w, f"md/docs/acme/widget/{version}/manifest.tsv", "1", args)
        assert r.returncode == 1 and "Sync incomplete" in r.stderr, r.stderr
        return {"stdout": masked(tmp_path, r.stdout, w), "log": log}

    got = answer("rs")
    golden.check(got, lambda: answer("py"), normalize=portable)
    assert got["log"] == "0\n" * 4
    report = json.loads(got["stdout"])
    assert len(report["ingested"]) == 3, report
    error, = report["errors"]
    assert error.startswith("e.html: Cannot convert e.html. Check the document and retry."), error
    same_stores(tmp_path, golden)
