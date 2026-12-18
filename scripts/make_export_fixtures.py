"""Regenerate tests/fixtures/export/*.json, the small DoclingDocument graphs the Rust exporter is checked against.

Each graph exercises parts of the Markdown exporter: pages (one empty), picture placement in and out of the body
tree, skipped small pictures, captions and footnotes with formatting, a hyperlink and line breaks, a list that mixes
enumerated and plain items, OCR text children, a table, a code block holding a literal page marker, text that needs
escaping, list items holding blocks, and a table inside a table cell.
`stations.json` is Docling's own graph of tests/fixtures/stations.pdf, made with the pipeline docrag 0.4 used
(layout model, TableFormer ACCURATE, no OCR, page and picture images at scale 2). It needs Docling and its cached
models, which the test environment does not have: `uv run --with docling python scripts/make_export_fixtures.py
--stations`.

This script makes only the inputs. The expected Markdown and figures (tests/goldens/test_export_rust.json) were
recorded from docrag 0.4's Python exporter, which 0.5.0 removed; a changed or new graph here needs its expected
output reviewed by hand, as there is no second exporter to record it from.

    uv run python scripts/make_export_fixtures.py [--stations]
"""

from __future__ import annotations

import sys
from pathlib import Path

from docling_core.types.doc import (BoundingBox, ContentLayer, DocItemLabel, DoclingDocument, Formatting, GroupLabel,
                                    ImageRef, ProvenanceItem, RichTableCell, Size, TableCell, TableData)
from PIL import Image

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "export"


def image(w: int, h: int, colour: tuple[int, int, int]) -> ImageRef:
    return ImageRef.from_pil(Image.new("RGB", (w, h), colour), dpi=72)


def prov(page: int) -> ProvenanceItem:
    return ProvenanceItem(page_no=page, bbox=BoundingBox(l=10, t=10, r=200, b=200), charspan=(0, 0))


def paged() -> DoclingDocument:
    doc = DoclingDocument(name="paged")
    for p in (1, 2, 3):
        doc.add_page(page_no=p, size=Size(width=600, height=800))
    doc.add_title("Pump_station <manual> & notes", prov=prov(1))
    doc.add_text(DocItemLabel.TEXT, "Literal <!-- image --> is text, not a picture.", prov=prov(1))
    doc.add_picture(image=image(120, 120, (9, 9, 9)), prov=prov(1), content_layer=ContentLayer.FURNITURE)
    cap = doc.add_text(DocItemLabel.CAPTION, "Figure 1 [pump] curve", prov=prov(1),
                       formatting=Formatting(bold=True), hyperlink="https://example.com/fig1")
    pic = doc.add_picture(image=image(200, 150, (200, 10, 10)), caption=cap, prov=prov(1))
    for word in ("P1", "  flow\tm3/h ", ""):
        doc.add_text(DocItemLabel.TEXT, word, parent=pic, prov=prov(1))
    doc.add_picture(image=image(40, 40, (0, 200, 0)), prov=prov(1))  # an icon: skipped
    lst = doc.add_group(label=GroupLabel.LIST)
    doc.add_list_item("First step", enumerated=True, marker="1.", parent=lst, prov=prov(3))
    doc.add_list_item("Second step", enumerated=True, marker="", parent=lst, prov=prov(3))
    doc.add_list_item("A plain note", enumerated=False, marker="", parent=lst, prov=prov(3))
    doc.add_list_item("A bullet", enumerated=False, marker="•", parent=lst, prov=prov(3))
    doc.add_code("echo '<!-- page: 2 -->'\n", prov=prov(3))
    cells = [TableCell(text=t, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                       end_col_offset_idx=c + 1, column_header=r == 0)
             for r, row in enumerate([["Pin", "Value"], ["VDD", "3.3"], ["GND", "0"]]) for c, t in enumerate(row)]
    note = doc.add_text(DocItemLabel.FOOTNOTE, "Note_1: at 25 °C\nmeasured", prov=prov(3),
                        formatting=Formatting(italic=True))  # in the body before its table
    table = doc.add_table(data=TableData(num_rows=3, num_cols=2, table_cells=cells), prov=prov(3))
    table.footnotes.append(note.get_ref())
    doc.add_picture(image=image(300, 100, (10, 10, 200)), prov=prov(3))
    doc.add_picture(image=image(100, 300, (10, 200, 200)))  # no page: goes before the first marker
    return doc


def flat() -> DoclingDocument:
    doc = DoclingDocument(name="flat")
    doc.add_heading("Configuration_options", level=1)
    doc.add_text(DocItemLabel.TEXT, "Text with a_b and a\nline break.")
    cap = doc.add_text(DocItemLabel.CAPTION, "Diagram one\nwith_two lines", formatting=Formatting(italic=True))
    doc.add_picture(image=image(128, 128, (1, 2, 3)), caption=cap)
    doc.add_picture(image=image(128, 128, (4, 5, 6)), content_layer=ContentLayer.FURNITURE)  # appended at the end
    lst = doc.add_group(label=GroupLabel.LIST)
    doc.add_list_item("a) lettered", enumerated=True, marker="a)", parent=lst)
    doc.add_list_item("unmarked", enumerated=False, marker="", parent=lst)
    return doc


def lists() -> DoclingDocument:
    """List items that hold blocks (code, a table, a paragraph, a sub-list), as docmill makes from HTML."""
    doc = DoclingDocument(name="lists")
    doc.add_text(DocItemLabel.TEXT, "Steps:")
    outer = doc.add_group(label=GroupLabel.LIST)
    first = doc.add_list_item("Start the pool:", enumerated=False, marker="", parent=outer)
    doc.add_code("SQL> execute start_pool;\n  indented", parent=first)
    doc.add_list_item("A plain item", enumerated=False, marker="", parent=outer)
    rich = doc.add_list_item("", enumerated=False, marker="", parent=outer)
    run = doc.add_group(label=GroupLabel.INLINE, parent=rich)
    doc.add_text(DocItemLabel.TEXT, "Use ", parent=run)
    doc.add_code("x_y", parent=run)
    doc.add_text(DocItemLabel.TEXT, " then:", parent=run)
    cells = [TableCell(text=t, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                       end_col_offset_idx=c + 1, column_header=r == 0)
             for r, row in enumerate([["Flag", "Use"], ["-v", "verbose"]]) for c, t in enumerate(row)]
    doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=cells), parent=rich)
    sub = doc.add_group(label=GroupLabel.LIST, parent=rich)
    doc.add_list_item("sub one", enumerated=False, marker="", parent=sub)
    deep = doc.add_list_item("sub two", enumerated=False, marker="", parent=sub)
    doc.add_code("deep code", parent=deep)
    doc.add_text(DocItemLabel.TEXT, "A closing paragraph\nover two lines.", parent=rich)
    doc.add_list_item("Last item", enumerated=False, marker="", parent=outer)
    numbered = doc.add_group(label=GroupLabel.LIST)
    ten = doc.add_list_item("Tenth", enumerated=True, marker="10.", parent=numbered)
    doc.add_code("ten", parent=ten)
    lettered = doc.add_list_item("Lettered", enumerated=True, marker="b)", parent=numbered)
    doc.add_text(DocItemLabel.TEXT, "Lettered body.", parent=lettered)
    empty = doc.add_list_item("", enumerated=True, marker="", parent=numbered)
    doc.add_code("only a block", parent=empty)
    doc.add_text(DocItemLabel.TEXT, "After the lists.")
    # A table in a table cell: docling-core flattens it to its cells' text, without its caption.
    outer_cells = [TableCell(text=t, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                             end_col_offset_idx=c + 1, column_header=r == 0)
                   for r, row in enumerate([["Option", "Description"], ["range", ""]]) for c, t in enumerate(row)
                   if (r, c) != (1, 1)]
    table = doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=outer_cells))
    cell = doc.add_group(label=GroupLabel.UNSPECIFIED, parent=table)
    doc.add_text(DocItemLabel.TEXT, "Index options:", parent=cell)
    inner_cells = [TableCell(text=t, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                             end_col_offset_idx=c + (2 if (r, c) == (1, 0) else 1), column_header=r == 0)
                   for r, row in enumerate([["min", "max"], ["both_required", ""]]) for c, t in enumerate(row)
                   if (r, c) != (1, 1)]
    inner_cap = doc.add_text(DocItemLabel.CAPTION, "Range options", parent=cell)
    doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=inner_cells), caption=inner_cap, parent=cell)
    table.data.table_cells.append(RichTableCell(text="", ref=cell.get_ref(), start_row_offset_idx=1,
                                                end_row_offset_idx=2, start_col_offset_idx=1, end_col_offset_idx=2))
    return doc


def nested() -> DoclingDocument:
    """Blocks that sit directly in a nested list (PHP manual pages, as docmill reads them): a table with its caption,
    then a sub-list and a code block, and a code block in a list two levels down inside an item with blocks."""
    doc = DoclingDocument(name="nested")
    params = doc.add_group(label=GroupLabel.LIST)
    doc.add_list_item("value", enumerated=False, marker="", parent=params)
    options = doc.add_list_item("options", enumerated=False, marker="", parent=params)
    inner = doc.add_group(label=GroupLabel.LIST, parent=options)
    cells = [TableCell(text=t, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                       end_col_offset_idx=c + 1, column_header=r == 0)
             for r, row in enumerate([["Option", "Type"], ["algorithm", "string"]]) for c, t in enumerate(row)]
    caption = doc.add_text(DocItemLabel.CAPTION, "Encryption options", parent=inner)
    doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=cells), caption=caption, parent=inner)
    constants = doc.add_group(label=GroupLabel.LIST, parent=inner)
    doc.add_list_item("AEAD_DETERMINISTIC", enumerated=False, marker="", parent=constants)
    doc.add_list_item("AEAD_RANDOM", enumerated=False, marker="", parent=constants)
    doc.add_code("aws: {\n    key: <string>\n}", parent=inner)
    doc.add_text(DocItemLabel.TEXT, "Installation")
    steps = doc.add_group(label=GroupLabel.LIST)
    build = doc.add_list_item("Build it with one of:", enumerated=True, marker="1.", parent=steps)
    flavours = doc.add_group(label=GroupLabel.LIST, parent=build)
    generic = doc.add_list_item("generic", enumerated=False, marker="", parent=flavours)
    how = doc.add_group(label=GroupLabel.LIST, parent=generic)
    doc.add_code("./configure --with-pdo-odbc=generic\n\n# done", parent=how)
    return doc


def stations() -> DoclingDocument:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions(do_ocr=False, do_table_structure=True, generate_picture_images=True, images_scale=2.0)
    opts.table_structure_options.mode = TableFormerMode.ACCURATE
    converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
    result = converter.convert(str(OUT.parents[1] / "fixtures" / "stations.pdf"))
    if result.status != "success":
        sys.exit("Docling could not convert tests/fixtures/stations.pdf completely. Check its install and retry.")
    return result.document


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    docs = {"paged": paged, "flat": flat, "lists": lists, "nested": nested}
    if "--stations" in sys.argv:
        docs["stations"] = stations
    for name, make in docs.items():
        make().save_as_json(OUT / f"{name}.json", indent=None)
        print(OUT / f"{name}.json")


if __name__ == "__main__":
    main()
