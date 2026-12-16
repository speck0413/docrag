"""The Rust index writer (`docrag index-build`, indexer = "rust") decides freshness, builds, signs and publishes the
same search index as Python, under the same locks.

The hash embedder is integer arithmetic, so the index files must be identical byte for byte. meta.json records
which builder made an index; the other builder rebuilds it, so Python and Rust vectors never mix."""

import json
import shutil
import subprocess
import time

import pytest

from conftest import RUST, add, docrag, ingest, write_cfg
from docrag_ingest import cli, search, store

DOCS = {
    "pump.md": "# Pump station\n\nFlow is 3 m3/h.\n\n## Wiring\n\n" + "".join(f"Line {i} of wiring.\n" for i in range(60)),
    "pages.md": "<!-- page: 1 -->\n\n# Datasheet\n\nVDD 3.3 V\n\n<!-- page: 2 -->\n\n<!-- page: 3 -->\n\nGND\n",
    "notes ü.txt": "plain text\n" * 5,
    "blank.md": "<!-- page: 1 -->\n\n   \n",
}
FOLDER = "docs/acme/widget/v1.0"


def store_with_docs(tmp_path, env):
    files = []
    for name, text in DOCS.items():
        (tmp_path / "in" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "in" / name).write_text(text, encoding="utf-8")
        files.append(tmp_path / "in" / name)
    r = add(tmp_path, files, tmp_path, env)
    assert r.returncode == 0, r.stderr
    return tmp_path / "md"


def index_files(md):
    idx = md / FOLDER / search.INDEX_DIR
    return {name: (idx / name).read_bytes() for name in ("chunks.tsv", "vectors.f32", "meta.json")}


def meta(md):
    return json.loads(index_files(md)["meta.json"])


def build(md, env, *folders):
    r = docrag(["index-build", "--md", str(md), *folders], md, env)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_rust_index_matches_python(tmp_path, env, monkeypatch):
    md = store_with_docs(tmp_path, env)
    assert search.index_store(md) == ([FOLDER], 0)
    python = index_files(md)
    assert meta(md)["indexer"] == "python"
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    assert search.index_store(md, "rust") == ([FOLDER], 0)  # built by Python: Rust rebuilds it
    rust = index_files(md)
    assert rust["chunks.tsv"] == python["chunks.tsv"] and rust["vectors.f32"] == python["vectors.f32"]
    py_meta, rs_meta = json.loads(python["meta.json"]), json.loads(rust["meta.json"])
    assert rs_meta.pop("indexer") == "rust" and py_meta.pop("indexer") == "python" and rs_meta == py_meta
    assert b"pages.md.zst\t3\t11\n" in rust["chunks.tsv"]  # the leading page marker alone is no chunk
    assert b"blank" not in rust["chunks.tsv"]  # a document of only markers and space has no chunks
    assert search.index_store(md, "rust") == ([], 1)


def test_switching_the_indexer_rebuilds(tmp_path, env, monkeypatch):
    """Each builder treats the other's index as stale, and its own as fresh."""
    md = store_with_docs(tmp_path, env)
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    assert search.index_store(md, "rust") == ([FOLDER], 0)
    assert search.index_store(md, "rust") == ([], 1)
    assert search.index_store(md) == ([FOLDER], 0) and meta(md)["indexer"] == "python"
    assert search.index_store(md) == ([], 1)
    assert search.index_store(md, "rust") == ([FOLDER], 0) and meta(md)["indexer"] == "rust"
    # An index from before 0.5.0 has no indexer field: it was built by Python.
    idx = md / FOLDER / search.INDEX_DIR
    old = {k: v for k, v in meta(md).items() if k != "indexer"}
    assert search.index_store(md) == ([FOLDER], 0)
    (idx / "meta.json").write_text(json.dumps({k: v for k, v in meta(md).items() if k != "indexer"}))
    assert search.index_store(md) == ([], 1)
    assert build(md, env) == {"rebuilt": [FOLDER], "fresh": 0} and old["signature"] == meta(md)["signature"]


def test_rust_rebuilds_a_stale_or_damaged_index(tmp_path, env):
    md = store_with_docs(tmp_path, env)
    idx = md / FOLDER / search.INDEX_DIR
    assert build(md, env) == {"rebuilt": [FOLDER], "fresh": 0}
    good = index_files(md)
    assert build(md, env, FOLDER) == {"rebuilt": [], "fresh": 1}
    (idx / "vectors.f32").write_bytes(b"\0" * 8)
    assert build(md, env) == {"rebuilt": [FOLDER], "fresh": 0} and index_files(md) == good
    (idx / ".publishing").write_bytes(b"")  # an interrupted publication
    assert build(md, env) == {"rebuilt": [FOLDER], "fresh": 0} and not (idx / ".publishing").exists()
    (tmp_path / "in" / "pump.md").write_text("# Pump station\n\nFlow is 4 m3/h.\n", encoding="utf-8")
    r = add(tmp_path, [tmp_path / "in" / "pump.md"], tmp_path, env, extra=["--replace"])
    assert r.returncode == 0, r.stderr
    assert build(md, env) == {"rebuilt": [FOLDER], "fresh": 0} and index_files(md) != good
    assert not list((md / FOLDER).glob(".index-*")) and not list(idx.glob(".stage-*"))  # no leftovers
    write_cfg(tmp_path / "cfg", md=md, search=True)
    r = docrag(["search", "pump flow"], tmp_path / "cfg", env)
    assert r.returncode == 0 and "pump.md" in r.stdout, r.stderr  # docrag reads the Rust-published index


def test_rust_waits_for_the_python_lock(tmp_path, env):
    """The Rust writer takes the Python writer's lock files with the same OS lock, so the two exclude each other."""
    md = store_with_docs(tmp_path, env)
    with store.Lock(md / FOLDER / ".docrag-index.lock"):
        run = subprocess.Popen([str(RUST), "index-build", "--md", str(md)], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
        time.sleep(1.5)
        assert run.poll() is None, run.communicate()
    out, err = run.communicate(timeout=60)
    assert run.returncode == 0 and json.loads(out) == {"rebuilt": [FOLDER], "fresh": 0}, err
    with store.Lock(md / ".ingest.lock"):
        run = subprocess.Popen([str(RUST), "index-build", "--md", str(md)], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
        time.sleep(1.5)
        assert run.poll() is None, run.communicate()
    out, err = run.communicate(timeout=60)
    assert run.returncode == 0 and json.loads(out) == {"rebuilt": [], "fresh": 1}, err
    # Python can take both locks again: Rust released them.
    with store.Lock(md / ".ingest.lock", wait_s=0), store.Lock(md / FOLDER / ".docrag-index.lock", wait_s=0):
        pass


def test_indexer_rust_through_the_writer(tmp_path, env):
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, search=True, extra='indexer = "rust"')
    (tmp_path / "pump.md").write_text(DOCS["pump.md"])
    # `docrag ingest` passes its own path to the writer, which refreshes the index with indexer = "rust".
    r = docrag(["ingest", "pump.md", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    hits = docrag(["search", "pump station flow"], tmp_path, env)
    assert hits.returncode == 0 and "pump.md" in hits.stdout, hits.stderr
    assert json.loads(next((tmp_path / "md").rglob("meta.json")).read_text())["indexer"] == "rust"
    r = ingest(["index"], tmp_path, dict(env, DOCRAG_BIN=str(RUST)))
    assert r.returncode == 0 and json.loads(r.stdout) == {"indexed": [], "up_to_date": 1}, r.stderr


def test_indexer_rejections(tmp_path, env, monkeypatch):
    with pytest.raises(ValueError, match="Set indexer to python or rust"):
        cli.validate_config({"indexer": "perl"})
    write_cfg(tmp_path, md=tmp_path / "md", extra='indexer = "perl"')
    r = docrag(["ls"], tmp_path, env)
    assert r.returncode == 1 and "Set indexer to python or rust." in r.stderr
    md = store_with_docs(tmp_path / "s", env)
    monkeypatch.setenv("DOCRAG_BIN", str(tmp_path / "missing-docrag"))
    with pytest.raises(ValueError, match="Set DOCRAG_BIN to the docrag program"):
        search.index_store(md, "rust")
    r = docrag(["index-build", "--md", str(md), "docs/acme/widget/9"], tmp_path, env)
    assert r.returncode == 1 and "No manifest.tsv in docs/acme/widget/9." in r.stderr
    r = docrag(["index-build", "--md", str(md), "../escape/a/b/c"], tmp_path, env)
    assert r.returncode == 1, r.stdout
    (md / ".pending.json").write_text("{}")
    r = docrag(["index-build", "--md", str(md)], tmp_path, env)
    assert r.returncode == 1 and "Interrupted ingest. Retry the add before indexing." in r.stderr
    (md / ".pending.json").unlink()
    (md / ".docrag-format").write_bytes(b"9.9\n")
    r = docrag(["index-build", "--md", str(md)], tmp_path, env)
    assert r.returncode == 1 and "Unknown store format. Use a writer matching this store." in r.stderr
    assert not (md / FOLDER / search.INDEX_DIR).exists()


def test_rust_index_writes_a_missing_format_marker_like_python(tmp_path, env, monkeypatch):
    """Both indexers run `check_format` under the store lock: a store without `.docrag-format` gets the marker
    (written atomically, with no temporaries left), exactly as `docrag-ingest index` writes it."""
    md = store_with_docs(tmp_path / "rust", env)
    python = store_with_docs(tmp_path / "python", env)
    for root in (md, python):
        (root / ".docrag-format").unlink()
    build(md, env)
    search.index_store(python)
    assert (md / ".docrag-format").read_bytes() == (python / ".docrag-format").read_bytes() == store.FORMAT
    assert not list(md.glob(".stage-*")) and not list((md / FOLDER / search.INDEX_DIR).glob(".stage-*"))
    owner = (md / ".ingest.lock").read_text()
    assert owner.startswith(" host=") and " pid=" in owner  # the Python writer's owner note


def test_rust_add_refreshes_the_index(tmp_path, env):
    """writer = "rust": an add with search on refreshes each touched version folder, in process with indexer =
    "rust" or through `docrag-ingest index` with indexer = "python". A failed refresh leaves the documents stored
    and becomes a warning on the folder's last result, as ingest.py `refresh_indexes` reports it."""
    from conftest import INGEST

    docs = tmp_path / "in"
    docs.mkdir()
    (docs / "pump.md").write_text(DOCS["pump.md"], encoding="utf-8")
    (docs / "notes.txt").write_text(DOCS["notes ü.txt"], encoding="utf-8")
    args = ["--vendor", "acme", "--tool", "widget", "--version", "1.0"]
    for indexer in ("rust", "python"):
        md = tmp_path / indexer / "md"
        cfg = write_cfg(tmp_path / indexer, md=md, search=True, ingest_command=["false"] if indexer == "rust" else INGEST,
                        extra=f'writer = "rust"\nindexer = "{indexer}"')
        r = docrag(["writer-add", str(docs), *args], cfg, env)
        assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
        assert meta(md)["indexer"] == indexer
        hits = docrag(["search", "pump station flow"], cfg, env)
        assert hits.returncode == 0 and "pump.md" in hits.stdout, hits.stderr
    # The Rust indexer fails on a damaged index folder; the Python one when docrag-ingest cannot run.
    rust_md = tmp_path / "rust" / "md"
    shutil.rmtree(rust_md / FOLDER / search.INDEX_DIR)
    (rust_md / FOLDER / search.INDEX_DIR).write_text("not a folder")
    write_cfg(tmp_path / "python", md=tmp_path / "python" / "md", search=True, ingest_command=["false"],
              extra='writer = "rust"\nindexer = "python"')
    for indexer, detail in (("rust", "is not a folder. Remove it and retry."), ("python", "false index failed")):
        (docs / "more.txt").write_text(f"more for {indexer}\n", encoding="utf-8")
        (docs / "zz.txt").write_text(f"last for {indexer}\n", encoding="utf-8")
        r = docrag(["writer-add", str(docs / "more.txt"), str(docs / "zz.txt"), *args], tmp_path / indexer, env)
        assert r.returncode == 0, r.stderr
        first, last = json.loads(r.stdout)["results"]
        assert first["status"] == last["status"] == "ingested" and "warning" not in first
        assert last["warning"].startswith("Document stored. Run docrag-ingest index to refresh search.")
        assert detail in last["warning"], last["warning"]


def test_rust_add_with_explicit_roots_refreshes_through_python(tmp_path, env):
    """Roots passed on the command line, none in docrag.toml: `docrag-ingest index` gets all three, --archive too."""
    from conftest import INGEST

    docs = tmp_path / "in"
    docs.mkdir()
    (docs / "pump.md").write_text(DOCS["pump.md"], encoding="utf-8")
    cfg = write_cfg(tmp_path, search=True, ingest_command=INGEST, extra='writer = "rust"\nindexer = "python"')
    store = tmp_path / "store"
    r = docrag(["writer-add", str(docs), "--vendor", "acme", "--tool", "widget", "--version", "1.0",
                "--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive")], cfg, env)
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    assert meta(store / "md")["indexer"] == "python"


def test_switching_the_indexer_rebuilds_only_what_is_refreshed(tmp_path, env, monkeypatch):
    """Switching `indexer` rebuilds nothing by itself. An add refreshes only the version folders it touches, so the
    store holds indexes from both builders until a full `docrag-ingest index` rebuilds the rest (DEPLOYMENT.md)."""
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    (tmp_path / "pump.md").write_text(DOCS["pump.md"], encoding="utf-8")
    for version in ("1.0", "2.0"):
        assert add(tmp_path, [tmp_path / "pump.md"], tmp_path, env, version=version).returncode == 0
    md = tmp_path / "md"
    assert sorted(search.index_store(md)[0]) == ["docs/acme/widget/v1.0", "docs/acme/widget/v2.0"]
    builder = lambda v: json.loads((md / f"docs/acme/widget/v{v}" / search.INDEX_DIR / "meta.json").read_text())["indexer"]
    (tmp_path / "notes.txt").write_text("notes\n", encoding="utf-8")
    r = add(tmp_path, [tmp_path / "notes.txt"], tmp_path, dict(env, DOCRAG_BIN=str(RUST)), version="2.0")
    assert r.returncode == 0, r.stderr
    from docrag_ingest.ingest import refresh_indexes
    refresh_indexes(md, json.loads(r.stdout)["results"], "rust")  # the refresh after an add with indexer = "rust"
    assert (builder("1.0"), builder("2.0")) == ("python", "rust")
    assert search.index_store(md, "rust") == (["docs/acme/widget/v1.0"], 1)
    assert (builder("1.0"), builder("2.0")) == ("rust", "rust")
