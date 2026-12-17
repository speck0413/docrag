"""Docling conversion for ingest (PDF, HTML, DOCX, PPTX, XLSX).

Output Markdown carries:
  <!-- page: N -->                         one marker per source page (paginated formats)
  ![fig_NNN (p.N): caption](<stem_assets/fig_NNN.png>)   each figure where it appears
  > [figure caption — <model>, unverified, p.N]          optional ingest-time caption
"""

from __future__ import annotations

import bisect
import importlib.metadata
import json
import os
import subprocess
import re
import shutil
import tempfile
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote

from . import store

# Marks where the exporter put each picture. Random per process, so no text in a document (such as a literal
# "<!-- image -->", Docling's default, in a code block) can take a picture's place.
PLACEHOLDER = f"<!-- docrag-picture-{os.urandom(16).hex()} -->"
MIN_FIGURE_PX = 96


def docling_version() -> str:
    try:
        return importlib.metadata.version("docling")
    except importlib.metadata.PackageNotFoundError:
        return ""


class ConverterMissing(ValueError):
    """The configured converter isn't installed: nothing is wrong with the document."""


def _converter(ocr: bool) -> Any:
    """Docling's standard pipeline: layout model + TableFormer (ACCURATE) for PDFs; Office/HTML use Docling's parsers."""
    try:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
        from docling.document_converter import DocumentConverter, PdfFormatOption
    except ModuleNotFoundError as missing:
        if (missing.name or "").partition(".")[0] != "docling":
            raise  # Docling is there but broken: show the real error
        raise ConverterMissing('Docling is not installed in this writer, which was set up for docmill. Convert with docmill '
                         '(converter = "docmill" in docrag.toml, and no --converter docling), or install the writer '
                         'without --docmill to convert with Docling.') from None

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


def _ocr_text(doc: Any, pic: Any) -> str:
    """Words docmill's OCR recognized inside a figure that has no text layer (a scanned drawing), kept as the
    picture's text children. The Markdown export leaves them out, so they are listed like `_figure_text`."""
    words = []
    for ref in getattr(pic, "children", None) or []:
        text = getattr(ref.resolve(doc), "text", "")
        if text and text.strip():
            words.append(" ".join(text.split()))
    return " · ".join(words)


def _figure_text(pdf: Any, pic: Any, cache: dict, stack: ExitStack) -> str:
    """Words the PDF itself prints inside a figure (pin numbers, part values, axis labels) from the text layer,
    so they can be grepped. Docling leaves them out of the Markdown. Empty for raster figures and non-PDFs."""
    if pdf is None or not getattr(pic, "prov", None):
        return ""
    prov = pic.prov[0]
    try:
        if prov.page_no < 1:
            return ""
        if prov.page_no not in cache:
            page = pdf[prov.page_no - 1]
            stack.callback(_close, page)
            text_page = page.get_textpage()
            stack.callback(_close, text_page)
            cache[prov.page_no] = page, text_page
        page, text_page = cache[prov.page_no]
        b = prov.bbox.to_bottom_left_origin(page.get_height())
        text = text_page.get_text_bounded(left=b.l, bottom=b.b, right=b.r, top=b.t)
        return " · ".join(" ".join(ln.split()) for ln in text.splitlines() if ln.strip())
    except Exception:  # text-layer extraction is a bonus; the figure itself is kept regardless
        return ""


def _docmill(src: Path, binary: str) -> Any:
    from docling_core.types.doc import DoclingDocument

    binary = os.environ.get("DOCRAG_DOCMILL") or binary
    with tempfile.TemporaryDirectory(prefix="docrag-docmill-") as output:
        try:
            run = subprocess.run(
                [binary, "convert", str(src.resolve()), "--to", "json", "--image-export-mode", "embedded", "-o", output],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False,
            )
        except FileNotFoundError:
            raise ValueError("Install docmill on PATH or set DOCRAG_DOCMILL to its executable.") from None
        if run.returncode:
            detail = run.stderr.decode(errors="replace").strip()[-2000:]
            raise ValueError(f"docmill exited with status {run.returncode}. {detail}")
        graph = Path(output) / (src.stem + ".json")
        if not graph.is_file():
            raise ValueError("docmill produced no JSON. Check the installed version.")
        data = json.loads(graph.read_bytes())
        _drop_docmill_meta(data)
        return DoclingDocument.model_validate(data)


def _drop_docmill_meta(node: Any) -> None:
    """docling-core prints unknown item metadata into the Markdown (docmill's `docmill__label_rows` became a stray
    `[2]` line), so drop docmill's own keys before export."""
    if isinstance(node, dict):
        meta = node.get("meta")
        if isinstance(meta, dict):
            for key in [k for k in meta if k.startswith("docmill__")]:
                del meta[key]
        for value in node.values():
            _drop_docmill_meta(value)
    elif isinstance(node, list):
        for value in node:
            _drop_docmill_meta(value)


def _docling(src: Path, ocr: bool) -> Any:
    result = _converter(ocr).convert(str(src))
    if result.status != "success":
        pages = sorted({err.page_no for err in result.errors if getattr(err, "page_no", None)})
        detail = ", ".join(map(str, pages)) or "unknown"
        raise ValueError(f"Conversion incomplete for {src.name}. Failed pages: {detail}. Check the source and retry.")
    return result.document


def convert_document(src: Path, stage: Path, md_name: str, *, converter: str = "docling", docmill_binary: str = "docmill",
                     ocr: bool = False, caption_url: str = "", caption_model: str = "",
                     exporter: str = "python") -> tuple[str, str]:
    """Use the selected graph producer and a common Markdown and image exporter."""
    if exporter not in ("python", "rust"):
        raise ValueError("Choose python or rust as the exporter.")
    if converter == "docmill":
        if ocr:
            raise ValueError("--ocr is for --converter docling. docmill runs its own OCR on pages without a text layer.")
        doc = _docmill(src, docmill_binary)
        if src.suffix.lower() == ".pdf" and not doc.pages:
            raise ValueError("docmill returned no PDF pages. Check for encryption or damage and retry.")
        version = f"docmill/schema-{doc.version}"
    elif converter == "docling":
        doc = _docling(src, ocr)
        version = docling_version()
    else:
        raise ValueError("Choose docling or docmill as the converter.")
    with ExitStack() as stack:
        pdf = None
        if src.suffix.lower() == ".pdf":
            with suppress(Exception):
                import pypdfium2

                pdf = pypdfium2.PdfDocument(str(src))
                stack.callback(_close, pdf)
        if exporter == "rust":
            return _export_rust(doc, stage, md_name, pdf, stack, ocr_words=converter == "docmill",
                                caption_url=caption_url, caption_model=caption_model), version
        return _export(doc, stage, md_name, pdf, stack, caption_url, caption_model,
                       index_pages=converter == "docmill" and src.suffix.lower() == ".pdf",
                       ocr_words=converter == "docmill"), version


def _close(resource: Any) -> None:
    with suppress(Exception):
        resource.close()


def _page_bodies(doc: Any) -> dict[int, Any]:
    """Limit repeated core walks to relevant roots. Core rebuilds page-local references when filtering each view."""
    from docling_core.types.doc import ContentLayer

    children: dict[int, list] = {p: [] for p in doc.pages}
    for ref in doc.body.children:
        pages = set()
        for item, _ in doc.iterate_items(root=ref.resolve(doc), with_groups=True, traverse_pictures=True,
                                         included_content_layers=set(ContentLayer)):
            pages.update(prov.page_no for prov in getattr(item, "prov", []))
            for cap in getattr(item, "captions", []):
                pages.add(_page_of(cap.resolve(doc)))
        # Preserve unlocated roots and the order of mixed-page groups.
        for page in pages or doc.pages:
            if page in children:
                children[page].append(ref)
    return {p: doc.body.model_copy(update={"children": refs}) for p, refs in children.items()}


def _export(doc: Any, stage: Path, md_name: str, pdf: Any, stack: ExitStack,
            caption_url: str, caption_model: str, *, index_pages: bool = False, ocr_words: bool = False) -> str:
    from docling_core.types.doc import ImageRefMode

    cache: dict = {}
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
        store.check_names(assets, name)
        img.save(assets / name, format="PNG")
        cap = " ".join((pic.caption_text(doc) or "").split())
        tag = f"fig_{i:03d} (p.{page})" if page else f"fig_{i:03d}"
        if cap:
            tag += ": " + cap.replace("\\", "\\\\").replace("[", r"\[").replace("]", r"\]")
        block = f"![{tag}](<{quote(stem)}_assets/{name}>)"
        if words := _figure_text(pdf, pic, cache, stack):
            block += f"\n> [text in figure, from the PDF: {words}]"
        elif ocr_words and (words := _ocr_text(doc, pic)):
            block += f"\n> [text in figure, read by OCR: {words}]"
        if caption_url and caption_model:
            from .vision import caption_figure

            try:
                block += "\n" + caption_figure(assets / name, base_url=caption_url, model=caption_model, source_page=page,
                                               existing_caption=cap)
            except Exception as exc:  # captioning is best effort; the figure itself is kept
                block += f"\n> [figure caption failed: {exc}]"
        blocks.append((page, block))

    # Placeholders follow the body tree, so fill them with the body pictures in that order (a header picture in the
    # furniture layer, or a picture listed out of tree order, must not take another picture's place).
    block_of = {pic.self_ref: block for pic, (_, block) in zip(doc.pictures, blocks)}
    placed: set[str] = set()

    # Body pictures in tree order, each under the page the exporter places it on: its first provenance page (a
    # picture spanning pages must not fill a slot on its later pages). One walk of the tree serves every page.
    by_page: dict[int | None, list[str]] = {None: []}
    for item, _ in doc.iterate_items():
        if item.self_ref in block_of:
            by_page[None].append(item.self_ref)
            by_page.setdefault(_page_of(item), []).append(item.self_ref)

    def in_order(page_no=None):
        refs = by_page.get(page_no, [])
        placed.update(refs)
        return [block_of.get(ref, "") for ref in refs]

    pages = sorted(doc.pages) if doc.pages else []
    if not pages:
        md = doc.export_to_markdown(image_mode=ImageRefMode.PLACEHOLDER, image_placeholder=PLACEHOLDER)
        return fill_placeholders(md, in_order() + [block_of[r] for r in block_of if r not in placed and block_of[r]])

    parts = []
    bodies = _page_bodies(doc) if index_pages and len(pages) > 100 and pages[0] == 1 else {}
    for p in pages:
        view = doc.model_copy(update={"body": bodies[p]}).filter(page_nrs={p}) if bodies else doc
        md = view.export_to_markdown(image_mode=ImageRefMode.PLACEHOLDER, image_placeholder=PLACEHOLDER, page_no=p)
        parts.append(f"<!-- page: {p} -->\n\n" + fill_placeholders(md, in_order(p)).strip("\n"))
    # A picture outside the body tree (a header picture in the furniture layer) goes at the end of its own page, so
    # the page markers attribute it correctly; one with no page goes before the first marker, claiming none.
    unplaced: dict[int, list[str]] = {}
    for pic, (page, block) in zip(doc.pictures, blocks):
        if block and pic.self_ref not in placed:
            unplaced.setdefault(page if page in pages else 0, []).append(block)
    for at, p in enumerate(pages):
        if p in unplaced:
            parts[at] = fill_placeholders(parts[at], unplaced[p])
    text = "\n\n".join(parts) + "\n"
    if 0 in unplaced:
        text = fill_placeholders("", unplaced[0]).lstrip("\n") + "\n" + text
    return text


def _export_rust(doc: Any, stage: Path, md_name: str, pdf: Any, stack: ExitStack, *, ocr_words: bool,
                 caption_url: str = "", caption_model: str = "") -> str:
    """`_export` done by `docrag export-md` (exporter = "rust"): the same Markdown and figures, the figure PNGs
    with the same pixels. The words a PDF prints inside each figure still come from pypdfium2, passed in."""
    from docling_core.types.doc import ImageRefMode

    binary = os.environ.get("DOCRAG_BIN") or shutil.which("docrag")
    if not binary:
        raise ConverterMissing('exporter = "rust" needs the docrag program. Put docrag on PATH or set DOCRAG_BIN to it.')
    assets = stage / f"{store.assets_stem(md_name)}_assets"
    if last := max((i for i, pic in enumerate(doc.pictures, 1) if pic.image is not None), default=0):
        store.check_names(assets, f"fig_{last:03d}.png")  # the longest figure name
    cache: dict = {}
    words = {pic.self_ref: text for pic in doc.pictures if (text := _figure_text(pdf, pic, cache, stack))}
    with tempfile.TemporaryDirectory(prefix="docrag-export-") as td:
        graph, figure_text, out = Path(td) / "graph.json", Path(td) / "figure-text.json", Path(td) / "export.md"
        doc.save_as_json(graph, image_mode=ImageRefMode.EMBEDDED, indent=None)
        figure_text.write_text(json.dumps(words), encoding="utf-8")
        cmd = [binary, "export-md", str(graph), "--stage", str(stage), "--name", md_name, "--out", str(out),
               "--figure-text", str(figure_text)] + (["--ocr-words"] if ocr_words else [])
        if caption_url and caption_model:
            cmd += [f"--caption-url={caption_url}", f"--caption-model={caption_model}"]
        try:
            run = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 check=False)
        except OSError as exc:
            raise ConverterMissing(f"Cannot run {binary} for exporter = \"rust\" ({exc.strerror}). Set DOCRAG_BIN to the "
                             "docrag program.") from None
        if run.returncode:
            detail = run.stderr.decode(errors="replace").strip()[-2000:]
            raise ValueError(f"docrag export-md exited with status {run.returncode}. {detail}")
        return out.read_bytes().decode("utf-8")


# Only inline raster links within the submitted tree are importable.
# A plain destination may hold parentheses nested two deep or escaped; a title may use "", '' or ().
# Whitespace runs are possessive and a run inside the destination must be followed by more of it, so a link left
# unfinished (`![x](` and many spaces) fails in linear time instead of trying every split of the spaces.
_IMAGE = re.compile(
    r"""!\[((?:\\.|[^\[\]\\\n]|\[(?:\\.|[^\[\]\\\n])*\])*)\]\(\s*+(?:<([^<>\n]+)>|((?:\\.|[^()\s\\]|[^\S\n]++(?=[^\s)])|\((?:\\.|[^()\n\\]|\((?:\\.|[^()\n\\])*\))*\))+?))(?:\s++("(?:\\.|[^"\n\\])*"|'(?:\\.|[^'\n\\])*'|\((?:\\.|[^()\n\\])*\)))?\s*+\)"""
)

_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
_QUOTE = re.compile(r"(?: {0,3}>[ \t]?)*")
_TICKS = re.compile(r"`+")
_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")
_LIST_ITEM = re.compile(r" {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$)")  # ASCII digits only, as in CommonMark
_MARKER = re.compile(r"( *)([-+*]|[0-9]{1,9}[.)])([ \t]*)")


def _indent(line: str) -> int:
    """Leading columns, a tab counting to the next multiple of 4."""
    col = 0
    for ch in line:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col += 4 - col % 4
        else:
            break
    return col


def _content_start(item: str) -> tuple[int, int]:
    """Where a list item's content starts, as (column, index in the line): `- x` 2, `1. x` 3, `-   x` 4, `-\tx` 4
    (more than 4 columns of gap, or none, count as 1). A tab widens the column but is one character."""
    line = item.rstrip("\r\n")
    lead, marker, gap = _MARKER.match(line).groups()
    start = col = len(lead) + len(marker)
    for ch in gap:
        col += 1 if ch == " " else 4 - col % 4
    if line[start + len(gap):] and 1 <= col - start <= 4:
        return col, start + len(gap)
    return start + 1, start + min(len(gap), 1)


def _content_column(item: str) -> int:
    return _content_start(item)[0]
_BLOCK = re.compile(r" {0,3}(?:#{1,6}(?:[ \t]|$)|<!--|(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$))")
# A thematic break (never a list item), or a setext underline (any `-` or `=` run under a paragraph line):
# either ends the block.
_RULE = re.compile(r" {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})")
_SETEXT = re.compile(r" {0,3}(?:=+|-+)[ \t]*")


class _Run(NamedTuple):
    s: int
    e: int

    def start(self):
        return self.s

    def end(self):
        return self.e


def _lines(text):
    """Lines ending at \n only, as the reader splits them (str.splitlines also splits at \r, \f, U+2028 ...)."""
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


_PARAGRAPH_END = re.compile(r"\n[ \t\r]*(?:\n|$)")  # a blank line, LF or CRLF


def _multiline_alts(text):
    """Alt texts of inline images (`![alt](`) whose brackets pair across a line break within one paragraph, in one
    pass: each scan resumes where the previous construct ended."""
    pos = 0
    while (at := text.find("![", pos)) != -1:
        depth, i, crossed = 1, at + 2, False
        while i < len(text):
            c = text[i]
            if c == "\\":
                i += 1
            elif c == "\n":
                if _PARAGRAPH_END.match(text, i):
                    break
                crossed = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    if crossed and text.startswith("(", i + 1):
                        yield text[at + 2:i]
                    break
            i += 1
        pos = i + 1


# Text where `![` starts no image, within one line: an HTML comment (to its end or the line's) or an autolink.
# The reader uses the same pattern (`literal_rx` in store.rs).
_LITERAL_SPANS = re.compile(r"<!--.*?(?:-->|$)|<[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*>", re.M)
# Where one can start: found first, so a start inside inline code is skipped without matching to the line's end.
_LITERAL_START = re.compile(r"<!--|<[A-Za-z][A-Za-z0-9+.\-]{1,31}:")


def _image_links(text):
    """Inline images in prose, as CommonMark reads them: not code, not an escaped `\\![`, not inside an
    autolink (`<https://x![a](b.png)>` is one link) and not after an HTML comment opened on the same line. The
    reader (`literal_at` in store.rs) applies the same rules. A comment or autolink that starts inside an inline
    code span is code, not a literal span; the scan for one resumes at the next character."""
    code = []  # inline code spans, in order, recorded by the scan before any link after them is yielded

    def in_code(pos):
        k = bisect.bisect_right(code, (pos, float("inf"))) - 1
        return k >= 0 and code[k][0] <= pos < code[k][1]
    # The next place a literal span may start, and its match once judged. A start is judged only when it lies
    # before the current link: every code span before the link is known by then, so the verdict is final, and the
    # full match (which can run to the line's end) is made at most once per start.
    start, span = _LITERAL_START.search(text), None
    for link in _prose_image_links(text, code):  # in order, so one pass over the starts
        at = link.start()
        slashes = 0
        while at - slashes > 0 and text[at - slashes - 1] == "\\":
            slashes += 1
        if slashes % 2:
            continue
        while start and start.start() < at:
            if span is None and not in_code(start.start()):
                span = _LITERAL_SPANS.match(text, start.start())
            if span is not None and span.end() > at:
                break  # the link is inside this literal span
            resume = start.start() + 1 if span is None else max(span.end(), start.start() + 1)
            start, span = _LITERAL_START.search(text, resume), None
        if start and start.start() < at:
            continue
        yield link


def _prose_image_links(text, code=None):
    """Search prose only. Fences take precedence over inline backtick runs."""
    def prose(start, end):
        # Left to right, as CommonMark: an opening run honours a backslash escape (an odd run of backslashes takes
        # its first backtick); the span closes at the next run of the same length, where escapes do not apply.
        # Unmatched runs are literal text.
        raw = [(m.start(), m.end()) for m in _TICKS.finditer(text, start, end)]
        by_width = {}
        for i, (s, e) in enumerate(raw):
            by_width.setdefault(e - s, []).append(i)
        runs, closes, pos, i = [], {}, start, 0
        scanned = start  # no literal span starts in [pos, scanned)
        while i < len(raw):
            at, run_end = raw[i]
            if at < pos:
                i += 1
                continue
            # A comment or autolink that starts first wins (CommonMark): backticks inside it open no code span.
            # Neither start token contains a backtick, so none straddles `at`.
            lit = _LITERAL_START.search(text, max(pos, scanned), at)
            if lit:
                m = _LITERAL_SPANS.match(text, lit.start(), end)
                pos = m.end() if m and m.end() > lit.start() else lit.start() + 1
                continue
            scanned = at
            slashes = 0
            while at - slashes - 1 >= pos and text[at - slashes - 1] == "\\":
                slashes += 1
            s = at + slashes % 2
            later = by_width.get(run_end - s, [])
            k = bisect.bisect_right(later, i)
            if s == run_end or k == len(later):
                i += 1
                continue
            j = later[k]
            runs.append(_Run(s, raw[j][1]))
            closes[s] = pos = raw[j][1]
            i = j + 1
        # Only the opening ! must be prose. Inline code can occur inside the alt text.
        links = _IMAGE.finditer(text, start, end)
        link = next(links, None)
        for run in runs:
            if run.start() < start or run.start() not in closes:
                continue
            while link and link.start() < run.start():
                yield link
                link = next(links, None)
            start = closes[run.start()]
            if code is not None:
                code.append((run.start(), start))
            while link and link.start() < start:
                link = next(links, None)
        if link:
            yield link
            yield from links

    start = offset = 0
    closing, fence_strip = None, 0
    # An indented line is code only after a blank line (or another code line) outside a list: indented text after
    # a paragraph is a continuation, and indented text in a list belongs to the item (CommonMark).
    blank_before, list_col, in_code = True, 0, False  # list_col: the open list item's content column, or 0
    depth_before = 0
    for line in _lines(text):
        prefix = _QUOTE.match(line)
        depth = prefix[0].count(">")
        body = line[prefix.end():]
        end = offset + len(line)
        blank = not body.strip()
        fence_end = False
        if closing and depth < fence_depth:
            closing = None  # Leaving a quote also ends its unclosed fence.
        bare = body.rstrip("\r\n")
        thematic = not closing and bool(_RULE.fullmatch(bare))
        rule = thematic or (not closing and not blank_before and bool(_SETEXT.fullmatch(bare)))
        item = not rule and bool(_LIST_ITEM.match(body))
        # inside a list item, fences are read from its content column; one can also start on the item's own line
        # (`10. ~~~`), read from that item's column
        inner = body[list_col:] if list_col and body[:list_col] == " " * list_col else body
        marker_fence = item and _FENCE.match(body.rstrip("\r\n")[_content_start(body)[1]:])
        if closing:
            if depth == fence_depth and closing.fullmatch(
                    body[fence_strip:] if body[:fence_strip] == " " * fence_strip else body):
                closing = None
                fence_end = True
            start = end
            blank = False
        elif not blank and body.startswith(("    ", "\t")) and (in_code or (blank_before and not list_col)):
            yield from prose(start, offset)
            start = end
            in_code = True
        elif opening := (_FENCE.match(inner) or marker_fence):
            if opening is marker_fence:
                list_col = _content_column(body)
            yield from prose(start, offset)
            fence_depth, fence_strip = depth, list_col if opening is marker_fence else len(body) - len(inner)
            if opening is not marker_fence and _indent(body) < list_col:
                list_col = 0  # a fence left of the list item's content ends the list
            closing = re.compile(rf" {{0,3}}{opening[1][0]}{{{len(opening[1])},}}[ \t\r\n]*")
            start = end
            in_code = False
        elif not blank:
            in_code = False
            if item:
                list_col = _content_column(body)
            elif thematic and _indent(body) < list_col:
                list_col = 0  # a thematic break left of the list item's content ends the list
            elif blank_before and not body.startswith((" ", "\t")):
                list_col = 0  # an unindented paragraph after a blank line ends the list
        block = not rule and _BLOCK.match(body)
        if start <= offset and (blank or block or rule or depth != depth_before):
            # Code spans never cross a paragraph: pair backticks within each block (a heading, an HTML line such
            # as a page marker, a list item, or entering or leaving a quote starts a new one; a heading or HTML
            # line also ends it, as does a thematic break or setext underline).
            yield from prose(start, offset)
            start = offset
            if blank or rule or (block and not item):
                yield from prose(offset, end)
                start = end
        depth_before = depth
        # a heading is a whole block, so an indented line right after it starts code, as after a blank line
        blank_before = blank or rule or fence_end or bool(not closing and _HEADING.match(body))
        offset = end
    yield from prose(start, len(text))


def _linked_images(snapshot, src, root, warnings):
    import hashlib
    import posixpath
    from urllib.parse import unquote, urlsplit

    # Keep the ordinary Markdown path streaming for large generated manuals.
    with snapshot.open("rb") as source:
        previous = b""
        while chunk := source.read(65536):
            if b"![" in previous + chunk:
                break
            previous = chunk[-1:]
        else:
            return "", None, False
    text = snapshot.read_bytes().decode("utf-8", errors="replace")
    images = {}
    seen = set()
    slot = 0  # figures are numbered by link position, present or not, so completing an import keeps every number
    missing = False
    digest = hashlib.sha256()
    links = list(_image_links(text))
    aliasing = []
    if warnings is not None:
        prose_at = {m.start() for m in links}
        outside_code = {m.start() for m in _prose_image_links(text)}
        for m in _IMAGE.finditer(text):
            target = m[2] or m[3]
            if m.start() not in prose_at and not urlsplit(target).scheme and store.ext_lower(target) in store.IMAGE_EXTS:
                where = ("is escaped or inside an HTML comment or autolink" if m.start() in outside_code
                         else "is inside code")
                warnings.append(f"Left image link {target} in {src.name} unchanged because it {where}.")
        for m in re.finditer(r"!\[(?:\\.|[^\[\]\\\n]|\[(?:\\.|[^\[\]\\\n])*\])*\]\[[^\]\n]*\]", text):
            warnings.append(f"Left reference-style image {m[0]} in {src.name} unchanged. docrag imports inline "
                            "image links only: write it as ![alt](file.png) to import the image.")
        # Alt text across a line break: CommonMark allows it, docrag's figure parsing does not (nor do readers' citations).
        for alt in _multiline_alts(text):
            alt = " ".join(alt.split())
            warnings.append(f"Left image ![{alt}](…) in {src.name} unchanged because its alt text runs across lines. "
                            "Put the whole link on one line to import the image.")
    for match in links:
        link = match[2] or match[3]
        if link in seen:
            continue
        seen.add(link)
        url = urlsplit(link)
        if url.scheme or url.netloc or link.startswith("/"):
            continue
        target = unquote(url.path if match[2] else re.sub(r"\\([!-/:-@[-`{-~])", r"\1", url.path))
        raster = store.ext_lower(target) in store.IMAGE_EXTS
        if raster:
            slot += 1
        if root and raster:
            rel = posixpath.normpath(posixpath.join(src.parent.relative_to(root).as_posix(), target))
            if not any(p.startswith(".") for p in rel.split("/")) and "\\" not in rel and ":" not in rel:
                try:
                    path = store.contained(root, store.clean_rel_name(rel))
                except ValueError:
                    raise ValueError(f"Cannot import image {link} in {src.name} because it is a link or points "
                                     "outside the folder. Copy the image file into the folder instead.") from None
                if path.is_file():
                    copy = snapshot.parent / f".image-{slot}"
                    shutil.copyfile(path, copy)
                    digest.update(f"{slot}:".encode())
                    digest.update(hashlib.sha256(link.encode()).digest())
                    digest.update(store.file_hash(copy).encode())
                    images[link] = (copy, f"fig_{slot:03d}.png")
                    continue
        missing = missing or raster
        # A link left as it is stays in the stored Markdown, so it must not look like a figure docrag generates.
        if raster and re.fullmatch(r"(?:.*/)?[^/]*_assets/fig_\d{3,}\.png", posixpath.normpath(target)):
            aliasing.append(link)
        if warnings is not None:
            warnings.append(f"Missing image {link} in {src.name}. Upload the folder or archive with its raster images.")
    if aliasing:
        shape = "looks like a generated figure (name_assets/fig_NNN.png), so readers could cite an unrelated image"
        if root is None:  # a file added on its own brings no images, even ones beside it
            raise ValueError(f"Cannot import {src.name} on its own because its image link {aliasing[0]} {shape}. "
                             f"Add the folder that holds {src.name} and its images instead, or remove the link.")
        raise ValueError(f"Cannot import {src.name} because image link {aliasing[0]} is missing and {shape}. "
                         "Supply the image or remove the link.")

    def convert(stage, md_name):
        from PIL import Image
        folder = store.assets_stem(md_name) + "_assets"
        (stage / folder).mkdir()
        for path, name in images.values():
            try:
                with Image.open(path, formats=["PNG", "JPEG", "GIF", "BMP", "WEBP"]) as image:
                    image.convert("RGBA").save(stage / folder / name)
            except (OSError, Image.DecompressionBombError) as exc:
                raise ValueError(f"Cannot import an image for {src.name}. Check the image format and dimensions.") from exc

        def rewrite(match):
            value = images.get(match[2] or match[3])
            if not value:
                return match[0]
            link = f"![{match[1]}](<{quote(folder)}/{value[1]}>)"
            if title := " ".join(re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", (match[4] or "")[1:-1]).split()):
                # The title stays searchable as text the reader can't mistake for link syntax.
                link += " (" + re.sub(r"([\\`*_\[\]<>!()])", r"\\\1", title) + ")"
            return link

        parts = []
        start = 0
        for match in links:
            parts.extend((text[start:match.start()], rewrite(match)))
            start = match.end()
        parts.append(text[start:])
        return "".join(parts), marker

    marker = "markdown-images-" + digest.hexdigest() if images else ""
    return marker, convert, missing


def ingest_path(md_root: Path, raw_root: Path, rel_name: str, src: Path, o: store.IngestOpts, *,
                converter: str = "docling", docmill_binary: str = "docmill",
                ocr: bool = False, caption_url: str = "", caption_model: str = "", exporter: str = "python",
                indexer: str = "python", image_root: Path | None = None, warnings: list | None = None,
                index: bool = False, source_url: str = "", source_version: str = "") -> dict[str, Any]:
    """Ingest one file from disk; with `index`, refresh its folder's search index afterwards."""
    store.check_utf8(rel_name)
    with tempfile.TemporaryDirectory(prefix="docrag-source-") as td:
        snapshot = Path(td) / src.name
        shutil.copyfile(src, snapshot)
        snapshot.chmod(snapshot.stat().st_mode & src.stat().st_mode & 0o666)

        def convert(stage: Path, md_name: str) -> tuple[str, str]:
            try:
                return convert_document(snapshot, stage, md_name, converter=converter, docmill_binary=docmill_binary,
                                        ocr=ocr, caption_url=caption_url,
                                        caption_model=caption_model, exporter=exporter)
            except (OSError, ConverterMissing):
                # Preserve the filesystem path and errno for batch diagnostics; a missing converter is not the document's fault.
                raise
            except Exception as exc:
                reason = " ".join(str(exc).split()) or type(exc).__name__
                raise ValueError(f"Cannot convert {rel_name}. Check the document and retry. {reason}") from None

        if store.ext_lower(rel_name) == "md" and warnings is not None:
            from dataclasses import replace
            marker, convert, missing = _linked_images(snapshot, src, image_root, warnings)
            o = replace(o, image_digest=marker, missing_images=missing)
        res = store.ingest_file(md_root, raw_root, rel_name, snapshot, o, convert=convert,
                                source_url=source_url, source_version=source_version)
    if index:
        refresh_indexes(md_root, [res], indexer)
    return res


def refresh_indexes(md_root: Path, results: list[dict[str, Any]], indexer: str = "python") -> None:
    """Refresh each affected version once. A stored document survives an index failure."""
    from . import search

    folders = {"/".join(r["path"].split("/")[:4]): r for r in results}
    emb = None
    for row in folders.values():
        try:
            emb = emb or search.embedder(indexer)
            search.refresh_folder(md_root, row["path"], emb)
        except Exception as exc:
            warning = f"Document stored. Run docrag-ingest index to refresh search. {exc}"
            row["warning"] = " ".join(filter(None, [row.get("warning"), warning]))
