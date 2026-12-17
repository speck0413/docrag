"""Store writer: manifests and ingest bookkeeping. The Rust `docrag` client reads what this writes;
the format is specified in docs/STORE_FORMAT.md.

Layout:
  raw/{category}/{vendor}/{tool}/{version}-{sha12}/{name}                original bytes, read-only
  md/{category}/{vendor}/{tool}/{version}/{name}.md[.zst]     Markdown
  md/{category}/{vendor}/{tool}/{version}/manifest.tsv        one manifest per version folder
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import socket
import stat
import sys
import time
from contextvars import ContextVar
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import quote

MANIFEST_COLS = [
    "md_path", "raw_path", "raw_sha256", "category", "vendor", "tool", "version", "is_latest", "priority",
    "docling_version", "source_url", "source_version", "title", "headings", "md_sha256",
]
MANIFEST_HEADER = "\t".join(MANIFEST_COLS)
CATEGORIES = ("docs", "src", "internal", "feedback")
IMAGE_EXTS = ("png", "jpg", "jpeg", "webp", "bmp", "gif")
TEXT_EXTS = ("md", "txt", "csv")
INGEST_EXTS = ("pdf", "html", "htm", "docx", "pptx", "xlsx", "csv", "md", "txt")
ARCHIVE_SUFFIXES = (".zip", ".tar.gz", ".tgz", ".tar.zst", ".tzst")
EXIT_EXISTS = 3

HEADING_RX = re.compile(r"^#{1,6}\s+(.+)$")


class ExistsError(Exception):
    """Same version already exists with a different source name or content."""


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
    md_sha256: str = ""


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


def read_text_maybe_zst(path: Path, row: Meta | None = None) -> str:
    data = path.read_bytes()
    if path.suffix.lower() == ".zst":
        import zstandard as zstd

        decoder = zstd.ZstdDecompressor().decompressobj()
        try:
            data = decoder.decompress(data)
            if not decoder.eof or decoder.unused_data:
                raise ValueError(f"Incomplete or extra zstd frame in {path}. Re-ingest the original with --replace.")
        except zstd.ZstdError as exc:
            raise ValueError(f"Cannot read {path}. Re-ingest the original with --replace.") from exc
    if row:
        digest = sha256_hex(data)
        if not checksum_matches(path, row, digest):
            raise ValueError(f"Markdown checksum mismatch at {path}. Re-ingest the original with --replace.")
    return data.decode("utf-8", errors="replace")


def is_hidden(name: str) -> bool:
    return name.startswith(".")


def ext_lower(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[1].lower() if "." in base[1:] else ""


def walk(root: Path, *, onerror=None) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Depth-first in name order, skipping dot entries and reporting unreadable folders to onerror."""
    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        dirnames[:] = sorted(d for d in dirnames if not is_hidden(d))
        files = []
        for name in sorted(f for f in filenames if not is_hidden(f)):
            # os.walk lists a folder as a file when it can't read the entry's type: never skip one silently.
            try:
                folder = stat.S_ISDIR(os.lstat(os.path.join(dirpath, name)).st_mode)
            except FileNotFoundError:
                folder = False  # removed since the listing; callers look at each file again
            except OSError as exc:
                folder, error = True, exc
            else:
                error = OSError(errno.EIO, "Could not read the type of this folder", os.path.join(dirpath, name))
            if not folder:
                files.append(name)
            elif onerror is None:
                raise error
            else:
                onerror(error)
        yield Path(dirpath), dirnames, files


# ---------- manifests ----------

def parse_manifest(text: str) -> list[Meta]:
    lines = split_lines(text)
    if not lines:
        return []
    cols = lines[0].split("\t")
    idx = {c: i for i, c in enumerate(cols)}
    out: list[Meta] = []
    if cols in (MANIFEST_COLS, MANIFEST_COLS[:-1]) and any(line.count("\t") != len(cols) - 1 for line in lines[1:]):
        # v0.3.0 did not escape tabs or line breaks in either path.
        records = re.finditer(r"(?s)(.*?)\t(raw/.*?)\t([0-9a-f]{64}\t[^\n]*)\n", text.partition("\n")[2])
        parts_iter = ([m[1], m[2], *m[3].split("\t")] for m in records)
    else:
        parts_iter = (line.split("\t") for line in lines[1:] if line.strip())
    for parts in parts_iter:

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
            source_version=get("source_version"), title=get("title"), headings=get("headings"), md_sha256=get("md_sha256"),
        ))
    return out


def _clean(s: str) -> str:
    return s.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def manifest_lines(rows: dict[str, Meta], legacy: bool = False) -> Iterator[str]:
    yield MANIFEST_HEADER.rsplit("\t", 1)[0] if legacy else MANIFEST_HEADER
    for k in sorted(rows):
        m = rows[k]
        yield "\t".join([
            m.md_path, m.raw_path, m.raw_sha256, m.category, m.vendor, m.tool, m.version,
            "true" if m.is_latest else "false", f"{m.priority:.1f}", _clean(m.docling_version),
            _clean(m.source_url), _clean(m.source_version), _clean(m.title), _clean(m.headings),
            *([] if legacy else [m.md_sha256]),
        ])


def manifest_text(rows: dict[str, Meta], *, legacy: bool = False) -> str:
    return "\n".join(manifest_lines(rows, legacy)) + "\n"


def read_manifest(path: Path, *, confirm: bool = False) -> dict[str, Meta]:
    """With `confirm` (recovery), a missing manifest is accepted only when a listing agrees."""
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError as exc:
        if confirm:
            _confirmed_missing(path, exc)
        return {}
    parsed = parse_manifest(text)
    rows = {m.md_path: m for m in parsed}
    if len(rows) != len(parsed) or manifest_text(rows, legacy=not text.startswith(MANIFEST_HEADER)) != text:
        raise ValueError(f"Invalid manifest {path}. Restore it from backup before writing.")
    for m in parsed:
        prefix = f"{m.category}/{m.vendor}/{m.tool}/{m.version}"
        raw = f"{m.vendor}/{m.tool}/{m.version}-{m.raw_sha256[:12]}/"
        if ("/" in clean_rel_name(m.category) or path.parent.parts[-len(prefix.split("/")):] != tuple(prefix.split("/"))
                or not clean_rel_name(m.md_path, manifested=True).startswith(prefix + "/")
                or not re.fullmatch("[0-9a-f]{64}", m.raw_sha256)
                or not clean_rel_name(m.raw_path, manifested=True).startswith(("raw/" + raw, f"raw/{m.category}/" + raw))
                or (m.md_sha256 and not re.fullmatch("[0-9a-f]{64}", m.md_sha256))
                or m.priority != priority_of(m.category)):
            raise ValueError(f"Invalid row in {path}. Restore the manifest before writing.")
    return rows


def _check_write(path: Path) -> Path:
    """Check an atomic write and return a same-directory temporary path."""
    tmp = path.parent / (".stage-" + secrets.token_hex(16))
    check_names(path.parent, path.name)
    check_names(tmp.parent, tmp.name)
    return tmp


def prepare_write(path: Path, data: bytes | Path | Iterable[bytes], digest: str = "") -> Path:
    tmp = _check_write(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("xb") as f:
        try:
            mode = tmp.stat().st_mode & 0o444
            if digest and os.name != "nt":
                # Keep staging private even when repairing a more restrictive original.
                tmp.chmod(0o600)
            if isinstance(data, Path):
                with data.open("rb") as source:
                    shutil.copyfileobj(source, f, 1024 * 1024)
            elif isinstance(data, bytes):
                f.write(data)
            else:
                f.writelines(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink()
            raise
    try:
        if digest:
            if file_hash(tmp) != digest:
                raise OSError(f"Original verification failed for {path}. Check the disk and retry.")
            if isinstance(data, Path):
                mode &= data.stat().st_mode
            tmp.chmod(mode)
        return tmp
    except BaseException:
        discard_write(tmp)
        raise


def discard_write(tmp: Path) -> None:
    if tmp.exists():
        tmp.chmod(0o600)
        tmp.unlink()


@contextmanager
def staged_write(path: Path, data: bytes | Path | Iterable[bytes], digest: str = "") -> Iterator[Path]:
    tmp = prepare_write(path, data, digest)
    try:
        yield tmp
    finally:
        discard_write(tmp)


def publish_original(tmp: Path, path: Path) -> None:
    if path.exists():
        tmp.chmod(tmp.stat().st_mode & path.stat().st_mode & 0o444)
        if os.name == "nt":
            path.chmod(0o600)
    os.replace(tmp, path)


def atomic_write(path: Path, data: bytes | Path | Iterable[bytes], digest: str = "") -> None:
    with staged_write(path, data, digest) as tmp:
        if digest:
            publish_original(tmp, path)
        else:
            os.replace(tmp, path)


def file_hash(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_manifest(folder: Path, rows: dict[str, Meta]) -> None:
    atomic_write(folder / "manifest.tsv", ((line + "\n").encode() for line in manifest_lines(rows)))


def load_all_manifests(md_root: Path, *, depth: int = 4,
                       cached: dict[Path, dict[str, Meta]] | None = None) -> dict[str, Meta]:
    """Read version manifests from a store root or one tool's history."""
    out: dict[str, Meta] = {}
    try:
        root_abs = real(md_root, strict=True)
    except FileNotFoundError as exc:
        _confirmed_missing(md_root, exc)  # a misreported root must not hide every manifest
        return out
    # Every answer is confirmed: the ownership scan and the retirement of originals trust this to be complete.
    folders = [root_abs]
    for _ in range(depth):
        folders = [sub for folder in folders for sub in _real_subfolders(folder)]
    for d in folders:
        out.update(cached[d] if cached and d in cached else read_manifest(d / "manifest.tsv", confirm=True))
    return out


def _real_subfolders(folder: Path) -> list[Path]:
    """Visible subfolders in name order, not following links (as os.walk). A listed entry that then looks
    missing is an error, never a skipped folder."""
    out = []
    for name in sorted(os.listdir(folder)):
        if is_hidden(name):
            continue
        try:
            mode = os.lstat(folder / name).st_mode
        except FileNotFoundError as exc:
            raise OSError(errno.EIO, f"{folder / name} was listed but then reported missing. Check that the "
                                     "store's storage is reachable, then retry the command") from exc
        if stat.S_ISDIR(mode):
            out.append(folder / name)
    return out


def doc_key(m: Meta) -> str:
    """Identity of a document across versions: category, vendor, tool and the path below the version folder."""
    parts = m.md_path.split("/")
    rest = "/".join(parts[4:] or parts).removesuffix(".zst")
    return f"{m.category}\t{m.vendor}\t{m.tool}\t{rest.casefold()}"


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
    markdown_name: str = ""
    reconvert: bool = False
    image_digest: str = ""
    missing_images: bool = False
    graph_identity: tuple[str, str] | None = None
    batch: PublicationBatch | None = None


def check_utf8(name: str) -> None:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"The name {ascii(name)} is not valid UTF-8. Rename it and retry.") from None


def clean_rel_name(name: str, *, manifested: bool = False) -> str:
    """Reject names that could leave their folder. Returns the cleaned relative name."""
    check_utf8(name)
    n = name.replace("\\", "/")
    parts = n.split("/")
    if manifested:
        if any(not p or p.startswith(".") or "\0" in p for p in parts):
            raise ValueError(f"Invalid manifest path {name}. Restore the manifest.")
        return n
    if any(not p or p != p.strip() or p.startswith(".") or p.endswith(".")
           or re.search(r'[\x00-\x1f\x7f-\x9f\u2028\u2029<>:"|?*]', p)
           or re.fullmatch(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])",
                           p.split(".")[0].rstrip().upper()) for p in parts):
        raise ValueError(f"invalid file name: {name}. Use a portable relative path.")
    return "/".join(parts)


def stage_markdown(dest: Path, data: bytes | Path, rel_name: str, compress: bool) -> tuple[str, str, bool, str]:
    """Transcode text incrementally, retaining only the first ten headings."""
    import zstandard as zstd

    digest = hashlib.sha256()

    def emit(part: str) -> None:
        encoded = part.encode()
        digest.update(encoded)
        writer.write(encoded)

    heads: list[str] = []
    replaced = False

    def read_line(size: int = -1) -> str:
        nonlocal replaced
        part = source.readline(size)
        if re.search(r"[\udc80-\udcff]", part):
            replaced = True
            return part.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        return part

    raw = data.open("rb") if isinstance(data, Path) else io.BytesIO(data)
    with io.TextIOWrapper(raw, encoding="utf-8", errors="surrogateescape", newline="\n") as source, dest.open("wb") as output:
        with (zstd.ZstdCompressor(level=3, write_checksum=True).stream_writer(output) if compress else nullcontext(output)) as writer:
            start = True
            while part := read_line(65536):
                emit(part)
                if start and len(heads) < 10 and part.lstrip().startswith("#"):
                    # Only headings need to be retained in the manifest.
                    line = part
                    if not part.endswith("\n"):
                        line += read_line()
                        emit(line[len(part):])
                    if (mt := HEADING_RX.match(line.strip())) and mt.group(1).strip():
                        heads.append(mt.group(1).strip())
                    start = True
                else:
                    start = part.endswith("\n")
    stem = Path(rel_name).stem
    return (heads[0] if heads else stem)[:120], " | ".join(heads), replaced, digest.hexdigest()


def md_name_for(rel_name: str, compress: bool) -> str:
    z = ".zst" if compress else ""
    if ext_lower(rel_name) in TEXT_EXTS:
        return f"{rel_name}{z}"
    i = rel_name.rfind(".")
    stem = rel_name[:i] if i != -1 and "/" not in rel_name[i:] else rel_name
    return f"{stem}.md{z}"


def version_folders(tool: Path) -> list[Path]:
    """The version folders of a tool. Every answer is confirmed (a share can misreport one lookup): a missing
    tool folder must be confirmed by a listing, and a listed entry that then looks missing is an error."""
    try:
        names = os.listdir(tool)
    except FileNotFoundError as exc:
        _confirmed_missing(tool, exc)
        return []
    except NotADirectoryError:
        return []
    folders = []
    for name in names:
        if is_hidden(name):
            continue
        try:
            mode = os.stat(tool / name).st_mode
        except FileNotFoundError as exc:
            try:
                if stat.S_ISLNK(os.lstat(tool / name).st_mode):
                    continue  # a dangling symlink is no version folder (as before)
            except FileNotFoundError:
                pass
            raise OSError(errno.EIO, f"{tool / name} was listed but then reported missing. Check that the store's "
                                     "storage is reachable, then retry the command") from exc
        if stat.S_ISDIR(mode):
            folders.append(tool / name)
    return folders


def tool_manifests(tool: Path) -> dict[Path, dict[str, Meta]]:
    """Read every version under the publication lock, rejecting redirected manifests; a missing manifest is
    accepted only when confirmed, since a batch writes its rows over this snapshot."""
    return {folder: read_manifest(contained(tool, folder.name + "/manifest.tsv"), confirm=True)
            for folder in version_folders(tool)}


def _maybe_present(path: Path) -> bool:
    """After a "not found": whether the file may exist anyway (its folder lists it, or can't be listed)."""
    try:
        return path.name in os.listdir(path.parent)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _lookup(path: Path) -> os.stat_result | None:
    """stat that never trusts a lone "not found" (a share can misreport one lookup): None only when a listing of
    the parent agrees, or for a dangling link (absent to Path.exists too); a listed name that looks missing is
    an error."""
    try:
        return os.stat(path)
    except FileNotFoundError as exc:
        try:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                return None
        except FileNotFoundError:
            pass
        _confirmed_missing(path, exc)
        return None
    except NotADirectoryError:
        return None


def _exists(path: Path) -> bool:
    return _lookup(path) is not None


def _is_dir(path: Path) -> bool:
    found = _lookup(path)
    return found is not None and stat.S_ISDIR(found.st_mode)


def _is_file(path: Path) -> bool:
    found = _lookup(path)
    return found is not None and stat.S_ISREG(found.st_mode)


def _journal_absent(pending: Path) -> bool:
    """Whether the journal is confirmed gone; any doubt keeps the stages it may need."""
    try:
        return not pending.exists() and pending.name not in os.listdir(pending.parent)
    except OSError:
        return False


def tool_rows(tool: Path) -> list[Meta]:
    return [m for rows in tool_manifests(tool).values() for m in rows.values()]


def version_folder(tool: Path, version: str) -> Path:
    """Resolve the spelling under the writer lock before reserving the folder."""
    ver = norm_ver(version)
    # Confirmed lookups: a misreported alias would otherwise publish `va/` beside `vA/`.
    aliases = [d.name for d in version_folders(tool) if d.name.lower() == ver.lower()]
    if len(aliases) > 1:
        raise ValueError("Duplicate version folders differ only by case. Reconcile them before writing.")
    folder = contained(tool, aliases[0] if aliases else ver)
    return folder


def history(md: Path, raw: Path, category: str, vendor: str, tool: str) -> list[Meta]:
    """Read the tool's published names and versions after any interrupted transaction."""
    check_opts(IngestOpts(category, vendor, tool, "1"))
    md, raw = real(md), real(raw)
    with Lock(md / ".ingest.lock"):
        if not _journal_absent(md / ".pending.json"):  # a misreported journal must not hide an unfinished publication
            check_format(md)
            recover(md, raw)
        root = contained(md, f"{category}/{vendor}/{tool}")
        return tool_rows(root)


def source_name(m: Meta) -> str:
    prefix = f"raw/{m.category}/{m.vendor}/{m.tool}/{m.version}-{m.raw_sha256[:12]}/"
    return m.raw_path.removeprefix(prefix) if m.raw_path.startswith(prefix) else m.raw_path.split("/", 4)[-1]


def _check_nesting(names: Iterable[str]) -> None:
    """Before anything is staged: no document may sit where another one of its version, new or stored, needs a
    folder (`a.md` stored as `a.md.zst` beside `a.md.zst/b.md`), or the write would fail part way, leaving a
    folder to block a corrected retry."""
    names = list(names)
    stored = {}
    for name in names:
        for path in (name, name + ".zst"):
            stored.setdefault(path.casefold(), name)
    for name in names:
        parts = name.split("/")
        for i in range(1, len(parts)):
            other = stored.get("/".join(parts[:i]).casefold())
            if other is not None:
                raise ValueError(f"{other} and {name} would need the same path as a document and as a folder. "
                                 "Rename one of them and retry.")


def markdown_names(names: Iterable[str], rows: Iterable[Meta], *, version: str = "",
                   replace_single: bool = False) -> dict[str, str]:
    """Assign uncompressed names once per batch, respecting earlier versions."""
    names = set(names)
    folded = {name.casefold() for name in names}
    if len(folded) != len(names):
        raise ValueError("Source names differ only by case. Rename one and retry.")
    previous = {}
    owners = {}
    stored_paths = {}
    target = norm_ver(version).lower() if version else ""
    existing = {}
    for m in rows:
        rel = source_name(m)
        path = m.md_path.split("/", 4)[-1].removesuffix(".zst")
        if m.version.lower() == target:
            if rel.casefold() in folded and rel not in names:
                raise ValueError("The source path differs only by case. Use its stored spelling.")
            existing.setdefault(rel, path)
            stored_paths[path.casefold()] = path
        if m.is_latest or path.casefold() not in owners:
            owners[path.casefold()] = (rel.casefold(), path)
        if m.is_latest or rel.casefold() not in previous:
            previous[rel.casefold()] = path.casefold()
    groups = {}
    for rel in names:
        groups.setdefault(md_name_for(rel, False).casefold(), set()).add(rel)
    result = {}
    for base, group in groups.items():
        for rel in group:
            if rel in existing:
                result[rel] = existing[rel]
                continue
            old = previous.get(rel.casefold())
            if old and owners[old][0] == rel.casefold():
                path = owners[old][1]
            elif ((len(group) > 1 and ext_lower(rel) not in TEXT_EXTS)
                  or (base in owners and not (replace_single and len(names) == 1))):
                path = rel + ".md"
                owner = owners.get(path.casefold())
                if owner and owner[0] != rel.casefold():
                    raise ValueError(f"Markdown name collision at {path}. Rename {rel} and retry.")
                if owner:
                    path = owner[1]
            elif base in owners:
                path = owners[base][1]
            else:
                path = md_name_for(rel, False)
            result[rel] = path
    if len(set(result.values())) != len(result):
        raise ValueError("Several originals need the same Markdown name. Rename one and retry.")
    if (len({path.casefold() for path in result.values()}) != len(result)
            or any(stored_paths.get(path.casefold(), path) != path for path in result.values())):
        raise ValueError("Markdown paths differ only by case. Rename one and retry.")
    # `x.MD` and `x.MD.md` both keep figures in `x.MD_assets/`: refuse before anything is installed.
    figures = {}
    for path in [*stored_paths.values(), *result.values()]:
        folder = (path.rsplit("/", 1)[0] + "/" if "/" in path else "") + assets_stem(path) + "_assets"
        other = figures.setdefault(folder.casefold(), path)
        if other.casefold() != path.casefold():
            raise ValueError(f"{other} and {path} would share the figure folder {folder}. Rename one of them "
                             "and retry.")
    _check_nesting([*{p.casefold(): p for p in [*stored_paths.values(), *result.values()]}.values()])
    return result


def assets_stem(md_name: str) -> str:
    """`sub/x.md.zst` -> `x`: figures of a converted document live in `<stem>_assets/` next to it."""
    base = md_name.rsplit("/", 1)[-1]
    base = base[:-4] if base.endswith(".zst") else base
    return base[:-3] if base.endswith(".md") else base


class _PathLimit(ValueError):
    pass


@cache
def _windows_path_limit() -> int:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            if winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1:
                return 32767
    except OSError:
        pass
    return 260


def check_names(root: Path, rel: str) -> None:
    """Check components before pathlib probes them (stat errors vary by Python version)."""
    root = root.absolute()
    parent = root
    if os.name == "nt":
        limit, path_limit = 255, _windows_path_limit()
    else:
        while not parent.exists():
            parent = parent.parent
        limit = os.pathconf(parent, "PC_NAME_MAX")
        path_limit = os.pathconf(parent, "PC_PATH_MAX")
        if parent != root:
            parent = None

    def size(value):
        return len(value.encode("utf-16-le")) // 2 if os.name == "nt" else len(os.fsencode(value))

    length = size(str(root).rstrip(os.sep))
    for name in rel.split("/"):
        length += 1 + size(name)
        if 0 < path_limit <= length:  # PATH_MAX includes the terminating NUL.
            raise _PathLimit(f"Destination path exceeds the filesystem limit of {path_limit}. "
                             "Shorten the source path or move the store closer to the filesystem root and retry.")
        if 0 < limit < size(name):
            raise _PathLimit(f"Destination name exceeds the filesystem limit of {limit}. "
                             "Shorten the source name or version and retry.")
        # Descendants of a new directory inherit its filesystem. Existing
        # subdirectories may be mount points with a different component limit.
        if os.name != "nt" and parent is not None:
            parent /= name
            if parent.is_dir():
                limit = os.pathconf(parent, "PC_NAME_MAX")
                path_limit = os.pathconf(parent, "PC_PATH_MAX")
            else:
                parent = None


_VERBATIM = "\\\\?\\"


def real(path: Path, strict: bool = False) -> Path:
    """Path.resolve() as the Rust writer's wfs::resolve does it: absolute, links followed part by part with lstat,
    the rest kept. Never asks Windows for a final path (ntpath.realpath does): for a folder another writer is
    creating that answer can keep a \\\\?\\ prefix, and for one being removed it can be C:\\$Extend\\$Deleted\\...,
    so the same store would read as two."""
    out = _follow(path if path.is_absolute() else Path.cwd() / path, 0)
    if strict:
        os.stat(out)  # FileNotFoundError when it does not exist, as resolve(strict=True)
    return out


def _follow(path: Path, depth: int) -> Path:
    out = Path(path.anchor)
    for name in path.parts[1:]:
        if name == "..":
            out = out.parent
            continue
        step = out / name
        if not _is_link(step):
            out = step
            continue
        if depth >= 40:
            raise ValueError(f"Too many levels of links at {step}. Remove the loop and retry.")
        try:
            target = os.readlink(step)
        except OSError:
            out = step  # replaced by a plain entry meanwhile
            continue
        if target.startswith(_VERBATIM + "UNC\\"):
            target = "\\\\" + target[8:]
        elif target.startswith(_VERBATIM) and target[5:7] == ":\\":
            target = target[4:]
        out = _follow(out / target, depth + 1)
    return out


def _is_link(path: Path) -> bool:
    """A symbolic link, or on Windows a junction or other name-surrogate reparse point (what Rust's is_symlink
    sees). A file that cannot be looked at now is missing or in another writer's hands: no link."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0) & 0x20000000)


def contained(root: Path, rel: str) -> Path:
    """root/rel, refused when rel leaves root or passes through a link. Never resolves a path: what the operating
    system answers for a file or folder another writer is creating, replacing or deleting at that moment must not
    read as a link (Windows: "Invalid destination ...\\.docrag-owner" in concurrent first adds)."""
    path = root / rel
    sub = Path(rel)
    if sub.anchor or ".." in sub.parts:
        raise ValueError(f"Invalid destination {path}. Remove links and retry.")
    walk = root
    for name in sub.parts:
        walk /= name
        if _is_link(walk):
            raise ValueError(f"Invalid destination {path}. Remove links and retry.")
    return path


def _lock_file(file) -> None:
    file.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


class Lock:
    """Persistent inode, OS-released lock. Never unlink a lock another writer may have open."""

    def __init__(self, path: Path, wait_s: float = 600) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            raise ValueError(f"Legacy lock {path}. Stop writers on all hosts before removing the directory.")
        self.file = contained(path.parent, path.name).open("a+b")
        try:
            self._acquire(path, wait_s)
        except BaseException:
            # An interruption can retain this frame while the batch reacquires
            # the lock to publish completed documents.
            self.file.close()
            raise

    def _acquire(self, path: Path, wait_s: float) -> None:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                _lock_file(self.file)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    self.file.seek(1)
                    owner = self.file.read().decode(errors="replace")
                    raise ValueError(f"Busy lock {path} {owner}. Check the writer and retry.") from None
                time.sleep(0.1)
        self.file.truncate(0)
        self.file.write(f" host={socket.gethostname()} pid={os.getpid()} time={time.time()}".encode())
        self.file.flush()

    def __enter__(self) -> "Lock":
        return self

    def __exit__(self, *_a: Any) -> None:
        self.file.close()


FORMAT = b"0.4.0\n"  # md/.docrag-format


def check_format(md_root: Path) -> None:
    """Called under the persistent writer lock before any store mutation."""
    marker = contained(md_root, ".docrag-format")
    try:
        version = marker.read_bytes()
    except FileNotFoundError as exc:
        _confirmed_missing(marker, exc)  # never write the marker over one a share misreported
        atomic_write(marker, FORMAT)
        return
    if version != FORMAT:
        raise ValueError("Unknown store format. Use a writer matching this store.")


def _console_stdin() -> bool:
    """A person can answer on stdin. Windows reports the NUL device (docrag's stdin for the writer) as a tty, so
    there it must also be a real console."""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    import ctypes
    import msvcrt

    try:
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))
    except (OSError, ValueError, AttributeError):
        return False


def ask_replace(ver: str, rel_name: str) -> bool:
    if not _console_stdin():
        return False
    print(f"{ver} of {rel_name} already exists — replace it? [y/N]: ", end="", file=sys.stderr, flush=True)
    ans = sys.stdin.readline()
    return ans.strip().lower() in ("y", "yes")


def exists_message(ver: str, rel_name: str) -> str:
    return f"{ver} of {rel_name} already exists with a different source name or content. To replace it, pass --replace"


def check_opts(o: IngestOpts) -> None:
    if "," in o.version:
        raise ValueError("Choose a version without commas. The -V filter separates versions with commas.")
    for what, v in (("category", o.category), ("vendor", o.vendor), ("tool", o.tool), ("version", o.version)):
        check_utf8(v)
        try:
            if "/" in clean_rel_name(v):
                raise ValueError
        except ValueError:
            raise ValueError(f"invalid {what}: {v}") from None


_archive = ContextVar[Path | None]("archive", default=None)


@contextmanager
def archive_directory(path: Path):
    """Scope the CLI root to this invocation, including replay and sync callbacks."""
    token = _archive.set(real(path))
    try:
        yield
    finally:
        _archive.reset(token)


def archive_root(raw: Path) -> Path:
    return _archive.get() or raw.parent / "archive"


def check_input_folder(folder: Path, md: Path, raw: Path) -> None:
    source = real(folder)
    raw = real(raw)
    for root in (real(md), raw, real(archive_root(raw))):
        if root.is_relative_to(source):
            raise ValueError(f"Store folder {root} is inside the input tree. Move the store outside the input folder and retry.")


def separate_roots(md_root: Path, raw_root: Path) -> None:
    raw = real(raw_root)
    roots = (real(md_root), raw, real(archive_root(raw)))
    for i, root in enumerate(roots):
        for other in roots[:i]:
            if root.is_relative_to(other) or other.is_relative_to(root):
                raise ValueError(f"Store roots overlap at {root} and {other}. Choose separate Markdown, raw and archive folders.")


def validate_roots(md_root: Path, raw_root: Path) -> None:
    separate_roots(md_root, raw_root)
    ownership(real(md_root), real(raw_root))


def ownership(md: Path, raw: Path, *, claim: bool = False) -> None:
    """Only claim under md's writer lock. Other stores have independent writer locks."""
    roots = {"md": md, "archive": real(archive_root(raw)), "raw": raw}
    journal = contained(md, ".claim.json")
    paths = {role: str(root) for role, root in roots.items()}
    markers = {role: contained(root, ".docrag-owner") for role, root in roots.items()}

    def check():
        values = {}
        for role, marker in markers.items():
            try:
                values[role] = marker.read_bytes()
            except FileNotFoundError as exc:
                _confirmed_missing(marker, exc)  # a missing marker gets claimed: never over a misreported one
        expected = os.getenv("DOCRAG_EXPECTED_STORE_ID")
        if expected is not None:
            if not re.fullmatch("[0-9a-f]{32}", expected) or any(
                    values.get(role) != f"{role} {expected}\n".encode() for role in markers):
                raise ValueError("Store ownership mismatch. Restore the expected storage mount and retry.")
        try:
            claim_data = json.loads(journal.read_bytes())
        except FileNotFoundError as exc:
            _confirmed_missing(journal, exc)
            claim_data = None
        if claim_data is not None:
            if (isinstance(claim_data, dict) and claim_data.get("roots") == paths
                    and re.fullmatch("[0-9a-f]{32}", str(claim_data.get("id")))):
                owner = (str(claim_data["id"]) + "\n").encode()
                if all(value == role.encode() + b" " + owner for role, value in values.items()):
                    return [role for role in markers if role not in values], owner
            raise ValueError("Store ownership mismatch. Retry the first claim with its original roots and markers.")
        if not values:
            return list(markers), b""
        owner = values.get("md", b"")[3:]
        if (not re.fullmatch(rb"[0-9a-f]{32}\n", owner)
                or any(values.get(role) != role.encode() + b" " + owner for role in markers)):
            raise ValueError(f"Store ownership mismatch between Markdown {md}, raw {raw} and archive {roots['archive']}. "
                             "Restore the original raw and archive directories with their markers, "
                             "or give each new store separate raw and archive directories.")
        return [], owner

    try:
        try:
            missing, _ = check()
        except OSError:
            missing, _ = check()  # one more look: another writer may have been creating the store meanwhile
    except (ValueError, OSError):
        # An unlocked preflight may have observed the first writer between marker renames (as a mismatch, or as a
        # file listed but not yet readable): check again under the owner lock.
        if claim or "DOCRAG_EXPECTED_STORE_ID" in os.environ or not (raw / ".owner.lock").is_file():
            raise
        with Lock(raw / ".owner.lock"):
            check()
        return
    if not claim or (not missing and not journal.exists()):
        return
    with ExitStack() as locks:
        for root in sorted((roots["archive"], raw)):
            locks.enter_context(Lock(root / ".owner.lock"))
        missing, owner = check()
        if missing:
            for m in load_all_manifests(md).values():
                original = contained(raw, m.raw_path[4:])
                if not original.is_file() or file_hash(original) != m.raw_sha256:
                    raise ValueError(f"Store ownership mismatch between Markdown {md}, raw {raw} and archive "
                                     f"{roots['archive']}. Restore {original} or select the original raw directory.")
        if not owner:
            owner = (secrets.token_hex(16) + "\n").encode()
            atomic_write(journal, json.dumps({"id": owner.decode().strip(), "roots": paths}).encode())
        for role in sorted(missing):  # Reserve the shared archive first.
            atomic_write(markers[role], role.encode() + b" " + owner)
        journal.unlink(missing_ok=True)


def plain_checksum(path: Path, md_path: str) -> Path:
    name = f".plain-{sha256_hex(md_path.encode())}.sha256"
    check_names(path.parent, name)
    return contained(path.parent, name)


def checksum_matches(path: Path, row: Meta, digest: str, *, retry: bool = False) -> bool:
    if row.md_sha256 and row.md_sha256 != digest:
        return False
    if path.suffix != ".zst":
        try:
            return plain_checksum(path, row.md_path).read_bytes() == digest.encode()
        except FileNotFoundError:
            if retry and not row.md_sha256:
                return not row.docling_version and digest == row.raw_sha256
    return True


def complete_png(path: Path) -> bool:
    from PIL import Image

    try:
        with path.open("rb") as stream:
            # Pillow.verify stops at the IEND type, before its CRC.
            stream.seek(-12, 2)
            if stream.read() != b"\0\0\0\0IEND\xaeB\x60\x82":
                return False
            stream.seek(0)
            with Image.open(stream, formats=["PNG"]) as image:
                image.verify()
            stream.seek(0)
            with Image.open(stream, formats=["PNG"]) as image:
                image.load()
        return True
    except (OSError, ValueError, SyntaxError, IndexError, Image.DecompressionBombError):
        return False


def linked_figures(text: str, folder: str) -> set[str]:
    """Figure names (`fig_NNN.png`) the Markdown links in `folder` from prose: links shown in code are examples."""
    from urllib.parse import unquote

    from .ingest import _image_links

    names = set()
    for link in _image_links(text):
        m = re.fullmatch(r"(.*)/(fig_\d{3,}\.png)", unquote(link[2] or link[3]))
        if m and m[1] == folder:  # this conversion's generated destinations, escaped or legacy unescaped
            names.add(m[2])
    return names


def readable_markdown(path: Path, row: Meta) -> bool:
    """Check the complete frame, including truncation that stream_reader tolerates."""
    import zstandard as zstd

    if not path.is_file():
        return False
    if row.docling_version:
        try:
            text = read_text_maybe_zst(path, row)
        except ValueError:
            return False
        if not row.md_sha256 and path.suffix != ".zst" and not plain_checksum(path, row.md_path).is_file():
            return False
        stem = assets_stem(path.name)
        assets = path.parent / (stem + "_assets")
        figures = linked_figures(text, assets.name)
        return all(not assets.is_symlink() and not (assets / name).is_symlink()
                   and (assets / name).is_file() and complete_png(assets / name) for name in figures)
    if path.suffix != ".zst":
        return checksum_matches(path, row, file_hash(path), retry=True)
    digest = hashlib.sha256()
    decoder = zstd.ZstdDecompressor().decompressobj()
    try:
        with path.open("rb") as f:
            while chunk := f.read(4096):
                if decoder.eof:
                    return False
                digest.update(decoder.decompress(chunk))
        return decoder.eof and not decoder.unused_data and checksum_matches(path, row, digest.hexdigest())
    except zstd.ZstdError:
        return False


def graph_owners(md: Path) -> dict[str, list[str]]:
    """Read reserved document keys while holding the publication lock."""
    try:
        owners = json.loads((path := contained(md, ".sharepoint_items.json")).read_bytes())
    except FileNotFoundError as exc:
        _confirmed_missing(path, exc)  # a misreported file would drop every reservation
        return {}
    if not isinstance(owners, dict) or any(
        not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(v, str) and v for v in pair)
        for pair in owners.values()
    ):
        raise ValueError("Invalid SharePoint identities. Restore .sharepoint_items.json from backup and retry.")
    return owners


class BatchChanged(Exception):
    """A concurrent writer invalidated the batch's naming snapshot."""


# Documents per publication. A crash loses at most one unpublished group of conversions. Each
# publication rewrites the version's whole manifest: at 100,000 rows that takes about 1 s (write and
# read back), so a 100k-file import spends about 100 s on manifests in all.
PUBLICATION_SIZE = 500


class PublicationBatch:
    """Prepare distinct documents outside the lock, then commit one journal under it."""

    def __init__(self, md: Path, raw: Path, o: IngestOpts, inputs: list[str]):
        self.md, self.raw = real(md), real(raw)
        self.by_source = {}
        self.by_slot = {}
        self.plans = []
        self.confirmed = set()
        self.originals = []
        self.stack = ExitStack()
        self.stage_lock = ExitStack()
        self.interval = PUBLICATION_SIZE
        check_opts(o)
        for name in inputs:
            check_utf8(name)
        check_names(self.md, f"{o.category}/{o.vendor}/{o.tool}/{norm_ver(o.version)}")
        with Lock(self.md / ".ingest.lock"):
            check_format(self.md)
            recover(self.md, self.raw)
            self.token = self.generation()
            self.owners = graph_owners(self.md)
            tool = contained(self.md, f"{o.category}/{o.vendor}/{o.tool}")
            prefix = f"{o.category}\t{o.vendor}\t{o.tool}\t"
            self.reserved = {k[len(prefix):].casefold() for k in self.owners if k.startswith(prefix)}
            self.manifests = tool_manifests(tool)
            history = (m for rows in self.manifests.values() for m in rows.values())
            self.names = markdown_names(inputs, history, version=o.version) if inputs else {}
            self.folders = {folder.name.lower(): folder for folder in self.manifests}
            if len(self.folders) != len(self.manifests):
                raise ValueError("Duplicate version folders differ only by case. Reconcile them before writing.")
            if inputs:
                # A folder import reserves its single version before releasing the snapshot lock.
                self.version_folder(tool, o.version)
            for rows in self.manifests.values():
                for row in rows.values():
                    self.by_source.setdefault(source_name(row).casefold(), []).append(row)
                    slot = row.md_path.split("/", 4)[4].removesuffix(".zst").casefold()
                    self.by_slot.setdefault(slot, []).append(row)

    def version_folder(self, tool, version):
        self.check()
        ver = norm_ver(version)
        key = ver.lower()
        if key not in self.folders:
            folder = contained(tool, ver)
            folder.mkdir(parents=True, exist_ok=True)
            self.folders[key] = folder
            self.manifests[folder] = {}
        return self.folders[key]

    def rows(self):
        return [row for manifest in self.manifests.values() for row in manifest.values()]

    def generation(self):
        try:
            return (self.md / ".publication").read_bytes()
        except FileNotFoundError as exc:
            # A misreported marker would make a concurrent publication look like no change.
            _confirmed_missing(self.md / ".publication", exc)
            return None

    def check(self):
        if self.generation() != self.token:
            raise BatchChanged

    def relevant(self, rel, name):
        self.check()
        return self.by_source.get(rel.casefold(), []) + self.by_slot.get(name.casefold(), [])

    def finish(self):
        self.confirmed.clear()
        pending = self.md / ".pending.json"
        committing = False
        try:
            with Lock(self.md / ".ingest.lock"):
                check_format(self.md)
                recover(self.md, self.raw)
                self.check()
                if graph_owners(self.md) != self.owners:
                    raise BatchChanged
                if not self.plans:
                    return
                ownership(self.md, self.raw, claim=True)
                for plan in self.plans:
                    dest = contained(self.md, plan["row"]["md_path"])
                    if dest.is_dir():
                        raise ValueError(f"Destination collision at {dest}. Rename the folder and retry.")
                self.stage_lock.close()
                committing = True
                _commit(self.md, self.raw, self.plans, self.originals, self.manifests, self.confirmed)
                # Later groups contain distinct inputs named against this same snapshot.
                self.token = self.generation()
                self.plans.clear()
        finally:
            self.stage_lock.close()
            self.stack.close()
            for prepared, _ in self.originals:
                discard_write(Path(prepared))
            if not committing or _journal_absent(pending):
                for plan in self.plans:
                    shutil.rmtree(self.md / plan["stage"], ignore_errors=True)


class _NameChanged(Exception):
    """Discard the stage and rebuild links with the newly available name."""


def ingest_file(md_root: Path, raw_root: Path, rel_name: str, data: bytes | Path, o: IngestOpts, convert: Any = None,
                source_url: str = "", source_version: str = "") -> dict[str, Any]:
    """Ingest one file. `convert(stage_dir, md_name) -> (markdown, docling_version)` handles non-text formats
    and may write a `<stem>_assets/` folder of figures into stage_dir."""
    rel_name = clean_rel_name(rel_name)
    ext = ext_lower(rel_name)
    if ext not in INGEST_EXTS:
        raise ValueError(f"{rel_name} has an unsupported file type. Choose one of {', '.join(INGEST_EXTS + ARCHIVE_SUFFIXES)}.")
    if ext not in TEXT_EXTS and convert is None:
        raise ValueError(f"no converter given for .{ext}")
    check_opts(o)
    md_root, raw_root = real(md_root), real(raw_root)
    validate_roots(md_root, raw_root)
    prefix = f"{o.category}/{o.vendor}/{o.tool}/{norm_ver(o.version)}"
    check_names(md_root, prefix)
    sha = file_hash(data) if isinstance(data, Path) else sha256_hex(data)
    if any(part.lower() == "manifest.tsv" for part in rel_name.split("/")[:-1]):
        raise ValueError("Reserved manifest folder. Rename the manifest.tsv directory.")
    if any(part.lower().endswith("_assets") for part in rel_name.split("/")[:-1]):
        raise ValueError("Reserved figure folder. Rename the _assets directory.")
    while True:
        try:
            return _ingest_once(md_root, raw_root, rel_name, data, o, convert, source_url, source_version, sha, ext)
        except _NameChanged:
            # A concurrent publication is never an implicit format replacement.
            o = replace(o, replace=False, markdown_name="")


def _ingest_once(md_root, raw_root, rel_name, data, o, convert, source_url, source_version, sha, ext):
    batch = o.batch

    convert_body = ext not in TEXT_EXTS or bool(o.image_digest)

    def select_name(rows, allow_replace):
        prefix = "\t".join((o.category, o.vendor, o.tool, ""))
        owners = batch.owners if batch else graph_owners(md_root)
        if o.graph_identity:
            if owners.get(prefix + o.markdown_name) != list(o.graph_identity):
                raise ValueError("SharePoint identity changed. Check the reservations and retry.")
            return o.markdown_name
        # The complete batch was named against this locked generation.
        selected = o.markdown_name if batch else markdown_names(
            [rel_name], rows, version=ver, replace_single=allow_replace)[rel_name]
        # Keep a batch's disambiguated name unless history now assigns it elsewhere.
        if (not batch and o.markdown_name == rel_name + ".md"
                and not any(source_name(m).casefold() == rel_name.casefold()
                            or doc_key(m) == prefix + o.markdown_name.casefold() for m in rows)):
            selected = o.markdown_name
        # Permit an exact repair from a stored original without granting a
        # local add permission to supersede a reserved Graph document.
        reserved = batch.reserved if batch else {k[len(prefix):].casefold() for k in owners if k.startswith(prefix)}
        if selected.casefold() in reserved and not any(
            m.version == ver and doc_key(m) == prefix + selected.casefold()
            and source_name(m) == rel_name and m.raw_sha256 == sha for m in rows
        ):
            raise ValueError("SharePoint owns this document. Sync it through SharePoint or choose a different name.")
        return selected

    # Resolve aliases under the publication lock, including mixed-case legacy folders.
    with Lock(md_root / ".ingest.lock"):
        check_format(md_root)
        recover(md_root, raw_root)
        tool = contained(md_root, f"{o.category}/{o.vendor}/{o.tool}")
        folder = (batch.version_folder if batch else version_folder)(tool, o.version)
        ver = folder.name
        history_rows = batch.relevant(rel_name, o.markdown_name) if batch else tool_rows(tool)
        name = select_name(history_rows, o.replace)
        replacing = o.replace and any(m.md_path.split("/", 4)[4].removesuffix(".zst") == name for m in history_rows)
        md_name = clean_rel_name(name) + (".zst" if o.compress else "")
        md_rel = f"{o.category}/{o.vendor}/{o.tool}/{ver}/{md_name}"
        raw_rel = f"raw/{o.category}/{o.vendor}/{o.tool}/{ver}-{sha[:12]}/{rel_name}"
        check_names(md_root, md_rel)
        check_names(raw_root, raw_rel[4:])
        dest = contained(md_root, md_rel)
        assets = dest.parent / (assets_stem(md_name) + "_assets")

        if not o.compress:
            _check_write(plain_checksum(dest, md_rel))
        if convert_body:
            check_names(dest.parent, assets.name)

        stage = folder / (".ingest-stage." + secrets.token_hex(16))
        check_names(folder, stage.name + "/.lock")
        if convert_body:
            check_names(folder, stage.name + "/" + assets.name)
        if not batch:
            folder.mkdir(parents=True, exist_ok=True)

    def current() -> Meta | None:
        check_format(md_root)
        recover(md_root, raw_root)
        all_rows = batch.relevant(rel_name, name) if batch else tool_rows(tool)
        if select_name(all_rows, replacing) != name:
            raise _NameChanged
        rows = {m.md_path: m for m in all_rows if m.version == ver}
        contained(md_root, md_rel)
        plain = md_rel.removesuffix(".zst")
        if any(path.casefold() == plain.casefold() and path != plain
               for path in (k.removesuffix(".zst") for k in rows)):
            raise ValueError("The document path differs only by case. Use its stored spelling.")
        if any(other != rel_name and other.casefold() == rel_name.casefold()
               for other in map(source_name, rows.values())):
            raise ValueError("The source path differs only by case. Use its stored spelling.")
        sources = {k.removesuffix(".zst") for k, m in rows.items() if source_name(m) == rel_name}
        if sources and md_rel.removesuffix(".zst") not in sources:
            raise ValueError("The source changed Markdown names during conversion. Retry the add.")
        matches = [m for k, m in rows.items() if k.removesuffix(".zst") == md_rel.removesuffix(".zst")]
        # Both storage spellings occupy the same logical document slot.
        for key in (plain, plain + ".zst"):
            if key != md_rel and key.endswith(".zst"):
                try:
                    check_names(md_root, key)
                except ValueError:
                    continue  # No compressed sibling can exist at this length.
            other = contained(md_root, key)
            if key not in rows and _is_file(other):  # a missed unmanifested file would be overwritten unarchived
                matches.append(Meta(key, raw_sha256=file_hash(other)))
        if len(matches) > 1:
            raise ValueError("Both compression forms exist. Reconcile the duplicate entries first.")
        if dest.exists() and not dest.is_file():
            raise ValueError(f"Destination collision at {dest}. Move the directory first.")
        if matches:
            prior = contained(md_root, matches[0].md_path)
            if prior.exists() and not prior.is_file():
                raise ValueError(f"Destination collision at {prior}. Move the directory first.")
        if (convert_body or (matches and matches[0].docling_version)) and _exists(assets):
            if (assets.is_symlink() or not assets.is_dir() or not matches or not matches[0].docling_version
                    or any(f.is_symlink() or not f.is_file() or not re.fullmatch(r"fig_\d{3,}\.png", f.name)
                           for f in assets.iterdir())):
                raise ValueError(f"Figure folder collision at {assets}. Move unrelated files first.")
        return matches[0] if matches else None

    def unchanged(ex: Meta) -> dict[str, Any]:
        ownership(md_root, raw_root, claim=True)
        original = contained(raw_root, ex.raw_path[4:])
        if not original.exists() or file_hash(original) != sha:
            atomic_write(original, data, sha)
        elif original.stat().st_mode & 0o222:
            original.chmod(original.stat().st_mode & 0o444)
        return {"status": "already_ingested", "path": ex.md_path, "version": ver,
                "raw_sha256": sha, "raw_path": ex.raw_path}

    def same_source(m: Meta) -> bool:
        return bool(m.raw_path and m.raw_sha256 == sha and source_name(m) == rel_name)

    def intact(m: Meta | None) -> bool:
        # A document with figures never loses them to an import that lacks some of its images: a partial
        # reimport of the same Markdown, or a replacement (lone file or partial folder) of a figured document.
        # (An unchanged reimport of an import that already lacked those images has the same image digest.)
        if (m and m.docling_version.startswith("markdown-images-") and o.missing_images
                and ((o.image_digest and o.image_digest != m.docling_version) or not same_source(m))):
            raise ValueError(f"Cannot import {rel_name} over a document with figures because some linked images are "
                             "missing. Import the original folder or archive with all its images.")
        if not m or not same_source(m):
            return False
        if not o.image_digest and m.docling_version.startswith("markdown-images-"):
            if o.reconvert or not readable_markdown(contained(md_root, m.md_path), m):
                raise ValueError(f"Cannot rebuild {rel_name} from Markdown alone. "
                                 "Import the original folder or archive with its images.")
            return True
        return bool(not o.reconvert
                    and (not o.image_digest or o.image_digest == m.docling_version)
                    and (m.md_sha256 or not o.replace)
                    and readable_markdown(contained(md_root, m.md_path), m))

    with Lock(md_root / ".ingest.lock"):
        ex = current()
        if intact(ex):
            return unchanged(ex)
    if ex and not same_source(ex) and not o.replace and not ask_replace(ver, rel_name):
        if not ex.raw_path:
            raise ExistsError(f"Unmanifested document {ex.md_path} already exists. To archive and replace it, pass --replace.")
        raise ExistsError(exists_message(ver, rel_name))

    pending = md_root / ".pending.json"
    job = os.getenv("DOCRAG_WRITER_TMP")
    registration = Path(job) / "stage" if job else None
    lease = ExitStack()
    created = published = deferred = False
    try:
        if registration:
            registration.write_bytes(stage.relative_to(md_root).as_posix().encode())
        with Lock(md_root / ".ingest.lock"):
            try:
                stage.mkdir(mode=0o700)
                created = True
            except (KeyboardInterrupt, SystemExit):
                # The signal may arrive after mkdir succeeds but before it returns.
                created = True
                raise
            if batch and batch.plans:
                # The first prepared stage lives until the whole group commits.
                # Share its lease without keeping a descriptor open per input.
                atomic_write(stage / ".batch", batch.plans[0]["stage"].encode())
            else:
                lease.enter_context(Lock(stage / ".lock"))
        docling_version = ""
        body = data
        if convert_body:
            text, docling_version = convert(stage, md_name)
            if (stage / assets.name).is_dir():
                for figure in (stage / assets.name).iterdir():
                    check_names(assets, figure.name)
            body = text.encode()
        title, headings, replaced, md_sha256 = stage_markdown(stage / ".doc", body, rel_name, o.compress)
        row = Meta(md_rel, raw_rel, sha, o.category, o.vendor, o.tool, ver, o.is_latest,
                   priority_of(o.category), docling_version, source_url, source_version, title, headings, md_sha256)
        with Lock(md_root / ".ingest.lock"):
            recover(md_root, raw_root)
            ownership(md_root, raw_root, claim=True)
        original = contained(raw_root, raw_rel[4:])
        with ExitStack() as locks:
            stack = batch.stack if batch else locks
            if batch:
                # Keep only paths, never one suspended generator per input.
                prepared = prepare_write(original, data, sha)
                cleanup = locks.enter_context(ExitStack())
                cleanup.callback(discard_write, prepared)
            else:
                prepared = stack.enter_context(staged_write(original, data, sha))
            archive = prepare_archive(stack, raw_root, ex) if ex and ex.raw_path and ex.raw_path != raw_rel else None
            locks.enter_context(Lock(md_root / ".ingest.lock"))
            old = current()
            if intact(old):
                return unchanged(old)
            if old and not same_source(old) and not o.replace and old != ex:
                raise ExistsError(exists_message(ver, rel_name))
            if old and same_source(old):
                row = replace(row, is_latest=old.is_latest)
                if not o.image_digest or o.image_digest == old.docling_version:
                    row = replace(row, source_url=old.source_url, source_version=old.source_version)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if old and not old.raw_path:
                check_names(archive_root(raw_root), f".unmanifested/{old.raw_sha256}/{old.md_path}")
                backup = contained(archive_root(raw_root), f".unmanifested/{old.raw_sha256}/{old.md_path}")
                atomic_write(backup, contained(md_root, old.md_path), old.raw_sha256)
            elif old and old.raw_path != raw_rel:
                # A concurrent replace may have changed which original needs archiving.
                if not ex or ex.raw_path != old.raw_path:
                    archive = prepare_archive(stack, raw_root, old)
                if archive:
                    if batch:
                        batch.originals.append(tuple(map(str, archive)))
                    else:
                        publish_original(*archive)
            original = contained(raw_root, raw_rel[4:])
            if old and old.docling_version.startswith("markdown-images-"):
                keep_imported_figures(md_root, raw_root, rel_name, old, assets, stage / assets.name, o.replace,
                                      docling_version)
            figures = convert_body or bool(old and old.docling_version)
            plan = dict(stage=stage.relative_to(md_root).as_posix(),
                        row=vars(row), old=vars(old) if old else None, figures=figures,
                        had_assets=figures and _exists(assets),
                        figure_set=figure_set(stage / assets.name) if figures else "")
            if registration:
                registration.unlink()
                registration = None
            if batch:
                batch.originals.append((str(prepared), str(original)))
                cleanup.pop_all()
                if not batch.plans:
                    batch.stage_lock.enter_context(lease.pop_all())
                deferred = True
                batch.plans.append(plan)
            else:
                lease.close()
                published = True
                _commit(md_root, raw_root, plan, [(prepared, original)])
    finally:
        if registration:
            registration.unlink(missing_ok=True)
        lease.close()
        if created and not deferred and (not published or _journal_absent(pending)):
            shutil.rmtree(stage, ignore_errors=True)
    warning = {"warning": "Invalid UTF-8 bytes were replaced. Save the source as UTF-8 and ingest again."} if replaced else {}
    return {**warning, "status": "ingested", "path": md_rel, "raw_path": raw_rel, "version": ver,
            "is_latest": row.is_latest, "raw_sha256": sha}


def _pending_stage(md_root, plan, row, old):
    folder = md_root.joinpath(*row.md_path.split("/")[:4])
    stage = contained(md_root, plan["stage"])
    if (stage.parent != folder or not stage.name.startswith(".ingest-stage.")
            or stage.is_symlink() or (old and old.raw_path and old.raw_path[:4] != "raw/")):
        raise ValueError("Invalid pending stage. Check the store before retrying.")
    if not stat.S_ISDIR(stage.stat().st_mode):
        raise ValueError("Invalid pending stage. Check the store before retrying.")
    return stage


def _check_plan_paths(md, raw, plan, row, old):
    """Check the paths used by replay, including both sides of directory renames."""
    check_names(md, row.md_path)
    dest = contained(md, clean_rel_name(row.md_path))
    if dest.suffix != ".zst":
        _check_write(plain_checksum(dest, row.md_path))
    if not row.raw_path.startswith("raw/"):
        raise ValueError("Invalid pending original. Check the store before retrying.")
    rel = clean_rel_name(row.raw_path[4:])
    check_names(raw, rel)
    _check_write(raw / rel)
    if old:
        check_names(md, old.md_path)
        if old.md_path != row.md_path and not old.md_path.endswith(".zst"):
            plain_checksum(md / old.md_path, old.md_path)
        if old.raw_path != row.raw_path:
            archive = archive_root(raw)
            rel = old.raw_path[4:] if old.raw_path else f".unmanifested/{old.raw_sha256}/{old.md_path}"
            if old.raw_path:
                check_names(raw, rel)
            check_names(archive, rel)
            _check_write(archive / rel)

    check_names(md, plan["stage"] + "/.doc")
    stage = _pending_stage(md, plan, row, old)
    _check_write(stage.parent / "manifest.tsv")
    if plan["figures"]:
        assets = dest.parent / (assets_stem(row.md_path) + "_assets")
        new, backup = stage / assets.name, stage / ".old-assets"
        for folder in (assets, new, backup):
            check_names(folder.parent, folder.name)
        for source, target in ((new, assets), (assets, backup)):
            if source.is_dir():
                for figure in source.iterdir():
                    check_names(source, figure.name)
                    check_names(target, figure.name)


def _check_publication(md, raw, plans, manifests):
    _check_write(md / ".pending.json")
    _check_write(md / ".publication")
    incoming = {}
    latest = {}
    for plan in plans:
        row, old = _validate_plan(plan)
        _check_plan_paths(md, raw, plan, row, old)
        incoming[row.md_path] = row
        if row.is_latest:
            tool = md.joinpath(*row.md_path.split("/")[:3])
            latest.setdefault(tool, set()).add(doc_key(row))
    for tool, keys in latest.items():
        history = manifests if manifests is not None else tool_manifests(tool)
        for folder, rows in history.items():
            if any(m.is_latest and doc_key(m) in keys for m in rows.values()):
                _check_write(folder / "manifest.tsv")
    # Existing rows were decoded and validated when read. A change to their
    # ASCII latest flag cannot introduce an encoding error.
    try:
        for line in manifest_lines(incoming):
            line.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("The manifest contains invalid UTF-8. Check file names and metadata and retry.") from None


def _take_back(pending: Path, installed: list[Path]) -> None:
    """After a failed install or journal write: remove the originals this publication installed, which no journal
    names, so none is left without a row. If the journal may exist (a rename can succeed and still raise), it
    names them and its replay finishes the publication: keep them."""
    try:
        if _exists(pending):
            return
    except OSError:
        return
    for path in installed:  # try every one: the caller re-raises the error that started this
        try:
            if os.name == "nt" and _exists(path):
                path.chmod(0o600)
            try:
                path.unlink()
            except FileNotFoundError as exc:
                _confirmed_missing(path, exc)
        except OSError as exc:
            print(f"Warning: Cannot remove the unused original {path}. Remove it manually. {exc}", file=sys.stderr)


def _commit(md: Path, raw: Path, payload, originals, manifests=None, confirmed=None) -> None:
    """Commit prepared originals and stages under the publication lock."""
    try:
        if "DOCRAG_EXPECTED_STORE_ID" in os.environ:
            ownership(md, raw)
        _check_publication(md, raw, payload if isinstance(payload, list) else [payload], manifests)

        def journal():
            if isinstance(payload, list):
                yield b"["
                for i, plan in enumerate(payload):
                    if i:
                        yield b","
                    yield json.dumps(plan).encode()
                yield b"]"
            else:
                yield json.dumps(payload).encode()

        installed = []
        try:
            for prepared, path in originals:
                if not _exists(Path(path)):
                    installed.append(Path(path))
                publish_original(Path(prepared), Path(path))
            originals.clear()
            atomic_write(md / ".pending.json", journal())
        except BaseException:  # an interrupt too: no journal names these originals yet
            _take_back(md / ".pending.json", installed)
            raise
        recover(md, raw, archive_verified=True, manifests=manifests, payload=payload, confirmed=confirmed)
    except (SystemExit, KeyboardInterrupt):
        # A signal may arrive just after the journal rename or during replay.
        # Finish from disk within the server's termination grace period.
        recover(md, raw, archive_verified=True)
        raise


def _permanent_path_error(error):
    if isinstance(error, _RenameFailed):
        error = error.__cause__
    return isinstance(error, _PathLimit) or (
        isinstance(error, OSError) and error.errno in {errno.ENAMETOOLONG, errno.EILSEQ, errno.EINVAL}
    )


def recover(md_root: Path, raw_root: Path, *, archive_verified: bool = False,
            manifests: dict[Path, dict[str, Meta]] | None = None, payload=None,
            protected: set[Path] | None = None, confirmed: set[str] | None = None) -> None:
    """Replay under the writer lock. Retain every stage until all manifests are durable."""
    validate_roots(md_root, raw_root)
    pending = md_root / ".pending.json"
    try:
        if payload is None:
            payload = json.loads(pending.read_bytes())
        plans = payload if isinstance(payload, list) else [payload]
        if not plans:
            raise ValueError
        entries = [_validate_plan(plan) for plan in plans]
    except FileNotFoundError as exc:
        _confirmed_missing(pending, exc)  # a transient miss must not let cleanup remove journalled stages
        _sweep_unused(md_root, raw_root, None, [])
        return
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError("Invalid md/.pending.json. Stop writers and restore the journal from backup before retrying.") from exc
    ownership(md_root, raw_root, claim=True)
    if manifests is None:
        manifests = {}
    applied = {}
    dirty = set()
    latest = {}
    retired = []
    dropped = []  # rows of plans rolled back here: their new originals were never published
    stages = []
    waiting = []
    hold_all = False  # a manifest could not be written: keep the whole transaction journalled
    failure = None
    for plan, (row, old) in zip(plans, entries):
        if not archive_verified:
            try:
                json.dumps(plan, ensure_ascii=False).encode("utf-8")
            except UnicodeEncodeError:
                print(f"Warning: Skipped {ascii(row.md_path)} in the pending journal because it contains "
                      "invalid UTF-8. Rename the original and ingest it again.", file=sys.stderr)
                continue
        folder = md_root.joinpath(*row.md_path.split("/")[:4])
        try:
            if not archive_verified:
                _check_plan_paths(md_root, raw_root, plan, row, old)
            if folder not in manifests:
                manifests[folder] = read_manifest(contained(md_root, folder.relative_to(md_root).as_posix() + "/manifest.tsv"), confirm=True)
            stages.append(_apply_plan(md_root, raw_root, plan, row, old, archive_verified, manifests[folder]))
        except (_PathLimit, OSError) as exc:
            permanent = _permanent_path_error(exc)
            if (isinstance(exc, _RenameFailed) and not isinstance(exc.__cause__, FileNotFoundError)
                    and _untouched(md_root, plan, row)):
                # Its own rollback succeeded, and the stage confirms it (a share can misreport a lookup, so the
                # rollback's own checks are not enough): nothing of this plan is in place.
                stages.append(md_root / plan["stage"])
                dropped.append(row)
                if permanent:
                    print(f"Warning: Skipped {row.md_path} in the pending journal. {exc} "
                          "Restore missing files or shorten the path and ingest the document again.", file=sys.stderr)
                if archive_verified or not permanent:
                    failure = exc  # Never report success to the submitting writer.
                continue
            cause = exc.__cause__ if isinstance(exc, _RenameFailed) else exc
            if not permanent and not isinstance(cause, FileNotFoundError):
                raise  # Preserve the journal for transient storage failures.
            if permanent and _untouched(md_root, plan, row):
                # The stage still holds the document and figures it would move in, so nothing was published:
                # dropping the plan is a complete rollback.
                print(f"Warning: Skipped {row.md_path} in the pending journal. {exc} "
                      "Restore missing files or shorten the path and ingest the document again.", file=sys.stderr)
                dropped.append(row)
                if archive_verified:
                    failure = exc
                continue
            if isinstance(cause, FileNotFoundError) and _stage_gone(md_root, plan) and _unpublished(md_root, plan, row, old):
                print(f"Warning: Rolled back the pending plan for {row.md_path} because its stage is gone. "
                      "Restore the source and ingest the document again.", file=sys.stderr)
                dropped.append(row)
                if archive_verified:
                    failure = exc
                continue
            # Anything else may be partly published (a document, figures or another version's manifest) and
            # nothing here can prove otherwise, so the whole plan stays journalled for the operator.
            waiting.append(plan)
            print(f"Warning: {row.md_path} remains journalled. {exc} Fix the problem (restore missing files, or "
                  "restore the whole store from its latest backup if a stage is gone), then run "
                  "docrag-ingest clean-stages.", file=sys.stderr)
            if archive_verified:
                failure = exc
            continue
        applied.setdefault(folder, []).append(row.md_path)
        dirty.add(folder)
        if row.is_latest:
            latest.setdefault(folder.parent, {})[doc_key(row)] = row.md_path
        if old and old.raw_path and old.raw_path != row.raw_path:
            retired.append(old)

    for tool, winners in latest.items():
        for folder in version_folders(tool):
            if folder not in manifests:
                manifests[folder] = read_manifest(contained(tool, folder.name + "/manifest.tsv"), confirm=True)
            rows = manifests[folder]
            for path, m in rows.items():
                winner = winners.get(doc_key(m))
                if m.is_latest and winner and winner != path:
                    rows[path] = replace(m, is_latest=False)
                    dirty.add(folder)
    for folder in sorted(dirty):
        try:
            write_manifest(folder, manifests[folder])
            if confirmed is not None:
                confirmed.update(applied.get(folder, ()))
        except (_PathLimit, OSError) as exc:
            if not _permanent_path_error(exc):
                raise
            # The on-disk manifest may still reference an old original. Never
            # retire originals against a snapshot that failed to publish.
            retired.clear()
            # Documents, figures and other manifests may be in place while this one isn't (it may only clear an
            # older version's latest flag). Keep the whole transaction and every stage journalled, as after a
            # crash, so readers refuse it and a replay finishes the job once the folder is fixed.
            hold_all = True
            affected = [row.md_path for row, _ in entries]
            print(f"Warning: Cannot publish {folder}/manifest.tsv, so {', '.join(affected)} remain journalled. "
                  f"{exc} Fix the folder, then run docrag-ingest clean-stages.", file=sys.stderr)
            if archive_verified:
                failure = exc
    if retired:
        # Earlier writers could leave multiple rows pointing to one original.
        try:
            referenced = {Path(m.raw_path) for m in load_all_manifests(md_root, cached=manifests).values()}
        except (ValueError, OSError) as error:
            for old in retired:
                print(f"Cannot verify all references. Keeping {old.raw_path}. Check the manifests. {error}", file=sys.stderr)
        else:
            for old in retired:
                if Path(old.raw_path) not in referenced:
                    try:
                        retire_raw(raw_root, old)
                    except OSError as exc:
                        if not _permanent_path_error(exc):
                            raise
                        print(f"Warning: Cannot retire {old.raw_path} for {old.md_path}. "
                              f"Check the archive and remove the unused original manually. {exc}", file=sys.stderr)
    if hold_all:
        waiting, stages = list(plans), []
    elif dropped:
        # Recorded before the journal changes, so a crash after it still leads a later recovery to them.
        _note_unused(md_root, dropped)
    atomic_write(md_root / ".publication", secrets.token_hex(16).encode())
    if waiting:
        if len(waiting) != len(plans):
            atomic_write(pending, json.dumps(waiting).encode())
    else:
        pending.unlink()
    if dropped and not hold_all:
        # Only now that the journal no longer names them: a rolled-back plan's original is removed unless a row or
        # a still-journalled plan uses it (a failure before this point leaves every original its replay needs).
        _sweep_unused(md_root, raw_root, manifests, waiting)
    for stage in stages:
        shutil.rmtree(stage, ignore_errors=True)
    if waiting:
        if protected is None:
            raise OSError("Publication remains journalled. Fix the problems reported above, then run "
                          "docrag-ingest clean-stages.")
        protected.update(md_root / plan["stage"] for plan in waiting)
    if failure:
        raise failure


def _untouched(md_root, plan, row):
    """Whether a plan provably changed nothing in place: its stage still holds the document (the rename that
    commits it hasn't happened) and the figures it would swap in, and no old figures were moved aside."""
    stage = md_root / plan["stage"]
    try:
        if not (stage / ".doc").is_file():
            return False
        if plan["figures"]:
            if _exists(stage / ".old-assets"):
                return False
            staged = stage / (assets_stem(row.md_path) + "_assets")
            if not staged.is_dir() and plan.get("figure_set") != figure_set(staged):
                return False  # new figures were due but aren't in the stage: they may have moved in
        return True
    except (OSError, ValueError):
        return False


def _confirmed_missing(path: Path, exc: FileNotFoundError) -> None:
    """Accept a "not found" only when a listing of the parent agrees (a share can misreport one lookup); a
    missing parent folder counts as absence too, once its own absence is confirmed the same way. Otherwise raise,
    so recovery keeps everything journalled."""
    try:
        listed = path.name in os.listdir(path.parent)
    except FileNotFoundError as missing:
        if path.parent != path.parent.parent:
            try:
                _confirmed_missing(path.parent, missing)  # a missing folder must itself be confirmed missing
            except OSError:
                # The folder is listed above it: misreported, or just created by another writer (a new store).
                # One more look settles either case: decide on what the folder holds now.
                if path.name in os.listdir(path.parent):
                    raise OSError(errno.EIO, f"{path} was reported missing but is listed. Check the storage "
                                             "and retry") from exc
        return
    if listed:
        raise OSError(errno.EIO, f"{path} was reported missing but is listed. Check the storage and retry") from exc


def _stage_gone(md_root, plan):
    """A failed lookup alone is inconclusive on a share: confirm absence with a successful parent listing."""
    stage = md_root / plan["stage"]
    try:
        return not stage.exists() and stage.name not in os.listdir(stage.parent)
    except OSError:
        return False


def _unpublished(md_root, plan, row, old):
    """With the stage gone, whether the destination proves the plan never published: a replacement in place that
    moved no figures, whose path still holds the old, different text. (Its document is renamed in before any
    manifest is written, so the old text there also means no manifest changed.)"""
    if plan["figures"]:
        return False
    try:
        dest = contained(md_root, clean_rel_name(row.md_path))
        if old is None or old.md_path != row.md_path:
            return False  # an absent document doesn't show that other versions' manifests are untouched
        if not old.md_sha256 or old.md_sha256 == row.md_sha256:
            return False
        return _staged_digest(dest, dest.suffix == ".zst") == old.md_sha256
    except (OSError, ValueError):
        return False


class _RenameFailed(OSError):
    """The staged document was never installed and its figures were rolled back."""


def _validate_plan(plan):
    row = Meta(**plan["row"])
    old = Meta(**plan["old"]) if plan["old"] is not None else None
    defaults = vars(Meta(""))
    if (not isinstance(plan["stage"], str) or not isinstance(plan["figures"], bool)
            or not isinstance(plan["had_assets"], bool) or not isinstance(plan.get("figure_set", ""), str)
            or any(not isinstance(value, type(defaults[key]))
                   for m in (row, old) if m for key, value in vars(m).items())
            or not re.fullmatch("[0-9a-f]{64}", row.raw_sha256)
            or (row.md_sha256 and not re.fullmatch("[0-9a-f]{64}", row.md_sha256))
            or not row.md_path.startswith(f"{row.category}/{row.vendor}/{row.tool}/{row.version}/")
            or (old and old.md_path.removesuffix(".zst") != row.md_path.removesuffix(".zst"))):
        raise ValueError
    return row, old


def _staged_digest(doc: Path, compressed: bool) -> str:
    """sha256 of a staged document's text, as `md_sha256` records it ('' when a compressed stage is damaged).
    The stage must be exactly one complete zstd frame, as the reader requires: a cut frame can still yield
    all of its text."""
    if not compressed:
        return file_hash(doc)
    import zstandard as zstd

    digest = hashlib.sha256()
    frame = zstd.ZstdDecompressor().decompressobj()
    try:
        # Small input slices bound the text each call can produce (at most about 32 MiB from 1 KiB of raw blocks).
        with doc.open("rb") as raw:
            while chunk := raw.read(1 << 10):
                if frame.eof:
                    return ""
                digest.update(frame.decompress(chunk))
    except zstd.ZstdError:
        return ""
    return digest.hexdigest() if frame.eof and not frame.unused_data else ""


def _apply_plan(md_root, raw_root, plan, row, old, archive_verified, rows):
    if not archive_verified:
        original = contained(raw_root, clean_rel_name(row.raw_path[4:]))
        if file_hash(original) != row.raw_sha256:
            raise ValueError("Interrupted ingest. Restore the original or retry with the original raw directory.")
    rel = clean_rel_name(row.md_path)
    stage = _pending_stage(md_root, plan, row, old)
    dest = contained(md_root, rel)
    if old and not old.raw_path:
        prior = clean_rel_name(old.md_path)
        backup = contained(archive_root(raw_root), f".unmanifested/{old.raw_sha256}/{prior}")
        if file_hash(backup) != old.raw_sha256:
            raise ValueError(f"Invalid backup {backup}. Restore it before retrying.")
    elif old and old.raw_path != row.raw_path and not archive_verified:
        # Recheck the archive after a crash before removing the prior original.
        with ExitStack() as stack:
            archive = prepare_archive(stack, raw_root, old)
            if archive:
                publish_original(*archive)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # The .doc rename commits the document. Until then, the prior file is
    # untouched and the presence of .old-assets identifies a moved figure set.
    if (stage / ".doc").exists():
        # Publish only the Markdown the plan staged: a truncated or altered stage stays journalled for the operator.
        if row.md_sha256 and _staged_digest(stage / ".doc", dest.suffix == ".zst") != row.md_sha256:
            raise FileNotFoundError(errno.ENOENT, "Staged Markdown changed", stage / ".doc")
        assets = dest.parent / (assets_stem(row.md_path) + "_assets")
        new = stage / assets.name
        backup = stage / ".old-assets"
        # Publish only the figures the plan staged: a damaged or altered stage stays journalled for the operator.
        if plan["figures"] and plan.get("figure_set"):
            if new.exists():
                staged = new
            elif backup.exists() or not plan["had_assets"]:
                staged = assets  # an earlier attempt already moved the staged figures into place (or there are none)
            else:
                staged = new  # nothing was staged and the old figures are untouched: the empty set
            if figure_set(staged) != plan["figure_set"]:
                raise FileNotFoundError(errno.ENOENT, "Staged figures changed", new)
        try:
            if plan["figures"]:
                if plan["had_assets"] and not backup.exists():
                    os.replace(assets, backup)
                try:
                    os.replace(new, assets)
                except FileNotFoundError:
                    pass  # no new figures, or an earlier attempt installed them: checked next
                # Commit the document only over exactly the staged figures (a lookup can be misreported).
                if plan.get("figure_set") and figure_set(assets) != plan["figure_set"]:
                    raise OSError(errno.EIO, f"The figures installed at {assets} are not the staged ones")
            os.replace(stage / ".doc", dest)
        except OSError as exc:
            try:
                committed = not _exists(stage / ".doc")  # a rename can succeed and still raise
            except OSError:
                committed = True  # unknown: leave everything in place; the replay checks and finishes it
            if committed:
                raise
            if plan["figures"] and (backup.exists() or not plan["had_assets"]):
                if assets.exists() and not new.exists():
                    assets.rename(new)
                if backup.exists():
                    backup.rename(assets)
            raise _RenameFailed(f"Cannot publish {row.md_path}. Check the destination and retry. {exc}") from exc
    else:
        # A lost stage file during replacement must not bind the new original
        # to the previous Markdown, which can still occupy the same path.
        # An earlier attempt may have renamed it into place: it must still be exactly the staged document.
        dest.stat()
        if row.md_sha256 and _staged_digest(dest, dest.suffix == ".zst") != row.md_sha256:
            raise FileNotFoundError(errno.ENOENT, "Missing staged Markdown", stage / ".doc")
        # The Markdown can be identical when only figures change, so the published figures must be the staged ones
        # too; otherwise the new row would describe figures that were lost with the stage.
        if plan["figures"] and plan.get("figure_set"):
            published = dest.parent / (assets_stem(row.md_path) + "_assets")
            if figure_set(published) != plan["figure_set"]:
                raise FileNotFoundError(errno.ENOENT, "Missing staged figures", stage / published.name)
    if dest.suffix != ".zst":
        atomic_write(plain_checksum(dest, row.md_path), file_hash(dest).encode())
    if old and old.md_path != row.md_path:
        prior = contained(md_root, old.md_path)
        # The old spelling's row goes only once the old file is confirmed gone; a misreported "not found" keeps
        # the plan journalled, and the next replay removes it.
        for path in ([plain_checksum(prior, old.md_path)] if prior.suffix != ".zst" else []) + [prior]:
            try:
                path.unlink()
            except FileNotFoundError as exc:
                _confirmed_missing(path, exc)
        rows.pop(old.md_path, None)
    rows[row.md_path] = row
    return stage


def figure_set(folder: Path) -> str:
    """One digest for the figures in a folder (names and bytes); an absent folder is the empty set."""
    files = sorted(folder.iterdir()) if _is_dir(folder) else []
    return sha256_hex("".join(f"{f.name}:{file_hash(f)}\n" for f in files if _is_file(f)).encode())


def keep_imported_figures(md_root: Path, raw_root: Path, rel_name: str, old: Meta, assets: Path, new: Path,
                          replacing: bool, marker: str) -> None:
    """Figures imported with Markdown exist only in md/, so a published one never changes silently: changing one
    needs --replace, which first archives every old figure beside the archived original. A published figure that
    is gone from disk (the stored Markdown still links it) can't be compared, so supplying it again counts as a
    change too."""
    present = sorted(assets.iterdir()) if _is_dir(assets) else []  # a missed folder would go unarchived
    changed = {f.name for f in present if not (new / f.name).is_file() or file_hash(new / f.name) != file_hash(f)}
    try:
        text = read_text_maybe_zst(contained(md_root, old.md_path), old)  # verified against its checksum
    except (OSError, ValueError):
        text = None  # the Markdown itself is missing or damaged, so it can't say what was published
    if text is None:
        # Without the stored Markdown, only the recorded image digest says which images were published.
        if marker != old.docling_version:
            changed |= {f.name for f in new.iterdir()} if new.is_dir() else {"(all figures)"}
    else:
        changed |= linked_figures(text, assets.name) - {f.name for f in present}
    changed = sorted(changed)
    if not changed:
        return  # unchanged, or a completed import that only adds figures
    if not replacing:
        raise ExistsError(f"Importing {rel_name} would change its published figure {changed[0]}. "
                          "To archive the old figures and replace them, pass --replace, or import it as a new version.")
    rel = clean_rel_name(f"{posixpath.dirname(old.raw_path[4:])}/{assets.name}/{old.docling_version}")
    check_names(archive_root(raw_root), rel)
    folder = contained(archive_root(raw_root), rel)
    for figure in present:
        dest = folder / figure.name
        digest = file_hash(figure)
        if not (dest.is_file() and file_hash(dest) == digest):
            folder.mkdir(parents=True, exist_ok=True)
            atomic_write(dest, figure, digest)


def prepare_archive(stack: ExitStack, raw_root: Path, old: Meta) -> tuple[Path, Path] | None:
    """Verify a prior archive or stage an immutable copy before publication."""
    rel = clean_rel_name(old.raw_path[4:])
    original = contained(raw_root, rel)
    check_names(archive_root(raw_root), rel)
    dest = contained(archive_root(raw_root), rel)
    if original.exists() and not original.is_file():
        raise ValueError(f"Invalid original {original}. Restore the file before replacing.")
    source = original
    if dest.is_file() and file_hash(dest) == old.raw_sha256:
        if not dest.stat().st_mode & 0o222:
            return None
        source = dest
    elif not original.is_file():
        raise FileNotFoundError(errno.ENOENT, "Missing original. Restore it from backup before replacing.", original)
    return stack.enter_context(staged_write(dest, source, old.raw_sha256)), dest


UNUSED_ORIGINALS = ".unused-originals.json"


def _note_unused(md_root: Path, rows: list[Meta]) -> None:
    """Add rolled-back plans' rows to md/.unused-originals.json before the journal stops naming them."""
    path = md_root / UNUSED_ORIGINALS
    listed = []
    try:
        listed = json.loads(path.read_bytes())
    except FileNotFoundError as exc:
        _confirmed_missing(path, exc)
    listed += [asdict(row) for row in rows if asdict(row) not in listed]
    atomic_write(path, json.dumps(listed).encode())


def _sweep_unused(md_root: Path, raw_root: Path, manifests, waiting) -> None:
    """Remove the originals listed in md/.unused-originals.json that no row and no journalled plan uses, then the
    list. Called under the writer lock once the journal is settled."""
    path = md_root / UNUSED_ORIGINALS
    try:
        rows = [Meta(**row) for row in json.loads(path.read_bytes())]
    except FileNotFoundError as exc:
        _confirmed_missing(path, exc)
        return
    except (ValueError, TypeError) as exc:
        print(f"Warning: Cannot read {path}, so unused originals stay in raw/. Remove the file once checked. {exc}",
              file=sys.stderr)
        return
    try:
        referenced = {Path(m.raw_path) for m in load_all_manifests(md_root, cached=manifests).values()}
    except (ValueError, OSError) as error:
        print(f"Cannot verify all references, so unused originals stay in raw/. Check the manifests. {error}",
              file=sys.stderr)
        return
    referenced |= {Path(p["row"]["raw_path"]) for p in waiting}
    kept = []
    for row in rows:
        if row.raw_path and Path(row.raw_path) not in referenced:
            try:
                _remove_unpublished_raw(raw_root, row)
            except OSError as exc:
                kept.append(asdict(row))
                print(f"Warning: Cannot remove the unused original {row.raw_path}. The next write retries. {exc}",
                      file=sys.stderr)
    if kept:
        atomic_write(path, json.dumps(kept).encode())
    else:
        path.unlink()


def _remove_unpublished_raw(raw_root: Path, row: Meta) -> None:
    """Delete the original of a plan that never published (nothing to archive: no row ever named it)."""
    rel = clean_rel_name(row.raw_path[4:])
    if not rel.startswith(f"{row.category}/{row.vendor}/{row.tool}/{row.version}-{row.raw_sha256[:12]}/"):
        return
    original = contained(raw_root, rel)
    if os.name == "nt" and _exists(original):
        original.chmod(0o600)
    try:
        original.unlink()
    except FileNotFoundError as exc:
        _confirmed_missing(original, exc)


def retire_raw(raw_root: Path, old: Meta) -> None:
    rel = clean_rel_name(old.raw_path[4:])
    original = contained(raw_root, rel)
    if not rel.startswith(f"{old.category}/{old.vendor}/{old.tool}/{old.version}-{old.raw_sha256[:12]}/"):
        return  # A legacy path can be shared across categories.
    if os.name == "nt" and _exists(original):
        original.chmod(0o600)
    try:
        original.unlink()
    except FileNotFoundError as exc:
        _confirmed_missing(original, exc)  # a misreported "not found" keeps the journal, and replay retries
    d = original.parent
    while d != raw_root:
        try:
            d.rmdir()
        except OSError:
            break
        d = d.parent


def _remove_stages(md: Path, protected: set[Path]) -> int:
    """Only visit version-level stages, under the publication lock after replay."""
    removed = 0
    for folder, dirs, _ in os.walk(md):
        parent = Path(folder)
        if len(parent.relative_to(md).parts) < 4:
            dirs[:] = [d for d in dirs if not is_hidden(d)]
            continue
        for name in dirs:
            if not re.fullmatch(r"\.ingest-stage\.(?:[a-z0-9_]{8}|[a-f0-9]{32})", name):
                continue
            stage = parent / name
            if stage in protected or stage.is_symlink():
                continue
            # Creation and transfer to the journal both require the writer lock.
            # Probe without creating files or modifying the previous owner's data.
            try:
                leader = contained(stage, ".batch").read_bytes().decode()
            except UnicodeDecodeError:
                raise ValueError(f"Invalid stage owner in {stage}. Stop writers and check the stage before retrying.") from None
            except FileNotFoundError:
                if _maybe_present(stage / ".batch"):
                    continue  # a share misreported it: the owner can't be established, so keep the stage
                leader = stage.relative_to(md).as_posix()
            except OSError:
                continue
            else:
                prefix, _, owner = leader.rpartition("/")
                if not re.fullmatch(r"\.ingest-stage\.[a-f0-9]{32}", owner) or len(prefix.split("/")) != 4:
                    raise ValueError(f"Invalid stage owner in {stage}. Stop writers and check the stage before retrying.")
                clean_rel_name(prefix)
            marker = contained(md, leader + "/.lock")
            try:
                with marker.open("r+b") as file:
                    _lock_file(file)
            except FileNotFoundError:
                if _maybe_present(marker):
                    continue  # a share misreported the lock: a live writer may hold it
                # Older stages and writers killed between mkdir and lock.
            except OSError:
                continue  # Busy, or ownership could not be established.
            try:
                shutil.rmtree(stage)
            except FileNotFoundError:
                continue  # The converter already discarded its failed stage.
            removed += 1
        dirs.clear()
    return removed


_LOCK_TEXT = re.compile(rb"( host=\S* pid=\d+ time=[0-9.e+-]+)?")


def _lock_text_ok(path: Path) -> bool:
    """A lock file holds only an owner line. On Windows another writer's lock makes its first byte (the space)
    unreadable once the file is open (the C runtime reports EACCES, without a winerror): check the text after it,
    as the busy message reads it."""
    with path.open("rb") as file:
        try:
            data = file.read()
        except PermissionError:
            if os.name != "nt":
                raise
            file.seek(1)
            data = b" " + file.read()
    return _LOCK_TEXT.fullmatch(data) is not None


def _only_leftovers(role: str, root: Path, held: bool = False) -> bool:
    """An unmarked root may hold only what an interrupted init or first add leaves behind, each checked by type and
    contents, never opened for writing: anything else may be someone's files."""
    for entry in root.iterdir():
        name, plain = entry.name, entry.is_file() and not entry.is_symlink()
        if re.fullmatch(r"\.stage-[0-9a-f]{32}", name):
            ok = plain
        elif name == (".ingest.lock" if role == "md" else ".owner.lock"):
            # The md lock this init holds is its own (and Windows refuses to read its locked byte).
            ok = plain and ((held and role == "md") or _lock_text_ok(entry))
        elif role == "md" and name == ".docrag-format":
            ok = plain and entry.read_bytes() == FORMAT
        elif role == "md" and name == ".claim.json":
            ok = plain
        else:
            ok = False
        if not ok:
            return False
    return True


def _refuse_foreign(roots: dict[str, Path], held: bool = False) -> None:
    for role, root in roots.items():
        if root.is_dir() and not (root / ".docrag-owner").exists() and not _only_leftovers(role, root, held):
            raise ValueError(f"{root} already holds files but no docrag store. Choose an empty folder for a new store; "
                             "on a new disk, use a folder inside it, not its top level (which holds lost+found).")


def init_store(md_root: Path, raw_root: Path, archive: Path) -> None:
    """Create an empty store, or confirm an existing one, so a server can start before the first document.
    The three paths are checked as given, before any link is followed or any file is opened for writing."""
    roots = {"md": md_root, "raw": raw_root, "archive": archive}
    with archive_directory(archive):
        separate_roots(md_root, raw_root)
        for root in roots.values():
            if root.is_symlink() and not root.exists():
                raise ValueError(f"{root} links to a missing folder. Mount or create it, then retry.")
            if not root.parent.is_dir():
                # Never make a store's parents: a missing parent is more likely an unmounted share than a new store.
                raise ValueError(f"{root.parent} does not exist. Mount or create it, then retry.")
            if root.exists() and not root.is_dir():
                raise ValueError(f"{root} is not a folder. Choose an empty folder for a new store.")
        _refuse_foreign(roots)
        for root in roots.values():
            root.mkdir(exist_ok=True)
        md, raw = real(md_root, strict=True), real(raw_root)
        validate_roots(md, raw)
        with Lock(md / ".ingest.lock"):
            # Again under the lock, just before the claim: a check that misread a share earlier cannot let a folder
            # with someone's files through.
            _refuse_foreign(roots, held=True)
            check_format(md)
            recover(md, raw)
            ownership(md, raw, claim=True)


def recover_add(md: Path, raw: Path) -> None:
    md, raw = real(md), real(raw)
    with Lock(md / ".ingest.lock"):
        check_format(md)
        recover(md, raw)
        _remove_stages(md, set())


def clean_stages(md_root: Path, raw_root: Path) -> int:
    """Offline maintenance only. Other hosts must also have stopped their writers."""
    md, raw = real(md_root, strict=True), real(raw_root)
    validate_roots(md, raw)
    if not (md / ".docrag-format").is_file():
        raise ValueError("Choose an existing 0.4.0 store before cleaning stages.")
    removed = 0
    with Lock(md / ".ingest.lock", wait_s=0):
        check_format(md)
        protected = set()
        recover(md, raw, protected=protected)
        ownership(md, raw, claim=True)
        removed += _remove_stages(md, protected)
        for root in (md, raw, archive_root(raw)):
            candidates = []
            for folder, dirs, files in os.walk(root):
                parent = Path(folder)
                parts = parent.relative_to(root).parts
                if root in (md, raw) and parts and not any(is_hidden(p) for p in parts):
                    pattern = r"[vV].*" if root == md else r"[vV].*-[0-9a-f]{12}"
                    if len(parts) < 4 or re.fullmatch(pattern, parts[3]):
                        candidates.append(parent)
                dirs[:] = [d for d in dirs if not d.startswith(".") or d in (".docrag-index", ".unmanifested")]
                for name in files:
                    if re.fullmatch(r"\.stage-[0-9a-f]{32}", name):
                        path = contained(root, (parent / name).relative_to(root).as_posix())
                        if os.name == "nt":
                            path.chmod(0o600)
                        path.unlink()
                        removed += 1
            for folder in reversed(candidates):
                if not any(folder.iterdir()):
                    folder.rmdir()
                    removed += 1
    return removed
