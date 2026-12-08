"""Generate realistic enterprise DOCX, PPTX, XLSX, CSV, internal, and feedback fixtures
that cross-reference the real TI TMP102/ADS1115 datasheets and PHP/Rust docs."""

from __future__ import annotations

import csv
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches

RAW = Path("corpus/raw")


def build_all() -> None:
    ent_dir = RAW / "docs" / "acme" / "sensor-board" / "rev2"
    ent_dir.mkdir(parents=True, exist_ok=True)
    (RAW / "internal").mkdir(parents=True, exist_ok=True)
    (RAW / "feedback").mkdir(parents=True, exist_ok=True)

    # 1. DOCX: Board Architecture & Bring-Up Spec
    doc = Document()
    doc.add_heading("ACME Sensor-Board Rev2 Hardware Integration Spec", level=1)
    doc.add_paragraph(
        "Sensor-Board Rev2 integrates a Texas Instruments TMP102 digital temperature sensor "
        "and a Texas Instruments ADS1115 16-bit delta-sigma ADC on shared I2C bus I2C1 "
        "(3.3V nominal rail, 4.7 kOhm pull-ups)."
    )
    doc.add_heading("I2C Address Assignment", level=2)
    tbl = doc.add_table(rows=3, cols=4)
    headers = ["RefDes", "Part", "ADDR/ADD0 Tie", "Expected 7-bit I2C Addr"]
    for i, h in enumerate(headers):
        tbl.rows[0].cells[i].text = h
    rows = [
        ["U10", "TMP102", "ADD0 tied to V+", "See TI TMP102 datasheet Table (ADD0=V+)"],
        ["U11", "ADS1115", "ADDR tied to SCL", "See TI ADS1115 datasheet Table (ADDR=SCL)"],
    ]
    for r_i, r in enumerate(rows, 1):
        for c_i, val in enumerate(r):
            tbl.rows[r_i].cells[c_i].text = val

    doc.add_heading("Thermal Trip & Acquisition Policy", level=2)
    doc.add_paragraph(
        "U10 (TMP102) MUST run in Extended Mode (13-bit, EM=1) so temperatures above +128 C "
        "do not wrap. U11 (ADS1115) measures the 2.048V shunt amplifier on AIN0/AIN1 differential "
        "input (MUX=000) with PGA set to +/-2.048V full-scale and 128 SPS data rate. "
        "Refer to board_limits.xlsx for production test pass/fail guardbands and "
        "cal_measurements.csv for Lot-42 characterization offsets."
    )
    doc.save(ent_dir / "sensor_board_rev2_spec.docx")

    # 2. PPTX: Design Review Deck
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "Sensor-Board Rev2 — Firmware Bring-Up Review"
    s1.placeholders[1].text = (
        "Bus speed: I2C1 runs at 400 kHz Fast Mode.\n"
        "TMP102 ALERT pin connects to MCU PB5 (active-low, Comparator Mode TM=0).\n"
        "ADS1115 ALERT/RDY pin connects to MCU PB6 for conversion-ready interrupt.\n"
        "Warning: Rev2A PCB had a silkscreen swap on ADD0/ADDR — check feedback notes!"
    )

    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    s2.shapes.title.text = "Rust Firmware & Telemetry Backend Notes"
    s2.placeholders[1].text = (
        "Embedded driver written in Rust (see Rust Book ownership/traits/error-handling).\n"
        "Telemetry ingestion portal runs PHP 8.4 with strict session cookie hardening.\n"
        "Required PHP settings: session.cookie_httponly=1, session.cookie_secure=1, "
        "session.use_strict_mode=1 (verify exact defaults in PHP 8.4 manual)."
    )
    prs.save(ent_dir / "rev2_bringup_review.pptx")

    # 3. XLSX: Production Test Limits & BOM
    wb = Workbook()
    ws = wb.active
    ws.title = "TestLimits"
    ws.append(["TestID", "RefDes", "Parameter", "Min", "Typ", "Max", "Units", "Notes"])
    ws.append(["T001", "U10", "TMP102_Supply_Current_Active", 1.0, 7.0, 10.0, "uA", "At 25C, serial bus inactive"])
    ws.append(["T002", "U10", "TMP102_Temp_Error_25C", -0.5, 0.0, 0.5, "C", "Guaranteed accuracy at 25C"])
    ws.append(["T003", "U11", "ADS1115_LSB_PGA_2V048", 62.4, 62.5, 62.6, "uV", "2.048V / 32768"])
    ws.append(["T004", "U11", "ADS1115_Conversion_Time_128SPS", 7.0, 7.81, 8.6, "ms", "1 / 128 SPS"])
    ws.append(["T005", "SYS", "I2C1_Bus_Clock", 380.0, 400.0, 420.0, "kHz", "Fast Mode target"])
    wb.save(ent_dir / "board_limits.xlsx")

    # 4. CSV: Lot-42 Characterization Measurements
    with (ent_dir / "cal_measurements.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["lot_id", "board_sn", "refdes", "i2c_addr_seen", "temp_offset_c", "adc_gain_err_pct", "status"])
        w.writerow(["LOT42", "SN-001", "U10", "0x49", "+0.12", "0.00", "PASS"])
        w.writerow(["LOT42", "SN-002", "U10", "0x49", "+0.18", "0.00", "PASS"])
        w.writerow(["LOT42", "SN-001", "U11", "0x4B", "0.00", "+0.04", "PASS"])
        w.writerow(["LOT42", "SN-002", "U11", "0x4B", "0.00", "-0.03", "PASS"])
        w.writerow(["LOT42", "SN-003", "U11", "0x4A", "0.00", "+0.05", "FAIL_WRONG_ADDR"])

    # 5. Internal note (priority 2.0 > docs 1.0)
    (RAW / "internal" / "rev2_errata_memo.md").write_text(
        "# Internal Memo: Sensor-Board Rev2 I2C Pull-Up & Brownout Policy\n\n"
        "- Although the Rev2 spec specifies 4.7 kOhm pull-ups on I2C1, engineering policy ECO-2026-14 "
        "reduces I2C1 pull-ups to **2.2 kOhm** for 400 kHz rise-time margin with 120 pF bus capacitance.\n"
        "- For ADS1115 continuous-conversion mode, always wait at least 8.6 ms (per `board_limits.xlsx` T004) "
        "or poll the OS bit before reading the Conversion Register (0x00).\n",
        encoding="utf-8",
    )

    # 6. Feedback note (priority 3.0 > internal 2.0 > docs 1.0)
    (RAW / "feedback" / "sn003_root_cause.md").write_text(
        "# Field Feedback: LOT42 SN-003 ADS1115 Address Failure\n\n"
        "Root cause for `SN-003` showing `0x4A` (`FAIL_WRONG_ADDR`) in `cal_measurements.csv`: "
        "R44 (0-ohm jumper for U11 ADDR) was populated to SDA instead of SCL during rework. "
        "Per TI ADS1115 datasheet, ADDR=SDA yields 7-bit address `0x4A` whereas ADDR=SCL yields `0x4B`. "
        "**Override**: Do NOT change firmware to accept 0x4A; rework R44 back to SCL.\n",
        encoding="utf-8",
    )
    print("Generated DOCX, PPTX, XLSX, CSV, internal, and feedback fixtures.")


if __name__ == "__main__":
    build_all()
