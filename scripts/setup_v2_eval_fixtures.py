#!/usr/bin/env python3
"""Add the eval fixtures (versions, overrides, caption-vs-image, meeting notes) to a store with `docrag add`, so
they are stored exactly like real documents. Safe to re-run.

The store is BENCH_MD (default corpus_v4/md), BENCH_RAW and BENCH_ARCHIVE (default raw/ and archive/ beside it).
The docrag program is DOCRAG_BIN (default: this checkout's target/release/docrag).

docrag stores a linked figure as <stem>_assets/fig_NNN.png, so the figures land at
tmp102_app_assets/fig_001.png and wlcsp_pmic_datasheet_assets/fig_001.png, the names
eval/v2_benchmark_suite.json lists for those facts. (Stores benchmarked with docrag 0.4, which placed the files by
hand, have tmp102_assets/fig_005.png and wlcsp_assets/fig_001.png instead.)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from build_bump_map import draw_bump_map

REPO = Path(__file__).resolve().parents[1]
DOCRAG = os.environ.get("DOCRAG_BIN") or str(REPO / "target" / "release" / ("docrag.exe" if os.name == "nt" else "docrag"))


def add(md_root: Path, raw_root: Path, archive_root: Path, fx: dict) -> dict:
    """Add one fixture as plain Markdown with the figures it links (`figures`: relative name -> function that writes
    the PNG there), replacing a version that differs; returns docrag's result row for the Markdown."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "in"
        folder.mkdir()
        (folder / fx["filename"]).write_bytes(fx["body"].encode("utf-8"))
        for name, write in fx.get("figures", {}).items():
            write(folder / name)
        # the folder, not the file: a Markdown file's linked figures are only imported with it
        cmd = [DOCRAG, "add", str(folder), "--md", str(md_root), "--raw", str(raw_root), "--archive", str(archive_root),
               "--category", fx["category"], "--vendor", fx["vendor"], "--tool", fx["tool"],
               "--version", fx["version"], "--replace", "--no-compress", "--no-index",
               *([] if fx["is_latest"] else ["--not-latest"])]
        r = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"docrag add failed ({r.returncode}) for {fx['filename']}: {r.stderr.strip()}")
    return next(row for row in json.loads(r.stdout)["results"] if row["path"].endswith("/" + fx["filename"]))


def copy_into(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


def main() -> None:
    md_root = Path(os.environ.get("BENCH_MD") or "corpus_v4/md")
    raw_root = Path(os.environ.get("BENCH_RAW") or md_root.parent / "raw")
    archive_root = Path(os.environ.get("BENCH_ARCHIVE") or md_root.parent / "archive")
    if not Path(DOCRAG).is_file():
        sys.exit(f"{DOCRAG} not found. Build it (cargo build --release) or set DOCRAG_BIN, then run this again.")
    # The caption-vs-image fixture reuses the real TMP102 Figure 5 (it shows 5 kOhm; the fixture caption says 6 kOhm).
    src_png = Path(os.environ.get("BENCH_TMP102_FIG") or "corpus/md/docs/ti/tmp102/latest/tmp102_assets/fig_005.png")
    if not src_png.is_file():
        sys.exit(f"Missing {src_png}: the TMP102 datasheet's Figure 5 (typical application schematic). Convert the "
                 "TMP102 datasheet into a store and set BENCH_TMP102_FIG to its fig_005.png, then run this again.")

    fixtures: list[dict] = [
        # 1. Versions fixture (v1.0 superseded -> v2.0 latest)
        {
            "category": "docs", "vendor": "acme", "tool": "power-controller", "version": "v1.0",
            "is_latest": False, "filename": "pmic_spec.md",
            "body": (
                "# ACME Power Controller Specification (v1.0)\n"
                "<!-- page: 1 -->\n"
                "## Electrical Characteristics\n"
                "- Switching frequency (f_SW): 1.2 MHz\n"
                "- Under-voltage lockout (UVLO) rising threshold: 2.7 V\n"
                "- Maximum output current: 3.0 A\n"
            ),
        },
        {
            "category": "docs", "vendor": "acme", "tool": "power-controller", "version": "v2.0",
            "is_latest": True, "filename": "pmic_spec.md",
            "body": (
                "# ACME Power Controller Specification (v2.0)\n"
                "<!-- page: 1 -->\n"
                "## Electrical Characteristics\n"
                "- Switching frequency (f_SW): 2.4 MHz\n"
                "- Under-voltage lockout (UVLO) rising threshold: 2.5 V\n"
                "- Maximum output current: 3.0 A\n"
            ),
        },
        # 2. Override fixture (feedback/ overrides internal/)
        {
            "category": "internal", "vendor": "acme", "tool": "thermal-policy", "version": "v1.0",
            "is_latest": True, "filename": "thermal_policy.md",
            "body": (
                "# Internal Thermal Policy\n"
                "<!-- page: 1 -->\n"
                "Standard board thermal shutdown threshold is 95 C for all Sensor-Board revisions.\n"
            ),
        },
        {
            "category": "feedback", "vendor": "acme", "tool": "thermal-policy", "version": "v1.0",
            "is_latest": True, "filename": "thermal_policy_override.md",
            "body": (
                "# Field Feedback Override: Thermal Policy\n"
                "<!-- page: 1 -->\n"
                "Following Q3 field returns on Sensor-Board units, the mandated thermal shutdown "
                "threshold is 85 C, effective immediately.\n"
            ),
        },
        # 3. Caption-vs-Image discrepancy fixture (real TI TMP102 fig_005.png shows 5kOhm, caption wrongly says 6 kOhm)
        {
            "category": "docs", "vendor": "ti", "tool": "tmp102", "version": "v1.0",
            "is_latest": True, "filename": "tmp102_app.md",
            "figures": {"tmp102_assets/fig_005.png": lambda dest: copy_into(src_png, dest)},
            "body": (
                "# TI TMP102 Digital Temperature Sensor — Typical Application\n"
                "<!-- page: 18 -->\n"
                "Figure 5 shows the typical two-wire connection for the TMP102.\n\n"
                "![fig_005 (p.18): Typical Application Schematic](tmp102_assets/fig_005.png)\n"
                "> [figure caption — qwen4-35b-a3b, unverified, p.18]\n"
                "> Schematic showing TMP102 connected to a Two-Wire Host Controller. "
                "Pullup Resistors: 6 kOhm. Supply Voltage: 1.4V to 3.6V. Supply Bypass Capacitor: 0.01 uF.\n"
            ),
        },
        # 4. Figure-only geometry fixture (B5): the numbers are only in the bump map drawing
        {
            "category": "docs", "vendor": "acme", "tool": "wlcsp-pmic", "version": "rev1",
            "is_latest": True, "filename": "wlcsp_pmic_datasheet.md",
            "figures": {"wlcsp_assets/fig_001.png": draw_bump_map},
            "body": (
                "# ACME WLCSP-PMIC Rev1 Datasheet\n"
                "<!-- page: 1 -->\n"
                "## 4. Package & Mechanical Information\n\n"
                "The ACME WLCSP-PMIC uses a 4-bump wafer-level chip-scale package (WLCSP-4) with bumps "
                "labeled A1 (VIN), A2 (VOUT), B1 (GND), and B2 (EN).\n\n"
                "### Figure 4-3: Bottom-View Solder Bump Map\n\n"
                "All bump geometry dimensions (bump diameter and inter-bump spacing) are specified exclusively "
                "in the mechanical bump map diagram below:\n\n"
                "![Figure 4-3: Bottom-View Solder Bump Map](wlcsp_assets/fig_001.png)\n"
            ),
        },
        # 5. Loosely-worded prose / meeting notes fixture (SharePoint style)
        {
            "category": "internal", "vendor": "acme", "tool": "bringup-notes", "version": "v1.0",
            "is_latest": True, "filename": "q4_bringup_notes.md",
            "body": (
                "# Q4 Bring-Up Sync Notes (2026-11-18)\n"
                "<!-- page: 1 -->\n"
                "- Cold-chamber soak at -20 C kept tripping the watchdog during power-on.\n"
                "- Root cause: the 32.768 kHz crystal took almost 400 ms to stabilize at low temperature.\n"
                "- Firmware change: bumped the boot watchdog timeout to 750 ms.\n"
                "- Hardware change: reduced the oscillator load capacitors from 12 pF down to 9 pF.\n"
            ),
        },
    ]

    # Oldest first, so the latest version of each document is ingested last.
    for fx in fixtures:
        res = add(md_root, raw_root, archive_root, fx)
        print(f"{res['status']:16} {res['path']}")


if __name__ == "__main__":
    main()
