#!/usr/bin/env python3
"""Add Section 14.3 eval fixtures (versions, overrides, caption-vs-image, meeting notes)
and ensure clean per-folder manifests exist in corpus_large/md/.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from docrag.memdb import load_all_manifests, write_folder_manifest
from docrag.pg_store import PRIO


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
                "threshold is lowered from 95 C to 85 C immediately. This overrides internal/v1.0/thermal_policy.md.\n"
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

    # Copy real TMP102 fig_005.png
    src_png = Path("corpus/md/docs/ti/tmp102/latest/tmp102_assets/fig_005.png")
    dst_png = md_root / "docs" / "ti" / "tmp102" / "v1.0" / "tmp102_assets" / "fig_005.png"
    dst_png.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_png, dst_png)

    # Load any existing manifests per top-level folder
    per_folder: dict[str, dict[str, dict]] = {}
    existing_all = load_all_manifests(md_root)
    for md_p, meta in existing_all.items():
        top = md_p.split("/", 1)[0]
        per_folder.setdefault(top, {})[md_p] = meta

    for fx in fixtures:
        cat, ven, tl, ver = fx["category"], fx["vendor"], fx["tool"], fx["version"]
        body = fx["body"]
        data = body.encode("utf-8")
        sha = hashlib.sha256(data).hexdigest()
        sha12 = sha[:12]

        if cat in ("internal", "feedback"):
            md_rel = f"{cat}/{ver}/{fx['filename']}"
            raw_rel = f"raw/{cat}/{ver}-{sha12}/{fx['filename']}"
        else:
            md_rel = f"{cat}/{ven}/{tl}/{ver}/{fx['filename']}"
            raw_rel = f"raw/{ven}/{tl}/{ver}-{sha12}/{fx['filename']}"

        md_p = md_root / md_rel
        md_p.parent.mkdir(parents=True, exist_ok=True)
        md_p.write_bytes(data)

        raw_p = raw_root.parent / raw_rel
        raw_p.parent.mkdir(parents=True, exist_ok=True)
        raw_p.write_bytes(data)

        first_h = next((l.lstrip("# ").strip() for l in body.splitlines() if l.startswith("#")), fx["filename"])
        per_folder.setdefault(cat, {})[md_rel] = {
            "md_path": md_rel, "raw_path": raw_rel, "raw_sha256": sha,
            "category": cat, "vendor": ven, "tool": tl, "version": ver,
            "is_latest": fx["is_latest"], "priority": PRIO.get(cat, 1.0),
            "docling_version": "", "source_url": "", "source_version": "",
            "title": first_h, "headings": first_h,
        }

    # Ensure every file in corpus_large/md/docs is also represented in docs/manifest.tsv
    docs_map = per_folder.setdefault("docs", {})
    for p in sorted((md_root / "docs").rglob("*.md")):
        rel = p.relative_to(md_root).as_posix()
        if rel not in docs_map:
            parts = rel.split("/")
            ven, tl, ver = (parts[1], parts[2], parts[3]) if len(parts) >= 4 else ("general", "general", "v1.0")
            docs_map[rel] = {
                "md_path": rel, "raw_path": "", "raw_sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "category": "docs", "vendor": ven, "tool": tl, "version": ver,
                "is_latest": True, "priority": 1.0,
                "docling_version": "", "source_url": "", "source_version": "",
                "title": p.stem, "headings": p.stem,
            }

    for folder, rows in per_folder.items():
        write_folder_manifest(md_root / folder, rows)
        print(f"Wrote {md_root / folder / 'manifest.tsv'} ({len(rows)} entries)")

    # Remove legacy root manifest.tsv so root holds only top-level folders
    root_m = md_root / "manifest.tsv"
    if root_m.is_file():
        root_m.unlink()
        print("Removed legacy root manifest.tsv")


if __name__ == "__main__":
    main()
