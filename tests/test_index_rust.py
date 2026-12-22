"""docrag's index writer (`docrag index`, and the refresh after an add) decides freshness, builds, signs and publishes
the search index docrag 0.4's Python writer built, under the same locks.

The hash embedder is integer arithmetic, so the index files must be identical byte for byte: they are checked
against the Python writer's (tests/goldens/test_index_rust.json). meta.json records which builder made an index;
an index without `"indexer": "rust"` (built by 0.4's Python writer) is rebuilt, so Python and Rust vectors never mix."""

import json
import shutil
import subprocess
import time

from conftest import RUST, add, docrag, ingest, py_ingest, write_cfg
from core_helpers import FORMAT, Lock

DOCS = {
    "pump.md": "# Pump station\n\nFlow is 3 m3/h.\n\n## Wiring\n\n" + "".join(f"Line {i} of wiring.\n" for i in range(60)),
    "pages.md": "<!-- page: 1 -->\n\n# Datasheet\n\nVDD 3.3 V\n\n<!-- page: 2 -->\n\n<!-- page: 3 -->\n\nGND\n",
    "notes ü.txt": "plain text\n" * 5,
    "blank.md": "<!-- page: 1 -->\n\n   \n",
}
FOLDER = "docs/acme/widget/v1.0"
INDEX_DIR = ".docrag-index"


def store_with_docs(tmp_path, env):
    files = []
    for name, text in DOCS.items():
        (tmp_path / "in" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "in" / name).write_text(text, encoding="utf-8")
        files.append(tmp_path / "in" / name)
    r = add(tmp_path, files, tmp_path, env)
    assert r.returncode == 0, r.stderr
    return tmp_path / "md"


def roots(md):
    return ["--md", str(md), "--raw", str(md.parent / "raw"), "--archive", str(md.parent / "archive")]


def index_files(md, folder=FOLDER):
    idx = md / folder / INDEX_DIR
    return {name: (idx / name).read_bytes() for name in ("chunks.tsv", "vectors.f32", "meta.json")}


def meta(md, folder=FOLDER):
    return json.loads(index_files(md, folder)["meta.json"])


def index(md, env, code=0):
    """`docrag index` on the store whose md/ is `md`. Returns its answer."""
    r = ingest(["index", *roots(md)], md.parent, env)
    assert r.returncode == code, r.stderr
    return json.loads(r.stdout) if code == 0 else r


def built(md):
    """An index as the two builders must agree on it: its files, with meta.json's builder left out."""
    files = index_files(md)
    files["meta.json"] = {k: v for k, v in json.loads(files["meta.json"]).items() if k != "indexer"}
    return files


def test_index_matches_python(tmp_path, env, golden):
    md = store_with_docs(tmp_path, env)
    r = ingest(["index", *roots(md)], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert meta(md)["indexer"] == "rust"

    def python():
        py = tmp_path / "py"
        for root in ("md", "raw", "archive"):
            shutil.copytree(tmp_path / root, py / root)
        out = py_ingest(["index", *roots(py / "md")], tmp_path, env)  # built by Rust: Python rebuilds it
        assert meta(py / "md")["indexer"] == "python"
        return out.returncode, out.stdout, built(py / "md")

    golden.check((r.returncode, r.stdout, built(md)), python)
    assert json.loads(r.stdout) == {"indexed": [FOLDER], "up_to_date": 0} and r.stdout.startswith('{\n  "indexed"')
    chunks = index_files(md)["chunks.tsv"]
    assert b"pages.md.zst\t3\t11\n" in chunks  # the leading page marker alone is no chunk
    assert b"blank" not in chunks  # a document of only markers and space has no chunks
    assert index(md, env) == {"indexed": [], "up_to_date": 1}


def test_an_index_built_by_python_is_rebuilt(tmp_path, env):
    """docrag 0.4's Python writer wrote `"indexer": "python"`, and before that no indexer at all: either way docrag
    rebuilds the index, to the same files, and then finds its own fresh."""
    md = store_with_docs(tmp_path, env)
    assert index(md, env) == {"indexed": [FOLDER], "up_to_date": 0}
    good = index_files(md)
    rust_meta = meta(md)
    for builder in ("python", None):
        old = {k: v for k, v in rust_meta.items() if k != "indexer"}
        if builder:
            old["indexer"] = builder
        (md / FOLDER / INDEX_DIR / "meta.json").write_text(json.dumps(old))
        assert index(md, env) == {"indexed": [FOLDER], "up_to_date": 0}
        assert index_files(md) == good and meta(md)["indexer"] == "rust"
        assert index(md, env) == {"indexed": [], "up_to_date": 1}


def test_a_stale_or_damaged_index_is_rebuilt(tmp_path, env):
    md = store_with_docs(tmp_path, env)
    idx = md / FOLDER / INDEX_DIR
    assert index(md, env) == {"indexed": [FOLDER], "up_to_date": 0}
    good = index_files(md)
    assert index(md, env) == {"indexed": [], "up_to_date": 1}
    (idx / "vectors.f32").write_bytes(b"\0" * 8)
    assert index(md, env) == {"indexed": [FOLDER], "up_to_date": 0} and index_files(md) == good
    (idx / ".publishing").write_bytes(b"")  # an interrupted publication
    assert index(md, env) == {"indexed": [FOLDER], "up_to_date": 0} and not (idx / ".publishing").exists()
    (tmp_path / "in" / "pump.md").write_text("# Pump station\n\nFlow is 4 m3/h.\n", encoding="utf-8")
    r = add(tmp_path, [tmp_path / "in" / "pump.md"], tmp_path, env, extra=["--replace"])
    assert r.returncode == 0, r.stderr
    assert index(md, env) == {"indexed": [FOLDER], "up_to_date": 0} and index_files(md) != good
    assert not list((md / FOLDER).glob(".index-*")) and not list(idx.glob(".stage-*"))  # no leftovers
    write_cfg(tmp_path / "cfg", md=md, search=True)
    r = docrag(["search", "pump flow"], tmp_path / "cfg", env)
    assert r.returncode == 0 and "pump.md" in r.stdout, r.stderr  # docrag reads the index it published


def test_index_waits_for_a_writer_lock(tmp_path, env):
    """`docrag index` takes the store's and the folder's lock files with the OS lock every writer takes, so it waits
    for another writer holding either, and releases both when done."""
    md = store_with_docs(tmp_path, env)
    for held, answer in ((md / FOLDER / ".docrag-index.lock", {"indexed": [FOLDER], "up_to_date": 0}),
                         (md / ".ingest.lock", {"indexed": [], "up_to_date": 1})):
        with Lock(held):
            run = subprocess.Popen([str(RUST), "index", *roots(md)], env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
            time.sleep(1.5)
            assert run.poll() is None, run.communicate()
        out, err = run.communicate(timeout=60)
        assert run.returncode == 0 and json.loads(out) == answer, err
    with Lock(md / ".ingest.lock", wait_s=0), Lock(md / FOLDER / ".docrag-index.lock", wait_s=0):
        pass  # both released


def test_ingest_refreshes_the_index(tmp_path, env):
    """`docrag ingest` with search on refreshes the index of the folder it wrote; `docrag index` then finds it fresh."""
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, search=True)
    (tmp_path / "pump.md").write_text(DOCS["pump.md"])
    r = docrag(["ingest", "pump.md", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    hits = docrag(["search", "pump station flow"], tmp_path, env)
    assert hits.returncode == 0 and "pump.md" in hits.stdout, hits.stderr
    assert json.loads(next((tmp_path / "md").rglob("meta.json")).read_text())["indexer"] == "rust"
    r = ingest(["index"], tmp_path, env)
    assert r.returncode == 0 and json.loads(r.stdout) == {"indexed": [], "up_to_date": 1}, r.stderr


def test_index_refusals(tmp_path, env):
    """`docrag index` refuses a store whose journal is damaged or whose format is unknown, and builds nothing."""
    md = store_with_docs(tmp_path, env)
    (md / ".pending.json").write_text("{}")
    r = index(md, env, code=1)
    assert "Invalid md/.pending.json" in r.stderr, r.stderr
    (md / ".pending.json").unlink()
    (md / ".docrag-format").write_bytes(b"9.9\n")
    r = index(md, env, code=1)
    assert "Unknown store format. Use a writer matching this store." in r.stderr
    assert not (md / FOLDER / INDEX_DIR).exists()
    r = ingest(["index", *roots(tmp_path / "nowhere/md")], tmp_path, env)
    assert r.returncode == 1 and r.stderr.startswith("docrag error: Store not found at"), r.stderr


def test_index_writes_a_missing_format_marker_as_python_did(tmp_path, env, golden):
    """`docrag index` checks the format under the store lock: a store without `.docrag-format` gets the marker
    (written atomically, with no temporaries left), as `docrag-ingest index` wrote it."""
    md = store_with_docs(tmp_path / "rust", env)
    (md / ".docrag-format").unlink()
    index(md, env)

    def python():
        py = store_with_docs(tmp_path / "python", env)
        (py / ".docrag-format").unlink()
        assert py_ingest(["index", *roots(py)], tmp_path, env).returncode == 0
        return (py / ".docrag-format").read_bytes()

    assert golden.check((md / ".docrag-format").read_bytes(), python) == {"text": FORMAT.decode()}
    assert not list(md.glob(".stage-*")) and not list((md / FOLDER / INDEX_DIR).glob(".stage-*"))
    owner = (md / ".ingest.lock").read_text()
    assert owner.startswith(" host=") and " pid=" in owner  # the owner note every writer leaves


def test_add_refreshes_the_index(tmp_path, env):
    """An add with search on refreshes each version folder it touches. A failed refresh leaves the documents stored
    and becomes a warning on the folder's last result, as docrag 0.4's add (ingest.py `refresh_indexes`) said it."""
    docs = tmp_path / "in"
    docs.mkdir()
    (docs / "pump.md").write_text(DOCS["pump.md"], encoding="utf-8")
    (docs / "notes.txt").write_text(DOCS["notes ü.txt"], encoding="utf-8")
    args = ["--vendor", "acme", "--tool", "widget", "--version", "1.0"]
    md = tmp_path / "md"
    cfg = write_cfg(tmp_path / "cfg", md=md, search=True)
    r = docrag(["add", str(docs), *args], cfg, env)
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    assert meta(md)["indexer"] == "rust"
    hits = docrag(["search", "pump station flow"], cfg, env)
    assert hits.returncode == 0 and "pump.md" in hits.stdout, hits.stderr
    shutil.rmtree(md / FOLDER / INDEX_DIR)
    (md / FOLDER / INDEX_DIR).write_text("not a folder")
    (docs / "more.txt").write_text("more\n", encoding="utf-8")
    (docs / "zz.txt").write_text("last\n", encoding="utf-8")
    r = docrag(["add", str(docs / "more.txt"), str(docs / "zz.txt"), *args], cfg, env)
    assert r.returncode == 0, r.stderr
    first, last = json.loads(r.stdout)["results"]
    assert first["status"] == last["status"] == "ingested" and "warning" not in first
    assert last["warning"].startswith("Document stored. Run docrag index to refresh search."), last["warning"]
    assert "is not a folder. Remove it and retry." in last["warning"], last["warning"]


def test_add_with_explicit_roots_refreshes_the_index(tmp_path, env):
    """Roots passed on the command line, none in docrag.toml, and search on there: the add indexes that store."""
    docs = tmp_path / "in"
    docs.mkdir()
    (docs / "pump.md").write_text(DOCS["pump.md"], encoding="utf-8")
    cfg = write_cfg(tmp_path, search=True)
    store = tmp_path / "store"
    r = docrag(["add", str(docs), "--vendor", "acme", "--tool", "widget", "--version", "1.0", *roots(store / "md")],
               cfg, env)
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    assert meta(store / "md")["indexer"] == "rust"


def test_an_add_rebuilds_only_the_python_indexes_it_touches(tmp_path, env):
    """A store indexed by docrag 0.4's Python writer: an add refreshes only the version folders it touches, so the
    store holds indexes from both builders until a full `docrag index` rebuilds the rest (DEPLOYMENT.md)."""
    (tmp_path / "pump.md").write_text(DOCS["pump.md"], encoding="utf-8")
    for version in ("1.0", "2.0"):
        assert add(tmp_path, [tmp_path / "pump.md"], tmp_path, env, version=version).returncode == 0
    md = tmp_path / "md"
    assert sorted(index(md, env)["indexed"]) == ["docs/acme/widget/v1.0", "docs/acme/widget/v2.0"]
    for v in ("1.0", "2.0"):  # as 0.4's Python writer left them
        old = dict(meta(md, f"docs/acme/widget/v{v}"), indexer="python")
        (md / f"docs/acme/widget/v{v}" / INDEX_DIR / "meta.json").write_text(json.dumps(old))
    builder = lambda v: meta(md, f"docs/acme/widget/v{v}")["indexer"]
    (tmp_path / "notes.txt").write_text("notes\n", encoding="utf-8")
    r = add(tmp_path, [tmp_path / "notes.txt"], tmp_path, env, version="2.0", extra=["--index"])
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    assert (builder("1.0"), builder("2.0")) == ("python", "rust")
    assert index(md, env) == {"indexed": ["docs/acme/widget/v1.0"], "up_to_date": 1}
    assert (builder("1.0"), builder("2.0")) == ("rust", "rust")


def test_a_damaged_document_keeps_only_its_folder_from_the_index(tmp_path, env):
    """One damaged document in an old version folder: the other folders are indexed, the error names the folder, and
    the exit code is 1. docrag 0.4 stopped at the first such folder, which left the rest of the store unsearchable."""
    md = store_with_docs(tmp_path, env)
    src = tmp_path / "in" / "pump.md"
    for version in ("2.0", "3.0", "4.0"):
        src.write_text(f"# Pump {version}\n\nflow\n")
        r = docrag(["add", str(src), "--vendor", "z", "--tool", "z", "--version", version, *roots(md), "--no-index"], tmp_path, env)
        assert r.returncode == 0, r.stderr
    for version in ("v2.0", "v3.0"):
        path, = (md / "docs/z/z" / version).glob("*.zst")
        path.chmod(0o644)
        path.write_bytes(path.read_bytes()[:9])
    r = index(md, env, code=1)
    assert "Could not index 2 of 4 folders" in r.stderr, r.stderr
    assert "docs/z/z/v2.0: Cannot read docs/z/z/v2.0/pump.md.zst" in r.stderr and "docs/z/z/v3.0: " in r.stderr
    assert (md / FOLDER / INDEX_DIR / "meta.json").is_file() and (md / "docs/z/z/v4.0" / INDEX_DIR / "meta.json").is_file()
    assert not (md / "docs/z/z/v2.0" / INDEX_DIR).exists()
