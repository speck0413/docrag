"""The opt-in Rust index builder (`docrag index-build`, indexer = "rust") writes the same search index as Python.

The hash embedder is integer arithmetic, so the index files must be identical byte for byte."""

import json
import shutil

import pytest

from conftest import RUST, add, docrag, ingest, write_cfg
from docrag_ingest import cli, search

DOCS = {
    "pump.md": "# Pump station\n\nFlow is 3 m3/h.\n\n## Wiring\n\n" + "".join(f"Line {i} of wiring.\n" for i in range(60)),
    "pages.md": "<!-- page: 1 -->\n\n# Datasheet\n\nVDD 3.3 V\n\n<!-- page: 2 -->\n\n<!-- page: 3 -->\n\nGND\n",
    "notes ü.txt": "plain text\n" * 5,
    "blank.md": "<!-- page: 1 -->\n\n   \n",
}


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
    idx = next(md.rglob(search.INDEX_DIR))
    return {name: (idx / name).read_bytes() for name in ("chunks.tsv", "vectors.f32", "meta.json")}


def test_rust_index_matches_python(tmp_path, env, monkeypatch):
    md = store_with_docs(tmp_path, env)
    assert search.index_store(md) == (["docs/acme/widget/v1.0"], 0)
    python = index_files(md)
    shutil.rmtree(next(md.rglob(search.INDEX_DIR)))
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    assert search.index_store(md, "rust") == (["docs/acme/widget/v1.0"], 0)
    assert index_files(md) == python
    assert b"pages.md.zst\t3\t11\n" in python["chunks.tsv"]  # the leading page marker alone is no chunk
    assert b"blank" not in python["chunks.tsv"]  # a document of only markers and space has no chunks
    assert search.index_store(md) == ([], 1)  # Python sees the Rust index as fresh


def test_indexer_rust_through_the_writer(tmp_path, env):
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, search=True, extra='indexer = "rust"')
    (tmp_path / "pump.md").write_text(DOCS["pump.md"])
    # `docrag ingest` passes its own path to the writer, which refreshes the index with indexer = "rust".
    r = docrag(["ingest", "pump.md", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    hits = docrag(["search", "pump station flow"], tmp_path, env)
    assert hits.returncode == 0 and "pump.md" in hits.stdout, hits.stderr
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
    r = docrag(["index-build", "--md", str(md), "docs/acme/widget/9", "--out", str(tmp_path)], tmp_path, env)
    assert r.returncode == 1 and "No manifest.tsv in docs/acme/widget/9." in r.stderr
