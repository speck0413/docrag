"""The Rust writer's store core (docrag writer-store, rust/src/writer/) against the Python writer: the same lock
files exclude each other, either writer finishes the other's journal, and init, ownership and stage cleanup agree."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import RUST, docrag, write_cfg
from docrag_ingest import store

OPTS = store.IngestOpts("docs", "acme", "widget", "1.0")
ROOT = os.name != "nt" and os.geteuid() == 0  # root ignores permission bits


def roots(base: Path) -> list[str]:
    return ["--md", str(base / "md"), "--raw", str(base / "raw"), "--archive", str(base / "archive")]


def rust(action: str, base: Path, env: dict, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(RUST), "writer-store", action, *roots(base), *extra], env=env, capture_output=True,
                          text=True, timeout=120, stdin=subprocess.DEVNULL)


def python_add(base: Path, name: str, data: bytes, **opts) -> dict:
    with store.archive_directory(base / "archive"):
        return store.ingest_file(base / "md", base / "raw", name, data, store.replace(OPTS, **opts) if opts else OPTS)


class Crash(Exception):
    pass


def crash_after_journal(monkeypatch) -> None:
    """The Python writer stops right after writing md/.pending.json, before its own replay."""
    real = store.recover

    def recover(*args, **kwargs):
        if kwargs.get("archive_verified"):
            raise Crash
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "recover", recover)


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


def test_rust_init_and_python_init_agree(tmp_path: Path, env: dict) -> None:
    (tmp_path / "rs").mkdir()
    first = rust("init", tmp_path / "rs", env)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout) == {"store": str((tmp_path / "rs/md").resolve())}
    owner = (tmp_path / "rs/md/.docrag-owner").read_bytes()
    assert owner.startswith(b"md ") and len(owner) == 36
    for role in ("raw", "archive"):
        assert (tmp_path / f"rs/{role}/.docrag-owner").read_bytes() == role.encode() + owner[2:]
    assert (tmp_path / "rs/md/.docrag-format").read_bytes() == store.FORMAT
    rust_made = tree(tmp_path / "rs")
    with store.archive_directory(tmp_path / "rs/archive"):  # Python confirms the Rust store, keeping its ID
        store.init_store(tmp_path / "rs/md", tmp_path / "rs/raw", tmp_path / "rs/archive")
    assert (tmp_path / "rs/md/.docrag-owner").read_bytes() == owner
    python_add(tmp_path / "rs", "a.md", b"# A\nVcc 3.3 V\n")
    assert rust("init", tmp_path / "rs", env).returncode == 0  # a store with documents is confirmed, not changed
    assert (tmp_path / "rs/md/.docrag-owner").read_bytes() == owner

    (tmp_path / "py").mkdir()  # and the other way round
    store.init_store(tmp_path / "py/md", tmp_path / "py/raw", tmp_path / "py/archive")
    made = tree(tmp_path / "py")
    py_owner = (tmp_path / "py/md/.docrag-owner").read_bytes()
    assert rust("init", tmp_path / "py", env).returncode == 0
    assert tree(tmp_path / "py") == made and (tmp_path / "py/md/.docrag-owner").read_bytes() == py_owner
    assert made == rust_made  # the same files with the same contents (IDs and lock lines aside)


def test_rust_init_refuses_what_python_init_refuses(tmp_path: Path, env: dict) -> None:
    def init(name: str, **paths: Path) -> subprocess.CompletedProcess:
        base = tmp_path / name
        args = {"md": base / "md", "raw": base / "raw", "archive": base / "archive", **paths}
        return subprocess.run([str(RUST), "writer-store", "init", *(f for k, v in args.items() for f in (f"--{k}", str(v)))],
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


def test_python_and_rust_writers_exclude_each_other(tmp_path: Path, env: dict) -> None:
    base = tmp_path / "s"
    (base / "md").mkdir(parents=True)
    store.init_store(base / "md", base / "raw", base / "archive")
    with store.Lock(base / "md/.ingest.lock"):  # Python holds the writer lock: Rust's offline cleanup refuses
        busy = rust("clean-stages", base, env)
        assert busy.returncode == 1 and "Busy lock" in busy.stderr and f"pid={os.getpid()} " in busy.stderr
        assert "Check the writer and retry." in busy.stderr

    fresh = tmp_path / "fresh"  # Rust takes md's lock, then waits for raw's owner lock, which Python holds
    fresh.mkdir()
    with store.Lock(fresh / "raw/.owner.lock"):
        writer = subprocess.Popen([str(RUST), "writer-store", "init", *roots(fresh)], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 60
            while True:
                assert writer.poll() is None and time.monotonic() < deadline, writer.communicate()
                if not (fresh / "md/.ingest.lock").exists():  # Rust creates it only to lock it, after its checks
                    time.sleep(0.05)
                    continue
                try:
                    with store.Lock(fresh / "md/.ingest.lock", 0):
                        pass
                except ValueError as exc:  # Rust holds it: Python sees its owner line
                    assert f"pid={writer.pid} " in str(exc) and "Busy lock" in str(exc)
                    break
                assert writer.poll() is None and time.monotonic() < deadline, writer.communicate()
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
    with store.Lock(fresh / "md/.ingest.lock", 0):  # released when Rust exits
        pass


def test_a_held_lock_file_counts_as_a_leftover(tmp_path: Path) -> None:
    """Python's init reads a lock another writer holds as Rust's does: on Windows its locked first byte cannot be
    read (ERROR_LOCK_VIOLATION), so only the owner text after it is checked."""
    with store.Lock(tmp_path / "raw/.owner.lock"), store.Lock(tmp_path / "md/.ingest.lock"):
        assert store._only_leftovers("raw", tmp_path / "raw")
        assert store._only_leftovers("md", tmp_path / "md")
    (tmp_path / "raw/.owner.lock").write_bytes(b"someone's file")
    with open(tmp_path / "raw/.owner.lock", "r+b") as file:
        store._lock_file(file)
        assert not store._only_leftovers("raw", tmp_path / "raw")


def test_rust_finishes_a_python_journal(tmp_path: Path, env: dict, monkeypatch) -> None:
    base = tmp_path / "s"
    (base / "md").mkdir(parents=True)
    python_add(base, "a.md", b"# A\nbefore\n")
    with monkeypatch.context() as patch:
        crash_after_journal(patch)
        with pytest.raises(Crash):
            python_add(base, "b.md", b"# B\nnew\n")
    pending = json.loads((base / "md/.pending.json").read_bytes())
    assert pending["row"]["md_path"].endswith("/b.md.zst") and (base / "md" / pending["stage"] / ".doc").is_file()
    abandoned = base / "md/docs/acme/widget/v1.0/.ingest-stage.0123456789abcdef0123456789abcdef"
    abandoned.mkdir()  # a writer killed during conversion: no journal names it
    (abandoned / ".lock").write_bytes(b"")
    cfg = write_cfg(tmp_path / "cfg", md=base / "md")
    refused = docrag(["grep", "before"], cfg, env)
    assert refused.returncode and "needs recovery" in refused.stderr  # readers refuse a journalled store
    done = rust("recover", base, env)
    assert done.returncode == 0, done.stderr
    assert not (base / "md/.pending.json").exists()
    rows = store.load_all_manifests(base / "md")
    assert sorted(rows) == ["docs/acme/widget/v1.0/a.md.zst", "docs/acme/widget/v1.0/b.md.zst"]
    b = rows["docs/acme/widget/v1.0/b.md.zst"]
    assert store.read_text_maybe_zst(base / "md" / b.md_path, b) == "# B\nnew\n"
    assert (base / b.raw_path).read_bytes() == b"# B\nnew\n"
    assert "new" in docrag(["grep", "new"], cfg, env).stdout
    assert not list((base / "md").rglob(".ingest-stage.*"))  # the journalled stage and the abandoned one
    python_add(base, "c.md", b"# C\n")  # Python continues on the store Rust finished
    assert len(store.load_all_manifests(base / "md")) == 3


def test_rust_finishes_a_python_replacement(tmp_path: Path, env: dict, monkeypatch) -> None:
    base = tmp_path / "s"
    (base / "md").mkdir(parents=True)
    old = python_add(base, "a.md", b"# A\nbefore\n")
    with monkeypatch.context() as patch:
        crash_after_journal(patch)
        with pytest.raises(Crash):
            python_add(base, "a.md", b"# A\nafter\n", replace=True)
    plan = json.loads((base / "md/.pending.json").read_bytes())
    assert plan["old"]["raw_path"] == old["raw_path"] and plan["row"]["raw_path"] != old["raw_path"]
    done = rust("recover", base, env)
    assert done.returncode == 0, done.stderr
    row = store.load_all_manifests(base / "md")[old["path"]]
    assert store.read_text_maybe_zst(base / "md" / row.md_path, row) == "# A\nafter\n"
    assert not (base / old["raw_path"]).exists()  # the replaced original is retired from raw/...
    archived = base / "archive" / old["raw_path"][4:]
    assert archived.read_bytes() == b"# A\nbefore\n"  # ...and kept, read-only, in the archive
    assert not os.access(archived, os.W_OK) or ROOT
    assert not os.access(base / row.raw_path, os.W_OK) or ROOT
    assert not (base / old["raw_path"]).parent.exists()  # its empty folder too


def test_python_finishes_a_rust_journal(tmp_path: Path, env: dict) -> None:
    base = tmp_path / "s"
    (base / "md").mkdir(parents=True)
    python_add(base, "a.md", b"# A\n")
    rows = store.load_all_manifests(base / "md")
    a = rows["docs/acme/widget/v1.0/a.md.zst"]

    def publication(name: str, text: bytes, latest: bool = True) -> dict:
        source = tmp_path / name
        source.write_bytes(text)
        digest = store.sha256_hex(text)
        stage = f"docs/acme/widget/v1.0/.ingest-stage.{os.urandom(16).hex()}"
        (base / "md" / stage).mkdir()
        (base / "md" / stage / ".doc").write_bytes(text)
        row = store.Meta(f"docs/acme/widget/v1.0/{name}", f"raw/docs/acme/widget/v1.0-{digest[:12]}/{name}", digest,
                         "docs", "acme", "widget", "v1.0", latest, 1.0, "", "", "", name, "", digest)
        return {"plan": dict(stage=stage, row=vars(row), old=None, figures=False, had_assets=False, figure_set=""),
                "source": str(source)}

    def commit(*pubs: dict) -> subprocess.CompletedProcess:
        spec = tmp_path / "plans.json"
        spec.write_text(json.dumps({"plans": [p["plan"] for p in pubs], "sources": [p["source"] for p in pubs]}))
        return rust("commit", base, env, "--plans", str(spec))

    ok = commit(publication("b.md", b"# B\n"))  # a whole Rust publication, read by Python and the reader
    assert ok.returncode == 0, ok.stderr
    rows = store.load_all_manifests(base / "md")
    assert sorted(rows) == [a.md_path, "docs/acme/widget/v1.0/b.md"]
    assert store.read_text_maybe_zst(base / "md/docs/acme/widget/v1.0/b.md", rows["docs/acme/widget/v1.0/b.md"]) == "# B\n"
    assert "# B" in docrag(["read", "docs/acme/widget/v1.0/b.md"], write_cfg(tmp_path / "cfg", md=base / "md"), env).stdout

    # Rust journals, then its replay fails after the documents are in place (the publication marker can't be
    # written): the journal stays, and Python's next add finishes it.
    (base / "md/.publication").unlink()
    (base / "md/.publication/blocked").mkdir(parents=True)
    stuck = commit(publication("c.md", b"# C\n"), publication("d.md", b"# D\n"))
    assert stuck.returncode == 1 and "docrag error" in stuck.stderr
    journal = json.loads((base / "md/.pending.json").read_bytes())
    assert [p["row"]["md_path"] for p in journal] == ["docs/acme/widget/v1.0/c.md", "docs/acme/widget/v1.0/d.md"]
    shutil.rmtree(base / "md/.publication")
    python_add(base, "e.md", b"# E\n")
    assert not (base / "md/.pending.json").exists() and not list((base / "md").rglob(".ingest-stage.*"))
    assert len(store.load_all_manifests(base / "md")) == 5

    if os.name != "nt" and not ROOT:
        # The replay can't read the manifest: nothing is applied, the journal and the installed original stay, and
        # Python's clean-stages publishes them once the manifest is readable again.
        manifest = base / "md/docs/acme/widget/v1.0/manifest.tsv"
        manifest.chmod(0)
        try:
            pub = publication("f.md", b"# F\n", latest=False)
            stuck = commit(pub)
            assert stuck.returncode == 1 and "Writers need write access" in stuck.stderr, stuck.stderr
            assert (base / "md/.pending.json").exists() and (base / pub["plan"]["row"]["raw_path"]).is_file()
            assert not (base / "md/docs/acme/widget/v1.0/f.md").exists()
        finally:
            manifest.chmod(0o644)
        assert store.clean_stages(base / "md", base / "raw") >= 0
        rows = store.load_all_manifests(base / "md")
        assert not rows["docs/acme/widget/v1.0/f.md"].is_latest and len(rows) == 6


def test_an_interrupted_python_claim_is_finished_by_rust(tmp_path: Path, env: dict, monkeypatch) -> None:
    base = tmp_path / "s"
    for role in ("md", "raw", "archive"):
        (base / role).mkdir(parents=True)
    real = store.atomic_write
    calls = []

    def stop_after_first_marker(path, *args, **kwargs):
        real(path, *args, **kwargs)
        if path.name == ".docrag-owner":
            calls.append(path)
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic_write", stop_after_first_marker)
        with pytest.raises(Crash):
            store.init_store(base / "md", base / "raw", base / "archive")
    claim = json.loads((base / "md/.claim.json").read_bytes())
    assert [p.parent.name for p in calls] == ["archive"]  # the shared archive is reserved first
    moved = tmp_path / "moved"  # the claim is finished only with its original roots
    shutil.copytree(base, moved)
    wrong = rust("init", moved, env)
    assert wrong.returncode == 1 and "Retry the first claim with its original roots" in wrong.stderr
    done = rust("init", base, env)
    assert done.returncode == 0, done.stderr
    for role in ("md", "raw", "archive"):
        assert (base / role / ".docrag-owner").read_bytes() == f"{role} {claim['id']}\n".encode()
    assert not (base / "md/.claim.json").exists()
    store.validate_roots(base / "md", base / "raw")


def test_rust_refuses_foreign_and_damaged_stores(tmp_path: Path, env: dict) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    for base in (one, two):
        (base / "md").mkdir(parents=True)
        python_add(base, "a.md", b"# A\n")
    swapped = subprocess.run([str(RUST), "writer-store", "recover", "--md", str(one / "md"), "--raw", str(two / "raw"),
                              "--archive", str(one / "archive")], env=env, capture_output=True, text=True, timeout=60)
    assert swapped.returncode == 1 and "Store ownership mismatch between Markdown" in swapped.stderr
    owner = (one / "md/.docrag-owner").read_text().split()[1]
    expected = rust("recover", one, {**env, "DOCRAG_EXPECTED_STORE_ID": "f" * 32})
    assert expected.returncode == 1 and "Restore the expected storage mount" in expected.stderr
    assert rust("recover", one, {**env, "DOCRAG_EXPECTED_STORE_ID": owner}).returncode == 0
    (one / "md/.docrag-format").write_bytes(b"0.9.0\n")
    unknown = rust("recover", one, env)
    assert unknown.returncode == 1 and "Unknown store format. Use a writer matching this store." in unknown.stderr
    (one / "md/.docrag-format").write_bytes(store.FORMAT)
    for contents in (b"[]", b"{}", b"not json", b'[{"stage": 1}]', json.dumps([{"stage": "x"}]).encode()):
        (two / "md/.pending.json").write_bytes(contents)
        result = rust("clean-stages", two, env)
        assert result.returncode == 1 and "Invalid md/.pending.json" in result.stderr
        assert (two / "md/.pending.json").read_bytes() == contents
    (two / "md/.pending.json").unlink()
    lost = two / "md/docs/acme/widget/v1.0/.ingest-stage.0123456789abcdef0123456789abcdef"
    row = store.load_all_manifests(two / "md")["docs/acme/widget/v1.0/a.md.zst"]
    plan = dict(stage=lost.relative_to(two / "md").as_posix(), row=vars(store.replace(row, title="new")), old=vars(row),
                figures=False, had_assets=False, figure_set="")
    (two / "md/.pending.json").write_text(json.dumps(plan))  # its stage is gone and the old text is still there
    kept = rust("clean-stages", two, env)
    assert kept.returncode == 1 and "remains journalled" in kept.stderr and "clean-stages again" in kept.stderr
    assert json.loads(kept.stdout) == {"removed": 0} and (two / "md/.pending.json").exists()
    # The public command and docrag-ingest's say the same.
    public, python = (subprocess.run([*program, "clean-stages", *roots(two)], env=env, capture_output=True, text=True,
                                     timeout=120, stdin=subprocess.DEVNULL)
                      for program in ([str(RUST)], [sys.executable, "-m", "docrag_ingest"]))
    assert public.returncode == python.returncode == 1 and public.stdout == python.stdout
    assert public.stderr.splitlines()[-1] == python.stderr.splitlines()[-1] == (
        "A publication remains journalled, so readers still refuse the store. Fix the problems reported above and "
        "run docrag-ingest clean-stages again.")


def test_stage_cleanup_matches_python(tmp_path: Path, env: dict) -> None:
    base = tmp_path / "a"
    (base / "md").mkdir(parents=True)
    python_add(base, "a.md", b"# A\n")
    version = base / "md/docs/acme/widget/v1.0"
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
    shutil.copytree(base, copy, symlinks=True)
    with store.archive_directory(copy / "archive"):
        removed = store.clean_stages(copy / "md", copy / "raw")
    result = rust("clean-stages", base, env)
    assert result.returncode == 0, result.stderr
    assert removed == 10 and json.loads(result.stdout) == {"removed": removed}  # 3 stages, 3 temporaries, 4 folders
    assert tree(base) == tree(copy)
    assert (version / ".not-a-stage").is_dir() and (base / "raw/docs/acme/widget/keep-me").is_dir()

    held = version / ".ingest-stage.22222222222222222222222222222222"  # a live writer's lease is respected
    held.mkdir()
    with store.Lock(held / ".lock"):
        assert rust("clean-stages", base, env).returncode == 0
        assert held.is_dir()
    assert json.loads(rust("clean-stages", base, env).stdout) == {"removed": 1} and not held.exists()
    bad = version / ".ingest-stage.33333333333333333333333333333333"
    bad.mkdir()
    (bad / ".batch").write_bytes(b"../../../../escape/.ingest-stage.33333333333333333333333333333333")
    refused = rust("clean-stages", base, env)
    assert refused.returncode == 1 and "Invalid stage owner" in refused.stderr and bad.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_rust_refuses_links_out_of_the_store(tmp_path: Path, env: dict) -> None:
    base = tmp_path / "s"
    (base / "md").mkdir(parents=True)
    python_add(base, "a.md", b"# A\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "md/.docrag-format").unlink()
    (outside / "format").write_bytes(store.FORMAT)
    (base / "md/.docrag-format").symlink_to(outside / "format")
    linked = rust("recover", base, env)
    assert linked.returncode == 1 and "Remove links and retry." in linked.stderr


def test_a_rust_writer_waits_for_a_python_publication(tmp_path: Path, env: dict) -> None:
    """A Rust recovery started while Python holds the writer lock waits, then runs once Python is done."""
    base = tmp_path / "s"
    (base / "md").mkdir(parents=True)
    python_add(base, "a.md", b"# A\n")
    lock = store.Lock(base / "md/.ingest.lock")
    try:
        writer = subprocess.Popen([str(RUST), "writer-store", "recover", *roots(base)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.5)
        assert writer.poll() is None
    finally:
        lock.__exit__()
    assert writer.wait(timeout=60) == 0, writer.stderr.read()


def test_rust_finishes_python_publications_with_figures(tmp_path: Path, env: dict, monkeypatch) -> None:
    base = tmp_path / "s"
    (base / "md").mkdir(parents=True)

    def converter(figures: dict[str, bytes]):
        def convert(stage: Path, md_name: str):
            assets = stage / (store.assets_stem(md_name) + "_assets")
            assets.mkdir()
            for name, data in figures.items():
                (assets / name).write_bytes(data)
            return "# Report\n" + "".join(f"![]({assets.name}/{n})\n" for n in figures), "fake-1"
        return convert

    def add(data: bytes, figures: dict[str, bytes], **opts):
        o = store.replace(OPTS, **opts)
        with store.archive_directory(base / "archive"):
            return store.ingest_file(base / "md", base / "raw", "r.pdf", data, o, converter(figures))

    first = add(b"%PDF one", {"fig_001.png": b"one", "fig_002.png": b"two"})
    assets = base / "md/docs/acme/widget/v1.0/r_assets"
    assert sorted(p.name for p in assets.iterdir()) == ["fig_001.png", "fig_002.png"]
    with monkeypatch.context() as patch:
        crash_after_journal(patch)
        with pytest.raises(Crash):
            add(b"%PDF two", {"fig_001.png": b"new"}, replace=True)
    plan = json.loads((base / "md/.pending.json").read_bytes())
    assert plan["figures"] and plan["had_assets"] and plan["figure_set"]
    done = rust("recover", base, env)
    assert done.returncode == 0, done.stderr
    assert {p.name: p.read_bytes() for p in assets.iterdir()} == {"fig_001.png": b"new"}
    row = store.load_all_manifests(base / "md")[first["path"]]
    assert store.read_text_maybe_zst(base / "md" / row.md_path, row).startswith("# Report\n")
    assert row.raw_sha256 == store.sha256_hex(b"%PDF two") and not list((base / "md").rglob(".ingest-stage.*"))

    # A stage whose figures changed after journalling is never published: the plan stays journalled.
    with monkeypatch.context() as patch:
        crash_after_journal(patch)
        with pytest.raises(Crash):
            add(b"%PDF three", {"fig_001.png": b"third"}, replace=True)
    plan = json.loads((base / "md/.pending.json").read_bytes())
    (base / "md" / plan["stage"] / "r_assets/fig_001.png").write_bytes(b"tampered")
    kept = rust("recover", base, env)
    assert kept.returncode == 1 and "remains journalled" in kept.stderr
    assert {p.name: p.read_bytes() for p in assets.iterdir()} == {"fig_001.png": b"new"}
    assert (base / "md/.pending.json").exists()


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
    if plan["old"]:
        pytest.skip("a replacement's destination holds the old document")
    (base / "md" / plan["row"]["md_path"] / "occupied").mkdir(parents=True)


def _impossible_name(base: Path, plan: dict) -> None:
    pending = base / "md/.pending.json"
    plan["row"]["md_path"] = "docs/acme/widget/v1.0/" + "n" * 300 + ".md.zst"
    plan["old"] = None
    pending.write_text(json.dumps(plan))


def _legacy_non_utf8_plan(base: Path, plan: dict) -> None:
    bad = json.loads(json.dumps(plan))
    bad["row"]["md_path"] = bad["row"]["md_path"].replace("/a.md", "/bad\udcff.md").replace("/b.md", "/bad\udcff.md")
    bad["old"] = None
    (base / "md/.pending.json").write_text(json.dumps([bad, plan]))


@pytest.mark.parametrize("fault", [None, _lose_stage, _publish_then_lose_stage, _tamper_markdown, _lose_original,
                                   _occupy_destination, _impossible_name, _legacy_non_utf8_plan])
@pytest.mark.parametrize("replace", [False, True])
def test_rust_and_python_replay_faults_alike(tmp_path: Path, env: dict, monkeypatch, fault, replace) -> None:
    """The same damaged journal, replayed by each writer, ends in the same store and the same success or failure."""
    base = tmp_path / "rs"
    (base / "md").mkdir(parents=True)
    python_add(base, "a.md", b"# A\nold\n")
    with monkeypatch.context() as patch:
        crash_after_journal(patch)
        with pytest.raises(Crash):
            python_add(base, "a.md" if replace else "b.md", b"# A\nnew\n", replace=replace)
    plan = json.loads((base / "md/.pending.json").read_bytes())
    if fault:
        fault(base, plan)
    copy = tmp_path / "py"
    shutil.copytree(base, copy, symlinks=True)
    try:
        with store.archive_directory(copy / "archive"):
            store.recover_add(copy / "md", copy / "raw")
        python_ok = True
    except (ValueError, OSError):
        python_ok = False
    result = rust("recover", base, env)
    assert (result.returncode == 0) == python_ok, result.stderr
    assert tree(base) == tree(copy)
