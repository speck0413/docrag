#!/usr/bin/env python3
"""Add the eval fixtures (versions, overrides, caption-vs-image, meeting notes) to corpus_large/
through docrag's own ingest, so they are stored exactly like real documents. Safe to re-run.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from docrag_ingest.store import IngestOpts, ingest_file


def main() -> None:
    md_root = Path("corpus_large/md")
    raw_root = Path("corpus_large/raw")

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
        # 4. Loosely-worded prose / meeting notes fixture (SharePoint style)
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
        o = IngestOpts(category=fx["category"], vendor=fx["vendor"], tool=fx["tool"], version=fx["version"],
                       is_latest=fx["is_latest"], replace=True, compress=False)
        res = ingest_file(md_root, raw_root, fx["filename"], fx["body"].encode("utf-8"), o)
        print(f"{res['status']:16} {res['path']}")

    # The caption-vs-image fixture links the real TMP102 figure (it shows 5 kOhm; the caption says 6 kOhm).
    src_png = Path("corpus/md/docs/ti/tmp102/latest/tmp102_assets/fig_005.png")
    dst_png = md_root / "docs" / "ti" / "tmp102" / "v1.0" / "tmp102_assets" / "fig_005.png"
    dst_png.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_png, dst_png)


if __name__ == "__main__":
    main()
