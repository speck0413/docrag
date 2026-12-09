#!/usr/bin/env python3
"""Minimal (~60 LOC) Docling v2 -> Markdown + PNGs + manifest.tsv builder. Zero server, zero DB."""

from __future__ import annotations

import argparse, hashlib, json, os, re, sys, time
from contextlib import contextmanager
from pathlib import Path
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc import ImageRefMode

EXTS = {".pdf", ".html", ".htm", ".docx", ".pptx", ".xlsx", ".csv", ".md"}
PRIO = {"feedback": 3.0, "internal": 2.0, "docs": 1.0, "src": 1.0}


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """NFS-safe write: write temp file in same dir, fsync, then atomic os.replace()."""
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _atomic_write(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


@contextmanager
def _nfs_lock(md_root: Path, timeout_s: float = 30.0):
    """NFS-safe writer lock via atomic mkdir (works even when fcntl/flock is disabled on NFS)."""
    lock_dir = md_root / ".ingest.lock"
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            lock_dir.mkdir()
            break
        except FileExistsError:
            if time.monotonic() > deadline:
                raise TimeoutError(f"Timed out waiting for writer lock {lock_dir}")
            time.sleep(0.25)
    try:
        yield
    finally:
        try:
            lock_dir.rmdir()
        except OSError:
            pass


def convert_all(
    src: Path,
    md_root: Path,
    cat: str,
    vendor: str,
    tool: str,
    ver: str,
    ocr: bool,
    compress: bool = True,
    pg_dsn: str = "",
    visibility: str = "public",
    allow_users: list[str] | None = None,
    allow_groups: list[str] | None = None,
    pg_user: str = "ingest",
    pg_role: str = "writer",
) -> None:
    import zstandard as zstd

    if pg_dsn:
        from docrag.pg_store import init_schema, pg_upsert_doc

        init_schema(pg_dsn)

    md_root.mkdir(parents=True, exist_ok=True)
    with _nfs_lock(md_root):
        state_p = md_root / ".state.json"
        state = json.loads(state_p.read_text()) if state_p.is_file() else {}
        files = [src] if src.is_file() else sorted(p for p in src.rglob("*") if p.is_file() and p.suffix.lower() in EXTS)

        pdf_opts = PdfPipelineOptions(do_ocr=ocr, do_table_structure=True, generate_picture_images=True)
        pdf_opts.table_structure_options.mode = TableFormerMode.FAST
        conv = None
        cctx = zstd.ZstdCompressor(level=3) if compress else None

        for f in files:
            rel_in = f.name if src.is_file() else f.relative_to(src).as_posix()
            sub = Path(cat) / rel_in if cat in ("feedback", "internal") else Path(cat) / vendor / tool / ver / rel_in
            out_md = (md_root / sub).with_suffix(".md.zst" if compress else ".md")
            sha = hashlib.sha256(f.read_bytes()).hexdigest()
            key = out_md.relative_to(md_root).as_posix()
            if not pg_dsn and state.get(key, {}).get("sha") == sha and out_md.is_file():
                continue

            out_md.parent.mkdir(parents=True, exist_ok=True)
            if f.suffix.lower() == ".md":
                text = f.read_text(encoding="utf-8", errors="replace")
            else:
                conv = conv or DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_opts)})
                doc = conv.convert(str(f)).document
                text = doc.export_to_markdown(image_mode=ImageRefMode.PLACEHOLDER)
                figs = []
                for i, pic in enumerate(getattr(doc, "pictures", []) or [], 1):
                    img = pic.get_image(doc) if hasattr(pic, "get_image") else None
                    if img and img.size[0] >= 96 and img.size[1] >= 96:
                        adir = out_md.parent / f"{f.stem}_assets"
                        adir.mkdir(parents=True, exist_ok=True)
                        img.save(adir / f"fig_{i:03d}.png", format="PNG")
                        cap = (pic.caption_text(doc) if hasattr(pic, "caption_text") else "") or ""
                        figs.append(f"![{cap or f'fig_{i:03d}'}]({adir.name}/fig_{i:03d}.png)")
                if figs:
                    text += "\n\n## Figures\n" + "\n".join(figs) + "\n"

            if pg_dsn:
                pg_path = sub.with_suffix(".md").as_posix()
                pg_upsert_doc(
                    pg_dsn,
                    path=pg_path,
                    body_md=text,
                    category=cat,
                    vendor=vendor,
                    tool=tool,
                    version=ver,
                    visibility=visibility,
                    allowed_users=allow_users or [],
                    allowed_groups=allow_groups or [],
                    user=pg_user,
                    role=pg_role,
                )
                print(f"upserted (postgres): {pg_path}")
                continue

            if cctx is not None:
                _atomic_write_bytes(out_md, cctx.compress(text.encode("utf-8")))
            else:
                _atomic_write(out_md, text)
            heads = [m.group(2).strip() for l in text.splitlines() if (m := re.match(r"^(#{1,3})\s+(.+)$", l.strip()))]
            state[key] = {"sha": sha, "cat": cat, "vendor": vendor, "tool": tool, "ver": ver, "title": (heads[0] if heads else f.stem)[:100], "heads": " | ".join(heads[:8])}
            print(f"converted: {key}")

        if not pg_dsn:
            _atomic_write(state_p, json.dumps(state, indent=2))
            rows = ["doc_id\tpriority\tcategory\tvendor\ttool\tversion\tmd_path\traw_path\ttitle\theadings"]
            for i, (k, v) in enumerate(sorted(state.items()), 1):
                rows.append(f"{i}\t{PRIO.get(v['cat'], 1.0):.1f}\t{v['cat']}\t{v['vendor']}\t{v['tool']}\t{v['ver']}\t{k}\t{k}\t{v['title']}\t{v['heads']}")
            _atomic_write(md_root / "manifest.tsv", "\n".join(rows) + "\n")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("source", type=Path, help="File or directory to ingest")
    ap.add_argument("--md", type=Path, default=Path("md"), help="Output Markdown store")
    ap.add_argument("--category", default="docs", choices=["docs", "src", "internal", "feedback"])
    ap.add_argument("--vendor", default="general")
    ap.add_argument("--tool", default="general")
    ap.add_argument("--version", default="latest")
    ap.add_argument("--ocr", action="store_true")
    ap.add_argument("--no-compress", action="store_true", help="Write plain .md instead of .md.zst")
    ap.add_argument("--pg-dsn", default="", help="Optional PostgreSQL DSN to ingest directly into Postgres")
    ap.add_argument("--visibility", default="public", choices=["public", "private"])
    ap.add_argument("--allow-user", action="append", default=[])
    ap.add_argument("--allow-group", action="append", default=[])
    ap.add_argument("--pg-user", default="ingest")
    ap.add_argument("--pg-role", default="writer")
    a = ap.parse_args()
    convert_all(
        a.source, a.md, a.category, a.vendor, a.tool, a.version, a.ocr,
        compress=not a.no_compress, pg_dsn=a.pg_dsn, visibility=a.visibility,
        allow_users=a.allow_user, allow_groups=a.allow_group, pg_user=a.pg_user, pg_role=a.pg_role,
    )
