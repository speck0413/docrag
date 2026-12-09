"""SharePoint as an ingest source (runs only on the uploader machine; readers never touch SharePoint).

8a  OneDrive-synced folder: ingest files that have been stable for N minutes; a new hash is a new version.
8b  Microsoft Graph pull: delegated device-code sign-in (Sites.Selected), version-history backfill,
    and a delta token so later runs only see what changed.
Subfolders are kept as subfolders of the version folder.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import store
from .ingest import ingest_path

VER_IN_NAME_RX = re.compile(r"(?:^|[_\-\s])(v\d+(?:\.\d+)*|rev[_\-]?[A-Za-z0-9]+)(?=[_\-\s.]|$)", re.IGNORECASE)
GRAPH = "https://graph.microsoft.com/v1.0"


def _ext_ok(name: str) -> bool:
    return store.ext_lower(name) in store.INGEST_EXTS


def version_label(name: str, mtime: float) -> str:
    """Version from the file name (v2.1, rev-B) if it has one, else the modified time (UTC, to the minute)."""
    m = VER_IN_NAME_RX.search(Path(name).stem)
    if m:
        return m.group(1)
    return dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc).strftime("v%Y%m%d-%H%M")


def sync_onedrive_folder(sync_dir: Path, *, md_root: Path, raw_root: Path, category: str, vendor: str, tool: str,
                         debounce_minutes: float = 10.0, source_url_base: str = "", compress: bool = True,
                         index: bool = False, now: float | None = None) -> dict[str, Any]:
    """8a. Mark the synced library 'Always keep on this device', or ingest reads placeholder files."""
    now = time.time() if now is None else now
    known = {m.raw_sha256 for m in store.load_all_manifests(md_root).values() if m.raw_sha256}
    out: dict[str, Any] = {"ingested": [], "unchanged": 0, "waiting": [], "placeholders": [], "conflicts": []}
    for d, _dirs, files in store.walk(sync_dir):
        for fn in files:
            p = d / fn
            rel = p.relative_to(sync_dir).as_posix()
            if not _ext_ok(fn):
                continue
            st = p.stat()
            if st.st_size == 0:
                out["placeholders"].append(rel)
                continue
            if now - st.st_mtime < debounce_minutes * 60:
                out["waiting"].append(rel)
                continue
            if store.sha256_hex(p.read_bytes()) in known:
                out["unchanged"] += 1
                continue
            ver = version_label(fn, st.st_mtime)
            url = f"{source_url_base.rstrip('/')}/{urllib.parse.quote(rel)}" if source_url_base else ""
            o = store.IngestOpts(category=category, vendor=vendor, tool=tool, version=ver, compress=compress)
            try:
                res = ingest_path(md_root, raw_root, rel, p, o, index=index, source_url=url,
                                  source_version=ver)
            except store.ExistsError as exc:
                out["conflicts"].append(f"{rel}: {exc}")
                continue
            known.add(res["raw_sha256"])
            out["ingested"].append(res)
    return out


def _share_id(url: str) -> str:
    return "u!" + base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def _graph_json(url: str, token: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _graph_bytes(url: str, token: str) -> bytes:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        return resp.read()


def device_code_login(tenant_id: str, client_id: str, scope: str = "Sites.Selected offline_access") -> str:
    """Delegated device-code sign-in by the uploader. Least privilege: Sites.Selected, granted per site."""
    base = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0"
    body = urllib.parse.urlencode({"client_id": client_id, "scope": scope}).encode("utf-8")
    with urllib.request.urlopen(urllib.request.Request(f"{base}/devicecode", data=body, method="POST"), timeout=30) as r:
        dc = json.loads(r.read().decode("utf-8"))
    print(dc.get("message") or f"Open {dc.get('verification_uri')} and enter {dc.get('user_code')}", flush=True)
    while True:
        time.sleep(int(dc.get("interval", 5)))
        tb = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                     "client_id": client_id, "device_code": dc["device_code"]}).encode("utf-8")
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/token", data=tb, method="POST"), timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))["access_token"]
        except urllib.error.HTTPError as he:
            err = json.loads(he.read().decode("utf-8"))
            if err.get("error") in ("authorization_pending", "slow_down"):
                continue
            raise ValueError(f"SharePoint sign-in failed: {err.get('error_description') or err}") from None


def _item_path(it: dict[str, Any]) -> str:
    parent = urllib.parse.unquote(it.get("parentReference", {}).get("path", ""))
    parent = parent.split(":", 1)[1] if ":" in parent else ""
    return f"{parent.strip('/')}/{it['name']}".strip("/")


def pull_from_sharepoint(sharepoint_url: str, *, token: str, md_root: Path, raw_root: Path, category: str,
                         vendor: str, tool: str, backfill: bool = True, compress: bool = True,
                         index: bool = False, state_path: Path | None = None) -> dict[str, Any]:
    """8b. Pull a SharePoint file or folder; on a folder, later runs only see changes (delta token)."""
    root = _graph_json(f"{GRAPH}/shares/{_share_id(sharepoint_url)}/driveItem", token)
    drive = root["parentReference"]["driveId"]
    state_file = state_path or (md_root / ".sharepoint_delta.json")
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}

    items: list[dict[str, Any]] = []
    next_token = None
    if "folder" in root:
        root_path = _item_path(root)
        url = state.get(sharepoint_url) or f"{GRAPH}/drives/{drive}/items/{root['id']}/delta"
        while url:
            page = _graph_json(url, token)
            items += [it for it in page.get("value", []) if "file" in it and not it.get("deleted")]
            next_token = page.get("@odata.deltaLink")
            url = None if next_token else page.get("@odata.nextLink")
        for it in items:
            p = _item_path(it)
            it["_rel"] = p[len(root_path) + 1:] if root_path and p.startswith(root_path + "/") else it["name"]
    else:
        root["_rel"] = root["name"]
        items = [root]

    out: dict[str, Any] = {"ingested": [], "already_ingested": 0, "conflicts": [], "skipped": []}
    with tempfile.TemporaryDirectory(prefix="docrag-sp-") as td:
        for it in items:
            rel = it["_rel"]
            if not _ext_ok(rel):
                out["skipped"].append(rel)
                continue
            if backfill:
                vers = _graph_json(f"{GRAPH}/drives/{drive}/items/{it['id']}/versions", token).get("value", [])
                vers = list(reversed(vers))  # Graph lists newest first
            else:
                vers = [{"id": None}]
            for i, v in enumerate(vers):
                label = v.get("id") or version_label(it["name"], time.time())
                content = (f"{GRAPH}/drives/{drive}/items/{it['id']}/versions/{v['id']}/content" if v.get("id")
                           else f"{GRAPH}/drives/{drive}/items/{it['id']}/content")
                src = Path(td) / Path(rel).name
                src.write_bytes(_graph_bytes(content, token))
                o = store.IngestOpts(category=category, vendor=vendor, tool=tool, version=label,
                                     is_latest=(i == len(vers) - 1), compress=compress)
                try:
                    res = ingest_path(md_root, raw_root, rel, src, o, index=index,
                                      source_url=it.get("webUrl", sharepoint_url), source_version=label)
                except store.ExistsError as exc:
                    out["conflicts"].append(f"{rel} {label}: {exc}")
                    continue
                if res["status"] == "ingested":
                    out["ingested"].append(res)
                else:
                    out["already_ingested"] += 1

    # Save the delta token only after everything above was ingested, so a failed run is retried in full.
    if next_token:
        state[sharepoint_url] = next_token
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return out
