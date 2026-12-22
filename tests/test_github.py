"""Git fixtures live entirely in a temporary bare repository. fast-import runs with core.protectNTFS and
core.ignorecase off: Git for Windows enables both, which would reject or merge the fixtures' non-portable names."""
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import docrag, ingest, write_cfg


def test_github_import(tmp_path, env):
    remote = tmp_path / "host/org/manual.git"
    remote.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))

    def git(*args, data=None):
        return subprocess.run(["git", *args], cwd=remote, env=clean, check=True,
                              input=data and data.encode(), capture_output=True).stdout.decode().strip()

    git("init", "--bare", "-b", "main")
    git("-c", "core.protectNTFS=false", "-c", "core.ignorecase=false", "fast-import", data="""commit refs/heads/main
mark :1
committer Fixture <test@example.invalid> 1000000000 +0000
data 3
one
M 100644 inline docs/a.md
data 5
hello
M 100644 inline docs/v2: notes.md
data 3
bad
M 100644 inline docs/x.bin
data 3
bin
M 100644 inline other/extra.txt
data 5
extra
M 100644 inline root.md
data 4
root

reset refs/tags/2.0
from :1

commit refs/heads/main
committer Fixture <test@example.invalid> 1000000001 +0000
data 3
two
from :1
D docs/a.md
M 100644 inline docs/b.md
data 5
world

done
""")
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md", allow_upload=True,
                    extra=f'github_base_url="{remote.parents[1].as_uri()}"\ngithub_token_env="TEST_GIT_SECRET"')
    secret = "never-store-this-token"
    env = dict(env, TEST_GIT_SECRET=secret)
    args = ["--from-github", "org/manual", "--vendor", "v", "--tool", "t"]

    def run(*extra, rust=False):
        proc = (docrag if rust else ingest)(["ingest" if rust else "add", *args, *extra], cfg, env)
        assert secret not in proc.stdout + proc.stderr
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)["results"]

    tagged = ["--path", "docs", "--ref", "2.0", "--version", "ignored"]
    row, = run(*tagged)
    assert row["path"] == "docs/v/t/v2.0/docs/a.md.zst" and "Skipped 2" in str(row) and "non-portable" in str(row)
    assert run(*tagged)[0]["status"] == "already_ingested"
    rows = run("--path", "docs", "--path", "other", rust=True)
    assert len(rows) == 2 and "Removed upstream: docs/a.md" in str(rows)
    sha = git("rev-parse", "HEAD")
    path = f"docs/v/t/v{sha[:7]}/docs/b.md.zst"
    stat = json.loads(docrag(["stat", path], cfg, env).stdout)[0]
    assert stat["source_version"] == sha and stat["source_url"].endswith(f"/org/manual/blob/{sha}/docs/b.md")
    assert len(run("--ref", sha, "--version", "3")) == 3
    assert len(run("--ref", "main", "--version", "4")) == 3
    failed = ingest(["add", *args, "--ref", "missing"], cfg, env)
    assert failed.returncode and secret not in failed.stdout + failed.stderr
    settings = cfg / "docrag.toml"
    settings.write_text("max_archive_files=1\n" + settings.read_text())
    too_many = ingest(["add", *args], cfg, env)
    assert too_many.returncode and "Narrow --path" in too_many.stderr
    assert not any(secret.encode() in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())


def recording_git(tmp_path, env, real: bool) -> tuple[dict, Path]:
    """`env` with a `git` first on PATH that logs its arguments and environment to a file, then runs the real Git
    (`real`) or fails printing everything it was given."""
    log = tmp_path / "git.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    program = bin_dir / "git"
    program.write_text(f"""#!{sys.executable}
import json, os, sys
with open({str(log)!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
if {real!r}:
    os.execv({shutil.which("git")!r}, ["git", *sys.argv[1:]])
sys.stderr.write(" ".join(sys.argv) + " ".join(os.environ.values()))
sys.exit(1)
""")
    program.chmod(0o700)
    return dict(env, PATH=str(bin_dir) + os.pathsep + env["PATH"]), log


def calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.skipif(os.name == "nt", reason="a script named git on PATH runs only on POSIX")
def test_git_auth_uses_only_environment(tmp_path, env):
    """The token reaches Git only as an HTTP header in GIT_CONFIG_VALUE_0: never in arguments, never under its own
    variable, never with Git's tracing on, and never in docrag's output, even when Git fails and prints it."""
    token = "sensitive"
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    git_env, log = recording_git(tmp_path, dict(env, FIXTURE_TOKEN=token, GIT_TRACE_CURL="1"), real=False)
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md",
                    extra='github_base_url="https://127.0.0.1:9"\ngithub_token_env="FIXTURE_TOKEN"')
    r = ingest(["add", "--from-github", "org/manual", "--vendor", "v", "--tool", "t"], cfg, git_env)
    assert r.returncode == 1 and "Git init failed" in r.stderr, r.stderr
    assert token not in r.stdout + r.stderr and encoded not in r.stdout + r.stderr
    seen = calls(log)
    assert seen and all(encoded in c["env"]["GIT_CONFIG_VALUE_0"] for c in seen)
    for c in seen:
        assert "GIT_TRACE_CURL" not in c["env"] and "FIXTURE_TOKEN" not in c["env"]
        assert encoded not in str(c["argv"]) and token not in str(c["argv"])


def test_github_blob_bytes_and_image_only_update(tmp_path, env):
    from conftest import png_bytes
    from PIL import Image

    repo = tmp_path / "host/org/manual"
    repo.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                        *args], cwd=repo, env=clean)

    git("init", "-q", "-b", "main")
    (repo / ".gitattributes").write_bytes(b"*.md text eol=crlf\n")
    (repo / "a.md").write_bytes(b"![plot](plot.png)\n")
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md", extra=f'github_base_url="{repo.parents[1].as_uri()}"')
    for red in (10, 50):
        (repo / "plot.png").write_bytes(png_bytes(red))
        git("add", ".")
        git("commit", "-qm", str(red))
        commit = git("rev-parse", "HEAD").decode().strip()
        args = ["add", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
        if red == 50:  # a changed image never silently rewrites a published figure
            refused = ingest(args, cfg, env)
            assert refused.returncode == 3 and "published figure fig_001.png" in refused.stderr, refused.stderr
            args.append("--replace")
        proc = ingest(args, cfg, env)
        assert proc.returncode == 0, proc.stderr
        row, = json.loads(proc.stdout)["results"]
        assert (tmp_path / row["raw_path"]).read_bytes() == git("show", "HEAD:a.md")
        stat = json.loads(docrag(["stat", row["path"]], cfg, env).stdout)[0]
        assert stat["source_version"] == commit and stat["source_url"].endswith(f"/{commit}/a.md")
        with Image.open(next((tmp_path / "md").rglob("fig_001.png"))) as image:
            assert image.getpixel((0, 0))[0] == red


def test_github_name_clash_skips_and_warns(tmp_path, env):
    remote = tmp_path / "host/org/clash.git"
    remote.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))
    subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=remote, env=clean, check=True, capture_output=True)
    subprocess.run(["git", "-c", "core.protectNTFS=false", "-c", "core.ignorecase=false", "fast-import"], cwd=remote, env=clean, check=True, capture_output=True,
                   input=b"""commit refs/heads/main
committer Fixture <test@example.invalid> 1000000000 +0000
data 3
one
M 100644 inline docs/Guide.md
data 6
upper
M 100644 inline docs/guide.md
data 6
lower
M 100644 inline docs/c.md
data 6
other

done
""")
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md", allow_upload=True,
                    extra=f'github_base_url="{remote.parents[1].as_uri()}"')
    proc = ingest(["add", "--from-github", "org/clash", "--vendor", "v", "--tool", "t", "--version", "1"], cfg, env)
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)["results"]
    assert sorted(r["path"].rsplit("/", 1)[1] for r in rows) == ["Guide.md.zst", "c.md.zst"]
    assert "Skipped GitHub entry docs/guide.md because its name clashes with docs/Guide.md." in proc.stdout


@pytest.mark.skipif(os.name == "nt", reason="a script named git on PATH runs only on POSIX")
def test_github_limits_are_checked_before_downloading(tmp_path, env):
    """In a blob-less clone, asking for sizes downloads blobs: the entry count is checked without sizes, and sizes
    are asked only for the files that will be imported."""
    remote = tmp_path / "host/org/manual.git"
    remote.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))
    files = "".join(f"M 100644 inline docs/{i}.md\ndata 6\nfile{i}\n" for i in range(5))
    big = "x" * (2 << 20)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main"], cwd=remote, env=clean, check=True)
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=remote, env=clean, check=True)
    subprocess.run(["git", "-c", "core.protectNTFS=false", "-c", "core.ignorecase=false", "fast-import", "--quiet"], cwd=remote, env=clean, check=True, input=(
        "commit refs/heads/main\ncommitter F <f@example.invalid> 1000000000 +0000\ndata 3\none\n" + files
        + f"M 100644 inline big/huge.md\ndata {len(big)}\n{big}\nM 100644 inline big/skip.bin\ndata 3\nbin\n\ndone\n"
    ).encode())
    git_env, log = recording_git(tmp_path, env, real=True)
    base = f'github_base_url="{remote.parents[1].as_uri()}"'
    args = ["add", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
    cfg = write_cfg(tmp_path / "a", md=tmp_path / "a/md", extra=base + "\nmax_archive_files = 3")
    r = ingest([*args, "--path", "docs"], cfg, git_env)
    assert r.returncode == 1 and "Too many GitHub files" in r.stderr, r.stderr
    seen = [c["argv"] for c in calls(log)]
    assert seen and not any("cat-file" in a or "-rlz" in a for a in seen)  # refused before any size was asked for
    cfg = write_cfg(tmp_path / "b", md=tmp_path / "b/md", extra=base + "\nmax_upload_mb = 1")
    r = ingest([*args, "--path", "big"], cfg, git_env)
    assert r.returncode == 1 and "exceeds size limits" in r.stderr, r.stderr
    assert not list((tmp_path / "b/md").rglob("*.md.zst"))


def test_github_lfs_pointers_are_skipped_and_named(tmp_path, env):
    """A file kept in Git LFS is a pointer in the repository. docrag 0.4 stored a CSV's pointer text as the CSV, and a
    linked LFS image failed the whole import. Such files are left out with a warning, and a linked image is missing
    like any other the import does not have."""
    from conftest import png_bytes

    repo = tmp_path / "host/org/manual"
    repo.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))

    def commit():
        for args in (["add", "."], ["commit", "-qm", "x"]):
            subprocess.check_call(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                                  cwd=repo, env=clean)

    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 123456\n"
    subprocess.check_call(["git", "init", "-q", "-b", "main"], cwd=repo, env=clean)
    (repo / "img").mkdir()
    (repo / "img/logo.png").write_text(pointer)
    (repo / "img/real.png").write_bytes(png_bytes())
    (repo / "data.csv").write_text(pointer)
    (repo / "README.md").write_text("![logo](img/logo.png) ![real](img/real.png)\n")
    (repo / "z.md").write_text("# About LFS\n\n    " + pointer)  # text about pointers is a document
    commit()
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "md", extra=f'github_base_url="{repo.parents[1].as_uri()}"')
    args = ["add", "--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--no-compress", "--version"]
    r = ingest([*args, "1"], cfg, env)
    assert r.returncode == 0, r.stderr
    rows = {Path(row["path"]).name: row for row in json.loads(r.stdout)["results"]}
    assert set(rows) == {"README.md", "z.md"}
    warnings = rows["README.md"]["warnings"]
    assert any("Skipped 2 files kept in Git LFS" in w and "data.csv, img/logo.png" in w and "git lfs pull" in w
               for w in warnings), warnings
    assert any("Missing image img/logo.png in README.md." in w for w in warnings), warnings
    page = (tmp_path / "md" / rows["README.md"]["path"]).read_text()
    assert page == "![logo](img/logo.png) ![real](<README_assets/fig_002.png>)\n"
    # A stored file that has since moved to LFS was not removed upstream.
    (repo / "z.md").write_text(pointer)
    commit()
    r = ingest([*args, "2"], cfg, env)
    assert r.returncode == 0 and "Skipped 3 files" in r.stdout and "Removed upstream" not in r.stdout, r.stdout
