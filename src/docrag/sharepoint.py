"""SharePoint ingest sources (Section 8a & 8b):
- 8a: OneDrive synced folder watcher/scheduled ingest with debounce + generated version label + source_url
- 8b: Microsoft Graph delegated device-code pull (Sites.Selected) with version history backfill & /delta incremental sync

Runs strictly on the uploader machine; readers never authenticate or touch SharePoint.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from docrag.memdb import load_all_manifests

VER_IN_NAME_RX = re.compile(r"(?:^|[_\-\s])(v\d+(?:\.\d+)*|rev[_\-]?\w+)(?:[_\-\s\.]|$)", re.IGNORECASE)
INGEST_EXTS = {".pdf", ".html", ".htm", ".docx", ".pptx", ".xlsx", ".csv", ".md", ".txt"}


def sync_onedrive_folder(
    sync_dir: Path,
    *,
    md_root: Path,
    raw_root: Path | None = None,
    category: str = "docs",
    vendor: str = "sharepoint",
    tool: str = "library",
    debounce_minutes: float = 10.0,
    source_url_base: str = "",
    compress: bool = True,
    vlm_url: str = "",
    vlm_model: str = "",
) -> dict[str, Any]:
    """Section 8a: Ingest stable files from a OneDrive-synced SharePoint folder ('Always keep on this device')."""
    from scripts.ingest_md import ingest_files

    now = time.time()
    debounce_s = debounce_minutes * 60.0
    known_hashes = {m["raw_sha256"] for m in load_all_manifests(md_root).values() if m.get("raw_sha256")}

    ingested, skipped_debounce, skipped_known, skipped_placeholder = [], [], [], []
    for p in sorted(sync_dir.rglob("*")):
        if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in INGEST_EXTS:
            continue
        st = p.stat()
        if st.st_size == 0:
            skipped_placeholder.append(str(p))
            continue
        if (now - st.st_mtime) < debounce_s:
            skipped_debounce.append(str(p))
            continue
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        if sha in known_hashes:
            skipped_known.append(str(p))
            continue

        m = VER_IN_NAME_RX.search(p.stem)
        ver = m.group(1) if m else dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).strftime("v%Y%m%d-%H%M")
        rel = p.relative_to(sync_dir).as_posix()
        surl = f"{source_url_base.rstrip('/')}/{urllib.parse.quote(rel)}" if source_url_base else ""

        res = ingest_files(
            p, md_root=md_root, raw_root=raw_root, category=category, vendor=vendor, tool=tool,
            version=ver, is_latest=True, replace=False, compress=compress,
            vlm_url=vlm_url, vlm_model=vlm_model, source_url=surl, source_version=ver,
        )
        known_hashes.add(sha)
        ingested.extend(res)

    return {
        "ingested": len(ingested),
        "skipped_debounce": len(skipped_debounce),
        "skipped_known": len(skipped_known),
        "skipped_placeholder": len(skipped_placeholder),
        "details": ingested,
    }


def _encode_share_url(url: str) -> str:
    b64 = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")
    return f"u!{b64}"


def _graph_json(url: str, token: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _graph_bytes(url: str, token: str) -> bytes:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def device_code_login(tenant_id: str, client_id: str, scope: str = "Sites.Selected offline_access") -> str:
    """Delegated OAuth2 device-code flow for the uploader machine (least privilege: Sites.Selected)."""
    dc_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/devicecode"
    body = urllib.parse.urlencode({"client_id": client_id, "scope": scope}).encode("utf-8")
    with urllib.request.urlopen(urllib.request.Request(dc_url, data=body, method="POST"), timeout=30) as r:
        dc = json.loads(r.read().decode("utf-8"))
    print(dc.get("message", f"Open {dc.get('verification_uri')} and enter {dc.get('user_code')}"), flush=True)

    tok_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    interval = int(dc.get("interval", 5))
    while True:
        time.sleep(interval)
        tb = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id,
            "device_code": dc["device_code"],
        }).encode("utf-8")
        try:
            with urllib.request.urlopen(urllib.request.Request(tok_url, data=tb, method="POST"), timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))["access_token"]
        except urllib.error.HTTPError as he:
            err = json.loads(he.read().decode("utf-8"))
            if err.get("error") in ("authorization_pending", "slow_down"):
                continue
            raise RuntimeError(f"Graph auth failed: {err}") from he


def pull_from_sharepoint_graph(
    sharepoint_url: str,
    *,
    access_token: str,
    md_root: Path,
    raw_root: Path | None = None,
    category: str = "docs",
    vendor: str = "sharepoint",
    tool: str = "library",
    backfill_versions: bool = True,
    delta_state_path: Path | None = None,
    compress: bool = True,
) -> dict[str, Any]:
    """Section 8b: Pull a SharePoint file or folder via Microsoft Graph with version backfill & delta token."""
    from scripts.ingest_md import ingest_files

    encoded = _encode_share_url(sharepoint_url)
    root_item = _graph_json(f"https://graph.microsoft.com/v1.0/shares/{encoded}/driveItem", access_token)
    drive_id = root_item["parentReference"]["driveId"]

    items_to_process: list[dict[str, Any]] = []
    delta_file = delta_state_path or (md_root / ".sharepoint_delta.json")
    delta_state = json.loads(delta_file.read_text(encoding="utf-8")) if delta_file.is_file() else {}

    if "folder" in root_item:
        next_url = delta_state.get(sharepoint_url) or f"https://graph.microsoft.com/v1.0/drives/{drive_id}/items/{root_item['id']}/delta"
        while next_url:
            page = _graph_json(next_url, access_token)
            for it in page.get("value", []):
                if "file" in it and not it.get("deleted"):
                    items_to_process.append(it)
            if "@odata.deltaLink" in page:
                delta_state[sharepoint_url] = page["@odata.deltaLink"]
                delta_file.parent.mkdir(parents=True, exist_ok=True)
                delta_file.write_text(json.dumps(delta_state, indent=2), encoding="utf-8")
                break
            next_url = page.get("@odata.nextLink")
    else:
        items_to_process.append(root_item)

    ingested = []
    with tempfile.TemporaryDirectory(prefix="docrag_sp_") as td:
        td_p = Path(td)
        for it in items_to_process:
            fname = it.get("name", "document")
            if Path(fname).suffix.lower() not in INGEST_EXTS:
                continue
            item_id = it["id"]
            web_url = it.get("webUrl", sharepoint_url)
            if backfill_versions:
                vers = _graph_json(
                    f"https://graph.microsoft.com/v1.0/drives/{drive_id}/items/{item_id}/versions", access_token
                ).get("value", [])
                # Oldest -> newest so newest becomes is_latest=True
                vers = list(reversed(vers))
            else:
                vers = [{"id": "current"}]

            for idx, v in enumerate(vers):
                v_label = str(v.get("id", "1.0"))
                is_lat = idx == len(vers) - 1
                dl_url = (
                    f"https://graph.microsoft.com/v1.0/drives/{drive_id}/items/{item_id}/content"
                    if v_label == "current"
                    else f"https://graph.microsoft.com/v1.0/drives/{drive_id}/items/{item_id}/versions/{v_label}/content"
                )
                try:
                    blob = _graph_bytes(dl_url, access_token)
                except Exception:
                    continue
                tmp_f = td_p / fname
                tmp_f.write_bytes(blob)
                ingested.extend(
                    ingest_files(
                        tmp_f, md_root=md_root, raw_root=raw_root, category=category, vendor=vendor, tool=tool,
                        version=v_label, is_latest=is_lat, replace=False, compress=compress,
                        source_url=web_url, source_version=v_label,
                    )
                )
    return {"items_checked": len(items_to_process), "ingested": len(ingested), "details": ingested}
