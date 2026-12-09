"""Generate a clean CAD-style WLCSP/BGA bump map mechanical drawing PNG (with Ø 5.0 um circles
and 10.0 um edge-to-edge spacing between A1 and A2 -> 15.0 um center-to-center pitch) and a
companion datasheet Markdown that references the figure WITHOUT giving the numbers in prose."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont


def build_bump_map() -> None:
    out_dir = Path("corpus_large/md/docs/acme/wlcsp-pmic/rev1")
    assets = out_dir / "wlcsp_assets"
    assets.mkdir(parents=True, exist_ok=True)

    # High-res crisp white CAD drawing (1000 x 680)
    W, H = 1000, 680
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    try:
        font_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 24)
        font_med = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 20)
        font_sm = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 18)
    except Exception:
        font_title = font_med = font_sm = ImageFont.load_default()

    # Border & title block
    d.rectangle([20, 20, W - 20, H - 20], outline="black", width=2)
    d.text((40, 35), "ACME WLCSP-PMIC Rev1 — Figure 4-3: Bottom-View Solder Bump Map", fill="black", font=font_title)
    d.text((40, 68), "Mechanical Drawing (All dimensions in micrometers, um; Not to scale)", fill="#333333", font=font_sm)

    # Package outline (dashed-style box)
    d.rectangle([180, 140, 820, 600], outline="#444444", width=2)

    # 2x2 bump array: radius R = 50px represents 2.5 um (diameter = 100px = 5.0 um)
    # Edge-to-edge gap = 200px represents 10.0 um => center-to-center = 300px = 15.0 um
    r = 50
    cx1, cx2 = 350, 650
    cy1, cy2 = 290, 490

    bumps = [
        (cx1, cy1, "A1"),
        (cx2, cy1, "A2"),
        (cx1, cy2, "B1"),
        (cx2, cy2, "B2"),
    ]
    for cx, cy, label in bumps:
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill="#dce8f8", outline="black", width=3)
        # Center crosshairs
        d.line([cx - 10, cy, cx + 10, cy], fill="#666666", width=1)
        d.line([cx, cy - 10, cx, cy + 10], fill="#666666", width=1)
        d.text((cx - 14, cy - 12), label, fill="black", font=font_med)

    # Edge-to-edge spacing dimension between RIGHT edge of A1 (cx1+r=400) and LEFT edge of A2 (cx2-r=600)
    e1 = cx1 + r  # 400
    e2 = cx2 - r  # 600
    dim_y = 195
    # Extension lines straight up from the INNER EDGES of A1 and A2
    d.line([e1, cy1 - 5, e1, dim_y - 12], fill="#cc0000", width=2)
    d.line([e2, cy1 - 5, e2, dim_y - 12], fill="#cc0000", width=2)
    # Horizontal dimension arrow |<--- 10.0 um --->|
    d.line([e1, dim_y, e2, dim_y], fill="#cc0000", width=3)
    # Left arrowhead at e1
    d.polygon([(e1, dim_y), (e1 + 14, dim_y - 7), (e1 + 14, dim_y + 7)], fill="#cc0000")
    # Right arrowhead at e2
    d.polygon([(e2, dim_y), (e2 - 14, dim_y - 7), (e2 - 14, dim_y + 7)], fill="#cc0000")
    d.text((e1 + 52, dim_y - 30), "10.0 um", fill="#cc0000", font=font_med)

    # Diameter callout on A1 (left edge cx1-r=300 to right edge cx1+r=400)
    dia_y = 385
    d.line([cx1 - r, cy1 + 5, cx1 - r, dia_y + 12], fill="#0055aa", width=2)
    d.line([cx1 + r, cy1 + 5, cx1 + r, dia_y + 12], fill="#0055aa", width=2)
    d.line([cx1 - r, dia_y, cx1 + r, dia_y], fill="#0055aa", width=3)
    d.polygon([(cx1 - r, dia_y), (cx1 - r + 12, dia_y - 6), (cx1 - r + 12, dia_y + 6)], fill="#0055aa")
    d.polygon([(cx1 + r, dia_y), (cx1 + r - 12, dia_y - 6), (cx1 + r - 12, dia_y + 6)], fill="#0055aa")
    d.text((cx1 - 48, dia_y + 10), "Dia 5.0 um", fill="#0055aa", font=font_med)

    # Note at bottom
    d.text((40, 625), "Note: All 4 solder bumps (A1, A2, B1, B2) have identical circular diameter.", fill="#333333", font=font_sm)

    png_path = assets / "bump_map.png"
    img.save(png_path, format="PNG")

    md_path = out_dir / "wlcsp_pmic_datasheet.md"
    md_path.write_text(
        "# ACME WLCSP-PMIC Rev1 Datasheet\n\n"
        "## 4. Package & Mechanical Information\n\n"
        "The ACME WLCSP-PMIC uses a 4-bump wafer-level chip-scale package (WLCSP-4) with bumps "
        "labeled A1 (VIN), A2 (VOUT), B1 (GND), and B2 (EN).\n\n"
        "### Figure 4-3: Bottom-View Solder Bump Map\n\n"
        "All bump geometry dimensions (bump diameter and inter-bump spacing) are specified exclusively "
        "in the mechanical bump map diagram below:\n\n"
        "![Figure 4-3: Bottom-View Solder Bump Map](docs/acme/wlcsp-pmic/rev1/wlcsp_assets/bump_map.png)\n",
        encoding="utf-8",
    )
    print(f"Created {png_path} ({png_path.stat().st_size} bytes) and {md_path}")


if __name__ == "__main__":
    build_bump_map()
