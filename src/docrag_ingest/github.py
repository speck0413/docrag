"""Shallow, non-interactive imports. Git never receives credentials on argv."""
from __future__ import annotations

import base64
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import url2pathname

from . import store


def checkout(root: Path, args, cfg: dict, warnings: list[str]):
    repo = args.from_github
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or any(x.startswith(".") for x in repo.split("/")):
        raise ValueError("Supply a GitHub repository as OWNER/REPO.")
    base = cfg.get("github_base_url", "https://github.com").rstrip("/")
    parsed = urlsplit(base)
    if (parsed.scheme not in ("https", "file") or parsed.username is not None or parsed.query
            or parsed.fragment or (parsed.scheme == "https" and not parsed.hostname)
            or (parsed.scheme == "file" and parsed.netloc)):
        raise ValueError("Set github_base_url to an HTTPS address without credentials or a local file URL.")
    url = f"{base}/{repo}"
    ref = args.ref or "HEAD"
    if ref.startswith("-") or not re.fullmatch(r"[\w./+-]+", ref) or ".." in ref:
        raise ValueError("Pass a branch, tag or commit as --ref.")
    paths = [store.clean_rel_name(p.strip("/")) for p in args.path]
    if any(p.startswith("/") or "\\" in p or "[" in p for p in args.path):
        raise ValueError("Use repository-relative folders without patterns for --path.")

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if key := cfg.get("github_token_env"):
        token = os.getenv(key)
        if not token:
            raise ValueError("Set the environment variable named by github_token_env and retry.")
        env.pop(key, None)
        if parsed.scheme == "https":
            secret = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"http.{base}/.extraHeader",
                       GIT_CONFIG_VALUE_0=f"Authorization: Basic {secret}")

    git_cmd = ["git", "-c", "http.followRedirects=false"]

    def git(*cmd):
        result = subprocess.run([*git_cmd, *cmd], cwd=root, env=env,
                                input=b"", capture_output=True)
        if result.returncode:
            raise ValueError(f"Git {cmd[0]} failed. Check the repository, ref and access settings.")
        return result.stdout.decode("utf-8").strip("\n")

    root.mkdir()
    git("init", "-q")
    remote = url + ".git"
    if parsed.scheme == "file" and (Path(url2pathname(parsed.path)) / repo).is_dir():
        remote = url
    git("remote", "add", "origin", remote)
    tag = bool(args.ref and git("ls-remote", "--tags", "--refs", "origin", f"refs/tags/{ref}"))
    git("fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", f"refs/tags/{ref}" if tag else ref)
    commit = git("rev-parse", "FETCH_HEAD^{commit}")
    version = ref if tag else args.doc_version or git("rev-parse", "--short", commit)
    # Without -l: in a blob-less clone, asking for sizes downloads every blob. Count and filter first.
    entries = git("--literal-pathspecs", "ls-tree", "-rz", commit, "--", *paths).split("\0")[:-1]
    skipped = 0
    files = []
    blobs = []
    used, folders, clashes = {}, set(), []
    if len(entries) > cfg.get("max_archive_files", 1_000_000):
        raise ValueError("Too many GitHub files. Narrow --path and retry.")
    for entry in entries:
        info, name = entry.split("\t", 1)
        mode, _, oid = info.split()
        if mode not in ("100644", "100755") or store.ext_lower(name) not in store.INGEST_EXTS + store.IMAGE_EXTS or any(
                store.is_hidden(p) for p in name.split("/")):
            skipped += 1
            continue
        try:
            rel = store.clean_rel_name(name)
        except ValueError:
            skipped += 1
            continue
        # Two entries that clean to one name (or a file and a folder of that name) can't both be stored: keep the
        # first and report the rest, like any other entry that can't be imported.
        key = rel.casefold()
        parents = ["/".join(key.split("/")[:i]) for i in range(1, key.count("/") + 1)]
        if key in used or key in folders or any(p in used for p in parents):
            clashes.append(f"Skipped GitHub entry {name} because its name clashes with "
                           f"{used.get(key) or next((used[p] for p in parents if p in used), 'a folder')}.")
            continue
        used[key] = name
        folders.update(parents)
        dest = root / rel
        blobs.append((oid, dest))
        if store.ext_lower(rel) in store.INGEST_EXTS:
            files.append((rel, dest))
    if skipped:
        warnings.append(f"Skipped {skipped} unsupported, hidden or non-portable GitHub entries.")
    warnings.extend(clashes)
    blobs = _sized(git_cmd, root, env, blobs, cfg)
    # Read exactly the objects we sized. A checkout can apply filters and
    # line-ending conversions even with the user's Git configuration disabled.
    error = "Cannot read a GitHub file. Check the repository and retry."
    with subprocess.Popen([*git_cmd, "cat-file", "--batch"], cwd=root, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        for oid, size, dest in blobs:
            dest.parent.mkdir(parents=True, exist_ok=True)
            proc.stdin.write(f"{oid}\n".encode())
            proc.stdin.flush()
            if proc.stdout.readline() != f"{oid} blob {size}\n".encode():
                raise ValueError(error)
            with dest.open("xb") as out:
                remaining = size
                while remaining:
                    chunk = proc.stdout.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError(error)
                    out.write(chunk)
                    remaining -= len(chunk)
            if proc.stdout.read(1) != b"\n":
                raise ValueError(error)
    return files, f"{url}/blob/", commit, paths, version


def removed(rows, files, prefix, paths):
    present = {name for name, _ in files}
    previous = {store.source_name(row) for row in rows if row.source_url.startswith(prefix)}
    return [f"Removed upstream: {name}. The stored copy was kept." for name in sorted(previous - present)
            if not paths or any(name.startswith(p + "/") for p in paths)]


def provenance(prefix, commit, rel):
    return dict(source_url=f"{prefix}{commit}/{quote(rel)}", source_version=commit)


def _sized(git_cmd, root, env, blobs, cfg):
    """Sizes of the selected blobs, one at a time: in a blob-less clone each check downloads that blob, so stop at
    the first one that breaks a limit instead of fetching the whole selection first."""
    limit_one, limit_all = cfg.get("max_upload_mb", 1024) << 20, cfg.get("max_unpacked_gb", 64) << 30
    sized, total = [], 0
    with subprocess.Popen([*git_cmd, "cat-file", "--batch-check"], cwd=root, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            for oid, dest in blobs:
                proc.stdin.write(f"{oid}\n".encode())
                proc.stdin.flush()
                answer = proc.stdout.readline().split()
                if len(answer) != 3 or answer[0] != oid.encode() or answer[1] != b"blob":
                    raise ValueError("Cannot read a GitHub file. Check the repository and retry.")
                size = int(answer[2])
                total += size
                if size > limit_one or total > limit_all:
                    raise ValueError("GitHub selection exceeds size limits. Narrow --path and retry.")
                sized.append((oid, size, dest))
        finally:
            proc.stdin.close()
            proc.kill()
    return sized
