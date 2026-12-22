"""The writer's behaviour through docrag's commands: OneDrive and SharePoint syncs (a fake Graph on 127.0.0.1),
concurrency, names, figures, journals, conversion with a stand-in docmill, the Markdown exporter (checked against
docrag 0.4's Python writer through tests/goldens/test_ingest_units.json), and the benchmark grader."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import REPO, RUST, add, docrag, empty_store, ingest, py_ingest, write_cfg
from units_helpers import (FakeGraph, FakeModel, docling_json, doc_key, manifests, onedrive, roots, sharepoint,
                           source_name, text, with_docmill)

sys.path.insert(0, str(REPO / "scripts"))

POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes, links and names")
NOT_ROOT = pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that bind")


@pytest.fixture
def graph():
    g = FakeGraph()
    yield g
    g.close()


def out(r) -> dict:
    return json.loads(r.stdout)


# ---------- OneDrive (8a) ----------


def test_onedrive_sync(tmp_path: Path, env: dict) -> None:
    sync = tmp_path / "OneDrive"
    (sync / "specs").mkdir(parents=True)
    (sync / "specs" / "pmic_v2.1.md").write_text("# PMIC\nfsw 2 MHz\n", encoding="utf-8")
    (sync / "fresh.md").write_text("# Fresh\n", encoding="utf-8")
    (sync / "online_only.md").write_bytes(b"")  # a OneDrive placeholder that was never downloaded
    (sync / "notes.exe").write_bytes(b"MZ")
    old = time.time() - 60 * 60
    os.utime(sync / "specs" / "pmic_v2.1.md", (old, old))
    os.utime(sync / "fresh.md", (time.time() - 30, time.time() - 30))  # changed within the debounce time
    res = out(onedrive(tmp_path, env, sync, "--no-compress"))
    assert [r["path"] for r in res["ingested"]] == ["docs/acme/pmic/v2.1/specs/pmic_v2.1.md"]
    assert res["waiting"] == ["fresh.md"] and res["placeholders"] == ["online_only.md"]
    again = out(onedrive(tmp_path, env, sync, "--no-compress"))
    assert again["ingested"] == [] and again["unchanged"] == 1


@NOT_ROOT
def test_onedrive_sync_reports_a_subfolder_it_cannot_list(tmp_path: Path, env: dict) -> None:
    """Council 29: a folder the sync cannot read is reported as an error instead of being left out with an empty
    error list."""
    sync = tmp_path / "OneDrive"
    (sync / "specs").mkdir(parents=True)
    (sync / "specs" / "pmic.md").write_text("# PMIC\n", encoding="utf-8")
    (sync / "top.md").write_text("# Top\n", encoding="utf-8")
    (sync / "specs").chmod(0)
    try:
        r = onedrive(tmp_path, env, sync, "--debounce-minutes", "0")
    finally:
        (sync / "specs").chmod(0o755)
    res = out(r)
    assert r.returncode == 1 and any("specs" in e for e in res["errors"]), res
    assert [Path(row["path"]).name for row in res["ingested"]] == ["top.md.zst"]


def test_missing_onedrive_folder(tmp_path, env):
    r = ingest(["onedrive", "missing", "--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "a", "--tool", "b"], tmp_path, env)
    assert r.returncode == 1 and "Check the synced folder" in r.stderr


def test_onedrive_duplicate_and_reversion(tmp_path, env):
    sync = tmp_path / "sync"
    for d in ("a", "b"):
        (sync / d).mkdir(parents=True)
        (sync / d / "x.md").write_bytes(b"A")
        os.utime(sync / d / "x.md", (1000, 1000))
    assert len(out(onedrive(tmp_path, env, sync, vendor="v", tool="t"))["ingested"]) == 2
    for timestamp, data in [(2000, b"B"), (1000, b"A")]:
        (sync / "a/x.md").write_bytes(data)
        os.utime(sync / "a/x.md", (timestamp, timestamp))
        result = out(onedrive(tmp_path, env, sync, vendor="v", tool="t"))
        assert len(result["ingested"]) == result["unchanged"] == 1
    rows = manifests(tmp_path / "md")
    assert len(rows) == 4 and sum(m["is_latest"] for m in rows.values()) == 2


def test_onedrive_repairs_same_version(tmp_path, env):
    folder = tmp_path / "sync"
    folder.mkdir()
    (folder / "same.md").write_bytes(b"source")
    first = out(onedrive(tmp_path, env, folder, "--debounce-minutes", "0", vendor="v", tool="t"))["ingested"][0]
    path = tmp_path / "md" / first["path"]
    path.write_bytes(b"broken")
    retry = out(onedrive(tmp_path, env, folder, "--debounce-minutes", "0", vendor="v", tool="t"))
    assert retry["ingested"][0]["version"] == first["version"]
    assert text(path) == "source"


@POSIX_ONLY
def test_onedrive_restores_original(tmp_path, env):
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "a.md").write_bytes(b"source")
    first = out(onedrive(tmp_path, env, sync, "--debounce-minutes", "0", vendor="v", tool="t"))["ingested"][0]
    original = tmp_path / first["raw_path"]
    original.chmod(0o600)
    original.chmod(0o644)  # originals are read-only, which Windows does not delete
    original.unlink()
    result = out(onedrive(tmp_path, env, sync, "--debounce-minutes", "0", vendor="v", tool="t"))
    assert not result["unchanged"] and result["ingested"][0]["version"] == first["version"]
    assert original.read_bytes() == b"source" and not original.stat().st_mode & 0o222
    assert len(manifests(tmp_path / "md")) == 1


def test_onedrive_case_rename_keeps_history(tmp_path, env):
    sync, md = tmp_path / "sync", tmp_path / "md"
    sync.mkdir()
    original = sync / "Manual.md"
    original.write_bytes(b"needle old")
    os.utime(original, (1000000000, 1000000000))
    assert len(out(onedrive(tmp_path, env, sync, "--debounce-minutes", "0", vendor="a", tool="b"))["ingested"]) == 1
    renamed = original.rename(sync / "manual.md")
    renamed.write_bytes(b"needle new")
    os.utime(renamed, (1000000120, 1000000120))
    result = out(onedrive(tmp_path, env, sync, "--debounce-minutes", "0", vendor="a", tool="b"))
    assert result["ingested"][0]["path"].endswith("/Manual.md.zst")
    assert out(onedrive(tmp_path, env, sync, "--debounce-minutes", "0", vendor="a", tool="b"))["unchanged"] == 1
    rows = manifests(md).values()
    assert len(rows) == 2 and sum(m["is_latest"] for m in rows) == 1
    answer = docrag(["grep", "needle"], write_cfg(tmp_path / "cfg", md=md), env)
    assert "needle new" in answer.stdout and "needle old" not in answer.stdout


@pytest.mark.skipif(os.name == "nt", reason="Backslashes separate directories on Windows")
def test_onedrive_colliding_normalized_paths(tmp_path, env):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub/file.md").write_bytes(b"first")
    (src / r"sub\file.md").write_bytes(b"second")
    (src / r"sub\other.md").write_bytes(b"third")
    result = out(onedrive(tmp_path, env, src, "--debounce-minutes", "0", vendor="v", tool="t"))
    assert "sub/file.md" in result["errors"][0] and "Rename" in result["errors"][0]
    only, = result["ingested"]
    assert only["path"].endswith("/sub/other.md.zst")


@POSIX_ONLY
def test_onedrive_rejects_non_utf8_before_conversion(tmp_path, env):
    src = tmp_path / "sync"
    src.mkdir()
    bad = src / os.fsdecode(b"bad\xff.md")
    try:
        bad.write_bytes(b"body")
        if bad not in src.iterdir():
            pytest.skip("Filesystem normalizes the name")
    except (UnicodeError, OSError):
        pytest.skip("Filesystem refuses invalid names")
    result = out(onedrive(tmp_path, env, src, "--debounce-minutes", "0", vendor="v", tool="t"))
    assert not result["ingested"] and "UTF-8" in result["errors"][0]
    assert not list((tmp_path / "raw").rglob("*.md"))


def test_onedrive_markdown_gets_image_link_checks(tmp_path: Path, env: dict) -> None:
    sync = tmp_path / "OneDrive"
    sync.mkdir()
    (sync / "doc_v1.md").write_text("![Lone ALIAS](doc_assets/fig_001.png)\n", encoding="utf-8")
    old = time.time() - 3600
    os.utime(sync / "doc_v1.md", (old, old))
    res = out(onedrive(tmp_path, env, sync, "--no-compress", vendor="acme", tool="x"))
    assert res["ingested"] == [] and "looks like a generated figure" in str(res["errors"]), res


# ---------- SharePoint via Graph (8b) ----------


def test_sharepoint_backfill_subfolders_and_delta_token(tmp_path, env, graph) -> None:
    r = sharepoint(tmp_path, env, graph, "--no-compress")
    assert r.returncode == 0, r.stderr
    res = out(r)
    assert sorted(r["path"] for r in res["ingested"]) == [
        "docs/acme/board/v1.0/a.md", "docs/acme/board/v1.0/sub/b.md",
        "docs/acme/board/v2.0/a.md", "docs/acme/board/v2.0/sub/b.md"]
    rows = manifests(tmp_path / "md")
    assert rows["docs/acme/board/v2.0/a.md"]["is_latest"] and not rows["docs/acme/board/v1.0/a.md"]["is_latest"]
    assert rows["docs/acme/board/v2.0/a.md"]["source_url"] == "https://sp/a.md"
    state = json.loads((tmp_path / "md/.sharepoint_delta.json").read_text())
    assert list(state.values()) == [graph.link("/drives/d/items/root/delta?token=NEXT")]


def test_private_sharepoint_refresh(tmp_path, env, graph):
    """The refresh token is kept private (0600) in md/ and rotated on every run; an expired grant asks for a new
    sign-in. No token reaches the output (`sharepoint` checks every run)."""
    md = tmp_path / "md"
    for i in (1, 2):
        r = sharepoint(tmp_path, env, graph)
        assert r.returncode == 0, r.stderr
        cache, = md.glob(".sharepoint_tokens-*")
        assert cache.read_text() == f"private{i}"
        if os.name != "nt":
            assert cache.stat().st_mode & 0o777 == 0o600
            cache.chmod(0o644)
    graph.revoked = True
    r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 1 and "sign in again" in r.stderr, r.stderr
    assert graph.grants[0].endswith("device_code") and graph.grants[1:] == ["refresh_token", "refresh_token"]


def test_graph_download_failures_and_retry(tmp_path, env, graph):
    """A short download and a failed conversion are errors for their revisions only: the others publish, no
    checkpoint is written, and the next run adds what failed."""
    env = with_docmill(tmp_path, env)
    graph.files["i3"] = ("c.html", "Shared Documents/Specs")
    content = graph.content
    broken = {"i2@1.0", "i3@2.0"}

    def failing(item, version):
        if f"{item}@{version}" in broken:
            return (200, b"# partial", 100) if item == "i2" else b"bad"
        return content(item, version)

    graph.content = failing
    r = sharepoint(tmp_path, env, graph)
    first = out(r)
    assert r.returncode == 1 and len(first["ingested"]) == 4 and len(first["errors"]) == 2, first
    assert "Incomplete SharePoint download" in first["errors"][0] and "broken document" in first["errors"][1]
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()  # the next run starts over instead of skipping files
    broken.clear()
    retry = out(sharepoint(tmp_path, env, graph))
    assert not retry["errors"] and retry["already_ingested"] == 4 and len(retry["ingested"]) == 2
    assert (tmp_path / "md/.sharepoint_delta.json").is_file()


def test_graph_download_streams_large_files(tmp_path, env, graph):
    graph.files = {"i1": ("big.md", "Shared Documents/Specs")}
    data = b"a" * 2097153
    graph.content = lambda item, version: data
    r = sharepoint(tmp_path, env, graph, "--no-backfill")
    assert r.returncode == 0, r.stderr
    row, = manifests(tmp_path / "md").values()
    assert (tmp_path / row["raw_path"]).read_bytes() == data


def limited(args: list[str], cwd: Path, env: dict) -> subprocess.CompletedProcess:
    """docrag with at most 64 open files."""
    import resource

    return subprocess.run([str(RUST), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
                          stdin=subprocess.DEVNULL,
                          preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64)))


@pytest.mark.skipif(os.name != "posix", reason="requires RLIMIT_NOFILE")
@pytest.mark.parametrize("source", ["onedrive", "sharepoint", "folder"])
def test_low_descriptor_limit(tmp_path, env, graph, source):
    md = tmp_path / "md"
    store = ["--md", "md", "--raw", "raw", "--archive", "archive", "--vendor", "acme", "--tool", "board"]
    if source == "sharepoint":
        graph.files = {str(i): (f"{i}.md", "Shared Documents/Specs") for i in range(150)}
        content = graph.content
        fail = ["149@2.0"]
        graph.content = lambda item, version: (503, {"error": "down"}) if f"{item}@{version}" in fail else content(item, version)
        args = ["sharepoint", "https://sp/Specs", "--tenant-id", "t", "--client-id", "c", *store]
        result = out(limited(args, tmp_path, graph.env(env)))
        assert len(result["ingested"]) == 299, result["errors"]
        assert not (md / ".sharepoint_delta.json").exists()
        fail.clear()
        result = out(limited(args, tmp_path, graph.env(env)))
        assert result["already_ingested"] == 299 and len(result["ingested"]) == 1
        assert (md / ".sharepoint_delta.json").is_file()
        rows = manifests(md)
        assert len(rows) == 300 and all(m["is_latest"] == (m["version"] == "v2.0") for m in rows.values())
    else:
        src = tmp_path / "input"
        src.mkdir()
        for i in range(150):
            (src / f"{i}.md").write_text("document")
        if source == "onedrive":
            r = limited(["onedrive", "input", "--debounce-minutes", "0", *store], tmp_path, env)
            assert len(out(r)["ingested"]) == 150, r.stdout + r.stderr
        else:
            r = limited(["add", "input", *store, "--version", "1"], tmp_path, env)
            assert r.returncode == 0, r.stderr
        assert len(manifests(md)) == 150
    assert not list(md.rglob(".ingest-stage.*"))


def test_graph_publication_failure_between_versions(tmp_path, env, graph):
    """The second version cannot be published (its folder's name is taken by a file): the first stays, no
    checkpoint is written, and the next run adds the rest with the newest revisions latest."""
    md = tmp_path / "md"
    empty_store(md, env)
    blocker = md / "docs/acme/board/v2.0"
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"in the way")
    r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 1, r.stdout + r.stderr
    assert not (md / ".sharepoint_delta.json").exists()
    assert all(m["version"] == "v1.0" for m in manifests(md).values())
    blocker.unlink()
    result = out(sharepoint(tmp_path, env, graph))
    assert result["already_ingested"] + len(result["ingested"]) == 4 and not result["errors"]
    rows = manifests(md)
    assert len(rows) == 4 and all(m["is_latest"] == (m["version"] == "v2.0") for m in rows.values())


def test_graph_versions_failure_continues_without_checkpoint(tmp_path, env, graph):
    versions = graph.versions_page
    graph.versions_page = lambda item, query: (503, {"error": "down"}) if item == "i1" else versions(item, query)
    report = out(sharepoint(tmp_path, env, graph))
    assert len(report["errors"]) == 1 and "a.md" in report["errors"][0]
    assert len(report["ingested"]) == 2 and all("sub/b.md" in row["path"] for row in report["ingested"])
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()


def test_graph_pages_conflicts_and_concurrent_checkpoints(tmp_path, env, graph):
    def paged(item, query):
        if query.get("page"):
            return {"value": [{"id": "1.0"}]}
        return {"value": [{"id": "2.0"}], "@odata.nextLink": graph.link(f"/drives/d/items/{item}/versions?page=2")}

    graph.versions_page = paged
    assert len(out(sharepoint(tmp_path, env, graph))["ingested"]) == 4
    state = tmp_path / "md/.sharepoint_delta.json"
    saved = state.read_bytes()
    # Graph now serves other content under every revision: each one conflicts, and the checkpoint stays.
    graph.content = lambda item, version: b"other content"
    graph.checkpoint = "LATER"
    result = out(sharepoint(tmp_path, env, graph))
    assert len(result["conflicts"]) == 4 and not result["ingested"], result
    assert state.read_bytes() == saved
    runs = [subprocess.Popen([str(RUST), "sharepoint", "https://sp/Specs", "--tenant-id", "t", "--client-id", "c",
                              "--vendor", "acme", "--tool", tool, *roots(tmp_path)], cwd=tmp_path,
                             env=graph.env(env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             stdin=subprocess.DEVNULL) for tool in ("one", "two")]
    for run in runs:
        stdout, stderr = run.communicate(timeout=300)
        assert run.returncode == 0 and len(json.loads(stdout)["ingested"]) == 4, stderr
    assert len(json.loads(state.read_bytes())) == 3


def test_graph_repeated_delta_stages_each_revision_once(tmp_path, env, graph):
    delta = graph.delta

    def repeated(query):
        page = delta(query)
        page["value"] *= 2
        return page

    graph.delta = repeated
    result = out(sharepoint(tmp_path, env, graph))
    assert len(result["ingested"]) == 4 and result["already_ingested"] == 0
    rows = manifests(tmp_path / "md")
    assert len(rows) == 4 and sum(m["is_latest"] for m in rows.values()) == 2


def test_graph_last_delta_item_wins_across_pages(tmp_path, env, graph):
    def first(query):
        return {"value": graph.entries(), "@odata.nextLink": graph.link("/page2")}

    def other(path, query):
        assert path == "/page2", path
        page = {"value": graph.entries(), "@odata.deltaLink": graph.link("/drives/d/items/root/delta?token=NEXT")}
        page["value"][0]["name"] = "new.md"
        page["value"][1] = {"id": "i2", "deleted": {}}
        return page

    graph.delta, graph.other = first, other
    result = out(sharepoint(tmp_path, env, graph))
    assert not result["errors"] and not result["conflicts"]
    assert [Path(r["path"]).name for r in result["ingested"]] == ["new.md.zst", "new.md.zst"]
    state = json.loads((tmp_path / "md/.sharepoint_delta.json").read_text())
    assert list(state.values()) == [graph.link("/drives/d/items/root/delta?token=NEXT")]


def test_graph_refuses_non_utf8_name(tmp_path, env, graph):
    graph.files = {"i1": ("ok.md", "Shared Documents/Specs/%FF")}
    r = sharepoint(tmp_path, env, graph)
    result = out(r)
    assert r.returncode == 1 and not result["ingested"] and "UTF-8" in result["errors"][0], result
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()


def test_graph_refuses_a_name_that_is_not_unicode(tmp_path, env, graph):
    """A name with a lone surrogate (`\\udcff`, no UTF-8 form): that item is refused, with "UTF-8" in its error, as
    docrag 0.4 refused it, and the checkpoint is not advanced (test_sync_rust.py compares the rest with 0.4)."""
    graph.files = {"i1": ("bad\udcff.md", "Shared Documents/Specs")}
    r = sharepoint(tmp_path, env, graph)
    result = out(r)
    assert r.returncode == 1 and not result["ingested"] and "UTF-8" in result["errors"][0], result
    assert "bad\\udcff.md" in r.stdout  # escaped in the JSON, as Python wrote it
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()


def test_graph_pathless_delta_keeps_distinct_histories_and_checkpoint(tmp_path, env, graph):
    items = {"i1": "p1", "i2": "p2"}
    checkpoint = ["first"]

    def delta(query):
        return {"value": [{"id": i, "name": "manual.md", "file": {}, "parentReference": {"id": p}}
                          for i, p in items.items()],
                "@odata.deltaLink": graph.link("/drives/d/items/root/delta?token=" + checkpoint[0])}

    def folder(path, query):
        parent = path.rsplit("/", 1)[-1]
        if parent == "unknown":
            return {"id": parent, "name": "missing"}
        assert parent in ("p1", "p2"), path
        return {"id": parent, "name": parent, "parentReference": {"path": "/drives/d/root:/Shared%20Documents/Specs"}}

    graph.delta, graph.other = delta, folder
    graph.content = lambda item, version: item.encode()
    md = tmp_path / "md"
    result = out(sharepoint(tmp_path, env, graph, "--no-backfill"))
    assert not result["errors"] and len(result["ingested"]) == 2
    rows = manifests(md)
    assert {source_name(m) for m in rows.values() if m["is_latest"]} == {"p1/manual.md", "p2/manual.md"}
    state = md / ".sharepoint_delta.json"
    old = state.read_bytes()
    checkpoint[0] = "second"
    for case in [{"i3": "unknown"}, {"i3": "p1"}, {"i3": "p2", "i4": "p2"}]:
        items.clear()
        items.update(case)
        result = out(sharepoint(tmp_path, env, graph, "--no-backfill"))
        assert "checkpoint" in result["errors"][0] and not result["ingested"], result
        assert state.read_bytes() == old and manifests(md) == rows


@pytest.mark.parametrize("backfill", [False, True])
def test_graph_rename_move_and_ambiguous_destination(tmp_path, env, graph, backfill):
    revision = [1]
    graph.versions_page = lambda item, query: {"value": [{"id": str(i)} for i in range(revision[0], 0, -1)]}
    graph.delta = lambda query: {"value": graph.entries(),
                                 "@odata.deltaLink": graph.link(f"/drives/d/items/root/delta?token=NEXT{revision[0]}")}
    graph.content = lambda item, version: f"revision {version or revision[0]}".encode()
    md = tmp_path / "md"
    flags = [] if backfill else ["--no-backfill"]

    def sync():
        return out(sharepoint(tmp_path, env, graph, *flags))

    parent = "Shared Documents/Specs"
    for i, (name, folder) in enumerate([("Manual.md", parent), ("manual.md", parent),
                                        ("guide.md", parent + "/sub")], 1):
        revision[0] = i
        graph.files = {"i1": (name, folder)}
        result = sync()
        assert not result["errors"] and not result["conflicts"] and len(result["ingested"]) == 1, result
        assert not sync()["ingested"]
        rows = manifests(md)
        assert len(rows) == i
        latest, = [row for row in rows.values() if row["is_latest"]]
        assert source_name(latest) == ("sub/" if i == 3 else "") + name
        assert text(md / latest["md_path"]) == f"revision {i}"
        assert len({doc_key(row) for row in rows.values()}) == 1

    checkpoint = md / ".sharepoint_delta.json"
    saved = checkpoint.read_bytes()
    revision[0] += 1
    graph.files = {"i2": ("Manual.md", parent)}
    assert "checkpoint" in sync()["errors"][0]
    assert checkpoint.read_bytes() == saved and manifests(md) == rows

    identities = md / ".sharepoint_items.json"
    owners = json.loads(identities.read_bytes())
    owners["docs\tacme\tboard\tother.md"] = ["d", "i1"]
    identities.write_text(json.dumps(owners))
    graph.files = {"i1": ("another.md", parent)}
    assert "checkpoint" in sync()["errors"][0]
    assert checkpoint.read_bytes() == saved and manifests(md) == rows


def rows_by_version(md: Path) -> dict:
    return {(m["version"], source_name(m)): m for m in manifests(md).values()}


def downloads(graph) -> list[str]:
    """The content requests since the last call, below the drive's items."""
    got = [p.split("/items/")[1] for p in graph.requests if p.endswith("/content")]
    graph.requests.clear()
    return got


def test_graph_takes_the_current_version_from_the_item(tmp_path, env, graph):
    """docrag 0.4 asked for every version at /versions/{id}/content, which Microsoft documents as unsupported for the
    current one: no newest version was ever stored."""
    graph.files = {"i1": ("a.md", "Shared Documents/Specs")}
    r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 0, r.stdout
    assert downloads(graph) == ["i1/versions/1.0/content", "i1/content"]
    rows = rows_by_version(tmp_path / "md")
    assert rows["v2.0", "a.md"]["is_latest"] and not rows["v1.0", "a.md"]["is_latest"]
    assert text(tmp_path / "md" / rows["v2.0", "a.md"]["md_path"]) == "# i1 2.0\n"


def test_graph_item_changing_during_its_download(tmp_path, env, graph):
    """A version published between the listing and the download: the bytes are the new version's, so they are never
    stored under the old one's label, and both versions are stored."""
    graph.files = {"i1": ("a.md", "Shared Documents/Specs")}

    def publish(handler):
        if handler.path.endswith("/items/i1/content") and graph.versions[0] == "2.0":
            graph.versions = ["3.0", "2.0", "1.0"]
        return False

    graph.intercept = publish
    r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 0, r.stdout
    rows = rows_by_version(tmp_path / "md")
    assert {v: text(tmp_path / "md" / m["md_path"]) for (v, _), m in rows.items()} == {
        "v1.0": "# i1 1.0\n", "v2.0": "# i1 2.0\n", "v3.0": "# i1 3.0\n"}
    assert [v for (v, _), m in rows.items() if m["is_latest"]] == ["v3.0"]

    # An item that never settles is an error for that item, and nothing is stored under a wrong label.
    def always(handler):
        if handler.path.endswith("/items/i1/content"):
            graph.versions = [f"{int(graph.versions[0][:-2]) + 1}.0", *graph.versions]
        return False

    graph.intercept, graph.versions = always, ["1.0"]
    (tmp_path / "other").mkdir()
    r = sharepoint(tmp_path, env, graph, store=tmp_path / "other")
    report = out(r)
    assert r.returncode == 1 and "keeps changing" in report["errors"][0], report
    assert not (tmp_path / "other/md/.sharepoint_delta.json").exists()
    for (version, _), row in rows_by_version(tmp_path / "other/md").items():
        assert text(tmp_path / "other/md" / row["md_path"]) == f"# i1 {version[1:]}\n"


def test_graph_expired_delta_link_lists_again(tmp_path, env, graph):
    """Graph answers 410 for a delta link it no longer knows: docrag drops it and lists everything again, from the
    Location Graph gives if that is Graph's own server, else from the start. docrag 0.4 failed on every later run."""
    state = tmp_path / "md/.sharepoint_delta.json"
    assert sharepoint(tmp_path, env, graph).returncode == 0
    elsewhere = FakeGraph()
    try:
        for location, asked in ((graph.link("/drives/d/items/root/delta?fresh=1"), "delta?fresh=1"),
                                (elsewhere.link("/drives/d/items/root/delta?fresh=2"), "items/root/delta"),
                                (None, "items/root/delta")):
            old, graph.checkpoint = graph.checkpoint, graph.checkpoint + "x"
            graph.requests.clear()

            def expired(handler):
                if not handler.path.endswith(f"delta?token={old}"):
                    return False
                handler.send_response(410)
                if location:
                    handler.send_header("Location", location)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return True

            graph.intercept = expired
            r = sharepoint(tmp_path, env, graph)
            assert r.returncode == 0 and out(r)["already_ingested"] == 4, r.stdout + r.stderr
            deltas = [p for p in graph.requests if "/delta" in p]
            assert len(deltas) == 2 and deltas[1].endswith(asked), deltas
            assert json.loads(state.read_text()).popitem()[1].endswith("token=" + graph.checkpoint)
        assert not elsewhere.requests  # the token never leaves Graph's server
    finally:
        elsewhere.close()
    # Two expired answers in a row end the run with an error, not a loop; the dead link is gone from the checkpoint.
    graph.intercept = lambda handler: "/delta" in handler.path and (handler.reply(410, {}), True)[1]
    r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 1 and "HTTP 410" in r.stderr and json.loads(state.read_text()) == {}


def test_graph_access_token_renewed_during_a_sync(tmp_path, env, graph):
    """An access token lasts about an hour. When it expires mid-run docrag renews it and goes on; when it can't, the
    next run still gets further, because it does not download again what the store holds."""
    graph.files = {f"i{k}": (f"f{k}.md", "Shared Documents/Specs") for k in range(6)}
    used: dict[str, int] = {}

    def expires(handler):
        token = handler.headers["Authorization"]
        used[token] = used.get(token, 0) + 1
        return used[token] > 12 and (handler.reply(401, {}), True)[1]

    graph.intercept = expires
    r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 0 and len(out(r)["ingested"]) == 12, r.stdout + r.stderr
    assert len(used) > 2 and graph.grants[1:] == ["refresh_token"] * (len(used) - 1)

    other = tmp_path / "other"
    other.mkdir()
    graph.grants.clear()
    ingested = []
    for run in range(4):
        def dies(handler):  # the first token of a run serves 12 requests, and renewing it fails
            token = handler.headers["Authorization"]
            used[token] = used.get(token, 0) + 1
            graph.revoked = used[token] > 12
            return graph.revoked and (handler.reply(401, {}), True)[1]

        graph.intercept, graph.revoked = dies, False
        for cache in (other / "md").glob(".sharepoint_tokens-*"):
            cache.unlink()  # sign in again
        used.clear()
        r = sharepoint(tmp_path, env, graph, store=other)
        assert r.stderr.count("sign in again") <= 1, r.stderr  # not once per file
        ingested.append(len(out(r)["ingested"]))
    assert r.returncode == 0 and sum(ingested) == 12 and ingested[0] and ingested[1], ingested


def test_graph_does_not_download_what_the_store_holds(tmp_path, env, graph):
    """A run over a library the store already holds downloads nothing. What identifies a revision: the drive and item
    ID the store reserved, with the version ID and size of an older version, or Graph's hash of the current content."""
    md = tmp_path / "md"
    checkpoint = md / ".sharepoint_delta.json"
    assert sharepoint(tmp_path, env, graph).returncode == 0
    assert len(downloads(graph)) == 4

    def again(expected, **answer):
        """A run from the start; `expected` are its downloads."""
        checkpoint.unlink(missing_ok=True)
        r = sharepoint(tmp_path, env, graph)
        assert downloads(graph) == expected, r.stdout
        report = out(r)
        assert {k: len(report[k]) if k != "already_ingested" else report[k] for k in answer} == answer, report
        return report

    again([], already_ingested=4, ingested=0)
    # One file that never converts holds back the checkpoint; the others are still not downloaded again.
    graph.files["i3"] = ("bad.pdf", "Shared Documents/Specs")
    graph.versions_page = lambda item, query: {"value": [{"id": v} for v in (["1.0"] if item == "i3" else ["2.0", "1.0"])]}
    for _ in range(2):
        again(["i3/content"], errors=1, already_ingested=4)
        assert not checkpoint.exists()
    del graph.files["i3"]
    # A damaged or missing stored file is downloaded and repaired.
    rows = rows_by_version(md)
    (md / rows["v1.0", "a.md"]["md_path"]).write_bytes(b"broken")
    again(["i1/versions/1.0/content"], ingested=1, already_ingested=3)
    original = tmp_path / rows["v2.0", "sub/b.md"]["raw_path"]
    original.chmod(0o644)  # originals are read-only, which Windows does not delete
    original.unlink()
    again(["i2/content"], already_ingested=4)
    assert original.read_bytes() == b"# i2 2.0\n"
    # Content that changed under a known version is never hidden: it is downloaded and conflicts, as before.
    real = graph.content
    graph.content = lambda item, version: b"# i1 2.X\n" if (item, version) == ("i1", "2.0") else real(item, version)
    assert "a.md 2.0" in again(["i1/content"], conflicts=1, already_ingested=3)["conflicts"][0]
    graph.content = lambda item, version: b"longer" * 9 if (item, version) == ("i1", "1.0") else real(item, version)
    again(["i1/versions/1.0/content"], conflicts=1, already_ingested=3)
    # Without sizes and hashes nothing identifies the content: everything is downloaded and compared.
    graph.content, graph.facts = real, False
    again(["i1/versions/1.0/content", "i1/content", "i2/versions/1.0/content", "i2/content"], already_ingested=4)
    graph.facts = True
    r = sharepoint(tmp_path, env, graph, "--no-backfill")
    assert downloads(graph) == [] and out(r)["already_ingested"] == 2, r.stdout


def test_graph_throttling_is_waited_for(tmp_path, env, graph):
    """429, 503 and 504 answers are repeated after the pause Graph asks for. A pause over two minutes ends the
    requests of that run instead: Graph is not asked again for every file left."""
    graph.files = {"i1": ("a.md", "Shared Documents/Specs")}
    left = [429, 503, 504]
    times = []

    def busy(handler):
        if not handler.path.endswith("/items/i1/content"):
            return False
        times.append(time.monotonic())
        if not left:
            return False
        handler.send_response(left.pop(0))
        handler.send_header("Retry-After", "1")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True

    graph.intercept = busy
    r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 0 and len(out(r)["ingested"]) == 2, r.stdout
    assert len(times) == 4 and all(b - a >= 1 for a, b in zip(times, times[1:]))

    graph.files = {f"i{k}": (f"f{k}.md", "Shared Documents/Specs") for k in range(9)}
    graph.requests.clear()

    def closed(handler):
        if "/items/i" not in handler.path:
            return False
        handler.send_response(429)
        handler.send_header("Retry-After", "3600")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True

    graph.intercept = closed
    r = sharepoint(tmp_path, env, graph, tool="other")
    errors = out(r)["errors"]
    assert r.returncode == 1 and len(errors) == 9 and all("limiting requests. Retry the sync in 3" in e for e in errors), errors
    assert sum("/items/i" in p for p in graph.requests) == 1

    # A Graph that stays down costs one file the retries, not each of them.
    graph.requests.clear()
    graph.intercept = lambda handler: "/items/i" in handler.path and (handler.reply(503, {}), True)[1]
    r = sharepoint(tmp_path, env, graph, tool="other")
    assert r.returncode == 1 and len(out(r)["errors"]) == 9, r.stdout
    assert sum("/items/i" in p for p in graph.requests) == 5 + 8


# ---------- both syncs ----------


@pytest.mark.parametrize("mode", ["onedrive", "sharepoint"])
def test_sync_conversion_flags(tmp_path, env, graph, mode):
    """--caption-url needs --caption-model; with both, the syncs caption figures with that model."""
    env = with_docmill(tmp_path, env)
    folder = tmp_path / "input"
    folder.mkdir()
    (folder / "doc.html").write_text("Pinout\nfigure below\n")
    graph.files = {"i1": ("doc.html", "Shared Documents/Specs")}
    graph.content = lambda item, version: b"Pinout\nfigure below\n"
    model = FakeModel("Pin 1 is VIN")
    try:
        def run(*flags):
            if mode == "onedrive":
                return onedrive(tmp_path, env, folder, "--debounce-minutes", "0", *flags, vendor="a", tool="b")
            return sharepoint(tmp_path, env, graph, "--no-backfill", *flags)

        r = run("--caption-url", model.url)
        assert r.returncode == 1 and "Pass --caption-url and --caption-model together." in r.stderr, r.stderr
        r = run("--caption-url", model.url, "--caption-model", "model")
        assert r.returncode == 0, r.stderr
        assert model.requests and all(q["model"] == "model" for q in model.requests)
        row, = manifests(tmp_path / "md").values()
        assert "Pin 1 is VIN" in text(tmp_path / "md" / row["md_path"])
    finally:
        model.close()


@pytest.mark.parametrize("mode", ["onedrive", "sharepoint"])
def test_sync_reports_conversion_errors_and_continues(tmp_path, env, graph, mode):
    env = with_docmill(tmp_path, env)
    names = ["a.md", "bad.pdf", "z.md", "~$report.docx"]
    graph.files = {str(i): (name, "Shared Documents/Specs") for i, name in enumerate(names)}
    graph.content = lambda item, version: b"bad" if item == "1" else b"source"
    folder = tmp_path / "sync"
    folder.mkdir()
    for name in names:
        (folder / name).write_bytes(b"bad" if name == "bad.pdf" else b"source")
    if mode == "onedrive":
        r = onedrive(tmp_path, env, folder, "--debounce-minutes", "0", vendor="a", tool="b")
    else:
        r = sharepoint(tmp_path, env, graph)
    assert r.returncode == 1, r.stderr
    report = out(r)
    assert report["errors"] and all("bad.pdf" in e for e in report["errors"]), report
    assert {Path(r["path"]).name for r in report["ingested"]} == {"a.md.zst", "z.md.zst"}  # never ~$report.docx
    assert not (tmp_path / "md/.sharepoint_delta.json").exists()


def test_sync_batches_and_index_warning(tmp_path, env, graph):
    """With search on, a failed index refresh leaves the synced documents stored and is a warning per version
    folder, on the run that adds and on the run that finds them unchanged."""
    md = tmp_path / "md"
    empty_store(md, env)
    for version in ("v1.0", "v2.0", "v3.0"):  # the index folder's name is taken by a file
        (md / "docs/acme/board" / version).mkdir(parents=True)
        (md / "docs/acme/board" / version / ".docrag-index").write_text("not a folder")
    r = sharepoint(tmp_path, env, graph, "--index")
    assert r.returncode == 0, r.stderr
    result = out(r)
    assert len(result["ingested"]) == 4 and len(result["warnings"]) == 2, result
    assert all(w.startswith("Document stored. Run docrag index to refresh search.") for w in result["warnings"])
    sync = tmp_path / "sync"
    sync.mkdir()
    (sync / "manual_v3.0.md").write_bytes(b"hello")
    for status in ("ingested", "unchanged"):
        r = onedrive(tmp_path, env, sync, "--debounce-minutes", "0", "--index", tool="board")
        result = out(r)
        assert result[status] and "Run docrag index" in result["warnings"][0], result


# ---------- add: concurrency, names, figures ----------


def test_concurrent_ingests_do_not_lose_rows(tmp_path: Path, env: dict) -> None:
    files = []
    for i in range(6):
        f = tmp_path / f"doc{i}.md"
        f.write_text(f"# Doc {i}\n", encoding="utf-8")
        files.append(f)
    procs = [subprocess.Popen([str(RUST), "add", str(f), *roots(tmp_path / "store"), "--vendor", "acme",
                               "--tool", "widget", "--version", "1.0"], cwd=tmp_path, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
             for f in files]
    failed = [p.stderr.read().decode() for p in procs if p.wait(timeout=120) != 0]
    assert not failed, failed
    assert len(manifests(tmp_path / "store/md")) == 6
    assert (tmp_path / "store/md/.ingest.lock").is_file()


@POSIX_ONLY
def test_links_out_of_the_store_and_loops_are_refused(tmp_path: Path, env: dict) -> None:
    """A link inside the store that leads out of it, and a link loop on the way to it, are refused before anything
    is written."""
    src = tmp_path / "a.md"
    src.write_text("# A\n")
    assert add(tmp_path / "store", [src], tmp_path, env).returncode == 0
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "store/md/docs/acme/linked").symlink_to(outside, target_is_directory=True)
    r = add(tmp_path / "store", [src], tmp_path, env, tool="linked")
    assert r.returncode == 1 and "Remove links and retry" in r.stderr, r.stderr
    assert not list(outside.iterdir())
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    r = add(tmp_path / "loop", [src], tmp_path, env)
    assert r.returncode == 1 and "loop" in r.stderr.lower() and "panicked" not in r.stderr, r.stderr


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


def test_figure_namespace_and_manifest_errors(tmp_path, env):
    env = with_docmill(tmp_path, env)
    store = tmp_path / "store"

    def put(name):
        src = tmp_path / "in" / Path(name).name
        src.parent.mkdir(exist_ok=True)
        src.write_bytes(b"text")
        return add(store, [src], tmp_path, env, vendor="a", tool="b", version="1", extra=["--name", name])

    r = put("x_assets/notes.md")
    assert r.returncode == 1 and "Reserved" in r.stderr, r.stderr
    doc = put("x.html")
    assert doc.returncode == 0, doc.stderr
    r = put("x_assets/notes.md")
    assert r.returncode == 1 and "Reserved" in r.stderr, r.stderr
    folder = (store / "md" / out(doc)["results"][0]["path"]).parent
    legacy = folder / "y_assets/notes.md"
    legacy.parent.mkdir()
    legacy.write_bytes(b"keep")
    r = put("y.html")
    assert r.returncode == 1 and "collision" in r.stderr, r.stderr
    assert legacy.read_bytes() == b"keep"
    manifest = folder / "manifest.tsv"
    before = manifest.read_bytes()
    manifest.write_bytes(before + b"broken\n")
    r = put("z.md")
    assert r.returncode == 1 and "manifest" in r.stderr, r.stderr
    assert manifest.read_bytes() == before + b"broken\n"


def test_large_and_invalid_markdown_is_kept_as_text(tmp_path, env):
    """Invalid UTF-8 is replaced, and a heading after the first 64 KiB is still the document's heading."""
    src = tmp_path / "a.md"
    for data in (b"# Heading\r\ninvalid\xff\n" * 1000, b"x" * 65536 + b"# inline\n# Real heading\n"):
        src.write_bytes(data)
        r = add(tmp_path, [src], tmp_path, env, vendor="a", tool="b", version="1", extra=["--replace"])
        assert r.returncode == 0, r.stderr
        row = out(r)["results"][0]
        assert text(tmp_path / "md" / row["path"]) == data.decode(errors="replace")
    assert manifests(tmp_path / "md")[row["path"]]["headings"] == "Real heading"


def test_office_html_csv_tar_zst(tmp_path, env):
    """Every member type of a streamed .tar.zst reaches its converter: office files and HTML through docmill, CSV
    as text."""
    import tarfile

    import openpyxl
    import pptx
    import zstandard

    env = with_docmill(tmp_path, env)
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
    for name, marker in [("deck.md", "Converted deck.pptx"), ("sheet.md", "Converted sheet.xlsx"),
                         ("page.md", "HtmlMarker"), ("table.csv", "CsvMarker")]:
        assert marker in text(folder / (name + ".zst"))


@pytest.mark.parametrize("suffix", ["md", "txt", "csv"])
def test_non_utf8_warning(tmp_path, env, suffix):
    src = tmp_path / f"input.{suffix}"
    src.write_bytes(b"\x93quoted\x94")
    result = add(tmp_path, [src], tmp_path, env)
    row = out(result)["results"][0]
    assert "UTF-8" in row["warning"]
    assert (tmp_path / row["raw_path"]).read_bytes() == src.read_bytes()
    assert "�quoted�" == text(tmp_path / "md" / row["path"])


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
    assert result.returncode == 0 and len(out(result)["results"]) == 1
    row, = out(result)["results"]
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
    row, = out(result)["results"]
    assert row["warnings"][0] == "Skipped symbolic link shortcut.md in docs.zip."
    assert any("Missing image" in w and "gone.png" in w for w in row["warnings"][1:])


def test_input_without_supported_files_says_so(tmp_path, env):
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "notes.xyz").write_text("x")
    result = add(tmp_path, [folder], tmp_path, env)
    assert result.returncode == 0
    row, = out(result)["results"]
    assert row["status"] == "skipped" and "Found no supported files to add" in row["warnings"][0]


@pytest.mark.parametrize("command", ["add", "onedrive"])
@pytest.mark.parametrize("root", ["md", "raw", "archive"])
def test_store_inside_input_refused(tmp_path, env, command, root):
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


def test_image_link_parsing_scales_linearly(tmp_path, env):
    """Malformed image links can't make the writer backtrack: unfinished links with long whitespace runs (council 14)
    and repeated `![x](<` openers (council 15) each parse 64,000 repetitions in well under the old quadratic time."""
    for i, unit in enumerate(("![x](<", "![e](a", "![x](a \"", "![x](", "![e](a" + " " * 50, "![example](" + " " * 50,
                              "![a](b.png) ", "<http://x![a](b.png)> ", "<!-- ![a](b.png) ",
                              "`<!--` ![a](b.png) ", "`<a:b` ![a](b.png) ")):  # many links on one line
        doc = tmp_path / f"a{i}.md"
        doc.write_text(unit * 64_000 + "\n", encoding="utf-8")
        started = time.monotonic()
        r = add(tmp_path / "store", [doc], tmp_path, env, extra=["--no-index"])
        assert time.monotonic() - started < 5, repr(unit)
        assert r.returncode in (0, 1) and "panicked" not in r.stderr, (unit, r.stderr[-2000:])


# ---------- interrupted publications ----------


def snapshot(root: Path) -> dict:
    """Every entry below `root`: folders with their modes, files with their modes and contents (text when UTF-8)."""
    entries = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode & 0o777
        if path.is_dir():
            entries[rel] = [mode]
            continue
        data = path.read_bytes()
        try:
            entries[rel] = [mode, "text", data.decode("utf-8")]
        except UnicodeDecodeError:
            entries[rel] = [mode, "base64", base64.b64encode(data).decode()]
    return entries


def restore(root: Path, entries: dict, recorded_root: str) -> None:
    """Writes a snapshot into `root`; `recorded_root` (the recorded store's path) becomes `root`."""
    for rel, entry in sorted(entries.items()):
        path = root / rel
        if len(entry) == 1:
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        mode, kind, data = entry
        path.write_bytes(data.replace(recorded_root, str(root)).encode() if kind == "text" else base64.b64decode(data))
        path.chmod(mode)
    for rel, entry in sorted(entries.items(), reverse=True):
        (root / rel).chmod(entry[0])


@POSIX_ONLY
@pytest.mark.parametrize("step", ["original", "backup", "figures", "markdown", "manifest", "supersede", "archive"])
def test_replay_interrupted_replacement(tmp_path, env, golden, step):
    """docrag 0.4's writer failed at each step of replacing a version and rolled back (the store it left is
    recorded in the golden): docrag then replaces that version (new text and figure, the old original archived
    once) and restores a damaged original. The replaced version is the latest only where it already was: docrag 0.5.1
    departs from 0.4 here, which made a corrected old version the latest."""

    def python_store():
        from docrag_ingest import store

        base = tmp_path / "py"
        md, raw = base / "md", base / "raw"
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
                "archive": base / "archive" in dst.parents}[step]:
                raise OSError(step)
            replace(src, dst)

        os.replace = fail
        try:
            with pytest.raises(OSError, match=step):
                put(b"new")
        finally:
            os.replace = replace
        return snapshot(base)

    recorded = golden.check(None, python_store, normalize=lambda value: None)
    base = tmp_path / "rs"
    restore(base, recorded, "<tmp>/py")
    folder = base / "md/docs/a/b/v1"
    # Past the journal (manifest, supersede) the replacement is journalled: docrag finishes it.
    journalled = (base / "md/.pending.json").exists()
    assert journalled == (step in ("manifest", "supersede"))
    if journalled:
        r = ingest(["clean-stages", *roots(base)], tmp_path, env)
        assert r.returncode == 0, r.stderr
        assert (folder / "x.md").read_bytes() == (folder / "x_assets/fig_001.png").read_bytes() == b"new"
        assert [m["version"] for m in manifests(base / "md").values() if m["is_latest"]] == ["v1"]
        assert not (base / "md/.pending.json").exists()
    env = with_docmill(tmp_path, env)
    src = tmp_path / "x.pdf"
    src.write_bytes(b"new\nfigure text\n")

    def put():
        r = add(base, [src], tmp_path, env, vendor="a", tool="b", version="1", extra=["--replace", "--no-compress"])
        assert r.returncode == 0, r.stderr
        return out(r)["results"][0]

    result = put()
    assert (folder / "x.md").read_text() == "<!-- page: 1 -->\n\n## new\n\nfigure text\n"
    assert not [p for p in folder.rglob("*.png")]  # the replaced version's figure is gone with it
    archived = sorted(p.read_bytes() for p in (base / "archive").rglob("x.pdf"))
    assert archived == ([b"new", b"old"] if journalled else [b"old"])  # each replaced original once
    # Finishing 0.4's journal above made v1 the latest, as 0.4 had planned it.
    assert [m["version"] for m in manifests(base / "md").values() if m["is_latest"]] == ["v1" if journalled else "v2"]
    original = base / result["raw_path"]
    original.chmod(0o600)
    original.write_bytes(b"n")
    put()
    assert original.read_bytes() == b"new\nfigure text\n"
    assert not (base / "md/.pending.json").exists()


# ---------- journals, locks and store commands ----------


@NOT_ROOT
def test_writer_permission_hint(tmp_path, env):
    write_cfg(tmp_path, md=tmp_path / "md")
    empty_store(tmp_path / "md", env)
    (tmp_path / "md/.ingest.lock").chmod(0o444)
    source = tmp_path / "a.md"
    source.write_bytes(b"test")
    r = ingest(["--config", str(tmp_path / "docrag.toml"), "add", str(source), "--vendor", "v", "--tool", "t",
                "--version", "1"], tmp_path, env)
    assert r.returncode == 1
    assert "Writers need write access to md/, raw/ and archive/" in r.stderr, r.stderr
    assert f"Check permissions for {tmp_path / 'md/.ingest.lock'} and retry." in r.stderr, r.stderr  # as 0.4 said


@pytest.mark.parametrize("contents", [b"{}", b"[]", b"{", b'{"row":null}'])
def test_invalid_pending_journal(tmp_path, env, contents):
    md = tmp_path / "md"
    empty_store(md, env)
    pending = md / ".pending.json"
    pending.write_bytes(contents)
    result = ingest(["clean-stages"], write_cfg(tmp_path, md=md), env)
    assert result.returncode == 1 and "Invalid md/.pending.json" in result.stderr
    assert "Traceback" not in result.stderr and pending.read_bytes() == contents


def test_missing_store_config_help(tmp_path, env):
    result = ingest(["index"], tmp_path, env)
    assert result.returncode == 1
    assert all(x in result.stderr for x in ("--md", "--config", "DOCRAG_CONFIG"))


def test_missing_index_path_precedes_ownership(tmp_path, env):
    src = tmp_path / "a.md"
    src.write_bytes(b"x")
    assert add(tmp_path, [src], tmp_path, env).returncode == 0
    result = ingest(["index", "--md", "missing", "--raw", "raw", "--archive", "archive"], tmp_path, env)
    assert result.returncode and "Store not found at missing" in result.stderr


def test_index_with_explicit_raw(tmp_path, env):
    source = tmp_path / "a.md"
    source.write_bytes(b"custom")
    paths = ["--md", "markdown", "--raw", "elsewhere/originals", "--archive", "backups"]
    assert ingest(["add", str(source), "--vendor", "v", "--tool", "t", "--version", "1", *paths],
                  tmp_path, env).returncode == 0
    result = ingest(["index", *paths], tmp_path, env)
    assert result.returncode == 0 and json.loads(result.stdout)["indexed"] == ["docs/v/t/v1"]


# ---------- the Markdown exporter (DoclingDocument JSON from docmill) ----------


def exported(tmp_path: Path, env: dict, golden, doc, name: str = "x.html") -> tuple[str, Path]:
    """The Markdown `docrag add` writes for `doc` (given to the stand-in docmill as its JSON), which must be the
    Markdown docrag-ingest wrote for it, and docrag's version folder."""
    env = with_docmill(tmp_path, env)
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / name).write_text(docling_json(doc))

    def run(writer, store: str) -> str:
        r = writer(["add", str(tmp_path / "in" / name), "--vendor", "v", "--tool", "t", "--version", "1",
                    "--no-compress", "--no-index", *roots(tmp_path / store)], tmp_path, env)
        assert r.returncode == 0, r.stderr
        return (tmp_path / store / "md/docs/v/t/v1" / (Path(name).stem + ".md")).read_text(encoding="utf-8")

    return golden.check(run(docrag, "rs"), lambda: run(py_ingest, "py")), tmp_path / "rs/md/docs/v/t/v1"


def test_export_fills_placeholders_with_body_pictures(tmp_path, env, golden):
    """A header picture in the furniture layer, listed first, must not take the body picture's placeholder."""
    from docling_core.types.doc import (BoundingBox, ContentLayer, DoclingDocument, ImageRef, ProvenanceItem, Size)
    from PIL import Image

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
    md, folder = exported(tmp_path, env, golden, doc)
    first, _, second = md.partition("<!-- page: 2 -->")
    unpaged, _, first = first.partition("<!-- page: 1 -->")
    body, _, extra = first.partition("## Figures")
    assert "x_assets/fig_002.png" in body and "fig_001" not in body  # the blue body picture in place
    # the header picture kept under Figures on its own page, not after the last page (which would cite p.2)
    assert "x_assets/fig_001.png" in extra and "fig_00" not in second
    assert "x_assets/fig_003.png" in unpaged  # no page: before the first marker, claiming none
    with Image.open(folder / "x_assets/fig_002.png") as image:
        assert image.convert("RGB").getpixel((1, 1)) == (0, 0, 255)


def test_export_ignores_placeholder_text_in_the_document(tmp_path, env, golden):
    """A literal `<!-- image -->` (Docling's default placeholder) in a code block stays text and takes no picture's
    place (council 18)."""
    from docling_core.types.doc import BoundingBox, DoclingDocument, ImageRef, ProvenanceItem, Size
    from PIL import Image

    prov = ProvenanceItem(page_no=1, charspan=(0, 0), bbox=BoundingBox(l=0, t=50, r=50, b=0))
    doc = DoclingDocument(name="literal")
    doc.add_page(page_no=1, size=Size(width=100, height=100))
    doc.add_code(text="<!-- image -->", prov=prov)
    doc.add_text(label="text", text="BEFORE", prov=prov)
    doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 200), "red"), dpi=72), prov=prov)
    doc.add_text(label="text", text="AFTER", prov=prov)
    md, _ = exported(tmp_path, env, golden, doc)
    assert "<!-- image -->" in md.partition("BEFORE")[0]
    assert "x_assets/fig_001.png" in md.partition("BEFORE")[2].partition("AFTER")[0]


def test_export_places_a_picture_spanning_pages_once(tmp_path, env, golden):
    """A picture with provenance on pages 1 and 2 fills its slot on page 1 only; the picture that belongs on page 2
    keeps its own place there (council 17)."""
    from docling_core.types.doc import BoundingBox, DoclingDocument, ImageRef, ProvenanceItem, Size
    from PIL import Image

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
    md, _ = exported(tmp_path, env, golden, doc)
    first, _, second = md.partition("<!-- page: 2 -->")
    assert "x_assets/fig_001.png" in first and "fig_001" not in second
    assert "x_assets/fig_002.png" in second.partition("BLUE START")[2].partition("BLUE END")[0]
    assert "## Figures" not in md


# ---------- benchmark grader (scripts/grader.py, scripts/run_v2_3arm_bench.py) ----------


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
