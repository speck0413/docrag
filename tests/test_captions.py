"""Opt-in figure captions (`--caption-url`, `--caption-model`). docrag asks the vision model the question docrag
0.4's Python exporter asked (`vision.py`, the openai client; its requests and Markdown are kept as goldens) and
writes the same Markdown, also when the model fails. The model is a fake on 127.0.0.1; the Rust unit tests in
`export/caption.rs` cover timeouts, which take two minutes per attempt here.

While recording goldens both run against the same fake model, docrag first, so each test queues its answers once
per run (`runs`)."""

from __future__ import annotations

import base64
import copy
import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import docrag, write_cfg
from test_export_rust import exported, stored, unzst
from test_writer_publish_rust import ARGS, both, same_stores, setup, write  # noqa: F401 (setup is a fixture)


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


def pixels(data: bytes):
    from PIL import Image

    with Image.open(io.BytesIO(data)) as img:
        return img.size, img.convert("RGB").tobytes()


def request(entry: tuple[str, dict, dict]) -> dict:
    """One request the model got, as the goldens keep it: the path, the headers that matter, the body with the image
    as its pixels (each side encodes its own PNG)."""
    path, headers, body = entry
    body = copy.deepcopy(body)
    image = body["messages"][0]["content"][1]["image_url"]
    url, image["url"] = image["url"], "IMAGE"
    return {"path": path, "headers": {h: headers.get(h) for h in ("authorization", "content-type", "accept")},
            "body": body, "image": [url[:22], pixels(base64.b64decode(url[22:]))]}


def runs(golden) -> int:
    """How many runs ask the model: docrag, and while recording the Python exporter after it."""
    return 2 if golden.recording else 1


def captioned(tmp_path: Path, env: dict, golden, model: FakeModel, url: str) -> dict:
    """`docrag add` of `picture_doc` with captions from `url`: the Markdown, the figures and the requests the model got
    are the Python exporter's. Returns docrag's."""
    doc = picture_doc().export_to_dict()
    caption = ["--caption-url", url, "--caption-model", "vision-7b"]
    before = len(model.requests)
    rs = stored(tmp_path, env, doc, name="a.html", extra=caption)
    assert "error" not in rs, rs["error"]
    rs["requests"] = [request(r) for r in model.requests[before:]]

    def python():
        start = len(model.requests)
        py = exported(tmp_path, doc, "a.md.zst", url, "vision-7b")
        py["requests"] = [request(r) for r in model.requests[start:]]
        return py

    golden.check(rs, python)
    return rs


def test_docrag_asks_the_python_question(setup, golden, model):
    tmp_path, env = setup
    rs = captioned(tmp_path, env, golden, model, model.url)
    md = rs["markdown"]
    assert "![fig_001 (p.1): Figure 1 \\[top\\] view](<a_assets/fig_001.png>)\n" \
           "> [figure caption — vision-7b, unverified, p.1]\n> Seen: Source page: p.1\n> PIN 1 VIN\n> \n> PIN 2 GND\n" in md
    assert "fig_002" not in md and md.count("[figure caption — vision-7b") == 2  # the icon is not captioned
    assert len(model.requests) == 2 * runs(golden)
    for r in rs["requests"]:
        assert r["path"] == "/v1/chat/completions" and r["headers"]["authorization"] == "Bearer none"
        assert r["image"][0] == "data:image/png;base64,"
        assert r["body"]["model"] == "vision-7b" and r["body"]["max_tokens"] == 2048
        assert r["body"]["temperature"] == 0.0
    prompt = rs["requests"][0]["body"]["messages"][0]["content"][0]["text"]
    assert prompt.startswith("You are captioning a technical figure")
    assert prompt.endswith("clearly legible.\nOriginal document caption: Figure 1 [top] view\nSource page: p.1")
    assert rs["requests"][1]["body"]["messages"][0]["content"][0]["text"].endswith("legible.\nSource page: p.1")


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("case", ["busy", "refused", "no_image", "flat_error", "no_choices", "null", "wrong_shape",
                                  "rate_then_ok", "text_answer", "broken_json", "not_utf8"])
def test_failures_are_written_as_python_writes_them(setup, golden, model, case):
    """Captioning is best effort: the figure stays, with the reason in place of the caption. The client retries
    a 5xx, 408, 409 or 429 answer and a connection failure twice, honouring retry-after-ms."""
    tmp_path, env = setup
    url, requests, marker = model.url, 1, None
    answers = 2 * runs(golden)  # two figures per run
    if case == "busy":  # each figure: three attempts
        model.queue(503, {"error": {"message": "model loading"}}, times=3 * answers, **{"retry-after-ms": "5"})
        requests, marker = 3, "Error code: 503 - model loading"
    elif case == "refused":
        url, requests, marker = f"http://127.0.0.1:{closed_port()}/v1", 0, "Connection error."
    elif case == "no_image":
        model.queue(400, {"error": {"message": "image input not supported"}}, times=answers)
        marker = "Error code: 400 - image input not supported"
    elif case == "flat_error":
        model.queue(404, b"no such route", times=answers, **{"Content-Type": "text/plain"})
        marker = "Error code: 404"
    elif case == "no_choices":
        model.queue(200, {"choices": []}, times=answers)
        marker = "list index out of range"
    elif case == "null":  # no text: an empty caption
        model.queue(200, {"choices": [{"message": {"content": None}}]}, times=answers)
    elif case == "wrong_shape":
        model.queue(200, {"choices": [{"message": "hi"}]}, times=answers)
        marker = "'str' object has no attribute 'content'"
    elif case == "rate_then_ok":
        for _ in range(answers):
            model.queue(429, {"error": {"message": "slow down"}}, **{"retry-after-ms": "5"})
            model.queue(200, {"choices": [{"message": {"content": "after a retry"}}]})
        requests = 2
    elif case == "broken_json":  # labelled JSON but not JSON: json.loads' own error, where it stopped
        model.queue(200, b'{"choices": [\n  {"message": }]}', times=answers)
        marker = "Expecting value: line 2 column 15 (char 28)"
    elif case == "not_utf8":
        model.queue(200, b'{"choices": "\xe4"}', times=answers)
        marker = "'utf-8' codec can't decode byte 0xe4 in position 13: invalid continuation byte"
    elif case == "text_answer":  # a JSON answer labelled as text is still read
        model.queue(200, {"choices": [{"message": {"content": "labelled text"}}]}, times=answers,
                    **{"Content-Type": "text/plain"})
    rs = captioned(tmp_path, env, golden, model, url)
    md = rs["markdown"]
    assert md.count("![fig_") == 2 and "a_assets/fig_003.png" in rs["figures"]
    assert len(model.requests) == answers * requests
    if marker:
        assert md.count(f"\n> [figure caption failed: {marker}]") == 2, md
    elif case == "null":
        assert md.count("> [figure caption — vision-7b, unverified, p.1]\n> \n") == 2
    else:
        assert md.count("> [figure caption — vision-7b, unverified, p.1]\n> ") == 2 and "failed" not in md


def test_writers_build_the_same_captioned_store(setup, golden, model):
    """docrag add stores the captioned Markdown docrag-ingest stored, failures too."""
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {"guide.html": "Install guide\nStep one with a figure\n",
                                     "panel.html": "Front panel\nIts figure\n", "notes.md": "# Notes\n"})
    caption = ["--caption-url", model.url, "--caption-model", "vision-7b"]
    for _ in range(runs(golden)):
        model.queue(500, {"error": {"message": "out of memory"}}, times=3, **{"retry-after-ms": "1"})  # guide.html
        model.queue(200, {"choices": [{"message": {"content": "Front panel drawing"}}]})  # panel.html
    r = both(tmp_path, env, golden, str(docs), *ARGS, "--version", "1", *caption)
    assert r.returncode == 0, r.stderr
    same_stores(tmp_path, golden)
    guide, = (tmp_path / "rs").rglob("guide.md.zst")
    panel, = (tmp_path / "rs").rglob("panel.md.zst")
    assert "\n> [figure caption failed: Error code: 500 - out of memory]" in unzst(guide)
    assert "\n> [figure caption — vision-7b, unverified]\n> Front panel drawing" in unzst(panel)
    assert len(model.requests) == 4 * runs(golden)


def test_sync_passes_captions_on(setup, model):
    """`docrag onedrive` captions the figures it converts."""
    tmp_path, env = setup
    cfg = write_cfg(tmp_path / "cfg", md=tmp_path / "store/md")
    (tmp_path / "store").mkdir()
    sync = write(tmp_path / "OneDrive", {"board.html": "Board\nA figure\n"})
    r = docrag(["onedrive", str(sync), "--vendor", "acme", "--tool", "pmic", "--debounce-minutes", "0",
                "--caption-url", model.url, "--caption-model", "m"], cfg, env)
    assert r.returncode == 0, r.stderr
    (md,) = (tmp_path / "store/md").rglob("board.md.zst")
    assert "> [figure caption — m, unverified]\n> Seen: Be exact and concise." in unzst(md)
