"""A network share can falsely answer "not found" to any single lookup. The writer must not commit store state
(checkpoints, clean-store claims) on such an answer alone.

A link whose target is gone gives that answer on any POSIX file system: opening it says "not found", while its
folder still lists the name. docrag checks such an answer against the listing (`fs::confirmed_missing`,
`maybe_present`; Rust unit tests in rust/src/writer/fs.rs)."""

from __future__ import annotations

import json
import os

import pytest

from conftest import empty_store, ingest
from units_helpers import FakeGraph, roots, sharepoint


@pytest.fixture
def graph():
    g = FakeGraph()
    g.files = {"i1": ("a.md", "Shared Documents/Specs")}
    yield g
    g.close()


@pytest.mark.skipif(os.name == "nt", reason="links need privileges on Windows")
def test_lookup_fault_keeps_sharepoint_checkpoint(tmp_path, env, graph):
    state = tmp_path / "md/.sharepoint_delta.json"
    r = sharepoint(tmp_path, env, graph, "--no-backfill", tool="one")
    assert r.returncode == 0, r.stderr
    saved = state.read_bytes()
    assert len(json.loads(saved)) == 1

    # The checkpoint is "missing" but listed: the sync stops and writes no checkpoint over it.
    state.unlink()
    state.symlink_to(tmp_path / "gone.json")
    r = sharepoint(tmp_path, env, graph, "--no-backfill", tool="two")
    assert r.returncode == 1 and "Check the storage and retry" in r.stderr, r.stderr
    assert state.is_symlink() and os.readlink(state) == str(tmp_path / "gone.json")  # the other scope's token survives

    # The next, truthful lookup proceeds and keeps both scopes.
    (tmp_path / "gone.json").write_bytes(saved)
    r = sharepoint(tmp_path, env, graph, "--no-backfill", tool="two")
    assert r.returncode == 0, r.stderr
    assert len(json.loads(state.read_bytes())) == 2


@pytest.mark.skipif(os.name == "nt", reason="links need privileges on Windows")
def test_lookup_fault_clean_stages_still_reports_journal(tmp_path, env):
    """A journal that is "missing" but listed is never taken as settled: clean-stages fails and leaves it."""
    md = tmp_path / "md"
    empty_store(md, env)
    pending = md / ".pending.json"
    pending.symlink_to(tmp_path / "gone.json")
    r = ingest(["clean-stages", *roots(tmp_path)], tmp_path, env)
    assert r.returncode == 1 and "reported missing but is listed. Check the storage and retry" in r.stderr, r.stderr
    assert "Traceback" not in r.stderr and pending.is_symlink()
