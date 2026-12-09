"""PostgreSQL backend for docrag: emulates ripgrep/read/find/sources/submit with LZ4 + pg_trgm + RLS."""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

PRIO = {"feedback": 3.0, "internal": 2.0, "docs": 1.0, "src": 1.0}


@contextmanager
def _connect(
    dsn: str,
    *,
    user: str = "anonymous",
    groups: list[str] | None = None,
    role: str = "reader",
) -> Iterator[Any]:
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT set_config('app.user', %s, false)", (user,))
            cur.execute("SELECT set_config('app.groups', %s, false)", (",".join(groups or []),))
            cur.execute("SELECT set_config('app.role', %s, false)", (role,))
        yield conn


def init_schema(dsn: str, schema_path: Path | None = None) -> None:
    import psycopg

    sp = schema_path or Path(__file__).resolve().parents[2] / "sql" / "schema.sql"
    sql = sp.read_text(encoding="utf-8")
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)


def pg_upsert_doc(
    dsn: str,
    *,
    path: str,
    body_md: str,
    category: str = "docs",
    vendor: str = "general",
    tool: str = "general",
    version: str = "latest",
    is_latest: bool = True,
    visibility: str = "public",
    allowed_users: list[str] | None = None,
    allowed_groups: list[str] | None = None,
    user: str = "agent",
    groups: list[str] | None = None,
    role: str = "writer",
) -> dict[str, Any]:
    sha = hashlib.sha256(body_md.encode("utf-8")).hexdigest()
    heads = [
        m.group(2).strip()
        for l in body_md.splitlines()
        if (m := re.match(r"^(#{1,3})\s+(.+)$", l.strip()))
    ]
    title = (heads[0] if heads else Path(path).stem)[:120]
    headings = " | ".join(heads[:10])
    prio = PRIO.get(category, 1.0)
    if path.startswith("user/"):
        prio *= 10.0

    with _connect(dsn, user=user, groups=groups, role=role) as conn:
        with conn.cursor() as cur:
            if is_latest:
                cur.execute(
                    "UPDATE documents SET is_latest = false WHERE category = %s AND vendor = %s AND tool = %s AND version <> %s",
                    (category, vendor, tool, version),
                )
            cur.execute(
                """
                INSERT INTO documents
                  (path, category, vendor, tool, version, is_latest, priority, visibility,
                   allowed_users, allowed_groups, sha256, title, headings, body_md)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (path) DO UPDATE SET
                  category = EXCLUDED.category,
                  vendor = EXCLUDED.vendor,
                  tool = EXCLUDED.tool,
                  version = EXCLUDED.version,
                  is_latest = EXCLUDED.is_latest,
                  priority = EXCLUDED.priority,
                  visibility = EXCLUDED.visibility,
                  allowed_users = EXCLUDED.allowed_users,
                  allowed_groups = EXCLUDED.allowed_groups,
                  sha256 = EXCLUDED.sha256,
                  title = EXCLUDED.title,
                  headings = EXCLUDED.headings,
                  body_md = EXCLUDED.body_md,
                  updated_at = now()
                """,
                (
                    path, category, vendor, tool, version, is_latest, prio, visibility,
                    allowed_users or [], allowed_groups or [], sha, title, headings, body_md,
                ),
            )
        conn.commit()
    return {"path": path, "version": version, "is_latest": is_latest, "sha256": sha[:16], "visibility": visibility}


def pg_ls(
    dsn: str,
    subdir: str = "",
    *,
    user: str = "anonymous",
    groups: list[str] | None = None,
    role: str = "reader",
) -> list[str]:
    prefix = "" if subdir in ("", ".", "/") else subdir.strip("/") + "/"
    entries: set[str] = set()
    with _connect(dsn, user=user, groups=groups, role=role) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT path FROM documents WHERE path LIKE %s ORDER BY path ASC", (prefix + "%",))
            for (p,) in cur.fetchall():
                rest = p[len(prefix):] if p.startswith(prefix) else p
                if "/" in rest:
                    entries.add(rest.split("/", 1)[0] + "/")
                else:
                    entries.add(rest)
    return sorted(entries)


def pg_stat(
    dsn: str,
    paths: list[str],
    *,
    user: str = "anonymous",
    groups: list[str] | None = None,
    role: str = "reader",
) -> list[dict[str, Any]]:
    by_path: dict[str, dict[str, Any]] = {}
    with _connect(dsn, user=user, groups=groups, role=role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, category, vendor, tool, version, is_latest, priority, visibility, sha256, title, body_md "
                "FROM documents WHERE path = ANY(%s)",
                (paths,),
            )
            for r in cur.fetchall():
                body = r[10]
                by_path[r[0]] = {
                    "path": r[0], "category": r[1], "vendor": r[2], "tool": r[3], "version": r[4],
                    "is_latest": r[5], "priority": float(r[6]), "visibility": r[7], "sha256": r[8],
                    "title": r[9], "lines": len(body.splitlines()), "bytes": len(body.encode("utf-8")),
                }
    return [by_path.get(p, {"path": p, "error": "not found or access denied"}) for p in paths]


def pg_grep(
    dsn: str,
    patterns: list[str],
    *,
    vendor: str | None = None,
    tool: str | None = None,
    version: str | None = None,
    all_versions: bool = False,
    subdir: str = "",
    files_only: bool = False,
    count_only: bool = False,
    context: int = 0,
    per_file: int = 0,
    max_matches: int = 0,
    user: str = "anonymous",
    groups: list[str] | None = None,
    role: str = "reader",
) -> list[tuple[str, list[str]]]:
    """Emulate ripgrep over PostgreSQL using pg_trgm regex (~*) + RLS + exact line/context extraction."""
    results: list[tuple[str, list[str]]] = []
    with _connect(dsn, user=user, groups=groups, role=role) as conn:
        with conn.cursor() as cur:
            for pat in patterns:
                clauses = ["body_md ~* %s"]
                params: list[Any] = [pat]
                if vendor:
                    clauses.append("vendor = %s")
                    params.append(vendor)
                if tool:
                    clauses.append("tool = %s")
                    params.append(tool)
                if subdir:
                    clauses.append("path LIKE %s")
                    params.append(subdir.rstrip("/") + "/%")
                if version:
                    clauses.append("lower(version) = lower(%s)")
                    params.append(version)
                elif not all_versions:
                    clauses.append("is_latest = true")

                sql = (
                    "SELECT path, body_md FROM documents WHERE "
                    + " AND ".join(clauses)
                    + " ORDER BY priority DESC, path ASC"
                )
                cur.execute(sql, params)
                rx = re.compile(pat, re.IGNORECASE)
                hits: list[str] = []
                for doc_path, body in cur.fetchall():
                    lines = body.splitlines()
                    matched = 0
                    extra = 0
                    for idx, line in enumerate(lines):
                        if rx.search(line):
                            if files_only:
                                hits.append(doc_path)
                                matched = 1
                                break
                            if count_only:
                                matched += 1
                                continue
                            if per_file == 0 or matched < per_file:
                                s = max(0, idx - context)
                                e = min(len(lines) - 1, idx + context)
                                for j in range(s, e + 1):
                                    sep = ":" if j == idx else "-"
                                    hits.append(f"{doc_path}{sep}{j+1}{sep}{lines[j]}")
                                matched += 1
                            else:
                                extra += 1
                    if count_only and matched > 0:
                        hits.append(f"{doc_path}:{matched}")
                    if not files_only and not count_only and extra > 0:
                        hits.append(f"{doc_path}:... (+{extra} more matches; narrow pattern or raise --per-file)")
                    if max_matches > 0 and len(hits) >= max_matches:
                        break
                results.append((pat, hits[:max_matches] if max_matches > 0 else hits))
    return results


def pg_read(
    dsn: str,
    specs: list[tuple[str, int, int]],
    *,
    user: str = "anonymous",
    groups: list[str] | None = None,
    role: str = "reader",
) -> list[dict[str, Any]]:
    paths = list({p for p, _, _ in specs})
    by_path: dict[str, tuple[str, str, str, bool, str, str]] = {}
    with _connect(dsn, user=user, groups=groups, role=role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, vendor, tool, version, is_latest, category, body_md FROM documents WHERE path = ANY(%s)",
                (paths,),
            )
            for r in cur.fetchall():
                by_path[r[0]] = (r[1], r[2], r[3], r[4], r[5], r[6])

    out = []
    for p, start, end in specs:
        if p not in by_path:
            out.append({"path": p, "error": "not found or access denied"})
            continue
        vendor, tool, version, is_latest, category, body = by_path[p]
        all_lines = body.splitlines()
        s = max(1, start)
        e = len(all_lines) if end == 0 else min(len(all_lines), max(s, end))
        out.append(
            {
                "path": p,
                "vendor": vendor,
                "tool": tool,
                "version": version,
                "is_latest": is_latest,
                "category": category,
                "start": s,
                "end": e,
                "total_lines": len(all_lines),
                "lines": [f"{i}: {all_lines[i-1]}" for i in range(s, e + 1)],
            }
        )
    return out


def pg_sources(
    dsn: str,
    *,
    user: str = "anonymous",
    groups: list[str] | None = None,
    role: str = "reader",
) -> list[dict[str, Any]]:
    with _connect(dsn, user=user, groups=groups, role=role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT category, vendor, tool, version, count(*) "
                "FROM documents GROUP BY category, vendor, tool, version "
                "ORDER BY category, vendor, tool, version"
            )
            return [
                {"category": r[0], "vendor": r[1], "tool": r[2], "version": r[3], "docs": r[4]}
                for r in cur.fetchall()
            ]


def pg_find(
    dsn: str,
    queries: list[str],
    *,
    user: str = "anonymous",
    groups: list[str] | None = None,
    role: str = "reader",
) -> list[tuple[str, list[str]]]:
    out = []
    with _connect(dsn, user=user, groups=groups, role=role) as conn:
        with conn.cursor() as cur:
            for q in queries:
                like = f"%{q}%"
                cur.execute(
                    "SELECT id, priority, category, vendor, tool, version, path, title, headings "
                    "FROM documents WHERE path ILIKE %s OR title ILIKE %s OR headings ILIKE %s "
                    "ORDER BY priority DESC, path ASC",
                    (like, like, like),
                )
                rows = [
                    f"{r[0]}\t{r[1]:.1f}\t{r[2]}\t{r[3]}\t{r[4]}\t{r[5]}\t{r[6]}\t{r[6]}\t{r[7]}\t{r[8]}"
                    for r in cur.fetchall()
                ]
                out.append((q, rows))
    return out
