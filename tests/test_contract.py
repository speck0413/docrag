"""The store contract (docs/STORE_FORMAT.md): what docrag-ingest writes, the Rust docrag reads back."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from conftest import add, docrag, ingest, write_cfg

W = "docs/acme/widget"


def cfg(work: Path, **kw) -> Path:
    return write_cfg(work, md=work / "store" / "md", **kw)


def test_manifest_matches_spec(corpus: Path) -> None:
    text = (corpus / "store/md" / W / "v1.0/manifest.tsv").read_text(encoding="utf-8")
    header, *rows = text.split("\n")
    assert header.split("\t") == ["md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version",
                                  "is_latest", "priority", "docling_version", "source_url", "source_version",
                                  "title", "headings"]
    assert rows[-1] == "" and all(r.count("\t") == 13 for r in rows[:-1])
    paths = [r.split("\t")[0] for r in rows[:-1]]
    assert paths == sorted(paths) == [f"{W}/v1.0/ds.md.zst", f"{W}/v1.0/my notes.txt.zst", f"{W}/v1.0/sub/deep.md.zst"]


def test_originals_kept_byte_for_byte_and_read_only(corpus: Path, env: dict) -> None:
    st = json.loads(docrag(["stat", f"{W}/v1.0/my notes.txt.zst"], cfg(corpus), env).stdout)[0]
    raw = corpus / "store" / st["raw_path"]
    assert raw.read_bytes() == (corpus / "src/v1/my notes.txt").read_bytes()
    assert st["raw_path"].startswith(f"raw/acme/widget/v1.0-{st['raw_sha256'][:12]}/")
    if os.name != "nt":
        assert not raw.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


def test_stat_fields_and_versions(corpus: Path, env: dict) -> None:
    st = json.loads(docrag(["stat", f"{W}/v1.0/ds.md.zst"], cfg(corpus), env).stdout)[0]
    assert (st["category"], st["vendor"], st["tool"], st["version"], st["is_latest"]) == ("docs", "acme", "widget", "v1.0", False)
    assert st["title"] == "Widget Datasheet" and st["docling_version"] == ""
    assert st["versions"] == [{"version": "v1.0", "is_latest": False, "path": f"{W}/v1.0/ds.md.zst"},
                              {"version": "v2.0", "is_latest": True, "path": f"{W}/v2.0/ds.md.zst"}]


def test_latest_is_per_document(corpus: Path, env: dict) -> None:
    """v2.0 of ds.md supersedes only ds.md; the notes and the subfolder file in v1.0 stay latest."""
    out = docrag(["grep", "-l", "Vcc|note"], cfg(corpus), env).stdout.splitlines()
    assert out[0] == "3 matches in 3 files across 1 source"
    assert {l.split("] ", 1)[1] for l in out[1:]} == {f"{W}/v2.0/ds.md.zst", f"{W}/v1.0/my notes.txt.zst", f"{W}/v1.0/sub/deep.md.zst"}


def test_version_flags(corpus: Path, env: dict) -> None:
    c = cfg(corpus)
    assert "3.3 V" in docrag(["grep", "Vcc", "-V", "1.0"], c, env).stdout  # "1.0" matches v1.0
    assert "3.3 V" in docrag(["grep", "Vcc", "--version", "V1.0"], c, env).stdout
    both = docrag(["grep", "Vcc", "--all-versions"], c, env).stdout
    assert "3.3 V" in both and "5 V" in both and "(superseded)" in both


def test_not_latest_does_not_supersede(corpus: Path, env: dict) -> None:
    src = corpus / "src/old.md"
    src.write_text("# Old\nVcc 9 V\n", encoding="utf-8")
    assert add(corpus / "store", [src], corpus, env, version="0.9", extra=["--name", "ds.md", "--not-latest"]).returncode == 0
    st = json.loads(docrag(["stat", f"{W}/v2.0/ds.md.zst"], cfg(corpus), env).stdout)[0]
    assert [(v["version"], v["is_latest"]) for v in st["versions"]] == [("v0.9", False), ("v1.0", False), ("v2.0", True)]


def test_reingest_conflict_and_replace(corpus: Path, env: dict) -> None:
    src = corpus / "src/v1/my notes.txt"
    store = corpus / "store"
    same = add(store, [src], corpus, env)
    assert same.returncode == 0 and json.loads(same.stdout)["results"][0]["status"] == "already_ingested"
    old_raw = store / json.loads(docrag(["stat", f"{W}/v1.0/my notes.txt.zst"], cfg(corpus), env).stdout)[0]["raw_path"]
    src.write_text("changed\n", encoding="utf-8")
    r = add(store, [src], corpus, env)
    assert r.returncode == 3 and "pass --replace" in r.stderr
    assert add(store, [src], corpus, env, extra=["--replace"]).returncode == 0
    assert docrag(["read", f"{W}/v1.0/my notes.txt.zst"], cfg(corpus), env).stdout.splitlines()[1] == "1: changed"
    assert not old_raw.exists()
    archived = store / "archive" / old_raw.relative_to(store / "raw")
    assert archived.read_bytes() == b"note one\r\nline two\n"
    assert not old_raw.parent.exists()  # emptied folders are removed


def test_read_line_ranges_and_spaces(corpus: Path, env: dict) -> None:
    c = cfg(corpus)
    one = docrag(["read", f"{W}/v1.0/my notes.txt.zst:2"], c, env).stdout.splitlines()
    assert one == [f"--- {W}/v1.0/my notes.txt.zst [acme/widget v1.0 (latest)] (lines 2-2 of 2) ---", "2: line two"]
    rng = docrag(["read", f"{W}/v2.0/ds.md.zst:3-4"], c, env).stdout.splitlines()
    assert rng[1:] == ["3: <!-- page: 1 -->", "4: Pitch 0.4 mm"]
    assert docrag(["read", f"{W}/v1.0/sub/deep.md.zst:2"], c, env).stdout.splitlines()[1] == "2: Vcc 1.8 V in deep"


def test_figure_note_from_caption_blockquote(corpus: Path, env: dict) -> None:
    out = docrag(["grep", "Pitch 0.4 mm shown"], cfg(corpus), env).stdout.splitlines()
    assert out[1].endswith(f"[figure: {W}/v2.0/ds_assets/fig_001.png | fig_001 (p.1): Outline]")


def test_grep_case_and_bad_regex(corpus: Path, env: dict) -> None:
    c = cfg(corpus)
    assert docrag(["grep", "pitch"], c, env).stdout.startswith("0 matches")
    assert docrag(["grep", "-i", "pitch"], c, env).stdout.startswith("2 matches")
    bad = docrag(["grep", "("], c, env)
    assert bad.returncode == 1 and "invalid regex" in bad.stderr


def test_find_sources_and_priority(corpus: Path, env: dict) -> None:
    c = cfg(corpus)
    assert docrag(["sources"], c, env).stdout.splitlines() == [
        "docs       acme/widget/v1.0 (latest, 3 docs)",
        "docs       acme/widget/v2.0 (latest, 1 doc)",
        "internal   acme/policy/v1.0 (latest, 1 doc)",
    ]
    hits = docrag(["grep", "-l", "Vcc|Shutdown"], c, env).stdout.splitlines()
    assert hits[1].endswith("internal/acme/policy/v1.0/policy.md.zst")  # internal outranks docs
    assert docrag(["find", "Policy"], c, env).stdout == "[acme/policy v1.0 (latest)] internal/acme/policy/v1.0/policy.md.zst\tPolicy\n"


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs POSIX permissions, non-root")
def test_unreadable_folders_are_skipped(corpus: Path, env: dict) -> None:
    locked = corpus / "store/md/internal"
    locked.chmod(0)
    try:
        c = cfg(corpus)
        for args in (["sources"], ["find", "Policy"], ["grep", "Shutdown"], ["ls"]):
            r = docrag(args, c, env)
            assert r.returncode == 0 and "policy" not in r.stdout.lower(), args
    finally:
        locked.chmod(0o755)


def test_search_index_written_by_python_read_by_rust(corpus: Path, env: dict) -> None:
    built = ingest(["index", "--md", str(corpus / "store/md")], corpus, env)
    assert built.returncode == 0, built.stderr
    assert len(json.loads(built.stdout)["indexed"]) == 3
    meta = json.loads((corpus / "store/md" / W / "v2.0/.docrag-index/meta.json").read_text())
    assert (meta["dim"], meta["model"]) == (256, "hash")
    off = cfg(corpus)  # search = false: not offered, even with an index on disk
    assert " search " not in docrag(["--help"], off, env).stdout
    on = cfg(corpus, search=True)
    assert " search " in docrag(["--help"], on, env).stdout
    out = docrag(["search", "Vcc electrical"], on, env).stdout.splitlines()
    # The hash test embedder collides, so only presence is meaningful here, not rank.
    assert out[0] == "5 results across 1 source"
    assert f"[acme/widget v2.0 (latest)] {W}/v2.0/ds.md.zst:5-9 ## Electrical" in out
    assert not any("/v1.0/ds.md" in l for l in out)  # superseded versions are left out by default
    stale = docrag(["search", "Vcc electrical"], on, {**env, "DOCRAG_EMBED_MODEL": "other"})
    assert stale.returncode != 0 or "0 results" in stale.stdout  # an index built with another model is ignored


def test_ingest_refreshes_index_when_search_is_on(corpus: Path, env: dict) -> None:
    c = cfg(corpus, search=True)
    assert ingest(["index", "--md", str(corpus / "store/md")], corpus, env).returncode == 0
    new = corpus / "src/zebra.md"
    new.write_text("# Zebra\nstriped zebra crossing\n", encoding="utf-8")
    r = ingest(["--config", str(c / "docrag.toml"), "add", str(new), "--vendor", "acme", "--tool", "widget", "--version", "2.0"], corpus, env)
    assert r.returncode == 0, r.stderr
    assert "zebra.md.zst:1-2 # Zebra" in docrag(["search", "striped zebra"], c, env).stdout
