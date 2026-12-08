"""Hardened embedded LanceDB store over canonical Docling Markdown files.

Key properties:
- Indexes canonical `md/` files (disposable/rebuildable without re-running Docling)
- Stores heading-aware chunks with exact line ranges (`line_start`, `line_end`)
- Native Tantivy BM25 FTS + vector ANN + exact-identifier guard (fixes RRF dilution)
- Taxonomy pre-filtering (`vendor`, `tool`, `version`, `category`) + priority boost
- File-locked writes + `optimize()` compaction + single-file `.tar.zst` export/restore
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock

from .embed import DEFAULT_EMBED_MODEL, get_embedder

TABLE_NAME = "chunks"
SCHEMA_VERSION = 1

# Regex for exact technical identifiers (register names, snake_case, error codes, part numbers)
_IDENT_RE = re.compile(
    r"\b(?:[A-Z][A-Z0-9_]{2,}|[a-z]+_[a-z0-9_]+|0x[0-9a-fA-F]+|[A-Z]{2,}[0-9]{2,}[A-Z0-9-]*)\b"
)


@dataclass
class ChunkRecord:
    chunk_id: str
    doc_id: int
    chunk_ord: int
    priority: float
    category: str
    vendor: str
    tool: str
    version: str
    md_path: str
    raw_path: str
    title: str
    locator: str
    line_start: int
    line_end: int
    text: str
    contextual_text: str


def chunk_markdown(
    md_text: str,
    *,
    doc_id: int,
    priority: float,
    category: str,
    vendor: str,
    tool: str,
    version: str,
    md_path: str,
    raw_path: str,
    title: str,
    max_chars: int = 1600,
    overlap_lines: int = 3,
) -> list[ChunkRecord]:
    """Heading-aware Markdown chunker preserving exact line numbers and tables."""
    lines = md_text.splitlines()
    heading_stack: list[tuple[int, str]] = []
    chunks: list[ChunkRecord] = []

    buf_lines: list[tuple[int, str]] = []
    buf_chars = 0

    def flush() -> None:
        nonlocal buf_lines, buf_chars
        if not buf_lines:
            return
        body = "\n".join(line for _, line in buf_lines).strip()
        if not body:
            buf_lines = []
            buf_chars = 0
            return
        locator = " > ".join(h for _, h in heading_stack) or title
        ord_idx = len(chunks) + 1
        ctx = f"[{vendor}/{tool}/{version} | {category}] {title} — {locator}\n{body}"
        chunks.append(
            ChunkRecord(
                chunk_id=f"D:{doc_id}#{ord_idx}",
                doc_id=doc_id,
                chunk_ord=ord_idx,
                priority=priority,
                category=category,
                vendor=vendor,
                tool=tool,
                version=version,
                md_path=md_path,
                raw_path=raw_path,
                title=title,
                locator=locator,
                line_start=buf_lines[0][0],
                line_end=buf_lines[-1][0],
                text=body,
                contextual_text=ctx,
            )
        )
        # Keep small overlap for continuity
        buf_lines = buf_lines[-overlap_lines:] if overlap_lines > 0 else []
        buf_chars = sum(len(l) + 1 for _, l in buf_lines)

    in_code = False
    for line_no, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("<!-- docrag:"):
            continue
        if stripped.startswith("```"):
            in_code = not in_code

        if not in_code:
            m = re.match(r"^(#{1,4})\s+(.+)$", stripped)
            if m:
                flush()
                buf_lines = []
                buf_chars = 0
                level = len(m.group(1))
                htext = m.group(2).strip()
                heading_stack = [(lvl, t) for lvl, t in heading_stack if lvl < level]
                heading_stack.append((level, htext))
                buf_lines.append((line_no, line))
                buf_chars += len(line) + 1
                continue

        buf_lines.append((line_no, line))
        buf_chars += len(line) + 1
        # Never split mid-code-block or mid-markdown-table if avoidable
        is_table_row = stripped.startswith("|")
        if buf_chars >= max_chars and not in_code and not is_table_row:
            flush()

    flush()
    return chunks


def build_index(
    md_root: Path,
    db_dir: Path,
    *,
    embed_model: str = DEFAULT_EMBED_MODEL,
    batch_size: int = 32,
) -> dict[str, Any]:
    """Build or rebuild the hardened LanceDB index from canonical `md/` + `manifest.tsv`."""
    import lancedb
    import pyarrow as pa
    from lancedb.index import FTS

    t0 = time.perf_counter()
    manifest_path = md_root / "manifest.tsv"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing {manifest_path}; run `docrag convert` first.")

    db_dir.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(db_dir / ".write.lock"))

    all_chunks: list[ChunkRecord] = []
    lines = manifest_path.read_text(encoding="utf-8").splitlines()
    for row in lines[1:]:
        parts = row.split("\t")
        if len(parts) < 9:
            continue
        doc_id = int(parts[0])
        priority = float(parts[1])
        category, vendor, tool, version, md_rel, raw_rel, title = parts[2:9]
        md_file = md_root / md_rel
        if not md_file.is_file():
            continue
        md_text = md_file.read_text(encoding="utf-8", errors="replace")
        all_chunks.extend(
            chunk_markdown(
                md_text,
                doc_id=doc_id,
                priority=priority,
                category=category,
                vendor=vendor,
                tool=tool,
                version=version,
                md_path=md_rel,
                raw_path=raw_rel,
                title=title,
            )
        )

    embedder = get_embedder(embed_model)
    vectors = embedder.embed_passages(
        [c.contextual_text for c in all_chunks], batch_size=batch_size
    )

    schema = pa.schema(
        [
            pa.field("chunk_id", pa.string()),
            pa.field("doc_id", pa.int64()),
            pa.field("chunk_ord", pa.int32()),
            pa.field("priority", pa.float32()),
            pa.field("category", pa.string()),
            pa.field("vendor", pa.string()),
            pa.field("tool", pa.string()),
            pa.field("version", pa.string()),
            pa.field("md_path", pa.string()),
            pa.field("raw_path", pa.string()),
            pa.field("title", pa.string()),
            pa.field("locator", pa.string()),
            pa.field("line_start", pa.int32()),
            pa.field("line_end", pa.int32()),
            pa.field("text", pa.string()),
            pa.field("contextual_text", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), embedder.dim)),
        ]
    )

    rows = [
        {
            "chunk_id": c.chunk_id,
            "doc_id": c.doc_id,
            "chunk_ord": c.chunk_ord,
            "priority": c.priority,
            "category": c.category,
            "vendor": c.vendor,
            "tool": c.tool,
            "version": c.version,
            "md_path": c.md_path,
            "raw_path": c.raw_path,
            "title": c.title,
            "locator": c.locator,
            "line_start": c.line_start,
            "line_end": c.line_end,
            "text": c.text,
            "contextual_text": c.contextual_text,
            "vector": vec,
        }
        for c, vec in zip(all_chunks, vectors, strict=True)
    ]

    with lock:
        db = lancedb.connect(str(db_dir))
        table = db.create_table(TABLE_NAME, data=rows, schema=schema, mode="overwrite")
        table.create_fts_index("contextual_text", replace=True)
        table.optimize()

        meta = {
            "schema_version": SCHEMA_VERSION,
            "embed_model": embed_model,
            "embed_dim": embedder.dim,
            "docs": len({c.doc_id for c in all_chunks}),
            "chunks": len(all_chunks),
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        (db_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    elapsed = time.perf_counter() - t0
    meta["elapsed_s"] = round(elapsed, 2)
    return meta


def search_index(
    db_dir: Path,
    query: str,
    *,
    top_k: int = 8,
    vendor: str | None = None,
    tool: str | None = None,
    version: str | None = None,
    category: str | None = None,
    bm25_only: bool = False,
    rrf_k: int = 60,
) -> list[dict[str, Any]]:
    """Hybrid BM25 + Vector search (or pure BM25 FTS when no vectors exist) with exact-identifier guard."""
    import lancedb

    meta_path = db_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    db = lancedb.connect(str(db_dir))
    table = db.open_table(TABLE_NAME)
    has_vectors = "vector" in table.schema.names and bool(meta.get("embed_model"))

    clauses: list[str] = []
    for col, val in [("vendor", vendor), ("tool", tool), ("version", version), ("category", category)]:
        if val:
            safe = val.replace("'", "''")
            clauses.append(f"{col} = '{safe}'")
    where = " AND ".join(clauses) if clauses else None

    fetch_k = max(top_k * 4, 30)

    # 1. BM25 FTS pass
    fts_q = table.search(query, query_type="fts")
    if where:
        fts_q = fts_q.where(where)
    try:
        fts_rows = fts_q.limit(fetch_k).to_list()
    except Exception:
        fts_rows = []

    # 2. Vector pass (only if vectors exist and not bm25_only)
    vec_rows: list[dict[str, Any]] = []
    if not bm25_only and has_vectors:
        embedder = get_embedder(meta["embed_model"])
        qvec = embedder.embed_query(query)
        vec_q = table.search(qvec, query_type="vector")
        if where:
            vec_q = vec_q.where(where)
        vec_rows = vec_q.limit(fetch_k).to_list()

    # 3. RRF merge + exact-identifier guard + priority boost
    idents = _IDENT_RE.findall(query)
    scored: dict[str, tuple[float, dict[str, Any]]] = {}

    for rank, r in enumerate(fts_rows, 1):
        cid = r["chunk_id"]
        s = 1.0 / (rrf_k + rank)
        # Exact-identifier guard: prevent vector neighbors from diluting literal identifier hits
        if idents:
            hay = r["contextual_text"]
            hits = sum(1 for tok in idents if tok in hay)
            if hits > 0:
                s += 0.05 * (hits / len(idents))
        scored[cid] = (s, r)

    for rank, r in enumerate(vec_rows, 1):
        cid = r["chunk_id"]
        s = 1.0 / (rrf_k + rank)
        prev_s, prev_r = scored.get(cid, (0.0, r))
        scored[cid] = (prev_s + s, prev_r)

    # Apply subtle priority tier boost (feedback > internal > docs)
    ranked = []
    for cid, (s, r) in scored.items():
        prio_bonus = 0.005 * (float(r["priority"]) - 1.0)
        final_score = s + prio_bonus
        ranked.append(
            {
                "cite": r["chunk_id"],
                "score": round(final_score, 5),
                "vendor": r["vendor"],
                "tool": r["tool"],
                "version": r["version"],
                "category": r["category"],
                "md_path": r["md_path"],
                "lines": f"{r['line_start']}-{r['line_end']}",
                "title": r["title"],
                "locator": r["locator"],
                "snippet": r["text"][:450],
            }
        )

    ranked.sort(key=lambda x: x["score"], reverse=True)
    return ranked[:top_k]


def export_snapshot(db_dir: Path, out_file: Path) -> dict[str, Any]:
    """Compact LanceDB and pack into a single portable `.tar.zst` archive with SHA-256."""
    import lancedb
    import zstandard as zstd

    lock = FileLock(str(db_dir / ".write.lock"))
    with lock:
        db = lancedb.connect(str(db_dir))
        if TABLE_NAME in db.table_names():
            db.open_table(TABLE_NAME).optimize()

        out_file.parent.mkdir(parents=True, exist_ok=True)
        cctx = zstd.ZstdCompressor(level=3)
        with out_file.open("wb") as raw_out, cctx.stream_writer(raw_out) as zout:
            with tarfile.open(fileobj=zout, mode="w|") as tar:
                for p in sorted(db_dir.rglob("*")):
                    if p.name == ".write.lock":
                        continue
                    tar.add(p, arcname=p.relative_to(db_dir).as_posix())

    sha = hashlib.sha256(out_file.read_bytes()).hexdigest()
    (out_file.with_suffix(out_file.suffix + ".sha256")).write_text(f"{sha}  {out_file.name}\n")
    return {"path": str(out_file), "bytes": out_file.stat().st_size, "sha256": sha}


def restore_snapshot(snapshot_file: Path, target_db_dir: Path) -> dict[str, Any]:
    """Verify SHA-256 (if present) and atomically restore a `.tar.zst` LanceDB snapshot."""
    import zstandard as zstd

    sha_file = snapshot_file.with_suffix(snapshot_file.suffix + ".sha256")
    if sha_file.is_file():
        expected = sha_file.read_text().strip().split()[0]
        actual = hashlib.sha256(snapshot_file.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"Snapshot checksum mismatch: expected {expected}, got {actual}")

    target_db_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".docrag-restore-", dir=target_db_dir.parent))
    try:
        dctx = zstd.ZstdDecompressor()
        with snapshot_file.open("rb") as raw_in, dctx.stream_reader(raw_in) as zin:
            with tarfile.open(fileobj=zin, mode="r|") as tar:
                tar.extractall(path=tmp_dir, filter="data")
        if target_db_dir.exists():
            backup = target_db_dir.with_name(target_db_dir.name + ".old")
            if backup.exists():
                shutil.rmtree(backup)
            target_db_dir.rename(backup)
            tmp_dir.rename(target_db_dir)
            shutil.rmtree(backup)
        else:
            tmp_dir.rename(target_db_dir)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    meta = json.loads((target_db_dir / "meta.json").read_text(encoding="utf-8"))
    return {"restored_to": str(target_db_dir), "meta": meta}
