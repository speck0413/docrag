"""Hermetic fixtures. Each test gets its own folder, config, store and temp dir; servers bind 127.0.0.1 on free
ports; search uses the offline `hash` embedder; no user config, no network, no model downloads."""

from __future__ import annotations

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

def png_bytes(red=0):
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (1, 1), (red, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


REPO = Path(__file__).resolve().parents[1]
RUST = REPO / "target" / "release" / ("docrag.exe" if os.name == "nt" else "docrag")
INGEST = [sys.executable, "-m", "docrag_ingest"]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    e = {k: v for k, v in os.environ.items() if not k.startswith(("DOCRAG_", "FASTEMBED_"))}
    e.update({"DOCRAG_EMBED_MODEL": "hash", "FASTEMBED_CACHE_PATH": str(tmp_path / "models"),
              "TMPDIR": str(tmp_path / "tmp"), "TEMP": str(tmp_path / "tmp"), "TMP": str(tmp_path / "tmp"),
              "PYTHONPATH": str(REPO / "src"), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("DOCRAG_EMBED_MODEL", "hash")  # for in-process Python calls
    return e


def toml_str(s: str | Path) -> str:
    return json.dumps(str(s))  # a JSON string is a valid TOML basic string


def write_cfg(folder: Path, *, md: Path | None = None, url: str | None = None, allow_upload: bool = False,
              search: bool = False, ingest_command: list[str] | None = INGEST, extra: str = "") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    lines = [f"allow_upload = {str(allow_upload).lower()}", f"search = {str(search).lower()}"]
    if ingest_command is not None:
        lines.append("ingest_command = [" + ", ".join(toml_str(c) for c in ingest_command) + "]")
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
    return subprocess.run([*INGEST, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
                          stdin=subprocess.DEVNULL)


def add(store: Path, files: list[Path], cwd: Path, env: dict[str, str], *, vendor: str = "acme", tool: str = "widget",
        version: str = "1.0", extra: list[str] | None = None) -> subprocess.CompletedProcess:
    """`docrag-ingest add` text files into `store` (md/ and raw/ inside it)."""
    return ingest(["add", *map(str, files), "--md", str(store / "md"), "--raw", str(store / "raw"),
                   "--archive", str(store / "archive"),
                   "--vendor", vendor, "--tool", tool, "--version", version, *(extra or [])], cwd, env)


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
    """A store written by docrag-ingest: acme/widget v1.0 (ds.md, 'my notes.txt', sub/deep.md) and v2.0 (ds.md),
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


def empty_store(md: Path) -> None:
    from docrag_ingest import store
    with store.Lock(md / ".ingest.lock"):
        store.ownership(md, md.parent / "raw", claim=True)


@pytest.fixture(autouse=True)
def _diagnose_hang(request):  # TEMPORARY: find the Windows CI hang
    import faulthandler
    from _pytest.faulthandler import fault_handler_stderr_fd_key
    fd = request.config.stash.get(fault_handler_stderr_fd_key, None)
    if fd is None:
        yield
        return
    out = os.fdopen(os.dup(fd), "w")
    out.write(f"\nDIAG start {request.node.nodeid}\n")
    out.flush()
    faulthandler.dump_traceback_later(180, repeat=True, file=out)
    yield
    faulthandler.cancel_dump_traceback_later()
    out.write(f"DIAG end {request.node.nodeid}\n")
    out.close()
