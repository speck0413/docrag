"""The Rust writer reads the words a PDF prints inside each figure as the Python writer does (`ingest._figure_text`,
pypdfium2): the same pdfium library, so the same words, order and whitespace, and a byte-identical store.

The PDFs are made here: a raster figure on each page with text drawn over it and beside it. The fake docmill
(`test_writer_publish_rust.FAKE`) reads the figure locations from a `%fake-pictures` comment in the PDF; the real
docmill (DOCRAG_DOCMILL) finds them itself."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import struct
import zlib
from pathlib import Path

import pytest

from conftest import PDFIUM, RUST
from test_writer_publish_rust import ARGS, add, both, same_stores, setup, write  # noqa: F401 (setup is a fixture)


def static_build() -> bool:
    """The static MUSL docrag: an ELF program with no interpreter, which cannot load a shared library."""
    data = RUST.read_bytes()
    if data[:4] != b"\x7fELF" or data[4] != 2:
        return False
    phoff, = struct.unpack_from("<Q", data, 0x20)
    phentsize, phnum = struct.unpack_from("<HH", data, 0x36)
    return all(struct.unpack_from("<I", data, phoff + i * phentsize)[0] != 3 for i in range(phnum))  # PT_INTERP


STATIC = static_build()
STATIC_REFUSAL = "This static Linux build of docrag cannot read the text a PDF prints inside its figures"

# Page text: (x, y, line) in PDF points, bottom-left origin, Helvetica 9 pt in WinAnsi (octal escapes are ± ° µ).
PAGES = [
    [(25, 140, "VIN  3.3 V"), (25, 128, "GND"), (25, 116, r"\261 5 % 25 \260C   \265A"), (25, 20, "Outside the figure")],
    [(30, 150, "PIN 7"), (90, 150, "TP3"), (30, 90, "R12 4k7"), (150, 180, "Header")],
]
# Figures as the fake docmill reports them: page, l, t, r, b, origin (the image is at x 20-140, y 60-160).
PICTURES = [
    [1, 20.000000000000004, 40, 140, 140.00000000000003, "TOPLEFT"],
    [2, 20, 160, 140, 60, "BOTTOMLEFT"],
    [1, 150, 10, 190, 30, "TOPLEFT"],  # no text there
    [3, 20, 40, 140, 140, "TOPLEFT"],  # a page the PDF does not have
]


def figure_pdf(pages=PAGES, pictures=PICTURES) -> bytes:
    """A small PDF: per page a 120x100 raster image at (20, 60) and the page's text lines."""
    pixels = bytes(v for y in range(100) for x in range(120) for v in (x * 2, y * 2, 160))
    objects = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
               3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
               4: b"<< /Type /XObject /Subtype /Image /Width 120 /Height 100 /ColorSpace /DeviceRGB "
                  b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n" % len(zlib.compress(pixels))
                  + zlib.compress(pixels) + b"\nendstream"}
    kids = []
    for i, lines in enumerate(pages):
        page, content = 5 + 2 * i, 6 + 2 * i
        kids.append(b"%d 0 R" % page)
        body = b"q 120 0 0 100 20 60 cm /Im0 Do Q\n" + b"".join(
            b"BT /F1 9 Tf %d %d Td (%s) Tj ET\n" % (x, y, text.encode("latin-1")) for x, y, text in lines)
        objects[page] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents %d 0 R "
                         b"/Resources << /Font << /F1 3 0 R >> /XObject << /Im0 4 0 R >> >> >>" % content)
        objects[content] = b"<< /Length %d >>\nstream\n" % len(body) + body + b"endstream"
    objects[2] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(kids), len(pages))
    spec = json.dumps({"pages": len(pages) + 1, "pictures": pictures}).encode()
    out = b"%PDF-1.4\n%fake-pictures " + spec + b"\n"
    offsets = {}
    for n in sorted(objects):
        offsets[n] = len(out)
        out += b"%d 0 obj\n" % n + objects[n] + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offsets[n] for n in sorted(objects))
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return out


def markdown(path: Path) -> str:
    import zstandard

    return zstandard.ZstdDecompressor().decompressobj().decompress(path.read_bytes()).decode()


@pytest.mark.skipif(STATIC, reason="the static build refuses; see test_static_build_refuses_plainly")
def test_figure_text_matches_python(setup):
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {"board.pdf": figure_pdf(), "sub/second.pdf": figure_pdf(PAGES[::-1])})
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    same_stores(tmp_path)
    md, = (tmp_path / "rs").rglob("board.md*")
    text = markdown(md).split("\n")
    lines = [line for line in text if line.startswith("> [text in figure")]
    # Both origins, page by page, one line per text line; nothing from outside the figure or a missing page.
    assert lines == ["> [text in figure, from the PDF: VIN 3.3 V · GND · ± 5 % 25 °C µA]",
                     "> [text in figure, from the PDF: PIN 7 TP3 · R12 4k7]"], text


@pytest.mark.skipif(STATIC, reason="the static build refuses; see test_static_build_refuses_plainly")
def test_unreadable_pdfs_give_no_words_as_in_python(setup):
    """pdfium cannot open the file (Python's pypdfium2 fails too): the figures are kept without words."""
    tmp_path, env = setup
    files = write(tmp_path / "in", {"f.pdf": "PDF with a figure\n"})
    r = both(tmp_path, env, str(files / "f.pdf"), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    store = same_stores(tmp_path)
    assert any(k.endswith("f_assets/fig_001.png") for k in store)


@pytest.mark.skipif(STATIC, reason="the static build cannot load pdfium")
def test_pdfium_beside_the_program(setup, tmp_path):
    """Without DOCRAG_PDFIUM docrag loads the library from its own folder, as the bundles ship it; missing there,
    a PDF that keeps a figure is refused with what to do, and one without figures is still added."""
    _, env = setup
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    program = Path(shutil.copy2(RUST, bundle / RUST.name))
    if (ort := RUST.with_name("libonnxruntime.so.1")).is_file():  # the glibc build loads it from beside itself
        shutil.copy2(ort, bundle / ort.name)
    del env["DOCRAG_PDFIUM"]
    docs = write(tmp_path / "docs", {"board.pdf": figure_pdf()})
    roots = lambda s: ["--md", str(tmp_path / s / "md"), "--raw", str(tmp_path / s / "raw"),  # noqa: E731
                       "--archive", str(tmp_path / s / "archive"), "--no-index"]
    run = lambda *a: subprocess.run([str(program), "writer-add", *a], cwd=tmp_path, env=env,  # noqa: E731
                                    capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    r = run(str(docs / "board.pdf"), *ARGS, "--version", "1", *roots("rs"))
    assert r.returncode == 1 and "Cannot load pdfium from" in r.stderr and "DOCRAG_PDFIUM" in r.stderr, r.stderr
    assert not list((tmp_path / "rs").rglob("manifest.tsv"))
    plain = write(tmp_path / "plain", {"text.pdf": figure_pdf(pictures=[])})
    r = run(str(plain / "text.pdf"), *ARGS, "--version", "1", *roots("plain-store"))
    assert r.returncode == 0, r.stderr
    shutil.copy2(PDFIUM, bundle / PDFIUM.name)
    r = run(str(docs / "board.pdf"), *ARGS, "--version", "1", *roots("rs"))
    assert r.returncode == 0, r.stderr
    assert add(tmp_path, env, "py", [str(docs / "board.pdf"), *ARGS, "--version", "1"]).returncode == 0
    same_stores(tmp_path)


def test_a_library_that_is_not_pdfium_is_refused(setup):
    tmp_path, env = setup
    if STATIC:
        pytest.skip("the static build cannot load a library")
    (tmp_path / "not-pdfium").write_bytes(b"not a library")
    env["DOCRAG_PDFIUM"] = str(tmp_path / "not-pdfium")
    docs = write(tmp_path / "docs", {"board.pdf": figure_pdf()})
    r = add(tmp_path, env, "rs", [str(docs / "board.pdf"), *ARGS, "--version", "1"])
    assert r.returncode == 1 and "Cannot load pdfium from" in r.stderr, r.stderr


@pytest.mark.skipif(not STATIC, reason="only the static MUSL build has no pdfium")
def test_static_build_refuses_plainly(setup):
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {"board.pdf": figure_pdf(), "plain.pdf": figure_pdf(pictures=[])})
    r = add(tmp_path, env, "rs", [str(docs / "board.pdf"), *ARGS, "--version", "1"])
    assert r.returncode == 1 and STATIC_REFUSAL in r.stderr and "linux-x86_64-glibc" in r.stderr, r.stderr
    r = add(tmp_path, env, "rs", [str(docs / "plain.pdf"), *ARGS, "--version", "1"])
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(not os.getenv("DOCRAG_DOCMILL"), reason="Set DOCRAG_DOCMILL to a real binary")
@pytest.mark.skipif(STATIC, reason="the static build refuses PDFs that keep a figure")
def test_real_docmill_figure_text_matches(setup):
    tmp_path, env = setup
    env["DOCRAG_DOCMILL"] = os.environ["DOCRAG_DOCMILL"]
    docs = write(tmp_path / "docs", {"board.pdf": figure_pdf()})
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    store = same_stores(tmp_path)
    md, = (tmp_path / "rs").rglob("board.md*")
    assert "text in figure, from the PDF: " in markdown(md), store.keys()


def test_bundled_pdfium_is_the_one_python_uses():
    """Where a build carries pdfium beside docrag (the Windows and glibc bundles), it is pypdfium2's own file."""
    beside = RUST.with_name(PDFIUM.name)
    if not beside.is_file():
        pytest.skip("no pdfium beside this docrag build")
    assert beside.read_bytes() == PDFIUM.read_bytes()


@pytest.mark.skipif(STATIC, reason="the static build refuses PDFs that keep a figure")
@pytest.mark.skipif(__import__("importlib").util.find_spec("openai") is None,
                    reason="install the captions extra (uv sync --extra captions)")
def test_captions_and_figure_text_together_match_python(setup):
    """A captioned PDF: each kept figure gets its machine caption and the words the PDF prints inside it, and the
    Rust writer's store is byte-identical to the Python writer's."""
    from test_captions import FakeModel

    tmp_path, env = setup
    model = FakeModel()
    try:
        docs = write(tmp_path / "docs", {"board.pdf": figure_pdf()})
        r = both(tmp_path, env, str(docs), *ARGS, "--version", "1",
                 "--caption-url", model.url, "--caption-model", "vision-7b")
        assert r.returncode == 0, r.stderr
        store = same_stores(tmp_path)
    finally:
        model.server.shutdown()
    figures = [k for k in store if k.endswith(".png")]
    md, = (tmp_path / "rs").rglob("board.md*")
    text = markdown(md)
    assert text.count("> [figure caption — vision-7b, unverified, p.") == len(figures) > 0, text
    assert "> [text in figure, from the PDF: VIN 3.3 V · GND · ± 5 % 25 °C µA]" in text
    assert "> [text in figure, from the PDF: PIN 7 TP3 · R12 4k7]" in text
    assert len(model.requests) == 2 * len(figures)  # every figure asked once by each writer


@pytest.mark.skipif(STATIC, reason="the static build refuses; see test_static_build_refuses_plainly")
@pytest.mark.skipif(__import__("importlib").util.find_spec("openai") is None,
                    reason="install the captions extra (uv sync --extra captions)")
def test_one_add_of_several_documents_captions_and_reads_figure_text_in_its_group(setup):
    """Several documents in one add are published as one group (one journal, one manifest rewrite); captions and
    figure text still go into each document, and the Rust writer's store is byte-identical to Python's."""
    from test_captions import FakeModel

    tmp_path, env = setup
    model = FakeModel()
    try:
        docs = write(tmp_path / "docs", {"board.pdf": figure_pdf(), "sub/second.pdf": figure_pdf(PAGES[::-1]),
                                         "third.pdf": figure_pdf(), "notes.txt": "plain notes\n"})
        r = both(tmp_path, env, str(docs), *ARGS, "--version", "1",
                 "--caption-url", model.url, "--caption-model", "vision-7b")
        assert r.returncode == 0, r.stderr
        store = same_stores(tmp_path)
    finally:
        model.server.shutdown()
    assert len(json.loads(r.stdout)["results"]) == 4
    manifests = [k for k in store if k.endswith("manifest.tsv")]
    assert len(manifests) == 1, manifests
    for name in ("board", "second", "third"):
        md, = (tmp_path / "rs").rglob(f"{name}.md*")
        text = markdown(md)
        figures = [k for k in store if f"{name}_assets/" in k and k.endswith(".png")]
        assert text.count("> [figure caption — vision-7b, unverified, p.") == len(figures) > 0, (name, text)
        assert "> [text in figure, from the PDF: VIN 3.3 V · GND · ± 5 % 25 °C µA]" in text, (name, text)
        assert "> [text in figure, from the PDF: PIN 7 TP3 · R12 4k7]" in text, (name, text)
