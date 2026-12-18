#!/usr/bin/env python3
"""Build the documents behind eval/hard_suite.json and ingest them into a store with docrag's own writer.

    uv run python scripts/setup_hard_fixtures.py <store> [--keep <folder>] [--docrag <program>]

<store> holds md/, raw/ and archive/ (for example a copy of corpus_v4). The script writes a fictional Acme project,
the "Heron" field logger, as real Office, PDF, Markdown and CSV files, then runs `docrag add` once per
folder. Pass --keep to also leave the generated originals in <folder>. The docrag program is --docrag (default:
DOCRAG_BIN or this checkout's target/release/docrag). docmill converts the Office files and the PDF: set
DOCRAG_DOCMILL if it is not found otherwise.

The documents disagree with each other and with the real TI datasheets in the store on purpose; the answer key is
eval/hard_suite.json. Office files are written with fixed timestamps; the PDF comes from LibreOffice
(`soffice --headless --convert-to pdf`), whose output embeds its own creation time.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches, Pt

FIXED = dt.datetime(2026, 11, 20, 9, 0, 0)

# ---------------------------------------------------------------- design description (DOCX, two issues)


def spec(issue: int) -> Document:
    c = issue == 2
    d = Document()
    d.core_properties.created = d.core_properties.modified = FIXED
    d.core_properties.author = "Acme hardware"
    d.add_heading("Heron Field Logger - Main Board Design Description", 0)
    d.add_paragraph(
        f"Document HRN-DD-001, issue {issue}, {'2026-09-20' if c else '2026-06-12'}. Applies to main board HRN-MB "
        f"revision {'C' if c else 'B'}." + (" Issue 1 (revision B) is superseded." if c else ""))
    d.add_heading("1 Overview", 1)
    d.add_paragraph(
        "Heron is a battery-powered logger for remote strain and temperature monitoring at pump stations and "
        "bridges. The main board carries the controller, the bridge front end, a board temperature sensor and the "
        "gated sensor supply. Gateways (Kestrel) are described in their own documents.")
    d.add_heading("2 Power", 1)
    d.add_paragraph("The board runs from a single primary lithium thionyl chloride cell, VBAT = 3.6 V nominal.")
    d.add_paragraph("The 3V3 logic rail comes from U2, a low-quiescent buck-boost regulator, and stays on at all times.")
    d.add_paragraph(
        "VSNS, the bridge excitation and sensor supply, is switched directly from VBAT by U9 so the bridge draws "
        "nothing between samples. VSNS_EN is driven by GP15 of the controller."
        + (" The switch is a slow-start part to limit inrush into the bridge decoupling." if c else
           " The switch is a fast turn-on part."))
    d.add_heading("3 Controller", 1)
    d.add_paragraph(
        "U1 is the main controller (RP2040) with a 12 MHz crystal (Y1) and 2 MB of QSPI flash (U3). The sensor bus "
        "is the controller's second I2C block on GP6 (SDA) and GP7 (SCL), run at 400 kHz with 4.7 kΩ pull-ups "
        "(R20, R21) to VSNS.")
    d.add_heading("4 Sensor bus map", 1)
    rows = [("Ref", "Function", "Address strap", "Bus address"),
            ("U4", "Bridge front end (16-bit converter)", "ADDR to GND", "0x48"),
            ("U7", "Board temperature sensor", "ADD0 to 3V3 through R32", "0x49")]
    if c:
        rows.append(("U12", "Calibration EEPROM", "A2..A0 to GND", "0x50"))
    t = d.add_table(rows=0, cols=4)
    for r in rows:
        cells = t.add_row().cells
        for i, v in enumerate(r):
            cells[i].text = v
    d.add_heading("5 Firmware timing and settings", 1)
    d.add_paragraph("Sensor supply settle time: after VSNS_EN goes high the firmware waits 250 µs before the "
                    "first transaction on the sensor bus.")
    d.add_paragraph(f"Bridge converter data rate: {'500' if c else '250'} SPS, full-scale range ±2.048 V, "
                    "single-shot conversions, 8 conversions averaged per log sample.")
    d.add_paragraph("Board temperature: one read of U7 per log sample, 12-bit normal mode.")
    d.add_paragraph("Log interval: set by the Heron logging policy, not by this document.")
    d.add_heading("6 Revision history", 1)
    hist = [("Issue", "Date", "Board", "Change"), ("1", "2026-06-12", "B", "First issue")]
    if c:
        hist.append(("2", "2026-09-20", "C", "Sensor supply switch changed to a slow-start part to limit inrush; "
                     "converter data rate raised from the issue 1 setting; U12 EEPROM added"))
    t = d.add_table(rows=0, cols=4)
    for r in hist:
        cells = t.add_row().cells
        for i, v in enumerate(r):
            cells[i].text = v
    return d


# ---------------------------------------------------------------- bill of materials (XLSX, several sheets)

PASSIVES = [  # ref, description, manufacturer, mpn, package
    ("C1", "Capacitor 10 µF 10 V X5R", "Murata", "GRM188R61A106KE69D", "0603"),
    ("C2", "Capacitor 10 µF 10 V X5R", "Murata", "GRM188R61A106KE69D", "0603"),
    ("C3", "Capacitor 100 nF 16 V X7R", "Murata", "GRM155R71C104KA88D", "0402"),
    ("C4", "Capacitor 100 nF 16 V X7R", "Murata", "GRM155R71C104KA88D", "0402"),
    ("C5", "Capacitor 100 nF 16 V X7R", "Murata", "GRM155R71C104KA88D", "0402"),
    ("C6", "Capacitor 1 µF 10 V X5R", "Murata", "GRM155R61A105KE15D", "0402"),
    ("C7", "Capacitor 15 pF 50 V C0G", "Murata", "GRM1555C1H150JA01D", "0402"),
    ("C8", "Capacitor 15 pF 50 V C0G", "Murata", "GRM1555C1H150JA01D", "0402"),
    ("C9", "Capacitor 22 µF 6.3 V X5R", "Murata", "GRM188R60J226MEA0D", "0603"),
    ("C10", "Capacitor 10 nF 50 V X7R", "Murata", "GRM155R71H103KA88D", "0402"),
    ("C11", "Capacitor 100 nF 16 V X7R", "Murata", "GRM155R71C104KA88D", "0402"),
    ("C12", "Capacitor 4.7 µF 10 V X5R", "Murata", "GRM155R61A475MEAAD", "0402"),
    ("R1", "Resistor 10 kΩ 1%", "Yageo", "RC0402FR-0710KL", "0402"),
    ("R2", "Resistor 10 kΩ 1%", "Yageo", "RC0402FR-0710KL", "0402"),
    ("R3", "Resistor 1 kΩ 1%", "Yageo", "RC0402FR-071KL", "0402"),
    ("R4", "Resistor 27 Ω 1%", "Yageo", "RC0402FR-0727RL", "0402"),
    ("R5", "Resistor 27 Ω 1%", "Yageo", "RC0402FR-0727RL", "0402"),
    ("R6", "Resistor 100 kΩ 1%", "Yageo", "RC0402FR-07100KL", "0402"),
    ("R7", "Resistor 470 kΩ 1%", "Yageo", "RC0402FR-07470KL", "0402"),
    ("R8", "Resistor 2.2 kΩ 1%", "Yageo", "RC0402FR-072K2L", "0402"),
    ("R10", "Resistor 350 Ω 0.1% (bridge completion)", "Vishay", "TNPW0603350RBEEA", "0603"),
    ("R11", "Resistor 350 Ω 0.1% (bridge completion)", "Vishay", "TNPW0603350RBEEA", "0603"),
    ("R12", "Resistor 350 Ω 0.1% (bridge completion)", "Vishay", "TNPW0603350RBEEA", "0603"),
    ("R20", "Resistor 4.7 kΩ 1% (sensor bus pull-up)", "Yageo", "RC0402FR-074K7L", "0402"),
    ("R21", "Resistor 4.7 kΩ 1% (sensor bus pull-up)", "Yageo", "RC0402FR-074K7L", "0402"),
    ("R22", "Resistor 10 kΩ 1% (alert pull-up)", "Yageo", "RC0402FR-0710KL", "0402"),
    ("R30", "Resistor 0 Ω jumper", "Yageo", "RC0402JR-070RL", "0402"),
    ("R31", "Resistor 0 Ω jumper", "Yageo", "RC0402JR-070RL", "0402"),
    ("R32", "Resistor 0 Ω jumper", "Yageo", "RC0402JR-070RL", "0402"),
    ("R33", "Resistor 0 Ω jumper", "Yageo", "RC0402JR-070RL", "0402"),
    ("R34", "Resistor 49.9 kΩ 1%", "Yageo", "RC0402FR-0749K9L", "0402"),
    ("R35", "Resistor 150 kΩ 1%", "Yageo", "RC0402FR-07150KL", "0402"),
]


def heron_rows(rev: str) -> list[tuple]:
    fitted = {"R31": rev == "C", "R32": rev == "B", "R33": False}
    rows = []
    for ref, desc, mfr, mpn, pkg in PASSIVES:
        note = {"R30": "U4 address strap", "R31": "U7 address strap", "R32": "U7 address strap",
                "R33": "spare strap"}.get(ref, "")
        rows.append((ref, 1, desc, mfr, mpn, pkg, "No" if fitted.get(ref) is False else "Yes", note))
    u9 = "TPS22916CNYFPR" if rev == "C" else "TPS22916BYFPR"
    actives = [
        ("U1", 1, "Microcontroller, dual Cortex-M0+", "Raspberry Pi", "RP2040", "QFN-56", "Yes", ""),
        ("U2", 1, "Buck-boost regulator 3.3 V", "Texas Instruments", "TPS63802DLAR", "VSON-10", "Yes", "3V3 rail"),
        ("U3", 1, "QSPI NOR flash 16 Mbit", "Winbond", "W25Q16JVUXIQ", "USON-8", "Yes", ""),
        ("U4", 1, "16-bit converter with PGA, I2C", "Texas Instruments", "ADS1115IDGSR", "VSSOP-10", "Yes",
         "bridge front end"),
        ("U7", 1, "Digital temperature sensor, I2C", "Texas Instruments", "TMP102AIDRLR", "SOT-563", "Yes",
         "board temperature"),
        ("U9", 1, "Load switch 2 A", "Texas Instruments", u9, "DSBGA-4", "Yes", "VSNS gate"),
        ("Y1", 1, "Crystal 12 MHz 10 ppm", "Abracon", "ABM8-272-T3", "3.2x2.5 mm", "Yes", ""),
        ("D1", 1, "LED green", "Kingbright", "APTD1608LZGCK", "0603", "Yes", "status"),
        ("J1", 1, "Battery connector 2-pin", "JST", "S2B-PH-SM4-TB", "SMD", "Yes", "VBAT"),
        ("J2", 1, "Bridge connector 4-pin", "JST", "S4B-PH-SM4-TB", "SMD", "Yes", "strain bridge"),
        ("J3", 1, "Debug header 3-pin", "Molex", "0532610371", "SMD", "Yes", "SWD"),
        ("J4", 1, "Gateway link 4-pin", "JST", "S4B-PH-SM4-TB", "SMD", "Yes", "RS-485 to gateway"),
        ("U10", 1, "RS-485 transceiver", "Texas Instruments", "THVD1410DR", "SOIC-8", "Yes", ""),
        ("F1", 1, "PTC fuse 200 mA", "Littelfuse", "0603L020YR", "0603", "Yes", ""),
    ]
    if rev == "C":
        actives.append(("U12", 1, "EEPROM 2 Kbit I2C", "Microchip", "24AA02T-I/OT", "SOT-23-5", "Yes",
                        "calibration store"))
    return actives + rows


def bom() -> Workbook:
    wb = Workbook()
    wb.properties.created = wb.properties.modified = FIXED
    wb.properties.creator = "Acme hardware"
    # Docling drops sheet names, so every row names its assembly
    head = ("Assembly", "Ref", "Qty", "Description", "Manufacturer", "MPN", "Package", "Fitted", "Notes")
    for i, rev in enumerate(("C", "B")):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = f"HRN-MB rev {rev}"
        ws.append(head)
        for r in heron_rows(rev):
            ws.append((f"HRN-MB rev {rev}", *r))
    ws = wb.create_sheet("KST-GW rev A")
    ws.append(head)
    for r in [
        ("U1", 1, "Microcontroller, dual Cortex-M33", "Raspberry Pi", "RP2350A", "QFN-60", "Yes", ""),
        ("U2", 1, "Buck regulator 3.3 V", "Texas Instruments", "TPS62840DLCR", "VSON-8", "Yes", ""),
        ("U5", 1, "Digital temperature sensor, I2C", "Texas Instruments", "TMP102AIDRLR", "SOT-563", "Yes",
         "enclosure temperature"),
        ("U8", 1, "Load switch 2 A", "Texas Instruments", "TPS22916BYFPR", "DSBGA-4", "Yes", "modem gate"),
        ("U11", 1, "Cellular modem", "Quectel", "BG95-M3", "LGA", "Yes", ""),
        ("R14", 1, "Resistor 0 Ω jumper", "Yageo", "RC0402JR-070RL", "0402", "Yes", "U5 address strap"),
        ("R15", 1, "Resistor 0 Ω jumper", "Yageo", "RC0402JR-070RL", "0402", "No", "U5 address strap"),
        ("C1", 1, "Capacitor 47 µF 6.3 V X5R", "Murata", "GRM21BR60J476ME15L", "0805", "Yes", ""),
        ("C2", 1, "Capacitor 100 nF 16 V X7R", "Murata", "GRM155R71C104KA88D", "0402", "Yes", ""),
        ("Y1", 1, "Crystal 12 MHz 10 ppm", "Abracon", "ABM8-272-T3", "3.2x2.5 mm", "Yes", ""),
    ]:
        ws.append(("KST-GW rev A", *r))
    ws = wb.create_sheet("Straps")
    ws.append(("Board", "Rev", "Ref", "Value", "Connects", "Fitted"))
    for r in [
        ("HRN-MB", "B", "R30", "0 Ω", "U4 ADDR to GND", "Yes"),
        ("HRN-MB", "B", "R31", "0 Ω", "U7 ADD0 to GND", "No"),
        ("HRN-MB", "B", "R32", "0 Ω", "U7 ADD0 to 3V3", "Yes"),
        ("HRN-MB", "B", "R33", "0 Ω", "spare, GP22 to GND", "No"),
        ("HRN-MB", "C", "R30", "0 Ω", "U4 ADDR to GND", "Yes"),
        ("HRN-MB", "C", "R31", "0 Ω", "U7 ADD0 to GND", "Yes"),
        ("HRN-MB", "C", "R32", "0 Ω", "U7 ADD0 to 3V3", "No"),
        ("HRN-MB", "C", "R33", "0 Ω", "spare, GP22 to GND", "No"),
        ("KST-GW", "A", "R14", "0 Ω", "U5 ADD0 to 3V3", "Yes"),
        ("KST-GW", "A", "R15", "0 Ω", "U5 ADD0 to GND", "No"),
    ]:
        ws.append(r)
    ws = wb.create_sheet("Alternates")
    ws.append(("Board", "Ref", "Primary MPN", "Approved alternate", "Status"))
    for r in [
        ("HRN-MB", "U2", "TPS63802DLAR", "TPS63802DLAT", "Approved"),
        ("HRN-MB", "U3", "W25Q16JVUXIQ", "W25Q16JVSSIQ", "Approved (footprint change needed)"),
        ("HRN-MB", "U7", "TMP102AIDRLR", "TMP112AIDRLR", "Approved"),
        ("HRN-MB", "U9", "TPS22916CNYFPR", "TPS22916CYFPR", "Requested under ECO-121, waiting on stock"),
        ("HRN-MB", "Y1", "ABM8-272-T3", "ECS-120-10-36Q-JES-TR", "Approved"),
        ("KST-GW", "U8", "TPS22916BYFPR", "TPS22916BLYFPR", "Rejected: enable polarity"),
    ]:
        ws.append(r)
    return wb


# ---------------------------------------------------------------- field returns review (PPTX)


def deck() -> Presentation:
    p = Presentation()
    p.core_properties.created = p.core_properties.modified = FIXED
    p.core_properties.author = "Acme reliability"
    s = p.slides.add_slide(p.slide_layouts[0])
    s.shapes.title.text = "Heron field returns review - November 2026"
    s.placeholders[1].text = "Reliability stand-up, 2026-11-14"

    s = p.slides.add_slide(p.slide_layouts[5])
    s.shapes.title.text = "Open and recent returns"
    rows = [("RMA", "Unit", "Board", "Lot", "Reported symptom", "Status"),
            ("RMA-2610-03", "HRN-0388", "rev B", "L2607", "Water at cable gland, reset loop", "Closed: gland torque"),
            ("RMA-2611-07", "HRN-0419", "rev C", "L2611",
             "Missing samples in the downloaded log; occasional board temperature of 128 °C", "Rework, see slide 4"),
            ("RMA-2611-09", "HRN-0491", "rev C", "L2611", "Cracked lid after a drop", "Closed: lid replaced"),
            ("RMA-2611-12", "KST-0042", "rev A", "L2609", "Gateway loses its cellular link", "Open")]
    tbl = s.shapes.add_table(len(rows), 6, Inches(0.3), Inches(1.5), Inches(9.4), Inches(3)).table
    for i, r in enumerate(rows):
        for j, v in enumerate(r):
            tbl.cell(i, j).text = v
            for para in tbl.cell(i, j).text_frame.paragraphs:
                for run in para.runs:
                    run.font.size = Pt(11)

    def bullets(title: str, lines: list[str]) -> None:
        sl = p.slides.add_slide(p.slide_layouts[1])
        sl.shapes.title.text = title
        tf = sl.placeholders[1].text_frame
        tf.text = lines[0]
        for line in lines[1:]:
            tf.add_paragraph().text = line

    bullets("RMA-2611-07: what the bus trace shows", [
        "Unit came back from a pump station site of the water utility customer.",
        "Logic analyser on the sensor bus: two devices acknowledge at 0x48.",
        "Reads of the board thermometer return converter data, which decodes as 128 °C.",
        "Missing samples line up with transactions that end in a NAK or a corrupted read.",
        "T-sense was assumed to sit at its documented address; nobody checked the as-built strap.",
    ])
    bullets("Corrective action", [
        "ECO-118: on revision C, remove the ground strap on the thermometer address pin and fit the 3V3 strap.",
        "Applied to HRN-0419 on 2026-11-03 at the returns bench.",
        "Verification: 72 h chamber soak, see test report TR-0457. Status: closed.",
        "Not explained yet: a few NAKs right after the sensor supply turns on. Parked.",
    ])
    bullets("Other boards", [
        "KST-GW gateway thermometer strap is already at 3V3 (R14 fitted); no change needed.",
        "HRN-0388: gland torque raised to 2.5 N·m on the assembly drawing.",
        "Next review: 2026-12-12.",
    ])
    return p


# ---------------------------------------------------------------- soak test report (DOCX -> PDF)


def report() -> Document:
    d = Document()
    d.core_properties.created = d.core_properties.modified = FIXED
    d.core_properties.author = "Acme test lab"
    d.add_heading("Test Report TR-0457 - Heron Chamber Soak", 0)
    d.add_paragraph("Date of issue: 2026-11-12. Prepared by the Acme test lab for the reliability stand-up.")
    d.add_heading("1 Units under test", 1)
    d.add_paragraph("HRN-0419: main board revision C, ECO-118 applied on 2026-11-03.")
    d.add_paragraph("HRN-0422: main board revision C, unmodified, used as the control unit.")
    d.add_heading("2 Conditions", 1)
    d.add_paragraph("Chamber 2 at +25 °C for 72 h, 2026-11-04 to 2026-11-07, firmware 2.3.1.")
    d.add_paragraph("Logging interval during the soak: 60 s, giving 4320 expected samples per unit.")
    d.add_heading("3 Results", 1)
    rows = [("Unit", "Samples expected", "Samples logged", "Missing samples", "Highest board temperature", "Result"),
            ("HRN-0419", "4320", "4320", "0", "25.9 °C", "Pass"),
            ("HRN-0422", "4320", "4297", "23", "128.0 °C", "Fail")]
    t = d.add_table(rows=0, cols=6)
    t.style = "Table Grid"
    for r in rows:
        cells = t.add_row().cells
        for i, v in enumerate(r):
            cells[i].text = v
    d.add_heading("4 Conclusion", 1)
    d.add_paragraph("The rework removes the missing-sample fault on the reworked unit. The lab recommends the same "
                    "rework on every revision C unit before redeployment.")
    return d


# ---------------------------------------------------------------- daily unit log (CSV)


def unit_log() -> str:
    rnd = random.Random(2611)
    head = ("date,unit,board_rev,lot,fw,interval_s,samples_expected,samples_logged,gap_count,nak_count,"
            "max_board_temp_c,note")
    units = [("HRN-0412", "B", "L2607"), ("HRN-0415", "B", "L2607"), ("HRN-0419", "C", "L2611"),
             ("HRN-0422", "C", "L2611"), ("HRN-0427", "C", "L2611"), ("HRN-0491", "C", "L2611")]
    after_fix = {"2026-11-08": (37, 52), "2026-11-09": (44, 61), "2026-11-10": (31, 40), "2026-11-11": (46, 63),
                 "2026-11-12": (29, 38), "2026-11-13": (41, 57), "2026-11-14": (33, 45)}
    out = [head]
    day = dt.date(2026, 10, 20)
    while day <= dt.date(2026, 11, 14):
        ds = day.isoformat()
        for unit, rev, lot in units:
            exp = 5760
            note = ""
            temp = round(rnd.uniform(18.0, 27.0), 1)
            if unit == "HRN-0419":
                if dt.date(2026, 11, 3) < day < dt.date(2026, 11, 8):
                    continue  # in the soak chamber, see TR-0457
                if ds in after_fix:
                    gaps, naks = after_fix[ds]
                    note = "back on the returns bench after ECO-118, field settings" if ds == "2026-11-08" else ""
                else:
                    gaps, naks = rnd.randint(180, 260), rnd.randint(300, 420)
                    temp = 128.0 if rnd.random() < 0.6 else temp
                    note = "pulled for ECO-118" if ds == "2026-11-03" else ""
            elif rev == "C" and unit != "HRN-0422" or unit == "HRN-0422" and not (
                    dt.date(2026, 11, 3) < day < dt.date(2026, 11, 8)):
                gaps, naks = rnd.randint(150, 270), rnd.randint(260, 430)
                temp = 128.0 if rnd.random() < 0.5 else temp
            elif unit == "HRN-0422":
                continue  # in the soak chamber as the control unit
            else:
                gaps, naks = 0, rnd.randint(0, 2)
            out.append(f"{ds},{unit},{rev},{lot},2.3.1,15,{exp},{exp - gaps},{gaps},{naks},{temp},{note}")
        day += dt.timedelta(days=1)
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- Markdown: meeting notes, policy, field feedback

NOTES = """# Heron HW sync - running notes

## 2026-09-11

- Attendees: Raj (hardware), Mei (firmware), Tomas (test)
- Rev C layout released to the board house. U12 calibration EEPROM added.
- Bridge excitation noise on rev B is within budget; no change.

## 2026-10-02

- Attendees: Raj (hardware), Mei (firmware), Tomas (test), Ana (operations)
- Rev B bench units: VSNS does not fall back to zero between samples, so the bridge starts each sample partly charged and the first conversion reads high.
- Agreed: move U9 to the TPS22916C so the output is pulled down when the switch turns off. Raj to update the rev C BOM.
- Mei asked whether the switch change affects the settle wait. Tomas: no, the existing wait has plenty of margin, the switch comes up well inside it.
- Mei will raise the converter rate so the bridge burst finishes sooner.
- Kestrel: gateway thermometer stays at 0x49; no action.

## 2026-11-06

- Attendees: Raj (hardware), Mei (firmware), Ana (operations)
- ECO-118 done on HRN-0419 at the bench on 11-03; soak running in chamber 2 until 11-07.
- Raj confirmed the U9 change agreed on 10-02 went into the rev C build.
- Ana: the water utility wants all returned units back on site before the end of the year.
"""

POLICY = """# Heron logging policy

Owner: field applications. Issue 1, 2026-05-30.

- Log interval: 60 s for all Heron deployments.
- Each log sample holds the averaged bridge reading and one board temperature.
- Loggers upload once per day through the gateway.
- Loggers keep 90 days of samples in flash.
"""

FEEDBACK = """# Field feedback: pump station deployments

From the water utility's site engineer after the September commissioning visit, recorded 2026-10-15.

- At the pump stations the pressure transients we care about last less than a minute, so the standard interval misses them.
- Agreed with the customer: Heron units at pump stations log every 15 s, starting 2026-10-15. This replaces the interval in the internal logging policy for those sites.
- Bridge sites keep the standard interval.
"""

# ---------------------------------------------------------------- build and ingest


def zip_fixed(path: Path) -> None:
    """Rewrite an Office file with fixed timestamps so the bytes don't depend on when it was made."""
    with zipfile.ZipFile(path) as z:
        members = [(i.filename, z.read(i)) for i in z.infolist()]
    stamp = FIXED.strftime("%Y-%m-%dT%H:%M:%SZ").encode()
    members = [(n, re.sub(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*", rb"\g<1>" + stamp, d)
                if n == "docProps/core.xml" else d) for n, d in members]  # openpyxl stamps the save time
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members:
            z.writestr(zipfile.ZipInfo(name, date_time=(2026, 11, 20, 9, 0, 0)), data, zipfile.ZIP_DEFLATED)


def build(out: Path) -> dict[tuple[str, str, str], list[Path]]:
    """Write every original under out/ and return them grouped by (category, tool, version), oldest first."""
    groups: dict[tuple[str, str, str], list[Path]] = {}

    def put(key: tuple[str, str, str], name: str) -> Path:
        folder = out / "/".join(key)
        folder.mkdir(parents=True, exist_ok=True)
        groups.setdefault(key, []).append(folder / name)
        return folder / name

    p = put(("docs", "heron", "v1"), "heron_design_spec.docx"); spec(1).save(p); zip_fixed(p)
    p = put(("docs", "heron", "v2"), "heron_design_spec.docx"); spec(2).save(p); zip_fixed(p)
    p = put(("docs", "heron", "v2"), "heron_bom.xlsx"); bom().save(p); zip_fixed(p)
    p = put(("docs", "heron", "v2"), "heron_field_returns_review.pptx"); deck().save(p); zip_fixed(p)
    p = put(("docs", "heron", "v2"), "heron_unit_log.csv"); p.write_text(unit_log(), encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "heron_soak_test_report.docx"
        report().save(src)
        subprocess.run(["soffice", "--headless", f"-env:UserInstallation=file://{tmp}/lo", "--convert-to", "pdf",
                        "--outdir", tmp, str(src)], check=True, capture_output=True)
        shutil.copyfile(Path(tmp) / "heron_soak_test_report.pdf", put(("docs", "heron", "v2"),
                                                                       "heron_soak_test_report.pdf"))
    put(("internal", "heron-meetings", "v2026"), "heron_hw_sync_notes.md").write_text(NOTES, encoding="utf-8")
    put(("internal", "heron-logging", "v1"), "logging_policy.md").write_text(POLICY, encoding="utf-8")
    put(("feedback", "heron-logging", "v1"), "pump_station_feedback.md").write_text(FEEDBACK, encoding="utf-8")
    return groups


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("store", type=Path, help="store root holding md/, raw/ and archive/")
    ap.add_argument("--keep", type=Path, help="also leave the generated originals in this folder")
    ap.add_argument("--docrag", type=Path, help="docrag program (default: DOCRAG_BIN or target/release/docrag)")
    args = ap.parse_args()
    store = args.store.resolve()
    if not (store / "md").is_dir():
        sys.exit(f"{store}/md not found: pass a store root that holds md/, raw/ and archive/.")
    repo = Path(__file__).resolve().parents[1]
    ingest = (args.docrag or Path(os.environ.get("DOCRAG_BIN") or repo / "target" / "release" /
                                  ("docrag.exe" if os.name == "nt" else "docrag"))).resolve()
    if not ingest.is_file():
        sys.exit(f"{ingest} not found. Build it (cargo build --release) or pass --docrag, then retry.")
    env = dict(os.environ)
    with tempfile.TemporaryDirectory() as tmp:
        out = args.keep.resolve() if args.keep else Path(tmp) / "originals"
        groups = build(out)
        cfg = Path(tmp) / "docrag.toml"
        cfg.write_text(f'[paths]\nmd_dir = "{store / "md"}"\nraw_dir = "{store / "raw"}"\n'
                       f'archive_dir = "{store / "archive"}"\n', encoding="utf-8")
        for (category, tool, version), files in groups.items():
            cmd = [str(ingest), "add", "--config", str(cfg), "--category", category, "--vendor", "acme",
                   "--tool", tool, "--version", version, "--no-index", *map(str, files)]
            print("+", " ".join(cmd[1:]), flush=True)
            r = subprocess.run(cmd, env=env, cwd=tmp, capture_output=True, text=True)
            print(r.stdout.strip())
            if r.returncode != 0:
                sys.exit(f"docrag add failed ({r.returncode}): {r.stderr.strip()}")


if __name__ == "__main__":
    main()
