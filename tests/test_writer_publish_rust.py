"""`docrag add` writes the store docrag 0.4's `docrag-ingest add` wrote (tests/goldens/, recorded from it).

Each test runs its commands with a fake docmill that builds a DoclingDocument from the input (the real one too when
DOCRAG_DOCMILL names it) and compares the answers (exit code, stdout, error sentences) and the store with the
Python writer's, byte for byte: Markdown, manifests, originals and their permissions, the archive. Only what the
format says varies is masked: the store ID in `.docrag-owner`, the `.publication` token and lock-file owners.
Figures are compared by pixels (the Python exporter re-saved them through Pillow; docrag keeps docmill's PNG)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import REPO, docrag, jsonable, py_ingest, write_cfg

FAKE = r'''
import json
import sys
from pathlib import Path
from docling_core.types.doc import BoundingBox, DocItemLabel, DoclingDocument, ImageRef, ProvenanceItem, Size

_, command, src, *args = sys.argv
assert command == "convert" and args[:-1] == ["--to", "json", "--image-export-mode", "embedded", "-o"], sys.argv
data = Path(src).read_bytes()
if data.startswith(b"bad"):
    sys.exit("broken document")
if data.startswith(b"signal "):  # stop the writer mid-conversion, then hang until it kills us
    import os, signal, time
    (Path(os.environ["TMPDIR"]) / "docmill.pid").write_text(str(os.getpid()))
    os.kill(os.getppid(), getattr(signal, data.split()[1].decode()))
    time.sleep(60)
if data.startswith(b"{"):  # a DoclingDocument given as is, broken or not
    (Path(args[-1]) / (Path(src).stem + ".json")).write_bytes(data)
    sys.exit()
if data.startswith(b"%PDF") and b"%fake-pictures " in data:  # a real PDF naming its figures in a comment
    from docling_core.types.doc import CoordOrigin
    from PIL import Image
    spec = json.loads(data.split(b"%fake-pictures ", 1)[1].split(b"\n", 1)[0])
    doc = DoclingDocument(name=Path(src).stem)
    for page in range(1, spec["pages"] + 1):
        doc.add_page(page_no=page, size=Size(width=200, height=200))
    doc.add_heading(text="Figures", prov=ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0)))
    for i, (page, l, t, r, b, origin) in enumerate(spec["pictures"]):
        bbox = BoundingBox(l=l, t=t, r=r, b=b, coord_origin=CoordOrigin[origin])
        doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (120, 100), (40 * i, 80, 160)), dpi=72),
                        prov=ProvenanceItem(page_no=page, charspan=(0, 0), bbox=bbox))
    (Path(args[-1]) / (Path(src).stem + ".json")).write_text(json.dumps(doc.export_to_dict()))
    sys.exit()
text = data.decode("utf-8", "replace")
lines = [line.strip() for line in text.splitlines() if line.strip()]
doc = DoclingDocument(name=Path(src).stem)
paged = Path(src).suffix.lower() == ".pdf"
if paged:
    doc.add_page(page_no=1, size=Size(width=100, height=100))
prov = lambda: ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0)) if paged else None
doc.add_heading(text=lines[0] if lines else "Untitled", prov=prov())
for line in lines[1:]:
    doc.add_text(label=DocItemLabel.PARAGRAPH, text=line, prov=prov())
if "figure" in text:
    from PIL import Image
    image = Image.new("RGB", (120, 100), (len(data) % 256, 80, 160))
    doc.add_picture(image=ImageRef.from_pil(image, dpi=72))
# As docmill writes it: field aliases (`$ref`), not Python field names.
(Path(args[-1]) / (Path(src).stem + ".json")).write_text(json.dumps(doc.export_to_dict()))
'''


@pytest.fixture
def setup(tmp_path, env):
    program = tmp_path / "fake-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + FAKE)
    program.chmod(0o700)
    if os.name == "nt":  # Windows runs no shebang scripts: wrap the fake in a .cmd, as test_docmill.py does
        program = tmp_path / "fake-docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{tmp_path / "fake-docmill.py"}" %*')
    env["DOCRAG_DOCMILL"] = str(program)
    write_cfg(tmp_path)
    return tmp_path, env


@pytest.mark.skipif(not os.getenv("DOCRAG_DOCMILL"), reason="Set DOCRAG_DOCMILL to a real binary")
def test_real_docmill_conversions_match(setup, golden):
    tmp_path, env = setup
    env["DOCRAG_DOCMILL"] = os.environ["DOCRAG_DOCMILL"]
    docs = write(tmp_path / "docs", {
        "page.html": "<html><body><h1>Pump</h1><p>Flow <b>12</b> m3/h</p><ul><li>one</li><li>two</li></ul>"
                     "<table><tr><th>pin</th><th>V</th></tr><tr><td>GND</td><td>0</td></tr></table></body></html>",
        "notes.md": "# Notes\n\ntext\n",
        "stations.pdf": (REPO / "tests/fixtures/stations.pdf").read_bytes(),
    })
    r = both(tmp_path, env, golden, golden, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    same_stores(tmp_path, golden)


def add(tmp_path, env, writer, args):
    """`docrag add` into the store tmp_path/rs, or (writer "py", while recording) docrag-ingest into tmp_path/py."""
    store = tmp_path / writer
    roots = ["--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive"), "--no-index"]
    if writer == "py":
        return py_ingest(["add", *args, *roots], tmp_path, env)
    return docrag(["add", *args, *roots], tmp_path, env)


def answer(r, store: Path) -> dict:
    """What an add answers: exit code, stdout and its error sentences (the store's path masked)."""
    errors = [line.replace(str(store), "STORE") for line in r.stderr.splitlines() if "error:" in line]
    return {"code": r.returncode, "stdout": r.stdout, "errors": errors}


def both(tmp_path, env, golden, *args):
    """Run one add; it must answer as docrag-ingest did. Returns the run."""
    rs = add(tmp_path, env, "rs", list(args))
    golden.check(answer(rs, tmp_path / "rs"), lambda: answer(add(tmp_path, env, "py", list(args)), tmp_path / "py"),
                 normalize=portable)
    return rs


def portable(value):
    """On Windows, paths in messages use backslashes and file modes are not POSIX ones: compare what holds there."""
    if os.name != "nt":
        return value
    if isinstance(value, dict) and value.keys() >= {"code", "stdout", "errors"}:
        return json.loads(json.dumps(value).replace("\\\\\\\\", "/").replace("\\\\", "/"))
    if isinstance(value, dict):
        return {k: v[0] for k, v in value.items()}  # store trees: contents without modes
    return value


def pixels(path: Path):
    from PIL import Image

    with Image.open(path) as image:
        return image.size, image.convert("RGBA").tobytes()


def tree(root: Path) -> dict:
    """Every entry of a store with its contents, masking only what the format says varies."""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        mode = stat.S_IMODE(path.lstat().st_mode)
        if path.is_dir():
            out[rel] = ("dir", mode)
        elif path.name in (".publication", ".ingest.lock", ".owner.lock"):
            out[rel] = ("varies", mode)
        elif path.name == ".docrag-owner":
            out[rel] = (re.sub(rb"[0-9a-f]{32}", b"ID", path.read_bytes()), mode)
        elif path.suffix == ".png":
            out[rel] = (pixels(path), mode)
        else:
            out[rel] = (path.read_bytes(), mode)
    return out


def same_stores(tmp_path, golden):
    """The store the adds wrote is the one docrag-ingest wrote. Returns its tree."""
    rs = tree(tmp_path / "rs")
    golden.check(rs, lambda: tree(tmp_path / "py"), normalize=portable)
    return rs


def write(folder: Path, files: dict[str, str | bytes]) -> Path:
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return folder


ARGS = ["--vendor", "acme", "--tool", "widget"]


def test_a_folder_and_its_reruns_match(setup, golden):
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {
        "guide.html": "Install guide\nStep one\nStep two with a figure\n",
        "sub/api.html": "API reference\nGET /items\n",
        "r.html": "Report as HTML\n",
        "r.docx": "Report as Word\n",
        "scan.pdf": "Scanned PDF\nPage text\n",
        "notes.txt": "# Notes\nplain text\n",
        "table.csv": "a,b\n1,2\n",
        "readme.md": "# Read me\n\n## Section\ntext\n",
        "badé.txt": b"caf\xe9 latin-1\n# heading\n",
        ".hidden.txt": "skipped",
        "image.png": b"\x89PNG not added",
    })
    r = both(tmp_path, env, golden, str(docs), *ARGS, "--version", "1.0")
    assert r.returncode == 0, r.stderr
    results = json.loads(r.stdout)["results"]
    assert {x["path"] for x in results} >= {"docs/acme/widget/v1.0/r.html.md.zst", "docs/acme/widget/v1.0/r.docx.md.zst"}
    assert any("Invalid UTF-8" in x.get("warning", "") for x in results)
    store = same_stores(tmp_path, golden)
    assert any(k.endswith("guide_assets/fig_001.png") for k in store)
    # Unchanged: already ingested. Then --reconvert converts again.
    assert all(x["status"] == "already_ingested" for x in json.loads(both(tmp_path, env, golden, str(docs), *ARGS, "--version", "1.0").stdout)["results"])
    both(tmp_path, env, golden, str(docs / "guide.html"), *ARGS, "--version", "1.0", "--reconvert")
    same_stores(tmp_path, golden)


def test_versions_latest_replace_and_archive_match(setup, golden):
    tmp_path, env = setup
    one = write(tmp_path / "one", {"guide.html": "Guide v1\nfirst figure\n", "keep.txt": "kept\n"})
    two = write(tmp_path / "two", {"guide.html": "Guide v2\nsecond\n"})
    old = write(tmp_path / "old", {"guide.html": "Guide v0\n"})
    changed = write(tmp_path / "changed", {"guide.html": "Guide v1, corrected\n"})
    both(tmp_path, env, golden, str(one), *ARGS, "--version", "1")
    both(tmp_path, env, golden, str(two / "guide.html"), *ARGS, "--version", "2")
    both(tmp_path, env, golden, str(old / "guide.html"), *ARGS, "--version", "0", "--not-latest")
    store = same_stores(tmp_path, golden)
    manifest = store["md/docs/acme/widget/v1/manifest.tsv"][0].decode()
    assert "\tfalse\t" in manifest  # version 2 is the latest now
    # Different content at an existing version: exit 3 with the same message, then --replace archives the old one.
    r = both(tmp_path, env, golden, str(changed / "guide.html"), *ARGS, "--version", "1")
    assert r.returncode == 3 and "pass --replace" in r.stderr
    # docrag 0.5.1 departs from 0.4 here: the corrected version 1 doesn't become the latest again. All else is equal.
    def same_but_latest():
        ours, flags = tree(tmp_path / "rs"), [("\ttrue\t", "\t?\t"), ("\tfalse\t", "\t?\t")]
        theirs = golden.depart(lambda: tree(tmp_path / "py"))
        assert jsonable(portable(jsonable(ours)), flags) == jsonable(portable(theirs), flags)
        latest = [version for version in ("v0", "v1", "v2")
                  for row in ours[f"md/docs/acme/widget/{version}/manifest.tsv"][0].decode().splitlines()
                  if "/guide.md.zst\t" in row and "\ttrue\t" in row]
        assert latest == ["v2"]
        return ours

    replace = [str(changed / "guide.html"), *ARGS, "--version", "1", "--replace"]
    r = add(tmp_path, env, "rs", replace)
    was = golden.depart(lambda: answer(add(tmp_path, env, "py", replace), tmp_path / "py"))
    assert r.returncode == 0 and r.stdout == was["stdout"].replace('"is_latest": true', '"is_latest": false')
    store = same_but_latest()
    assert any(k.startswith("archive/docs/acme/widget/v1-") and k.endswith("/guide.html") for k in store)
    # A text file replacing a converted one in its slot retires the old figures.
    both(tmp_path, env, golden, str(one / "keep.txt"), *ARGS, "--version", "1", "--name", "guide.txt")
    same_but_latest()


def test_names_compression_and_errors_match(setup, golden):
    tmp_path, env = setup
    files = write(tmp_path / "in", {"a.html": "A\n", "b.md": "# B\n", "bad.html": "bad document\n", "x.zip": "PK",
                                    "Dup.txt": "x\n"})
    both(tmp_path, env, golden, str(files / "a.html"), *ARGS, "--version", "1", "--name", "sub/renamed.html")
    both(tmp_path, env, golden, str(files / "b.md"), *ARGS, "--version", "1", "--no-compress")
    r = both(tmp_path, env, golden, str(files / "bad.html"), *ARGS, "--version", "1")
    assert r.returncode == 1 and "broken document" in r.stderr
    both(tmp_path, env, golden, str(files / "a.html"), *ARGS, "--version", "1,2")
    both(tmp_path, env, golden, str(files / "a.html"), *ARGS, "--version", "1", "--category", "nope")
    both(tmp_path, env, golden, str(files / "missing.html"), *ARGS, "--version", "1")
    both(tmp_path, env, golden, str(files / "Dup.txt"), *ARGS, "--version", "1", "--name", "sub/renamed.HTML")
    both(tmp_path, env, golden, str(files / "a.html"), "--vendor", "bad/vendor", "--tool", "t", "--version", "1")
    # A failure before any one file is named speaks of "the add", a word users know.
    r = both(tmp_path, env, golden, str(files / "b.md"), str(files / "b.md"), *ARGS, "--version", "1")
    assert "Could not finish the add. Duplicate input paths." in r.stderr, r.stderr
    store = same_stores(tmp_path, golden)
    assert any(k.startswith("md/docs/acme/widget/v1/.plain-") for k in store)


def test_docrag_ingest_hands_over_to_docrag_add(tmp_path, env):
    """`docrag ingest` publishes with this program's own `docrag add`; the keys that chose docrag 0.4's Python
    writer are refused with a sentence saying what to do."""
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True)
    (tmp_path / "a.txt").write_text("# Hello\n")
    r = docrag(["ingest", "a.txt", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["results"][0]["status"] == "ingested"
    assert "\tHello\t" in (tmp_path / "md/docs/v/t/v1/manifest.tsv").read_text()
    for key, value in [("writer", '"rust"'), ("writer", '"python"'), ("ingest_command", '["docrag-ingest"]'),
                       ("converter", '"docmill"'), ("exporter", '"rust"'), ("indexer", '"python"')]:
        write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, extra=f"{key} = {value}")
        for args in (["ingest", "a.txt", "--vendor", "v", "--tool", "t", "--version", "2"], ["add", "a.txt",
                     "--vendor", "v", "--tool", "t", "--version", "2"], ["ls"]):
            r = docrag(args, tmp_path, env)
            assert r.returncode == 1, (key, args, r.stdout)
            assert f"Remove {key} from docrag.toml. docrag converts with docmill and writes and " \
                   "indexes the store itself since 0.5.0" in r.stderr, r.stderr
    assert not (tmp_path / "md/docs/v/t/v2").exists()
    # ingest_command under [paths], where 0.4 still moved it from.
    (tmp_path / "docrag.toml").write_text(f'[paths]\nmd_dir = {json.dumps(str(tmp_path / "md"))}\n'
                                          'ingest_command = ["docrag-ingest"]\n')
    r = docrag(["ls"], tmp_path, env)
    assert r.returncode == 1 and "Remove ingest_command from" in r.stderr, r.stderr


def test_writer_in_the_wrong_place_says_where_it_goes(tmp_path, env):
    """`writer` inside [paths] allows local writes beside other sources; above [paths] it chose 0.4's writer."""
    (tmp_path / "a.txt").write_text("# Hello\n")
    md = json.dumps(str(tmp_path / "md"))
    for text, message in [
        (f'allow_upload = true\n[paths]\nmd_dir = {md}\nwriter = "rust"\n', "Set writer in [paths] to true or false."),
        (f"allow_upload = true\nwriter = true\n[paths]\nmd_dir = {md}\n", "put writer = true in [paths]"),
    ]:
        (tmp_path / "docrag.toml").write_text(text)
        r = docrag(["ingest", "a.txt", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
        assert r.returncode == 1 and message in r.stderr, r.stderr


def broken_documents() -> dict[str, tuple[dict, bool]]:
    """Documents docling-core refuses on load or export, each with whether Python's reason has a fixed text."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel, TableCell, TableData

    d = DoclingDocument(name="x")
    d.add_heading(text="H")
    d.add_text(label=DocItemLabel.PARAGRAPH, text="p")
    cell = TableCell(text="c", start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0,
                     end_col_offset_idx=1)
    d.add_table(data=TableData(num_rows=1, num_cols=1, table_cells=[cell]))
    base = d.export_to_dict()

    def case(change) -> dict:
        doc = json.loads(json.dumps(base))
        change(doc)
        return doc

    deep = DoclingDocument(name="d")
    parent = None
    for _ in range(300):
        parent = deep.add_group(label=GroupLabel.SECTION, parent=parent)
    deep.add_text(label=DocItemLabel.PARAGRAPH, text="deep", parent=parent)
    return {
        # The council's case: the body lists #/texts/0, and there are no texts.
        "no-texts": (case(lambda x: x.update(texts=[], body={**x["body"], "children": [{"$ref": "#/texts/0"},
                                                                                      {"$ref": "#/tables/0"}]})
                          or x["tables"][0].update(captions=[])), True),
        "child": (case(lambda x: x["body"]["children"].append({"$ref": "#/texts/9"})), True),
        "collection": (case(lambda x: x["body"]["children"].append({"$ref": "#/foo/0"})), True),
        "parent": (case(lambda x: x["texts"][1].update(parent={"$ref": "#/groups/3"})), True),
        "wrong-parent": (case(lambda x: x["texts"][1].update(parent={"$ref": "#/texts/0"})), True),
        "caption": (case(lambda x: x["tables"][0]["captions"].append({"$ref": "#/texts/9"})), True),
        "footnote": (case(lambda x: x["tables"][0]["footnotes"].append({"$ref": "#/texts/9"})), True),
        "cell": (case(lambda x: x["tables"][0]["data"]["table_cells"][0].update(ref={"$ref": "#/groups/5"})), True),
        "pointer": (case(lambda x: x["body"]["children"].append({"$ref": "texts/0"})), False),
        "big-table": (case(lambda x: x["tables"][0]["data"].update(num_rows=100_001, num_cols=50)), True),
        # Council 2 #4: fields docling-core's model requires or types (every case: tests/test_export_rust.py).
        "no-text": (case(lambda x: x["texts"][1].pop("text")), False),
        "page-type": (case(lambda x: x["tables"][0].update(prov=[{"page_no": "one"}])), False),
        "extra-field": (case(lambda x: x["texts"][0].update(colour="red")), False),
        # Python stops with a RecursionError near 200 levels, Rust at 256 with its own sentence.
        "deep": (deep.export_to_dict(), False),
    }


def test_broken_conversions_are_refused_as_python_refuses(setup, golden):
    """docrag publishes no document docling-core refuses, and gives its reason: the fixed sentence Python wrapped
    in pydantic's field path and input where docling-core has one."""
    tmp_path, env = setup
    for name, (doc, exact) in broken_documents().items():
        files = write(tmp_path / "in", {f"{name}.html": json.dumps(doc)})
        rs = add(tmp_path, env, "rs", [str(files / f"{name}.html"), *ARGS, "--version", "1"])
        assert rs.returncode == 1 and f"Cannot convert {name}.html. Check the document and retry." in rs.stderr, \
            (name, rs.stderr)
        reason = rs.stderr.split("Check the document and retry. ", 1)[1].strip()

        def python():
            py = add(tmp_path, env, "py", [str(files / f"{name}.html"), *ARGS, "--version", "1"])
            assert py.returncode == 1 and f"Cannot convert {name}.html. Check the document and retry." in py.stderr
            return py.stderr.split("Check the document and retry. ", 1)[1].strip()

        py_reason = golden.check({"refused": True}, lambda: {"refused": True, "reason": python()},
                                 normalize=lambda v: {"refused": v["refused"]})["reason"]
        if exact:
            assert reason and reason.rstrip(".") in py_reason, (name, reason, py_reason)
    assert not list((tmp_path / "rs").rglob("manifest.tsv")) and not list((tmp_path / "rs").rglob("*.md*"))


def test_rust_writer_refuses_what_docling_core_repairs(setup):
    """docling-core quietly rewrote some documents as it read them; docrag refuses them with a reason instead of
    writing different Markdown (docmill writes none of them: every measured corpus converts)."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument

    tmp_path, env = setup
    d = DoclingDocument(name="x")
    d.add_heading(text="H")
    d.add_list_item(text="loose", parent=d.add_list_group())
    d.add_text(label=DocItemLabel.TEXT, text="a ", parent=d.add_inline_group())
    picture = d.add_picture()
    base = d.export_to_dict()
    loose = json.loads(json.dumps(base))
    group = loose["groups"][0]["self_ref"]
    item = next(t for t in loose["texts"] if t["label"] == "list_item")
    item["parent"] = {"$ref": "#/body"}
    loose["groups"][0]["children"] = []
    loose["body"]["children"] = [c for c in loose["body"]["children"] if c["$ref"] != group] + \
        [{"$ref": item["self_ref"]}]
    loose["groups"].pop(0)  # keep the references sound
    for g in loose["groups"]:
        g["self_ref"] = "#/groups/0"
        for c in g["children"]:
            next(t for t in loose["texts"] if t["self_ref"] == c["$ref"])["parent"] = {"$ref": "#/groups/0"}
    loose["body"]["children"] = [{"$ref": "#/groups/0"} if c["$ref"] == "#/groups/1" else c
                                 for c in loose["body"]["children"]]
    annotated = json.loads(json.dumps(base))
    annotated["pictures"][0]["annotations"] = [{"kind": "description", "text": "d", "provenance": "p"}]
    old = json.loads(json.dumps(base))
    old["version"] = "1.10.0"
    assert picture.self_ref == "#/pictures/0"
    cases = {"loose.html": (loose, "is not in a list"), "annotated.html": (annotated, "has annotations"),
             "old.html": (old, "uses schema 1.10.0")}
    files = write(tmp_path / "in", {name: json.dumps(doc) for name, (doc, _) in cases.items()})
    for name, (_, message) in cases.items():
        r = add(tmp_path, env, "rs", [str(files / name), *ARGS, "--version", "1"])
        assert r.returncode == 1 and message in r.stderr and "Report this document and this message" in r.stderr, \
            (name, r.stderr)


def test_image_links_in_code_match(setup, golden):
    """`![` shown in inline code or a code block, or an image Python leaves alone (a remote link, `![` that is no
    link), is stored as Python stores it, with Python's warnings (tests/test_writer_images_rust.py imports images)."""
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {
        "inline.md": "# Syntax\n\nWrite `![alt](fig.png)` to show a figure, or `![x](https://e.com/a.png)`.\n",
        "block.md": "# Block\n\n```markdown\n![one](a.png) and ![two](b.jpg \"t\")\n```\n\n    ![three](c.gif)\n",
        "remote.md": "# Remote\n\n![logo](https://example.com/logo.png) and ![root](/abs.png); press ![ to start.\n",
    })
    r = both(tmp_path, env, golden, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    rows = {Path(row["path"]).name: row for row in json.loads(r.stdout)["results"]}
    assert rows["inline.md.zst"]["warnings"] == [
        "Left image link fig.png in inline.md unchanged because it is inside code."]
    assert len(rows["block.md.zst"]["warnings"]) == 3 and "warnings" not in rows["remote.md.zst"]
    same_stores(tmp_path, golden)


def test_text_streams_into_the_store(setup, golden):
    """A text member is copied in pieces, as Python streams it: the stores match across piece boundaries (a long
    heading, characters split between pieces, invalid UTF-8), and the Rust writer's memory does not grow with it."""
    tmp_path, env = setup
    long_heading = "# " + "é" * 200_000 + "\n"
    data = (long_heading + "x" * 262_143 + "é€😀" * 70_000 + "\n").encode() + b"bad \xe2\x82 bytes\n# Last\n"
    docs = write(tmp_path / "docs", {"long.md": data, "notes.txt": b"\xff" + ("ü" * 300_000).encode()})
    r = both(tmp_path, env, golden, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    same_stores(tmp_path, golden)
    if os.name == "nt":
        return
    big = tmp_path / "big" / "big.txt"
    big.parent.mkdir()
    with big.open("wb") as f:
        for _ in range(256):
            f.write(b"y" * (1 << 20))  # 256 MiB on one line
    probe = ("import resource, subprocess, sys; subprocess.run(sys.argv[1:], check=True, stdout=subprocess.DEVNULL); "
             "print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)")
    from conftest import RUST
    out = subprocess.run([sys.executable, "-c", probe, str(RUST), "add", str(big), *ARGS, "--version", "3",
                          "--md", str(tmp_path / "rs/md"), "--raw", str(tmp_path / "rs/raw"), "--archive",
                          str(tmp_path / "rs/archive"), "--no-index"], cwd=tmp_path, env=env, capture_output=True,
                         text=True)
    assert out.returncode == 0, out.stderr
    peak = int(out.stdout) // (1024 if sys.platform == "darwin" else 1)  # KiB (macOS reports bytes)
    assert peak < 128 * 1024, peak  # well under the 256 MiB the file holds


def zip_bytes(members: dict[str, bytes]) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buffer.getvalue()


def tar_bytes(members: dict[str, bytes], kind: str) -> bytes:
    import io
    import tarfile

    import zstandard

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            t.addfile(info, io.BytesIO(data))
    raw = buffer.getvalue()
    if kind == "gz":
        import gzip

        return gzip.compress(raw, mtime=0)
    return zstandard.ZstdCompressor(write_checksum=True).compress(raw)


def test_archives_match(setup, golden):
    """Archives unpack into the batch as cli.py `_collect` does: members under the archive's folder, figures and
    unsupported files skipped, `--name` placing a single archive, and both writers refusing the same broken ones."""
    tmp_path, env = setup
    from conftest import png_bytes

    docs = write(tmp_path / "docs", {
        "manual.zip": zip_bytes({"intro.html": b"Intro\nwith a figure\n", "ref/api.txt": b"api\n",
                                 "ref/logo.png": png_bytes(), "skip.exe": b"MZ", ".DS_Store": b"x"}),
        "sub/notes.tar.gz": tar_bytes({"a.md": b"# A\n", "b/c.csv": b"x,y\n1,2\n"}, "gz"),
        "sub/more.tar.zst": tar_bytes({"z.txt": b"zst member\n"}, "zst"),
        "plain.txt": b"beside the archives\n",
    })
    r = both(tmp_path, env, golden, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    paths = {x["path"] for x in json.loads(r.stdout)["results"]}
    assert {"docs/acme/widget/v1/intro.md.zst", "docs/acme/widget/v1/ref/api.txt.zst",
            "docs/acme/widget/v1/sub/a.md.zst", "docs/acme/widget/v1/sub/b/c.csv.zst",
            "docs/acme/widget/v1/sub/z.txt.zst", "docs/acme/widget/v1/plain.txt.zst"} == paths
    same_stores(tmp_path, golden)
    # Rerun: already in the store. A single archive placed with --name, and two archives in one batch.
    r = both(tmp_path, env, golden, str(docs), *ARGS, "--version", "1")
    assert {x["status"] for x in json.loads(r.stdout)["results"]} == {"already_ingested"}
    both(tmp_path, env, golden, str(docs / "manual.zip"), *ARGS, "--version", "2", "--name", "deep/m.zip")
    both(tmp_path, env, golden, str(docs / "manual.zip"), str(docs / "sub/notes.tar.gz"), *ARGS, "--version", "3")
    store = same_stores(tmp_path, golden)
    assert "md/docs/acme/widget/v2/deep/intro.md.zst" in store
    # Broken, clashing and oversized archives fail the same way, before anything is published.
    bad = write(tmp_path / "bad", {
        "broken.zip": b"PK not a zip",
        "clash/x.zip": zip_bytes({"a.txt": b"1\n"}),
        "clash/a.txt": b"2\n",
        "slip.zip": zip_bytes({"../escape.txt": b"x\n"}),
    })
    for args in ([str(bad / "broken.zip")], [str(bad / "clash")], [str(bad / "slip.zip")]):
        r = both(tmp_path, env, golden, *args, *ARGS, "--version", "4")
        assert r.returncode == 1 and "error:" in r.stderr, r.stderr
    write_cfg(tmp_path, extra="max_archive_files = 2")
    r = both(tmp_path, env, golden, str(docs / "manual.zip"), *ARGS, "--version", "5")
    assert r.returncode == 1 and "(limits: 2 entries, 64 GB)" in r.stderr, r.stderr
    store = same_stores(tmp_path, golden)
    assert not any("/v4/" in k or "/v5/" in k for k in store)


def docmill_gone(env) -> bool:
    """The fake docmill that stopped the writer was killed (and reaped), not left running."""
    pid = int((Path(env["TMPDIR"]) / "docmill.pid").read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def no_leftovers(root: Path) -> bool:
    return not any(list(root.rglob(p)) for p in (".ingest-stage.*", ".stage-*", ".pending.json"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery")
@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGINT"])
def test_a_signal_stops_the_add_as_python_does(setup, golden, signal_name):
    """A signal during a conversion kills docmill, discards that document, keeps the ones published before it and
    reports them, then exits 1 with Python's message; a rerun skips what is stored."""
    import time

    tmp_path, env = setup
    src = write(tmp_path / "src", {**{f"{i}.md": f"# Doc {i}\n" for i in range(3)}, "stop.html": f"signal {signal_name}\n"})

    def run(w):
        start = time.monotonic()
        r = add(tmp_path, env, w, [str(src), *ARGS, "--version", "1"])
        assert time.monotonic() - start < 30 and docmill_gone(env), w
        assert no_leftovers(tmp_path / w), w
        message = "Add interrupted. Published 3 of 4 files. Rerunning the same command skips files already in the store."
        return {"code": r.returncode, "stdout": r.stdout, "message": message in r.stderr.splitlines()}

    rs = golden.check(run("rs"), lambda: run("py"))
    assert rs["code"] == 1 and rs["message"] and len(json.loads(rs["stdout"])["results"]) == 3
    same_stores(tmp_path, golden)
    (src / "stop.html").unlink()
    r = both(tmp_path, env, golden, str(src), *ARGS, "--version", "1")
    assert [x["status"] for x in json.loads(r.stdout)["results"]] == ["already_ingested"] * 3


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery")
def test_a_signal_removes_the_registered_stage(setup):
    """As docrag-ingest: the stage registered for docrag's timeout cleanup is removed by the writer itself."""
    import io
    import zipfile

    tmp_path, env = setup
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("slow.html", "signal SIGTERM\n")
    (tmp_path / "upload.zip").write_bytes(buffer.getvalue())
    job = tmp_path / "job"
    job.mkdir()
    r = add(tmp_path, dict(env, DOCRAG_WRITER_TMP=str(job)), "rs", [str(tmp_path / "upload.zip"), *ARGS, "--version", "1"])
    assert r.returncode == 1 and "Add interrupted. Published 0 of 1 files." in r.stderr, r.stderr
    assert json.loads(r.stdout) == {"results": []}
    assert not (job / "stage").exists() and docmill_gone(env) and no_leftovers(tmp_path / "rs")


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery")
def test_a_signal_waits_for_the_publication_in_progress(setup):
    """Signals sent over and over while a group of documents is prepared: the group prepared so far publishes
    with one journal (as Python's flush does), so the store, the results and the message agree, nothing is left
    half-written, and a rerun adds the rest."""
    import signal
    import subprocess
    import threading
    import time

    from conftest import RUST

    tmp_path, env = setup
    src = write(tmp_path / "src", {f"{i:03}.txt": f"text {i}\n" for i in range(300)})
    store = tmp_path / "rs"
    roots = ["--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive"), "--no-index"]
    run = subprocess.Popen([str(RUST), "add", str(src), *ARGS, "--version", "1", *roots], cwd=tmp_path, env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    output = {}
    reader = threading.Thread(target=lambda: output.update(zip(("out", "err"), run.communicate())))
    reader.start()
    manifest = store / "md/docs/acme/widget/v1/manifest.tsv"
    folder = manifest.parent
    deadline = time.monotonic() + 60
    # Two stages: the first document of the group is prepared.
    while (run.poll() is None and time.monotonic() < deadline
           and len(list(folder.glob(".ingest-stage.*")) if folder.is_dir() else []) < 2):
        time.sleep(0.0005)
    while run.poll() is None:
        run.send_signal(signal.SIGTERM)
        time.sleep(0.0005)
    reader.join()
    out, err = output["out"], output["err"]
    assert run.returncode == 1, err
    results = json.loads(out)["results"]
    published = len(results)
    assert 0 < published < 300 and f"Add interrupted. Published {published} of 300 files." in err, err
    rows = manifest.read_text().splitlines()[1:]
    assert len(rows) == published and no_leftovers(store)
    assert {r["path"] for r in results} == {row.split("\t")[0] for row in rows}
    rerun = add(tmp_path, env, "rs", [str(src), *ARGS, "--version", "1"])
    statuses = [x["status"] for x in json.loads(rerun.stdout)["results"]]
    assert rerun.returncode == 0 and statuses.count("already_ingested") == published and len(statuses) == 300
