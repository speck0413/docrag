"""The opt-in Rust exporter (`docrag export-md`, exporter = "rust") writes the same Markdown as the Python one.

Fixtures are small DoclingDocument graphs (tests/fixtures/export, from scripts/make_export_fixtures.py); the Python
exporter on docling-core is the reference."""

import json
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from conftest import REPO, RUST, docrag, ingest, write_cfg
from docrag_ingest import cli, ingest as pipeline, store

FIXTURES = REPO / "tests" / "fixtures" / "export"


def load(name: str):
    from docling_core.types.doc import DoclingDocument

    return DoclingDocument.load_from_json(FIXTURES / f"{name}.json")


def pixels(path: Path) -> tuple:
    from PIL import Image

    with Image.open(path) as img:
        return img.size, img.mode, img.tobytes()


def both(tmp_path: Path, name: str, ocr_words: bool, md_name: str = "sub/a b.md.zst") -> tuple[str, str, Path, Path]:
    py_stage, rs_stage = tmp_path / "py", tmp_path / "rs"
    with ExitStack() as stack:
        py = pipeline._export(load(name), py_stage, md_name, None, stack, "", "", ocr_words=ocr_words)
        rs = pipeline._export_rust(load(name), rs_stage, md_name, None, stack, ocr_words=ocr_words)
    return py, rs, py_stage, rs_stage


@pytest.mark.parametrize("ocr_words", [False, True])
@pytest.mark.parametrize("name", ["paged", "flat", "lists", "nested", "stations"])
def test_rust_export_matches_python(tmp_path, monkeypatch, name, ocr_words):
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    py, rs, py_stage, rs_stage = both(tmp_path, name, ocr_words)
    assert rs == py
    figures = sorted(p.relative_to(py_stage) for p in py_stage.rglob("*.png"))
    assert figures == sorted(p.relative_to(rs_stage) for p in rs_stage.rglob("*.png"))
    for figure in figures:
        assert pixels(py_stage / figure) == pixels(rs_stage / figure)


def test_table_digits_beyond_ascii_align_as_in_python(tmp_path, monkeypatch):
    """tabulate right-aligns a column Python's float() reads, and float() reads every Unicode decimal digit."""
    from docling_core.types.doc import DoclingDocument, TableCell, TableData

    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    rows = [["name", "value", "mixed"], ["a", "١٢٣", "1٢"], ["bb", "4", "x"], ["c", "٤٥", "۳_۴"], ["d", "１０", "߁"]]
    cells = [TableCell(text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                       end_col_offset_idx=c + 1, column_header=r == 0)
             for r, row in enumerate(rows) for c, text in enumerate(row)]
    doc = DoclingDocument(name="digits")
    doc.add_table(data=TableData(num_rows=len(rows), num_cols=3, table_cells=cells))
    with ExitStack() as stack:
        py = pipeline._export(doc, tmp_path / "py", "a.md", None, stack, "", "", ocr_words=False)
        rs = pipeline._export_rust(doc, tmp_path / "rs", "a.md", None, stack, ocr_words=False)
    assert rs == py
    assert "|     ١٢٣ |" in py  # right-aligned as a number


def test_fixtures_cover_the_layout(tmp_path, monkeypatch):
    """The cases the fixtures exist for, so a regenerated fixture cannot quietly drop one."""
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    paged, _, stage, _ = both(tmp_path, "paged", True)
    assert paged.startswith("## Figures\n\n![fig_005](<a%20b_assets/fig_005.png>)\n\n<!-- page: 1 -->\n\n")
    assert "\n\n<!-- page: 2 -->\n\n\n\n<!-- page: 3 -->\n\n" in paged  # an empty page keeps its marker
    assert "\n\nFigure 1 [pump] curve\n\n![fig_002 (p.1): Figure 1 \\[pump\\] curve](<a%20b_assets/fig_002.png>)\n" \
           "> [text in figure, read by OCR: P1 · flow m3/h]\n" in paged  # the caption without bold or hyperlink
    assert "1. First step\n2. Second step\n3. A plain note\n- A bullet" in paged  # mixed enumeration
    # A footnote sits in the body before its table, but is written after it, plain and with its line break.
    assert "| GND   |       0 |\n\nNote\\_1: at 25 °C\nmeasured\n\n" in paged and paged.count("Note\\_1") == 1
    assert "echo '<!-- page: 2 -->'" in paged and paged.count("<!-- page: 2 -->") == 2
    assert "## Figures\n\n![fig_001 (p.1)](<a%20b_assets/fig_001.png>)\n\n\n<!-- page: 2 -->" in paged  # furniture
    assert "fig_003" not in paged and not (stage / "a b_assets" / "fig_003.png").exists()  # 40 px: skipped
    flat, _, _, _ = both(tmp_path / "flat", "flat", False)
    assert "\n\nDiagram one\nwith\\_two lines\n\n" in flat and "- a) a) lettered\n2. unmarked\n" in flat
    assert flat.endswith("\n\n## Figures\n\n![fig_002](<a%20b_assets/fig_002.png>)\n")
    # Blocks inside a list item: indented to the item's content column, with a blank line before the next item.
    lists, _, _, _ = both(tmp_path / "lists", "lists", False)
    assert "- Start the pool:\n\n  ```\n  SQL> execute start_pool;\n    indented\n  ```\n\n- A plain item\n" in lists
    assert "\n  - sub one\n  - sub two\n\n    ```\n    deep code\n    ```\n\n  A closing paragraph  \n" in lists
    assert "10. Tenth\n\n    ```\n    ten\n    ```\n\n- b) Lettered\n\n  Lettered body.\n\n3. \n   ```\n" in lists
    # A table in a table cell is flattened to its cells' text, unescaped and without its caption.
    assert "| range    | Index options:  min max both_required both_required |" in lists and "Range options" not in lists
    # Blocks directly in a nested list are indented to its level; a sub-list after a table is no empty item.
    nested, _, _, _ = both(tmp_path / "nested", "nested", False)
    assert "- options\n    Encryption options\n\n    | Option " in nested
    assert "| algorithm | string |\n        - AEAD\\_DETERMINISTIC\n        - AEAD\\_RANDOM\n    ```\n    aws: {\n" in nested
    assert "1. Build it with one of:\n    - generic\n        ```\n        ./configure --with-pdo-odbc=generic\n\n" \
           "        # done\n        ```" in nested


def test_rust_zst_matches_the_store(tmp_path):
    out = tmp_path / "x.md.zst"
    r = subprocess.run([RUST, "export-md", FIXTURES / "paged.json", "--stage", tmp_path, "--name", "x.md.zst",
                        "--out", out], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    import zstandard

    text = zstandard.ZstdDecompressor().decompress(out.read_bytes(), max_output_size=1 << 20)
    store.stage_markdown(tmp_path / "py.md.zst", text, "x.md", True)
    assert (tmp_path / "py.md.zst").read_bytes() == out.read_bytes()


def test_figure_text_from_the_pdf_is_passed_in(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    monkeypatch.setattr(pipeline, "_figure_text", lambda pdf, pic, cache, stack: "VIN · GND" if pic.prov else "")
    py, rs, _, _ = both(tmp_path, "paged", True)
    assert rs == py and "> [text in figure, from the PDF: VIN · GND]" in rs
    assert "read by OCR" not in rs  # the PDF's own words win over OCR


def fake_docmill(tmp_path: Path, graph: Path) -> Path:
    program = tmp_path / "fake_docmill.py"
    program.write_text(f"""#!{sys.executable}
import shutil, sys
from pathlib import Path
_, command, src, *args = sys.argv
shutil.copyfile({str(graph)!r}, Path(args[-1]) / (Path(src).stem + '.json'))
""")
    if os.name == "nt":
        exe = tmp_path / "fake_docmill.cmd"
        exe.write_text(f'@"{sys.executable}" "{program}" %*')
        return exe
    program.chmod(0o700)
    return program


@pytest.mark.parametrize("through_rust", [False, True])
def test_exporter_rust_builds_the_same_store(tmp_path, env, through_rust):
    """`exporter = "rust"` in docrag.toml: the stored Markdown and figures match a store built the default way."""
    env = dict(env, DOCRAG_DOCMILL=str(fake_docmill(tmp_path, FIXTURES / "paged.json")))
    if not through_rust:
        env["DOCRAG_BIN"] = str(RUST)  # `docrag ingest` passes its own path to the writer
    stores = {}
    for exporter in ("python", "rust"):
        folder = tmp_path / exporter
        write_cfg(folder, md=folder / "md", allow_upload=True,
                  extra=f'converter = "docmill"\nexporter = "{exporter}"')
        (folder / "manual.html").write_text("original")
        args = ["manual.html", "--vendor", "v", "--tool", "t", "--version", "1"]
        r = docrag(["ingest", *args], folder, env) if through_rust else ingest(["add", *args], folder, env)
        assert r.returncode == 0, r.stderr
        stores[exporter] = folder / "md"
    files = {k: sorted(p.relative_to(v) for p in v.rglob("*") if p.is_file() and p.name != "manifest.tsv"
                       and not p.name.startswith(".")) for k, v in stores.items()}
    assert files["python"] == files["rust"] and any(p.suffix == ".zst" for p in files["rust"])
    for rel in files["rust"]:
        a, b = stores["python"] / rel, stores["rust"] / rel
        assert (pixels(a) == pixels(b)) if rel.suffix == ".png" else (a.read_bytes() == b.read_bytes()), rel
    assert docrag(["grep", "Second step", "--md", str(stores["rust"])], tmp_path, env).stdout


def test_exporter_rejections(tmp_path, env, monkeypatch):
    with pytest.raises(ValueError, match="Set exporter to python or rust"):
        cli.validate_config({"exporter": "perl"})
    write_cfg(tmp_path, md=tmp_path / "md", extra='exporter = "perl"')
    r = docrag(["ls"], tmp_path, env)
    assert r.returncode == 1 and "Set exporter to python or rust." in r.stderr
    write_cfg(tmp_path, md=tmp_path / "md", extra='exporter = "rust"')
    (tmp_path / "a.html").write_text("<p>x</p>")
    r = ingest(["add", "a.html", "--vendor", "v", "--tool", "t", "--version", "1", "--caption-url", "http://127.0.0.1:9",
                "--caption-model", "m"], tmp_path, env)
    assert r.returncode == 1 and 'Figure captions need exporter = "python"' in r.stderr
    monkeypatch.setenv("DOCRAG_BIN", str(tmp_path / "missing-docrag"))
    # A missing program is not the document's fault: ConverterMissing is reported without "Check the document".
    with ExitStack() as stack, pytest.raises(pipeline.ConverterMissing, match="Set DOCRAG_BIN to the docrag program"):
        pipeline._export_rust(load("flat"), tmp_path / "s", "x.md", None, stack, ocr_words=False)


def test_export_md_refuses_bad_input(tmp_path, env):
    bad = tmp_path / "bad.json"
    for content, message in [("{", "is not valid JSON"), (json.dumps({"x": 1}), "not DoclingDocument JSON")]:
        bad.write_text(content)
        r = docrag(["export-md", str(bad), "--stage", str(tmp_path), "--name", "x.md", "--out", str(tmp_path / "o.md")],
                   tmp_path, env)
        assert r.returncode == 1 and message in r.stderr, r.stderr
    doc = json.loads((FIXTURES / "flat.json").read_text())
    doc["pictures"][0]["image"]["uri"] = "data:image/png;base64,bm90IGEgcG5n"
    bad.write_text(json.dumps(doc))
    r = docrag(["export-md", str(bad), "--stage", str(tmp_path), "--name", "x.md", "--out", str(tmp_path / "o.md")],
               tmp_path, env)
    assert r.returncode == 1 and 'Picture 1 has an embedded image that is not a PNG. Export this document with ' \
                                  'exporter = "python".' in r.stderr


def test_export_md_refuses_what_docling_core_refuses(tmp_path, env):
    """A table docling-core refuses, a reference it cannot resolve and nesting too deep to export fail export-md with
    a reason; none drops content and exits 0."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel, TableCell, TableData

    def run(doc: dict) -> str:
        graph, out = tmp_path / "g.json", tmp_path / "o.md"
        graph.write_text(json.dumps(doc))
        out.unlink(missing_ok=True)
        r = docrag(["export-md", str(graph), "--stage", str(tmp_path), "--name", "x.md", "--out", str(out)],
                   tmp_path, env)
        assert r.returncode == 1 and not out.exists(), r.stderr
        return r.stderr

    def table(rows: int, cols: int) -> dict:
        d = DoclingDocument(name="t")
        cell = TableCell(text="a", start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0,
                         end_col_offset_idx=1)
        d.add_table(data=TableData(num_rows=1, num_cols=1, table_cells=[cell]))
        doc = d.export_to_dict()
        doc["tables"][0]["data"].update(num_rows=rows, num_cols=cols)
        return doc

    assert "Table of 100001x50 cells exceeds the limit of 1000000 cells" in run(table(100_001, 50))
    many = table(1000, 1000)
    for i in range(1, 6):
        many["tables"].append({**many["tables"][0], "self_ref": f"#/tables/{i}"})
        many["body"]["children"].append({"$ref": f"#/tables/{i}"})
    assert "Document tables declare 6000000 cells in total, exceeding the limit of 5000000" in run(many)
    dangling = table(1, 1)
    dangling["tables"][0]["captions"] = [{"$ref": "#/texts/0"}]
    assert "list index out of range" in run(dangling)
    deep = DoclingDocument(name="d")
    parent = None
    for _ in range(300):
        parent = deep.add_group(label=GroupLabel.SECTION, parent=parent)
    deep.add_text(label=DocItemLabel.PARAGRAPH, text="deep", parent=parent)
    assert "nests items more than 256 levels deep" in run(deep.export_to_dict())


def export_both(tmp_path: Path, doc: dict) -> tuple[str, str]:
    """Python's `_export` and `docrag export-md` on one document; Rust's text is its error when it refuses."""
    from docling_core.types.doc import DoclingDocument

    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps(doc))
    with ExitStack() as stack:
        py = pipeline._export(DoclingDocument.model_validate(doc), tmp_path / "py", "x.md", None, stack, "", "")
    out = tmp_path / "rs.md"
    out.unlink(missing_ok=True)
    r = subprocess.run([str(RUST), "export-md", str(graph), "--stage", str(tmp_path / "rs"), "--name", "x.md", "--out",
                        str(out)], capture_output=True, text=True)
    return py, out.read_text(encoding="utf-8") if r.returncode == 0 else r.stderr


def located(page: int):
    from docling_core.types.doc import BoundingBox, ProvenanceItem

    return ProvenanceItem(page_no=page, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0))


def test_items_with_no_page_are_left_out_as_in_python(tmp_path):
    """With pages, docling-core leaves an item with no location of its own off every page (its children and
    captions are judged on their own); Rust used to put it under the page before it."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel, Size, TableCell, TableData

    def cell(text):
        return TableCell(text=text, start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0,
                         end_col_offset_idx=1)

    d = DoclingDocument(name="p")
    for p in (1, 2):
        d.add_page(page_no=p, size=Size(width=100, height=100))
    d.add_text(label=DocItemLabel.PARAGRAPH, text="unlocated first")
    d.add_heading(text="Head one", prov=located(1))
    d.add_text(label=DocItemLabel.PARAGRAPH, text="unlocated after one")
    items = d.add_group(label=GroupLabel.LIST)
    parent = d.add_list_item(text="unlocated parent", parent=items)
    d.add_list_item(text="located child", parent=d.add_group(label=GroupLabel.LIST, parent=parent), prov=located(1))
    d.add_list_item(text="item located", parent=items, prov=located(1))
    d.add_list_item(text="item unlocated", parent=items)
    section = d.add_group(label=GroupLabel.SECTION)
    d.add_text(label=DocItemLabel.PARAGRAPH, text="in section unlocated", parent=section)
    d.add_text(label=DocItemLabel.PARAGRAPH, text="in section page two", parent=section, prov=located(2))
    d.add_table(data=TableData(num_rows=1, num_cols=1, table_cells=[cell("located table")]), prov=located(2),
                caption=d.add_text(label=DocItemLabel.CAPTION, text="caption unlocated"))
    d.add_table(data=TableData(num_rows=1, num_cols=1, table_cells=[cell("unlocated table")]),
                caption=d.add_text(label=DocItemLabel.CAPTION, text="caption located", prov=located(2)))
    d.add_code(text="unlocated code")
    d.add_picture()
    run = d.add_group(label=GroupLabel.INLINE)
    d.add_text(label=DocItemLabel.TEXT, text="run a ", parent=run, prov=located(2))
    d.add_text(label=DocItemLabel.TEXT, text="run b", parent=run)
    d.add_text(label=DocItemLabel.PARAGRAPH, text="unlocated last")
    py, rs = export_both(tmp_path, d.export_to_dict())
    assert rs == py
    assert "unlocated" not in py.replace("caption unlocated", "").replace("unlocated parent", "")
    assert "located child" in py and "caption located" in py and "run a" in py and "run b" not in py


def test_item_meta_is_written_as_python_writes_it(tmp_path):
    """docling-core writes an item's meta after it (a floating item's after its footnotes and captions, a group's
    after its children). Rust writes the same, and refuses meta it cannot place or format as Python does."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel, TableCell, TableData

    d = DoclingDocument(name="m")
    d.add_text(label=DocItemLabel.PARAGRAPH, text="Para one")
    parent = d.add_text(label=DocItemLabel.PARAGRAPH, text="parent para")
    d.add_text(label=DocItemLabel.PARAGRAPH, text="child para", parent=parent)
    d.add_heading(text="Head")
    note = d.add_text(label=DocItemLabel.FOOTNOTE, text="a note")
    table = d.add_table(data=TableData(num_rows=1, num_cols=1, table_cells=[TableCell(
        text="c", start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0, end_col_offset_idx=1)]),
        caption=d.add_text(label=DocItemLabel.CAPTION, text="Table 1"))
    table.footnotes.append(note.get_ref())
    d.add_code(text="x=1", caption=d.add_text(label=DocItemLabel.CAPTION, text="Listing 1"))
    d.add_picture()
    section = d.add_group(label=GroupLabel.SECTION)
    d.add_text(label=DocItemLabel.PARAGRAPH, text="in section", parent=section)
    doc = d.export_to_dict()
    texts = {t["text"]: t for t in doc["texts"]}
    texts["Para one"]["meta"] = {"summary": {"text": "A summary"}, "keywords": {"values": ["k1", "k2"]},
                                 "acme__rows": [2, 1.5e-05, 1e16, 0.25, True, None, "it's", {"k": "v"}]}
    texts["parent para"]["meta"] = {"topics": {"values": ["t"]}, "acme__empty": "", "acme__n": 0}
    texts["Head"]["meta"] = {"acme__level": 3}
    texts["Table 1"]["meta"] = {"summary": {"text": "never written: a caption's meta"}}
    texts["a note"]["meta"] = {"summary": {"text": "never written: a footnote's meta"}}
    doc["tables"][0]["meta"] = {"description": {"text": "table desc"}}
    texts["x=1"]["meta"] = {"summary": {"text": "code summary"}}
    doc["pictures"][0]["meta"] = {"description": {"text": "pic desc"}, "molecule": {"smi": "CCO"},
                                  "classification": {"predictions": [{"class_name": "bar_chart", "confidence": 0.4},
                                                                     {"class_name": "PIE__chart", "confidence": 0.9}]}}
    doc["groups"][0]["meta"] = {"summary": {"text": "section summary"}}
    doc["body"]["meta"] = {"summary": {"text": "body summary"}}
    py, rs = export_both(tmp_path, doc)
    assert rs == py and "Pie chart" in py and "[2, 1.5e-05, 1e+16, 0.25, True, None, \"it's\", {'k': 'v'}]" in py
    assert "never written" not in py

    def refused(change) -> str:
        changed = json.loads(json.dumps(doc))
        change(changed)
        py, rs = export_both(tmp_path, changed)
        assert rs != py and 'Export this document with exporter = "python".' in rs, rs
        return rs

    assert "meta field language" in refused(
        lambda c: c["texts"][0]["meta"].update(language={"code": "en", "confidence": 0.5}))
    assert "more than one custom meta field" in refused(lambda c: c["texts"][0]["meta"].update(acme__more=1))
    lists = DoclingDocument(name="l")
    lists.add_list_item(text="item", parent=lists.add_group(label=GroupLabel.LIST))
    listed = lists.export_to_dict()
    listed["texts"][0]["meta"] = {"summary": {"text": "item summary"}}
    assert "in a way the Rust exporter does not copy yet" in export_both(tmp_path, listed)[1]
    paged = json.loads(json.dumps(doc))
    paged["pages"] = {"1": {"page_no": 1, "size": {"width": 100, "height": 100}}}
    for collection in ("texts", "tables", "pictures"):
        for it in paged[collection]:
            it["prov"] = [json.loads(located(1).model_dump_json())]
    assert "#/groups/0 has meta" in export_both(tmp_path, paged)[1]  # docling-core repeats it on each page
    del paged["groups"][0]["meta"], paged["body"]["meta"]
    py, rs = export_both(tmp_path, paged)
    assert rs == py and "<!-- page: 1 -->" in py and "code summary" in py
