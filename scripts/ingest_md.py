#!/usr/bin/env python3
"""Docling v2 ingest pipeline:
- Immutable read-only originals at raw/{vendor}/{tool}/v{ver}-{sha12}/<filename>
- zstd-3 Markdown at md/{category}/{vendor}/{tool}/v{ver}/<stem>.md.zst
- Per-folder manifest.tsv (root holds only top-level directories, never leaks locked folders)
- TableFormerMode.ACCURATE for PDFs
- Docling provenance page markers (<!-- page: N -->) + inline figure links ![fig_NNN (p.N): ...](...)
- Optional ingest-only figure captioning (--vlm-url / --vlm-model, max_tokens=2048, marked unverified)
- Safe upload/replace semantics (same hash = no-op; different hash requires --replace, archives old original)
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import os
import re
import shutil
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc import ImageRefMode

from docrag.memdb import parse_manifest_tsv, write_folder_manifest
from docrag.pg_store import PRIO, init_schema, pg_upsert_doc
from docrag.vision import caption_figure_at_ingest

EXTS = {".pdf", ".html", ".htm", ".docx", ".pptx", ".xlsx", ".csv", ".md", ".txt"}


def _norm_ver(ver: str) -> str:
    t = ver.strip()
    return t if t.lower().startswith("v") else f"v{t}"


def _docling_version() -> str:
    try:
        return importlib.metadata.version("docling")
    except Exception:
        return "2.x"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


@contextmanager
def _nfs_lock(md_root: Path, timeout_s: float = 30.0):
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


def _export_md_with_pages_and_figures(
    doc: Any,
    *,
    stem: str,
    out_dir: Path,
    vlm_url: str = "",
    vlm_model: str = "",
) -> str:
    """Export Markdown with <!-- page: N --> provenance markers and inline figure links + optional captions."""
    md = doc.export_to_markdown(image_mode=ImageRefMode.PLACEHOLDER)

    # Extract page numbers from Docling items to insert <!-- page: N --> markers where pages advance
    page_blocks: list[tuple[int, str]] = []
    try:
        seen_pages: set[int] = set()
        for item, _lvl in doc.iterate_items():
            prov = getattr(item, "prov", None) or []
            if prov:
                pno = getattr(prov[0], "page_no", 0) or 0
                txt = (getattr(item, "text", "") or "").strip()
                if pno > 0 and pno not in seen_pages and len(txt) >= 12:
                    seen_pages.add(pno)
                    page_blocks.append((pno, txt[:48]))
    except Exception:
        pass

    for pno, anchor in page_blocks:
        idx = md.find(anchor)
        if idx != -1:
            line_start = md.rfind("\n", 0, idx)
            insert_at = 0 if line_start == -1 else line_start + 1
            marker = f"<!-- page: {pno} -->\n"
            if marker not in md[max(0, insert_at - 32):insert_at + 32]:
                md = md[:insert_at] + marker + md[insert_at:]

    # Extract figures and replace <!-- image --> placeholders inline with ![fig_NNN (p.N): cap](assets/fig_NNN.png)
    figs_md: list[str] = []
    for i, pic in enumerate(getattr(doc, "pictures", []) or [], 1):
        img = pic.get_image(doc) if hasattr(pic, "get_image") else None
        if not (img and img.size[0] >= 96 and img.size[1] >= 96):
            figs_md.append("")
            continue
        adir = out_dir / f"{stem}_assets"
        adir.mkdir(parents=True, exist_ok=True)
        fig_path = adir / f"fig_{i:03d}.png"
        img.save(fig_path, format="PNG")

        prov = getattr(pic, "prov", None) or []
        pno = getattr(prov[0], "page_no", 0) if prov else 0
        raw_cap = (pic.caption_text(doc) if hasattr(pic, "caption_text") else "") or ""
        raw_cap = " ".join(raw_cap.split())
        label = f"fig_{i:03d} (p.{pno})" if pno > 0 else f"fig_{i:03d}"
        alt = f"{label}: {raw_cap}" if raw_cap else label
        block = f"![{alt}]({adir.name}/fig_{i:03d}.png)"
        if vlm_url and vlm_model:
            try:
                cap_block = caption_figure_at_ingest(
                    fig_path, base_url=vlm_url, model=vlm_model, source_page=pno, existing_caption=raw_cap, max_tokens=2048
                )
                block = f"{block}\n{cap_block}"
            except Exception as exc:
                block = f"{block}\n> [figure caption failed: {exc}]"
        figs_md.append(block)

    # Replace inline <!-- image --> placeholders in order; append any remaining figures cleanly
    remaining: list[str] = []
    for block in figs_md:
        if not block:
            continue
        if "<!-- image -->" in md:
            md = md.replace("<!-- image -->", block, 1)
        else:
            remaining.append(block)
    if remaining:
        md += "\n\n## Figures\n" + "\n\n".join(remaining) + "\n"
    return md


def ingest_files(
    source: Path,
    *,
    md_root: Path,
    raw_root: Path | None = None,
    category: str = "docs",
    vendor: str = "general",
    tool: str = "general",
    version: str = "v1.0",
    is_latest: bool = True,
    replace: bool = False,
    ocr: bool = False,
    compress: bool = True,
    pg_dsn: str = "",
    vlm_url: str = "",
    vlm_model: str = "",
    source_url: str = "",
    source_version: str = "",
) -> list[dict[str, Any]]:
    import zstandard as zstd

    ver = _norm_ver(version)
    dl_ver = _docling_version()
    raw_dir = raw_root or (md_root.parent / "raw")
    archive_dir = md_root.parent / "archive"

    if pg_dsn:
        init_schema(pg_dsn)

    md_root.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    with _nfs_lock(md_root):
        folder_dir = md_root / category
        folder_dir.mkdir(parents=True, exist_ok=True)
        mp = folder_dir / "manifest.tsv"
        rows = parse_manifest_tsv(mp.read_text(encoding="utf-8")) if mp.is_file() else {}

        files = [source] if source.is_file() else sorted(p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in EXTS)

        pdf_opts = PdfPipelineOptions(do_ocr=ocr, do_table_structure=True, generate_picture_images=True)
        pdf_opts.table_structure_options.mode = TableFormerMode.ACCURATE
        conv = None
        cctx = zstd.ZstdCompressor(level=3) if compress else None

        for f in files:
            data = f.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            sha12 = sha[:12]

            rel_in = f.name if source.is_file() else f.relative_to(source).as_posix()
            md_sub = Path(category) / ver / rel_in if category in ("feedback", "internal") else Path(category) / vendor / tool / ver / rel_in
            if f.suffix.lower() in (".md", ".csv", ".txt"):
                out_md = (md_root / md_sub).with_name(f.name + (".zst" if compress else ""))
            else:
                out_md = (md_root / md_sub).with_suffix(".md.zst" if compress else ".md")
            md_rel = out_md.relative_to(md_root).as_posix()

            old_raw: str | None = None
            if not pg_dsn and md_rel in rows:
                ex = rows[md_rel]
                if ex["raw_sha256"] == sha and out_md.is_file():
                    res = {"status": "already_ingested", "path": md_rel, "raw_path": ex["raw_path"], "version": ver, "raw_sha256": sha}
                    results.append(res)
                    print(f"already_ingested: {md_rel}")
                    continue
                if not replace:
                    if sys.stdin.isatty():
                        ans = input(f"{ver} already exists for {f.name} — replace it? [y/N]: ").strip().lower()
                        if ans not in ("y", "yes"):
                            raise ValueError(f"{ver} already exists — aborted")
                    else:
                        raise ValueError(f"{ver} already exists for {md_rel} with a different hash; pass --replace to overwrite")
                old_raw = ex["raw_path"]

            # Save immutable read-only original: raw/{vendor}/{tool}/v{ver}-{sha12}/<filename>
            raw_sub = Path(category) / f"{ver}-{sha12}" if category in ("feedback", "internal") else Path(vendor) / tool / f"{ver}-{sha12}"
            raw_dest = raw_dir / raw_sub / f.name
            raw_dest.parent.mkdir(parents=True, exist_ok=True)
            if not raw_dest.exists():
                raw_dest.write_bytes(data)
                os.chmod(raw_dest, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            raw_rel = (Path("raw") / raw_sub / f.name).as_posix()

            # Convert to Markdown + page markers + inline figures
            out_md.parent.mkdir(parents=True, exist_ok=True)
            if f.suffix.lower() in (".md", ".csv", ".txt"):
                text = data.decode("utf-8", errors="replace")
            else:
                conv = conv or DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_opts)})
                doc = conv.convert(str(f)).document
                text = _export_md_with_pages_and_figures(
                    doc, stem=f.stem, out_dir=out_md.parent, vlm_url=vlm_url, vlm_model=vlm_model
                )

            if pg_dsn:
                pg_path = md_sub.with_suffix(".md").as_posix()
                res = pg_upsert_doc(
                    pg_dsn, path=pg_path, raw_path=raw_rel, raw_sha256=sha, body_md=text,
                    category=category, vendor=vendor, tool=tool, version=ver,
                    is_latest=is_latest, replace=replace, docling_version=dl_ver,
                    source_url=source_url, source_version=source_version,
                )
                results.append(res)
                print(f"upserted (postgres): {pg_path}")
                continue

            if cctx is not None:
                _atomic_write_bytes(out_md, cctx.compress(text.encode("utf-8")))
            else:
                _atomic_write_bytes(out_md, text.encode("utf-8"))

            if is_latest:
                for om in rows.values():
                    if om["category"] == category and om["vendor"] == vendor and om["tool"] == tool and om["version"] != ver:
                        om["is_latest"] = False

            heads = [m.group(2).strip() for l in text.splitlines() if (m := re.match(r"^(#{1,3})\s+(.+)$", l.strip()))]
            rows[md_rel] = {
                "md_path": md_rel, "raw_path": raw_rel, "raw_sha256": sha,
                "category": category, "vendor": vendor, "tool": tool, "version": ver,
                "is_latest": is_latest, "priority": PRIO.get(category, 1.0),
                "docling_version": dl_ver, "source_url": source_url, "source_version": source_version,
                "title": (heads[0] if heads else f.stem)[:120], "headings": " | ".join(heads[:10]),
            }
            write_folder_manifest(folder_dir, rows)

            # On replace: move old original dir to archive/ (read-only, never searched)
            if old_raw and old_raw != raw_rel:
                stripped = old_raw[4:] if old_raw.startswith("raw/") else old_raw
                old_file = raw_dir / stripped
                if old_file.parent.is_dir():
                    arch_dest = archive_dir / old_file.parent.relative_to(raw_dir)
                    arch_dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(old_file.parent), str(arch_dest))

            res = {"status": "ingested", "path": md_rel, "raw_path": raw_rel, "version": ver, "is_latest": is_latest, "raw_sha256": sha}
            results.append(res)
            print(f"converted: {md_rel}")

    return results


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("source", type=Path, help="File or directory to ingest")
    ap.add_argument("--md", type=Path, default=Path("md"), help="Output Markdown store")
    ap.add_argument("--raw", type=Path, default=None, help="Immutable originals directory (default: sibling raw/)")
    ap.add_argument("--category", default="docs", choices=["docs", "src", "internal", "feedback"])
    ap.add_argument("--vendor", default="general")
    ap.add_argument("--tool", default="general")
    ap.add_argument("--version", required=True, help="Explicit version label (e.g. 1.0 or v1.0)")
    ap.add_argument("--not-latest", action="store_true")
    ap.add_argument("--replace", action="store_true")
    ap.add_argument("--ocr", action="store_true")
    ap.add_argument("--no-compress", action="store_true")
    ap.add_argument("--pg-dsn", default="")
    ap.add_argument("--vlm-url", default="", help="Optional OpenAI-compatible VLM URL for ingest-only figure captions")
    ap.add_argument("--vlm-model", default="", help="Optional VLM model name for ingest-only figure captions")
    ap.add_argument("--source-url", default="")
    ap.add_argument("--source-version", default="")
    a = ap.parse_args()
    ingest_files(
        a.source, md_root=a.md, raw_root=a.raw, category=a.category, vendor=a.vendor,
        tool=a.tool, version=a.version, is_latest=not a.not_latest, replace=a.replace,
        ocr=a.ocr, compress=not a.no_compress, pg_dsn=a.pg_dsn,
        vlm_url=a.vlm_url, vlm_model=a.vlm_model,
        source_url=a.source_url, source_version=a.source_version,
    )
