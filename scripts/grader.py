"""Deterministic structured benchmark grader.

The answer ends with a ```json``` block: {"facts": {id: value}, "citations": {id: "md_path:A-B" | "png_path"}}.
  - A value is right when it equals an expected value after unit/number normalisation. A count may name what it
    counts ("12 channels" for 12). Prose and hedges
    ("5 or 10", "about 4.7k") are wrong: only the bare value counts.
  - A forbidden (trap) value counts as wrong.
  - An explanation in brackets after the value is ignored ("R31 (0 ohm jumper)" is "R31"), and a yes/no fact is
    read from its first word ("No, 500 SPS is not a setting" is "no"). Hedges stay wrong.
  - A fact marked "judgement": true (a verdict such as "do these documents agree?") is graded on its value alone;
    the evidence for it is the question's other facts, each cited on its own.
  - A citation verifies when the cited lines of the cited file contain the value. Without a line range the
    whole file must contain the exact value. A figure PNG verifies only if a Markdown file in the store
    links it and its caption or nearby lines mention the value, or the fact is marked "visual": true and the
    PNG belongs to the question's "figure_doc" folder and is one of the fact's "figures" (path suffixes). A text
    citation of a figure-only fact counts only from a line of that same document that states the value, or from
    the line linking one of its figures or the "[text in figure" block right after it (both cite the drawing).
  - A count may be cited by its number: "12 channels" is checked as 12 against the cited lines.
  - Originals (the benchmark's `originals` arm, md_store = the Markdown store of the same documents): a PDF is
    cited by page ("x.pdf:12", "x.pdf p.12", "x.pdf#page=12") and verifies when that page's text holds the value,
    or, for a figure-only fact, when the page is the one its drawing is on. HTML is cited by line with tags
    removed. Word, PowerPoint and Excel files verify against their converted text, whatever lines are given.
"""

from __future__ import annotations

import functools
import html
import json
import re
import subprocess
from pathlib import Path
from typing import Any


def split_lines(text: str) -> list[str]:
    """Split as docrag numbers lines for citations (Rust's `str::lines`): only \\n, one trailing \\r dropped, no
    final empty line."""
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def read_text_maybe_zst(path: Path) -> str:
    """A file's text, decompressed when it ends in .zst."""
    data = path.read_bytes()
    if path.suffix.lower() == ".zst":
        import zstandard

        data = zstandard.ZstdDecompressor().decompressobj().decompress(data)
    return data.decode("utf-8", errors="replace")


JSON_BLOCK_RX = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
CITE_RX = re.compile(r"^(?P<path>(?:[A-Za-z]:(?=[\\/]))?[^:]+?)(?::(?P<a>\d+)(?:-(?P<b>\d+))?)?$")  # a Windows drive is part of the path


def _units(s: str) -> str:
    s = s.replace("µ", "u").replace("μ", "u").replace("Ω", "ohm").replace("ω", "ohm").replace("°", "").replace("×", "x")
    s = s.replace("\u2212", "-").replace("\u2013", "-").replace("\u2012", "-")  # minus sign, dashes -> "-"
    s = re.sub(r"k\s*ohms?\b", "k", s)
    s = re.sub(r"m\s*ohms?\b", "mohm", s)
    return re.sub(r"ohms\b", "ohm", s)


# Units a number may be written apart from ("4.7 k", "3.3 V"); other words after a number stay separate.
UNITS = ("(?:[pnumkMG]?(?:ohm|hz|v|a|w|f|s|b|bit|bits|bps|sps)|mm|um|nm|cm|m|mil|in|k|c|%|db|dbm|ppm|usd|lsb|"
         "cycles?|words?|bytes?|kb|mb|gb|channels?|pins?|x)").lower()


def normalize_val(val: Any, join_units: bool = True) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    s = _units(str(val).strip().lower())
    s = re.sub(r"^(?:an?|the)\s+(?=\D)", "", s)  # "an empty array" is "empty array"
    # "from - 40 c" and "| - 20" are signed numbers; "3 - 5 v" and "1.8 v - 3.6 v" are ranges: a spaced minus is a
    # range dash only when a number (with or without its unit) comes right before it
    s = re.sub(r"-\s+(?=\d)", lambda m: m.group(0) if re.search(
        r"\d(?:\.\d+)?\s*(?:" + UNITS + r")?\s*$", s[:m.start()]) else "-", s)
    s = re.sub(r"(\d)-(?=(?:mm|um|nm|cm|mil|in|v|mv|a|ma|ua|w|mw|hz|khz|mhz|ghz|k|ohm|pf|nf|uf|bit)\b)", r"\1 ", s)  # "0.4-mm"
    s = re.sub(r"\bbsc\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:mm)?\s*x\s*(\d+(?:\.\d+)?)\s*mm", r"\1x\2mm", s)
    s = re.sub(r"(\d+\.\d*?)0+(?!\d)", r"\1", s)  # 0.400 -> 0.4, 10.0mm -> 10.mm
    s = re.sub(r"(\d)\.(?!\d)", r"\1", s)  # 10.mm -> 10mm
    if join_units:  # 4.7 k -> 4.7k, but "12 independent" and "1 a/d" stay apart
        s = re.sub(r"(\d)\s+(" + UNITS + r")(?![a-z/])", r"\1\2", s)
    return s.strip(" .")


def extract_json_block(answer: str) -> dict[str, Any]:
    for raw in reversed(JSON_BLOCK_RX.findall(answer)):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return {}


OFFICE = (".docx", ".pptx", ".xlsx")


@functools.lru_cache(maxsize=256)
def _pdf_text(pdf: Path, first: int = 0, last: int = 0) -> str:
    pages = ["-f", str(first), "-l", str(last)] if first else []
    try:
        return subprocess.run(["pdftotext", *pages, str(pdf), "-"], capture_output=True, text=True,
                              check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return ""


def _converted(md_store: Path | None, rel: str) -> str:
    """The converted Markdown of an original, from the store of the same documents."""
    if md_store is None:
        return ""
    base = md_store / Path(rel).with_suffix(".md")
    for p in (base, base.with_name(base.name + ".zst")):
        if p.is_file():
            return read_text_maybe_zst(p)
    return ""


def _figure_pages(md_store: Path | None, rel: str, figures: tuple[str, ...]) -> set[int]:
    """Pages of a PDF original that hold the fact's drawings, from the converted Markdown's "fig_N (p.M)" links."""
    text = _converted(md_store, rel)
    return {int(m.group(2)) for m in re.finditer(r"!\[(fig_\d+) \(p\.(\d+)\)\]\(<?([^)>]+)", text)
            if any(_is_figure(m.group(3), f) for f in figures)}


def _is_figure(path: str, figure: str) -> bool:
    """"a/tmp102_assets/fig_005.png" is "tmp102_assets/fig_005.png"; "a/other_tmp102_assets/fig_005.png" is not."""
    return path == figure or path.endswith("/" + figure)


def _cited_text(md_root: Path, cite: str, md_store: Path | None = None) -> tuple[Path, str] | None:
    m = CITE_RX.match(cite.strip().strip("[]`").split("|")[0].strip())
    if not m:
        return None
    raw = m.group("path").strip()
    if Path(raw).is_absolute() and Path(raw).resolve().is_relative_to(md_root.resolve()):
        raw = Path(raw).resolve().relative_to(md_root.resolve()).as_posix()  # absolute inside the store: same file
    elif Path(raw).is_absolute() and not (Path(raw.lstrip("/")).parts and (md_root / Path(raw.lstrip("/")).parts[0]).is_dir()):
        return None  # "/docs/..." is store-relative; "/home/x/docs/..." is a path elsewhere on disk
    rel = raw.lstrip("/")
    p = md_root / rel
    if not p.resolve().is_relative_to(md_root.resolve()):  # "../x" must not cite a file outside the store
        return None
    if not p.is_file() and (md_root / f"{rel}.zst").is_file():
        p = md_root / f"{rel}.zst"
    if not p.is_file():
        return None
    suffix = p.suffix.lower()
    if suffix == ".png":
        return p, ""
    if suffix == ".pdf":
        a = int(m.group("a") or 0)
        return p, _pdf_text(p, a, int(m.group("b") or a))
    if suffix in OFFICE:
        return p, _converted(md_store, p.relative_to(md_root).as_posix())
    try:
        lines = split_lines(read_text_maybe_zst(p))
    except OSError:
        return None
    if m.group("a"):
        a = int(m.group("a"))
        b = int(m.group("b") or a)
        lines = lines[max(0, a - 1):b]
    if suffix in (".html", ".htm"):  # per line, so line numbers still match the file
        lines = [html.unescape(re.sub(r"<[^>]*>", " ", line)) for line in lines]
    return p, "\n".join(lines)


def _contains(text: str, value: str) -> bool:
    # a bus address may be written in hex ("0x48", "48h") or binary ("1001000", "1001000b")
    m = re.fullmatch(r"\s*(?:0x([0-9a-f]+)|([0-9a-f]+)h|([01]{7,8})b?)\s*", str(value).lower())
    if m:
        n = int(m.group(1) or m.group(2), 16) if not m.group(3) else int(m.group(3), 2)
        forms = {f"0x{n:02x}", f"{n:02x}h", f"{n:07b}", f"{n:07b}b"}
        return any(_contains_one(text, f) for f in forms)
    return _contains_one(text, value)


def _contains_one(text: str, value: str) -> bool:
    norm_val = normalize_val(value)
    if not norm_val:
        return False
    flat = re.sub(r"\s+", " ", _plain(text))
    # "48 MHz" in the text supports both the answer "48 MHz" and the bare answer "48"
    texts = {normalize_val(flat), normalize_val(flat, join_units=False)}
    end = r"(?![\w]|\.\d)"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", norm_val):  # a bare number may sit right before its unit: "0.4mm", "48mhz"
        end = r"(?!\.\d)(?:(?=(?:" + UNITS + r")(?![a-z]))|(?!\w))"
    rx = re.compile(r"(?<![\w.])" + re.escape(norm_val) + end)

    def signed(t: str, i: int) -> bool:
        # a "-" right before the match is a minus sign ("|-85c", "(-40") unless it follows a letter or digit,
        # where it is a range dash ("3-5", "0.21mm-0.25mm"); "-40c" must not support "40"
        return i > 0 and t[i - 1] == "-" and not (i > 1 and t[i - 2].isalnum())

    if any(not (not norm_val.startswith("-") and signed(t, m.start())) for t in texts for m in rx.finditer(t)):
        return True
    # a table row may give the unit in its own column ("| 10 | 15 | ms |" supports "10 ms") or leave it to the
    # header ("| LOT0123 | 18 | 99.64 |" supports "99.64%"), but never state a different unit
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*(" + UNITS + r")", norm_val)
    unit_cell = re.compile(r"(?:" + UNITS + r")")
    return bool(m) and any(
        m.group(1) in cells and (m.group(2) in cells or not any(unit_cell.fullmatch(c) for c in cells))
        for line in text.splitlines() if line.count("|") >= 2
        for cells in [{normalize_val(c) for c in line.split("|")}])


def _plain(text: str) -> str:
    """Markdown as read: link text without its target, no emphasis or code marks, no escapes."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\\([_*\[\]()#|-])", r"\1", text).replace("**", "").replace("`", "")


def _png_mentions(md_root: Path, png: Path, value: str) -> bool:
    """A figure verifies a value when a Markdown file links it and its caption block mentions the value."""
    name = png.name
    for doc in png.parent.parent.glob("*.md*"):
        try:
            lines = split_lines(read_text_maybe_zst(doc))
        except OSError:
            continue
        for i, line in enumerate(lines):
            if f"{png.parent.name}/{name}" in line:
                j = i + 1
                block = [line]
                while j < len(lines) and lines[j].lstrip().startswith(">"):
                    block.append(lines[j])
                    j += 1
                if _contains("\n".join(block), value):
                    return True
    return False


# one store path with an optional line range, as found inside a longer citation ("a.md:3; b/fig_001.png and ...")
CITE_PART_RX = re.compile(r"(?:[A-Za-z]:(?=[\\/]))?[\\/]?[\w.\-]+(?:[\\/][\w.\-]+)*\.(?:md|txt|csv|png|pdf|html?|docx|pptx|xlsx)(?:\.zst)?"
                          r"(?::\d+(?:-\d+)?)?")
# "x.pdf p.12", "x.pdf, page 12", "x.pdf#page=12", "x.pdf (p. 12-13)" -> "x.pdf:12"
PDF_PAGE_RX = re.compile(r"\.pdf(?:#page=|[\s,;(]*(?:pages?|pp?\.|pg\.?)\s*)(\d+)(?:\s*[-\u2013]\s*(\d+))?",
                         re.IGNORECASE)


def _pdf_pages(cite: str) -> str:
    """Page and GitHub-style line forms to path:A-B: "x.pdf p.12" -> "x.pdf:12", "a.md:L3-L5" -> "a.md:3-5"."""
    cite = re.sub(r"(\.(?:md|txt|csv|html?)(?:\.zst)?):L(\d+)(?:-L?(\d+))?",
                  lambda m: f"{m.group(1)}:{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else ""), cite)
    return PDF_PAGE_RX.sub(lambda m: ".pdf:" + m.group(1) + (f"-{m.group(2)}" if m.group(2) else ""), cite)


def _names_file(md_root: Path, cite: str, md_store: Path | None) -> bool:
    path = re.sub(r":\d+(?:-\d+)?$", "", cite).strip()
    return any((root / name.lstrip("/")).is_file() or Path(name).is_file() and Path(name).is_relative_to(root)
               for name in (path, path + ".zst")  # stored Markdown is often compressed
               for root in (md_root, md_store) if root is not None)


def verify_citation(md_root: Path | None, cite: str, value: str, visual: bool = False, figure_doc: str = "",
                    figures: tuple[str, ...] = (), md_store: Path | None = None) -> bool:
    """A citation may name several paths; the fact counts as cited when any one of them verifies it."""
    if not cite or md_root is None:
        return False
    cite = _pdf_pages(cite)
    # A path may contain spaces ("my notes.md:1"). For each path found, prefer the longest spaced form, back to the
    # previous delimiter, that names a real file: its tail ("notes.md:1") is a different file.
    parts = []
    for m in CITE_PART_RX.finditer(cite):
        part = m.group(0)
        if m.start() and cite[m.start() - 1] == " ":
            k = max(cite.rfind(c, 0, m.start()) for c in ";,`[]()\n\"'") + 1
            starts = [k] + [i + 1 for i in range(k, m.start()) if cite[i] == " "]
            for i in starts:
                spaced = cite[i:m.end()].strip()
                if " " in spaced and _names_file(md_root, spaced, md_store):
                    part = spaced
                    break
        parts.append(part)
    parts = parts or [cite]
    return any(_verify_one(md_root, part, value, visual, figure_doc, figures, md_store) for part in parts)


def _verify_one(md_root: Path, cite: str, value: str, visual: bool, figure_doc: str,
                figures: tuple[str, ...], md_store: Path | None = None) -> bool:
    if not cite.strip().strip("/[]`"):
        return False
    hit = _cited_text(md_root, cite, md_store)
    if hit is None:
        return False
    p, text = hit
    rel = p.relative_to(md_root).as_posix()
    # figure_doc is a folder: compare whole path segments so docs/acme/x never matches docs/acme/x2
    in_doc = not figure_doc or (rel + "/").startswith(figure_doc.rstrip("/") + "/")
    if p.suffix.lower() == ".png":
        if visual and (figure_doc or figures):  # a figure-only fact counts only for its own drawing
            return in_doc and (not figures or any(_is_figure(rel, f) for f in figures))
        return visual or _png_mentions(md_root, p, value)
    if visual and not in_doc:  # a figure-only fact can't be cited from another document's text
        return False
    if visual and figures and _on_drawing_page(md_root, cite, figures, md_store):
        return True
    if visual and figures and _in_figure_text(md_root, cite, figures):
        return True  # the drawing's link or its text block cites the drawing, as its PNG does
    return _contains(text, value)


def _in_figure_text(md_root: Path, cite: str, figures: tuple[str, ...]) -> bool:
    """A Markdown citation whose lines include one of the fact's figure links or the "[text in figure" block after it."""
    m = CITE_RX.match(cite.strip().strip("[]`"))
    if not figures or not m or not m.group("a") or m.group("path").lower().endswith((".png", ".pdf")):
        return False
    hit = _cited_text(md_root, m.group("path"))
    if hit is None:
        return False
    lines = split_lines(hit[1])
    a, b = int(m.group("a")), int(m.group("b") or m.group("a"))
    for i, line in enumerate(lines, 1):
        link = re.search(r"\]\(<?([^)>]+)", line)
        if line.lstrip().startswith("![") and link and any(_is_figure(link.group(1), f) for f in figures):
            block = {i, i + 1} if i < len(lines) and lines[i].lstrip().startswith("> [text in figure") else {i}
            if any(a <= n <= b for n in block):
                return True
    return False


def _on_drawing_page(md_root: Path, cite: str, figures: tuple[str, ...], md_store: Path | None) -> bool:
    """A PDF citation whose page range includes the page a fact's drawing is on."""
    m = CITE_RX.match(cite.strip().strip("[]`"))
    if not figures or not m or not m.group("a") or not m.group("path").lower().endswith(".pdf"):
        return False
    hit = _cited_text(md_root, m.group("path"), md_store)
    if hit is None:
        return False
    a, b = int(m.group("a")), int(m.group("b") or m.group("a"))
    return any(a <= page <= b for page in _figure_pages(md_store, hit[0].relative_to(md_root).as_posix(), figures))


# a count with the noun it counts: "12 channels", "4 entries"; the bare number is the count
COUNTED = r"(\d+) ?(?:clock )?(?:channels?|entries|entry|words?|pins?|cycles?|instances?|slots?|lanes?|units?|samples?|readings?)"


def grade_structured(answer: str, q: dict[str, Any], md_root: Path | None = None,
                     md_store: Path | None = None) -> dict[str, Any]:
    parsed = extract_json_block(answer)
    facts_obj = parsed.get("facts", {}) if isinstance(parsed.get("facts"), dict) else {}
    cites_obj = parsed.get("citations", {}) if isinstance(parsed.get("citations"), dict) else {}

    right_and_cited = right_uncited = wrong = 0
    forbidden_hit: list[str] = []
    details: dict[str, str] = {}
    for f in q["facts"]:
        fid = f["id"]
        expected = {normalize_val(x) for x in f["expected"]}
        forbidden = {normalize_val(x) for x in f.get("forbidden", [])}
        got_raw = facts_obj.get(fid, "")
        if isinstance(got_raw, str):
            if expected and expected <= {"yes", "no", "true", "false"}:  # "No (500 SPS is not a setting)" is "No"
                got_raw = re.split(r"[\s,.;:(]", got_raw.strip(), maxsplit=1)[0]
            else:  # "R31 (0 ohm jumper)": an explanation in brackets after the value
                head = re.fullmatch(r"\s*([^()]+?)\s*\([^()]*\)\s*", got_raw)
                got_raw = head.group(1) if head else got_raw
        got = normalize_val(got_raw)
        stated = str(got_raw)  # what the cited lines must hold
        if re.fullmatch(COUNTED, got):  # "12 channels" answers a count of 12 and is cited by its number
            stated = re.fullmatch(COUNTED, got).group(1)  # "4 entries" is stated as "4-entry FIFO"
            got = got if got in expected else stated
        if got and got in forbidden:
            wrong += 1
            forbidden_hit.append(f"{fid}={got_raw}")
            details[fid] = f"FORBIDDEN({got_raw})"
        elif got and got in expected:
            cite = str(cites_obj.get(fid, ""))
            if f.get("expect_not_documented"):
                right_and_cited += 1
                details[fid] = "OK_ABSENT"  # a correct "not documented" needs no citation
            elif f.get("judgement"):
                right_and_cited += 1
                details[fid] = "OK_JUDGED"  # a verdict ("do the documents agree?"): its evidence is the facts cited
            elif verify_citation(md_root, cite, stated, bool(f.get("visual")),
                                 q.get("figure_doc", ""), tuple(f.get("figures", ())), md_store):
                right_and_cited += 1
                parts = CITE_PART_RX.findall(_pdf_pages(cite))
                pngs = " ".join(x for x in parts if ".png" in x.lower())
                by_figure = bool(pngs) and verify_citation(md_root, pngs, stated, bool(f.get("visual")),
                                                           q.get("figure_doc", ""), tuple(f.get("figures", ())),
                                                           md_store)
                # originals: the PDF page a figure-only fact's drawing is on counts as citing the drawing
                by_figure = by_figure or bool(f.get("visual")) and any(
                    _on_drawing_page(md_root, x, tuple(f.get("figures", ())), md_store)
                    or _in_figure_text(md_root, x, tuple(f.get("figures", ()))) for x in parts)
                details[fid] = "OK_CITED_FIGURE" if by_figure else "OK_CITED_TEXT"  # by drawing only if a PNG verifies
            else:
                right_uncited += 1
                details[fid] = f"OK_UNCITED(cite={cite!r})"
        else:
            wrong += 1
            details[fid] = f"MISS(got={got_raw!r}, exp={f['expected']})"

    total = len(q["facts"])
    total_right = right_and_cited + right_uncited
    return {
        "parsed": bool(parsed),
        "facts_total": total,
        "right_and_cited": right_and_cited,
        "right_uncited": right_uncited,
        "total_right": total_right,
        "wrong": wrong,
        "cited_pct": round(100.0 * right_and_cited / total, 1) if total else 0.0,
        "raw_pct": round(100.0 * total_right / total, 1) if total else 0.0,
        "forbidden_hit": forbidden_hit,
        "details": details,
        "json_parsed": bool(parsed),
        "cited_by": {kind: sum(d == f"OK_{kind.upper()}" for d in details.values())
                     for kind in ("absent", "cited_text", "cited_figure")},
    }


def build_json_instruction(q: dict[str, Any], originals: bool = False) -> str:
    keys = [f["id"] for f in q["facts"]]
    where = ("<file_path:start-end of the lines stating it; for a PDF, file_path:page; or the figure png path>"
             if originals else "<md_path:start-end of the lines stating it, or the figure png path>")
    schema = {
        "facts": {k: "<the bare value with unit, nothing else; NOT_DOCUMENTED if absent>" for k in keys},
        "citations": {k: where for k in keys},
    }
    return (
        "\n\nAt the end of your answer, include a ```json``` code block with this exact schema "
        "(use \"NOT_DOCUMENTED\" for any fact not in the documentation):\n"
        f"```json\n{json.dumps(schema, indent=2)}\n```"
    )
