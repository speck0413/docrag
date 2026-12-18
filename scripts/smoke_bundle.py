"""Run from an extracted bundle: docrag stores, converts, indexes and serves documents, with no Python of its own.

    smoke_bundle.py --docmill PATH --docx FILE --figures FOLDER

--docmill is the docmill to convert with (the bundle's, or for the static Linux bundle, which carries none, the
glibc build), with its models beside it in docling-models/. --docx is a Word document whose text includes "Flow
12 m3/h". --figures holds board.pdf, a PDF that prints text inside its figures, and board.json, the document a
stand-in docmill returns for it. Uses only the standard library, so the runner's Python is enough."""
import argparse
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import time
import urllib.request
import zipfile
import zlib

REPO = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--docmill", type=Path, required=True)
parser.add_argument("--docx", type=Path, required=True)
parser.add_argument("--figures", type=Path, required=True)
args = parser.parse_args()

binary = Path.cwd() / ("docrag.exe" if os.name == "nt" else "docrag")
# The Windows and glibc bundles search locally with ONNX Runtime; the static MUSL bundle does not.
native = os.name == "nt" or Path("libonnxruntime.so.1").is_file()
os.environ.pop("DOCRAG_CONFIG", None)
if native:
    os.environ.pop("DOCRAG_EMBED_MODEL", None)  # the real model
else:
    os.environ["DOCRAG_EMBED_MODEL"] = "hash"

assert not Path("python").exists() and not list(Path.cwd().rglob("*.whl")), "a bundle carries no Python"
for document in ("README.md", "BENCHMARK_REPORT.md"):
    note = Path(document).read_text(encoding="utf-8").splitlines()[0]
    for directory in ("eval", "scripts"):
        assert f"/tree/{os.environ['GITHUB_SHA']}/{directory})" in note
notices = Path("THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
assert "zstd/LICENSE" in notices
if native:
    assert "ONNX Runtime 1.31.0 / ThirdPartyNotices.txt" in notices and "oniguruma/COPYING" in notices
    # pdfium for the text inside PDF figures, with its licenses.
    assert Path("pdfium.dll" if os.name == "nt" else "libpdfium.so").is_file()
    assert "pdfium (pypdfium2 5.15.2) / BUILD_LICENSES/pdfium.txt" in notices
    # docmill, its notices, docling-parse's resources and the models' pins.
    assert Path("docmill.exe" if os.name == "nt" else "docmill").is_file()
    assert "docling-parse (MIT)" in Path("DOCMILL_NOTICES.txt").read_text(encoding="utf-8")
    assert Path("docling-parse-resources").is_dir() and Path("docling-models.sums").is_file()
else:
    assert "musl libc (MIT)" in notices and "Rich Felker" in notices


def run(*argv):
    return subprocess.check_output([binary, *argv], encoding="utf-8")  # docrag prints UTF-8 on every platform


cargo = (REPO / "Cargo.toml").read_text(encoding="utf-8")
assert run("--version").strip() == "docrag " + re.search(r'^version = "(.+)"', cargo, re.M)[1]

cfg = Path("docrag.toml")
text = cfg.read_text(encoding="utf-8").replace("search = false", "search = true").replace("allow_upload = false", "allow_upload = true")
docmill = json.dumps(str(args.docmill.resolve()))
cfg.write_text(f'allow_originals = ["internal/acme/widget"]\ndocmill_binary = {docmill}\n' + text, encoding="utf-8")
Path("corpus").mkdir()  # init never makes a store's parent folder
md = json.loads(run("init", "--md", "corpus/md", "--raw", "corpus/raw", "--archive", "corpus/archive"))["store"]
assert Path(md, ".docrag-owner").is_file()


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


def add(*argv):
    out = json.loads(run("add", *argv))["results"]
    assert all("warning" not in row for row in out), out
    return [row["path"] for row in out]


# A zip of Markdown.
with zipfile.ZipFile("bundle.zip", "w") as bundle:
    bundle.writestr("sensor.md", "UVLO_THRESHOLD")
path, = add("bundle.zip", "--category", "internal", "--vendor", "acme", "--tool", "widget", "--version", "2026-12")
assert path in run("find", "sensor")
assert path in run("grep", "UVLO_THRESHOLD", "/internal")
assert "UVLO_THRESHOLD" in run("read", path + ":1")
assert (Path("corpus") / json.loads(run("stat", path))[0]["raw_path"]).read_text() == "UVLO_THRESHOLD"


# Markdown that links an image: the figure is imported beside it.
def png(width, height):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes([200, 40, 40]) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


Path("notes/img").mkdir(parents=True)
Path("notes/img/pinout.png").write_bytes(png(8, 6))
Path("notes/pinout.md").write_text("# Pinout\n\nPin 1 is VCC.\n\n![Pinout](img/pinout.png)\n", encoding="utf-8")
notes, = add("notes", "--vendor", "acme", "--tool", "widget", "--version", "1")
assert "Pin 1 is VCC." in run("read", notes)
figure = run("image", notes.replace(".md.zst", "_assets/fig_001.png")).strip().split("\t")
assert figure[0].endswith("fig_001.png") and Path(figure[1]).read_bytes().startswith(b"\x89PNG"), figure

# A PDF and a Word document, converted by docmill with its models.
pdf, = add(str(REPO / "tests/fixtures/stations.pdf"), "--vendor", "acme", "--tool", "widget", "--version", "1")
hits, text = run("grep", "Elm Ridge"), run("read", pdf)
assert pdf in hits and "## Weather stations" in text, (hits, text[:2000])
docx, = add(str(args.docx), "--vendor", "acme", "--tool", "widget", "--version", "1")
assert docx in run("grep", "Flow 12 m3/h")

# HTML handed over by `docrag ingest`, as the server hands over uploads.
Path("weather.html").write_text("<html><body><h1>Weather</h1><p>Rainfall</p></body></html>")
row = json.loads(run("ingest", "weather.html", "--vendor", "acme", "--tool", "widget", "--version", "1"))["results"][0]
assert "warning" not in row, row
assert "Rainfall" in run("read", row["path"])
if native:
    assert row["path"] in run("search", "Rainfall")  # indexed by the add, with the real model
    assert pdf in run("search", "weather station near Elm Ridge")

# A PDF with text printed inside its figures: the glibc and Windows bundles read it with the pdfium beside docrag;
# the static bundle cannot load a library and refuses, saying which bundle can. A stand-in docmill returns the
# figures' document.
stand_in = Path("fake-docmill.cmd" if os.name == "nt" else "fake-docmill").resolve()
graph = (args.figures / "board.json").resolve()
if os.name == "nt":
    stand_in.write_text(f'@copy /y "{graph}" "%~8\\%~n2.json" >nul\n')
else:
    stand_in.write_text(f'#!/bin/sh\nfor a; do out=$a; done\ncp "{graph}" "$out/board.json"\n')
    stand_in.chmod(0o755)
cfg.write_text(cfg.read_text(encoding="utf-8").replace(f"docmill_binary = {docmill}", f"docmill_binary = {json.dumps(str(stand_in))}"),
               encoding="utf-8")
board = subprocess.run([binary, "add", str(args.figures / "board.pdf"), "--vendor", "acme", "--tool", "board",
                        "--version", "1"], capture_output=True, encoding="utf-8")
# A static (MUSL) docrag cannot load pdfium, so it refuses a PDF that keeps a figure; every other build reads the
# text inside figures. A static Linux program has no ELF interpreter (ld-linux) to name.
static = os.name != "nt" and b"ld-linux" not in binary.read_bytes()[:8192]
if not static:
    assert board.returncode == 0, board.stderr
    page = run("read", json.loads(board.stdout)["results"][0]["path"])
    assert "> [text in figure, from the PDF: VIN 3.3 V · GND · ± 5 % 25 °C µA]" in page, page
else:
    assert board.returncode == 1 and "linux-x86_64-glibc" in board.stderr, board.stderr


def remote(url):
    def post(route, body):
        req = urllib.request.Request(url + route, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode()
    assert row["path"] in post("/v1/grep", {"pattern": "Rainfall"})
    assert pdf in post("/v1/grep", {"pattern": "Elm Ridge"})
    if native:
        assert row["path"] in post("/v1/search", {"query": "Rainfall"})


serve(remote)
print("bundle smoke test passed")
