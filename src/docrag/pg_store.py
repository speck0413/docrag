"""PostgreSQL backend for docrag: LZ4 TOAST + pg_trgm regex acceleration. Auth is handled outside docrag."""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

PRIO = {"feedback": 3.0, "internal": 2.0, "docs": 1.0, "src": 1.0}
FIG_RX = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


@contextmanager
def _connect(dsn: str) -> Iterator[Any]:
    import psycopg

    with psycopg.connect(dsn) as conn:
        yield conn


def init_schema(dsn: str, schema_path: Path | None = None) -> None:
    import psycopg

    sp = schema_path or Path(__file__).resolve().parents[2] / "sql" / "schema.sql"
    sql = sp.read_text(encoding="utf-8")
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)


def _find_nearby_figure(doc_path: str, lines: list[str], idx: int) -> str | None:
    start = max(0, idx - 3)
    end = min(len(lines) - 1, idx + 3)
    parent = Path(doc_path).parent.as_posix()
    for j in range(start, end + 1):
        m = FIG_RX.search(lines[j])
        if m:
            cap, rel_img = m.group(1), m.group(2)
            if not parent or parent == "." or rel_img.startswith(("docs/", "internal/", "feedback/", "src/")):
                full = rel_img
            else:
                full = f"{parent}/{rel_img}"
            return f"[figure: {full} | {cap}]"
    return None


def pg_upsert_doc(
    dsn: str,
    *,
    path: str,
    body_md: str,
    raw_path: str = "",
    raw_sha256: str = "",
    category: str = "docs",
    vendor: str = "general",
    tool: str = "general",
    version: str = "v1.0",
    is_latest: bool = True,
    replace: bool = False,
    docling_version: str = "",
    source_url: str = "",
    source_version: str = "",
) -> dict[str, Any]:
    sha = raw_sha256 or hashlib.sha256(body_md.encode("utf-8")).hexdigest()
    heads = [
        m.group(2).strip()
        for l in body_md.splitlines()
        if (m := re.match(r"^(#{1,3})\s+(.+)$", l.strip()))
    ]
    title = (heads[0] if heads else Path(path).stem)[:120]
    headings = " | ".join(heads[:10])
    prio = PRIO.get(category, 1.0)

    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT raw_sha256 FROM documents WHERE path = %s", (path,))
            row = cur.fetchone()
            if row is not None:
                if row[0] == sha:
                    return {"status": "already_ingested", "path": path, "version": version, "raw_sha256": sha}
                if not replace:
                    raise ValueError(f"{version} already exists at {path} with a different hash; pass --replace to overwrite")

            if is_latest:
                cur.execute(
                    "UPDATE documents SET is_latest = false WHERE category = %s AND vendor = %s AND tool = %s AND version <> %s",
                    (category, vendor, tool, version),
                )
            cur.execute(
                """
                INSERT INTO documents
                  (path, raw_path, raw_sha256, category, vendor, tool, version, is_latest, priority,
                   docling_version, source_url, source_version, title, headings, body_md)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (path) DO UPDATE SET
                  raw_path = EXCLUDED.raw_path,
                  raw_sha256 = EXCLUDED.raw_sha256,
                  category = EXCLUDED.category,
                  vendor = EXCLUDED.vendor,
                  tool = EXCLUDED.tool,
                  version = EXCLUDED.version,
                  is_latest = EXCLUDED.is_latest,
                  priority = EXCLUDED.priority,
                  docling_version = EXCLUDED.docling_version,
                  source_url = EXCLUDED.source_url,
                  source_version = EXCLUDED.source_version,
                  title = EXCLUDED.title,
                  headings = EXCLUDED.headings,
                  body_md = EXCLUDED.body_md,
                  updated_at = now()
                """,
                (
                    path, raw_path, sha, category, vendor, tool, version, is_latest, prio,
                    docling_version, source_url, source_version, title, headings, body_md,
                ),
            )
        conn.commit()
    return {"status": "ingested", "path": path, "raw_path": raw_path, "version": version, "is_latest": is_latest, "raw_sha256": sha}


def pg_ls(dsn: str, subdir: str = "") -> list[str]:
    prefix = "" if subdir in ("", ".", "/") else subdir.strip("/") + "/"
    entries: set[str] = set()
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT path FROM documents WHERE path LIKE %s ORDER BY path ASC", (prefix + "%",))
            for (p,) in cur.fetchall():
                rest = p[len(prefix):] if p.startswith(prefix) else p
                if "/" in rest:
                    entries.add(rest.split("/", 1)[0] + "/")
                else:
                    entries.add(rest)
    return sorted(entries)


def pg_stat(dsn: str, paths: list[str]) -> list[dict[str, Any]]:
    by_path: dict[str, dict[str, Any]] = {}
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, raw_path, raw_sha256, category, vendor, tool, version, is_latest, priority, "
                "docling_version, source_url, source_version, title, body_md "
                "FROM documents WHERE path = ANY(%s)",
                (paths,),
            )
            for r in cur.fetchall():
                body = r[13]
                cur.execute(
                    "SELECT DISTINCT version, is_latest FROM documents WHERE vendor = %s AND tool = %s ORDER BY version ASC",
                    (r[4], r[5]),
                )
                versions = [{"version": vr[0], "is_latest": vr[1]} for vr in cur.fetchall()]
                by_path[r[0]] = {
                    "path": r[0], "raw_path": r[1], "raw_sha256": r[2], "category": r[3],
                    "vendor": r[4], "tool": r[5], "version": r[6], "is_latest": r[7],
                    "versions": versions, "priority": float(r[8]),
                    "docling_version": r[9], "source_url": r[10], "source_version": r[11],
                    "title": r[12], "lines": len(body.splitlines()), "bytes": len(body.encode("utf-8")),
                }
    return [by_path.get(p, {"path": p, "error": "not found"}) for p in paths]


def pg_grep(
    dsn: str,
    patterns: list[str],
    *,
    vendor: str | None = None,
    tool: str | None = None,
    versions: list[str] | None = None,
    all_versions: bool = False,
    subdir: str = "",
    case_sensitive: bool = False,
    files_only: bool = False,
    count_only: bool = False,
    context: int = 0,
) -> list[tuple[str, list[dict[str, Any]]]]:
    results: list[tuple[str, list[dict[str, Any]]]] = []
    lower_vers = [v.lower() for v in (versions or []) if v]
    op = "~" if case_sensitive else "~*"
    flags = 0 if case_sensitive else re.IGNORECASE

    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            for pat in patterns:
                clauses = [f"body_md {op} %s"]
                params: list[Any] = [pat]
                if vendor:
                    clauses.append("lower(vendor) = lower(%s)")
                    params.append(vendor)
                if tool:
                    clauses.append("lower(tool) = lower(%s)")
                    params.append(tool)
                if subdir:
                    clauses.append("path LIKE %s")
                    params.append(subdir.rstrip("/") + "/%")
                if lower_vers:
                    clauses.append("lower(version) = ANY(%s)")
                    params.append(lower_vers)
                elif not all_versions:
                    clauses.append("is_latest = true")

                sql = (
                    "SELECT path, raw_sha256, vendor, tool, version, is_latest, priority, body_md FROM documents WHERE "
                    + " AND ".join(clauses)
                    + " ORDER BY priority DESC, path ASC"
                )
                cur.execute(sql, params)
                rx = re.compile(pat, flags)
                matches: list[dict[str, Any]] = []
                for doc_path, sha, ven, tl, ver, is_lat, prio, body in cur.fetchall():
                    lines = body.splitlines()
                    hit_lines: list[str] = []
                    matched = 0
                    for idx, line in enumerate(lines):
                        if rx.search(line):
                            matched += 1
                            if files_only or count_only:
                                continue
                            s = max(0, idx - context)
                            e = min(len(lines) - 1, idx + context)
                            fig_note = _find_nearby_figure(doc_path, lines, idx)
                            for j in range(s, e + 1):
                                sep = ":" if j == idx else "-"
                                suffix = f" {fig_note}" if (j == idx and fig_note) else ""
                                hit_lines.append(f"{doc_path}{sep}{j+1}{sep}{lines[j]}{suffix}")
                    if matched > 0:
                        if files_only:
                            hit_lines = [doc_path]
                        elif count_only:
                            hit_lines = [f"{doc_path}:{matched}"]
                        matches.append({
                            "path": doc_path, "raw_sha256": sha, "vendor": ven, "tool": tl,
                            "version": ver, "is_latest": is_lat, "priority": float(prio),
                            "lines": hit_lines, "match_count": matched,
                        })
                results.append((pat, matches))
    return results


def pg_read(dsn: str, specs: list[tuple[str, int, int]]) -> list[dict[str, Any]]:
    paths = list({p for p, _, _ in specs})
    by_path: dict[str, tuple[str, str, str, str, bool, str, str]] = {}
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, raw_sha256, vendor, tool, version, is_latest, category, body_md FROM documents WHERE path = ANY(%s)",
                (paths,),
            )
            for r in cur.fetchall():
                by_path[r[0]] = (r[1], r[2], r[3], r[4], r[5], r[6], r[7])

    out = []
    for p, start, end in specs:
        if p not in by_path:
            out.append({"path": p, "error": "not found"})
            continue
        sha, vendor, tool, version, is_latest, category, body = by_path[p]
        all_lines = body.splitlines()
        s = max(1, start)
        e = len(all_lines) if end == 0 else min(len(all_lines), max(s, end))
        out.append({
            "path": p, "raw_sha256": sha, "vendor": vendor, "tool": tool, "version": version,
            "is_latest": is_latest, "category": category,
            "start": s, "end": e, "total_lines": len(all_lines),
            "lines": [f"{i}: {all_lines[i-1]}" for i in range(s, e + 1)],
        })
    return out


def pg_sources(dsn: str) -> list[dict[str, Any]]:
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT category, vendor, tool, version, bool_or(is_latest), count(*) "
                "FROM documents GROUP BY category, vendor, tool, version "
                "ORDER BY category, vendor, tool, version"
            )
            return [
                {"category": r[0], "vendor": r[1], "tool": r[2], "version": r[3], "is_latest": r[4], "docs": r[5]}
                for r in cur.fetchall()
            ]


def pg_find(dsn: str, queries: list[str]) -> list[tuple[str, list[dict[str, Any]]]]:
    out = []
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            for q in queries:
                like = f"%{q}%"
                cur.execute(
                    "SELECT path, raw_path, raw_sha256, category, vendor, tool, version, is_latest, priority, title, headings "
                    "FROM documents WHERE path ILIKE %s OR title ILIKE %s OR headings ILIKE %s "
                    "ORDER BY priority DESC, path ASC",
                    (like, like, like),
                )
                rows = [
                    {
                        "md_path": r[0], "raw_path": r[1], "raw_sha256": r[2], "category": r[3],
                        "vendor": r[4], "tool": r[5], "version": r[6], "is_latest": r[7],
                        "priority": float(r[8]), "title": r[9], "headings": r[10],
                    }
                    for r in cur.fetchall()
                ]
                out.append((q, rows))
    return out
