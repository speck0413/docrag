"""docrag-ingest's commands in docrag (`docrag add`, `init`, `clean-stages`, `index`, `onedrive`, `sharepoint`):
the same arguments, stdout and exit codes as `docrag-ingest`, so the Python writer can go. Also the Rust add's
publication in groups (one journal per up to 500 documents, as store.PublicationBatch) and `--converter docling`,
which the Rust writer runs with docmill (Docling is a Python library)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from conftest import RUST, docrag, ingest, write_cfg
from test_writer_publish_rust import ARGS, FAKE, same_stores, setup, stores, write  # noqa: F401 (fixture)


def roots(store: Path) -> list[str]:
    return ["--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive")]


def run(tmp_path, env, writer, args):
    """One docrag-ingest command, by Python (py) or by docrag (rs), on that writer's own store."""
    full = [*args, *roots(tmp_path / writer)]
    return ingest(full, tmp_path, env) if writer == "py" else docrag(full, tmp_path, env)


def same(tmp_path, env, args, code=0):
    runs = {w: run(tmp_path, env, w, args) for w in ("py", "rs")}
    def masked(text, w):
        for path in (str((tmp_path / w).resolve()), str(tmp_path / w)):
            # JSON escapes the backslashes of a Windows path.
            text = text.replace(json.dumps(path)[1:-1], "STORE").replace(path, "STORE")
        return text

    outs = [masked(r.stdout, w) for w, r in runs.items()]
    assert [r.returncode for r in runs.values()] == [code, code], [r.stderr for r in runs.values()]
    assert outs[0] == outs[1], [r.stderr for r in runs.values()]
    return outs[0]


def test_writer_commands_answer_as_docrag_ingest(setup):
    tmp_path, env = setup
    env["DOCRAG_BIN"] = str(RUST)  # Python's indexer = "rust" runs docrag index-build
    write_cfg(tmp_path, extra='converter = "docmill"\nindexer = "rust"', ingest_command=None)
    for w in ("py", "rs"):
        (tmp_path / w).mkdir()
    out = same(tmp_path, env, ["init"])
    assert json.loads(out) == {"store": os.path.join("STORE", "md")} and out.startswith('{\n  "store"')
    assert same(tmp_path, env, ["init"]) == out  # an existing store is confirmed
    docs = write(tmp_path / "docs", {"a.html": "A\ntext\n", "b.txt": "# B\n", "c.md": "# C\n"})
    same(tmp_path, env, ["add", str(docs), *ARGS, "--version", "1", "--no-index"])
    same(tmp_path, env, ["add", str(docs), *ARGS, "--version", "1", "--name", "x.txt"], code=1)
    same_stores(tmp_path)
    out = same(tmp_path, env, ["index"])
    assert json.loads(out) == {"indexed": ["docs/acme/widget/v1"], "up_to_date": 0}
    assert json.loads(same(tmp_path, env, ["index"])) == {"indexed": [], "up_to_date": 1}
    # An abandoned stage (a writer killed mid-conversion) goes, with the empty folders around it.
    for w in ("py", "rs"):
        (tmp_path / w / "md/docs/acme/widget/v1" / (".ingest-stage." + "0" * 32)).mkdir()
        (tmp_path / w / "md/docs/acme/gone/v9").mkdir(parents=True)
    assert json.loads(same(tmp_path, env, ["clean-stages"]))["removed"] >= 3
    # Failures: the same sentence after the same prefix.
    nowhere = roots(tmp_path / "nowhere")
    for args in (["index", *nowhere], ["clean-stages", *nowhere]):
        py, rs = ingest(args, tmp_path, env), docrag(args, tmp_path, env)
        assert py.returncode == rs.returncode == 1 and rs.stderr.startswith("docrag-ingest error: "), rs.stderr
        if args[0] == "index":
            assert py.stderr == rs.stderr


def test_onedrive_by_docrag_uses_the_rust_writer(setup):
    """`docrag onedrive` publishes with the Rust writer whatever `writer` says, with docrag-ingest's report."""
    tmp_path, env = setup
    sync = write(tmp_path / "sync", {"spec.html": "Spec\nbody\n", "notes.txt": "# N\n"})
    for w in ("py", "rs"):
        (tmp_path / w).mkdir()
    for f in sync.iterdir():
        os.utime(f, (1_700_000_000, 1_700_000_000))
    out = same(tmp_path, env, ["onedrive", str(sync), *ARGS, "--source-url-base", "https://sp/x", "--no-index"])
    assert [r["status"] for r in json.loads(out)["ingested"]] == ["ingested", "ingested"]
    same_stores(tmp_path)
    r = docrag(["onedrive", str(tmp_path / "missing"), *ARGS, *roots(tmp_path / "rs")], tmp_path, env)
    assert r.returncode == 1 and r.stderr.startswith("docrag-ingest error: OneDrive folder not found"), r.stderr


def test_ingest_command_can_name_docrag(setup):
    """With ingest_command = [docrag], `docrag ingest` hands over to `docrag add`: no Python in the path."""
    tmp_path, env = setup
    md = tmp_path / "rs/md"
    write_cfg(tmp_path, md=md, allow_upload=True, ingest_command=[str(RUST)], extra='converter = "docmill"')
    docs = write(tmp_path / "docs", {"a.html": "A\ntext\n", "b.txt": "# B\n"})
    r = docrag(["ingest", str(docs), *ARGS, "--version", "1"], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert ingest(["add", str(docs), *ARGS, "--version", "1", "--no-index", *roots(tmp_path / "py")],
                  tmp_path, env).returncode == 0
    same_stores(tmp_path)


LOGGING = r'''
import os, sys
from pathlib import Path
manifest = Path(os.environ["WATCH"])
with open(os.environ["LOG"], "a") as log:
    log.write(f"{len(manifest.read_text().splitlines()) if manifest.exists() else 0}\n")
'''


def test_an_add_publishes_in_groups_as_python_does(setup):
    """Every document of a group is converted before any is published, and the group then publishes at once (one
    journal, one manifest rewrite): no conversion sees an earlier document of its group in the manifest."""
    tmp_path, env = setup
    fake = tmp_path / "logging-docmill.py"
    fake.write_text(f"#!{sys.executable}\n" + LOGGING + FAKE)
    fake.chmod(0o700)
    if os.name == "nt":
        wrapper = tmp_path / "logging-docmill.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{fake}" %*')
        fake = wrapper
    env["DOCRAG_DOCMILL"] = str(fake)
    docs = write(tmp_path / "docs", {f"d{i}.html": f"Doc {i}\ntext\n" for i in range(4)})
    for w in ("py", "rs"):
        env["WATCH"] = str(tmp_path / w / "md/docs/acme/widget/v1/manifest.tsv")
        env["LOG"] = str(tmp_path / f"{w}.log")
        r = run(tmp_path, env, w, ["add", str(docs), *ARGS, "--version", "1", "--no-index"])
        assert r.returncode == 0, r.stderr
    assert (tmp_path / "py.log").read_text() == (tmp_path / "rs.log").read_text() == "0\n" * 4
    same_stores(tmp_path)
    # A failing document still publishes the group's earlier ones, and the error names it, as Python does.
    more = write(tmp_path / "more", {"e1.html": "E1\n", "e2.html": "bad document\n", "e3.html": "E3\n"})
    for w in ("py", "rs"):
        env["WATCH"] = str(tmp_path / w / "md/docs/acme/widget/v2/manifest.tsv")
        env["LOG"] = str(tmp_path / f"{w}-2.log")
    outs = {w: run(tmp_path, env, w, ["add", str(more), *ARGS, "--version", "2", "--no-index"]) for w in ("py", "rs")}
    assert [r.returncode for r in outs.values()] == [1, 1]
    assert outs["py"].stdout == outs["rs"].stdout and "e1.html" in outs["rs"].stdout
    error = [r.stderr.splitlines()[-1] for r in outs.values()]
    assert error[0] == error[1] and "Published 1 of 3 files" in error[1], error
    same_stores(tmp_path)


def test_docling_converts_with_docmill(setup):
    """The Rust writer cannot run Docling: `--converter docling` (and the default) converts with docmill, says so
    once on stderr, and records docmill's schema in the manifest. The store equals Python's docmill store."""
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {"a.html": "A\nfigure here\n", "b.html": "B\n", "c.txt": "# C\n"})
    py = ingest(["add", str(docs), *ARGS, "--version", "1", "--converter", "docmill", "--no-index",
                 *roots(tmp_path / "py")], tmp_path, env)
    assert py.returncode == 0, py.stderr
    rs = docrag(["add", str(docs), *ARGS, "--version", "1", "--converter", "docling", "--ocr", "--no-index",
                 *roots(tmp_path / "rs")], tmp_path, env)
    assert rs.returncode == 0 and rs.stdout == py.stdout, rs.stderr
    assert rs.stderr.count("Docling is a Python library, so this writer converts with docmill") == 1, rs.stderr
    store = same_stores(tmp_path)
    assert "\tdocmill/schema-" in store["md/docs/acme/widget/v1/manifest.tsv"][0].decode()
    # Text alone needs no converter, so nothing is said; docmill named explicitly is not remarked on either.
    for args in (["--converter", "docling", str(docs / "c.txt")], ["--converter", "docmill", str(docs / "a.html")]):
        r = docrag(["add", *args, *ARGS, "--version", "2", "--no-index", *roots(tmp_path / "rs")], tmp_path, env)
        assert r.returncode == 0 and "Docling" not in r.stderr, r.stderr


def test_failures_are_worded_as_docrag_ingest_words_them(setup):
    """A store path left empty, and a folder the index cannot read: the same sentences, prefix and error text."""
    tmp_path, env = setup
    write_cfg(tmp_path / "empty", extra='converter = "docmill"', ingest_command=None)
    doc = write(tmp_path / "docs", {"a.txt": "A\n"}) / "a.txt"
    py, rs = (f(["add", str(doc), *ARGS, "--version", "1"], tmp_path / "empty", env) for f in (ingest, docrag))
    assert py.returncode == rs.returncode == 1 and py.stderr == rs.stderr, (py.stderr, rs.stderr)
    assert "in docrag.toml (--config or DOCRAG_CONFIG) or pass --md" in rs.stderr

    if os.name == "nt" or os.geteuid() == 0:
        return  # a folder cannot be made unreadable to its owner there
    for w in ("py", "rs"):
        (tmp_path / w).mkdir()
        assert run(tmp_path, env, w, ["add", str(doc), *ARGS, "--version", "1", "--no-index"]).returncode == 0
        (tmp_path / w / "md/docs/locked").mkdir()
    # Python's own indexer, and the Rust one in `docrag index`, each walking its own store.
    write_cfg(tmp_path / "py-index", extra='converter = "docmill"', ingest_command=None)
    write_cfg(tmp_path / "rs-index", extra='converter = "docmill"\nindexer = "rust"', ingest_command=None)
    warnings = {}
    for w, f in (("py", ingest), ("rs", docrag)):
        locked = tmp_path / w / "md/docs/locked"
        locked.chmod(0)
        try:
            r = f(["index", *roots(tmp_path / w)], tmp_path / f"{w}-index", env)
        finally:
            locked.chmod(0o700)
        assert r.returncode == 0, r.stderr
        warnings[w] = [line.replace(str((tmp_path / w).resolve()), "STORE") for line in r.stderr.splitlines()
                       if "warning" in line]
    assert warnings["py"] == warnings["rs"] == [
        "docrag-ingest warning: Store scan incomplete. Check permissions and retry. "
        "[Errno 13] Permission denied: 'STORE/md/docs/locked'"], warnings


def test_a_onedrive_sync_publishes_in_groups_as_python_does(setup):
    """`docrag onedrive` prepares the run's documents against one snapshot and publishes them together (one journal,
    as sharepoint.py's PublicationBatch), so no conversion sees an earlier document of the run in the manifest. A
    failing document is reported as Python's sync reports it (the reason alone), and the others still publish."""
    from docrag_ingest import sharepoint

    tmp_path, env = setup
    fake = tmp_path / "logging-docmill.py"
    fake.write_text(f"#!{sys.executable}\n" + LOGGING + FAKE)
    fake.chmod(0o700)
    if os.name == "nt":
        wrapper = tmp_path / "logging-docmill.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{fake}" %*')
        fake = wrapper
    env["DOCRAG_DOCMILL"] = str(fake)
    sync = write(tmp_path / "sync", {**{f"d{i}.html": f"Doc {i}\ntext\n" for i in range(3)}, "e.html": "bad document\n"})
    for f in sync.iterdir():
        os.utime(f, (1_700_000_000, 1_700_000_000))
    version = sharepoint.version_label("d0.html", 1_700_000_000)
    outs = {}
    for w in ("py", "rs"):
        (tmp_path / w).mkdir()
        env["WATCH"] = str(tmp_path / w / f"md/docs/acme/widget/{version}/manifest.tsv")
        env["LOG"] = str(tmp_path / f"{w}.log")
        outs[w] = run(tmp_path, env, w, ["onedrive", str(sync), *ARGS, "--source-url-base", "https://sp/x", "--no-index"])
        assert outs[w].returncode == 1 and "Sync incomplete" in outs[w].stderr, outs[w].stderr
    assert (tmp_path / "py.log").read_text() == (tmp_path / "rs.log").read_text() == "0\n" * 4
    assert outs["py"].stdout == outs["rs"].stdout
    report = json.loads(outs["rs"].stdout)
    assert len(report["ingested"]) == 3, report
    error, = report["errors"]
    assert error.startswith("e.html: Cannot convert e.html. Check the document and retry."), error
    same_stores(tmp_path)
