"""Search index builder (turned on with `search = true` in docrag.toml). One index per manifest folder,
in `<folder>/.docrag-index/`:
  meta.json    {"dim", "model", "signature"}
  chunks.tsv   md_path, start, end (1-based line range)
  vectors.f32  little-endian f32, one L2-normalised row per chunk
The Rust `docrag` client embeds queries with the same model and searches these files
(docs/STORE_FORMAT.md). Needs the `search` extra (fastembed) unless DOCRAG_EMBED_MODEL=hash.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from . import store

INDEX_DIR = ".docrag-index"
DEFAULT_MODEL = "bge-small-en-v1.5"
HASH_DIM = 256
CHUNK_LINES = 40
_TOKEN_RX = re.compile(rb"[a-z0-9]+")


def model_name() -> str:
    return os.environ.get("DOCRAG_EMBED_MODEL") or DEFAULT_MODEL


def available() -> bool:
    if model_name() == "hash":
        return True
    try:
        import fastembed  # noqa: F401
    except ImportError:
        return False
    return True


def _cache_dir() -> str:
    if os.environ.get("FASTEMBED_CACHE_PATH"):
        return os.environ["FASTEMBED_CACHE_PATH"]
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or "."
    return str(Path(home) / ".cache" / "fastembed")


class Embedder:
    def __init__(self) -> None:
        self.model = model_name()
        if self.model == "hash":
            self._m = None
        elif self.model == DEFAULT_MODEL:
            try:
                from fastembed import TextEmbedding
            except ImportError:
                raise ValueError("search needs the search extra: pip install 'docrag-ingest[search]'") from None

            self._m = TextEmbedding("BAAI/bge-small-en-v1.5", cache_dir=_cache_dir())
        else:
            raise ValueError(f"unknown embedding model: {self.model}")

    def embed(self, texts: list[str]) -> list[Any]:
        import numpy as np

        if self._m is None:
            raw = [_hash_embed(t) for t in texts]
        else:
            raw = [np.asarray(v, dtype=np.float32) for v in self._m.embed(texts, batch_size=32)]
        out = []
        for v in raw:
            v64 = np.asarray(v, dtype=np.float64)
            n = float(np.sqrt(np.sum(v64 * v64)))
            out.append((v64 / n if n > 0 else v64).astype(np.float32))
        return out


def _hash_embed(text: str) -> Any:
    """Deterministic bag-of-words embedding for offline tests (FNV-1a over ASCII-lowercased [a-z0-9]+ tokens)."""
    import numpy as np

    v = np.zeros(HASH_DIM, dtype=np.float32)
    for tok in _TOKEN_RX.findall(text.encode("utf-8").lower()):
        h = 0xCBF29CE484222325
        for b in tok:
            h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        v[h % HASH_DIM] += 1.0 if (h >> 63) == 0 else -1.0
    return v


def _is_heading(line: str) -> bool:
    t = line.lstrip()
    n = len(t) - len(t.lstrip("#"))
    return 1 <= n <= 6 and t[n:n + 1] in (" ", "\t")


def chunk_ranges(text: str) -> list[tuple[int, int]]:
    """A new chunk starts at every heading and after 40 lines; blank chunks are dropped."""
    lines = store.split_lines(text)
    out: list[tuple[int, int]] = []
    start = 0
    for i in range(len(lines)):
        if i > start and (_is_heading(lines[i]) or i - start >= CHUNK_LINES):
            out.append((start, i - 1))
            start = i
    if start < len(lines):
        out.append((start, len(lines) - 1))
    return [(s + 1, e + 1) for s, e in out if any(l.strip() for l in lines[s:e + 1])]


def _signature(rows: dict[str, store.Meta]) -> str:
    s = "".join(f"{m.md_path}\t{m.raw_sha256}\t{m.title}\n" for _, m in sorted(rows.items()))
    return store.sha256_hex(s.encode("utf-8"))


def _read_meta(folder: Path) -> dict[str, Any] | None:
    try:
        return json.loads((folder / INDEX_DIR / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def index_folder(md_root: Path, folder: Path, emb: Embedder) -> bool:
    """(Re)build one manifest folder's index if missing or out of date. Returns True if rebuilt."""
    import numpy as np

    rows = store.read_manifest(folder / "manifest.tsv")
    sig = _signature(rows)
    meta = _read_meta(folder)
    if meta and meta.get("signature") == sig and meta.get("model") == emb.model:
        return False
    chunks: list[tuple[str, int, int]] = []
    texts: list[str] = []
    for _, m in sorted(rows.items()):
        try:
            text = store.read_text_maybe_zst(md_root / m.md_path)
        except OSError:
            continue
        lines = store.split_lines(text)
        for s, e in chunk_ranges(text):
            texts.append(m.title + "\n" + "\n".join(lines[s - 1:e]))
            chunks.append((m.md_path, s, e))
    vecs = emb.embed(texts)
    dim = len(vecs[0]) if vecs else 0
    tmp = folder / f"{INDEX_DIR}.tmp.{os.getpid()}"  # callers hold the folder's index lock
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    tsv = "md_path\tstart\tend\n" + "".join(f"{p}\t{s}\t{e}\n" for p, s, e in chunks)
    (tmp / "chunks.tsv").write_bytes(tsv.encode("utf-8"))
    mat = np.stack(vecs).astype("<f4") if vecs else np.zeros((0, 0), dtype="<f4")
    (tmp / "vectors.f32").write_bytes(mat.tobytes())
    (tmp / "meta.json").write_text(json.dumps({"dim": dim, "model": emb.model, "signature": sig}, separators=(",", ":")),
                                   encoding="utf-8")
    dest = folder / INDEX_DIR
    old = folder / f"{INDEX_DIR}.old.{os.getpid()}"
    if dest.exists():
        os.replace(dest, old)
    os.replace(tmp, dest)
    shutil.rmtree(old, ignore_errors=True)
    return True


def index_store(md_root: Path) -> tuple[list[str], int]:
    root = md_root.resolve(strict=True)
    folders = [d for d, _dirs, files in store.walk(root) if "manifest.tsv" in files]
    emb = Embedder()
    rebuilt: list[str] = []
    fresh = 0
    for f in folders:
        with store.Lock(f / ".docrag-index.lock"):
            changed = index_folder(root, f, emb)
        if changed:
            rel = f.relative_to(root).as_posix()
            rebuilt.append(rel if rel != "." else ".")
        else:
            fresh += 1
    return rebuilt, fresh


def refresh_folder(md_root: Path, md_path: str) -> None:
    """Rebuild the index of the version folder holding `md_path` (after an ingest)."""
    root = md_root.resolve()
    folder = root.joinpath(*md_path.split("/")[:4])
    with store.Lock(folder / ".docrag-index.lock"):
        index_folder(root, folder, Embedder())
