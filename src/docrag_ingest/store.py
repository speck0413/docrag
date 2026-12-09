"""Store writer: manifests and ingest bookkeeping. The Rust `docrag` client reads what this writes;
the format is specified in docs/STORE_FORMAT.md.

Layout:
  raw/{vendor}/{tool}/{version}-{sha12}/{name}                original bytes, read-only
  md/{category}/{vendor}/{tool}/{version}/{name}.md[.zst]     Markdown
  md/{category}/{vendor}/{tool}/{version}/manifest.tsv        one manifest per version folder
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat as stat_mod
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterator

MANIFEST_COLS = [
    "md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version", "is_latest", "priority",
    "docling_version", "source_url", "source_version", "title", "headings",
]
MANIFEST_HEADER = "\t".join(MANIFEST_COLS)
CATEGORIES = ("docs", "src", "internal", "feedback")
TEXT_EXTS = ("md", "txt", "csv")
INGEST_EXTS = ("pdf", "html", "htm", "docx", "pptx", "xlsx", "csv", "md", "txt")
EXIT_EXISTS = 3

HEADING_RX = re.compile(r"^#{1,6}\s+(.+)$")


class ExistsError(Exception):
    """Same version already exists with a different hash."""


@dataclass
class Meta:
    md_path: str
    raw_path: str = ""
    raw_sha256: str = ""
    category: str = "docs"
    vendor: str = "general"
    tool: str = "general"
    version: str = "v1.0"
    is_latest: bool = True
    priority: float = 1.0
    docling_version: str = ""
    source_url: str = ""
    source_version: str = ""
    title: str = ""
    headings: str = ""


# ---------- small shared helpers ----------

def norm_ver(ver: str) -> str:
    t = ver.strip()
    return t if t[:1] in ("v", "V") else f"v{t}"




def priority_of(category: str) -> float:
    return {"feedback": 3.0, "internal": 2.0}.get(category, 1.0)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def split_lines(text: str) -> list[str]:
    """Split exactly like Rust's `str::lines` (only \\n, one trailing \\r dropped, no final empty line)."""
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def read_text_maybe_zst(path: Path) -> str:
    data = path.read_bytes()
    if path.suffix.lower() == ".zst":
        import io

        import zstandard as zstd

        data = zstd.ZstdDecompressor().stream_reader(io.BytesIO(data)).read()
    return data.decode("utf-8", errors="replace")


def is_hidden(name: str) -> bool:
    return name.startswith(".")


def ext_lower(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[1].lower() if "." in base[1:] else ""






def walk(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Depth-first in name order, skipping dot entries and unreadable folders."""
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _e: None):
        dirnames[:] = sorted(d for d in dirnames if not is_hidden(d))
        yield Path(dirpath), dirnames, sorted(f for f in filenames if not is_hidden(f))


# ---------- manifests ----------

def parse_manifest(text: str) -> list[Meta]:
    lines = text.splitlines()
    if not lines:
        return []
    cols = lines[0].split("\t")
    idx = {c: i for i, c in enumerate(cols)}
    out: list[Meta] = []
    for line in lines[1:]:
        if not line.strip():
            continue
        parts = line.split("\t")

        def get(name: str, default: str = "") -> str:
            i = idx.get(name)
            return parts[i] if i is not None and i < len(parts) else default

        md_path = get("md_path")
        if not md_path:
            continue
        try:
            prio = float(get("priority", "1.0"))
        except ValueError:
            prio = 1.0
        out.append(Meta(
            md_path=md_path, raw_path=get("raw_path"), raw_sha256=get("raw_sha256"),
            category=get("category", "docs"), vendor=get("vendor", "general"), tool=get("tool", "general"),
            version=get("version", "v1.0"), is_latest=get("is_latest", "true").lower() not in ("false", "0", "no"),
            priority=prio, docling_version=get("docling_version"), source_url=get("source_url"),
            source_version=get("source_version"), title=get("title"), headings=get("headings"),
        ))
    return out


def _clean(s: str) -> str:
    return s.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def manifest_text(rows: dict[str, Meta]) -> str:
    out = [MANIFEST_HEADER]
    for k in sorted(rows):
        m = rows[k]
        out.append("\t".join([
            m.md_path, m.raw_path, m.raw_sha256, m.category, m.vendor, m.tool, m.version,
            "true" if m.is_latest else "false", f"{m.priority:.1f}", _clean(m.docling_version),
            _clean(m.source_url), _clean(m.source_version), _clean(m.title), _clean(m.headings),
        ]))
    return "\n".join(out) + "\n"


def read_manifest(path: Path) -> dict[str, Meta]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    return {m.md_path: m for m in parse_manifest(text)}


def write_manifest(folder: Path, rows: dict[str, Meta]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".manifest.tsv.tmp.{os.getpid()}.{time.monotonic_ns()}"
    tmp.write_bytes(manifest_text(rows).encode("utf-8"))
    os.replace(tmp, folder / "manifest.tsv")


def load_all_manifests(md_root: Path) -> dict[str, Meta]:
    """Every readable manifest.tsv under md_root (any depth), keyed by md_path."""
    out: dict[str, Meta] = {}
    try:
        root_abs = md_root.resolve(strict=True)
    except OSError:
        return out
    for d, _dirs, files in walk(root_abs):
        if "manifest.tsv" in files:
            out.update(read_manifest(d / "manifest.tsv"))
    return out




def doc_key(m: Meta) -> str:
    """Identity of a document across versions: category, vendor, tool and the path below the version folder."""
    parts = m.md_path.split("/")
    rest = "/".join(parts[parts.index(m.version) + 1:]) if m.version in parts else parts[-1]
    return f"{m.category}\t{m.vendor}\t{m.tool}\t{rest}"


# ---------- ingest bookkeeping (Docling conversion lives in ingest.py) ----------

@dataclass
class IngestOpts:
    category: str
    vendor: str
    tool: str
    version: str
    is_latest: bool = True
    replace: bool = False
    compress: bool = True


def clean_rel_name(name: str) -> str:
    """Reject names that could leave their folder. Returns the cleaned relative name."""
    n = name.replace("\\", "/")
    parts = n.split("/")
    if not parts or any(p in ("", ".", "..") or p.startswith(".") or "\0" in p for p in parts):
        raise ValueError(f"invalid file name: {name}")
    return "/".join(parts)


def headings_and_title(text: str, rel_name: str) -> tuple[str, str]:
    heads: list[str] = []
    for line in split_lines(text):
        mt = HEADING_RX.match(line.strip())
        if mt and mt.group(1).strip():
            heads.append(mt.group(1).strip())
            if len(heads) == 10:
                break
    base = rel_name.rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base[1:] else base
    return (heads[0] if heads else stem)[:120], " | ".join(heads)


def md_name_for(rel_name: str, compress: bool) -> str:
    z = ".zst" if compress else ""
    if ext_lower(rel_name) in TEXT_EXTS:
        return f"{rel_name}{z}"
    i = rel_name.rfind(".")
    stem = rel_name[:i] if i != -1 and "/" not in rel_name[i:] else rel_name
    return f"{stem}.md{z}"


def assets_stem(md_name: str) -> str:
    """`sub/x.md.zst` -> `x`: figures of a converted document live in `<stem>_assets/` next to it."""
    base = md_name.rsplit("/", 1)[-1]
    base = base[:-4] if base.endswith(".zst") else base
    return base[:-3] if base.endswith(".md") else base


class Lock:
    """Cross-process lock: a directory that only one process can create. Waits up to `wait_s` seconds."""

    def __init__(self, path: Path, wait_s: float = 600) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        deadline = time.monotonic() + wait_s
        while True:
            try:
                self.path.mkdir()
                return
            except FileExistsError:
                if time.monotonic() > deadline:
                    raise ValueError(f"locked by another process ({self.path}); remove it if nothing is running") from None
                time.sleep(0.2)

    def __enter__(self) -> "Lock":
        return self

    def __exit__(self, *_a: Any) -> None:
        try:
            self.path.rmdir()
        except OSError:
            pass


def ask_replace(ver: str, rel_name: str) -> bool:
    if not sys.stdin.isatty():
        return False
    ans = input(f"{ver} of {rel_name} already exists — replace it? [y/N]: ")
    return ans.strip().lower() in ("y", "yes")


def exists_message(ver: str, rel_name: str) -> str:
    return f"{ver} of {rel_name} already exists with a different hash; pass --replace to replace it"


def check_opts(o: IngestOpts) -> None:
    if o.category not in CATEGORIES:
        raise ValueError(f"unknown category: {o.category}")
    for what, v in (("vendor", o.vendor), ("tool", o.tool), ("version", o.version)):
        try:
            clean_rel_name(v)
        except ValueError:
            raise ValueError(f"invalid {what}: {v}") from None


def ingest_file(md_root: Path, raw_root: Path, rel_name: str, data: bytes, o: IngestOpts, convert: Any = None,
                source_url: str = "", source_version: str = "") -> dict[str, Any]:
    """Ingest one file. `convert(stage_dir, md_name) -> (markdown, docling_version)` handles non-text formats
    and may write a `<stem>_assets/` folder of figures into stage_dir."""
    rel_name = clean_rel_name(rel_name)
    ext = ext_lower(rel_name)
    if ext not in INGEST_EXTS:
        raise ValueError(f"unsupported file type: {rel_name} (supported: {', '.join(INGEST_EXTS)})")
    if ext not in TEXT_EXTS and convert is None:
        raise ValueError(f"no converter given for .{ext}")
    check_opts(o)
    ver = norm_ver(o.version)
    sha = sha256_hex(data)
    folder = md_root / o.category / o.vendor / o.tool / ver
    md_name = md_name_for(rel_name, o.compress)
    md_rel = f"{o.category}/{o.vendor}/{o.tool}/{ver}/{md_name}"
    already = {"status": "already_ingested", "path": md_rel, "version": ver, "raw_sha256": sha}

    def current() -> tuple[dict[str, Meta], Meta | None]:
        rows = read_manifest(folder / "manifest.tsv")
        return rows, rows.get(md_rel)

    # Decide before the (slow) conversion; check again under the lock in case another ingest got there first.
    rows, ex = current()
    if ex and ex.raw_sha256 == sha and (md_root / md_rel).is_file():
        return {**already, "raw_path": ex.raw_path}
    agreed = o.replace
    if ex and not agreed:
        agreed = ask_replace(ver, rel_name)
        if not agreed:
            raise ExistsError(exists_message(ver, rel_name))

    # Convert into a private staging folder (dot-named, so readers skip it), outside the store lock.
    folder.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".ingest-stage.", dir=folder))
    try:
        docling_version = ""
        if ext in TEXT_EXTS:
            text = data.decode("utf-8", errors="replace")
        else:
            text, docling_version = convert(stage, md_name)
        body = text.encode("utf-8")
        if o.compress:
            import zstandard as zstd

            body = zstd.ZstdCompressor(level=3, write_content_size=True).compress(body)
        (stage / ".doc").write_bytes(body)

        with Lock(md_root / ".ingest.lock"):
            rows, ex = current()
            if ex and ex.raw_sha256 == sha and (md_root / md_rel).is_file():
                return {**already, "raw_path": ex.raw_path}
            if ex and not agreed:
                raise ExistsError(exists_message(ver, rel_name))
            old_raw = ex.raw_path if ex else None

            # 1. Original, byte for byte, read-only.
            raw_rel_dir = f"{o.vendor}/{o.tool}/{ver}-{sha[:12]}"
            raw_dest = raw_root / raw_rel_dir / rel_name
            if not raw_dest.is_file():
                raw_dest.parent.mkdir(parents=True, exist_ok=True)
                raw_dest.write_bytes(data)
                os.chmod(raw_dest, stat_mod.S_IMODE(os.stat(raw_dest).st_mode) & ~0o222)
            raw_rel = f"raw/{raw_rel_dir}/{rel_name}"

            # 2. Markdown and figures swapped in.
            md_dest = md_root / md_rel
            md_dest.parent.mkdir(parents=True, exist_ok=True)
            if ext not in TEXT_EXTS:
                stem = assets_stem(md_name)
                assets_dest = md_dest.parent / f"{stem}_assets"
                shutil.rmtree(assets_dest, ignore_errors=True)
                if (stage / f"{stem}_assets").is_dir():
                    os.replace(stage / f"{stem}_assets", assets_dest)
            os.replace(stage / ".doc", md_dest)

            # 3. Manifest row, then supersede older versions of the same document.
            title, headings = headings_and_title(text, rel_name)
            row = Meta(md_path=md_rel, raw_path=raw_rel, raw_sha256=sha, category=o.category, vendor=o.vendor,
                       tool=o.tool, version=ver, is_latest=o.is_latest, priority=priority_of(o.category),
                       docling_version=docling_version, source_url=source_url, source_version=source_version,
                       title=title, headings=headings)
            rows[md_rel] = row
            write_manifest(folder, rows)
            if o.is_latest:
                supersede_others(md_root, o.category, o.vendor, o.tool, ver, doc_key(row))

            # 4. Archive the replaced original (never searched).
            if old_raw and old_raw != raw_rel:
                archive_raw(raw_root, old_raw)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return {"status": "ingested", "path": md_rel, "raw_path": raw_rel, "version": ver,
            "is_latest": o.is_latest, "raw_sha256": sha}


def supersede_others(md_root: Path, category: str, vendor: str, tool: str, ver: str, key: str) -> None:
    tool_dir = md_root / category / vendor / tool
    try:
        entries = list(tool_dir.iterdir())
    except OSError:
        return
    for d in entries:
        if d.name == ver or is_hidden(d.name) or not d.is_dir():
            continue
        rows = read_manifest(d / "manifest.tsv")
        changed = False
        for k, m in rows.items():
            if m.is_latest and doc_key(m) == key:
                rows[k] = replace(m, is_latest=False)
                changed = True
        if changed:
            write_manifest(d, rows)


def archive_raw(raw_root: Path, old_raw_rel: str) -> None:
    stripped = old_raw_rel[4:] if old_raw_rel.startswith("raw/") else old_raw_rel
    old_file = raw_root / stripped
    if not old_file.is_file():
        return
    dest = raw_root.parent / "archive" / stripped
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(old_file, dest)
    except OSError:
        return
    d = old_file.parent
    while d != raw_root:
        try:
            d.rmdir()
        except OSError:
            break
        d = d.parent
