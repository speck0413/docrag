"""Python CLI for docrag — 100% command & output parity with the pure-Rust `docrag` binary.

Supports:
- Local/NFS (.md / .md.zst) with per-folder manifest.tsv (silently skips unreadable folders)
- Remote HTTP (`docrag serve --memory` or filesystem)
- PostgreSQL (LZ4 TOAST + pg_trgm, zero auth/RLS inside docrag)
- Federated multi-source search (`[[sources]]`) with raw_sha256 deduplication
- Read-only stdio MCP server (`docrag mcp`) returning MCP image content for figures
- Optional LanceDB `search` subcommand hidden unless a `.lancedb` index is present
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import stat as stat_mod
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .mcp import run_stdio_mcp
from .memdb import (
    infer_meta_from_path,
    load_all_manifests,
    parse_manifest_tsv,
    read_text_maybe_zst,
    write_folder_manifest,
)
from .pg_store import (
    PRIO,
    _find_nearby_figure,
    init_schema,
    pg_find,
    pg_grep,
    pg_ls,
    pg_read,
    pg_sources,
    pg_stat,
    pg_upsert_doc,
)
from .server import run_server


@dataclass
class ResolvedSource:
    name: str
    kind: str  # "local" | "remote" | "postgres"
    md_dir: Path | None = None
    raw_dir: Path | None = None
    url: str = ""
    dsn: str = ""


def _load_cfg(cfg_path: Path | None) -> dict[str, Any]:
    p = cfg_path or Path("docrag.toml")
    if p.is_file():
        with p.open("rb") as f:
            return tomllib.load(f)
    return {}


def _resolve_sources(cfg: dict[str, Any], md_override: Path | None = None, raw_override: Path | None = None) -> list[ResolvedSource]:
    if md_override is not None:
        raw = raw_override or (md_override.parent / "raw")
        return [ResolvedSource(name="local", kind="local", md_dir=md_override, raw_dir=raw)]
    if cfg.get("sources"):
        out: list[ResolvedSource] = []
        for i, s in enumerate(cfg["sources"], 1):
            name = s.get("name") or f"source-{i}"
            kind = s.get("type", "local")
            if kind == "remote" and s.get("url"):
                out.append(ResolvedSource(name=name, kind="remote", url=s["url"].rstrip("/")))
            elif kind == "postgres" and s.get("dsn"):
                out.append(ResolvedSource(name=name, kind="postgres", dsn=s["dsn"]))
            else:
                md_dir = Path(s.get("md_dir") or "corpus/md")
                raw_dir = Path(s.get("raw_dir")) if s.get("raw_dir") else (md_dir.parent / "raw")
                out.append(ResolvedSource(name=name, kind="local", md_dir=md_dir, raw_dir=raw_dir))
        return out
    mode = cfg.get("mode", "local")
    if mode == "postgres" and cfg.get("postgres", {}).get("dsn"):
        return [ResolvedSource(name="postgres", kind="postgres", dsn=cfg["postgres"]["dsn"])]
    if mode == "remote" and cfg.get("server_url"):
        return [ResolvedSource(name="remote", kind="remote", url=cfg["server_url"].rstrip("/"))]
    paths = cfg.get("paths", {})
    md_dir = Path(paths.get("md_dir") or "corpus/md")
    raw_dir = raw_override or (Path(paths["raw_dir"]) if paths.get("raw_dir") else (md_dir.parent / "raw"))
    return [ResolvedSource(name="local", kind="local", md_dir=md_dir, raw_dir=raw_dir)]


def _has_lancedb_index(sources: list[ResolvedSource]) -> bool:
    for src in sources:
        if src.kind == "local" and src.md_dir is not None:
            if (src.md_dir / ".lancedb").is_dir() or (src.md_dir.parent / ".lancedb").is_dir():
                return True
            try:
                for child in src.md_dir.iterdir():
                    if child.is_dir() and (child / ".lancedb").is_dir():
                        return True
            except OSError:
                pass
    return False


def _norm_ver(ver: str) -> str:
    t = ver.strip()
    return t if t.lower().startswith("v") else f"v{t}"


def _safe_join(root: Path, rel: str) -> Path:
    root_abs = root.resolve()
    target = (root_abs / rel.lstrip("/\\")).resolve()
    if target != root_abs and not str(target).startswith(str(root_abs) + os.sep):
        raise ValueError("path escapes md root")
    if not target.exists():
        raise FileNotFoundError(f"not found ({rel})")
    return target


def _remote_get(url: str, path: str) -> dict[str, Any]:
    with urllib.request.urlopen(url.rstrip("/") + path, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _remote_post(url: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url.rstrip("/") + path, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _local_ls(md_root: Path, subdir: str) -> list[str]:
    target = md_root.resolve() if subdir in ("", ".", "/") else _safe_join(md_root, subdir)
    entries: list[str] = []
    try:
        items = list(target.iterdir())
    except OSError:
        return entries
    for p in items:
        if p.name.startswith(".") or p.name == "manifest.tsv":
            continue
        if p.is_dir():
            try:
                next(p.iterdir(), None)
            except OSError:
                continue
            entries.append(p.name + "/")
        else:
            entries.append(p.name)
    return sorted(entries)


def _local_stat(md_root: Path, rel: str) -> dict[str, Any]:
    try:
        p = _safe_join(md_root, rel)
        content = read_text_maybe_zst(p)
    except Exception:
        return {"path": rel, "error": "not found"}
    root_abs = md_root.resolve()
    manifests = load_all_manifests(root_abs)
    norm = rel.lstrip("/")
    m = manifests.get(norm)
    if m:
        cat, ven, tl, ver, is_lat = m["category"], m["vendor"], m["tool"], m["version"], m["is_latest"]
        raw_path, raw_sha, dl_ver, s_url, s_ver, title = (
            m["raw_path"], m["raw_sha256"], m["docling_version"], m["source_url"], m["source_version"], m["title"]
        )
    else:
        cat, ven, tl, ver = infer_meta_from_path(norm)
        is_lat = True
        raw_path, dl_ver, s_url, s_ver, title = "", "", "", "", ""
        raw_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()

    ver_map: dict[str, bool] = {}
    for om in manifests.values():
        if om["vendor"] == ven and om["tool"] == tl:
            ver_map[om["version"]] = ver_map.get(om["version"], False) or om["is_latest"]
    ver_map.setdefault(ver, is_lat)
    return {
        "path": norm, "raw_path": raw_path, "raw_sha256": raw_sha,
        "category": cat, "vendor": ven, "tool": tl, "version": ver,
        "is_latest": is_lat,
        "versions": [{"version": v, "is_latest": lat} for v, lat in sorted(ver_map.items())],
        "docling_version": dl_ver, "source_url": s_url, "source_version": s_ver,
        "title": title, "lines": len(content.splitlines()), "bytes": len(content.encode("utf-8")),
    }


def _local_grep(
    md_root: Path,
    pattern: str,
    *,
    subdir: str = "",
    vendor: str | None = None,
    tool: str | None = None,
    versions: list[str] | None = None,
    all_versions: bool = False,
    case_sensitive: bool = False,
    files_only: bool = False,
    count_only: bool = False,
    context: int = 0,
) -> list[dict[str, Any]]:
    rx = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    root_abs = md_root.resolve()
    try:
        target = root_abs if not subdir else _safe_join(root_abs, subdir)
    except Exception:
        return []
    manifests = load_all_manifests(root_abs)
    lower_vers = [v.lower() for v in (versions or []) if v]
    matches: list[dict[str, Any]] = []

    for dirpath, dirnames, filenames in os.walk(target, onerror=lambda _e: None):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fn in sorted(filenames):
            if fn.startswith(".") or fn == "manifest.tsv":
                continue
            low = fn.lower()
            if not low.endswith((".md", ".csv", ".txt", ".md.zst", ".csv.zst", ".txt.zst")):
                continue
            fpath = Path(dirpath) / fn
            rel = fpath.relative_to(root_abs).as_posix()
            m = manifests.get(rel)
            if m:
                ven, tl, ver, is_lat, prio = m["vendor"], m["tool"], m["version"], m["is_latest"], float(m["priority"])
                sha = m["raw_sha256"]
            else:
                cat, ven, tl, ver = infer_meta_from_path(rel)
                is_lat, prio, sha = True, PRIO.get(cat, 1.0), ""

            if vendor and ven.lower() != vendor.lower():
                continue
            if tool and tl.lower() != tool.lower():
                continue
            if lower_vers:
                if ver.lower() not in lower_vers:
                    continue
            elif not all_versions and not is_lat:
                continue

            try:
                content = read_text_maybe_zst(fpath)
            except OSError:
                continue
            if not sha:
                sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            lines = content.splitlines()
            hit_lines: list[str] = []
            matched = 0
            for idx, line in enumerate(lines):
                if rx.search(line):
                    matched += 1
                    if files_only or count_only:
                        continue
                    s = max(0, idx - context)
                    e = min(len(lines) - 1, idx + context)
                    fig_note = _find_nearby_figure(rel, lines, idx)
                    for j in range(s, e + 1):
                        sep = ":" if j == idx else "-"
                        suffix = f" {fig_note}" if (j == idx and fig_note) else ""
                        hit_lines.append(f"{rel}{sep}{j+1}{sep}{lines[j]}{suffix}")
            if matched > 0:
                if files_only:
                    hit_lines = [rel]
                elif count_only:
                    hit_lines = [f"{rel}:{matched}"]
                matches.append({
                    "path": rel, "raw_sha256": sha, "vendor": ven, "tool": tl,
                    "version": ver, "is_latest": is_lat, "priority": prio,
                    "lines": hit_lines, "match_count": matched,
                })

    matches.sort(key=lambda x: (-x["priority"], x["path"]))
    return matches


def _local_read(md_root: Path, rel: str, start: int, end: int) -> dict[str, Any]:
    try:
        p = _safe_join(md_root, rel)
        content = read_text_maybe_zst(p)
    except Exception:
        return {"path": rel, "error": "not found"}
    root_abs = md_root.resolve()
    manifests = load_all_manifests(root_abs)
    norm = rel.lstrip("/")
    m = manifests.get(norm)
    if m:
        ven, tl, ver, is_lat, sha = m["vendor"], m["tool"], m["version"], m["is_latest"], m["raw_sha256"]
    else:
        _, ven, tl, ver = infer_meta_from_path(norm)
        is_lat, sha = True, ""
    all_lines = content.splitlines()
    s = max(1, start)
    e = len(all_lines) if end == 0 else min(len(all_lines), max(s, end))
    return {
        "path": norm, "raw_sha256": sha, "vendor": ven, "tool": tl, "version": ver,
        "is_latest": is_lat, "start": s, "end": e, "total_lines": len(all_lines),
        "lines": [f"{i}: {all_lines[i-1]}" for i in range(s, e + 1)],
    }


def _local_upload_one(
    raw_root: Path,
    md_root: Path,
    *,
    category: str,
    vendor: str,
    tool: str,
    version: str,
    is_latest: bool,
    replace: bool,
    compress: bool,
    filename: str,
    data: bytes,
) -> dict[str, Any]:
    ver = _norm_ver(version)
    sha = hashlib.sha256(data).hexdigest()
    sha12 = sha[:12]

    folder_dir = md_root / category
    folder_dir.mkdir(parents=True, exist_ok=True)
    mp = folder_dir / "manifest.tsv"
    rows = parse_manifest_tsv(mp.read_text(encoding="utf-8")) if mp.is_file() else {}

    md_sub = Path(category) / ver if category in ("feedback", "internal") else Path(category) / vendor / tool / ver
    stem = Path(filename).stem
    ext = Path(filename).suffix.lower()
    if ext in (".md", ".csv", ".txt"):
        md_name = f"{filename}.zst" if compress else filename
    else:
        md_name = f"{stem}.md.zst" if compress else f"{stem}.md"
    md_rel = (md_sub / md_name).as_posix()

    old_raw = None
    if md_rel in rows:
        ex = rows[md_rel]
        if ex["raw_sha256"] == sha:
            return {"status": "already_ingested", "path": md_rel, "raw_path": ex["raw_path"], "version": ver, "raw_sha256": sha}
        if not replace:
            if sys.stdin.isatty():
                ans = input(f"{ver} already exists — replace it? [y/N]: ").strip().lower()
                if ans not in ("y", "yes"):
                    raise ValueError(f"{ver} already exists — aborted")
            else:
                raise ValueError(f"{ver} already exists with a different hash; pass --replace to overwrite")
        old_raw = ex["raw_path"]

    raw_sub = Path(category) / f"{ver}-{sha12}" if category in ("feedback", "internal") else Path(vendor) / tool / f"{ver}-{sha12}"
    raw_dest = raw_root / raw_sub / filename
    raw_dest.parent.mkdir(parents=True, exist_ok=True)
    raw_dest.write_bytes(data)
    os.chmod(raw_dest, stat_mod.S_IRUSR | stat_mod.S_IRGRP | stat_mod.S_IROTH)
    raw_rel = (Path("raw") / raw_sub / filename).as_posix()

    md_dest = md_root / md_rel
    md_dest.parent.mkdir(parents=True, exist_ok=True)
    body_text = data.decode("utf-8", errors="replace")
    tmp_md = md_dest.with_name(f".{md_name}.tmp.{os.getpid()}")
    if compress:
        import zstandard as zstd

        tmp_md.write_bytes(zstd.ZstdCompressor(level=3).compress(body_text.encode("utf-8")))
    else:
        tmp_md.write_bytes(body_text.encode("utf-8"))
    os.replace(tmp_md, md_dest)

    if is_latest:
        for om in rows.values():
            if om["category"] == category and om["vendor"] == vendor and om["tool"] == tool and om["version"] != ver:
                om["is_latest"] = False

    heads = [m.group(2).strip() for l in body_text.splitlines() if (m := re.match(r"^(#{1,3})\s+(.+)$", l.strip()))]
    rows[md_rel] = {
        "md_path": md_rel, "raw_path": raw_rel, "raw_sha256": sha,
        "category": category, "vendor": vendor, "tool": tool, "version": ver,
        "is_latest": is_latest, "priority": PRIO.get(category, 1.0),
        "docling_version": "", "source_url": "", "source_version": "",
        "title": (heads[0] if heads else stem)[:120], "headings": " | ".join(heads[:10]),
    }
    write_folder_manifest(folder_dir, rows)

    if old_raw and old_raw != raw_rel:
        stripped = old_raw[4:] if old_raw.startswith("raw/") else old_raw
        old_file = raw_root / stripped
        if old_file.parent.is_dir():
            archive_root = raw_root.parent / "archive"
            arch_dest = archive_root / old_file.parent.relative_to(raw_root)
            arch_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_file.parent), str(arch_dest))

    return {"status": "ingested", "path": md_rel, "raw_path": raw_rel, "version": ver, "is_latest": is_latest, "raw_sha256": sha}


class Engine:
    def __init__(self, sources: list[ResolvedSource]) -> None:
        self.sources = sources

    @property
    def federated(self) -> bool:
        return len(self.sources) > 1

    def ls(self, subdirs: list[str]) -> str:
        dirs = subdirs or [""]
        multi = len(dirs) > 1
        out: list[str] = []
        for sub in dirs:
            if multi:
                out.append(f"=== {sub or '.'} ===")
            entries: set[str] = set()
            for src in self.sources:
                try:
                    if src.kind == "local" and src.md_dir:
                        entries.update(_local_ls(src.md_dir, sub))
                    elif src.kind == "postgres":
                        entries.update(pg_ls(src.dsn, sub))
                    elif src.kind == "remote":
                        entries.update(_remote_get(src.url, f"/v1/ls?{urlencode({'subdir': sub})}").get("entries", []))
                except Exception:
                    continue
            out.extend(sorted(entries))
        return "\n".join(out)

    def stat(self, paths: list[str]) -> str:
        by_path: dict[str, dict[str, Any]] = {}
        for src in self.sources:
            try:
                if src.kind == "local" and src.md_dir:
                    items = [_local_stat(src.md_dir, p) for p in paths]
                elif src.kind == "postgres":
                    items = pg_stat(src.dsn, paths)
                elif src.kind == "remote":
                    items = _remote_post(src.url, "/v1/stat", {"paths": paths}).get("items", [])
                else:
                    items = []
            except Exception:
                continue
            for it in items:
                if "error" not in it and it.get("path") not in by_path:
                    if self.federated:
                        it["source"] = src.name
                    by_path[it["path"]] = it
        ordered = [by_path.get(p, {"path": p, "error": "not found"}) for p in paths]
        return json.dumps(ordered, indent=2)

    def grep(
        self,
        patterns: list[str],
        *,
        subdir: str = "",
        vendor: str | None = None,
        tool: str | None = None,
        versions: list[str] | None = None,
        all_versions: bool = False,
        case_sensitive: bool = False,
        files_only: bool = False,
        count_only: bool = False,
        context: int = 0,
    ) -> str:
        multi = len(patterns) > 1
        out_blocks: list[str] = []
        src_count = len(self.sources)
        vers = versions or []

        for pat in patterns:
            if multi:
                out_blocks.append(f"=== {pat} ===")
            by_sha: dict[str, tuple[dict[str, Any], list[str]]] = {}
            order: list[str] = []
            for src in self.sources:
                try:
                    if src.kind == "local" and src.md_dir:
                        res = _local_grep(
                            src.md_dir, pat, subdir=subdir, vendor=vendor, tool=tool, versions=vers,
                            all_versions=all_versions, case_sensitive=case_sensitive,
                            files_only=files_only, count_only=count_only, context=context,
                        )
                    elif src.kind == "postgres":
                        res = [
                            m for _, ms in pg_grep(
                                src.dsn, [pat], vendor=vendor, tool=tool, versions=vers,
                                all_versions=all_versions, subdir=subdir, case_sensitive=case_sensitive,
                                files_only=files_only, count_only=count_only, context=context,
                            ) for m in ms
                        ]
                    elif src.kind == "remote":
                        res = _remote_post(src.url, "/v1/grep", {
                            "pattern": pat, "subdir": subdir, "vendor": vendor, "tool": tool,
                            "versions": vers, "all_versions": all_versions, "case_sensitive": case_sensitive,
                            "files_only": files_only, "count_only": count_only, "context": context,
                        }).get("matches", [])
                    else:
                        res = []
                except Exception:
                    continue
                for m in res:
                    fresh = "latest" if m.get("is_latest", True) else "superseded"
                    label = (
                        f"{src.name} | {m['vendor']}/{m['tool']} {m['version']} ({fresh})"
                        if self.federated
                        else f"{m['vendor']}/{m['tool']} {m['version']} ({fresh})"
                    )
                    key = m.get("raw_sha256") or m["path"]
                    if key in by_sha:
                        if label not in by_sha[key][1]:
                            by_sha[key][1].append(label)
                    else:
                        order.append(key)
                        by_sha[key] = (m, [label])

            deduped = [by_sha[k] for k in order]
            deduped.sort(key=lambda x: (-float(x[0].get("priority", 1.0)), x[0]["path"]))
            total_matches = sum(int(m["match_count"]) for m, _ in deduped)
            total_files = len(deduped)
            out_blocks.append(
                f"{total_matches} {'match' if total_matches == 1 else 'matches'} in "
                f"{total_files} {'file' if total_files == 1 else 'files'} across "
                f"{src_count} {'source' if src_count == 1 else 'sources'}"
            )
            for m, labels in deduped:
                tag = f"[{', '.join(labels)}]"
                for line in m["lines"]:
                    out_blocks.append(f"{tag} {line}")
        return "\n".join(out_blocks)

    def read(self, specs: list[str], default_start: int = 1, default_end: int = 0) -> str:
        parsed: list[tuple[str, int, int]] = []
        for sp in specs:
            if ":" in sp:
                p_part, r_part = sp.rsplit(":", 1)
                if "-" in r_part:
                    a, b = r_part.split("-", 1)
                    if a.isdigit() and b.isdigit():
                        parsed.append((p_part, int(a), int(b)))
                        continue
                elif r_part.isdigit():
                    parsed.append((p_part, int(r_part), int(r_part) + 80))
                    continue
            parsed.append((sp, default_start, default_end))

        out: list[str] = []
        for p, s, e in parsed:
            found: tuple[str, dict[str, Any]] | None = None
            for src in self.sources:
                try:
                    if src.kind == "local" and src.md_dir:
                        it = _local_read(src.md_dir, p, s, e)
                    elif src.kind == "postgres":
                        it = pg_read(src.dsn, [(p, s, e)])[0]
                    elif src.kind == "remote":
                        it = _remote_get(src.url, f"/v1/read?{urlencode({'path': p, 'start': s, 'end': e})}")
                    else:
                        continue
                except Exception:
                    continue
                if "error" not in it:
                    found = (src.name, it)
                    break
            if found:
                sname, it = found
                fresh = "latest" if it.get("is_latest", True) else "superseded"
                tag = (
                    f" [{sname} | {it['vendor']}/{it['tool']} {it['version']} ({fresh})]"
                    if self.federated
                    else f" [{it['vendor']}/{it['tool']} {it['version']} ({fresh})]"
                )
                out.append(f"--- {it['path']}{tag} (lines {it['start']}-{it['end']} of {it['total_lines']}) ---")
                out.extend(it.get("lines", []))
            else:
                out.append(f"--- {p} ERROR: not found ---")
        return "\n".join(out)

    def find(self, queries: list[str]) -> str:
        multi = len(queries) > 1
        out: list[str] = []
        for q in queries:
            if multi:
                out.append(f"=== {q} ===")
            ql = q.lower()
            by_sha: dict[str, tuple[dict[str, Any], list[str]]] = {}
            order: list[str] = []
            for src in self.sources:
                try:
                    if src.kind == "local" and src.md_dir:
                        manifests = load_all_manifests(src.md_dir.resolve())
                        items = [
                            m for _, m in sorted(manifests.items())
                            if ql in m["md_path"].lower() or ql in m["title"].lower() or ql in m["headings"].lower()
                        ]
                    elif src.kind == "postgres":
                        items = [it for _, rows in pg_find(src.dsn, [q]) for it in rows]
                    elif src.kind == "remote":
                        items = _remote_get(src.url, f"/v1/find?{urlencode({'q': q})}").get("items", [])
                    else:
                        items = []
                except Exception:
                    continue
                for it in items:
                    fresh = "latest" if it.get("is_latest", True) else "superseded"
                    label = (
                        f"{src.name} | {it['vendor']}/{it['tool']} {it['version']} ({fresh})"
                        if self.federated
                        else f"{it['vendor']}/{it['tool']} {it['version']} ({fresh})"
                    )
                    key = it.get("raw_sha256") or it["md_path"]
                    if key in by_sha:
                        if label not in by_sha[key][1]:
                            by_sha[key][1].append(label)
                    else:
                        order.append(key)
                        by_sha[key] = (it, [label])
            for k in order:
                it, labels = by_sha[k]
                out.append(f"[{', '.join(labels)}] {it['md_path']}\t{it.get('title', '')}")
        return "\n".join(out)

    def sources_list(self, filt: str = "", as_json: bool = False) -> str:
        all_items: list[dict[str, Any]] = []
        for src in self.sources:
            try:
                if src.kind == "local" and src.md_dir:
                    manifests = load_all_manifests(src.md_dir.resolve())
                    counts: dict[tuple[str, str, str, str], list[Any]] = {}
                    for m in manifests.values():
                        k = (m["category"], m["vendor"], m["tool"], m["version"])
                        if k not in counts:
                            counts[k] = [False, 0]
                        counts[k][0] = counts[k][0] or m["is_latest"]
                        counts[k][1] += 1
                    items = [
                        {"category": k[0], "vendor": k[1], "tool": k[2], "version": k[3], "is_latest": v[0], "docs": v[1]}
                        for k, v in sorted(counts.items())
                    ]
                elif src.kind == "postgres":
                    items = pg_sources(src.dsn)
                elif src.kind == "remote":
                    items = _remote_get(src.url, "/v1/sources").get("sources", [])
                else:
                    items = []
            except Exception:
                continue
            for it in items:
                if self.federated:
                    it["source"] = src.name
            all_items.extend(items)

        ft = filt.lower()
        filtered = [it for it in all_items if not ft or ft in json.dumps(it).lower()]
        if as_json:
            return json.dumps(filtered, indent=2)
        lines = []
        for it in filtered:
            fresh = "latest" if it.get("is_latest", True) else "superseded"
            prefix = f"[{it['source']}] " if "source" in it else ""
            lines.append(f"{prefix}{it['category']:10s} {it['vendor']}/{it['tool']}/{it['version']} ({fresh}, {it['docs']} docs)")
        return "\n".join(lines)

    def fetch_image_bytes(self, rel: str) -> tuple[Path, bytes]:
        for src in self.sources:
            try:
                if src.kind == "local" and src.md_dir:
                    p = _safe_join(src.md_dir, rel)
                    return p, p.read_bytes()
                if src.kind == "remote":
                    url = f"{src.url}/v1/image?{urlencode({'path': rel})}"
                    with urllib.request.urlopen(url, timeout=60) as resp:
                        data = resp.read()
                    dest = Path(tempfile.gettempdir()) / "docrag_images"
                    dest.mkdir(parents=True, exist_ok=True)
                    out_p = dest / Path(rel).name
                    out_p.write_bytes(data)
                    return out_p, data
            except Exception:
                continue
        raise FileNotFoundError(f"image not found: {rel}")


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    pre_cfg_path: Path | None = None
    for i, tok in enumerate(raw_argv):
        if tok == "--config" and i + 1 < len(raw_argv):
            pre_cfg_path = Path(raw_argv[i + 1])
            break
    pre_cfg = _load_cfg(pre_cfg_path)
    pre_sources = _resolve_sources(pre_cfg)
    show_search = _has_lancedb_index(pre_sources)

    parser = argparse.ArgumentParser(
        prog="docrag",
        description="Zero-auth federated documentation store CLI, HTTP server, and stdio MCP server",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to docrag.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("ls", help="List directories and files (like `ls`, single or batch)")
    p_ls.add_argument("subdirs", nargs="*")
    p_ls.add_argument("--md", type=Path, default=None)

    p_stat = sub.add_parser("stat", help="Show provenance metadata for 1+ paths")
    p_stat.add_argument("paths", nargs="+")
    p_stat.add_argument("--md", type=Path, default=None)

    p_grep = sub.add_parser("grep", help="Regex grep (1+ batched patterns, unlimited, targets latest)")
    p_grep.add_argument("patterns", nargs="+")
    p_grep.add_argument("--md", type=Path, default=None)
    p_grep.add_argument("--subdir", default="")
    p_grep.add_argument("--vendor", default=None)
    p_grep.add_argument("--tool", default=None)
    p_grep.add_argument("-V", "--version", action="append", default=[], dest="versions")
    p_grep.add_argument("--all-versions", action="store_true")
    p_grep.add_argument("-n", "--line-number", action="store_true")
    p_grep.add_argument("-i", "--ignore-case", action="store_true")
    p_grep.add_argument("-E", "--extended-regexp", action="store_true")
    p_grep.add_argument("-s", "--case-sensitive", action="store_true")
    p_grep.add_argument("-l", "--files-with-matches", action="store_true")
    p_grep.add_argument("-c", "--count", action="store_true")
    p_grep.add_argument("-C", "--context", type=int, default=0)

    p_read = sub.add_parser("read", help="Read 1+ files or line ranges (path:120-180)")
    p_read.add_argument("specs", nargs="+")
    p_read.add_argument("--start", type=int, default=1)
    p_read.add_argument("--end", type=int, default=0)
    p_read.add_argument("--md", type=Path, default=None)

    p_src = sub.add_parser("sources", help="List indexed corpora across configured sources")
    p_src.add_argument("--md", type=Path, default=None)
    p_src.add_argument("--filter", default="")
    p_src.add_argument("--json", action="store_true")

    p_find = sub.add_parser("find", help="Find files by 1+ path/title/heading substrings")
    p_find.add_argument("queries", nargs="+")
    p_find.add_argument("--md", type=Path, default=None)

    p_img = sub.add_parser("image", help="Resolve or fetch raw figure PNGs for direct visual inspection")
    p_img.add_argument("images", nargs="+")
    p_img.add_argument("--md", type=Path, default=None)
    p_img.add_argument("-o", "--out-dir", type=Path, default=None)

    p_up = sub.add_parser("upload", aliases=["submit"], help="Upload docs with required --version (gated by allow_upload)")
    p_up.add_argument("sources", nargs="*", type=Path)
    p_up.add_argument("--name", default=None)
    p_up.add_argument("--text", default=None)
    p_up.add_argument("--category", default="docs", choices=["docs", "src", "internal", "feedback"])
    p_up.add_argument("--vendor", required=True)
    p_up.add_argument("--tool", required=True)
    p_up.add_argument("--version", required=True)
    p_up.add_argument("--not-latest", action="store_true")
    p_up.add_argument("--replace", action="store_true")
    p_up.add_argument("--no-compress", action="store_true")
    p_up.add_argument("--raw", type=Path, default=None)
    p_up.add_argument("--md", type=Path, default=None)

    p_idb = sub.add_parser("init-db", help="Initialize PostgreSQL schema (LZ4 TOAST + pg_trgm)")
    p_idb.add_argument("--dsn", default=None)

    p_srv = sub.add_parser("serve", help="Run collaborative HTTP server (--memory + zstd snapshot)")
    p_srv.add_argument("--raw", type=Path, default=Path("corpus/raw"))
    p_srv.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8321)
    p_srv.add_argument("--memory", action="store_true")
    p_srv.add_argument("--snapshot", type=Path, default=None)

    p_mcp = sub.add_parser("mcp", help="Run read-only stdio JSON-RPC 2.0 MCP server")
    p_mcp.add_argument("--md", type=Path, default=None)

    p_ing = sub.add_parser("ingest", help="Ingest local files, OneDrive sync folder (8a), or SharePoint URL (8b)")
    p_ing.add_argument("source", nargs="?", type=Path, default=None)
    p_ing.add_argument("--from-onedrive", type=Path, default=None, help="OneDrive-synced SharePoint folder (8a)")
    p_ing.add_argument("--from-sharepoint", default="", help="SharePoint folder/file URL via Microsoft Graph (8b)")
    p_ing.add_argument("--tenant-id", default="")
    p_ing.add_argument("--client-id", default="")
    p_ing.add_argument("--debounce-minutes", type=float, default=10.0)
    p_ing.add_argument("--source-url-base", default="")
    p_ing.add_argument("--md", type=Path, default=Path("corpus/md"))
    p_ing.add_argument("--raw", type=Path, default=None)
    p_ing.add_argument("--category", default="docs", choices=["docs", "src", "internal", "feedback"])
    p_ing.add_argument("--vendor", default="sharepoint")
    p_ing.add_argument("--tool", default="library")
    p_ing.add_argument("--version", default="v1.0")
    p_ing.add_argument("--replace", action="store_true")
    p_ing.add_argument("--no-compress", action="store_true")

    if show_search:
        p_sch = sub.add_parser("search", help="Hybrid semantic search across LanceDB indices")
        p_sch.add_argument("query")
        p_sch.add_argument("--limit", type=int, default=10)
        p_sch.add_argument("--md", type=Path, default=None)

    args = parser.parse_args(raw_argv)
    cfg = _load_cfg(args.config)

    try:
        if args.cmd == "init-db":
            dsn = args.dsn or cfg.get("postgres", {}).get("dsn", "")
            if not dsn:
                raise ValueError("provide --dsn or set [postgres] dsn in docrag.toml")
            init_schema(dsn)
            print(json.dumps({"ok": True, "initialized": "postgres"}))
            return 0

        if args.cmd == "serve":
            run_server(args.raw, args.md, host=args.host, port=args.port, memory=True, snapshot=args.snapshot)
            return 0

        if args.cmd == "ingest":
            if args.from_onedrive:
                from .sharepoint import sync_onedrive_folder

                res = sync_onedrive_folder(
                    args.from_onedrive, md_root=args.md, raw_root=args.raw, category=args.category,
                    vendor=args.vendor, tool=args.tool, debounce_minutes=args.debounce_minutes,
                    source_url_base=args.source_url_base, compress=not args.no_compress,
                )
                print(json.dumps(res, indent=2))
                return 0
            if args.from_sharepoint:
                from .sharepoint import device_code_login, pull_from_sharepoint_graph

                if not args.tenant_id or not args.client_id:
                    raise ValueError("--from-sharepoint requires --tenant-id and --client-id")
                tok = device_code_login(args.tenant_id, args.client_id)
                res = pull_from_sharepoint_graph(
                    args.from_sharepoint, access_token=tok, md_root=args.md, raw_root=args.raw,
                    category=args.category, vendor=args.vendor, tool=args.tool, compress=not args.no_compress,
                )
                print(json.dumps(res, indent=2))
                return 0
            if not args.source:
                raise ValueError("provide a local source path, --from-onedrive, or --from-sharepoint")
            from scripts.ingest_md import ingest_files

            res = ingest_files(
                args.source, md_root=args.md, raw_root=args.raw, category=args.category,
                vendor=args.vendor, tool=args.tool, version=args.version,
                replace=args.replace, compress=not args.no_compress,
            )
            print(json.dumps(res, indent=2))
            return 0

        if args.cmd == "ls":
            out = Engine(_resolve_sources(cfg, args.md)).ls(args.subdirs)
            if out:
                print(out)
            return 0

        if args.cmd == "stat":
            print(Engine(_resolve_sources(cfg, args.md)).stat(args.paths))
            return 0

        if args.cmd == "grep":
            versions = [v.strip() for raw_v in args.versions for v in raw_v.split(",") if v.strip()]
            out = Engine(_resolve_sources(cfg, args.md)).grep(
                args.patterns, subdir=args.subdir, vendor=args.vendor, tool=args.tool,
                versions=versions, all_versions=args.all_versions, case_sensitive=args.case_sensitive,
                files_only=args.files_with_matches, count_only=args.count, context=args.context,
            )
            print(out)
            return 0

        if args.cmd == "read":
            print(Engine(_resolve_sources(cfg, args.md)).read(args.specs, args.start, args.end))
            return 0

        if args.cmd == "find":
            out = Engine(_resolve_sources(cfg, args.md)).find(args.queries)
            if out:
                print(out)
            return 0

        if args.cmd == "sources":
            out = Engine(_resolve_sources(cfg, args.md)).sources_list(args.filter, args.json)
            if out:
                print(out)
            return 0

        if args.cmd == "image":
            eng = Engine(_resolve_sources(cfg, args.md))
            for rel in args.images:
                p, data = eng.fetch_image_bytes(rel)
                if args.out_dir:
                    args.out_dir.mkdir(parents=True, exist_ok=True)
                    dest = args.out_dir / Path(rel).name
                    dest.write_bytes(data)
                    print(str(dest))
                else:
                    print(str(p))
            return 0

        if args.cmd == "mcp":
            sources = _resolve_sources(cfg, args.md)
            eng = Engine(sources)
            has_ldb = _has_lancedb_index(sources)

            def _call(name: str, a: dict[str, Any]) -> list[dict[str, Any]]:
                if name == "ls":
                    return [{"type": "text", "text": eng.ls(a.get("subdirs") or [])}]
                if name == "sources":
                    return [{"type": "text", "text": eng.sources_list()}]
                if name == "find":
                    return [{"type": "text", "text": eng.find(a.get("queries") or [])}]
                if name == "stat":
                    return [{"type": "text", "text": eng.stat(a.get("paths") or [])}]
                if name == "grep":
                    txt = eng.grep(
                        a.get("patterns") or [], subdir=a.get("subdir", ""), vendor=a.get("vendor"),
                        tool=a.get("tool"), versions=a.get("versions") or [],
                        all_versions=bool(a.get("all_versions", False)),
                        case_sensitive=bool(a.get("case_sensitive", False)),
                        files_only=bool(a.get("files_only", False)),
                        count_only=bool(a.get("count_only", False)),
                        context=int(a.get("context", 0) or 0),
                    )
                    return [{"type": "text", "text": txt}]
                if name == "read":
                    txt = eng.read(a.get("specs") or [], int(a.get("start", 1) or 1), int(a.get("end", 0) or 0))
                    return [{"type": "text", "text": txt}]
                if name == "image":
                    content: list[dict[str, Any]] = []
                    for rel in a.get("images") or []:
                        _, data = eng.fetch_image_bytes(rel)
                        content.append({"type": "text", "text": f"Figure: {rel}"})
                        content.append({"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"})
                    return content
                if name == "search" and has_ldb:
                    from .search_lancedb import search_lancedb_rrf

                    md_dirs = [s.md_dir for s in sources if s.kind == "local" and s.md_dir]
                    return [{"type": "text", "text": search_lancedb_rrf(md_dirs, a.get("query", ""), limit=int(a.get("limit", 10) or 10))}]
                raise ValueError(f"unknown tool: {name}")

            return run_stdio_mcp(has_lancedb=has_ldb, call_tool=_call)

        if args.cmd == "search":
            from .search_lancedb import search_lancedb_rrf

            sources = _resolve_sources(cfg, args.md)
            md_dirs = [s.md_dir for s in sources if s.kind == "local" and s.md_dir]
            print(search_lancedb_rrf(md_dirs, args.query, limit=args.limit))
            return 0

        if args.cmd in ("upload", "submit"):
            if not cfg.get("allow_upload", False):
                raise ValueError("uploads are disabled in docrag.toml (set `allow_upload = true` on authorized uploader machines)")
            is_latest = not args.not_latest
            files: list[tuple[str, bytes]] = []
            if args.sources:
                for src in args.sources:
                    if not src.is_file():
                        raise FileNotFoundError(f"source not found: {src}")
                    fname = args.name if (not files and args.name) else src.name
                    files.append((fname, src.read_bytes()))
            else:
                body = args.text if args.text is not None else sys.stdin.read()
                if not body.strip():
                    raise ValueError("provide source paths, --text, or pipe stdin")
                files.append((args.name or "uploaded.md", body.encode("utf-8")))

            target = _resolve_sources(cfg, args.md, args.raw)[0]
            results = []
            for fname, data in files:
                if target.kind == "local" and target.md_dir and target.raw_dir:
                    results.append(_local_upload_one(
                        target.raw_dir, target.md_dir, category=args.category, vendor=args.vendor,
                        tool=args.tool, version=args.version, is_latest=is_latest,
                        replace=args.replace, compress=not args.no_compress, filename=fname, data=data,
                    ))
                elif target.kind == "postgres":
                    ver = _norm_ver(args.version)
                    sha = hashlib.sha256(data).hexdigest()
                    raw_rel = f"raw/{args.vendor}/{args.tool}/{ver}-{sha[:12]}/{fname}"
                    md_rel = f"{args.category}/{ver}/{fname}" if args.category in ("feedback", "internal") else f"{args.category}/{args.vendor}/{args.tool}/{ver}/{fname}"
                    results.append(pg_upsert_doc(
                        target.dsn, path=md_rel, raw_path=raw_rel, raw_sha256=sha,
                        body_md=data.decode("utf-8", errors="replace"), category=args.category,
                        vendor=args.vendor, tool=args.tool, version=ver, is_latest=is_latest, replace=args.replace,
                    ))
                elif target.kind == "remote":
                    try:
                        results.append(_remote_post(target.url, "/v1/upload", {
                            "category": args.category, "vendor": args.vendor, "tool": args.tool,
                            "version": args.version, "is_latest": is_latest, "replace": args.replace,
                            "filename": fname, "content_b64": base64.b64encode(data).decode("ascii"),
                        }))
                    except urllib.error.HTTPError as he:
                        raise ValueError(he.read().decode("utf-8", errors="replace")) from he
            print(json.dumps({"results": results}, indent=2))
            return 0
    except Exception as exc:
        print(f"docrag error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
