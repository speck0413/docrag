"""The store contract (docs/STORE_FORMAT.md): what docrag-ingest writes, the Rust docrag reads back."""

from __future__ import annotations

import errno
import io
import json
import os
import stat
from pathlib import Path

import pytest

from conftest import add, docrag, ingest, png_bytes, write_cfg

W = "docs/acme/widget"


def cfg(work: Path, **kw) -> Path:
    return write_cfg(work, md=work / "store" / "md", **kw)


def test_manifest_matches_spec(corpus: Path) -> None:
    text = (corpus / "store/md" / W / "v1.0/manifest.tsv").read_text(encoding="utf-8")
    header, *rows = text.split("\n")
    assert header.split("\t") == ["md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version",
                                  "is_latest", "priority", "docling_version", "source_url", "source_version",
                                  "title", "headings", "md_sha256"]
    assert rows[-1] == "" and all(r.count("\t") == 14 for r in rows[:-1])
    paths = [r.split("\t")[0] for r in rows[:-1]]
    assert paths == sorted(paths) == [f"{W}/v1.0/ds.md.zst", f"{W}/v1.0/my notes.txt.zst", f"{W}/v1.0/sub/deep.md.zst"]


def test_originals_kept_byte_for_byte_and_read_only(corpus: Path, env: dict) -> None:
    st = json.loads(docrag(["stat", f"{W}/v1.0/my notes.txt.zst"], cfg(corpus, extra=f'allow_originals=["{W}"]'), env).stdout)[0]
    raw = corpus / "store" / st["raw_path"]
    assert raw.read_bytes() == (corpus / "src/v1/my notes.txt").read_bytes()
    assert st["raw_path"].startswith(f"raw/docs/acme/widget/v1.0-{st['raw_sha256'][:12]}/")
    if os.name != "nt":
        assert not raw.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


def test_stat_fields_and_versions(corpus: Path, env: dict) -> None:
    st = json.loads(docrag(["stat", f"{W}/v1.0/ds.md.zst"], cfg(corpus), env).stdout)[0]
    assert (st["category"], st["vendor"], st["tool"], st["version"], st["is_latest"]) == ("docs", "acme", "widget", "v1.0", False)
    assert st["title"] == "Widget Datasheet" and st["docling_version"].startswith("markdown-images-")
    assert st["versions"] == [{"version": "v1.0", "is_latest": False, "path": f"{W}/v1.0/ds.md.zst"},
                              {"version": "v2.0", "is_latest": True, "path": f"{W}/v2.0/ds.md.zst"}]


def test_latest_is_per_document(corpus: Path, env: dict) -> None:
    """v2.0 of ds.md supersedes only ds.md; the notes and the subfolder file in v1.0 stay latest."""
    out = docrag(["grep", "-l", "Vcc|note"], cfg(corpus), env).stdout.splitlines()
    assert out[0] == "3 matches in 3 files across 1 source"
    assert {l.split("] ", 1)[1] for l in out[1:]} == {f"{W}/v2.0/ds.md.zst", f"{W}/v1.0/my notes.txt.zst", f"{W}/v1.0/sub/deep.md.zst"}


def test_store_written_by_the_rust_writer(tmp_path: Path, env: dict) -> None:
    """writer = "rust" (`docrag writer-add`) writes the contract: the reader finds its manifests, versions, latest rows
    and read-only originals, and the Python writer continues the store."""
    src = tmp_path / "src"
    for v, volts in (("v1", "3.3 V"), ("v2", "5 V")):
        (src / v / "sub").mkdir(parents=True)
        (src / v / "ds.md").write_text(f"# Widget Datasheet\nVcc {volts}\n", encoding="utf-8")
    (src / "v1" / "my notes.txt").write_bytes(b"note one\r\nline two\n")
    (src / "v1" / "sub" / "deep.md").write_text("# Deep\nVcc 1.8 V in deep\n", encoding="utf-8")
    store = tmp_path / "store"
    roots = ["--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive")]
    for v in ("v1", "v2"):
        r = docrag(["writer-add", str(src / v), "--vendor", "acme", "--tool", "widget", "--version", v[1:] + ".0",
                    *roots, "--no-index"], tmp_path, env)
        assert r.returncode == 0, r.stderr
    header = (store / "md" / W / "v1.0/manifest.tsv").read_text(encoding="utf-8").split("\n")[0]
    assert header.split("\t")[:3] == ["md_path", "raw_path", "raw_sha256"]
    c = write_cfg(tmp_path, md=store / "md", extra=f'allow_originals=["{W}"]')
    st = json.loads(docrag(["stat", f"{W}/v1.0/my notes.txt.zst"], c, env).stdout)[0]
    assert st["is_latest"] is True and st["version"] == "v1.0"
    raw = store / st["raw_path"]
    assert raw.read_bytes() == b"note one\r\nline two\n"
    if os.name != "nt":
        assert not raw.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    out = docrag(["grep", "-l", "Vcc|note"], c, env).stdout.splitlines()
    assert {l.split("] ", 1)[1] for l in out[1:]} == {f"{W}/v2.0/ds.md.zst", f"{W}/v1.0/my notes.txt.zst",
                                                     f"{W}/v1.0/sub/deep.md.zst"}
    # The Python writer adds v3.0 to the store Rust wrote; the reader sees its latest row.
    (src / "v3").mkdir()
    (src / "v3" / "ds.md").write_text("# Widget Datasheet\nVcc 12 V\n", encoding="utf-8")
    assert add(store, [src / "v3" / "ds.md"], tmp_path, env, version="3.0").returncode == 0
    st = json.loads(docrag(["stat", f"{W}/v3.0/ds.md.zst"], c, env).stdout)[0]
    assert st["is_latest"] and [v["version"] for v in st["versions"]] == ["v1.0", "v2.0", "v3.0"]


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
    old_raw = store / json.loads(docrag(["stat", f"{W}/v1.0/my notes.txt.zst"], cfg(corpus, extra=f'allow_originals=["{W}"]'), env).stdout)[0]["raw_path"]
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
        "docs       acme/widget/v1.0 (latest, 2 docs)",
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
    built = ingest(["index"], write_cfg(corpus, md=corpus / "store/md"), env)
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
    assert ingest(["index"], c, env).returncode == 0
    new = corpus / "src/zebra.md"
    new.write_text("# Zebra\nstriped zebra crossing\n", encoding="utf-8")
    r = ingest(["--config", str(c / "docrag.toml"), "add", str(new), "--vendor", "acme", "--tool", "widget", "--version", "2.0"], corpus, env)
    assert r.returncode == 0, r.stderr
    assert "zebra.md.zst:1-2 # Zebra" in docrag(["search", "striped zebra"], c, env).stdout


def test_category_and_legacy_shared_original(tmp_path, env):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
    for legacy in (False, True):
        name = f"{legacy}.md"
        for cat in ("docs", "internal"):
            opts.category = cat
            res = store.ingest_file(md, raw, name, b"original", opts)
            src = tmp_path / res["raw_path"]
            if legacy:
                old = raw / src.relative_to(raw / cat)
                old.parent.mkdir(parents=True, exist_ok=True)
                if old.exists():
                    assert old.read_bytes() == src.read_bytes()
                    src.chmod(0o600)
                    src.unlink()
                else:
                    src.replace(old)
                folder = (md / res["path"]).parent
                rows = store.read_manifest(folder / "manifest.tsv")
                rows[res["path"]].raw_path = old.relative_to(tmp_path).as_posix()
                store.write_manifest(folder, rows)
        store.ingest_file(md, raw, name, b"new", opts)
        path = f"docs/a/b/v1/{name}.zst"
        info = json.loads(docrag(["stat", path], write_cfg(tmp_path, md=md, extra='allow_originals=["docs/a/b"]'), env).stdout)[0]
        assert (tmp_path / info["raw_path"]).read_bytes() == b"original"
        if legacy:
            assert (tmp_path / "archive" / old.relative_to(raw)).read_bytes() == b"original"


def test_compression_and_version_component(tmp_path, env):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v1", "v1", "1")
    def put(data):
        return store.ingest_file(md, raw, "x.md", data, opts)
    first = put(b"hello")["path"]
    opts.compress = False
    assert put(b"hello")["path"] == first
    with pytest.raises(store.ExistsError):
        put(b"other")
    opts.version = "2"
    second = put(b"other")["path"]
    info = json.loads(docrag(["stat", second], write_cfg(tmp_path, md=md), env).stdout)[0]
    assert [(v["path"], v["is_latest"]) for v in info["versions"]] == [(first, False), (second, True)]
    opts.replace = opts.compress = True
    put(b"new")
    assert not (md / second).exists()


@pytest.mark.parametrize("bad", ["C:/a.md", "d:abc.md", "a\nb.md", "a\tb.md", "aux.md", "COM1/x.md", "a./x.md", "a |b.md"])
def test_portable_paths(bad, tmp_path, serve):
    from docrag_ingest import store
    from test_handoff import upload, server_store
    with pytest.raises(ValueError):
        store.clean_rel_name(bad)
    srv = serve(server_store(tmp_path, allow_upload=True))
    assert srv.post("/v1/ingest", upload(bad, b"x"))[0] == 400
    for key in ("vendor", "version", "tool"):
        with pytest.raises(ValueError):
            store.check_opts(store.replace(store.IngestOpts("docs", "v", "t", "1"), **{key: "a/b"}))
        assert srv.post("/v1/ingest", upload("x.md", b"x", **{key: "a/b"}))[0] == 400


def test_pdf_figure_contract(tmp_path, env, monkeypatch):
    from types import SimpleNamespace as NS
    from PIL import Image
    from docrag_ingest import ingest as pipeline, store
    import pypdfium2
    name = "Board (Rev B) [µ]"
    src = tmp_path / (name + ".pdf")
    src.write_bytes(b"original")
    box = NS(l=1, b=2, r=3, t=4)
    pics = [NS(prov=[NS(page_no=1, bbox=NS(to_bottom_left_origin=lambda height: box))], self_ref=f"#/pictures/{i}",
               get_image=lambda d: Image.new("RGB", (100, 100)), caption_text=lambda d: "a [b] (c)") for i in (0, 1)]
    calls = []
    def convert(path):
        if Path(path) != src:
            src.write_bytes(b"changed")
        assert Path(path).read_bytes() == b"original"
        return NS(status="success", document=NS(pictures=pics, pages={1: 1},
                              iterate_items=lambda **kw: [(pic, 1) for pic in pics],
                              export_to_markdown=lambda **kw: "<!-- image -->\n<!-- image -->"))
    monkeypatch.setattr(pipeline, "_converter", lambda _: NS(convert=convert))
    text = NS(get_text_bounded=lambda **kw: "PinX", close=lambda: calls.append("text"))
    page = NS(get_height=lambda: 100, get_textpage=lambda: text, close=lambda: calls.append("page"))
    class PDF:
        def __getitem__(self, i):
            calls.append(i)
            return page
        def close(self):
            calls.append("pdf")
    monkeypatch.setattr(pypdfium2, "PdfDocument", lambda _: PDF())
    md = tmp_path / "md"
    res = pipeline.ingest_path(md, tmp_path / "raw", src.name, src, store.IngestOpts("docs", "a", "b", "1"))
    assert calls == [0, "text", "page", "pdf"]
    assert (tmp_path / res["raw_path"]).read_bytes() == b"original"
    out = docrag(["grep", "PinX"], write_cfg(tmp_path, md=md), env).stdout
    assert f"{name}_assets/fig_001.png | fig_001 (p.1): a [b] (c)" in out
    assert "> [text in figure, from the PDF: PinX]" in out
    monkeypatch.setattr(pypdfium2, "PdfDocument", lambda _: 1/0)
    src.write_bytes(b"original")
    assert "fig_001" in pipeline.convert_document(src, tmp_path, "x.md")[0]


def test_stale_partial_and_retry(tmp_path, env, serve):
    from docrag_ingest import ingest as pipeline, store
    md = tmp_path / "md"
    src = tmp_path / "x.md"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
    def put(index):
        return pipeline.ingest_path(md, tmp_path / "raw", src.name, src, opts, index=index)
    src.write_text("old")
    put(True)
    c = write_cfg(tmp_path, md=md, search=True)
    srv = serve(c)
    remote = write_cfg(tmp_path / "client", url=srv.url)
    src.write_text("new")
    put(False)
    for fault in ("stale", "truncated"):
        if fault == "truncated":
            next(md.rglob("vectors.f32")).write_bytes(b"")
        assert not srv.get("/v1/health")[1]["search"]
        for client in (c, remote):
            r = docrag(["search", "old"], client, env)
            assert r.returncode and "index" in r.stderr
        assert put(True)["status"] == "already_ingested"
        assert "new" in docrag(["search", "new"], remote, env).stdout


def test_interrupted_index_publication_and_legacy(tmp_path, env, monkeypatch):
    from docrag_ingest import ingest as pipeline, search, store
    md = tmp_path / "md"
    src = tmp_path / "x.md"
    src.write_text("# Zebra")
    options = store.IngestOpts("docs", "a", "t", "1", replace=True)
    def add_indexed():
        return pipeline.ingest_path(md, tmp_path / "raw", "x.md", src, options, index=True)
    add_indexed()
    c = write_cfg(tmp_path, md=md, search=True)
    meta = next(md.rglob("meta.json"))
    legacy = json.loads(meta.read_bytes())
    for k in ("vectors_sha256", "chunks_sha256"):
        del legacy[k]
    meta.write_text(json.dumps(legacy))
    assert "Zebra" in docrag(["search", "Zebra"], c, env).stdout
    publish = store.atomic_write
    def fault(path, data, *args):
        if path.name == "vectors.f32":
            raise OSError("interrupted")
        publish(path, data, *args)
    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic_write", fault)
        with pytest.raises(OSError, match="interrupted"):
            search.index_store(md)
    assert docrag(["search", "Zebra"], c, env).returncode == 1
    assert add_indexed()["status"] == "already_ingested"
    assert "Zebra" in docrag(["search", "Zebra"], c, env).stdout


@pytest.mark.skipif(os.name == "nt", reason="creating directory symlinks requires extra privileges on Windows")
def test_writer_rejects_symlink_destinations(tmp_path):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    outside = tmp_path / "outside"
    outside.mkdir()
    for root in (md, raw):
        root.mkdir(exist_ok=True)
        link = root / "docs"
        link.symlink_to(outside)
        with pytest.raises(ValueError, match="destination"):
            store.ingest_file(md, raw, "a.md", b"hello", store.IngestOpts("docs", "a", "t", "1"))
        link.unlink()
        assert not list(outside.iterdir())


def test_format_upgrade_and_unknown_marker(tmp_path, env):
    from docrag_ingest import store, search

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "acme", "widget", "1")
    result = store.ingest_file(md, raw, "a.md", b"legacy", opts)
    marker = md / ".docrag-format"
    assert marker.read_bytes() == b"0.4.0\n"
    with pytest.raises(FileExistsError):
        (md / ".ingest.lock").mkdir()  # 0.3.0 directory-lock acquisition
    marker.unlink()
    assert "legacy" in docrag(["read", result["path"]], write_cfg(tmp_path, md=md), env).stdout
    store.ingest_file(md, raw, "a.md", b"legacy", opts)
    assert marker.is_file()
    marker.write_bytes(b"future")
    with pytest.raises(ValueError, match="format"):
        store.ingest_file(md, raw, "b.md", b"new", opts)
    with pytest.raises(ValueError, match="format"):
        search.index_store(md)


@pytest.mark.parametrize("folder", ["manifest.tsv", "MANIFEST.TSV", "a.md.zst", "a.md"])
def test_destination_collision_does_not_poison_store(tmp_path, folder):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", compress=folder != "a.md")
    if folder.lower() == "manifest.tsv":
        bad = folder + "/x.md"
    else:
        store.ingest_file(md, raw, folder + "/x.md", b"first", opts)
        bad = "a.md"
    with pytest.raises(ValueError, match="Reserved|collision|as a document and as a folder"):
        store.ingest_file(md, raw, bad, b"second", opts)
    assert not (md / ".pending.json").exists()
    assert store.ingest_file(md, raw, "ok.md", b"ok", opts)["status"] == "ingested"


@pytest.mark.skipif(os.name == "nt", reason="POSIX read permissions")
def test_private_original_retry_repair_and_archive(tmp_path):
    from docrag_ingest import store

    opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
    def put(data):
        return store.ingest_file(tmp_path / "md", tmp_path / "raw", "private.md", data, opts)
    mask = os.umask(0o077)
    try:
        row = put(b"private")
    finally:
        os.umask(mask)
    path = tmp_path / row["raw_path"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o400
    for data in (b"private", b"corrupt"):
        path.chmod(0o600)
        path.write_bytes(data)
        put(b"private")
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
    put(b"new")
    archive = tmp_path / row["raw_path"].replace("raw/", "archive/")
    assert stat.S_IMODE(archive.stat().st_mode) == 0o400


@pytest.mark.parametrize("fault", ["missing", "corrupt", "archive"])
def test_archive_failure_precedes_publication(tmp_path, fault):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True, compress=False)
    old = store.ingest_file(md, raw, "a.md", b"old", opts)
    original = tmp_path / old["raw_path"]
    original.chmod(0o600)
    if fault == "missing":
        original.unlink()
    elif fault == "corrupt":
        original.write_bytes(b"corrupt")
    else:
        (tmp_path / "archive/docs").write_bytes(b"obstacle")
    with pytest.raises((OSError, ValueError)):
        store.ingest_file(md, raw, "a.md", b"new", opts)
    assert not (md / ".pending.json").exists()
    assert (md / old["path"]).read_bytes() == b"old"
    assert store.load_all_manifests(md)[old["path"]].raw_sha256 == old["raw_sha256"]
    store.ingest_file(md, raw, "other.md", b"fine", opts)


def test_retire_figures_on_text_replacement(tmp_path, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
    def convert(stage, name):
        (stage / "a_assets").mkdir()
        (stage / "a_assets/fig_001.png").write_bytes(b"png")
        return "page", "test"
    first = store.ingest_file(md, raw, "a.pdf", b"pdf", opts, convert)
    assets = (md / first["path"]).parent / "a_assets"
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("interrupted")
        patch.setattr(store, "write_manifest", fail)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "a.md", b"text", opts)
    store.ingest_file(md, raw, "a.md", b"text", opts)
    assert not assets.exists()
    store.ingest_file(md, raw, "a.pdf", b"pdf", opts, convert)
    assert (assets / "fig_001.png").read_bytes() == b"png"


def test_replay_revalidates_archived_copy(tmp_path, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
    old = store.ingest_file(md, raw, "a.md", b"before", opts)
    archive = tmp_path / old["raw_path"].replace("raw/", "archive/")
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("interrupted")
        patch.setattr(store, "retire_raw", fail)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "a.md", b"after", opts)
    archive.chmod(0o600)
    archive.unlink()
    store.ingest_file(md, raw, "other.md", b"fresh", opts)
    assert archive.read_bytes() == b"before"
    assert not (tmp_path / old["raw_path"]).exists()


@pytest.mark.parametrize(("md", "raw"), [("md", "archive"), ("md", "md/raw"), ("raw/md", "raw"),
                                         ("archive/md", "raw"), ("md", "md")])
def test_overlap_rejected_before_store_creation(tmp_path, md, raw):
    from docrag_ingest import store
    with pytest.raises(ValueError, match="overlap"):
        store.ingest_file(tmp_path / md, tmp_path / raw, "a.md", b"new", store.IngestOpts("docs", "v", "t", "1"))
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="requires directory symlinks")
def test_archive_alias_preserves_only_copy(tmp_path):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
    result = store.ingest_file(md, raw, "x.md", b"first", opts)
    (tmp_path / "archive").rename(tmp_path / "saved-archive")
    (tmp_path / "archive").symlink_to(raw, target_is_directory=True)
    with pytest.raises(ValueError, match="overlap"):
        store.ingest_file(md, raw, "x.md", b"second", opts)
    assert (tmp_path / result["raw_path"]).read_bytes() == b"first"


@pytest.mark.parametrize("old_zst,new_zst", [(False, False), (True, False), (False, True), (True, True)])
def test_unmanifested_conflict_and_replay(tmp_path, env, monkeypatch, old_zst, new_zst):
    import zstandard
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    path = "docs/v/t/v1/sub/x.md" + (".zst" if old_zst else "")
    original = md / path
    original.parent.mkdir(parents=True)
    data = zstandard.ZstdCompressor().compress(b"before") if old_zst else b"before"
    original.write_bytes(data)
    opts = store.IngestOpts("docs", "v", "t", "1", compress=new_zst)
    with pytest.raises(store.ExistsError):
        store.ingest_file(md, raw, "sub/x.md", b"after", opts)
    assert original.read_bytes() == data
    opts.replace = True
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("interrupted")
        patch.setattr(store, "write_manifest", fail)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "sub/x.md", b"after", opts)
    assert store.clean_stages(md, raw) == 0
    result = store.ingest_file(md, raw, "sub/x.md", b"after", opts)
    assert result["status"] == "already_ingested"
    assert "after" in docrag(["read", result["path"]], write_cfg(tmp_path, md=md), env).stdout
    archived = tmp_path / "archive/.unmanifested" / store.sha256_hex(data) / path
    assert archived.read_bytes() == data and not archived.stat().st_mode & 0o222
    assert original.exists() == (old_zst == new_zst)


@pytest.mark.skipif(os.name == "nt", reason="legacy POSIX device filename")
@pytest.mark.parametrize("remote", [False, True])
def test_manifested_legacy_device(tmp_path, env, serve, remote):
    from docrag_ingest import store, search
    md, raw = tmp_path / "md", tmp_path / "raw"
    folder = md / "docs/v/t/v1"
    folder.mkdir(parents=True)
    data = b"historic"
    sha = store.sha256_hex(data)
    path = "docs/v/t/v1/aux.md"
    row = store.Meta(path, f"raw/v/t/v1-{sha[:12]}/aux.md", sha, "docs", "v", "t", "v1")
    (md / path).write_bytes(data)
    store.atomic_write(tmp_path / row.raw_path, data, sha)
    store.write_manifest(folder, {path: row})
    config = write_cfg(tmp_path, md=md, search=True)
    assert "historic" in docrag(["read", path], config, env).stdout
    opts = store.IngestOpts("docs", "v", "t", "2")
    store.ingest_file(md, raw, "normal.md", b"new", opts)
    search.index_store(md)
    assert path in docrag(["search", "historic"], config, env).stdout
    with pytest.raises(ValueError, match="invalid file name"):
        store.ingest_file(md, raw, "aux.md", data, opts)
    (folder / "nul.md").write_bytes(data)
    assert "not found" in docrag(["read", "docs/v/t/v1/nul.md"], config, env).stdout
    if remote:
        config = write_cfg(tmp_path / "remote", url=serve(config).url)
    for cmd in (["grep", "historic"], ["find", "aux"], ["ls"], ["search", "historic"]):
        hit = docrag([*cmd, path], config, env)
        assert hit.returncode == 0 and "aux.md" in hit.stdout, hit
        assert docrag([*cmd, "docs/v/t/v1/nul.md"], config, env).returncode


def test_search_detects_changed_conversion(tmp_path, env):
    from docrag_ingest import store, search
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
    def put(data, text):
        store.ingest_file(md, tmp_path / "raw", "a.pdf", data, opts, lambda *_: ("# Same\n" + text, "test"))
    put(b"A", "old")
    search.index_store(md)
    vectors = next(md.rglob("vectors.f32"))
    previous = vectors.read_bytes()
    put(b"B", "interim")
    put(b"A", "zebra")
    config = write_cfg(tmp_path, md=md, search=True)
    assert "stale" in docrag(["search", "zebra"], config, env).stderr
    assert search.index_store(md) == (["docs/v/t/v1"], 0)
    assert vectors.read_bytes() != previous
    assert "a.md.zst" in docrag(["search", "zebra"], config, env).stdout
    assert search.index_store(md) == ([], 1)


def test_cleanup_abandoned_stages(tmp_path, env):
    from docrag_ingest import store
    md = tmp_path / "md"
    row = store.ingest_file(md, tmp_path / "raw", "x.md", b"safe", store.IngestOpts("docs", "v", "t", "1"))
    abandoned = (md / row["path"]).parent / ".ingest-stage.x1234567"
    abandoned.mkdir()
    current = abandoned.with_name(".ingest-stage." + "b" * 32)
    current.mkdir()
    (abandoned / ".doc").write_bytes(b"discard")
    (current / (".stage-" + "f" * 32)).touch()  # count the whole stage once
    staged = (tmp_path / row["raw_path"]).parent / (".stage-" + "a" * 32)
    staged.write_bytes(b"discard")
    keep = staged.parent / ".stage-other"
    keep.touch()
    result = ingest(["clean-stages"], write_cfg(tmp_path, md=md), env)
    assert json.loads(result.stdout) == {"removed": 3}
    assert not current.exists() and not abandoned.exists() and not staged.exists() and keep.exists()
    assert (tmp_path / row["raw_path"]).read_bytes() == b"safe" and (md / ".ingest.lock").exists()


def test_legacy_shared_raw_retained_after_replacement(tmp_path):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
    path = "docs/v/t/v1/note.md"
    original = b"shared"
    sha = store.sha256_hex(original)
    legacy = f"v/t/v1-{sha[:12]}/note.md"
    store.atomic_write(raw / legacy, original, sha)
    store.atomic_write(md / path, original)
    row = store.Meta(path, "raw/" + legacy, sha, "docs", "v", "t", "v1")
    store.write_manifest((md / path).parent, {path: row})
    store.ingest_file(md, raw, "note.md", b"replacement", opts)
    assert (raw / legacy).read_bytes() == (tmp_path / "archive" / legacy).read_bytes() == original


def test_overlap_blocks_sync_and_index_before_writing(tmp_path, env, monkeypatch):
    from docrag_ingest import sharepoint
    monkeypatch.setattr(sharepoint, "_graph_json", lambda *_: pytest.fail("Unexpected Graph call"))
    md = tmp_path / "md"
    with pytest.raises(ValueError, match="overlap"):
        sharepoint.pull_from_sharepoint("unused", token="unused", md_root=md, raw_root=md,
                                        category="docs", vendor="v", tool="t")
    assert not md.exists()
    md.mkdir()
    config = write_cfg(tmp_path, md=md)
    (config / "docrag.toml").write_text('[paths]\nmd_dir="md"\nraw_dir="archive"\narchive_dir="archive"')
    result = ingest(["index"], config, env)
    assert result.returncode and "overlap" in result.stderr and not list(md.iterdir())


def test_index_rechecks_conversion_before_publish(tmp_path, env, monkeypatch):
    from docrag_ingest import store, search
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False, replace=True)

    def put(raw, text):
        store.ingest_file(md, tmp_path / "raw", "a.pdf", raw, opts, lambda *_: ("# Title\n" + text, "test"))

    put(b"A", "first")
    original = search.Embedder.embed

    def concurrent_change(self, texts):
        put(b"B", "second")
        put(b"A", "changed")
        return original(self, texts)

    monkeypatch.setattr(search.Embedder, "embed", concurrent_change)
    with pytest.raises(ValueError, match="changed during indexing"):
        search.index_store(md)
    assert not list(md.rglob("meta.json"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX filenames")
def test_real_v030_names(tmp_path, env):
    """Byte snapshots from git show v0.3.0:src/docrag_ingest/store.py,
    ingest_file(..., name, b'legacy content', IngestOpts('docs','v','t',str(i),compress=i%2==0)).
    Separate versions keep the old writer from re-parsing unescaped TSV characters.
    """
    import base64
    from docrag_ingest import store, search

    fixture = Path(__file__).parent / "fixtures/v030-names.json"
    paths = []
    for rel, encoded in json.loads(fixture.read_bytes()).items():
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(encoded))
        if rel.startswith("md/") and not rel.endswith("manifest.tsv"):
            paths.append(rel[3:])
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "20")
    config = write_cfg(tmp_path, md=md, search=True)
    assert len(paths) == 13
    store.ingest_file(md, tmp_path / "raw", "normal.md", b"new", opts)
    search.index_store(md)
    grep = docrag(["grep", "-l", "legacy"], config, env)
    hits = docrag(["search", "legacy", "--limit", "20"], config, env)
    for path in paths:
        assert "legacy content" in docrag(["read", path], config, env).stdout, path
        assert path in grep.stdout
        assert path in docrag(["grep", "-l", "legacy", path], config, env).stdout, path
        assert path in hits.stdout, hits.stderr
        name = path.split("/", 4)[4].removesuffix(".zst")
        if name != "ユニコード.md":
            with pytest.raises(ValueError):
                store.ingest_file(md, tmp_path / "raw", name, b"test", opts)


def test_recover_on_another_mount(tmp_path, monkeypatch):
    from docrag_ingest import store
    first = tmp_path / "host1"
    opts = store.IngestOpts("docs", "v", "t", "1")
    real = store.recover

    def interrupt(*args, **kw):
        if kw.get("archive_verified"):
            raise OSError("interruption")
        real(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(store, "recover", interrupt)
        with pytest.raises(OSError, match="interruption"):
            store.ingest_file(first / "md", first / "raw", "a.md", b"text", opts)
    root = first.rename(tmp_path / "host2")
    with pytest.raises(ValueError, match="original raw"):
        store.clean_stages(root / "md", root / "wrong")
    store.clean_stages(root / "md", root / "raw")
    assert store.ingest_file(root / "md", root / "raw", "a.md", b"text", opts)["status"] == "already_ingested"


@pytest.mark.parametrize("second", ["raw", "other-raw"])
def test_exclusive_raw_and_archive(tmp_path, env, second):
    source = tmp_path / "a.md"
    source.write_bytes(b"first")
    def put(md, raw):
        return ingest(["add", str(source), "--md", md, "--raw", raw, "--archive", str(Path(raw).parent / "archive"), "--vendor", "v", "--tool", "t",
                       "--version", "1", "--replace"], tmp_path, env)
    first = put("one", "raw")
    original = tmp_path / json.loads(first.stdout)["results"][0]["raw_path"]
    assert len({(tmp_path / d / ".docrag-owner").read_text().split()[1] for d in ("one", "raw", "archive")}) == 1
    for data in (b"first", b"second"):
        source.write_bytes(data)
        denied = put("two", second)
        assert denied.returncode == 1 and "separate raw" in denied.stderr
        assert original.read_bytes() == b"first" and not list((tmp_path / "two").rglob("manifest.tsv"))
    assert put("two", "separate/raw").returncode == 0
    assert put("one", "raw").returncode == 0
    assert (tmp_path / "archive" / original.relative_to(tmp_path / "raw")).read_bytes() == b"first"


@pytest.mark.parametrize("damage", ["bad", "truncated", "empty"])
def test_corrupt_markdown_repair(tmp_path, env, damage):
    source = tmp_path / "a.md"
    source.write_bytes(b"first")
    config = write_cfg(tmp_path, md=tmp_path / "md")
    rel = json.loads(add(tmp_path, [source], config, env).stdout)["results"][0]["path"]
    doc = tmp_path / "md" / rel
    doc.write_bytes({"bad": b"garbage", "empty": b"", "truncated": doc.read_bytes()[:-1]}[damage])
    for command in (["grep", "first"], ["read", rel]):
        r = docrag(command, config, env)
        assert r.returncode == 1 and rel in r.stderr and "re-ingest" in r.stderr
    extra = [] if damage == "bad" else ["--replace"]
    assert add(tmp_path, [source], config, env, extra=extra).returncode == 0
    assert "1: first" in docrag(["read", rel], config, env).stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX legacy names")
def test_legacy_figure_citation(tmp_path, env):
    from docrag_ingest import store
    folder = tmp_path / "md/docs/v/t/v1"
    folder.mkdir(parents=True)
    rel = "docs/v/t/v1/Q&A?.md"
    row = store.Meta(rel, "raw/v/t/v1-111111111111/Q&A?.pdf", "1"*64, "docs", "v", "t", "v1",
                     docling_version="legacy")
    store.write_manifest(folder, {rel: row})
    (folder / "Q&A?.md").write_text("needle\n![fig_001](Q&A?_assets/fig_001.png)\n")
    c = write_cfg(tmp_path, md=tmp_path / "md")
    for stem in ("Q&A?", "other?"):
        fig = folder / (stem + "_assets/fig_001.png")
        fig.parent.mkdir()
        fig.write_bytes(png_bytes())
        path = fig.relative_to(tmp_path / "md").as_posix()
        result = docrag(["image", path], c, env)
        if stem == "Q&A?":
            assert path in docrag(["grep", "needle"], c, env).stdout
            cite, local = result.stdout.rstrip().split("\t")
            assert cite == path and Path(local).read_bytes() == fig.read_bytes()
            saved = docrag(["image", path, "-o", "export"], c, env)
            assert saved.returncode == 0 and (c / "export" / path).read_bytes() == fig.read_bytes()
        else:
            assert result.returncode == 1


def test_first_claim_race_and_cleanup(tmp_path, env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from docrag_ingest import store

    ready = Barrier(2)
    raw = tmp_path / "raw"
    def attempt(md):
        def convert(*_):
            ready.wait(timeout=10)
            return "body", "fake"
        try:
            store.ingest_file(md, raw, "a.pdf", b"pdf", store.IngestOpts("docs", "v", "t", "1"), convert)
            return True
        except ValueError as exc:
            assert "ownership mismatch" in str(exc)
            return False
    roots = [tmp_path / "one", tmp_path / "two"]
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(attempt, roots))
    assert sorted(outcomes) == [False, True]
    stage = raw / (".stage-" + "a" * 32)
    stage.write_bytes(b"live")
    with pytest.raises(ValueError, match="ownership mismatch"):
        store.clean_stages(roots[outcomes.index(False)], raw)
    assert stage.read_bytes() == b"live"
    assert store.clean_stages(roots[outcomes.index(True)], raw) == 1


def test_root_binding_and_deliberate_move(tmp_path, env):
    from docrag_ingest import store
    root = tmp_path / "old"
    md, raw = root / "md", root / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    first = store.ingest_file(md, raw, "a.md", b"first", opts)
    for m, r in ((md, root / "other"), (md, tmp_path / "wrong/raw"),
                 (root / "other", raw), (root / "other", root / "other-raw")):
        with pytest.raises(ValueError, match="ownership mismatch") as exc:
            store.ingest_file(m, r, "b.md", b"second", opts)
        assert all(str(x) in str(exc.value) for x in (m, r, r.parent / "archive"))
        assert not (r / ".docrag-owner").exists() or r == raw
    for folder in (md, raw, root / "archive"):
        marker = folder / ".docrag-owner"
        saved = marker.rename(folder / ".saved")
        with pytest.raises(ValueError, match="Restore"):
            store.validate_roots(md, raw)
        saved.rename(marker)
    store.clean_stages(md, raw)
    moved = root.rename(tmp_path / "new")
    store.ingest_file(moved / "md", moved / "raw", "b.md", b"second", opts)
    assert (moved / first["raw_path"]).read_bytes() == b"first"
    assert "2 matches" in docrag(["grep", "first|second"], write_cfg(moved, md=moved / "md"), env).stdout


def test_interrupted_publication_blocks_readers(tmp_path, env, monkeypatch):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    config = write_cfg(tmp_path, md=md)
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
    path = store.ingest_file(md, raw, "x.md", b"before", opts)["path"]
    with monkeypatch.context() as patch:
        def crash(*args):
            raise OSError("interrupted")
        patch.setattr(store, "write_manifest", crash)
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "x.md", b"after", opts)
    assert store.read_text_maybe_zst(md / path) == "after"
    for args in (["read", path], ["stat", path], ["grep", "after"], ["find", "x"], ["sources"], ["ls"], ["image", "x_assets/fig_001.png"]):
        result = docrag(args, config, env)
        assert result.returncode and "needs recovery" in result.stderr and "clean-stages" in result.stderr and not result.stdout
    store.clean_stages(md, raw)
    assert "after" in docrag(["read", path], config, env).stdout
    assert store.sha256_hex(b"after") in docrag(["stat", path], config, env).stdout


@pytest.mark.parametrize("existing", [False, True])
def test_onedrive_same_stem_names(tmp_path, env, monkeypatch, existing):
    from docrag_ingest import ingest as pipeline, sharepoint, store
    sync = tmp_path / "sync"
    sync.mkdir()
    md = tmp_path / "md"
    def convert(src, stage, name, **kw):
        assets = stage / (store.assets_stem(name) + "_assets")
        assets.mkdir()
        (assets / "fig_001.png").write_bytes(src.read_bytes())
        return src.read_text(), "fake"
    monkeypatch.setattr(pipeline, "convert_document", convert)
    def run():
        return sharepoint.sync_onedrive_folder(sync, md_root=md, raw_root=tmp_path / "raw",
            category="docs", vendor="v", tool="t", debounce_minutes=0)
    for ext in ("pdf", "docx", "md"):
        path = sync / ("report." + ext)
        path.write_text("needle " + ext)
        os.utime(path, (1000, 1000))
        if existing and ext == "pdf":
            assert run()["ingested"][0]["path"].endswith("/report.md.zst")
    result = run()
    assert not result["errors"] and not result["conflicts"]
    for _ in range(2):
        assert run()["unchanged"] == 3
    rows = store.load_all_manifests(md)
    expected = {"report.docx.md", "report.md", "report.md.md" if existing else "report.pdf.md"}
    assert {Path(p).stem for p in rows} == expected and len(rows) == 3
    assert all(m.is_latest for m in rows.values())
    assert "3 matches" in docrag(["grep", "needle"], write_cfg(tmp_path, md=md), env).stdout
    (sync / "report.md").unlink()
    (sync / "report.docx").unlink()
    assert run()["unchanged"] == 1


def test_bad_manifest_does_not_revive_history(corpus, env):
    c = cfg(corpus)
    folder = corpus / "store/md" / W / "v1.0"
    for data in (b"\xff", b"truncated", b""):
        (folder / "manifest.tsv").write_bytes(data)
        result = docrag(["grep", "Vcc"], c, env)
        assert result.returncode == 0 and "manifest.tsv" in result.stdout
        assert "5 V" in result.stdout and "3.3 V" not in result.stdout
        assert "manifest.tsv" in docrag(["read", f"{W}/v1.0/ds.md.zst"], c, env).stderr


@pytest.mark.parametrize("name", ["plain.md", "converted.pdf"])
def test_truncated_plain_repair(tmp_path, env, name):
    from docrag_ingest import store
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
    def put():
        return store.ingest_file(md, tmp_path / "raw", name, b"original", opts, lambda *_: ("converted", "test"))
    doc = md / put()["path"]
    original = doc.read_bytes()
    doc.write_bytes(original[:2])
    cfg = write_cfg(tmp_path, md=md)
    rel = doc.relative_to(md).as_posix()
    assert "checksum mismatch" in docrag(["read", rel], cfg, env).stderr
    assert put()["status"] == "ingested" and doc.read_bytes() == original
    assert put()["status"] == "already_ingested"


def test_legacy_first_claim_checks_originals(tmp_path, env):
    from docrag_ingest import store
    md = tmp_path / "md"
    path = "docs/v/t/v1/old.md"
    digest = store.sha256_hex(b"old")
    raw_path = f"raw/v/t/v1-{digest[:12]}/old.md"
    store.atomic_write(md / path, b"old")
    store.write_manifest((md / path).parent, {path: store.Meta(path, raw_path, digest, "docs", "v", "t", "v1")})
    opts = store.IngestOpts("docs", "v", "t", "1")
    with pytest.raises(ValueError, match="ownership mismatch"):
        store.ingest_file(md, tmp_path / "wrong/raw", "b.md", b"new", opts)
    assert not (md / ".docrag-owner").exists()
    store.atomic_write(tmp_path / raw_path, b"old", digest)
    assert store.ingest_file(md, tmp_path / "raw", "b.md", b"new", opts)["status"] == "ingested"


def test_replace_after_format_switch_keeps_every_original(tmp_path, env):
    from docrag_ingest import store

    md = tmp_path / "md"
    text, html = tmp_path / "x.md", tmp_path / "x.html"
    text.write_bytes(b"original")
    html.write_bytes(b"<html><body><p>HTML conversion</p></body></html>")

    def put(source, version, replace=False):
        result = add(tmp_path, [source], tmp_path, env, version=version, extra=["--replace"] if replace else [])
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["results"][0]

    first = put(text, "1")
    second = put(html, "2", True)
    retry = put(text, "1")
    assert retry["status"] == "already_ingested" and retry["path"] == first["path"]
    text.write_bytes(b"changed")
    changed = put(text, "1", True)
    rows = store.load_all_manifests(md)
    assert set(rows) == {first["path"], second["path"]} == {f"{W}/v{v}/x.md.zst" for v in (1, 2)}
    assert rows[changed["path"]].raw_sha256 == store.sha256_hex(b"changed")
    for row in rows.values():
        assert store.file_hash(tmp_path / row.raw_path) == row.raw_sha256
    assert (tmp_path / "archive" / first["raw_path"][4:]).read_bytes() == b"original"


def test_duplicate_row_protects_original(tmp_path, env):
    from dataclasses import replace
    from docrag_ingest import store

    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
    first = store.ingest_file(md, tmp_path / "raw", "x.md", b"old", opts)
    rows = store.load_all_manifests(md)
    path = first["path"]
    alias = path + ".md"
    rows[alias] = replace(rows[path], md_path=alias)
    (md / alias).write_bytes(b"old")
    store.write_manifest((md / path).parent, rows)
    store.ingest_file(md, tmp_path / "raw", "x.md", b"new", opts)
    assert (tmp_path / first["raw_path"]).read_bytes() == b"old"
    assert all(store.file_hash(tmp_path / m.raw_path) == m.raw_sha256 for m in store.load_all_manifests(md).values())


@pytest.mark.parametrize("compressed", [False, True])
def test_converted_checksum_read_index_search_and_repair(tmp_path, env, compressed):
    import zstandard as zstd
    from docrag_ingest import store, search

    md = tmp_path / "md"
    cfg = write_cfg(tmp_path, md=md, search=True)
    opts = store.IngestOpts("docs", "v", "t", "1", compress=compressed, replace=True)

    def put():
        return store.ingest_file(md, tmp_path / "raw", "x.pdf", b"intact", opts, lambda *_: ("12 V", "fake"))

    rel = put()["path"]
    path = md / rel
    assert store.load_all_manifests(md)[rel].md_sha256 == store.sha256_hex(b"12 V")
    search.index_store(md)
    if compressed:
        frame = path.read_bytes()
        assert zstd.get_frame_parameters(frame).has_checksum
        path.write_bytes(frame.replace(b"12 V", b"92 V"))
        assert "zstd error" in docrag(["read", rel], cfg, env).stderr
        path.write_bytes(zstd.ZstdCompressor(write_checksum=True).compress(b"92 V"))
    else:
        path.write_bytes(b"92")
        store.plain_checksum(path, rel).unlink()
    for cmd in (["read", rel], ["search", "92"]):
        result = docrag(cmd, cfg, env)
        assert result.returncode and "checksum mismatch" in result.stderr and not result.stdout
    failed = ingest(["index"], cfg, env)
    assert failed.returncode and "checksum mismatch" in failed.stderr
    assert put()["status"] == "ingested"
    assert "12 V" in docrag(["read", rel], cfg, env).stdout
    assert rel in docrag(["search", "12"], cfg, env).stdout


def test_legacy_plain_sidecar_also_checked_for_search(tmp_path, env):
    from docrag_ingest import store, search
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False)
    rel = store.ingest_file(md, tmp_path / "raw", "x.md", b"hello", opts)["path"]
    manifest = (md / rel).parent / "manifest.tsv"
    manifest.write_bytes(store.manifest_text(store.load_all_manifests(md), legacy=True).encode())
    cfg = write_cfg(tmp_path, md=md, search=True)
    search.index_store(md)
    assert rel in docrag(["search", "hello"], cfg, env).stdout
    store.plain_checksum(md / rel, rel).write_bytes(b"wrong")
    with pytest.raises(ValueError, match="checksum mismatch"):
        search.index_store(md)
    assert "checksum mismatch" in docrag(["search", "hello"], cfg, env).stderr


def test_version_aliases_conflict(tmp_path, env):
    source = tmp_path / "same.md"
    source.write_bytes(b"old")
    assert add(tmp_path, [source], tmp_path, env, version="1").returncode == 0
    source.write_bytes(b"new")
    for alias in ("V1", "v1"):
        assert add(tmp_path, [source], tmp_path, env, version=alias).returncode == 3
    assert add(tmp_path, [source], tmp_path, env, version="V1", extra=["--replace"]).returncode == 0
    result = docrag(["grep", "-V", "1", "old|new"], write_cfg(tmp_path, md=tmp_path / "md"), env)
    assert "new" in result.stdout and "old" not in result.stdout
    assert len(list((tmp_path / "md").rglob("manifest.tsv"))) == 1


@pytest.mark.parametrize("cleanup", [True, False])
def test_replay_initial_claim(tmp_path, env, monkeypatch, cleanup):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    write = store.atomic_write
    markers = []

    def interrupt(path, *args):
        if path.name == ".docrag-owner":
            markers.append(path)
            if len(markers) == 2:
                raise OSError("interrupted")
        write(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic_write", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "x.md", b"text", opts)
    saved = markers[0].read_bytes()
    for m, r in ((tmp_path / "other", raw), (md, tmp_path / "other/raw")):
        with pytest.raises(ValueError, match="ownership mismatch"):
            store.ingest_file(m, r, "x.md", b"text", opts)
    if cleanup:
        store.clean_stages(md, raw)
        assert not (md / ".claim.json").exists()
    store.ingest_file(md, raw, "x.md", b"text", opts)
    assert not (md / ".claim.json").exists()
    assert {(d / ".docrag-owner").read_bytes().split()[1] for d in (md, raw, tmp_path / "archive")} == {saved.split()[1]}


def test_listing_skips_bad_manifest_and_accepts_manifest_vendor(tmp_path, env):
    source = tmp_path / "a.md"
    source.write_bytes(b"healthy")
    for vendor in ("manifest.tsv", "broken"):
        assert add(tmp_path, [source], tmp_path, env, vendor=vendor).returncode == 0
    cfg = write_cfg(tmp_path, md=tmp_path / "md")
    assert "manifest.tsv/" in docrag(["ls", "docs"], cfg, env).stdout
    assert "Warning" not in docrag(["sources"], cfg, env).stdout
    (tmp_path / "md/docs/broken/widget/v1.0/manifest.tsv").write_bytes(b"bad")
    for cmd in (["sources"], ["find", "a.md"]):
        result = docrag(cmd, cfg, env)
        assert result.returncode == 0 and "manifest.tsv" in result.stdout
        assert "Warning" in result.stdout and "docs/broken/widget/v1.0/manifest.tsv" in result.stdout
    rows = json.loads(docrag(["sources", "--json"], cfg, env).stdout)
    assert len(rows) == 2 and rows[0]["vendor"] == "manifest.tsv" and "warning" in rows[1]


def test_replace_without_legacy_digest_reconverts(tmp_path, env):
    import zstandard as zstd
    from docrag_ingest import store

    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1")
    def put():
        return store.ingest_file(md, tmp_path / "raw", "x.pdf", b"original", opts, lambda *_: ("12 V", "test"))
    path = md / put()["path"]
    (path.parent / "manifest.tsv").write_bytes(store.manifest_text(store.load_all_manifests(md), legacy=True).encode())
    path.write_bytes(zstd.ZstdCompressor().compress(b"92 V"))
    opts.replace = True
    assert put()["status"] == "ingested" and store.read_text_maybe_zst(path) == "12 V"
    assert put()["status"] == "already_ingested"


def test_incomplete_reference_scan_retains_original(tmp_path, env, capsys):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
    first = store.ingest_file(md, raw, "x.md", b"one", opts)
    store.atomic_write(md / "docs/other/t/v1/manifest.tsv", b"damaged")
    store.ingest_file(md, raw, "x.md", b"two", opts)
    assert (tmp_path / first["raw_path"]).read_bytes() == b"one"
    assert "Keeping" in capsys.readouterr().err and not (md / ".pending.json").exists()


def test_version_spelling_and_alias_reuse(tmp_path, env):
    source = tmp_path / "datasheet.md"
    source.write_bytes(b"reading")
    for label in ("A", "a", "Va", "vA"):
        result = add(tmp_path, [source], tmp_path, env, version=label)
        assert result.returncode == 0, result.stderr
        row = json.loads(result.stdout)["results"][0]
        assert row["path"] == f"{W}/vA/datasheet.md.zst" and "/vA-" in row["raw_path"]
    cfg = write_cfg(tmp_path, md=tmp_path / "md")
    assert row["path"] in docrag(["grep", "reading", "-V", "va"], cfg, env).stdout
    assert len(list((tmp_path / "md").rglob("manifest.tsv"))) == 1


@pytest.mark.parametrize("compress", [False, True])
def test_repair_missing_conversion_figure(tmp_path, compress):
    from docrag_ingest import store
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=compress)

    def convert(stage, name):
        folder = stage / "my doc_assets"
        folder.mkdir()
        for i in (1, 3):
            (folder / f"fig_{i:03}.png").write_bytes(png_bytes())
        return "![fig_001](<my%20doc_assets/fig_001.png>)\n![fig_003 (p.2)](my doc_assets/fig_003.png)", "test"

    def put():
        return store.ingest_file(md, tmp_path / "raw", "sub/my doc.pdf", b"pdf", opts, convert)

    figure = (md / put()["path"]).parent / "my doc_assets/fig_003.png"
    assert put()["status"] == "already_ingested"
    figure.unlink()
    assert put()["status"] == "ingested"
    assert figure.read_bytes() == png_bytes()
    for damaged in (b"\x89PNG", png_bytes()[:-1], png_bytes()[:-12], png_bytes()[:33] + png_bytes()[-12:]):
        figure.write_bytes(damaged)
        assert put()["status"] == "ingested" and figure.read_bytes() == png_bytes()
    figure.write_bytes(b"stale")
    opts.reconvert = True
    assert put()["status"] == "ingested" and figure.read_bytes() == png_bytes()


def test_equal_bytes_changed_format(tmp_path):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
    data = b"<p>Same bytes</p>"
    first = store.ingest_file(md, raw, "a.md", data, opts)
    row = store.ingest_file(md, raw, "a.html", data, opts, lambda *_: ("Same bytes", "test"))
    assert row["status"] == "ingested" and row["path"] == first["path"]
    assert row["raw_path"].endswith("/a.html") and (tmp_path / row["raw_path"]).read_bytes() == data
    assert store.read_text_maybe_zst(md / row["path"]) == "Same bytes"
    assert not (tmp_path / first["raw_path"]).exists()
    assert (tmp_path / "archive" / first["raw_path"][4:]).read_bytes() == data


def test_stage_registered_before_creation(tmp_path, monkeypatch):
    from docrag_ingest import store
    md, job = tmp_path / "md", tmp_path / "job"
    job.mkdir()
    monkeypatch.setenv("DOCRAG_WRITER_TMP", str(job))
    mkdir = Path.mkdir
    observed = []

    def inspect(path, *args, **kwargs):
        if path.name.startswith(".ingest-stage.") and not path.exists():
            assert (job / "stage").read_text() == path.relative_to(md).as_posix()
            observed.append(path)
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", inspect)
    store.ingest_file(md, tmp_path / "raw", "file.md", b"doc", store.IngestOpts("docs", "v", "t", "1"))
    assert len(observed) == 1 and not observed[0].exists() and not (job / "stage").exists()


def test_misplaced_manifest_does_not_revive_history(corpus, env):
    folder = corpus / "store/md" / W
    (folder / "v1.0/manifest.tsv").write_bytes((folder / "v2.0/manifest.tsv").read_bytes())
    c = cfg(corpus)
    for args in (["grep", "Vcc"], ["find", "ds.md"], ["sources"]):
        result = docrag(args, c, env)
        assert result.returncode == 0 and "v1.0/manifest.tsv" in result.stdout
        assert "v2.0" in result.stdout and "3.3 V" not in result.stdout and "v1.0/ds.md" not in result.stdout
    assert docrag(["read", f"{W}/v1.0/ds.md.zst"], c, env).returncode == 1


def test_search_legacy_missing_document_checks_signature(tmp_path, env):
    from docrag_ingest import search, store
    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1")
    first, second = [store.ingest_file(md, tmp_path / "raw", name, b"needle", opts)["path"]
                     for name in ("first.md", "second.md")]
    folder = (md / first).parent
    (folder / "manifest.tsv").write_bytes(store.manifest_text(store.load_all_manifests(md), legacy=True).encode())
    search.index_store(md)
    meta_path = folder / ".docrag-index/meta.json"
    meta = json.loads(meta_path.read_bytes())
    assert meta["legacy_digests"][first] == store.sha256_hex(b"needle")
    (md / first).unlink()
    config = write_cfg(tmp_path, md=md, search=True)
    result = docrag(["search", "needle"], config, env)
    assert result.returncode == 0 and second in result.stdout and "Missing Markdown" in result.stdout
    meta["legacy_digests"][first] = "0" * 64
    meta_path.write_text(json.dumps(meta))
    assert "stale" in docrag(["search", "needle"], config, env).stderr


@pytest.mark.parametrize("damage", ["header", "row", "absent", "conflict", "both-absent"])
def test_incomplete_manifest_never_revives_superseded_version(tmp_path, env, damage):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    for version, data in [("1", b"92 V"), ("2", b"12 V")]:
        opts = store.IngestOpts("docs", "acme", "widget", version)
        store.ingest_file(md, raw, "manual.md", data, opts)
    folder = md / W / "v1"
    manifest = folder / "manifest.tsv"
    if damage == "row":
        store.ingest_file(md, raw, "other.md", b"healthy", store.IngestOpts("docs", "acme", "widget", "1"))
        header, _, other = manifest.read_bytes().splitlines(keepends=True)
        manifest.write_bytes(header + other)
    elif damage == "header":
        manifest.write_bytes(manifest.read_bytes().splitlines(keepends=True)[0])
    elif damage == "conflict":
        manifest.write_bytes(manifest.read_bytes().replace(b"\tfalse\t", b"\ttrue\t"))
    else:
        manifest.unlink()
        if damage == "both-absent":
            (md / W / "v2/manifest.tsv").unlink()
    config = write_cfg(tmp_path, md=md)
    path = f"{W}/v1/manual.md.zst"
    result = docrag(["grep", "V"], config, env)
    assert "92 V" not in result.stdout and "Incomplete manifest" in result.stdout + result.stderr
    if damage not in ("conflict", "both-absent"):
        assert result.returncode == 0 and "12 V" in result.stdout and "(latest)" in result.stdout
    row = json.loads(docrag(["stat", path], config, env).stdout)[0]
    assert not row["is_latest"] and "manifest" in row["warning"]
    read = docrag(["read", path], config, env)
    assert "92 V" in read.stdout and "(latest)" not in read.stdout and "Warning" in read.stdout
    for args in (["find", "manual"], ["sources"]):
        assert "Incomplete manifest" in docrag(args, config, env).stdout


@pytest.mark.parametrize("fault", ["priority", "prefix", "raw_upper", "md_upper"])
def test_manifest_validation_parity(tmp_path, env, fault):
    from docrag_ingest import store
    md = tmp_path / "md"
    store.ingest_file(md, tmp_path / "raw", "x.md", b"needle", store.IngestOpts("docs", "acme", "widget", "1"))
    path = md / W / "v1/manifest.tsv"
    header, line = path.read_bytes().splitlines()
    fields = line.split(b"\t")
    if fault == "priority":
        fields[8] = b"9.0"
    elif fault == "prefix":
        fields[1] = fields[1].replace(fields[2][:12], b"0" * 12)
    else:
        i = 2 if fault == "raw_upper" else 14
        fields[i] = fields[i].upper()
    path.write_bytes(header + b"\n" + b"\t".join(fields) + b"\n")
    with pytest.raises(ValueError):
        store.read_manifest(path)
    result = docrag(["grep", "needle"], write_cfg(tmp_path, md=md), env)
    assert result.returncode == 1 and "manifest.tsv" in result.stderr and not result.stdout
    if fault == "priority":
        assert "priority" in result.stderr


def test_find_reports_unreadable_markdown(corpus, env):
    (corpus / "store/md" / W / "v2.0/ds.md.zst").write_bytes(b"garbage")
    result = docrag(["find", "ds.md"], cfg(corpus), env)
    assert "Warning: Cannot read" in result.stdout and "v2.0/ds.md.zst" in result.stdout
    assert "(latest)" not in result.stdout and "superseded" not in result.stdout
    history = docrag(["find", "ds.md", "--all-versions"], cfg(corpus), env)
    assert "v1.0 (superseded)" in history.stdout


def test_grep_distinguishes_missing_version_from_no_match(corpus, env):
    c = cfg(corpus)
    miss = docrag(["grep", "absent", "-V", "2.0"], c, env)
    assert miss.returncode == 0 and "0 matches" in miss.stdout
    bad = docrag(["grep", "absent", "-V", "Z"], c, env)
    assert bad.returncode == 1 and "Z" in bad.stderr and "sources" in bad.stderr
    partial = docrag(["grep", "Vcc", "-V", "2.0,Z"], c, env)
    assert "5 V" in partial.stdout and "Warning" in partial.stdout and "Z" in partial.stdout


def test_case_collisions_across_publications(tmp_path, env):
    from docrag_ingest import store
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "acme", "widget", "1")
    first = store.ingest_file(md, raw, "doc/A.md", b"first", opts)
    for opts.compress in (True, False):
        with pytest.raises(ValueError, match="case"):
            store.ingest_file(md, raw, "doc/a.md", b"second", opts)
    assert store.read_text_maybe_zst(md / first["path"]) == "first"
    assert len(store.load_all_manifests(md)) == 1


def test_search_rejects_conflicting_latest_claims(corpus, env):
    md = corpus / "store/md"
    assert ingest(["index"], write_cfg(corpus, md=md), env).returncode == 0
    path = md / W / "v1.0/manifest.tsv"
    path.write_bytes(path.read_bytes().replace(b"\tfalse\t", b"\ttrue\t"))
    for paths in ([], [W + "/v2.0"], [W + "/v2.0/ds.md"]):
        result = docrag(["search", "Vcc", *paths], cfg(corpus, search=True), env)
        assert "conflicting latest" in result.stderr and not result.stdout


def test_only_legacy_stores_infer_lone_latest(tmp_path, env):
    from docrag_ingest import store
    md = tmp_path / "md"
    rel = f"{W}/v1/note.md"
    store.atomic_write(md / rel, b"legacy")
    config = write_cfg(tmp_path, md=md)
    assert "(latest)" in docrag(["grep", "legacy"], config, env).stdout
    store.ingest_file(md, tmp_path / "raw", "doc.md", b"healthy", store.IngestOpts("docs", "v", "t", "1"))
    result = docrag(["grep", "legacy"], config, env)
    assert "Incomplete manifest" in result.stdout and "(latest)" not in result.stdout


def test_graph_identity_is_store_scoped_and_private(tmp_path, env, monkeypatch):
    from docrag_ingest import sharepoint, store
    md = tmp_path / "md"
    item = {"id": "first", "name": "manual.md", "parentReference": {"driveId": "drive"}}
    monkeypatch.setattr(sharepoint, "_graph_json", lambda *_: item)
    monkeypatch.setattr(sharepoint, "_graph_download", lambda url, token, dest: dest.write_bytes(b"original"))
    opts = dict(token="fake", md_root=md, raw_root=tmp_path / "raw", category="docs",
                vendor="acme", tool="widget", backfill=False)
    first = sharepoint.pull_from_sharepoint("https://sp/file", **opts)
    assert len(first["ingested"]) == 1
    owners = md / ".sharepoint_items.json"
    assert json.loads(owners.read_bytes()) == {"docs\tacme\twidget\tmanual.md": ["drive", "first"]}
    client = write_cfg(tmp_path, md=md)
    assert owners.name not in docrag(["ls"], client, env).stdout
    local = store.IngestOpts("docs", "acme", "widget", first["ingested"][0]["version"])
    (md / first["ingested"][0]["path"]).unlink()
    assert store.ingest_file(md, tmp_path / "raw", "manual.md", b"original", local)["status"] == "ingested"
    local.version = "other"
    with pytest.raises(ValueError, match="SharePoint"):
        store.ingest_file(md, tmp_path / "raw", "manual.md", b"unrelated", local)
    with pytest.raises(ValueError, match="SharePoint"):
        store.ingest_file(md, tmp_path / "raw", "MANUAL.md", b"unrelated", local)
    item["id"] = "second"
    item["name"] = "MANUAL.md"
    report = sharepoint.pull_from_sharepoint("https://sp/file", state_path=tmp_path / "other.json", **opts)
    assert report["errors"] and not report["already_ingested"]
    assert len(store.load_all_manifests(md)) == 1


@pytest.mark.parametrize("second", ["same.md", "SAME.md"])
def test_batch_rejects_duplicate_names_before_first_publish(tmp_path, env, second):
    paths = [tmp_path / "one/same.md", tmp_path / "two" / second]
    for path in paths:
        path.parent.mkdir()
        path.write_text(path.parent.name)
    result = add(tmp_path, paths, tmp_path, env, extra=["--replace"])
    assert result.returncode == 1 and "retry" in result.stderr
    assert json.loads(result.stdout)["results"] == [] and not (tmp_path / "raw").exists()


def test_concurrent_conversions_recheck_names_across_versions(tmp_path, env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    started, resume = Event(), Event()
    names = []

    def convert(stage, name):
        names.append(name)
        started.set()
        assert resume.wait(10)
        assets = store.assets_stem(name) + "_assets"
        (stage / assets).mkdir()
        (stage / assets / "fig_001.png").write_bytes(png_bytes())
        return f"needle HTML\n![figure]({assets}/fig_001.png)", "test"

    def opts(version):
        return store.IngestOpts("docs", "acme", "widget", version, markdown_name="manual.md")

    with ThreadPoolExecutor() as pool:
        pending = pool.submit(store.ingest_file, md, raw, "manual.html", b"html", opts("1"), convert)
        try:
            assert started.wait(10)
            store.ingest_file(md, raw, "manual.md", b"needle text", opts("2"))
        finally:
            resume.set()
        result = pending.result()
    assert names == ["manual.md.zst", "manual.html.md.zst"]
    assert (md / result["path"]).parent.joinpath("manual.html_assets/fig_001.png").is_file()
    answer = docrag(["grep", "needle"], write_cfg(tmp_path, md=md), env)
    assert "needle HTML" in answer.stdout and "needle text" in answer.stdout
    assert not list(md.rglob(".ingest-stage.*"))


def test_scoped_grep_warns_when_damaged_folder_has_no_markdown(corpus, env):
    folder = corpus / "store/md" / W / "v2.0"
    (folder / "manifest.tsv").write_bytes(b"corrupt")
    (folder / "ds.md.zst").unlink()
    config = cfg(corpus)
    warning = f"Cannot read {W}/v2.0/manifest.tsv"
    assert warning in docrag(["find", "missing"], config, env).stdout
    for scope in [W, W + "/v2.0", W + "/v2.0/sub"]:
        result = docrag(["grep", "missing", scope], config, env)
        assert warning in result.stdout + result.stderr
    other = docrag(["grep", "missing", "internal"], config, env)
    assert warning not in other.stdout + other.stderr


def test_image_requires_complete_png(tmp_path, env):
    rel = f"{W}/v1/a_assets/fig_001.png"
    fig = tmp_path / "md" / rel
    fig.parent.mkdir(parents=True)
    config = write_cfg(tmp_path, md=tmp_path / "md")
    data = png_bytes()
    for bad in (data[:4], data[:-1], data[:-12], data[:33] + data[-12:], data[:43] + b"!" + data[44:]):
        fig.write_bytes(bad)
        result = docrag(["image", rel], config, env)
        assert result.returncode == 1 and "PNG" in result.stderr + result.stdout
    fig.write_bytes(data)
    assert docrag(["image", rel], config, env).returncode == 0


def test_missing_config_shows_working_md_position(tmp_path, env):
    result = docrag(["sources"], tmp_path, env)
    assert result.returncode == 1 and "docrag sources --md /store/md" in result.stderr
    (tmp_path / "md").mkdir()
    assert docrag(["sources", "--md", "md"], tmp_path, env).returncode == 0


def test_casefolded_history_and_duplicate_latest_warning(tmp_path, env):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    config = write_cfg(tmp_path, md=md)
    def publish(version, name, body):
        opts = store.IngestOpts("docs", "acme", "widget", version, compress=version != "2")
        return store.ingest_file(md, raw, name, body, opts)["path"]

    first = publish("1", "Sub/Straße.md", b"needle obsolete")
    second = publish("2", "sub/STRASSE.md", b"needle current")
    assert second == f"{W}/v2/Sub/Straße.md"
    rows = store.load_all_manifests(md)
    assert store.source_name(rows[second]) == "sub/STRASSE.md"
    assert [m.md_path for m in rows.values() if m.is_latest] == [second]
    result = docrag(["grep", "needle"], config, env)
    assert "current" in result.stdout and "obsolete" not in result.stdout
    assert len(json.loads(docrag(["stat", first], config, env).stdout)[0]["versions"]) == 2

    # Recreate the two spellings and latest claims left by an older writer.
    old = rows[first]
    old.is_latest = True
    old.md_path = first.replace("Straße", "STRASSE")
    (md / first).rename(md / old.md_path)
    store.write_manifest(md / W / "v1", {old.md_path: old})
    check = docrag(["find", "."], config, env)
    assert "conflicting latest versions" in check.stdout
    assert old.md_path in check.stdout and second in check.stdout
    third = publish("3", "sub/strasse.md", b"needle repaired")
    assert [m.md_path for m in store.load_all_manifests(md).values() if m.is_latest] == [third]
    assert "conflicting latest" not in docrag(["find", "."], config, env).stdout


def test_batch_manifest_work_and_replay(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import cli, store

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
    src = tmp_path / "input"
    src.mkdir()
    for n in range(300):
        (src / f"{n}.txt").write_bytes(b"x")
    args = ["add", "input", "--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "a", "--tool", "b", "--version"]
    parsed, written = [], []
    parse, write = store.parse_manifest, store.write_manifest

    def count_parse(text):
        rows = parse(text)
        parsed.append(len(rows))
        return rows

    def count_write(folder, rows):
        written.append(len(rows))
        write(folder, rows)

    monkeypatch.setattr(store, "parse_manifest", count_parse)
    monkeypatch.setattr(store, "write_manifest", count_write)
    for version in ("1", "2"):
        assert cli.run(args + [version]) == 0
        assert len(json.loads(capsys.readouterr().out)["results"]) == 300
    assert parsed == [300]
    assert written == [300, 300, 300]

    def interrupt(folder, rows):
        write(folder, rows)
        raise OSError("interrupted")

    monkeypatch.setattr(store, "write_manifest", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        cli.run(args + ["3"])
    assert json.loads(capsys.readouterr().out)["results"] == []
    monkeypatch.setattr(store, "write_manifest", write)
    md = tmp_path / "md"
    assert store.clean_stages(md, tmp_path / "raw") == 0
    rows = store.load_all_manifests(md)
    assert len(rows) == 900
    assert [m.version for m in rows.values() if m.is_latest] == ["v3"] * 300
    assert not (md / ".pending.json").exists()


def test_batch_rechecks_case_ownership_after_concurrent_add(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import cli, ingest as pipeline, store

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
    md, raw = tmp_path / "md", tmp_path / "raw"
    (tmp_path / "manual.md").write_bytes(b"new")
    (tmp_path / "other.md").write_bytes(b"other")
    ingest_path = pipeline.ingest_path
    names = []

    def concurrent_add(*args, **kwargs):
        result = ingest_path(*args, **kwargs)
        names.append(result["path"])
        if len(names) == 1:
            store.ingest_file(md, raw, "Manual.md", b"old", store.IngestOpts("docs", "a", "b", "1"))
        return result

    monkeypatch.setattr(pipeline, "ingest_path", concurrent_add)
    assert cli.run(["add", "manual.md", "other.md", "--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "a",
                    "--tool", "b", "--version", "2"]) == 0
    results = json.loads(capsys.readouterr().out)["results"]
    assert len(results) == 2 and results[0]["path"].endswith("/Manual.md.zst")
    rows = store.load_all_manifests(md)
    assert len(rows) == 3 and not rows["docs/a/b/v1/Manual.md.zst"].is_latest
    assert not list(tmp_path.rglob(".ingest-stage.*")) and not list(tmp_path.rglob(".stage-*"))


def test_batch_replace_archives_and_retires_each_original(tmp_path, env):
    from docrag_ingest import store

    sources = [tmp_path / "a.md", tmp_path / "b.md"]
    for path in sources:
        path.write_bytes(b"old")
    first = add(tmp_path, sources, tmp_path, env)
    assert first.returncode == 0, first.stderr
    for path in sources:
        path.write_bytes(b"new")
    second = add(tmp_path, sources, tmp_path, env, extra=["--replace", "--no-compress"])
    assert second.returncode == 0, second.stderr
    for old in json.loads(first.stdout)["results"]:
        assert (tmp_path / "archive" / old["raw_path"][4:]).read_bytes() == b"old"
        assert not (tmp_path / old["raw_path"]).exists()
        assert not (tmp_path / "md" / old["path"]).exists()
    rows = store.load_all_manifests(tmp_path / "md")
    assert len(rows) == 2
    for row in rows.values():
        assert (tmp_path / row.raw_path).read_bytes() == (tmp_path / "md" / row.md_path).read_bytes() == b"new"


def test_point_reads_and_filters_leave_unrelated_manifests_unopened(corpus, env):
    from docrag_ingest import search

    md = corpus / "store/md"
    search.index_store(md)
    config = write_cfg(corpus, md=md, search=True)
    other = md / "internal/acme/policy/v1.0/manifest.tsv"
    other.write_bytes(b"broken")
    os.utime(other, ns=(1_000_000_000, other.stat().st_mtime_ns))
    alias = f"{W}/v1.0/ds.md"
    for cmd in ["stat", "read"]:
        result = docrag([cmd, alias], config, env)
        assert result.returncode == 0 and alias + ".zst" in result.stdout, result.stderr
    for args in [["find", "ds"], ["ls"], ["grep", "Pitch"], ["sources"], ["search", "Pitch"]]:
        r = docrag([*args, "/docs/acme/widget"], config, env)
        assert r.returncode == 0 and "internal" not in r.stdout and "docs" in r.stdout + r.stderr, (r.stdout, r.stderr)
    if os.name != "nt":
        assert other.stat().st_atime_ns == 1_000_000_000
    for prefix, available in [("/", "docs"), ("/docs/", "acme"), ("/docs/acme/", "widget")]:
        r = docrag(["sources", prefix + "unknown"], config, env)
        assert r.returncode and available in r.stderr and prefix.rstrip("/") in r.stderr


def test_plain_alias_and_streamed_index(tmp_path, env, monkeypatch):
    from docrag_ingest import search, store

    md = tmp_path / "md"
    source = b"# Heading\nneedle\n" * 600
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False)
    path = store.ingest_file(md, tmp_path / "raw", "x.md", source, opts)["path"]
    figure = md / "docs/v/t/v1/x_assets/fig_001.png"
    figure.parent.mkdir()
    figure.write_bytes(png_bytes())
    config = write_cfg(tmp_path, md=md, search=True)
    for cmd in ("read", "stat"):
        r = docrag([cmd, path + ".zst"], config, env)
        assert r.returncode == 0 and path in r.stdout and ".zst" not in r.stdout
    for alias in (path, path + ".zst"):
        r = docrag(["image", alias], config, env)
        assert r.returncode == 1 and "figure PNG" in r.stderr and not r.stdout
    embed = search.Embedder.embed
    sizes = []

    def tracked(self, texts):
        sizes.append(len(texts))
        return embed(self, texts)

    monkeypatch.setattr(search.Embedder, "embed", tracked)
    search.index_store(md)
    assert sum(sizes) == 600 and max(sizes) <= 256
    assert path in docrag(["search", "needle", "/docs"], config, env).stdout


def test_batch_journal_and_manifest_written_incrementally(tmp_path, env, monkeypatch):
    from docrag_ingest import cli, store

    files = [tmp_path / f"{i}.md" for i in range(10)]
    for path in files:
        path.write_bytes(b"example")
    write = store.atomic_write
    seen = set()

    def check(path, data, *args):
        if path.name in {".pending.json", "manifest.tsv"}:
            assert iter(data) is data
            seen.add(path.name)
        write(path, data, *args)

    monkeypatch.setattr(store, "atomic_write", check)
    write_cfg(tmp_path, md=tmp_path / "md")
    args = ["--config", str(tmp_path / "docrag.toml"), "add", *map(str, files),
            "--vendor", "v", "--tool", "t", "--version", "1"]
    assert cli.main(args) == 0
    assert seen == {".pending.json", "manifest.tsv"}
    assert len(store.load_all_manifests(tmp_path / "md")) == len(files)


def test_category_contract(tmp_path, env):
    from docrag_ingest import store

    src = tmp_path / "design.md"
    src.write_text("needle")
    conf = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    custom = "-board notes-α"
    message = "Configured categories: " + ", ".join(store.CATEGORIES) + "."
    args = [f"--category={custom}", "--vendor", "v", "--tool", "t"]
    for command in (["add", str(src), "--version", "1"], ["onedrive", "."],
                    ["sharepoint", "fake", "--tenant-id", "x", "--client-id", "y"]):
        r = ingest(command + args, conf, env)
        assert r.returncode and message in r.stderr
    assert message in docrag(["ingest", str(src), "--version", "1", *args], conf, env).stderr
    categories = [custom, "internal", "feedback"]
    write_cfg(conf, md=tmp_path / "md", extra=f"categories={json.dumps(categories)}", allow_upload=True)
    for run, cmd in ((docrag, "ingest"), (ingest, "add")):
        failed = run([cmd, str(src), "--version", "1", "--vendor", "v", "--tool", "t"], conf, env)
        assert failed.returncode == 1 and "--category" in failed.stderr and "docs" in failed.stderr
    for category, priority in zip(categories, (1, 2, 3)):
        r = docrag(["ingest", str(src), f"--category={category}", "--version", "1", "--vendor", "v", "--tool", "t"], conf, env)
        assert r.returncode == 0, r.stderr
        manifest = tmp_path / "md" / category / "v/t/v1/manifest.tsv"
        row, = store.read_manifest(manifest).values()
        assert row.priority == priority
    write_cfg(conf, md=tmp_path / "md", extra='categories=["docs"]')
    assert custom in docrag(["sources"], conf, env).stdout
    hits = docrag(["grep", "-l", "needle"], conf, env).stdout.splitlines()[1:]
    assert [line.split("] ")[1].split("/")[0] for line in hits] == categories[::-1]
    path = f"{custom}/v/t/v1/design.md"
    assert "needle" in docrag(["read", "--", path], conf, env).stdout
    assert json.loads(docrag(["stat", "--", path], conf, env).stdout)[0]["category"] == custom
    manifest = tmp_path / "md" / custom / "v/t/v1/manifest.tsv"
    manifest.write_bytes(manifest.read_bytes().replace(b"\t1.0\t", b"\t3.0\t"))
    with pytest.raises(ValueError):
        store.read_manifest(manifest)
    assert "priority" in docrag(["grep", "needle", f"/{custom}"], conf, env).stderr


@pytest.mark.parametrize("bad", ["", "a/b", "a\\b", ".hidden", "Nul.txt", "x.", " x", "a:", "a\u2028b"])
def test_invalid_category_config(tmp_path, env, bad):
    cfg = write_cfg(tmp_path, md=tmp_path / "md", extra=f"categories={json.dumps([bad])}")
    for result in (docrag(["sources"], cfg, env), ingest(["index"], cfg, env)):
        assert result.returncode and "single-component" in result.stderr


def test_generated_name_limits_before_journal(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    options = store.IngestOpts("docs", "v", "t", "1")
    write = store.atomic_write

    def guard(path, *args):
        assert path.name != ".pending.json"
        return write(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic_write", guard)
        with pytest.raises(ValueError, match="Shorten"):
            store.ingest_file(md, raw, "a" * 250 + ".md", b"long", options)
        options.compress = False
        with pytest.raises(ValueError, match="Shorten"):
            store.ingest_file(md, raw, "a" * 249 + ".pdf", b"long", options, lambda *_: pytest.fail())
        options.version = "v" + "2" * 242
        with pytest.raises(ValueError, match="Shorten"):
            store.ingest_file(md, raw, "x.md", b"long", options)
    options.version = "1"
    row = store.ingest_file(md, raw, "x.md", b"healthy", options)
    assert not (md / ".pending.json").exists()
    assert "healthy" in docrag(["read", row["path"]], write_cfg(tmp_path, md=md), env).stdout


def test_failed_document_rename_preserves_previous_figures(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)

    def put(data):
        def convert(stage, name):
            (stage / "x_assets").mkdir()
            (stage / "x_assets/fig_001.png").write_bytes(data)
            return data.decode(), "fake"
        return store.ingest_file(md, raw, "x.pdf", data, opts, convert)

    path = md / put(b"before")["path"]
    rename = os.replace

    def fail(src, dst):
        if dst == path:
            assert (md / ".pending.json").exists()
            raise OSError("permanent failure")
        rename(src, dst)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="retry"):
        put(b"after")
    assert not (md / ".pending.json").exists()
    assert (path.parent / "x_assets/fig_001.png").read_bytes() == b"before"
    assert store.read_text_maybe_zst(path) == "before"
    store.ingest_file(md, raw, "other.txt", b"healthy", opts)
    assert len(store.load_all_manifests(md)) == 2


def test_clean_empty_version_trees_only_when_idle(tmp_path, env):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    row = store.ingest_file(md, raw, "keep.md", b"keep", store.IngestOpts("docs", "a", "b", "1"))
    empty = [md / "docs/a/b/v2", raw / "docs/a/b/v2-0123456789ab"]
    for folder in empty:
        (folder / "nested").mkdir(parents=True)
    with store.Lock(md / ".ingest.lock"):
        with pytest.raises(ValueError, match="Busy lock"):
            store.clean_stages(md, raw)
        assert all(folder.exists() for folder in empty)
    store.clean_stages(md, raw)
    assert all(not folder.exists() for folder in empty)
    assert (md / row["path"]).is_file() and (tmp_path / row["raw_path"]).read_bytes() == b"keep"


def test_search_drops_page_only_ranges_and_rebuilds_old_index(tmp_path, env):
    from docrag_ingest import search, store

    md = tmp_path / "md"
    content = b"<!-- page: 1 -->\n  \n<!-- page: 2 -->\n# Answer\ntext\n"
    row = store.ingest_file(md, tmp_path / "raw", "doc.md", content, store.IngestOpts("docs", "a", "b", "1"))
    assert search.chunk_ranges((" \n" * 39) + "<!-- page: 1 -->\nanswer") == [(41, 41)]
    search.index_store(md)
    idx = (md / row["path"]).parent / ".docrag-index"
    assert (idx / "chunks.tsv").read_text().splitlines()[1:] == [row["path"] + "\t4\t5"]
    meta = idx / "meta.json"
    old = json.loads(meta.read_bytes())
    assert old.pop("format") == 2
    meta.write_text(json.dumps(old))
    cfg = write_cfg(tmp_path, md=md, search=True)
    stale = docrag(["search", "Answer"], cfg, env)
    assert stale.returncode and "index" in stale.stderr
    assert search.index_store(md)[0]
    assert ":4-5" in docrag(["search", "Answer"], cfg, env).stdout


def test_replay_skips_impossible_compressed_name(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1")
    recover = store.recover

    def interrupt(*args, **kw):
        if kw.get("archive_verified"):
            raise OSError("interrupted")
        return recover(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(store, "recover", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "x.md", b"body", opts)
    pending = md / ".pending.json"
    plan = json.loads(pending.read_bytes())
    plan["row"]["md_path"] = "docs/a/b/v1/" + "x" * 250 + ".md.zst"
    pending.write_text(json.dumps(plan))
    store.clean_stages(md, raw)
    assert "Shorten" in capsys.readouterr().err
    assert not pending.exists()
    store.ingest_file(md, raw, "ok.md", b"healthy", opts)
    assert list(store.load_all_manifests(md)) == ["docs/a/b/v1/ok.md.zst"]


@pytest.mark.skipif(os.name == "nt", reason="PC_NAME_MAX is POSIX only")
def test_archive_and_figure_limits_on_destination_volume(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
    name = "a" * 60 + ".md"
    row = store.ingest_file(md, raw, name, b"first", opts)
    pathconf = os.pathconf

    def limit(parent, key):
        if tmp_path / "archive" == parent:
            return 50
        if parent.name == "v1":
            return 10
        return pathconf(parent, key)

    monkeypatch.setattr(os, "pathconf", limit)
    with pytest.raises(ValueError, match="Shorten"):
        store.ingest_file(md, raw, name, b"second", opts)
    assert (tmp_path / row["raw_path"]).read_bytes() == b"first"

    def convert(stage, name):
        (stage / "x_assets").mkdir()
        (stage / "x_assets/fig_001.png").write_bytes(b"image")
        return "body", "fake"

    with pytest.raises(ValueError, match="Shorten"):
        store.ingest_file(md, raw, "x.pdf", b"pdf", opts, convert)
    assert not (md / ".pending.json").exists()


def test_failed_batch_rename_does_not_discard_siblings(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    names = ["a.md", "b.md", "c.md"]
    batch = store.PublicationBatch(md, raw, opts, names)
    for name in names:
        opts.batch = batch
        opts.markdown_name = batch.names[name]
        store.ingest_file(md, raw, name, b"content", opts)
    rename = os.replace

    def fail(src, dst):
        if dst.name == "b.md.zst":
            raise OSError("rename failed")
        rename(src, dst)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="b.md.zst"):
        batch.finish()
    assert not (md / ".pending.json").exists()
    assert {Path(path).name for path in store.load_all_manifests(md)} == {"a.md.zst", "c.md.zst"}


@pytest.mark.parametrize("kind", ["folder", "batch", "tar.gz"])
def test_non_utf8_names_leave_store_writable(tmp_path, env, kind):
    import io
    import tarfile

    source = tmp_path / "input"
    source.mkdir()
    good = source / "a.md"
    good.write_bytes(b"healthy")
    name = "bad\udcff.md"
    if kind == "tar.gz":
        archive = tmp_path / "docs.tar.gz"
        with tarfile.open(archive, "w:gz", format=tarfile.GNU_FORMAT, encoding="utf-8",
                          errors="surrogateescape") as tar:
            tar.add(good, arcname="a.md")
            member = tarfile.TarInfo(name)
            member.size = 1
            tar.addfile(member, io.BytesIO(b"x"))
        inputs = [archive]
    else:
        bad = source / name
        try:
            bad.write_bytes(b"x")
            if bad not in source.iterdir():
                pytest.skip("Filesystem normalizes the invalid name")
        except (UnicodeError, OSError):
            pytest.skip("Filesystem refuses invalid names")
        inputs = [source] if kind == "folder" else [good, bad]
    root = tmp_path / "store"
    result = add(root, inputs, tmp_path, env)
    assert result.returncode == 1 and "UTF-8" in result.stderr and "Rename" in result.stderr
    assert not root.exists() and "Traceback" not in result.stderr
    assert add(root, [good], tmp_path, env).returncode == 0
    assert "healthy" in docrag(["grep", "healthy"], cfg(tmp_path), env).stdout


def test_manifest_encoding_checked_before_journal(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    write = store.atomic_write

    def check(path, *args):
        assert path.name != ".pending.json"
        write(path, *args)

    monkeypatch.setattr(store, "atomic_write", check)
    with pytest.raises(ValueError, match="manifest.*UTF-8"):
        store.ingest_file(md, raw, "ok.md", b"text", store.IngestOpts("docs", "a", "b", "1"),
                          source_url="bad\udcff")
    assert not list(md.rglob(".ingest-stage.*"))


def test_recovery_skips_legacy_non_utf8_plan(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1")
    recover = store.recover

    def interrupt(*args, **kw):
        if kw.get("archive_verified"):
            raise OSError("interrupted")
        return recover(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(store, "recover", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "good.md", b"body", opts)
    pending = md / ".pending.json"
    good = json.loads(pending.read_bytes())
    bad = json.loads(pending.read_bytes())
    bad["row"]["md_path"] = "docs/a/b/v1/bad\udcff.md.zst"
    pending.write_text(json.dumps([bad, good]))
    store.clean_stages(md, raw)
    assert "invalid UTF-8" in capsys.readouterr().err and not pending.exists()
    store.ingest_file(md, raw, "next.md", b"more", opts)
    assert len(store.load_all_manifests(md)) == 2
    assert "body" in docrag(["grep", "body"], write_cfg(tmp_path, md=md), env).stdout


def test_clean_stages_prunes_empty_ancestors_only(tmp_path, env):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    store.ingest_file(md, raw, "ok.md", b"body", store.IngestOpts("docs", "v", "t", "1"))
    for root in (md, raw):
        (root / "docs/a/b").mkdir(parents=True)
        (root / "internal/a/b").mkdir(parents=True)
    with store.Lock(md / ".ingest.lock"), pytest.raises(ValueError, match="Busy"):
        store.clean_stages(md, raw)
    assert (md / "docs/a/b").exists()
    store.clean_stages(md, raw)
    for root in (md, raw):
        assert (root / "docs/v/t").exists()
        assert not (root / "docs/a").exists() and not (root / "internal").exists()


def test_mixed_latest_count(corpus, env):
    c = cfg(corpus)
    args = ["sources", "--all-versions"]
    assert "widget/v1.0 (2 of 3 latest, 3 docs)" in docrag(args, c, env).stdout
    first = json.loads(docrag(args + ["--json"], c, env).stdout)[0]
    assert first["latest_docs"] == 2 and not first["is_latest"]


def test_single_line_range_error(tmp_path, env):
    md = tmp_path / "md"
    md.mkdir()
    (md / "one.md").write_bytes(b"single\n")
    result = docrag(["read", "one.md:2-2"], write_cfg(tmp_path, md=md), env)
    assert result.returncode == 1 and "The file has 1 line." in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX byte path limits")
def test_full_source_path_and_legacy_checksum_recovery(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import store

    if os.pathconf(tmp_path, "PC_PATH_MAX") != 4096:
        pytest.skip("Regression for a 4096-byte filesystem path limit")
    md, raw = tmp_path / "md", tmp_path / "raw"
    folder = tmp_path / "input"
    source = folder
    while len(os.fsencode(source)) < 3800:
        source /= "a" * 200
    source /= "b" * (4024 - len(os.fsencode(source)) - len("/x.md") - 1)
    source.mkdir(parents=True)
    source /= "x.md"
    source.write_bytes(b"long")
    assert len(os.fsencode(source)) == 4024
    rel = source.relative_to(folder).as_posix()
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False)
    pending = md / ".pending.json"
    write = store.atomic_write

    def guard(path, *args):
        assert path != pending
        return write(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic_write", guard)
        with pytest.raises(ValueError, match="Shorten"):
            store.ingest_file(md, raw, rel, source, opts)
    assert not list(raw.rglob("x.md"))
    healthy = store.ingest_file(md, raw, "healthy.md", b"healthy", opts)["path"]
    # Reproduce an older writer dying after .doc was installed but before
    # its much longer checksum sibling could be created.
    target = md / "docs/v/t/v1" / rel
    assert len(os.fsencode(target)) < 4096 <= len(os.fsencode(target.parent)) + 79
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"long")
    recover = store.recover

    def crash(*args, **kwargs):
        if kwargs.get("archive_verified"):
            raise OSError("interrupted")
        return recover(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "recover", crash)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "next.md", b"long", opts)
    good = json.loads(pending.read_bytes())
    bad = json.loads(pending.read_bytes())
    bad["row"]["md_path"] = target.relative_to(md).as_posix()
    stage = Path(bad["stage"]).with_name(".ingest-stage." + "0" * 32)
    (md / stage).mkdir()
    bad["stage"] = stage.as_posix()
    pending.write_text(json.dumps([bad, good]))
    config = write_cfg(tmp_path, md=md)
    for cmd in ("read", "stat"):
        result = docrag([cmd, healthy], config, env)
        assert result.returncode == 0 and "healthy" in result.stdout
        assert "needs recovery" in docrag([cmd, "docs/v/t/v1/next.md.zst"], config, env).stderr
    store.clean_stages(md, raw)
    warning = capsys.readouterr().err
    # The other plan publishes. The overlong one stays journalled: a path limit can differ between hosts, so it
    # doesn't prove the plan never published (fail closed; the operator restores from backup).
    assert "x.md" in warning and "remains journalled" in warning and pending.exists()
    assert "next.md" in docrag(["read", good["row"]["md_path"]], config, env).stdout
    with pytest.raises(OSError, match="journalled"):
        store.ingest_file(md, raw, "another.md", b"ok", opts)


@pytest.mark.parametrize("code", ["ENAMETOOLONG", "EILSEQ", "EINVAL", "ENOENT"])
def test_replay_skips_only_deterministic_failure(tmp_path, env, monkeypatch, capsys, code):
    import errno
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    names = ["bad.md", "good.md"]
    batch = store.PublicationBatch(md, raw, opts, names)
    for name in names:
        opts.batch, opts.markdown_name = batch, batch.names[name]
        store.ingest_file(md, raw, name, b"contents", opts)
    def crash(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", crash)
        with pytest.raises(OSError, match="interrupted"):
            batch.finish()
    rename = os.replace

    def fail(src, dest):
        if dest.name == "bad.md.zst":
            raise OSError(getattr(errno, code), code)
        rename(src, dest)

    monkeypatch.setattr(os, "replace", fail)
    store.clean_stages(md, raw)
    warning = capsys.readouterr().err
    pending = md / ".pending.json"
    if code == "ENOENT":
        assert "remains journalled" in warning
        plan, = json.loads(pending.read_bytes())
        assert (md / plan["stage"] / ".doc").is_file()
        cfg_dir = write_cfg(tmp_path, md=md)
        assert "contents" in docrag(["read", "docs/v/t/v1/good.md.zst"], cfg_dir, env).stdout
        assert docrag(["read", plan["row"]["md_path"]], cfg_dir, env).returncode == 1
        with pytest.raises(OSError, match="journalled"):
            store.history(md, raw, "docs", "v", "t")
        abandoned = (md / plan["stage"]).with_name(".ingest-stage.12345678")
        abandoned.mkdir()
        assert store.clean_stages(md, raw) == 1 and not abandoned.exists()
        monkeypatch.setattr(os, "replace", rename)
        store.clean_stages(md, raw)
        assert not pending.exists() and len(store.load_all_manifests(md)) == 2
        return
    assert "bad.md" in warning and "ingest" in warning and not pending.exists()
    assert list(store.load_all_manifests(md)) == ["docs/v/t/v1/good.md.zst"]


def test_batch_preflight_only_serializes_incoming_rows(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    names = ["a.md", "b.md", "c.md"]
    batch = store.PublicationBatch(md, raw, opts, names)
    lines = store.manifest_lines
    sizes = []

    def count(rows, *args, **kwargs):
        sizes.append(len(rows))
        return lines(rows, *args, **kwargs)

    monkeypatch.setattr(store, "manifest_lines", count)
    for name in names:
        opts.batch, opts.markdown_name = batch, batch.names[name]
        store.ingest_file(md, raw, name, b"contents", opts)
        batch.finish()
    assert sizes == [1, 1, 1, 2, 1, 3]


@pytest.mark.parametrize("lost", ["raw", "stage", "document", "manifest"])
def test_recovery_keeps_previous_original_on_missing_source(tmp_path, env, monkeypatch, capsys, lost):
    import errno
    import shutil
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
    first = store.ingest_file(md, raw, "doc.md", b"original", opts)

    def crash(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", crash)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "doc.md", b"changed", opts)

    pending = md / ".pending.json"
    plan = json.loads(pending.read_bytes())
    stage = md / plan["stage"]
    if lost == "raw":
        original = tmp_path / plan["row"]["raw_path"]
        original.chmod(0o600)
        original.unlink()
    elif lost == "stage":
        shutil.rmtree(stage)
    elif lost == "document":
        (stage / ".doc").unlink()
    else:
        def failed_manifest(*args):
            raise OSError(errno.ENAMETOOLONG, "manifest path too long")
        monkeypatch.setattr(store, "write_manifest", failed_manifest)
    store.clean_stages(md, raw)  # a manifest that can't be written leaves its documents journalled
    warning = capsys.readouterr().err
    assert "doc.md" in warning
    if lost in ("raw", "document", "manifest"):
        assert "journalled" in warning and pending.exists() and stage.is_dir()
    else:
        assert "Warning" in warning and not pending.exists()
        if lost == "stage":
            assert "Rolled back" in warning
    assert (tmp_path / first["raw_path"]).read_bytes() == b"original"
    assert store.load_all_manifests(md)[first["path"]].raw_sha256 == first["raw_sha256"]
    if lost == "manifest":  # once the manifest can be written, the replay publishes document and manifest together
        monkeypatch.undo()
        store.clean_stages(md, raw)
        assert not pending.exists()
        row = store.load_all_manifests(md)[first["path"]]
        assert row.raw_sha256 == store.sha256_hex(b"changed")
        assert (tmp_path / row.raw_path).read_bytes() == b"changed"


@pytest.mark.parametrize("fault", ["checksum", "sibling", "plainswap", "manifestread", "stagelost"])
def test_recovery_holds_the_transaction_until_every_write_succeeds(tmp_path, env, monkeypatch, capsys, fault):
    """A permanent error after a document is renamed into place (its plain checksum), or on another version's
    manifest (clearing its latest flag), keeps the whole publication journalled: readers refuse it, and once the
    fault is gone a replay publishes document, figures and manifests together (council 18 and 19)."""
    import errno
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)

    def figure(color):
        def convert(stage, name):
            assets = stage / (store.assets_stem(name) + "_assets")
            assets.mkdir()
            (assets / "fig_001.png").write_bytes(png_bytes(color))
            return "![fig](<x_assets/fig_001.png>) body", "test"
        return convert

    opts.compress = fault == "plainswap"  # then a compressed document is replaced by plain Markdown
    store.ingest_file(md, raw, "x.pdf", b"one", opts, figure(0))
    opts.compress = False
    if fault == "sibling":
        opts.version = "2"
    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1))
    pending = md / ".pending.json"
    assert pending.exists()

    if fault != "sibling":
        write = store.atomic_write

        def failing(path, *args, **kwargs):
            if Path(path).name.startswith(".plain-"):
                raise OSError(errno.EINVAL, "invalid argument")
            return write(path, *args, **kwargs)
        monkeypatch.setattr(store, "atomic_write", failing)
    else:
        manifest = store.write_manifest

        def failing(folder, *args, **kwargs):
            if Path(folder).name == "v1":
                raise OSError(errno.ENAMETOOLONG, "name too long")
            return manifest(folder, *args, **kwargs)
        monkeypatch.setattr(store, "write_manifest", failing)
    store.clean_stages(md, raw)
    assert "journalled" in capsys.readouterr().err and pending.exists()
    work = write_cfg(tmp_path, md=md)
    path = f"docs/v/t/v{opts.version}/x.md"
    refused = docrag(["read", path], work, env)
    assert refused.returncode and "needs recovery" in refused.stderr
    if fault == "manifestread":  # a replay that can't read the manifest can't show the replacement was undone
        monkeypatch.undo()
        monkeypatch.setattr(store, "read_manifest", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EINVAL, "bad")))
        store.clean_stages(md, raw)
        assert "journalled" in capsys.readouterr().err and pending.exists()
    if fault == "stagelost":  # the replacement is in place and its stage is gone: nothing proves a rollback
        import shutil
        monkeypatch.undo()
        shutil.rmtree(md / json.loads(pending.read_bytes())["stage"])
        from docrag_ingest import cli
        assert cli.main(["clean-stages", "--md", str(md), "--raw", str(raw), "--archive", str(store.archive_root(raw))]) == 1
        assert "remains journalled" in capsys.readouterr().err and pending.exists()
        assert docrag(["read", path], work, env).returncode
        return

    monkeypatch.undo()
    store.clean_stages(md, raw)
    assert not pending.exists()
    rows = store.load_all_manifests(md)
    assert rows[path].raw_sha256 == store.sha256_hex(b"two")
    assert [p for p, row in rows.items() if row.is_latest] == [path]
    assert (md / f"docs/v/t/v{opts.version}/x_assets/fig_001.png").read_bytes() == png_bytes(1)
    assert "body" in docrag(["read", path], work, env).stdout


@pytest.mark.parametrize("fault", ["doublefault", "spurious", "moved-stagelost", "moved-manifestread",
                                   "v2-after-v1", "v0-after-v1", "v2-after-v1-doclost"])
def test_recovery_never_drops_a_partly_published_plan(tmp_path, env, monkeypatch, capsys, fault):
    """Recovery drops a plan only when nothing of it can be in place. Figures moved in before the document, a
    rollback that itself fails, or a publication interrupted between two manifest writes all stay journalled,
    with readers refusing, until a replay finishes or the operator restores the store (council 21)."""
    import errno
    import shutil
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)

    def figure(color):
        def convert(stage, name):
            assets = stage / (store.assets_stem(name) + "_assets")
            assets.mkdir()
            (assets / "fig_001.png").write_bytes(png_bytes(color))
            return f"![fig](<x_assets/fig_001.png>) body {color}", "test"
        return convert

    store.ingest_file(md, raw, "x.pdf", b"one", opts, figure(0))
    pending = md / ".pending.json"
    if fault.startswith("v"):  # a new version, interrupted after the first of its two manifest writes
        opts.version = fault[1]
        manifest, written = store.write_manifest, []

        def second_fails(folder, *args, **kwargs):
            if written:
                raise OSError("interrupted")
            written.append(folder)
            return manifest(folder, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(store, "write_manifest", second_fails)
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1))
        shutil.rmtree(md / json.loads(pending.read_bytes())["stage"])
        if fault.endswith("doclost"):  # the new document is gone too: its absence proves nothing about v1
            (md / f"docs/v/t/v{opts.version}/x.md").unlink()
    else:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1))
        stage = md / json.loads(pending.read_bytes())["stage"]
        assets = md / "docs/v/t/v1/x_assets"
        if fault.startswith("moved"):  # a crash after the figures moved in, before the document's rename
            os.replace(assets, stage / ".old-assets")
            os.replace(stage / "x_assets", assets)
        if fault == "moved-stagelost":
            shutil.rmtree(stage)
        elif fault == "moved-manifestread":
            monkeypatch.setattr(store, "read_manifest", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EINVAL, "x")))
        elif fault == "spurious":  # the document's rename fails, then a share misreports the old figures once
            replace, exists, lied = os.replace, Path.exists, []

            def doc_fails(src, dest):
                if Path(dest).name == "x.md":
                    raise OSError(errno.EIO, "io error")
                return replace(src, dest)

            def lie_once(path, *args, **kwargs):  # only once the old figures really are there (the rollback)
                if path.name == ".old-assets" and not lied and exists(path, *args, **kwargs):
                    lied.append(path)
                    return False
                return exists(path, *args, **kwargs)
            monkeypatch.setattr(os, "replace", doc_fails)
            monkeypatch.setattr(Path, "exists", lie_once)
        else:  # the document's rename fails, then so does restoring the old figures
            replace, rename = os.replace, os.rename

            def doc_fails(src, dest):
                if Path(dest).name == "x.md":
                    raise OSError(errno.EIO, "io error")
                return replace(src, dest)

            def restore_fails(src, dest):
                if Path(src).name == ".old-assets":
                    raise OSError(errno.EINVAL, "invalid")
                return rename(src, dest)
            monkeypatch.setattr(os, "replace", doc_fails)
            monkeypatch.setattr(os, "rename", restore_fails)
    try:
        store.clean_stages(md, raw)
    except OSError:
        pass  # a transient fault may also surface as an error; either way the journal must remain
    monkeypatch.undo()
    assert pending.exists() and "Rolled back" not in capsys.readouterr().err
    work = write_cfg(tmp_path, md=md)
    for path in ("docs/v/t/v1/x.md", f"docs/v/t/v{opts.version}/x.md"):
        refused = docrag(["read", path], work, env)
        assert refused.returncode and "needs recovery" in refused.stderr


@pytest.mark.parametrize("lie", ["figures", "manifest", "journal"])
def test_recovery_survives_a_misreported_missing_file(tmp_path, env, monkeypatch, lie):
    """A share can answer "not found" for a file that is there. Recovery never acts on such an answer alone: it
    neither commits a document over figures it failed to install, nor reads a manifest as empty, nor treats the
    journal as gone and lets cleanup delete journalled stages (council 23)."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)

    def figure(color):
        def convert(stage, name):
            assets = stage / (store.assets_stem(name) + "_assets")
            assets.mkdir()
            (assets / "fig_001.png").write_bytes(png_bytes(color))
            return f"![fig](<x_assets/fig_001.png>) body {color}", "test"
        return convert

    store.ingest_file(md, raw, "x.pdf", b"one", opts, figure(0))
    store.ingest_file(md, raw, "other.md", b"other", opts)
    manifest = md / "docs/v/t/v1/manifest.tsv"
    before = manifest.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1))
    pending = md / ".pending.json"
    stage = md / json.loads(pending.read_bytes())["stage"]
    exists, read_bytes, lied = Path.exists, Path.read_bytes, []
    if lie == "figures":  # every lookup of the staged figures says "missing"
        monkeypatch.setattr(Path, "exists", lambda p, *a, **k: p != stage / "x_assets" and exists(p, *a, **k))
    else:
        target = manifest if lie == "manifest" else pending

        def once(path):
            if path == target and not lied:
                lied.append(path)
                raise FileNotFoundError(errno.ENOENT, "not found", str(path))
            return read_bytes(path)
        monkeypatch.setattr(Path, "read_bytes", once)
    try:
        store.clean_stages(md, raw)
    except OSError:
        pass
    monkeypatch.undo()
    figures = md / "docs/v/t/v1/x_assets/fig_001.png"
    if lie == "figures":  # published whole, with the new figures (the lie never decided anything)
        assert not pending.exists() and figures.read_bytes() == png_bytes(1)
    else:  # nothing decided on the lie: the journal and its stage remain for the next replay
        assert pending.exists() and stage.is_dir() and manifest.read_bytes() == before
        store.clean_stages(md, raw)
        assert not pending.exists() and figures.read_bytes() == png_bytes(1)
    assert "other.md" in manifest.read_text()


def test_recovery_keeps_a_new_document_whose_manifest_was_written(tmp_path, monkeypatch):
    """A new document without figures, interrupted after its manifest row was written, then its stage and its
    file lost: the absent file doesn't prove nothing was published, so the plan stays journalled (council 23)."""
    import shutil
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False)
    store.ingest_file(md, raw, "x.md", b"one", opts)
    manifest = store.write_manifest

    def written_then_interrupted(folder, *args, **kwargs):
        manifest(folder, *args, **kwargs)
        raise OSError("interrupted")
    with monkeypatch.context() as patch:
        patch.setattr(store, "write_manifest", written_then_interrupted)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "y.md", b"new", opts)
    pending = md / ".pending.json"
    shutil.rmtree(md / json.loads(pending.read_bytes())["stage"])
    (md / "docs/v/t/v1/y.md").unlink()
    assert "y.md" in (md / "docs/v/t/v1/manifest.tsv").read_text()
    try:
        store.clean_stages(md, raw)
    except OSError:
        pass
    assert pending.exists()


@pytest.mark.parametrize("lie", ["batch-manifest", "latest-folder", "writer-journal"])
def test_writes_survive_a_misreported_missing_file(tmp_path, monkeypatch, lie):
    """Council 24: one false "not found" never wipes a manifest in a batch, never leaves two latest versions, and
    never lets a writer delete a stage its journal still needs."""
    from docrag_ingest import cli, store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
    store.ingest_file(md, raw, "a.md", b"a", opts)
    store.ingest_file(md, raw, "x.md", b"one", opts)
    v1 = md / "docs/v/t/v1"
    pending = md / ".pending.json"
    exists, read_bytes, lied = Path.exists, Path.read_bytes, []

    def once(real, target, error=None, always=False):
        def lying(path, *args, **kwargs):
            if path == target and (always or not lied):
                lied.append(path)
                if error:
                    raise error
                return False
            return real(path, *args, **kwargs)
        return lying
    if lie == "batch-manifest":
        src = tmp_path / "input"
        src.mkdir()
        (src / "c.md").write_text("c")
        (src / "d.md").write_text("d")  # more than one file: a batch
        import inspect

        def snapshot_lie(path, *args, **kwargs):  # once, while the batch takes its manifest snapshot
            if (path == v1 / "manifest.tsv" and not lied
                    and any(f.function == "tool_manifests" for f in inspect.stack(0))):
                lied.append(path)
                raise FileNotFoundError(errno.ENOENT, "not found", str(path))
            return read_bytes(path, *args, **kwargs)
        monkeypatch.setattr(Path, "read_bytes", snapshot_lie)
        work = write_cfg(tmp_path / "work", md=md)
        cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
                  "--tool", "t", "--version", "1", "--no-index"])
        monkeypatch.undo()
        assert {"a.md", "x.md"} <= {Path(p).name for p in store.read_manifest(v1 / "manifest.tsv")}
        return
    opts.version = "0" if lie == "latest-folder" else "2"  # v0's manifest is written before v1's is updated
    if lie == "latest-folder":
        manifest, written = store.write_manifest, []

        def second_fails(folder, *args, **kwargs):
            if written:
                raise OSError("interrupted")
            written.append(folder)
            return manifest(folder, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(store, "write_manifest", second_fails)
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, raw, "x.md", b"two", opts)
        real_stat = os.stat

        def stat_lie(path, *args, **kwargs):  # v1 looks missing to every lookup (Path.is_dir uses os.stat too)
            if Path(path) == v1:
                raise FileNotFoundError(errno.ENOENT, "not found", str(path))
            return real_stat(path, *args, **kwargs)
        monkeypatch.setattr(os, "stat", stat_lie)
        try:
            store.clean_stages(md, raw)
        except OSError:
            pass
    else:
        monkeypatch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
        monkeypatch.setattr(Path, "exists", once(exists, pending))
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "x.md", b"two", opts)
        assert (md / json.loads(pending.read_bytes())["stage"]).is_dir()
    monkeypatch.undo()
    if pending.exists():
        store.clean_stages(md, raw)
    latest = [m.version for f in (v1, md / f"docs/v/t/v{opts.version}")
              for m in store.read_manifest(f / "manifest.tsv").values() if m.is_latest and Path(m.md_path).name == "x.md"]
    assert latest == [f"v{opts.version}"]


def test_a_dangling_symlink_in_a_tool_folder_is_ignored(tmp_path):
    """Council 25: confirming version folders must not turn a dangling link into an error for every add."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False)
    store.ingest_file(md, raw, "a.md", b"a", opts)
    (md / "docs/v/t/v9").symlink_to(tmp_path / "gone")
    assert store.ingest_file(md, raw, "b.md", b"b", opts)["status"] == "ingested"


@pytest.mark.parametrize("lie", ["publication", "ownership-manifest", "ownership-marker", "format", "alias", "history",
                                 "reservation", "unmanifested", "figure-folder", "had-assets", "figure-set",
                                 "imported-figures"])
def test_writer_never_acts_on_a_misreported_missing_file(tmp_path, monkeypatch, lie):
    """Council 26: one false "not found" (a misreading share) never lets the writer overwrite, claim, skip a
    safety check, or take a concurrent publication for no change. It confirms absence with a listing, or stops."""
    import inspect
    from dataclasses import replace

    from docrag_ingest import store

    md, raw = (tmp_path / "md").resolve(), (tmp_path / "raw").resolve()
    v1 = md / "docs/v/t/v1"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
    lied, real_stat, real_read = [], os.stat, Path.read_bytes

    def calls(*names):
        return any(f.function in names for f in inspect.stack(0))

    def lie_on(target, when=lambda: True, read=False, always=False):
        """Make the next matching lookup of `target` (os.stat, or Path.read_bytes) say "not found": once, or with
        `always` every time (when the lookup it must hit isn't the first)."""
        def lying(real):
            def lookup(path, *args, **kwargs):
                if ((always or not lied) and isinstance(path, (str, os.PathLike)) and Path(path) == target
                        and kwargs.get("follow_symlinks", True) and when()):
                    lied.append(target)
                    raise FileNotFoundError(errno.ENOENT, "not found", str(path))
                return real(path, *args, **kwargs)
            return lookup
        if read:
            monkeypatch.setattr(Path, "read_bytes", lying(real_read))
        else:
            monkeypatch.setattr(os, "stat", lying(real_stat))

    def figure(color, then=None):
        def convert(stage, name):
            assets = stage / (store.assets_stem(name) + "_assets")
            assets.mkdir()
            (assets / "fig_001.png").write_bytes(png_bytes(color))
            if then:
                then()
            return "![fig](<x_assets/fig_001.png>) body", "test"
        return convert

    if lie == "publication":  # a batch must notice a publication that happened while it converted
        batch = store.PublicationBatch(md, raw, opts, ["c.md"])  # a new store: no .publication yet
        store.ingest_file(md, raw, "c.md", b"c", replace(opts, markdown_name=batch.names["c.md"], batch=batch))
        store.ingest_file(md, raw, "x.md", b"x", opts)  # a concurrent writer publishes
        lie_on(md / ".publication", read=True)
        with pytest.raises(OSError):
            batch.finish()
        monkeypatch.undo()
        assert "x.md" in (v1 / "manifest.tsv").read_text()
        return
    store.ingest_file(md, raw, "x.pdf", b"one", opts, figure(0))
    assets = v1 / "x_assets"
    if lie == "ownership-manifest":  # a legacy store without markers, pointed at a new, empty raw folder
        for root in (md, raw, tmp_path / "archive"):
            (root / ".docrag-owner").unlink()
        raw = (tmp_path / "other-raw").resolve()
        raw.mkdir()
        lie_on(v1 / "manifest.tsv", read=True)
        with pytest.raises(OSError):
            store.ownership(md, raw, claim=True)
        monkeypatch.undo()
        assert not (raw / ".docrag-owner").exists()
        return
    if lie == "ownership-marker":  # an interrupted claim resumes while another store claims the raw folder
        owner = (md / ".docrag-owner").read_text().split()[1]
        roots = {"md": str(md), "archive": str((tmp_path / "archive").resolve()), "raw": str(raw)}
        (md / ".claim.json").write_text(json.dumps({"id": owner, "roots": roots}))
        marker, foreign, seen = raw / ".docrag-owner", b"raw " + b"0" * 32 + b"\n", []
        marker.unlink()

        def reading(path, *args, **kwargs):
            if path == marker:
                seen.append(path)
                if len(seen) == 2:  # the other store wrote its marker between the two checks; this read lies
                    marker.write_bytes(foreign)
                    lied.append(path)
                    raise FileNotFoundError(errno.ENOENT, "not found", str(path))
            return real_read(path, *args, **kwargs)
        monkeypatch.setattr(Path, "read_bytes", reading)
        with pytest.raises(OSError):
            store.ownership(md, raw, claim=True)
        monkeypatch.undo()
        assert lied and marker.read_bytes() == foreign
        return
    if lie == "format":
        (md / ".docrag-format").write_bytes(b"9.0.0\n")
        lie_on(md / ".docrag-format", read=True)
        with pytest.raises(OSError):
            store.check_format(md)
        monkeypatch.undo()
        assert (md / ".docrag-format").read_bytes() == b"9.0.0\n"
        return
    if lie == "alias":
        store.ingest_file(md, raw, "y.md", b"y", replace(opts, version="A"))
        lie_on(md / "docs/v/t/vA", lambda: calls("version_folder"))
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "y.md", b"y2", replace(opts, version="a"))
        monkeypatch.undo()
        assert sorted(p.name for p in (md / "docs/v/t").iterdir()) == ["v1", "vA"]
        return
    if lie == "history":  # an unfinished publication is finished before history is read
        with monkeypatch.context() as patch:
            patch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1))
        lie_on(md / ".pending.json")
        rows = store.history(md, raw, "docs", "v", "t")
        monkeypatch.undo()
        assert not (md / ".pending.json").exists() and [m.raw_sha256 for m in rows] == [store.sha256_hex(b"two")]
        return
    if lie == "reservation":  # SharePoint reserves the name while the local add converts
        def reserve():
            (md / ".sharepoint_items.json").write_text(json.dumps({"docs\tv\tt\tx.md": ["drive", "item"]}))
            lie_on(md / ".sharepoint_items.json", read=True)
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1, reserve))
    elif lie == "unmanifested":  # a file placed by hand is archived before it is replaced, never overwritten
        (v1 / "y.md").write_bytes(b"by hand")
        lie_on(v1 / "y.md", lambda: calls("current") and any(v1.glob(".ingest-stage.*")), always=True)
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "y.md", b"new", opts)
        monkeypatch.undo()
        assert (v1 / "y.md").read_bytes() == b"by hand"
        return
    elif lie == "figure-folder":  # an unrelated file dropped into the figure folder during conversion
        def drop():
            (assets / "notes.txt").write_text("mine")
            lie_on(assets, lambda: calls("current"))
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1, drop))
        monkeypatch.undo()
        assert (assets / "notes.txt").read_text() == "mine"
        return
    elif lie == "had-assets":  # the journal must not say "no old figures" (the new version has none)
        lie_on(assets, lambda: calls("_ingest_once") and not calls("current", "check_names", "_commit"))
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "x.pdf", b"two", opts, lambda stage, name: ("no figures", "test"))
    elif lie == "figure-set":  # the journal must not record an empty figure set for staged figures
        def arm():
            stage, = v1.glob(".ingest-stage.*")
            lie_on(stage / "x_assets", lambda: calls("figure_set") and not calls("recover"))
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "x.pdf", b"two", opts, figure(1, arm))
    else:  # imported Markdown figures are archived before a replacement, never lost
        marker = "markdown-images-" + "1" * 8
        imported = replace(opts, image_digest=marker)

        def imported_figure(color, digest):
            def convert(stage, name):
                (stage / "y_assets").mkdir()
                (stage / "y_assets/fig_001.png").write_bytes(png_bytes(color))
                return "![fig](<y_assets/fig_001.png>) body", digest
            return convert
        store.ingest_file(md, raw, "y.md", b"one", imported, imported_figure(0, marker))
        lie_on(v1 / "y_assets", lambda: calls("keep_imported_figures"))
        second = "markdown-images-" + "2" * 8
        try:
            store.ingest_file(md, raw, "y.md", b"two", replace(opts, image_digest=second), imported_figure(1, second))
        except OSError:  # stopped: the old figure is still published
            monkeypatch.undo()
            assert lied and (v1 / "y_assets/fig_001.png").read_bytes() == png_bytes(0)
        else:  # replaced: the old figure must have been archived first
            monkeypatch.undo()
            assert [p.read_bytes() for p in (tmp_path / "archive").rglob("y_assets/*/fig_001.png")] == [png_bytes(0)]
        return
    monkeypatch.undo()
    assert lied and not (md / ".pending.json").exists()
    if lie == "reservation":
        assert store.read_manifest(v1 / "manifest.tsv")["docs/v/t/v1/x.md"].raw_sha256 == store.sha256_hex(b"one")
    else:  # stopped before journalling: nothing to replay, the old document and figures untouched
        assert (assets / "fig_001.png").read_bytes() == png_bytes(0)
        assert store.read_manifest(v1 / "manifest.tsv")["docs/v/t/v1/x.md"].raw_sha256 == store.sha256_hex(b"one")


def test_comment_inside_code_hides_no_image(tmp_path, env, capsys):
    """`<!--` inside an inline code span is code, not a comment: an image later on that line is imported and cited
    by writer and reader alike, while a real comment after the code span still hides one (council 23-25)."""
    from docrag_ingest import cli

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "one.png").write_bytes(png_bytes(0))
    (src / "two.png").write_bytes(png_bytes(1))
    (src / "three.png").write_bytes(png_bytes(2))
    (src / "a.md").write_text("Type `<!--` then ![one](one.png) CODECOMMENT\n\n"
                              "Type `<!--` <!-- ![two](two.png) REALCOMMENT\n\n"
                              # a backtick inside an earlier comment opens no code span (council 26)
                              "<!-- ` --> ![three](three.png) COMMENTTICK `x`\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs",
                     "--vendor", "v", "--tool", "t", "--version", "1", "--no-index"]) == 0
    assert "two.png in a.md unchanged because it is escaped or inside an HTML comment" in capsys.readouterr().out
    figures = sorted(p.name for p in md.rglob("fig_*.png"))
    assert figures == ["fig_001.png", "fig_002.png"]
    found = docrag(["grep", "CODECOMMENT|REALCOMMENT|COMMENTTICK"], work, env).stdout
    tick = next(line for line in found.splitlines() if "COMMENTTICK" in line)
    assert "fig_002.png" in tick and "[figure:" in tick
    code = next(line for line in found.splitlines() if "CODECOMMENT" in line)
    real = next(line for line in found.splitlines() if "REALCOMMENT" in line)
    assert "fig_001.png" in code and "[figure:" in code
    assert "[figure:" not in real


def test_latest_ls_hides_a_superseded_mixed_case_figure_folder(tmp_path, env):
    """`x.MD` keeps its figures in `x.MD_assets/`; once a later version supersedes it, latest-only `ls` hides that
    folder like any other superseded entry (council 23-25)."""
    from docrag_ingest import cli

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.MD").write_text("![One](one.png)\n")
    (src / "one.png").write_bytes(png_bytes(0))
    (src / "a.md").write_text("stays latest\n")
    work = write_cfg(tmp_path / "work", md=md)
    base = ["--config", str(work / "docrag.toml"), "add", "--category", "docs", "--vendor", "v", "--tool", "t",
            "--no-index"]
    assert cli.main([*base, str(src), "--version", "1"]) == 0
    assert cli.main([*base, str(src / "x.MD"), "--version", "2"]) == 0
    listed = docrag(["ls", "docs/v/t/v1"], work, env).stdout
    assert "a.md" in listed and "x.MD_assets" not in listed and "x.MD" not in listed
    every = docrag(["ls", "docs/v/t/v1", "--all-versions"], work, env).stdout
    assert "x.MD_assets/" in every


def test_stage_cleanup_keeps_a_stage_whose_lock_is_misreported(tmp_path, monkeypatch):
    """A share that says a live writer's stage lock is missing must not get that stage deleted (council 24-25)."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    store.ingest_file(md, raw, "a.md", b"a", store.IngestOpts("docs", "v", "t", "1", compress=False))
    stage = md / "docs/v/t/v1" / (".ingest-stage." + "a" * 32)
    stage.mkdir()
    (stage / ".lock").write_bytes(b"")
    (stage / ".doc").write_text("in progress")
    real_open = Path.open

    def lying_open(path, *args, **kwargs):
        if path == stage / ".lock":
            raise FileNotFoundError(errno.ENOENT, "not found", str(path))
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", lying_open)
    store._remove_stages(md.resolve(), set())
    monkeypatch.undo()
    assert (stage / ".doc").is_file()


@pytest.mark.parametrize("to_compressed", [True, False])
def test_compression_change_keeps_the_journal_when_the_old_copy_may_remain(tmp_path, monkeypatch, to_compressed):
    """Council 26: replacing x.md with x.md.zst (or back) drops the old row only once the old file is confirmed
    gone. A misreported "not found" from unlink keeps the plan journalled, and the replay finishes the job."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    store.ingest_file(md, raw, "x.md", b"one", store.IngestOpts("docs", "v", "t", "1", compress=not to_compressed))
    v1 = md / "docs/v/t/v1"
    old = v1 / ("x.md" if to_compressed else "x.md.zst")
    unlink = Path.unlink

    def lying_unlink(path, *args, **kwargs):
        if path == old:  # leaves the file, says "not found" (which missing_ok would swallow, as the real one does)
            if kwargs.get("missing_ok") or (args and args[0]):
                return None
            raise FileNotFoundError(errno.ENOENT, "not found", str(path))
        return unlink(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", lying_unlink)
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "x.md", b"two",
                              store.IngestOpts("docs", "v", "t", "1", replace=True, compress=to_compressed))
    assert (md / ".pending.json").exists()
    store.clean_stages(md, raw)
    assert not old.exists() and not (md / ".pending.json").exists()
    assert [Path(p).name for p in store.read_manifest(v1 / "manifest.tsv")] == [
        "x.md.zst" if to_compressed else "x.md"]


def test_ownership_preflight_rechecks_a_misread_marker_under_the_lock(tmp_path, monkeypatch):
    """Council 26: the unlocked ownership preflight can see a marker listed but not yet readable while another
    writer claims the store; it checks again under the owner lock instead of failing the add."""
    from docrag_ingest import store

    md, raw = (tmp_path / "md").resolve(), (tmp_path / "raw").resolve()
    store.ingest_file(md, raw, "a.md", b"a", store.IngestOpts("docs", "v", "t", "1", compress=False))
    marker, read, lied = md / ".docrag-owner", Path.read_bytes, []

    def once(path, *args, **kwargs):
        if path == marker and not lied:
            lied.append(path)
            raise FileNotFoundError(errno.ENOENT, "not found", str(path))
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_bytes", once)
    store.ownership(md, raw, claim=False)
    assert lied


def test_format_marker_survives_a_misreported_missing_folder(tmp_path, monkeypatch):
    """Council 26: when the marker and then its folder both look missing, the folder's absence must be confirmed
    too, so a store of another format is never overwritten."""
    from docrag_ingest import store

    md = tmp_path / "md"
    md.mkdir()
    marker = md / ".docrag-format"
    marker.write_bytes(b"9.0.0\n")
    read, listdir = Path.read_bytes, os.listdir

    def no_marker(path, *args, **kwargs):
        if path == marker:
            raise FileNotFoundError(errno.ENOENT, "not found", str(path))
        return read(path, *args, **kwargs)

    def no_folder(path="."):
        if Path(path) == md:
            raise FileNotFoundError(errno.ENOENT, "not found", str(path))
        return listdir(path)
    monkeypatch.setattr(Path, "read_bytes", no_marker)
    monkeypatch.setattr(os, "listdir", no_folder)
    with pytest.raises(OSError):
        store.check_format(md)
    monkeypatch.undo()
    assert marker.read_bytes() == b"9.0.0\n"


def test_folder_import_never_skips_a_listed_file_silently(tmp_path, monkeypatch):
    """Council 27: a file listed in the input folder that then looks missing stops the import with an error
    instead of being left out while the command succeeds."""
    from docrag_ingest import cli

    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_text("a")
    (src / "b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=tmp_path / "md")
    lstat = os.lstat

    def lying(path, *args, **kwargs):
        if Path(path) == src / "b.md":
            raise FileNotFoundError(errno.ENOENT, "not found", str(path))
        return lstat(path, *args, **kwargs)
    monkeypatch.setattr(os, "lstat", lying)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) != 0
    monkeypatch.undo()
    assert not list((tmp_path / "md").rglob("a.md*"))
    assert cli.main(argv) == 0


def test_folder_import_never_skips_a_subfolder_whose_type_cannot_be_read(tmp_path, monkeypatch):
    """Council 28: when a listing can't tell that an entry is a folder, os.walk lists it as a file. The import
    stops with an error instead of leaving that folder out while the command succeeds."""
    from docrag_ingest import cli

    src = tmp_path / "input"
    (src / "sub").mkdir(parents=True)
    (src / "a.md").write_text("a")
    (src / "sub" / "b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=tmp_path / "md")
    scandir = os.scandir

    class Entry:
        def __init__(self, entry):
            self._entry, self.name, self.path = entry, entry.name, entry.path

        def is_dir(self, **kwargs):
            if self.name == "sub":
                raise OSError(errno.EIO, "I/O error")
            return self._entry.is_dir(**kwargs)

        def __getattr__(self, name):
            return getattr(self._entry, name)

    class Listing:
        def __init__(self, path):
            self._it = scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            return Entry(next(self._it))

    monkeypatch.setattr(os, "scandir", Listing)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) != 0
    monkeypatch.undo()
    assert not list((tmp_path / "md").rglob("a.md*"))
    assert cli.main(argv) == 0
    assert list((tmp_path / "md").rglob("b.md*"))


def test_replaced_original_is_retired_only_when_confirmed_gone(tmp_path, monkeypatch):
    """Council 27: a misreported "not found" while removing a replaced original keeps the journal, so the original
    is never left orphaned in raw/ with the journal cleared; the replay removes it."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
    store.ingest_file(md, raw, "x.md", b"one", opts)
    old = raw / next(iter(store.read_manifest(md / "docs/v/t/v1/manifest.tsv").values())).raw_path[4:]
    assert old.is_file()
    unlink = Path.unlink

    def lying(path, *args, **kwargs):
        if path == old:  # leaves the file; missing_ok would swallow the "not found", as the real one does
            if kwargs.get("missing_ok") or (args and args[0]):
                return None
            raise FileNotFoundError(errno.ENOENT, "not found", str(path))
        return unlink(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", lying)
        with pytest.raises(OSError):
            store.ingest_file(md, raw, "x.md", b"two", opts)
    assert old.is_file() and (md / ".pending.json").exists()
    store.clean_stages(md, raw)
    assert not old.exists() and not (md / ".pending.json").exists()


def test_a_batch_whose_names_nest_creates_nothing(tmp_path):
    """Council 27: `a.md` (stored as `a.md.zst`) beside `a.md.zst/b.md` is refused before anything is staged, so
    no empty folder is left to block the corrected retry."""
    import shutil

    from docrag_ingest import cli

    src, md = tmp_path / "input", tmp_path / "md"
    (src / "a.md.zst").mkdir(parents=True)
    (src / "a.md").write_text("a")
    (src / "a.md.zst/b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) != 0
    assert not list(md.rglob("a.md*"))
    shutil.rmtree(src / "a.md.zst")
    assert cli.main(argv) == 0


def test_a_later_name_nesting_under_a_stored_document_is_refused_plainly(tmp_path, capsys):
    """Council 30: after `a.md` is stored, a later `a.md.zst/b.md` in the same version is refused with a plain
    sentence before anything is staged, not with a raw "[Errno 17] File exists"."""
    from docrag_ingest import cli

    first, later, md = tmp_path / "first", tmp_path / "later", tmp_path / "md"
    first.mkdir()
    (first / "a.md").write_text("a")
    (later / "a.md.zst").mkdir(parents=True)
    (later / "a.md.zst/b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", "--category", "docs", "--vendor", "v", "--tool", "t",
            "--version", "1", "--no-index"]
    assert cli.main([*argv, str(first)]) == 0
    capsys.readouterr()
    assert cli.main([*argv, str(later)]) != 0
    err = capsys.readouterr().err
    assert "would need the same path as a document and as a folder" in err and "Errno" not in err


def test_code_spans_end_at_thematic_breaks_and_underlines(tmp_path, env):
    """Council 27: a backtick above a `***`, `---` or `___` line, or a setext underline, never pairs with one below
    it, so an image after the lower backtick is imported and cited by writer and reader alike."""
    from docrag_ingest import cli

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    for color, name in enumerate(("one", "two", "three", "four")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text("Para `tick\n***\n![one](one.png) RULESTAR `\n\n"
                              "Para `tick\n- - -\n![two](two.png) RULEDASH `\n\n"
                              "Head `tick\n---\n![three](three.png) SETEXTDASH `\n\n"
                              "Head `tick\n===\n![four](four.png) SETEXTEQ `\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
                     "--tool", "t", "--version", "1", "--no-index"]) == 0
    assert len(list(md.rglob("fig_*.png"))) == 4
    found = docrag(["grep", "RULESTAR|RULEDASH|SETEXTDASH|SETEXTEQ"], work, env).stdout.splitlines()
    for word, figure in (("RULESTAR", "fig_001"), ("RULEDASH", "fig_002"), ("SETEXTDASH", "fig_003"),
                         ("SETEXTEQ", "fig_004")):
        line = next(line for line in found if word in line)
        assert f"{figure}.png" in line and "[figure:" in line, line


def test_short_underlines_end_code_spans_and_spaced_rules_end_lists(tmp_path, env):
    """Council 28: a `--` setext underline ends a code span like `---` does, and a thematic break with spaces
    (`- - -`, `* * *`) is never a list item: it ends a list, so an indented example image after it stays code
    for writer and reader alike."""
    from docrag_ingest import cli

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    for color, name in enumerate(("real", "example", "listed")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text("Head `tick\n--\n![real](real.png) SHORTSETEXT `\n")
    (src / "b.md").write_text("Intro\n\n- - -\n    ![example](example.png) SPACEDRULE\n")
    (src / "c.md").write_text("- item\n* * *\n    ![listed](listed.png) AFTERLIST\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
                     "--tool", "t", "--version", "1", "--no-index"]) == 0
    assert [p.parent.name for p in md.rglob("fig_*.png")] == ["a_assets"]
    found = docrag(["grep", "SHORTSETEXT|SPACEDRULE|AFTERLIST"], work, env).stdout.splitlines()
    assert "[figure:" in next(line for line in found if "SHORTSETEXT" in line)
    for word in ("SPACEDRULE", "AFTERLIST"):
        line = next(line for line in found if word in line)
        assert "[figure:" not in line, line


def test_examples_after_a_nearly_flush_rule_or_a_closing_fence_stay_code(tmp_path, env):
    """Council 29: ` * * *` (one space in) ends the list above it, and an indented line right after a closing
    fence is code, so neither example image is imported or cited, by writer and reader alike."""
    from docrag_ingest import cli

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    for color, name in enumerate(("one", "two", "real")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text("- item\n * * *\n    ![one](one.png) LISTRULE\n")
    (src / "b.md").write_text("```\ncode\n```\n    ![two](two.png) AFTERFENCE\n"
                              "- item\n~~~\ncode\n~~~\n    ![two](two.png) LISTFENCE\n")
    (src / "c.md").write_text("- item\n\n  * * *\n\n![real](real.png) INLIST\n")
    # council 31: the list item's own content column decides, not a fixed two spaces
    (src / "d.md").write_text("1. item\n  ~~~\nx\n  ~~~\n    ![one](one.png) ORDERED\n")
    (src / "e.md").write_text("10. item\n   ***\n    ![one](one.png) TENRULE\n")
    (src / "f.md").write_text("-   item\n   ~~~\nx\n   ~~~\n    ![one](one.png) WIDE\n")
    # council 32: a fence at the item's content column is a fence inside the item
    (src / "g.md").write_text("10. item\n\n    ~~~\n    ![one](one.png) ITEMFENCE\n    ~~~\n")
    (src / "h.md").write_text("-   item\n\n    ```\n    ![one](one.png) WIDEFENCE\n    ```\n")
    # council 33: a fence can open on the list marker's own line
    (src / "i.md").write_text("10. ~~~\n    ![one](one.png) MARKERFENCE\n    ~~~\n")
    # council 34: a tab after the marker is one character but several columns; the item goes on after the fence
    (src / "j.md").write_text("-\t~~~\n    ![one](one.png) TABFENCE\n    ~~~\n")
    (src / "k.md").write_text("10. ~~~\ncode\n~~~\n\n![real](real.png) AFTERITEMFENCE\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
                     "--tool", "t", "--version", "1", "--no-index"]) == 0
    assert sorted(p.parent.name for p in md.rglob("fig_*.png")) == ["c_assets", "k_assets"]
    found = docrag(["grep", "LISTRULE|AFTERFENCE|LISTFENCE|INLIST|ORDERED|TENRULE|WIDE|ITEMFENCE|MARKERFENCE|TABFENCE|AFTERITEMFENCE"],
                   work,
                   env).stdout.splitlines()
    for word in ("INLIST", "AFTERITEMFENCE"):
        assert "[figure:" in next(line for line in found if word in line)
    for word in ("LISTRULE", "AFTERFENCE", "LISTFENCE", "ORDERED", "TENRULE", "WIDE", "ITEMFENCE", "WIDEFENCE",
                 "MARKERFENCE", "TABFENCE"):
        line = next(line for line in found if word in line)
        assert "[figure:" not in line, line


def test_lists_in_any_script_never_crash_the_reader(tmp_path, env):
    """Council 34: a tab or a multi-byte character after a list marker, and non-ASCII digits (`١.`, not a list
    marker in CommonMark), never make grep or MCP fail: list columns are kept apart from byte offsets."""
    folder = tmp_path / "md/docs/v/t/v1"
    folder.mkdir(parents=True)
    (folder / "x.md").write_text("-\t中文 <!-- c --> ALPHA\n\n١. text BETA\n\n- 中文\n  ~~~\n  GAMMA\n  ~~~\n"
                                 "\n1.\t١٢ DELTA\n", encoding="utf-8")
    work = write_cfg(tmp_path / "work", md=tmp_path / "md")
    found = docrag(["grep", "ALPHA|BETA|GAMMA|DELTA"], work, env)
    assert found.returncode == 0, found.stderr
    assert all(word in found.stdout for word in ("ALPHA", "BETA", "GAMMA", "DELTA"))
    reply = docrag(["mcp"], work, env, stdin=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "grep", "arguments": {"patterns": ["ALPHA"]}}}) + "\n")
    assert reply.returncode == 0 and "ALPHA" in reply.stdout, reply.stderr


def test_grep_scans_long_comment_lines_in_linear_time(tmp_path, env):
    """Council 27: tens of thousands of comments and code spans on one line don't make grep quadratic."""
    import time

    folder = tmp_path / "md/docs/v/t/v1"
    folder.mkdir(parents=True)
    (folder / "x.md").write_text("<!-- x --> `a` " * 160_000 + "\n")
    work = write_cfg(tmp_path / "work", md=tmp_path / "md")
    started = time.monotonic()
    assert docrag(["grep", "x"], work, env).returncode == 0
    assert time.monotonic() - started < 5


def test_a_failed_journal_write_leaves_no_orphaned_original(tmp_path, monkeypatch):
    """Council 29: originals are installed just before the journal is written. If that write fails (a full disk),
    the originals it would have named are taken back, so none is left without a row, and a retry stores one."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    store.ingest_file(md, raw, "keep.md", b"kept", opts)
    write = store.atomic_write

    def full(path, *args, **kwargs):
        if Path(path).name == ".pending.json":
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(store, "atomic_write", full)
    with pytest.raises(OSError):
        store.ingest_file(md, raw, "x.md", b"new", opts)
    monkeypatch.undo()
    originals = lambda: sorted(p.name for p in raw.rglob("*") if p.is_file() and not p.name.startswith("."))  # noqa: E731
    assert originals() == ["keep.md"]
    store.ingest_file(md, raw, "x.md", b"new", opts)
    assert originals() == ["keep.md", "x.md"]
    rows = store.read_manifest(md / "docs/v/t/v1/manifest.tsv")
    assert sorted(m.raw_path.rsplit("/", 1)[-1] for m in rows.values()) == ["keep.md", "x.md"]


def test_a_journal_written_despite_an_error_keeps_its_originals(tmp_path, monkeypatch):
    """Council 30: the journal's rename can succeed and still raise. Its originals are then kept, because the
    journal names them, and the next write replays it instead of finding the store blocked."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    write = store.atomic_write

    def late(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if Path(path).name == ".pending.json":
            raise OSError(errno.EIO, "I/O error after the rename")

    monkeypatch.setattr(store, "atomic_write", late)
    with pytest.raises(OSError):
        store.ingest_file(md, raw, "x.md", b"new", opts)
    monkeypatch.undo()
    store.ingest_file(md, raw, "y.md", b"next", opts)
    rows = store.read_manifest(md / "docs/v/t/v1/manifest.tsv")
    assert sorted(m.raw_path.rsplit("/", 1)[-1] for m in rows.values()) == ["x.md", "y.md"]
    for m in rows.values():
        assert (raw / m.raw_path[4:]).is_file()


@pytest.mark.parametrize("error", [OSError(errno.EIO, "I/O error"), KeyboardInterrupt()])
def test_a_batch_that_fails_while_installing_originals_leaves_none(tmp_path, monkeypatch, error):
    """Council 30: an error installing the second original of a batch takes back the first, so a failed batch
    leaves no original without a row and a retry stores exactly one per document. Council 34: an interrupt too."""
    from docrag_ingest import cli, store

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "a.md").write_text("a")
    (src / "b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    publish, calls = store.publish_original, []

    def failing(tmp, path):
        calls.append(path)
        if len(calls) == 2:
            raise error
        publish(tmp, path)

    monkeypatch.setattr(store, "publish_original", failing)
    try:
        assert cli.main(argv) != 0
    except KeyboardInterrupt:
        pass
    monkeypatch.undo()
    originals = lambda: sorted(p.name for p in (tmp_path / "raw").rglob("*")  # noqa: E731
                               if p.is_file() and not p.name.startswith("."))
    assert originals() == []
    assert cli.main(argv) == 0
    assert originals() == ["a.md", "b.md"]


@pytest.mark.parametrize("when", ["after", "before"])
def test_a_fault_around_the_document_rename_leaves_a_readable_store(tmp_path, env, monkeypatch, when):
    """Council 31: an I/O error right after the document's rename (which committed) leaves the published figures
    in place so the next write finishes the plan; one right before it (nothing committed) rolls back and removes
    the plan's new original. Either way the store stays readable and holds one original per row, for a first
    import and for a replacement."""
    from docrag_ingest import cli

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    work = write_cfg(tmp_path / "work", md=md)

    def put(text, color, *extra):
        (src / "x.md").write_text(f"{text}\n\n![Fig](p.png)\n")
        (src / "p.png").write_bytes(png_bytes(color))
        return cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor",
                         "v", "--tool", "t", "--version", "1", "--no-index", *extra])

    def faulty(fail):
        replace = os.replace

        def wrapped(a, b, *args, **kwargs):
            name = Path(a).name
            if fail[0] and when == "after" and name == ".doc":
                fail[0] = False
                replace(a, b, *args, **kwargs)
                raise OSError(errno.EIO, "I/O error after the rename")
            if fail[0] and when == "before" and name.endswith("_assets") and Path(b).name.endswith("_assets"):
                fail[0] = False
                raise OSError(errno.EIO, "I/O error before the rename")
            return replace(a, b, *args, **kwargs)
        return wrapped

    originals = lambda: sorted(p.parent.name.split("-")[0] for p in (tmp_path / "raw").rglob("x.md"))  # noqa: E731
    for step, (text, color, extra) in enumerate((("first", 0, ()), ("second", 1, ("--replace",)))):
        monkeypatch.setattr(os, "replace", faulty([True]))
        assert put(text, color, *extra) != 0
        monkeypatch.undo()
        if when == "before":
            assert originals() == ["v1"] * step  # the failed plan's own original is gone
        assert put(text, color, *extra) == 0
        listing = docrag(["ls", "docs/v/t/v1"], work, env)
        assert listing.returncode == 0, listing.stderr
        assert text in docrag(["read", "docs/v/t/v1/x.md"], work, env).stdout
        assert originals() == ["v1"]


def test_a_rolled_back_plan_keeps_its_original_until_the_journal_drops_it(tmp_path, env, monkeypatch):
    """Council 32: recovery removes a rolled-back plan's original only after the journal stops naming the plan.
    If the write before that fails, the original stays, and the replay can still publish the plan with it."""
    from docrag_ingest import cli, store

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.md").write_text("first\n\n![Fig](p.png)\n")
    (src / "p.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    cfg = ["--config", str(work / "docrag.toml")]
    replace, write, fail = os.replace, store.atomic_write, {"assets": True, "token": True}

    def rename(a, b, *args, **kwargs):
        if fail["assets"] and Path(a).name.endswith("_assets") and Path(b).name.endswith("_assets"):
            fail["assets"] = False
            raise OSError(errno.EIO, "I/O error before the rename")
        return replace(a, b, *args, **kwargs)

    def token(path, *args, **kwargs):
        if fail["token"] and Path(path).name == ".publication":
            fail["token"] = False
            raise OSError(errno.EIO, "I/O error writing the token")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(os, "replace", rename)
    monkeypatch.setattr(store, "atomic_write", token)
    assert cli.main([*cfg, "add", str(src), "--category", "docs", "--vendor", "v", "--tool", "t", "--version", "1",
                     "--no-index"]) != 0
    monkeypatch.undo()
    originals = lambda: list((tmp_path / "raw").rglob("x.md"))  # noqa: E731
    assert (md / ".pending.json").exists() and originals()  # the journal still names it, so it stays
    assert cli.main([*cfg, "clean-stages"]) == 0  # the stage is intact, so the replay publishes the document
    rows = store.read_manifest(md / "docs/v/t/v1/manifest.tsv")
    assert not (md / ".pending.json").exists() and len(rows) == 1 and len(originals()) == 1
    assert (tmp_path / next(iter(rows.values())).raw_path).is_file()
    assert docrag(["ls", "docs"], work, env).returncode == 0


@pytest.mark.parametrize("fault", ["crash", "interrupt"])
def test_a_rolled_back_plans_original_never_outlives_a_crash(tmp_path, env, monkeypatch, fault):
    """Council 33: a rolled-back plan's original is listed in md/.unused-originals.json before the journal changes.
    A crash right after the journal update, or an interrupt at the token write, leaves the list (or the journal)
    behind, and the next recovery removes the unused original. No row ever lacks its original."""
    from docrag_ingest import cli, store

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.md").write_text("first\n\n![Fig](p.png)\n")
    (src / "p.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    cfg = ["--config", str(work / "docrag.toml")]
    replace, write, sweep = os.replace, store.atomic_write, getattr(store, "_sweep_unused", None)
    fail = {"assets": True, "late": True}

    def rename(a, b, *args, **kwargs):
        if fail["assets"] and Path(a).name.endswith("_assets") and Path(b).name.endswith("_assets"):
            fail["assets"] = False
            raise OSError(errno.EIO, "I/O error before the rename")
        return replace(a, b, *args, **kwargs)

    def token(path, *args, **kwargs):
        if fault == "interrupt" and fail["late"] and Path(path).name == ".publication":
            fail["late"] = False
            raise KeyboardInterrupt
        return write(path, *args, **kwargs)

    def died(*args, **kwargs):  # the process stops right after the journal update
        if fault == "crash" and fail["late"] and not (md / ".pending.json").exists():
            fail["late"] = False
            return None
        return sweep(*args, **kwargs)

    monkeypatch.setattr(os, "replace", rename)
    monkeypatch.setattr(store, "atomic_write", token)
    monkeypatch.setattr(store, "_sweep_unused", died, raising=False)
    try:
        assert cli.main([*cfg, "add", str(src), "--category", "docs", "--vendor", "v", "--tool", "t",
                         "--version", "1", "--no-index"]) != 0
    except KeyboardInterrupt:
        pass
    monkeypatch.undo()
    for row in store.load_all_manifests(md).values():
        assert (tmp_path / row.raw_path).is_file()
    assert cli.main([*cfg, "clean-stages"]) == 0
    rows = store.load_all_manifests(md)
    assert sorted(p.name for p in (tmp_path / "raw").rglob("x.md")) == ["x.md"] * len(rows)
    assert not (md / ".unused-originals.json").exists() and not (md / ".pending.json").exists()
    listing = docrag(["ls"], work, env)
    assert listing.returncode == 0, listing.stderr


def test_two_documents_never_share_a_figure_folder(tmp_path, capsys):
    """Council 28: `x.MD` and `x.MD.md` would both keep figures in `x.MD_assets/`. The writer refuses that before it
    installs anything, in one batch or across two runs, so no original is left without a manifest row."""
    from docrag_ingest import cli

    def add(*files):
        return cli.main(["--config", str(work / "docrag.toml"), "add", *map(str, files), "--category", "docs",
                         "--vendor", "v", "--tool", "t", "--version", "1", "--no-index"])

    src, md, raw = tmp_path / "input", tmp_path / "md", tmp_path / "raw"
    src.mkdir()
    (src / "one.png").write_bytes(png_bytes(0))
    (src / "two.png").write_bytes(png_bytes(1))
    (src / "x.MD").write_text("![One](one.png)\n")
    (src / "x.MD.md").write_text("![Two](two.png)\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert add(src) != 0
    assert "share the figure folder" in capsys.readouterr().err
    originals = lambda: [p.name for p in raw.rglob("*") if p.is_file() and not p.name.startswith(".")]  # noqa: E731
    assert originals() == []
    assert add(src / "x.MD") == 0
    assert add(src / "x.MD.md") != 0
    assert "share the figure folder" in capsys.readouterr().err
    assert originals() == ["x.MD"]
    assert not list(md.rglob(".pending*"))


def test_pending_figures_of_a_mixed_case_markdown_name_are_refused(tmp_path, env, monkeypatch):
    """`x.MD` keeps its figures in `x.MD_assets/` (the writer strips `.md` case-sensitively), so the reader must
    guard that folder while a replacement is journalled, not `x_assets/` (council 22)."""
    from docrag_ingest import cli, store

    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.MD").write_text("![One](one.png)\n")
    (src / "one.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) == 0
    figures = [p for p in md.rglob("fig_001.png")]
    assert [p.parent.name for p in figures] == ["x.MD_assets"]
    (src / "one.png").write_bytes(png_bytes(1))
    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
        assert cli.main([*argv, "--replace"]) != 0
    image = docrag(["image", figures[0].relative_to(md).as_posix()], work, env)
    assert image.returncode and "needs recovery" in image.stderr


def test_pending_figure_scope_and_sibling_versions(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")

    def convert(stage, name):
        assets = stage / (store.assets_stem(name) + "_assets")
        assets.mkdir()
        (assets / "fig_001.png").write_bytes(png_bytes())
        return "body", "test"

    for name in ("x.pdf", "y.pdf"):
        store.ingest_file(md, raw, name, b"pdf", opts, convert)

    def crash(*args):
        raise OSError("interrupted")

    opts.version = "2"
    with monkeypatch.context() as patch:
        patch.setattr(store, "write_manifest", crash)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, raw, "x.pdf", b"new", opts, convert)
    cfg_dir = write_cfg(tmp_path, md=md)
    (md / "loose.md").write_text("unrelated")
    assert "unrelated" in docrag(["read", "loose.md"], cfg_dir, env).stdout
    for command, suffix in (("read", ".md"), ("stat", ".md.zst"), ("image", "_assets/fig_001.png")):
        bad = docrag([command, "docs/v/t/v1/x" + suffix], cfg_dir, env)
        good = docrag([command, "docs/v/t/v1/y" + suffix], cfg_dir, env)
        assert bad.returncode and "needs recovery" in bad.stderr
        assert not good.returncode, good


@pytest.mark.skipif(os.name == "nt", reason="POSIX pathconf")
@pytest.mark.parametrize("kind", ["checksum", "raw-temp", "sibling-manifest-temp", "figure"])
def test_preflight_checks_generated_siblings(tmp_path, env, monkeypatch, kind):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False)
    first = store.ingest_file(md, raw, "x.md", b"one", opts)
    opts.version = "2"
    version = md / "docs/v/t/v2"
    limit_dir, extra = {
        "checksum": (version, 60),
        "raw-temp": (raw / "docs/v/t" / ("v2-" + store.sha256_hex(b"two")[:12]), 25),
        "sibling-manifest-temp": (version.parent / "v1", 25),
        "figure": (version / "sub", 18),
    }[kind]
    limit_dir.mkdir(parents=True, exist_ok=True)
    pathconf = os.pathconf

    def limit(parent, key):
        if key == "PC_PATH_MAX" and parent == limit_dir:
            return len(os.fsencode(parent)) + extra
        return pathconf(parent, key)

    def convert(stage, name):
        (stage / "x_assets").mkdir()
        (stage / "x_assets/fig_001.png").write_bytes(png_bytes())
        return "body", "fake"

    write = store.atomic_write

    def guard(path, *args):
        assert path.name != ".pending.json"
        return write(path, *args)

    monkeypatch.setattr(os, "pathconf", limit)
    monkeypatch.setattr(store, "atomic_write", guard)
    name = limit_dir.name + "/x.pdf" if kind == "figure" else "x.md"
    with pytest.raises(ValueError, match="Shorten"):
        store.ingest_file(md, raw, name, b"two", opts, convert)
    assert (tmp_path / first["raw_path"]).read_bytes() == b"one"


def test_rejected_path_leaves_nothing_for_cleanup(tmp_path, env):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    store.ingest_file(md, raw, "good.md", b"ok", opts)
    opts.version = "2"
    with pytest.raises(ValueError, match="Shorten"):
        store.ingest_file(md, raw, "x" * 250 + ".md", b"long", opts)
    assert not list(md.rglob(".ingest-stage.*"))
    assert store.clean_stages(md, raw) == 0


@pytest.mark.parametrize("enabled,expected", [(0, 260), (1, 32767), (None, 260)])
def test_windows_registry_path_limit(monkeypatch, enabled, expected):
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace
    from docrag_ingest import store

    def query(key, name):
        assert name == "LongPathsEnabled"
        if enabled is None:
            raise FileNotFoundError
        return enabled, 4

    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_LOCAL_MACHINE=1, OpenKey=lambda *args: nullcontext(), QueryValueEx=query))
    assert store._windows_path_limit.__wrapped__() == expected


def test_plain_checksum_rejected_before_conversion(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    check = store.check_names

    def limit(parent, rel):
        if rel.startswith(".plain-"):
            raise store._PathLimit("Shorten the checksum path.")
        check(parent, rel)

    monkeypatch.setattr(store, "check_names", limit)
    with pytest.raises(ValueError, match="Shorten"):
        store.ingest_file(md, raw, "a.pdf", b"fake", store.IngestOpts("docs", "v", "t", "1", compress=False),
                          lambda *args: pytest.fail("conversion started before checksum preflight"))
    assert not list(md.rglob("a.md")) and not list(raw.rglob("a.pdf"))


def test_windows_full_path_counts_utf16_and_terminator(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from docrag_ingest import store

    monkeypatch.setattr(store, "os", SimpleNamespace(name="nt", sep=os.sep))
    monkeypatch.setattr(store, "_windows_path_limit", lambda: 260)
    room = 259 - len(str(tmp_path).encode("utf-16-le")) // 2 - 1
    name = "a" * (room - 2) + "😀"
    store.check_names(tmp_path, name)
    with pytest.raises(ValueError, match="260"):
        store.check_names(tmp_path, name + "b")
    monkeypatch.setattr(store, "_windows_path_limit", lambda: 32767)
    store.check_names(tmp_path, name + "b")


_WRITE_ROOTS = 'md_dir="chosen"\nraw_dir="originals"\narchive_dir="history"'
_REMOTE = 'mode="remote"\nserver_url="http://127.0.0.1:1"\n'


@pytest.mark.parametrize("config,flags,allowed,read_allowed", [
    # Reads need only md_dir. Writes also need explicit raw and archive roots.
    ('[[sources]]\nname="central"\nmd_dir="chosen"', [], False, True),
    (None, [], False, None),
    ("", [], False, None),
    ("[paths]", [], False, None),
    ('[paths]\nraw_dir="originals"\narchive_dir="history"', [], False, None),
    ('[[sources]]\nname="central"\nraw_dir="originals"\narchive_dir="history"', [], False, False),
    ('[[sources]]\nname="central"', [], False, False),
    ('[[sources]]\nname="central"\nmd_dir=""', [], False, False),
    ('[[sources]]\nname="central"\ntype="local"\nmd_dir="  "', [], False, False),
    ('[paths]\nwriter=true\n' + _WRITE_ROOTS + '\n[[sources]]\nname="central"', [], False, False),
    ('[[sources]]\nmd_dir="chosen"\n[[sources]]\nname="central"', [], False, False),
    ('[paths]\nmd_dir="chosen"\narchive_dir="history"', [], False, None),
    ('[paths]\nmd_dir="chosen"\nraw_dir="originals"', [], False, None),
    ('[paths]\n' + _WRITE_ROOTS, [], True, None),
    ('[[sources]]\nname="central"\n' + _WRITE_ROOTS, [], True, True),
    ('[paths]\n' + _WRITE_ROOTS + '\n[[sources]]\nmd_dir="other"', [], False, None),
    ('[paths]\nwriter=true\n' + _WRITE_ROOTS + '\n[[sources]]\nmd_dir="other"', [], True, None),
    (_REMOTE + '[paths]\n' + _WRITE_ROOTS, [], False, None),
    (_REMOTE + '[paths]\nwriter=true\n' + _WRITE_ROOTS, [], True, None),
    ('[paths]\nmd_dir="chosen"', ["--raw", "originals", "--archive", "history"], True, None),
    ("", ["--md", "chosen", "--raw", "originals", "--archive", "history"], True, None),
    *[("[paths]\n" + _WRITE_ROOTS, ["--" + key, blank], False, None)
      for key in ("md", "raw", "archive") for blank in ("", "  ")],
    *[('[[sources]]\n' + key + '_dir=" "', [], False, None) for key in ("md", "raw", "archive")],
])
def test_write_destination_contract(tmp_path, env, config, flags, allowed, read_allowed):
    if read_allowed is not None:
        reader = write_cfg(tmp_path / "reader", extra=config)
        for folder, text in (("corpus/md", "corpus"), ("chosen", "chosen")):
            (reader / folder).mkdir(parents=True)
            (reader / folder / "x.md").write_text(text)
        result = docrag(["grep", "corpus|chosen"], reader, env)
        if read_allowed:
            assert result.returncode == 0 and "chosen" in result.stdout and "corpus" not in result.stdout
        else:
            assert result.returncode == 1 and "md_dir" in result.stderr and not result.stdout
    for run, command in ((docrag, "ingest"), (ingest, "add")):
        cwd = tmp_path / command
        cwd.mkdir()
        if config is not None:
            write_cfg(cwd, allow_upload=True, extra=config)
        (cwd / "x.md").write_text("original")
        args = [command, "x.md", "--vendor", "v", "--tool", "t", "--version", "1", *flags]
        result = run(args, cwd, env)
        if not allowed:
            assert result.returncode == 1 and "URL" not in result.stderr, result
            assert {p.name for p in cwd.iterdir()} <= {"docrag.toml", "x.md"}
            continue
        assert result.returncode == 0, result.stderr
        row, = json.loads(result.stdout)["results"]
        assert (cwd / "chosen" / row["path"]).is_file()
        rel = Path(row["raw_path"]).relative_to("raw")
        assert (cwd / "originals" / rel).read_text() == "original"
        (cwd / "x.md").write_text("replacement")
        assert run([*args, "--replace"], cwd, env).returncode == 0
        assert (cwd / "history" / rel).read_text() == "original"
        assert not (cwd / "corpus").exists()


@pytest.mark.parametrize("name", ["mine,extra", "a:b", "a b", "a\tb", "a\u2003b"])
def test_unaddressable_source_names(tmp_path, env, name):
    write_cfg(tmp_path, extra=f'[[sources]]\nname={json.dumps(name)}\n{_WRITE_ROOTS}')
    for run, cmd in ((docrag, "sources"), (ingest, "index")):
        result = run([cmd], tmp_path, env)
        assert result.returncode == 1 and "without commas, colons or whitespace" in result.stderr


def test_dot_md_explicit_siblings(tmp_path, env):
    config = write_cfg(tmp_path / "md", allow_upload=True, extra='[paths]\nmd_dir="."\nraw_dir="../raw"\narchive_dir="../archive"')
    source = tmp_path / "sample.md"
    source.write_text("hello")
    args = [str(source), "--vendor", "v", "--tool", "t", "--version", "1"]
    for run, cmd in ((docrag, "ingest"), (ingest, "add")):
        assert run([cmd, *args], config, env).returncode == 0
    assert all((tmp_path / root / ".docrag-owner").is_file() for root in ("md", "raw", "archive"))


@pytest.mark.parametrize("replacement", ["empty", "other"])
def test_swapped_upload_store(tmp_path, env, replacement):
    from conftest import empty_store
    root = tmp_path / "live"
    empty_store(root / "md")
    expected = (root / "md/.docrag-owner").read_text().split()[1]
    root.rename(tmp_path / "offline")
    root.mkdir()
    if replacement == "other":
        empty_store(root / "md")
    before = set(root.rglob("*"))
    source = tmp_path / "upload.md"
    source.write_text("hello")
    result = add(root, [source], tmp_path, dict(env, DOCRAG_EXPECTED_STORE_ID=expected))
    assert result.returncode == 1 and "mount" in result.stderr
    assert set(root.rglob("*")) == before


def test_batch_finish_reports_confirmed_files(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import cli

    config = write_cfg(tmp_path, md=tmp_path / "md") / "docrag.toml"
    files = [tmp_path / f"{name}.md" for name in "abc"]
    for path in files:
        path.write_text("original")
    rename = os.replace

    def fail(src, dst):
        if dst.name == "b.md.zst":
            raise OSError("rename failed")
        rename(src, dst)

    monkeypatch.setattr(os, "replace", fail)
    monkeypatch.setenv("DOCRAG_REPORT_PROGRESS", "1")
    assert cli.main(["--config", str(config), "add", *map(str, files),
                     "--vendor", "v", "--tool", "t", "--version", "1"]) == 1
    out, error = capsys.readouterr()
    assert "Published 2 of 3" in error and "b.md.zst" in error
    assert error.count("docrag-ingest result:") == 2
    assert [Path(r["path"]).name for r in json.loads(out)["results"]] == ["a.md.zst", "c.md.zst"]


def test_batch_unchanged_after_staging_withdraws_registration(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    job = tmp_path / "job"
    job.mkdir()
    monkeypatch.setenv("DOCRAG_WRITER_TMP", str(job))
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    names = ["a.md", "b.md"]
    for name in names:
        store.ingest_file(md, raw, name, b"content", opts)
    batch = store.PublicationBatch(md, raw, opts, names)
    opts.batch = batch
    # Simulate a document becoming intact between preflight and the locked recheck.
    monkeypatch.setattr(store, "readable_markdown", lambda *_: (job / "stage").exists())
    for name in names:
        opts.markdown_name = batch.names[name]
        assert store.ingest_file(md, raw, name, b"content", opts)["status"] == "already_ingested"
        assert not (job / "stage").exists()
    batch.finish()
    assert not list(md.rglob(".ingest-stage.*"))


def test_upload_rechecks_identity_at_batch_publication(tmp_path, env, monkeypatch):
    from conftest import empty_store
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    empty_store(md)
    owner = (md / ".docrag-owner").read_text().split()[1]
    monkeypatch.setenv("DOCRAG_EXPECTED_STORE_ID", owner)
    opts = store.IngestOpts("docs", "v", "t", "1")
    batch = store.PublicationBatch(md, raw, opts, ["one.md", "two.md"])
    opts.batch = batch
    for name in batch.names:
        opts.markdown_name = batch.names[name]
        store.ingest_file(md, raw, name, b"sample", opts)
    # A different, internally consistent store now occupies the mount.
    for role in ("md", "raw", "archive"):
        (tmp_path / role / ".docrag-owner").write_bytes(f"{role} {'0' * 32}\n".encode())
    with pytest.raises(ValueError, match="mount"):
        batch.finish()
    assert not list(md.rglob("manifest.tsv")) and not (md / ".pending.json").exists()
    assert not list(raw.rglob("*.md"))


def test_interrupt_at_stage_creation_withdraws_registration(tmp_path, env, monkeypatch):
    from docrag_ingest import store

    job = tmp_path / "job"
    job.mkdir()
    monkeypatch.setenv("DOCRAG_WRITER_TMP", str(job))
    mkdir = Path.mkdir

    def interrupt(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path.name.startswith(".ingest-stage."):
            assert (job / "stage").exists()
            raise KeyboardInterrupt

    monkeypatch.setattr(Path, "mkdir", interrupt)
    with pytest.raises(KeyboardInterrupt):
        store.ingest_file(tmp_path / "md", tmp_path / "raw", "a.md", b"content",
                          store.IngestOpts("docs", "v", "t", "1"))
    assert not (job / "stage").exists()
    assert not list(tmp_path.rglob(".ingest-stage.*"))


def test_comma_version_rejected_before_writing(tmp_path, env):
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    (tmp_path / "x.md").write_text("hello")
    for run, command in ((docrag, "ingest"), (ingest, "add")):
        result = run([command, "x.md", "--vendor", "v", "--tool", "t", "--version", "Q4,2026"], tmp_path, env)
        assert result.returncode == 1 and "Choose a version without commas" in result.stderr
        assert not (tmp_path / "md").exists()


def test_add_reaps_only_abandoned_stages(tmp_path, env):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    names = ["live.md", "second.md"]
    batch = store.PublicationBatch(md, raw, opts, names)
    opts.batch = batch
    for name in names:
        opts.markdown_name = batch.names[name]
        store.ingest_file(md, raw, name, b"live", opts)
    live, second = (md / plan["stage"] for plan in batch.plans)
    dead = live.with_name(".ingest-stage." + "d" * 32)
    dead.mkdir()
    with store.Lock(dead / ".lock"):
        (dead / ".doc").write_bytes(b"abandoned")
    source = tmp_path / "next.md"
    source.write_text("next")
    result = add(tmp_path, [source], tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert not dead.exists() and (live / ".doc").exists() and (second / ".doc").exists()
    with pytest.raises(store.BatchChanged):
        batch.finish()
    assert not live.exists() and not second.exists()


def test_add_cleanup_preserves_active_conversion(tmp_path, env):
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    source = tmp_path / "other.md"
    source.write_text("other")

    def convert(stage, name):
        result = add(tmp_path, [source], tmp_path, env)
        assert result.returncode == 0, result.stderr
        assert stage.is_dir()
        return "converted", "test"

    row = store.ingest_file(md, raw, "a.pdf", b"test", store.IngestOpts("docs", "v", "t", "1"), convert)
    assert store.read_text_maybe_zst(md / row["path"]) == "converted"
    assert not list(md.rglob(".ingest-stage.*"))


@pytest.mark.parametrize("group", [32, 500])
def test_sync_manifest_writes_per_group(tmp_path, env, monkeypatch, group):
    from docrag_ingest import sharepoint, store

    # Skip per-document file I/O, but run publication, journalling, latest
    # selection and atomic manifest replacement for every actual sync group.
    def install(md, raw, plan, row, old, verified, rows):
        rows[row.md_path] = row
        return md / plan["stage"]

    write = store.write_manifest

    def count(folder, rows):
        sizes.append(len(rows))
        write(folder, rows)

    monkeypatch.setattr(store, "_check_plan_paths", lambda *args: None)
    monkeypatch.setattr(store, "_apply_plan", install)
    monkeypatch.setattr(store, "write_manifest", count)
    monkeypatch.setattr(store, "PUBLICATION_SIZE", group)
    for n in (128, 512, 2048, 10000):
        sizes = []
        root = tmp_path / str(n)
        md = root / "md"
        batch = store.PublicationBatch(md, root / "raw", store.IngestOpts("docs", "v", "t", "1"), [])
        folder = batch.version_folder(md / "docs/v/t", "1")
        with sharepoint._sync_batches(batch) as flush:
            for i in range(n):
                row = store.Meta(f"docs/v/t/v1/{i}.md", f"raw/docs/v/t/v1-aaaaaaaaaaaa/{i}.md",
                                 "a" * 64, "docs", "v", "t", "v1")
                batch.plans.append(dict(row=vars(row), old=None, figures=False, had_assets=False,
                                        stage=f"docs/v/t/v1/.ingest-stage.{i:032x}"))
                flush()
        # one manifest write per fixed group, so a crash loses at most one group of conversions
        assert sizes == [min(n, k + group) for k in range(0, n, group)]
        assert (folder / "manifest.tsv").read_bytes().count(b"\n") == n + 1
        assert not (md / ".pending.json").exists()


def test_folder_groups_replay(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import cli, store

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
    monkeypatch.setattr(store, "PUBLICATION_SIZE", 2)
    md, raw = tmp_path / "md", tmp_path / "raw"
    src = tmp_path / "input"
    src.mkdir()
    for i in range(6):
        (src / f"{i}.md").write_bytes(b"body")
    write = store.write_manifest
    sizes = []

    def interrupt(folder, rows):
        sizes.append(len(rows))
        if len(sizes) == 2:
            raise OSError("interrupted")
        write(folder, rows)

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_manifest", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            cli.run(["add", "input", "--md", "md", "--raw", "raw", "--archive", "archive",
                     "--vendor", "v", "--tool", "t", "--version", "1"])
    assert sizes == [2, 4]
    assert len(json.loads(capsys.readouterr().out)["results"]) == 2
    assert len(json.loads((md / ".pending.json").read_bytes())) == 2
    store.recover_add(md, raw)  # the journalled second group publishes; the unconverted rest waits for a rerun
    assert len(store.load_all_manifests(md)) == 4
    assert not (md / ".pending.json").exists() and not list(md.rglob(".ingest-stage.*"))
    cli.run(["add", "input", "--md", "md", "--raw", "raw", "--archive", "archive",
             "--vendor", "v", "--tool", "t", "--version", "1"])
    assert len(store.load_all_manifests(md)) == 6


@pytest.mark.parametrize("packed", [False, True])
def test_linked_markdown_contract(tmp_path, env, packed):
    import zipfile
    src = tmp_path / "src"
    (src / "notes").mkdir(parents=True)
    (src / "figures").mkdir()
    doc = src / "notes/read me.md"
    doc.write_bytes(b"![plot](../figures/test%20plot.png)\n")
    img = src / "figures/test plot.png"
    cfg_dir = cfg(tmp_path)
    for red in (10, 50):
        img.write_bytes(png_bytes(red))
        path = src
        if packed:
            path = tmp_path / "docs.zip"
            with zipfile.ZipFile(path, "w") as z:
                for file in (doc, img):
                    z.write(file, file.relative_to(src))
        if red == 50:
            # a published figure never changes silently
            refused = add(tmp_path / "store", [path], cfg_dir, env)
            assert refused.returncode == 3 and "published figure fig_001.png" in refused.stderr, refused.stderr
        proc = add(tmp_path / "store", [path], cfg_dir, env, extra=["--replace"] if red == 50 else [])
        assert proc.returncode == 0, proc.stderr
        row, = json.loads(proc.stdout)["results"]
        assert (tmp_path / "store" / row["raw_path"]).read_bytes() == doc.read_bytes()
        figure = f"{W}/v1.0/notes/read me_assets/fig_001.png"
        assert figure in docrag(["grep", "plot"], cfg_dir, env).stdout
        assert docrag(["image", figure], cfg_dir, env).returncode == 0
        from PIL import Image
        with Image.open(tmp_path / "store/md" / figure) as im:
            assert im.getpixel((0, 0))[0] == red
    old, = (tmp_path / "store/archive").rglob("read me_assets/markdown-images-*/fig_001.png")
    with Image.open(old) as im:
        assert im.getpixel((0, 0))[0] == 10 and not old.stat().st_mode & 0o222
    lone = add(tmp_path / "store", [doc], cfg_dir, env, version="2")
    assert "Missing image" in lone.stdout and "Upload the folder" in lone.stdout


def test_markdown_links_cannot_escape_upload(tmp_path, env):
    src = tmp_path / "notes"
    src.mkdir()
    (tmp_path / "secret.png").write_bytes(png_bytes())
    (src / "doc.md").write_text("![x](%2e%2e/secret.png) ![y](https://example.invalid/y.png)")
    result = add(tmp_path / "store", [src], cfg(tmp_path), env)
    assert result.returncode == 0 and "Missing image" in result.stdout
    assert not list((tmp_path / "store/md").rglob("*.png"))


def test_docmill_manifest_is_readable(tmp_path, env):
    from docrag_ingest import store

    cfg(tmp_path)
    src = tmp_path / "manual.html"
    src.write_text("original")
    root = tmp_path / "store"
    opts = store.IngestOpts("docs", "acme", "widget", "v1")
    store.ingest_file(root / "md", root / "raw", src.name, src, opts,
                      convert=lambda *args: ("# Manual\n\nRead this.", "docmill/schema-1.13.0"))
    r = docrag(["read", W + "/v1/manual.md.zst"], tmp_path, env)
    assert r.returncode == 0 and "Read this." in r.stdout, (r.stdout, r.stderr)


def test_linked_markdown_repair_requires_images(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_bytes(b"![plot](plot.png)")
    (src / "plot.png").write_bytes(png_bytes())
    work = cfg(tmp_path, extra=f'allow_originals=["{W}"]')
    root = tmp_path / "store"
    row, = json.loads(add(root, [src], work, env).stdout)["results"]
    figure = next((root / "md").rglob("fig_001.png"))
    before = figure.read_bytes()
    md = root / "md" / row["path"]
    md.unlink()
    warning = docrag(["read", row["path"]], work, env)
    assert "original folder or archive" in warning.stdout and "docrag-ingest add" not in warning.stdout
    result = add(root, [root / row["raw_path"]], work, env, extra=["--name", "a.md"])
    assert result.returncode == 1 and "original folder or archive" in result.stderr
    assert figure.read_bytes() == before and not md.exists()
    assert add(root, [src], work, env).returncode == 0
    assert "a_assets/fig_001.png" in docrag(["read", row["path"]], work, env).stdout


def test_markdown_image_code_examples(tmp_path, env):
    from docrag_ingest import store

    src = tmp_path / "input"
    src.mkdir()
    (src / "a.png").write_bytes(png_bytes())
    link = "![plot](a.png)"
    literal = (f"````md\n{link}\n```\n{link}\n````\n  ~~~\n![missing](missing.png)\n  ~~~~\n"
               f"```{link}``` and `{link}` and ``a ` {link}`` ")
    tail = f"\n```md\n{link}\n"
    (src / "note.md").write_bytes((literal + link + tail).encode())
    result = add(tmp_path, [src], tmp_path, env)
    assert result.returncode == 0 and "Missing image" not in result.stdout
    row, = json.loads(result.stdout)["results"]
    assert store.read_text_maybe_zst(tmp_path / "md" / row["path"]) == literal + "![plot](<note_assets/fig_001.png>)" + tail


@pytest.mark.parametrize("missing", ["first", "middle", "last"])
@pytest.mark.parametrize("compress", [True, False])
def test_partial_linked_markdown_reimport(tmp_path, env, missing, compress):
    src = tmp_path / "input"
    src.mkdir()
    names = ("first", "middle", "last")
    for color, name in enumerate(names):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text("\n".join(f"![{name}]({name}.png)" for name in names))
    extra = [] if compress else ["--no-compress"]
    root = tmp_path / "store"
    work = cfg(tmp_path)
    initial = add(root, [src], work, env, extra=extra)
    assert initial.returncode == 0, initial.stderr
    row, = json.loads(initial.stdout)["results"]
    md = root / "md" / row["path"]
    assert md.name == ("a.md.zst" if compress else "a.md")
    figures = md.parent / "a_assets"

    def snapshot():
        return md.read_bytes(), {f.name: f.read_bytes() for f in figures.iterdir()}

    before = snapshot()
    assert len(before[1]) == 3
    (src / f"{missing}.png").unlink()
    result = add(root, [src], work, env, extra=extra)
    assert result.returncode == 1 and "some linked images are missing" in result.stderr
    assert snapshot() == before


def test_image_links_in_quotes_and_alt_text(tmp_path, env):
    from docrag_ingest import store

    src = tmp_path / "input"
    src.mkdir()
    (src / "a.png").write_bytes(png_bytes())
    literal = ("    ![example](a.png)\n\n> ~~~md\n> ![example](a.png)\n> ~~~\n"
               "> ```md\n> ![example](a.png)\n> ```\n")
    (src / "note.md").write_bytes((literal + "![use `x`](a.png)").encode())
    result = add(tmp_path, [src], tmp_path, env)
    assert result.returncode == 0, result.stderr
    row, = json.loads(result.stdout)["results"]
    text = store.read_text_maybe_zst(tmp_path / "md" / row["path"])
    assert text == literal + "![use `x`](<note_assets/fig_001.png>)"


def test_completing_linked_markdown_keeps_figure_numbers(tmp_path, env):
    """Figures are numbered by link position, so adding a missing image later never renumbers the others."""
    from PIL import Image

    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_text("![first](first.png)\n![middle](middle.png)\n![last](last.png)\n")
    for color, name in ((10, "first"), (30, "last")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    root, work = tmp_path / "store", cfg(tmp_path)
    partial = add(root, [src], work, env)
    assert partial.returncode == 0 and "Missing image middle.png" in partial.stdout, partial.stderr
    row, = json.loads(partial.stdout)["results"]
    figures = (root / "md" / row["path"]).parent / "a_assets"
    assert sorted(f.name for f in figures.iterdir()) == ["fig_001.png", "fig_003.png"]
    text = docrag(["read", row["path"]], work, env).stdout
    assert "a_assets/fig_001.png" in text and "a_assets/fig_003.png" in text and "middle.png" in text
    (src / "middle.png").write_bytes(png_bytes(20))
    complete = add(root, [src], work, env)
    assert complete.returncode == 0 and "Missing image" not in complete.stdout, complete.stderr
    for name, red in (("fig_001.png", 10), ("fig_002.png", 20), ("fig_003.png", 30)):
        with Image.open(figures / name) as im:
            assert im.getpixel((0, 0))[0] == red, name


@pytest.mark.parametrize("replacement", ["lone", "partial"])
def test_replace_never_drops_linked_figures(tmp_path, env, replacement):
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_text("![plot](plot.png)\n")
    (src / "plot.png").write_bytes(png_bytes())
    root, work = tmp_path / "store", cfg(tmp_path)
    row, = json.loads(add(root, [src], work, env).stdout)["results"]
    figure = next((root / "md").rglob("fig_001.png"))
    before = figure.read_bytes(), (root / "md" / row["path"]).read_bytes()
    (src / "a.md").write_text("![plot](plot.png)\nA new paragraph.\n")
    if replacement == "lone":
        target = [src / "a.md"]
    else:
        (src / "plot.png").unlink()
        target = [src]
    result = add(root, target, work, env, extra=["--replace"])
    assert result.returncode == 1 and "some linked images are missing" in result.stderr, result.stdout
    assert (figure.read_bytes(), (root / "md" / row["path"]).read_bytes()) == before


def test_list_item_images_import_and_code_links_warn(tmp_path, env):
    from docrag_ingest import store

    src = tmp_path / "input"
    src.mkdir()
    (src / "a.png").write_bytes(png_bytes())
    (src / "note.md").write_text("- step one\n\n    ![a](a.png)\n\nText\n\n    ![b](b.png)\n# Head\n    ![h](h.png)\n")
    result = add(tmp_path, [src], tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "Left image link b.png in note.md unchanged because it is inside code." in result.stdout
    assert "Left image link h.png in note.md unchanged because it is inside code." in result.stdout
    row, = json.loads(result.stdout)["results"]
    text = store.read_text_maybe_zst(tmp_path / "md" / row["path"])
    assert "    ![a](<note_assets/fig_001.png>)" in text and "    ![b](b.png)" in text


def test_missing_link_cannot_alias_a_generated_figure(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    (src / "plot.png").write_bytes(png_bytes())
    (src / "a.md").write_text("![plot](plot.png)\n![Absent](a_assets/fig_002.png)\n")
    result = add(tmp_path / "store", [src], cfg(tmp_path), env)
    assert result.returncode == 1 and "looks like a generated figure" in result.stderr, result.stdout
    assert not list((tmp_path / "store/md").rglob("*.png"))


def test_image_links_with_parentheses(tmp_path, env):
    from docrag_ingest import store

    src = tmp_path / "input"
    src.mkdir()
    (src / "plot(1).png").write_bytes(png_bytes(10))
    (src / "x(2).png").write_bytes(png_bytes(20))
    (src / "p((3)).png").write_bytes(png_bytes(30))
    (src / "a.md").write_text("![one](plot(1).png)\n![two](x\\(2\\).png)\n![three](p((3)).png 'Plot title')\n")
    result = add(tmp_path / "store", [src], cfg(tmp_path), env)
    assert result.returncode == 0 and "Missing image" not in result.stdout, result.stdout + result.stderr
    row, = json.loads(result.stdout)["results"]
    text = store.read_text_maybe_zst(tmp_path / "store/md" / row["path"])
    assert "![one](<a_assets/fig_001.png>)" in text and "![two](<a_assets/fig_002.png>)" in text and "![three](<a_assets/fig_003.png>)" in text


def test_figure_citations_name_only_the_matching_own_figure(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("first", "second")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text("![First](first.png) ![Second](second.png)\n\nUse `![Absent](a_assets/fig_001.png)`.\n\n"
                              "```md\n![Fenced](a_assets/fig_002.png)\n```\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    assert add(root, [src], work, env).returncode == 0
    (tmp_path / "lone").mkdir()
    (tmp_path / "lone/b.md").write_text("![Ghost](a_assets/fig_001.png) and ![Sibling](../v1/a_assets/fig_002.png)\n")
    assert add(root, [tmp_path / "lone/b.md"], work, env).returncode == 1  # figure-shaped missing links: refused

    def figure(word):
        line, = [l for l in docrag(["grep", word], work, env).stdout.splitlines() if word in l and ".md" in l.split(":", 1)[0]]
        return line.split("[figure: ", 1)[1].split(" |")[0] if "[figure: " in line else None

    assert figure("Second").endswith("a_assets/fig_002.png") and figure("First").endswith("a_assets/fig_001.png")
    for word in ("Absent", "Fenced"):
        assert figure(word) is None, word


def test_repairing_a_deleted_figure_needs_replace(tmp_path, env):
    from PIL import Image

    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_text("![plot](plot.png)\n")
    (src / "plot.png").write_bytes(png_bytes(10))
    root, work = tmp_path / "store", cfg(tmp_path)
    assert add(root, [src], work, env).returncode == 0
    figure = next((root / "md").rglob("fig_001.png"))
    figure.unlink()
    (src / "plot.png").write_bytes(png_bytes(200))  # a different image under the same name and Markdown
    refused = add(root, [src], work, env)
    assert refused.returncode == 3 and "published figure fig_001.png" in refused.stderr, refused.stderr
    assert not figure.exists()
    assert add(root, [src], work, env, extra=["--replace"]).returncode == 0
    with Image.open(figure) as im:
        assert im.getpixel((0, 0))[0] == 200


def test_figure_citations_follow_the_writer_code_rules(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("first", "second", "d")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text(
        "![First caption ends with FIRSTEND](first.png) ![Second](second.png)\n\n"
        "Text with `code that runs\nonto ![Span](a_assets/fig_001.png) here` done.\n\n"
        "![d](d.png)\n\n```\nCODEX example\n```\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    assert add(root, [src], work, env).returncode == 0

    def figure(word):
        out = docrag(["grep", word], work, env).stdout.splitlines()
        line, = [l for l in out if word in l and ".md" in l.split(":", 1)[0]]
        return line.split("[figure: ", 1)[1].split(" |")[0].rsplit("/", 1)[1] if "[figure: " in line else None

    assert figure("FIRSTEND") == "fig_001.png" and figure("Second") == "fig_002.png"
    assert figure("Span") is None  # a code span across lines, as the writer reads it
    assert figure("CODEX") is None  # code never inherits a nearby figure


def test_missing_figure_shaped_links_are_refused(tmp_path, env):
    root, work = tmp_path / "store", cfg(tmp_path)
    for link in ("d_assets/fig_001.png", "docs/acme/widget/v1.0/d_assets/fig_001.png", "other_assets/fig_002.png"):
        (tmp_path / "d.md").write_text(f"![Lone]({link})\n")
        result = add(root, [tmp_path / "d.md"], work, env)
        assert result.returncode == 1 and "looks like a generated figure" in result.stderr, (link, result.stderr)


def test_repair_without_markdown_checks_the_recorded_images(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_text("![plot](plot.png)\n")
    (src / "plot.png").write_bytes(png_bytes(10))
    root, work = tmp_path / "store", cfg(tmp_path)
    row, = json.loads(add(root, [src], work, env).stdout)["results"]
    md, figure = root / "md" / row["path"], next((root / "md").rglob("fig_001.png"))
    md.unlink()
    figure.unlink()
    (src / "plot.png").write_bytes(png_bytes(200))
    refused = add(root, [src], work, env)
    assert refused.returncode == 3 and "pass --replace" in refused.stderr, refused.stderr
    (src / "plot.png").write_bytes(png_bytes(10))  # the very images that were published: a plain repair
    assert add(root, [src], work, env).returncode == 0 and md.exists() and figure.exists()


def test_figure_and_page_citations_edge_cases(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("one", "two", "p1")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    escaped = "a\\_b " * 16
    (src / "a.md").write_text(
        f"{escaped}![one](one.png) ![X\\_Y two](two.png)\n\n"
        "![one again](one.png) ![Missing](missing.png)\n\n"
        "```\n<!-- page: 999 -->\n```\nPAGETEXT here\n\n"
        "<!-- page: 1 -->\n![p1](p1.png)\n<!-- page: 2 -->\nPAGETWO here\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    assert add(root, [src], work, env).returncode == 0

    def hit(word):
        out = docrag(["grep", word], work, env).stdout.splitlines()
        line, = [l for l in out if word in l.replace("\\_", "_") and ".md" in l.split(":", 1)[0]]
        return line

    def figure(word):
        line = hit(word)
        return line.split("[figure: ", 1)[1].split(" |")[0].rsplit("/", 1)[1] if "[figure: " in line else None

    assert figure("X_Y") == "fig_002.png"  # offsets mapped back past escaped underscores
    assert figure("Missing") is None  # a missing image never borrows its neighbour's figure
    assert "[p.999]" not in hit("PAGETEXT")  # a page marker in code is text
    assert "[p.2]" in hit("PAGETWO") and figure("PAGETWO") is None  # nearby figures stop at a page boundary


def test_repair_ignores_damaged_markdown(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_text("![plot](plot.png)\n")
    (src / "plot.png").write_bytes(png_bytes(10))
    root, work = tmp_path / "store", cfg(tmp_path)
    row, = json.loads(add(root, [src], work, env, extra=["--no-compress"]).stdout)["results"]
    md, figure = root / "md" / row["path"], next((root / "md").rglob("fig_001.png"))
    md.chmod(0o644)
    md.write_text("")  # truncated: it no longer says which figures were published
    figure.unlink()
    (src / "plot.png").write_bytes(png_bytes(200))
    refused = add(root, [src], work, env, extra=["--no-compress"])
    assert refused.returncode == 3 and "pass --replace" in refused.stderr, refused.stderr


def test_figure_citations_round_eight(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("one", "two", "ok")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text(
        "![one](one.png) ![WRAPPED](\nmissing-a.png)\n\n"  # a destination on the next line, as the writer parses it
        "![two](two.png)\n<!-- page: 2 -->\n\n"
        "![ok](ok.png)\n![Missing](missing-b.png)\n> MISSINGCAPTION\n\n"
        "```\n![example](a_assets/fig_999.png)\n```\n")
    (src / "b.txt").write_text("![ALIAS](b.txt_assets/fig_001.png)\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    first = add(root, [src], work, env)
    assert first.returncode == 0, first.stderr
    again = add(root, [src], work, env)  # a code example's figure link never makes a reimport look like a change
    assert again.returncode == 0, again.stderr

    def hits(pattern):
        out = docrag(["grep", pattern], work, env).stdout.splitlines()
        return [l for l in out if ".md" in l.split(":", 1)[0] or ".txt" in l.split(":", 1)[0]]

    assert "[figure: " not in hits("WRAPPED")[0]
    marker, = hits("page: 2")
    assert "[figure: " not in marker  # a page marker belongs to no figure
    assert "[figure: " not in hits("MISSINGCAPTION")[0]  # a missing image's caption borrows nothing
    assert "[figure: " not in hits("ALIAS")[0]  # text files have no generated figures


def test_image_warnings_stay_with_their_file(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.md").write_text("# A\n")
    (src / "b.md").write_text("![gone](gone.png)\n")
    rows = json.loads(add(tmp_path / "store", [src], cfg(tmp_path), env).stdout)["results"]
    by_name = {r["path"].rsplit("/", 1)[1]: r for r in rows}
    assert "warnings" not in by_name["a.md.zst"] and "Missing image gone.png in b.md" in str(by_name["b.md.zst"])


def test_lone_markdown_with_figure_links_says_to_add_its_folder(tmp_path, env):
    src = tmp_path / "input"
    (src / "w_assets").mkdir(parents=True)
    (src / "w_assets/fig_001.png").write_bytes(png_bytes(1))
    (src / "w.md").write_text("![Bump map](w_assets/fig_001.png)\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    alone = add(root, [src / "w.md"], work, env)
    assert alone.returncode == 1 and "Add the folder that holds w.md and its images" in alone.stderr, alone.stderr
    assert "is missing" not in alone.stderr  # the image exists; it just isn't imported with a lone file
    assert add(root, [src], work, env).returncode == 0


def test_recovery_never_records_figures_lost_with_the_stage(tmp_path, monkeypatch):
    import shutil

    from docrag_ingest import cli, store

    src, md, raw = tmp_path / "input", tmp_path / "md", tmp_path / "raw"
    src.mkdir()
    (src / "a.md").write_text("![One](one.png)\n")
    (src / "one.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) == 0
    figure = md / "docs/v/t/v1/a_assets/fig_001.png"
    before, = store.load_all_manifests(md).values()
    old_bytes = figure.read_bytes()
    (src / "one.png").write_bytes(png_bytes(1))  # only the image changes; the Markdown text is identical

    def crash(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", crash)
        assert cli.main([*argv, "--replace"]) != 0
    pending = json.loads((md / ".pending.json").read_bytes())
    plan, = pending if isinstance(pending, list) else [pending]
    (md / plan["stage"] / ".doc").unlink()  # the stage's document is lost before recovery
    store.clean_stages(md, raw)
    after, = store.load_all_manifests(md).values()
    assert after.docling_version == before.docling_version and figure.read_bytes() == old_bytes
    assert (md / ".pending.json").exists()  # kept for the operator, never published with the old figure
    shutil.rmtree(md / plan["stage"])  # with the whole stage gone, nothing proves the old figures are intact
    store.clean_stages(md, raw)
    assert (md / ".pending.json").exists()  # so it stays journalled: the operator restores from backup
    assert figure.read_bytes() == old_bytes


def test_figure_citations_round_nine(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("one", "two", "three", "four")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text(
        "A stray ` backtick in prose.\n\n<!-- page: 2 -->\n\nPAGETWO text.\n\n![one](one.png)\n\n"  # 001
        "> ![two](two.png)\n> QUOTEDCAPTION\n\n"  # quoted image 002 owns its caption
        "![wrap](\nWRAPPEDTAIL.png)\n![three](three.png)\n\n"  # 004: the wrapped link's next line borrows nothing
        "![EMPTY]()\n![four](four.png)\n")  # 005
    (src / "U.MD").write_text("![upper](one.png)\nUPPERCAPTION\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    result = add(root, [src], work, env)
    assert result.returncode == 0, result.stderr
    assets = root / "md/docs/acme/widget/v1.0/a_assets"  # the stray backtick hides no later link from import
    assert sorted(p.name for p in assets.iterdir()) == ["fig_001.png", "fig_002.png", "fig_004.png", "fig_005.png"]  # 003: the missing wrapped link

    def hit(word):
        line, = [l for l in docrag(["grep", word], work, env).stdout.splitlines() if word in l]
        return line

    assert "[p.2]" in hit("PAGETWO")  # page markers after an unpaired backtick still count
    assert "a_assets/fig_002.png" in hit("QUOTEDCAPTION")
    assert "[figure: " not in hit("WRAPPEDTAIL")
    assert "[figure: " not in hit("EMPTY")
    assert "_assets/fig_001.png" in hit("UPPERCAPTION")


def test_grep_stays_linear_on_long_caption_blocks(tmp_path, env):
    import time

    src = tmp_path / "input"
    src.mkdir()
    (src / "one.png").write_bytes(png_bytes(0))

    def timed(n):
        (src / "a.md").write_text("![one](one.png) " + "word " * (5 * n) + "\n" + "> HIT\n" * n)  # both grow
        root, work = tmp_path / f"w{n}/store", cfg(tmp_path / f"w{n}")
        assert add(root, [src], work, env).returncode == 0
        start = time.perf_counter()
        assert docrag(["grep", "HIT"], work, env).stdout.count("[figure: ") == n
        return time.perf_counter() - start

    small, large = timed(1000), timed(8000)
    assert large < max(small, 0.05) * 20, (small, large)  # 8x the lines: linear stays far below 64x


@pytest.mark.parametrize("damage", ["substitute", "delete"])
def test_recovery_publishes_only_the_staged_figures(tmp_path, monkeypatch, damage):
    from docrag_ingest import cli, store

    src, md, raw = tmp_path / "input", tmp_path / "md", tmp_path / "raw"
    src.mkdir()
    (src / "a.md").write_text("![One](one.png)\n")
    (src / "one.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) == 0
    figure = md / "docs/v/t/v1/a_assets/fig_001.png"
    before, = store.load_all_manifests(md).values()
    old_bytes = figure.read_bytes()
    (src / "one.png").write_bytes(png_bytes(1))  # an image-only change

    def crash(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", crash)
        assert cli.main([*argv, "--replace"]) != 0
    pending = json.loads((md / ".pending.json").read_bytes())
    plan, = pending if isinstance(pending, list) else [pending]
    staged = md / plan["stage"] / "a_assets/fig_001.png"
    assert (md / plan["stage"] / ".doc").exists() and staged.exists()
    if damage == "substitute":
        staged.write_bytes(old_bytes)  # the old image under the new digest
    else:
        staged.unlink()
    store.clean_stages(md, raw)
    after, = store.load_all_manifests(md).values()
    assert after.docling_version == before.docling_version and figure.read_bytes() == old_bytes
    assert (md / ".pending.json").exists()  # kept for the operator rather than published wrong


@pytest.mark.parametrize("damage", ["truncate", "alter", "cut", "trailing"])
def test_recovery_publishes_only_the_staged_markdown(tmp_path, monkeypatch, damage):
    from docrag_ingest import cli, store

    src, md, raw = tmp_path / "input", tmp_path / "md", tmp_path / "raw"
    src.mkdir()
    (src / "a.md").write_text("# Old\n\nVersion one.\n")
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src / "a.md"), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) == 0
    before, = store.load_all_manifests(md).values()
    published = next(md.rglob("a.md*"))
    old_text = store.read_text_maybe_zst(published)
    (src / "a.md").write_text("# New\n\nVersion two.\n")

    def crash(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", crash)
        assert cli.main([*argv, "--replace"]) != 0
    pending = json.loads((md / ".pending.json").read_bytes())
    plan, = pending if isinstance(pending, list) else [pending]
    doc = md / plan["stage"] / ".doc"
    data = doc.read_bytes()
    # cut: one byte short of a complete zstd frame, which still decodes all of its text; trailing: data after the frame
    doc.write_bytes({"truncate": b"", "alter": data[:-1] + bytes([data[-1] ^ 1]), "cut": data[:-1],
                     "trailing": data + data}[damage])
    store.clean_stages(md, raw)
    after, = store.load_all_manifests(md).values()
    assert after.md_sha256 == before.md_sha256 and store.read_text_maybe_zst(published) == old_text
    assert (md / ".pending.json").exists()  # kept for the operator rather than published damaged


def test_recovery_checks_markdown_already_renamed_into_place(tmp_path, monkeypatch):
    """A first import interrupted after its Markdown was renamed into place, then damaged: recovery must not publish
    a manifest for a file the reader cannot open."""
    from docrag_ingest import cli, store

    src, md, raw = tmp_path / "input", tmp_path / "md", tmp_path / "raw"
    src.mkdir()
    (src / "a.md").write_bytes(b"# New\n\nVersion one.\n")  # LF on every platform
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src / "a.md"), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]

    def crash(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", crash)
        assert cli.main(argv) != 0
    pending = json.loads((md / ".pending.json").read_bytes())
    plan, = pending if isinstance(pending, list) else [pending]
    dest = md / plan["row"]["md_path"]
    data = (md / plan["stage"] / ".doc").read_bytes()
    (md / plan["stage"] / ".doc").unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data[:-1])  # renamed into place, then cut one byte short
    with pytest.raises(OSError):
        store.recover(md, raw)
    assert not store.load_all_manifests(md) and (md / ".pending.json").exists()
    dest.write_bytes(data)  # restored: recovery completes
    store.recover(md, raw)
    row, = store.load_all_manifests(md).values()
    assert store.read_text_maybe_zst(dest) == "# New\n\nVersion one.\n"


@pytest.mark.parametrize("kind,entry", [("zip", "../meta/"), ("zip", "/meta/"), ("tar.gz", "../meta"),
                                        ("tar.gz", "/meta")])
def test_archive_directory_entries_with_unsafe_names_are_refused(tmp_path, capsys, kind, entry):
    """A directory entry with a parent reference or an absolute name rejects the whole archive before extraction,
    as a file entry does (AGENTS.md rule 5), even though directories themselves are never written."""
    import tarfile
    import zipfile
    from docrag_ingest import cli

    archive = tmp_path / f"bundle.{kind}"
    if kind == "zip":
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr(entry, b"")
            z.writestr("a.md", b"# A\n")
    else:
        with tarfile.open(archive, "w:gz") as tar:
            info = tarfile.TarInfo(entry)
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
            info = tarfile.TarInfo("a.md")
            info.size = 4
            tar.addfile(info, io.BytesIO(b"# A\n"))
    md = tmp_path / "md"
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(archive), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]
    assert cli.main(argv) != 0
    assert "invalid file name" in capsys.readouterr().err
    assert not list(md.rglob("*.md*"))


def test_figure_citations_round_ten(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("one", "two", "three", "four", "five", "six")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text(
        "![one](one.png)\n\n"  # 001
        "![plot [V] NESTED](two.png)\n\n"  # 002: balanced brackets in alt text
        "![ref][r]\nREFCAPTION\n\n[r]: three.png\n\n"  # reference-style: not imported, borrows nothing
        "![bad](\ngone.png) ![WRAPOK](four.png)\n\n"  # 003 missing, 004 after the wrapped link closes
        "Escaped \\` tick ![five](five.png) ESCAPED\n\n"  # 005: an escaped backtick opens no code span
        "> ![q](six.png)\n> ```\n> code\n> ```\n> FENCEDBELOW\n")  # 006, but not across the quoted fence
    root, work = tmp_path / "store", cfg(tmp_path)
    result = add(root, [src], work, env)
    assert result.returncode == 0, result.stderr
    assert "reference-style image ![ref][r]" in result.stdout
    assets = root / "md/docs/acme/widget/v1.0/a_assets"
    assert sorted(p.name for p in assets.iterdir()) == [f"fig_00{n}.png" for n in (1, 2, 4, 5, 6)]

    def hit(word):
        line, = [l for l in docrag(["grep", word], work, env).stdout.splitlines() if word in l]
        return line

    assert "a_assets/fig_002.png" in hit("NESTED")
    assert "[figure: " not in hit("REFCAPTION")
    assert "a_assets/fig_004.png" in hit("WRAPOK")
    assert "a_assets/fig_005.png" in hit("ESCAPED")
    assert "[figure: " not in hit("FENCEDBELOW")


def test_figure_citations_round_eleven(tmp_path, env):
    """Image syntax docrag doesn't parse never borrows a neighbour's figure; a complete reference image keeps no link
    open; a code span closes at a backslash-preceded backtick (CommonMark applies no escapes inside code)."""
    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("one", "two", "three", "four", "five", "six", "seven")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text(
        "![first](one.png)\n\n"  # 001
        "![nested [in [V]] DEEP](two.png)\n\n"  # two levels of brackets: not parsed
        "![SHORTCUT]\nSHORTCAPTION\n\n[SHORTCUT]: three.png\n\n"  # shortcut reference: not imported
        "![multi\nline alt MULTI](four.png)\n\n"  # alt text across lines: not parsed
        "![ref][r]\n\n![AFTERREF](five.png)\n\n[r]: x.png\n\n"  # 002 after a complete reference image
        "Install to `C:\\` and see ![Diagram](six.png) WINPATH then run `setup`\n\n"  # 003
        "Stray ` tick\n> ![q](seven.png) QUOTED and `code`\n")  # 004: the quote starts a new block
    root, work = tmp_path / "store", cfg(tmp_path)
    result = add(root, [src], work, env)
    assert result.returncode == 0, result.stderr
    assert "inside code" not in result.stdout + result.stderr
    assets = root / "md/docs/acme/widget/v1.0/a_assets"
    assert sorted(p.name for p in assets.iterdir()) == [f"fig_00{n}.png" for n in (1, 2, 3, 4)]

    def hit(word):
        line, = [l for l in docrag(["grep", word], work, env).stdout.splitlines() if word in l]
        return line

    for word in ("DEEP", "SHORTCAPTION", "MULTI"):
        assert "[figure: " not in hit(word), word
    assert "a_assets/fig_002.png" in hit("AFTERREF")
    assert "a_assets/fig_003.png" in hit("WINPATH")
    assert "a_assets/fig_004.png" in hit("QUOTED")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_alt_text_across_lines_borrows_no_figure(tmp_path, env, newline):
    """Alt text that runs onto later lines is image syntax the writer doesn't import: its lines never cite the
    next figure, which the writer numbers as if the unparsed image were text."""
    import time

    src = tmp_path / "input"
    src.mkdir()
    for color, name in enumerate(("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
                                  "eleven")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text(
        "![multi\nline MULTI](one.png)\n\n"
        "![second](two.png) SECOND\n\n"  # 001
        "![three\nlines MIDDLE\nof alt LAST](three.png)\n\n"
        "![paren\nalt (with) parens\nthen MISPREDICT](four.png)\n\n"  # ) inside the alt text
        "![test [V]\nMISNEST](five.png)\n\n"  # a nested [ before the line break
        "![ext](http://example.com/a(b)c\n\"MISTITLE\")\n\n"  # ) in the destination, title on the next line
        # External links are stored as written, so these reach the reader verbatim; a figure follows each.
        "![ext](<https://example.org/a)b>\n\"MISANGLE\")\n\n![fa](eight.png) FA\n\n"  # ) inside <…>
        "![ext](http://x.com/a \"t)\nmore TITLEWORD\") after\n![fb](nine.png) FB\n\n"  # ) inside a title
        "See ![x] SHORTREF here\n![real](six.png) REAL\n\n"  # a shortcut reference holds nothing open
        "![a [b\nc] d\ne](one.png) CLOSED\n![valid](seven.png) AFTERVALID\n\n"  # after a multiline alt closes
        "![a](<x(y.png>) ANGPAREN\n![fig2](ten.png) FIG2\n\n"  # a ( inside <…>
        "![ext](http://example.org/x \"See (\")\n![after](eleven.png) AFTEROPEN\n\n"  # a ( inside a title
        "![unfinished\n# Heading\n![head](one.png) AFTERHEAD\n\n"  # a heading ends the open alt text
        # council 16: inline code is text inside alt text and titles; block starts end an open construct;
        # figures equally near above and below name none
        "![external `]`\nCODEALT](https://example.org/x)\n![actual](one.png) ACTUAL\n\n"
        "![ext](https://example.org/x \"t\n`code`\nTICKTITLE\")\n![tt](two.png) TTLINE\n\n"
        "![ext](http://e.org/x \"title\n- item\" ![li](three.png) LISTB\n\n"
        "![ext](http://e.org/x \"title\n> quote\" ![qb](four.png) QUOTEB\n\n"
        "![ext](http://e.org/x \"title\n---\n![se](five.png) SETEXT\n\n"
        "![unfinished\n- ![real](six.png) LISTITEM\n\n"
        "![one](one.png)\nAMBIGUOUS\n![two](two.png)\n\n"
        # council 17: a code span that wraps is still inline; a ] in a nested link or an autolink closes nothing
        "![a `x\n]` SPANCODE](https://example.org/x)\n![r1](one.png) R1\n\n"
        "![a `x\ny\n]` SPANB](https://example.org/x)\n![r2](two.png) R2\n\n"
        "![ext](http://e.org/x \"t `a\nb` TICKSPAN\")\n![r3](three.png) R3\n\n"
        "![external `sample\nmore` WRONGCODE](https://example.org/x)\n![r4](four.png) R4\n\n"
        "![external [link](https://example.org/])\nWRONGLINK](https://example.org/x)\n![r5](five.png) R5\n\n"
        "![external <https://example.org/]>\nWRONGAUTO](https://example.org/x)\n![r6](six.png) R6\n\n"
        # council 18: a title, an <…> destination or an HTML attribute in alt text; a wrapped span like a fence;
        # an escaped image and one inside an autolink are text
        "![external [link](https://example.org \"title ) ]\")\nWRONGTITLE](https://example.org/x)\n"
        "![r7](seven.png) R7\n\n"
        "![external [link](<https://example.org/)]>)\nWRONGANGLE](https://example.org/x)\n![r8](eight.png) R8\n\n"
        "![external <span title=\"]\">\nWRONGHTML</span>](https://example.org/x)\n![r9](nine.png) R9\n\n"
        "![a `x\n```y` FENCEWORD](https://e.org/x)\n![r10](ten.png) RTEN\n\n"
        "\\![ESC](one.png) ESCAPED\n\n<http://x![AUTO](one.png)> AUTOLINKED\n\n"
        # council 19: the reader reads escapes, autolinks and comments as the writer does, even for a link to a
        # real figure; a misread paragraph cites a line's own figure only for text after a link that leads it
        "\\![ESCALIAS](a_assets/fig_001.png)\n\n<http://x![AUTOALIAS](a_assets/fig_001.png)>\n\n"
        "<!-- ![COMMENT](one.png) -->\n\n"
        "![external [link](https://example.org \"title ) ]\")\nWRONGSAME](https://example.org/x) ![r11](eleven.png)\n\n"
        "![external [link](https://example.org \"title ) ]\")\n![r](two.png) WRONGLEAD](https://example.org/x)\n\n"
        + "![x] " * 200_000 + "MANY\n\n"  # unparsed openers on one line: checked in one pass
        + "![r][l] " * 100_000 + "REFS\n", newline=newline)  # reference images too; CRLF blank lines end paragraphs
    root, work = tmp_path / "store", cfg(tmp_path)
    result = add(root, [src], work, env)
    assert result.returncode == 0
    assets = root / "md/docs/acme/widget/v1.0/a_assets"
    assert len(list(assets.iterdir())) == 11  # one per distinct picture
    warnings = json.loads(result.stdout)["results"][0]["warnings"]
    assert sum("alt text runs across lines" in w for w in warnings) == 7  # + WRONGCODE, FENCEWORD
    assert any("![multi line MULTI](…)" in w for w in warnings)

    def hit(word):
        line, = [l for l in docrag(["grep", word], work, env).stdout.splitlines() if word in l]
        return line

    for word in ("MULTI", "MIDDLE", "LAST", "parens", "MISPREDICT", "MISNEST", "MISTITLE", "SHORTREF", "CLOSED",
                 "MISANGLE", "TITLEWORD", "CODEALT", "TICKTITLE", "AMBIGUOUS",
                 "SPANCODE", "SPANB", "TICKSPAN", "WRONGCODE", "WRONGLINK", "WRONGAUTO", "WRONGTITLE", "WRONGANGLE",
                 "WRONGHTML", "FENCEWORD", "ESCAPED", "AUTOLINKED", "ESCALIAS", "AUTOALIAS", "COMMENT", "WRONGSAME", "WRONGLEAD",
                 "LISTB", "QUOTEB"):  # the last two: text before a figure in a misread paragraph names none
        assert "[figure: " not in hit(word), word
    assert "a_assets/fig_001.png | second]" in hit("SECOND")
    assert " | real]" in hit("REAL")
    assert " | valid]" in hit("AFTERVALID")
    for word, caption in (("FA", "fa"), ("FB", "fb"), ("FIG2", "fig2"), ("AFTEROPEN", "after"), ("AFTERHEAD", "head"),
                          ("ACTUAL", "actual"), ("TTLINE", "tt"), ("SETEXT", "se"),
                          ("LISTITEM", "real"), ("R1", "r1"), ("R2", "r2"), ("R3", "r3"), ("R4", "r4"),
                          ("R5", "r5"), ("R6", "r6"), ("R7", "r7"), ("R8", "r8"), ("R9", "r9"), ("RTEN", "r10")):
        assert f" | {caption}]" in hit(word), word
    for word in ("MANY", "REFS"):
        started = time.monotonic()
        assert "[figure: " not in hit(word)
        assert time.monotonic() - started < 5, word


def test_grep_text_file_pages_without_figures(tmp_path, env):
    """grep over a text file (no figure index) still reports page markers and never a figure."""
    src = tmp_path / "input"
    src.mkdir()
    (src / "notes.txt").write_bytes(b"<!-- page: 4 -->\n![x](notes_assets/fig_001.png) TXTHIT\n" + b"filler\n" * 200_000)
    root, work = tmp_path / "store", cfg(tmp_path)
    assert add(root, [src], work, env).returncode == 0
    line, = [l for l in docrag(["grep", "TXTHIT"], work, env).stdout.splitlines() if "TXTHIT" in l]
    assert "[p.4]" in line and "[figure: " not in line


def test_writer_splits_lines_only_at_newlines(tmp_path, env):
    src = tmp_path / "input"
    src.mkdir()
    (src / "one.png").write_bytes(png_bytes(0))
    # Two form feeds make a blank line only for a parser that splits at \f; then the backticks would not pair.
    (src / "a.md").write_text("x `a\x0c\x0c![one](one.png) b`\nFFCAPTION\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    assert add(root, [src], work, env).returncode == 0
    imported = (root / "md/docs/acme/widget/v1.0/a_assets/fig_001.png").exists()
    line, = [l for l in docrag(["grep", "FFCAPTION"], work, env).stdout.splitlines() if "FFCAPTION" in l]
    assert not imported and "[figure: " not in line  # writer and reader agree: the link is inside a code span


def test_imported_image_keeps_its_title_as_text(tmp_path, env):
    """A Markdown image's title survives the link rewrite as searchable text, escaped so it is never link syntax,
    and the line still cites the figure."""
    src = tmp_path / "input"
    src.mkdir()
    (src / "one.png").write_bytes(png_bytes(0))
    (src / "two.png").write_bytes(png_bytes(1))
    (src / "a.md").write_text('![plot](one.png "Threshold is 4.2V")\n\n'
                              "![raw](two.png 'see ![x](one.png) and `code`')\n\n![plain](one.png)\n")
    root, work = tmp_path / "store", cfg(tmp_path)
    assert add(root, [src], work, env).returncode == 0
    text = docrag(["read", "docs/acme/widget/v1.0/a.md"], work, env).stdout
    assert "![plot](<a_assets/fig_001.png>) (Threshold is 4.2V)" in text
    assert r"![raw](<a_assets/fig_002.png>) (see \!\[x\]\(one.png\) and \`code\`)" in text
    assert "![plain](<a_assets/fig_001.png>)\n" in text
    line, = [l for l in docrag(["grep", "4.2V"], work, env).stdout.splitlines() if "4.2V" in l]
    assert "a_assets/fig_001.png | plot]" in line
    line, = [l for l in docrag(["grep", "see"], work, env).stdout.splitlines() if "see" in l]
    assert line.count("[figure: ") == 1 and "fig_002.png | raw]" in line
