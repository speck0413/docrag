"""Docling conversion for ingest (PDF, HTML, DOCX, PPTX, XLSX).

Output Markdown carries:
  <!-- page: N -->                         one marker per source page (paginated formats)
  ![fig_NNN (p.N): caption](<stem>_assets/fig_NNN.png)   each figure where it appears
  > [figure caption — <model>, unverified, p.N]          optional ingest-time caption
"""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
from typing import Any

from . import store

PLACEHOLDER = "<!-- image -->"
MIN_FIGURE_PX = 96


def docling_version() -> str:
    try:
        return importlib.metadata.version("docling")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _converter(ocr: bool) -> Any:
    """Docling's standard pipeline: layout model + TableFormer (ACCURATE) for PDFs; Office/HTML use Docling's parsers."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions(do_ocr=ocr, do_table_structure=True, generate_picture_images=True, images_scale=2.0)
    opts.table_structure_options.mode = TableFormerMode.ACCURATE
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})


def _page_of(item: Any) -> int:
    prov = getattr(item, "prov", None) or []
    return int(getattr(prov[0], "page_no", 0) or 0) if prov else 0


def fill_placeholders(md: str, blocks: list[str]) -> str:
    """Replace each image placeholder, in order, with the matching figure block ('' for skipped figures).
    Extra figures are appended under a Figures heading; extra placeholders are dropped."""
    parts = md.split(PLACEHOLDER)
    out = [parts[0]]
    for i, rest in enumerate(parts[1:]):
        out.append(blocks[i] if i < len(blocks) else "")
        out.append(rest)
    text = "".join(out)
    extra = [b for b in blocks[len(parts) - 1:] if b]
    if extra:
        text = text.rstrip("\n") + "\n\n## Figures\n\n" + "\n\n".join(extra) + "\n"
    return text


def convert_document(src: Path, stage: Path, md_name: str, *, ocr: bool = False,
                     caption_url: str = "", caption_model: str = "") -> tuple[str, str]:
    """Convert `src` with Docling; figures go to stage/<stem>_assets/. Returns (markdown, docling_version)."""
    from docling_core.types.doc import ImageRefMode

    doc = _converter(ocr).convert(str(src)).document
    stem = store.assets_stem(md_name)
    assets = stage / f"{stem}_assets"

    # One block per picture, numbered by its position in the document; '' when skipped (too small / no image).
    blocks: list[tuple[int, str]] = []
    for i, pic in enumerate(doc.pictures, 1):
        page = _page_of(pic)
        img = pic.get_image(doc)
        if img is None or img.size[0] < MIN_FIGURE_PX or img.size[1] < MIN_FIGURE_PX:
            blocks.append((page, ""))
            continue
        assets.mkdir(parents=True, exist_ok=True)
        name = f"fig_{i:03d}.png"
        img.save(assets / name, format="PNG")
        cap = " ".join((pic.caption_text(doc) or "").split())
        tag = f"fig_{i:03d} (p.{page})" if page else f"fig_{i:03d}"
        block = f"![{tag}: {cap}]({stem}_assets/{name})" if cap else f"![{tag}]({stem}_assets/{name})"
        if caption_url and caption_model:
            from .vision import caption_figure

            try:
                block += "\n" + caption_figure(assets / name, base_url=caption_url, model=caption_model, source_page=page,
                                               existing_caption=cap)
            except Exception as exc:  # captioning is best effort; the figure itself is kept
                block += f"\n> [figure caption failed: {exc}]"
        blocks.append((page, block))

    pages = sorted(doc.pages) if doc.pages else []
    if not pages:
        md = doc.export_to_markdown(image_mode=ImageRefMode.PLACEHOLDER, image_placeholder=PLACEHOLDER)
        return fill_placeholders(md, [b for _, b in blocks]), docling_version()

    parts = []
    for p in pages:
        md = doc.export_to_markdown(image_mode=ImageRefMode.PLACEHOLDER, image_placeholder=PLACEHOLDER, page_no=p)
        parts.append(f"<!-- page: {p} -->\n\n" + fill_placeholders(md, [b for pg, b in blocks if pg == p]).strip("\n"))
    unplaced = [b for pg, b in blocks if pg not in pages and b]
    text = "\n\n".join(parts) + "\n"
    if unplaced:
        text = fill_placeholders(text, unplaced)
    return text, docling_version()


def ingest_path(md_root: Path, raw_root: Path, rel_name: str, src: Path, o: store.IngestOpts, *,
                ocr: bool = False, caption_url: str = "", caption_model: str = "",
                index: bool = False, source_url: str = "", source_version: str = "") -> dict[str, Any]:
    """Ingest one file from disk; with `index`, refresh its folder's search index afterwards."""
    def convert(stage: Path, md_name: str) -> tuple[str, str]:
        return convert_document(src, stage, md_name, ocr=ocr, caption_url=caption_url,
                                caption_model=caption_model)

    res = store.ingest_file(md_root, raw_root, rel_name, src.read_bytes(), o, convert=convert,
                            source_url=source_url, source_version=source_version)
    if index and res["status"] == "ingested":
        from . import search

        search.refresh_folder(md_root, res["path"])
    return res
