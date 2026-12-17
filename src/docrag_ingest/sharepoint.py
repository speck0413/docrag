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
import os
import sys
import shutil
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any

from . import store
from .ingest import ingest_path, refresh_indexes

VER_IN_NAME_RX = re.compile(r"(?:^|[_\-\s])(v\d+(?:\.\d+)*|rev[_\-]?[A-Za-z0-9]+)(?=[_\-\s.]|$)", re.IGNORECASE)
GRAPH = "https://graph.microsoft.com/v1.0"


def _ext_ok(name: str) -> bool:
    return not Path(name).name.startswith("~$") and store.ext_lower(name) in store.INGEST_EXTS


def version_label(name: str, mtime: float) -> str:
    """Version from the file name (v2.1, rev-B) if it has one, else the modified time (UTC, to the minute)."""
    m = VER_IN_NAME_RX.search(Path(name).stem)
    if m:
        return m.group(1)
    return dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc).strftime("v%Y%m%d-%H%M")


def _retry_sync(sync):
    """Recompute names and versions if another publication won the race."""
    @wraps(sync)
    def run(*args, **kwargs):
        for _ in range(2):
            try:
                return sync(*args, **kwargs)
            except store.BatchChanged:
                pass
        raise ValueError("The store changed during sync. Retry when other writers have finished.")
    return run


@contextmanager
def _sync_batches(batch):
    """Keep the naming snapshot across groups, but release stage locks after each commit."""
    publishing = False

    def flush_if_full():
        nonlocal publishing
        if len(batch.plans) >= batch.interval:
            publishing = True
            batch.finish()
            publishing = False

    try:
        yield flush_if_full
    finally:
        # Validate even an unchanged snapshot, but never resubmit a failed publication.
        if not publishing:
            batch.finish()


@_retry_sync
def sync_onedrive_folder(sync_dir: Path, *, md_root: Path, raw_root: Path, category: str, vendor: str, tool: str,
                         debounce_minutes: float = 10.0, source_url_base: str = "", compress: bool = True,
                         index: bool = False, now: float | None = None, **conversion: Any) -> dict[str, Any]:
    """8a. Mark the synced library 'Always keep on this device', or ingest reads placeholder files."""
    if not sync_dir.is_dir():
        raise ValueError(f"OneDrive folder not found at {sync_dir}. Check the synced folder and retry.")
    store.validate_roots(md_root, raw_root)
    store.check_input_folder(sync_dir, md_root, raw_root)
    now = time.time() if now is None else now
    touched = []
    out: dict[str, Any] = {"ingested": [], "unchanged": 0, "waiting": [], "placeholders": [], "errors": [], "conflicts": []}

    def walk_error(exc):
        out["errors"].append(f"Cannot scan {exc.filename}. Check folder access and retry.")

    paths = {}
    for d, _, files in store.walk(sync_dir, onerror=walk_error):
        for fn in files:
            p = d / fn
            if not _ext_ok(fn) or p.is_symlink():
                continue
            try:
                rel = store.clean_rel_name(p.relative_to(sync_dir).as_posix())
            except ValueError as exc:
                out["errors"].append(str(exc))
                continue
            if rel in paths:
                out["errors"].append(f"Several files map to {rel}. Rename one and retry.")
                paths[rel] = None
            else:
                paths[rel] = p
    batch = store.PublicationBatch(md_root, raw_root, store.IngestOpts(category, vendor, tool, "1"), [])
    rows = batch.rows()
    known = {(store.doc_key(m), m.source_url): m for m in rows if m.is_latest}
    versions = {(store.doc_key(m), m.version) for m in rows}
    names = store.markdown_names((rel for rel, p in paths.items() if p is not None), rows)
    with _sync_batches(batch) as flush_if_full:
        for rel, p in paths.items():
            if p is None:
                continue
            try:
                st = p.stat()
                if st.st_size == 0:
                    out["placeholders"].append(rel)
                    continue
                if now - st.st_mtime < debounce_minutes * 60:
                    out["waiting"].append(rel)
                    continue
                url = f"{source_url_base.rstrip('/')}/{urllib.parse.quote(rel)}" if source_url_base else store.real(p).as_uri()
                key = "\t".join((category, vendor, tool, names[rel].casefold()))
                current = known.get((key, url))
                same = current and store.file_hash(p) == current.raw_sha256
                if same:
                    original = store.contained(raw_root, current.raw_path[4:])
                    doc = store.contained(md_root, current.md_path)
                    if (original.is_file() and store.file_hash(original) == current.raw_sha256
                            and store.readable_markdown(doc, current)):
                        if index:
                            touched.append({"path": current.md_path})
                        out["unchanged"] += 1
                        continue
                ver = current.version if same else version_label(p.name, st.st_mtime)
                # A restored file can have its old timestamp. Preserve each change even within a minute.
                if not same and not VER_IN_NAME_RX.search(p.stem):
                    base = ver
                    sequence = 1
                    while (key, ver) in versions:
                        sequence += 1
                        ver = f"{base}-{sequence}"
                o = store.IngestOpts(category=category, vendor=vendor, tool=tool, version=ver, compress=compress,
                                     markdown_name=names[rel], batch=batch)
                # warnings=[] runs the Markdown image-link checks (a lone file: no images travel with it)
                res = ingest_path(md_root, raw_root, rel, p, o, source_url=url,
                                  source_version=ver, warnings=[], **conversion)
            except store.ExistsError as exc:
                out["conflicts"].append(f"{rel}: {exc}")
                continue
            except (ValueError, OSError, ImportError) as exc:
                out["errors"].append(f"{rel}: {exc}")
                continue
            out["ingested"].append(res)
            touched.append(res)
            flush_if_full()
    finish_index(md_root, index, touched, out, conversion.get("indexer", "python"))
    return out


def _share_id(url: str) -> str:
    return "u!" + base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def _graph_json(url: str, token: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _graph_download(url: str, token: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as f:
        shutil.copyfileobj(resp, f, length=1024 * 1024)
        if resp.headers.get("Content-Length") and f.tell() != int(resp.headers["Content-Length"]):
            raise OSError("Incomplete SharePoint download. Retry the sync.")


def device_code_login(tenant_id: str, client_id: str, state_dir: Path) -> str:
    """Serialize refreshes and atomically rotate a private, application-specific credential."""
    key = store.sha256_hex(json.dumps([tenant_id, client_id]).encode())
    with store.Lock(state_dir / ".sharepoint_tokens.lock"):
        cache = store.contained(state_dir, f".sharepoint_tokens-{key}")
        base = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0"
        if cache.exists():
            cache.chmod(0o600)
            refresh = cache.read_text(encoding="utf-8")
            data = urllib.parse.urlencode({"grant_type": "refresh_token", "client_id": client_id,
                                           "refresh_token": refresh}).encode()
            try:
                with urllib.request.urlopen(urllib.request.Request(f"{base}/token", data=data), timeout=30) as r:
                    tokens = json.loads(r.read())
            except urllib.error.HTTPError as exc:
                if json.loads(exc.read()).get("error") == "invalid_grant":
                    raise ValueError(f"SharePoint authorization expired. Remove {cache} and sign in again interactively.") from None
                raise ValueError("Cannot refresh SharePoint access. Check the Entra application and retry.") from None
        else:
            tokens = _interactive_login(base, client_id)
            if not tokens.get("refresh_token"):
                raise ValueError("No refresh token issued. Check offline_access and sign in again.")
        if not tokens.get("access_token"):
            raise ValueError("No SharePoint access token issued. Check the app permissions and retry.")
        if tokens.get("refresh_token"):
            with tempfile.NamedTemporaryFile(dir=state_dir, prefix=".token-", delete=False) as f:
                tmp = Path(f.name)
                try:
                    tmp.chmod(0o600)
                    f.write(tokens["refresh_token"].encode())
                    f.close()
                    os.replace(tmp, cache)
                finally:
                    tmp.unlink(missing_ok=True)
        return tokens["access_token"]


def _interactive_login(base: str, client_id: str) -> dict[str, str]:
    """Delegated device-code sign-in by the uploader. Least privilege: Sites.Selected, granted per site."""
    scope = "Sites.Selected offline_access"
    body = urllib.parse.urlencode({"client_id": client_id, "scope": scope}).encode("utf-8")
    with urllib.request.urlopen(urllib.request.Request(f"{base}/devicecode", data=body, method="POST"), timeout=30) as r:
        dc = json.loads(r.read().decode("utf-8"))
    print(dc.get("message") or f"Open {dc.get('verification_uri')} and enter {dc.get('user_code')}", file=sys.stderr, flush=True)
    while True:
        time.sleep(int(dc.get("interval", 5)))
        tb = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                     "client_id": client_id, "device_code": dc["device_code"]}).encode("utf-8")
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/token", data=tb, method="POST"), timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            err = json.loads(he.read().decode("utf-8"))
            if err.get("error") in ("authorization_pending", "slow_down"):
                continue
            raise ValueError("SharePoint sign-in failed. Check app permissions and retry.") from None


def _item_path(item, drive, token, parents):
    """Resolve drive-relative Graph paths, including pathless delta references."""
    if "root" in item:
        return ""
    ref = item.get("parentReference") or {}
    if ref.get("driveId", drive) != drive:
        raise ValueError("Unexpected parent drive.")
    path = ref.get("path")
    if path:
        try:
            prefix, sep, parent = urllib.parse.unquote(path, errors="strict").partition(":")
        except UnicodeDecodeError:
            raise ValueError("The parent path is not valid UTF-8. Rename the folder and retry.") from None
        if not sep or prefix.rsplit("/", 1)[-1] != "root" or (parent and not parent.startswith("/")):
            raise ValueError("Invalid parent path.")
        parent = parent.strip("/")
    else:
        parent_id = ref.get("id")
        if not parent_id or (parent_id in parents and parents[parent_id] is None):
            raise ValueError("Missing or circular parent reference.")
        if parent_id not in parents:
            parents[parent_id] = None
            folder = _graph_json(f"{GRAPH}/drives/{drive}/items/{urllib.parse.quote(parent_id, safe='')}", token)
            if not isinstance(folder, dict) or folder.get("id", parent_id) != parent_id:
                raise ValueError("Unexpected parent identity.")
            parents[parent_id] = _item_path(folder, drive, token, parents)
        parent = parents[parent_id]
    return f"{parent}/{item['name']}".lstrip("/")


def _reserve_items(batch, items, drive, category, vendor, tool, errors):
    # Reserve before downloading. A failed sync may already have published versions.
    md, raw = batch.md, batch.raw
    prefix = "\t".join((category, vendor, tool, ""))
    with store.Lock(md / ".ingest.lock"):
        store.check_format(md)
        store.recover(store.real(md), store.real(raw))
        batch.check()
        if store.graph_owners(md) != batch.owners:
            raise store.BatchChanged
        rows = batch.rows()
        try:
            names = store.markdown_names((it["_rel"] for it in items), rows)
        except ValueError as exc:
            errors.append(f"{exc} The checkpoint was not advanced.")
            return [], {}, rows
        owners = batch.owners
        by_id = {}
        for key, pair in owners.items():
            if key.startswith(prefix) and pair[0] == drive:
                by_id.setdefault(pair[1], set()).add(key)
        sources = {}
        source_keys = {}
        for row in rows:
            key = store.doc_key(row)
            sources.setdefault(key, set()).add(row.source_url)
            source_keys.setdefault(store.source_name(row).casefold(), set()).add(key)
        reserved = {prefix + key[len(prefix):].casefold(): pair for key, pair in owners.items() if key.startswith(prefix)}
        groups = {}
        for item in items:
            rel = item["_rel"]
            groups.setdefault(prefix + names[rel], []).append(item)

        accepted = []
        changed = False
        for key, group in groups.items():
            item = group[0]
            ident = item["id"]
            identity = [drive, ident]
            previous = by_id.get(ident, set())
            folded = prefix + key[len(prefix):].casefold()
            # A move retains the logical key so publication supersedes exactly
            # this item's history. Never merge two previously separate histories.
            if (len(previous) > 1
                    or any(it["id"] != ident for it in group)
                    or reserved.get(folded, identity) != identity
                    or any(reserved.get(k, identity) != identity for k in source_keys.get(item["_rel"].casefold(), ()))
                    or (folded not in reserved and folded in sources and (previous or sources[folded] != {item["_source"]}))):
                errors.append(f"Conflicting SharePoint items at {item['_rel']}. Choose distinct destinations "
                              "and retry. The checkpoint was not advanced.")
                continue
            if previous:
                names[item["_rel"]] = next(iter(previous)).removeprefix(prefix)
            else:
                owners[key] = identity
                changed = True
            accepted.extend(group)
        if changed:
            store.atomic_write(store.contained(md, ".sharepoint_items.json"), json.dumps(owners).encode())
    return accepted, names, rows


def pull_from_sharepoint(sharepoint_url: str, *, token: str, md_root: Path, raw_root: Path, category: str,
                         vendor: str, tool: str, backfill: bool = True, compress: bool = True,
                         index: bool = False, state_path: Path | None = None, **conversion: Any) -> dict[str, Any]:
    """8b. Pull a SharePoint file or folder; on a folder, later runs only see changes (delta token)."""
    store.validate_roots(md_root, raw_root)
    state_file = state_path or (md_root / ".sharepoint_delta.json")
    with store.Lock(state_file.with_suffix(".lock")):
        return _pull(sharepoint_url, token, md_root, raw_root, category, vendor, tool, backfill,
                     compress, index, state_file, conversion)


@_retry_sync
def _pull(sharepoint_url, token, md_root, raw_root, category, vendor, tool, backfill,
          compress, index, state_file, conversion):
    scope = json.dumps([sharepoint_url, str(store.real(md_root)), category, vendor, tool, backfill])
    root = _graph_json(f"{GRAPH}/shares/{_share_id(sharepoint_url)}/driveItem", token)
    drive = root["parentReference"]["driveId"]
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        # The checkpoint is rewritten below; a misreported "not found" would drop every other scope's token.
        store._confirmed_missing(state_file, exc)
        state = {}

    out: dict[str, Any] = {"ingested": [], "already_ingested": 0, "errors": [], "conflicts": [], "skipped": []}
    items: list[dict[str, Any]] = []
    next_token = None
    if "folder" in root:
        latest = {}
        url = state.get(scope) or f"{GRAPH}/drives/{drive}/items/{root['id']}/delta"
        while url:
            page = _graph_json(url, token)
            for item in page.get("value", []):
                # A later page can rename or delete an item seen earlier.
                if item.get("id"):
                    latest[item["id"]] = item
                elif "file" in item and "deleted" not in item:
                    items.append(item)
            next_token = page.get("@odata.deltaLink")
            url = None if next_token else page.get("@odata.nextLink")
        items.extend(it for it in latest.values() if "file" in it and "deleted" not in it)
    else:
        items = [root]

    resolved = []
    parents = {}
    for it in items:
        if not _ext_ok(it["name"]):
            out["skipped"].append(it["name"])
            continue
        try:
            if not it.get("id"):
                raise ValueError("Missing item ID.")
            rel = it["name"]
            if "folder" in root:
                if root["id"] not in parents:
                    parents[root["id"]] = _item_path(root, drive, token, parents)
                prefix = parents[root["id"]]
                prefix = prefix + "/" if prefix else ""
                path = _item_path(it, drive, token, parents)
                if not path.startswith(prefix):
                    raise ValueError("Parent outside the selected folder.")
                rel = path[len(prefix):]
            it["_rel"] = store.clean_rel_name(rel)
            it["_source"] = it.get("webUrl") or sharepoint_url
            resolved.append(it)
        except (KeyError, ValueError, OSError) as exc:
            out["errors"].append(f"Cannot resolve the parent or identity of {it['name']} ({it.get('id')}). "
                                 f"Check Graph access and retry. The checkpoint was not advanced. {exc}")

    touched = []
    batch = store.PublicationBatch(md_root, raw_root, store.IngestOpts(category, vendor, tool, "1"), [])
    items, names, rows = _reserve_items(batch, resolved, drive, category, vendor, tool, out["errors"])
    originals = {(store.doc_key(m), m.version.lower()): store.source_name(m) for m in rows}
    histories = None
    staged = {}
    with _sync_batches(batch) as flush_if_full:
        with tempfile.TemporaryDirectory(prefix="docrag-sp-") as td:
            for it in items:
                rel = it["_rel"]
                key = "\t".join((category, vendor, tool, names[rel].casefold()))
                try:
                    if backfill:
                        vers = []
                        url = f"{GRAPH}/drives/{drive}/items/{it['id']}/versions"
                        while url:
                            page = _graph_json(url, token)
                            vers.extend(page.get("value", []))
                            url = page.get("@odata.nextLink")
                        if not vers:
                            vers = [{"id": None}]
                        vers = list(reversed(vers))  # Graph lists newest first
                    else:
                        vers = [{"id": None}]
                except (ValueError, OSError) as exc:
                    out["errors"].append(f"{rel}: Cannot list versions. Check Graph access and retry. {exc}")
                    continue
                for i, v in enumerate(vers):
                    content = (f"{GRAPH}/drives/{drive}/items/{it['id']}/versions/{v['id']}/content" if v.get("id")
                               else f"{GRAPH}/drives/{drive}/items/{it['id']}/content")
                    label = v.get("id") or "current"
                    src = Path(td) / Path(rel).name
                    try:
                        _graph_download(content, token, src)
                        label = v.get("id")
                        if not label:
                            # No Graph revision (including --no-backfill). Reuse the current
                            # label for retries, even for versions created by older writers.
                            digest = store.file_hash(src)
                            if histories is None:
                                histories = {}
                                for m in rows:
                                    histories.setdefault(store.doc_key(m), {})[m.version] = m.raw_sha256 if m.is_latest else None
                            history = histories.setdefault(key, {})
                            current = next((version for version, sha in history.items() if sha == digest), None)
                            if current:
                                label = current
                            else:
                                base = label = "v" + digest[:12]
                                seq = 1
                                while label in history:
                                    seq += 1
                                    label = f"{base}-{seq}"
                        o = store.IngestOpts(category=category, vendor=vendor, tool=tool, version=label,
                                             is_latest=(i == len(vers) - 1), compress=compress, markdown_name=names[rel],
                                             graph_identity=(drive, it["id"]), batch=batch)
                        # Graph lists old revisions under the new name after a rename.
                        slot = (key, store.norm_ver(label).lower())
                        if slot in staged:
                            if staged[slot] != store.file_hash(src):
                                raise store.ExistsError("Graph returned conflicting revisions. Check the history and retry.")
                            out["already_ingested"] += 1
                            continue
                        original = originals.get(slot, rel)
                        res = ingest_path(md_root, raw_root, original, src, o, source_url=it["_source"],
                                          source_version=label, warnings=[], **conversion)
                    except store.ExistsError as exc:
                        out["conflicts"].append(f"{rel} {label}: {exc}")
                        continue
                    except (ValueError, OSError, ImportError) as exc:
                        out["errors"].append(f"{rel} {label}: {exc}")
                        continue
                    finally:
                        src.unlink(missing_ok=True)
                    if not v.get("id"):
                        # Delta pages may contain the same item more than once.
                        histories[key] = dict.fromkeys(history)
                        histories[key][label] = digest
                    staged[slot] = res.get("raw_sha256")
                    touched.append(res)
                    if res["status"] == "ingested":
                        out["ingested"].append(res)
                    else:
                        out["already_ingested"] += 1
                    flush_if_full()
    finish_index(md_root, index, touched, out, conversion.get("indexer", "python"))
    # Save the delta token only after everything above was ingested, so a failed run is retried in full.
    if next_token and not out["conflicts"] and not out["errors"] and not out.get("warnings"):
        state[scope] = next_token
        with store.Lock(md_root / ".ingest.lock"):
            store.check_format(md_root)
            store.recover(store.real(md_root), store.real(raw_root))
            store.atomic_write(state_file, json.dumps(state, indent=2).encode())
    return out


def finish_index(md_root: Path, index: bool, touched: list[dict], out: dict, indexer: str = "python") -> None:
    if index:
        refresh_indexes(md_root, touched, indexer)
        warnings = [row["warning"] for row in touched if "warning" in row]
        if warnings:
            out["warnings"] = warnings
