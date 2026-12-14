"""A network share can falsely answer "not found" to any single lookup. The writer must not commit store state
(checkpoints, clean-store claims) on such an answer alone."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from docrag_ingest import cli, sharepoint, store


class Graph:
    def json(self, url: str, token: str) -> dict:
        if "/shares/" in url:
            return {"id": "root", "name": "Specs", "folder": {},
                    "parentReference": {"driveId": "d", "path": "/drives/d/root:/Shared Documents"}}
        if "delta" in url:
            return {"value": [{"id": "i1", "name": "a.md", "file": {}, "webUrl": "https://sp/a.md",
                               "parentReference": {"path": "/drives/d/root:/Shared Documents/Specs"}}],
                    "@odata.deltaLink": "https://graph/delta?token=NEXT"}
        raise AssertionError(url)

    def download(self, url: str, token: str, dest: Path) -> None:
        dest.write_bytes(b"# a\n")


def test_lookup_fault_keeps_sharepoint_checkpoint(tmp_path, monkeypatch):
    graph = Graph()
    monkeypatch.setattr(sharepoint, "_graph_json", graph.json)
    monkeypatch.setattr(sharepoint, "_graph_download", graph.download)
    state = tmp_path / "md/.sharepoint_delta.json"

    def pull(tool):
        return sharepoint.pull_from_sharepoint("https://sp/Specs", token="t", md_root=tmp_path / "md",
                                               raw_root=tmp_path / "raw", category="docs", vendor="a", tool=tool,
                                               backfill=False)

    pull("one")
    saved = json.loads(state.read_bytes())
    assert len(saved) == 1

    real = Path.read_text
    lied = []

    def read_text(self, *args, **kwargs):
        if self == state and not lied:
            lied.append(self)
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(OSError, match="reported missing but is listed"):
        pull("two")
    assert json.loads(state.read_bytes()) == saved  # the other scope's token survives
    pull("two")  # the next, truthful lookup proceeds and keeps both scopes
    assert len(json.loads(state.read_bytes())) == 2


def test_lookup_fault_clean_stages_still_reports_journal(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCRAG_CONFIG", raising=False)
    md = tmp_path / "md"
    md.mkdir()
    store.check_format(md)
    pending = md / ".pending.json"
    pending.write_bytes(b"{}")
    monkeypatch.setattr(store, "clean_stages", lambda md, raw: [])  # the journal could not be settled
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, *a, **k: self.name != ".pending.json" and real(self, *a, **k))
    roots = ["--md", str(md), "--raw", str(tmp_path / "raw"), "--archive", str(tmp_path / "archive")]
    assert cli.main(["clean-stages", *roots]) == 1
    assert "remains journalled" in capsys.readouterr().err
