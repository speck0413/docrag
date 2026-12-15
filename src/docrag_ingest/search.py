"""Search index builder (turned on with `search = true` in docrag.toml). One index per manifest folder,
in `<folder>/.docrag-index/`:
  meta.json    {"format", "dim", "model", "signature"}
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
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import store

INDEX_DIR = ".docrag-index"
DEFAULT_MODEL = "bge-small-en-v1.5"
HASH_DIM = 256
INDEX_FORMAT = 2
CHUNK_LINES = 40
_PAGE = re.compile(r"<!--\s*page:\s*[0-9]+\s*-->")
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
                raise ValueError("search needs the search extra: install the bundled wheel with [search]") from None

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


class RustIndexer:
    """indexer = "rust": `docrag index-build` chunks and embeds a folder; this module still decides whether the
    index is fresh, signs meta.json and publishes it under the store lock."""

    def __init__(self) -> None:
        self.model = model_name()
        self.binary = os.environ.get("DOCRAG_BIN") or shutil.which("docrag")
        if not self.binary:
            raise ValueError('indexer = "rust" needs the docrag program. Put docrag on PATH or set DOCRAG_BIN to it.')

    def build(self, md_root: Path, folder: Path, out: Path) -> dict[str, str]:
        rel = folder.relative_to(md_root).as_posix()
        try:
            run = subprocess.run([self.binary, "index-build", "--md", str(md_root), rel, "--out", str(out)],
                                 stdin=subprocess.DEVNULL, capture_output=True, check=False)
        except OSError as exc:
            raise ValueError(f'Cannot run {self.binary} for indexer = "rust" ({exc.strerror}). Set DOCRAG_BIN to '
                             "the docrag program.") from None
        if run.returncode:
            detail = run.stderr.decode(errors="replace").strip()[-2000:]
            raise ValueError(f"docrag index-build exited with status {run.returncode}. {detail}")
        return json.loads(run.stdout)["digests"]


def embedder(indexer: str = "python") -> Embedder | RustIndexer:
    if indexer not in ("python", "rust"):
        raise ValueError("Choose python or rust as the indexer.")
    return RustIndexer() if indexer == "rust" else Embedder()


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
    return [(s + 1, e + 1) for s, e in out if any(_PAGE.sub("", line).strip() for line in lines[s:e + 1])]


def _signature(rows: dict[str, store.Meta], digests: dict[str, str]) -> str:
    s = "".join(f"{m.md_path}\t{m.raw_sha256}\t{m.title}\t{digests[key]}\n"
                for key, m in sorted(rows.items()))
    return store.sha256_hex(s.encode("utf-8"))


def _read_meta(folder: Path) -> dict[str, Any] | None:
    try:
        return json.loads((folder / INDEX_DIR / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def index_folder(md_root: Path, folder: Path, emb: Embedder | RustIndexer) -> bool:
    """(Re)build one manifest folder's index if missing or out of date. Returns True if rebuilt."""
    import numpy as np

    if (md_root / ".pending.json").exists():
        raise ValueError("Interrupted ingest. Retry the add before indexing.")
    rows = store.read_manifest(folder / "manifest.tsv")

    def read(key: str) -> str:
        return store.read_text_maybe_zst(store.contained(md_root, key), rows[key])

    def snapshot() -> dict[str, str]:
        return {key: store.sha256_hex(read(key).encode()) for key in rows}

    def legacy_digests(digests: dict[str, str]) -> dict[str, str]:
        return {key: digests[key] for key, row in rows.items() if not row.md_sha256}

    meta = _read_meta(folder)
    if isinstance(meta, dict) and meta.get("format") == INDEX_FORMAT and meta.get("model") == emb.model:
        current = snapshot()
        try:
            idx = folder / INDEX_DIR
            if (meta.get("signature") == _signature(rows, current)
                    and meta.get("legacy_digests", {}) == legacy_digests(current)
                    and not (idx / ".publishing").exists()
                    and meta.get("chunks_sha256") == store.file_hash(idx / "chunks.tsv")
                    and meta.get("vectors_sha256") == store.file_hash(idx / "vectors.f32")
                    and meta.get("dim") == (HASH_DIM if emb.model == "hash" else 384)):
                return False
        except OSError:
            pass
    dim = HASH_DIM if emb.model == "hash" else 384
    digests = {}
    texts = []
    with tempfile.TemporaryDirectory(prefix=".index-", dir=folder) as tmp:
        tsv = Path(tmp) / "chunks.tsv"
        binary = Path(tmp) / "vectors.f32"
        if isinstance(emb, RustIndexer):
            digests = emb.build(md_root, folder, Path(tmp))
            if set(digests) != set(rows):
                raise ValueError("Documents changed during indexing. Retry the index command.")
        else:
            with tsv.open("wb") as chunks, binary.open("wb") as vectors:
                def flush():
                    if texts:
                        matrix = np.asarray(emb.embed(texts), dtype="<f4")
                        if matrix.shape != (len(texts), dim):
                            raise ValueError("Unexpected embedding dimensions. Check the search model and retry.")
                        vectors.write(matrix.tobytes())
                        texts.clear()

                chunks.write(b"md_path\tstart\tend\n")
                for key, m in sorted(rows.items()):
                    text = read(key)
                    digests[key] = store.sha256_hex(text.encode())
                    lines = store.split_lines(text)
                    path = json.dumps(key) if any(c in key for c in "\r\n\t") else key
                    for start, end in chunk_ranges(text):
                        chunks.write(f"{path}\t{start}\t{end}\n".encode())
                        texts.append(m.title + "\n" + "\n".join(lines[start - 1:end]))
                        if len(texts) == 256:
                            flush()
                flush()
        meta = dict(format=INDEX_FORMAT, dim=dim, model=emb.model, signature=_signature(rows, digests),
                    chunks_sha256=store.file_hash(tsv), vectors_sha256=store.file_hash(binary))
        legacy = legacy_digests(digests)
        if legacy:
            meta["legacy_digests"] = legacy
        with store.Lock(md_root / ".ingest.lock"):
            if ((md_root / ".pending.json").exists() or rows != store.read_manifest(folder / "manifest.tsv")
                    or digests != snapshot()):
                raise ValueError("Documents changed during indexing. Retry the index command.")
            dest = store.contained(folder, INDEX_DIR)
            store.atomic_write(dest / ".publishing", b"")
            store.atomic_write(dest / "chunks.tsv", tsv)
            store.atomic_write(dest / "vectors.f32", binary)
            store.atomic_write(dest / "meta.json", json.dumps(meta).encode())
            (dest / ".publishing").unlink()
    return True


def index_store(md_root: Path, indexer: str = "python") -> tuple[list[str], int]:
    root = md_root.resolve(strict=True)
    with store.Lock(root / ".ingest.lock"):
        store.check_format(root)

    def warn(error: OSError) -> None:
        print(f"docrag-ingest warning: Store scan incomplete. Check permissions and retry. {error}", file=sys.stderr)

    folders = [d for d, _dirs, files in store.walk(root, onerror=warn)
               if len(d.relative_to(root).parts) == 4 and "manifest.tsv" in files]
    emb = embedder(indexer)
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


def refresh_folder(md_root: Path, md_path: str, emb: Embedder | RustIndexer) -> None:
    """Rebuild the index of the version folder holding `md_path` (after an ingest)."""
    root = md_root.resolve()
    folder = root.joinpath(*md_path.split("/")[:4])
    with store.Lock(folder / ".docrag-index.lock"):
        index_folder(root, folder, emb)
