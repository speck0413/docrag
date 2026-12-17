"""docrag-ingest internals: figure placement, SharePoint/OneDrive, concurrency, a real Docling conversion, grader."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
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


def test_onedrive_sync_reports_a_subfolder_listed_as_a_file(tmp_path: Path, monkeypatch) -> None:
    """Council 29: when a listing can't read an entry's type, os.walk lists a folder as a file. The sync reports
    it as an error instead of leaving that folder out with an empty error list."""
    sync = tmp_path / "OneDrive"
    (sync / "specs").mkdir(parents=True)
    (sync / "specs" / "pmic.md").write_text("# PMIC\n", encoding="utf-8")
    (sync / "top.md").write_text("# Top\n", encoding="utf-8")
    walk = os.walk

    def misread(top, *args, **kwargs):
        for d, dirs, files in walk(top, *args, **kwargs):
            if Path(d) == sync:  # as os.walk does when DirEntry.is_dir() fails
                files, dirs[:] = files + dirs, []
            yield d, dirs, files

    monkeypatch.setattr(os, "walk", misread)
    res = sharepoint.sync_onedrive_folder(sync, md_root=tmp_path / "md", raw_root=tmp_path / "raw",
                                          category="docs", vendor="acme", tool="pmic", now=2e9, compress=False)
    assert any("specs" in e for e in res["errors"]), res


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

    def download(self, url: str, token: str, dest: Path) -> None:
        item = url.split("/items/")[1].split("/")[0]
        ver = url.split("/versions/")[1].split("/")[0]
        if self.fail_on == f"{item}@{ver}":
            raise OSError("network down")
        dest.write_bytes(f"# {item} {ver}\n".encode())


def pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graph: FakeGraph) -> dict:
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download", graph.download)
    return sharepoint.pull_from_sharepoint("https://sp/Specs", token="t", md_root=tmp_path / "md",
                                           raw_root=tmp_path / "raw", category="docs", vendor="acme", tool="board",
                                           compress=False)


def test_graph_download_budget(tmp_path, monkeypatch):
    class BudgetGraph(FakeGraph):
        def download(self, url, token, dest):
            # Only one revision fits, including during retries and within a batch.
            if any(dest.parent.iterdir()):
                raise OSError("Download budget exhausted")
            super().download(url, token, dest)
            if self.interrupt and dest.name == "b.md" and "/1.0/" in url:
                raise OSError("Interrupted download")

    monkeypatch.setattr(sharepoint.store, "PUBLICATION_SIZE", 2)
    graph = BudgetGraph()
    graph.files["i3"] = ("c.md", "Shared Documents/Specs")
    ingest = sharepoint.ingest_path

    def ingest_with_error(md, raw, rel, src, *args, **kwargs):
        if graph.interrupt and src.name == "b.md":
            raise ValueError("Conversion failed")
        return ingest(md, raw, rel, src, *args, **kwargs)

    monkeypatch.setattr(sharepoint, "ingest_path", ingest_with_error)
    graph.interrupt = True
    first = pull(tmp_path, monkeypatch, graph)
    assert len(first["ingested"]) == 4
    assert len(first["errors"]) == 2
    assert "Interrupted download" in first["errors"][0] and "Conversion failed" in first["errors"][1]
    graph.interrupt = False
    retry = pull(tmp_path, monkeypatch, graph)
    assert not retry["errors"] and retry["already_ingested"] == 4 and len(retry["ingested"]) == 2


@pytest.mark.skipif(os.name != "posix", reason="requires RLIMIT_NOFILE")
@pytest.mark.parametrize("source", ["onedrive", "sharepoint", "folder"])
def test_low_descriptor_limit(tmp_path, env, source):
    writer = """
import resource
import sys
from pathlib import Path
from test_ingest_units import FakeGraph, pull, pytest, sharepoint, store
from docrag_ingest import cli

root = Path.cwd()
md = root / "md"
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
if sys.argv[1] == "sharepoint":
    graph = FakeGraph(fail_on="149@2.0")
    graph.files = {str(i): (f"{i}.md", "Shared Documents/Specs") for i in range(150)}
    with pytest.MonkeyPatch.context() as patch:
        result = pull(root, patch, graph)
        assert len(result["ingested"]) == 299, result["errors"]
        assert not (md / ".sharepoint_delta.json").exists()
        graph.fail_on = None
        result = pull(root, patch, graph)
        assert result["already_ingested"] == 299 and len(result["ingested"]) == 1
        assert (md / ".sharepoint_delta.json").is_file()
    rows = store.load_all_manifests(md)
    assert len(rows) == 300 and all(m.is_latest == (m.version == "v2.0") for m in rows.values())
else:
    src = root / "input"
    src.mkdir()
    for i in range(150):
        (src / f"{i}.md").write_text("document")
    if sys.argv[1] == "onedrive":
        result = sharepoint.sync_onedrive_folder(src, md_root=md, raw_root=root / "raw",
            category="docs", vendor="acme", tool="board", debounce_minutes=0)
        assert len(result["ingested"]) == 150, result["errors"]
    else:
        assert cli.main(["add", "input", "--md", "md", "--raw", "raw", "--archive", "archive",
                         "--vendor", "acme", "--tool", "board", "--version", "1"]) == 0
    assert len(store.load_all_manifests(md)) == 150
assert not list(md.rglob(".ingest-stage.*"))
"""
    env["PYTHONPATH"] += os.pathsep + str(REPO / "tests")
    subprocess.run([sys.executable, "-c", writer, source], cwd=tmp_path, env=env, check=True, timeout=30)


def test_sharepoint_backfill_subfolders_and_delta_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = pull(tmp_path, monkeypatch, FakeGraph())
    assert sorted(r["path"] for r in res["ingested"]) == [
        "docs/acme/board/v1.0/a.md", "docs/acme/board/v1.0/sub/b.md",
        "docs/acme/board/v2.0/a.md", "docs/acme/board/v2.0/sub/b.md"]
    rows = store.load_all_manifests(tmp_path / "md")
    assert rows["docs/acme/board/v2.0/a.md"].is_latest and not rows["docs/acme/board/v1.0/a.md"].is_latest
    assert rows["docs/acme/board/v2.0/a.md"].source_url == "https://sp/a.md"
    state = json.loads((tmp_path / "md/.sharepoint_delta.json").read_text())
    assert list(state.values()) == ["https://graph/delta?token=NEXT"]


def test_graph_publication_failure_between_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "PUBLICATION_SIZE", 1)
    commit = store._commit
    calls = 0

    def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("publication failed")
        commit(*args)

    monkeypatch.setattr(store, "_commit", fail_second)
    with pytest.raises(OSError, match="publication failed"):
        pull(tmp_path, monkeypatch, FakeGraph())
    assert calls == 2 and not (tmp_path / "md/.sharepoint_delta.json").exists()
    result = pull(tmp_path, monkeypatch, FakeGraph())
    assert result["already_ingested"] == 1 and len(result["ingested"]) == 3
    rows = store.load_all_manifests(tmp_path / "md")
    assert all(m.is_latest == (m.version == "v2.0") for m in rows.values())


def test_sharepoint_failure_keeps_old_delta_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = pull(tmp_path, monkeypatch, FakeGraph(fail_on="i2@2.0"))
    assert "network down" in result["errors"][0] and len(result["ingested"]) == 3
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()  # next run starts over instead of skipping files


# ---------- concurrency ----------


def test_concurrent_ingests_do_not_lose_rows(tmp_path: Path, env: dict) -> None:
    files = []
    for i in range(6):
        f = tmp_path / f"doc{i}.md"
        f.write_text(f"# Doc {i}\n", encoding="utf-8")
        files.append(f)
    procs = [subprocess.Popen([*INGEST, "add", str(f), "--md", str(tmp_path / "store/md"),
                              "--raw", str(tmp_path / "store/raw"), "--archive", str(tmp_path / "store/archive"), "--vendor", "acme",
                               "--tool", "widget", "--version", "1.0"], cwd=tmp_path, env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE) for f in files]
    failed = [p.stderr.read().decode() for p in procs if p.wait(timeout=120) != 0]
    assert not failed, failed
    rows = store.read_manifest(tmp_path / "store/md/docs/acme/widget/v1.0/manifest.tsv")
    assert len(rows) == 6
    assert (tmp_path / "store/md/.ingest.lock").is_file()


def test_a_file_another_writer_replaces_is_still_contained(tmp_path: Path, monkeypatch) -> None:
    """The Windows cause of the flaky "Invalid destination ...\\.claim.json" / "...\\.docrag-owner. Remove links and
    retry." above: on Windows, Path.resolve() of a file or folder another writer is creating, replacing or deleting
    can answer in another form (a kept \\\\?\\ prefix, or C:\\$Extend\\$Deleted\\... for a folder being removed).
    contained() never resolves, and real() follows links with lstat as Rust does, so no such answer can matter. A link
    out, as a folder or as the file, and a way out with "..", are still refused."""
    md = tmp_path / "md"
    (md / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (tmp_path / "via").symlink_to(tmp_path, target_is_directory=True)
        (tmp_path / "loop").symlink_to(tmp_path / "loop")
    except OSError:
        pass  # no symlinks without privileges on Windows
    expected = {p: p.resolve() for p in (md, tmp_path / "via" / "md" / ".." / "md" / "new", tmp_path / "via")}

    def no_resolve(self, strict=False):
        raise AssertionError("resolved a path through the operating system")

    monkeypatch.setattr(Path, "resolve", no_resolve)
    monkeypatch.setattr(os.path, "realpath", no_resolve)
    assert {p: store.real(p) for p in expected} == expected
    with pytest.raises(FileNotFoundError):
        store.real(md / "missing", strict=True)
    if (tmp_path / "loop").is_symlink():
        with pytest.raises(ValueError, match="Remove the loop and retry"):
            store.real(tmp_path / "loop" / "x")
    assert store.contained(md, ".claim.json") == md / ".claim.json"
    assert store.contained(md, "sub/.docrag-owner") == md / "sub" / ".docrag-owner"
    assert store.contained(tmp_path / "not-yet" / "md", ".docrag-owner") == tmp_path / "not-yet" / "md" / ".docrag-owner"
    for rel in ("sub/..", "../md/x", str(tmp_path / "x")):
        with pytest.raises(ValueError, match="Remove links and retry"):
            store.contained(md, rel)
    monkeypatch.undo()
    try:
        (md / "link").symlink_to(outside, target_is_directory=True)
        (md / ".claim.json").symlink_to(outside / "x.json")
    except OSError:
        return  # no symlinks without privileges on Windows
    for rel in ("link/.claim.json", ".claim.json"):
        with pytest.raises(ValueError, match="Remove links and retry"):
            store.contained(md, rel)


@pytest.mark.skipif(os.name != "nt", reason="the race is in Windows' ntpath.realpath")
def test_containment_holds_while_another_writer_replaces_the_file(tmp_path: Path) -> None:
    """The race itself: one thread keeps writing and deleting .claim.json as a first claim does, the other checks
    the path, for two seconds."""
    import threading

    md = tmp_path / "md"
    md.mkdir()
    stop = threading.Event()

    def claim():
        while not stop.is_set():
            try:
                store.atomic_write(md / ".claim.json", b"{}")
                (md / ".claim.json").unlink(missing_ok=True)
            except OSError:
                pass  # the checker's handle can hold the file for a moment

    writer = threading.Thread(target=claim)
    writer.start()
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            store.contained(md, ".claim.json")
    finally:
        stop.set()
        writer.join()


@pytest.mark.skipif(os.name != "nt", reason="the race is in Windows' ntpath.realpath")
def test_containment_holds_while_other_writers_create_and_claim_the_store(tmp_path: Path) -> None:
    """test_concurrent_ingests_do_not_lose_rows's "Invalid destination ...\\md\\.docrag-owner" as a race: four
    threads act as first adds of a new store (create the folders, write and replace .claim.json and
    .docrag-owner, remove the claim) and then remove the store to start again, while the main thread checks the
    paths a first add checks, for four seconds."""
    import shutil
    import threading

    folder = tmp_path / "store"
    md = folder / "md"
    stop = threading.Event()

    def first_add():
        while not stop.is_set():
            try:
                md.mkdir(parents=True, exist_ok=True)
                for name in (".claim.json", ".docrag-owner", ".docrag-owner"):
                    store.atomic_write(md / name, os.urandom(8))
                (md / ".claim.json").unlink(missing_ok=True)
            except OSError:
                pass  # another thread removed the store meanwhile, or holds the file for a moment
            shutil.rmtree(folder, ignore_errors=True)

    root = store.real(md)
    writers = [threading.Thread(target=first_add) for _ in range(4)]
    for w in writers:
        w.start()
    checks = 0
    try:
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            for name in (".docrag-owner", ".claim.json", ".ingest.lock"):
                store.contained(md, name)
            assert store.real(md) == root  # the roots a first claim records, in one form
            checks += 1
    finally:
        stop.set()
        for w in writers:
            w.join()
    assert checks


def test_rejects_unsupported_and_unsafe_names(tmp_path: Path, env: dict) -> None:
    f = tmp_path / "x.exe"
    f.write_bytes(b"MZ")
    r = add(tmp_path / "store", [f], tmp_path, env)
    assert r.returncode == 1 and "unsupported file type" in r.stderr
    assert all(ext in r.stderr for ext in (".zip", ".tar.gz", ".tar.zst"))
    g = tmp_path / "x.md"
    g.write_text("# x\n", encoding="utf-8")
    for bad in ("../x.md", ".x.md", "a//b.md", "v2: notes.md"):
        r = add(tmp_path / "store", [g], tmp_path, env, extra=["--name", bad])
        assert r.returncode == 1 and "invalid file name" in r.stderr and "Use a portable relative path." in r.stderr, bad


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
    assert "![fig_001](<spec_assets/fig_001.png>)" in md and (v / "spec_assets/fig_001.png").is_file()
    row = store.read_manifest(v / "manifest.tsv")["docs/acme/widget/v1.0/spec.md"]
    assert row.docling_version and row.title == "Board Spec"


# ---------- benchmark grader ----------


def test_grader_rules(tmp_path: Path) -> None:
    from grader import grade_structured, normalize_val

    assert normalize_val("4.7 kOhms") == normalize_val("4.7kΩ") == "4.7k"
    assert normalize_val("0.400 mm") == "0.4mm" and normalize_val("10.0mm") == "10mm"
    assert normalize_val("12 independent") == "12 independent" and normalize_val("3.3 V") == "3.3v"
    assert normalize_val("1 a/d converter") == "1 a/d converter"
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
    assert d == {"r": "OK_CITED_TEXT", "v": "OK_CITED_FIGURE", "w": f"OK_UNCITED(cite='{png}')"}
    q["figure_doc"] = "docs/acme/y/"  # a visual fact cited from another document's figure doesn't count
    assert grade({"v": "5 mm"}, {"v": png})["v"] == f"OK_UNCITED(cite='{png}')"
    q["figure_doc"] = "docs/acme/x/"
    q["facts"][1]["figures"] = ["a_assets/fig_002.png"]  # the right document but the wrong figure
    assert grade({"v": "5 mm"}, {"v": png})["v"] == f"OK_UNCITED(cite='{png}')"
    (md / "c.md").write_text("![fig_009: pitch 5 mm](c_assets/fig_009.png)\n", encoding="utf-8")
    (md / "c_assets").mkdir()
    (md / "c_assets/fig_009.png").write_bytes(b"png")  # an unrelated figure whose caption has the value
    assert grade({"v": "5 mm"}, {"v": "docs/acme/x/v1.0/c_assets/fig_009.png"})["v"].startswith("OK_UNCITED")
    del q["figure_doc"], q["facts"][1]["figures"]
    (md / "b.md").write_text("Supply: 12.5 V\n", encoding="utf-8")  # "12" is not cited by a line that says 12.5
    (tmp_path / "md/docs/acme/x2/v1.0").mkdir(parents=True)
    (tmp_path / "md/docs/acme/x2/v1.0/d.md").write_text("Ball: 5 mm\n", encoding="utf-8")
    q["figure_doc"] = "docs/acme/x"  # unrelated document (and a name sharing the prefix) can't cite a figure fact
    assert grade({"v": "5 mm"}, {"v": "docs/acme/x2/v1.0/d.md:1"})["v"].startswith("OK_UNCITED")
    (md / "e.md").write_text("Ball: 5 mm\n", encoding="utf-8")  # the same document's text still counts
    assert grade({"v": "5 mm"}, {"v": "docs/acme/x/v1.0/e.md:1"})["v"] == "OK_CITED_TEXT"
    del q["figure_doc"]
    (tmp_path / "outside.md").write_text("Pull-up resistor: 4.7 kOhm\n", encoding="utf-8")
    assert grade({"r": "4.7k"}, {"r": "../outside.md:1"})["r"].startswith("OK_UNCITED")  # outside the store
    assert grade({"r": "4.7k"}, {"r": f"{tmp_path / 'outside.md'}:1"})["r"].startswith("OK_UNCITED")
    (md / "abs.md").write_text("Pull-up resistor: 4.7 kOhm\n", encoding="utf-8")
    assert grade({"r": "4.7k"}, {"r": f"{md / 'abs.md'}:1"})["r"] == "OK_CITED_TEXT"  # absolute path inside the store
    assert grade({"r": "4.7k"}, {"r": "/docs/acme/x/v1.0/abs.md:1"})["r"] == "OK_CITED_TEXT"  # store-relative with "/"
    # several paths in one citation: cited when any one verifies, in any separator or prose
    for cite in ["docs/acme/x/v1.0/b.md:1; docs/acme/x/v1.0/abs.md:1", "docs/acme/x/v1.0/b.md:1 and docs/acme/x/v1.0/abs.md:1",
                 "derived from [docs/acme/x/v1.0/abs.md:1]"]:
        assert grade({"r": "4.7k"}, {"r": cite})["r"] == "OK_CITED_TEXT", cite
    assert grade({"r": "4.7k"}, {"r": "docs/acme/x/v1.0/b.md:1, docs/acme/x/v1.0/e.md:1"})["r"].startswith("OK_UNCITED")
    from grader import verify_citation
    assert not verify_citation(tmp_path / "md", "/", "4.7k") and not verify_citation(tmp_path / "md", "", "4.7k")
    elsewhere = tmp_path / "elsewhere" / "docs/acme/x/v1.0"
    elsewhere.mkdir(parents=True)
    (elsewhere / "abs.md").write_text("Pull-up resistor: 4.7 kOhm\n", encoding="utf-8")
    assert grade({"r": "4.7k"}, {"r": f"{elsewhere / 'abs.md'}:1"})["r"].startswith("OK_UNCITED")  # another tree
    from grader import _contains
    for line, bare in [("ADC clock: 48 MHz", "48"), ("takes 96 cycles", "96"), ("pitch 0.4 mm", "0.4"),
                       ("tie pin 3 in place", "3"), ("threshold 85 C", "85"), ("Supply 12 V", "12")]:
        assert _contains(line, bare), (line, bare)  # a bare number is found next to its unit
    assert _contains("ADC clock: 48 MHz", "48 MHz") and not _contains("ADC clock: 48 MHz", "4")
    for line, bare in [("pitch 0.4mm", "0.4"), ("shutdown at 85°C", "85"), ("clock 48MHz", "48"),
                       ("ball 0.21mm-0.25mm", "0.21"), ("ball 0.21mm-0.25mm", "0.25"), ("0.400 mm BSC", "0.4")]:
        assert _contains(line, bare), (line, bare)
    assert _contains("test at \u221220 \u00b0C", "-20") and _contains("test at \u221220 \u00b0C", "-20c")
    assert _contains("ball 0.21mm-0.25mm", "0.25") and _contains("range 3-5 V", "5")
    assert _contains("\u221220\u00b0C", "-20") and _contains("|\u221285\u00b0C|", "-85")
    assert _contains("\u2212 20\u00b0C", "-20") and _contains("Temp: \u2212 20 \u00b0C", "-20")
    assert _contains("1.8 V - 3.6 V", "3.6") and _contains("3 - 5 V", "5")  # a spaced range dash is not a sign
    assert _contains("a 0.4-mm pitch, 0.5- mm height", "0.4mm") and _contains("a 12-bit ADC", "12 bit")
    assert _contains("range 3-5 V", "5") and not _contains("0.4-mm pitch", "-4")
    assert _contains("| Conversion time | | 10 | 15 | ms |", "10 ms") and not _contains("| 10 | 15 | V |", "10 ms")
    assert not _contains("| Conversion time 10 | ms |", "10 ms")  # the number must be its own cell
    assert _contains("| LOT0123 |     5000 |       18 |      99.64 | BIN1_PASS |", "99.64%")  # unit in the header
    assert _contains("If `string` is empty an empty [array](language.types.array.html) is now returned", "an empty array")
    assert _contains("[**`FILTER_UNSAFE_RAW`**](x.html) and FILTER\\_FLAG", "FILTER_FLAG")
    assert _contains("|  1001000 | Ground |", "0x48") and _contains("| GND | 1001000b |", "48h")
    assert _contains("address 0x48", "1001000") and not _contains("|  1001001 | V+ |", "0x48")
    assert _contains("100b : 128SPS (default)", "128 SPS") and _contains("100b : 128SPS (default)", "128")
    from grader import normalize_val as nv
    assert nv("an empty array") == nv("the empty array") == nv("empty array")
    assert _contains("from \u2212 40 \u00b0C to 125", "-40") and not _contains("from \u2212 40 \u00b0C to 125", "40")
    assert _contains("temperature \u2212 85\u00b0C", "-85") and not _contains("temperature \u2212 85\u00b0C", "85")
    for line, bare in [("clock 48MHz", "4"), ("Supply: 12.5 V", "12"), ("part 12independent", "12"),
                       ("min -40°C", "40"), ("min \u221240 \u00b0C", "40"), ("(-40 C)", "40"),
                       ("|\u221285\u00b0C|", "85"), ("-20", "20"), ("\u2212 85\u00b0C", "85"),
                       ("| \u2212 85 \u00b0C |", "85")]:
        assert not _contains(line, bare), (line, bare)
    q2 = {"facts": [{"id": "u", "expected": ["12v"]}]}
    ans = "```json\n" + json.dumps({"facts": {"u": "12 V"}, "citations": {"u": "docs/acme/x/v1.0/b.md:1"}}) + "\n```"
    assert grade_structured(ans, q2, md_root=tmp_path / "md")["details"]["u"].startswith("OK_UNCITED")
    assert grade({"r": "4.7k"}, {"r": "docs/acme/x/v1.0/a.md:3"})["r"].startswith("OK_UNCITED")  # wrong lines
    assert grade({"r": "4.7k or 10k"}, {})["r"].startswith("MISS")  # hedged answers are wrong
    assert grade({"r": "10 k"}, {})["r"] == "FORBIDDEN(10 k)"
    from grader import verify_citation
    assert not verify_citation(tmp_path / "md", "/:1", "4.7k")  # no path at all
    (md / "xa_assets").mkdir()
    (md / "xa_assets/fig_001.png").write_bytes(b"png")  # "xa_assets/fig_001.png" is not "a_assets/fig_001.png"
    assert not verify_citation(tmp_path / "md", "docs/acme/x/v1.0/xa_assets/fig_001.png", "5mm", True, "",
                               ("a_assets/fig_001.png",))
    assert verify_citation(tmp_path / "md", png, "5mm", True, "", ("a_assets/fig_001.png",))
    assert verify_citation(tmp_path / "md", "docs/acme/x/v1.0/a.md:L2", "4.7k")  # GitHub-style lines
    (md / "my notes.md").write_text("Pull-up: 4.7 kOhm\n", encoding="utf-8")
    assert verify_citation(tmp_path / "md", "docs/acme/x/v1.0/my notes.md:1", "4.7k")  # a space in the name
    assert not verify_citation(tmp_path / "md", "docs/acme/x/v1.0/my notes.md:2", "4.7k")
    (md / "notes.md").write_text("other: 10k\n", encoding="utf-8")  # the tail of "my notes.md" is another file
    assert not verify_citation(tmp_path / "md", "docs/acme/x/v1.0/my notes.md:1", "10k")
    for cite in ["`docs/acme/x/v1.0/my notes.md:1`", "[docs/acme/x/v1.0/my notes.md:1]",
                 "docs/acme/x/v1.0/my notes.md:1; docs/acme/x/v1.0/a.md:1", "see docs/acme/x/v1.0/my notes.md:1"]:
        assert not verify_citation(tmp_path / "md", cite, "10k"), cite  # never the tail file notes.md
    assert verify_citation(tmp_path / "md", "see docs/acme/x/v1.0/my notes.md:1 and a.md", "4.7k")
    import zstandard
    (md / "big plan.md.zst").write_bytes(zstandard.compress(b"Pull-up: 4.7 kOhm\n"))
    (md / "plan.md.zst").write_bytes(zstandard.compress(b"other: 10k\n"))
    assert verify_citation(tmp_path / "md", "`docs/acme/x/v1.0/big plan.md:1`", "4.7k")  # compressed, cited plain
    assert not verify_citation(tmp_path / "md", "`docs/acme/x/v1.0/big plan.md:1`", "10k")
    assert not verify_citation(tmp_path / "md", "docs/acme/x/v1.0/a.md:L3", "4.7k")  # ... are the lines cited
    (md / "d.md").write_text("There are 12 independent channels.\n![fig_002 (p.3)](<d_assets/fig_002.png>)\n"
                             "> [text in figure, from the PDF: 4X 0.25 · 0.21 · 0.4 TYP]\nnote 0.21 elsewhere\n",
                             encoding="utf-8")
    qd = {"facts": [{"id": "n", "expected": ["12"]},
                    {"id": "d", "expected": ["0.21mm"], "visual": True, "figures": ["d_assets/fig_002.png"]}]}
    ans = "```json\n" + json.dumps({"facts": {"n": "12 channels", "d": "0.21 mm"},
                                    "citations": {"n": "docs/acme/x/v1.0/d.md:1", "d": "docs/acme/x/v1.0/d.md:3"}}) + "\n```"
    assert grade_structured(ans, qd, md_root=tmp_path / "md")["details"] == {"n": "OK_CITED_TEXT", "d": "OK_CITED_FIGURE"}
    ans = ans.replace("d.md:3", "d.md:4")  # the bare number outside the drawing's text block doesn't count
    assert grade_structured(ans, qd, md_root=tmp_path / "md")["details"]["d"].startswith("OK_UNCITED")
    q3 = {"facts": [{"id": "n", "expected": ["12"]}]}
    ans = "```json\n" + json.dumps({"facts": {"n": "12 channels"}, "citations": {}}) + "\n```"
    assert grade_structured(ans, q3, md_root=tmp_path / "md")["details"]["n"].startswith("OK_UNCITED")  # right
    ans = ans.replace("12 channels", "12 volts")
    assert grade_structured(ans, q3, md_root=tmp_path / "md")["details"]["n"].startswith("MISS")
    (md / "f.md").write_text("Capturing a sample takes 96 clock cycles.\nmerge two 4-entry FIFOs\n", encoding="utf-8")
    qf = {"facts": [{"id": "c", "expected": ["96", "96cycles"]}, {"id": "e", "expected": ["4", "4words"]}]}
    ans = "```json\n" + json.dumps({"facts": {"c": "96 cycles", "e": "4 entries"},  # cited by the number
                                    "citations": {"c": "docs/acme/x/v1.0/f.md:1", "e": "docs/acme/x/v1.0/f.md:2"}}) + "\n```"
    assert grade_structured(ans, qf, md_root=tmp_path / "md")["details"] == {"c": "OK_CITED_TEXT", "e": "OK_CITED_TEXT"}
    assert grade_structured(ans.replace("96 cycles", "96 clock cycles"), qf, md_root=tmp_path / "md")["details"]["c"] == "OK_CITED_TEXT"
    qj = {"facts": [{"id": "agree", "expected": ["no"], "judgement": True}]}
    for said in ["No (500 SPS is not a setting)", "No, it differs", "no."]:
        ans = "```json\n" + json.dumps({"facts": {"agree": said}, "citations": {}}) + "\n```"
        assert grade_structured(ans, qj, md_root=tmp_path / "md")["details"] == {"agree": "OK_JUDGED"}, said
    ans = "```json\n" + json.dumps({"facts": {"c": "96 cycles (2 us)", "e": "4 or 8"},
                                    "citations": {"c": "docs/acme/x/v1.0/f.md:1", "e": "docs/acme/x/v1.0/f.md:2"}}) + "\n```"
    d = grade_structured(ans, qf, md_root=tmp_path / "md")["details"]
    assert d["c"] == "OK_CITED_TEXT" and d["e"].startswith("MISS")  # a bracketed note is fine, a hedge is not
    ans = "```json\n" + json.dumps({"facts": {"agree": "No"}, "citations": {}}) + "\n```"
    assert grade_structured(ans, qj, md_root=tmp_path / "md")["details"] == {"agree": "OK_JUDGED"}
    assert grade_structured(ans.replace('"No"', '"yes"'), qj, md_root=tmp_path / "md")["details"]["agree"].startswith("MISS")


def test_grader_originals(tmp_path: Path) -> None:
    """The originals arm: PDFs cited by page, HTML by line without tags, Office files by their converted text."""
    from grader import CITE_PART_RX, _pdf_pages, grade_structured

    assert [CITE_PART_RX.findall(_pdf_pages(c)) for c in ("a/x.pdf p.24", "a/x.pdf#page=24", "a/x.pdf, page 24",
                                                         "a/x.pdf (pp. 23-25)", "a/x.pdf:24")] == \
        [["a/x.pdf:24"], ["a/x.pdf:24"], ["a/x.pdf:24"], ["a/x.pdf:23-25"], ["a/x.pdf:24"]]
    store, orig = tmp_path / "md", tmp_path / "orig"
    for root in (store, orig):
        (root / "docs/ti/x/vA").mkdir(parents=True)
    (store / "docs/ti/x/vA/x.md").write_text("intro\n![fig_052 (p.24)](<x_assets/fig_052.png>)\n", encoding="utf-8")
    (store / "docs/ti/x/vA/spec.md").write_text("| limit | 3.3 V |\n", encoding="utf-8")
    (orig / "docs/ti/x/vA/x.pdf").write_bytes(b"not a real pdf")  # page text is empty; the page number decides
    (orig / "docs/ti/x/vA/spec.docx").write_bytes(b"zip")
    (orig / "docs/ti/x/vA/page.html").write_text("<p>\n<td>Max</td><td>1.8&nbsp;V</td>\n</p>\n", encoding="utf-8")
    q = {"facts": [{"id": "pitch", "expected": ["0.4mm"], "visual": True, "figures": ["x_assets/fig_052.png"]},
                   {"id": "lim", "expected": ["3.3v"]}, {"id": "max", "expected": ["1.8v"]}]}

    def grade(cites: dict) -> dict:
        ans = "```json\n" + json.dumps({"facts": {"pitch": "0.4 mm", "lim": "3.3 V", "max": "1.8 V"},
                                        "citations": cites}) + "\n```"
        return grade_structured(ans, q, md_root=orig, md_store=store)["details"]

    d = grade({"pitch": "docs/ti/x/vA/x.pdf p.24", "lim": "docs/ti/x/vA/spec.docx", "max": "docs/ti/x/vA/page.html:2"})
    assert d == {"pitch": "OK_CITED_FIGURE", "lim": "OK_CITED_TEXT", "max": "OK_CITED_TEXT"}
    d = grade({"pitch": "docs/ti/x/vA/x.pdf:23", "lim": "docs/ti/x/vA/x.pdf", "max": "docs/ti/x/vA/page.html:1"})
    assert all(v.startswith("OK_UNCITED") for v in d.values()), d  # wrong page, wrong file, wrong line
    assert grade({"pitch": "docs/ti/x/vA/x.pdf (pages 23-25)"})["pitch"] == "OK_CITED_FIGURE"


@pytest.mark.parametrize("step", ["original", "backup", "figures", "markdown", "manifest", "supersede", "archive"])
def test_replay_interrupted_replacement(tmp_path, monkeypatch, step):
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True, compress=False)
    def put(data):
        def convert(stage, name):
            (stage / "x_assets").mkdir()
            (stage / "x_assets/fig_001.png").write_bytes(data)
            return data.decode(), "test"
        return store.ingest_file(md, raw, "x.pdf", data, opts, convert)
    old = put(b"old")
    opts.version = "2"
    put(b"second")
    opts.version = "1"
    folder = (md / old["path"]).parent
    replace = os.replace
    def fail(src, dst):
        dst = Path(dst)
        if {"original": raw in dst.parents, "backup": dst.name == ".old-assets",
            "figures": dst.name == "x_assets", "markdown": dst.name == "x.md",
            "manifest": dst == folder / "manifest.tsv",
            "supersede": dst == folder.parent / "v2/manifest.tsv",
            "archive": tmp_path / "archive" in dst.parents}[step]:
            raise OSError(step)
        replace(src, dst)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError, match=step):
            put(b"new")
    result = put(b"new")
    assert (folder / "x.md").read_bytes() == (folder / "x_assets/fig_001.png").read_bytes() == b"new"
    assert (tmp_path / old["raw_path"].replace("raw/", "archive/")).read_bytes() == b"old"
    assert [m.version for m in store.load_all_manifests(md).values() if m.is_latest] == ["v1"]
    original = tmp_path / result["raw_path"]
    original.chmod(0o600)
    original.write_bytes(b"n")
    put(b"new")
    assert original.read_bytes() == b"new"
    assert not (md / ".pending.json").exists()


def test_figure_namespace_and_manifest_errors(tmp_path, monkeypatch):
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1")
    def put(name):
        return store.ingest_file(md, raw, name, b"text", opts, lambda *_: ("text", "test"))
    with pytest.raises(ValueError, match="Reserved"):
        put("x_assets/notes.md")
    doc = put("x.pdf")
    with pytest.raises(ValueError, match="Reserved"):
        put("x_assets/notes.md")
    folder = (md / doc["path"]).parent
    legacy = folder / "y_assets/notes.md"
    legacy.parent.mkdir()
    legacy.write_bytes(b"keep")
    with pytest.raises(ValueError, match="collision"):
        put("y.pdf")
    assert legacy.read_bytes() == b"keep"
    manifest = folder / "manifest.tsv"
    before = manifest.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*args, **kw):
            raise PermissionError("transient")
        patch.setattr(Path, "read_bytes", fail)
        with pytest.raises(PermissionError):
            put("z.md")
    assert manifest.read_bytes() == before
    manifest.write_bytes(before + b"broken\n")
    with pytest.raises(ValueError, match="manifest"):
        put("z.md")
    assert manifest.read_bytes() == before + b"broken\n"


@pytest.mark.parametrize("lock", [".ingest.lock", ".docrag-index.lock"])
def test_lock_owner_exit(tmp_path, env, lock):
    path = tmp_path / lock
    with store.Lock(path):
        with pytest.raises(ValueError, match="host=.*pid=.*time="):
            store.Lock(path, 0)
    subprocess.run([sys.executable, "-c", "from docrag_ingest.store import *; "
                    f"lock = Lock(Path({str(path)!r})); os._exit(0)"], env=env, check=True)
    with store.Lock(path, 0):
        pass
    path.unlink()
    path.mkdir()
    with pytest.raises(ValueError, match="all hosts"):
        store.Lock(path)


def test_onedrive_duplicate_and_reversion(tmp_path):
    sync = tmp_path / "sync"
    for d in ("a", "b"):
        (sync / d).mkdir(parents=True)
        (sync / d / "x.md").write_bytes(b"A")
        os.utime(sync / d / "x.md", (1000, 1000))
    opts = dict(md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs", vendor="v", tool="t")
    assert len(sharepoint.sync_onedrive_folder(sync, **opts)["ingested"]) == 2
    for timestamp, data in [(2000, b"B"), (1000, b"A")]:
        (sync / "a/x.md").write_bytes(data)
        os.utime(sync / "a/x.md", (timestamp, timestamp))
        result = sharepoint.sync_onedrive_folder(sync, **opts)
        assert len(result["ingested"]) == result["unchanged"] == 1
    rows = store.load_all_manifests(opts["md_root"])
    assert len(rows) == 4 and sum(m.is_latest for m in rows.values()) == 2


def test_graph_pages_conflicts_and_concurrent_checkpoints(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    class Pages(FakeGraph):
        def json(self, url, token):
            if url.endswith("/versions"):
                return {"value": [{"id": "2.0"}], "@odata.nextLink": "next"}
            if url == "next":
                return {"value": [{"id": "1.0"}]}
            return super().json(url, token)
    graph = Pages()
    with monkeypatch.context() as patch:
        def conflict(*args, **kwargs):
            raise store.ExistsError("conflict")
        patch.setattr(sharepoint, "ingest_path", conflict)
        assert len(pull(tmp_path, patch, graph)["conflicts"]) == 4
    state = tmp_path / "md/.sharepoint_delta.json"
    assert not state.exists()
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download", graph.download)
    def run(tool):
        return sharepoint.pull_from_sharepoint("https://sp/Specs", token="t", md_root=tmp_path / "md",
            raw_root=tmp_path / "raw", category="docs", vendor="a", tool=tool)
    with ThreadPoolExecutor(2) as pool:
        assert [len(r["ingested"]) for r in pool.map(run, ["a", "b"])] == [4, 4]
    assert len(json.loads(state.read_bytes())) == 2


@pytest.mark.parametrize("mode", ["onedrive", "sharepoint"])
def test_sync_conversion_flags(tmp_path, monkeypatch, mode):
    from docrag_ingest import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
    monkeypatch.setitem(sys.modules, "openai", object())
    (tmp_path / "input").mkdir()
    (tmp_path / "input/a.md").write_bytes(b"x")
    graph = FakeGraph()
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download", graph.download)
    monkeypatch.setattr(sharepoint, "device_code_login", lambda *_: "token")
    calls = []
    def record(*args, **kw):
        calls.append(kw)
        return {"status": "ingested"}
    monkeypatch.setattr(sharepoint, "ingest_path", record)
    args = [mode, "input", "--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "a", "--tool", "b", "--ocr", "--caption-url", "test"]
    args += ["--debounce-minutes", "0"] if mode == "onedrive" else ["--client-id", "a", "--tenant-id", "b"]
    assert cli.main(args) == 1
    assert cli.main(args + ["--caption-model", "model"]) == 0
    assert calls and all(c["ocr"] and c["caption_url"] == "test" and c["caption_model"] == "model" for c in calls)


def test_generated_pdf(tmp_path, monkeypatch):
    """Exercise real PDF parsing offline with Docling's model-free PDF pipeline."""
    from docling.datamodel.base_models import InputFormat
    from docling.document_converter import DocumentConverter, NativePdfFormatOption
    from docrag_ingest import ingest as pipeline

    stream = b"BT /F1 14 Tf 30 200 Td (Pin 12) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    start = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % n for n in offsets)
    pdf += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start
    src = tmp_path / "pins.pdf"
    src.write_bytes(pdf)
    converter = DocumentConverter(format_options={InputFormat.PDF: NativePdfFormatOption()})
    monkeypatch.setattr(pipeline, "_converter", lambda _: converter)
    text, version = pipeline.convert_document(src, tmp_path, "pins.md")
    assert version and "<!-- page: 1 -->" in text and "Pin 12" in text


def test_partial_conversion_is_retryable(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from docrag_ingest import ingest

    md, raw = tmp_path / "md", tmp_path / "raw"
    src = tmp_path / "paper.pdf"
    src.write_bytes(b"pdf")
    opts = store.IngestOpts("docs", "a", "b", "1")
    result = NS(status="partial_success", errors=[NS(page_no=2), NS(page_no=4)],
                document=NS(pages={}, pictures=[], iterate_items=lambda **kw: [],
                            export_to_markdown=lambda **kw: "page"))
    monkeypatch.setattr(ingest, "_converter", lambda _: NS(convert=lambda _: result))
    with pytest.raises(ValueError, match="Failed pages: 2, 4"):
        ingest.ingest_path(md, raw, src.name, src, opts)
    assert not store.load_all_manifests(md) and not raw.exists()
    result.status = "success"
    assert ingest.ingest_path(md, raw, src.name, src, opts)["status"] == "ingested"


def test_streaming_and_staging_outside_lock(tmp_path, monkeypatch):
    from docrag_ingest import ingest

    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "a", "b", "1", replace=True)
    src = tmp_path / "a.md"
    read = Path.read_bytes
    def guarded(path):
        assert path.name != src.name
        return read(path)
    digest = store.file_hash
    def check(path):
        if (raw in path.parents or tmp_path / "archive" in path.parents) and path.name.startswith(".stage-"):
            with store.Lock(md / ".ingest.lock", wait_s=0):
                verified.append(path)
        return digest(path)
    verified = []
    monkeypatch.setattr(Path, "read_bytes", guarded)
    monkeypatch.setattr(store, "file_hash", check)
    for data in (b"# Heading\r\ninvalid\xff\n" * 1000, b"x" * 65536 + b"# inline\n# Real heading\n"):
        src.write_bytes(data)
        row = ingest.ingest_path(md, raw, src.name, src, opts)
        assert store.read_text_maybe_zst(md / row["path"]) == data.decode(errors="replace")
    assert len(verified) == 3
    assert store.load_all_manifests(md)[row["path"]].headings == "Real heading"


def test_index_batch_and_race(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import cli, search

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
    md, raw = tmp_path / "md", tmp_path / "raw"
    src = tmp_path / "input"
    src.mkdir()
    for n in range(5):
        (src / f"{n}.md").write_text(f"item {n}")
    calls = []
    embed = search.Embedder.embed
    def record(self, texts):
        calls.append(len(texts))
        if len(calls) == 1:
            store.ingest_file(md, raw, "concurrent.md", b"late", store.IngestOpts("docs", "a", "b", "1"))
        return embed(self, texts)
    monkeypatch.setattr(search.Embedder, "embed", record)
    args = ["add", "input", "--md", "md", "--raw", "raw", "--archive", "archive", "--index", "--vendor", "a", "--tool", "b", "--version", "1"]
    assert cli.run(args) == 0
    rows = json.loads(capsys.readouterr().out)["results"]
    assert len(rows) == 5 and all(r["status"] == "ingested" for r in rows)
    assert any("docrag-ingest index" in r.get("warning", "") for r in rows)
    assert calls == [5]
    assert cli.run(args) == 0
    assert calls == [5, 6]
    assert search.index_store(md) == ([], 1)


def test_office_html_csv_tar_zst(tmp_path, env):
    import tarfile
    import openpyxl
    import pptx
    import zstandard

    slides = pptx.Presentation()
    slides.slides.add_slide(slides.slide_layouts[0]).shapes.title.text = "SlideMarker"
    slides.save(tmp_path / "deck.pptx")
    book = openpyxl.Workbook()
    book.active.append(["Name", "Value"])
    book.active.append(["CellMarker", 12])
    book.save(tmp_path / "sheet.xlsx")
    (tmp_path / "page.html").write_text("<html><body><h1>HtmlMarker</h1></body></html>")
    (tmp_path / "table.csv").write_bytes(b"CsvMarker,12\n")
    archive = tmp_path / "inputs.tar.zst"
    with archive.open("wb") as f, zstandard.ZstdCompressor().stream_writer(f) as stream, \
            tarfile.open(fileobj=stream, mode="w|") as tar:
        for name in ("deck.pptx", "sheet.xlsx", "page.html", "table.csv"):
            tar.add(tmp_path / name, "sub/" + name)
    r = add(tmp_path / "store", [archive], tmp_path, env)
    assert r.returncode == 0, r.stderr
    folder = tmp_path / "store/md/docs/acme/widget/v1.0/sub"
    for name, marker in zip(("deck.md", "sheet.md", "page.md", "table.csv"), ("Slide", "Cell", "Html", "Csv")):
        assert marker + "Marker" in store.read_text_maybe_zst(folder / (name + ".zst"))


def test_sync_batches_and_index_warning(tmp_path, env, monkeypatch):
    from docrag_ingest import search

    graph = FakeGraph()
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download", graph.download)
    calls = []
    def fail(self, texts):
        calls.append((self, len(texts)))
        raise OSError("index unavailable")
    monkeypatch.setattr(search.Embedder, "embed", fail)
    opts = dict(md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs",
                vendor="a", tool="b", index=True)
    result = sharepoint.pull_from_sharepoint("https://sp/Specs", token="t", **opts)
    assert len(result["ingested"]) == 4 and len(result["warnings"]) == 2
    assert [n for _, n in calls] == [2, 2] and calls[0][0] is calls[1][0]
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "manual_v3.0.md").write_bytes(b"hello")
    for status in ("ingested", "unchanged"):
        result = sharepoint.sync_onedrive_folder(sync, debounce_minutes=0, **opts)
        assert result[status] and "docrag-ingest index" in result["warnings"][0]


def test_private_sharepoint_refresh(tmp_path, monkeypatch, capsys):
    import io
    import urllib.error
    import urllib.parse

    state = tmp_path / "md"
    grants = []

    def request(req, timeout):
        form = urllib.parse.parse_qs(req.data.decode())
        if req.full_url.endswith("/devicecode"):
            assert not grants
            return io.BytesIO(b'{"device_code":"device","message":"sign in","interval":0}')
        grants.append(form["grant_type"][0])
        if len(grants) == 1:
            return io.BytesIO(b'{"refresh_token":"private1","access_token":"secret1"}')
        if len(grants) == 2:
            assert form["refresh_token"] == ["private1"]
            return io.BytesIO(b'{"refresh_token":"private2","access_token":"secret2"}')
        raise urllib.error.HTTPError(req.full_url, 400, "", {}, io.BytesIO(
            b'{"error":"invalid_grant","error_description":"private2"}'))

    monkeypatch.setattr(sharepoint.urllib.request, "urlopen", request)
    for i in (1, 2):
        assert sharepoint.device_code_login("tenant", "client", state) == f"secret{i}"
        cache, = state.glob(".sharepoint_tokens-*")
        assert cache.read_text() == f"private{i}"
        if os.name != "nt":
            assert cache.stat().st_mode & 0o777 == 0o600
            cache.chmod(0o644)
    with pytest.raises(ValueError, match="sign in again") as exc:
        sharepoint.device_code_login("tenant", "client", state)
    assert grants[1:] == ["refresh_token", "refresh_token"]
    output = str(capsys.readouterr()) + str(exc.value)
    assert all(value not in output for value in ("private1", "private2", "secret1", "secret2"))


@pytest.mark.parametrize("backfill", [True, False])
def test_sharepoint_without_history(tmp_path, monkeypatch, backfill):
    def item(url, token):
        if url.endswith("/versions"):
            return {"value": []}
        return {"id": "id", "name": "doc.md", "parentReference": {"driveId": "drive"}}

    monkeypatch.setattr(sharepoint, "_graph_json", item)
    md = tmp_path / "md"
    for i, data in enumerate((b"a", b"a", b"b", b"a")):
        monkeypatch.setattr(sharepoint.time, "time", lambda: 1000 + i * 180)
        monkeypatch.setattr(sharepoint, "_graph_download", lambda url, token, dest: dest.write_bytes(data))
        out = sharepoint.pull_from_sharepoint("https://sp/doc", token="t", md_root=md,
            raw_root=tmp_path / "raw", category="docs", vendor="a", tool="b", backfill=backfill)
        assert out["already_ingested"] == int(i == 1)
        assert not out["conflicts"]
    rows = store.load_all_manifests(md)
    assert len(rows) == 3
    assert [r.raw_sha256 for r in rows.values() if r.is_latest] == [store.sha256_hex(b"a")]


@pytest.mark.parametrize("suffix", ["md", "txt", "csv"])
def test_non_utf8_warning(tmp_path, env, suffix):
    src = tmp_path / f"input.{suffix}"
    src.write_bytes(b"\x93quoted\x94")
    result = add(tmp_path, [src], tmp_path, env)
    row = json.loads(result.stdout)["results"][0]
    assert "UTF-8" in row["warning"]
    assert (tmp_path / row["raw_path"]).read_bytes() == src.read_bytes()
    assert "�quoted�" == store.read_text_maybe_zst(tmp_path / "md" / row["path"])


def test_missing_store_config_help(tmp_path, env):
    from conftest import ingest
    result = ingest(["index"], tmp_path, env)
    assert result.returncode == 1
    assert all(x in result.stderr for x in ("--md", "--config", "DOCRAG_CONFIG"))


@pytest.mark.parametrize("mode", ["onedrive", "sharepoint"])
def test_sync_reports_conversion_errors_and_continues(tmp_path, env, monkeypatch, capsys, mode):
    from docrag_ingest import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
    names = ["a.md", "bad.pdf", "z.md", "~$report.docx"]
    graph = FakeGraph()
    graph.files = {str(i): (name, "Shared Documents/Specs") for i, name in enumerate(names)}
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download", graph.download)
    monkeypatch.setattr(sharepoint, "device_code_login", lambda *_: "token")
    original = sharepoint.ingest_path
    def convert(md, raw, rel, *args, **kw):
        assert not rel.startswith("~$")
        if rel == "bad.pdf":
            raise ValueError("Cannot convert bad.pdf. Repair it and retry.")
        return original(md, raw, rel, *args, **kw)
    monkeypatch.setattr(sharepoint, "ingest_path", convert)
    folder = tmp_path / "sync"
    folder.mkdir()
    for name in names:
        (folder / name).write_text("source")
    flags = ["--debounce-minutes", "0"] if mode == "onedrive" else ["--tenant-id", "t", "--client-id", "c"]
    assert cli.main([mode, str(folder), "--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "a", "--tool", "b", *flags]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] and all("bad.pdf" in e for e in report["errors"])
    assert {Path(r["path"]).name for r in report["ingested"]} == {"a.md.zst", "z.md.zst"}
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()


def test_missing_onedrive_folder(tmp_path, env):
    from conftest import ingest
    r = ingest(["onedrive", "missing", "--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "a", "--tool", "b"], tmp_path, env)
    assert r.returncode == 1 and "Check the synced folder" in r.stderr


def test_stream_graph_download(tmp_path, monkeypatch):
    import io
    class Response(io.BytesIO):
        headers = {"Content-Length": "2097153"}
        def read(self, size=-1):
            assert 0 < size <= 1024 * 1024
            return super().read(size)
    dest = tmp_path / "document"
    data = b"a" * 2097153
    monkeypatch.setattr(sharepoint.urllib.request, "urlopen", lambda *a, **kw: Response(data))
    sharepoint._graph_download("https://example.invalid", "fake", dest)
    assert dest.read_bytes() == data
    data = b"short"
    with pytest.raises(OSError, match="Incomplete"):
        sharepoint._graph_download("https://example.invalid", "fake", dest)


def test_onedrive_repairs_same_version(tmp_path, env):
    folder = tmp_path / "sync"
    folder.mkdir()
    (folder / "same.md").write_bytes(b"source")
    kw = dict(md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs",
              vendor="v", tool="t", debounce_minutes=0)
    first = sharepoint.sync_onedrive_folder(folder, **kw)["ingested"][0]
    path = tmp_path / "md" / first["path"]
    path.write_bytes(b"broken")
    retry = sharepoint.sync_onedrive_folder(folder, **kw)
    assert retry["ingested"][0]["version"] == first["version"]
    assert store.read_text_maybe_zst(path) == "source"


def test_onedrive_restores_original(tmp_path, env):
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "a.md").write_bytes(b"source")
    opts = dict(md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs",
                vendor="v", tool="t", debounce_minutes=0)
    first = sharepoint.sync_onedrive_folder(sync, **opts)["ingested"][0]
    original = tmp_path / first["raw_path"]
    original.chmod(0o600)
    original.unlink()
    result = sharepoint.sync_onedrive_folder(sync, **opts)
    assert not result["unchanged"] and result["ingested"][0]["version"] == first["version"]
    assert original.read_bytes() == b"source" and not original.stat().st_mode & 0o222
    assert len(store.load_all_manifests(opts["md_root"])) == 1


def test_graph_versions_failure_continues_without_checkpoint(tmp_path, env, monkeypatch):
    class FailedHistory(FakeGraph):
        def json(self, url, token):
            if url.endswith("i1/versions"):
                raise OSError("Graph unavailable")
            return super().json(url, token)
    report = pull(tmp_path, monkeypatch, FailedHistory())
    assert len(report["errors"]) == 1 and "a.md" in report["errors"][0]
    assert len(report["ingested"]) == 2 and all("sub/b.md" in row["path"] for row in report["ingested"])
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()


def test_zip_skips_links(tmp_path, env):
    import stat
    import zipfile
    archive = tmp_path / "docs.zip"
    link = zipfile.ZipInfo("shortcut.md")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(link, "target.md")
        z.writestr("target.md", "source")
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 0 and len(json.loads(result.stdout)["results"]) == 1
    row, = json.loads(result.stdout)["results"]
    assert row["path"].endswith("target.md.zst")
    assert row["warnings"] == ["Skipped symbolic link shortcut.md in docs.zip."]


def test_batch_and_document_warnings_are_both_kept(tmp_path, env):
    """A skipped link in the archive and a missing image in its Markdown are both reported (council 16)."""
    import stat
    import zipfile
    archive = tmp_path / "docs.zip"
    link = zipfile.ZipInfo("shortcut.md")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(link, "target.md")
        z.writestr("target.md", "![gone](gone.png)\n")
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 0
    row, = json.loads(result.stdout)["results"]
    assert row["warnings"][0] == "Skipped symbolic link shortcut.md in docs.zip."
    assert any("Missing image" in w and "gone.png" in w for w in row["warnings"][1:])


def test_input_without_supported_files_says_so(tmp_path, env):
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "notes.xyz").write_text("x")
    result = add(tmp_path, [folder], tmp_path, env)
    assert result.returncode == 0
    row, = json.loads(result.stdout)["results"]
    assert row["status"] == "skipped" and "Found no supported files to add" in row["warnings"][0]


def test_missing_index_path_precedes_ownership(tmp_path, env):
    from conftest import ingest
    store.ingest_file(tmp_path / "md", tmp_path / "raw", "a.md", b"x", store.IngestOpts("docs", "v", "t", "1"))
    result = ingest(["index", "--md", "missing", "--raw", "raw", "--archive", "archive"], tmp_path, env)
    assert result.returncode and "Store not found at missing" in result.stderr


def test_writer_permission_hint(tmp_path, env, monkeypatch, capsys):
    from docrag_ingest import cli
    from conftest import write_cfg

    write_cfg(tmp_path, md=tmp_path / "md")
    source = tmp_path / "a.md"
    source.write_bytes(b"test")

    def denied(path):
        raise PermissionError(13, "Permission denied", str(path))
    monkeypatch.setattr(store, "Lock", denied)
    assert cli.main(["--config", str(tmp_path / "docrag.toml"), "add", str(source),
                     "--vendor", "v", "--tool", "t", "--version", "1"]) == 1
    error = capsys.readouterr().err
    assert "Writers need write access to md/, raw/ and archive/" in error and ".ingest.lock" in error


@pytest.mark.parametrize("contents", [b"{}", b"[]", b"{", b'{"row":null}'])
def test_invalid_pending_journal(tmp_path, env, contents):
    from conftest import ingest, write_cfg

    md = tmp_path / "md"
    md.mkdir()
    store.check_format(md)
    pending = md / ".pending.json"
    pending.write_bytes(contents)
    result = ingest(["clean-stages"], write_cfg(tmp_path, md=md), env)
    assert result.returncode == 1 and "Invalid md/.pending.json" in result.stderr
    assert "Traceback" not in result.stderr and pending.read_bytes() == contents


def test_index_with_explicit_raw(tmp_path, env):
    from conftest import ingest

    source = tmp_path / "a.md"
    source.write_bytes(b"custom")
    paths = ["--md", "markdown", "--raw", "elsewhere/originals", "--archive", "backups"]
    assert ingest(["add", str(source), "--vendor", "v", "--tool", "t", "--version", "1", *paths],
                  tmp_path, env).returncode == 0
    result = ingest(["index", *paths], tmp_path, env)
    assert result.returncode == 0 and json.loads(result.stdout)["indexed"] == ["docs/v/t/v1"]


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM delivery on POSIX")
def test_writer_unwinds_on_sigterm(tmp_path, env):
    import zipfile

    with zipfile.ZipFile(tmp_path / "upload.zip", "w") as archive:
        archive.writestr("slow.pdf", b"input")
    writer = """import os, signal
from pathlib import Path
from docrag_ingest import cli, ingest
def convert(src, stage, *args, **kwargs):
    registration = Path(os.environ["DOCRAG_WRITER_TMP"]) / "stage"
    assert registration.read_text().endswith(stage.name)
    assert src.is_file()
    os.kill(os.getpid(), signal.SIGTERM)
ingest.convert_document = convert
raise SystemExit(cli.main())
"""
    job = Path(env["TMPDIR"])
    result = subprocess.run([sys.executable, "-c", writer, "add", "upload.zip", "--md", "md", "--raw", "raw", "--archive", "archive",
                             "--vendor", "v", "--tool", "t", "--version", "1"],
                            env=dict(env, DOCRAG_WRITER_TMP=str(job)), cwd=tmp_path, capture_output=True)
    assert result.returncode == 1 and b"Add interrupted. Published 0 of 1" in result.stderr and b"skips" in result.stderr
    assert json.loads(result.stdout) == {"results": []}
    assert not (job / "stage").exists() and not list(job.glob("docrag-*"))
    assert not list(tmp_path.rglob(".ingest-stage.*"))


def test_graceful_shutdown_finishes_journaled_publication(tmp_path, env, monkeypatch):
    md, raw = tmp_path / "md", tmp_path / "raw"
    opts = store.IngestOpts("docs", "v", "t", "1")
    write = store.atomic_write

    def stop_after_journal(path, *args):
        write(path, *args)
        if path.name == ".pending.json":
            raise SystemExit(1)

    monkeypatch.setattr(store, "atomic_write", stop_after_journal)
    with pytest.raises(SystemExit):
        store.ingest_file(md, raw, "item.md", b"published", opts)
    assert not (md / ".pending.json").exists()
    assert not list(md.rglob(".ingest-stage.*"))
    row, = store.load_all_manifests(md).values()
    assert store.read_text_maybe_zst(md / row.md_path, row) == "published"
    assert (tmp_path / row.raw_path).read_bytes() == b"published"


def test_graph_pathless_delta_keeps_distinct_histories_and_checkpoint(tmp_path, env, monkeypatch):
    class Delta(FakeGraph):
        checkpoint = "first"
        items = {"i1": "p1", "i2": "p2"}

        def json(self, url, token):
            if "/shares/" in url:
                return super().json(url, token)
            if "/delta" in url:
                return {"value": [{"id": i, "name": "manual.md", "file": {}, "parentReference": {"id": p}}
                                  for i, p in self.items.items()],
                        "@odata.deltaLink": "https://graph/delta?token=" + self.checkpoint}
            parent = url.split("/")[-1]
            if parent == "unknown":
                return {"id": parent, "name": "missing"}
            assert parent in ("p1", "p2")
            return {"id": parent, "name": parent, "parentReference": {"path": "/drives/d/root:/Shared%20Documents/Specs"}}

    graph = Delta()
    md = tmp_path / "md"
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download",
                        lambda url, token, dest: dest.write_text(url.split("/")[-2]))

    def sync():
        return sharepoint.pull_from_sharepoint("https://sp/Specs", token="t", md_root=md,
            raw_root=tmp_path / "raw", category="docs", vendor="acme", tool="board", backfill=False)

    result = sync()
    assert not result["errors"] and len(result["ingested"]) == 2
    rows = store.load_all_manifests(md)
    assert {store.source_name(m) for m in rows.values() if m.is_latest} == {"p1/manual.md", "p2/manual.md"}
    state = md / ".sharepoint_delta.json"
    old = state.read_bytes()
    graph.checkpoint = "second"
    for graph.items in [{"i3": "unknown"}, {"i3": "p1"}, {"i3": "p2", "i4": "p2"}]:
        result = sync()
        assert "checkpoint" in result["errors"][0] and not result["ingested"]
        assert state.read_bytes() == old and store.load_all_manifests(md) == rows


@pytest.mark.parametrize("backfill", [False, True])
def test_graph_rename_move_and_ambiguous_destination(tmp_path, env, monkeypatch, backfill):
    class Renames(FakeGraph):
        revision = 1

        def json(self, url, token):
            if url.endswith("/versions"):
                return {"value": [{"id": str(i)} for i in range(self.revision, 0, -1)]}
            page = super().json(url, token)
            if "@odata.deltaLink" in page:
                page["@odata.deltaLink"] += str(self.revision)
            return page

        def download(self, url, token, dest):
            version = url.split("/")[-2] if "/versions/" in url else self.revision
            dest.write_text(f"revision {version}")

    graph = Renames()
    md = tmp_path / "md"
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download", graph.download)

    def sync():
        return sharepoint.pull_from_sharepoint("https://sp/Specs", token="fake", md_root=md,
            raw_root=tmp_path / "raw", category="docs", vendor="acme", tool="board", backfill=backfill)

    parent = "Shared Documents/Specs"
    for i, (name, folder) in enumerate([("Manual.md", parent), ("manual.md", parent),
                                        ("guide.md", parent + "/sub")], 1):
        graph.revision = i
        graph.files = {"i1": (name, folder)}
        result = sync()
        assert not result["errors"] and not result["conflicts"] and len(result["ingested"]) == 1
        assert not sync()["ingested"]
        rows = store.load_all_manifests(md)
        assert len(rows) == i
        latest, = [row for row in rows.values() if row.is_latest]
        assert store.source_name(latest) == ("sub/" if i == 3 else "") + name
        assert store.read_text_maybe_zst(md / latest.md_path, latest) == f"revision {i}"
        assert len({store.doc_key(row) for row in rows.values()}) == 1

    checkpoint = md / ".sharepoint_delta.json"
    saved = checkpoint.read_bytes()
    graph.revision += 1
    graph.files = {"i2": ("Manual.md", parent)}
    assert "checkpoint" in sync()["errors"][0]
    assert checkpoint.read_bytes() == saved and store.load_all_manifests(md) == rows

    identities = md / ".sharepoint_items.json"
    owners = json.loads(identities.read_bytes())
    owners["docs\tacme\tboard\tother.md"] = ["d", "i1"]
    store.atomic_write(identities, json.dumps(owners).encode())
    graph.files = {"i1": ("another.md", parent)}
    assert "checkpoint" in sync()["errors"][0]
    assert checkpoint.read_bytes() == saved and store.load_all_manifests(md) == rows


def test_onedrive_case_rename_keeps_history(tmp_path, env):
    from conftest import docrag, write_cfg

    sync, md = tmp_path / "sync", tmp_path / "md"
    sync.mkdir()
    opts = dict(md_root=md, raw_root=tmp_path / "raw", category="docs", vendor="a", tool="b",
                debounce_minutes=0)
    original = sync / "Manual.md"
    original.write_bytes(b"needle old")
    os.utime(original, (1000000000, 1000000000))
    assert len(sharepoint.sync_onedrive_folder(sync, **opts)["ingested"]) == 1
    renamed = original.rename(sync / "manual.md")
    renamed.write_bytes(b"needle new")
    os.utime(renamed, (1000000120, 1000000120))
    result = sharepoint.sync_onedrive_folder(sync, **opts)
    assert result["ingested"][0]["path"].endswith("/Manual.md.zst")
    assert sharepoint.sync_onedrive_folder(sync, **opts)["unchanged"] == 1
    rows = store.load_all_manifests(md).values()
    assert len(rows) == 2 and sum(m.is_latest for m in rows) == 1
    answer = docrag(["grep", "needle"], write_cfg(tmp_path, md=md), env)
    assert "needle new" in answer.stdout and "needle old" not in answer.stdout


@pytest.mark.parametrize("graph", [False, True])
def test_sync_manifest_rows_scale_linearly(tmp_path, env, monkeypatch, graph):
    parse = store.parse_manifest
    decoded = 0

    def count(text):
        nonlocal decoded
        rows = parse(text)
        decoded += len(rows)
        return rows

    monkeypatch.setattr(store, "parse_manifest", count)
    counts = []
    for n in (6, 12):
        root = tmp_path / str(n)
        sync = root / "sync"
        sync.mkdir(parents=True)
        fake = FakeGraph()
        fake.files = {str(i): (f"{i}.md", "Shared Documents/Specs") for i in range(n)}
        for name, _ in fake.files.values():
            (sync / name).write_bytes(b"body")
        decoded = 0
        for run in range(2):
            if graph:
                result = pull(root, monkeypatch, fake)
            else:
                result = sharepoint.sync_onedrive_folder(sync, md_root=root / "md", raw_root=root / "raw",
                    category="docs", vendor="v", tool="t", debounce_minutes=0)
            assert not result["errors"] and not result["conflicts"]
            assert len(result["ingested"]) == (0 if run else n * (2 if graph else 1))
        counts.append(decoded)
    assert 0 < counts[1] <= 2 * counts[0] <= 12 * 6


def test_graph_repeated_delta_stages_each_revision_once(tmp_path, env, monkeypatch):
    class Repeated(FakeGraph):
        def json(self, url, token):
            page = super().json(url, token)
            if "@odata.deltaLink" in page:
                page["value"] *= 2
            return page

    result = pull(tmp_path, monkeypatch, Repeated())
    assert len(result["ingested"]) == 4 and result["already_ingested"] == 0
    rows = store.load_all_manifests(tmp_path / "md")
    assert len(rows) == 4 and sum(m.is_latest for m in rows.values()) == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery")
@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGINT"])
def test_standalone_signal_publishes_completed_groups(tmp_path, env, signal_name):
    src = tmp_path / "src"
    src.mkdir()
    for i in range(3):
        (src / f"{i}.md").write_bytes(b"done")
    (src / "stop.pdf").write_bytes(b"slow")
    writer = """import os, signal
from pathlib import Path
from docrag_ingest import cli, ingest, store
store.PUBLICATION_SIZE = 2
def convert(*args, **kwargs):
    assert len(store.load_all_manifests(Path("md"))) == 2
    os.kill(os.getpid(), signal.%s)
ingest.convert_document = convert
raise SystemExit(cli.main())
""" % signal_name
    result = subprocess.run([sys.executable, "-c", writer, "add", "src", "--md", "md", "--raw", "raw", "--archive", "archive",
                             "--vendor", "v", "--tool", "t", "--version", "1"],
                            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1 and "Traceback" not in result.stderr
    assert len(json.loads(result.stdout)["results"]) == len(store.load_all_manifests(tmp_path / "md")) == 3
    assert "Add interrupted. Published 3 of 4" in result.stderr and "skips" in result.stderr
    for pattern in (".ingest-stage.*", ".stage-*", ".pending.json"):
        assert not list(tmp_path.rglob(pattern))
    (src / "stop.pdf").unlink()
    retry = add(tmp_path, [src], tmp_path, env, vendor="v", tool="t", version="1")
    assert [r["status"] for r in json.loads(retry.stdout)["results"]] == ["already_ingested"] * 3


@pytest.mark.skipif(os.name == "nt", reason="Backslashes separate directories on Windows")
def test_onedrive_colliding_normalized_paths(tmp_path, env):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub/file.md").write_bytes(b"first")
    (src / r"sub\file.md").write_bytes(b"second")
    (src / r"sub\other.md").write_bytes(b"third")
    result = sharepoint.sync_onedrive_folder(src, md_root=tmp_path / "md", raw_root=tmp_path / "raw",
        category="docs", vendor="v", tool="t", debounce_minutes=0)
    assert "sub/file.md" in result["errors"][0] and "Rename" in result["errors"][0]
    only, = result["ingested"]
    assert only["path"].endswith("/sub/other.md.zst")


@pytest.mark.parametrize("item", [("bad\udcff.md", "Shared Documents/Specs"), ("ok.md", "Shared Documents/Specs/%FF")])
def test_graph_refuses_non_utf8_name(tmp_path, env, monkeypatch, item):
    graph = FakeGraph()
    graph.files = {"i1": item}
    result = pull(tmp_path, monkeypatch, graph)
    assert not result["ingested"] and "UTF-8" in result["errors"][0]
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()


def test_onedrive_rejects_non_utf8_before_conversion(tmp_path, env):
    src = tmp_path / "sync"
    src.mkdir()
    bad = src / "bad\udcff.md"
    try:
        bad.write_bytes(b"body")
        if bad not in src.iterdir():
            pytest.skip("Filesystem normalizes the name")
    except (UnicodeError, OSError):
        pytest.skip("Filesystem refuses invalid names")
    result = sharepoint.sync_onedrive_folder(src, md_root=tmp_path / "md", raw_root=tmp_path / "raw",
        category="docs", vendor="v", tool="t", debounce_minutes=0)
    assert not result["ingested"] and "UTF-8" in result["errors"][0]
    assert not (tmp_path / "raw").exists()


def test_interrupted_lock_acquisition_allows_batch_publication(tmp_path, env, monkeypatch):
    path = tmp_path / "md/.ingest.lock"
    acquire = store.Lock._acquire

    def interrupt(lock, path, wait_s):
        acquire(lock, path, wait_s)
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(store.Lock, "_acquire", interrupt)
        with pytest.raises(SystemExit) as interrupted:
            store.Lock(path)
    # The interrupted operation's traceback is still live during batch cleanup.
    with store.Lock(path, wait_s=0):
        assert interrupted.value.code == 1


def test_graph_last_delta_item_wins_across_pages(tmp_path, monkeypatch):
    class Moves(FakeGraph):
        def json(self, url, token):
            if url == "page2":
                page = super().json("fake/delta", token)
                page["value"][0]["name"] = "new.md"
                page["value"][1] = {"id": "i2", "deleted": {}}
                return page
            page = super().json(url, token)
            if url.endswith("/delta"):
                del page["@odata.deltaLink"]
                page["@odata.nextLink"] = "page2"
            return page

    result = pull(tmp_path, monkeypatch, Moves())
    assert not result["errors"] and not result["conflicts"]
    assert [Path(r["path"]).name for r in result["ingested"]] == ["new.md", "new.md"]
    state = json.loads((tmp_path / "md/.sharepoint_delta.json").read_text())
    assert list(state.values()) == ["https://graph/delta?token=NEXT"]


@pytest.mark.parametrize("command", ["add", "onedrive"])
@pytest.mark.parametrize("root", ["md", "raw", "archive"])
def test_store_inside_input_refused(tmp_path, env, command, root):
    from conftest import ingest

    source = tmp_path / "input"
    source.mkdir()
    (source / "x.md").write_text("hello")
    md = (source if root == "md" else tmp_path) / "md"
    raw = (source if root == "raw" else tmp_path) / "raw"
    if root == "archive":
        source = tmp_path / "archive"
        source.mkdir()
    flags = ["--version", "1"] if command == "add" else ["--debounce-minutes", "0"]
    result = ingest([command, str(source), "--md", str(md), "--raw", str(raw), "--archive", "archive",
                     "--vendor", "v", "--tool", "t", *flags], tmp_path, env)
    assert result.returncode == 1 and "inside the input tree" in result.stderr and "Move" in result.stderr
    assert not md.exists() and not raw.exists()


def test_benchmark_fingerprints_cited_files(tmp_path, monkeypatch):
    import importlib

    import zstandard
    md = tmp_path / "md"
    (md / "docs/a").mkdir(parents=True)
    (md / "docs/a/x.md.zst").write_bytes(zstandard.compress(b"Vcc 3.3 V\n"))
    monkeypatch.setenv("BENCH_MD", str(md))
    bench = importlib.import_module("run_v2_3arm_bench")
    answer = '```json\n{"facts": {"v": "3.3 V"}, "citations": {"v": "docs/a/x.md:1", "w": "docs/a/gone.md:2"}}\n```'
    results = [{"arm": "native", "answer": answer, "details": {"v": "OK_CITED_TEXT", "w": "OK_UNCITED"}}]
    assert bench.cited_files(results, "native") == ["docs/a/x.md"]  # only verified citations count
    digest = bench.file_digest(md, "docs/a/x.md")  # read as the grader reads it, through the .zst copy
    assert digest == hashlib.sha256((md / "docs/a/x.md.zst").read_bytes()).hexdigest()
    assert bench.file_digest(md, "docs/a/gone.md") == ""


def test_onedrive_markdown_gets_image_link_checks(tmp_path: Path) -> None:
    sync = tmp_path / "OneDrive"
    sync.mkdir()
    (sync / "doc_v1.md").write_text("![Lone ALIAS](doc_assets/fig_001.png)\n", encoding="utf-8")
    old = 1_700_000_000
    os.utime(sync / "doc_v1.md", (old, old))
    res = sharepoint.sync_onedrive_folder(sync, md_root=tmp_path / "md", raw_root=tmp_path / "raw", category="docs",
                                          vendor="acme", tool="x", now=old + 3600, compress=False)
    assert res["ingested"] == [] and "looks like a generated figure" in str(res["errors"]), res


def test_writer_silences_progress_bars(monkeypatch, capsys):
    from docrag_ingest import cli

    monkeypatch.delenv("TQDM_DISABLE", raising=False)
    with pytest.raises(SystemExit):
        cli.main(["--no-such-option"])
    assert os.environ["TQDM_DISABLE"] == "1"


def test_export_fills_placeholders_with_body_pictures(tmp_path):
    """A header picture in the furniture layer, listed first, must not take the body picture's placeholder."""
    from contextlib import ExitStack

    from docling_core.types.doc import (BoundingBox, ContentLayer, DoclingDocument, ImageRef, ProvenanceItem, Size)
    from PIL import Image

    from docrag_ingest import ingest as pipeline

    doc = DoclingDocument(name="layers")
    doc.add_page(page_no=1, size=Size(width=100, height=100))
    prov = ProvenanceItem(page_no=1, charspan=(0, 0), bbox=BoundingBox(l=0, t=50, r=50, b=0))
    for color, layer in (("red", ContentLayer.FURNITURE), ("blue", ContentLayer.BODY)):
        doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 200), color), dpi=72), prov=prov,
                        content_layer=layer)
    doc.add_text(label="text", text="Body paragraph", prov=prov)
    # A second page, and a picture with no page at all
    doc.add_page(page_no=2, size=Size(width=100, height=100))
    doc.add_text(label="text", text="Second page", prov=ProvenanceItem(page_no=2, charspan=(0, 0),
                                                                        bbox=BoundingBox(l=0, t=50, r=50, b=0)))
    doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 200), "green"), dpi=72),
                    content_layer=ContentLayer.FURNITURE)
    with ExitStack() as stack:
        text = pipeline._export(doc, tmp_path, "x.md", None, stack, "", "")
    first, _, second = text.partition("<!-- page: 2 -->")
    unpaged, _, first = first.partition("<!-- page: 1 -->")
    body, _, extra = first.partition("## Figures")
    assert "x_assets/fig_002.png" in body and "fig_001" not in body  # the blue body picture in place
    # the header picture kept under Figures on its own page, not after the last page (which would cite p.2)
    assert "x_assets/fig_001.png" in extra and "fig_00" not in second
    assert "x_assets/fig_003.png" in unpaged  # no page: before the first marker, claiming none
    assert Image.open(tmp_path / "x_assets/fig_002.png").getpixel((1, 1)) == (0, 0, 255)


def test_export_ignores_placeholder_text_in_the_document(tmp_path):
    """A literal `<!-- image -->` (Docling's default placeholder) in a code block stays text and takes no picture's
    place (council 18)."""
    from contextlib import ExitStack

    from docling_core.types.doc import BoundingBox, DoclingDocument, ImageRef, ProvenanceItem, Size
    from PIL import Image

    from docrag_ingest import ingest as pipeline

    prov = ProvenanceItem(page_no=1, charspan=(0, 0), bbox=BoundingBox(l=0, t=50, r=50, b=0))
    doc = DoclingDocument(name="literal")
    doc.add_page(page_no=1, size=Size(width=100, height=100))
    doc.add_code(text="<!-- image -->", prov=prov)
    doc.add_text(label="text", text="BEFORE", prov=prov)
    doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 200), "red"), dpi=72), prov=prov)
    doc.add_text(label="text", text="AFTER", prov=prov)
    with ExitStack() as stack:
        text = pipeline._export(doc, tmp_path, "x.md", None, stack, "", "")
    assert "<!-- image -->" in text.partition("BEFORE")[0]
    assert "x_assets/fig_001.png" in text.partition("BEFORE")[2].partition("AFTER")[0]


def test_export_places_a_picture_spanning_pages_once(tmp_path):
    """A picture with provenance on pages 1 and 2 fills its slot on page 1 only; the picture that belongs on page 2
    keeps its own place there (council 17)."""
    from contextlib import ExitStack

    from docling_core.types.doc import BoundingBox, DoclingDocument, ImageRef, ProvenanceItem, Size
    from PIL import Image

    from docrag_ingest import ingest as pipeline

    def on(page):
        return ProvenanceItem(page_no=page, charspan=(0, 0), bbox=BoundingBox(l=0, t=50, r=50, b=0))

    doc = DoclingDocument(name="span")
    for page in (1, 2):
        doc.add_page(page_no=page, size=Size(width=100, height=100))
    doc.add_text(label="text", text="RED START", prov=on(1))
    red = doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 200), "red"), dpi=72), prov=on(1))
    red.prov.append(on(2))
    doc.add_text(label="text", text="BLUE START", prov=on(2))
    doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 200), "blue"), dpi=72), prov=on(2))
    doc.add_text(label="text", text="BLUE END", prov=on(2))
    with ExitStack() as stack:
        text = pipeline._export(doc, tmp_path, "x.md", None, stack, "", "")
    first, _, second = text.partition("<!-- page: 2 -->")
    assert "x_assets/fig_001.png" in first and "fig_001" not in second
    assert "x_assets/fig_002.png" in second.partition("BLUE START")[2].partition("BLUE END")[0]
    assert "## Figures" not in text


def test_image_link_parsing_scales_linearly(tmp_path):
    """Malformed image links can't make the writer backtrack: unfinished links with long whitespace runs (council 14)
    and repeated `![x](<` openers (council 15) each parse 64,000 repetitions in well under the old quadratic time."""
    import time

    from docrag_ingest import ingest

    for unit in ("![x](<", "![e](a", "![x](a \"", "![x](", "![e](a" + " " * 50, "![example](" + " " * 50,
                 "![a](b.png) ", "<http://x![a](b.png)> ", "<!-- ![a](b.png) ",
                 "`<!--` ![a](b.png) ", "`<a:b` ![a](b.png) "):  # many links on one line
        doc = tmp_path / "a.md"
        doc.write_text(unit * 64_000 + "\n", encoding="utf-8")
        started = time.monotonic()
        ingest._linked_images(doc, doc, None, [])
        assert time.monotonic() - started < 5, repr(unit)
