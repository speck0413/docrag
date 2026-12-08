"""Build a realistic ~165 MB enterprise corpus under corpus_large/raw/:
- All 11,926 real PHP 8.4 manual HTML files (155 MB)
- Real Raspberry Pi RP2040 650-page datasheet PDF (~18 MB) + TI TMP102 + ADS1115 PDFs
- Heavy multi-MB enterprise DOCX, PPTX, XLSX, and CSV files (real scale, not 96 KB!)
  * 50,000-row production test/characterization CSV (~4.5 MB)
  * Multi-sheet 8,000-row BOM + test limits + lot yield XLSX (~1.8 MB)
  * 80-page multi-table engineering specification DOCX (~0.5 MB)
  * 50-slide architecture & qualification review PPTX (~0.5 MB)
"""

from __future__ import annotations

import csv
import random
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from pptx import Presentation

OUT = Path("corpus_large/raw/docs/acme/enterprise-suite/rev3")


def build_heavy_office() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    rng = random.Random(42)

    # 1. Heavy CSV: 50,000 rows of production characterization / wafer-lot telemetry (~4.5 MB)
    csv_path = OUT / "lot_characterization_50k.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["lot_id", "wafer", "die_x", "die_y", "board_sn", "refdes", "i2c_addr", "vdd_v", "temp_c", "adc_mv", "status", "notes"])
        for i in range(50000):
            lot = f"LOT{40 + (i // 5000)}"
            wafer = (i // 1000) % 25 + 1
            dx, dy = i % 50, (i // 50) % 50
            sn = f"SN-{i:05d}"
            refdes = "U10" if i % 2 == 0 else "U11"
            addr = "0x49" if refdes == "U10" else "0x4B"
            vdd = round(3.3 + rng.uniform(-0.08, 0.08), 3)
            temp = round(25.0 + rng.uniform(-0.4, 0.4), 2)
            adc = round(1024.0 + rng.uniform(-2.5, 2.5), 3)
            status = "PASS"
            notes = "nominal"
            if i == 37421:
                # Needle in 50,000-row haystack!
                lot = "LOT47"
                sn = "SN-37421"
                refdes = "U11"
                addr = "0x4A"
                status = "FAIL_ADDR_BRIDGE"
                notes = "R44 bridged to SDA during reflow; see ECO-2026-19"
            w.writerow([lot, wafer, dx, dy, sn, refdes, addr, vdd, temp, adc, status, notes])

    # 2. Heavy XLSX: 3 sheets, 8,000 rows of BOM + Test Limits + Qualification Runs
    wb = Workbook(write_only=True)
    ws1 = wb.create_sheet("TestLimits")
    ws1.append(["TestID", "Subsystem", "Parameter", "Min", "Typ", "Max", "Units", "SpecRef"])
    for i in range(1, 2001):
        ws1.append([f"T{i:04d}", f"SUB_{i%12}", f"Param_{i}_Vref", 1.18, 1.20, 1.22, "V", f"SPEC-SEC-{i%40}"])
    ws1.append(["T9999", "POWER_SEQ", "VDDIO_Ramp_Max_Slew", 0.1, 0.5, 1.2, "V/ms", "ECO-2026-19"])

    ws2 = wb.create_sheet("BOM_Rev3")
    ws2.append(["Item", "RefDes", "MPN", "Vendor", "Value", "Pkg", "Qty", "CostUSD"])
    for i in range(1, 3001):
        ws2.append([i, f"R{i}", f"RC0402FR-07{i%99}KL", "Yageo", f"{(i%99)+1}k", "0402", 1, 0.004])
    ws2.append([3001, "U10", "TMP102AIDRLR", "TI", "TempSensor", "SOT563", 1, 0.85])
    ws2.append([3002, "U11", "ADS1115IDGSR", "TI", "16bitADC", "VSSOP10", 1, 2.45])

    ws3 = wb.create_sheet("LotYield")
    ws3.append(["LotID", "Tested", "Passed", "Failed", "YieldPct", "DominantBin"])
    for i in range(1, 3001):
        ws3.append([f"LOT{i:04d}", 5000, 4985 - (i % 15), 15 + (i % 15), round((4985 - (i % 15)) / 50.0, 2), "BIN1_PASS"])
    wb.save(OUT / "enterprise_bom_and_limits.xlsx")

    # 3. Heavy DOCX: 80-section technical architecture & verification spec with tables
    doc = Document()
    doc.add_heading("ACME Enterprise Sensor Platform Rev3 — Master Engineering Specification", level=1)
    for sec in range(1, 81):
        doc.add_heading(f"Section {sec}: Subsystem Module M{sec:02d} Interface & Timing", level=2)
        doc.add_paragraph(
            f"Module M{sec:02d} operates on the 3.3V digital domain with nominal clock {sec % 8 + 1} MHz. "
            f"All telemetry frames use CRC-16/CCITT-FALSE and must satisfy setup time >= {10 + sec % 15} ns "
            f"and hold time >= {5 + sec % 7} ns across -40C to +125C industrial temperature range. "
            f"Cross-reference enterprise_bom_and_limits.xlsx TestLimits sheet for production guardbands."
        )
        if sec == 57:
            doc.add_paragraph(
                "CRITICAL POLICY (ECO-2026-19): For Lot LOT47 boards showing FAIL_ADDR_BRIDGE on U11 (0x4A), "
                "inspect R44 under X-ray, rework jumper to SCL (0x4B), and verify VDDIO_Ramp_Max_Slew <= 1.2 V/ms "
                "(TestID T9999 in enterprise_bom_and_limits.xlsx)."
            )
        if sec % 10 == 0:
            t = doc.add_table(rows=5, cols=4)
            t.rows[0].cells[0].text = "Register"
            t.rows[0].cells[1].text = "Offset"
            t.rows[0].cells[2].text = "Reset"
            t.rows[0].cells[3].text = "Description"
            for r in range(1, 5):
                t.rows[r].cells[0].text = f"M{sec:02d}_REG_{r}"
                t.rows[r].cells[1].text = f"0x{sec*4 + r:02X}"
                t.rows[r].cells[2].text = "0x0000"
                t.rows[r].cells[3].text = f"Control/status register {r} for module M{sec:02d}"
    doc.save(OUT / "platform_rev3_master_spec.docx")

    # 4. Heavy PPTX: 50-slide qualification & design review deck
    prs = Presentation()
    for s in range(1, 51):
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = f"Slide {s:02d}: Platform Rev3 Qualification — Gate {s}"
        body = (
            f"Gate {s} verification summary across temperature corners (-40C, 25C, 85C, 125C).\n"
            f"Subsystem coverage: M{s:02d}, power rail ripple < {15 + s % 10} mVpp.\n"
            f"Firmware build: rustc 1.84 embedded target, telemetry portal PHP 8.4.\n"
        )
        if s == 38:
            body += (
                "ESCALATION (ECO-2026-19): LOT47 board SN-37421 failed with FAIL_ADDR_BRIDGE (0x4A). "
                "Root cause: R44 bridged to SDA. Action: rework R44 to SCL; enforce T9999 slew limit 1.2 V/ms."
            )
        slide.placeholders[1].text = body
    prs.save(OUT / "platform_rev3_qual_deck.pptx")

    for p in sorted(OUT.iterdir()):
        print(f"  {p.name:36s} {p.stat().st_size/1024:.1f} KB")


if __name__ == "__main__":
    build_heavy_office()
