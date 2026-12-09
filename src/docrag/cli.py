"""Thin CLI for docrag — supports local Markdown/Bash + optional LanceDB + config file."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from pathlib import Path

from .embed import DEFAULT_EMBED_MODEL
from .ingest import convert_corpus
from .pg_store import init_schema, pg_find, pg_grep, pg_read, pg_sources, pg_upsert_doc
from .server import run_server
from .store import build_index, export_snapshot, restore_snapshot, search_index
from .vision import describe_image_lazy


def _load_cfg(cfg_path: Path | None) -> dict:
    p = cfg_path or Path("docrag.toml")
    if p.is_file():
        with p.open("rb") as f:
            return tomllib.load(f)
    return {}


def _remote_post(server_url: str, path: str, payload: dict) -> dict:
    import urllib.request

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
    import urllib.request

    with urllib.request.urlopen(server_url.rstrip("/") + path, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docrag", description="Docling v2 + MD/Bash + LanceDB")
    parser.add_argument("--config", type=Path, default=None, help="Path to docrag.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_conv = sub.add_parser("convert", help="Convert raw docs -> canonical md/ + extracted PNGs")
    p_conv.add_argument("--raw", type=Path, default=Path("corpus/raw"))
    p_conv.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_conv.add_argument("--force", action="store_true")
    p_conv.add_argument("--ocr", action="store_true")
    p_conv.add_argument("--vlm-url", default=None)
    p_conv.add_argument("--vlm-model", default=None)
    p_conv.add_argument("--glob", default=None)

    p_idx = sub.add_parser("index", help="Build LanceDB hybrid index from canonical md/")
    p_idx.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_idx.add_argument("--db", type=Path, default=Path("corpus/.lancedb"))
    p_idx.add_argument("--model", default=DEFAULT_EMBED_MODEL)

    p_srch = sub.add_parser("search", help="Hybrid search over LanceDB (supports batch queries)")
    p_srch.add_argument("queries", nargs="+")
    p_srch.add_argument("--db", type=Path, default=Path("corpus/.lancedb"))
    p_srch.add_argument("-k", "--top-k", type=int, default=8)
    p_srch.add_argument("--vendor", default=None)
    p_srch.add_argument("--tool", default=None)
    p_srch.add_argument("--version", default=None)
    p_srch.add_argument("--category", default=None)
    p_srch.add_argument("--bm25-only", action="store_true")
    p_srch.add_argument("--json", action="store_true")

    p_grep = sub.add_parser("grep", help="Scoped grep over md/ or Postgres (1+ batched patterns)")
    p_grep.add_argument("patterns", nargs="+")
    p_grep.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_grep.add_argument("--subdir", default="")
    p_grep.add_argument("--vendor", default=None)
    p_grep.add_argument("--tool", default=None)
    p_grep.add_argument("-C", "--context", type=int, default=0)
    p_grep.add_argument("--per-file", type=int, default=0)
    p_grep.add_argument("-n", "--max-count", type=int, default=0)

    p_read = sub.add_parser("read", help="Read 1+ line ranges: path:start-end (local, remote, or Postgres)")
    p_read.add_argument("specs", nargs="+")
    p_read.add_argument("--start", type=int, default=1)
    p_read.add_argument("--end", type=int, default=0)
    p_read.add_argument("--md", type=Path, default=Path("corpus/md"))

    p_src = sub.add_parser("sources", help="List indexed corpora (local, remote, or Postgres)")
    p_src.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_src.add_argument("--filter", default="", help="Optional substring filter over manifest rows")
    p_src.add_argument("--json", action="store_true")

    p_find = sub.add_parser("find", help="Find files by 1+ path/title substrings (local, remote, or Postgres)")
    p_find.add_argument("queries", nargs="+")
    p_find.add_argument("--md", type=Path, default=Path("corpus/md"))

    p_idb = sub.add_parser("init-db", help="Initialize PostgreSQL schema (pg_trgm, LZ4 TOAST, RLS policies)")
    p_idb.add_argument("--dsn", default=None)

    p_exp = sub.add_parser("export", help="Compact and export single-file .tar.zst snapshot")
    p_exp.add_argument("--db", type=Path, default=Path("corpus/.lancedb"))
    p_exp.add_argument("-o", "--out", type=Path, required=True)

    p_res = sub.add_parser("restore", help="Verify and atomically restore .tar.zst snapshot")
    p_res.add_argument("snapshot", type=Path)
    p_res.add_argument("--db", type=Path, default=Path("corpus/.lancedb"))

    p_desc = sub.add_parser("describe", help="Lazy-transcribe an extracted figure PNG via VLM (cached)")
    p_desc.add_argument("image", type=Path)
    p_desc.add_argument("--vlm-url", default=None)
    p_desc.add_argument("--vlm-model", default=None)
    p_desc.add_argument("--caption", default="")
    p_desc.add_argument("--force", action="store_true")

    p_srv = sub.add_parser("serve", help="Run collaborative multi-user HTTP server (remote grep/search/upload)")
    p_srv.add_argument("--raw", type=Path, default=Path("corpus/raw"))
    p_srv.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_srv.add_argument("--db", type=Path, default=Path("corpus/.lancedb"))
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8321)
    p_srv.add_argument("--vlm-url", default=None)
    p_srv.add_argument("--vlm-model", default=None)

    p_sub = sub.add_parser("submit", help="Submit custom docs (file, folder, --text, or stdin) so they are immediately greppable/searchable")
    p_sub.add_argument("source", nargs="?", type=Path, default=None, help="File or directory to submit (omit to read --text or stdin)")
    p_sub.add_argument("--name", default=None, help="Filename when submitting --text or stdin (e.g. OrderService.md)")
    p_sub.add_argument("--text", default=None, help="Inline Markdown/text content to submit")
    p_sub.add_argument("--category", default="docs", choices=["docs", "src", "internal", "feedback"])
    p_sub.add_argument("--vendor", default="custom")
    p_sub.add_argument("--tool", default="general")
    p_sub.add_argument("--version", default="latest")
    p_sub.add_argument("--user", default="agent")
    p_sub.add_argument("--visibility", default="public", choices=["public", "private"])
    p_sub.add_argument("--allow-user", action="append", default=[])
    p_sub.add_argument("--allow-group", action="append", default=[])
    p_sub.add_argument("--raw", type=Path, default=Path("corpus/raw"))
    p_sub.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_sub.add_argument("--db", type=Path, default=Path("corpus/.lancedb"))
    p_sub.add_argument("--reindex", action="store_true", help="Also refresh LanceDB index if present")

    args = parser.parse_args(argv)
    cfg = _load_cfg(args.config)
    mode = cfg.get("mode", "local")
    remote_url = cfg.get("server_url", "") if mode == "remote" else ""
    pg_cfg = cfg.get("postgres", {}) if mode == "postgres" else {}
    pg_dsn = pg_cfg.get("dsn", "")
    pg_user = pg_cfg.get("user", "anonymous")
    pg_groups = list(pg_cfg.get("groups", []))
    pg_role = pg_cfg.get("role", "reader")

    if args.cmd == "convert":
        stats = convert_corpus(
            args.raw,
            args.md,
            force=args.force,
            do_ocr=args.ocr,
            vlm_url=args.vlm_url,
            vlm_model=args.vlm_model,
            include_glob=args.glob,
        )
        print(json.dumps(stats.__dict__, indent=2))
        return 0

    if args.cmd == "index":
        meta = build_index(args.md, args.db, embed_model=args.model)
        print(json.dumps(meta, indent=2))
        return 0

    if args.cmd == "search":
        if remote_url:
            resp = _remote_post(
                remote_url,
                "/v1/search",
                {
                    "queries": args.queries,
                    "top_k": args.top_k,
                    "vendor": args.vendor,
                    "tool": args.tool,
                    "version": args.version,
                    "category": args.category,
                    "bm25_only": args.bm25_only,
                },
            )
            out = resp.get("results", [])
        else:
            out = [
                {
                    "query": q,
                    "hits": search_index(
                        args.db,
                        q,
                        top_k=args.top_k,
                        vendor=args.vendor,
                        tool=args.tool,
                        version=args.version,
                        category=args.category,
                        bm25_only=args.bm25_only,
                    ),
                }
                for q in args.queries
            ]
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            for item in out:
                print(f"=== {item['query']} ===")
                for h in item["hits"]:
                    print(
                        f"[{h['cite']}] ({h['score']}) {h['md_path']}:{h['lines']} | {h['locator']}"
                    )
                    print(f"    {h['snippet'][:180].replace(chr(10), ' ')}")
        return 0

    if args.cmd == "init-db":
        dsn = args.dsn or cfg.get("postgres", {}).get("dsn", "")
        if not dsn:
            print("Provide --dsn or set [postgres] dsn in docrag.toml", file=sys.stderr)
            return 1
        init_schema(dsn)
        print(json.dumps({"ok": True, "initialized": "postgres"}))
        return 0

    if args.cmd == "grep":
        subdir = args.subdir
        if not subdir and args.vendor:
            subdir = f"docs/{args.vendor}/{args.tool}" if args.tool else f"docs/{args.vendor}"
        multi = len(args.patterns) > 1
        if pg_dsn:
            batches = pg_grep(
                pg_dsn,
                args.patterns,
                vendor=args.vendor,
                tool=args.tool,
                subdir=args.subdir,
                context=args.context,
                per_file=args.per_file,
                max_matches=args.max_count,
                user=pg_user,
                groups=pg_groups,
                role=pg_role,
            )
            for pat, hits in batches:
                if multi:
                    print(f"=== {pat} ===")
                if hits:
                    print("\n".join(hits))
            return 0
        if remote_url:
            if multi:
                resp = _remote_post(
                    remote_url,
                    "/v1/grep",
                    {"patterns": args.patterns, "subdir": subdir, "context": args.context, "per_file": args.per_file, "max_matches": args.max_count},
                )
                for b in resp.get("batches", []):
                    print(f"=== {b.get('pattern', '')} ===")
                    print("\n".join(b.get("hits", [])))
            else:
                resp = _remote_post(
                    remote_url,
                    "/v1/grep",
                    {"pattern": args.patterns[0], "subdir": subdir, "context": args.context, "per_file": args.per_file, "max_matches": args.max_count},
                )
                print("\n".join(resp.get("hits", [])))
            return 0
        import shutil

        target = args.md / subdir if subdir else args.md
        for pat in args.patterns:
            if multi:
                print(f"=== {pat} ===")
            if shutil.which("rg"):
                cmd = ["rg", "-n", "-i"] + (["--max-count", str(args.per_file)] if args.per_file > 0 else []) + [pat, str(target)]
            else:
                cmd = ["grep", "-rnEi"] + (["-m", str(args.per_file)] if args.per_file > 0 else []) + [pat, str(target)]
            res = subprocess.run(cmd, capture_output=True, text=True)
            prefix = str(args.md) + "/"
            raw_lines = [l.replace(prefix, "") for l in res.stdout.splitlines()]
            lines = raw_lines[: args.max_count] if args.max_count > 0 else raw_lines
            if lines:
                print("\n".join(lines))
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
                resp = _remote_post(
                    remote_url,
                    "/v1/read",
                    {"requests": [{"path": p, "start": s, "end": e} for p, s, e in parsed_specs]},
                )
                items = resp.get("items", [])
            else:
                from urllib.parse import urlencode

                p, s, e = parsed_specs[0]
                qs = urlencode({"path": p, "start": s, "end": e})
                items = [_remote_get(remote_url, f"/v1/read?{qs}")]
        else:
            items = []
            for p_str, s, e in parsed_specs:
                p = args.md / p_str.lstrip("/")
                if not p.is_file():
                    items.append({"path": p_str, "error": "not found"})
                    continue
                if p.suffix.lower() == ".zst":
                    import zstandard as zstd

                    text = zstd.ZstdDecompressor().decompress(p.read_bytes()).decode("utf-8", errors="replace")
                else:
                    text = p.read_text(encoding="utf-8", errors="replace")
                all_lines = text.splitlines()
                s_i = max(1, s)
                e_i = len(all_lines) if e == 0 else min(len(all_lines), max(s_i, e))
                items.append(
                    {
                        "path": p_str,
                        "start": s_i,
                        "end": e_i,
                        "total_lines": len(all_lines),
                        "lines": [f"{i}: {all_lines[i - 1]}" for i in range(s_i, e_i + 1)],
                    }
                )
        for it in items:
            if "error" in it:
                print(f"--- {it.get('path', '')} ERROR: {it['error']} ---")
                continue
            print(f"--- {it['path']} (lines {it['start']}-{it['end']} of {it['total_lines']}) ---")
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
        if remote_url:
            manifest_text = _remote_get(remote_url, "/v1/manifest").get("manifest", "")
        else:
            mpath = args.md / "manifest.tsv"
            manifest_text = mpath.read_text(encoding="utf-8") if mpath.is_file() else ""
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
            if args.json:
                print(json.dumps(items, indent=2))
            else:
                for it in items:
                    print(f"{it['category']:10s} {it['vendor']}/{it['tool']}/{it['version']} ({it['docs']} docs)")
            return 0
        if remote_url:
            manifest_text = _remote_get(remote_url, "/v1/manifest").get("manifest", "")
        else:
            mpath = args.md / "manifest.tsv"
            if not mpath.is_file():
                print("No manifest.tsv found", file=sys.stderr)
                return 1
            manifest_text = mpath.read_text(encoding="utf-8")

        rows = manifest_text.splitlines()[1:]
        if args.filter:
            ft = args.filter.lower()
            matched = [r for r in rows if ft in r.lower()]
            print("\n".join(matched))
            return 0
        counts: dict[tuple[str, str, str, str], int] = {}
        for row in rows:
            p = row.split("\t")
            if len(p) >= 6:
                key = (p[2], p[3], p[4], p[5])
                counts[key] = counts.get(key, 0) + 1
        items = [
            {"category": k[0], "vendor": k[1], "tool": k[2], "version": k[3], "docs": v}
            for k, v in sorted(counts.items())
        ]
        if args.json:
            print(json.dumps(items, indent=2))
        else:
            for it in items:
                print(f"{it['category']:10s} {it['vendor']}/{it['tool']}/{it['version']} ({it['docs']} docs)")
        return 0

    if args.cmd == "export":
        print(json.dumps(export_snapshot(args.db, args.out), indent=2))
        return 0

    if args.cmd == "restore":
        print(json.dumps(restore_snapshot(args.snapshot, args.db), indent=2))
        return 0

    if args.cmd == "describe":
        if remote_url:
            print(json.dumps(_remote_post(remote_url, "/v1/describe", {"image_path": str(args.image), "caption": args.caption}), indent=2))
            return 0
        vlm_cfg = cfg.get("vlm", {})
        vlm_url = args.vlm_url or vlm_cfg.get("base_url")
        vlm_model = args.vlm_model or vlm_cfg.get("model")
        if not vlm_url or not vlm_model:
            print("Provide --vlm-url and --vlm-model (or set [vlm] in docrag.toml)", file=sys.stderr)
            return 1
        print(json.dumps(describe_image_lazy(args.image, base_url=vlm_url, model=vlm_model, caption=args.caption, force=args.force), indent=2))
        return 0

    if args.cmd == "serve":
        vlm_cfg = cfg.get("vlm", {})
        run_server(
            args.raw,
            args.md,
            args.db,
            host=args.host,
            port=args.port,
            vlm_url=args.vlm_url or vlm_cfg.get("base_url"),
            vlm_model=args.vlm_model or vlm_cfg.get("model"),
        )
        return 0

    if args.cmd == "submit":
        import base64
        import shutil

        files_to_submit: list[tuple[str, bytes]] = []
        if args.source is not None:
            if args.source.is_dir():
                for p in sorted(args.source.rglob("*")):
                    if p.is_file():
                        files_to_submit.append((p.relative_to(args.source).as_posix(), p.read_bytes()))
            elif args.source.is_file():
                files_to_submit.append((args.name or args.source.name, args.source.read_bytes()))
            else:
                print(f"Source not found: {args.source}", file=sys.stderr)
                return 1
        else:
            raw_text = args.text if args.text is not None else sys.stdin.read()
            if not raw_text.strip():
                print("Provide a source path, --text, or pipe content on stdin", file=sys.stderr)
                return 1
            fname = args.name or "submitted.md"
            files_to_submit.append((fname, raw_text.encode("utf-8")))

        if pg_dsn:
            upserted = []
            for rel_name, data in files_to_submit:
                if args.category in ("feedback", "internal"):
                    doc_path = f"{args.category}/{rel_name}"
                else:
                    doc_path = f"{args.category}/{args.vendor}/{args.tool}/{args.version}/{rel_name}"
                res = pg_upsert_doc(
                    pg_dsn,
                    path=doc_path,
                    body_md=data.decode("utf-8", errors="replace"),
                    category=args.category,
                    vendor=args.vendor,
                    tool=args.tool,
                    version=args.version,
                    visibility=args.visibility,
                    allowed_users=args.allow_user,
                    allowed_groups=args.allow_group,
                    user=pg_user,
                    groups=pg_groups,
                    role=pg_role,
                )
                upserted.append(res)
            print(json.dumps({"mode": "postgres", "submitted": len(upserted), "results": upserted}, indent=2))
            return 0

        if remote_url:
            uploaded = []
            for rel_name, data in files_to_submit:
                res = _remote_post(
                    remote_url,
                    "/v1/upload",
                    {
                        "user": args.user,
                        "category": args.category,
                        "vendor": args.vendor,
                        "tool": args.tool,
                        "version": args.version,
                        "filename": Path(rel_name).name,
                        "content_b64": base64.b64encode(data).decode("ascii"),
                    },
                )
                uploaded.append(res)
            print(json.dumps({"mode": "remote", "submitted": len(uploaded), "results": uploaded}, indent=2))
            return 0

        if args.category in ("feedback", "internal"):
            base_dest = args.raw / args.category
        else:
            base_dest = args.raw / args.category / args.vendor / args.tool / args.version

        written: list[str] = []
        for rel_name, data in files_to_submit:
            dest = base_dest / rel_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            written.append(str(dest.relative_to(args.raw)))

        stats = convert_corpus(args.raw, args.md)
        reindexed = None
        if args.reindex and args.db.is_dir():
            reindexed = build_index(args.md, args.db)
        print(json.dumps({"mode": "local", "written": written, "convert": stats.__dict__, "reindexed": reindexed}, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
