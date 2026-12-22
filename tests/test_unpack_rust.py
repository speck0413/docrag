"""The archive unpacker (`docrag writer-unpack`) accepts and refuses the same archives as docrag 0.4's Python writer
(`cli._unpack`), with the same member names, files, warnings and messages: its answers are goldens
(tests/goldens/test_unpack_rust.json).

Every archive is built here, hostile ones included: zip slip, absolute and drive names, links and devices, bombs,
too many entries, too little space (an assumed free-space value on both sides), damaged streams."""

from __future__ import annotations

import bz2
import gzip
import io
import json
import lzma
import struct
import subprocess
import tarfile
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import zstandard

from conftest import RUST, png_bytes

ARCHIVE_ERROR = "Cannot unpack archive. Check the archive and retry."
DAMAGED = (gzip.BadGzipFile, zipfile.BadZipFile, tarfile.TarError, zstandard.ZstdError, zlib.error,
           lzma.LZMAError, EOFError)


# The Python writer's limits by default (MAX_MEMBERS, MAX_GB).
MAX_MEMBERS, MAX_GB = 1_000_000, 64


def python(monkeypatch, archive: Path, out: Path, prefix: str, limits, roots, free, inodes):
    """docrag 0.4's `cli._unpack`, in process: only while recording goldens."""
    from docrag_ingest import cli

    with monkeypatch.context() as m:
        if free is not None:
            m.setattr(cli.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
        if inodes is not None:
            m.setattr(cli.os, "statvfs", lambda path: SimpleNamespace(f_files=1000, f_favail=inodes), raising=False)
        warnings: list[str] = []
        try:
            members = cli._unpack(archive, prefix, out, limits, roots, {}, warnings)
        except DAMAGED as exc:
            return {"error": f"{ARCHIVE_ERROR} {exc}"}
        except ValueError as exc:
            return {"error": str(exc)}
    return {"members": [[rel, path.relative_to(out).as_posix()] for rel, path in members], "warnings": warnings}


def rust(archive: Path, out: Path, prefix: str, limits, roots, free, inodes):
    args = [str(RUST), "writer-unpack", str(archive), str(out), "--prefix", prefix,
            "--max-archive-files", str(limits[0]), "--max-unpacked-gb", str(limits[1])]
    args += [a for root in roots for a in ("--root", str(root))]
    if free is not None:
        args += ["--test-free-bytes", str(free)]
    if inodes is not None:
        args += ["--test-free-inodes", str(inodes)]
    r = subprocess.run(args, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    if r.returncode:
        assert r.returncode == 1 and r.stderr.startswith("docrag error: ") and "panicked" not in r.stderr, r.stderr
        return {"error": r.stderr.removeprefix("docrag error: ").rstrip("\n")}
    got = json.loads(r.stdout)
    got["members"] = [[rel, Path(path).relative_to(out).as_posix()] for rel, path in got["members"]]
    return got


def files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()) if folder.exists() else []


def same(golden, tmp_path: Path, monkeypatch, archive: Path, *, prefix: str = "", limits=(MAX_MEMBERS, MAX_GB),
         roots=(), free=None, inodes=None, detail: bool = True) -> dict:
    """Unpacks with docrag and asserts the Python writer's outcome (recorded, or run in its own folder while
    recording). Returns it."""
    def outcome(side: str, run) -> dict:
        base = tmp_path / side
        base.mkdir(parents=True, exist_ok=True)
        out = base / "out"
        result = run(archive, out, prefix, limits, roots, free, inodes)
        if "error" in result:
            result["error"] = result["error"].replace(str(base), "<staging>")
            if not detail and result["error"].startswith(ARCHIVE_ERROR):
                result["error"] = ARCHIVE_ERROR
        result["files"] = files(out)
        return result

    got = outcome("rs", rust)
    golden.check(got, lambda: outcome("py", lambda *a: python(monkeypatch, *a)))
    return got


def make_zip(path: Path, members, compression=zipfile.ZIP_STORED) -> Path:
    with zipfile.ZipFile(path, "w", compression=compression) as z:
        for member in members:
            name, data = member[:2]
            if len(member) == 3:  # a ZipInfo with attributes
                info = zipfile.ZipInfo(name)
                info.external_attr = member[2]
                info.compress_type = compression
                z.writestr(info, data)
            else:
                z.writestr(name, data)
    return path


def tar_bytes(members, fmt=tarfile.PAX_FORMAT) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as t:
        for m in members:
            if isinstance(m, tarfile.TarInfo):
                t.addfile(m)
                continue
            name, data = m
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def write_tar(path: Path, raw: bytes) -> Path:
    if path.name.endswith((".zst", ".tzst")):
        path.write_bytes(zstandard.ZstdCompressor(write_checksum=True).compress(raw))
    else:
        path.write_bytes(gzip.compress(raw))
    return path


def special(name: str, kind: bytes, link: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = link
    return info


def mixed_members():
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("inner.md", "never unpacked")
    return [("a.md", b"# A\n"), ("sub/b.PDF", b"%PDF-1.4 fake"), ("sub/fig.png", png_bytes()),
            ("notes.exe", b"MZ"), (".hidden/x.md", b"hidden"), ("sub/.DS_Store", b"\0"),
            ("nested.zip", inner.getvalue()), ("nested.tar.gz", gzip.compress(b"x")),
            ("deep/er/c.txt", b"text"), ("Icon\r", b"mac")]


# ----------------------------------------------------------------------------------------------------------------
# ZIP


@pytest.mark.parametrize("prefix", ["", "docs/v1/"])
def test_zip_members_names_and_skips(tmp_path, monkeypatch, prefix, golden):
    archive = make_zip(tmp_path / "Mixed.ZIP", [("sub/", b""), *mixed_members()], zipfile.ZIP_DEFLATED)
    got = same(golden, tmp_path, monkeypatch, archive, prefix=prefix)
    assert [m[0] for m in got["members"]] == [prefix + n for n in ("a.md", "deep/er/c.txt", "sub/b.PDF")]
    assert prefix + "sub/fig.png" in got["files"] and not any("nested" in f or "hidden" in f for f in got["files"])


@pytest.mark.parametrize("name", ["../evil.md", "a/../../evil.md", "/abs.md", "C:/abs.md", "C:rel.md",
                                  r"\\host\share\abs.md", "..\\evil.md", "ok/../x.md"])
def test_zip_slip_and_absolute_names(tmp_path, monkeypatch, name, golden):
    archive = make_zip(tmp_path / "slip.zip", [("fine.md", b"ok"), (name, b"bad")])
    got = same(golden, tmp_path, monkeypatch, archive)
    assert "invalid file name" in got["error"] and got["files"] == []


@pytest.mark.parametrize("name", ["a<b.md", "CON.md", "dir /x.md", "dir./x.md", "tab\there.md", "a//b.md"])
def test_zip_unportable_names(tmp_path, monkeypatch, name, golden):
    got = same(golden, tmp_path, monkeypatch, make_zip(tmp_path / "names.zip", [(name, b"x")]))
    assert "invalid file name" in got["error"]


def test_zip_symlink_is_skipped_with_a_warning(tmp_path, monkeypatch, golden):
    link = 0o120777 << 16
    archive = make_zip(tmp_path / "links.zip", [("link.md", b"/etc/passwd", link), ("real.md", b"ok")])
    got = same(golden, tmp_path, monkeypatch, archive)
    assert got["warnings"] == ["Skipped symbolic link link.md in links.zip."] and got["files"] == ["real.md"]


def test_zip_bomb_ratio(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "dense.zip", [("dense.md", bytes(2**21))], zipfile.ZIP_DEFLATED)
    assert "Unsafe compression ratio in dense.zip" in same(golden, tmp_path, monkeypatch, archive)["error"]


def test_zip_entry_limit_counts_folders_and_skipped_files(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "many.zip", [("a/", b""), ("b/", b""), ("x.bin", b"x"), ("last.md", b"x")])
    assert len(same(golden, tmp_path, monkeypatch, archive, limits=(4, 1))["members"]) == 1
    got = same(golden, tmp_path, monkeypatch, archive, limits=(3, 1))
    assert got["error"] == "many.zip is too large once unpacked. Split the archive and retry (limits: 3 entries, 1 GB)."


def patch_central(path: Path, index: int, **fields) -> None:
    """Overwrites fields of one central directory entry (and its local header where both have them)."""
    data = bytearray(path.read_bytes())
    pos = data.index(b"PK\x01\x02")
    for _ in range(index):
        n, e, c = struct.unpack_from("<3H", data, pos + 28)
        pos += 46 + n + e + c
    offsets = {"flags": (8, "<H", 6), "csize": (20, "<L", 18), "size": (24, "<L", 22), "offset": (42, "<L", None)}
    local = struct.unpack_from("<L", data, pos + 42)[0]
    for key, value in fields.items():
        at, fmt, local_at = offsets[key]
        struct.pack_into(fmt, data, pos + at, value)
        if local_at is not None:
            struct.pack_into(fmt, data, local + local_at, value)
    path.write_bytes(bytes(data))


def test_zip_declared_size_limit_before_any_file(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "big.zip", [("a.md", b"x" * 100), ("b.md", b"y")])
    patch_central(archive, 0, size=2**31 - 1, csize=2**30)
    got = same(golden, tmp_path, monkeypatch, archive, limits=(10, 1))
    assert "too large once unpacked" in got["error"] and "1 GB" in got["error"] and got["files"] == []


def test_zip_encrypted(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "secret.zip", [("a.md", b"x")])
    patch_central(archive, 0, flags=1)
    assert same(golden, tmp_path, monkeypatch, archive)["error"] == "Cannot unpack encrypted ZIP files. Decrypt the archive and retry."


def test_zip_damage(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "crc.zip", [("first.md", b"good"), ("ignored.exe", b"12 V")])
    archive.write_bytes(archive.read_bytes().replace(b"12 V", b"92 V"))
    got = same(golden, tmp_path, monkeypatch, archive)  # CRC of skipped members too
    assert got["error"] == f"{ARCHIVE_ERROR} Bad CRC-32 for file 'ignored.exe'"
    for name, data in [("broken.zip", b"broken"), ("empty.zip", b"")]:
        (tmp_path / name).write_bytes(data)
        assert same(golden, tmp_path, monkeypatch, tmp_path / name)["error"] == f"{ARCHIVE_ERROR} File is not a zip file"
    whole = make_zip(tmp_path / "cut.zip", [("a.md", b"x" * 1000)]).read_bytes()
    (tmp_path / "cut.zip").write_bytes(whole[:-30])
    assert same(golden, tmp_path, monkeypatch, tmp_path / "cut.zip")["error"].startswith(ARCHIVE_ERROR)


def test_zip_overlapping_entries(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "overlap.zip", [("a.md", b"x" * 100), ("b.md", b"y" * 100)])
    patch_central(archive, 0, csize=200)
    assert "Overlapped entries: 'a.md' (possible zip bomb)" in same(golden, tmp_path, monkeypatch, archive)["error"]


def test_zip_local_name_mismatch(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "names.zip", [("a.md", b"x")])
    data = archive.read_bytes()
    first = data.index(b"a.md")
    archive.write_bytes(data[:first] + b"b.md" + data[first + 4:])
    assert "File name in directory 'a.md' and header b'b.md' differ." in same(golden, tmp_path, monkeypatch, archive)["error"]


def test_zip_prepended_data_and_comment(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "sfx.zip", [("a.md", b"x")])
    with zipfile.ZipFile(archive, "a") as z:
        z.comment = b"a comment"
    archive.write_bytes(b"#!/bin/sh\nexit 0\n" + archive.read_bytes())
    assert same(golden, tmp_path, monkeypatch, archive)["files"] == ["a.md"]


def test_zip_name_encodings(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "enc.zip", [("caf\u00e9.md", b"utf8"), ("plain.md", b"cp437")])
    data = bytearray(archive.read_bytes())
    # Clear the UTF-8 flag of the first entry everywhere: its name then decodes as cp437.
    for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = data.index(sig)
        struct.pack_into("<H", data, pos + at, struct.unpack_from("<H", data, pos + at)[0] & ~0x800)
    archive.write_bytes(bytes(data))
    assert "caf\u251c\u2310.md" in same(golden, tmp_path, monkeypatch, archive)["files"]
    bad = make_zip(tmp_path / "bad.zip", [("caf\u00e9.md", b"x")])
    bad.write_bytes(bad.read_bytes().replace("caf\u00e9".encode(), b"caf\xff\xff"))
    assert "'utf-8' codec can't decode byte 0xff" in same(golden, tmp_path, monkeypatch, bad)["error"]


def test_zip_unicode_path_extra_field(tmp_path, monkeypatch, golden):
    archive = tmp_path / "upath.zip"
    raw_name = b"plain.md"
    unicode = "\u00fcber.md".encode()
    extra = struct.pack("<HHBL", 0x7075, 5 + len(unicode), 1, zlib.crc32(raw_name)) + unicode
    with zipfile.ZipFile(archive, "w") as z:
        info = zipfile.ZipInfo("plain.md")
        info.extra = extra
        z.writestr(info, b"x")
    # The golden is recorded with Python 3.12 or later, whose zipfile reads the Unicode path field.
    assert same(golden, tmp_path, monkeypatch, archive)["files"] == ["\u00fcber.md"]


def test_zip_duplicates_and_file_folder_clash(tmp_path, monkeypatch, golden):
    with pytest.warns(UserWarning):
        dup = make_zip(tmp_path / "dup.zip", [("a.md", b"1"), ("a.md", b"2")])
    assert same(golden, tmp_path, monkeypatch, dup)["error"] == "Duplicate archive member a.md in dup.zip. Rename or remove it and retry."
    for order in (["x.md", "x.md/y.md"], ["x.md/y.md", "x.md"]):
        clash = make_zip(tmp_path / "clash.zip", [(n, b"doc") for n in order])
        got = same(golden, tmp_path, monkeypatch, clash)
        assert got["error"] == "A file and folder share a name in clash.zip at x.md. Rename one and repack the archive." \
            or got["error"].startswith("A file and folder share a name in clash.zip at x.md/y.md")
        for side in ("py", "rs"):
            for p in sorted((tmp_path / side).rglob("*"), reverse=True):
                p.unlink() if p.is_file() else p.rmdir()


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_zip_bzip2_and_lzma_members(tmp_path, monkeypatch, method, golden):
    text = b"# Title\n" + b"line of text\n" * 5000
    archive = make_zip(tmp_path / "methods.zip", [("a.md", text), ("sub/b.txt", b"short")], method)
    assert same(golden, tmp_path, monkeypatch, archive)["files"] == ["a.md", "sub/b.txt"]
    assert (tmp_path / "rs" / "out" / "a.md").read_bytes() == text
    data = bytearray(archive.read_bytes())
    data[data.index(b"a.md") + 4 + 60] ^= 0x55  # inside the compressed data
    archive.write_bytes(bytes(data))
    assert same(golden, tmp_path / "damaged", monkeypatch, archive, detail=False)["error"] == ARCHIVE_ERROR


def test_zip_unsupported_method(tmp_path, monkeypatch, golden):
    archive = make_zip(tmp_path / "method.zip", [("a.md", b"x")])
    data = bytearray(archive.read_bytes())
    for sig, at in ((b"PK\x03\x04", 8), (b"PK\x01\x02", 10)):
        struct.pack_into("<H", data, data.index(sig) + at, 9)  # deflate64: neither side supports it
    archive.write_bytes(bytes(data))
    assert same(golden, tmp_path, monkeypatch, archive)["error"] == f"{ARCHIVE_ERROR} That compression method is not supported"


# ----------------------------------------------------------------------------------------------------------------
# TAR (.tar.gz and .tar.zst)

SUFFIXES = ["tar.gz", "tgz", "tar.zst", "tzst"]


@pytest.mark.parametrize("suffix", SUFFIXES)
def test_tar_members_links_and_devices(tmp_path, monkeypatch, suffix, golden):
    raw = tar_bytes([special("sub", tarfile.DIRTYPE), *mixed_members(),
                     special("sub/link.md", tarfile.SYMTYPE, "../../etc/passwd"),
                     special("sub/hard.md", tarfile.LNKTYPE, "a.md"),
                     special("fifo.md", tarfile.FIFOTYPE), special("tty.md", tarfile.CHRTYPE),
                     special("disk.md", tarfile.BLKTYPE)])
    got = same(golden, tmp_path, monkeypatch, write_tar(tmp_path / f"t.{suffix}", raw), prefix="p/")
    assert [m[0] for m in got["members"]] == ["p/a.md", "p/deep/er/c.txt", "p/sub/b.PDF"]
    assert got["warnings"] == [f"Skipped symbolic link sub/link.md in t.{suffix}.",
                               f"Skipped hard link sub/hard.md in t.{suffix}."]


@pytest.mark.parametrize("fmt", [tarfile.GNU_FORMAT, tarfile.PAX_FORMAT, tarfile.USTAR_FORMAT])
def test_tar_long_names(tmp_path, monkeypatch, fmt, golden):
    long = "/".join(["folder-" + "x" * 40] * 3) + "/document.md"
    raw = tar_bytes([(long, b"long"), special(long.rsplit("/", 1)[0] + "/dir/", tarfile.DIRTYPE)], fmt)
    got = same(golden, tmp_path, monkeypatch, write_tar(tmp_path / "long.tar.gz", raw))
    assert got["members"] == [[long, long]]


def test_tar_pax_path_and_size_override(tmp_path, monkeypatch, golden):
    info = tarfile.TarInfo("short.md")
    info.size = 3
    info.pax_headers = {"path": "renamed/by/pax.md//"}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        t.addfile(info, io.BytesIO(b"abc"))
        g = tarfile.TarInfo("global")
        g.type = tarfile.XGLTYPE
        g.pax_headers = {"comment": "global header"}
        t.addfile(g)
        after = tarfile.TarInfo("after.md")
        after.size = 1
        t.addfile(after, io.BytesIO(b"z"))
    got = same(golden, tmp_path, monkeypatch, write_tar(tmp_path / "pax.tar.gz", buf.getvalue()))
    assert got["files"] == ["after.md", "renamed/by/pax.md"]


def raw_header(typ: bytes, data: bytes = b"", size: int | None = None, name: str = "././@LongLink") -> bytes:
    """One TAR header block of type `typ` declaring `size` (default: the data's), then the data, padded."""
    info = tarfile.TarInfo(name)
    info.size = len(data) if size is None else size
    block = bytearray(info.tobuf(tarfile.USTAR_FORMAT))
    block[156:157] = typ
    block[148:156] = b"%06o\0 " % (sum(block[:148]) + 256 + sum(block[156:]))
    return bytes(block) + data + bytes(-len(data) % 512)


def pax_record(key: str, value: str) -> bytes:
    body = f" {key}={value}\n".encode()
    n = len(body) + 1
    while len(str(n)) + len(body) != n:
        n += 1
    return str(n).encode() + body


@pytest.mark.parametrize("case", ["long-name", "pax", "chain", "globals", "chain-at-limit"])
def test_tar_metadata_is_bounded_before_buffering(tmp_path, monkeypatch, case, golden):
    """GNU long names and PAX headers are bounded in size and count before either writer buffers them, and a chain
    of them is read without recursion."""
    member = tar_bytes([("a.md", b"text")], tarfile.USTAR_FORMAT)[:1024]
    if case == "long-name":  # declares 2 MiB and holds nothing: refused before the read
        raw = raw_header(b"L", size=2 << 20)
    elif case == "pax":
        raw = raw_header(b"x", size=(1 << 20) + 1)
    elif case.startswith("chain"):
        raw = raw_header(b"L", b"long/name.md\0") * (32 if case == "chain-at-limit" else 33) + member
    else:  # global headers adding up past 1 MiB, each well under it
        raw = b"".join(raw_header(b"g", pax_record(f"docrag.k{i}", "v" * 600_000)) + member for i in range(2))
    got = same(golden, tmp_path, monkeypatch, write_tar(tmp_path / "meta.tar.gz", raw + bytes(1024)))
    expected = {"long-name": "TAR long names and PAX headers are limited to 1 MiB each.",
                "pax": "TAR long names and PAX headers are limited to 1 MiB each.",
                "chain": "More than 32 TAR long-name or PAX headers precede one member.",
                "globals": "TAR global PAX headers are limited to 1 MiB in all."}
    if case == "chain-at-limit":
        assert got["files"] == ["long/name.md"]
    else:
        assert expected[case] in got["error"] and "Repack the archive and retry." in got["error"], got


@pytest.mark.parametrize("name", ["../evil.md", "/abs.md", "C:/abs.md", "a/../../evil.md"])
def test_tar_slip(tmp_path, monkeypatch, name, golden):
    got = same(golden, tmp_path, monkeypatch, write_tar(tmp_path / "slip.tar.zst", tar_bytes([("ok.md", b"1"), (name, b"2")])))
    assert "invalid file name" in got["error"] and got["files"] == []


def test_tar_non_utf8_name(tmp_path, monkeypatch, golden):
    raw = tar_bytes([("caf\u00e9.md", b"x")], tarfile.GNU_FORMAT).replace("caf\u00e9".encode(), b"caf\xff\xfe")
    raw = bytearray(raw)
    raw[148:156] = b"%06o\0 " % (sum(raw[:148]) + 256 + sum(raw[156:512]))
    got = same(golden, tmp_path, monkeypatch, write_tar(tmp_path / "latin.tar.gz", bytes(raw)))
    assert got["error"] == "The name 'caf\\udcff\\udcfe.md' is not valid UTF-8. Rename it and retry."


def test_tar_bomb_ratio_and_limits(tmp_path, monkeypatch, golden):
    bomb = write_tar(tmp_path / "bomb.tar.zst", tar_bytes([("zeros.md", bytes(2**21))]))
    assert "Unsafe compression ratio in bomb.tar.zst" in same(golden, tmp_path, monkeypatch, bomb)["error"]
    many = write_tar(tmp_path / "many.tar.gz", tar_bytes([special("d", tarfile.DIRTYPE), ("a.md", b"1"), ("b.md", b"2")]))
    assert len(same(golden, tmp_path, monkeypatch, many, limits=(3, 1))["members"]) == 2
    assert "limits: 2 entries, 1 GB" in same(golden, tmp_path, monkeypatch, many, limits=(2, 1))["error"]


def test_tar_duplicates(tmp_path, monkeypatch, golden):
    raw = tar_bytes([("doc/a.md", b"1"), ("doc/a.md", b"2")])
    got = same(golden, tmp_path, monkeypatch, write_tar(tmp_path / "dup.tar.gz", raw))
    assert got["error"].startswith("Duplicate archive member doc/a.md in dup.tar.gz")


@pytest.mark.parametrize("kind", ["gzip-bit", "gzip-cut", "zstd-cut", "zstd-bit", "gzip-header", "zstd-header",
                                  "gzip-end", "zstd-end", "gzip-trailing", "zstd-trailing", "gzip-empty",
                                  "zstd-empty", "gzip-garbage", "zstd-garbage", "gzip-bad-later-header"])
def test_tar_damage(tmp_path, monkeypatch, kind, golden):
    raw = tar_bytes([("first.md", b"good"), ("second.md", b"12 V")], tarfile.USTAR_FORMAT)
    if kind.endswith("header"):
        raw = raw[:1100]
    if kind.endswith("end"):
        raw = raw[:2560]  # one zero block
    if kind.endswith("trailing"):
        raw += b"junk"
    if kind.endswith("later-header"):
        raw = raw[:1024] + bytes(4096)  # second header replaced: a bad header followed by zeros
        raw = raw[:1024] + b"x" * 100 + raw[1124:]
    gz = kind.startswith("gzip")
    archive = tmp_path / ("docs.tar.gz" if gz else "docs.tar.zst")
    packed = gzip.compress(raw, compresslevel=0) if gz else zstandard.ZstdCompressor(write_checksum=True).compress(raw)
    if kind.endswith("bit"):
        packed = packed.replace(b"12 V", b"92 V") if gz else packed[:-1] + bytes([packed[-1] ^ 1])
    if kind.endswith("cut"):
        packed = packed[:-1]
    if kind.endswith("empty"):
        packed = b""
    if kind.endswith("garbage"):
        packed = b"broken"
    archive.write_bytes(packed)
    got = same(golden, tmp_path, monkeypatch, archive)
    assert got["error"].startswith(ARCHIVE_ERROR) and got["files"] == []


def test_gzip_crc_precedes_damaged_padding(tmp_path, monkeypatch, golden):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=0) as t:
        t.addfile(tarfile.TarInfo("a.md"))
    packed = bytearray(archive.read_bytes())
    packed[packed.index(b"a.md") + 1024] ^= 1  # second zero block
    archive.write_bytes(packed)
    assert "CRC check failed" in same(golden, tmp_path, monkeypatch, archive)["error"]


@pytest.mark.parametrize("kind", ["gzip", "zstd"])
def test_tar_across_compression_frames_and_padding(tmp_path, monkeypatch, kind, golden):
    raw = tar_bytes([("first.md", b"one"), ("nested/second.md", b"two" * 100000)])
    compress = gzip.compress if kind == "gzip" else zstandard.ZstdCompressor(write_checksum=True).compress
    archive = tmp_path / ("two.tar.gz" if kind == "gzip" else "two.tar.zst")
    archive.write_bytes(compress(raw[:1200]) + compress(raw[1200:]) + (bytes(7) if kind == "gzip" else b""))
    assert len(same(golden, tmp_path, monkeypatch, archive)["members"]) == 2


def test_tar_sparse_members_are_refused(tmp_path):
    header = bytearray(tar_bytes([("holes.md", b"")], tarfile.GNU_FORMAT)[:512])
    header[156:157] = b"S"
    header[148:156] = b"%06o\0 " % (sum(header[:148]) + 256 + sum(header[156:]))
    archive = write_tar(tmp_path / "sparse.tar.gz", bytes(header) + bytes(1024))
    got = rust(archive, tmp_path / "out", "", (MAX_MEMBERS, MAX_GB), (), None, None)
    assert got["error"] == "Cannot unpack sparse files from TAR archives. Repack the archive without sparse files and retry."


# ----------------------------------------------------------------------------------------------------------------
# Space and inodes


@pytest.mark.parametrize("suffix", ["zip", "tar.gz"])
def test_space_checked_before_first_member(tmp_path, monkeypatch, suffix, golden):
    members = [("a.md", b"0123456789"), ("b.md", b"0123456789")]
    archive = make_zip(tmp_path / "t.zip", members) if suffix == "zip" else write_tar(tmp_path / "t.tar.gz", tar_bytes(members))
    got = same(golden, tmp_path, monkeypatch, archive, free=(64 << 20) + 19)
    assert got["error"] == (f"Not enough free space to unpack {archive.name}. Free at least 67,108,884 bytes in total "
                            "on <staging> or split the archive and retry.") and got["files"] == []
    assert len(same(golden, tmp_path, monkeypatch, archive, free=(64 << 20) + 20)["members"]) == 2


@pytest.mark.parametrize("available", [100, 263, 264, 1000])
def test_inodes_for_staging_and_store(tmp_path, monkeypatch, available, golden):
    archive = make_zip(tmp_path / "empty.zip", [(f"d/{i}.md", b"") for i in range(20)])
    roots = (tmp_path / "md", tmp_path / "raw")
    for root in roots:
        root.mkdir()
    got = same(golden, tmp_path, monkeypatch, archive, roots=roots, free=1 << 30, inodes=available)
    # 40 entries (each file and its folder): staging 40 + md 80 + raw 80 on one device, each plus 10% (64 at least).
    assert ("error" in got) == (available < 264), got


# Below, docrag departs from 0.4 on purpose: 0.4 had these faults too, so there is no golden to compare with.


def unpacked(tmp_path, archive, limits=(MAX_MEMBERS, MAX_GB)) -> dict:
    return rust(archive, tmp_path / "out", "", limits, (), None, None)


def test_tar_padding_counts_towards_the_limits(tmp_path):
    """Zeros after the end marker are unpacked data: 0.4 read any amount of them (32 GiB from a 1 MB archive)."""
    raw = tar_bytes([("a.md", b"text")])
    zeros = bytes(1 << 26)
    packer = zstandard.ZstdCompressor(level=1).compressobj()
    data = packer.compress(raw) + b"".join(packer.compress(zeros) for _ in range(20)) + packer.flush()
    (tmp_path / "pad.tar.zst").write_bytes(data)  # 1.25 GiB of padding in about 40 KB
    got = unpacked(tmp_path, tmp_path / "pad.tar.zst")
    assert got.get("error", "").startswith("Unsafe compression ratio in pad.tar.zst"), got
    assert files(tmp_path / "out") == []  # found before the first file is written
    # The padding `tar` writes (to its record size) is fine.
    fine = write_tar(tmp_path / "fine.tar.gz", raw + bytes(1 << 19))
    assert unpacked(tmp_path, fine)["members"] == [["a.md", "a.md"]]


def test_tar_many_global_pax_keywords_take_no_time(tmp_path):
    """Each global header was merged keyword by keyword against all before it, and copied for every member: 775 KB of
    archive took 40 s."""
    import time

    keywords = b"".join(pax_record(f"k{i:06}", "") for i in range(70_000))
    member = tar_bytes([("a.md", b"text")], tarfile.USTAR_FORMAT)[:1024]
    raw = raw_header(b"g", keywords) * 8 + member + bytes(1024)
    start = time.monotonic()
    assert unpacked(tmp_path, write_tar(tmp_path / "keys.tar.gz", raw))["members"] == [["a.md", "a.md"]]
    assert time.monotonic() - start < 20
    # One global path would name every member after it.
    long = raw_header(b"g", pax_record("path", "x" * 70_000)) + member + bytes(1024)
    assert "global PAX header names every member" in unpacked(tmp_path, write_tar(tmp_path / "path.tar.gz", long))["error"]


def test_a_member_name_too_long_for_the_disk_is_named(tmp_path):
    """0.4 gave the system's error alone; docrag 0.5.0 not even the path."""
    long = "n" * 300 + ".md"
    for archive in (make_zip(tmp_path / "long.zip", [("sub/" + long, "x")]),
                    write_tar(tmp_path / "long.tar.gz", tar_bytes([("sub/" + long, b"x")]))):
        error = unpacked(tmp_path, archive)["error"]
        assert error.startswith("The name of archive member sub/nnnn") and "too long to store" in error, error
        assert archive.name in error and "Shorten it, repack the archive and retry." in error and len(error) < 400
