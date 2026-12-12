"""docrag-ingest internals: figure placement, SharePoint/OneDrive, concurrency, a real Docling conversion, grader."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import INGEST, REPO, add

sys.path.insert(0, str(REPO / "scripts"))
from docrag_ingest import sharepoint, store  # noqa: E402
from docrag_ingest.ingest import PLACEHOLDER, fill_placeholders  # noqa: E402

# ---------- figure placeholders ----------


def test_skipped_figure_consumes_its_placeholder() -> None:
    md = f"a\n{PLACEHOLDER}\nb\n{PLACEHOLDER}\nc"
    assert fill_placeholders(md, ["", "![fig_002](x_assets/fig_002.png)"]) == "a\n\nb\n![fig_002](x_assets/fig_002.png)\nc"


def test_extra_figures_are_appended_and_extra_placeholders_dropped() -> None:
    assert fill_placeholders(f"a {PLACEHOLDER}", ["F1", "F2"]) == "a F1\n\n## Figures\n\nF2\n"
    assert fill_placeholders(f"a {PLACEHOLDER} b {PLACEHOLDER}", ["F1"]) == "a F1 b "


# ---------- OneDrive (8a) ----------


def test_onedrive_sync(tmp_path: Path) -> None:
    sync = tmp_path / "OneDrive"
    (sync / "specs").mkdir(parents=True)
    (sync / "specs" / "pmic_v2.1.md").write_text("# PMIC\nfsw 2 MHz\n", encoding="utf-8")
    (sync / "fresh.md").write_text("# Fresh\n", encoding="utf-8")
    (sync / "online_only.md").write_bytes(b"")  # a OneDrive placeholder that was never downloaded
    (sync / "notes.exe").write_bytes(b"MZ")
    old = 1_700_000_000
    os.utime(sync / "specs" / "pmic_v2.1.md", (old, old))
    kw = dict(md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs", vendor="acme", tool="pmic",
              now=old + 60 * 60, compress=False)
    os.utime(sync / "fresh.md", (old + 60 * 60 - 30, old + 60 * 60 - 30))
    res = sharepoint.sync_onedrive_folder(sync, **kw)
    assert [r["path"] for r in res["ingested"]] == ["docs/acme/pmic/v2.1/specs/pmic_v2.1.md"]
    assert res["waiting"] == ["fresh.md"] and res["placeholders"] == ["online_only.md"]
    again = sharepoint.sync_onedrive_folder(sync, **kw)
    assert again["ingested"] == [] and again["unchanged"] == 1


def test_version_label() -> None:
    assert sharepoint.version_label("pmic_v2.1.pdf", 0) == "v2.1"
    assert sharepoint.version_label("board rev-B.docx", 0) == "rev-B"
    assert sharepoint.version_label("plain.docx", 0) == "v19700101-0000"


# ---------- SharePoint via Graph (8b) ----------


class FakeGraph:
    def __init__(self, fail_on: str | None = None) -> None:
        self.fail_on = fail_on
        self.files = {"i1": ("a.md", "Shared Documents/Specs"), "i2": ("b.md", "Shared Documents/Specs/sub")}

    def json(self, url: str, token: str) -> dict:
        if "/shares/" in url:
            return {"id": "root", "name": "Specs", "folder": {},
                    "parentReference": {"driveId": "d", "path": "/drives/d/root:/Shared Documents"}}
        if url.endswith("/delta") or "delta?token" in url:
            return {"value": [{"id": i, "name": n, "file": {}, "webUrl": f"https://sp/{n}",
                               "parentReference": {"path": f"/drives/d/root:/{p}"}} for i, (n, p) in self.files.items()],
                    "@odata.deltaLink": "https://graph/delta?token=NEXT"}
        if url.endswith("/versions"):
            return {"value": [{"id": "2.0"}, {"id": "1.0"}]}  # newest first, as Graph returns them
        raise AssertionError(url)

    def bytes(self, url: str, token: str) -> bytes:
        item = url.split("/items/")[1].split("/")[0]
        ver = url.split("/versions/")[1].split("/")[0]
        if self.fail_on == f"{item}@{ver}":
            raise OSError("network down")
        return f"# {item} {ver}\n".encode()


def pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graph: FakeGraph) -> dict:
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_bytes", graph.bytes)
    return sharepoint.pull_from_sharepoint("https://sp/Specs", token="t", md_root=tmp_path / "md",
                                           raw_root=tmp_path / "raw", category="docs", vendor="acme", tool="board",
                                           compress=False)


def test_sharepoint_backfill_subfolders_and_delta_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = pull(tmp_path, monkeypatch, FakeGraph())
    assert sorted(r["path"] for r in res["ingested"]) == [
        "docs/acme/board/v1.0/a.md", "docs/acme/board/v1.0/sub/b.md",
        "docs/acme/board/v2.0/a.md", "docs/acme/board/v2.0/sub/b.md"]
    rows = store.load_all_manifests(tmp_path / "md")
    assert rows["docs/acme/board/v2.0/a.md"].is_latest and not rows["docs/acme/board/v1.0/a.md"].is_latest
    assert rows["docs/acme/board/v2.0/a.md"].source_url == "https://sp/a.md"
    state = json.loads((tmp_path / "md/.sharepoint_delta.json").read_text())
    assert state == {"https://sp/Specs": "https://graph/delta?token=NEXT"}


def test_sharepoint_failure_keeps_old_delta_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(OSError):
        pull(tmp_path, monkeypatch, FakeGraph(fail_on="i2@2.0"))
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()  # next run starts over instead of skipping files


# ---------- concurrency ----------


def test_concurrent_ingests_do_not_lose_rows(tmp_path: Path, env: dict) -> None:
    files = []
    for i in range(6):
        f = tmp_path / f"doc{i}.md"
        f.write_text(f"# Doc {i}\n", encoding="utf-8")
        files.append(f)
    procs = [subprocess.Popen([*INGEST, "add", str(f), "--md", str(tmp_path / "store/md"), "--vendor", "acme",
                               "--tool", "widget", "--version", "1.0"], cwd=tmp_path, env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE) for f in files]
    assert all(p.wait(timeout=120) == 0 for p in procs)
    rows = store.read_manifest(tmp_path / "store/md/docs/acme/widget/v1.0/manifest.tsv")
    assert len(rows) == 6
    assert not (tmp_path / "store/md/.ingest.lock").exists()


def test_rejects_unsupported_and_unsafe_names(tmp_path: Path, env: dict) -> None:
    f = tmp_path / "x.exe"
    f.write_bytes(b"MZ")
    r = add(tmp_path / "store", [f], tmp_path, env)
    assert r.returncode == 1 and "unsupported file type" in r.stderr
    g = tmp_path / "x.md"
    g.write_text("# x\n", encoding="utf-8")
    for bad in ("../x.md", ".x.md", "a//b.md"):
        r = add(tmp_path / "store", [g], tmp_path, env, extra=["--name", bad])
        assert r.returncode == 1 and "invalid file name" in r.stderr, bad


# ---------- a real Docling conversion (DOCX needs no model) ----------


def test_docx_conversion_with_figure(tmp_path: Path, env: dict) -> None:
    docx = pytest.importorskip("docx")
    from PIL import Image

    img = tmp_path / "chart.png"
    Image.new("RGB", (320, 200), (200, 30, 30)).save(img)
    d = docx.Document()
    d.add_heading("Board Spec", level=1)
    d.add_paragraph("Pull-up resistor 4.7 kOhm on SDA and SCL.")
    d.add_picture(str(img))
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text, t.cell(1, 0).text, t.cell(1, 1).text = "Part", "Value", "R1", "4.7k"
    d.save(tmp_path / "spec.docx")
    r = add(tmp_path / "store", [tmp_path / "spec.docx"], tmp_path, env, extra=["--no-compress"])
    assert r.returncode == 0, r.stderr
    v = tmp_path / "store/md/docs/acme/widget/v1.0"
    md = (v / "spec.md").read_text(encoding="utf-8")
    assert "# Board Spec" in md and "4.7 kOhm" in md
    assert any(l.startswith("|") and "R1" in l and "4.7k" in l for l in md.splitlines())
    assert "![fig_001](spec_assets/fig_001.png)" in md and (v / "spec_assets/fig_001.png").is_file()
    row = store.read_manifest(v / "manifest.tsv")["docs/acme/widget/v1.0/spec.md"]
    assert row.docling_version and row.title == "Board Spec"


@pytest.mark.skipif(not os.environ.get("DOCRAG_TEST_PDF"), reason="slow (Docling models): set DOCRAG_TEST_PDF=1")
def test_pdf_conversion(tmp_path: Path, env: dict) -> None:
    pdf = REPO / "corpus/raw/docs/ti/tmp102/latest/tmp102.pdf"
    r = add(tmp_path / "store", [pdf], tmp_path, env, extra=["--no-compress"])
    assert r.returncode == 0, r.stderr
    md = (tmp_path / "store/md/docs/acme/widget/v1.0/tmp102.md").read_text(encoding="utf-8")
    assert md.count("<!-- page: ") == 33 and "<!-- image -->" not in md
    assert "0.0625" in md
    assert "> [text in figure, from the PDF: SCL" in md and "0.01µF" in md     # labels inside the p.1 schematic
    assert "| tRD | Data rise time | See Figure 6-1 |" in md                    # split table row mended


# ---------- benchmark grader ----------


def test_grader_rules(tmp_path: Path) -> None:
    from grader import grade_structured, normalize_val

    assert normalize_val("4.7 kOhms") == normalize_val("4.7kΩ") == "4.7k"
    assert normalize_val("0.400 mm") == "0.4mm" and normalize_val("10.0mm") == "10mm"
    md = tmp_path / "md/docs/acme/x/v1.0"
    md.mkdir(parents=True)
    (md / "a.md").write_text("intro\nPull-up resistor: 4.7 kOhm\nother 10k\n![fig_001](a_assets/fig_001.png)\n", encoding="utf-8")
    (md / "a_assets").mkdir()
    (md / "a_assets/fig_001.png").write_bytes(b"png")
    q = {"facts": [{"id": "r", "expected": ["4.7k"], "forbidden": ["10k"]},
                   {"id": "v", "expected": ["5mm"], "visual": True},
                   {"id": "w", "expected": ["5mm"]}]}

    def grade(facts: dict, cites: dict) -> dict:
        ans = "```json\n" + json.dumps({"facts": facts, "citations": cites}) + "\n```"
        return grade_structured(ans, q, md_root=tmp_path / "md")["details"]

    png = "docs/acme/x/v1.0/a_assets/fig_001.png"
    d = grade({"r": "4.7 kOhm", "v": "5 mm", "w": "5 mm"}, {"r": "docs/acme/x/v1.0/a.md:2", "v": png, "w": png})
    assert d == {"r": "OK_CITED", "v": "OK_CITED", "w": f"OK_UNCITED(cite='{png}')"}
    assert grade({"r": "4.7k"}, {"r": "docs/acme/x/v1.0/a.md:3"})["r"].startswith("OK_UNCITED")  # wrong lines
    assert grade({"r": "4.7k or 10k"}, {})["r"].startswith("MISS")  # hedged answers are wrong
    assert grade({"r": "10 k"}, {})["r"] == "FORBIDDEN(10 k)"


def test_mend_split_rows_repeats_labels_of_a_split_table_row() -> None:
    from docrag_ingest.ingest import mend_split_rows

    md = ("| Symbol | Parameter | Conditions | Min | Max | Unit |\n|---|---|---|---|---|---|\n"
          "| | Data rise time | See Figure 6-1 | | 300 | ns |\n"
          "| tRD | | SCLK ≤ 100 kHz, See Figure 6-1 | | 1000 | ns |\n")
    out = mend_split_rows(md).splitlines()
    assert out[2] == "| tRD | Data rise time | See Figure 6-1 |  | 300 | ns |"
    assert out[3] == "| tRD | Data rise time | SCLK ≤ 100 kHz, See Figure 6-1 |  | 1000 | ns |"


def test_mend_split_rows_leaves_different_rows_alone() -> None:
    from docrag_ingest.ingest import mend_split_rows

    md = ("| | Range | Range | | -40 | | 125 | °C |\n"                       # a range row, then an accuracy row
          "| Accuracy (temperature error) | | | -25°C to 85°C | | ± 0.5 | ± 2 | °C |\n"
          "| | Header only | | | | |\n| tX | | | | 5 | ns |\n")             # not both data rows
    assert mend_split_rows(md) == md
