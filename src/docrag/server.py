"""Zero-auth HTTP server for Python docrag (supports --memory with atomic zstd snapshot, matching Rust)."""

from __future__ import annotations

import base64
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .memdb import MemDb


def _norm_ver(ver: str) -> str:
    t = ver.strip()
    return t if t.lower().startswith("v") else f"v{t}"


def run_server(
    raw_root: Path,
    md_root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8321,
    memory: bool = True,
    snapshot: Path | None = None,
) -> None:
    snap_path = snapshot or md_root.with_name("store.docrag.zst")
    if snap_path.is_file():
        db = MemDb.load_snapshot(snap_path)
    else:
        db = MemDb.load_from_md_dir(md_root)
        db.save_snapshot(snap_path)

    md_abs = md_root.resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any], etag: str | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            qp = lambda k, d="": (qs.get(k, [d])[0])

            if parsed.path == "/v1/health":
                self._send_json(200, {"ok": True, "mode": "memory", "docs": len(db), "etag": db.etag()})
            elif parsed.path == "/v1/manifest":
                et = db.etag()
                self._send_json(200, {"etag": et, "manifest": db.manifest_tsv()}, etag=et)
            elif parsed.path == "/v1/sources":
                self._send_json(200, {"sources": db.sources()})
            elif parsed.path == "/v1/ls":
                self._send_json(200, {"entries": db.ls(qp("subdir"))})
            elif parsed.path == "/v1/find":
                self._send_json(200, {"items": db.find(qp("q"))})
            elif parsed.path == "/v1/read":
                p = qp("path")
                s = int(qp("start", "1") or "1")
                e = int(qp("end", "0") or "0")
                self._send_json(200, db.read(p, s, e))
            elif parsed.path == "/v1/image":
                rel = qp("path").lstrip("/")
                target = (md_abs / rel).resolve()
                if not str(target).startswith(str(md_abs)) or not target.is_file():
                    self._send_json(404, {"error": f"image not found: {rel}"})
                    return
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            body = self._read_json()

            if parsed.path == "/v1/stat":
                items = [db.stat(p) for p in body.get("paths", [])]
                self._send_json(200, {"items": items})
            elif parsed.path == "/v1/grep":
                try:
                    matches = db.grep(
                        body.get("pattern", ""),
                        subdir=body.get("subdir", ""),
                        vendor=body.get("vendor"),
                        tool=body.get("tool"),
                        versions=body.get("versions") or [],
                        all_versions=bool(body.get("all_versions", False)),
                        case_sensitive=bool(body.get("case_sensitive", False)),
                        files_only=bool(body.get("files_only", False)),
                        count_only=bool(body.get("count_only", False)),
                        context=int(body.get("context", 0) or 0),
                    )
                    self._send_json(200, {"matches": matches})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
            elif parsed.path == "/v1/upload":
                category = body.get("category", "docs")
                vendor = body.get("vendor", "general")
                tool = body.get("tool", "general")
                ver = _norm_ver(body.get("version", "v1.0"))
                is_latest = bool(body.get("is_latest", True))
                replace = bool(body.get("replace", False))
                filename = body.get("filename", "uploaded.md")
                data = base64.b64decode(body.get("content_b64", ""))
                sha = hashlib.sha256(data).hexdigest()
                raw_rel = f"raw/{vendor}/{tool}/{ver}-{sha[:12]}/{filename}"
                md_rel = f"{category}/{ver}/{filename}" if category in ("feedback", "internal") else f"{category}/{vendor}/{tool}/{ver}/{filename}"
                try:
                    res = db.upsert(
                        md_rel, data.decode("utf-8", errors="replace"),
                        raw_path=raw_rel, raw_sha256=sha, category=category, vendor=vendor,
                        tool=tool, version=ver, is_latest=is_latest, replace=replace,
                    )
                    db.save_snapshot(snap_path)
                    self._send_json(200, res)
                except ValueError as exc:
                    self._send_json(409, {"error": str(exc)})
            else:
                self._send_json(404, {"error": "not found"})

    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"docrag listening on http://{host}:{port}", flush=True)
    srv.serve_forever()
