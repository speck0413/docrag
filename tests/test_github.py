"""Git fixtures live entirely in a temporary bare repository. fast-import runs with core.protectNTFS and
core.ignorecase off: Git for Windows enables both, which would reject or merge the fixtures' non-portable names."""
import json
import subprocess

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


def test_git_auth_uses_only_environment(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from docrag_ingest import github
    import base64
    import pytest
    token = "sensitive"
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    monkeypatch.setenv("FIXTURE_TOKEN", token)
    monkeypatch.setenv("GIT_TRACE_CURL", "1")

    def fake_git(cmd, **kw):
        env = kw["env"]
        assert encoded in env["GIT_CONFIG_VALUE_0"] and "GIT_TRACE_CURL" not in env
        assert encoded not in str(cmd) and token not in str(cmd)
        assert "FIXTURE_TOKEN" not in env
        return SimpleNamespace(returncode=1, stderr=token.encode())

    monkeypatch.setattr(subprocess, "run", fake_git)
    args = SimpleNamespace(from_github="org/manual", path=[], ref=None)
    with pytest.raises(ValueError, match="Git init failed") as exc:
        github.checkout(tmp_path / "work", args, {"github_token_env": "FIXTURE_TOKEN"}, [])
    assert token not in str(exc.value) and encoded not in str(exc.value)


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


def test_github_limits_are_checked_before_downloading(monkeypatch, tmp_path):
    """In a blob-less clone, asking for sizes downloads blobs: the entry count is checked without sizes, and sizes
    are asked only for the files that will be imported."""
    from types import SimpleNamespace
    from docrag_ingest import github
    import pytest

    remote = tmp_path / "host/org/manual.git"
    remote.mkdir(parents=True)
    clean = {k: v for k, v in __import__("os").environ.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))
    files = "".join(f"M 100644 inline docs/{i}.md\ndata 6\nfile{i}\n" for i in range(5))
    big = "x" * (2 << 20)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main"], cwd=remote, env=clean, check=True)
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=remote, env=clean, check=True)
    subprocess.run(["git", "-c", "core.protectNTFS=false", "-c", "core.ignorecase=false", "fast-import", "--quiet"], cwd=remote, env=clean, check=True, input=(
        "commit refs/heads/main\ncommitter F <f@example.invalid> 1000000000 +0000\ndata 3\none\n" + files
        + f"M 100644 inline big/huge.md\ndata {len(big)}\n{big}\nM 100644 inline big/skip.bin\ndata 3\nbin\n\ndone\n"
    ).encode())
    seen = []
    real_run, real_popen = subprocess.run, subprocess.Popen
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (seen.append(cmd), real_run(cmd, **kw))[1])
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: (seen.append(cmd), real_popen(cmd, **kw))[1])
    cfg = {"github_base_url": remote.parents[1].as_uri(), "max_archive_files": 3}
    with pytest.raises(ValueError, match="Too many GitHub files"):
        github.checkout(tmp_path / "a", SimpleNamespace(from_github="org/manual", path=["docs"], ref=None, doc_version="1"), cfg, [])
    assert not any("cat-file" in c or "-rlz" in c for c in seen)  # refused before any size was asked for
    seen.clear()
    cfg = {"github_base_url": remote.parents[1].as_uri(), "max_upload_mb": 1}
    with pytest.raises(ValueError, match="exceeds size limits"):
        github.checkout(tmp_path / "b", SimpleNamespace(from_github="org/manual", path=["big"], ref=None, doc_version="1"), cfg, [])
