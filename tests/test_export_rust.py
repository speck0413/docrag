"""docrag exports DoclingDocument JSON to the Markdown and figures docrag 0.4's Python exporter wrote (`ingest._export`
on docling-core, kept as goldens in tests/goldens/).

Each document goes through `docrag add` with the fake docmill of tests/test_writer_publish_rust.py, which hands a
DoclingDocument back as it is. Fixtures are small DoclingDocument graphs (tests/fixtures/export, from
scripts/make_export_fixtures.py). Figures are compared by pixels."""

import copy
import json
import re
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from conftest import REPO, RUST, docrag
from test_writer_publish_rust import ARGS, setup  # noqa: F401 (setup is a fixture)

FIXTURES = REPO / "tests" / "fixtures" / "export"


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def pixels(path: Path) -> tuple:
    from PIL import Image

    with Image.open(path) as img:
        return img.size, img.convert("RGBA").tobytes()


def figures(root: Path) -> dict:
    """Every figure under `root` as `<stem>_assets/fig_NNN.png` with its pixels."""
    return {f"{p.parent.name}/{p.name}": pixels(p) for p in sorted(root.rglob("*.png"))}


def unzst(path: Path) -> str:
    import zstandard

    return zstandard.ZstdDecompressor().decompressobj().decompress(path.read_bytes()).decode("utf-8")


def stored(tmp_path: Path, env: dict, doc, name: str = "sub/a b.html", extra: list[str] = ()) -> dict:
    """`docrag add` of one document (DoclingDocument JSON as a dict or bytes) into a store of its own: the stored
    Markdown and figures, or docrag's error when it refuses."""
    n = len(list(tmp_path.glob("store-*")))
    store, src = tmp_path / f"store-{n}", tmp_path / f"in-{n}"
    (src / name).parent.mkdir(parents=True)
    (src / name).write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
    r = docrag(["add", str(src), *ARGS, "--version", "1", "--md", str(store / "md"), "--raw", str(store / "raw"),
                "--archive", str(store / "archive"), "--no-index", *extra], tmp_path, env)
    version = store / "md" / "docs" / "acme" / "widget" / "v1"
    if r.returncode:
        assert not list(version.rglob("*.md*")), r.stderr
        return {"error": r.stderr}
    md, = version.rglob("*.md.zst")
    return {"markdown": unzst(md), "figures": figures(version)}


def exported(tmp_path: Path, doc, md_name: str = "sub/a b.md.zst", caption_url: str = "",
             caption_model: str = "") -> dict:
    """What docrag 0.4's Python exporter wrote for `doc` (while recording goldens only)."""
    from docling_core.types.doc import DoclingDocument
    from docrag_ingest import ingest as pipeline

    data = json.loads(doc) if isinstance(doc, bytes) else copy.deepcopy(doc)
    pipeline._drop_docmill_meta(data)  # as the Python writer read docmill's JSON
    stage = tmp_path / f"py-{len(list(tmp_path.glob('py-*')))}"
    with ExitStack() as stack:
        text = pipeline._export(DoclingDocument.model_validate(data), stage, md_name, None, stack, caption_url,
                                caption_model)
    return {"markdown": text, "figures": figures(stage)}


def same(tmp_path: Path, env: dict, golden, doc) -> str:
    """docrag stores `doc` as the Python exporter wrote it. Returns the Markdown."""
    rs = stored(tmp_path, env, doc)
    assert "error" not in rs, rs["error"]
    golden.check(rs, lambda: exported(tmp_path, doc))
    return rs["markdown"]


def refused(tmp_path: Path, env: dict, doc) -> str:
    """docrag refuses `doc` and publishes nothing. Returns its error."""
    rs = stored(tmp_path, env, doc)
    assert "error" in rs, rs["markdown"]
    return rs["error"]


@pytest.mark.parametrize("name", ["paged", "flat", "lists", "nested", "stations"])
def test_export_matches_python(setup, golden, name):
    tmp_path, env = setup
    same(tmp_path, env, golden, fixture(name))


def test_table_digits_beyond_ascii_align_as_in_python(setup, golden):
    """tabulate right-aligns a column Python's float() reads, and float() reads every Unicode decimal digit."""
    from docling_core.types.doc import DoclingDocument, TableCell, TableData

    tmp_path, env = setup
    rows = [["name", "value", "mixed"], ["a", "١٢٣", "1٢"], ["bb", "4", "x"], ["c", "٤٥", "۳_۴"], ["d", "１０", "߁"]]
    cells = [TableCell(text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                       end_col_offset_idx=c + 1, column_header=r == 0)
             for r, row in enumerate(rows) for c, text in enumerate(row)]
    doc = DoclingDocument(name="digits")
    doc.add_table(data=TableData(num_rows=len(rows), num_cols=3, table_cells=cells))
    assert "|     ١٢٣ |" in same(tmp_path, env, golden, doc.export_to_dict())  # right-aligned as a number


def test_fixtures_cover_the_layout(setup):
    """The cases the fixtures exist for, so a regenerated fixture cannot quietly drop one."""
    tmp_path, env = setup
    rs = stored(tmp_path, env, fixture("paged"))
    paged = rs["markdown"]
    assert paged.startswith("## Figures\n\n![fig_005](<a%20b_assets/fig_005.png>)\n\n<!-- page: 1 -->\n\n")
    assert "\n\n<!-- page: 2 -->\n\n\n\n<!-- page: 3 -->\n\n" in paged  # an empty page keeps its marker
    assert "\n\nFigure 1 [pump] curve\n\n![fig_002 (p.1): Figure 1 \\[pump\\] curve](<a%20b_assets/fig_002.png>)\n" \
           "\n" in paged  # the caption without bold or hyperlink
    assert "P1" not in paged and "flow m3/h" not in paged  # a picture's text children are not listed, as in Docling
    assert "1. First step\n2. Second step\n3. A plain note\n- A bullet" in paged  # mixed enumeration
    # A footnote sits in the body before its table, but is written after it, plain and with its line break.
    assert "| GND   |       0 |\n\nNote\\_1: at 25 °C\nmeasured\n\n" in paged and paged.count("Note\\_1") == 1
    assert "echo '<!-- page: 2 -->'" in paged and paged.count("<!-- page: 2 -->") == 2
    assert "## Figures\n\n![fig_001 (p.1)](<a%20b_assets/fig_001.png>)\n\n\n<!-- page: 2 -->" in paged  # furniture
    assert "fig_003" not in paged and "a b_assets/fig_003.png" not in rs["figures"]  # 40 px: skipped
    flat = stored(tmp_path, env, fixture("flat"))["markdown"]
    assert "\n\nDiagram one\nwith\\_two lines\n\n" in flat and "- a) a) lettered\n2. unmarked\n" in flat
    assert flat.endswith("\n\n## Figures\n\n![fig_002](<a%20b_assets/fig_002.png>)\n")
    # Blocks inside a list item: indented to the item's content column, with a blank line before the next item.
    lists = stored(tmp_path, env, fixture("lists"))["markdown"]
    assert "- Start the pool:\n\n  ```\n  SQL> execute start_pool;\n    indented\n  ```\n\n- A plain item\n" in lists
    assert "\n  - sub one\n  - sub two\n\n    ```\n    deep code\n    ```\n\n  A closing paragraph  \n" in lists
    assert "10. Tenth\n\n    ```\n    ten\n    ```\n\n- b) Lettered\n\n  Lettered body.\n\n3. \n   ```\n" in lists
    # A table in a table cell is flattened to its cells' text, unescaped and without its caption.
    assert "| range    | Index options:  min max both_required both_required |" in lists and "Range options" not in lists
    # Blocks directly in a nested list are indented to its level; a sub-list after a table is no empty item.
    nested = stored(tmp_path, env, fixture("nested"))["markdown"]
    assert "- options\n    Encryption options\n\n    | Option " in nested
    assert "| algorithm | string |\n        - AEAD\\_DETERMINISTIC\n        - AEAD\\_RANDOM\n    ```\n    aws: {\n" in nested
    assert "1. Build it with one of:\n    - generic\n        ```\n        ./configure --with-pdo-odbc=generic\n\n" \
           "        # done\n        ```" in nested


def test_stored_zst_is_the_python_writers(setup, golden):
    """The compressed Markdown is byte for byte what the Python writer's `store.stage_markdown` wrote."""
    tmp_path, env = setup
    stored(tmp_path, env, fixture("paged"))
    md, = (tmp_path / "store-0").rglob("*.md.zst")

    def python():
        from docrag_ingest import store

        text = exported(tmp_path, fixture("paged"))["markdown"]
        store.stage_markdown(tmp_path / "py.md.zst", text.encode("utf-8"), "sub/a b.md", True)
        return (tmp_path / "py.md.zst").read_bytes()

    golden.check(md.read_bytes(), python)


def test_bad_json_is_refused(setup):
    tmp_path, env = setup
    assert "docmill wrote invalid JSON" in refused(tmp_path, env, b"{")
    assert "not valid DoclingDocument JSON" in refused(tmp_path, env, {"x": 1})
    doc = json.loads(fixture("flat"))
    doc["pictures"][0]["image"]["uri"] = "data:image/png;base64,bm90IGEgcG5n"
    assert "Picture 1 has an embedded image that is not a PNG. Report this document and this message to the docrag " \
           "maintainers." in refused(tmp_path, env, doc)


def test_refuses_what_docling_core_refuses(setup):
    """A table docling-core refuses, a reference it cannot resolve and nesting too deep to export fail the add with
    a reason; none drops content and publishes."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel, TableCell, TableData

    tmp_path, env = setup

    def table(rows: int, cols: int) -> dict:
        d = DoclingDocument(name="t")
        cell = TableCell(text="a", start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0,
                         end_col_offset_idx=1)
        d.add_table(data=TableData(num_rows=1, num_cols=1, table_cells=[cell]))
        doc = d.export_to_dict()
        doc["tables"][0]["data"].update(num_rows=rows, num_cols=cols)
        return doc

    assert "Table of 100001x50 cells exceeds the limit of 1000000 cells" in refused(tmp_path, env, table(100_001, 50))
    many = table(1000, 1000)
    for i in range(1, 6):
        many["tables"].append({**many["tables"][0], "self_ref": f"#/tables/{i}"})
        many["body"]["children"].append({"$ref": f"#/tables/{i}"})
    assert "Document tables declare 6000000 cells in total, exceeding the limit of 5000000" in refused(
        tmp_path, env, many)
    dangling = table(1, 1)
    dangling["tables"][0]["captions"] = [{"$ref": "#/texts/0"}]
    assert "list index out of range" in refused(tmp_path, env, dangling)
    deep = DoclingDocument(name="d")
    parent = None
    for _ in range(300):
        parent = deep.add_group(label=GroupLabel.SECTION, parent=parent)
    deep.add_text(label=DocItemLabel.PARAGRAPH, text="deep", parent=parent)
    assert "nests items more than 256 levels deep" in refused(tmp_path, env, deep.export_to_dict())


def located(page: int):
    from docling_core.types.doc import BoundingBox, ProvenanceItem

    return ProvenanceItem(page_no=page, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0))


def test_items_with_no_page_are_left_out_as_in_python(setup, golden):
    """With pages, docling-core leaves an item with no location of its own off every page (its children and
    captions are judged on their own); Rust used to put it under the page before it."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel, Size, TableCell, TableData

    tmp_path, env = setup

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
    py = same(tmp_path, env, golden, d.export_to_dict())
    assert "unlocated" not in py.replace("caption unlocated", "").replace("unlocated parent", "")
    assert "located child" in py and "caption located" in py and "run a" in py and "run b" not in py


def test_item_meta_is_written_as_python_writes_it(setup, golden):
    """docling-core writes an item's meta after it (a floating item's after its footnotes and captions, a group's
    after its children). docrag writes the same, and refuses meta it cannot place or format as Python does."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel, TableCell, TableData

    tmp_path, env = setup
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
    py = same(tmp_path, env, golden, doc)
    assert "Pie chart" in py and "[2, 1.5e-05, 1e+16, 0.25, True, None, \"it's\", {'k': 'v'}]" in py
    assert "never written" not in py

    def refusal(change) -> str:
        changed = json.loads(json.dumps(doc))
        change(changed)
        error = refused(tmp_path, env, changed)
        assert "Report this document and this message to the docrag maintainers." in error, error
        return error

    assert "meta field language" in refusal(
        lambda c: c["texts"][0]["meta"].update(language={"code": "en", "confidence": 0.5}))
    assert "more than one custom meta field" in refusal(lambda c: c["texts"][0]["meta"].update(acme__more=1))
    lists = DoclingDocument(name="l")
    lists.add_list_item(text="item", parent=lists.add_group(label=GroupLabel.LIST))
    listed = lists.export_to_dict()
    listed["texts"][0]["meta"] = {"summary": {"text": "item summary"}}
    assert "in a way docrag does not copy yet" in refused(tmp_path, env, listed)
    paged = json.loads(json.dumps(doc))
    paged["pages"] = {"1": {"page_no": 1, "size": {"width": 100, "height": 100}}}
    for collection in ("texts", "tables", "pictures"):
        for it in paged[collection]:
            it["prov"] = [json.loads(located(1).model_dump_json())]
    assert "#/groups/0 has meta" in refused(tmp_path, env, paged)  # docling-core repeats it on each page
    del paged["groups"][0]["meta"], paged["body"]["meta"]
    py = same(tmp_path, env, golden, paged)
    assert "<!-- page: 1 -->" in py and "code summary" in py


def test_office_charts_cells_and_hidden_layers_as_in_python(setup, golden):
    """What docmill's Office documents hold: a chart's data as `tabular_chart` meta (a table of its own), a picture
    with a description in a table cell, a hidden sheet's table (`invisible`), and cells of spaces, which make a
    column text in docling-core while a header keeps its spaces. docrag writes them as Python does."""
    from docling_core.types.doc import ContentLayer, DoclingDocument, RichTableCell, TableCell, TableData

    tmp_path, env = setup

    def grid(rows, header=True):
        return TableData(num_rows=len(rows), num_cols=len(rows[0]), table_cells=[TableCell(
            text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
            end_col_offset_idx=c + 1, column_header=header and r == 0)
            for r, row in enumerate(rows) for c, text in enumerate(row)])

    d = DoclingDocument(name="office")
    d.add_table(data=grid([["Day ", "Total "], ["30", "30"], [" ", ""]]))
    d.add_table(data=grid([["hidden sheet"]]), content_layer=ContentLayer.INVISIBLE)
    d.add_picture()
    cells = grid([["name", "photo"], ["apple", ""]])
    table = d.add_table(data=cells)
    photo = d.add_picture(parent=table)
    cells.table_cells[3] = RichTableCell(**cells.table_cells[3].model_dump(), ref=photo.get_ref())
    doc = d.export_to_dict()
    data = json.loads(grid([["first ", "second"], ["1", "5"], ["2", "x"]]).model_dump_json())
    doc["pictures"][0]["meta"] = {"tabular_chart": {"title": "Sales", "chart_data": data}}
    doc["pictures"][1]["meta"] = {"description": {"text": "A red square"}}
    py = same(tmp_path, env, golden, doc)
    assert "|   first  | second   |" in py and "A red square" in py and "hidden sheet" not in py
    assert "| Day    |   Total  |" in py and "| 30     |       30 |" in py
    big = json.loads(json.dumps(doc))
    big["pictures"][0]["meta"]["tabular_chart"]["chart_data"]["num_rows"] = 2_000_000
    assert "Table of 2000000x2 cells exceeds the limit of 1000000 cells" in refused(tmp_path, env, big)


def test_links_checkboxes_cells_and_lists_as_in_python(setup, golden):
    """Found converting the docx and HTML corpora with docmill: hyperlinks as pydantic and `Path` normalise them,
    checkboxes, headings in table cells (plain text there), columns of `1,500`, `True` or `1e999`, Unicode-digit
    list markers, sub-lists that open several lists at once, and a picture's meta in a list."""
    from docling_core.types.doc import (DocItemLabel, DoclingDocument, GroupLabel, RichTableCell, TableCell,
                                        TableData)

    tmp_path, env = setup
    d = DoclingDocument(name="mix")
    links = ["https://foo.com", "https://foo.com?q=bar", "HTTP://EX.com:80/a/./b/../c", "https://例え.jp/ä",
             "http://es.wikipedia.org/wiki/Faraón", "file:///C:\\TEMP\\ékezet.docx", "#anchor", "a//b/./c/",
             "./x", "//host/p", "http://", "http://a.com:65536", "", "mailto:x@y.org", "javascript:alert(1)",
             "https://en.wikipedia.org/wiki/W^X?a=^#^", "https://a.org/%5E^"]
    for i, link in enumerate(links):
        d.add_text(label=DocItemLabel.TEXT, text=f"link {i}", hyperlink=link)
    d.add_text(label=DocItemLabel.CHECKBOX_SELECTED, text="done")
    d.add_text(label=DocItemLabel.CHECKBOX_UNSELECTED, text=" spaced")

    def cell(text, r, c, header=False):
        return TableCell(text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                         end_col_offset_idx=c + 1, column_header=header)

    rows = [["head", "thousands", "bools", "mixed", "overflow", "spaced"], ["", "1,500", "True", "True", "1e999", " 1,500"],
            ["", "12,345.5", "False", "2", "inf", "2"]]
    data = TableData(num_rows=3, num_cols=6, table_cells=[cell(t, r, c, r == 0) for r, row in enumerate(rows)
                                                          for c, t in enumerate(row)])
    table = d.add_table(data=data)
    heading = d.add_heading(text="Cell heading", level=2, parent=table)
    data.table_cells[6] = RichTableCell(**data.table_cells[6].model_dump(), ref=heading.get_ref())
    east = d.add_group(label=GroupLabel.LIST)
    for marker, text in (("１.", "第一行"), ("２.", "第二行")):
        d.add_list_item(text=text, marker=marker, enumerated=True, parent=east)
    outer = d.add_group(label=GroupLabel.LIST)
    item = d.add_list_item(text="outer", parent=outer)
    deep = d.add_group(label=GroupLabel.LIST, parent=item)
    for _ in range(3):
        deep = d.add_group(label=GroupLabel.LIST, parent=deep)
    d.add_list_item(text="deep", parent=deep, enumerated=False)
    listed = d.add_group(label=GroupLabel.LIST)
    d.add_list_item(text="before", parent=listed)
    d.add_picture(parent=listed)
    doc = d.export_to_dict()
    doc["pictures"][0]["meta"] = {"description": {"text": "a picture in a list"}}
    py = same(tmp_path, env, golden, doc)
    for part in ("(https://foo.com/)", "(https://foo.com/?q=bar)", "(http://ex.com/a/c)", "xn--r8jz45g.jp/%C3%A4",
                 "Fara%C3%B3n", "(https://en.wikipedia.org/wiki/W^X?a=^#^)", "(https://a.org/%5E^)", "(file:///C:/TEMP/%C3%A9kezet.docx)", "(a/b/c)", "- [x] done", "- [ ] spaced",
                 "| Cell heading |", "１. 第一行", "-   -   -   - deep", "a picture in a list"):
        assert part in py, part
    assert "javascript" not in py and "##" not in py
    assert "| Cell heading |       1,500 | True    |    True | 1e999      | 1,500    |" in py


def every_item_type() -> dict:
    """A document holding every item type docling-core 2.110 knows, with most optional fields set."""
    from docling_core.types.doc import (BoundingBox, CodeLanguageLabel, DocItemLabel, DoclingDocument, Formatting,
                                        GraphCell, GraphCellLabel, GraphData, GraphLink, GraphLinkLabel, ImageRef,
                                        ProvenanceItem, Size, TableCell, TableData)
    from docling_core.types.doc.common.reference import MediaRef
    from docling_core.types.doc.common.source import TrackSource
    from docling_core.types.doc.document import DocumentOrigin, RichTableCell
    from PIL import Image

    def prov(p=1):
        return ProvenanceItem(page_no=p, charspan=(0, 3), bbox=BoundingBox(l=0, t=10, r=50, b=0))

    image = ImageRef.from_pil(Image.new("RGB", (2, 2), (9, 9, 9)), dpi=72)
    d = DoclingDocument(name="all", origin=DocumentOrigin(mimetype="application/pdf", binary_hash=123,
                                                          filename="all.pdf", uri="https://example.com/all.pdf"))
    d.add_page(page_no=1, size=Size(width=100, height=100), image=image)
    d.add_title(text="Title", prov=prov())
    d.add_heading(text="Heading", level=2, prov=prov())
    d.add_text(label=DocItemLabel.PARAGRAPH, text="Bold", prov=prov(), formatting=Formatting(bold=True),
               hyperlink="https://example.com/x")
    items = d.add_list_group()
    d.add_list_item(text="first", enumerated=True, marker="1.", parent=items, prov=prov())
    d.add_code(text="x = 1", code_language=CodeLanguageLabel.PYTHON, prov=prov(), caption=d.add_text(label=DocItemLabel.CAPTION,
                                                                                     text="Listing"))
    d.add_formula(text="E=mc^2", prov=prov())
    run = d.add_inline_group()
    d.add_text(label=DocItemLabel.TEXT, text="a ", parent=run)
    d.add_text(label=DocItemLabel.TEXT, text="b", parent=run)
    d.add_picture(image=image, prov=prov(), caption=d.add_text(label=DocItemLabel.CAPTION, text="Figure"))
    table = d.add_table(data=TableData(num_rows=1, num_cols=2, table_cells=[TableCell(
        text="cell", start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0, end_col_offset_idx=1,
        column_header=True)]), prov=prov())
    rich = d.add_group(parent=table)
    d.add_text(label=DocItemLabel.TEXT, text="rich", parent=rich)
    d.add_table_cell(table, RichTableCell(text="rich", ref=rich.get_ref(), start_row_offset_idx=0, end_row_offset_idx=1,
                                          start_col_offset_idx=1, end_col_offset_idx=2))
    graph = GraphData(cells=[GraphCell(label=GraphCellLabel.KEY, cell_id=0, text="k", orig="k"),
                             GraphCell(label=GraphCellLabel.VALUE, cell_id=1, text="v", orig="v")],
                      links=[GraphLink(label=GraphLinkLabel.TO_VALUE, source_cell_id=0, target_cell_id=1)])
    d.add_key_values(graph=graph, prov=prov())
    d.add_form(graph=graph, prov=prov())
    region = d.add_field_region(prov=prov())
    field = d.add_field_item(parent=region)
    d.add_field_key(text="Name", parent=field)
    d.add_field_value(text="Ada", parent=field)
    d.add_field_heading(text="Section A", parent=region)
    track = d.add_track(prov=prov(), audio=MediaRef(mimetype="audio/mpeg", uri="talk.mp3"))
    d.add_text(label=DocItemLabel.TEXT, text="cue", parent=track, source=TrackSource(start_time=0.0, end_time=1.5,
                                                                                     voice="Ada"))
    doc = d.export_to_dict()
    texts = {t["text"]: t for t in doc["texts"]}
    texts["Bold"]["meta"] = {"summary": {"text": "s", "confidence": 0.5}, "keywords": {"values": ["a", "b"]},
                             "acme__note": "n"}
    doc["tables"][0]["meta"] = {"description": {"text": "t"}}
    doc["pictures"][0]["meta"] = {
        "classification": {"predictions": [{"class_name": "chart", "confidence": 0.9}]}, "molecule": {"smi": "CCO"}}
    return doc


def walk(node, path=()):
    """Every container in a JSON value, with its path."""
    yield path, node
    items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else []
    for key, value in items:
        yield from walk(value, path + (key,))


def mutations(doc: dict):
    """Each field of each object removed, set to null, set to a value of another type, set to text or numbers pydantic
    converts, and an unknown field added: every required field, type and union docling-core declares that the
    document reaches."""
    import copy

    others = {str: [7, ["x"]], int: ["x", 2.5, "3", 3.0, True, " 4 ", "5.0", None], float: ["x", "2.5", 1, False],
              bool: ["maybe", "yes", 1, 0.0, "OFF", 2], list: [{}, "x"], dict: [[], "x"], type(None): [[], {}, "x"]}
    for path, node in list(walk(doc)):
        if isinstance(node, dict):
            for key in list(node):
                values = [None] + others[type(node[key])] if not isinstance(node[key], str) or len(node[key]) < 200 else [5]
                for value in ["__delete__", *values]:
                    changed = copy.deepcopy(doc)
                    target = changed
                    for p in path:
                        target = target[p]
                    if value == "__delete__":
                        del target[key]
                    else:
                        target[key] = value
                    yield f"{'/'.join(map(str, path + (key,)))} = {value!r}", changed
            changed = copy.deepcopy(doc)
            target = changed
            for p in path:
                target = target[p]
            target["zz_extra"] = 1
            yield f"{'/'.join(map(str, path))} + zz_extra", changed


def test_docling_core_schema_is_current():
    """rust/src/export/docling_core.json is what scripts/docling_core_schema.py writes for the installed docling-core."""
    sys.path.insert(0, str(REPO / "scripts"))
    import docling_core_schema

    stored = json.loads((REPO / "rust/src/export/docling_core.json").read_text(encoding="utf-8"))
    current = json.loads(json.dumps(docling_core_schema.asset()))
    if sys.version_info[:2] != (3, 13):  # the MIME types are Python 3.13's built-in table
        for key in ("image_mimetypes", "origin_mimetypes"):
            del stored[key], current[key]
    assert stored == current, "Run scripts/docling_core_schema.py."


def verdict(doc: dict):
    """`DoclingDocument.model_validate`'s verdict on `doc` (while recording goldens only): None when it loads, else
    the pydantic error types it names, with its message when it names none or a value error (docling-core's own
    sentence)."""
    import warnings

    from docling_core.types.doc import DoclingDocument

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            DoclingDocument.model_validate(copy.deepcopy(doc))
        return None
    except Exception as exc:  # a ValidationError, or what a docling-core validator raises
        message = " ".join(str(exc).split()) or type(exc).__name__
        types = sorted(set(re.findall(r"\[type=([^,\]\s]+)", message)))
        return {"types": types, **({"text": message} if not types or "value_error" in types else {})}


def disagreements(tmp_path, golden, cases) -> list[str]:
    """The cases `docrag check-docling` and docling-core (`verdict`, kept as a golden) judge differently: one refuses
    and the other does not, or the pydantic error type (else docling-core's message) differs."""
    files = []
    for i, (_, doc) in enumerate(cases):
        path = tmp_path / f"{i}.json"
        path.write_text(json.dumps(doc))
        files.append(str(path))
    # Only the number of cases is compared here; the verdicts are compared below, one by one.
    expected = golden.check(len(cases), lambda: [verdict(doc) for _, doc in cases],
                            normalize=lambda v: len(v) if isinstance(v, list) else v)
    # In batches: Windows limits a command line to 32,767 characters.
    out = "".join(subprocess.run([str(RUST), "check-docling", *files[i:i + 100]], capture_output=True, text=True,
                                  check=True).stdout for i in range(0, len(files), 100))
    assert len(out.splitlines()) == len(cases)
    wrong = []
    for line in out.splitlines():
        row = json.loads(line)
        i = files.index(row["file"])
        name, python, rust = cases[i][0], expected[i], row["error"]
        if (python is None) != (rust is None):
            wrong.append(f"{name}: python {python!r}, rust {rust!r}")
        elif rust is not None:
            kind = rust.rsplit("[type=", 1)[1].rstrip("]") if "[type=" in rust else None
            reason = " ".join(rust.removeprefix("The document is not valid DoclingDocument JSON. ").split())
            if (kind not in python.get("types", [])) if kind else (reason not in python.get("text", "")):
                wrong.append(f"{name}: python {python!r}, rust {rust!r}")
    return wrong


def test_rust_refuses_what_docling_core_refuses(tmp_path, golden):
    """Every mutation of a document holding every item type is refused by the Rust check exactly when
    `DoclingDocument.model_validate` refuses it, with the same pydantic error type."""
    base = every_item_type()
    cases = [("unchanged", base), *mutations(base)]
    assert len(cases) > 2000
    wrong = disagreements(tmp_path, golden, cases)
    assert not wrong, "\n".join(wrong[:40]) + f"\n... {len(wrong)} in all"


def changed(doc: dict, path: str, value) -> dict:
    """A copy of `doc` with the value at a dotted path replaced (`...` deletes it)."""
    import copy

    doc = copy.deepcopy(doc)
    *parents, last = path.split(".")
    target = doc
    for p in parents:
        target = target[int(p) if isinstance(target, list) else p]
    last = int(last) if isinstance(target, list) else last
    if value is ...:
        del target[last]
    else:
        target[last] = value
    return doc


@pytest.mark.parametrize("path, value", [
    # `DocumentOrigin.parse_hex_string` and the MIME checks.
    ("origin.binary_hash", "abc123"), ("origin.binary_hash", "0x" + "f" * 64), ("origin.binary_hash", "xyz"),
    ("origin.mimetype", "text/markdown"), ("origin.mimetype", "application/x-nothing"),
    ("pictures.0.image.mimetype", "image/jpeg"), ("pictures.0.image.mimetype", "image/x-nothing"),
    ("tracks.0.audio.mimetype", "video/mp4"), ("tracks.0.audio.uri", "data:audio/mpeg;base64,AA=="),
    ("tracks.0.audio.mimetype", "audio/x-nothing"), ("tracks.0.video", {"mimetype": "audio/mpeg", "uri": "a.mp3"}),
    ("tracks.0.video", {"mimetype": "video/mp4", "uri": "a.mp4"}),
    # `TrackSource.check_times`, `GraphData.validate_links`, table cell offsets and text.
    ("texts.14.source.0.end_time", None), ("texts.14.source.0.end_time", -1.0),
    ("key_value_items.0.graph.links.0.target_cell_id", 9), ("form_items.0.graph.links.0.source_cell_id", 9),
    ("tables.0.data.table_cells.0.end_row_offset_idx", -1), ("tables.0.data.table_cells.0.text", ...),
    # Meta: custom names, unique keyword lists.
    ("texts.2.meta.plain", 1), ("texts.2.meta.ns__", 1), ("texts.2.meta.keywords.values", ["a", "a"]),
    ("texts.2.meta.keywords.values", []), ("texts.2.meta.summary.acme__x", 1),
    ("texts.2.meta.summary.plain", 1), ("pictures.0.meta.classification.predictions", []),
    # Labels, versions, numbers given as text.
    ("groups.0.label", "ordered_list"), ("version", "1.12.0"), ("version", "1.14.0"), ("version", "2.0.0"),
    ("version", "1.x"), ("pages.1.page_no", "1"), ("pages.01", "moved"), ("pages.01", "copied"),
    ("pages.x", "copied"),
])
def test_rust_checks_what_docling_core_validators_check(tmp_path, golden, path, value):
    """The checks docling-core makes in code rather than in its schema agree with Python's."""
    doc = every_item_type()
    if path.startswith("pages.") and value in ("moved", "copied"):
        doc["pages"][path.split(".")[1]] = doc["pages"]["1"] if value == "copied" else doc["pages"].pop("1")
    else:
        doc = changed(doc, path, value)
    wrong = disagreements(tmp_path, golden, [(f"{path} = {value!r}", doc)])
    assert not wrong, wrong[0]


def test_rust_checks_field_items_and_table_cell_text(tmp_path, golden):
    """A field item with two keys is refused, and a table cell without text takes its bbox token, as in Python."""
    doc = every_item_type()
    key = next(t for t in doc["texts"] if t["label"] == "field_key")
    second = dict(key, self_ref=f"#/texts/{len(doc['texts'])}", text="Again", orig="Again")
    doc["texts"].append(second)
    doc["field_items"][0]["children"].append({"$ref": second["self_ref"]})
    cell = changed(every_item_type(), "tables.0.data.table_cells.0.text", ...)
    cell["tables"][0]["data"]["table_cells"][0]["bbox"] = {"l": 0, "t": 0, "r": 1, "b": 1, "token": "tok"}
    bad = changed(every_item_type(), "tables.0.data.table_cells.0.text", ...)
    bad["tables"][0]["data"]["table_cells"][0]["bbox"] = {"l": 0, "t": 0, "r": 1, "b": 1, "token": 5}
    wrong = disagreements(tmp_path, golden, [("two keys", doc), ("bbox token", cell), ("token not text", bad)])
    assert not wrong, wrong


def test_inline_groups_and_heading_children_in_lists_as_in_python(setup, golden):
    """tdf32363.docx: docling-core's list serializer appends an inline group in a list to the part before it (after a
    space when the group belongs to a heading with text), and writes a heading's other children in a list as list
    parts of their own, one line each at the list's indent."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, GroupLabel

    tmp_path, env = setup
    d = DoclingDocument(name="inline")
    outer = d.add_group(label=GroupLabel.LIST)
    item = d.add_list_item(text="first", parent=outer)
    nested = d.add_group(label=GroupLabel.LIST, parent=item)
    d.add_text(label=DocItemLabel.TEXT, text="Press F9.", parent=nested, formatting=None)
    run = d.add_inline_group(parent=nested)
    d.add_text(label=DocItemLabel.TEXT, text="Then", parent=run)
    d.add_text(label=DocItemLabel.TEXT, text="save.", parent=run)
    heading = d.add_heading(text="Thanks", level=1, parent=outer)
    thanks = d.add_inline_group(parent=heading)
    d.add_text(label=DocItemLabel.TEXT, text="Special thanks", parent=thanks)
    d.add_text(label=DocItemLabel.TEXT, text="to all.", parent=thanks)
    d.add_text(label=DocItemLabel.TEXT, text="A. Author", parent=heading)
    d.add_text(label=DocItemLabel.TEXT, text="After the list")
    py = same(tmp_path, env, golden, d.export_to_dict())
    assert "\n    Press F9.Thensave.\n## Thanks Special thanksto all.\nA. Author\n\nAfter the list" in py


def test_a_very_long_cell_is_written(setup):
    """A cell over 65,535 characters (an HTML layout table wrapping a page) made the exporter panic, since Rust's
    `format!` refuses wider padding, and took the whole add down. The table is laid out as every other one."""
    tmp_path, env = setup
    doc = json.loads(fixture("flat"))
    long = "word " * 14_000 + "end"

    def cell(r, c, text, header=False):
        return {"row_span": 1, "col_span": 1, "start_row_offset_idx": r, "end_row_offset_idx": r + 1,
                "start_col_offset_idx": c, "end_col_offset_idx": c + 1, "text": text, "column_header": header,
                "row_header": False, "row_section": False}

    doc.update(groups=[], texts=[], pictures=[], pages={}, key_value_items=[], form_items=[])
    doc["body"]["children"] = [{"$ref": "#/tables/0"}]
    doc["tables"] = [{"self_ref": "#/tables/0", "parent": {"$ref": "#/body"}, "children": [], "content_layer": "body",
                      "label": "table", "prov": [], "captions": [], "references": [], "footnotes": [], "annotations": [],
                      "data": {"num_rows": 3, "num_cols": 2, "table_cells": [
                          cell(0, 0, "h", True), cell(0, 1, "n", True), cell(1, 0, long), cell(1, 1, "1"),
                          cell(2, 0, "short"), cell(2, 1, "20")]}}]
    w = len(long)
    assert stored(tmp_path, env, doc)["markdown"].strip("\n") == "\n".join([
        f"| {'h':<{w}} |   n |", f"|{'-' * (w + 2)}|-----|", f"| {long} |   1 |", f"| {'short':<{w}} |  20 |"])
