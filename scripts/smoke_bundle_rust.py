"""Run from an extracted bundle without Python (the no-python variant): the Rust writer in docrag stores, indexes and
serves documents with no docrag-ingest. Usage: smoke_bundle_rust.py DOCLING_JSON FIGURE_PDF FIGURE_JSON, where
DOCLING_JSON is the document the stand-in docmill returns for any input, and FIGURE_PDF a PDF that prints text inside
its figures, which the stand-in then converts to FIGURE_JSON. Uses only the standard library, so the runner's Python
is enough."""
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile

binary = Path.cwd() / ("docrag.exe" if os.name == "nt" else "docrag")
# The Windows and glibc bundles search locally with ONNX Runtime; the static MUSL bundle does not.
native = os.name == "nt" or Path("libonnxruntime.so.1").is_file()
os.environ.pop("DOCRAG_CONFIG", None)
if native:
    os.environ.pop("DOCRAG_EMBED_MODEL", None)  # the real model, embedded by Rust
else:
    os.environ["DOCRAG_EMBED_MODEL"] = "hash"

assert not Path("python").exists() and not Path("constraints.txt").exists(), "a no-python bundle carries no Python"
assert not list(Path.cwd().rglob("*.whl"))
for document in ("README.md", "BENCHMARK_REPORT.md"):
    note = Path(document).read_text(encoding="utf-8").splitlines()[0]
    for directory in ("eval", "scripts"):
        assert f"/tree/{os.environ['GITHUB_SHA']}/{directory})" in note
notices = Path("THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
assert "zstd/LICENSE" in notices
if native:
    assert "ONNX Runtime 1.31.0 / ThirdPartyNotices.txt" in notices
    # pdfium for the Rust writer's text inside PDF figures, with its licenses, as in the full bundle.
    assert Path("pdfium.dll" if os.name == "nt" else "libpdfium.so").is_file()
    assert "pdfium (pypdfium2 5.15.2) / BUILD_LICENSES/pdfium.txt" in notices
else:
    assert "musl libc (MIT)" in notices


def run(*args):
    return subprocess.check_output([binary, *args], text=True)


cargo = (Path(__file__).resolve().parents[1] / "Cargo.toml").read_text(encoding="utf-8")
assert run("--version").strip() == "docrag " + re.search(r'^version = "(.+)"', cargo, re.M)[1]

# A stand-in docmill: whatever it is asked to convert, it writes the given DoclingDocument.
docmill = Path("fake-docmill.cmd" if os.name == "nt" else "fake-docmill").resolve()


def returns(graph):
    graph = Path(graph).resolve()
    if os.name == "nt":
        docmill.write_text(f'@copy /y "{graph}" "%~8\\%~n2.json" >nul\n')
    else:
        docmill.write_text(f'#!/bin/sh\nfor a; do out=$a; done\nname=$(basename "$2")\ncp "{graph}" "$out/${{name%.*}}.json"\n')
        docmill.chmod(0o755)


returns(sys.argv[1])
cfg = Path("docrag.toml")
text = cfg.read_text(encoding="utf-8").replace("search = false", "search = true").replace("allow_upload = false", "allow_upload = true")
keys = ['writer = "rust"', 'exporter = "rust"', 'indexer = "rust"', 'converter = "docmill"', f"docmill_binary = {json.dumps(str(docmill))}"]
cfg.write_text('allow_originals = ["internal/acme/widget"]\n' + "\n".join(keys) + "\n" + text, encoding="utf-8")
Path("corpus").mkdir()  # init never makes a store's parent folder
md = json.loads(run("init", "--md", "corpus/md", "--raw", "corpus/raw", "--archive", "corpus/archive"))["store"]
assert Path(md, ".docrag-owner").is_file()
# The older hidden name still answers (an existing store is confirmed, not made again).
assert json.loads(run("writer-store", "init", "--md", "corpus/md", "--raw", "corpus/raw", "--archive", "corpus/archive"))["store"] == md


def serve(check):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen([binary, "serve", "--port", str(port)], stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(200):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=1) as r:
                    assert json.loads(r.read())["ok"] is True
                break
            except OSError:
                assert server.poll() is None, server.stderr.read()
                time.sleep(0.1)
        else:
            raise SystemExit("docrag serve did not start")
        check(f"http://127.0.0.1:{port}")
    finally:
        server.terminate()
        server.wait(timeout=30)


serve(lambda url: None)  # an empty store serves

with zipfile.ZipFile("bundle.zip", "w") as bundle:
    bundle.writestr("sensor.md", "UVLO_THRESHOLD")
result = run("add", "bundle.zip", "--category", "internal", "--vendor", "acme", "--tool", "widget", "--version", "2026-12")
path = json.loads(result)["results"][0]["path"]
assert path in run("find", "sensor")
assert path in run("grep", "UVLO_THRESHOLD", "/internal")
assert "UVLO_THRESHOLD" in run("read", path + ":1")
assert (Path("corpus") / json.loads(run("stat", path))[0]["raw_path"]).read_text() == "UVLO_THRESHOLD"

# HTML goes through docmill, handed over by `docrag ingest` as the server hands over uploads.
Path("weather.html").write_text("<html><body><h1>Weather</h1><p>Rainfall</p></body></html>")
row = json.loads(run("ingest", "weather.html", "--vendor", "acme", "--tool", "widget", "--version", "1"))["results"][0]
assert "warning" not in row, row
assert "Rainfall" in run("read", row["path"])
assert row["path"] in run("search", "Rainfall")  # indexed in process by the Rust indexer

# A PDF with text printed inside its figures: the glibc and Windows bundles read it with the pdfium beside docrag;
# the static bundle cannot load a library and refuses, saying which bundle can.
returns(sys.argv[3])
add = subprocess.run([binary, "add", sys.argv[2], "--vendor", "acme", "--tool", "board", "--version", "1"],
                     capture_output=True, encoding="utf-8")
if native:
    assert add.returncode == 0, add.stderr
    board = json.loads(add.stdout)["results"][0]["path"]
    page = subprocess.check_output([binary, "read", board], encoding="utf-8")  # docrag prints UTF-8 on every platform
    assert "> [text in figure, from the PDF: VIN 3.3 V · GND · ± 5 % 25 °C µA]" in page, page
else:
    assert add.returncode == 1 and "linux-x86_64-glibc" in add.stderr, add.stderr


def remote(url):
    def post(route, body):
        req = urllib.request.Request(url + route, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode()
    assert row["path"] in post("/v1/grep", {"pattern": "Rainfall"})
    assert row["path"] in post("/v1/search", {"query": "Rainfall"})


serve(remote)
print("no-python bundle smoke test passed")
