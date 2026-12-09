"""docrag-ingest: add documents to a docrag store and build its search index.

Reads `[paths]` and `search` from the same docrag.toml as the `docrag` client; flags override it.
The Rust `docrag ingest` command runs this (locally, or on the server in server mode) and relies on:
  stdout  {"results": [...]} as JSON (sorted keys)
  exit 0  done, 3 a version exists with different content (pass --replace), 1 any other error
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from . import __version__, store


def _load_config(path: Path | None) -> dict[str, Any]:
    p = path or Path("docrag.toml")
    try:
        with p.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        if path is None:
            return {}
        raise ValueError(f"{p}: not found") from None
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{p}: {e}") from None


def _store_paths(cfg: dict[str, Any], md: Path | None, raw: Path | None) -> tuple[Path, Path]:
    if md is None:
        paths = cfg.get("paths", {})
        if not paths.get("md_dir"):
            raise ValueError("no store given: pass --md, or set [paths] md_dir in docrag.toml")
        md = Path(paths["md_dir"])
        raw = raw or (Path(paths["raw_dir"]) if paths.get("raw_dir") else None)
    return md, raw or md.parent / "raw"


MAX_UNZIPPED = 8 * 1024**3  # refuse zip bombs: at most 8 GB and 20,000 files once unpacked
MAX_MEMBERS = 20_000


def _unzip(zpath: Path, prefix: str, into: Path) -> list[tuple[str, Path]]:
    """A zip is ingested like a folder: each supported member keeps its path inside the zip (under `prefix`)."""
    import zipfile

    out: list[tuple[str, Path]] = []
    with zipfile.ZipFile(zpath) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise ValueError(f"{zpath.name}: too large once unpacked (limits: {MAX_MEMBERS} files, 8 GB)")
        for i in sorted(infos, key=lambda i: i.filename):
            rel = i.filename.replace("\\", "/")
            if rel.startswith("/") or ".." in rel.split("/"):
                raise ValueError(f"invalid file name: {i.filename} (in {zpath.name})")
            if store.ext_lower(rel) not in store.INGEST_EXTS or any(p.startswith(".") for p in rel.split("/")):
                continue  # unsupported types and hidden files such as .DS_Store
            rel = store.clean_rel_name(f"{prefix}{rel}")  # rejects ../ and absolute paths
            dest = into / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(i) as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append((rel, dest))
    return out


def _collect(paths: list[Path], name: str | None, unzip_dir: Path) -> list[tuple[str, Path]]:
    if name is not None and (len(paths) != 1 or not paths[0].is_file()):
        raise ValueError("--name needs exactly one file")
    out: list[tuple[str, Path]] = []
    for p in paths:
        if p.is_file() and store.ext_lower(p.name) == "zip":
            rel = name or p.name
            out.extend(_unzip(p, rel.rsplit("/", 1)[0] + "/" if "/" in rel else "", unzip_dir / str(len(out))))
        elif p.is_file():
            out.append((name or p.name, p))
        elif p.is_dir():
            found = []
            for d, dirs, files in os.walk(p):
                dirs[:] = sorted(x for x in dirs if not store.is_hidden(x))
                for fn in files:
                    if not store.is_hidden(fn) and store.ext_lower(fn) in store.INGEST_EXTS + ("zip",):
                        f = Path(d) / fn
                        found.append((f.relative_to(p).as_posix(), f))
            for rel, f in sorted(found):
                if store.ext_lower(rel) == "zip":
                    out.extend(_unzip(f, rel.rsplit("/", 1)[0] + "/" if "/" in rel else "", unzip_dir / str(len(out))))
                else:
                    out.append((rel, f))
        else:
            raise ValueError(f"not found: {p}")
    return out


def _common(p: argparse.ArgumentParser, *, needs_version: bool) -> None:
    p.add_argument("--md", type=Path, help="Markdown store (default: [paths] md_dir)")
    p.add_argument("--raw", type=Path, help="Originals (default: [paths] raw_dir, else next to --md)")
    p.add_argument("--category", default="docs", choices=list(store.CATEGORIES))
    p.add_argument("--vendor", required=True)
    p.add_argument("--tool", required=True)
    if needs_version:
        p.add_argument("--version", required=True, dest="doc_version", help="Version label, e.g. 1.0 or revB")
    p.add_argument("--no-compress", action="store_true", help="Store plain .md instead of .md.zst")
    p.add_argument("--ocr", action="store_true", help="OCR scanned PDFs")
    p.add_argument("--caption-url", default="", help="Optional: OpenAI-compatible vision model URL for figure captions (off unless given)")
    p.add_argument("--caption-model", default="", help="Vision model name for figure captions")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--index", dest="index", action="store_true", default=None, help="Refresh the search index")
    g.add_argument("--no-index", dest="index", action="store_false", help="Do not touch the search index")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="docrag-ingest", description="Add documents to a docrag store")
    ap.add_argument("--config", type=Path, help="docrag.toml (default: ./docrag.toml if present)")
    ap.add_argument("--version", action="version", version=f"docrag-ingest {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p = sub.add_parser("add", help="Add files, folders or zips (PDF, DOCX, PPTX, XLSX, HTML, CSV, MD, TXT)")
    p.add_argument("paths", nargs="+", type=Path)
    p.add_argument("--name", help="Store a single file under this relative name")
    p.add_argument("--not-latest", action="store_true", help="Add as an older version, not the latest")
    p.add_argument("--replace", action="store_true",
                   help="Replace a version that exists with different content (the old original is archived)")
    _common(p, needs_version=True)

    p = sub.add_parser("index", help="Build or refresh the search index of the whole store")
    p.add_argument("--md", type=Path)

    p = sub.add_parser("onedrive", help="Ingest new files from a OneDrive-synced SharePoint folder")
    p.add_argument("folder", type=Path)
    p.add_argument("--debounce-minutes", type=float, default=10.0, help="Skip files changed in the last N minutes")
    p.add_argument("--source-url-base", default="", help="SharePoint URL of the synced folder, for source_url")
    _common(p, needs_version=False)

    p = sub.add_parser("sharepoint", help="Pull a SharePoint file or folder via Microsoft Graph")
    p.add_argument("url")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--client-id", required=True)
    p.add_argument("--no-backfill", action="store_true", help="Only the current version, not the history")
    _common(p, needs_version=False)
    return ap


def _emit(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False), flush=True)


def run(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    cfg = _load_config(args.config)
    if args.cmd == "index":
        from . import search

        md, _ = _store_paths(cfg, args.md, None)
        rebuilt, fresh = search.index_store(md)
        _emit({"indexed": rebuilt, "up_to_date": fresh})
        return 0

    md, raw = _store_paths(cfg, args.md, args.raw)
    index = bool(cfg.get("search", False)) if args.index is None else args.index
    kw = dict(index=index)
    if getattr(args, "caption_url", ""):
        try:
            import openai  # noqa: F401
        except ImportError:
            raise ValueError("figure captions need the captions extra: pip install 'docrag-ingest[captions]'") from None
    if args.cmd == "add":
        from .ingest import ingest_path

        o = store.IngestOpts(category=args.category, vendor=args.vendor, tool=args.tool, version=args.doc_version,
                             is_latest=not args.not_latest, replace=args.replace, compress=not args.no_compress)
        with tempfile.TemporaryDirectory(prefix="docrag-unzip-") as td:
            results = [ingest_path(md, raw, rel, path, o, ocr=args.ocr, caption_url=args.caption_url,
                                   caption_model=args.caption_model, **kw)
                       for rel, path in _collect(args.paths, args.name, Path(td))]
        _emit({"results": results})
        return 0

    from . import sharepoint

    common = dict(md_root=md, raw_root=raw, category=args.category, vendor=args.vendor, tool=args.tool,
                  compress=not args.no_compress, **kw)
    if args.cmd == "onedrive":
        _emit(sharepoint.sync_onedrive_folder(args.folder, debounce_minutes=args.debounce_minutes,
                                              source_url_base=args.source_url_base, **common))
    else:
        token = sharepoint.device_code_login(args.tenant_id, args.client_id)
        _emit(sharepoint.pull_from_sharepoint(args.url, token=token, backfill=not args.no_backfill, **common))
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run(list(sys.argv[1:] if argv is None else argv))
    except store.ExistsError as exc:
        print(f"docrag-ingest error: {exc}", file=sys.stderr)
        return store.EXIT_EXISTS
    except (OSError, ValueError, ImportError) as exc:
        print(f"docrag-ingest error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
