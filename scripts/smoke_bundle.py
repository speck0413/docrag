"""Run from an extracted bundle in a clean environment containing its wheel."""
import json
import os
from pathlib import Path
import subprocess
import zipfile

from docrag_ingest import __version__

binary = Path.cwd() / ("docrag.exe" if os.name == "nt" else "docrag")
# The Windows and glibc bundles search locally with ONNX Runtime; the static MUSL bundle does not.
native = os.name == "nt" or Path("libonnxruntime.so.1").is_file()
os.environ.pop("DOCRAG_CONFIG", None)
if native:
    # Exercise real Python indexing and Rust ONNX inference in the extracted bundle.
    os.environ.pop("DOCRAG_EMBED_MODEL", None)
else:
    os.environ["DOCRAG_EMBED_MODEL"] = "hash"


def run(*args):
    return subprocess.check_output([binary, *args], text=True)


for document in ("README.md", "BENCHMARK_REPORT.md"):
    note = Path(document).read_text(encoding="utf-8").splitlines()[0]
    for directory in ("eval", "scripts"):
        assert f"/tree/{os.environ['GITHUB_SHA']}/{directory})" in note

notices = Path("THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
assert "zstd/LICENSE" in notices
if native:
    assert "ONNX Runtime 1.31.0 / ThirdPartyNotices.txt" in notices and "oniguruma/COPYING" in notices
    # pdfium for the Rust writer's text inside PDF figures, with its licenses.
    assert Path("pdfium.dll" if os.name == "nt" else "libpdfium.so").is_file()
    assert "pdfium (pypdfium2 5.15.2) / BUILD_LICENSES/pdfium.txt" in notices
else:
    assert "musl libc (MIT)" in notices and "Rich Felker" in notices
assert run("--version").strip() == f"docrag {__version__}"
cfg = Path("docrag.toml")
cfg.write_text('allow_originals = ["internal/acme/widget"]\n' + cfg.read_text().replace("search = false", "search = true").replace("allow_upload = false", "allow_upload = true"))
with zipfile.ZipFile("bundle.zip", "w") as bundle:
    bundle.writestr("sensor.md", "UVLO_THRESHOLD")
result = run("ingest", "bundle.zip", "--category", "internal", "--vendor", "acme", "--tool", "widget", "--version", "2026-12")
path = json.loads(result)["results"][0]["path"]
assert path in run("find", "sensor")
assert path in run("grep", "UVLO_THRESHOLD", "/internal")
assert "UVLO_THRESHOLD" in run("read", path + ":1")
assert (Path("corpus") / json.loads(run("stat", path))[0]["raw_path"]).read_text() == "UVLO_THRESHOLD"

# Run Docling from the installed wheel and exercise the optional index dependencies.
from fastembed import TextEmbedding

assert any(m["model"] == "BAAI/bge-small-en-v1.5" for m in TextEmbedding.list_supported_models())
Path("weather.html").write_text("<html><body><h1>Weather</h1><p>Rainfall</p></body></html>")
row = json.loads(run("ingest", "weather.html", "--vendor", "acme", "--tool", "widget", "--version", "1"))["results"][0]
assert "warning" not in row
assert "Rainfall" in run("read", row["path"])
assert row["path"] in run("search", "Rainfall")
