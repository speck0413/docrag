"""Docling v2 conversion pipeline: raw docs -> canonical Markdown + extracted PNGs + VLM image descriptions."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .taxonomy import SourceMeta, discover_sources

# Minimum pixel dimension to consider an extracted image worth VLM-describing (skip logos/icons)
MIN_IMAGE_DIM = 96


@dataclass
class ConvertStats:
    converted: int = 0
    skipped: int = 0
    failed: int = 0
    images_extracted: int = 0
    images_described: int = 0
    elapsed_s: float = 0.0
    errors: list[tuple[str, str]] | None = None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _describe_image_vlm(
    img_path: Path,
    *,
    base_url: str,
    model: str,
    api_key: str = "none",
    caption: str = "",
) -> str:
    """Call an OpenAI-compatible VLM (e.g. qwen4-35b-a3b on homeai) to transcribe technical figures."""
    from openai import OpenAI

    client = OpenAI(base_url=base_url, api_key=api_key, timeout=60.0)
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    prompt = (
        "You are transcribing a technical diagram, chart, pinout, timing diagram, or figure from "
        "engineering documentation for full-text search. Be concise and factual. Extract ALL visible "
        "labels, pin names/numbers, signal names, numeric values, units, min/max specs, axes, and "
        "relationships shown in the image. Do not speculate."
    )
    if caption:
        prompt += f"\nFigure caption: {caption}"

    resp = client.chat.completions.create(
        model=model,
        temperature=0.0,
        max_tokens=512,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ],
    )
    return (resp.choices[0].message.content or "").strip()


def _extract_headings(md_text: str) -> list[str]:
    headings: list[str] = []
    for line in md_text.splitlines():
        m = re.match(r"^(#{1,4})\s+(.+)$", line.strip())
        if m:
            headings.append(m.group(2).strip())
    return headings


def _build_converter(do_ocr: bool = False) -> Any:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption

    pdf_opts = PdfPipelineOptions()
    pdf_opts.do_ocr = do_ocr
    pdf_opts.do_table_structure = True
    pdf_opts.table_structure_options.mode = TableFormerMode.ACCURATE
    pdf_opts.generate_picture_images = True
    pdf_opts.images_scale = 1.5

    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_opts),
        }
    )


def convert_corpus(
    raw_root: Path,
    md_root: Path,
    *,
    force: bool = False,
    do_ocr: bool = False,
    vlm_url: str | None = None,
    vlm_model: str | None = None,
    vlm_api_key: str = "none",
    max_vlm_images_per_doc: int = 30,
    include_glob: str | None = None,
) -> ConvertStats:
    """Convert raw corpus files into canonical Markdown + extracted PNGs + manifest.tsv."""
    from docling_core.types.doc import ImageRefMode

    t0 = time.perf_counter()
    md_root.mkdir(parents=True, exist_ok=True)
    state_path = md_root / ".convert_state.json"
    state: dict[str, dict[str, Any]] = {}
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))

    sources = discover_sources(raw_root)
    if include_glob:
        from fnmatch import fnmatch

        sources = [s for s in sources if fnmatch(s.rel_path, include_glob)]

    stats = ConvertStats(errors=[])
    converter = None  # lazy init so skip-only runs don't load torch

    manifest_rows: list[str] = [
        "doc_id\tpriority\tcategory\tvendor\ttool\tversion\tmd_path\traw_path\ttitle\theadings"
    ]

    for idx, src in enumerate(sources, 1):
        out_md = md_root / Path(src.rel_path).with_suffix(".md")
        out_assets = out_md.parent / f"{out_md.stem}_assets"
        file_hash = _sha256_file(src.abs_path)
        prev = state.get(src.rel_path)

        if not force and prev and prev.get("sha256") == file_hash and out_md.is_file():
            stats.skipped += 1
            title = prev.get("title", out_md.stem)
            headings_str = prev.get("headings", "")
            manifest_rows.append(
                f"{idx}\t{src.priority:.1f}\t{src.category}\t{src.vendor}\t{src.tool}\t"
                f"{src.version}\t{out_md.relative_to(md_root).as_posix()}\t{src.rel_path}\t"
                f"{title}\t{headings_str}"
            )
            continue

        out_md.parent.mkdir(parents=True, exist_ok=True)
        try:
            ext = src.abs_path.suffix.lower()
            if ext == ".md":
                # Already Markdown: copy verbatim with YAML frontmatter header
                body = src.abs_path.read_text(encoding="utf-8", errors="replace")
                md_text = body
            else:
                if converter is None:
                    converter = _build_converter(do_ocr=do_ocr)
                conv = converter.convert(str(src.abs_path))
                doc = conv.document

                # Extract picture images if present
                described_blocks: list[tuple[str, str]] = []
                if getattr(doc, "pictures", None):
                    out_assets.mkdir(parents=True, exist_ok=True)
                    vlm_count = 0
                    for pic_i, pic in enumerate(doc.pictures, 1):
                        img = pic.get_image(doc) if hasattr(pic, "get_image") else None
                        if img is None:
                            continue
                        w, h = img.size
                        if w < MIN_IMAGE_DIM or h < MIN_IMAGE_DIM:
                            continue
                        img_name = f"fig_{pic_i:03d}.png"
                        img_file = out_assets / img_name
                        img.save(img_file, format="PNG")
                        stats.images_extracted += 1
                        caption = ""
                        if hasattr(pic, "caption_text"):
                            try:
                                caption = pic.caption_text(doc) or ""
                            except Exception:
                                caption = ""
                        rel_img = f"{out_assets.name}/{img_name}"
                        desc = ""
                        if vlm_url and vlm_model and vlm_count < max_vlm_images_per_doc:
                            try:
                                desc = _describe_image_vlm(
                                    img_file,
                                    base_url=vlm_url,
                                    model=vlm_model,
                                    api_key=vlm_api_key,
                                    caption=caption,
                                )
                                stats.images_described += 1
                                vlm_count += 1
                            except Exception as e:
                                desc = f"[VLM error: {e}]"
                        described_blocks.append((rel_img, f"{caption}\n{desc}".strip()))

                md_text = doc.export_to_markdown(image_mode=ImageRefMode.PLACEHOLDER)

                # Append extracted figures + VLM descriptions in a dedicated section (and link assets)
                if described_blocks:
                    fig_lines = ["\n\n## Extracted Figures & Diagrams\n"]
                    for rel_img, desc in described_blocks:
                        fig_lines.append(f"### Figure: `{rel_img}`\n")
                        fig_lines.append(f"![{rel_img}]({rel_img})\n")
                        if desc:
                            fig_lines.append(f"{desc}\n")
                    md_text += "\n".join(fig_lines)

            # Prepend compact provenance header for grep & agent citations
            header = (
                f"<!-- docrag: doc_id={idx} category={src.category} vendor={src.vendor} "
                f"tool={src.tool} version={src.version} priority={src.priority:.1f} "
                f"source={src.rel_path} -->\n\n"
            )
            full_md = header + md_text
            out_md.write_text(full_md, encoding="utf-8")

            headings = _extract_headings(md_text)
            title = (headings[0] if headings else out_md.stem).replace("\t", " ").replace("\n", " ")
            headings_str = " | ".join(headings[:12]).replace("\t", " ").replace("\n", " ")

            state[src.rel_path] = {
                "sha256": file_hash,
                "title": title,
                "headings": headings_str,
                "md_path": out_md.relative_to(md_root).as_posix(),
            }
            manifest_rows.append(
                f"{idx}\t{src.priority:.1f}\t{src.category}\t{src.vendor}\t{src.tool}\t"
                f"{src.version}\t{out_md.relative_to(md_root).as_posix()}\t{src.rel_path}\t"
                f"{title}\t{headings_str}"
            )
            stats.converted += 1
        except Exception as exc:
            stats.failed += 1
            if stats.errors is not None:
                stats.errors.append((src.rel_path, str(exc)))

    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    (md_root / "manifest.tsv").write_text("\n".join(manifest_rows) + "\n", encoding="utf-8")
    stats.elapsed_s = time.perf_counter() - t0
    return stats
