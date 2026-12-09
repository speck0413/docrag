"""Thin Python CLI for docrag — 100% command parity with the pure-Rust `docrag` binary.

Supports local/NFS (.md / .md.zst), remote HTTP, and PostgreSQL (LZ4 + pg_trgm + RLS).
All commands accept single or batch arguments and are unlimited by default.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

from .ingest import convert_corpus
from .pg_store import init_schema, pg_find, pg_grep, pg_ls, pg_read, pg_sources, pg_stat, pg_upsert_doc
from .server import run_server


def _load_cfg(cfg_path: Path | None) -> dict:
    p = cfg_path or Path("docrag.toml")
    if p.is_file():
        with p.open("rb") as f:
            return tomllib.load(f)
    return {}


def _remote_post(server_url: str, path: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        server_url.rstrip("/") + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _remote_get(server_url: str, path: str) -> dict:
    with urllib.request.urlopen(server_url.rstrip("/") + path, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _read_text_maybe_zst(path: Path) -> str:
    if path.suffix.lower() == ".zst":
        import zstandard as zstd

        return zstd.ZstdDecompressor().decompress(path.read_bytes()).decode("utf-8", errors="replace")
    return path.read_text(encoding="utf-8", errors="replace")


def _infer_meta(rel: str) -> tuple[str, str, str, str]:
    parts = rel.lstrip("/").split("/")
    if parts and parts[0] in ("feedback", "internal"):
        return (parts[0], "general", "general", "latest")
    if len(parts) >= 4 and parts[0] in ("docs", "src"):
        return (parts[0], parts[1], parts[2], parts[3])
    return ("docs", "general", "general", "latest")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docrag", description="Zero-DB documentation filesystem CLI (local/NFS, remote HTTP, Postgres)")
    parser.add_argument("--config", type=Path, default=None, help="Path to docrag.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("ls", help="List directories and files (like `ls`, single or batch)")
    p_ls.add_argument("subdirs", nargs="*")
    p_ls.add_argument("--md", type=Path, default=Path("corpus/md"))

    p_stat = sub.add_parser("stat", help="Show provenance metadata (vendor, tool, version, is_latest, lines, sha256)")
    p_stat.add_argument("paths", nargs="+")
    p_stat.add_argument("--md", type=Path, default=Path("corpus/md"))

    p_grep = sub.add_parser("grep", help="Regex grep (1+ batched patterns, unlimited by default, targets latest)")
    p_grep.add_argument("patterns", nargs="+")
    p_grep.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_grep.add_argument("--subdir", default="")
    p_grep.add_argument("--vendor", default=None)
    p_grep.add_argument("--tool", default=None)
    p_grep.add_argument("--version", default=None)
    p_grep.add_argument("--all-versions", action="store_true")
    p_grep.add_argument("-l", "--files-with-matches", action="store_true")
    p_grep.add_argument("-c", "--count", action="store_true")
    p_grep.add_argument("-C", "--context", type=int, default=0)
    p_grep.add_argument("--per-file", type=int, default=0)
    p_grep.add_argument("-n", "--max-count", type=int, default=0)

    p_read = sub.add_parser("read", help="Read 1+ files or line ranges (path:start-end; EOF by default)")
    p_read.add_argument("specs", nargs="+")
    p_read.add_argument("--start", type=int, default=1)
    p_read.add_argument("--end", type=int, default=0)
    p_read.add_argument("--md", type=Path, default=Path("corpus/md"))

    p_src = sub.add_parser("sources", help="List indexed corpora")
    p_src.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_src.add_argument("--filter", default="")
    p_src.add_argument("--json", action="store_true")

    p_find = sub.add_parser("find", help="Find files by 1+ path/title substrings")
    p_find.add_argument("queries", nargs="+")
    p_find.add_argument("--md", type=Path, default=Path("corpus/md"))

    p_img = sub.add_parser("image", help="Resolve or fetch raw figure PNGs so the AI inspects them directly")
    p_img.add_argument("images", nargs="+")
    p_img.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_img.add_argument("-o", "--out-dir", type=Path, default=None)

    p_up = sub.add_parser("upload", aliases=["submit"], help="Upload docs with required metadata (disabled unless allow_upload = true)")
    p_up.add_argument("sources", nargs="*", type=Path)
    p_up.add_argument("--name", default=None)
    p_up.add_argument("--text", default=None)
    p_up.add_argument("--category", default="docs", choices=["docs", "src", "internal", "feedback"])
    p_up.add_argument("--vendor", required=True)
    p_up.add_argument("--tool", required=True)
    p_up.add_argument("--version", required=True)
    p_up.add_argument("--not-latest", action="store_true")
    p_up.add_argument("--user", default="agent")
    p_up.add_argument("--visibility", default="public", choices=["public", "private"])
    p_up.add_argument("--allow-user", action="append", default=[])
    p_up.add_argument("--allow-group", action="append", default=[])
    p_up.add_argument("--raw", type=Path, default=Path("corpus/raw"))
    p_up.add_argument("--md", type=Path, default=Path("corpus/md"))

    p_idb = sub.add_parser("init-db", help="Initialize PostgreSQL schema (pg_trgm, LZ4 TOAST, RLS)")
    p_idb.add_argument("--dsn", default=None)

    p_conv = sub.add_parser("convert", help="Convert raw docs -> canonical md/ + extracted PNGs via Docling v2")
    p_conv.add_argument("--raw", type=Path, default=Path("corpus/raw"))
    p_conv.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_conv.add_argument("--force", action="store_true")
    p_conv.add_argument("--ocr", action="store_true")

    p_srv = sub.add_parser("serve", help="Run collaborative multi-user HTTP server")
    p_srv.add_argument("--raw", type=Path, default=Path("corpus/raw"))
    p_srv.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_srv.add_argument("--db", type=Path, default=Path("corpus/.lancedb"))
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8321)

    args = parser.parse_args(argv)
    cfg = _load_cfg(args.config)
    mode = cfg.get("mode", "local")
    allow_upload = bool(cfg.get("allow_upload", False))
    remote_url = cfg.get("server_url", "") if mode == "remote" else ""
    pg_cfg = cfg.get("postgres", {}) if mode == "postgres" else {}
    pg_dsn = pg_cfg.get("dsn", "")
    pg_user = pg_cfg.get("user", "anonymous")
    pg_groups = list(pg_cfg.get("groups", []))
    pg_role = pg_cfg.get("role", "reader")

    if args.cmd == "init-db":
        dsn = args.dsn or cfg.get("postgres", {}).get("dsn", "")
        if not dsn:
            print("Provide --dsn or set [postgres] dsn in docrag.toml", file=sys.stderr)
            return 1
        init_schema(dsn)
        print(json.dumps({"ok": True, "initialized": "postgres"}))
        return 0

    if args.cmd == "convert":
        stats = convert_corpus(args.raw, args.md, force=args.force, do_ocr=args.ocr)
        print(json.dumps(stats.__dict__, indent=2))
        return 0

    if args.cmd == "ls":
        dirs = args.subdirs or [""]
        multi = len(dirs) > 1
        for sub_dir in dirs:
            if multi:
                print(f"=== {sub_dir or '.'} ===")
            if pg_dsn:
                entries = pg_ls(pg_dsn, sub_dir, user=pg_user, groups=pg_groups, role=pg_role)
            elif remote_url:
                entries = _remote_get(remote_url, f"/v1/ls?{urlencode({'subdir': sub_dir})}").get("entries", [])
            else:
                target = (args.md / sub_dir.lstrip("/")) if sub_dir not in ("", ".", "/") else args.md
                if not target.is_dir():
                    print(f"Not a directory: {sub_dir}", file=sys.stderr)
                    return 1
                entries = sorted(
                    (p.name + "/" if p.is_dir() else p.name)
                    for p in target.iterdir()
                    if not p.name.startswith(".")
                )
            for e in entries:
                print(e)
        return 0

    if args.cmd == "stat":
        if pg_dsn:
            items = pg_stat(pg_dsn, args.paths, user=pg_user, groups=pg_groups, role=pg_role)
        elif remote_url:
            items = _remote_post(remote_url, "/v1/stat", {"paths": args.paths}).get("items", [])
        else:
            items = []
            for rel in args.paths:
                p = args.md / rel.lstrip("/")
                if not p.is_file():
                    items.append({"path": rel, "error": "not found"})
                    continue
                txt = _read_text_maybe_zst(p)
                cat, ven, tool, ver = _infer_meta(rel)
                items.append({
                    "path": rel, "category": cat, "vendor": ven, "tool": tool, "version": ver,
                    "is_latest": True, "lines": len(txt.splitlines()), "bytes": len(txt.encode("utf-8")),
                    "sha256": hashlib.sha256(txt.encode("utf-8")).hexdigest(),
                })
        print(json.dumps(items, indent=2))
        return 0

    if args.cmd == "grep":
        multi = len(args.patterns) > 1
        if pg_dsn:
            batches = pg_grep(
                pg_dsn, args.patterns, vendor=args.vendor, tool=args.tool,
                version=args.version, all_versions=args.all_versions, subdir=args.subdir,
                files_only=args.files_with_matches, count_only=args.count,
                context=args.context, per_file=args.per_file, max_matches=args.max_count,
                user=pg_user, groups=pg_groups, role=pg_role,
            )
            for pat, hits in batches:
                if multi:
                    print(f"=== {pat} ===")
                if hits:
                    print("\n".join(hits))
            return 0
        eff_subdir = args.subdir
        if not eff_subdir and args.vendor:
            if args.tool and args.version:
                eff_subdir = f"docs/{args.vendor}/{args.tool}/{args.version}"
            elif args.tool:
                eff_subdir = f"docs/{args.vendor}/{args.tool}"
            else:
                eff_subdir = f"docs/{args.vendor}"
        if remote_url:
            payload = {
                ("patterns" if multi else "pattern"): (args.patterns if multi else args.patterns[0]),
                "subdir": eff_subdir, "version": args.version, "all_versions": args.all_versions,
                "files_only": args.files_with_matches, "count_only": args.count,
                "context": args.context, "per_file": args.per_file, "max_matches": args.max_count,
            }
            resp = _remote_post(remote_url, "/v1/grep", payload)
            if multi:
                for b in resp.get("batches", []):
                    print(f"=== {b.get('pattern', '')} ===")
                    if b.get("hits"):
                        print("\n".join(b["hits"]))
            elif resp.get("hits"):
                print("\n".join(resp["hits"]))
            return 0

        target = args.md / eff_subdir if eff_subdir else args.md
        files = sorted(
            p for p in target.rglob("*")
            if p.is_file() and (p.suffix.lower() in (".md", ".csv", ".txt") or p.name.lower().endswith((".md.zst", ".csv.zst", ".txt.zst")))
        )
        for pat in args.patterns:
            if multi:
                print(f"=== {pat} ===")
            rx = re.compile(pat, re.IGNORECASE)
            hits: list[str] = []
            for f in files:
                rel = f.relative_to(args.md).as_posix()
                lines = _read_text_maybe_zst(f).splitlines()
                matched = 0
                for idx, line in enumerate(lines):
                    if rx.search(line):
                        if args.files_with_matches:
                            hits.append(rel)
                            matched = 1
                            break
                        if args.count:
                            matched += 1
                            continue
                        if args.per_file == 0 or matched < args.per_file:
                            s = max(0, idx - args.context)
                            e = min(len(lines) - 1, idx + args.context)
                            for j in range(s, e + 1):
                                sep = ":" if j == idx else "-"
                                hits.append(f"{rel}{sep}{j+1}{sep}{lines[j]}")
                            matched += 1
                if args.count and matched > 0:
                    hits.append(f"{rel}:{matched}")
            if args.max_count > 0:
                hits = hits[: args.max_count]
            if hits:
                print("\n".join(hits))
        return 0

    if args.cmd == "read":
        parsed_specs: list[tuple[str, int, int]] = []
        for sp in args.specs:
            if ":" in sp:
                p_part, r_part = sp.rsplit(":", 1)
                if "-" in r_part:
                    a, b = r_part.split("-", 1)
                    if a.isdigit() and b.isdigit():
                        parsed_specs.append((p_part, int(a), int(b)))
                        continue
                elif r_part.isdigit():
                    parsed_specs.append((p_part, int(r_part), int(r_part) + 80))
                    continue
            parsed_specs.append((sp, args.start, args.end))

        if pg_dsn:
            items = pg_read(pg_dsn, parsed_specs, user=pg_user, groups=pg_groups, role=pg_role)
        elif remote_url:
            if len(parsed_specs) > 1:
                items = _remote_post(
                    remote_url, "/v1/read",
                    {"requests": [{"path": p, "start": s, "end": e} for p, s, e in parsed_specs]},
                ).get("items", [])
            else:
                p, s, e = parsed_specs[0]
                items = [_remote_get(remote_url, f"/v1/read?{urlencode({'path': p, 'start': s, 'end': e})}")]
        else:
            items = []
            for p_str, s, e in parsed_specs:
                p = args.md / p_str.lstrip("/")
                if not p.is_file():
                    items.append({"path": p_str, "error": "not found"})
                    continue
                all_lines = _read_text_maybe_zst(p).splitlines()
                cat, ven, tool, ver = _infer_meta(p_str)
                s_i = max(1, s)
                e_i = len(all_lines) if e == 0 else min(len(all_lines), max(s_i, e))
                items.append({
                    "path": p_str, "vendor": ven, "tool": tool, "version": ver, "is_latest": True,
                    "start": s_i, "end": e_i, "total_lines": len(all_lines),
                    "lines": [f"{i}: {all_lines[i - 1]}" for i in range(s_i, e_i + 1)],
                })
        for it in items:
            if "error" in it:
                print(f"--- {it.get('path', '')} ERROR: {it['error']} ---")
                continue
            tag = ""
            if it.get("vendor") and it.get("tool") and it.get("version"):
                fresh = "latest" if it.get("is_latest", True) else "superseded"
                tag = f" [{it['vendor']}/{it['tool']} {it['version']} ({fresh})]"
            print(f"--- {it['path']}{tag} (lines {it['start']}-{it['end']} of {it['total_lines']}) ---")
            print("\n".join(it.get("lines", [])))
        return 0

    if args.cmd == "find":
        multi = len(args.queries) > 1
        if pg_dsn:
            for q, rows in pg_find(pg_dsn, args.queries, user=pg_user, groups=pg_groups, role=pg_role):
                if multi:
                    print(f"=== {q} ===")
                if rows:
                    print("\n".join(rows))
            return 0
        manifest_text = (
            _remote_get(remote_url, "/v1/manifest").get("manifest", "")
            if remote_url
            else ((args.md / "manifest.tsv").read_text(encoding="utf-8") if (args.md / "manifest.tsv").is_file() else "")
        )
        all_rows = manifest_text.splitlines()[1:]
        for q in args.queries:
            if multi:
                print(f"=== {q} ===")
            ql = q.lower()
            matched = [r for r in all_rows if ql in r.lower()]
            if matched:
                print("\n".join(matched))
        return 0

    if args.cmd == "sources":
        if pg_dsn:
            items = pg_sources(pg_dsn, user=pg_user, groups=pg_groups, role=pg_role)
        else:
            manifest_text = (
                _remote_get(remote_url, "/v1/manifest").get("manifest", "")
                if remote_url
                else ((args.md / "manifest.tsv").read_text(encoding="utf-8") if (args.md / "manifest.tsv").is_file() else "")
            )
            rows = manifest_text.splitlines()[1:]
            if args.filter:
                ft = args.filter.lower()
                print("\n".join(r for r in rows if ft in r.lower()))
                return 0
            counts: dict[tuple[str, str, str, str], int] = {}
            for row in rows:
                p = row.split("\t")
                if len(p) >= 6:
                    k = (p[2], p[3], p[4], p[5])
                    counts[k] = counts.get(k, 0) + 1
            items = [{"category": k[0], "vendor": k[1], "tool": k[2], "version": k[3], "docs": v} for k, v in sorted(counts.items())]
        if args.json:
            print(json.dumps(items, indent=2))
        else:
            for it in items:
                print(f"{it['category']:10s} {it['vendor']}/{it['tool']}/{it['version']} ({it['docs']} docs)")
        return 0

    if args.cmd == "image":
        for rel in args.images:
            if remote_url:
                url = f"{remote_url.rstrip('/')}/v1/image?{urlencode({'path': rel})}"
                dest_dir = args.out_dir or (Path(tempfile.gettempdir()) / "docrag_images")
                dest_dir.mkdir(parents=True, exist_ok=True)
                out_p = dest_dir / Path(rel).name
                with urllib.request.urlopen(url, timeout=60) as resp:
                    out_p.write_bytes(resp.read())
                print(str(out_p))
            else:
                p = (args.md / rel.lstrip("/")).resolve()
                if not p.is_file():
                    print(f"Image not found: {rel}", file=sys.stderr)
                    return 1
                print(str(p))
        return 0

    if args.cmd in ("upload", "submit"):
        if not allow_upload:
            print("docrag error: uploads are disabled in docrag.toml (set `allow_upload = true` on authorized uploader machines)", file=sys.stderr)
            return 1
        is_latest = not args.not_latest
        files_to_upload: list[tuple[str, bytes]] = []
        if args.sources:
            for src in args.sources:
                if src.is_dir():
                    for p in sorted(src.rglob("*")):
                        if p.is_file():
                            files_to_upload.append((p.relative_to(src).as_posix(), p.read_bytes()))
                elif src.is_file():
                    fname = args.name if (not files_to_upload and args.name) else src.name
                    files_to_upload.append((fname, src.read_bytes()))
                else:
                    print(f"Source not found: {src}", file=sys.stderr)
                    return 1
        else:
            raw_text = args.text if args.text is not None else sys.stdin.read()
            if not raw_text.strip():
                print("Provide source paths, --text, or pipe stdin", file=sys.stderr)
                return 1
            files_to_upload.append((args.name or "uploaded.md", raw_text.encode("utf-8")))

        if pg_dsn:
            res_list = []
            for rel_name, data in files_to_upload:
                doc_path = f"{args.category}/{rel_name}" if args.category in ("feedback", "internal") else f"{args.category}/{args.vendor}/{args.tool}/{args.version}/{rel_name}"
                res_list.append(pg_upsert_doc(
                    pg_dsn, path=doc_path, body_md=data.decode("utf-8", errors="replace"),
                    category=args.category, vendor=args.vendor, tool=args.tool, version=args.version,
                    is_latest=is_latest, visibility=args.visibility,
                    allowed_users=args.allow_user, allowed_groups=args.allow_group,
                    user=pg_user, groups=pg_groups, role=pg_role,
                ))
            print(json.dumps({"mode": "postgres", "results": res_list}, indent=2))
            return 0
        if remote_url:
            res_list = [
                _remote_post(remote_url, "/v1/upload", {
                    "user": args.user, "category": args.category, "vendor": args.vendor,
                    "tool": args.tool, "version": args.version, "is_latest": is_latest,
                    "visibility": args.visibility, "allowed_users": args.allow_user,
                    "allowed_groups": args.allow_group, "filename": Path(rel_name).name,
                    "content_b64": base64.b64encode(data).decode("ascii"),
                })
                for rel_name, data in files_to_upload
            ]
            print(json.dumps({"mode": "remote", "results": res_list}, indent=2))
            return 0

        base_dest = (args.raw / args.category) if args.category in ("feedback", "internal") else (args.raw / args.category / args.vendor / args.tool / args.version)
        written = []
        for rel_name, data in files_to_upload:
            dest = base_dest / rel_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            written.append(str(dest.relative_to(args.raw)))
        stats = convert_corpus(args.raw, args.md)
        print(json.dumps({"mode": "local", "is_latest": is_latest, "written": written, "convert": stats.__dict__}, indent=2))
        return 0

    if args.cmd == "serve":
        run_server(args.raw, args.md, args.db, host=args.host, port=args.port)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
