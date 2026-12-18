"""Helpers for test_contract.py.

`put` adds one file with `docrag add`, as docrag 0.4's in-process `store.ingest_file` did. `recorded_state` gives a
test the store that docrag 0.4's Python writer left behind after an injected fault (a journal, a stage, a half-made
publication): while recording goldens the Python writer makes it and the files are kept in the golden; otherwise the
files are written back from the golden. docrag then recovers from that store as it would on a real one."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from conftest import docrag

# A fake docmill: a DoclingDocument with a heading and paragraphs from the input's lines, on one page for a PDF, and a
# 120x100 picture when the text says "figure". Input starting with "bad" fails to convert.
FAKE_DOCMILL = r'''
import json
import sys
from pathlib import Path
from docling_core.types.doc import BoundingBox, DocItemLabel, DoclingDocument, ImageRef, ProvenanceItem, Size

_, command, src, *args = sys.argv
data = Path(src).read_bytes()
if data.startswith(b"bad"):
    sys.exit("broken document")
text = data.decode("utf-8", "replace")
lines = [line.strip() for line in text.splitlines() if line.strip()]
doc = DoclingDocument(name=Path(src).stem)
paged = Path(src).suffix.lower() == ".pdf"
if paged:
    doc.add_page(page_no=1, size=Size(width=100, height=100))
prov = lambda: ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0)) if paged else None
doc.add_heading(text=lines[0] if lines else "Untitled", prov=prov())
for line in lines[1:]:
    doc.add_text(label=DocItemLabel.PARAGRAPH, text=line, prov=prov())
for i in range(text.count("figure")):
    from PIL import Image
    doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (120, 100), (40 * i, 80, 160)), dpi=72), prov=prov())
(Path(args[-1]) / (Path(src).stem + ".json")).write_text(json.dumps(doc.export_to_dict()))
'''


def fake_docmill(tmp_path: Path, env: dict[str, str]) -> None:
    """Point DOCRAG_DOCMILL at the fake docmill, so `put` can add PDF, HTML and Office files."""
    program = tmp_path / "fake-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + FAKE_DOCMILL)
    program.chmod(0o700)
    if os.name == "nt":  # Windows runs no shebang scripts: wrap the fake in a .cmd
        program = tmp_path / "fake-docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{tmp_path / "fake-docmill.py"}" %*')
    env["DOCRAG_DOCMILL"] = str(program)


@dataclass
class Put:
    """One `docrag add`: the run, and its first result row (as store.ingest_file returned it) when there is one."""
    run: subprocess.CompletedProcess
    row: dict | None

    @property
    def code(self) -> int:
        return self.run.returncode

    @property
    def stderr(self) -> str:
        return self.run.stderr

    def __getitem__(self, key: str):
        assert self.row is not None, self.run.stderr
        return self.row[key]


_count = 0


def roots(tmp_path: Path, md: Path | None = None, raw: Path | None = None, archive: Path | None = None) -> list[str]:
    md, raw = md or tmp_path / "md", raw or tmp_path / "raw"
    return ["--md", str(md), "--raw", str(raw), "--archive", str(archive or raw.parent / "archive")]


def put(tmp_path: Path, env: dict[str, str], name: str, data: bytes | str, *, md: Path | None = None,
        raw: Path | None = None, archive: Path | None = None, category: str = "docs", vendor: str = "a",
        tool: str = "b", version: str = "1", replace: bool = False, compress: bool = True, index: bool = False,
        extra: list[str] = ()) -> Put:
    """`docrag add` one file stored as `name` (store.ingest_file(md, raw, name, data, opts) in docrag 0.4). The store
    is tmp_path/md, raw and archive unless given; the source file is written to a folder of its own under
    tmp_path/in."""
    global _count
    _count += 1
    src = tmp_path / "in" / str(_count) / Path(name.replace("\\", "/")).name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data.encode() if isinstance(data, str) else data)
    args = ["add", str(src), "--name", name, *roots(tmp_path, md, raw, archive), "--category", category,
            "--vendor", vendor, "--tool", tool, "--version", version, "--index" if index else "--no-index"]
    args += ["--replace"] * replace + ["--no-compress"] * (not compress) + list(extra)
    r = docrag(args, tmp_path, env)
    try:
        rows = json.loads(r.stdout)["results"] if r.stdout.strip() else []
    except json.JSONDecodeError:
        rows = []
    return Put(r, rows[0] if rows else None)


# ---------- stores the Python writer left behind ----------

LOCKS = (".ingest.lock", ".owner.lock", ".lock")


def snapshot(tmp_path: Path, names=("md", "raw", "archive")) -> dict:
    """Every entry under tmp_path/<name>: [kind, mode, contents] with kind dir, file or link. Lock files are kept
    empty."""
    out = {}
    for name in names:
        top = tmp_path / name
        if not top.exists() and not top.is_symlink():
            continue
        for path in [top, *sorted(top.rglob("*"))]:
            rel = path.relative_to(tmp_path).as_posix()
            mode = stat.S_IMODE(path.lstat().st_mode)
            if path.is_symlink():
                out[rel] = ["link", mode, os.readlink(path)]
            elif path.is_dir():
                out[rel] = ["dir", mode, None]
            elif path.name in LOCKS:  # the owner's host and process: valid empty, and not kept in goldens
                out[rel] = ["file", mode, b""]
            else:  # the temporary folder inside files (a claim's roots) is kept as <tmp>
                data = path.read_bytes()
                for folder in (str(tmp_path), json.dumps(str(tmp_path))[1:-1]):
                    data = data.replace(folder.encode(), b"<tmp>")
                out[rel] = ["file", mode, data]
    return out


def _bytes(value, tmp_path: Path, rel: str) -> bytes:
    if "text" in value:  # in a JSON file the folder is written as a JSON string's contents (Windows backslashes)
        folder = json.dumps(str(tmp_path))[1:-1] if rel.endswith(".json") else str(tmp_path)
        return value["text"].replace("<tmp>", folder).encode("utf-8")
    if "base64" in value:
        return base64.b64decode(value["base64"])
    raise AssertionError("A recorded file is too large to restore. Keep recorded stores small.")


def _writable_then_retry(func, path, _exc) -> None:
    """rmtree's error handler: Windows refuses to delete a read-only file (an original), so clear the flag first."""
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    func(path)


def restore(snap: dict, tmp_path: Path) -> None:
    """Write a recorded snapshot back under tmp_path, modes included (folders last, deepest first)."""
    for rel in {r.split("/", 1)[0] for r in snap}:
        if (tmp_path / rel).exists():
            shutil.rmtree(tmp_path / rel, onexc=_writable_then_retry)
    for rel, (kind, mode, data) in sorted(snap.items()):
        path = tmp_path / rel
        if kind == "dir":
            path.mkdir(parents=True, exist_ok=True)
        elif kind == "link":
            path.symlink_to(data.replace("<tmp>", str(tmp_path)))
        else:
            path.write_bytes(_bytes(data, tmp_path, rel))
            path.chmod(mode)
    for rel, (kind, mode, _) in sorted(snap.items(), reverse=True):
        if kind == "dir":
            (tmp_path / rel).chmod(mode)


def recorded_state(golden, tmp_path: Path, make, names=("md", "raw", "archive")) -> None:
    """The store under tmp_path that `make()` leaves (docrag 0.4's Python writer, in-process, with a fault): made and
    kept while recording, written back from the golden otherwise. Takes one golden check."""
    if golden.recording:
        make()
        snap = snapshot(tmp_path, names)
        golden.check(snap, snap)
    else:
        want = golden.expected[len(golden.values)]
        golden.check(want, want)
        restore(want, tmp_path)
