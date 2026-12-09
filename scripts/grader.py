"""Deterministic structured benchmark grader.

The answer ends with a ```json``` block: {"facts": {id: value}, "citations": {id: "md_path:A-B" | "png_path"}}.
  - A value is right when it equals an expected value after unit/number normalisation. Prose and hedges
    ("5 or 10", "about 4.7k") are wrong: only the bare value counts.
  - A forbidden (trap) value counts as wrong.
  - A citation verifies when the cited lines of the cited file contain the value. Without a line range the
    whole file must contain the exact value. A figure PNG verifies only if a Markdown file in the store
    links it and its caption or nearby lines mention the value, or the fact is marked "visual": true.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from docrag_ingest.store import read_text_maybe_zst, split_lines

JSON_BLOCK_RX = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
CITE_RX = re.compile(r"^(?P<path>[^:]+?)(?::(?P<a>\d+)(?:-(?P<b>\d+))?)?$")


def _units(s: str) -> str:
    s = s.replace("µ", "u").replace("μ", "u").replace("Ω", "ohm").replace("ω", "ohm").replace("°", "").replace("×", "x")
    s = re.sub(r"k\s*ohms?\b", "k", s)
    s = re.sub(r"m\s*ohms?\b", "mohm", s)
    return re.sub(r"ohms\b", "ohm", s)


def normalize_val(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    s = _units(str(val).strip().lower())
    s = re.sub(r"\bbsc\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:mm)?\s*x\s*(\d+(?:\.\d+)?)\s*mm", r"\1x\2mm", s)
    s = re.sub(r"(\d+\.\d*?)0+(?!\d)", r"\1", s)  # 0.400 -> 0.4, 10.0mm -> 10.mm
    s = re.sub(r"(\d)\.(?!\d)", r"\1", s)  # 10.mm -> 10mm
    s = re.sub(r"(\d)\s+([a-z%$]+)\b", r"\1\2", s)  # 4.7 k -> 4.7k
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


def _cited_text(md_root: Path, cite: str) -> tuple[Path, str] | None:
    m = CITE_RX.match(cite.strip().strip("[]`").split("|")[0].strip())
    if not m:
        return None
    rel = m.group("path").strip().lstrip("/")
    p = md_root / rel
    if not p.is_file() and (md_root / f"{rel}.zst").is_file():
        p = md_root / f"{rel}.zst"
    if not p.is_file():
        return None
    if p.suffix.lower() == ".png":
        return p, ""
    try:
        lines = split_lines(read_text_maybe_zst(p))
    except OSError:
        return None
    if m.group("a"):
        a = int(m.group("a"))
        b = int(m.group("b") or a)
        lines = lines[max(0, a - 1):b]
    return p, "\n".join(lines)


def _contains(text: str, value: str) -> bool:
    norm_val = normalize_val(value)
    if not norm_val:
        return False
    norm_text = normalize_val(re.sub(r"\s+", " ", text))
    return re.search(r"(?<![\w.])" + re.escape(norm_val) + r"(?![\w])", norm_text) is not None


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


def verify_citation(md_root: Path | None, cite: str, value: str, visual: bool = False) -> bool:
    if not cite or md_root is None:
        return False
    hit = _cited_text(md_root, cite)
    if hit is None:
        return False
    p, text = hit
    if p.suffix.lower() == ".png":
        return visual or _png_mentions(md_root, p, value)
    return _contains(text, value)


def grade_structured(answer: str, q: dict[str, Any], md_root: Path | None = None) -> dict[str, Any]:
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
        got = normalize_val(got_raw)
        if got and got in forbidden:
            wrong += 1
            forbidden_hit.append(f"{fid}={got_raw}")
            details[fid] = f"FORBIDDEN({got_raw})"
        elif got and got in expected:
            cite = str(cites_obj.get(fid, ""))
            if f.get("expect_not_documented") or verify_citation(md_root, cite, str(got_raw), bool(f.get("visual"))):
                right_and_cited += 1
                details[fid] = "OK_CITED"
            else:
                right_uncited += 1
                details[fid] = f"OK_UNCITED(cite={cite!r})"
        else:
            wrong += 1
            details[fid] = f"MISS(got={got_raw!r}, exp={f['expected']})"

    total = len(q["facts"])
    total_right = right_and_cited + right_uncited
    return {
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
    }


def build_json_instruction(q: dict[str, Any]) -> str:
    keys = [f["id"] for f in q["facts"]]
    schema = {
        "facts": {k: "<the bare value with unit, nothing else; NOT_DOCUMENTED if absent>" for k in keys},
        "citations": {k: "<md_path:start-end of the lines stating it, or the figure png path>" for k in keys},
    }
    return (
        "\n\nAt the end of your answer, include a ```json``` code block with this exact schema "
        "(use \"NOT_DOCUMENTED\" for any fact not in the documentation):\n"
        f"```json\n{json.dumps(schema, indent=2)}\n```"
    )
