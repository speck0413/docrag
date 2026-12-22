"""Helpers for the writer unit tests that drive docrag as a black box: store reads, a stand-in docmill, a fake
Microsoft Graph (with the Entra sign-in service) and a fake vision model, all on 127.0.0.1."""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import zstandard

from conftest import docrag

# ---------- store reads (docs/STORE_FORMAT.md) ----------


def manifests(md: Path) -> dict[str, dict]:
    """Every manifest row of a store by md_path, as named columns; `is_latest` as a bool."""
    rows = {}
    for manifest in sorted(md.rglob("manifest.tsv")):
        lines = manifest.read_text(encoding="utf-8").splitlines()
        header = lines[0].split("\t")
        for line in lines[1:]:
            row = dict(zip(header, line.split("\t")))
            row["is_latest"] = row["is_latest"] == "true"
            rows[row["md_path"]] = row
    return rows


def text(path: Path) -> str:
    """A document's Markdown, decompressed when it is .md.zst."""
    data = path.read_bytes()
    if path.suffix == ".zst":
        data = zstandard.ZstdDecompressor().stream_reader(data).read()  # frames need not record their size
    return data.decode("utf-8")


def source_name(row: dict) -> str:
    """The original's name below its version folder (raw/<category>/<vendor>/<tool>/<version-hash>/<name>)."""
    return row["raw_path"].split("/", 5)[5]


def doc_key(row: dict) -> tuple:
    """A document across versions: category, vendor, tool and its name, case folded."""
    name = row["md_path"].split("/", 4)[4].removesuffix(".zst")
    return row["category"], row["vendor"], row["tool"], name.casefold()


def roots(store: Path) -> list[str]:
    return ["--md", str(store / "md"), "--raw", str(store / "raw"), "--archive", str(store / "archive")]


# ---------- a stand-in docmill ----------

# `docmill convert SRC --to json --image-export-mode embedded -o OUT`: writes OUT/<stem>.json.
#   b"bad..."          fails ("broken document")
#   b"signal NAME..."  sends NAME to the writer, then hangs
#   b"{..."            is the DoclingDocument JSON itself
#   text               a heading (the first line) and paragraphs; "figure" in it adds a picture
#   anything else      a heading "Converted <file name>"
DOCMILL = r'''
import json
import os
import sys
from pathlib import Path
from docling_core.types.doc import BoundingBox, DocItemLabel, DoclingDocument, ImageRef, ProvenanceItem, Size

_, command, src, *args = sys.argv
assert command == "convert" and args[:-1] == ["--to", "json", "--image-export-mode", "embedded", "-o"], sys.argv
out = Path(args[-1]) / (Path(src).stem + ".json")
data = Path(src).read_bytes()
if data.startswith(b"bad"):
    sys.exit("broken document")
if data.startswith(b"signal "):
    import signal, time
    os.kill(os.getppid(), getattr(signal, data.split()[1].decode()))
    time.sleep(60)
if data.startswith(b"{"):
    out.write_bytes(data)
    sys.exit()
try:
    lines = [line.strip() for line in data.decode("utf-8").splitlines() if line.strip()]
except UnicodeDecodeError:
    lines = []
lines = lines or ["Converted " + Path(src).name]
doc = DoclingDocument(name=Path(src).stem)
paged = Path(src).suffix.lower() == ".pdf"
if paged:
    doc.add_page(page_no=1, size=Size(width=100, height=100))
prov = lambda: ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0)) if paged else None
doc.add_heading(text=lines[0], prov=prov())
for line in lines[1:]:
    doc.add_text(label=DocItemLabel.PARAGRAPH, text=line, prov=prov())
if b"figure" in data and not paged:
    from PIL import Image
    doc.add_picture(image=ImageRef.from_pil(Image.new("RGB", (120, 100), (len(data) % 256, 80, 160)), dpi=72))
out.write_text(json.dumps(doc.export_to_dict()))
'''


def with_docmill(folder: Path, env: dict) -> dict:
    """`env` with DOCRAG_DOCMILL naming the stand-in docmill (written into `folder`)."""
    program = folder / "fake-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + DOCMILL)
    program.chmod(0o700)
    if os.name == "nt":  # Windows runs no shebang scripts
        program = folder / "fake-docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{folder / "fake-docmill.py"}" %*')
    return dict(env, DOCRAG_DOCMILL=str(program))


def docling_json(doc) -> str:
    """A DoclingDocument as docmill writes it (field aliases such as `$ref`), for the stand-in to pass through."""
    return json.dumps(doc.export_to_dict())


# ---------- fake Microsoft Graph and Entra sign-in ----------

SECRETS = ("private1", "private2", "private3", "secret1", "secret2", "secret3")


def quick_xor_hash(data: bytes) -> str:
    """Microsoft's QuickXorHash, from its definition: byte i is XORed in at bit 11*i of a 160-bit ring, and the length
    into the last 64 bits."""
    ring = 0
    for i, byte in enumerate(data):
        shifted = byte << (11 * i % 160)
        ring ^= (shifted | shifted >> 160) & (1 << 160) - 1
    ring ^= len(data) << 96
    return base64.b64encode(ring.to_bytes(20, "little")).decode()


class FakeGraph:
    """A shared SharePoint folder (`https://sp/Specs`) on drive `d`. Items are `{id: (name, parent path)}`; each has
    the revisions in `versions` (newest first) and the content `# <id> <revision>`. Subclasses override `delta`,
    `versions_page`, `content` or `other` to change one answer. As Microsoft documents, the newest version's content
    is served at the item only: /versions/{id}/content refuses it. Versions carry their size and items the hash of
    their current content, unless `facts` is off. `intercept(handler)` answers a GET itself by returning True. Sign-in: a device code, then refresh tokens
    private1, private2, ... with access tokens secret1, secret2, ...; `revoked` refuses refreshes."""

    def __init__(self):
        self.files = {"i1": ("a.md", "Shared Documents/Specs"), "i2": ("b.md", "Shared Documents/Specs/sub")}
        self.versions = ["2.0", "1.0"]
        self.checkpoint = "NEXT"
        self.revoked = False
        self.facts = True
        self.intercept = lambda handler: False
        self.requests: list[str] = []
        self.grants: list[str] = []
        self.lock = threading.Lock()
        server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server = server
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def link(self, path: str) -> str:
        return self.base + "/graph" + path

    def env(self, env: dict) -> dict:
        return dict(env, DOCRAG_GRAPH_URL=self.base + "/graph", DOCRAG_LOGIN_URL=self.base + "/login")

    # Graph answers: a dict (JSON, 200), bytes (a file, 200) or (status, body).

    def share(self):
        return {"id": "root", "name": "Specs", "folder": {},
                "parentReference": {"driveId": "d", "path": "/drives/d/root:/Shared Documents"}}

    def entries(self) -> list[dict]:
        return [{"id": i, "name": n, "file": self.file_facts(i), "webUrl": f"https://sp/{n}",
                 "parentReference": {"path": f"/drives/d/root:/{p}"}} for i, (n, p) in self.files.items()]

    def newest(self, item: str) -> str | None:
        page = self.versions_page(item, {})
        return page["value"][0]["id"] if isinstance(page, dict) and page["value"] else None

    def file_facts(self, item: str) -> dict:
        data = self.content(item, self.newest(item)) if self.facts else None
        return {"hashes": {"quickXorHash": quick_xor_hash(data)}} if isinstance(data, bytes) and len(data) < 10_000 else {}

    def sized_versions(self, item: str, query: dict):
        page = self.versions_page(item, query)
        if not self.facts or not isinstance(page, dict):
            return page
        sizes = {v["id"]: self.content(item, v["id"]) for v in page["value"]}
        return {**page, "value": [{**v, "size": len(sizes[v["id"]])} if isinstance(sizes[v["id"]], bytes) else v
                                  for v in page["value"]]}

    def delta(self, query: dict):
        return {"value": self.entries(), "@odata.deltaLink": self.link("/drives/d/items/root/delta?token=" + self.checkpoint)}

    def versions_page(self, item: str, query: dict):
        return {"value": [{"id": v} for v in self.versions]}

    def content(self, item: str, version: str | None):
        return f"# {item} {version}\n".encode()

    def other(self, path: str, query: dict):
        return 404, {"error": path}

    def answer(self, path: str, query: dict):
        if path.startswith("/shares/"):
            return self.share()
        if path.endswith("/delta"):
            return self.delta(query)
        parts = path.strip("/").split("/")
        if parts[:3] == ["drives", "d", "items"] and len(parts) >= 4:
            item = parts[3]
            if parts[4:] == ["versions"]:
                return self.sized_versions(item, query)
            if parts[4:5] == ["versions"] and parts[6:] == ["content"]:
                if parts[5] == self.newest(item):
                    return 400, {"error": {"code": "invalidRequest",
                                           "message": "You cannot get the content of the current version."}}
                return self.content(item, parts[5])
            if parts[4:] == ["content"]:
                return self.content(item, self.newest(item))
        return self.other(path, query)

    def _handler(self):
        graph = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body, length=None):
                kind = "application/octet-stream" if isinstance(body, bytes) else "application/json"
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data) if length is None else length))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                if self.path.endswith("/devicecode"):
                    return self.reply(200, {"device_code": "device", "message": "sign in", "interval": 0})
                grant = form["grant_type"][0]
                with graph.lock:
                    graph.grants.append(grant)
                if grant.endswith("device_code"):
                    return self.reply(200, {"refresh_token": "private1", "access_token": "secret1"})
                if graph.revoked:
                    return self.reply(400, {"error": "invalid_grant", "error_description": "private2"})
                n = int(form["refresh_token"][0].removeprefix("private")) + 1
                self.reply(200, {"refresh_token": f"private{n}", "access_token": f"secret{n}"})

            def do_GET(self):
                split = urllib.parse.urlsplit(self.path)
                with graph.lock:
                    graph.requests.append(self.path)
                if graph.intercept(self):
                    return
                result = graph.answer(urllib.parse.unquote(split.path.removeprefix("/graph")),
                                      dict(urllib.parse.parse_qsl(split.query)))
                if isinstance(result, tuple) and len(result) == 3:  # (status, body, declared length)
                    return self.reply(*result)
                if isinstance(result, tuple):
                    return self.reply(*result)
                self.reply(200, result)

        return Handler

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def sharepoint(cwd: Path, env: dict, graph: FakeGraph, *extra: str, store: Path | None = None, tool: str = "board",
               url: str = "https://sp/Specs"):
    """`docrag sharepoint` into `store` (default cwd/md, cwd/raw, cwd/archive). Secrets never reach its output."""
    store = store or cwd
    r = docrag(["sharepoint", url, "--tenant-id", "t", "--client-id", "c", "--vendor", "acme", "--tool", tool,
                *roots(store), *extra], cwd, graph.env(env))
    assert not any(s in r.stdout + r.stderr for s in SECRETS), r.stdout + r.stderr
    return r


def onedrive(cwd: Path, env: dict, folder: Path, *extra: str, store: Path | None = None, vendor: str = "acme",
             tool: str = "pmic"):
    """`docrag onedrive` into `store` (default cwd/md, cwd/raw, cwd/archive)."""
    store = store or cwd
    return docrag(["onedrive", str(folder), "--vendor", vendor, "--tool", tool, *roots(store), *extra], cwd, env)


# ---------- a fake vision model ----------


class FakeModel:
    """An OpenAI-compatible chat completions endpoint that answers every request with one caption."""

    def __init__(self, caption: str = "A test caption"):
        self.requests: list[dict] = []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                model.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                data = json.dumps({"choices": [{"message": {"content": caption}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
