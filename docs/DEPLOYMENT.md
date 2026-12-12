# Deploying docrag

![who owns what](architecture.png)

## Getting it
Each GitHub release has one bundle per platform: `docrag-<ver>-linux-x86_64.tar.zst` or `.tar.gz` (static, any distribution)
and `docrag-<ver>-windows-x86_64.zip`. Each contains the `docrag` binary, `python/docrag_ingest-*.whl`, docs,
the plugin, `docrag.toml` and the license. Install the wheel with `pip install python/docrag_ingest-*.whl`.
The Linux build has no local search model; use a docrag server (on Windows, or built from source) for search.

## Standalone (one machine, or a shared folder)
1. Choose the store folder, local or on a network share, for example `/srv/docrag/` holding `md/` and `raw/`.
2. Install `docrag` on every reader's machine.
3. Install `docrag-ingest` (Python 3.12+) on the machines that add documents: `pip install docrag-ingest`.
   - Add `[search]` for semantic search.
   - Add `[captions]` only if you run a local vision model.
4. Write `docrag.toml`: `[paths] md_dir`, plus `allow_upload = true` on the machines that add documents.
5. Access control is the share's permissions. Readers need read access only. Writers need write access to `md/`, `raw/`
   and `archive/`.

## Server
```toml
# docrag.toml on the server
allow_upload = true          # accept /v1/ingest; leave false for a read-only server
search = false               # true once you have built an index: docrag-ingest index
max_upload_mb = 1024         # default; requests over this get HTTP 413
max_conversions = 4          # default; more uploads wait in a first-come queue
[paths]
md_dir = "/srv/docrag/md"
```
```bash
docrag serve --host 0.0.0.0 --port 8790
```
- **Python:** `docrag-ingest` must be on the server's `PATH`, or set `ingest_command = ["/opt/venv/bin/docrag-ingest"]`.
  If it is missing, `/v1/health` reports `"ingest": false` and uploads get 503.
- **Memory:** budget about 4 GB of RAM per conversion slot. With the default `max_conversions = 4`, that's about 16 GB.
  Uploads beyond the limit wait in a first-come queue.
- **Security:** there is no login and no TLS. Put the server behind a reverse proxy (TLS plus auth) or restrict it to a
  private network. Anyone who can reach it can read everything, and with `allow_upload`, add documents.
- **Run it as a service** (systemd example):
  ```ini
  [Service]
  WorkingDirectory=/srv/docrag
  ExecStart=/usr/local/bin/docrag serve --host 127.0.0.1 --port 8790
  Restart=on-failure
  User=docrag
  ```
- **Clients:** `mode = "remote"`, `server_url = "https://docs.example"`, plus `allow_upload = true` for anyone who adds
  documents.

## SharePoint and OneDrive (optional, on the machine holding the store)
- `docrag-ingest onedrive <synced folder> --vendor .. --tool ..` from cron or a timer ingests files that are
  unchanged for 10 minutes.
- `docrag-ingest sharepoint <url> --tenant-id .. --client-id ..` signs in once with a device code, then pulls only
  changes.

## Backups and upgrades
- **Backups:** back up `raw/` and `archive/`, which hold the originals. `md/` can be rebuilt from them, but it holds
  the manifests, so back it up too.
- **Search index:** `.docrag-index/` can be rebuilt any time with `docrag-ingest index`.
- **Upgrades:** the store format is versioned in [STORE_FORMAT.md](STORE_FORMAT.md). Upgrade both programs together.

## Health check
`GET /v1/health` returns `{"ok": true, "ingest": <bool>, "search": <bool>}`.
