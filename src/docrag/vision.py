"""Lazy-loading VLM image transcription + caching."""

from __future__ import annotations

import base64
import json
from pathlib import Path


def describe_image_lazy(
    img_path: Path,
    *,
    base_url: str,
    model: str,
    api_key: str = "none",
    caption: str = "",
    force: bool = False,
) -> dict[str, str | bool]:
    """Transcribe a technical figure PNG on demand via OpenAI-compatible VLM and cache beside it."""
    if not img_path.is_file():
        raise FileNotFoundError(f"Image not found: {img_path}")

    cache_path = img_path.with_suffix(".vlm.json")
    if not force and cache_path.is_file():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        cached["cached"] = True
        return cached

    from openai import OpenAI

    client = OpenAI(base_url=base_url, api_key=api_key, timeout=90.0)
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    prompt = (
        "You are transcribing a technical diagram, schematic, pinout, timing diagram, or chart "
        "from engineering documentation. Be exact and concise. Extract ALL visible labels, pin "
        "names/numbers, signal names, register/bus names, numeric values, units, min/max specs, "
        "axes, and connections. Do not speculate."
    )
    if caption:
        prompt += f"\nFigure caption: {caption}"

    resp = client.chat.completions.create(
        model=model,
        temperature=0.0,
        max_tokens=768,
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
    text = (resp.choices[0].message.content or "").strip()
    record = {"image": str(img_path), "model": model, "description": text, "cached": False}
    cache_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return record
