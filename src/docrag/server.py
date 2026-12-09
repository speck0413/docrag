"""Minimal collaborative HTTP server for multi-user polling, remote grep, hybrid search, and uploads.

Uses only stdlib http.server + threading + FileLock (zero extra server dependencies required!).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .ingest import convert_corpus
from .store import build_index, search_index
from .vision import describe_image_lazy

_INGEST_LOCK = threading.Lock()


def _manifest_etag(md_root: Path) -> str:
    mp = md_root / "manifest.tsv"
    if not mp.is_file():
        return "empty"
    return hashlib.sha256(mp.read_bytes()).hexdigest()[:16]


def run_server(
    raw_root: Path,
    md_root: Path,
    db_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8321,
    vlm_url: str | None = None,
    vlm_model: str | None = None,
) -> None:
    md_resolved = md_root.resolve()

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n) if n > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path == "/v1/health":
                self._send_json(200, {"ok": True, "etag": _manifest_etag(md_root)})
                return

            if parsed.path == "/v1/manifest":
                etag = _manifest_etag(md_root)
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.end_headers()
                    return
                mp = md_root / "manifest.tsv"
                text = mp.read_text(encoding="utf-8") if mp.is_file() else ""
                self._send_json(200, {"etag": etag, "manifest": text}, {"ETag": etag})
                return

            if parsed.path == "/v1/read":
                rel = (qs.get("path") or [""])[0].lstrip("/")
                start = int((qs.get("start") or ["1"])[0])
                end = int((qs.get("end") or ["0"])[0])
                p = (md_root / rel).resolve()
                if md_resolved not in p.parents or not p.is_file():
                    self._send_json(404, {"error": "not found"})
                    return
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                s = max(1, start)
                e = len(lines) if end == 0 else min(len(lines), max(s, end))
                self._send_json(
                    200,
                    {
                        "path": rel,
                        "start": s,
                        "end": e,
                        "total_lines": len(lines),
                        "lines": [f"{i}: {lines[i-1]}" for i in range(s, e + 1)],
                    },
                )
                return

            self._send_json(404, {"error": "unknown endpoint"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            body = self._read_json()

            if parsed.path == "/v1/grep":
                pattern = body.get("pattern", "")
                subdir = body.get("subdir", "").lstrip("/")
                max_matches = int(body.get("max_matches", 0))
                per_file = int(body.get("per_file", 0))
                target = (md_root / subdir).resolve() if subdir else md_resolved
                if target != md_resolved and md_resolved not in target.parents:
                    self._send_json(400, {"error": "invalid subdir"})
                    return
                if shutil.which("rg"):
                    cmd = ["rg", "-n", "-i"] + (["--max-count", str(per_file)] if per_file > 0 else []) + [pattern, str(target)]
                else:
                    cmd = ["grep", "-rnEi", "--include=*.md", "--include=*.csv"] + (["-m", str(per_file)] if per_file > 0 else []) + [pattern, str(target)]
                res = subprocess.run(cmd, capture_output=True, text=True)
                prefix = str(md_resolved) + "/"
                raw_hits = [l.replace(prefix, "") for l in res.stdout.splitlines()]
                hits = raw_hits[:max_matches] if max_matches > 0 else raw_hits
                self._send_json(200, {"hits": hits, "total_shown": len(hits)})
                return

            if parsed.path == "/v1/search":
                queries = body.get("queries") or []
                top_k = int(body.get("top_k", 8))
                out = [
                    {
                        "query": q,
                        "hits": search_index(
                            db_dir,
                            q,
                            top_k=top_k,
                            vendor=body.get("vendor"),
                            tool=body.get("tool"),
                            version=body.get("version"),
                            category=body.get("category"),
                            bm25_only=bool(body.get("bm25_only", False)),
                        ),
                    }
                    for q in queries[:5]
                ]
                self._send_json(200, {"results": out})
                return

            if parsed.path == "/v1/describe":
                rel = body.get("image_path", "").lstrip("/")
                p = (md_root / rel).resolve()
                if md_resolved not in p.parents or not p.is_file():
                    self._send_json(404, {"error": "image not found"})
                    return
                if not vlm_url or not vlm_model:
                    self._send_json(400, {"error": "server VLM not configured"})
                    return
                rec = describe_image_lazy(
                    p, base_url=vlm_url, model=vlm_model, caption=body.get("caption", "")
                )
                self._send_json(200, rec)
                return

            if parsed.path == "/v1/upload":
                # Serialized collaborative upload -> Docling convert -> optional re-index
                user = body.get("user", "anonymous")
                category = body.get("category", "docs")
                vendor = body.get("vendor", "general")
                tool = body.get("tool", "general")
                version = body.get("version", "latest")
                filename = Path(body.get("filename", "upload.md")).name
                content_b64 = body.get("content_b64", "")
                import base64

                if category in ("feedback", "internal"):
                    dest = raw_root / "user" / user / category / filename
                else:
                    dest = raw_root / category / vendor / tool / version / filename

                with _INGEST_LOCK:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(base64.b64decode(content_b64))
                    stats = convert_corpus(raw_root, md_root)
                    if db_dir.is_dir():
                        build_index(md_root, db_dir)
                self._send_json(200, {"uploaded": str(dest.relative_to(raw_root)), "stats": stats.__dict__})
                return

            self._send_json(404, {"error": "unknown endpoint"})

        def log_message(self, fmt: str, *args: Any) -> None:
            return  # quiet by default

    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"docrag server listening on http://{host}:{port} (md={md_root}, db={db_dir})")
    srv.serve_forever()
