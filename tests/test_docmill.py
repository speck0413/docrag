"""docrag converts with docmill (DOCRAG_DOCMILL or docmill_binary), and writes the Markdown docrag 0.4's Python writer
exported from docmill's DoclingDocument JSON (tests/goldens/test_docmill.json). The stand-in docmill here writes a
document built with docling-core."""

import os
import sys
from pathlib import Path

import pytest

from conftest import REPO, docrag, ingest, py_ingest, write_cfg
from units_helpers import docling_json, manifests, text, with_docmill

ARGS = ["--vendor", "v", "--tool", "test", "--version", "1"]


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
(Path(args[-1]) / (Path(src).stem + '.json')).write_text({docling_json(doc)!r})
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


@pytest.mark.parametrize("command", ["ingest", "add"])
@pytest.mark.parametrize("setting", ["environment", "config"])
def test_docmill_selection(tmp_path, fake, command, setting):
    """docmill is found through DOCRAG_DOCMILL or docmill_binary, for `docrag add` and for `docrag ingest`, which
    hands the files to it."""
    cfg = ""
    if setting == "config":
        cfg = f'docmill_binary = "{Path(fake.pop("DOCRAG_DOCMILL")).name}"'
    write_cfg(tmp_path, md=tmp_path / "md", allow_upload=True, extra=cfg)
    (tmp_path / "a b.html").write_text("original")
    r = docrag([command, "a b.html", *ARGS], tmp_path, fake)
    assert r.returncode == 0, r.stderr
    manifest = next((tmp_path / "md").rglob("manifest.tsv"))
    assert "docmill/schema-" in manifest.read_text()
    assert "Converted by fake" in manifest.read_text()
    assert not list(manifest.parent.glob("*.json"))


def test_docmill_rejections(tmp_path, fake):
    write_cfg(tmp_path, md=tmp_path / "md")
    for name, data, message in [
        ("x.html", "bad", "broken document"),
        ("empty.pdf", "ok", "no PDF pages"),
    ]:
        (tmp_path / name).write_text(data)
        r = ingest(["add", name, *ARGS], tmp_path, fake)
        assert r.returncode == 1 and message in r.stderr, r.stderr
        assert not list(tmp_path.rglob("manifest.tsv"))


@pytest.mark.skipif(not os.getenv("DOCRAG_DOCMILL"), reason="Set DOCRAG_DOCMILL to a real binary")
def test_real_docmill(tmp_path: Path, env):
    env["DOCRAG_DOCMILL"] = os.environ["DOCRAG_DOCMILL"]
    r = ingest(["add", str(REPO / "tests/fixtures/stations.pdf"), *ARGS, "--md", "md", "--raw", "raw",
                "--archive", "archive"], tmp_path, env)
    assert r.returncode == 0, r.stderr
    row, = manifests(tmp_path / "md").values()
    assert row["docling_version"].startswith("docmill/schema-")
    md = text(tmp_path / "md" / row["md_path"])
    assert "<!-- page: 1 -->" in md and "Elm Ridge" in md and "328" in md


def exported(tmp_path: Path, env: dict, golden, doc, name: str = "doc.html") -> str:
    """The Markdown `docrag add` writes for `doc` (given to the stand-in docmill as its JSON): it must be the
    Markdown docrag-ingest wrote for the same JSON. Returns it."""
    env = with_docmill(tmp_path, env)
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / name).write_text(docling_json(doc))

    def run(writer, store: str) -> str:
        r = writer(["add", str(tmp_path / "in" / name), *ARGS, "--no-compress", "--no-index", "--md", f"{store}/md",
                    "--raw", f"{store}/raw", "--archive", f"{store}/archive"], tmp_path, env)
        assert r.returncode == 0, r.stderr
        return (tmp_path / store / "md/docs/v/test/v1" / (Path(name).stem + ".md")).read_text(encoding="utf-8")

    return golden.check(run(docrag, "rs"), lambda: run(py_ingest, "py"))


def test_indexed_pages_match_core(tmp_path, env, golden):
    """Page markers of a long document with grouped headings: the 101st page is marked too."""
    from docling_core.types.doc import BoundingBox, DoclingDocument, ProvenanceItem, Size

    doc = DoclingDocument(name="long")
    for p in range(1, 102):
        doc.add_page(page_no=p, size=Size(width=100, height=100))
    group = doc.add_group()
    for page in (1, 2, 101):
        prov = ProvenanceItem(page_no=page, charspan=(0, 4), bbox=BoundingBox(l=0, t=10, r=50, b=0))
        doc.add_heading(text=f"Page {page}", parent=group if page < 3 else None, prov=prov)
    md = exported(tmp_path, env, golden, doc, "long.pdf")
    assert "Page 101" in md and "<!-- page: 101 -->" in md


def test_missing_docmill_does_not_fall_back(tmp_path, env):
    (tmp_path / "manual.html").write_text("content")
    env["DOCRAG_DOCMILL"] = str(tmp_path / "unavailable")
    r = ingest(["add", "manual.html", *ARGS, "--md", "md", "--raw", "raw", "--archive", "archive"], tmp_path, env)
    assert r.returncode == 1 and "DOCRAG_DOCMILL" in r.stderr, r.stderr
    assert not (tmp_path / "raw").exists() and not list(tmp_path.rglob("manifest.tsv"))


@pytest.mark.parametrize("key", ["converter", "writer", "exporter", "indexer"])
def test_removed_converter_keys_are_refused(tmp_path, env, key):
    write_cfg(tmp_path, md=tmp_path / "md", extra=f'{key} = "docmill"')
    r = docrag(["sources"], tmp_path, env)
    assert r.returncode != 0 and f"Remove {key} from docrag.toml" in r.stderr, r.stderr
    assert "no longer applies" in r.stderr


def test_docmill_exports_as_docling_without_private_meta(tmp_path, env, golden):
    """docmill's `docmill__*` metadata must not leak into the Markdown (docling-core printed `[2]` and `True`), and
    a picture's text children are left out, as docrag exports Docling's documents (docmill runs Docling's pipeline)."""
    from docling_core.types.doc import DocItemLabel, DoclingDocument, ImageRef
    from PIL import Image

    doc = DoclingDocument(name="scan")
    pic = doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (200, 100), "white"), dpi=72))
    for word in ("SCAN 47", "3.25  mA"):
        doc.add_text(label=DocItemLabel.TEXT, text=word, parent=pic)
    doc.add_text(label=DocItemLabel.TEXT, text="[Page 1 has no text layer]")
    data = doc.export_to_dict()
    data["pictures"][0]["meta"] = {"docmill__label_rows": [2]}
    data["texts"][2]["meta"] = {"docmill__no_text_layer": True}

    class Given:  # the edited JSON, as docmill would write it
        def export_to_dict(self):
            return data

    md = exported(tmp_path, env, golden, Given(), "scan.html")
    assert "SCAN 47" not in md and "read by OCR" not in md
    assert "[2]" not in md and "True" not in md and "[Page 1 has no text layer]" in md
