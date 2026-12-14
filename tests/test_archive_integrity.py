import gzip
import io
import json
import tarfile
import zipfile

import pytest
import zstandard

from conftest import add


@pytest.mark.parametrize("kind", ["zip", "zip-skipped", "gzip-bit", "gzip-cut", "zstd-cut", "zstd-bit",
                                  "gzip-header", "zstd-header", "gzip-end", "zstd-end"])
def test_damaged_archive_publishes_nothing(tmp_path, env, kind):
    members = [("first.md", b"good"), ("second.md", b"12 V")]
    if kind.startswith("zip"):
        archive = tmp_path / "docs.zip"
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in members:
                z.writestr(name if kind == "zip" or data == b"good" else "ignored.exe", data)
        packed = archive.read_bytes().replace(b"12 V", b"92 V")
    else:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
        raw = buf.getvalue()
        if kind.endswith("header"):
            raw = raw[:1100]
        if kind.endswith("end"):
            raw = raw[:2560]  # only one zero block
        if kind.startswith("gzip"):
            archive = tmp_path / "docs.tar.gz"
            packed = gzip.compress(raw, compresslevel=0)
            if kind.endswith("bit"):
                packed = packed.replace(b"12 V", b"92 V")
        else:
            archive = tmp_path / "docs.tar.zst"
            packed = zstandard.ZstdCompressor(write_checksum=True).compress(raw)
            if kind.endswith("bit"):
                packed = packed[:-1] + bytes([packed[-1] ^ 1])
        if kind.endswith("cut"):
            packed = packed[:-1]
    archive.write_bytes(packed)
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 1 and "Check the archive" in result.stderr, result.stderr
    assert json.loads(result.stdout)["results"] == []
    assert not (tmp_path / "raw").exists() and not (tmp_path / "md").exists()


def test_unsupported_mac_metadata(tmp_path, env):
    archive = tmp_path / "docs.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("docs/Icon\r", b"icon")
        z.writestr("docs/a.md", b"ok")
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 0 and len(json.loads(result.stdout)["results"]) == 1


@pytest.mark.parametrize("kind", ["gzip", "zstd"])
def test_complete_tar_across_compression_frames(tmp_path, env, kind):
    # A compressor can split a continuous TAR stream in the middle of a header.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in (("first.md", b"one"), ("nested/second.md", b"two" * 100000)):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    compress = gzip.compress if kind == "gzip" else zstandard.ZstdCompressor(write_checksum=True).compress
    archive = tmp_path / ("two.tar.gz" if kind == "gzip" else "two.tar.zst")
    data = buf.getvalue()
    archive.write_bytes(compress(data[:1200]) + compress(data[1200:]))
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)["results"]
    assert len(rows) == 2 and (tmp_path / rows[1]["raw_path"]).read_bytes() == b"two" * 100000


@pytest.mark.parametrize("names", [("doc/a.md", "doc/a.md"), ("doc/A.md", "doc/a.md"), ("ß.md", "ss.md")])
def test_duplicate_tar_paths_rejected_before_publication(tmp_path, env, names):
    archive = tmp_path / "dup.tar.gz"
    with tarfile.open(archive, "w:gz") as t:
        for name in names:
            entry = tarfile.TarInfo(name)
            entry.size = 1
            t.addfile(entry, io.BytesIO(b"x"))
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 1 and "retry" in result.stderr and "Errno" not in result.stderr
    assert not (tmp_path / "raw").exists() and json.loads(result.stdout)["results"] == []


def test_gzip_crc_precedes_damaged_tar_padding(tmp_path, env):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=0) as t:
        t.addfile(tarfile.TarInfo("a.md"))
    packed = bytearray(archive.read_bytes())
    packed[packed.index(b"a.md") + 1024] ^= 1  # second zero block
    archive.write_bytes(packed)
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 1 and "CRC" in result.stderr and "end marker" not in result.stderr
    assert not (tmp_path / "raw").exists()


def test_zip_case_collision_with_existing_file_is_preflighted(tmp_path, env):
    src = tmp_path / "A.md"
    src.write_text("original")
    assert add(tmp_path, [src], tmp_path, env, extra=["--name", "doc/A.md"]).returncode == 0
    archive = tmp_path / "case.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("before.md", "unrelated")
        z.writestr("doc/a.md", "different")
    result = add(tmp_path, [archive], tmp_path, env, extra=["--no-compress"])
    assert result.returncode == 1 and "case" in result.stderr and json.loads(result.stdout)["results"] == []
    assert not list((tmp_path / "md").rglob("before.md*"))


def test_zip_directories_count_toward_member_limit(tmp_path, monkeypatch):
    from docrag_ingest import cli

    monkeypatch.setattr(cli, "MAX_MEMBERS", 2)
    archive = tmp_path / "dirs.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a/", b"")
        z.writestr("b/", b"")
    assert cli._unpack(archive, "", tmp_path / "out") == []
    with zipfile.ZipFile(archive, "a") as z:
        z.writestr("c/", b"")
    with pytest.raises(ValueError, match="too large"):
        cli._unpack(archive, "", tmp_path / "out")


def test_large_zip_default_and_configured_limits(tmp_path, env):
    from conftest import write_cfg
    from docrag_ingest import cli

    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w") as z:
        # Count skipped entries too, without creating 20,001 files on disk.
        for i in range(20_000):
            z.writestr(f"{i}.bin", b"x")
        z.writestr("last.md", b"x")
    assert cli._unpack(archive, "", tmp_path / "out") == [("last.md", tmp_path / "out/last.md")]
    write_cfg(tmp_path, md=tmp_path / "md", extra="max_archive_files = 20000")
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 1 and "20,000 entries" in result.stderr and "Split" in result.stderr
    assert not (tmp_path / "md").exists()


def test_compression_ratio_and_byte_limits(tmp_path, env):
    from docrag_ingest import cli

    archive = tmp_path / "dense.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("dense.md", bytes(2**21))
    with pytest.raises(ValueError, match="compression ratio"):
        cli._unpack(archive, "", tmp_path / "out")
    with pytest.raises(ValueError, match="1 GB"):
        cli._check_limits(archive, 1, 1024**3 + 1, (5, 1))


@pytest.mark.parametrize("suffix", ["zip", "tar.gz"])
def test_space_checked_before_first_member(tmp_path, monkeypatch, suffix):
    from types import SimpleNamespace
    from docrag_ingest import cli
    archive = tmp_path / ("test." + suffix)
    if suffix == "zip":
        with zipfile.ZipFile(archive, "w") as z:
            for name in ("a.md", "b.md"):
                z.writestr(name, b"0123456789")
    else:
        with tarfile.open(archive, "w:gz") as t:
            for name in ("a.md", "b.md"):
                entry = tarfile.TarInfo(name)
                entry.size = 10
                t.addfile(entry, io.BytesIO(b"0123456789"))
    staging = tmp_path / "staging"
    staging.mkdir()
    free = (64 << 20) + 19

    def usage(path):
        assert path == staging
        return SimpleNamespace(free=free)

    monkeypatch.setattr(cli.shutil, "disk_usage", usage)
    with pytest.raises(ValueError, match="free space"):
        cli._unpack(archive, "", staging / "out")
    assert not list(staging.iterdir())
    free += 1
    assert len(cli._unpack(archive, "", staging / "out")) == 2


@pytest.mark.parametrize("low", ["staging", "md", "raw", "shared"])
def test_empty_members_need_free_inodes(tmp_path, env, monkeypatch, low):
    from types import SimpleNamespace
    from conftest import write_cfg
    from docrag_ingest import cli

    archive = tmp_path / "empty.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for i in range(36):
            z.writestr(f"{i}.md", b"")
    write_cfg(tmp_path, md=tmp_path / "md", extra="max_archive_files=40")
    for name in ("staging", "md", "raw"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(cli.shutil, "disk_usage", lambda path: SimpleNamespace(free=1 << 30))

    def capacity(path):
        # Shared device has room for either store alone, but not both plus staging.
        available = 200 if low == "shared" else (90 if path.name == low else 1000)
        return SimpleNamespace(f_files=1000, f_favail=available)

    monkeypatch.setattr(cli.os, "statvfs", capacity, raising=False)
    limits = cli._load_config(tmp_path / "docrag.toml")["max_archive_files"], 1
    with pytest.raises(ValueError, match="free inodes.*split the archive"):
        cli._collect([archive], None, tmp_path / "staging", [], limits, (tmp_path / "md", tmp_path / "raw"))
    for name in ("staging", "md", "raw"):
        assert not list((tmp_path / name).iterdir())


@pytest.mark.parametrize("reverse", [False, True])
def test_archive_file_folder_clash(tmp_path, env, reverse):
    archive = tmp_path / "docs.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for name in sorted(["x.md", "x.md/y.md"], reverse=reverse):
            z.writestr(name, "doc")
    result = add(tmp_path, [archive], tmp_path, env)
    assert result.returncode == 1 and "Rename one and repack" in result.stderr
    assert "Errno" not in result.stderr and not list(tmp_path.rglob("manifest.tsv"))
