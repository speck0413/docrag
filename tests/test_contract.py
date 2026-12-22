"""The store contract (docs/STORE_FORMAT.md): what `docrag add` writes, docrag reads back.

docrag 0.4 wrote stores with a Python writer. Where a test needs a store that writer left half-made after a fault
(a journal, a stage, a half-made publication), `contract_helpers.recorded_state` keeps it in tests/goldens/ and writes
it back, and docrag recovers from it."""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from conftest import GOLDENS, RECORD, RUST, add, needs_pdfium, docrag, empty_store, ingest, png_bytes, py_ingest, write_cfg
from contract_helpers import FAKE_DOCMILL, fake_docmill, put, recorded_state, restore, roots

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


def test_search_index_written_and_read(corpus: Path, env: dict) -> None:
    built = ingest(["index"], write_cfg(corpus, md=corpus / "store/md"), env)
    assert built.returncode == 0, built.stderr
    assert len(json.loads(built.stdout)["indexed"]) == 3
    meta = json.loads((corpus / "store/md" / W / "v2.0/.docrag-index/meta.json").read_text())
    assert (meta["dim"], meta["model"]) == (256, "hash")
    off = cfg(corpus)  # search = false: not offered, even with an index on disk
    offered = re.compile(r"^  search ", re.M)
    assert not offered.search(docrag(["--help"], off, env).stdout)
    on = cfg(corpus, search=True)
    assert offered.search(docrag(["--help"], on, env).stdout)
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


MANIFEST_HEADER = ("md_path\traw_path\traw_sha256\tcategory\tvendor\ttool\tversion\tis_latest\tpriority\t"
                   "docling_version\tsource_url\tsource_version\ttitle\theadings\tmd_sha256")


def _a_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _a_row(md_path: str, raw_path: str, sha: str, vendor: str, tool: str, version: str, *, category: str = "docs",
           docling_version: str = "") -> str:
    """One manifest row as docrag 0.4's store.Meta wrote it with its defaults (latest, priority 1.0)."""
    return "\t".join([md_path, raw_path, sha, category, vendor, tool, version, "true", "1.0", docling_version,
                      "", "", "", "", ""])


def _a_manifest(folder: Path, rows: list[str]) -> None:
    """A manifest.tsv as store.write_manifest wrote it: the header, then rows sorted by md_path."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.tsv").write_text("\n".join([MANIFEST_HEADER, *sorted(rows)]) + "\n", encoding="utf-8", newline="\n")


def _a_original(path: Path, data: bytes) -> None:
    """An original as the writer keeps it: its bytes, read-only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o444)


def _a_rows(md: Path) -> dict[str, dict[str, str]]:
    """Every manifest row of the store, by md_path, as column name -> value."""
    out = {}
    for manifest in md.rglob("manifest.tsv"):
        header, *lines = manifest.read_text(encoding="utf-8").split("\n")
        for line in filter(None, lines):
            row = dict(zip(header.split("\t"), line.split("\t")))
            out[row["md_path"]] = row
    return out


def _a_set_raw_path(manifest: Path, md_path: str, raw_path: str) -> None:
    lines = manifest.read_text(encoding="utf-8").split("\n")
    for i, line in enumerate(lines):
        cols = line.split("\t")
        if cols[0] == md_path:
            cols[1] = raw_path
            lines[i] = "\t".join(cols)
    manifest.write_text("\n".join(lines), encoding="utf-8", newline="\n")


def _a_hash(path: Path) -> str:
    return _a_sha(path.read_bytes())


# A fake docmill for this part: a DoclingDocument from the input's lines (plus $A_EXTRA as a last paragraph), a
# picture per "figure" in the text; a PDF naming its figures in a `%fake-pictures` comment gets them there, each
# captioned "a [b] (c)". With $A_SOURCE it checks that it converts a copy and changes the source meanwhile; with
# $A_BARRIER two conversions wait for each other there.
_A_FAKE = r'''
import json
import os
import sys
import time
from pathlib import Path
from docling_core.types.doc import BoundingBox, CoordOrigin, DocItemLabel, DoclingDocument, ImageRef, ProvenanceItem, Size
from PIL import Image

_, command, src, *args = sys.argv
data = Path(src).read_bytes()
if os.environ.get("A_SOURCE"):
    source = Path(os.environ["A_SOURCE"])
    assert Path(src).resolve() != source.resolve(), "docmill converts the source itself, not a copy"
    source.write_bytes(b"changed")
if os.environ.get("A_BARRIER"):
    barrier = Path(os.environ["A_BARRIER"])
    (barrier / str(os.getpid())).touch()
    deadline = time.time() + 10
    while len(list(barrier.iterdir())) < 2 and time.time() < deadline:
        time.sleep(0.01)
doc = DoclingDocument(name=Path(src).stem)
if data.startswith(b"%PDF") and b"%fake-pictures " in data:
    spec = json.loads(data.split(b"%fake-pictures ", 1)[1].split(b"\n", 1)[0])
    for page in range(1, spec["pages"] + 1):
        doc.add_page(page_no=page, size=Size(width=200, height=200))
    doc.add_heading(text="Figures", prov=ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0)))
    for i, (page, l, t, r, b, origin) in enumerate(spec["pictures"]):
        prov = ProvenanceItem(page_no=page, charspan=(0, 0), bbox=BoundingBox(l=l, t=t, r=r, b=b, coord_origin=CoordOrigin[origin]))
        caption = doc.add_text(label=DocItemLabel.CAPTION, text="a [b] (c)", prov=prov)
        doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (120, 100), (40 * i, 80, 160)), dpi=72), prov=prov,
                        caption=caption)
else:
    text = data.decode("utf-8", "replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()] + [os.environ.get("A_EXTRA", "")]
    lines = [line for line in lines if line]
    paged = Path(src).suffix.lower() == ".pdf"
    if paged:
        doc.add_page(page_no=1, size=Size(width=100, height=100))
    prov = lambda: ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0)) if paged else None
    doc.add_heading(text=lines[0] if lines else "Untitled", prov=prov())
    for line in lines[1:]:
        doc.add_text(label=DocItemLabel.PARAGRAPH, text=line, prov=prov())
    for i in range(text.count("figure")):
        doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (120, 100), (40 * i, 80, 160)), dpi=72), prov=prov())
(Path(args[-1]) / (Path(src).stem + ".json")).write_text(json.dumps(doc.export_to_dict()))
'''


def _a_docmill(tmp_path: Path, env: dict[str, str]) -> None:
    program = tmp_path / "a-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + _A_FAKE)
    program.chmod(0o700)
    if os.name == "nt":
        program = tmp_path / "a-docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{tmp_path / "a-docmill.py"}" %*')
    env["DOCRAG_DOCMILL"] = str(program)


def _a_answer(r: subprocess.CompletedProcess, *stores: Path) -> dict:
    """Exit code and error sentences of a writer command, store paths masked."""
    errors = []
    for line in r.stderr.splitlines():
        if "error:" in line:
            for i, s in enumerate(stores):
                line = line.replace(str(s), f"STORE{i}")
            errors.append(line)
    return {"code": r.returncode, "errors": errors}


# ---------- tests ----------

def test_category_and_legacy_shared_original(tmp_path, env):
    """The same name in two categories shares one original in raw/; replacing one keeps the other's original. A
    legacy store kept originals without the category folder; replacing archives that shared copy too."""
    md, raw = tmp_path / "md", tmp_path / "raw"
    for legacy in (False, True):
        name = f"{legacy}.md"
        for cat in ("docs", "internal"):
            res = put(tmp_path, env, name, b"original", category=cat, replace=True)
            assert res.code == 0, res.stderr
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
                _a_set_raw_path((md / res["path"]).parent / "manifest.tsv", res["path"],
                                old.relative_to(tmp_path).as_posix())
        assert put(tmp_path, env, name, b"new", category="internal", replace=True).code == 0
        path = f"docs/a/b/v1/{name}.zst"
        info = json.loads(docrag(["stat", path], write_cfg(tmp_path, md=md, extra='allow_originals=["docs/a/b"]'), env).stdout)[0]
        assert (tmp_path / info["raw_path"]).read_bytes() == b"original"
        if legacy:
            assert (tmp_path / "archive" / old.relative_to(raw)).read_bytes() == b"original"


def test_compression_and_version_component(tmp_path, env):
    md = tmp_path / "md"

    def go(data, **kw):
        return put(tmp_path, env, "x.md", data, vendor="v1", tool="v1", **kw)

    first = go(b"hello")["path"]
    assert go(b"hello", compress=False)["path"] == first
    assert go(b"other", compress=False).code == 3  # exists with different content
    second = go(b"other", compress=False, version="2")["path"]
    info = json.loads(docrag(["stat", second], write_cfg(tmp_path, md=md), env).stdout)[0]
    assert [(v["path"], v["is_latest"]) for v in info["versions"]] == [(first, False), (second, True)]
    assert go(b"new", version="2", replace=True).code == 0
    assert not (md / second).exists()


@pytest.mark.parametrize("bad", ["C:/a.md", "d:abc.md", "a\nb.md", "a\tb.md", "aux.md", "COM1/x.md", "a./x.md", "a |b.md"])
def test_portable_paths(bad, tmp_path, env, serve, golden):
    """Names that are not portable, and vendor, tool or version with a slash, are refused by `docrag add` (with
    the sentence docrag 0.4 printed) and by server uploads."""
    src = tmp_path / "src.md"
    src.write_text("x")

    def run(store, *args):
        args = ["add", str(src), *roots(store), "--vendor", "v", "--tool", "t", "--version", "1", *args]
        return py_ingest(args, tmp_path, env) if store.name == "py" else docrag(args, tmp_path, env)

    def both(*args):
        r = run(tmp_path / "rs", *args)
        golden.check(_a_answer(r, tmp_path / "rs"), lambda: _a_answer(run(tmp_path / "py", *args), tmp_path / "py"))
        assert r.returncode == 1 and not list((tmp_path / "rs").rglob("manifest.tsv"))

    both("--name", bad)
    empty_store(tmp_path / "server/store/md", env)
    srv = serve(write_cfg(tmp_path / "server", md=tmp_path / "server/store/md", allow_upload=True))

    def upload(name, **kw):
        return {"filename": name, "content_b64": base64.b64encode(b"x").decode(), "vendor": "acme",
                "tool": "widget", "version": "1.0", **kw}

    assert srv.post("/v1/ingest", upload(bad))[0] == 400
    for key in ("vendor", "version", "tool"):
        given = {"vendor": "v", "tool": "t", "version": "1", key: "a/b"}
        r = docrag(["add", str(src), *roots(tmp_path / "rs"), *(f"--{k}={v}" for k, v in given.items())], tmp_path, env)
        assert r.returncode == 1 and "error:" in r.stderr
        assert srv.post("/v1/ingest", upload("x.md", **{key: "a/b"}))[0] == 400


def test_a_tab_in_a_refused_name_is_printed_as_given(tmp_path, env):
    src = tmp_path / "src.md"
    src.write_text("x")
    r = docrag(["add", str(src), "--name", "a\tb.md", *roots(tmp_path), "--vendor", "v", "--tool", "t",
                "--version", "1"], tmp_path, env)
    assert r.returncode == 1
    assert ("docrag error: Could not finish a\tb.md. invalid file name: a\tb.md. Use a portable relative path."
            in r.stderr.splitlines())


@pytest.mark.skipif(os.name == "nt", reason="the figure text needs pdfium as the Linux and macOS tests load it")
def test_pdf_figure_contract(tmp_path, env):
    """A PDF whose name and figure caption hold brackets: the figure is cited with its caption, the words the PDF
    prints inside it are added under it, and the original kept is the file as it was when the add began, though
    the source changes during the conversion."""
    from test_figtext_rust import STATIC, figure_pdf

    if STATIC:
        pytest.skip("the static build reads no figure text")
    _a_docmill(tmp_path, env)
    name = "Board (Rev B) [µ]"
    src = tmp_path / (name + ".pdf")
    data = figure_pdf([[(25, 140, "PinX")]], [[1, 20, 40, 140, 140, "TOPLEFT"]])
    src.write_bytes(data)
    md = tmp_path / "md"
    r = docrag(["add", str(src), *roots(tmp_path), "--vendor", "a", "--tool", "b", "--version", "1", "--no-index"],
               tmp_path, {**env, "A_SOURCE": str(src)})
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout)["results"][0]
    assert src.read_bytes() == b"changed"
    assert (tmp_path / res["raw_path"]).read_bytes() == data
    out = docrag(["grep", "PinX"], write_cfg(tmp_path, md=md), env).stdout
    assert f"{name}_assets/fig_001.png | fig_001 (p.1): a [b] (c)" in out, out
    assert "> [text in figure, from the PDF: PinX]" in out


def test_stale_partial_and_retry(tmp_path, env, serve):
    md = tmp_path / "md"

    def go(data, index):
        r = put(tmp_path, env, "x.md", data, replace=True, index=index)
        assert r.code == 0, r.stderr
        return r

    go(b"old", True)
    c = write_cfg(tmp_path, md=md, search=True)
    srv = serve(c)
    remote = write_cfg(tmp_path / "client", url=srv.url)
    go(b"new", False)
    for fault in ("stale", "truncated"):
        if fault == "truncated":
            next(md.rglob("vectors.f32")).write_bytes(b"")
        assert not srv.get("/v1/health")[1]["search"]
        for client in (c, remote):
            r = docrag(["search", "old"], client, env)
            assert r.returncode and "index" in r.stderr
        assert go(b"new", True)["status"] == "already_ingested"
        assert "new" in docrag(["search", "new"], remote, env).stdout


def test_interrupted_index_publication_and_legacy(tmp_path, env):
    """An index without checksums in meta.json (older writers) is read. An index publication that stopped half-way
    (docrag 0.4 left `.publishing` beside new chunks and the old vectors and meta.json) is refused by search and
    rebuilt by the next indexed add, even of an unchanged document."""
    md = tmp_path / "md"

    def add_indexed():
        r = put(tmp_path, env, "x.md", b"# Zebra", tool="t", replace=True, index=True)
        assert r.code == 0, r.stderr
        return r

    add_indexed()
    c = write_cfg(tmp_path, md=md, search=True)
    meta = next(md.rglob("meta.json"))
    legacy = json.loads(meta.read_bytes())
    for k in ("vectors_sha256", "chunks_sha256"):
        del legacy[k]
    meta.write_text(json.dumps(legacy))
    assert "Zebra" in docrag(["search", "Zebra"], c, env).stdout
    (meta.parent / ".publishing").write_bytes(b"")
    (meta.parent / "chunks.tsv").write_bytes(b"md_path\tstart\tend\n")
    assert docrag(["search", "Zebra"], c, env).returncode == 1
    assert add_indexed()["status"] == "already_ingested"
    assert "Zebra" in docrag(["search", "Zebra"], c, env).stdout
    assert not (meta.parent / ".publishing").exists()


@pytest.mark.skipif(os.name == "nt", reason="creating directory symlinks requires extra privileges on Windows")
def test_writer_rejects_symlink_destinations(tmp_path, env):
    md, raw = tmp_path / "md", tmp_path / "raw"
    outside = tmp_path / "outside"
    outside.mkdir()
    for root in (md, raw):
        root.mkdir(exist_ok=True)
        link = root / "docs"
        link.symlink_to(outside)
        r = put(tmp_path, env, "a.md", b"hello", tool="t")
        assert r.code == 1 and "destination" in r.stderr, r.stderr
        link.unlink()
        assert not list(outside.iterdir())


def test_format_upgrade_and_unknown_marker(tmp_path, env):
    md = tmp_path / "md"
    result = put(tmp_path, env, "a.md", b"legacy", vendor="acme", tool="widget")
    marker = md / ".docrag-format"
    assert marker.read_bytes() == b"0.4.0\n"
    with pytest.raises(FileExistsError):
        (md / ".ingest.lock").mkdir()  # 0.3.0 directory-lock acquisition
    marker.unlink()
    assert "legacy" in docrag(["read", result["path"]], write_cfg(tmp_path, md=md), env).stdout
    assert put(tmp_path, env, "a.md", b"legacy", vendor="acme", tool="widget").code == 0
    assert marker.is_file()
    marker.write_bytes(b"future")
    r = put(tmp_path, env, "b.md", b"new", vendor="acme", tool="widget")
    assert r.code == 1 and "format" in r.stderr
    r = ingest(["index", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 1 and "format" in r.stderr


@pytest.mark.parametrize("folder", ["manifest.tsv", "MANIFEST.TSV", "a.md.zst", "a.md"])
def test_destination_collision_does_not_poison_store(tmp_path, env, folder):
    md = tmp_path / "md"
    compress = folder != "a.md"
    if folder.lower() == "manifest.tsv":
        bad = folder + "/x.md"
    else:
        assert put(tmp_path, env, folder + "/x.md", b"first", compress=compress).code == 0
        bad = "a.md"
    r = put(tmp_path, env, bad, b"second", compress=compress)
    assert r.code == 1 and any(w in r.stderr for w in ("Reserved", "collision", "as a document and as a folder")), r.stderr
    assert not (md / ".pending.json").exists()
    assert put(tmp_path, env, "ok.md", b"ok", compress=compress)["status"] == "ingested"


@pytest.mark.skipif(os.name == "nt", reason="POSIX read permissions")
def test_private_original_retry_repair_and_archive(tmp_path, env):
    def go(data):
        r = put(tmp_path, env, "private.md", data, replace=True)
        assert r.code == 0, r.stderr
        return r

    mask = os.umask(0o077)  # docrag inherits it
    try:
        row = go(b"private")
        path = tmp_path / row["raw_path"]
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
        for data in (b"private", b"corrupt"):
            path.chmod(0o600)
            path.write_bytes(data)
            go(b"private")
            assert stat.S_IMODE(path.stat().st_mode) == 0o400
        go(b"new")
    finally:
        os.umask(mask)
    archive = tmp_path / row["raw_path"].replace("raw/", "archive/")
    assert stat.S_IMODE(archive.stat().st_mode) == 0o400


@pytest.mark.parametrize("fault", ["missing", "corrupt", "archive"])
def test_archive_failure_precedes_publication(tmp_path, env, fault):
    md = tmp_path / "md"
    old = put(tmp_path, env, "a.md", b"old", replace=True, compress=False)
    original = tmp_path / old["raw_path"]
    original.chmod(0o600)
    if fault == "missing":
        original.unlink()
    elif fault == "corrupt":
        original.write_bytes(b"corrupt")
    else:
        (tmp_path / "archive/docs").write_bytes(b"obstacle")
    r = put(tmp_path, env, "a.md", b"new", replace=True, compress=False)
    assert r.code == 1, r.stderr
    assert not (md / ".pending.json").exists()
    assert (md / old["path"]).read_bytes() == b"old"
    assert _a_rows(md)[old["path"]]["raw_sha256"] == old["raw_sha256"]
    assert put(tmp_path, env, "other.md", b"fine", replace=True, compress=False).code == 0


@needs_pdfium
def test_retire_figures_on_text_replacement(tmp_path, env, golden, monkeypatch):
    """docrag 0.4 stopped while a text file replaced a converted one in its slot (journalled, manifest not yet
    written). docrag finishes it: the converted document's figures are retired; converting again brings them
    back."""
    md = tmp_path / "md"
    assets = md / "docs/a/b/v1/a_assets"

    def make():
        from docrag_ingest import store

        opts = store.IngestOpts("docs", "a", "b", "1", replace=True)

        def convert(stage, name):
            (stage / "a_assets").mkdir()
            (stage / "a_assets/fig_001.png").write_bytes(png_bytes())
            return "page", "test"

        store.ingest_file(md, tmp_path / "raw", "a.pdf", b"pdf", opts, convert)
        assert (assets / "fig_001.png").exists()
        with monkeypatch.context() as patch:
            def fail(*args):
                raise OSError("interrupted")
            patch.setattr(store, "write_manifest", fail)
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, tmp_path / "raw", "a.md", b"text", opts)

    recorded_state(golden, tmp_path, make)
    assert (md / ".pending.json").exists()
    r = put(tmp_path, env, "a.md", b"text", replace=True)
    assert r.code == 0, r.stderr
    assert not assets.exists()
    _a_docmill(tmp_path, env)
    assert put(tmp_path, env, "a.pdf", b"pdf with a figure", replace=True).code == 0
    assert (assets / "fig_001.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_replay_revalidates_archived_copy(tmp_path, env, golden, monkeypatch):
    """docrag 0.4 stopped after archiving the replaced original (journalled, raw/ copy not yet retired). The archived
    copy is lost; replay checks it again, archives it anew and retires the raw/ copy."""
    def make():
        from docrag_ingest import store

        opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
        store.ingest_file(tmp_path / "md", tmp_path / "raw", "a.md", b"before", opts)
        with monkeypatch.context() as patch:
            def fail(*args):
                raise OSError("interrupted")
            patch.setattr(store, "retire_raw", fail)
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(tmp_path / "md", tmp_path / "raw", "a.md", b"after", opts)

    recorded_state(golden, tmp_path, make)
    old = tmp_path / f"raw/docs/a/b/v1-{_a_sha(b'before')[:12]}/a.md"
    archive = tmp_path / "archive" / old.relative_to(tmp_path / "raw")
    archive.chmod(0o600)
    archive.unlink()
    r = put(tmp_path, env, "other.md", b"fresh", replace=True)
    assert r.code == 0, r.stderr
    assert archive.read_bytes() == b"before"
    assert not old.exists()


@pytest.mark.parametrize(("md", "raw"), [("md", "archive"), ("md", "md/raw"), ("raw/md", "raw"),
                                         ("archive/md", "raw"), ("md", "md")])
def test_overlap_rejected_before_store_creation(tmp_path, env, md, raw):
    r = put(tmp_path, env, "a.md", b"new", md=tmp_path / md, raw=tmp_path / raw, vendor="v", tool="t")
    assert r.code == 1 and "overlap" in r.stderr, r.stderr
    assert {p.name for p in tmp_path.iterdir()} <= {"in", "tmp"}


@pytest.mark.skipif(os.name == "nt", reason="requires directory symlinks")
def test_archive_alias_preserves_only_copy(tmp_path, env):
    result = put(tmp_path, env, "x.md", b"first", vendor="v", tool="t", replace=True)
    (tmp_path / "archive").rename(tmp_path / "saved-archive")
    (tmp_path / "archive").symlink_to(tmp_path / "raw", target_is_directory=True)
    r = put(tmp_path, env, "x.md", b"second", vendor="v", tool="t", replace=True)
    assert r.code == 1 and "overlap" in r.stderr, r.stderr
    assert (tmp_path / result["raw_path"]).read_bytes() == b"first"


@pytest.mark.parametrize("old_zst,new_zst", [(False, False), (True, False), (False, True), (True, True)])
def test_unmanifested_conflict_and_replay(tmp_path, env, golden, monkeypatch, old_zst, new_zst):
    """A document no manifest lists blocks an add without --replace. With --replace, docrag 0.4 archived it under
    archive/.unmanifested/ and stopped before writing the manifest; docrag finishes that publication."""
    import zstandard

    md = tmp_path / "md"
    path = "docs/v/t/v1/sub/x.md" + (".zst" if old_zst else "")
    original = md / path
    original.parent.mkdir(parents=True)
    data = zstandard.ZstdCompressor().compress(b"before") if old_zst else b"before"
    original.write_bytes(data)
    r = put(tmp_path, env, "sub/x.md", b"after", vendor="v", tool="t", compress=new_zst)
    assert r.code == 3, r.stderr
    assert original.read_bytes() == data

    def make():
        from docrag_ingest import store

        opts = store.IngestOpts("docs", "v", "t", "1", compress=new_zst, replace=True)
        with monkeypatch.context() as patch:
            def fail(*args):
                raise OSError("interrupted")
            patch.setattr(store, "write_manifest", fail)
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, tmp_path / "raw", "sub/x.md", b"after", opts)

    recorded_state(golden, tmp_path, make)
    cleaned = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert cleaned.returncode == 0 and json.loads(cleaned.stdout) == {"removed": 0}, cleaned.stderr
    result = put(tmp_path, env, "sub/x.md", b"after", vendor="v", tool="t", compress=new_zst, replace=True)
    assert result["status"] == "already_ingested"
    assert "after" in docrag(["read", result["path"]], write_cfg(tmp_path, md=md), env).stdout
    archived = tmp_path / "archive/.unmanifested" / _a_sha(data) / path
    assert archived.read_bytes() == data and not archived.stat().st_mode & 0o222
    assert original.exists() == (old_zst == new_zst)


@pytest.mark.skipif(os.name == "nt", reason="legacy POSIX device filename")
@pytest.mark.parametrize("remote", [False, True])
def test_manifested_legacy_device(tmp_path, env, serve, remote):
    """A legacy row named like a Windows device (aux.md) is still read, found and searched; a new add of that name
    is refused, and an unlisted file of such a name is not served."""
    md = tmp_path / "md"
    folder = md / "docs/v/t/v1"
    data = b"historic"
    sha = _a_sha(data)
    path = "docs/v/t/v1/aux.md"
    raw_path = f"raw/v/t/v1-{sha[:12]}/aux.md"
    _a_manifest(folder, [_a_row(path, raw_path, sha, "v", "t", "v1")])
    (md / path).write_bytes(data)
    _a_original(tmp_path / raw_path, data)
    config = write_cfg(tmp_path, md=md, search=True)
    assert "historic" in docrag(["read", path], config, env).stdout
    assert put(tmp_path, env, "normal.md", b"new", vendor="v", tool="t", version="2").code == 0
    assert ingest(["index", *roots(tmp_path)], tmp_path, env).returncode == 0
    assert path in docrag(["search", "historic"], config, env).stdout
    r = put(tmp_path, env, "aux.md", data, vendor="v", tool="t", version="2")
    assert r.code == 1 and "invalid file name" in r.stderr, r.stderr
    (folder / "nul.md").write_bytes(data)
    assert "not found" in docrag(["read", "docs/v/t/v1/nul.md"], config, env).stdout
    if remote:
        config = write_cfg(tmp_path / "remote", url=serve(config).url)
    for cmd in (["grep", "historic"], ["find", "aux"], ["ls"], ["search", "historic"]):
        hit = docrag([*cmd, path], config, env)
        assert hit.returncode == 0 and "aux.md" in hit.stdout, hit
        assert docrag([*cmd, "docs/v/t/v1/nul.md"], config, env).returncode


def test_search_detects_changed_conversion(tmp_path, env):
    """The same original converted to different Markdown (as a new converter would) makes the index stale."""
    _a_docmill(tmp_path, env)
    md = tmp_path / "md"

    def go(data, text):
        r = put(tmp_path, env, "a.pdf", data, vendor="v", tool="t", replace=True, extra=["--reconvert"])
        assert r.code == 0, r.stderr

    env["A_EXTRA"] = "old"
    go(b"Same", "old")
    config = write_cfg(tmp_path, md=md, search=True)

    def index():
        r = ingest(["index", *roots(tmp_path)], tmp_path, env)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    index()
    vectors = next(md.rglob("vectors.f32"))
    previous = vectors.read_bytes()
    env["A_EXTRA"] = "interim"
    go(b"Same\nB", "interim")
    env["A_EXTRA"] = "zebra"
    go(b"Same", "zebra")
    assert "stale" in docrag(["search", "zebra"], config, env).stderr
    assert index()["indexed"] == ["docs/v/t/v1"]
    assert vectors.read_bytes() != previous
    assert "a.md.zst" in docrag(["search", "zebra"], config, env).stdout
    assert index()["indexed"] == []


def test_cleanup_abandoned_stages(tmp_path, env):
    md = tmp_path / "md"
    row = put(tmp_path, env, "x.md", b"safe", vendor="v", tool="t")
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


def test_legacy_shared_raw_retained_after_replacement(tmp_path, env):
    """A legacy original (raw/ without the category folder) that a replacement retires is archived, and kept in
    raw/ too, since a legacy original may be shared."""
    md, raw = tmp_path / "md", tmp_path / "raw"
    path = "docs/v/t/v1/note.md"
    original = b"shared"
    sha = _a_sha(original)
    legacy = f"v/t/v1-{sha[:12]}/note.md"
    _a_original(raw / legacy, original)
    (md / path).parent.mkdir(parents=True)
    (md / path).write_bytes(original)
    _a_manifest((md / path).parent, [_a_row(path, "raw/" + legacy, sha, "v", "t", "v1")])
    r = put(tmp_path, env, "note.md", b"replacement", vendor="v", tool="t", replace=True)
    assert r.code == 0, r.stderr
    assert (raw / legacy).read_bytes() == (tmp_path / "archive" / legacy).read_bytes() == original


def test_overlap_blocks_sync_and_index_before_writing(tmp_path, env):
    """Overlapping roots stop a SharePoint sync before any Graph call (none is reachable here) and an index before
    writing."""
    md = tmp_path / "md"
    env["DOCRAG_GRAPH_URL"] = env["DOCRAG_LOGIN_URL"] = "http://127.0.0.1:9"  # nothing listens there
    r = ingest(["sharepoint", "https://example.invalid/sites/x/doc", "--tenant-id", "t", "--client-id", "c",
                "--md", str(md), "--raw", str(md), "--archive", str(tmp_path / "archive"),
                "--vendor", "v", "--tool", "t"], tmp_path, env)
    assert r.returncode == 1 and "overlap" in r.stderr, r.stderr
    assert not md.exists()
    md.mkdir()
    config = write_cfg(tmp_path, md=md)
    (config / "docrag.toml").write_text('[paths]\nmd_dir="md"\nraw_dir="archive"\narchive_dir="archive"')
    result = ingest(["index"], config, env)
    assert result.returncode and "overlap" in result.stderr and not list(md.iterdir())


def test_index_rechecks_conversion_before_publish(tmp_path, env):
    """A document that changes while the index is built (here: another add while a large document is embedded)
    fails the index under the store lock; nothing is published."""
    md = tmp_path / "md"
    big = "".join(f"# Part {i}\n" + "word " * 40 + "\n" for i in range(250_000))
    assert put(tmp_path, env, "big.md", big, vendor="v", tool="t", compress=False).code == 0
    assert put(tmp_path, env, "a.md", b"# Title\nfirst", vendor="v", tool="t", compress=False).code == 0
    folder = md / "docs/v/t/v1"
    proc = subprocess.Popen([str(RUST), "index", *roots(tmp_path)], cwd=tmp_path, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 60
    while not list(folder.glob(".index-*")) and proc.poll() is None and time.time() < deadline:
        time.sleep(0.001)
    assert proc.poll() is None, "the index finished before the concurrent add: make the document larger"
    r = put(tmp_path, env, "a.md", b"# Title\nchanged", vendor="v", tool="t", compress=False, replace=True)
    assert r.code == 0, r.stderr
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 1 and "changed during indexing" in err, (out, err)
    assert not list(md.rglob("meta.json"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX filenames")
def test_real_v030_names(tmp_path, env):
    """Byte snapshots from git show v0.3.0:src/docrag_ingest/store.py,
    ingest_file(..., name, b'legacy content', IngestOpts('docs','v','t',str(i),compress=i%2==0)).
    Separate versions keep the old writer from re-parsing unescaped TSV characters.
    """
    fixture = Path(__file__).parent / "fixtures/v030-names.json"
    paths = []
    for rel, encoded in json.loads(fixture.read_bytes()).items():
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(encoded))
        if rel.startswith("md/") and not rel.endswith("manifest.tsv"):
            paths.append(rel[3:])
    md = tmp_path / "md"
    config = write_cfg(tmp_path, md=md, search=True)
    assert len(paths) == 13
    assert put(tmp_path, env, "normal.md", b"new", vendor="v", tool="t", version="20").code == 0
    assert ingest(["index", *roots(tmp_path)], tmp_path, env).returncode == 0
    grep = docrag(["grep", "-l", "legacy"], config, env)
    hits = docrag(["search", "legacy", "--limit", "20"], config, env)
    for path in paths:
        assert "legacy content" in docrag(["read", path], config, env).stdout, path
        assert path in grep.stdout
        assert path in docrag(["grep", "-l", "legacy", path], config, env).stdout, path
        assert path in hits.stdout, hits.stderr
        name = path.split("/", 4)[4].removesuffix(".zst")
        if name != "ユニコード.md":
            src = tmp_path / "src.md"
            src.write_bytes(b"test")
            r = docrag(["add", str(src), "--name", name, *roots(tmp_path), "--vendor", "v", "--tool", "t",
                        "--version", "20", "--no-index"], tmp_path, env)
            assert r.returncode == 1, (name, r.stderr)


def test_recover_on_another_mount(tmp_path, env, golden, monkeypatch):
    """docrag 0.4 journalled an add and stopped before replaying it; the store is then moved (another mount).
    clean-stages with the wrong raw root is refused; with the right ones it finishes the add."""
    first = tmp_path / "host1"

    def make():
        from docrag_ingest import store

        real = store.recover

        def interrupt(*args, **kw):
            if kw.get("archive_verified"):
                raise OSError("interruption")
            real(*args, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(store, "recover", interrupt)
            with pytest.raises(OSError, match="interruption"):
                store.ingest_file(first / "md", first / "raw", "a.md", b"text", store.IngestOpts("docs", "v", "t", "1"))

    recorded_state(golden, tmp_path, make, names=("host1",))
    assert (first / "md/.pending.json").exists()
    root = first.rename(tmp_path / "host2")
    wrong = ingest(["clean-stages", "--md", str(root / "md"), "--raw", str(root / "wrong"),
                    "--archive", str(root / "archive")], tmp_path, env)
    assert wrong.returncode == 1 and "original raw" in wrong.stderr, wrong.stderr
    cleaned = ingest(["clean-stages", *roots(root)], tmp_path, env)
    assert cleaned.returncode == 0, cleaned.stderr
    r = put(tmp_path, env, "a.md", b"text", md=root / "md", raw=root / "raw", vendor="v", tool="t")
    assert r["status"] == "already_ingested"


@pytest.mark.parametrize("second", ["raw", "other-raw"])
def test_exclusive_raw_and_archive(tmp_path, env, second):
    source = tmp_path / "a.md"
    source.write_bytes(b"first")
    def go(md, raw):
        return ingest(["add", str(source), "--md", md, "--raw", raw, "--archive", str(Path(raw).parent / "archive"), "--vendor", "v", "--tool", "t",
                       "--version", "1", "--replace"], tmp_path, env)
    first = go("one", "raw")
    original = tmp_path / json.loads(first.stdout)["results"][0]["raw_path"]
    assert len({(tmp_path / d / ".docrag-owner").read_text().split()[1] for d in ("one", "raw", "archive")}) == 1
    for data in (b"first", b"second"):
        source.write_bytes(data)
        denied = go("two", second)
        assert denied.returncode == 1 and "separate raw" in denied.stderr
        assert original.read_bytes() == b"first" and not list((tmp_path / "two").rglob("manifest.tsv"))
    assert go("two", "separate/raw").returncode == 0
    assert go("one", "raw").returncode == 0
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
    folder = tmp_path / "md/docs/v/t/v1"
    rel = "docs/v/t/v1/Q&A?.md"
    _a_manifest(folder, [_a_row(rel, "raw/v/t/v1-111111111111/Q&A?.pdf", "1" * 64, "v", "t", "v1",
                                docling_version="legacy")])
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
    """Two adds claim one new raw/ for two Markdown stores at once (both conversions run before either claims):
    one wins, the other is refused. clean-stages from the loser is refused too and leaves raw/ alone."""
    _a_docmill(tmp_path, env)
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    env["A_BARRIER"] = str(barrier)
    raw = tmp_path / "raw"
    stores = [tmp_path / "one", tmp_path / "two"]
    outcomes = [None, None]

    def attempt(i):
        outcomes[i] = put(tmp_path, env, "a.pdf", b"pdf", md=stores[i], raw=raw, vendor="v", tool="t")

    threads = [threading.Thread(target=attempt, args=(i,)) for i in (0, 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.code for r in outcomes) == [0, 1], [r.stderr for r in outcomes]
    loser = next(r for r in outcomes if r.code)
    assert "ownership mismatch" in loser.stderr, loser.stderr
    stage = raw / (".stage-" + "a" * 32)
    stage.write_bytes(b"live")
    win = stores[[r.code for r in outcomes].index(0)]
    lose = stores[[r.code for r in outcomes].index(1)]
    r = ingest(["clean-stages", *roots(tmp_path, md=lose, raw=raw)], tmp_path, env)
    assert r.returncode == 1 and "ownership mismatch" in r.stderr
    assert stage.read_bytes() == b"live"
    r = ingest(["clean-stages", *roots(tmp_path, md=win, raw=raw)], tmp_path, env)
    assert json.loads(r.stdout) == {"removed": 1}


def test_root_binding_and_deliberate_move(tmp_path, env):
    root = tmp_path / "old"
    md, raw = root / "md", root / "raw"

    def go(m, r, name, data):
        return put(tmp_path, env, name, data, md=m, raw=r, vendor="v", tool="t")

    first = go(md, raw, "a.md", b"first")
    for m, r in ((md, root / "other"), (md, tmp_path / "wrong/raw"),
                 (root / "other", raw), (root / "other", root / "other-raw")):
        res = go(m, r, "b.md", b"second")
        assert res.code == 1 and "ownership mismatch" in res.stderr, res.stderr
        assert all(str(x) in res.stderr for x in (m, r, r.parent / "archive")), res.stderr
        assert not (r / ".docrag-owner").exists() or r == raw
    for folder in (md, raw, root / "archive"):
        marker = folder / ".docrag-owner"
        saved = marker.rename(folder / ".saved")
        res = go(md, raw, "b.md", b"second")
        assert res.code == 1 and "Restore" in res.stderr, res.stderr
        saved.rename(marker)
    assert ingest(["clean-stages", *roots(root)], tmp_path, env).returncode == 0
    moved = root.rename(tmp_path / "new")
    assert go(moved / "md", moved / "raw", "b.md", b"second").code == 0
    assert (moved / first["raw_path"]).read_bytes() == b"first"
    assert "2 matches" in docrag(["grep", "first|second"], write_cfg(moved, md=moved / "md"), env).stdout


def test_interrupted_publication_blocks_readers(tmp_path, env, golden, monkeypatch):
    """docrag 0.4 renamed the new Markdown in and stopped before the manifest: readers refuse until clean-stages
    (or the next add) finishes the publication."""
    md = tmp_path / "md"
    config = write_cfg(tmp_path, md=md)
    path = "docs/v/t/v1/x.md.zst"

    def make():
        from docrag_ingest import store

        opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
        store.ingest_file(md, tmp_path / "raw", "x.md", b"before", opts)
        with monkeypatch.context() as patch:
            def crash(*args):
                raise OSError("interrupted")
            patch.setattr(store, "write_manifest", crash)
            with pytest.raises(OSError):
                store.ingest_file(md, tmp_path / "raw", "x.md", b"after", opts)
        assert store.read_text_maybe_zst(md / path) == "after"

    recorded_state(golden, tmp_path, make)
    for args in (["read", path], ["stat", path], ["grep", "after"], ["find", "x"], ["sources"], ["ls"], ["image", "x_assets/fig_001.png"]):
        result = docrag(args, config, env)
        assert result.returncode and "needs recovery" in result.stderr and "clean-stages" in result.stderr and not result.stdout
    assert ingest(["clean-stages", *roots(tmp_path)], tmp_path, env).returncode == 0
    assert "after" in docrag(["read", path], config, env).stdout
    assert _a_sha(b"after") in docrag(["stat", path], config, env).stdout


@pytest.mark.parametrize("existing", [False, True])
def test_onedrive_same_stem_names(tmp_path, env, existing):
    """report.pdf, report.docx and report.md in one synced folder get three Markdown names; a report.pdf already
    stored as report.md keeps that name, and the text file becomes report.md.md."""
    _a_docmill(tmp_path, env)
    sync = tmp_path / "sync"
    sync.mkdir()
    md = tmp_path / "md"

    def run():
        r = ingest(["onedrive", str(sync), *roots(tmp_path), "--vendor", "v", "--tool", "t",
                    "--debounce-minutes", "0", "--no-index"], tmp_path, env)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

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
    rows = _a_rows(md)
    expected = {"report.docx.md", "report.md", "report.md.md" if existing else "report.pdf.md"}
    assert {Path(p).stem for p in rows} == expected and len(rows) == 3
    assert all(m["is_latest"] == "true" for m in rows.values())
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
    _a_docmill(tmp_path, env)
    md = tmp_path / "md"

    def go():
        r = put(tmp_path, env, name, b"original", vendor="v", tool="t", replace=True, compress=False)
        assert r.code == 0, r.stderr
        return r

    doc = md / go()["path"]
    original = doc.read_bytes()
    doc.write_bytes(original[:2])
    c = write_cfg(tmp_path, md=md)
    rel = doc.relative_to(md).as_posix()
    assert "checksum mismatch" in docrag(["read", rel], c, env).stderr
    assert go()["status"] == "ingested" and doc.read_bytes() == original
    assert go()["status"] == "already_ingested"


def test_legacy_first_claim_checks_originals(tmp_path, env):
    """The first add to a legacy store (no ownership markers) claims it only with the raw/ that holds its
    originals."""
    md = tmp_path / "md"
    path = "docs/v/t/v1/old.md"
    digest = _a_sha(b"old")
    raw_path = f"raw/v/t/v1-{digest[:12]}/old.md"
    (md / path).parent.mkdir(parents=True)
    (md / path).write_bytes(b"old")
    _a_manifest((md / path).parent, [_a_row(path, raw_path, digest, "v", "t", "v1")])
    r = put(tmp_path, env, "b.md", b"new", raw=tmp_path / "wrong/raw", vendor="v", tool="t")
    assert r.code == 1 and "ownership mismatch" in r.stderr, r.stderr
    assert not (md / ".docrag-owner").exists()
    _a_original(tmp_path / raw_path, b"old")
    assert put(tmp_path, env, "b.md", b"new", vendor="v", tool="t")["status"] == "ingested"


def test_replace_after_format_switch_keeps_every_original(tmp_path, env):
    _a_docmill(tmp_path, env)
    md = tmp_path / "md"
    text, html = tmp_path / "x.md", tmp_path / "x.html"
    text.write_bytes(b"original")
    html.write_bytes(b"<html><body><p>HTML conversion</p></body></html>")

    def go(source, version, replace=False):
        result = add(tmp_path, [source], tmp_path, env, version=version, extra=["--replace"] if replace else [])
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["results"][0]

    first = go(text, "1")
    second = go(html, "2", True)
    retry = go(text, "1")
    assert retry["status"] == "already_ingested" and retry["path"] == first["path"]
    text.write_bytes(b"changed")
    changed = go(text, "1", True)
    rows = _a_rows(md)
    assert set(rows) == {first["path"], second["path"]} == {f"{W}/v{v}/x.md.zst" for v in (1, 2)}
    assert rows[changed["path"]]["raw_sha256"] == _a_sha(b"changed")
    for row in rows.values():
        assert _a_hash(tmp_path / row["raw_path"]) == row["raw_sha256"]
    assert (tmp_path / "archive" / first["raw_path"][4:]).read_bytes() == b"original"


def test_duplicate_row_protects_original(tmp_path, env):
    """An original that a second (alias) row still lists is kept when the first row's document is replaced."""
    md = tmp_path / "md"
    first = put(tmp_path, env, "x.md", b"old", vendor="v", tool="t", replace=True, compress=False)
    path = first["path"]
    alias = path + ".md"
    manifest = (md / path).parent / "manifest.tsv"
    header, *lines = manifest.read_text(encoding="utf-8").rstrip("\n").split("\n")
    row = next(line for line in lines if line.split("\t")[0] == path)
    _a_manifest(manifest.parent, [*lines, alias + row[len(path):]])
    (md / alias).write_bytes(b"old")
    assert put(tmp_path, env, "x.md", b"new", vendor="v", tool="t", replace=True, compress=False).code == 0
    assert (tmp_path / first["raw_path"]).read_bytes() == b"old"
    assert all(_a_hash(tmp_path / m["raw_path"]) == m["raw_sha256"] for m in _a_rows(md).values())


def _b_rows(md: Path) -> dict[str, dict[str, str]]:
    """Every manifest row of the store, by md_path, as {column: value}."""
    out = {}
    for manifest in md.rglob("manifest.tsv"):
        header, *lines = manifest.read_text(encoding="utf-8").splitlines()
        for line in lines:
            row = dict(zip(header.split("\t"), line.split("\t")))
            out[row["md_path"]] = row
    return out


def _b_legacy(manifest: Path) -> None:
    """Rewrite a manifest as writers before 0.4 left it: without the md_sha256 column."""
    lines = manifest.read_text(encoding="utf-8").splitlines()
    manifest.write_text("".join(line.rsplit("\t", 1)[0] + "\n" for line in lines), encoding="utf-8", newline="\n")


def _b_plain_checksum(path: Path, rel: str) -> Path:
    """The checksum file beside a plain (uncompressed) Markdown document."""
    return path.parent / f".plain-{hashlib.sha256(rel.encode()).hexdigest()}.sha256"


def _b_waiting_docmill(tmp_path: Path, env: dict[str, str]) -> tuple[Path, Path]:
    """The fake docmill, which first writes tmp_path/started and waits until tmp_path/resume exists. Returns both."""
    started, resume = tmp_path / "started", tmp_path / "resume"
    wait = (f"import time as _t\nfrom pathlib import Path as _P\n_P({str(started)!r}).write_text('1')\n"
            f"for _ in range(600):\n    if _P({str(resume)!r}).exists():\n        break\n    _t.sleep(0.05)\n")
    fake_docmill(tmp_path, env)
    program = tmp_path / "fake-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + wait + FAKE_DOCMILL)
    return started, resume


def _b_wait_for(path: Path) -> None:
    for _ in range(600):
        if path.exists():
            return
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def _b_in_background(fn):
    """Run fn in a thread; returns a function that waits and gives its result."""
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("r", fn()))
    thread.start()

    def result():
        thread.join(300)
        return out["r"]
    return result


# ---------- tests ----------

@pytest.mark.parametrize("compressed", [False, True])
def test_converted_checksum_read_index_search_and_repair(tmp_path, env, compressed):
    import zstandard as zstd

    fake_docmill(tmp_path, env)
    md = tmp_path / "md"
    config = write_cfg(tmp_path, md=md, search=True)

    def again():
        return put(tmp_path, env, "x.pdf", b"12 V", vendor="v", tool="t", replace=True, compress=compressed)

    rel = again()["path"]
    path = md / rel
    text = zstd.ZstdDecompressor().decompressobj().decompress(path.read_bytes()) if compressed else path.read_bytes()
    assert b"12 V" in text and _b_rows(md)[rel]["md_sha256"] == hashlib.sha256(text).hexdigest()
    assert ingest(["index"], config, env).returncode == 0
    if compressed:
        frame = path.read_bytes()
        assert zstd.get_frame_parameters(frame).has_checksum
        path.write_bytes(frame.replace(b"12 V", b"92 V"))
        assert "zstd error" in docrag(["read", rel], config, env).stderr
        path.write_bytes(zstd.ZstdCompressor(write_checksum=True).compress(b"92 V"))
    else:
        path.write_bytes(b"92")
        _b_plain_checksum(path, rel).unlink()
    for cmd in (["read", rel], ["search", "92"]):
        result = docrag(cmd, config, env)
        assert result.returncode and "checksum mismatch" in result.stderr and not result.stdout
    failed = ingest(["index"], config, env)
    assert failed.returncode and "checksum mismatch" in failed.stderr
    assert again()["status"] == "ingested"
    assert "12 V" in docrag(["read", rel], config, env).stdout
    assert ingest(["index"], config, env).returncode == 0
    assert rel in docrag(["search", "12"], config, env).stdout


def test_legacy_plain_sidecar_also_checked_for_search(tmp_path, env):
    md = tmp_path / "md"
    rel = put(tmp_path, env, "x.md", b"hello", vendor="v", tool="t", compress=False)["path"]
    _b_legacy((md / rel).parent / "manifest.tsv")
    config = write_cfg(tmp_path, md=md, search=True)
    assert ingest(["index"], config, env).returncode == 0
    assert rel in docrag(["search", "hello"], config, env).stdout
    _b_plain_checksum(md / rel, rel).write_bytes(b"wrong")
    failed = ingest(["index"], config, env)
    assert failed.returncode and "checksum mismatch" in failed.stderr
    assert "checksum mismatch" in docrag(["search", "hello"], config, env).stderr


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
def test_replay_initial_claim(tmp_path, env, monkeypatch, golden, cleanup):
    """A first claim interrupted after the first of its three owner markers (docrag 0.4 stopped there) leaves
    md/.claim.json: other roots are refused, and the next clean-stages or add finishes the claim."""
    md, raw = tmp_path / "md", tmp_path / "raw"

    def make():
        from docrag_ingest import store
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
                store.ingest_file(md, raw, "x.md", b"text", store.IngestOpts("docs", "v", "t", "1"))

    recorded_state(golden, tmp_path, make)
    # The claim names its roots by absolute path: point them at this run's folders (the recording ran elsewhere).
    claim = json.loads((md / ".claim.json").read_bytes())
    claim["roots"] = {name: str(tmp_path / name) for name in claim["roots"]}
    (md / ".claim.json").write_text(json.dumps(claim))
    saved = next(p for p in (md, raw, tmp_path / "archive") if (p / ".docrag-owner").exists())
    saved = (saved / ".docrag-owner").read_bytes()
    for m, r in ((tmp_path / "other", raw), (md, tmp_path / "other/raw")):
        result = put(tmp_path, env, "x.md", b"text", vendor="v", tool="t", md=m, raw=r, archive=tmp_path / "archive")
        assert result.code == 1 and "ownership mismatch" in result.stderr, result.stderr
    if cleanup:
        r = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
        assert r.returncode == 0, r.stderr
        assert not (md / ".claim.json").exists()
    assert put(tmp_path, env, "x.md", b"text", vendor="v", tool="t").code == 0
    assert not (md / ".claim.json").exists()
    assert {(d / ".docrag-owner").read_bytes().split()[1] for d in (md, raw, tmp_path / "archive")} == {saved.split()[1]}


def test_listing_skips_bad_manifest_and_accepts_manifest_vendor(tmp_path, env):
    source = tmp_path / "a.md"
    source.write_bytes(b"healthy")
    for vendor in ("manifest.tsv", "broken"):
        assert add(tmp_path, [source], tmp_path, env, vendor=vendor).returncode == 0
    config = write_cfg(tmp_path, md=tmp_path / "md")
    assert "manifest.tsv/" in docrag(["ls", "docs"], config, env).stdout
    assert "Warning" not in docrag(["sources"], config, env).stdout
    (tmp_path / "md/docs/broken/widget/v1.0/manifest.tsv").write_bytes(b"bad")
    for cmd in (["sources"], ["find", "a.md"]):
        result = docrag(cmd, config, env)
        assert result.returncode == 0 and "manifest.tsv" in result.stdout
        assert "Warning" in result.stdout and "docs/broken/widget/v1.0/manifest.tsv" in result.stdout
    rows = json.loads(docrag(["sources", "--json"], config, env).stdout)
    assert len(rows) == 2 and rows[0]["vendor"] == "manifest.tsv" and "warning" in rows[1]


def test_replace_without_legacy_digest_reconverts(tmp_path, env):
    import zstandard as zstd

    fake_docmill(tmp_path, env)

    def again(replace=False):
        return put(tmp_path, env, "x.pdf", b"12 V", vendor="v", tool="t", replace=replace)

    path = tmp_path / "md" / again()["path"]
    _b_legacy(path.parent / "manifest.tsv")
    path.write_bytes(zstd.ZstdCompressor().compress(b"92 V"))
    assert again(replace=True)["status"] == "ingested"
    assert b"12 V" in zstd.ZstdDecompressor().decompressobj().decompress(path.read_bytes())
    assert again(replace=True)["status"] == "already_ingested"


def test_incomplete_reference_scan_retains_original(tmp_path, env):
    md = tmp_path / "md"
    first = put(tmp_path, env, "x.md", b"one", vendor="v", tool="t", replace=True)
    (md / "docs/other/t/v1").mkdir(parents=True)
    (md / "docs/other/t/v1/manifest.tsv").write_bytes(b"damaged")
    second = put(tmp_path, env, "x.md", b"two", vendor="v", tool="t", replace=True)
    assert second.code == 0, second.stderr
    assert (tmp_path / first["raw_path"]).read_bytes() == b"one"
    assert "Keeping" in second.stderr and not (md / ".pending.json").exists()


def test_version_spelling_and_alias_reuse(tmp_path, env):
    source = tmp_path / "datasheet.md"
    source.write_bytes(b"reading")
    for label in ("A", "a", "Va", "vA"):
        result = add(tmp_path, [source], tmp_path, env, version=label)
        assert result.returncode == 0, result.stderr
        row = json.loads(result.stdout)["results"][0]
        assert row["path"] == f"{W}/vA/datasheet.md.zst" and "/vA-" in row["raw_path"]
    config = write_cfg(tmp_path, md=tmp_path / "md")
    assert row["path"] in docrag(["grep", "reading", "-V", "va"], config, env).stdout
    assert len(list((tmp_path / "md").rglob("manifest.tsv"))) == 1


@needs_pdfium
@pytest.mark.parametrize("compress", [False, True])
def test_repair_missing_conversion_figure(tmp_path, env, compress):
    """A missing or damaged figure of a converted document is converted again by the next add of the same file."""
    fake_docmill(tmp_path, env)

    def again(extra=()):
        return put(tmp_path, env, "sub/my doc.pdf", b"PDF\nfigure one\nfigure two\n", vendor="v", tool="t",
                   replace=True, compress=compress, extra=list(extra))

    figure = (tmp_path / "md" / again()["path"]).parent / "my doc_assets/fig_002.png"
    good = figure.read_bytes()
    assert again()["status"] == "already_ingested"
    figure.unlink()
    assert again()["status"] == "ingested"
    assert figure.read_bytes() == good
    for damaged in (b"\x89PNG", good[:-1], good[:-12], good[:33] + good[-12:]):
        figure.write_bytes(damaged)
        assert again()["status"] == "ingested" and figure.read_bytes() == good
    figure.write_bytes(b"stale")
    assert again(["--reconvert"])["status"] == "ingested" and figure.read_bytes() == good


def test_equal_bytes_changed_format(tmp_path, env):
    fake_docmill(tmp_path, env)
    data = b"<p>Same bytes</p>"
    first = put(tmp_path, env, "a.md", data, vendor="v", tool="t", replace=True)
    row = put(tmp_path, env, "a.html", data, vendor="v", tool="t", replace=True)
    assert row["status"] == "ingested" and row["path"] == first["path"]
    assert row["raw_path"].endswith("/a.html") and (tmp_path / row["raw_path"]).read_bytes() == data
    text = docrag(["read", row["path"]], write_cfg(tmp_path, md=tmp_path / "md"), env).stdout
    assert "Same bytes" in text and "<p>" not in text
    assert not (tmp_path / first["raw_path"]).exists()
    assert (tmp_path / "archive" / first["raw_path"][4:]).read_bytes() == data


def test_stage_registered_before_creation(tmp_path, env):
    """While a conversion runs, DOCRAG_WRITER_TMP/stage names its stage (for docrag's timeout cleanup); the writer
    withdraws it and removes the stage when it is done. The order (registered before the stage exists) is
    test_writer_publish_rust.py::test_a_signal_removes_the_registered_stage."""
    started, resume = _b_waiting_docmill(tmp_path, env)
    md, job = tmp_path / "md", tmp_path / "job"
    job.mkdir()
    env["DOCRAG_WRITER_TMP"] = str(job)
    result = _b_in_background(lambda: put(tmp_path, env, "file.html", b"doc", vendor="v", tool="t"))
    _b_wait_for(started)
    stage = md / (job / "stage").read_text()
    assert stage.name.startswith(".ingest-stage.") and stage.is_dir()
    resume.write_text("1")
    assert result().code == 0
    assert not stage.exists() and not (job / "stage").exists()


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
    md = tmp_path / "md"
    first, second = [put(tmp_path, env, name, b"needle", vendor="v", tool="t")["path"]
                     for name in ("first.md", "second.md")]
    folder = (md / first).parent
    _b_legacy(folder / "manifest.tsv")
    config = write_cfg(tmp_path, md=md, search=True)
    assert ingest(["index"], config, env).returncode == 0
    meta_path = folder / ".docrag-index/meta.json"
    meta = json.loads(meta_path.read_bytes())
    assert meta["legacy_digests"][first] == hashlib.sha256(b"needle").hexdigest()
    (md / first).unlink()
    result = docrag(["search", "needle"], config, env)
    assert result.returncode == 0 and second in result.stdout and "Missing Markdown" in result.stdout
    meta["legacy_digests"][first] = "0" * 64
    meta_path.write_text(json.dumps(meta))
    assert "stale" in docrag(["search", "needle"], config, env).stderr


@pytest.mark.parametrize("damage", ["header", "row", "absent", "conflict", "both-absent"])
def test_incomplete_manifest_never_revives_superseded_version(tmp_path, env, damage):
    md = tmp_path / "md"
    for version, data in [("1", b"92 V"), ("2", b"12 V")]:
        assert put(tmp_path, env, "manual.md", data, vendor="acme", tool="widget", version=version).code == 0
    folder = md / W / "v1"
    manifest = folder / "manifest.tsv"
    if damage == "row":
        assert put(tmp_path, env, "other.md", b"healthy", vendor="acme", tool="widget").code == 0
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
def test_manifest_validation_parity(tmp_path, env, golden, fault):
    """Reader and writer refuse the same invalid manifest rows: the writer's answer is docrag 0.4's."""
    md = tmp_path / "md"
    assert put(tmp_path, env, "x.md", b"needle", vendor="acme", tool="widget").code == 0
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

    def writer(run):
        (tmp_path / "y.md").write_bytes(b"other")
        r = run(["add", str(tmp_path / "y.md"), *roots(tmp_path), "--vendor", "acme", "--tool", "widget",
                 "--version", "1", "--no-index"], tmp_path, env)
        return {"code": r.returncode, "errors": [l for l in r.stderr.splitlines() if "error:" in l]}

    from conftest import py_ingest
    answer = golden.check(writer(ingest), lambda: writer(py_ingest))
    assert answer["code"] == 1 and "manifest.tsv" in "".join(answer["errors"])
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
    md = tmp_path / "md"
    first = put(tmp_path, env, "doc/A.md", b"first", vendor="acme", tool="widget")
    for compress in (True, False):
        r = put(tmp_path, env, "doc/a.md", b"second", vendor="acme", tool="widget", compress=compress)
        assert r.code == 1 and "case" in r.stderr, r.stderr
    assert "first" in docrag(["read", first["path"]], write_cfg(tmp_path, md=md), env).stdout
    assert len(_b_rows(md)) == 1


def test_search_rejects_conflicting_latest_claims(corpus, env):
    md = corpus / "store/md"
    assert ingest(["index"], write_cfg(corpus, md=md), env).returncode == 0
    path = md / W / "v1.0/manifest.tsv"
    path.write_bytes(path.read_bytes().replace(b"\tfalse\t", b"\ttrue\t"))
    for paths in ([], [W + "/v2.0"], [W + "/v2.0/ds.md"]):
        result = docrag(["search", "Vcc", *paths], cfg(corpus, search=True), env)
        assert "conflicting latest" in result.stderr and not result.stdout


def test_only_legacy_stores_infer_lone_latest(tmp_path, env):
    md = tmp_path / "md"
    legacy = md / W / "v1/note.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    config = write_cfg(tmp_path, md=md)
    assert "(latest)" in docrag(["grep", "legacy"], config, env).stdout
    assert put(tmp_path, env, "doc.md", b"healthy", vendor="v", tool="t").code == 0
    result = docrag(["grep", "legacy"], config, env)
    assert "Incomplete manifest" in result.stdout and "(latest)" not in result.stdout


class _BGraph:
    """Microsoft Graph and its sign-in service on 127.0.0.1, sharing one file without history."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.item = {"id": "first", "name": "manual.md", "parentReference": {"driveId": "drive"}}
        graph = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body, kind="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith("/devicecode"):
                    return self.reply({"device_code": "device", "message": "sign in", "interval": 0})
                self.reply({"refresh_token": "refresh", "access_token": "fake"})

            def do_GET(self):
                if self.path.split("?")[0].endswith("/content"):
                    return self.reply(b"original", "application/octet-stream")
                if self.path.split("?")[0].endswith("/versions"):
                    return self.reply({"value": []})
                self.reply(graph.item)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def env(self, env):
        return dict(env, DOCRAG_GRAPH_URL=self.base + "/graph", DOCRAG_LOGIN_URL=self.base + "/login")


def test_graph_identity_is_store_scoped_and_private(tmp_path, env):
    graph = _BGraph()
    md = tmp_path / "md"
    try:
        def pull(folder):
            config = write_cfg(tmp_path / folder, md=md)
            return ingest(["sharepoint", "https://sp/file", "--tenant-id", "t", "--client-id", "c", "--vendor", "acme",
                           "--tool", "widget", "--no-backfill", "--no-index"], config, graph.env(env))

        first = pull("one")
        assert first.returncode == 0, first.stderr
        ingested = json.loads(first.stdout)["ingested"]
        assert len(ingested) == 1
        owners = md / ".sharepoint_items.json"
        assert json.loads(owners.read_bytes()) == {"docs\tacme\twidget\tmanual.md": ["drive", "first"]}
        assert owners.name not in docrag(["ls"], write_cfg(tmp_path, md=md), env).stdout
        version = ingested[0]["version"]
        (md / ingested[0]["path"]).unlink()
        local = put(tmp_path, env, "manual.md", b"original", vendor="acme", tool="widget", version=version)
        assert local["status"] == "ingested"
        for name in ("manual.md", "MANUAL.md"):
            r = put(tmp_path, env, name, b"unrelated", vendor="acme", tool="widget", version="other")
            assert r.code == 1 and "SharePoint" in r.stderr, r.stderr
        graph.item = {"id": "second", "name": "MANUAL.md", "parentReference": {"driveId": "drive"}}
        report = pull("two")
        report = json.loads(report.stdout)
        assert report["errors"] and not report["already_ingested"]
        assert len(_b_rows(md)) == 1
    finally:
        graph.server.shutdown()
        graph.server.server_close()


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
    """manual.html converts for v1 while manual.md is added as v2: its Markdown name is checked again at
    publication and becomes manual.html.md, so the two documents keep apart."""
    started, resume = _b_waiting_docmill(tmp_path, env)
    md = tmp_path / "md"
    pending = _b_in_background(lambda: put(tmp_path, env, "manual.html", b"needle HTML\nfigure\n", vendor="acme",
                                           tool="widget", version="1"))
    try:
        _b_wait_for(started)
        text = put(tmp_path, env, "manual.md", b"needle text", vendor="acme", tool="widget", version="2")
        assert text.code == 0, text.stderr
    finally:
        resume.write_text("1")
    result = pending()
    assert result.code == 0, result.stderr
    assert result["path"].endswith("/manual.html.md.zst")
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
    md = tmp_path / "md"
    config = write_cfg(tmp_path, md=md)

    def publish(version, name, body):
        r = put(tmp_path, env, name, body, vendor="acme", tool="widget", version=version, compress=version != "2")
        return r["path"], r["raw_path"]

    first, _ = publish("1", "Sub/Straße.md", b"needle obsolete")
    second, raw = publish("2", "sub/STRASSE.md", b"needle current")
    assert second == f"{W}/v2/Sub/Straße.md"
    assert raw.endswith("/sub/STRASSE.md")  # the source keeps its own name
    rows = _b_rows(md)
    assert [p for p, m in rows.items() if m["is_latest"] == "true"] == [second]
    result = docrag(["grep", "needle"], config, env)
    assert "current" in result.stdout and "obsolete" not in result.stdout
    assert len(json.loads(docrag(["stat", first], config, env).stdout)[0]["versions"]) == 2

    # Recreate the two spellings and latest claims left by an older writer.
    renamed = first.replace("Straße", "STRASSE")
    (md / first).rename(md / renamed)
    manifest = md / W / "v1/manifest.tsv"
    header, line = manifest.read_text(encoding="utf-8").splitlines()
    fields = line.split("\t")
    fields[0], fields[7] = renamed, "true"
    manifest.write_text(header + "\n" + "\t".join(fields) + "\n", encoding="utf-8", newline="\n")
    check = docrag(["find", "."], config, env)
    assert "conflicting latest versions" in check.stdout
    assert renamed in check.stdout and second in check.stdout
    third, _ = publish("3", "sub/strasse.md", b"needle repaired")
    assert [p for p, m in _b_rows(md).items() if m["is_latest"] == "true"] == [third]
    assert "conflicting latest" not in docrag(["find", "."], config, env).stdout


def test_batch_manifest_work_and_replay(tmp_path, env, monkeypatch, golden):
    """A batch interrupted after it wrote its manifest (docrag 0.4 stopped there) is finished by clean-stages: every
    row is published and v3 is the latest. How often a batch reads and writes manifests is
    test_writer_cli_rust.py::test_an_add_publishes_in_groups_as_python_does."""
    md = tmp_path / "md"
    count = 3

    def make():
        from docrag_ingest import cli, store
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
        src = tmp_path / "input"
        src.mkdir()
        for n in range(count):
            (src / f"{n}.txt").write_bytes(b"x")
        args = ["add", "input", "--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "a", "--tool", "b",
                "--version"]
        for version in ("1", "2"):
            assert cli.run(args + [version]) == 0
        write = store.write_manifest

        def interrupt(folder, rows):
            write(folder, rows)
            raise OSError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(store, "write_manifest", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                cli.run(args + ["3"])

    recorded_state(golden, tmp_path, make)
    assert (md / ".pending.json").exists()
    r = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 0, r.stderr
    rows = _b_rows(md)
    assert len(rows) == 3 * count
    assert [m["version"] for m in rows.values() if m["is_latest"] == "true"] == ["v3"] * count
    assert not (md / ".pending.json").exists()


def test_batch_rechecks_case_ownership_after_concurrent_add(tmp_path, env):
    """While a batch converts, another add stores Manual.md as v1: the batch's manual.md (v2) takes that spelling
    at publication."""
    started, resume = _b_waiting_docmill(tmp_path, env)
    md = tmp_path / "md"
    (tmp_path / "manual.md").write_bytes(b"new")
    (tmp_path / "other.html").write_bytes(b"other")
    batch = _b_in_background(lambda: ingest(["add", "manual.md", "other.html", *roots(tmp_path), "--vendor", "a",
                                             "--tool", "b", "--version", "2", "--no-index"], tmp_path, env))
    try:
        _b_wait_for(started)
        old = put(tmp_path, env, "Manual.md", b"old", vendor="a", tool="b", version="1")
        assert old.code == 0, old.stderr
    finally:
        resume.write_text("1")
    r = batch()
    assert r.returncode == 0, r.stderr
    results = json.loads(r.stdout)["results"]
    assert len(results) == 2 and any(x["path"].endswith("/Manual.md.zst") and "/v2/" in x["path"] for x in results)
    rows = _b_rows(md)
    assert len(rows) == 3 and rows["docs/a/b/v1/Manual.md.zst"]["is_latest"] == "false"
    assert not list(tmp_path.rglob(".ingest-stage.*")) and not list(tmp_path.rglob(".stage-*"))


def test_batch_replace_archives_and_retires_each_original(tmp_path, env):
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
    rows = _b_rows(tmp_path / "md")
    assert len(rows) == 2
    for row in rows.values():
        assert (tmp_path / row["raw_path"]).read_bytes() == (tmp_path / "md" / row["md_path"]).read_bytes() == b"new"


def test_point_reads_and_filters_leave_unrelated_manifests_unopened(corpus, env):
    md = corpus / "store/md"
    config = write_cfg(corpus, md=md, search=True)
    assert ingest(["index"], config, env).returncode == 0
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


def test_plain_alias_and_streamed_index(tmp_path, env):
    """A plain document answers to its .zst name too; an image request for a document is refused. How the indexer
    batches embeddings is its own business (docrag 0.4 kept batches to 256 chunks)."""
    md = tmp_path / "md"
    source = b"# Heading\nneedle\n" * 600
    path = put(tmp_path, env, "x.md", source, vendor="v", tool="t", compress=False)["path"]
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
    assert ingest(["index"], config, env).returncode == 0
    chunks = (md / "docs/v/t/v1/.docrag-index/chunks.tsv").read_text().splitlines()[1:]
    assert len(chunks) == 600
    assert path in docrag(["search", "needle", "/docs"], config, env).stdout


def test_batch_journal_and_manifest_written_incrementally(tmp_path, env):
    """Ten files in one add publish ten rows. That the journal and manifests are streamed, not built in memory, is
    rust/src/writer/journal.rs::journals_are_written_as_python_writes_them."""
    files = [tmp_path / f"{i}.md" for i in range(10)]
    for path in files:
        path.write_bytes(b"example")
    write_cfg(tmp_path, md=tmp_path / "md")
    r = ingest(["--config", str(tmp_path / "docrag.toml"), "add", *map(str, files), "--vendor", "v", "--tool", "t",
                "--version", "1"], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert len(_b_rows(tmp_path / "md")) == len(files)
    assert not (tmp_path / "md/.pending.json").exists()


def test_category_contract(tmp_path, env, golden):
    src = tmp_path / "design.md"
    src.write_text("needle")
    conf = write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    custom = "-board notes-α"
    message = "Configured categories: docs, src, internal, feedback."
    args = [f"--category={custom}", "--vendor", "v", "--tool", "t"]
    for command in (["add", str(src), "--version", "1"], ["onedrive", "."],
                    ["sharepoint", "fake", "--tenant-id", "x", "--client-id", "y"]):
        r = ingest(command + args, conf, env)
        assert r.returncode and message in r.stderr
    assert message in docrag(["ingest", str(src), "--version", "1", *args], conf, env).stderr
    categories = [custom, "internal", "feedback"]
    write_cfg(conf, md=tmp_path / "md", extra=f"categories={json.dumps(categories)}", allow_upload=True)
    for run, command in ((docrag, "ingest"), (ingest, "add")):
        failed = run([command, str(src), "--version", "1", "--vendor", "v", "--tool", "t"], conf, env)
        assert failed.returncode == 1 and "--category" in failed.stderr and "docs" in failed.stderr
    for category, priority in zip(categories, (1, 2, 3)):
        r = docrag(["ingest", str(src), f"--category={category}", "--version", "1", "--vendor", "v", "--tool", "t"],
                   conf, env)
        assert r.returncode == 0, r.stderr
        row, = _b_rows(tmp_path / "md" / category).values()
        assert row["priority"] == f"{priority}.0"
    write_cfg(conf, md=tmp_path / "md", extra='categories=["docs"]')
    assert custom in docrag(["sources"], conf, env).stdout
    hits = docrag(["grep", "-l", "needle"], conf, env).stdout.splitlines()[1:]
    assert [line.split("] ")[1].split("/")[0] for line in hits] == categories[::-1]
    path = f"{custom}/v/t/v1/design.md"
    assert "needle" in docrag(["read", "--", path], conf, env).stdout
    assert json.loads(docrag(["stat", "--", path], conf, env).stdout)[0]["category"] == custom
    manifest = tmp_path / "md" / custom / "v/t/v1/manifest.tsv"
    manifest.write_bytes(manifest.read_bytes().replace(b"\t1.0\t", b"\t3.0\t"))
    # The writer refuses the row with the wrong priority too, as docrag 0.4 did.
    write_cfg(conf, md=tmp_path / "md", extra=f"categories={json.dumps(categories)}")
    (tmp_path / "other.md").write_text("other")

    def writer(run):
        r = run(["add", str(tmp_path / "other.md"), f"--category={custom}", "--vendor", "v", "--tool", "t",
                 "--version", "1", "--no-index"], conf, env)
        return {"code": r.returncode, "errors": [l for l in r.stderr.splitlines() if "error:" in l]}

    from conftest import py_ingest
    assert golden.check(writer(ingest), lambda: writer(py_ingest))["code"] == 1
    assert "priority" in docrag(["grep", "needle", f"/{custom}"], conf, env).stderr


@pytest.mark.parametrize("bad", ["", "a/b", "a\\b", ".hidden", "Nul.txt", "x.", " x", "a:", "a b"])
def test_invalid_category_config(tmp_path, env, bad):
    config = write_cfg(tmp_path, md=tmp_path / "md", extra=f"categories={json.dumps([bad])}")
    for result in (docrag(["sources"], config, env), ingest(["index"], config, env)):
        assert result.returncode and "single-component" in result.stderr


def test_generated_name_limits_before_journal(tmp_path, env):
    """Names too long for the filesystem are refused before anything is journalled or converted (docmill here is a
    missing program, so a conversion would fail differently). The check itself is
    rust/src/writer/fs.rs::names_over_the_filesystem_limit_are_refused."""
    md = tmp_path / "md"
    env["DOCRAG_DOCMILL"] = str(tmp_path / "no-docmill")
    for name, version, compress in (("a" * 250 + ".md", "1", True), ("a" * 249 + ".pdf", "1", False),
                                    ("x.md", "v" + "2" * 242, False)):
        r = put(tmp_path, env, name, b"long", vendor="v", tool="t", version=version, compress=compress)
        assert r.code == 1 and "Shorten" in r.stderr, r.stderr
        assert not (md / ".pending.json").exists()
    row = put(tmp_path, env, "x.md", b"healthy", vendor="v", tool="t")
    assert not (md / ".pending.json").exists()
    assert "healthy" in docrag(["read", row["path"]], write_cfg(tmp_path, md=md), env).stdout


def test_clean_empty_version_trees_only_when_idle(tmp_path, env):
    """clean-stages removes empty version trees, but not while another writer holds the store's lock."""
    md, raw = tmp_path / "md", tmp_path / "raw"
    row = put(tmp_path, env, "keep.md", b"keep")
    empty = [md / "docs/a/b/v2", raw / "docs/a/b/v2-0123456789ab"]
    for folder in empty:
        (folder / "nested").mkdir(parents=True)
    held = (md / ".ingest.lock").open("a+b")
    try:
        held.seek(0)  # byte 0, where docrag 0.4 and docrag lock on Windows (append mode starts at the end)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
        assert busy.returncode == 1 and "Busy lock" in busy.stderr, busy.stderr
        assert all(folder.exists() for folder in empty)
    finally:
        held.close()
    r = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert all(not folder.exists() for folder in empty)
    assert (md / row["path"]).is_file() and (tmp_path / row["raw_path"]).read_bytes() == b"keep"


def test_search_drops_page_only_ranges_and_rebuilds_old_index(tmp_path, env):
    """Chunks of nothing but page markers are not indexed, and an index of an older format is rebuilt. The chunk
    ranges themselves are rust/src/search.rs::chunks_match_search_py."""
    md = tmp_path / "md"
    content = b"<!-- page: 1 -->\n  \n<!-- page: 2 -->\n# Answer\ntext\n"
    row = put(tmp_path, env, "doc.md", content)
    config = write_cfg(tmp_path, md=md, search=True)
    assert ingest(["index"], config, env).returncode == 0
    idx = (md / row["path"]).parent / ".docrag-index"
    assert (idx / "chunks.tsv").read_text().splitlines()[1:] == [row["path"] + "\t4\t5"]
    meta = idx / "meta.json"
    old = json.loads(meta.read_bytes())
    assert old.pop("format") == 2
    meta.write_text(json.dumps(old))
    stale = docrag(["search", "Answer"], config, env)
    assert stale.returncode and "index" in stale.stderr
    rebuilt = ingest(["index"], config, env)
    assert rebuilt.returncode == 0 and json.loads(rebuilt.stdout)["indexed"], rebuilt.stderr
    assert ":4-5" in docrag(["search", "Answer"], config, env).stdout


def test_replay_skips_impossible_compressed_name(tmp_path, env, monkeypatch, golden):
    """A journal (left by docrag 0.4 stopped before its replay) whose name is too long for the filesystem is dropped
    by clean-stages with a warning; the store stays writable."""
    md = tmp_path / "md"

    def make():
        from docrag_ingest import store
        recover = store.recover

        def interrupt(*args, **kw):
            if kw.get("archive_verified"):
                raise OSError("interrupted")
            return recover(*args, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(store, "recover", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, tmp_path / "raw", "x.md", b"body", store.IngestOpts("docs", "a", "b", "1"))

    recorded_state(golden, tmp_path, make)
    pending = md / ".pending.json"
    plan = json.loads(pending.read_bytes())
    plan["row"]["md_path"] = "docs/a/b/v1/" + "x" * 250 + ".md.zst"
    pending.write_text(json.dumps(plan))
    r = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert "Shorten" in r.stderr, r.stderr
    assert not pending.exists()
    assert put(tmp_path, env, "ok.md", b"healthy").code == 0
    assert list(_b_rows(md)) == ["docs/a/b/v1/ok.md.zst"]


def test_failed_batch_rename_does_not_discard_siblings(tmp_path, env, monkeypatch, golden):
    """A journalled batch (docrag 0.4 stopped before replaying it) whose second document cannot be renamed into place
    (a folder now has its name): replay drops that plan only, publishes its siblings and clears the journal."""
    md = tmp_path / "md"

    def make():
        from docrag_ingest import store
        opts = store.IngestOpts("docs", "v", "t", "1")
        names = ["a.md", "b.md", "c.md"]
        batch = store.PublicationBatch(md, tmp_path / "raw", opts, names)
        for name in names:
            opts.batch = batch
            opts.markdown_name = batch.names[name]
            store.ingest_file(md, tmp_path / "raw", name, b"content", opts)
        recover = store.recover

        def interrupt(*args, **kw):
            if kw.get("archive_verified"):
                raise OSError("interrupted")
            return recover(*args, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(store, "recover", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                batch.finish()

    recorded_state(golden, tmp_path, make)
    assert len(json.loads((md / ".pending.json").read_bytes())) == 3
    (md / "docs/v/t/v1/b.md.zst/blocker").mkdir(parents=True)
    r = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert "b.md.zst" in r.stderr, r.stderr
    assert not (md / ".pending.json").exists()
    assert {Path(path).name for path in _b_rows(md)} == {"a.md.zst", "c.md.zst"}


POSIX_USER = pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                                reason="needs POSIX permissions, non-root")


def _c1_rows(md: Path) -> dict[str, dict]:
    """Every manifest row of the store, by md_path."""
    out = {}
    for manifest in md.rglob("manifest.tsv"):
        header, *lines = manifest.read_text(encoding="utf-8").split("\n")
        keys = header.split("\t")
        for line in filter(None, lines):
            row = dict(zip(keys, line.split("\t")))
            out[row["md_path"]] = row
    return out


def _c1_clean(tmp_path: Path, env: dict):
    """`docrag clean-stages` on the store under tmp_path."""
    return docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)


def _c1_outcome(r, root: Path) -> dict:
    """What a replay left: exit code, whether the journal remains, and the manifest rows."""
    return {"code": r.returncode, "pending": (root / "md/.pending.json").exists(),
            "rows": {k: v["raw_sha256"] for k, v in sorted(_c1_rows(root / "md").items())}}


def _c1_replay(golden, tmp_path: Path, env: dict, fault=None):
    """`docrag clean-stages`, which must end as docrag-ingest's did on a copy of the same store. `fault(root)` is
    applied to both stores after the copy, and undone by `fault(root, undo=True)` after the replays."""
    copy = tmp_path / f"py{len(golden.values)}"
    if golden.recording:
        for name in ("md", "raw", "archive"):
            if (tmp_path / name).exists():
                shutil.copytree(tmp_path / name, copy / name, symlinks=True)
    stores = [tmp_path, copy] if golden.recording else [tmp_path]
    for root in stores * bool(fault):
        fault(root)
    r = _c1_clean(tmp_path, env)
    py = py_ingest(["clean-stages", *roots(copy)], copy, env) if golden.recording else None
    for root in stores * bool(fault):
        fault(root, undo=True)
    golden.check(_c1_outcome(r, tmp_path), lambda: _c1_outcome(py, copy))
    return r


@contextlib.contextmanager
def _c1_hold_lock(path: Path):
    """Hold the writer's OS lock on `path`, as another writer would."""
    with open(path, "a+b") as file:
        file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _c1_crash(store, patch, name):
    """Make the 0.4 Python writer stop at `store.<name>` (after its journal is written)."""
    def crash(*args, **kwargs):
        raise OSError("interrupted")
    patch.setattr(store, name, crash)


def _c1_figure(store, color, text="![fig](<x_assets/fig_001.png>) body"):
    """A 0.4 converter that writes one figure into the stage."""
    def convert(stage, name):
        assets = stage / (store.assets_stem(name) + "_assets")
        assets.mkdir()
        (assets / "fig_001.png").write_bytes(png_bytes(color))
        return text.format(color=color), "test"
    return convert


@pytest.mark.parametrize("kind", [
    "folder",
    "batch",
    "tar.gz"])
def test_non_utf8_names_leave_store_writable(tmp_path, env, kind):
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


def test_recovery_skips_legacy_non_utf8_plan(tmp_path, env, monkeypatch, golden):
    """An old writer journalled a name from undecodable bytes (a lone surrogate in the JSON). Replay skips that
    plan with a warning, publishes the rest and clears the journal."""
    def make():
        from docrag_ingest import store
        recover = store.recover

        def interrupt(*args, **kw):
            if kw.get("archive_verified"):
                raise OSError("interrupted")
            return recover(*args, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(store, "recover", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(tmp_path / "md", tmp_path / "raw", "good.md", b"body",
                                  store.IngestOpts("docs", "a", "b", "1"))

    recorded_state(golden, tmp_path, make)
    pending = tmp_path / "md/.pending.json"
    good = json.loads(pending.read_bytes())
    bad = json.loads(pending.read_bytes())
    bad["row"]["md_path"] = "docs/a/b/v1/bad\udcff.md.zst"
    pending.write_text(json.dumps([bad, good]))
    r = _c1_clean(tmp_path, env)
    assert "invalid UTF-8" in r.stderr and not pending.exists(), r.stderr
    assert put(tmp_path, env, "next.md", b"more").code == 0
    assert len(_c1_rows(tmp_path / "md")) == 2
    assert "body" in docrag(["grep", "body"], write_cfg(tmp_path, md=tmp_path / "md"), env).stdout


def test_clean_stages_prunes_empty_ancestors_only(tmp_path, env):
    md, raw = tmp_path / "md", tmp_path / "raw"
    assert put(tmp_path, env, "ok.md", b"body", vendor="v", tool="t").code == 0
    for root in (md, raw):
        (root / "docs/a/b").mkdir(parents=True)
        (root / "internal/a/b").mkdir(parents=True)
    with _c1_hold_lock(md / ".ingest.lock"):
        busy = _c1_clean(tmp_path, env)
    assert busy.returncode == 1 and "Busy" in busy.stderr, busy.stderr
    assert (md / "docs/a/b").exists()
    assert _c1_clean(tmp_path, env).returncode == 0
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
def test_full_source_path_and_legacy_checksum_recovery(tmp_path, env, monkeypatch, golden):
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
    pending = md / ".pending.json"
    refused = docrag(["add", str(folder), *roots(tmp_path), "--vendor", "v", "--tool", "t", "--version", "1",
                      "--no-compress", "--no-index"], tmp_path, env)
    assert refused.returncode == 1 and "Shorten" in refused.stderr, refused.stderr
    assert not pending.exists() and not list(raw.rglob("x.md"))
    healthy = put(tmp_path, env, "healthy.md", b"healthy", vendor="v", tool="t", compress=False)["path"]
    # Reproduce an older writer dying after .doc was installed but before
    # its much longer checksum sibling could be created.
    target = md / "docs/v/t/v1" / rel
    assert len(os.fsencode(target)) < 4096 <= len(os.fsencode(target.parent)) + 79

    def make():
        from docrag_ingest import store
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
                store.ingest_file(md, raw, "next.md", b"long", store.IngestOpts("docs", "v", "t", "1", compress=False))

    recorded_state(golden, tmp_path, make)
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
        assert "needs recovery" in docrag([cmd, "docs/v/t/v1/next.md"], config, env).stderr
    warning = _c1_clean(tmp_path, env).stderr
    # The other plan publishes. The overlong one stays journalled: a path limit can differ between hosts, so it
    # doesn't prove the plan never published (fail closed; the operator restores from backup).
    assert "x.md" in warning and "remains journalled" in warning and pending.exists(), warning
    assert "next.md" in docrag(["read", good["row"]["md_path"]], config, env).stdout
    another = put(tmp_path, env, "another.md", b"ok", vendor="v", tool="t", compress=False)
    assert another.code == 1 and "journalled" in another.stderr, another.stderr


def _c1_batch_crash(tmp_path, monkeypatch):
    """The 0.4 Python writer journals a batch of bad.md and good.md, then stops before applying either plan."""
    from docrag_ingest import store

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    names = ["bad.md", "good.md"]
    batch = store.PublicationBatch(md, raw, opts, names)
    for name in names:
        opts.batch, opts.markdown_name = batch, batch.names[name]
        store.ingest_file(md, raw, name, b"contents", opts)
    with monkeypatch.context() as patch:
        _c1_crash(store, patch, "_apply_plan")
        with pytest.raises(OSError, match="interrupted"):
            batch.finish()


# Python's test also injected EILSEQ and EINVAL: no file system here produces those on a rename, and recover.rs
# treats them as it treats ENAMETOOLONG (`permanent`).
@pytest.mark.parametrize("fault", ["ENAMETOOLONG", "occupied"])
def test_replay_skips_only_deterministic_failure(tmp_path, env, monkeypatch, golden, fault):
    """A plan whose name the file system can never take is dropped with a warning. A plan whose document cannot
    be renamed in (a folder in its place) is rolled back: its stage still holds the unrenamed document, so nothing
    of it is in place. The other plan publishes either way. (A plan whose source may be missing stays journalled:
    test_recovery_keeps_previous_original_on_missing_source.)"""
    recorded_state(golden, tmp_path, lambda: _c1_batch_crash(tmp_path, monkeypatch))
    md = tmp_path / "md"
    pending = md / ".pending.json"
    plans = json.loads(pending.read_bytes())
    assert [Path(p["row"]["md_path"]).name for p in plans] == ["bad.md.zst", "good.md.zst"]
    if fault == "ENAMETOOLONG":
        plans[0]["row"]["md_path"] = "docs/v/t/v1/" + "n" * 300 + ".md.zst"
        pending.write_text(json.dumps(plans))
        warning = _c1_clean(tmp_path, env).stderr
        assert "n" * 300 in warning and "ingest" in warning and not pending.exists(), warning
        assert list(_c1_rows(md)) == ["docs/v/t/v1/good.md.zst"]
        return
    (md / "docs/v/t/v1/bad.md.zst/occupied").mkdir(parents=True)
    r = _c1_replay(golden, tmp_path, env)
    assert r.returncode == 1 and "Cannot publish docs/v/t/v1/bad.md.zst" in r.stderr, r.stderr
    assert not pending.exists() and list(_c1_rows(md)) == ["docs/v/t/v1/good.md.zst"]
    assert not list(md.rglob(".ingest-stage.*"))
    cfg_dir = write_cfg(tmp_path, md=md)
    assert "contents" in docrag(["read", "docs/v/t/v1/good.md.zst"], cfg_dir, env).stdout


@pytest.mark.parametrize("lost", ["raw", "stage", "document"])
def test_recovery_keeps_previous_original_on_missing_source(tmp_path, env, monkeypatch, golden, lost):
    """A replacement journalled but not applied: a lost new original or staged document keeps it journalled; a
    lost stage proves nothing was published, so it is rolled back. The previous original stays either way. (A
    manifest that cannot be written is test_recovery_holds_the_transaction_until_every_write_succeeds[sibling].)"""
    old = hashlib.sha256(b"original").hexdigest()

    def make():
        from docrag_ingest import store
        opts = store.IngestOpts("docs", "v", "t", "1", replace=True)
        store.ingest_file(tmp_path / "md", tmp_path / "raw", "doc.md", b"original", opts)
        with monkeypatch.context() as patch:
            _c1_crash(store, patch, "_apply_plan")
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(tmp_path / "md", tmp_path / "raw", "doc.md", b"changed", opts)

    recorded_state(golden, tmp_path, make)
    md = tmp_path / "md"
    pending = md / ".pending.json"
    plan = json.loads(pending.read_bytes())
    stage = md / plan["stage"]
    if lost == "raw":
        original = tmp_path / plan["row"]["raw_path"]
        original.chmod(0o600)
        original.unlink()
    elif lost == "stage":
        shutil.rmtree(stage)
    else:
        (stage / ".doc").unlink()
    warning = _c1_clean(tmp_path, env).stderr
    assert "doc.md" in warning, warning
    if lost in ("raw", "document"):
        assert "journalled" in warning and pending.exists() and stage.is_dir()
    else:
        assert "warning" in warning.lower() and "Rolled back" in warning and not pending.exists()
    row = _c1_rows(md)["docs/v/t/v1/doc.md.zst"]
    assert row["raw_sha256"] == old
    assert (tmp_path / row["raw_path"]).read_bytes() == b"original"


@POSIX_USER
@pytest.mark.parametrize("fault", ["checksum", "sibling", "plainswap", "manifestread", "stagelost"])
def test_recovery_holds_the_transaction_until_every_write_succeeds(tmp_path, env, monkeypatch, golden, fault):
    """A failed write after a document is renamed into place (its plain checksum, here a folder in its place), or
    on another version's manifest (clearing its latest flag, here a read-only folder), keeps the whole
    publication journalled: readers refuse it, and once the fault is gone a replay publishes document, figures
    and manifests together (council 18 and 19)."""
    version = "2" if fault == "sibling" else "1"

    def make():
        from docrag_ingest import store
        opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=fault == "plainswap")
        store.ingest_file(tmp_path / "md", tmp_path / "raw", "x.pdf", b"one", opts, _c1_figure(store, 0))
        opts.compress, opts.version = False, version
        with monkeypatch.context() as patch:
            _c1_crash(store, patch, "_apply_plan")
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(tmp_path / "md", tmp_path / "raw", "x.pdf", b"two", opts, _c1_figure(store, 1))

    recorded_state(golden, tmp_path, make)
    md = tmp_path / "md"
    pending = md / ".pending.json"
    assert pending.exists()
    path = f"docs/v/t/v{version}/x.md"
    v1 = md / "docs/v/t/v1"
    if fault == "sibling":
        v1.chmod(0o555)
    else:
        obstacle = md / f"docs/v/t/v1/.plain-{hashlib.sha256(path.encode()).hexdigest()}.sha256"
        if obstacle.exists():
            obstacle.chmod(0o644)
            obstacle.unlink()
        (obstacle / "occupied").mkdir(parents=True)
    r = _c1_replay(golden, tmp_path, env)
    assert r.returncode == 1 and pending.exists(), r.stderr
    work = write_cfg(tmp_path, md=md)
    refused = docrag(["read", path], work, env)
    assert refused.returncode and "needs recovery" in refused.stderr
    if fault == "sibling":
        for folder in (v1, *tmp_path.glob("py*/md/docs/v/t/v1")):
            folder.chmod(0o755)
    else:
        shutil.rmtree(obstacle)
    if fault == "manifestread":  # a replay that can't read the manifest can't show the replacement was undone
        def unreadable(root, undo=False):
            (root / "md/docs/v/t/v1/manifest.tsv").chmod(0o644 if undo else 0)
        r = _c1_replay(golden, tmp_path, env, unreadable)
        assert r.returncode == 1 and pending.exists(), r.stderr
    if fault == "stagelost":  # the replacement is in place and its stage is gone: nothing proves a rollback
        shutil.rmtree(md / json.loads(pending.read_bytes())["stage"])
        r = _c1_replay(golden, tmp_path, env)
        assert r.returncode == 1 and "remains journalled" in r.stderr and pending.exists(), r.stderr
        assert docrag(["read", path], work, env).returncode
        return
    assert _c1_replay(golden, tmp_path, env).returncode == 0
    assert not pending.exists()
    rows = _c1_rows(md)
    assert rows[path]["raw_sha256"] == hashlib.sha256(b"two").hexdigest()
    assert [p for p, row in rows.items() if row["is_latest"] == "true"] == [path]
    assert (md / f"docs/v/t/v{version}/x_assets/fig_001.png").read_bytes() == png_bytes(1)
    assert "body" in docrag(["read", path], work, env).stdout


# Python's test also had "doublefault" (the document's rename fails, then so does restoring the old figures) and
# "spurious" (a share misreports the old figures as missing once): both injected into Python's os calls, with no
# file system fault that produces them in that order.
@POSIX_USER
@pytest.mark.parametrize("fault", ["moved-stagelost", "moved-manifestread", "v2-after-v1", "v0-after-v1",
                                   "v2-after-v1-doclost"])
def test_recovery_never_drops_a_partly_published_plan(tmp_path, env, monkeypatch, golden, fault):
    """Recovery drops a plan only when nothing of it can be in place. Figures moved in before the document, or a
    publication interrupted between two manifest writes, stay journalled, with readers refusing, until a replay
    finishes or the operator restores the store (council 21)."""
    version = fault[1] if fault.startswith("v") else "1"

    def make():
        from docrag_ingest import store
        md, raw = tmp_path / "md", tmp_path / "raw"
        opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
        text = "![fig](<x_assets/fig_001.png>) body {color}"
        store.ingest_file(md, raw, "x.pdf", b"one", opts, _c1_figure(store, 0, text))
        opts.version = version
        with monkeypatch.context() as patch:
            if fault.startswith("v"):  # a new version, interrupted after the first of its two manifest writes
                manifest, written = store.write_manifest, []

                def second_fails(folder, *args, **kwargs):
                    if written:
                        raise OSError("interrupted")
                    written.append(folder)
                    return manifest(folder, *args, **kwargs)
                patch.setattr(store, "write_manifest", second_fails)
            else:
                _c1_crash(store, patch, "_apply_plan")
            with pytest.raises(OSError, match="interrupted"):
                store.ingest_file(md, raw, "x.pdf", b"two", opts, _c1_figure(store, 1, text))

    recorded_state(golden, tmp_path, make)
    md = tmp_path / "md"
    pending = md / ".pending.json"
    stage = md / json.loads(pending.read_bytes())["stage"]
    manifest = md / "docs/v/t/v1/manifest.tsv"
    if fault.startswith("v"):
        shutil.rmtree(stage)
        if fault.endswith("doclost"):  # the new document is gone too: its absence proves nothing about v1
            (md / f"docs/v/t/v{version}/x.md").unlink()
    else:  # a crash after the figures moved in, before the document's rename
        assets = md / "docs/v/t/v1/x_assets"
        os.replace(assets, stage / ".old-assets")
        os.replace(stage / "x_assets", assets)
        if fault == "moved-stagelost":
            shutil.rmtree(stage)
        else:
            manifest.chmod(0)
    r = _c1_clean(tmp_path, env)
    if manifest.exists():
        manifest.chmod(0o644)
    assert pending.exists() and "Rolled back" not in r.stderr, r.stderr
    work = write_cfg(tmp_path, md=md)
    for path in ("docs/v/t/v1/x.md", f"docs/v/t/v{version}/x.md"):
        refused = docrag(["read", path], work, env)
        assert refused.returncode and "needs recovery" in refused.stderr


def _c2_rows(folder: Path) -> dict[str, list[str]]:
    """The rows of a manifest.tsv by md_path (columns as docs/STORE_FORMAT.md lists them)."""
    lines = (folder / "manifest.tsv").read_text(encoding="utf-8").split("\n")[1:]
    return {r.split("\t")[0]: r.split("\t") for r in lines if r}


def _c2_latest_x(md: Path, *versions: str) -> list[str]:
    """The versions whose manifest calls x.md latest."""
    return [row[6] for v in versions for row in _c2_rows(md / f"docs/v/t/{v}").values()
            if row[7] == "true" and Path(row[0]).name == "x.md"]


def _c2_answer(r, root: Path) -> dict:
    """What a writer command answers: exit code, stdout and stderr, with the store's folder masked."""
    return {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr.replace(str(root), "STORE")}


def _c2_figure(color):
    """A docrag 0.4 converter that writes one figure in the given colour."""
    def convert(stage, name):
        from docrag_ingest import store

        assets = stage / (store.assets_stem(name) + "_assets")
        assets.mkdir()
        (assets / "fig_001.png").write_bytes(png_bytes(color))
        return f"![fig](<x_assets/fig_001.png>) body {color}", "test"
    return convert


def _c2_interrupt_apply(monkeypatch, run):
    """Run `run()` with docrag 0.4 stopped after journalling, before it applies the plan."""
    from docrag_ingest import store

    with monkeypatch.context() as patch:
        patch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
        with pytest.raises(OSError, match="interrupted"):
            run()


@pytest.mark.parametrize("recovery", ["clean-stages", "add"])
def test_recovery_survives_a_misreported_missing_file(tmp_path, env, golden, monkeypatch, recovery):
    """A publication docrag 0.4 journalled but did not apply (a replacement with new figures) is published whole by
    docrag's recovery: the new document and its new figures, with the other rows kept (council 23). That a share's
    false "not found" never decides anything is checked where docrag confirms absence (fs.rs
    a_missing_file_is_confirmed_by_its_listing)."""
    md = tmp_path / "md"

    def make():
        from docrag_ingest import store

        raw = tmp_path / "raw"
        opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
        store.ingest_file(md, raw, "x.pdf", b"one", opts, _c2_figure(0))
        store.ingest_file(md, raw, "other.md", b"other", opts)
        _c2_interrupt_apply(monkeypatch, lambda: store.ingest_file(md, raw, "x.pdf", b"two", opts, _c2_figure(1)))
    recorded_state(golden, tmp_path, make)
    pending = md / ".pending.json"
    stage = md / json.loads(pending.read_bytes())["stage"]
    assert stage.is_dir()
    if recovery == "clean-stages":
        r = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    else:
        r = put(tmp_path, env, "later.md", "later", vendor="v", tool="t", compress=False).run
    assert r.returncode == 0, r.stderr
    v1 = md / "docs/v/t/v1"
    assert not pending.exists() and not stage.exists()
    assert (v1 / "x_assets/fig_001.png").read_bytes() == png_bytes(1)
    assert (v1 / "x.md").read_text() == "![fig](<x_assets/fig_001.png>) body 1"
    assert "docs/v/t/v1/other.md" in _c2_rows(v1)


def _c2_lost_new_document(tmp_path: Path, monkeypatch) -> None:
    """docrag 0.4 adds y.md and stops after its manifest row is written; then its stage and file are lost."""
    from docrag_ingest import store

    md = tmp_path / "md"
    opts = store.IngestOpts("docs", "v", "t", "1", compress=False)
    store.ingest_file(md, tmp_path / "raw", "x.md", b"one", opts)
    manifest = store.write_manifest

    def written_then_interrupted(folder, *args, **kwargs):
        manifest(folder, *args, **kwargs)
        raise OSError("interrupted")
    with monkeypatch.context() as patch:
        patch.setattr(store, "write_manifest", written_then_interrupted)
        with pytest.raises(OSError, match="interrupted"):
            store.ingest_file(md, tmp_path / "raw", "y.md", b"new", opts)
    shutil.rmtree(md / json.loads((md / ".pending.json").read_bytes())["stage"])
    (md / "docs/v/t/v1/y.md").unlink()


def test_recovery_keeps_a_new_document_whose_manifest_was_written(tmp_path, env, golden, monkeypatch):
    """A new document without figures, interrupted after its manifest row was written, then its stage and its
    file lost: the absent file doesn't prove nothing was published, so the plan stays journalled (council 23)."""
    md = tmp_path / "md"

    recorded_state(golden, tmp_path, lambda: _c2_lost_new_document(tmp_path, monkeypatch))
    assert "y.md" in (md / "docs/v/t/v1/manifest.tsv").read_text()
    if golden.recording:  # docrag 0.4's answer, on a copy of the same store
        for name in ("md", "raw", "archive"):
            shutil.copytree(tmp_path / name, tmp_path / "py" / name, symlinks=True)
    r = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    golden.check(_c2_answer(r, tmp_path), lambda: _c2_answer(
        py_ingest(["clean-stages", *roots(tmp_path / "py")], tmp_path, env), tmp_path / "py"),
        normalize=_c2_on_the_copy)
    assert r.returncode == 1 and "y.md remains journalled" in r.stderr, r.stderr
    assert (md / ".pending.json").exists()


def _c2_on_the_copy(answer: dict) -> dict:
    """The OS error names the stage as Python's repr() prints it, which `STORE` does not mask on Windows (repr
    doubles its backslashes): docrag 0.4 ran on the copy in <tmp>/py, docrag on <tmp>."""
    return {**answer, "stderr": answer["stderr"].replace(r"<tmp>\\py\\", r"<tmp>\\")}


def test_lost_stage_error_names_the_stage_as_python_did(tmp_path, env, monkeypatch):
    """docrag 0.4 said which file was missing: "[Errno 2] No such file or directory: '<stage>'" ("[WinError 2] The
    system cannot find the file specified: ..." on Windows). The store is the one
    test_recovery_keeps_a_new_document_whose_manifest_was_written recorded."""
    if RECORD:
        _c2_lost_new_document(tmp_path, monkeypatch)
    else:
        goldens = json.loads((GOLDENS / f"{Path(__file__).stem}.json").read_text(encoding="utf-8"))
        restore(goldens["test_recovery_keeps_a_new_document_whose_manifest_was_written"][0], tmp_path)
    stage = tmp_path / "md" / json.loads((tmp_path / "md/.pending.json").read_bytes())["stage"]
    r = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 1 and "y.md remains journalled" in r.stderr, r.stderr
    error = "[WinError 2] The system cannot find the file specified" if os.name == "nt" else \
        "[Errno 2] No such file or directory"
    assert f"{error}: {str(stage)!r}" in r.stderr, r.stderr


@pytest.mark.parametrize("lie", ["batch-manifest", "latest-folder", "writer-journal"])
def test_writes_survive_a_misreported_missing_file(tmp_path, env, golden, monkeypatch, lie):
    """Council 24: a batch keeps every row of the manifest it adds to, and a publication interrupted between two
    manifests, or before it was applied, is finished with one latest version. (A false "not found" from a share
    is never taken as absence: fs.rs a_missing_file_is_confirmed_by_its_listing.)"""
    md = tmp_path / "md"
    v1 = md / "docs/v/t/v1"
    pending = md / ".pending.json"
    if lie == "batch-manifest":
        for name in ("a.md", "x.md"):
            assert put(tmp_path, env, name, name[0], vendor="v", tool="t", compress=False).code == 0
        src = tmp_path / "input"
        src.mkdir()
        (src / "c.md").write_text("c")
        (src / "d.md").write_text("d")  # more than one file: a batch
        r = docrag(["add", str(src), *roots(tmp_path), "--vendor", "v", "--tool", "t", "--version", "1", "--no-compress",
                    "--no-index"], tmp_path, env)
        assert r.returncode == 0, r.stderr
        assert {Path(p).name for p in _c2_rows(v1)} == {"a.md", "x.md", "c.md", "d.md"}
        return
    version = "0" if lie == "latest-folder" else "2"  # v0's manifest is written before v1's is updated

    def make():
        from docrag_ingest import store

        raw = tmp_path / "raw"
        opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
        store.ingest_file(md, raw, "a.md", b"a", opts)
        store.ingest_file(md, raw, "x.md", b"one", opts)
        opts.version = version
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
        else:
            _c2_interrupt_apply(monkeypatch, lambda: store.ingest_file(md, raw, "x.md", b"two", opts))
    recorded_state(golden, tmp_path, make)
    assert pending.exists()
    r = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert not pending.exists()
    assert _c2_latest_x(md, "v1", f"v{version}") == [f"v{version}"]


def test_a_dangling_symlink_in_a_tool_folder_is_ignored(tmp_path, env):
    """Council 25: confirming version folders must not turn a dangling link into an error for every add."""
    assert put(tmp_path, env, "a.md", "a", vendor="v", tool="t", compress=False).code == 0
    (tmp_path / "md/docs/v/t/v9").symlink_to(tmp_path / "gone")
    r = put(tmp_path, env, "b.md", "b", vendor="v", tool="t", compress=False)
    assert r.code == 0 and r["status"] == "ingested", r.stderr


def test_writer_never_acts_on_a_misreported_missing_file(tmp_path, env, golden, monkeypatch):
    """Council 26, the "history" case: a publication docrag 0.4 journalled but did not apply is finished before the
    next add reads the tool's history, so the replacement is the only x.pdf. The other cases inject a false "not
    found" into one lookup each; docrag confirms every absence with a listing (fs.rs
    a_missing_file_is_confirmed_by_its_listing) or stops."""
    md = tmp_path / "md"

    def make():
        from docrag_ingest import store

        raw = tmp_path / "raw"
        opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
        store.ingest_file(md, raw, "x.pdf", b"one", opts, _c2_figure(0))
        _c2_interrupt_apply(monkeypatch, lambda: store.ingest_file(md, raw, "x.pdf", b"two", opts, _c2_figure(1)))
    recorded_state(golden, tmp_path, make)
    assert (md / ".pending.json").exists()
    r = put(tmp_path, env, "y.md", "y", vendor="v", tool="t", version="2", compress=False)
    assert r.code == 0, r.stderr
    assert not (md / ".pending.json").exists()
    rows = _c2_rows(md / "docs/v/t/v1")
    assert rows["docs/v/t/v1/x.md"][2] == hashlib.sha256(b"two").hexdigest()
    assert (md / "docs/v/t/v1/x_assets/fig_001.png").read_bytes() == png_bytes(1)


def _d_add(work: Path, env: dict, *args) -> "subprocess.CompletedProcess":  # noqa: F821
    """`docrag add` with the configuration in `work` into docs/v/t (cli.main(["add", ...]) in docrag 0.4)."""
    return docrag(["add", "--config", str(work / "docrag.toml"), *map(str, args), "--category", "docs",
                   "--vendor", "v", "--tool", "t", "--no-index"], work, env)


def _d_rows(md: Path) -> dict[str, list[str]]:
    """Every manifest row under md: md_path -> its columns."""
    rows = {}
    for manifest in md.rglob("manifest.tsv"):
        for line in manifest.read_text(encoding="utf-8").split("\n")[1:]:
            if line:
                cols = line.split("\t")
                rows[cols[0]] = cols
    return rows


def _d_originals(raw: Path) -> list[str]:
    return sorted(p.name for p in raw.rglob("*") if p.is_file() and not p.name.startswith("."))


# The fake docmill of contract_helpers, which also acts on the store while it converts: an input that says
# "obstruct" puts a folder at $D_OBSTACLE, one that says "swap" gives the store roots in $D_SWAP another owner.
_D_PRELUDE = r'''
import json, os, sys
from pathlib import Path
_data = Path(sys.argv[2]).read_bytes()
if b"obstruct" in _data:
    Path(os.environ["D_OBSTACLE"], "x").mkdir(parents=True, exist_ok=True)
if b"swap" in _data:
    for _role, _root in json.loads(os.environ["D_SWAP"]).items():
        Path(_root, ".docrag-owner").write_bytes(f"{_role} {'0' * 32}\n".encode())
if b"remount" in _data:  # another, empty storage is mounted where the store was: no markers, no stage
    for _root in json.loads(os.environ["D_REMOUNT"]):
        os.rename(_root, _root + ".offline")
        os.mkdir(_root)
'''


def _d_docmill(tmp_path: Path, env: dict) -> None:
    import sys

    program = tmp_path / "d-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + _D_PRELUDE + FAKE_DOCMILL)
    program.chmod(0o700)
    if os.name == "nt":
        program = tmp_path / "d-docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{tmp_path / "d-docmill.py"}" %*')
    env["DOCRAG_DOCMILL"] = str(program)


def _d_deep(folder: Path, length: int, tail: str) -> str:
    """A relative name `d.../d.../tail` whose path below `folder` is `length` bytes long in all."""
    room = length - len(os.fsencode(folder)) - 1 - len(tail)  # bytes of folder names, each with its "/"
    assert room >= 0 and room != 1, room
    parts = []
    while room:
        n = min(201, room)
        if room - n == 1:
            n -= 1
        parts.append("d" * (n - 1))
        room -= n
    return "/".join([*parts, tail])


def test_comment_inside_code_hides_no_image(tmp_path, env):
    """`<!--` inside an inline code span is code, not a comment: an image later on that line is imported and cited
    by writer and reader alike, while a real comment after the code span still hides one (council 23-25)."""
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
    r = _d_add(work, env, src, "--version", "1")
    assert r.returncode == 0, r.stderr
    assert "two.png in a.md unchanged because it is escaped or inside an HTML comment" in r.stdout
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
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.MD").write_text("![One](one.png)\n")
    (src / "one.png").write_bytes(png_bytes(0))
    (src / "a.md").write_text("stays latest\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert _d_add(work, env, src, "--version", "1").returncode == 0
    assert _d_add(work, env, src / "x.MD", "--version", "2").returncode == 0
    listed = docrag(["ls", "docs/v/t/v1"], work, env).stdout
    assert "a.md" in listed and "x.MD_assets" not in listed and "x.MD" not in listed
    every = docrag(["ls", "docs/v/t/v1", "--all-versions"], work, env).stdout
    assert "x.MD_assets/" in every


# test_stage_cleanup_keeps_a_stage_whose_lock_is_misreported: dropped. It made Python's Path.open lie that a live
# stage's lock is missing. docrag keeps such a stage when the folder still lists the lock (recover.rs remove_stages,
# wfs::maybe_present), covered by the cargo tests writer::fs::tests::a_missing_file_is_confirmed_by_its_listing and
# writer::recover::tests::only_abandoned_stages_are_removed.


@pytest.mark.parametrize("to_compressed", [True, False])
def test_compression_change_keeps_the_journal_when_the_old_copy_may_remain(tmp_path, env, golden, monkeypatch,
                                                                         to_compressed):
    """Council 26: replacing x.md with x.md.zst (or back) drops the old row only once the old file is confirmed
    gone. A misreported "not found" from unlink (docrag 0.4, injected) keeps the plan journalled, and docrag's
    replay finishes the job."""
    md, raw = tmp_path / "md", tmp_path / "raw"
    v1 = md / "docs/v/t/v1"
    old = v1 / ("x.md" if to_compressed else "x.md.zst")

    def make():
        from docrag_ingest import store

        store.ingest_file(md, raw, "x.md", b"one", store.IngestOpts("docs", "v", "t", "1", compress=not to_compressed))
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

    recorded_state(golden, tmp_path, make)
    assert (md / ".pending.json").exists() and old.exists()
    r = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert not old.exists() and not (md / ".pending.json").exists()
    assert [Path(p).name for p in _d_rows(md)] == ["x.md.zst" if to_compressed else "x.md"]


# test_ownership_preflight_rechecks_a_misread_marker_under_the_lock: dropped. It made Python's Path.read_bytes lie
# once about the owner marker. docrag accepts a missing marker only when the folder listing confirms it
# (ownership.rs, wfs::confirmed_missing), covered by writer::fs::tests::a_missing_file_is_confirmed_by_its_listing.


def test_format_marker_survives_a_misreported_missing_folder(tmp_path, env):
    """A store of another format is refused and its marker never overwritten. Council 26 (docrag 0.4 made the
    marker and its folder look missing): docrag writes the marker only after a listing confirms it is missing
    (writer/mod.rs check_format), covered by writer::fs::tests::a_missing_file_is_confirmed_by_its_listing."""
    md = tmp_path / "md"
    md.mkdir()
    marker = md / ".docrag-format"
    marker.write_bytes(b"9.0.0\n")
    r = put(tmp_path, env, "a.md", b"a", vendor="v", tool="t")
    assert r.code == 1 and "Unknown store format" in r.stderr
    assert marker.read_bytes() == b"9.0.0\n"
    assert not (md / "docs").exists()


@pytest.mark.skipif(os.name == "nt", reason="the fake docmill is edited as a POSIX script")
def test_folder_import_never_skips_a_listed_file_silently(tmp_path, env):
    """Council 27: a file listed in the input folder that is gone when its turn comes stops the add with an error
    naming it, instead of being left out while the command succeeds. (docrag 0.4's test made os.lstat lie; here the
    converter of the file before it deletes it.)"""
    _d_docmill(tmp_path, env)
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.html").write_text("A\nobstruct\n")
    (src / "b.md").write_text("b")
    env["D_OBSTACLE"] = str(tmp_path / "elsewhere")
    work = write_cfg(tmp_path / "work", md=tmp_path / "md")
    # The docmill of a.html removes b.md, which docrag listed before converting.
    fake = Path(env["DOCRAG_DOCMILL"])
    plain = fake.read_text()
    fake.write_text(plain.replace('if b"obstruct" in _data:\n',
                                  f'if b"obstruct" in _data:\n    Path({str(src / "b.md")!r}).unlink()\n'))
    r = _d_add(work, env, src, "--version", "1")
    assert r.returncode != 0 and "b.md" in r.stderr, r.stderr
    (src / "b.md").write_text("b")
    fake.write_text(plain)
    r = _d_add(work, env, src, "--version", "1")
    assert r.returncode == 0, r.stderr
    assert {Path(p).name for p in _d_rows(tmp_path / "md")} == {"a.md.zst", "b.md.zst"}


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions, non-root")
def test_folder_import_never_skips_a_subfolder_whose_type_cannot_be_read(tmp_path, env):
    """Council 28: a subfolder the listing can't read stops the add with an error naming it instead of being left
    out while the command succeeds; once readable, a rerun adds it. (docrag 0.4's test made DirEntry.is_dir fail;
    docrag reports every listing error the same way, as test_handoff.py's
    test_inaccessible_folder_preserves_readable_results checks too.)"""
    src = tmp_path / "input"
    (src / "sub").mkdir(parents=True)
    (src / "a.md").write_text("a")
    (src / "sub" / "b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=tmp_path / "md")
    (src / "sub").chmod(0)
    try:
        r = _d_add(work, env, src, "--version", "1")
    finally:
        (src / "sub").chmod(0o755)
    assert r.returncode != 0 and str(src / "sub") in r.stderr, r.stderr
    assert _d_add(work, env, src, "--version", "1").returncode == 0
    assert list((tmp_path / "md").rglob("b.md*"))


def test_replaced_original_is_retired_only_when_confirmed_gone(tmp_path, env, golden, monkeypatch):
    """Council 27: a misreported "not found" while removing a replaced original (docrag 0.4, injected) keeps the
    journal, so the original is never left orphaned in raw/ with the journal cleared; docrag's replay removes it."""
    md, raw = tmp_path / "md", tmp_path / "raw"
    old = raw / f"docs/v/t/v1-{hashlib.sha256(b'one').hexdigest()[:12]}/x.md"

    def make():
        from docrag_ingest import store

        opts = store.IngestOpts("docs", "v", "t", "1", replace=True, compress=False)
        store.ingest_file(md, raw, "x.md", b"one", opts)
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

    recorded_state(golden, tmp_path, make)
    assert old.is_file() and (md / ".pending.json").exists()
    r = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert not old.exists() and not (md / ".pending.json").exists()


def test_a_batch_whose_names_nest_creates_nothing(tmp_path, env):
    """Council 27: `a.md` (stored as `a.md.zst`) beside `a.md.zst/b.md` is refused before anything is staged, so
    no empty folder is left to block the corrected retry."""
    import shutil

    src, md = tmp_path / "input", tmp_path / "md"
    (src / "a.md.zst").mkdir(parents=True)
    (src / "a.md").write_text("a")
    (src / "a.md.zst/b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=md)
    assert _d_add(work, env, src, "--version", "1").returncode != 0
    assert not list(md.rglob("a.md*"))
    shutil.rmtree(src / "a.md.zst")
    r = _d_add(work, env, src, "--version", "1")
    assert r.returncode == 0, r.stderr


def test_a_later_name_nesting_under_a_stored_document_is_refused_plainly(tmp_path, env):
    """Council 30: after `a.md` is stored, a later `a.md.zst/b.md` in the same version is refused with a plain
    sentence before anything is staged, not with a raw "[Errno 17] File exists"."""
    first, later, md = tmp_path / "first", tmp_path / "later", tmp_path / "md"
    first.mkdir()
    (first / "a.md").write_text("a")
    (later / "a.md.zst").mkdir(parents=True)
    (later / "a.md.zst/b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=md)
    assert _d_add(work, env, first, "--version", "1").returncode == 0
    r = _d_add(work, env, later, "--version", "1")
    assert r.returncode != 0
    assert "would need the same path as a document and as a folder" in r.stderr and "Errno" not in r.stderr


def test_code_spans_end_at_thematic_breaks_and_underlines(tmp_path, env):
    """Council 27: a backtick above a `***`, `---` or `___` line, or a setext underline, never pairs with one below
    it, so an image after the lower backtick is imported and cited by writer and reader alike."""
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    for color, name in enumerate(("one", "two", "three", "four")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text("Para `tick\n***\n![one](one.png) RULESTAR `\n\n"
                              "Para `tick\n- - -\n![two](two.png) RULEDASH `\n\n"
                              "Head `tick\n---\n![three](three.png) SETEXTDASH `\n\n"
                              "Head `tick\n===\n![four](four.png) SETEXTEQ `\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert _d_add(work, env, src, "--version", "1").returncode == 0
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
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    for color, name in enumerate(("real", "example", "listed")):
        (src / f"{name}.png").write_bytes(png_bytes(color))
    (src / "a.md").write_text("Head `tick\n--\n![real](real.png) SHORTSETEXT `\n")
    (src / "b.md").write_text("Intro\n\n- - -\n    ![example](example.png) SPACEDRULE\n")
    (src / "c.md").write_text("- item\n* * *\n    ![listed](listed.png) AFTERLIST\n")
    work = write_cfg(tmp_path / "work", md=md)
    assert _d_add(work, env, src, "--version", "1").returncode == 0
    assert [p.parent.name for p in md.rglob("fig_*.png")] == ["a_assets"]
    found = docrag(["grep", "SHORTSETEXT|SPACEDRULE|AFTERLIST"], work, env).stdout.splitlines()
    assert "[figure:" in next(line for line in found if "SHORTSETEXT" in line)
    for word in ("SPACEDRULE", "AFTERLIST"):
        line = next(line for line in found if word in line)
        assert "[figure:" not in line, line


def test_examples_after_a_nearly_flush_rule_or_a_closing_fence_stay_code(tmp_path, env):
    """Council 29: ` * * *` (one space in) ends the list above it, and an indented line right after a closing
    fence is code, so neither example image is imported or cited, by writer and reader alike."""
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
    assert _d_add(work, env, src, "--version", "1").returncode == 0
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


def test_a_failed_journal_write_leaves_no_orphaned_original(tmp_path, env, golden, monkeypatch):
    """Council 29: originals are installed just before the journal is written. If that write fails (a full disk,
    injected into docrag 0.4), the originals it would have named are taken back, so none is left without a row, and
    docrag's retry on that store stores one. (docrag takes back the originals of a publication that fails to commit:
    cargo test writer::recover::tests::a_document_that_cannot_be_renamed_in_is_rolled_back.)"""
    md, raw = tmp_path / "md", tmp_path / "raw"

    def make():
        from docrag_ingest import store

        opts = store.IngestOpts("docs", "v", "t", "1")
        store.ingest_file(md, raw, "keep.md", b"kept", opts)
        write = store.atomic_write

        def full(path, *args, **kwargs):
            if Path(path).name == ".pending.json":
                raise OSError(errno.ENOSPC, "No space left on device")
            return write(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(store, "atomic_write", full)
            with pytest.raises(OSError):
                store.ingest_file(md, raw, "x.md", b"new", opts)

    recorded_state(golden, tmp_path, make)
    assert _d_originals(raw) == ["keep.md"]
    r = put(tmp_path, env, "x.md", b"new", vendor="v", tool="t")
    assert r.code == 0, r.stderr
    assert _d_originals(raw) == ["keep.md", "x.md"]
    assert sorted(cols[1].rsplit("/", 1)[-1] for cols in _d_rows(md).values()) == ["keep.md", "x.md"]


def test_a_journal_written_despite_an_error_keeps_its_originals(tmp_path, env, golden, monkeypatch):
    """Council 30: the journal's rename can succeed and still raise (injected into docrag 0.4). Its originals are
    then kept, because the journal names them, and docrag's next write replays it instead of finding the store
    blocked."""
    md, raw = tmp_path / "md", tmp_path / "raw"

    def make():
        from docrag_ingest import store

        opts = store.IngestOpts("docs", "v", "t", "1")
        write = store.atomic_write

        def late(path, *args, **kwargs):
            write(path, *args, **kwargs)
            if Path(path).name == ".pending.json":
                raise OSError(errno.EIO, "I/O error after the rename")

        with monkeypatch.context() as patch:
            patch.setattr(store, "atomic_write", late)
            with pytest.raises(OSError):
                store.ingest_file(md, raw, "x.md", b"new", opts)

    recorded_state(golden, tmp_path, make)
    assert (md / ".pending.json").exists()
    r = put(tmp_path, env, "y.md", b"next", vendor="v", tool="t")
    assert r.code == 0, r.stderr
    rows = _d_rows(md)
    assert sorted(cols[1].rsplit("/", 1)[-1] for cols in rows.values()) == ["x.md", "y.md"]
    for cols in rows.values():
        assert (tmp_path / cols[1]).is_file()


@pytest.mark.parametrize("error", ["io", "interrupt"])
def test_a_batch_that_fails_while_installing_originals_leaves_none(tmp_path, env, golden, monkeypatch, error):
    """Council 30: an error installing the second original of a batch (injected into docrag 0.4) takes back the
    first, so a failed batch leaves no original without a row, and docrag's retry stores exactly one per document.
    Council 34: an interrupt too."""
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "a.md").write_text("a")
    (src / "b.md").write_text("b")
    work = write_cfg(tmp_path / "work", md=md)

    def make():
        from docrag_ingest import cli, store

        publish, calls = store.publish_original, []

        def failing(tmp, path):
            calls.append(path)
            if len(calls) == 2:
                raise OSError(errno.EIO, "I/O error") if error == "io" else KeyboardInterrupt()
            publish(tmp, path)

        with monkeypatch.context() as patch:
            patch.setattr(store, "publish_original", failing)
            try:
                assert cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs",
                                 "--vendor", "v", "--tool", "t", "--version", "1", "--no-index"]) != 0
            except KeyboardInterrupt:
                pass

    recorded_state(golden, tmp_path, make)
    assert _d_originals(tmp_path / "raw") == []
    r = _d_add(work, env, src, "--version", "1")
    assert r.returncode == 0, r.stderr
    assert _d_originals(tmp_path / "raw") == ["a.md", "b.md"]


@pytest.mark.parametrize("when", ["after", "before"])
def test_a_fault_around_the_document_rename_leaves_a_readable_store(tmp_path, env, golden, monkeypatch, when):
    """Council 31: an I/O error right after the document's rename (which committed) leaves the published figures
    in place so the next write finishes the plan; one right before it (nothing committed) rolls back and removes
    the plan's new original. Either way the store stays readable and holds one original per row, for a first
    import and for a replacement. The faults are injected into docrag 0.4; docrag reads and finishes the store."""
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    work = write_cfg(tmp_path / "work", md=md)

    def source(text, color):
        (src / "x.md").write_text(f"{text}\n\n![Fig](p.png)\n")
        (src / "p.png").write_bytes(png_bytes(color))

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
        source(text, color)

        def make():
            from docrag_ingest import cli

            with monkeypatch.context() as patch:
                patch.setattr(os, "replace", faulty([True]))
                assert cli.main(["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs",
                                 "--vendor", "v", "--tool", "t", "--version", "1", "--no-index", *extra]) != 0

        recorded_state(golden, tmp_path, make)
        if when == "before":
            assert originals() == ["v1"] * step  # the failed plan's own original is gone
        r = _d_add(work, env, src, "--version", "1", *extra)
        assert r.returncode == 0, r.stderr
        listing = docrag(["ls", "docs/v/t/v1"], work, env)
        assert listing.returncode == 0, listing.stderr
        assert text in docrag(["read", "docs/v/t/v1/x.md"], work, env).stdout
        assert originals() == ["v1"]


def test_a_rolled_back_plan_keeps_its_original_until_the_journal_drops_it(tmp_path, env, golden, monkeypatch):
    """Council 32: recovery removes a rolled-back plan's original only after the journal stops naming the plan.
    If the write before that fails (injected into docrag 0.4), the original stays, and docrag's replay can still
    publish the plan with it."""
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.md").write_text("first\n\n![Fig](p.png)\n")
    (src / "p.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    cfg = ["--config", str(work / "docrag.toml")]

    def make():
        from docrag_ingest import cli, store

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

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", rename)
            patch.setattr(store, "atomic_write", token)
            assert cli.main([*cfg, "add", str(src), "--category", "docs", "--vendor", "v", "--tool", "t",
                             "--version", "1", "--no-index"]) != 0

    recorded_state(golden, tmp_path, make)
    originals = lambda: list((tmp_path / "raw").rglob("x.md"))  # noqa: E731
    assert (md / ".pending.json").exists() and originals()  # the journal still names it, so it stays
    r = docrag(["clean-stages", *cfg], work, env)  # the stage is intact, so the replay publishes the document
    assert r.returncode == 0, r.stderr
    rows = _d_rows(md)
    assert not (md / ".pending.json").exists() and len(rows) == 1 and len(originals()) == 1
    assert (tmp_path / next(iter(rows.values()))[1]).is_file()
    assert docrag(["ls", "docs"], work, env).returncode == 0


@pytest.mark.parametrize("fault", ["crash", "interrupt"])
def test_a_rolled_back_plans_original_never_outlives_a_crash(tmp_path, env, golden, monkeypatch, fault):
    """Council 33: a rolled-back plan's original is listed in md/.unused-originals.json before the journal changes.
    A crash right after the journal update, or an interrupt at the token write (injected into docrag 0.4), leaves
    the list (or the journal) behind, and docrag's next recovery removes the unused original. No row ever lacks its
    original."""
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.md").write_text("first\n\n![Fig](p.png)\n")
    (src / "p.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    cfg = ["--config", str(work / "docrag.toml")]

    def make():
        from docrag_ingest import cli, store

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

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", rename)
            patch.setattr(store, "atomic_write", token)
            patch.setattr(store, "_sweep_unused", died, raising=False)
            try:
                assert cli.main([*cfg, "add", str(src), "--category", "docs", "--vendor", "v", "--tool", "t",
                                 "--version", "1", "--no-index"]) != 0
            except KeyboardInterrupt:
                pass

    recorded_state(golden, tmp_path, make)
    for cols in _d_rows(md).values():
        assert (tmp_path / cols[1]).is_file()
    r = docrag(["clean-stages", *cfg], work, env)
    assert r.returncode == 0, r.stderr
    rows = _d_rows(md)
    assert sorted(p.name for p in (tmp_path / "raw").rglob("x.md")) == ["x.md"] * len(rows)
    assert not (md / ".unused-originals.json").exists() and not (md / ".pending.json").exists()
    listing = docrag(["ls"], work, env)
    assert listing.returncode == 0, listing.stderr


def test_two_documents_never_share_a_figure_folder(tmp_path, env):
    """Council 28: `x.MD` and `x.MD.md` would both keep figures in `x.MD_assets/`. The writer refuses that before it
    installs anything, in one batch or across two runs, so no original is left without a manifest row."""
    src, md, raw = tmp_path / "input", tmp_path / "md", tmp_path / "raw"
    src.mkdir()
    (src / "one.png").write_bytes(png_bytes(0))
    (src / "two.png").write_bytes(png_bytes(1))
    (src / "x.MD").write_text("![One](one.png)\n")
    (src / "x.MD.md").write_text("![Two](two.png)\n")
    work = write_cfg(tmp_path / "work", md=md)
    r = _d_add(work, env, src, "--version", "1")
    assert r.returncode != 0 and "share the figure folder" in r.stderr, r.stderr
    assert _d_originals(raw) == []
    assert _d_add(work, env, src / "x.MD", "--version", "1").returncode == 0
    r = _d_add(work, env, src / "x.MD.md", "--version", "1")
    assert r.returncode != 0 and "share the figure folder" in r.stderr, r.stderr
    assert _d_originals(raw) == ["x.MD"]
    assert not list(md.rglob(".pending*"))


def test_pending_figures_of_a_mixed_case_markdown_name_are_refused(tmp_path, env, golden, monkeypatch):
    """`x.MD` keeps its figures in `x.MD_assets/` (the writer strips `.md` case-sensitively), so the reader must
    guard that folder while a replacement is journalled, not `x_assets/` (council 22). docrag 0.4 leaves the
    journal (its plan application fails, injected)."""
    src, md = tmp_path / "input", tmp_path / "md"
    src.mkdir()
    (src / "x.MD").write_text("![One](one.png)\n")
    (src / "one.png").write_bytes(png_bytes(0))
    work = write_cfg(tmp_path / "work", md=md)
    argv = ["--config", str(work / "docrag.toml"), "add", str(src), "--category", "docs", "--vendor", "v",
            "--tool", "t", "--version", "1", "--no-index"]

    def make():
        from docrag_ingest import cli, store

        assert cli.main(argv) == 0
        (src / "one.png").write_bytes(png_bytes(1))
        with monkeypatch.context() as patch:
            patch.setattr(store, "_apply_plan", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
            assert cli.main([*argv, "--replace"]) != 0

    recorded_state(golden, tmp_path, make)
    figures = [p for p in md.rglob("fig_001.png") if ".ingest-stage." not in p.as_posix()]  # the published one
    assert [p.parent.name for p in figures] == ["x.MD_assets"]
    image = docrag(["image", figures[0].relative_to(md).as_posix()], work, env)
    assert image.returncode and "needs recovery" in image.stderr


def test_pending_figure_scope_and_sibling_versions(tmp_path, env, golden, monkeypatch):
    """While a replacement of x.pdf in v2 is journalled (docrag 0.4 stopped writing the manifest, injected), reads
    of x in v1 need recovery; y and unrelated files stay readable."""
    md, raw = tmp_path / "md", tmp_path / "raw"

    def make():
        from docrag_ingest import store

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

    recorded_state(golden, tmp_path, make)
    cfg_dir = write_cfg(tmp_path, md=md)
    (md / "loose.md").write_text("unrelated")
    assert "unrelated" in docrag(["read", "loose.md"], cfg_dir, env).stdout
    for command, suffix in (("read", ".md"), ("stat", ".md.zst"), ("image", "_assets/fig_001.png")):
        bad = docrag([command, "docs/v/t/v1/x" + suffix], cfg_dir, env)
        good = docrag([command, "docs/v/t/v1/y" + suffix], cfg_dir, env)
        assert bad.returncode and "needs recovery" in bad.stderr
        assert not good.returncode, good


@pytest.mark.skipif(os.name == "nt", reason="POSIX pathconf")
@pytest.mark.parametrize("kind", ["checksum", "raw-temp", "sibling-manifest-temp",
                                  pytest.param("figure", marks=needs_pdfium)])
def test_preflight_checks_generated_siblings(tmp_path, env, kind):
    """Before journalling, the writer checks against the filesystem's path limit every file it makes beside a
    destination, not only the destination: the checksum beside plain Markdown, the original's temporary copy, the
    rewritten manifest of the version a new latest supersedes, and figures. Each case brings only that file over
    the limit (with real paths); the add is refused with "Shorten", nothing is journalled, and the first original
    is kept."""
    from contract_helpers import fake_docmill

    fake_docmill(tmp_path, env)
    base = Path(os.path.realpath(tmp_path))
    limit = os.pathconf(base, "PC_PATH_MAX")
    longer = base / ("p" * 80)  # the root whose paths should reach the limit sits deeper
    md = (longer if kind in ("checksum", "figure") else base) / "md"
    raw = (longer if kind == "raw-temp" else base) / "raw"
    archive = base / "archive"
    store = dict(md=md, raw=raw, archive=archive, vendor="v", tool="t")
    if kind == "sibling-manifest-temp":
        # v1 is added while the store sits higher up; then the store's folder moves down, so v1's manifest
        # temporary (39 bytes) is over the limit while v2's stage lock (52 bytes) is not.
        md = base / "A" / "md"
        store["md"] = md
        first = put(tmp_path, env, "x.md", b"one", **store, version="1.0.0.0.0.0.0.0.0.0")
        assert first.code == 0, first.stderr
        moved = base / _d_deep(base, limit - 56 - len("/docs/v/t/v2"), "md")
        moved.parent.parent.mkdir(parents=True)
        os.rename(base / "A", moved.parent)
        md = store["md"] = moved
        r = put(tmp_path, env, "x.md", b"two", **store, version="2")
    else:
        first = put(tmp_path, env, "x.md", b"one", **store, compress=False)
        assert first.code == 0, first.stderr
        if kind == "checksum":  # the document fits, its .plain-<sha256>.sha256 checksum (78 bytes) does not
            name = _d_deep(md / "docs/v/t/v2", limit - 2, "x.md")
            r = put(tmp_path, env, name, b"two", **store, version="2", compress=False)
        elif kind == "raw-temp":  # the original fits, its .stage-<32 hex> temporary does not
            folder = raw / f"docs/v/t/v2-{hashlib.sha256(b'two').hexdigest()[:12]}"
            name = _d_deep(folder, limit - 2, "x.md")
            r = put(tmp_path, env, name, b"two", **store, version="2", compress=False)
        else:  # the Markdown fits, x_assets/fig_001.png beside it does not
            name = _d_deep(md / "docs/v/t/v2", limit - 13, "x.pdf")
            r = put(tmp_path, env, name, b"Two\nwith a figure\n", **store, version="2")
    assert r.code == 1 and "Shorten" in r.stderr, r.stderr
    assert not (md / ".pending.json").exists()
    assert (base / first["raw_path"].replace("raw", str(raw.relative_to(base)), 1)).read_bytes() == b"one"
    assert [p.name for p in raw.rglob("*") if p.is_file() and not p.name.startswith(".")] == ["x.md"]


def test_rejected_path_leaves_nothing_for_cleanup(tmp_path, env):
    first = put(tmp_path, env, "good.md", b"ok", vendor="v", tool="t")
    assert first.code == 0, first.stderr
    r = put(tmp_path, env, "x" * 250 + ".md", b"long", vendor="v", tool="t", version="2")
    assert r.code == 1 and "Shorten" in r.stderr, r.stderr
    md = tmp_path / "md"
    assert not list(md.rglob(".ingest-stage.*"))
    cleaned = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert cleaned.returncode == 0 and json.loads(cleaned.stdout) == {"removed": 0}, cleaned.stderr


# test_windows_registry_path_limit and test_windows_full_path_counts_utf16_and_terminator: dropped. They tested
# Python's store._windows_path_limit (winreg) and its UTF-16 count of a full path. docrag's equivalents are
# writer/fs.rs windows_path_limit and check_names (UTF-16 units on Windows); no test covers them yet (see the
# report).


@pytest.mark.skipif(os.name == "nt", reason="POSIX pathconf")
def test_plain_checksum_rejected_before_conversion(tmp_path, env):
    """The checksum beside plain Markdown is checked against the path limit before conversion starts: the add is
    refused, docmill never runs, and neither Markdown nor original is written."""
    from contract_helpers import fake_docmill

    fake_docmill(tmp_path, env)
    ran = tmp_path / "docmill-ran"
    fake = Path(env["DOCRAG_DOCMILL"])
    fake.write_text(fake.read_text().replace("_, command, src, *args = sys.argv",
                                             f"_, command, src, *args = sys.argv\nPath({str(ran)!r}).touch()"))
    base = Path(os.path.realpath(tmp_path))
    md = base / ("p" * 80) / "md"
    name = _d_deep(md / "docs/v/t/v1", os.pathconf(base, "PC_PATH_MAX") - 2, "a.pdf")
    r = put(tmp_path, env, name, b"fake", md=md, raw=base / "raw", archive=base / "archive", vendor="v", tool="t",
            compress=False)
    assert r.code == 1 and "Shorten" in r.stderr, r.stderr
    assert not ran.exists()
    assert not list(md.rglob("a.md")) and not list((base / "raw").rglob("a.pdf"))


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


@pytest.mark.parametrize("name", ["mine,extra", "a:b", "a b", "a\tb", "a b"])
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
    root = tmp_path / "live"
    empty_store(root / "md", env)
    expected = (root / "md/.docrag-owner").read_text().split()[1]
    root.rename(tmp_path / "offline")
    root.mkdir()
    if replacement == "other":
        empty_store(root / "md", env)
    before = set(root.rglob("*"))
    source = tmp_path / "upload.md"
    source.write_text("hello")
    result = add(root, [source], tmp_path, dict(env, DOCRAG_EXPECTED_STORE_ID=expected))
    assert result.returncode == 1 and "mount" in result.stderr
    assert set(root.rglob("*")) == before


def test_batch_finish_reports_confirmed_files(tmp_path, env, golden):
    """A batch whose middle document finds a folder in its place once converted (its converter leaves one there,
    after the preflight) keeps what it published, reports each confirmed file as it goes (DOCRAG_REPORT_PROGRESS),
    and names the failed one. docrag 0.5.1 departs from 0.4 here: it goes on with the document after the failed one,
    so one bad file can't keep the rest of a folder out. (docrag 0.4's test failed the rename of that document instead; a
    rename that fails in the commit is the cargo test
    writer::recover::tests::a_document_that_cannot_be_renamed_in_is_rolled_back.)"""
    _d_docmill(tmp_path, env)
    env["DOCRAG_REPORT_PROGRESS"] = "1"

    def run(writer):
        work = tmp_path / writer
        md = work / "md"
        write_cfg(work, md=md)
        files = [work / f"{name}.html" for name in "abc"]
        for path in files:
            path.write_text("original\n")
        files[1].write_text("original\nobstruct\n")
        e = dict(env, D_OBSTACLE=str(md / "docs/v/t/v1/b.md.zst"))
        args = ["add", *map(str, files), "--vendor", "v", "--tool", "t", "--version", "1"]
        r = docrag(args, work, e) if writer == "rs" else py_ingest(args, work, e)
        return {"code": r.returncode, "results": [Path(row["path"]).name for row in json.loads(r.stdout)["results"]],
                "reported": r.stderr.count("docrag result:") + r.stderr.count("docrag-ingest result:"),
                "error": r.stderr.splitlines()[-1].replace(str(work), "WORK")}

    got = run("rs")
    was = golden.depart(lambda: run("py"))
    assert was["results"] == ["a.md.zst"] and got["results"] == ["a.md.zst", "c.md.zst"] and got["reported"] == 2
    assert got["code"] == was["code"] == 1 and got["error"] == was["error"].replace("Published 1 of 3", "Published 2 of 3")


def test_batch_unchanged_after_staging_withdraws_registration(tmp_path, env):
    """A batch of documents already in the store publishes nothing and leaves no stage and no stage registration
    (DOCRAG_WRITER_TMP/stage) behind. (docrag 0.4's test also forced the race where a document becomes intact
    between preflight and the locked recheck; the withdrawal itself is the cargo test
    writer::journal::tests::a_registration_is_withdrawn.)"""
    job = tmp_path / "job"
    job.mkdir()
    for name in ("a.md", "b.md"):
        (tmp_path / "src" / name).parent.mkdir(exist_ok=True)
        (tmp_path / "src" / name).write_bytes(b"content")
    args = ["add", str(tmp_path / "src"), *roots(tmp_path), "--vendor", "v", "--tool", "t", "--version", "1",
            "--no-index"]
    assert docrag(args, tmp_path, env).returncode == 0
    r = docrag(args, tmp_path, dict(env, DOCRAG_WRITER_TMP=str(job)))
    assert r.returncode == 0, r.stderr
    assert [row["status"] for row in json.loads(r.stdout)["results"]] == ["already_ingested"] * 2
    assert not (job / "stage").exists()
    assert not list((tmp_path / "md").rglob(".ingest-stage.*"))


def test_upload_rechecks_identity_at_batch_publication(tmp_path, env):
    """An upload names the store it expects (DOCRAG_EXPECTED_STORE_ID). When a different, internally consistent
    store takes the mount while the batch converts, publication refuses it: no manifest, journal or original."""
    _d_docmill(tmp_path, env)
    md, raw = tmp_path / "md", tmp_path / "raw"
    empty_store(md, env)
    owner = (md / ".docrag-owner").read_text().split()[1]
    env["DOCRAG_EXPECTED_STORE_ID"] = owner
    env["D_SWAP"] = json.dumps({role: str(tmp_path / role) for role in ("md", "raw", "archive")})
    files = [tmp_path / "one.html", tmp_path / "two.html"]
    files[0].write_text("sample\nswap\n")
    files[1].write_text("sample\n")
    r = docrag(["add", *map(str, files), *roots(tmp_path), "--vendor", "v", "--tool", "t", "--version", "1",
                "--no-index"], tmp_path, env)
    assert r.returncode == 1 and "mount" in r.stderr, r.stderr
    assert not list(md.rglob("manifest.tsv")) and not (md / ".pending.json").exists()
    assert not list(raw.rglob("*.html"))


def _e_answer(r, root: Path) -> dict:
    """A writer command's answer with the store's folder (as str() and as repr() print it) and the random names of
    temporaries and stages masked."""
    def mask(text: str) -> str:
        for shown in (str(root).replace("\\", "\\\\"), str(root)):
            text = text.replace(shown, "STORE")
        return re.sub(r"\.(stage-|ingest-stage\.)[0-9a-f]{32}", r".\1<hex>", text)
    return {"code": r.returncode, "stdout": mask(r.stdout), "stderr": mask(r.stderr)}


def _e_files(root: Path) -> list[str]:
    return sorted(re.sub(r"\.ingest-stage\.[0-9a-f]{32}", ".ingest-stage.<hex>", p.relative_to(root).as_posix())
                  for p in root.rglob("*") if p.name != ".docrag-py.toml")  # the Python writer's config


def _e_run(tmp_path: Path, env: dict, golden, steps) -> None:
    """Run `steps(add, root)` against a docrag store and (while recording) a docrag 0.4 store, and compare every
    answer and the files left."""
    def run(writer):
        root = tmp_path / writer
        (root / "in").mkdir(parents=True)
        for name, text in (("a.md", "a\n"), ("b.md", "b\n")):
            (root / "in" / name).write_text(text)
        (root / "c.md").write_text("c\n")

        def add(*args):
            args = ["add", *args, *roots(root), "--vendor", "v", "--tool", "t", "--no-compress", "--no-index"]
            return _e_answer(docrag(args, root, env) if writer == "rs" else py_ingest(args, root, env), root)
        return {"answers": steps(add, root), "files": _e_files(root)}
    golden.check(run("rs"), lambda: run("py"))


@POSIX_USER
def test_a_read_only_folder_is_named_in_the_permission_message(tmp_path, env, golden):
    """A folder the writer cannot write to: the message names the file the system refused, as docrag 0.4's did
    (its OSError.filename), not the document."""
    def steps(add, root):
        assert add(str(root / "c.md"), "--version", "1")["code"] == 0
        answers = []
        for folder, version in (("md", "2"), ("md/docs/v/t", "3")):
            (root / folder).chmod(0o555)
            try:
                answers += [add(str(root / "c.md"), "--version", version), add(str(root / "in"), "--version", version)]
            finally:
                (root / folder).chmod(0o755)
        return answers
    _e_run(tmp_path, env, golden, steps)


def test_a_folder_in_place_of_the_publication_token(tmp_path, env, golden):
    """md/.publication replaced by a folder: a single add journals its publication and then cannot write the
    token, a batch cannot read it, as in docrag 0.4, with 0.4's messages (both paths of the failed rename)."""
    def steps(add, root):
        assert add(str(root / "c.md"), "--version", "1")["code"] == 0
        (root / "md/.publication").unlink()
        (root / "md/.publication").mkdir()
        return [add(str(root / "in"), "--version", "1"), add(str(root / "c.md"), "--version", "2"),
                add(str(root / "in"), "--version", "1")]
    _e_run(tmp_path, env, golden, steps)


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot move a folder the writer has open")
@pytest.mark.parametrize("expected", [False, True])
def test_another_storage_mounted_during_a_conversion(tmp_path, env, golden, expected):
    """The store's folders are replaced by empty ones (another storage mounted, without the stage) while a document
    converts: docrag refuses as docrag 0.4 did, with its message. With DOCRAG_EXPECTED_STORE_ID (uploads) the
    refusal names the mount."""
    _d_docmill(tmp_path, env)

    def steps(add, root):
        assert add(str(root / "c.md"), "--version", "1")["code"] == 0
        (root / "doc.html").write_text("remount\n")
        env["D_REMOUNT"] = json.dumps([str(root / name) for name in ("md", "raw", "archive")])
        if expected:
            env["DOCRAG_EXPECTED_STORE_ID"] = (root / "md/.docrag-owner").read_text().split()[1]
        try:
            return [add(str(root / "doc.html"), "--version", "2")]
        finally:
            env.pop("DOCRAG_EXPECTED_STORE_ID", None)
    _e_run(tmp_path, env, golden, steps)


# test_interrupt_at_stage_creation_withdraws_registration: dropped. It interrupted Python's Path.mkdir right after
# the stage was created. docrag withdraws the registration on a signal: covered by the cargo test
# writer::journal::tests::a_registration_is_withdrawn and by test_writer_publish_rust.py's
# test_a_signal_removes_the_registered_stage, which stops docrag mid-conversion.


@contextmanager
def _e_held(path: Path):
    """Hold the OS lock on a lock file as a live writer does (flock on Unix, byte 0 on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as file:
        file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _e_text(path: Path) -> str:
    """A stored document's text, compressed or not."""
    data = path.read_bytes()
    if path.suffix == ".zst":
        import zstandard
        data = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data)).read()
    return data.decode("utf-8")


def _e_manifest(folder: Path) -> dict[str, dict[str, str]]:
    """A version folder's manifest rows by md_path (none when it has no manifest)."""
    path = folder / "manifest.tsv"
    if not path.exists():
        return {}
    header, *lines = path.read_text(encoding="utf-8").split("\n")
    rows = [dict(zip(header.split("\t"), line.split("\t"))) for line in lines if line]
    return {row["md_path"]: row for row in rows}


def _e_plans(md: Path) -> list[dict]:
    pending = json.loads((md / ".pending.json").read_bytes())
    return pending if isinstance(pending, list) else [pending]


def _e_clean(work: Path, env: dict, expect: str | None = "ok"):
    """`docrag clean-stages` on the store of work/docrag.toml: replays the journal, removes abandoned stages.
    `expect` "ok" asserts it finishes; "journalled" that it keeps a plan journalled and says so (exit 1, as
    docrag-ingest clean-stages did)."""
    r = docrag(["clean-stages", "--config", str(work / "docrag.toml")], work, env)
    if expect == "ok":
        assert r.returncode == 0, r.stderr
    elif expect == "journalled":
        assert r.returncode == 1 and "A publication remains journalled" in r.stderr, r.stderr
    return r


def _e_docmill(tmp_path: Path, env: dict, prefix: str = "") -> None:
    """The fake docmill of contract_helpers, running `prefix` first."""
    program = tmp_path / "e-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + prefix + FAKE_DOCMILL)
    program.chmod(0o700)
    if os.name == "nt":
        program = tmp_path / "e-docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{tmp_path / "e-docmill.py"}" %*')
    env["DOCRAG_DOCMILL"] = str(program)


# The fake docmill runs another add (NESTED, a JSON argv) mid-conversion and logs its answer and the conversion
# stages under NESTED_MD before and after it.
NESTED = r'''
import json as _j, os as _o, subprocess as _s
from pathlib import Path as _P
_md = _P(_o.environ["NESTED_MD"])
_before = sorted(str(p) for p in _md.rglob(".ingest-stage.*"))
try:
    _r = _s.run(_j.loads(_o.environ["NESTED"]), capture_output=True, text=True, timeout=60)
    _code, _err = _r.returncode, _r.stderr
except _s.TimeoutExpired:
    _code, _err = -1, "the nested add waited for the converting add"
_after = sorted(str(p) for p in _md.rglob(".ingest-stage.*"))
_P(_o.environ["NESTED_LOG"]).write_text(_j.dumps({"code": _code, "stderr": _err, "stages_before": _before,
                                                  "stages_after": _after}))
'''

# The fake docmill logs how many rows the manifest WATCH holds when it converts.
WATCH = r'''
import os as _o
from pathlib import Path as _P
_w = _P(_o.environ["WATCH"])
_n = _w.read_bytes().count(b"\n") - 1 if _w.exists() else 0
with open(_o.environ["LOG"], "a") as _f:
    _f.write(f"{_n}\n")
'''


def _e_crash_replace(golden, tmp_path: Path, monkeypatch, text: str, *, old: str | None = None,
                     figure: bool = False) -> None:
    """The store docrag 0.4 left when it stopped right after journalling an add of input/a.md (`text`) into v/t/v1 of
    tmp_path/md (config tmp_path/work): a replacement of `old`, or with `figure`, an image-only replacement of
    a.md's one.png (red 0 to red 1); otherwise a first import."""
    def make():
        from docrag_ingest import cli, store

        src = tmp_path / "input"
        src.mkdir(exist_ok=True)
        argv = ["--config", str(tmp_path / "work/docrag.toml"), "add", str(src if figure else src / "a.md"),
                "--category", "docs", "--vendor", "v", "--tool", "t", "--version", "1", "--no-index"]
        (src / "a.md").write_bytes((old if old is not None else text).encode())
        if figure:
            (src / "one.png").write_bytes(png_bytes(0))
        if old is not None or figure:
            assert cli.main(argv) == 0
            (src / "a.md").write_bytes(text.encode())
            if figure:
                (src / "one.png").write_bytes(png_bytes(1))
            argv.append("--replace")

        def crash(*args):
            raise OSError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_apply_plan", crash)
            assert cli.main(argv) != 0
        assert (tmp_path / "md/.pending.json").exists()

    recorded_state(golden, tmp_path, make)


def test_comma_version_rejected_before_writing(tmp_path, env):
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    (tmp_path / "x.md").write_text("hello")
    for run, command in ((docrag, "ingest"), (ingest, "add")):
        result = run([command, "x.md", "--vendor", "v", "--tool", "t", "--version", "Q4,2026"], tmp_path, env)
        assert result.returncode == 1 and "Choose a version without commas" in result.stderr
        assert not (tmp_path / "md").exists()


def test_add_reaps_only_abandoned_stages(tmp_path, env):
    """An add removes abandoned conversion stages and keeps those a live writer holds: the group's first stage by
    its own `.lock`, a later stage of the group through `.batch`, which names the first."""
    assert put(tmp_path, env, "seed.md", "seed", vendor="v", tool="t").code == 0
    version = tmp_path / "md/docs/v/t/v1"
    live, second, dead = (version / f".ingest-stage.{c * 32}" for c in "abd")
    for stage in (live, second, dead):
        stage.mkdir()
        (stage / ".doc").write_bytes(b"live")
    (second / ".batch").write_bytes(f"docs/v/t/v1/{live.name}".encode())
    (dead / ".lock").write_bytes(b"")  # a lock nobody holds: its writer is gone
    source = tmp_path / "next.md"
    source.write_text("next")
    with _e_held(live / ".lock"):
        result = add(tmp_path, [source], tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert not dead.exists() and (live / ".doc").exists() and (second / ".doc").exists()


def test_add_cleanup_preserves_active_conversion(tmp_path, env):
    """An add while another add converts leaves the converting add's stage alone; both publish."""
    md = tmp_path / "md"
    other = tmp_path / "other.md"
    other.write_text("other")
    env["NESTED"] = json.dumps([str(RUST), "add", str(other), *roots(tmp_path), "--vendor", "v", "--tool", "t",
                                "--version", "1", "--no-index"])
    env["NESTED_MD"], env["NESTED_LOG"] = str(md), str(tmp_path / "nested.json")
    _e_docmill(tmp_path, env, NESTED)
    row = put(tmp_path, env, "a.html", "converted\n", vendor="v", tool="t")
    assert row.code == 0, row.stderr
    nested = json.loads((tmp_path / "nested.json").read_text())
    assert nested["code"] == 0, nested["stderr"]
    assert nested["stages_before"] and nested["stages_before"] == nested["stages_after"]
    assert "converted" in _e_text(md / row["path"])
    assert "other" in _e_text(md / "docs/v/t/v1/other.md.zst")
    assert not list(md.rglob(".ingest-stage.*"))


def test_an_add_publishes_in_groups_of_500(tmp_path, env, golden):
    """A folder publishes 500 documents at a time (one journal and one manifest write per group), so a crash loses
    at most one group of conversions: a conversion sees every earlier group in the manifest, none of its own."""
    src = tmp_path / "input"
    src.mkdir()
    for i in range(1001):
        (src / (f"f{i:04d}.html" if i in (499, 500, 1000) else f"f{i:04d}.md")).write_text(f"Doc {i}\n")
    _e_docmill(tmp_path, env, WATCH)

    def run(writer, program):
        env["WATCH"] = str(tmp_path / writer / "md/docs/v/t/v1/manifest.tsv")
        env["LOG"] = str(tmp_path / f"{writer}.log")
        r = program(["add", str(src), *roots(tmp_path / writer), "--vendor", "v", "--tool", "t",
                     "--version", "1", "--no-index"], tmp_path, env)
        assert r.returncode == 0, r.stderr
        return sorted((tmp_path / f"{writer}.log").read_text().split())

    seen = golden.check(run("rs", docrag), lambda: run("py", py_ingest))
    assert sorted(map(int, seen)) == [0, 500, 1000]


def test_folder_groups_replay(tmp_path, env, golden, monkeypatch):
    """A folder add interrupted while writing its second group's manifest (docrag 0.4, groups of 2) leaves that group
    journalled: recovery publishes it, and adding the folder again adds the unconverted rest."""
    src = tmp_path / "input"
    src.mkdir()
    for i in range(6):
        (src / f"{i}.md").write_bytes(b"body")
    md = tmp_path / "md"

    def make():
        from docrag_ingest import cli, store

        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
        sizes = []
        write = store.write_manifest

        def interrupt(folder, rows):
            sizes.append(len(rows))
            if len(sizes) == 2:
                raise OSError("interrupted")
            write(folder, rows)

        with monkeypatch.context() as patch:
            patch.setattr(store, "PUBLICATION_SIZE", 2)
            patch.setattr(store, "write_manifest", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                cli.run(["add", "input", "--md", "md", "--raw", "raw", "--archive", "archive",
                         "--vendor", "v", "--tool", "t", "--version", "1"])
        assert sizes == [2, 4]

    recorded_state(golden, tmp_path, make)
    assert len(json.loads((md / ".pending.json").read_bytes())) == 2
    assert len(_e_manifest(md / "docs/v/t/v1")) == 2
    r = docrag(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 0, r.stderr  # the journalled second group publishes; the unconverted rest waits
    assert len(_e_manifest(md / "docs/v/t/v1")) == 4
    assert not (md / ".pending.json").exists() and not list(md.rglob(".ingest-stage.*"))
    r = docrag(["add", "input", *roots(tmp_path), "--vendor", "v", "--tool", "t", "--version", "1", "--no-index"],
               tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert len(_e_manifest(md / "docs/v/t/v1")) == 6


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
    _e_docmill(tmp_path, env)
    row = put(tmp_path, env, "manual.html", "Manual\nRead this.\n", md=tmp_path / "store/md",
              raw=tmp_path / "store/raw", vendor="acme", tool="widget", version="v1")
    assert row.code == 0, row.stderr
    manifest = _e_manifest(tmp_path / "store/md" / W / "v1")
    assert manifest[row["path"]]["docling_version"].startswith("docmill")
    cfg(tmp_path)
    r = docrag(["read", row["path"]], tmp_path, env)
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
    assert _e_text(tmp_path / "md" / row["path"]) == literal + "![plot](<note_assets/fig_001.png>)" + tail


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
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.png").write_bytes(png_bytes())
    literal = ("    ![example](a.png)\n\n> ~~~md\n> ![example](a.png)\n> ~~~\n"
               "> ```md\n> ![example](a.png)\n> ```\n")
    (src / "note.md").write_bytes((literal + "![use `x`](a.png)").encode())
    result = add(tmp_path, [src], tmp_path, env)
    assert result.returncode == 0, result.stderr
    row, = json.loads(result.stdout)["results"]
    text = _e_text(tmp_path / "md" / row["path"])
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
    src = tmp_path / "input"
    src.mkdir()
    (src / "a.png").write_bytes(png_bytes())
    (src / "note.md").write_text("- step one\n\n    ![a](a.png)\n\nText\n\n    ![b](b.png)\n# Head\n    ![h](h.png)\n")
    result = add(tmp_path, [src], tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "Left image link b.png in note.md unchanged because it is inside code." in result.stdout
    assert "Left image link h.png in note.md unchanged because it is inside code." in result.stdout
    row, = json.loads(result.stdout)["results"]
    text = _e_text(tmp_path / "md" / row["path"])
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
    src = tmp_path / "input"
    src.mkdir()
    (src / "plot(1).png").write_bytes(png_bytes(10))
    (src / "x(2).png").write_bytes(png_bytes(20))
    (src / "p((3)).png").write_bytes(png_bytes(30))
    (src / "a.md").write_text("![one](plot(1).png)\n![two](x\\(2\\).png)\n![three](p((3)).png 'Plot title')\n")
    result = add(tmp_path / "store", [src], cfg(tmp_path), env)
    assert result.returncode == 0 and "Missing image" not in result.stdout, result.stdout + result.stderr
    row, = json.loads(result.stdout)["results"]
    text = _e_text(tmp_path / "store/md" / row["path"])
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


def test_recovery_never_records_figures_lost_with_the_stage(tmp_path, env, golden, monkeypatch):
    """docrag 0.4 stopped an image-only replacement after journalling it. With the stage's document, or the whole
    stage, lost before recovery, nothing proves which figures are in place: the plan stays journalled and the old
    row and figure stay."""
    import shutil

    md, work = tmp_path / "md", write_cfg(tmp_path / "work", md=tmp_path / "md")
    _e_crash_replace(golden, tmp_path, monkeypatch, "![One](one.png)\n", figure=True)
    figure = md / "docs/v/t/v1/a_assets/fig_001.png"
    manifest, old_bytes = (md / "docs/v/t/v1/manifest.tsv").read_bytes(), figure.read_bytes()
    plan, = _e_plans(md)
    (md / plan["stage"] / ".doc").unlink()  # the stage's document is lost before recovery
    _e_clean(work, env, "journalled")
    assert (md / "docs/v/t/v1/manifest.tsv").read_bytes() == manifest and figure.read_bytes() == old_bytes
    assert (md / ".pending.json").exists()  # kept for the operator, never published with the old figure
    shutil.rmtree(md / plan["stage"])  # with the whole stage gone, nothing proves the old figures are intact
    _e_clean(work, env, "journalled")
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
def test_recovery_publishes_only_the_staged_figures(tmp_path, env, golden, monkeypatch, damage):
    """docrag 0.4 stopped an image-only replacement after journalling it; a staged figure then changes or goes.
    Recovery publishes nothing of it. docrag 0.5.1 departs from 0.4 here: the stage still holds everything, so
    nothing was published, and the plan is dropped instead of blocking the store until a backup is restored."""
    md, work = tmp_path / "md", write_cfg(tmp_path / "work", md=tmp_path / "md")
    _e_crash_replace(golden, tmp_path, monkeypatch, "![One](one.png)\n", figure=True)
    figure = md / "docs/v/t/v1/a_assets/fig_001.png"
    manifest, old_bytes = (md / "docs/v/t/v1/manifest.tsv").read_bytes(), figure.read_bytes()
    plan, = _e_plans(md)
    staged = md / plan["stage"] / "a_assets/fig_001.png"
    assert (md / plan["stage"] / ".doc").exists() and staged.exists()
    if damage == "substitute":
        staged.write_bytes(old_bytes)  # the old image under the new digest
    else:
        staged.unlink()
    assert "staged files are damaged" in _e_clean(work, env).stderr
    assert (md / "docs/v/t/v1/manifest.tsv").read_bytes() == manifest and figure.read_bytes() == old_bytes
    assert not (md / ".pending.json").exists() and not (md / plan["stage"]).exists()
    assert (tmp_path / plan["row"]["raw_path"]).is_file()  # the new original stays for adding it again


@pytest.mark.parametrize("damage", ["truncate", "alter", "cut", "trailing"])
def test_recovery_publishes_only_the_staged_markdown(tmp_path, env, golden, monkeypatch, damage):
    """docrag 0.4 stopped a replacement after journalling it; the staged Markdown is then damaged. Recovery
    publishes nothing of it. docrag 0.5.1 departs from 0.4 here: a power cut can leave a journalled document empty,
    and as nothing was published the plan is dropped instead of blocking the store until a backup is restored."""
    md, work = tmp_path / "md", write_cfg(tmp_path / "work", md=tmp_path / "md")
    _e_crash_replace(golden, tmp_path, monkeypatch, "# New\n\nVersion two.\n", old="# Old\n\nVersion one.\n")
    manifest = (md / "docs/v/t/v1/manifest.tsv").read_bytes()
    published = md / "docs/v/t/v1/a.md.zst"
    old_text = _e_text(published)
    assert old_text == "# Old\n\nVersion one.\n"
    plan, = _e_plans(md)
    doc = md / plan["stage"] / ".doc"
    data = doc.read_bytes()
    # cut: one byte short of a complete zstd frame, which still decodes all of its text; trailing: data after the frame
    doc.write_bytes({"truncate": b"", "alter": data[:-1] + bytes([data[-1] ^ 1]), "cut": data[:-1],
                     "trailing": data + data}[damage])
    r = _e_clean(work, env)
    assert "staged files are damaged" in r.stderr and "Add the document again" in r.stderr
    assert (md / "docs/v/t/v1/manifest.tsv").read_bytes() == manifest and _e_text(published) == old_text
    assert not (md / ".pending.json").exists() and not (md / plan["stage"]).exists()
    assert (tmp_path / plan["row"]["raw_path"]).is_file()  # the new original stays for adding it again


def test_recovery_checks_markdown_already_renamed_into_place(tmp_path, env, golden, monkeypatch):
    """A first import interrupted after its Markdown was renamed into place, then damaged: recovery must not publish
    a manifest for a file the reader cannot open."""
    md, work = tmp_path / "md", write_cfg(tmp_path / "work", md=tmp_path / "md")
    _e_crash_replace(golden, tmp_path, monkeypatch, "# New\n\nVersion one.\n")
    plan, = _e_plans(md)
    dest = md / plan["row"]["md_path"]
    data = (md / plan["stage"] / ".doc").read_bytes()
    (md / plan["stage"] / ".doc").unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data[:-1])  # renamed into place, then cut one byte short
    assert _e_clean(work, env, None).returncode != 0
    assert not (md / "docs/v/t/v1/manifest.tsv").exists() and (md / ".pending.json").exists()
    dest.write_bytes(data)  # restored: recovery completes
    _e_clean(work, env)
    assert list(_e_manifest(md / "docs/v/t/v1")) == ["docs/v/t/v1/a.md.zst"]
    assert _e_text(dest) == "# New\n\nVersion one.\n" and not (md / ".pending.json").exists()


@pytest.mark.parametrize("kind,entry", [("zip", "../meta/"), ("zip", "/meta/"), ("tar.gz", "../meta"),
                                        ("tar.gz", "/meta")])
def test_archive_directory_entries_with_unsafe_names_are_refused(tmp_path, env, kind, entry):
    """A directory entry with a parent reference or an absolute name rejects the whole archive before extraction,
    as a file entry does (AGENTS.md rule 5), even though directories themselves are never written."""
    import tarfile
    import zipfile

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
    r = docrag(["add", str(archive), "--config", str(work / "docrag.toml"), "--category", "docs", "--vendor", "v",
                "--tool", "t", "--version", "1", "--no-index"], tmp_path, env)
    assert r.returncode != 0
    assert "invalid file name" in r.stderr, r.stderr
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


# ---------- accented names: NFC and NFD are one document (docs/STORE_FORMAT.md, from docrag 0.5.1) ----------

NFC, NFD = "café", "café"


def _f_add(tmp_path, env, name: str, text: str, version: str, *extra: str, code: int = 0) -> dict | None:
    """Add a file of that name (in a folder of its own, so both forms can exist) to tmp_path/s; its result row."""
    folder = tmp_path / f"in-{len(list(tmp_path.glob('in-*')))}"
    folder.mkdir()
    (folder / name).write_text(text)
    r = add(tmp_path / "s", [folder / name], tmp_path, env, vendor="v", tool="t", version=version, extra=list(extra))
    assert r.returncode == code, r.stderr
    rows = json.loads(r.stdout)["results"]
    return rows[0] if rows else None


def _f_rows(tmp_path) -> dict[str, tuple[str, bool]]:
    """version -> (name, latest) for every stored document of v/t (one per version here)."""
    out = {}
    for manifest in sorted((tmp_path / "s/md/docs/v/t").glob("*/manifest.tsv")):
        for line in manifest.read_text(encoding="utf-8").splitlines()[1:]:
            cols = line.split("\t")
            out[cols[6]] = (cols[0].split("/", 4)[4], cols[7] == "true")
    return out


def _f_old_store(tmp_path, env, latest_both: bool = True) -> None:
    """The store docrag 0.5.0 left for NFC as version 1 and NFD as version 2: each under its own form, each latest."""
    _f_add(tmp_path, env, f"{NFC}.md", "# Doc\ntoken one", "1")
    _f_add(tmp_path, env, f"{NFC}.md", "# Doc\ntoken two", "2")
    root = tmp_path / "s"
    for path in [*root.glob(f"md/docs/v/t/v2/{NFC}*"), *root.glob(f"raw/docs/v/t/v2-*/{NFC}*")]:
        path.rename(path.with_name(path.name.replace(NFC, NFD)))
    second, first = (root / f"md/docs/v/t/{v}/manifest.tsv" for v in ("v2", "v1"))
    second.write_bytes(second.read_bytes().replace(NFC.encode(), NFD.encode()))
    if latest_both:
        first.write_bytes(first.read_bytes().replace(b"\tfalse\t", b"\ttrue\t"))


def _f_files(tmp_path) -> dict[str, bytes]:
    return {p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in (tmp_path / "s").rglob("*")
            if p.is_file() and not p.name.startswith(".")}


@pytest.mark.parametrize("first, second", [(NFC, NFD), (NFD, NFC)], ids=["nfc-nfd", "nfd-nfc"])
def test_both_forms_of_an_accented_name_are_one_document(tmp_path, env, first, second):
    row = _f_add(tmp_path, env, f"{first}.md", "# Doc\ntoken one", "1")
    assert row["path"] == f"docs/v/t/v1/{NFC}.md.zst" and row["raw_path"].endswith(f"/{NFC}.md")
    before = _f_files(tmp_path)
    again = _f_add(tmp_path, env, f"{second}.md", "# Doc\ntoken one", "1")
    assert again["status"] == "already_ingested" and again["path"] == row["path"] and _f_files(tmp_path) == before
    _f_add(tmp_path, env, f"{second}.md", "token changed", "1", code=3)
    _f_add(tmp_path, env, f"{second}.md", "# Doc\ntoken two", "2")
    assert _f_rows(tmp_path) == {"v1": (f"{NFC}.md.zst", False), "v2": (f"{NFC}.md.zst", True)}
    found = docrag(["grep", "token", "--md", str(tmp_path / "s/md")], tmp_path, env)
    assert "token two" in found.stdout and "token one" not in found.stdout


def test_a_document_stored_under_the_other_form_is_found_and_kept(tmp_path, env):
    """docrag 0.5.0 stored names as given."""
    _f_old_store(tmp_path, env, latest_both=False)
    before = _f_files(tmp_path)
    for form in (NFC, NFD):
        row = _f_add(tmp_path, env, f"{form}.md", "# Doc\ntoken two", "2")
        assert row["status"] == "already_ingested" and row["path"] == f"docs/v/t/v2/{NFD}.md.zst"
        assert row["raw_path"].endswith(f"/{NFD}.md")
    assert _f_files(tmp_path) == before
    row = _f_add(tmp_path, env, f"{NFC}.md", "# Doc\ntoken two", "2", "--reconvert")
    assert row["status"] == "ingested" and _f_files(tmp_path) == before  # rebuilt in place, the original too
    _f_add(tmp_path, env, f"{NFC}.md", "# Doc\ntoken two, corrected", "2", code=3)
    _f_add(tmp_path, env, f"{NFC}.md", "# Doc\ntoken two, corrected", "2", "--replace")
    assert _f_rows(tmp_path) == {"v1": (f"{NFC}.md.zst", False), "v2": (f"{NFD}.md.zst", True)}
    assert len(list((tmp_path / "s/archive").rglob("*.md"))) == 1


def test_a_store_holding_both_forms_reads_as_before_until_the_next_add(tmp_path, env):
    _f_old_store(tmp_path, env)
    md = ["--md", str(tmp_path / "s/md")]
    r = docrag(["grep", "token", *md], tmp_path, env)
    assert r.returncode == 0 and "token one" in r.stdout and "token two" in r.stdout and "arning" not in r.stdout + r.stderr
    for form, version, text in ((NFC, "v1", "token one"), (NFD, "v2", "token two")):
        path = f"docs/v/t/{version}/{form}.md.zst"
        read = docrag(["read", path, *md], tmp_path, env)
        assert read.returncode == 0 and text in read.stdout and "arning" not in read.stdout + read.stderr
        stat = docrag(["stat", path, *md], tmp_path, env)
        assert stat.returncode == 0 and "arning" not in stat.stdout + stat.stderr
        assert "v1" in stat.stdout and "v2" in stat.stdout, stat.stdout  # versions of one document
    assert _f_add(tmp_path, env, f"{NFD}.md", "token three", "3")["path"] == f"docs/v/t/v3/{NFC}.md.zst"
    assert _f_rows(tmp_path) == {"v1": (f"{NFC}.md.zst", False), "v2": (f"{NFD}.md.zst", False), "v3": (f"{NFC}.md.zst", True)}


def test_folders_archives_and_scopes_are_stored_as_nfc(tmp_path, env):
    import zipfile

    with zipfile.ZipFile(tmp_path / "docs.zip", "w") as z:
        z.writestr(f"{NFD}/{NFD}.md", "# in a folder")
        z.writestr("plain.md", "# plain")
    scope = dict(vendor=NFD, tool=NFD, version=NFD)
    r = add(tmp_path / "s", [tmp_path / "docs.zip"], tmp_path, env, **scope)
    assert r.returncode == 0, r.stderr
    base = f"docs/{NFC}/{NFC}/v{NFC}"
    assert [row["path"] for row in json.loads(r.stdout)["results"]] == [f"{base}/{NFC}/{NFC}.md.zst", f"{base}/plain.md.zst"]
    source = tmp_path / "a.md"
    source.write_text("# named")
    for given in (scope, dict(vendor=NFC, tool=NFC, version=NFC)):
        r = add(tmp_path / "s", [source], tmp_path, env, **given, extra=["--name", f"{NFD}/a.md"])
        assert r.returncode == 0 and json.loads(r.stdout)["results"][0]["path"] == f"{base}/{NFC}/a.md.zst"
    # A vendor folder docrag 0.5.0 made in the other form is used, not doubled.
    old = tmp_path / "s/md/docs"
    (old / f"n{NFD}").mkdir()
    r = add(tmp_path / "s", [source], tmp_path, env, vendor=f"n{NFC}", tool="t")
    assert r.returncode == 0 and sorted(p.name for p in old.iterdir()) == sorted([NFC, f"n{NFD}"])


def test_inputs_that_differ_only_in_form_collide(tmp_path, env):
    """As two names that differ only in case do."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / f"{NFC}.md").write_text("one")
    (docs / f"{NFD}.md").write_text("two")
    r = add(tmp_path / "s", [docs], tmp_path, env)
    assert r.returncode == 1 and "Source names differ only in how their accents are encoded." in r.stderr, r.stderr
    assert json.loads(r.stdout) == {"results": []}


_F_LINKS = pytest.mark.xfail(strict=True, reason="mdimages.rs looks linked images up in the link's own form only (0.4 did too)")


@pytest.mark.parametrize("link, file", [pytest.param(NFC, NFD, marks=_F_LINKS), pytest.param(NFD, NFC, marks=_F_LINKS), (NFD, NFD)],
                         ids=["nfc-nfd", "nfd-nfc", "nfd-nfd"])
def test_image_links_find_files_in_the_other_form(tmp_path, env, link, file):
    docs = tmp_path / "docs" / NFD
    docs.mkdir(parents=True)
    (docs / "a.md").write_text(f"![x]({link}.png)")
    (docs / f"{file}.png").write_bytes(png_bytes())
    r = add(tmp_path / "s", [tmp_path / "docs"], tmp_path, env, vendor="v", tool="t", version="1")
    assert r.returncode == 0 and "warnings" not in json.loads(r.stdout)["results"][0], r.stdout
    assert (tmp_path / f"s/md/docs/v/t/v1/{NFC}/a_assets/fig_001.png").is_file()


def test_a_onedrive_sync_keeps_the_address_and_stores_nfc(tmp_path, env):
    """The source address names the file as it is on the disk; the stored name is NFC, and a second sync finds it."""
    folder = tmp_path / "drive"
    folder.mkdir()
    (folder / f"{NFD}.md").write_text("# Doc")
    write_cfg(tmp_path, md=tmp_path / "md")
    sync = ["onedrive", str(folder), "--debounce-minutes", "0", "--vendor", "v", "--tool", "t", "--source-url-base", "https://sp/x"]
    first, second = (docrag(sync, tmp_path, env) for _ in range(2))
    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    row, = json.loads(first.stdout)["ingested"]
    assert row["path"].endswith(f"/{NFC}.md.zst")
    assert "https://sp/x/cafe%CC%81.md" in (tmp_path / row["path"].join(["md/", ""])).with_name("manifest.tsv").read_text()
    assert json.loads(second.stdout)["unchanged"] == 1 and not json.loads(second.stdout)["ingested"]
