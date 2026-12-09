"""In-memory document store for Python CLI parity with Rust `docrag serve --memory`.

Supports per-folder manifest hydration (silently skipping unreadable folders),
explicit version filtering, figure-aware grep, and atomic single-file zstd snapshots.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .pg_store import PRIO, _find_nearby_figure

MANIFEST_HEADER = (
    "md_path\traw_path\traw_sha256\tcategory\tvendor\ttool\tversion\t"
    "is_latest\tpriority\tdocling_version\tsource_url\tsource_version\ttitle\theadings"
)


@dataclass
class DocRow:
    id: int
    path: str
    raw_path: str
    raw_sha256: str
    category: str
    vendor: str
    tool: str
    version: str
    is_latest: bool
    priority: float
    docling_version: str
    source_url: str
    source_version: str
    title: str
    headings: str
    body_md: str


def parse_manifest_tsv(text: str) -> dict[str, dict[str, Any]]:
    lines = text.splitlines()
    if not lines:
        return {}
    cols = lines[0].split("\t")
    col_idx = {c: i for i, c in enumerate(cols)}
    out: dict[str, dict[str, Any]] = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        parts = line.split("\t")

        def get(name: str, default: str = "") -> str:
            i = col_idx.get(name)
            return parts[i] if (i is not None and i < len(parts)) else default

        md_path = get("md_path")
        if not md_path:
            continue
        lat_raw = get("is_latest", "true").lower()
        is_latest = lat_raw not in ("false", "0", "no")
        try:
            prio = float(get("priority", "1.0"))
        except ValueError:
            prio = 1.0
        out[md_path] = {
            "md_path": md_path,
            "raw_path": get("raw_path"),
            "raw_sha256": get("raw_sha256"),
            "category": get("category", "docs"),
            "vendor": get("vendor", "general"),
            "tool": get("tool", "general"),
            "version": get("version", "v1.0"),
            "is_latest": is_latest,
            "priority": prio,
            "docling_version": get("docling_version"),
            "source_url": get("source_url"),
            "source_version": get("source_version"),
            "title": get("title"),
            "headings": get("headings"),
        }
    return out


def load_all_manifests(md_root: Path) -> dict[str, dict[str, Any]]:
    """Read per-folder manifest.tsv files (silently skipping unreadable dirs); fallback to legacy root."""
    out: dict[str, dict[str, Any]] = {}
    root_m = md_root / "manifest.tsv"
    try:
        if root_m.is_file():
            out.update(parse_manifest_tsv(root_m.read_text(encoding="utf-8")))
    except OSError:
        pass
    try:
        entries = list(md_root.iterdir())
    except OSError:
        return out
    for entry in entries:
        try:
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            mp = entry / "manifest.tsv"
            if mp.is_file():
                out.update(parse_manifest_tsv(mp.read_text(encoding="utf-8")))
        except OSError:
            continue
    return out


def write_folder_manifest(folder_dir: Path, rows: dict[str, dict[str, Any]]) -> None:
    """Atomically write a per-folder manifest.tsv."""
    folder_dir.mkdir(parents=True, exist_ok=True)
    lines = [MANIFEST_HEADER]
    for md_path in sorted(rows.keys()):
        r = rows[md_path]
        lines.append(
            "\t".join([
                r.get("md_path", md_path),
                r.get("raw_path", ""),
                r.get("raw_sha256", ""),
                r.get("category", "docs"),
                r.get("vendor", "general"),
                r.get("tool", "general"),
                r.get("version", "v1.0"),
                "true" if r.get("is_latest", True) else "false",
                f"{float(r.get('priority', 1.0)):.1f}",
                r.get("docling_version", ""),
                r.get("source_url", ""),
                r.get("source_version", ""),
                str(r.get("title", "")).replace("\t", " "),
                str(r.get("headings", "")).replace("\t", " "),
            ])
        )
    mp = folder_dir / "manifest.tsv"
    tmp = folder_dir / f".manifest.tsv.tmp.{os.getpid()}"
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, mp)


def read_text_maybe_zst(path: Path) -> str:
    if path.suffix.lower() == ".zst":
        import zstandard as zstd

        return zstd.ZstdDecompressor().decompress(path.read_bytes()).decode("utf-8", errors="replace")
    return path.read_text(encoding="utf-8", errors="replace")


def infer_meta_from_path(rel: str) -> tuple[str, str, str, str]:
    parts = rel.lstrip("/").split("/")
    if parts and parts[0] in ("feedback", "internal"):
        return (parts[0], "general", "general", "v1.0")
    if len(parts) >= 4 and parts[0] in ("docs", "src"):
        return (parts[0], parts[1], parts[2], parts[3])
    return ("docs", "general", "general", "v1.0")


def _make_row(
    doc_id: int,
    path: str,
    body_md: str,
    *,
    raw_path: str = "",
    raw_sha256: str = "",
    category: str = "docs",
    vendor: str = "general",
    tool: str = "general",
    version: str = "v1.0",
    is_latest: bool = True,
    docling_version: str = "",
    source_url: str = "",
    source_version: str = "",
    title: str = "",
    headings: str = "",
) -> DocRow:
    sha = raw_sha256 or hashlib.sha256(body_md.encode("utf-8")).hexdigest()
    heads = [
        m.group(2).strip()
        for l in body_md.splitlines()
        if (m := re.match(r"^(#{1,3})\s+(.+)$", l.strip()))
    ]
    t = title or (heads[0] if heads else Path(path).stem)[:120]
    h = headings or " | ".join(heads[:10])
    return DocRow(
        id=doc_id, path=path, raw_path=raw_path, raw_sha256=sha, category=category,
        vendor=vendor, tool=tool, version=version, is_latest=is_latest,
        priority=PRIO.get(category, 1.0), docling_version=docling_version,
        source_url=source_url, source_version=source_version, title=t, headings=h, body_md=body_md,
    )


class MemDb:
    def __init__(self) -> None:
        self.next_id: int = 0
        self.docs: dict[str, DocRow] = {}

    def __len__(self) -> int:
        return len(self.docs)

    def total_bytes(self) -> int:
        return sum(len(d.body_md.encode("utf-8")) for d in self.docs.values())

    def etag(self) -> str:
        h = hashlib.sha256()
        for k in sorted(self.docs.keys()):
            d = self.docs[k]
            h.update(k.encode("utf-8"))
            h.update(d.raw_sha256.encode("utf-8"))
            h.update(b"1" if d.is_latest else b"0")
        return h.hexdigest()[:16]

    def save_snapshot(self, snap_path: Path) -> int:
        import zstandard as zstd

        snap_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"next_id": self.next_id, "docs": {k: asdict(v) for k, v in self.docs.items()}}).encode("utf-8")
        tmp = snap_path.with_suffix(".zst.tmp")
        tmp.write_bytes(zstd.ZstdCompressor(level=3).compress(payload))
        os.replace(tmp, snap_path)
        return snap_path.stat().st_size

    @classmethod
    def load_snapshot(cls, snap_path: Path) -> MemDb:
        import zstandard as zstd

        data = json.loads(zstd.ZstdDecompressor().decompress(snap_path.read_bytes()).decode("utf-8"))
        db = cls()
        db.next_id = int(data.get("next_id", 0))
        for k, v in data.get("docs", {}).items():
            db.docs[k] = DocRow(**v)
        return db

    @classmethod
    def load_from_md_dir(cls, md_root: Path) -> MemDb:
        root_abs = md_root.resolve()
        manifests = load_all_manifests(root_abs)
        db = cls()
        for dirpath, dirnames, filenames in os.walk(root_abs, onerror=lambda _e: None):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for fn in sorted(filenames):
                if fn.startswith(".") or fn == "manifest.tsv":
                    continue
                p = Path(dirpath) / fn
                low = fn.lower()
                if not (low.endswith((".md", ".csv", ".txt", ".md.zst", ".csv.zst", ".txt.zst"))):
                    continue
                try:
                    body = read_text_maybe_zst(p)
                except OSError:
                    continue
                rel = p.relative_to(root_abs).as_posix()
                meta = manifests.get(rel)
                db.next_id += 1
                if meta:
                    db.docs[rel] = _make_row(
                        db.next_id, rel, body,
                        raw_path=meta["raw_path"], raw_sha256=meta["raw_sha256"],
                        category=meta["category"], vendor=meta["vendor"], tool=meta["tool"],
                        version=meta["version"], is_latest=meta["is_latest"],
                        docling_version=meta["docling_version"], source_url=meta["source_url"],
                        source_version=meta["source_version"], title=meta["title"], headings=meta["headings"],
                    )
                else:
                    cat, ven, tl, ver = infer_meta_from_path(rel)
                    db.docs[rel] = _make_row(db.next_id, rel, body, category=cat, vendor=ven, tool=tl, version=ver)
        return db

    def upsert(
        self,
        path: str,
        body_md: str,
        *,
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
        existing = self.docs.get(path)
        if existing is not None:
            if existing.raw_sha256 == sha:
                return {"status": "already_ingested", "path": path, "version": version, "raw_sha256": sha}
            if not replace:
                raise ValueError(f"{version} already exists at {path} with a different hash; pass --replace to overwrite")
        if is_latest:
            for d in self.docs.values():
                if d.category == category and d.vendor == vendor and d.tool == tool and d.version != version:
                    d.is_latest = False
        doc_id = existing.id if existing else (self.next_id + 1)
        if not existing:
            self.next_id = doc_id
        self.docs[path] = _make_row(
            doc_id, path, body_md, raw_path=raw_path, raw_sha256=sha, category=category,
            vendor=vendor, tool=tool, version=version, is_latest=is_latest,
            docling_version=docling_version, source_url=source_url, source_version=source_version,
        )
        return {"status": "ingested", "path": path, "raw_path": raw_path, "version": version, "is_latest": is_latest, "raw_sha256": sha}

    def ls(self, subdir: str = "") -> list[str]:
        prefix = "" if subdir in ("", ".", "/") else subdir.strip("/") + "/"
        entries: set[str] = set()
        for d in self.docs.values():
            if d.path.startswith(prefix):
                rest = d.path[len(prefix):]
                entries.add(rest.split("/", 1)[0] + "/" if "/" in rest else rest)
        return sorted(entries)

    def stat(self, path: str) -> dict[str, Any]:
        norm = path.lstrip("/")
        d = self.docs.get(norm)
        if not d:
            return {"path": norm, "error": "not found"}
        ver_map: dict[str, bool] = {}
        for o in self.docs.values():
            if o.vendor == d.vendor and o.tool == d.tool:
                ver_map[o.version] = ver_map.get(o.version, False) or o.is_latest
        return {
            "path": d.path, "raw_path": d.raw_path, "raw_sha256": d.raw_sha256,
            "category": d.category, "vendor": d.vendor, "tool": d.tool,
            "version": d.version, "is_latest": d.is_latest,
            "versions": [{"version": v, "is_latest": lat} for v, lat in sorted(ver_map.items())],
            "priority": d.priority, "docling_version": d.docling_version,
            "source_url": d.source_url, "source_version": d.source_version,
            "lines": len(d.body_md.splitlines()), "bytes": len(d.body_md.encode("utf-8")), "title": d.title,
        }

    def grep(
        self,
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
        sub_prefix = "" if not subdir else subdir.strip("/") + "/"
        lower_vers = [v.lower() for v in (versions or []) if v]
        matches: list[dict[str, Any]] = []
        for d in sorted(self.docs.values(), key=lambda x: (-x.priority, x.path)):
            if sub_prefix and not d.path.startswith(sub_prefix):
                continue
            if vendor and d.vendor.lower() != vendor.lower():
                continue
            if tool and d.tool.lower() != tool.lower():
                continue
            if lower_vers:
                if d.version.lower() not in lower_vers:
                    continue
            elif not all_versions and not d.is_latest:
                continue
            lines = d.body_md.splitlines()
            hit_lines: list[str] = []
            matched = 0
            for idx, line in enumerate(lines):
                if rx.search(line):
                    matched += 1
                    if files_only or count_only:
                        continue
                    s = max(0, idx - context)
                    e = min(len(lines) - 1, idx + context)
                    fig_note = _find_nearby_figure(d.path, lines, idx)
                    for j in range(s, e + 1):
                        sep = ":" if j == idx else "-"
                        suffix = f" {fig_note}" if (j == idx and fig_note) else ""
                        hit_lines.append(f"{d.path}{sep}{j+1}{sep}{lines[j]}{suffix}")
            if matched > 0:
                if files_only:
                    hit_lines = [d.path]
                elif count_only:
                    hit_lines = [f"{d.path}:{matched}"]
                matches.append({
                    "path": d.path, "raw_sha256": d.raw_sha256, "vendor": d.vendor, "tool": d.tool,
                    "version": d.version, "is_latest": d.is_latest, "priority": d.priority,
                    "lines": hit_lines, "match_count": matched,
                })
        return matches

    def read(self, path: str, start: int = 1, end: int = 0) -> dict[str, Any]:
        norm = path.lstrip("/")
        d = self.docs.get(norm)
        if not d:
            return {"path": norm, "error": "not found"}
        all_lines = d.body_md.splitlines()
        s = max(1, start)
        e = len(all_lines) if end == 0 else min(len(all_lines), max(s, end))
        return {
            "path": norm, "raw_sha256": d.raw_sha256, "vendor": d.vendor, "tool": d.tool,
            "version": d.version, "is_latest": d.is_latest, "category": d.category,
            "start": s, "end": e, "total_lines": len(all_lines),
            "lines": [f"{i}: {all_lines[i-1]}" for i in range(s, e + 1)],
        }

    def find(self, query: str) -> list[dict[str, Any]]:
        ql = query.lower()
        rows = [
            d for d in self.docs.values()
            if ql in d.path.lower() or ql in d.title.lower() or ql in d.headings.lower()
        ]
        rows.sort(key=lambda x: (-x.priority, x.path))
        return [
            {
                "md_path": d.path, "raw_path": d.raw_path, "raw_sha256": d.raw_sha256,
                "category": d.category, "vendor": d.vendor, "tool": d.tool,
                "version": d.version, "is_latest": d.is_latest, "priority": d.priority,
                "title": d.title, "headings": d.headings,
            }
            for d in rows
        ]

    def sources(self) -> list[dict[str, Any]]:
        counts: dict[tuple[str, str, str, str], list[Any]] = {}
        for d in self.docs.values():
            k = (d.category, d.vendor, d.tool, d.version)
            if k not in counts:
                counts[k] = [False, 0]
            counts[k][0] = counts[k][0] or d.is_latest
            counts[k][1] += 1
        return [
            {"category": k[0], "vendor": k[1], "tool": k[2], "version": k[3], "is_latest": v[0], "docs": v[1]}
            for k, v in sorted(counts.items())
        ]

    def manifest_tsv(self) -> str:
        lines = [MANIFEST_HEADER]
        for d in sorted(self.docs.values(), key=lambda x: x.path):
            lines.append(
                f"{d.path}\t{d.raw_path}\t{d.raw_sha256}\t{d.category}\t{d.vendor}\t{d.tool}\t{d.version}\t"
                f"{'true' if d.is_latest else 'false'}\t{d.priority:.1f}\t{d.docling_version}\t{d.source_url}\t"
                f"{d.source_version}\t{d.title}\t{d.headings}"
            )
        return "\n".join(lines) + "\n"
