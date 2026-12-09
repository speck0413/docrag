"""Deterministic structured benchmark grader (Section 14.1).

Grades answers via a structured JSON block at the end of the response:
  - Exact match after value/unit/hex normalization (NO loose re.DOTALL patterns!)
  - Per-fact wrong-value (forbidden) checks
  - Citation verification: checks cited file exists in md_root AND contains the value (or is a cited PNG)
  - Reports `right_and_cited` separately from `right_uncited`
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from docrag.memdb import read_text_maybe_zst

JSON_BLOCK_RX = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def normalize_val(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    s = str(val).strip().lower()
    # Strip parenthetical notes like "(derived: ...)" or "(DREQ_ADC)"
    s = re.sub(r"\([^)]*\)", "", s)
    # For boolean/short prose like "no - caption says...", keep text before dash/semicolon
    s = re.split(r"\s*[–—;]\s*|\s+-\s+", s, maxsplit=1)[0]
    s = s.replace("µ", "u").replace("μ", "u").replace("ω", "ohm").replace("Ω", "ohm").replace("°", "").replace("×", "x")
    s = s.replace("kohm", "k").replace("kohms", "k").replace("ohms", "ohm")
    s = re.sub(r"\bbsc\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Normalize "7 mm x 7 mm" -> "7x7mm"
    s = re.sub(r"(\d+(?:\.\d+)?)\s*mm\s*x\s*(\d+(?:\.\d+)?)\s*mm", r"\1x\2mm", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)\s*mm", r"\1x\2mm", s)
    # Normalize trailing zeros in decimals like 0.400 -> 0.4, 5.0 -> 5
    def _trim_num(m: re.Match[str]) -> str:
        num = m.group(0)
        if "." in num:
            num = num.rstrip("0").rstrip(".")
        return num
    s = re.sub(r"\b\d+\.\d+\b", _trim_num, s)
    # Remove space between number and unit (e.g. "5 um" -> "5um", "4.7 k" -> "4.7k", "0.4 mm" -> "0.4mm")
    s = re.sub(r"(\d)\s+([a-z%]+)\b", r"\1\2", s)
    # Keep concise leading token for phrases like "96cycles of clk_adc..." or "12 independent channels"
    m_lead = re.match(r"^(-?\d+(?:\.\d+)?(?:x\d+(?:\.\d+)?)?(?:mm|um|mhz|khz|hz|ms|us|ns|pf|nf|uf|k|ohm|v|c|a|%)?|0x[0-9a-f]+|no|yes|true|false|not_documented)\b", s)
    if m_lead and len(s) > len(m_lead.group(1)):
        s = m_lead.group(1)
    return s.strip()


def extract_json_block(answer: str) -> dict[str, Any]:
    matches = JSON_BLOCK_RX.findall(answer)
    for raw in reversed(matches):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    # Fallback: try last bare {...} block
    idx = answer.rfind("{")
    if idx != -1:
        try:
            obj = json.loads(answer[idx:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _verify_citation(md_root: Path | None, cite: str, value_str: str) -> bool:
    if not cite or md_root is None:
        return False
    # Strip line range or bracket wrapper
    clean = cite.strip().strip("[]").split("|")[0].strip()
    path_part = clean.split(":", 1)[0].strip().lstrip("/")
    p = md_root / path_part
    if not p.is_file():
        # Try .zst variant
        if (md_root / (path_part + ".zst")).is_file():
            p = md_root / (path_part + ".zst")
        else:
            return False
    # If citing a PNG figure, existence in the store verifies the citation
    if p.suffix.lower() == ".png":
        return True
    try:
        text = read_text_maybe_zst(p)
    except Exception:
        return False
    if not value_str or value_str.upper() == "NOT_DOCUMENTED":
        return True
    # Check normalized numeric or token presence in cited file (without m_lead truncation!)
    norm_text = re.sub(r"\s+", " ", text.lower().replace("µ", "u").replace("μ", "u").replace("ω", "ohm").replace("Ω", "ohm").replace("°", "").replace("×", "x"))
    norm_text_compact = re.sub(r"(\d)\s+([a-z%]+)\b", r"\1\2", norm_text)
    norm_val = normalize_val(value_str)
    if norm_val and (norm_val in norm_text_compact or norm_val in norm_text):
        return True
    nums = re.findall(r"0x[0-9a-f]+|-?\d+(?:\.\d+)?", norm_val)
    return bool(nums) and all(n in norm_text for n in nums)


def grade_structured(answer: str, q: dict[str, Any], md_root: Path | None = None) -> dict[str, Any]:
    parsed = extract_json_block(answer)
    facts_obj = parsed.get("facts", parsed) if isinstance(parsed, dict) else {}
    cites_obj = parsed.get("citations", {}) if isinstance(parsed, dict) else {}

    right_and_cited = 0
    right_uncited = 0
    wrong = 0
    forbidden_hit: list[str] = []
    details: dict[str, str] = {}

    for f in q["facts"]:
        fid = f["id"]
        expected = [normalize_val(x) for x in f["expected"]]
        forbidden = [normalize_val(x) for x in f.get("forbidden", [])]
        got_raw = facts_obj.get(fid, "") if isinstance(facts_obj, dict) else ""
        got = normalize_val(got_raw)

        # Check forbidden wrong values first
        if got and any(got == fb for fb in forbidden):
            wrong += 1
            forbidden_hit.append(f"{fid}={got_raw}")
            details[fid] = f"FORBIDDEN({got_raw})"
            continue

        if got in expected:
            cite = cites_obj.get(fid, "") if isinstance(cites_obj, dict) else ""
            if f.get("expect_not_documented") or _verify_citation(md_root, str(cite), str(got_raw)):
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
        "facts": {k: "<exact value with unit, or NOT_DOCUMENTED if absent>" for k in keys},
        "citations": {k: "<md_path:lines or png_path>" for k in keys},
    }
    return (
        "\n\nAt the end of your answer, include a ```json``` code block with this exact schema "
        "(use \"NOT_DOCUMENTED\" for any fact not in the documentation):\n"
        f"```json\n{json.dumps(schema, indent=2)}\n```"
    )
