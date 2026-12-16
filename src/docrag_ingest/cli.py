"""docrag-ingest: add documents to a docrag store and build its search index.

Reads `[paths]` and `search` from the same docrag.toml as the `docrag` client; flags override it.
The Rust `docrag ingest` command runs this (locally, or on the server in server mode) and relies on:
  stdout  {"results": [...]} as JSON (sorted keys)
  exit 0  done, 3 a version exists with different content (pass --replace), 1 any other error
"""

from __future__ import annotations

import argparse
import errno
import gzip
import ntpath
import json
import lzma
import os
import shutil
import signal
import stat
import sys
import tempfile
import tarfile
import tomllib
import zipfile
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import zstandard

from . import __version__, store


def _load_config(path: Path | None) -> dict[str, Any]:
    path = path or (Path(os.environ["DOCRAG_CONFIG"]) if os.getenv("DOCRAG_CONFIG") else None)
    p = path or Path("docrag.toml")
    try:
        with p.open("rb") as f:
            cfg = tomllib.load(f)
        validate_config(cfg)
        if "docmill_binary" in cfg:
            cfg["docmill_binary"] = str(p.absolute().parent / cfg["docmill_binary"])
        for section in [cfg.get("paths", {}), *cfg.get("sources", [])]:
            for key in ("md_dir", "raw_dir", "archive_dir"):
                if section.get(key):
                    section[key] = str(p.absolute().parent / section[key])
        return cfg
    except FileNotFoundError:
        if path is None:
            return {}
        raise ValueError(f"{p} not found. Set DOCRAG_CONFIG to the configuration file.") from None
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{p}: {e}") from None


def validate_config(cfg: dict) -> None:
    def check(obj, allowed):
        if not isinstance(obj, dict):
            raise ValueError(f"Use a table with these keys: {allowed}.")
        for key in ("md_dir", "raw_dir", "archive_dir", "server_url", "url"):
            if isinstance(obj.get(key), str) and not obj[key].strip():
                kind = "URL" if key in ("url", "server_url") else "path"
                raise ValueError(f"Set {key} to a non-empty {kind}.")
        unknown = sorted(set(obj).difference(allowed.split()))
        if unknown:
            raise ValueError(f"Unknown or misplaced configuration key '{unknown[0]}'. Use one of {allowed}.")

    globals_ = "mode server_url allow_upload search max_upload_mb max_archive_files max_unpacked_gb max_conversions conversion_timeout_secs ingest_command"
    check(cfg, f"paths {globals_} sources categories warn_unscoped_docs allow_originals github_token_env github_base_url converter docmill_binary exporter indexer writer")
    if cfg.get("converter", "docling") not in ("docling", "docmill"):
        raise ValueError("Set converter to docling or docmill.")
    if cfg.get("exporter", "python") not in ("python", "rust"):
        raise ValueError("Set exporter to python or rust.")
    # Two keys share the name `writer`: the writer program above [paths], local writes inside it (engine.rs says the
    # same).
    if isinstance(cfg.get("writer"), bool):
        raise ValueError('writer above [paths] chooses the writer program: set it to "python" or "rust". To allow '
                         "local writes beside other sources, put writer = true in [paths] beside md_dir.")
    paths_writer = cfg.get("paths", {}).get("writer", False) if isinstance(cfg.get("paths"), dict) else False
    if not isinstance(paths_writer, bool):
        raise ValueError("writer in [paths] allows local writes beside other sources: set it to true or false. To "
                         'choose the Rust writer, put writer = "rust" above [paths] with the other global keys.')
    if cfg.get("writer", "python") not in ("python", "rust"):
        raise ValueError("Set writer to python or rust.")
    if cfg.get("indexer", "python") not in ("python", "rust"):
        raise ValueError("Set indexer to python or rust.")
    for key in ("github_token_env", "github_base_url", "docmill_binary"):
        if key in cfg and (not isinstance(cfg[key], str) or not cfg[key].strip()):
            raise ValueError(f"Set {key} to a nonempty string.")
    paths = cfg.get("paths")
    if isinstance(paths, dict):
        for key in globals_.split():
            if key in paths:
                if key in cfg:
                    raise ValueError(f"Duplicate {key}. Keep only the global value above [paths].")
                print(f"Deprecated {key} under [paths]. Move {key} above [paths].", file=sys.stderr)
                cfg[key] = paths.pop(key)

    def validate_scope(obj):
        values = obj.get("paths", [])
        if not isinstance(values, list):
            raise ValueError("Set paths to an array of store paths.")
        for value in values:
            if not isinstance(value, str) or not value.strip() or "," in value or "//" in value or "\\" in value:
                raise ValueError(f"Invalid path {value!r}. Use one slash-separated store path per entry in paths.")
            path = value.removeprefix("./").removeprefix("/").removesuffix("/")
            if path not in ("", "."):
                for part in path.split("/"):
                    if part != "*":
                        try:
                            store.clean_rel_name(part)
                        except ValueError:
                            raise ValueError(f"Invalid path {value!r}. Use slash-separated names or * for one segment.") from None
        if type(obj.get("supplemental", False)) is not bool:
            raise ValueError("Set supplemental to true or false.")

    categories = cfg.get("categories", [])
    try:
        if not isinstance(categories, list) or any(
                not isinstance(v, str) or "/" in store.clean_rel_name(v) for v in categories):
            raise ValueError
    except ValueError:
        raise ValueError("Set categories to a list of portable single-component names.") from None
    grants = cfg.get("allow_originals", [])
    if not isinstance(grants, list) or any(not isinstance(v, str) or v.count("/") != 2
                                           or store.clean_rel_name(v) != v for v in grants):
        raise ValueError("Set allow_originals to exact category/vendor/tool names.")
    threshold = cfg.get("warn_unscoped_docs", 50000)
    if type(threshold) is not int or not 0 <= threshold < 2**63:
        raise ValueError("Set warn_unscoped_docs to a nonnegative integer.")
    check(cfg.get("paths", {}), "md_dir raw_dir archive_dir paths supplemental writer")
    validate_scope(cfg.get("paths", {}))
    if not all(isinstance(v, str) for k, v in cfg.get("paths", {}).items() if k in ("md_dir", "raw_dir", "archive_dir")):
        raise ValueError("Use strings for the store paths.")
    command = cfg.get("ingest_command", [])
    if not isinstance(command, list) or not all(isinstance(v, str) for v in command):
        raise ValueError("Set ingest_command to an array of strings.")
    for key in ("allow_upload", "search"):
        if type(cfg.get(key, False)) is not bool:
            raise ValueError(f"Set {key} to true or false.")
    for key in ("max_upload_mb", "max_archive_files", "max_unpacked_gb", "max_conversions", "conversion_timeout_secs"):
        if type(cfg.get(key, 1)) is not int or not 0 < cfg.get(key, 1) <= (2**64 - 1) // (1024**3 if key == "max_unpacked_gb" else 1048576):
            raise ValueError(f"Set {key} to a positive integer within range.")
    if cfg.get("max_conversions", 4) > 256:
        raise ValueError("Choose at most 256 conversion slots.")
    if cfg.get("mode", "standalone") not in ("standalone", "remote"):
        raise ValueError("Set mode to standalone or remote.")
    names = set()
    sources = cfg.get("sources", [])
    if not isinstance(sources, list):
        raise ValueError("Use [[sources]] for each source.")

    paths = cfg.get("paths", {})
    if type(paths.get("writer", False)) is not bool or ("writer" in paths and not paths.get("md_dir")):
        raise ValueError("Set writer to true or false alongside md_dir in [paths].")
    remote = cfg.get("mode") == "remote" or "server_url" in cfg
    if sum((remote, bool(sources), any(k in paths for k in ("md_dir", "raw_dir", "archive_dir")))) > 1 and not paths.get("writer"):
        raise ValueError("Keep only one store configuration or set writer = true beside md_dir in [paths] for local writes.")

    def remote_url(url):
        return isinstance(url, str) and url.startswith(("http://", "https://")) and url.split("://", 1)[1].strip("/ ")

    if remote and not remote_url(cfg.get("server_url")):
        raise ValueError("Set server_url for remote mode.")
    for i, src in enumerate(sources, 1):
        check(src, "name type md_dir raw_dir archive_dir url paths supplemental")
        if "url" in src and src.get("type") != "remote":
            raise ValueError('Add type = "remote" to the source with url.')
        if src.get("type") == "remote" and any(k in src for k in ("md_dir", "raw_dir", "archive_dir")):
            raise ValueError("Remove md_dir, raw_dir and archive_dir from remote sources.")
        validate_scope(src)
        if src.get("type", "local") == "local" and "md_dir" not in src:
            raise ValueError("Set md_dir to a non-empty path for every local source.")
        if not all(isinstance(v, str) for k, v in src.items() if k in ("name", "type", "md_dir", "raw_dir", "archive_dir", "url")):
            raise ValueError("Use strings for the source settings.")
        name = src.get("name") or f"source-{i}"
        if any(c in ",:" or c.isspace() for c in name):
            raise ValueError("Choose a source name without commas, colons or whitespace.")
        if "/" in store.clean_rel_name(name) or name in names:
            raise ValueError("Choose unique single-component source names.")
        names.add(name)
        if src.get("type", "local") not in ("local", "remote") or (src.get("type") == "remote" and not remote_url(src.get("url"))):
            raise ValueError("Choose local or remote sources and supply each remote URL.")


def _store_paths(cfg, md, raw, archive) -> tuple[Path, Path, Path]:
    paths = cfg.get("paths", {})
    sources = cfg.get("sources", [])
    if sources and not paths.get("writer"):
        if len(sources) == 1:
            paths = sources[0]
        elif md is None:
            raise ValueError("Choose one destination with --md, --raw and --archive or a single-source config.")

    def resolve(key, override):
        value = paths.get(key + "_dir") if override is None else override
        if not value or not value.strip():
            raise ValueError(f"Set {key}_dir to a non-empty path in docrag.toml (--config or DOCRAG_CONFIG) "
                             f"or pass --{key} with a non-empty path.")
        return Path(value)

    return resolve("md", md), resolve("raw", raw), resolve("archive", archive)


MAX_MEMBERS = 1_000_000
MAX_GB = 64
MAX_RATIO = 1000


ARCHIVE_SUFFIXES = store.ARCHIVE_SUFFIXES


def is_archive(name: str) -> bool:
    return name.lower().endswith(ARCHIVE_SUFFIXES)


class _StrictTarInfo(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, buf, encoding, errors):
        # TarFile.next otherwise treats malformed later headers as end of archive.
        try:
            return super().frombuf(buf, encoding, errors)
        except (tarfile.InvalidHeaderError, tarfile.TruncatedHeaderError, tarfile.EmptyHeaderError) as exc:
            raise tarfile.ReadError("Invalid or missing TAR header.") from exc

    @classmethod
    def _frombuf(cls, buf, *args, **kwargs):
        # Newer tarfile versions read headers through _frombuf, bypassing frombuf.
        try:
            return super()._frombuf(buf, *args, **kwargs)
        except (tarfile.InvalidHeaderError, tarfile.TruncatedHeaderError, tarfile.EmptyHeaderError) as exc:
            raise tarfile.ReadError("Invalid or missing TAR header.") from exc

    # tarfile buffers a GNU long name or PAX header whole and recurses into the header after it, before the member
    # limits see a member: bound both (the Rust writer checks the same).
    def _proc_gnulong(self, archive):
        return self._proc_metadata(super()._proc_gnulong, archive)

    def _proc_pax(self, archive):
        result = self._proc_metadata(super()._proc_pax, archive)
        if self.type == tarfile.XGLTYPE and sum(
                len(k.encode("utf-8", "surrogateescape")) + len(v.encode("utf-8", "surrogateescape"))
                for k, v in archive.pax_headers.items()) > _MAX_TAR_METADATA:
            raise tarfile.ReadError(f"TAR global PAX headers are limited to {_MAX_TAR_METADATA >> 20} MiB in all. "
                                    "Repack the archive and retry.")
        return result

    def _proc_metadata(self, proc, archive):
        if self.size > _MAX_TAR_METADATA:
            raise tarfile.ReadError(f"TAR long names and PAX headers are limited to {_MAX_TAR_METADATA >> 20} MiB "
                                    "each. Repack the archive and retry.")
        depth = getattr(archive, "_docrag_chain", 0)
        if depth >= _MAX_TAR_CHAIN:
            raise tarfile.ReadError(f"More than {_MAX_TAR_CHAIN} TAR long-name or PAX headers precede one member. "
                                    "Repack the archive and retry.")
        archive._docrag_chain = depth + 1
        try:
            return proc(archive)
        finally:
            archive._docrag_chain = depth


# The largest GNU long-name or PAX header and the most global PAX data kept, and the most such headers before one
# member (MAX_TAR_METADATA and MAX_TAR_CHAIN in rust/src/writer/unpack.rs).
_MAX_TAR_METADATA = 1 << 20
_MAX_TAR_CHAIN = 32


class _ZstdReader:
    """stream_reader accepts truncated frames. Check each frame's EOF explicitly."""

    def __init__(self, raw):
        self.raw = raw
        self.decoder = zstandard.ZstdDecompressor().decompressobj()
        self.pending = b""

    def read(self, size):
        while not self.pending:
            # Bound compressed input per call even for highly compressible data.
            data = self.decoder.unused_data or self.raw.read(256)
            if not data:
                if not self.decoder.eof:
                    raise EOFError("Incomplete zstd frame.")
                return b""
            if self.decoder.eof:
                self.decoder = zstandard.ZstdDecompressor().decompressobj()
            self.pending = memoryview(self.decoder.decompress(data))
        result, self.pending = self.pending[:size], self.pending[size:]
        return bytes(result)


def _check_member_name(name: str, apath: Path) -> str:
    """An archive entry's relative name; absolute names, drives and parent references are refused."""
    rel = name.replace("\\", "/").removeprefix("./")
    if ntpath.splitdrive(rel)[0] or rel.startswith("/") or ".." in rel.split("/"):
        raise ValueError(f"invalid file name: {name} (in {apath.name}). Repack with relative names without parent references.")
    return rel


def _members(apath: Path, limits, *, headers_only=False, warnings=None):
    """Exhaust and verify the complete archive during collection, before publication."""
    low = apath.name.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(apath) as z:
            members = z.infolist()
            total = 0
            _check_limits(apath, len(members), total, limits)
            for i in members:
                if i.flag_bits & 1:
                    raise ValueError("Cannot unpack encrypted ZIP files. Decrypt the archive and retry.")
                if i.file_size > MAX_RATIO * max(1, i.compress_size):
                    raise ValueError(f"Unsafe compression ratio in {apath.name}. Repack with less compression and retry.")
                total += i.file_size
                _check_limits(apath, len(members), total, limits)
                if headers_only:
                    yield i.filename, i.file_size, None
                    continue
                try:
                    member = z.open(i)
                except RuntimeError as exc:
                    raise zipfile.BadZipFile(str(exc)) from exc
                with member:
                    if stat.S_ISLNK(i.external_attr >> 16):
                        if warnings is not None:
                            warnings.append(f"Skipped symbolic link {i.filename} in {apath.name}.")
                    elif not i.is_dir():
                        yield i.filename, i.file_size, lambda member=member: member
                    # ZIP checks CRC only when read to completion, including skipped files.
                    if not member.closed:
                        while member.read(65536):
                            pass
        return
    zstd = low.endswith((".tar.zst", ".tzst"))
    with (apath.open("rb") if zstd else gzip.open(apath, "rb")) as raw:
        stream = _ZstdReader(raw) if zstd else raw
        with tarfile.open(fileobj=stream, mode="r|", tarinfo=_StrictTarInfo, encoding="utf-8", errors="surrogateescape") as t:
            total = 0
            packed = apath.stat().st_size
            for count, m in enumerate(t, 1):
                total += m.size
                _check_limits(apath, count, total, limits)
                if total > max(1024**2, packed * MAX_RATIO):
                    raise ValueError(f"Unsafe compression ratio in {apath.name}. Repack with less compression and retry.")
                if headers_only:
                    yield m.name, m.size, None
                elif (m.issym() or m.islnk()) and warnings is not None:
                    kind = "symbolic" if m.issym() else "hard"
                    warnings.append(f"Skipped {kind} link {m.name} in {apath.name}.")
                elif m.isfile():
                    yield m.name, m.size, lambda m=m: t.extractfile(m)
            # The iterator consumed one zero block. Require the second and drain
            # through all padding to force gzip CRC/length and zstd checksum checks.
            error = "" if t.fileobj.read(512) == bytes(512) else "Incomplete TAR end marker."
            while padding := t.fileobj.read(65536):
                if len(padding) % 512 or padding.strip(b"\0"):
                    error = error or "Invalid trailing TAR data."
            if error:
                raise tarfile.ReadError(error)


def _check_limits(apath, count, total, limits):
    files, gb = limits
    if count > files or total > gb * 1024**3:
        raise ValueError(f"{apath.name} is too large once unpacked. Split the archive and retry "
                         f"(limits: {files:,} entries, {gb} GB).")


def _check_inodes(staging, roots, entries, reserved):
    if not hasattr(os, "statvfs"):
        return
    # Extraction and publication overlap. Combine charges on shared devices and
    # retain store reservations across archives until the batch is published.
    needed = reserved.copy()
    for i, directory in enumerate((staging, *roots)):
        parent = next(p for p in (directory, *directory.parents) if p.exists())
        device = parent.stat().st_dev
        # Each stored file can also need a Markdown stage or a raw hash directory.
        charge = entries if i == 0 else 2 * entries
        needed[device] = needed.get(device, 0) + charge
        info = os.statvfs(parent)
        required = needed[device] + max(64, (needed[device] + 9) // 10)
        if info.f_files and 0 <= info.f_favail < required:
            raise ValueError(f"Not enough free inodes on {parent}. Free at least {required:,} inodes "
                             "in total or split the archive and retry.")
    # Previously extracted files already count against the next statvfs reading.
    needed[staging.stat().st_dev] -= entries
    reserved.update(needed)


def _unpack(apath: Path, prefix: str, into: Path, limits=None, roots=(), reserved=None, warnings=None) -> list[tuple[str, Path]]:
    """Count all entries, including unsupported files, before skipping them."""
    limits = limits or (MAX_MEMBERS, MAX_GB)
    out: list[tuple[str, Path]] = []
    # TAR sizes are interleaved with payloads. Scan the bounded stream once before
    # creating any files, then reapply the limits during extraction.
    expanded = entries = 0
    for name, size, _ in _members(apath, limits, headers_only=True):
        store.check_utf8(name)
        _check_member_name(name, apath)  # every entry, directories and links included
        expanded += size
        # Include implicit parent directories, even if the archive omitted them.
        entries += 1 + (prefix + name.replace("\\", "/")).count("/")
    staging = next(p for p in (into, *into.parents) if p.exists())
    required = expanded + max(64 << 20, (expanded + 9) // 10)
    if shutil.disk_usage(staging).free < required:
        raise ValueError(f"Not enough free space to unpack {apath.name}. Free at least {required:,} bytes "
                         f"in total on {staging} or split the archive and retry.")
    _check_inodes(staging, roots, entries, reserved if reserved is not None else {})
    for fname, size, open_member in _members(apath, limits, warnings=warnings):
        rel = _check_member_name(fname, apath)
        if any(p.startswith(".") for p in rel.split("/")):
            continue
        if store.ext_lower(rel) not in store.INGEST_EXTS + store.IMAGE_EXTS:
            continue  # unsupported types and hidden files such as .DS_Store
        store.clean_rel_name(rel)
        rel = store.clean_rel_name(f"{prefix}{rel}")
        dest = store.contained(into, rel)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_dir():
                raise IsADirectoryError
            with open_member() as src, dest.open("xb") as dst:
                shutil.copyfileobj(src, dst)
                if dst.tell() != size:
                    raise ValueError(f"Incorrect member size in {apath.name}. Repack the archive and retry.")
        except (FileExistsError, NotADirectoryError, IsADirectoryError):
            if not dest.is_file():
                raise ValueError(f"A file and folder share a name in {apath.name} at {rel}. "
                                 "Rename one and repack the archive.") from None
            raise ValueError(f"Duplicate archive member {rel} in {apath.name}. Rename or remove it and retry.") from None
        except RuntimeError as exc:
            raise ValueError(f"Cannot unpack {apath.name}. Check the archive and retry. {exc}") from None
        except OSError as exc:
            if exc.errno is not None:
                raise
            # Python 3.11's zipfile reports damaged LZMA data as a bare OSError ("Invalid data stream").
            raise zipfile.BadZipFile(str(exc)) from exc
        if store.ext_lower(rel) in store.INGEST_EXTS:
            out.append((rel, dest))
    return sorted(out)


def _collect(paths: list[Path], name: str | None, unzip_dir: Path, errors: list[OSError], limits=None, roots=(), warnings=None) -> list[tuple[str, Path]]:
    if name is not None and (len(paths) != 1 or not paths[0].is_file()):
        raise ValueError("--name needs exactly one file. Check the file path or omit --name for folders and batches.")
    out: list[tuple[str, Path]] = []
    reserved = {}
    archive_ids = iter(range(sys.maxsize))
    if name is not None:
        store.check_utf8(name)
    for p in paths:
        store.check_utf8(p.name)
        if p.is_file() and is_archive(p.name):
            rel = name or p.name
            out.extend(_unpack(p, rel.rsplit("/", 1)[0] + "/" if "/" in rel else "", unzip_dir / str(next(archive_ids)), limits, roots, reserved, warnings))
        elif p.is_file():
            out.append((name or p.name, p))
        elif p.is_dir():
            if roots:
                store.check_input_folder(p, *roots)
            found = []
            for d, dirs, files in os.walk(p, onerror=errors.append):
                dirs[:] = sorted(x for x in dirs if not store.is_hidden(x) and not (Path(d) / x).is_symlink())
                for fn in files:
                    if store.is_hidden(fn):
                        continue
                    f = Path(d) / fn
                    wanted = store.ext_lower(fn) in store.INGEST_EXTS or is_archive(fn)
                    try:
                        mode = os.lstat(f).st_mode
                    except FileNotFoundError:
                        if wanted and store._maybe_present(f):  # listed, then "not found": never skip it silently
                            raise OSError(errno.EIO, f"Could not read {f} while scanning {p}, so nothing was "
                                                     "added. Check the storage and retry.") from None
                        continue  # removed since the listing
                    if stat.S_ISDIR(mode):  # os.walk lists a folder as a file when it can't read its type
                        raise OSError(errno.EIO, f"Could not tell that {f} is a folder while scanning {p}, so "
                                                 "nothing was added. Check the storage and retry.")
                    if wanted and stat.S_ISREG(mode):  # symlinks and special files are never imported
                        found.append((f.relative_to(p).as_posix(), f))
            for rel, f in sorted(found):
                store.check_utf8(rel)
                if is_archive(rel):
                    out.extend(_unpack(f, rel.rsplit("/", 1)[0] + "/" if "/" in rel else "", unzip_dir / str(next(archive_ids)), limits, roots, reserved, warnings))
                else:
                    out.append((rel, f))
        else:
            raise ValueError(f"File or folder not found: {p}. Check the path and retry.")
    return out


def _naming_inputs(files: list[tuple[str, Path]]) -> list[str]:
    """Interactive local handoff sends one file at a time. Only inspect sibling names."""
    names = [rel for rel, _ in files]
    if len(files) != 1:
        return names
    rel, src = files[0]
    if src.name != Path(rel).name or store.ext_lower(rel) in store.TEXT_EXTS:
        return names
    base = store.md_name_for(src.name, False)
    try:
        for other in src.parent.iterdir():
            if (other != src and store.ext_lower(other.name) in store.INGEST_EXTS
                    and store.md_name_for(other.name, False) == base
                    and not other.is_symlink() and other.is_file()):
                names.append(Path(rel).with_name(other.name).as_posix())
                break
    except PermissionError:
        # A named file can be readable even if its directory cannot be listed.
        pass
    return names


def _common(p: argparse.ArgumentParser, *, needs_version: bool) -> None:
    p.add_argument("--md", help="Override md_dir in the selected store")
    p.add_argument("--raw", help="Override raw_dir in the selected store")
    p.add_argument("--category", default="docs")
    p.add_argument("--vendor", required=True)
    p.add_argument("--tool", required=True)
    if needs_version:
        p.add_argument("--version", dest="doc_version", help="Version label, e.g. 1.0 or revB")
    p.add_argument("--no-compress", action="store_true", help="Store plain .md instead of .md.zst")
    p.add_argument("--converter", choices=("docling", "docmill"), help="Override the configured document converter")
    p.add_argument("--ocr", action="store_true", help="OCR scanned PDFs")
    p.add_argument("--caption-url", default="", help="Optional: OpenAI-compatible vision model URL for figure captions (off unless given)")
    p.add_argument("--caption-model", default="", help="Vision model name for figure captions")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--index", dest="index", action="store_true", default=None, help="Refresh the search index")
    g.add_argument("--no-index", dest="index", action="store_false", help="Do not touch the search index")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="docrag-ingest", description="Add documents to a docrag store")
    config_help = "docrag.toml (default: DOCRAG_CONFIG or ./docrag.toml if present)"
    ap.add_argument("--config", action="append", type=Path, help=config_help)
    ap.add_argument("--version", action="version", version=f"docrag-ingest {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p = sub.add_parser("add", help="Add files, folders or archives (.zip, .tar.gz, .tar.zst) of PDF, DOCX, PPTX, XLSX, HTML, CSV, MD, TXT")
    p.add_argument("paths", nargs="*", type=Path)
    p.add_argument("--from-github", metavar="OWNER/REPO")
    p.add_argument("--ref")
    p.add_argument("--path", action="append", default=[], metavar="SUBFOLDER")
    p.add_argument("--name", help="Store a single file under this relative name")
    p.add_argument("--reconvert", action="store_true", help="Regenerate Markdown and figures even for unchanged originals")
    p.add_argument("--not-latest", action="store_true", help="Add as an older version, not the latest")
    p.add_argument("--replace", action="store_true",
                   help="Replace a version that exists with different content (the old original is archived)")
    # Hidden: docrag's Rust syncs (rust/src/sync/mod.rs) hand over one file with its name and provenance.
    for flag in ("--markdown-name", "--source-url", "--source-version", "--image-root"):
        p.add_argument(flag, default="", help=argparse.SUPPRESS)
    p.add_argument("--graph-identity", nargs=2, metavar=("DRIVE", "ITEM"), help=argparse.SUPPRESS)
    _common(p, needs_version=True)

    p = sub.add_parser("init", help="Create an empty store (or confirm an existing one), so a server can start before the first document")
    p.add_argument("--md", help="Override md_dir in the selected store")
    p.add_argument("--raw", help="Override raw_dir in the selected store")

    p = sub.add_parser("clean-stages", help="Remove abandoned stages only after stopping all writers on every host")
    p.add_argument("--md", help="Override md_dir in the selected store")
    p.add_argument("--raw", help="Override raw_dir in the selected store")

    p = sub.add_parser("index", help="Build or refresh the search index of the whole store")
    p.add_argument("--md", help="Override md_dir in the selected store")
    p.add_argument("--raw", help="Override raw_dir in the selected store")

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
    for command in sub.choices.values():
        # Preserve a value already parsed by the root parser.
        command.add_argument("--archive", help="Directory for replaced originals")
        command.add_argument("--config", dest="command_config", metavar="CONFIG", action="append", type=Path, help=config_help)
    return ap


def _emit(obj: Any, output=None) -> None:
    json.dump(obj, output or sys.stdout, indent=2, sort_keys=True)
    print(file=output, flush=True)


def run(argv: list[str], *, process=False) -> int:
    args = build_parser().parse_args(argv)
    configs = (args.config or []) + (args.command_config or [])
    if len(configs) > 1:
        raise ValueError("Pass --config only once.")
    if args.cmd != "add":
        return _run(args, configs)

    # Defer shutdown while a group is publishing so the journal and progress
    # report agree. During conversion unwind the active stage immediately.
    stopping = None
    publishing = False

    def stop_writer(signum, frame):
        nonlocal stopping
        stopping = KeyboardInterrupt()
        if not publishing:
            raise stopping

    def flush(batch, prepared, results):
        nonlocal publishing
        publishing = True
        try:
            completed = prepared
            try:
                if batch:
                    batch.finish()
            except store.BatchChanged:
                completed = []
                raise
            except Exception:
                completed = [r for r in prepared if r["status"] == "already_ingested" or r["path"] in batch.confirmed]
                raise
            finally:
                results.extend(completed)
                if os.getenv("DOCRAG_REPORT_PROGRESS") == "1":
                    for result in completed:
                        print("docrag-ingest result:", json.dumps(result), file=sys.stderr, flush=True)
        finally:
            publishing = False
        if stopping:
            raise stopping

    signals = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    previous = {sig: signal.signal(sig, stop_writer) for sig in signals}
    try:
        if process:
            # Keep fd 1 redirected through interpreter shutdown, including buffered
            # native writes and loggers that captured stdout before conversion.
            with os.fdopen(os.dup(1), "w", encoding="utf-8") as output:
                os.dup2(2, 1)
                return _run(args, configs, flush, output)
        return _run(args, configs, flush, sys.stdout)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _run(args, configs, flush=None, output=None):
    cfg = _load_config(configs[0] if configs else None)
    md, raw, archive = _store_paths(cfg, args.md, args.raw, args.archive)
    with store.archive_directory(archive):
        return _execute(args, cfg, md, raw, flush, output, archive)


def _execute(args, cfg, md, raw, flush, output, archive=None):
    categories = cfg.get("categories", store.CATEGORIES)
    if hasattr(args, "category") and args.category not in categories:
        raise ValueError(f"Unknown category '{args.category}'. Configured categories: {', '.join(categories) or 'none'}. "
                         "Pass --category with a configured name or add it to categories above [paths] in docrag.toml.")
    if args.cmd == "index":
        from . import search

        if not md.is_dir():
            raise ValueError(f"Store not found at {md}. Check md_dir or pass --md with an existing store.")
        store.validate_roots(md, raw)
        with store.Lock(md / ".ingest.lock"):
            store.check_format(md)
            store.recover(md.resolve(), raw.resolve())
        rebuilt, fresh = search.index_store(md, cfg.get("indexer", "python"))
        _emit({"indexed": rebuilt, "up_to_date": fresh})
        return 0

    if args.cmd == "init":
        store.init_store(md, raw, archive)
        _emit({"store": str(md.resolve())}, output)
        return 0

    if args.cmd == "clean-stages":
        _emit({"removed": store.clean_stages(md, raw)})
        pending = md / ".pending.json"
        if pending.exists() or store._maybe_present(pending):
            print("A publication remains journalled, so readers still refuse the store. Fix the problems reported "
                  "above and run docrag-ingest clean-stages again.", file=sys.stderr)
            return 1
        return 0
    store.validate_roots(md, raw)
    index = bool(cfg.get("search", False)) if args.index is None else args.index
    if bool(args.caption_url) != bool(args.caption_model):
        raise ValueError("Pass --caption-url and --caption-model together.")
    converter = args.converter or cfg.get("converter", "docling")
    if converter == "docmill" and args.ocr:
        raise ValueError("--ocr is for --converter docling. docmill runs its own OCR on pages without a text layer.")
    kw = dict(index=index, converter=converter, docmill_binary=cfg.get("docmill_binary", "docmill"),
              ocr=args.ocr, caption_url=args.caption_url, caption_model=args.caption_model,
              exporter=cfg.get("exporter", "python"), indexer=cfg.get("indexer", "python"))
    if kw["exporter"] == "rust" and args.caption_url:
        raise ValueError('Figure captions need exporter = "python". Drop --caption-url or the exporter setting.')
    if getattr(args, "caption_url", ""):
        try:
            import openai  # noqa: F401
        except ImportError:
            raise ValueError("figure captions need the captions extra: install the bundled wheel with [captions]") from None
    if args.cmd == "add":
        from .ingest import ingest_path, refresh_indexes

        if args.from_github:
            if args.paths or args.name:
                raise ValueError("Omit local files and --name when using --from-github.")
        elif args.ref or args.path or not args.paths or not args.doc_version:
            raise ValueError("Supply input paths and --version, or use --from-github with optional --ref and --path.")
        handed = args.markdown_name or args.source_url or args.source_version or args.image_root or args.graph_identity
        if handed and (args.from_github or len(args.paths) != 1 or not args.name or not args.paths[0].is_file()):
            raise ValueError("Hand over exactly one file with --name when passing a name or provenance.")
        o = store.IngestOpts(category=args.category, vendor=args.vendor, tool=args.tool, version=args.doc_version,
                             is_latest=not args.not_latest, replace=args.replace, reconvert=args.reconvert, compress=not args.no_compress)
        with tempfile.TemporaryDirectory(prefix="docrag-unzip-") as td:
            results = []
            warnings = []
            files = []
            current = "the add"
            kw["index"] = False
            try:
                if args.from_github:
                    from . import github
                    files, prefix, commit, paths, o.version = github.checkout(Path(td) / "repo", args, cfg, warnings)
                    rows = store.history(md, raw, o.category, o.vendor, o.tool)
                    warnings.extend(github.removed(rows, files, prefix, paths))
                store.check_opts(o)
                errors = []
                limits = (cfg.get("max_archive_files", MAX_MEMBERS), cfg.get("max_unpacked_gb", MAX_GB))
                if not args.from_github:
                    files = _collect(args.paths, args.name, Path(td), errors, limits, (md, raw), warnings)
                files = [(rel.replace("\\", "/"), path) for rel, path in files]
                if len({rel for rel, _ in files}) != len(files):
                    raise ValueError("Duplicate input paths. Rename one file or remove repeated inputs and retry.")
                inputs = _naming_inputs(files) if args.name and not o.replace else [rel for rel, _ in files]

                def publish(batch):
                    nonlocal current
                    if batch:
                        names = batch.names
                    else:
                        rows = store.history(md, raw, o.category, o.vendor, o.tool)
                        names = store.markdown_names(inputs, rows, version=o.version, replace_single=o.replace)
                    while len(results) < len(files):
                        start = len(results)
                        interval = batch.interval if batch else 1
                        prepared = []
                        try:
                            for rel, path in files[start:start + interval]:
                                current = rel
                                opts = replace(o, markdown_name=args.markdown_name or names[rel], batch=batch,
                                               graph_identity=tuple(args.graph_identity) if args.graph_identity else None)
                                extra = github.provenance(prefix, commit, rel) if args.from_github else {}
                                if args.source_url or args.source_version:
                                    extra = dict(source_url=args.source_url, source_version=args.source_version)
                                if store.ext_lower(rel) == "md":
                                    # A single file has no accompanying assets, even if --name has subfolders.
                                    if path in args.paths:
                                        root = Path(args.image_root) if args.image_root else None
                                    elif path.is_relative_to(td):
                                        root = Path(td) / path.relative_to(td).parts[0]
                                    else:
                                        root = next((p for p in args.paths if p / rel == path), None)
                                    extra.update(image_root=root, warnings=[])
                                res = ingest_path(md, raw, rel, path, opts, **extra, **kw)
                                if extra.get("warnings"):  # this file's image warnings go on its own result
                                    res.setdefault("warnings", []).extend(extra["warnings"])
                                prepared.append(res)
                        finally:
                            try:
                                flush(batch, prepared, results)
                            except Exception:
                                if batch:
                                    failed = [r["path"] for r in prepared
                                              if r["status"] == "ingested" and r["path"] not in batch.confirmed]
                                    current = ", ".join(failed) or "the add"
                                raise

                if files:
                    store.recover_add(md, raw)
                if len(files) > 1:
                    # Retry a stale snapshot once. Under sustained contention, make
                    # progress one document at a time with individual locked checks.
                    for attempt in range(2):
                        try:
                            publish(store.PublicationBatch(md, raw, o, inputs))
                            break
                        except store.BatchChanged:
                            continue
                    else:
                        publish(None)
                elif files:
                    publish(None)
                if errors:
                    raise ValueError("Folder scan incomplete. Check permissions and retry. " + " | ".join(map(str, errors)))
                if not files and not warnings:
                    warnings.append("Found no supported files to add. Supported types: "
                                    + ", ".join(f".{e}" for e in store.INGEST_EXTS) + " and their archives.")
            except KeyboardInterrupt:
                published = sum(r["status"] == "ingested" for r in results)
                print(f"Add interrupted. Published {published} of {len(files)} files. "
                      "Rerunning the same command skips files already in the store.", file=sys.stderr)
                return 1
            except Exception as exc:
                if not files:
                    raise
                reason = str(exc) or type(exc).__name__
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    reason = f"The disk holding {exc.filename or md} is full. Free space and retry."
                elif isinstance(exc, PermissionError):
                    reason = f"Writers need write access to md/, raw/ and archive/. Check permissions for {exc.filename or current} and retry. {exc}"
                kind = OSError if isinstance(exc, OSError) else ValueError
                if isinstance(exc, store.ExistsError):
                    kind = store.ExistsError
                published = sum(r["status"] == "ingested" for r in results)
                message = f"Could not finish {current}. {reason.rstrip('.')}."
                if len(files) > 1:
                    message += (f" Published {published} of {len(files)} files. "
                                "Rerunning the same command skips files already in the store.")
                raise kind(" ".join(message.splitlines())) from None
            finally:
                if index:
                    refresh_indexes(md, results, kw["indexer"])
                if warnings:
                    if results:  # batch warnings first, then the document's own
                        results[0]["warnings"] = warnings + results[0].get("warnings", [])
                    else:
                        results.append({"status": "skipped", "warnings": warnings})
                _emit({"results": results}, output)
        return 0

    from . import sharepoint

    common = dict(md_root=md, raw_root=raw, category=args.category, vendor=args.vendor, tool=args.tool,
                  compress=not args.no_compress, **kw)
    if args.cmd == "onedrive":
        result = sharepoint.sync_onedrive_folder(args.folder, debounce_minutes=args.debounce_minutes,
                                                 source_url_base=args.source_url_base, **common)
    else:
        token = sharepoint.device_code_login(args.tenant_id, args.client_id, md)
        result = sharepoint.pull_from_sharepoint(args.url, token=token, backfill=not args.no_backfill, **common)
    _emit(result)
    if result["errors"] or result["conflicts"]:
        print("Sync incomplete. Check errors and conflicts in the results and retry.", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    # Model-loading progress bars on stderr are noise for callers that read our errors there.
    os.environ.setdefault("TQDM_DISABLE", "1")  # (not HF_HUB_DISABLE_PROGRESS_BARS: it makes index warn)
    try:
        return run(list(sys.argv[1:] if argv is None else argv), process=argv is None)
    except KeyboardInterrupt:
        print("Add interrupted. Rerun the command to skip published files.", file=sys.stderr)
        return 1
    except store.ExistsError as exc:
        print(f"docrag-ingest error: {exc}", file=sys.stderr)
        return store.EXIT_EXISTS
    except (gzip.BadGzipFile, zipfile.BadZipFile, tarfile.TarError, zstandard.ZstdError, zlib.error,
            lzma.LZMAError, EOFError) as exc:
        print(f"docrag-ingest error: Cannot unpack archive. Check the archive and retry. {exc}", file=sys.stderr)
        return 1
    except PermissionError as exc:
        print(f"docrag-ingest error: Writers need write access to md/, raw/ and archive/. "
              f"Check permissions for {exc.filename or 'the requested path'} and retry.", file=sys.stderr)
        return 1
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            print(f"docrag-ingest error: The disk holding {exc.filename or 'the store'} is full. Free space and retry.", file=sys.stderr)
        else:
            print(f"docrag-ingest error: {exc}", file=sys.stderr)
        return 1
    except (ValueError, ImportError) as exc:
        print(f"docrag-ingest error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
