"""The Rust writer's add (`docrag writer-add`, writer = "rust") writes the store `docrag-ingest add` writes.

Each test runs the same commands against two stores, one per writer, with the same converter (a fake docmill that
builds a DoclingDocument from the input; the real one too when DOCRAG_DOCMILL names it), and compares the stores
byte for byte: Markdown, manifests, originals and their permissions, the archive. Only what the format says varies
is masked: the store ID in `.docrag-owner`, the `.publication` token and lock-file owners. Figures are compared by
pixels (the Python exporter re-saves them through Pillow; the Rust one keeps docmill's PNG)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import REPO, docrag, ingest, write_cfg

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
    write_cfg(tmp_path, extra='converter = "docmill"', ingest_command=None)
    return tmp_path, env


@pytest.mark.skipif(not os.getenv("DOCRAG_DOCMILL"), reason="Set DOCRAG_DOCMILL to a real binary")
def test_real_docmill_conversions_match(setup):
    tmp_path, env = setup
    env["DOCRAG_DOCMILL"] = os.environ["DOCRAG_DOCMILL"]
    docs = write(tmp_path / "docs", {
        "page.html": "<html><body><h1>Pump</h1><p>Flow <b>12</b> m3/h</p><ul><li>one</li><li>two</li></ul>"
                     "<table><tr><th>pin</th><th>V</th></tr><tr><td>GND</td><td>0</td></tr></table></body></html>",
        "notes.md": "# Notes\n\ntext\n",
        "stations.pdf": (REPO / "tests/fixtures/stations.pdf").read_bytes(),
    })
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    same_stores(tmp_path)


def stores(tmp_path):
    return {"py": tmp_path / "py", "rs": tmp_path / "rs"}


def add(tmp_path, env, writer, args):
    store = tmp_path / writer
    roots = ["--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive"), "--no-index"]
    if writer == "py":
        return ingest(["add", *args, *roots], tmp_path, env)
    return docrag(["writer-add", *args, *roots], tmp_path, env)


def both(tmp_path, env, *args, writers=("py", "rs")):
    """Run one add with each writer; both must answer the same way."""
    runs = {w: add(tmp_path, env, w, list(args)) for w in writers}
    py, rs = runs[writers[0]], runs[writers[1]]
    assert (py.returncode, py.stdout) == (rs.returncode, rs.stdout), (py.stderr, rs.stderr)
    errors = [[line.replace(str(tmp_path / w), "STORE") for line in r.stderr.splitlines() if "error:" in line]
              for w, r in runs.items()]
    assert errors[0] == errors[1], (py.stderr, rs.stderr)
    return py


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


def same_stores(tmp_path):
    py, rs = (tree(p) for p in stores(tmp_path).values())
    assert py.keys() == rs.keys()
    for key in py:
        assert py[key] == rs[key], key
    return py


def write(folder: Path, files: dict[str, str | bytes]) -> Path:
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return folder


ARGS = ["--vendor", "acme", "--tool", "widget"]


def test_a_folder_and_its_reruns_match(setup):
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
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1.0")
    assert r.returncode == 0, r.stderr
    results = json.loads(r.stdout)["results"]
    assert {x["path"] for x in results} >= {"docs/acme/widget/v1.0/r.html.md.zst", "docs/acme/widget/v1.0/r.docx.md.zst"}
    assert any("Invalid UTF-8" in x.get("warning", "") for x in results)
    store = same_stores(tmp_path)
    assert any(k.endswith("guide_assets/fig_001.png") for k in store)
    # Unchanged: already ingested. Then --reconvert converts again.
    assert all(x["status"] == "already_ingested" for x in json.loads(both(tmp_path, env, str(docs), *ARGS, "--version", "1.0").stdout)["results"])
    both(tmp_path, env, str(docs / "guide.html"), *ARGS, "--version", "1.0", "--reconvert")
    same_stores(tmp_path)


def test_versions_latest_replace_and_archive_match(setup):
    tmp_path, env = setup
    one = write(tmp_path / "one", {"guide.html": "Guide v1\nfirst figure\n", "keep.txt": "kept\n"})
    two = write(tmp_path / "two", {"guide.html": "Guide v2\nsecond\n"})
    old = write(tmp_path / "old", {"guide.html": "Guide v0\n"})
    changed = write(tmp_path / "changed", {"guide.html": "Guide v1, corrected\n"})
    both(tmp_path, env, str(one), *ARGS, "--version", "1")
    both(tmp_path, env, str(two / "guide.html"), *ARGS, "--version", "2")
    both(tmp_path, env, str(old / "guide.html"), *ARGS, "--version", "0", "--not-latest")
    store = same_stores(tmp_path)
    manifest = store["md/docs/acme/widget/v1/manifest.tsv"][0].decode()
    assert "\tfalse\t" in manifest  # version 2 is the latest now
    # Different content at an existing version: exit 3 with the same message, then --replace archives the old one.
    r = both(tmp_path, env, str(changed / "guide.html"), *ARGS, "--version", "1")
    assert r.returncode == 3 and "pass --replace" in r.stderr
    both(tmp_path, env, str(changed / "guide.html"), *ARGS, "--version", "1", "--replace")
    store = same_stores(tmp_path)
    assert any(k.startswith("archive/docs/acme/widget/v1-") and k.endswith("/guide.html") for k in store)
    # A text file replacing a converted one in its slot retires the old figures.
    both(tmp_path, env, str(one / "keep.txt"), *ARGS, "--version", "1", "--name", "guide.txt")
    same_stores(tmp_path)


def test_names_compression_and_errors_match(setup):
    tmp_path, env = setup
    files = write(tmp_path / "in", {"a.html": "A\n", "b.md": "# B\n", "bad.html": "bad document\n", "x.zip": "PK",
                                    "Dup.txt": "x\n"})
    both(tmp_path, env, str(files / "a.html"), *ARGS, "--version", "1", "--name", "sub/renamed.html")
    both(tmp_path, env, str(files / "b.md"), *ARGS, "--version", "1", "--no-compress")
    r = both(tmp_path, env, str(files / "bad.html"), *ARGS, "--version", "1")
    assert r.returncode == 1 and "broken document" in r.stderr
    both(tmp_path, env, str(files / "a.html"), *ARGS, "--version", "1,2")
    both(tmp_path, env, str(files / "a.html"), *ARGS, "--version", "1", "--category", "nope")
    both(tmp_path, env, str(files / "missing.html"), *ARGS, "--version", "1")
    both(tmp_path, env, str(files / "Dup.txt"), *ARGS, "--version", "1", "--name", "sub/renamed.HTML")
    both(tmp_path, env, str(files / "a.html"), "--vendor", "bad/vendor", "--tool", "t", "--version", "1")
    # A failure before any one file is named speaks of "the add", a word users know.
    r = both(tmp_path, env, str(files / "b.md"), str(files / "b.md"), *ARGS, "--version", "1")
    assert "Could not finish the add. Duplicate input paths." in r.stderr, r.stderr
    store = same_stores(tmp_path)
    assert any(k.startswith("md/docs/acme/widget/v1/.plain-") for k in store)


def test_writers_continue_each_others_store(setup):
    """Python, then Rust, then Python on one store gives the store Python alone writes."""
    tmp_path, env = setup
    inputs = [write(tmp_path / f"in{i}", {"guide.html": f"Guide {i}\nwith a figure\n", "n.txt": f"{i}\n"}) for i in range(3)]
    for i, folder in enumerate(inputs):
        assert add(tmp_path, env, "py", [str(folder), *ARGS, "--version", str(i)]).returncode == 0
        # The mixed store ("rs" here) has version 1 written by Rust, the others by Python.
        writer = "rs" if i == 1 else "py"
        roots = ["--md", str(tmp_path / "rs/md"), "--raw", str(tmp_path / "rs/raw"),
                 "--archive", str(tmp_path / "rs/archive"), "--no-index"]
        args = [str(folder), *ARGS, "--version", str(i), *roots]
        r = docrag(["writer-add", *args], tmp_path, env) if writer == "rs" else ingest(["add", *args], tmp_path, env)
        assert r.returncode == 0, r.stderr
    same_stores(tmp_path)


def test_docrag_ingest_hands_over_to_the_rust_writer(tmp_path, env):
    """writer = "rust": `docrag ingest` runs `docrag writer-add`, never docrag-ingest."""
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, ingest_command=["false"],
              extra='writer = "rust"')
    (tmp_path / "a.txt").write_text("# Hello\n")
    r = docrag(["ingest", "a.txt", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["results"][0]["status"] == "ingested"
    assert "\tHello\t" in (tmp_path / "md/docs/v/t/v1/manifest.tsv").read_text()
    # Both programs accept the key, and only its two values.
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, extra='writer = "java"')
    r = docrag(["ingest", "a.txt", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
    assert r.returncode == 1 and "Set writer to python or rust." in r.stderr
    from docrag_ingest import cli

    cli.validate_config({"writer": "rust"})
    with pytest.raises(ValueError, match="Set writer to python or rust"):
        cli.validate_config({"writer": "java"})


def test_writer_in_the_other_place_says_where_it_goes(tmp_path, env):
    """`writer` above [paths] picks the program, inside [paths] allows local writes: each in the other's place gets
    an error that points to the right one, from both programs."""
    from docrag_ingest import cli

    (tmp_path / "a.txt").write_text("# Hello\n")
    md = json.dumps(str(tmp_path / "md"))
    for text, cfg, message in [
        (f'allow_upload = true\n[paths]\nmd_dir = {md}\nwriter = "rust"\n',
         {"paths": {"md_dir": "md", "writer": "rust"}}, 'put writer = "rust" above [paths]'),
        (f"allow_upload = true\nwriter = true\n[paths]\nmd_dir = {md}\n",
         {"writer": True, "paths": {"md_dir": "md"}}, "put writer = true in [paths]"),
    ]:
        (tmp_path / "docrag.toml").write_text(text)
        r = docrag(["ingest", "a.txt", "--vendor", "v", "--tool", "t", "--version", "1"], tmp_path, env)
        assert r.returncode == 1 and message in r.stderr, r.stderr
        with pytest.raises(ValueError, match=re.escape(message)):
            cli.validate_config(cfg)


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


def test_broken_conversions_are_refused_as_python_refuses(setup):
    """Neither writer publishes a document docling-core refuses, and both give its reason."""
    tmp_path, env = setup
    for name, (doc, exact) in broken_documents().items():
        files = write(tmp_path / "in", {f"{name}.html": json.dumps(doc)})
        runs = {w: add(tmp_path, env, w, [str(files / f"{name}.html"), *ARGS, "--version", "1"]) for w in ("py", "rs")}
        for r in runs.values():
            assert r.returncode == 1 and f"Cannot convert {name}.html. Check the document and retry." in r.stderr, \
                (name, r.stderr)
        reason = {w: r.stderr.split("Check the document and retry. ", 1)[1].strip() for w, r in runs.items()}
        if exact:
            # Python adds pydantic's field path and input around docling-core's sentence.
            assert reason["rs"] and reason["rs"].rstrip(".") in reason["py"], (name, reason)
    for store in stores(tmp_path).values():
        assert not list(store.rglob("manifest.tsv")) and not list(store.rglob("*.md*"))


def test_rust_writer_refuses_what_it_cannot_do_yet(setup):
    tmp_path, env = setup
    files = write(tmp_path / "in", {"pics.md": "# P\n![x](a.png)\n"})
    for args, message in [
        ([str(files / "pics.md")], "links images"),
    ]:
        r = add(tmp_path, env, "rs", [*args, *ARGS, "--version", "1"])
        assert r.returncode == 1 and message in r.stderr, r.stderr
    assert not list((tmp_path / "rs").rglob("manifest.tsv"))


def test_rust_writer_refuses_what_docling_core_repairs(setup):
    """docling-core quietly rewrites some documents as it reads them; the Rust writer refuses them with a reason
    instead of writing different Markdown, and Python still adds them."""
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
        assert r.returncode == 1 and message in r.stderr and 'writer = "python"' in r.stderr, (name, r.stderr)
        r = add(tmp_path, env, "py", [str(files / name), *ARGS, "--version", "1"])
        assert r.returncode == 0, (name, r.stderr)


def test_image_links_in_code_match(setup):
    """`![` shown in inline code or a code block, or an image Python leaves alone (a remote link, `![` that is no
    link), is stored as Python stores it, with Python's warnings; a prose link into the folder, a reference-style
    image and alt text across lines are refused."""
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {
        "inline.md": "# Syntax\n\nWrite `![alt](fig.png)` to show a figure, or `![x](https://e.com/a.png)`.\n",
        "block.md": "# Block\n\n```markdown\n![one](a.png) and ![two](b.jpg \"t\")\n```\n\n    ![three](c.gif)\n",
        "remote.md": "# Remote\n\n![logo](https://example.com/logo.png) and ![root](/abs.png); press ![ to start.\n",
    })
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    rows = {Path(row["path"]).name: row for row in json.loads(r.stdout)["results"]}
    assert rows["inline.md.zst"]["warnings"] == [
        "Left image link fig.png in inline.md unchanged because it is inside code."]
    assert len(rows["block.md.zst"]["warnings"]) == 3 and "warnings" not in rows["remote.md.zst"]
    same_stores(tmp_path)
    refused = write(tmp_path / "refused", {"prose.md": "See ![x](a.png).\n", "ref.md": "`code` ![x][ref]\n",
                                           "alt.md": "![first\nsecond](a.png)\n"})
    for name in ("prose.md", "ref.md", "alt.md"):
        r = add(tmp_path, env, "rs", [str(refused / name), *ARGS, "--version", "2"])
        assert r.returncode == 1 and "links images, which the Rust writer cannot import yet" in r.stderr, name


def test_text_streams_into_the_store(setup):
    """A text member is copied in pieces, as Python streams it: the stores match across piece boundaries (a long
    heading, characters split between pieces, invalid UTF-8), and the Rust writer's memory does not grow with it."""
    tmp_path, env = setup
    long_heading = "# " + "é" * 200_000 + "\n"
    data = (long_heading + "x" * 262_143 + "é€😀" * 70_000 + "\n").encode() + b"bad \xe2\x82 bytes\n# Last\n"
    docs = write(tmp_path / "docs", {"long.md": data, "notes.txt": b"\xff" + ("ü" * 300_000).encode()})
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    same_stores(tmp_path)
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
    out = subprocess.run([sys.executable, "-c", probe, str(RUST), "writer-add", str(big), *ARGS, "--version", "3",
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


def test_archives_match(setup):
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
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    paths = {x["path"] for x in json.loads(r.stdout)["results"]}
    assert {"docs/acme/widget/v1/intro.md.zst", "docs/acme/widget/v1/ref/api.txt.zst",
            "docs/acme/widget/v1/sub/a.md.zst", "docs/acme/widget/v1/sub/b/c.csv.zst",
            "docs/acme/widget/v1/sub/z.txt.zst", "docs/acme/widget/v1/plain.txt.zst"} == paths
    same_stores(tmp_path)
    # Rerun: already in the store. A single archive placed with --name, and two archives in one batch.
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert {x["status"] for x in json.loads(r.stdout)["results"]} == {"already_ingested"}
    both(tmp_path, env, str(docs / "manual.zip"), *ARGS, "--version", "2", "--name", "deep/m.zip")
    both(tmp_path, env, str(docs / "manual.zip"), str(docs / "sub/notes.tar.gz"), *ARGS, "--version", "3")
    store = same_stores(tmp_path)
    assert "md/docs/acme/widget/v2/deep/intro.md.zst" in store
    # Broken, clashing and oversized archives fail the same way, before anything is published.
    bad = write(tmp_path / "bad", {
        "broken.zip": b"PK not a zip",
        "clash/x.zip": zip_bytes({"a.txt": b"1\n"}),
        "clash/a.txt": b"2\n",
        "slip.zip": zip_bytes({"../escape.txt": b"x\n"}),
    })
    for args in ([str(bad / "broken.zip")], [str(bad / "clash")], [str(bad / "slip.zip")]):
        r = both(tmp_path, env, *args, *ARGS, "--version", "4")
        assert r.returncode == 1 and "error:" in r.stderr, r.stderr
    write_cfg(tmp_path, extra='converter = "docmill"\nmax_archive_files = 2', ingest_command=None)
    r = both(tmp_path, env, str(docs / "manual.zip"), *ARGS, "--version", "5")
    assert r.returncode == 1 and "(limits: 2 entries, 64 GB)" in r.stderr, r.stderr
    store = same_stores(tmp_path)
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
def test_a_signal_during_the_index_refresh_is_reported(tmp_path, env):
    """As docrag-ingest, whose signal raises KeyboardInterrupt inside the refresh: the documents stay stored, the
    refresh (`docrag-ingest index` here) is stopped, no results are printed and the add exits 1 with the message."""
    import time

    indexer = tmp_path / "fake-index.py"
    indexer.write_text(f"#!{sys.executable}\nimport os, signal, sys, time\nfrom pathlib import Path\n"
                       "Path(os.environ['TMPDIR'], 'docmill.pid').write_text(str(os.getpid()))\n"
                       "os.kill(os.getppid(), signal.SIGTERM)\ntime.sleep(60)\n")
    indexer.chmod(0o700)
    cfg = write_cfg(tmp_path, md=tmp_path / "store/md", search=True, ingest_command=[str(indexer)],
                    extra='writer = "rust"\nindexer = "python"')
    docs = write(tmp_path / "in", {"a.txt": "text\n"})
    start = time.monotonic()
    r = docrag(["writer-add", str(docs), *ARGS, "--version", "1"], cfg, env)
    assert time.monotonic() - start < 30 and docmill_gone(env)
    assert r.returncode == 1 and r.stdout == "", r.stdout + r.stderr
    assert "Add interrupted. Rerun the command to skip published files." in r.stderr.splitlines()
    assert (tmp_path / "store/md/docs/acme/widget/v1/a.txt.zst").is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery")
@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGINT"])
def test_a_signal_stops_the_add_as_python_does(setup, signal_name):
    """A signal during a conversion kills docmill, discards that document, keeps the ones published before it and
    reports them, then exits 1 with Python's message; a rerun skips what is stored."""
    import time

    tmp_path, env = setup
    src = write(tmp_path / "src", {**{f"{i}.md": f"# Doc {i}\n" for i in range(3)}, "stop.html": f"signal {signal_name}\n"})
    runs = {}
    for w in ("py", "rs"):
        start = time.monotonic()
        runs[w] = add(tmp_path, env, w, [str(src), *ARGS, "--version", "1"])
        assert time.monotonic() - start < 30 and docmill_gone(env), w
        assert no_leftovers(tmp_path / w), w
    py, rs = runs["py"], runs["rs"]
    assert (py.returncode, py.stdout) == (rs.returncode, rs.stdout) and rs.returncode == 1
    assert len(json.loads(rs.stdout)["results"]) == 3
    message = "Add interrupted. Published 3 of 4 files. Rerunning the same command skips files already in the store."
    assert message in py.stderr.splitlines() and message in rs.stderr.splitlines(), (py.stderr, rs.stderr)
    same_stores(tmp_path)
    (src / "stop.html").unlink()
    r = both(tmp_path, env, str(src), *ARGS, "--version", "1")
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
    run = subprocess.Popen([str(RUST), "writer-add", str(src), *ARGS, "--version", "1", *roots], cwd=tmp_path, env=env,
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
