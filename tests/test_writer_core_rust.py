"""docrag's store core (`docrag init`, `clean-stages`, and the recovery at the start of `docrag add`, `init` and
`index`): lock files that exclude other writers, journals finished by the next writer, init, ownership and stage
cleanup, as docrag 0.4's Python writer did them.

A store docrag 0.4 left interrupted (a journal written, its replay not run; a first claim cut short) is kept as a
golden snapshot of the files the Python writer left (tests/goldens/test_writer_core_rust.json), written back here
for docrag to finish. Where both writers act on the same store state, the Python writer's resulting store is a
golden too."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

from conftest import RUST, add, docrag, py_ingest, write_cfg
from core_helpers import FORMAT, Busy, Lock, manifests, pending, text

ROOT = os.name != "nt" and os.geteuid() == 0  # root ignores permission bits
V1 = "docs/acme/widget/v1.0"


def roots(base: Path) -> list[str]:
    return ["--md", str(base / "md"), "--raw", str(base / "raw"), "--archive", str(base / "archive")]


def rust(action: str, base: Path, env: dict, *extra: str) -> subprocess.CompletedProcess:
    """`docrag init` or `docrag clean-stages` on the store in `base`."""
    return subprocess.run([str(RUST), action, *roots(base), *extra], env=env, capture_output=True, text=True,
                          timeout=120, stdin=subprocess.DEVNULL)


def add_doc(base: Path, env: dict, name: str, data: bytes, *extra: str) -> subprocess.CompletedProcess:
    """`docrag add` of one file named `name` holding `data` into acme/widget 1.0 of the store in `base`."""
    source = base.parent / "sources" / os.urandom(4).hex() / name
    source.parent.mkdir(parents=True)
    source.write_bytes(data)
    return add(base, [source], base.parent, env, extra=list(extra))


def tree(root: Path) -> dict[str, bytes | None]:
    """Every path below root with its bytes (None for a folder), ignoring lock and publication tokens."""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.name in (".ingest.lock", ".owner.lock", ".publication", ".docrag-owner"):
            out[rel] = b"(token)"
        else:
            out[rel] = None if path.is_dir() else path.read_bytes()
    return out


# ---------- stores docrag 0.4's Python writer left behind ----------

def python_opts(**changes):
    from docrag_ingest import store

    opts = store.IngestOpts("docs", "acme", "widget", "1.0")
    return store.replace(opts, **changes) if changes else opts


def python_add(base: Path, name: str, data: bytes, convert=None, **opts) -> dict:
    """docrag 0.4's add of one file, in process (recording only)."""
    from docrag_ingest import store

    with store.archive_directory(base / "archive"):
        return store.ingest_file(base / "md", base / "raw", name, data, python_opts(**opts), convert)


class Crash(Exception):
    pass


def python_crash(base: Path, name: str, data: bytes, convert=None, **opts) -> None:
    """docrag 0.4's add of one file, stopped right after it wrote md/.pending.json, before its own replay."""
    from docrag_ingest import store

    real = store.recover

    def recover(*args, **kwargs):
        if kwargs.get("archive_verified"):
            raise Crash
        return real(*args, **kwargs)

    store.recover = recover
    try:
        with pytest.raises(Crash):
            python_add(base, name, data, convert, **opts)
    finally:
        store.recover = real


LOCKS = (".ingest.lock", ".owner.lock", ".lock")
STORE = b"<store>"


def snapshot(root: Path) -> dict:
    """Every entry below root: folders with their mode, files with their mode and bytes. Lock files are kept empty
    (their owner note names a host and process), and root's path is written as <store>."""
    out = {}
    for path in sorted(root.rglob("*")):
        mode = stat.S_IMODE(path.lstat().st_mode)
        if path.is_dir():
            out[path.relative_to(root).as_posix()] = {"mode": mode}
            continue
        data = b"" if path.name in LOCKS else path.read_bytes()
        data = data.replace(json.dumps(str(root.resolve()))[1:-1].encode(), STORE)
        out[path.relative_to(root).as_posix()] = {"mode": mode, "data": data}
    return out


def restore(root: Path, state: dict) -> None:
    """Writes a recorded snapshot (as the goldens keep it) into root, modes included."""
    root.mkdir(parents=True)
    for rel, entry in state.items():
        path = root / rel
        if "data" not in entry:
            path.mkdir(parents=True, exist_ok=True)
            continue
        data = entry["data"]
        assert "sha256" not in data, f"{rel} is too large for a snapshot. Keep the test's files small."
        data = data["text"].encode("utf-8") if "text" in data else base64.b64decode(data["base64"])
        path.write_bytes(data.replace(STORE, json.dumps(str(root.resolve()))[1:-1].encode()))
    for rel, entry in sorted(state.items(), key=lambda kv: -kv[0].count("/")):
        if "data" in entry:
            os.chmod(root / rel, entry["mode"] if os.name != "nt" else stat.S_IREAD | (entry["mode"] & stat.S_IWRITE))
    if os.name != "nt":
        for rel, entry in sorted(state.items(), key=lambda kv: -kv[0].count("/")):
            if "data" not in entry:
                os.chmod(root / rel, entry["mode"])


def python_state(golden, base: Path, make) -> None:
    """The store docrag 0.4's Python writer left: `make(folder)` builds it while recording; its snapshot is the
    golden, and it is written to `base` in both modes."""
    def made():
        folder = base.parent / (base.name + "-made")
        (folder / "md").mkdir(parents=True)
        make(folder)
        return snapshot(folder)

    restore(base, golden.check(None, made, normalize=lambda _: None))


# ---------- tests ----------

def test_init_matches_python(tmp_path: Path, env: dict, golden) -> None:
    def init(side: str) -> dict:
        (tmp_path / side).mkdir()
        r = (docrag if side == "rs" else py_ingest)(["init", *roots(tmp_path / side)], tmp_path, env)
        return {"code": r.returncode, "stdout": r.stdout.replace(json.dumps(str((tmp_path / side).resolve()))[1:-1],
                                                                 "STORE"), "tree": tree(tmp_path / side)}

    rust_made = init("rs")
    golden.check(rust_made, lambda: init("py"), normalize=lambda v: v if os.name != "nt" else
                 json.loads(json.dumps(v).replace("\\\\\\\\", "/")))
    assert json.loads(rust_made["stdout"]) == {"store": "STORE" + os.sep + "md"}
    owner = (tmp_path / "rs/md/.docrag-owner").read_bytes()
    assert owner.startswith(b"md ") and len(owner) == 36
    for role in ("raw", "archive"):
        assert (tmp_path / f"rs/{role}/.docrag-owner").read_bytes() == role.encode() + owner[2:]
    assert (tmp_path / "rs/md/.docrag-format").read_bytes() == FORMAT
    assert add_doc(tmp_path / "rs", env, "a.md", b"# A\nVcc 3.3 V\n").returncode == 0
    assert rust("init", tmp_path / "rs", env).returncode == 0  # a store with documents is confirmed, not changed
    assert (tmp_path / "rs/md/.docrag-owner").read_bytes() == owner


def test_init_refusals(tmp_path: Path, env: dict) -> None:
    def init(name: str, **paths: Path) -> subprocess.CompletedProcess:
        base = tmp_path / name
        args = {"md": base / "md", "raw": base / "raw", "archive": base / "archive", **paths}
        return subprocess.run([str(RUST), "init", *(f for k, v in args.items() for f in (f"--{k}", str(v)))],
                              env=env, capture_output=True, text=True, timeout=60)

    (tmp_path / "n").mkdir()
    nested = init("n", raw=tmp_path / "n/md/raw")
    assert nested.returncode == 1 and "Store roots overlap" in nested.stderr and not (tmp_path / "n/md").exists()
    unrelated = tmp_path / "unrelated/md"  # a folder with other files is never adopted as a store
    unrelated.mkdir(parents=True)
    (unrelated / "random.txt").write_text("not a store\n")
    adopted = init("unrelated")
    assert adopted.returncode == 1 and "already holds files but no docrag store" in adopted.stderr
    assert sorted(p.name for p in unrelated.iterdir()) == ["random.txt"] and not (tmp_path / "unrelated/raw").exists()
    missing = init("gone", md=tmp_path / "gone/share/md")  # the share is not mounted: never create parents
    assert missing.returncode == 1 and "does not exist. Mount or create it" in missing.stderr
    assert not (tmp_path / "gone/share").exists()
    dot = tmp_path / "dot/md"  # hidden files count too
    (dot / ".git").mkdir(parents=True)
    (dot / ".env").write_text("X=1\n")
    hidden = init("dot")
    assert hidden.returncode == 1 and "already holds files but no docrag store" in hidden.stderr
    assert sorted(p.name for p in dot.iterdir()) == [".env", ".git"]
    (tmp_path / "bad/md").mkdir(parents=True)
    (tmp_path / "bad/md/.docrag-format").write_bytes(b"garbage")
    assert "already holds files but no docrag store" in init("bad").stderr
    for planted in ({".ingest.lock": b"my build lock\n"}, {".stage-" + "0" * 32: None}):
        name = "lock" if ".ingest.lock" in planted else "stagedir"
        md = tmp_path / name / "md"
        md.mkdir(parents=True)
        for file, data in planted.items():
            (md / file).write_bytes(data) if data is not None else (md / file).mkdir()
        assert "already holds files but no docrag store" in init(name).stderr
    assert (tmp_path / "lock/md/.ingest.lock").read_bytes() == b"my build lock\n"  # never opened for writing
    (tmp_path / "staged/md").mkdir(parents=True)  # a writer killed before its first rename left its temporary
    (tmp_path / "staged/md" / (".stage-" + "0" * 32)).write_bytes(b"")
    assert init("staged").returncode == 0
    custom = tmp_path / "custom"  # an archive outside the store's folder gets the archive marker
    (custom / "store").mkdir(parents=True)
    assert init("custom", md=custom / "store/md", raw=custom / "store/raw", archive=custom / "elsewhere").returncode == 0
    assert (custom / "elsewhere/.docrag-owner").read_bytes().startswith(b"archive ")
    if os.name != "nt":
        (tmp_path / "dangling").mkdir()
        (tmp_path / "dangling/md").symlink_to(tmp_path / "nowhere")
        dangling = init("dangling")
        assert dangling.returncode == 1 and "links to a missing folder" in dangling.stderr
        assert not (tmp_path / "nowhere").exists()


def test_writers_exclude_each_other(tmp_path: Path, env: dict) -> None:
    """Another writer (this test, with the OS lock every writer takes) holds a lock file: docrag waits or refuses."""
    base = tmp_path / "s"
    base.mkdir()
    assert rust("init", base, env).returncode == 0
    with Lock(base / "md/.ingest.lock"):  # another writer holds the writer lock: the offline cleanup refuses
        busy = rust("clean-stages", base, env)
        assert busy.returncode == 1 and "Busy lock" in busy.stderr and f"pid={os.getpid()} " in busy.stderr
        assert "Check the writer and retry." in busy.stderr

    fresh = tmp_path / "fresh"  # docrag takes md's lock, then waits for raw's owner lock, which the test holds
    fresh.mkdir()
    with Lock(fresh / "raw/.owner.lock"):
        writer = subprocess.Popen([str(RUST), "init", *roots(fresh)], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 60
            while True:
                assert writer.poll() is None and time.monotonic() < deadline, writer.communicate()
                if not (fresh / "md/.ingest.lock").exists():  # docrag creates it only to lock it, after its checks
                    time.sleep(0.05)
                    continue
                try:
                    with Lock(fresh / "md/.ingest.lock", 0):
                        pass
                except Busy as exc:  # docrag holds it: its owner line names it
                    assert f"pid={writer.pid} " in str(exc)
                    break
                time.sleep(0.05)
            time.sleep(0.3)
            assert writer.poll() is None  # still waiting for the owner lock
            assert not (fresh / "raw/.docrag-owner").exists()
        except BaseException:
            writer.kill()
            raise
    out, err = writer.communicate(timeout=60)
    assert writer.returncode == 0, err
    assert (fresh / "raw/.docrag-owner").read_bytes()[4:] == (fresh / "md/.docrag-owner").read_bytes()[3:]
    with Lock(fresh / "md/.ingest.lock", 0):  # released when docrag exits
        pass


def test_the_next_add_finishes_a_python_journal(tmp_path: Path, env: dict, golden) -> None:
    base = tmp_path / "s"

    def make(folder):
        python_add(folder, "a.md", b"# A\nbefore\n")
        python_crash(folder, "b.md", b"# B\nnew\n")

    python_state(golden, base, make)
    plan = pending(base / "md")
    assert plan["row"]["md_path"].endswith("/b.md.zst") and (base / "md" / plan["stage"] / ".doc").is_file()
    abandoned = base / "md" / V1 / ".ingest-stage.0123456789abcdef0123456789abcdef"
    abandoned.mkdir()  # a writer killed during conversion: no journal names it
    (abandoned / ".lock").write_bytes(b"")
    cfg = write_cfg(tmp_path / "cfg", md=base / "md")
    refused = docrag(["grep", "before"], cfg, env)
    assert refused.returncode and "needs recovery" in refused.stderr  # readers refuse a journalled store
    done = add_doc(base, env, "c.md", b"# C\n")
    assert done.returncode == 0, done.stderr
    assert not (base / "md/.pending.json").exists()
    rows = manifests(base / "md")
    assert sorted(rows) == [f"{V1}/a.md.zst", f"{V1}/b.md.zst", f"{V1}/c.md.zst"]
    assert text(base / "md", f"{V1}/b.md.zst") == "# B\nnew\n"
    assert (base / rows[f"{V1}/b.md.zst"]["raw_path"]).read_bytes() == b"# B\nnew\n"
    assert "new" in docrag(["grep", "new"], cfg, env).stdout
    assert not list((base / "md").rglob(".ingest-stage.*"))  # the journalled stage and the abandoned one


def test_init_finishes_a_python_replacement(tmp_path: Path, env: dict, golden) -> None:
    base = tmp_path / "s"

    def make(folder):
        python_add(folder, "a.md", b"# A\nbefore\n")
        python_crash(folder, "a.md", b"# A\nafter\n", replace=True)

    python_state(golden, base, make)
    plan = pending(base / "md")
    old = plan["old"]
    assert old["raw_path"] != plan["row"]["raw_path"]
    done = rust("init", base, env)
    assert done.returncode == 0, done.stderr
    row = manifests(base / "md")[old["md_path"]]
    assert text(base / "md", row["md_path"]) == "# A\nafter\n"
    assert not (base / old["raw_path"]).exists()  # the replaced original is retired from raw/...
    archived = base / "archive" / old["raw_path"][4:]
    assert archived.read_bytes() == b"# A\nbefore\n"  # ...and kept, read-only, in the archive
    assert not os.access(archived, os.W_OK) or ROOT
    assert not os.access(base / row["raw_path"], os.W_OK) or ROOT
    assert not (base / old["raw_path"]).parent.exists()  # its empty folder too


def journal(base: Path, *names: str, latest: bool = True) -> list[dict]:
    """Journals the publication of plain Markdown files as a writer does before its replay: each staged, its
    original installed read-only in raw/, and md/.pending.json listing the plans. Returns the plans."""
    import hashlib

    plans = []
    for name in names:
        data = f"# {name}\n".encode()
        digest = hashlib.sha256(data).hexdigest()
        stage = f"{V1}/.ingest-stage.{os.urandom(16).hex()}"
        (base / "md" / stage).mkdir()
        (base / "md" / stage / ".doc").write_bytes(data)
        raw = f"raw/{V1}-{digest[:12]}/{name}"
        (base / raw).parent.mkdir(parents=True)
        (base / raw).write_bytes(data)
        (base / raw).chmod(0o444)
        row = {"md_path": f"{V1}/{name}", "raw_path": raw, "raw_sha256": digest, "category": "docs",
               "vendor": "acme", "tool": "widget", "version": "v1.0", "is_latest": latest, "priority": 1.0,
               "docling_version": "", "source_url": "", "source_version": "", "title": name, "headings": "",
               "md_sha256": digest}
        plans.append(dict(stage=stage, row=row, old=None, figures=False, had_assets=False, figure_set=""))
    (base / "md/.pending.json").write_text(json.dumps(plans))
    return plans


def test_a_journal_of_several_publications_is_finished(tmp_path: Path, env: dict) -> None:
    """A journal listing several plans (a group publication whose replay did not finish) is finished by the next
    add; one whose replay cannot read the manifest stays, with its installed original, until clean-stages
    publishes it once the manifest is readable again."""
    base = tmp_path / "s"
    base.mkdir()
    assert add_doc(base, env, "a.md", b"# A\n").returncode == 0
    journal(base, "c.md", "d.md")
    assert add_doc(base, env, "e.md", b"# E\n").returncode == 0
    assert not (base / "md/.pending.json").exists() and not list((base / "md").rglob(".ingest-stage.*"))
    rows = manifests(base / "md")
    assert sorted(rows) == [f"{V1}/a.md.zst", f"{V1}/c.md", f"{V1}/d.md", f"{V1}/e.md.zst"]
    assert text(base / "md", f"{V1}/c.md") == "# c.md\n"
    assert "# d.md" in docrag(["read", f"{V1}/d.md"], write_cfg(tmp_path / "cfg", md=base / "md"), env).stdout

    if os.name != "nt" and not ROOT:
        manifest = base / "md" / V1 / "manifest.tsv"
        plan, = journal(base, "f.md", latest=False)
        manifest.chmod(0)
        try:
            stuck = rust("clean-stages", base, env)
            assert stuck.returncode == 1 and "Writers need write access" in stuck.stderr, stuck.stderr
            assert (base / "md/.pending.json").exists() and (base / plan["row"]["raw_path"]).is_file()
            assert not (base / "md" / V1 / "f.md").exists()
        finally:
            manifest.chmod(0o644)
        done = rust("clean-stages", base, env)
        assert done.returncode == 0, done.stderr
        rows = manifests(base / "md")
        assert rows[f"{V1}/f.md"]["is_latest"] == "false" and len(rows) == 5


def test_init_finishes_an_interrupted_python_claim(tmp_path: Path, env: dict, golden) -> None:
    base = tmp_path / "s"

    def make(folder):
        from docrag_ingest import store

        for role in ("raw", "archive"):
            (folder / role).mkdir()
        real = store.atomic_write
        calls = []

        def stop_after_first_marker(path, *args, **kwargs):
            real(path, *args, **kwargs)
            if path.name == ".docrag-owner":
                calls.append(path)
                raise Crash

        store.atomic_write = stop_after_first_marker
        try:
            with pytest.raises(Crash):
                store.init_store(folder / "md", folder / "raw", folder / "archive")
        finally:
            store.atomic_write = real
        assert [p.parent.name for p in calls] == ["archive"]  # the shared archive is reserved first
        claim = json.loads((folder / "md/.claim.json").read_bytes())
        assert claim["roots"] == {role: str((folder / role).resolve()) for role in ("md", "raw", "archive")}

    python_state(golden, base, make)
    # The claim names the roots it was made for: these, as this platform writes them.
    claim = json.loads((base / "md/.claim.json").read_bytes())
    claim["roots"] = {role: str((base / role).resolve()) for role in ("md", "raw", "archive")}
    (base / "md/.claim.json").write_text(json.dumps(claim))
    moved = tmp_path / "moved"  # the claim is finished only with its original roots
    shutil.copytree(base, moved)
    wrong = rust("init", moved, env)
    assert wrong.returncode == 1 and "Retry the first claim with its original roots" in wrong.stderr
    done = rust("init", base, env)
    assert done.returncode == 0, done.stderr
    for role in ("md", "raw", "archive"):
        assert (base / role / ".docrag-owner").read_bytes() == f"{role} {claim['id']}\n".encode()
    assert not (base / "md/.claim.json").exists()
    assert add_doc(base, env, "a.md", b"# A\n").returncode == 0


def test_foreign_and_damaged_stores_are_refused(tmp_path: Path, env: dict, golden) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    for base in (one, two):
        base.mkdir()
        assert add_doc(base, env, "a.md", b"# A\n").returncode == 0
    swapped = subprocess.run([str(RUST), "init", "--md", str(one / "md"), "--raw", str(two / "raw"),
                              "--archive", str(one / "archive")], env=env, capture_output=True, text=True, timeout=60)
    assert swapped.returncode == 1 and "Store ownership mismatch between Markdown" in swapped.stderr, swapped.stderr
    owner = (one / "md/.docrag-owner").read_text().split()[1]
    expected = rust("init", one, {**env, "DOCRAG_EXPECTED_STORE_ID": "f" * 32})
    assert expected.returncode == 1 and "Restore the expected storage mount" in expected.stderr
    assert rust("init", one, {**env, "DOCRAG_EXPECTED_STORE_ID": owner}).returncode == 0
    (one / "md/.docrag-format").write_bytes(b"0.9.0\n")
    unknown = rust("init", one, env)
    assert unknown.returncode == 1 and "Unknown store format. Use a writer matching this store." in unknown.stderr
    (one / "md/.docrag-format").write_bytes(FORMAT)
    for contents in (b"[]", b"{}", b"not json", b'[{"stage": 1}]', json.dumps([{"stage": "x"}]).encode()):
        (two / "md/.pending.json").write_bytes(contents)
        result = rust("clean-stages", two, env)
        assert result.returncode == 1 and "Invalid md/.pending.json" in result.stderr
        assert (two / "md/.pending.json").read_bytes() == contents
    (two / "md/.pending.json").unlink()
    lost = two / "md" / V1 / ".ingest-stage.0123456789abcdef0123456789abcdef"
    row = manifests(two / "md")[f"{V1}/a.md.zst"]
    row = {**row, "is_latest": row["is_latest"] == "true", "priority": float(row["priority"])}
    plan = dict(stage=lost.relative_to(two / "md").as_posix(), row={**row, "title": "new"}, old=row,
                figures=False, had_assets=False, figure_set="")
    (two / "md/.pending.json").write_text(json.dumps(plan))  # its stage is gone and the old text is still there

    def answer(r):
        return {"code": r.returncode, "stdout": r.stdout, "last": r.stderr.splitlines()[-1]}

    kept = rust("clean-stages", two, env)
    assert "remains journalled" in kept.stderr and json.loads(kept.stdout) == {"removed": 0}
    assert (two / "md/.pending.json").exists()
    # docrag-ingest clean-stages said the same.
    assert golden.check(answer(kept), lambda: answer(py_ingest(["clean-stages", *roots(two)], tmp_path, env))) == {
        "code": 1, "stdout": kept.stdout,
        "last": "A publication remains journalled, so readers still refuse the store. Fix the problems reported "
                "above and run docrag clean-stages again."}


def test_stage_cleanup_matches_python(tmp_path: Path, env: dict, golden) -> None:
    base = tmp_path / "a"
    base.mkdir()
    assert add_doc(base, env, "a.md", b"# A\n").returncode == 0
    version = base / "md" / V1
    abandoned = version / ".ingest-stage.0123456789abcdef0123456789abcdef"
    abandoned.mkdir()
    (abandoned / ".doc").write_bytes(b"lost work")
    (abandoned / ".lock").write_bytes(b"")
    old_style = version / ".ingest-stage.abcd_123"
    old_style.mkdir()
    follower = version / ".ingest-stage.11111111111111111111111111111111"
    follower.mkdir()
    (follower / ".batch").write_bytes(abandoned.relative_to(base / "md").as_posix().encode())
    (version / ".not-a-stage").mkdir()
    for root in ("md", "raw", "archive"):
        (base / root / (".stage-" + "a" * 32)).write_bytes(b"temp")
    (base / "md/docs/empty/tool/v2").mkdir(parents=True)
    (base / "raw/docs/acme/widget/v9-0123456789ab").mkdir(parents=True)
    (base / "raw/docs/acme/widget/keep-me").mkdir(parents=True)
    copy = tmp_path / "b"
    if golden.recording:
        shutil.copytree(base, copy, symlinks=True)

    def python():
        r = py_ingest(["clean-stages", *roots(copy)], tmp_path, env)
        return {"code": r.returncode, "stdout": r.stdout, "tree": tree(copy)}

    result = rust("clean-stages", base, env)
    assert result.returncode == 0, result.stderr
    golden.check({"code": 0, "stdout": result.stdout, "tree": tree(base)}, python)
    assert json.loads(result.stdout) == {"removed": 10}  # 3 stages, 3 temporaries, 4 folders
    assert (version / ".not-a-stage").is_dir() and (base / "raw/docs/acme/widget/keep-me").is_dir()

    held = version / ".ingest-stage.22222222222222222222222222222222"  # a live writer's lease is respected
    held.mkdir()
    with Lock(held / ".lock"):
        assert rust("clean-stages", base, env).returncode == 0
        assert held.is_dir()
    assert json.loads(rust("clean-stages", base, env).stdout) == {"removed": 1} and not held.exists()
    bad = version / ".ingest-stage.33333333333333333333333333333333"
    bad.mkdir()
    (bad / ".batch").write_bytes(b"../../../../escape/.ingest-stage.33333333333333333333333333333333")
    refused = rust("clean-stages", base, env)
    assert refused.returncode == 1 and "Invalid stage owner" in refused.stderr and bad.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_links_out_of_the_store_are_refused(tmp_path: Path, env: dict) -> None:
    base = tmp_path / "s"
    base.mkdir()
    assert add_doc(base, env, "a.md", b"# A\n").returncode == 0
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "md/.docrag-format").unlink()
    (outside / "format").write_bytes(FORMAT)
    (base / "md/.docrag-format").symlink_to(outside / "format")
    linked = add_doc(base, env, "b.md", b"# B\n")
    assert linked.returncode == 1 and "Remove links and retry." in linked.stderr, linked.stderr


def test_a_writer_waits_for_another_publication(tmp_path: Path, env: dict) -> None:
    """`docrag init` started while another writer holds the writer lock waits, then runs once it is released."""
    base = tmp_path / "s"
    base.mkdir()
    assert add_doc(base, env, "a.md", b"# A\n").returncode == 0
    lock = Lock(base / "md/.ingest.lock")
    try:
        writer = subprocess.Popen([str(RUST), "init", *roots(base)], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        time.sleep(0.5)
        assert writer.poll() is None
    finally:
        lock.__exit__()
    assert writer.wait(timeout=60) == 0, writer.stderr.read()


def figures_converter(figures: dict[str, bytes]):
    """docrag 0.4's converter interface: writes the figures into the stage and returns Markdown linking them."""
    from docrag_ingest import store

    def convert(stage: Path, md_name: str):
        assets = stage / (store.assets_stem(md_name) + "_assets")
        assets.mkdir()
        for name, data in figures.items():
            (assets / name).write_bytes(data)
        return "# Report\n" + "".join(f"![]({assets.name}/{n})\n" for n in figures), "fake-1"
    return convert


def test_init_finishes_python_publications_with_figures(tmp_path: Path, env: dict, golden) -> None:
    import hashlib

    base = tmp_path / "s"

    def make(folder):
        python_add(folder, "r.pdf", b"%PDF one", figures_converter({"fig_001.png": b"one", "fig_002.png": b"two"}))
        python_crash(folder, "r.pdf", b"%PDF two", figures_converter({"fig_001.png": b"new"}), replace=True)

    python_state(golden, base, make)
    assets = base / "md" / V1 / "r_assets"
    assert sorted(p.name for p in assets.iterdir()) == ["fig_001.png", "fig_002.png"]
    plan = pending(base / "md")
    assert plan["figures"] and plan["had_assets"] and plan["figure_set"]
    done = rust("init", base, env)
    assert done.returncode == 0, done.stderr
    assert {p.name: p.read_bytes() for p in assets.iterdir()} == {"fig_001.png": b"new"}
    row = manifests(base / "md")[plan["row"]["md_path"]]
    assert text(base / "md", row["md_path"]).startswith("# Report\n")
    assert row["raw_sha256"] == hashlib.sha256(b"%PDF two").hexdigest()
    assert not list((base / "md").rglob(".ingest-stage.*"))


def test_a_stage_changed_after_journalling_stays_journalled(tmp_path: Path, env: dict, golden) -> None:
    """A stage whose figures changed after journalling is never published. docrag 0.4 kept its plan journalled, which
    blocked the store; docrag 0.5.1 drops it, since the stage still holds everything it would have moved in."""
    base = tmp_path / "s"

    def make(folder):
        python_add(folder, "r.pdf", b"%PDF one", figures_converter({"fig_001.png": b"one", "fig_002.png": b"two"}))
        python_crash(folder, "r.pdf", b"%PDF three", figures_converter({"fig_001.png": b"third"}), replace=True)

    python_state(golden, base, make)
    plan = pending(base / "md")
    (base / "md" / plan["stage"] / "r_assets/fig_001.png").write_bytes(b"tampered")
    kept = rust("init", base, env)
    assert kept.returncode == 0 and "staged files are damaged" in kept.stderr, kept.stderr
    assets = base / "md" / V1 / "r_assets"
    assert {p.name: p.read_bytes() for p in assets.iterdir()} == {"fig_001.png": b"one", "fig_002.png": b"two"}
    assert not (base / "md/.pending.json").exists() and (base / plan["row"]["raw_path"]).is_file()


def _lose_stage(base: Path, plan: dict) -> None:
    shutil.rmtree(base / "md" / plan["stage"])


def _publish_then_lose_stage(base: Path, plan: dict) -> None:
    dest = base / "md" / plan["row"]["md_path"]
    os.replace(base / "md" / plan["stage"] / ".doc", dest)
    shutil.rmtree(base / "md" / plan["stage"])


def _tamper_markdown(base: Path, plan: dict) -> None:
    import zstandard

    (base / "md" / plan["stage"] / ".doc").write_bytes(zstandard.ZstdCompressor().compress(b"# tampered\n"))


def _lose_original(base: Path, plan: dict) -> None:
    original = base / plan["row"]["raw_path"]
    original.chmod(0o600)
    original.unlink()


def _occupy_destination(base: Path, plan: dict) -> None:
    (base / "md" / plan["row"]["md_path"] / "occupied").mkdir(parents=True)


def _impossible_name(base: Path, plan: dict) -> None:
    pending = base / "md/.pending.json"
    plan["row"]["md_path"] = f"{V1}/" + "n" * 300 + ".md.zst"
    plan["old"] = None
    pending.write_text(json.dumps(plan))


def _legacy_non_utf8_plan(base: Path, plan: dict) -> None:
    bad = json.loads(json.dumps(plan))
    bad["row"]["md_path"] = bad["row"]["md_path"].replace("/a.md", "/bad\udcff.md").replace("/b.md", "/bad\udcff.md")
    bad["old"] = None
    (base / "md/.pending.json").write_text(json.dumps([bad, plan]))


FAULTS = [None, _lose_stage, _publish_then_lose_stage, _tamper_markdown, _lose_original, _occupy_destination,
          _impossible_name, _legacy_non_utf8_plan]


# A replacement's destination holds the old document, so it cannot be occupied.
@pytest.mark.parametrize("fault, replace", [(f, r) for r in (False, True) for f in FAULTS
                                            if not (r and f is _occupy_destination)])
def test_python_journal_faults_replay_as_python_replayed_them(tmp_path: Path, env: dict, golden, fault,
                                                              replace) -> None:
    """The same damaged journal docrag 0.4 left, replayed by the next add of each writer, ends in the same store
    and the same success or failure."""
    base = tmp_path / "rs"

    def make(folder):
        python_add(folder, "a.md", b"# A\nold\n")
        python_crash(folder, "a.md" if replace else "b.md", b"# A\nnew\n", replace=replace)

    python_state(golden, base, make)
    plan = pending(base / "md")
    if fault:
        fault(base, plan)
    copy = tmp_path / "py"
    if golden.recording:
        shutil.copytree(base, copy, symlinks=True)
    (tmp_path / "next").mkdir()
    (tmp_path / "next/z.md").write_bytes(b"# Z\n")

    def next_add(store: Path, run) -> dict:
        r = run(["add", str(tmp_path / "next/z.md"), "--vendor", "acme", "--tool", "widget", "--version", "9",
                 "--no-index", *roots(store)], tmp_path, env)
        return {"ok": r.returncode == 0, "tree": tree(store)}

    got = next_add(base, docrag)
    if fault is _tamper_markdown:
        # docrag 0.5.1 departs from 0.4 here: nothing of the damaged stage was published, so its plan is dropped and
        # the add goes on, where 0.4 refused every write until a backup was restored.
        assert not golden.depart(lambda: next_add(copy, py_ingest))["ok"] and got["ok"]
        rows = (base / "md" / V1 / "manifest.tsv").read_text().splitlines()[1:]
        assert [row.split("\t")[0] for row in rows] == [f"{V1}/a.md.zst"] and plan["row"]["raw_sha256"] not in rows[0]
        assert not (base / "md/.pending.json").exists() and (base / plan["row"]["raw_path"]).is_file()
        assert (base / "md/docs/acme/widget/v9/z.md.zst").is_file()
        return
    golden.check(got, lambda: next_add(copy, py_ingest))
