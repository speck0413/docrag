"""Ingest-time figure captions from an OpenAI-compatible vision model. Never runs at read time.

Captions exist only to make figures findable with grep; answers must come from the PNG itself.
"""

from __future__ import annotations

import base64
from pathlib import Path

PROMPT_PATH = Path(__file__).with_name("prompts") / "figure_caption.txt"


def caption_figure(img_path: Path, *, base_url: str, model: str, api_key: str = "none", source_page: int = 0,
                   existing_caption: str = "", max_tokens: int = 2048) -> str:
    """Return a Markdown blockquote marked machine-generated and unverified."""
    from openai import OpenAI

    prompt = PROMPT_PATH.read_text(encoding="utf-8").strip()
    if existing_caption:
        prompt += f"\nOriginal document caption: {existing_caption}"
    if source_page:
        prompt += f"\nSource page: p.{source_page}"
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    resp = OpenAI(base_url=base_url, api_key=api_key, timeout=120.0).chat.completions.create(
        model=model,
        temperature=0.0,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        ]}],
    )
    text = (resp.choices[0].message.content or "").strip()
    page = f", p.{source_page}" if source_page else ""
    return f"> [figure caption — {model}, unverified{page}]\n> " + "\n> ".join(text.splitlines())
