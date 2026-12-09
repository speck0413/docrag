"""Ingest-only figure captioning using the shared prompt file (never writes at read time)."""

from __future__ import annotations

import base64
from pathlib import Path

SHARED_PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "figure_caption.txt"


def load_caption_prompt() -> str:
    if SHARED_PROMPT_PATH.is_file():
        return SHARED_PROMPT_PATH.read_text(encoding="utf-8").strip()
    return (
        "Provide a concise one-sentence description of what this technical figure shows, "
        "followed by an exact transcription of all visible labels, pin/ball names, dimensions, "
        "tolerances, units, axes, and connections. Do not speculate."
    )


def caption_figure_at_ingest(
    img_path: Path,
    *,
    base_url: str,
    model: str,
    api_key: str = "none",
    source_page: int = 0,
    existing_caption: str = "",
    max_tokens: int = 2048,
) -> str:
    """Caption a figure PNG at ingest time and return a Markdown block marked unverified."""
    from openai import OpenAI

    client = OpenAI(base_url=base_url, api_key=api_key, timeout=120.0)
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    prompt = load_caption_prompt()
    if existing_caption:
        prompt += f"\nOriginal document caption: {existing_caption}"
    if source_page > 0:
        prompt += f"\nSource page: p.{source_page}"

    resp = client.chat.completions.create(
        model=model,
        temperature=0.0,
        max_tokens=max_tokens,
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
    page_tag = f", p.{source_page}" if source_page > 0 else ""
    return f"> [figure caption — {model}, unverified{page_tag}]\n> " + "\n> ".join(text.splitlines())
