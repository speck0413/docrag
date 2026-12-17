"""Helpers for the writer core, index and sync tests: a lock held the way a writer holds one, and store reads.

A writer lock (md/.ingest.lock, raw/.owner.lock, .docrag-index.lock) is a persistent file with an OS lock on it:
`flock(LOCK_EX)` on POSIX, one byte at offset 0 on Windows. After the lock the holder writes its owner note
(` host=... pid=... time=...`), as docrag and docrag 0.4's Python writer did. `Lock` here takes it the same way, so a
test can play another writer."""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path

import zstandard

FORMAT = b"0.4.0\n"  # md/.docrag-format


def _lock_file(file) -> None:
    file.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


class Lock:
    """Holds a writer lock file until closed. Raises Busy when another process holds it past `wait_s`."""

    def __init__(self, path: Path, wait_s: float = 600) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = path.open("a+b")
        deadline = time.monotonic() + wait_s
        while True:
            try:
                _lock_file(self.file)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    self.file.seek(1)
                    owner = self.file.read().decode(errors="replace")
                    self.file.close()
                    raise Busy(f"Busy lock {path} {owner}") from None
                time.sleep(0.05)
        self.file.truncate(0)
        self.file.write(f" host={socket.gethostname()} pid={os.getpid()} time={time.time()}".encode())
        self.file.flush()

    def __enter__(self) -> "Lock":
        return self

    def __exit__(self, *_a) -> None:
        self.file.close()


class Busy(Exception):
    pass


def manifests(md: Path) -> dict[str, dict[str, str]]:
    """Every manifest row of a store by md_path, as named columns (docs/STORE_FORMAT.md)."""
    rows = {}
    for manifest in sorted(md.rglob("manifest.tsv")):
        lines = manifest.read_text(encoding="utf-8").splitlines()
        header = lines[0].split("\t")
        for line in lines[1:]:
            row = dict(zip(header, line.split("\t")))
            rows[row["md_path"]] = row
    return rows


def text(md: Path, md_path: str) -> str:
    """A document's Markdown, decompressed when it is .md.zst."""
    data = (md / md_path).read_bytes()
    if md_path.endswith(".zst"):
        data = zstandard.ZstdDecompressor().decompressobj().decompress(data)  # frames without a content size too
    return data.decode("utf-8")


def pending(md: Path):
    return json.loads((md / ".pending.json").read_bytes())
