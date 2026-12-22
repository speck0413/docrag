"""Hermetic fixtures. Each test gets its own folder, config, store and temp dir; servers bind 127.0.0.1 on free
ports; search uses the offline `hash` embedder; no user config, no network, no model downloads.

docrag 0.4's writer was a Python program (`docrag-ingest`). Its answers to the scenarios here are kept as goldens in
tests/goldens/ (the `golden` fixture), recorded from the last commit that had it (60253f9) by
scripts/record_goldens.py, so the Rust writer is still checked against them: stores, stdout, error sentences."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# The goldens record file and folder modes, so every test (and every program it starts) runs under the umask they
# were recorded with (scripts/record_goldens.py sets the same one), not the machine's.
UMASK = 0o002
if os.name != "nt":
    os.umask(UMASK)

def png_bytes(red=0):
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (1, 1), (red, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


REPO = Path(__file__).resolve().parents[1]
RUST = REPO / "target" / "release" / ("docrag.exe" if os.name == "nt" else "docrag")
# The static MUSL build cannot load pdfium, so it refuses a PDF that keeps a figure (a documented limit); the
# behaviour of such PDFs is tested on every other build. A static Linux program names no ELF interpreter.
STATIC_BUILD = os.name != "nt" and RUST.is_file() and b"ld-linux" not in RUST.read_bytes()[:8192]
needs_pdfium = pytest.mark.skipif(STATIC_BUILD, reason="the static build refuses PDFs that keep a figure")
# The pdfium library pypdfium2 ships, which the writer loads to read the text inside PDF figures (the bundles carry
# the same file beside docrag).
PDFIUM = Path(importlib.util.find_spec("pypdfium2_raw").origin).with_name(
    "pdfium.dll" if os.name == "nt" else "libpdfium.dylib" if sys.platform == "darwin" else "libpdfium.so")

# Recording goldens (scripts/record_goldens.py): the src/ folder of docrag 0.4's Python writer at 60253f9, which this
# interpreter can import. Empty in an ordinary run, where the goldens are read instead.
RECORD = os.environ.get("DOCRAG_RECORD_GOLDENS", "")
# The Python writer's command line, only while recording.
PY_WRITER = [sys.executable, "-m", "docrag_ingest"] if RECORD else None
GOLDENS = REPO / "tests" / "goldens"
# Where docrag 0.4 on Windows answered differently (its own paths, Pillow's zlib, ...): the answers recorded there
# from the same commit, kept only where they differ from the Linux ones. They take precedence on Windows.
WINDOWS_GOLDENS = GOLDENS / "windows"


def stored_goldens(module: str) -> dict:
    """The goldens of one test module for this platform."""
    path = GOLDENS / f"{module}.json"
    stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    windows = WINDOWS_GOLDENS / f"{module}.json"
    if os.name == "nt" and windows.exists():
        stored.update(json.loads(windows.read_text(encoding="utf-8")))
    return stored


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    e = {k: v for k, v in os.environ.items() if not k.startswith(("DOCRAG_", "FASTEMBED_"))}
    e.update({"DOCRAG_EMBED_MODEL": "hash", "FASTEMBED_CACHE_PATH": str(tmp_path / "models"),
              "TMPDIR": str(tmp_path / "tmp"), "TEMP": str(tmp_path / "tmp"), "TMP": str(tmp_path / "tmp"),
              "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
              "DOCRAG_PDFIUM": str(PDFIUM)})
    if RECORD:
        e["PYTHONPATH"] = RECORD
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("DOCRAG_EMBED_MODEL", "hash")  # for in-process Python calls while recording
    return e


def toml_str(s: str | Path) -> str:
    return json.dumps(str(s))  # a JSON string is a valid TOML basic string


def write_cfg(folder: Path, *, md: Path | None = None, url: str | None = None, allow_upload: bool = False,
              search: bool = False, extra: str = "") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    lines = [f"allow_upload = {str(allow_upload).lower()}", f"search = {str(search).lower()}"]
    if url:
        lines += ['mode = "remote"', f"server_url = {toml_str(url)}"]
    lines.append(extra)
    if md:
        lines += ["[paths]", f"md_dir = {toml_str(md)}", f"raw_dir = {toml_str(md.parent / 'raw')}",
                  f"archive_dir = {toml_str(md.parent / 'archive')}"]
    (folder / "docrag.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder


def docrag(args: list[str], cwd: Path, env: dict[str, str], stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([str(RUST), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
                          input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL)


def ingest(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    """A writer command (`docrag add`, `init`, `index`, `clean-stages`, `onedrive`, `sharepoint`): docrag-ingest's
    commands in docrag 0.4, with the same arguments."""
    return subprocess.run([str(RUST), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
                          stdin=subprocess.DEVNULL)


def py_config(args: list[str], cwd: Path, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """The arguments and environment that give docrag-ingest the configuration docrag would read, plus
    `converter = "docmill"`: the Python writer converted with Docling unless told otherwise, docrag always with
    docmill. The copy sits beside the configuration (relative paths in it resolve the same) as .docrag-py.toml."""
    args, env = list(args), dict(env)
    given = None
    for i, a in enumerate(args):
        if a == "--config":
            given = Path(args[i + 1])
            del args[i:i + 2]
            break
        if a.startswith("--config="):
            given = Path(a.split("=", 1)[1])
            del args[i]
            break
    given = given or (Path(env.pop("DOCRAG_CONFIG")) if env.get("DOCRAG_CONFIG") else None)
    env.pop("DOCRAG_CONFIG", None)
    if given is None and (cwd / "docrag.toml").exists():
        given = cwd / "docrag.toml"
    given = given if given is None or given.is_absolute() else cwd / given
    text = given.read_text(encoding="utf-8") if given and given.is_file() else ""
    import tomllib

    try:
        has = "converter" in tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        has = True  # a broken file is the test's point: pass it as it is
    if has and given:
        return ["--config", str(given), *args], env
    copy = (given.parent if given else cwd) / ".docrag-py.toml"
    copy.write_text('converter = "docmill"\n' + text, encoding="utf-8")
    return ["--config", str(copy), *args], env


def py_ingest(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    """docrag-ingest itself (with docmill as its converter), while recording goldens only."""
    assert PY_WRITER, "The Python writer runs only while recording goldens (scripts/record_goldens.py)."
    args, env = py_config(args, cwd, env)
    return subprocess.run([*PY_WRITER, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
                          stdin=subprocess.DEVNULL)


def add(store: Path, files: list[Path], cwd: Path, env: dict[str, str], *, vendor: str = "acme", tool: str = "widget",
        version: str = "1.0", extra: list[str] | None = None) -> subprocess.CompletedProcess:
    """`docrag add` files into `store` (md/ and raw/ inside it)."""
    return ingest(["add", *map(str, files), "--md", str(store / "md"), "--raw", str(store / "raw"),
                   "--archive", str(store / "archive"),
                   "--vendor", vendor, "--tool", tool, "--version", version, *(extra or [])], cwd, env)


# ---------- goldens: docrag 0.4's Python writer, recorded ----------

def jsonable(value, subs: list[tuple[str, str]] = ()):
    """A value as the goldens keep it: JSON, with bytes as text when they are short UTF-8, base64 when short, else
    their SHA-256 and size; `subs` replaces run-specific strings (temporary folders) in every string."""
    if isinstance(value, dict):
        return {str(jsonable(k, subs)): jsonable(v, subs) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v, subs) for v in value]
    if isinstance(value, Path):
        value = str(value)
    if isinstance(value, str):
        for old, new in subs:
            value = value.replace(old, new)
        return value
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value)
        try:
            if len(value) <= 2000:
                return {"text": jsonable(value.decode("utf-8"), subs)}
        except UnicodeDecodeError:
            pass
        if len(value) <= 256:
            return {"base64": base64.b64encode(value).decode()}
        return {"sha256": hashlib.sha256(value).hexdigest(), "size": len(value)}
    return value


_recorded: dict[str, dict[str, list]] = {}
# docrag-ingest's commands are docrag's now: the Python writer's answers are kept with the program renamed.
RENAMES = [("docrag-ingest error: ", "docrag error: "), ("docrag-ingest warning: ", "docrag warning: "),
           ("docrag-ingest result: ", "docrag result: "), ("docrag-ingest ", "docrag ")]


class Golden:
    """The Python writer's answers for one test, in order. `check(rust, python)` asserts that `rust` equals the
    Python writer's answer: while recording, `python()` runs it and the answer is kept; otherwise it is read from
    tests/goldens/<module>.json. Pass `subs` (old, new) pairs to mask what varies per run, and `normalize` to
    compare both answers in a form that holds on every platform. Windows reads the Linux goldens with the Windows
    ones (WINDOWS_GOLDENS) in place of those that differ."""

    def __init__(self, node, tmp_path: Path) -> None:
        self.module = Path(str(node.fspath)).stem
        self.key = node.nodeid.split("::", 1)[1]
        self.subs = [(str(tmp_path), "<tmp>"), (json.dumps(str(tmp_path))[1:-1], "<tmp>")]
        self.values: list = []
        if not RECORD:
            stored = stored_goldens(self.module)
            if self.key not in stored:
                pytest.fail(f"No golden for {self.module}::{self.key}. Record it with scripts/record_goldens.py.")
            self.expected = stored[self.key]

    @property
    def recording(self) -> bool:
        return bool(RECORD)

    def check(self, rust, python=None, *, subs: list[tuple[str, str]] = (), normalize=None):
        """Assert `rust` equals the Python writer's answer and return that answer (as recorded JSON)."""
        subs = [*subs, *self.subs]
        got = jsonable(rust, subs)
        if RECORD:
            want = jsonable(jsonable(python() if callable(python) else python, subs), RENAMES)
            self.values.append(want)
        else:
            assert len(self.values) < len(self.expected), "More checks than the golden has. Record it again."
            want = self.expected[len(self.values)]
            self.values.append(want)
        mine, theirs = (normalize(got), normalize(want)) if normalize else (got, want)
        assert mine == theirs, _first_difference(mine, theirs)
        return want

    def depart(self, python=None, *, subs: list[tuple[str, str]] = ()):
        """docrag deliberately answers differently from docrag 0.4 here: count 0.4's answer as checked and return it. The
        test asserts docrag's own answer and says why."""
        if RECORD:
            self.values.append(jsonable(jsonable(python() if callable(python) else python, [*subs, *self.subs]), RENAMES))
        else:
            assert len(self.values) < len(self.expected), "More checks than the golden has. Record it again."
            self.values.append(self.expected[len(self.values)])
        return self.values[-1]

    def stop_here(self) -> None:
        """The test ends early on this platform (say, a check root or Windows cannot make): the checks after this
        point are not run, so they count as done. Recording must run every check: on Windows such a test is not
        recorded and keeps its Linux golden."""
        if RECORD and os.name == "nt":
            pytest.skip("Not every check runs on Windows: this test keeps its Linux golden.")
        assert not RECORD, "Record the goldens where every check runs (Linux, not as root)."
        self.values = list(self.expected)

    def done(self) -> None:
        if RECORD:
            _recorded.setdefault(self.module, {})[self.key] = self.values
        else:
            assert len(self.values) == len(self.expected), "Fewer checks than the golden has. Record it again."


def _first_difference(got, want, where="") -> str:
    if type(got) is not type(want):
        return f"at {where or 'top'}: Rust {got!r:.300} != Python {want!r:.300}"
    if isinstance(got, dict):
        for k in sorted(set(got) | set(want)):
            if k not in got or k not in want:
                return f"at {where}/{k}: only in {'Rust' if k in got else 'Python'}"
            if got[k] != want[k]:
                return _first_difference(got[k], want[k], f"{where}/{k}")
    if isinstance(got, list):
        if len(got) != len(want):
            return f"at {where}: Rust has {len(got)} items, Python {len(want)}: {got!r:.300} != {want!r:.300}"
        for i, (a, b) in enumerate(zip(got, want)):
            if a != b:
                return _first_difference(a, b, f"{where}[{i}]")
    return f"at {where or 'top'}: Rust {got!r:.500} != Python {want!r:.500}"


@pytest.fixture
def golden(request, tmp_path: Path):
    g = Golden(request.node, tmp_path)
    yield g
    if not hasattr(request.node, "rep_call") or request.node.rep_call.passed:
        g.done()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    rep = yield
    setattr(item, "rep_" + rep.when, rep)
    return rep


def pytest_sessionfinish(session, exitstatus):
    if not RECORD:
        return
    # Linux records the goldens; Windows records into WINDOWS_GOLDENS only the answers that differ from them.
    folder = WINDOWS_GOLDENS if os.name == "nt" else GOLDENS
    folder.mkdir(exist_ok=True)
    for module, tests in _recorded.items():
        path = folder / f"{module}.json"
        stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if os.name == "nt":
            linux = GOLDENS / f"{module}.json"
            linux = json.loads(linux.read_text(encoding="utf-8")) if linux.exists() else {}
            for key, values in tests.items():
                stored.pop(key, None)
                if linux.get(key) != values:
                    stored[key] = values
        else:
            stored.update(tests)
        if stored:
            path.write_text(json.dumps(stored, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8",
                            newline="\n")
        else:
            path.unlink(missing_ok=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, cwd: Path, env: dict[str, str]) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc = subprocess.Popen([str(RUST), "serve", "--port", str(self.port)], cwd=cwd, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for _ in range(200):
            try:
                urllib.request.urlopen(self.url + "/v1/health", timeout=1)
                return
            except OSError:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"server exited: {self.proc.stderr.read()}")
                time.sleep(0.05)
        self.stop()
        raise RuntimeError("server did not start")

    def get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(self.url + path, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as he:
            return he.code, json.loads(he.read())

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as he:
            return he.code, json.loads(he.read())

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=10)


@pytest.fixture
def serve(env: dict[str, str]):
    started: list[Server] = []

    def start(cwd: Path) -> Server:
        s = Server(cwd, env)
        started.append(s)
        return s

    yield start
    for s in started:
        s.stop()


DS_V1 = """# Widget Datasheet

<!-- page: 1 -->
Pitch 0.4 mm
## Electrical
Vcc 3.3 V
![fig_001 (p.1): Outline](ds_assets/fig_001.png)
> [figure caption — test-model, unverified, p.1]
> Pitch 0.4 mm shown
"""


@pytest.fixture
def corpus(tmp_path: Path, env: dict[str, str]) -> Path:
    """A store written by docrag add: acme/widget v1.0 (ds.md, 'my notes.txt', sub/deep.md) and v2.0 (ds.md),
    plus internal/acme/policy v1.0. Returns the work folder; the store is work/store."""
    work = tmp_path / "work"
    src = work / "src"
    (src / "v1" / "sub").mkdir(parents=True)
    (src / "v1" / "ds.md").write_text(DS_V1, encoding="utf-8")
    (src / "v1" / "my notes.txt").write_bytes(b"note one\r\nline two\n")
    (src / "v1" / "sub" / "deep.md").write_text("# Deep\nVcc 1.8 V in deep\n", encoding="utf-8")
    (src / "v2").mkdir()
    (src / "v2" / "ds.md").write_text(DS_V1.replace("3.3 V", "5 V"), encoding="utf-8")
    for v in ("v1", "v2"):  # the figure arrives with its Markdown, as an import or a conversion supplies it
        (src / v / "ds_assets").mkdir()
        (src / v / "ds_assets" / "fig_001.png").write_bytes(png_bytes(int(v[1])))
    (src / "policy.md").write_text("# Policy\nShutdown at 85 C\n", encoding="utf-8")
    store = work / "store"
    assert add(store, [src / "v1"], work, env).returncode == 0
    assert add(store, [src / "v2"], work, env, version="2.0").returncode == 0
    r = add(store, [src / "policy.md"], work, env, tool="policy", extra=["--category", "internal"])
    assert r.returncode == 0, r.stderr
    for v in ("v1.0", "v2.0"):  # the exact fixture bytes, which tests compare against
        (store / "md" / "docs" / "acme" / "widget" / v / "ds_assets" / "fig_001.png").write_bytes(png_bytes(int(v[1])))
    return work


def empty_store(md: Path, env: dict[str, str]) -> None:
    """A new, empty store with md/, raw/ and archive/ beside each other (`docrag init`)."""
    md.parent.mkdir(parents=True, exist_ok=True)
    r = ingest(["init", "--md", str(md), "--raw", str(md.parent / "raw"), "--archive", str(md.parent / "archive")],
               md.parent, env)
    assert r.returncode == 0, r.stderr
