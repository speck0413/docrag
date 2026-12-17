import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import REPO, docrag, ingest, write_cfg
from docrag_ingest import cli, ingest as pipeline


@pytest.fixture
def fake(tmp_path, env):
    from docling_core.types.doc import DoclingDocument

    doc = DoclingDocument(name="fake")
    doc.add_heading(text="Converted by fake")
    program = tmp_path / "fake.py"
    program.write_text(f"""import sys
from pathlib import Path
_, command, src, *args = sys.argv
assert command == 'convert' and args[:-1] == ['--to', 'json', '--image-export-mode', 'embedded', '-o']
if Path(src).read_bytes() == b'bad':
    sys.exit('broken document')
(Path(args[-1]) / (Path(src).stem + '.json')).write_text({doc.model_dump_json()!r})
""")
    if os.name == "nt":
        exe = tmp_path / "fake.cmd"
        exe.write_text(f'@"{sys.executable}" "{program}" %*')
    else:
        exe = program
        exe.write_text(f"#!{sys.executable}\n" + exe.read_text())
        exe.chmod(0o700)
    env["DOCRAG_DOCMILL"] = str(exe)
    return env


ARGS = ["--vendor", "v", "--tool", "test", "--version", "1"]


@pytest.mark.parametrize("rust", [True, False])
@pytest.mark.parametrize("override", [True, False])
def test_docmill_selection(tmp_path, fake, rust, override):
    cfg = 'converter = "docling"' if override else 'converter = "docmill"'
    if not override:
        cfg += f'\ndocmill_binary = "{Path(fake.pop("DOCRAG_DOCMILL")).name}"'
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, extra=cfg)
    (tmp_path / "a b.html").write_text("original")
    args = ["a b.html", *ARGS] + (["--converter", "docmill"] if override else [])
    r = docrag(["ingest", *args], tmp_path, fake) if rust else ingest(["add", *args], tmp_path, fake)
    assert r.returncode == 0, r.stderr
    manifest = next((tmp_path / "md").rglob("manifest.tsv"))
    assert "docmill/schema-" in manifest.read_text()
    assert "Converted by fake" in manifest.read_text()
    assert not list(manifest.parent.glob("*.json"))


def test_docmill_rejections(tmp_path, fake):
    with pytest.raises(ValueError, match="converter"):
        cli.validate_config({"converter": "unknown"})
    write_cfg(tmp_path, md=tmp_path / "md", extra='converter = "docmill"')
    for name, data, message, flags in [
        ("x.html", "bad", "broken document", []),
        ("empty.pdf", "ok", "no PDF pages", []),
        ("x.pdf", "ok", "own OCR", ["--ocr"]),
    ]:
        (tmp_path / name).write_text(data)
        r = ingest(["add", name, *ARGS, *flags], tmp_path, fake)
        assert r.returncode == 1 and message in r.stderr, r.stderr
        assert not list(tmp_path.rglob("manifest.tsv"))


def test_a_docmill_writer_needs_no_docling_or_torch(tmp_path, fake):
    """install.sh --docmill installs the writer without Docling or torch: docmill conversions still work, and a
    Docling conversion says plainly what to change."""
    no_docling = ("import runpy, sys; sys.modules.update(docling=None, torch=None, torchvision=None); "
                  "runpy.run_module('docrag_ingest', run_name='__main__')")
    write_cfg(tmp_path, md=tmp_path / "md", extra='converter = "docmill"')
    (tmp_path / "a.html").write_text("original")
    run = lambda *args: subprocess.run([sys.executable, "-c", no_docling, "add", *args, *ARGS], cwd=tmp_path, env=fake,
                                       capture_output=True, text=True, timeout=300)
    r = run("a.html")
    assert r.returncode == 0, r.stderr
    assert "Converted by fake" in next((tmp_path / "md").rglob("manifest.tsv")).read_text()

    (tmp_path / "b.html").write_text("other")
    r = run("b.html", "--converter", "docling")
    assert r.returncode == 1 and "Traceback" not in r.stderr
    assert 'Docling is not installed' in r.stderr and 'converter = "docmill"' in r.stderr
    assert "Check the document" not in r.stderr


@pytest.mark.skipif(not os.getenv("DOCRAG_DOCMILL"), reason="Set DOCRAG_DOCMILL to a real binary")
def test_real_docmill(tmp_path: Path):
    text, version = pipeline.convert_document(REPO / "tests/fixtures/stations.pdf", tmp_path, "stations.md",
                                              converter="docmill")
    assert version.startswith("docmill/schema-")
    assert "<!-- page: 1 -->" in text and "Elm Ridge" in text and "328" in text


def test_indexed_pages_match_core(tmp_path):
    from contextlib import ExitStack

    from docling_core.types.doc import BoundingBox, DoclingDocument, ProvenanceItem, Size

    doc = DoclingDocument(name="long")
    for p in range(1, 102):
        doc.add_page(page_no=p, size=Size(width=100, height=100))
    group = doc.add_group()
    for page in (1, 2, 101):
        prov = ProvenanceItem(page_no=page, charspan=(0, 4), bbox=BoundingBox(l=0, t=10, r=50, b=0))
        doc.add_heading(text=f"Page {page}", parent=group if page < 3 else None, prov=prov)
    with ExitStack() as stack:
        args = (doc, tmp_path, "long.md", None, stack, "", "")
        expected = pipeline._export(*args)
        assert "Page 101" in expected
        assert pipeline._export(*args, index_pages=True) == expected


def test_missing_docmill_does_not_fall_back(tmp_path, monkeypatch):
    src = tmp_path / "manual.html"
    src.write_text("content")
    monkeypatch.setenv("DOCRAG_DOCMILL", str(tmp_path / "unavailable"))
    with pytest.raises(ValueError, match="DOCRAG_DOCMILL"):
        pipeline.convert_document(src, tmp_path, "manual.md", converter="docmill")


def test_invalid_converter_config(tmp_path, env):
    write_cfg(tmp_path, md=tmp_path / "md", extra='converter = "unknown"')
    r = docrag(["sources"], tmp_path, env)
    assert r.returncode != 0 and "converter" in r.stderr


def test_remote_converter_override_rejected(tmp_path, env):
    write_cfg(tmp_path, url="http://127.0.0.1:1", allow_upload=True)
    r = docrag(["ingest", "a.html", *ARGS, "--converter", "docmill"], tmp_path, env)
    assert r.returncode and "remote server" in r.stderr


def test_docmill_exports_as_docling_without_private_meta(tmp_path, monkeypatch):
    """docmill's `docmill__*` metadata must not leak into the Markdown (docling-core printed `[2]` and `True`), and
    a picture's text children are left out, as docrag exports Docling's documents (docmill runs Docling's pipeline)."""
    import json

    from docling_core.types.doc import DocItemLabel, DoclingDocument, ImageRef
    from PIL import Image

    doc = DoclingDocument(name="scan")
    pic = doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 100), "white"), dpi=72))
    for word in ("SCAN 47", "3.25  mA"):
        doc.add_text(label=DocItemLabel.TEXT, text=word, parent=pic)
    doc.add_text(label=DocItemLabel.TEXT, text="[Page 1 has no text layer]")
    data = json.loads(doc.model_dump_json())
    data["pictures"][0]["meta"] = {"docmill__label_rows": [2]}
    data["texts"][2]["meta"] = {"docmill__no_text_layer": True}
    program = tmp_path / "fake.py"
    program.write_text(f"""import sys
from pathlib import Path
(Path(sys.argv[-1]) / (Path(sys.argv[2]).stem + '.json')).write_text({json.dumps(data)!r})
""")
    if os.name == "nt":
        exe = tmp_path / "fake.cmd"
        exe.write_text(f'@"{sys.executable}" "{program}" %*')
    else:
        exe = program
        exe.write_text(f"#!{sys.executable}\n" + exe.read_text())
        exe.chmod(0o700)
    monkeypatch.setenv("DOCRAG_DOCMILL", str(exe))
    src = tmp_path / "scan.html"
    src.write_text("original")
    text, _ = pipeline.convert_document(src, tmp_path, "scan.md", converter="docmill")
    assert "SCAN 47" not in text and "read by OCR" not in text
    assert "[2]" not in text and "True" not in text and "[Page 1 has no text layer]" in text
