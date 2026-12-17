"""Opt-in figure captions (`--caption-url`, `--caption-model`). The Python exporter (`vision.py`, the openai client),
the Rust exporter (`docrag export-md`, exporter = "rust") and the Rust writer (writer = "rust") ask the vision model
the same question and write the same Markdown, also when the model fails. The model is a fake on 127.0.0.1; the
Rust unit tests in `export/caption.rs` cover timeouts, which take two minutes per attempt here."""

from __future__ import annotations

import base64
import io
import json
import socket
import threading
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import RUST, ingest, write_cfg
from docrag_ingest import ingest as pipeline, store
from test_writer_publish_rust import ARGS, both, same_stores, setup, write  # noqa: F401 (setup is a fixture)

needs_openai = pytest.mark.skipif(__import__("importlib").util.find_spec("openai") is None,
                                  reason="install the captions extra (uv sync --extra captions)")


class FakeModel:
    """An OpenAI-compatible chat completions endpoint. Each request takes the next queued answer; with none queued,
    it answers with the prompt's last line, so a different prompt shows in the Markdown."""

    def __init__(self):
        self.requests: list[tuple[str, dict, dict]] = []
        self.answers: list[tuple[int, bytes, dict]] = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server = server
        self.url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def queue(self, code: int, body, times: int = 1, **headers):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.answers += [(code, data, {"Content-Type": "application/json", **headers})] * times

    def _handler(self):
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                if model.answers:
                    code, data, headers = model.answers.pop(0)
                else:
                    last = body["messages"][0]["content"][0]["text"].splitlines()[-1]
                    reply = {"choices": [{"message": {"content": f"  Seen: {last}\r\nPIN 1 VIN\n\nPIN 2 GND \n"}}]}
                    code, data, headers = 200, json.dumps(reply).encode(), {"Content-Type": "application/json"}
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler


@pytest.fixture
def model():
    m = FakeModel()
    yield m
    m.server.shutdown()


def picture_doc(captioned: bool = True):
    """One page with two figures, the first with a caption, and an icon too small to keep."""
    from docling_core.types.doc import BoundingBox, DocItemLabel, DoclingDocument, ImageRef, ProvenanceItem, Size
    from PIL import Image

    doc = DoclingDocument(name="pics")
    doc.add_page(page_no=1, size=Size(width=100, height=100))
    prov = ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0))
    doc.add_heading(text="Pinout", prov=prov)
    cap = doc.add_text(label=DocItemLabel.CAPTION, text="Figure 1 [top] view", prov=prov) if captioned else None
    for size, colour in [((120, 100), (10, 80, 160)), ((40, 40), (0, 0, 0)), ((200, 130), (200, 30, 30))]:
        doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", size, colour), dpi=72), prov=prov,
                        caption=cap if colour == (10, 80, 160) else None)
    return doc


def exports(tmp_path: Path, url: str, doc=None) -> tuple[str, str]:
    """The Markdown each exporter writes for `doc` with captions from `url`."""
    with ExitStack() as stack:
        py = pipeline._export(doc or picture_doc(), tmp_path / "py", "a.md", None, stack, url, "vision-7b")
        rs = pipeline._export_rust(doc or picture_doc(), tmp_path / "rs", "a.md", None, stack, ocr_words=False,
                                   caption_url=url, caption_model="vision-7b")
    return py, rs


def pixels(data: bytes):
    from PIL import Image

    with Image.open(io.BytesIO(data)) as img:
        return img.size, img.convert("RGB").tobytes()


@needs_openai
def test_both_exporters_ask_the_same_question(tmp_path, monkeypatch, model):
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    py, rs = exports(tmp_path, model.url)
    assert rs == py
    assert "![fig_001 (p.1): Figure 1 \\[top\\] view](<a_assets/fig_001.png>)\n" \
           "> [figure caption — vision-7b, unverified, p.1]\n> Seen: Source page: p.1\n> PIN 1 VIN\n> \n> PIN 2 GND\n" in py
    assert "fig_002" not in py and py.count("[figure caption — vision-7b") == 2  # the icon is not captioned
    assert len(model.requests) == 4
    by_exporter = model.requests[:2], model.requests[2:]
    for (py_path, py_headers, py_body), (rs_path, rs_headers, rs_body) in zip(*by_exporter):
        assert py_path == rs_path == "/v1/chat/completions"
        for h in ("authorization", "content-type", "accept"):
            assert py_headers[h] == rs_headers[h], h
        assert rs_headers["authorization"] == "Bearer none"
        images = [b["messages"][0]["content"][1]["image_url"]["url"] for b in (py_body, rs_body)]
        assert all(i.startswith("data:image/png;base64,") for i in images)
        assert pixels(base64.b64decode(images[0][22:])) == pixels(base64.b64decode(images[1][22:]))
        for b in (py_body, rs_body):
            b["messages"][0]["content"][1]["image_url"]["url"] = "IMAGE"
        assert py_body == rs_body
        assert py_body["model"] == "vision-7b" and py_body["max_tokens"] == 2048 and py_body["temperature"] == 0.0
    prompt = model.requests[0][2]["messages"][0]["content"][0]["text"]
    assert prompt.startswith("You are captioning a technical figure")
    assert prompt.endswith("clearly legible.\nOriginal document caption: Figure 1 [top] view\nSource page: p.1")
    assert model.requests[1][2]["messages"][0]["content"][0]["text"].endswith("legible.\nSource page: p.1")


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@needs_openai
@pytest.mark.parametrize("case", ["busy", "refused", "no_image", "flat_error", "no_choices", "null", "wrong_shape",
                                  "rate_then_ok", "text_answer", "broken_json", "not_utf8"])
def test_failures_are_written_as_python_writes_them(tmp_path, monkeypatch, model, case):
    """Captioning is best effort: the figure stays, with the reason in place of the caption. The client retries
    a 5xx, 408, 409 or 429 answer and a connection failure twice, honouring retry-after-ms."""
    monkeypatch.setenv("DOCRAG_BIN", str(RUST))
    url, requests, marker = model.url, 1, None
    if case == "busy":  # each figure: three attempts per exporter
        model.queue(503, {"error": {"message": "model loading"}}, times=12, **{"retry-after-ms": "5"})
        requests, marker = 3, "Error code: 503 - model loading"
    elif case == "refused":
        url, requests, marker = f"http://127.0.0.1:{closed_port()}/v1", 0, "Connection error."
    elif case == "no_image":
        model.queue(400, {"error": {"message": "image input not supported"}}, times=4)
        marker = "Error code: 400 - image input not supported"
    elif case == "flat_error":
        model.queue(404, b"no such route", times=4, **{"Content-Type": "text/plain"})
        marker = "Error code: 404"
    elif case == "no_choices":
        model.queue(200, {"choices": []}, times=4)
        marker = "list index out of range"
    elif case == "null":  # no text: an empty caption
        model.queue(200, {"choices": [{"message": {"content": None}}]}, times=4)
    elif case == "wrong_shape":
        model.queue(200, {"choices": [{"message": "hi"}]}, times=4)
        marker = "'str' object has no attribute 'content'"
    elif case == "rate_then_ok":
        for _ in range(4):
            model.queue(429, {"error": {"message": "slow down"}}, **{"retry-after-ms": "5"})
            model.queue(200, {"choices": [{"message": {"content": "after a retry"}}]})
        requests = 2
    elif case == "broken_json":  # labelled JSON but not JSON: json.loads' own error, where it stopped
        model.queue(200, b'{"choices": [\n  {"message": }]}', times=4)
        marker = "Expecting value: line 2 column 15 (char 28)"
    elif case == "not_utf8":
        model.queue(200, b'{"choices": "\xe4"}', times=4)
        marker = "'utf-8' codec can't decode byte 0xe4 in position 13: invalid continuation byte"
    elif case == "text_answer":  # a JSON answer labelled as text is still read
        model.queue(200, {"choices": [{"message": {"content": "labelled text"}}]}, times=4,
                    **{"Content-Type": "text/plain"})
    py, rs = exports(tmp_path, url)
    assert rs == py
    assert py.count("![fig_") == 2 and (tmp_path / "rs/a_assets/fig_003.png").is_file()
    assert len(model.requests) == 4 * requests
    if marker:
        assert py.count(f"\n> [figure caption failed: {marker}]") == 2, py
    elif case == "null":
        assert py.count("> [figure caption — vision-7b, unverified, p.1]\n> \n") == 2
    else:
        assert py.count("> [figure caption — vision-7b, unverified, p.1]\n> ") == 2 and "failed" not in py


@needs_openai
def test_writers_build_the_same_captioned_store(setup, model):
    """writer = "rust" and docrag-ingest (exporter = "python") store the same captioned Markdown, failures too."""
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {"guide.html": "Install guide\nStep one with a figure\n",
                                     "panel.html": "Front panel\nIts figure\n", "notes.md": "# Notes\n"})
    caption = ["--caption-url", model.url, "--caption-model", "vision-7b"]
    model.queue(500, {"error": {"message": "out of memory"}}, times=3, **{"retry-after-ms": "1"})  # guide.html, Python
    model.queue(200, {"choices": [{"message": {"content": "Front panel drawing"}}]})  # panel.html, Python
    model.queue(500, {"error": {"message": "out of memory"}}, times=3, **{"retry-after-ms": "1"})  # guide.html, Rust
    model.queue(200, {"choices": [{"message": {"content": "Front panel drawing"}}]})  # panel.html, Rust
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1", *caption)
    assert r.returncode == 0, r.stderr
    found = same_stores(tmp_path)
    texts = {k: store.read_text_maybe_zst(tmp_path / "py" / k) for k in found if k.endswith(".md.zst")}
    guide = next(t for k, t in texts.items() if k.endswith("/guide.md.zst"))
    panel = next(t for k, t in texts.items() if k.endswith("/panel.md.zst"))
    assert "\n> [figure caption failed: Error code: 500 - out of memory]" in guide
    assert "\n> [figure caption — vision-7b, unverified]\n> Front panel drawing" in panel
    assert len(model.requests) == 8


@needs_openai
def test_python_writer_with_the_rust_exporter_captions(tmp_path, env, model):
    """docrag-ingest add with exporter = "rust" no longer refuses captions; the Rust exporter asks the model."""
    from test_export_rust import FIXTURES, fake_docmill

    env = dict(env, DOCRAG_BIN=str(RUST), DOCRAG_DOCMILL=str(fake_docmill(tmp_path, FIXTURES / "paged.json")))
    texts = {}
    for exporter in ("python", "rust"):
        folder = tmp_path / exporter
        write_cfg(folder, md=folder / "md", extra=f'converter = "docmill"\nexporter = "{exporter}"')
        (folder / "manual.html").write_text("original")
        r = ingest(["add", "manual.html", "--vendor", "v", "--tool", "t", "--version", "1",
                    "--caption-url", model.url, "--caption-model", "m"], folder, env)
        assert r.returncode == 0, r.stderr
        texts[exporter] = [store.read_text_maybe_zst(p) for p in sorted((folder / "md").rglob("*.md.zst"))]
    assert texts["python"] == texts["rust"] and "> [figure caption — m, unverified" in texts["rust"][0]


def test_rust_writer_sync_passes_captions_on(setup, model):
    """writer = "rust": a sync captions the figures it converts instead of refusing the caption options."""
    from test_sync_rust import onedrive

    tmp_path, env = setup
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "store/md", ingest_command=["false"],
                    extra='converter = "docmill"\nwriter = "rust"')
    (tmp_path / "store").mkdir()
    sync = write(tmp_path / "OneDrive", {"board.html": "Board\nA figure\n"})
    r = onedrive(cfg, env, sync, "--debounce-minutes", "0", "--caption-url", model.url, "--caption-model", "m")
    assert r.returncode == 0, r.stderr
    (md,) = (tmp_path / "store/md").rglob("board.md.zst")
    assert "> [figure caption — m, unverified]\n> Seen: Be exact and concise." in store.read_text_maybe_zst(md)
