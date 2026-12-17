# Deploying docrag

![who owns what](architecture.png)

## Getting it
Each GitHub release has three bundles:

| bundle | runs on | local search |
|---|---|---|
| `docrag-<ver>-linux-x86_64-glibc.tar.gz` (or `.tar.zst`) | glibc 2.34 or later: RHEL, Rocky and Alma Linux 9 or later, Ubuntu 22.04 or later, Debian 12 or later | yes |
| `docrag-<ver>-linux-x86_64.tar.gz` (or `.tar.zst`) | any x86-64 Linux (static) | only through a docrag server |
| `docrag-<ver>-windows-x86_64.zip` | Windows x86-64 | yes |

Each contains the `docrag` binary, `python/docrag_ingest-*.whl`, `constraints.txt`, docs, the plugin,
`docrag.toml` and the license. Both Linux bundles also hold `install.sh`.
Each also comes without Python, as `docrag-<ver>-<platform>-no-python` (0.5.0, experimental): the same files minus
`python/` and `constraints.txt`, for a store written by the Rust writer in `docrag` itself; see
[Without Python](#without-python-the-rust-writer-experimental).
Add `docrag` to `PATH` for the plugin. The glibc bundle is built on Rocky Linux 9 and also holds
`libonnxruntime.so.1` (Microsoft's ONNX Runtime 1.31.0). Keep it in the same folder as `docrag`, which finds it
there, and link `docrag` into `PATH` rather than copying it alone. It needs OpenSSL 3 at runtime: `openssl-libs`
on RHEL-family systems (installed by default) and `libssl3` on Debian 12 or Ubuntu 22.04 (`sudo apt install libssl3`;
slim container images lack it).
The glibc and Windows bundles also hold pdfium (`libpdfium.so`, `pdfium.dll`), which only `writer = "rust"` uses,
to read the words a PDF prints inside its figures. It is the library from the pypdfium2 wheel the Python writer
installs (5.15.2, pinned in `uv.lock`), so both writers read the same words; keep it beside `docrag` as well.
`DOCRAG_PDFIUM` names another copy, for example in a source build
`.venv/lib/python3.*/site-packages/pypdfium2_raw/libpdfium.so`. The static bundle cannot load it.
ONNX Runtime, which runs search embeddings in both programs (and OCR in the writer), sends usage telemetry to
Microsoft unless `ORT_DISABLE_TELEMETRY` is set. docrag and docrag-ingest set it to `1` at startup unless it is
already set, so no telemetry leaves the host. Use the glibc bundle for a Linux server with search. The static bundle cannot run
semantic search locally, but it can search through a docrag server.

**Building from source** (other CPUs, or to change the build): on a glibc host with a Rust
toolchain, build the reader with the default features and the writer with the search extra. Building needs
`pkg-config`, the OpenSSL headers and a C/C++ toolchain (Debian/Ubuntu: `sudo apt install build-essential pkg-config
libssl-dev`), and the server needs OpenSSL 3 at runtime (`libssl3`):

```bash
git clone https://github.com/speck0413/docrag && cd docrag && git checkout v0.5.0
cargo build --release --locked        # target/release/docrag, search included; downloads ONNX Runtime once
uv sync --locked --extra search       # docrag-ingest with the embedding model, for docrag-ingest index
sudo install -m 0755 target/release/docrag /usr/local/bin/docrag
```

Then, in the server's `docrag.toml`, set `search = true` and point `ingest_command` (above `[paths]`) at the writer,
for example `ingest_command = ["/path/to/docrag/.venv/bin/docrag-ingest"]`, run that `docrag-ingest index`, and
serve as below.

There is no macOS bundle. Release CI pins Rust 1.93.1 and uses full commit IDs
for checkout, rust-toolchain, setup-uv, upload-artifact and download-artifact.
Review upstream commits before updating these pins. Avoid moving tags, especially
in the job with release write access. Hosted runner images can still change
between builds of the same release.

### Writer installation

From the extracted bundle, run `python3 -m venv .venv` with Python 3.11 through 3.13 (for example `python3.13`, `python3.12` or `python3.11`).
Activate it with `source .venv/bin/activate` on Linux or `.\.venv\Scripts\Activate.ps1` in PowerShell.

On Linux x86-64, install the pinned CPU packages first. Both steps use the bundled
constraints from `uv.lock`.

```bash
python -m pip install -c constraints.txt --extra-index-url https://download.pytorch.org/whl/cpu torch torchvision
python -m pip install -c constraints.txt python/*.whl
```

On Windows, run only the second command with the exact wheel filename.
For optional features, quote the exact wheel path with `[search]` or `[captions]` appended.

### A server in your own folder, with the fewest root steps (Linux)

The Linux bundles hold `install.sh`, which installs the server into a folder you own. Everything lives there
and runs as you: the programs, the Python writer, the store, models, temporary files and the start script.
Whatever needs root goes in `IT-REQUEST.txt` in that folder, ready to send to IT.
`install.sh` is new in 0.4.1, and some upgrade edge cases are still open (see Known limits in the changelog). Rehearse an
upgrade on a pilot host (stop, re-run, start, add a document) before upgrading a production server with it.

```bash
tar -xzf docrag-<ver>-linux-x86_64-glibc.tar.gz && cd docrag-<ver>-linux-x86_64-glibc
./install.sh --check /data/docrag    # what is missing and the root commands for it; changes nothing,
                                     # and exits 1 while anything is missing or left for IT
                                     # (a firewall step alone doesn't count: the port may be open already)
./install.sh /data/docrag            # installs what it can and writes /data/docrag/IT-REQUEST.txt
# run it as the account that will run docrag, never with sudo
```

At most, IT runs these, all in one request:

| needed for | command |
|---|---|
| Python 3.11 to 3.13, if none is installed (Rocky 9's `python3` is 3.9) | `sudo dnf install -y python3.12` |
| the folder, if you can't create it | `sudo install -d -o you -g yourgroup -m 0750 /data/docrag` |
| starting at boot, with the default `--service user` | `sudo loginctl enable-linger you` |
| or instead, with `--service system` | writing the unit from the text in `IT-REQUEST.txt` (it runs as you, never root; IT can read exactly what it installs), then `sudo systemctl daemon-reload && sudo systemctl enable docrag.service` |
| other machines reaching it directly (`--host 0.0.0.0`) | `sudo firewall-cmd --permanent --add-port=8321/tcp && sudo firewall-cmd --reload` |

After IT has run them, run the same `./install.sh` command again, with the same options. The first run that gets
as far as installing the programs also creates the empty store in `/data/docrag/store`, so you can start the service straight away with `systemctl --user start docrag` (or
`sudo systemctl start docrag`), then add documents with
`/data/docrag/bin/docrag-ingest add handbook.pdf --vendor acme --tool widget --version 4`.

- **What you can edit.** `start.sh` (address, port, flags), `env.sh` (environment, such as a proxy) and
  `docrag.toml`. The service only runs `/usr/bin/bash /data/docrag/start.sh`, so edit freely and restart it;
  SELinux needs no relabelling. Upgrades keep all three.
- **The user service** (default) is yours to control with `systemctl --user` and logs to
  `journalctl --user -u docrag`. Once lingering is on, it starts at boot. It needs a user service manager,
  which `su` and `sudo -iu` don't start: log in as that account over SSH, or use `--service system`.
- **Changing the unit** (for example to wait for another mount): use a drop-in, which upgrades keep, not the
  unit file, which they rewrite. `systemctl --user edit docrag.service` (or `sudo systemctl edit docrag.service`),
  then add `[Unit]` and `RequiresMountsFor=/the/store`.
- **The system service** runs as you, never as root. `IT-REQUEST.txt` asks IT for a sudoers rule that lets you
  start, stop and restart it without a password, which upgrades need; without it, each start goes through IT.
- **Upgrading:** stop the service, any server started with `start.sh`, and any `docrag ingest` or `docrag-ingest`
  runs (install.sh refuses while a program from the folder runs), extract
  the new bundle, run its `./install.sh /data/docrag`, then start the service. A re-run reuses the first install's choices (mode,
  address, port, service, uploads) and refuses to change them; edit `start.sh` or `docrag.toml` instead.
  Upgrade a docmill writer this way too: a plain `pip install -U` in its venv would add Docling and torch.
  `pip check` in that venv lists Docling, torch and torchvision as missing; that is expected.
- **Safety:** it refuses root, and the writer refuses to run without `env.sh` or from a copied folder. A
  `DOCRAG_CONFIG` already set in your shell takes precedence over the one in `env.sh` (docrag passes each
  job's configuration that way), so unset it, or point it at `/data/docrag/docrag.toml`, before running
  `bin/docrag-ingest` by hand. An upgrade is all or nothing: the new reader, library and writer are staged
  beside the old ones and switched over together, and a failure, Ctrl-C, hang-up or kill at any point leaves
  (or, on the next run, puts back) the whole previous version. Registering the user service comes after that
  switch-over; if it fails, the new version stays installed and install.sh says so. Only one install.sh runs
  on a folder at a time. `start.sh` always uses the folder's own `env.sh`, never a `DOCRAG_CONFIG` or `TMPDIR`
  from the shell that starts it. It installs only into a new or empty
  folder, or one it made before (not a copy of one), and replaces only what it
  owns (`bin/`, `venv/`, `share/` with the bundled docs and templates). Paths may not contain spaces or quotes.
- **Uploads are off.** The server accepts uploads only with `--allow-upload` (or `allow_upload = true`), and
  docrag has no logins, so anyone who can reach it could then add documents. Local `bin/docrag-ingest add`
  works either way.
- **docmill instead of Docling (experimental):** `--docmill /path/to/docmill` installs the writer without Docling or torch
  (about 400 MB instead of 3 GB, and no Docling model downloads; building a search index still fetches
  the small embedding model from huggingface.co once) and sets `converter = "docmill"` in `docrag.toml`.
  docrag does not ship docmill; supply the executable yourself. If docmill moves, run install.sh again with
  `--docmill` and the new path, and set `docmill_binary` in `docrag.toml` to match. Use it for evaluation only: it is not yet
  supported for production, which waits for whole-corpus benchmark scores within 1% of Docling, and
  re-converting a docmill store with Docling later can move citations.
- **Options:** `--reader-only` installs only the reader (no Python, no uploads) for a store a writer keeps
  elsewhere: point the paths in `docrag.toml` at it before starting, and if it is on another mount, add a
  drop-in as above; `--host` and `--port` set
  where it listens (default `127.0.0.1:8321`). Installing the writer downloads about 3 GB from PyPI and
  download.pytorch.org, and the first conversion fetches models from huggingface.co. Behind a proxy, set
  `HTTPS_PROXY` first and in `env.sh`. The writer uses the first of `python3.12`, `python3.13`, `python3.11` and `python3` on your `PATH` that is
  3.11 to 3.13; if that
  is one under your home folder (uv or pyenv), install.sh warns, because upgrading or removing it breaks the
  writer. Where the system Python is 3.14 or later and no 3.11 to 3.13 package exists, that is the way:
  `uv python install 3.13`, put it first on `PATH`, run install.sh, and keep that Python installed.

The manual steps below do the same with root throughout.

### Without Python: the Rust writer (experimental)

`install.sh --no-python` installs a server whose writer is `docrag` itself: no Python, uv, pip, venv or
downloads at install time. Use the `-no-python` bundle (the full bundle works too; its wheel is left unused).
Everything else is as above: the same folder layout, service, permissions, `--check`, `IT-REQUEST.txt`,
upgrades (all or nothing, refused while docrag runs) and failure reports, and IT never needs to install Python.

```bash
tar -xzf docrag-<ver>-linux-x86_64-glibc-no-python.tar.gz && cd docrag-<ver>-linux-x86_64-glibc-no-python
./install.sh --check --no-python /data/docrag
./install.sh --no-python /data/docrag
```

The glibc and Windows `-no-python` bundles carry docmill (built from the docmill commit pinned in the release
workflow, `DOCMILL_COMMIT`, with Docling's pipeline and docling-parse), its `docling-parse-resources/`, its
notices (`DOCMILL_NOTICES.txt`) and `docling-models.sums`. docmill needs Docling's layout and table models
(heron and TableFormer as ONNX, about 410 MB, Apache-2.0 and CDLA-Permissive-2.0): they are not in the bundle
but published beside it, as `docrag-<ver>-docling-models.tar.gz` (in `SHA256SUMS`), exported in release CI from
the original Hugging Face weights. `install.sh --no-python` downloads that archive once with curl, checks every
file against `docling-models.sums`, and installs it as `bin/docling-models/`; an upgrade reuses models that still
match and downloads only when the pins change. Without internet access on the server, download the archive
elsewhere and point the installer at the copy:

```bash
DOCRAG_DOCLING_MODELS_URL=file:///srv/media/docrag-<ver>-docling-models.tar.gz ./install.sh --no-python /data/docrag
```

`--check` says when it would download. The static `linux-x86_64` bundle carries no docmill, as before: pass
your own with `--docmill PATH`.

- **What it writes.** `docrag.toml` gets `writer = "rust"`, `exporter = "rust"`, `indexer = "rust"`,
  `converter = "docmill"` and `docmill_binary`, and no `ingest_command`. The first run creates the empty store
  with `docrag init`, so the service starts before the first document. Later runs never create a
  store; if `store/md` is empty (an unmounted disk, or a first run that stopped early) they print the command.
- **Converting.** The Rust writer converts with docmill only. A bundle that carries `docmill` beside `docrag`
  (glibc and Windows) installs it as `bin/docmill` with its models; otherwise pass your executable with
  `--docmill`.
  If docmill moves, re-run with `--docmill` and the new path and set `docmill_binary` to match, as above.
  On glibc, `libpdfium.so` from the bundle is installed beside `docrag`, so PDFs whose figures carry text are
  added as by the Python writer; the static bundle refuses a PDF that keeps a figure.
- **Adding documents.** `(. /data/docrag/env.sh && docrag add handbook.pdf --vendor acme --tool widget
  --version 4)`: the same arguments, results and exit codes as `docrag-ingest add`. With `--allow-upload`,
  uploads to the server publish the same way.
- **Search** (glibc bundle): set `search = true`; each add then indexes its version folder in process, and
  `bin/docrag index` (from `/data/docrag`, after `. env.sh`) indexes documents already
  there. The first index build downloads the small search model from huggingface.co into `cache/`.
- **Limits.** The Rust writer is experimental in 0.5.0 and refuses, with a plain message, what it cannot do yet
  (see [Experimental Rust exporter](#experimental-rust-exporter)). The mode is fixed per folder: a re-run
  refuses to switch between `--no-python` and a Python writer; install into a new folder instead. A store written
  by either writer can be read and written by the other.

### Rocky Linux 9 (and RHEL or Alma Linux 9)

Rocky Linux 9's default `python3` is 3.9, which is too old. Install Python 3.12 from AppStream and use the glibc bundle:

```bash
sudo dnf install -y python3.12
tar -xzf docrag-0.5.0-linux-x86_64-glibc.tar.gz && cd docrag-0.5.0-linux-x86_64-glibc
sudo mkdir -p /opt/docrag && sudo install -m 0755 docrag libonnxruntime.so.1 libpdfium.so /opt/docrag/
sudo ln -sf /opt/docrag/docrag /usr/local/bin/docrag
sudo python3.12 -m venv /opt/venv
sudo /opt/venv/bin/python -m pip install -c constraints.txt --extra-index-url https://download.pytorch.org/whl/cpu torch torchvision
sudo /opt/venv/bin/python -m pip install -c constraints.txt "$(ls python/*.whl)[search]"
```

The venv and the wheel are now installed. Follow the service setup in [Server](#server) with `python3.12`,
skipping its `sudo install -m 0755 docrag` line, its `venv` line and its two `pip install` lines. Do run the
`useradd` and both `install -d` commands from its "Run it as a service" item, and its `docrag-ingest init`,
which creates the store as the service account's. The unit there binds `127.0.0.1`, so put a
proxy in front of it. With SELinux enforcing, let the proxy connect to it with
`sudo setsebool -P httpd_can_network_connect 1`. To reach `docrag serve` from other machines directly instead, bind
`--host 0.0.0.0` and open the port with `sudo firewall-cmd --permanent --add-port=8321/tcp && sudo firewall-cmd --reload`.

### Linux GPU installation

Linux installs from the wheel or source require CPU builds of torch and torchvision, including on aarch64 where matching wheels may be unavailable. To use a GPU,
start from the 0.5.0 source in a separate virtual environment. In a local copy of
`pyproject.toml`, remove the two Linux `+cpu` dependency lines and the PyTorch
`[tool.uv.sources]` and `[[tool.uv.index]]` sections. Set `TORCH_INDEX` to the
PyTorch wheel index for your GPU and driver, then install a matching pair.
Use pip for this environment because the release lock and constraints pin CPU wheels.

```bash
python -m pip install --index-url "$TORCH_INDEX" torch torchvision
python -m pip install .
python -m pip check
python -c 'import torch; assert torch.cuda.is_available()'
```

Verify a representative conversion on your hardware. This custom build is outside
the tested CPU wheel matrix.

## Standalone (one machine, or a shared folder)
1. Choose the store folder, local or on a network share, for example `/srv/docrag/` holding `md/`, `raw/` and `archive/`.
2. Install `docrag` on every reader's machine.
3. Follow the writer installation steps above on machines that add documents.
4. Set `md_dir`, `raw_dir` and `archive_dir` under `[paths]` in `docrag.toml`, plus `allow_upload = true` on the machines that add documents.
5. Access control is the share's permissions. Readers need read access only. Writers need write access to `md/`, `raw/`
   and `archive/`.

## Server

### Minimal

**Verify the storage mount before starting `serve`**, including outside systemd.
The server requires an `md/.docrag-owner` marker or a valid version manifest in a legacy store.
A server started on an unmarked store accepts reads only, even with `allow_upload = true`.
For the one-time ownership migration, stop writers on all hosts and verify the three exclusive
roots as described in [directory ownership](STORE_FORMAT.md#directory-ownership).
From the server configuration directory, run `docrag-ingest add` locally once with an unchanged
original and its original category, vendor, tool, version and relative name (`--name`).
The writer checks the manifested originals and marks all three roots. Restart the server to enable uploads.
It refuses an empty mountpoint even with uploads enabled. If the store disappears
while serving, requests return HTTP 503 until the mount is restored. For a new
store, mount the intended volume, save the configuration below and run
`docrag-ingest init` as the writer from the configuration directory; the server then starts on the empty store. `init` creates `md_dir`, `raw_dir` and `archive_dir` but never their parent folders, and refuses a folder that already holds other files. For an existing store, restore the mount or fix the path.

```toml
# docrag.toml on the server
allow_upload = true          # accept /v1/ingest; leave false for a read-only server
search = false               # true once you have built an index: docrag-ingest index
# Streaming uploads get 60 seconds plus one second per MiB (1 MiB/s).
max_upload_mb = 1024         # default; requests over this get HTTP 413
max_archive_files = 1000000  # entries per archive or packed folder
max_unpacked_gb = 64         # expanded file data, in GiB
max_conversions = 4          # default; more uploads wait in a first-come queue
conversion_timeout_secs = 3600  # positive integer, per upload
[paths]
md_dir = "/srv/docrag/md"
raw_dir = "/srv/docrag/raw"
archive_dir = "/srv/docrag/archive"
```
```bash
docrag serve --host 0.0.0.0 --port 8321
```
- **Python:** `docrag-ingest` must be on the server's `PATH`, or set `ingest_command = ["/opt/venv/bin/docrag-ingest"]`.
  If it is missing, uploads get 503.

### Hardening

- **Temporary disk space.** Set `TMPDIR` for the server and writer to a private, writable
  directory on a large disk, for example `export TMPDIR=/srv/docrag/tmp` on Linux.
  On Windows set `TEMP` and `TMP` to the same directory. Avoid a small tmpfs or root disk.
  Four concurrent 1 GiB uploads expanding to 64 GiB each need up to 260 GiB for staging
  and unpacking alone. Before extracting an archive, the local or server writer checks
  that the staging filesystem has room for all declared data plus 10% (minimum extra
  64 MiB). TAR requires a first pass through the stream. This check reserves no space.
  Budget separately for concurrent jobs, filesystem overhead, snapshots and conversion output.
- **Memory:** budget about 4 GB of RAM per conversion slot. With the default `max_conversions = 4`, that's about 16 GB.
  Allow additional space for private snapshots and expanded archives. Test with representative
  inputs and reduce `max_conversions` or `max_upload_mb` if conversions exhaust memory.
  The server stops the writer after one hour per upload by default and releases its slot.
  Set the global `conversion_timeout_secs` to a positive number of seconds and restart the server.
  The deadline runs from writer startup through unpacking, conversion and indexing of the whole
  upload, including packed folders. HTTP 409 and writer failures (HTTP 500) include completed
  rows in `results`. At the deadline the writer is asked to stop and publishes the documents it has
  finished. If it is still inside a long conversion step 2 seconds later (30 seconds while it publishes),
  it is killed: the store stays consistent, but that batch's converted, unpublished documents are lost
  and the reply lists only what was published. Check `docrag stat` for work in progress at interruption. Retry smaller
  batches and run `docrag-ingest index` if indexing was interrupted. For custom roots
  use `docrag-ingest index --md /path/to/md --raw /path/to/raw --archive /path/to/archive`.
  On timeout the server requests termination. It waits up to two seconds while
  a conversion stage is registered and up to 30 seconds otherwise before forcing exit.
  The writer uses that grace period to finish any journaled publication. The server removes the job's private temporary directory and registered
  conversion stage. A stage needed for journal recovery stays in the store.
  A hard kill can leave unregistered stages. The next `add` replays pending work under the writer lock and removes abandoned
  `.ingest-stage.*` folders while preserving live conversions and prepared batches.
  After a hard kill, temporary `.stage-*` copies of originals under `raw/` can consume disk space
  proportional to the size of the interrupted batch. A later add leaves these copies in place.
  To remove leftover temporary files too, stop all writers on every host and run
  `docrag-ingest clean-stages` with the same roots.
  If a read-only server keeps reporting “needs recovery”, rerun the interrupted
  add on a writer host or stop all writers and run `docrag-ingest clean-stages`
  there with the same roots. Never remove the journal by hand.
  `clean-stages` exits 1 while a publication stays journalled, and until then reads and adds
  across the whole store are refused (fail closed). It names each document and the problem:
  a path too long or invalid for the filesystem (fix or shorten the folder), a manifest that
  can't be written (fix its permissions or space), or a staged file that is gone. Fix that,
  then run `clean-stages` again. If a stage is lost after its plan may have published something, no
  replay can finish it: stop the server and writers, restore the whole store (`md/`, `raw/` and
  `archive/`, with their markers) from its latest backup (see Backups and upgrades), and add any
  documents added since that backup again.
  The FIFO holds 16 pending uploads. Excess requests receive HTTP 503. Set `max_conversions` between 1 and 256.
- **Security:** there is no login and no TLS. Put the server behind a reverse proxy (TLS plus auth) or restrict it to a
  private network. Anyone who can reach it can read everything, and with `allow_upload`, add documents.
- **Stalled clients.** For production, require a reverse proxy with request header and body
  read timeouts and full request buffering before forwarding. Restrict direct access to the
  proxy. The server allows 60 seconds for headers on each keep-alive request.
  Once a worker begins reading, five seconds without body data triggers HTTP 408.
  Eight slow clients can occupy all eight read slots for up to 15 seconds.
  Read requests have a 15-second JSON body deadline including queue time.
  Upload body deadlines start when a conversion slot becomes available, allowing
  15 seconds for JSON. Streaming gets 60 seconds plus one second per MiB of
  Content-Length, rounded up (1,084 seconds at the default limit). Chunked uploads
  without a length use `max_upload_mb` for this calculation. Conversion has its own deadline.
  The server accepts up to 512 concurrent connections. It logs accept errors and
  retries after 250 ms. Size `LimitNOFILE=` for sockets, files and conversion workers.
  Allow disk space for buffering and set the proxy response timeout
  above the combined queue and conversion time.
- **Run it as a service** with a dedicated `docrag` account and group. On Linux create them with
  `sudo useradd --system --user-group --home-dir /srv/docrag --no-create-home --shell /usr/sbin/nologin docrag`.
  Create the working directory
  with `sudo install -d -o docrag -g docrag /srv/docrag` and a private upload directory with
  `sudo install -d -m 0700 -o docrag -g docrag /srv/docrag/tmp`. Put the configuration at
  `/srv/docrag/docrag.toml`. Give the service account access to its store and use the absolute
  path `ingest_command = ["/opt/venv/bin/docrag-ingest"]` above `[paths]`.
  From the extracted Linux bundle, install the service binaries at the paths used below. From the glibc bundle,
  install `docrag`, `libonnxruntime.so.1` and `libpdfium.so` together as in [Rocky Linux 9](#rocky-linux-9-and-rhel-or-alma-linux-9)
  and skip the first command below: copying `docrag` alone over the link leaves it without ONNX Runtime.
  Use Python 3.11 through 3.13 (replace `python3.13` below with your version). For a new store, confirm the mount first. The
  `init` command creates the empty store as the service account and works with a nologin shell; the service then
  starts before the first document. Docling's and the search
  model's files download once into the account's home (`/srv/docrag`, under `.cache`) at the first add, so give
  that disk room for them and check `du -sh /srv/docrag/.cache` afterwards.

  ```bash
  sudo install -m 0755 docrag /usr/local/bin/docrag   # static bundle; for the glibc bundle see Rocky Linux 9
  sudo python3.13 -m venv /opt/venv
  sudo /opt/venv/bin/python -m pip install -c constraints.txt --extra-index-url https://download.pytorch.org/whl/cpu torch torchvision
  sudo /opt/venv/bin/python -m pip install -c constraints.txt python/*.whl   # append [search] to serve search
  sudo -u docrag env TMPDIR=/srv/docrag/tmp /opt/venv/bin/docrag-ingest --config /srv/docrag/docrag.toml init
  # Later, add documents the same way, from a file the service account can read:
  sudo -u docrag env TMPDIR=/srv/docrag/tmp /opt/venv/bin/docrag-ingest --config /srv/docrag/docrag.toml add /srv/docrag/reference.pdf --vendor acme --tool widget --version 2
  ```

  Save this unit as `/etc/systemd/system/docrag.service`
  and set `RequiresMountsFor=` to cover the actual store and any separate originals and archive mounts.
  Run `sudo systemctl daemon-reload` followed by `sudo systemctl enable --now docrag.service`.

  ```ini
  [Unit]
  RequiresMountsFor=/srv/docrag/md /srv/docrag/raw /srv/docrag/archive

  [Service]
  WorkingDirectory=/srv/docrag
  Environment=TMPDIR=/srv/docrag/tmp
  ExecStart=/usr/local/bin/docrag serve --host 127.0.0.1 --port 8321
  Restart=on-failure
  LimitNOFILE=4096
  User=docrag

  [Install]
  WantedBy=multi-user.target
  ```
- **Clients:** `mode = "remote"`, `server_url = "https://docs.example"`, plus `allow_upload = true` for anyone who adds
  documents. For Claude Code users, publish a plugin for the server from
  `templates/server-marketplace` (in the bundle): fill in the server's name, URL, scope and when to use it,
  and each user installs it with `/plugin marketplace add`.

## SharePoint and OneDrive (optional, on the machine holding the store)
- `docrag-ingest onedrive ./synced --vendor acme --tool widget` from cron or a timer ingests files that are
  unchanged for 10 minutes. Keep the Markdown, raw and archive roots outside any folder
  scanned by OneDrive sync or a folder add.
- `docrag-ingest sharepoint URL --tenant-id TENANT --client-id CLIENT --vendor acme --tool widget` uses Microsoft Graph. Folder pulls save a delta checkpoint. When Graph supplies no revision ID, unchanged bytes reuse the current version.

Large OneDrive and SharePoint syncs publish in batches to limit open files, and Graph advances its checkpoint only after all batches and any requested indexing succeed.
Both commands publish with the Python writer even with `writer = "rust"` (see [Experimental Rust exporter](#experimental-rust-exporter), which also covers the Rust writer).

### Set up scheduled Graph pulls

1. In Microsoft Entra ID, open **App registrations → New registration**, name the uploader and
   choose accounts in this organization. Copy **Directory (tenant) ID** to `--tenant-id` and
   **Application (client) ID** to `--client-id`.
2. Under **Authentication → Advanced settings**, enable **Allow public client flows** and save.
   Device flow requires no client secret.
3. Under **API permissions**, add Microsoft Graph delegated `Sites.Selected` and `offline_access`.
   Have an administrator grant consent. A SharePoint administrator must also grant this application
   read access to each target site, for example via Graph `POST /sites/{site-id}/permissions` with
   `{"roles":["read"],"grantedToIdentities":[{"application":{"id":"CLIENT","displayName":"docrag"}}]}`.
   The signing-in account must itself have access to the site.
4. Run the command interactively as the scheduling account and follow the device-code prompt.
   Schedule subsequent runs as that account using the same configuration. Beside
   `md/.sharepoint_delta.json`, the writer keeps a plaintext refresh token in
   `md/.sharepoint_tokens-<tenant-and-client-hash>` (POSIX mode `0600`). On Windows restrict
   the ACL to the scheduling account. Protect backups and exclude token files from copies for readers.
5. To disconnect, stop scheduled pulls and delete that cache file. To revoke access in Entra,
   remove the app's site grant and revoke the signing-in user's sessions. Deleting a local file
   alone cannot invalidate a copied credential. After authorization expires, remove the stale file
   and repeat the interactive step.

Both sync commands ignore Office lock files beginning with `~$`. They continue after a
conversion failure, list failed items in `errors` and exit 1 on errors or conflicts.
Fix those items and rerun. SharePoint retains its previous delta checkpoint for retry.
When delta omits a parent path, the writer looks up the parent by ID. Grant read
access to those folders. Preserve `md/.sharepoint_items.json` with the store.
It reserves document paths by drive and item ID even if a sync stops early.
If Graph assigns a new ID to a replacement, use a distinct path or destination tool.
Check legacy histories before the first sync because old manifests lack Graph IDs.

## Backups and upgrades
- **Separate stores before upgrading.** Stop writers. For sibling Markdown stores set
  `raw_dir = "one/raw"` and `raw_dir = "two/raw"` in their respective `[paths]` sections.
  Set `archive_dir` to `one/archive` and `two/archive` respectively. Copy any previously shared originals and
  archives to each pair and verify the manifests before restarting. Preserve the hidden
  ownership markers on restore. See [directory ownership](STORE_FORMAT.md#directory-ownership).
- **Backups:** back up the whole store: `raw/` and `archive/` hold the originals, and `md/` holds the manifests.
  Most of `md/` can be rebuilt from the originals, but figures imported with Markdown can't: `raw/` keeps only the
  `.md`, so the live figures exist only in `md/` (figures replaced with `--replace` are kept in `archive/`). Keep the
  source image folders too.
- **Search index:** `.docrag-index/` can be rebuilt any time with `docrag-ingest index`.
- **Upgrades:** read the compatibility and recovery instructions in [STORE_FORMAT.md](STORE_FORMAT.md). Upgrade both programs together.

## Logging
`docrag serve` prints one line when it starts listening, plus startup warnings, and nothing per request. Take
request logs from the proxy in front of it. `docrag-ingest` reports each upload's outcome in its JSON result.

## Health check
`GET /v1/health` returns `{"ok": true, "ingest": <bool>, "search": <bool>}`. `ingest` is true when the server
accepts uploads: `allow_upload = true` and an `ingest_command` that is an executable file. It doesn't run the
writer, so a writer whose own environment is broken still shows true; try one `docrag-ingest add` after setup. It is false on a new server, where uploads are off
by default; local `docrag-ingest add` works either way.

The `search` field reports index readiness. It can be false even with `search = true`
if the index is missing, stale or incompatible with the server build.

## Configure categories and read scope

Place global settings above the first table. The write allowlist defaults to
`["docs", "src", "internal", "feedback"]`. Replace it with the full list you want.
Choose portable single directory names as defined in [the store contract](STORE_FORMAT.md).
The exact names `feedback` and `internal` retain priority 3.0 and 2.0 respectively.
All others have priority 1.0. Removing a name stops new writes and leaves existing documents readable.

```toml
categories = ["docs", "src", "internal", "feedback", "firmware"]
warn_unscoped_docs = 50000

[[sources]]
name = "team"
md_dir = "store/md"
paths = ["/docs/acme/widget", "/firmware"]

[[sources]]
name = "notes"
type = "remote"
url = "http://docs-server:8321"
supplemental = true
paths = ["/feedback", "/internal"]
```

For a single store put `paths = ["/firmware", "/specs/ti"]` under `[paths]`.
Keep `categories` above all tables for ingest validation only. A source with a URL
requires `type = "remote"`. Remove local directory settings from remote sources.
Every local `[[sources]]` entry needs its own non-empty `md_dir`, even for reads.
Choose one of `[paths]` with `md_dir`, remote mode or `server_url`, and `[[sources]]`.
Both programs reject combinations unless you set `writer = true` beside `md_dir` in
`[paths]`. This selects that local store for both writers and `serve`. Reads use
`[[sources]]` first, then `server_url`, then `[paths]`. To read a server alongside
local notes, list it as a remote source. Explicit `--md` overrides a valid configuration.

With several sources, `serve` and `ingest` require an explicit destination.
For local writes, including uploads, index builds and cleanup, supply all three non-empty
paths in the selected local table or with `--md`, `--raw` and `--archive`. Each flag overrides
its corresponding key. A single local source can supply the paths. Neither program
chooses a write destination without configuration or flags. With no configuration,
`docrag-ingest` accepts all three flags together. Rust ingest also requires
`allow_upload = true` in a configuration file.
With `md_dir = "."`, set `raw_dir = "../raw"` and `archive_dir = "../archive"` to put
both directories one level above the configuration folder, outside the Markdown tree.
To upload to the remote `notes` source, enable uploads on that server and save
a separate client config named `notes-upload.toml` beside the federated config.

```toml
mode = "remote"
server_url = "http://docs-server:8321"
allow_upload = true
```

Run `docrag --config notes-upload.toml ingest notes.pdf --vendor acme --tool widget --version 3`.
Use the federated config for subsequent reads.

CLI and MCP apply path defaults per source for grep, find, search, ls and sources. Missing defaults produce warnings and
are dropped. If all are missing, the whole source is used. A discovery path must match
within the defaults of at least one selected source. Run
`docrag sources --with-supplemental --unscoped` to inspect available paths.
Select the notes with `docrag sources notes::/` or both stores with
`docrag grep thermal team::/docs,notes::/internal`. An unqualified path applies
to all selected sources. Use `--unscoped` to clear defaults and `--with-supplemental`
to include all supplemental stores. Exact paths on read, stat and image bypass
path defaults within selected sources, so citations remain usable after an unscoped search.
MCP uses `paths`, `with_supplemental` and `unscoped`.

Grep, find and search count documents in the selected sources before result deduplication.
Without explicit directory filters, counts above `warn_unscoped_docs` trigger a note.
Set 0 to disable it. The CLI writes scope and notes to stderr. MCP appends them to the text.
HTTP includes `scope`, per-category `counts` and an optional `note`. Remote clients aggregate
counts and apply their own threshold. For historical results use repeated `version`
parameters or `all_versions=true` on `GET /v1/find`, `/v1/ls` and `/v1/sources`. By default
these commands, grep and search select the latest version of each document. Use the same
directory filters on `GET /v1/health` to check readiness for the selected indexes.

## Sizing for 100,000 documents

Generate a fresh store from the checkout with the installed Python writer. The destination
must be new. To reproduce this layout, run
`uv run --frozen --offline python scripts/gen_scale_store.py /tmp/scale15 10000 --categories 10`.
In the generated folder set `DOCRAG_EMBED_MODEL=hash` for the reader. The same synthetic text
is imported once per category under `v/t/v1`. Each of the ten manifests has 10,000 documents.
The hash embedder produced 1.3 million chunks with 256 dimensions. The serial adds took
283.53 s in total and the index build took 66.22 s on Linux tmpfs, excluding input generation.

The table uses that one store and the offline release build. Each read used a fresh CLI
process, one warm-up and three timed launches. Times include startup and the GNU time
wrapper. RSS is the largest peak reported by `/usr/bin/time -f %M` in those three runs,
converted to MiB. The narrow run appends `/cat00`. The token and filename occur once per
category. Read and stat address `cat00/v/t/v1/doc000000.md.zst` directly.

| Operation | All 100k, median | Peak RSS | One 10k category, median | Peak RSS |
|---|---:|---:|---:|---:|
| Read lines 1–5 | 10.4 ms | 18.4 MiB | — | — |
| Stat | 11.3 ms | 18.4 MiB | — | — |
| Sources | 962.2 ms | 203.9 MiB | 93.1 ms | 34.2 MiB |
| Grep `TOK0000000` | 1,427.4 ms | 315.3 MiB | 164.1 ms | 61.3 MiB |
| Find `doc000000.md` | 927.6 ms | 203.8 MiB | 90.1 ms | 34.6 MiB |
| Search `thermal voltage`, ten hits | 899.7 ms | 501.5 MiB | 123.3 ms | 160.4 MiB |

This was a shared host with variable load. Treat these as sizing examples. Measure
your own storage and embeddings before choosing hardware.

Budget disk space for originals, stages and manifests as well as the final index.
Allow four bytes per dimension per chunk for vectors (1.33 GB here), plus the chunk table.
A rebuild needs temporary output and room for atomic replacement. Check free inodes as well
as bytes. A single batch can create several files and directories per document.
The writer embeds up to 256 chunks at once. It still keeps document metadata in memory.
The server and MCP cache up to 128 manifests with a combined TSV budget of 64 MiB.
Decoded rows, lookup tables and concurrent requests use additional memory. Up to 32
vector files remain mapped. Keep all published files immutable and use atomic replacement.

Set positive integer `max_archive_files` and `max_unpacked_gb` above `[paths]` on both hosts.
The client checks ordinary files before packing a folder. The writer checks every archive,
including packed folders, and counts directory entries and unsupported members. The defaults
are 1,000,000 entries and 64 GiB per archive. A single member must also fit the expanded
size budget. The writer rejects ZIP members expanding over 1,000 times their compressed size
and TAR payloads above both 1 MiB and 1,000 times the archive size. `max_upload_mb` separately
limits bytes sent over HTTP. A remote client sends a folder that would compress past 100:1 (a
repetitive log, say) uncompressed, so such a folder counts at its full size against `max_upload_mb`. On filesystems reporting inode capacity, the writer
checks staging, Markdown and original storage before extraction. It combines estimates
on shared devices and leaves 10% extra space for inodes, with a minimum of 64 spare.

The HTTP server serves one store and accepts the effective paths computed by the client.
Pass a comma-separated `paths` query parameter to `GET /v1/ls`, `/v1/sources`,
`/v1/find` and `/v1/health`, or a `paths` string in the JSON body of `POST /v1/grep`
and `/v1/search`. For example, `/v1/find?q=pin&paths=/docs,/*/ti` searches two
trees. A literal segment selects one entry directly. A whole `*` lists one level.
Leading and trailing slashes are optional. Use `/` or `.` for the root. Federated
clients use `GET /v1/folders` to check paths and combine suggestions across stores.
Upgrade clients and servers together.
For `/v1/image`, supply the exact PNG path from grep or read.

## Search cost

A new process verifies text digests in the selected paths, including superseded versions.
A document query still checks the containing index and its signature.
Long-running MCP and server processes cache up to 100,000 digests by canonical path, size
and modification time, plus device and inode on Unix. They still check metadata and index hashes and
verify the returned passages against their text on each query. Preserve accurate file
timestamps and restart readers after restoring a backup with preserved timestamps.
Use a server near the store if metadata or vector reads across a share are expensive.
On Linux the reader maps each index's `vectors.f32`; on Windows it reads the file into memory (so that
`docrag-ingest index` can replace it while a server runs), so a Windows server needs RAM for the vectors of
every index it searches: about 1.5 KiB per passage (384 float32 values).

Measure fresh CLI launches and repeated server queries separately on the target storage
with the production model and representative documents. Include the cost of hashing every
document in scope, PDF conversion, network latency and the intended concurrency.

## Operating 0.4

Download `SHA256SUMS` and the bundle into the same folder. Verify before unpacking.
On Linux run `sha256sum --check --ignore-missing SHA256SUMS` and check for `OK` beside your bundle.
On Windows run the following in PowerShell with the downloaded filename.

```powershell
$file = 'docrag-0.5.0-windows-x86_64.zip'
$hash = (Get-FileHash -Algorithm SHA256 $file -ErrorAction Stop).Hash
if ((Get-Content SHA256SUMS -ErrorAction Stop) -notcontains "$hash  $file") { throw 'Checksum mismatch' }
```

- Both programs prefer `--config` over `DOCRAG_CONFIG` over
  `./docrag.toml`. Relative `md_dir`, `raw_dir` and `archive_dir` paths in `[paths]` and `[[sources]]` resolve from the
  config file's folder. Command-line paths still use the working directory. Move global keys above `[paths]` before upgrading.
  Both programs accept deprecated global keys under `[paths]` with a warning and reject duplicates.
  Specify unique names without commas, colons or whitespace for federated sources and URLs for remote sources.
- The CLI streams `POST /v1/ingest` bytes to private temporary storage with percent-encoded JSON metadata
  in `X-Docrag-Metadata` (filename, vendor, tool, version and optional category, is_latest, replace).
  The server enforces the file limit while reading. JSON uploads with `content_b64` are limited to 2 MiB
  including encoding and metadata, and subject to the file limit. Other JSON requests have a 1 MiB cap.
  Upgrade client and server together. Allow enough proxy time for queuing and conversion.
- Search needs compatible, complete indexes for every manifest folder. Run `docrag-ingest index` to repair them.
  For disconnected systems, prepare model caches on a connected staging machine using the same versions.
  Convert a representative PDF, index it, and run a search, then copy the Docling/Hugging Face cache
  and `FASTEMBED_CACHE_PATH` (default `~/.cache/fastembed`) to the corresponding service account.
  On Linux x86-64, `uv sync --locked` selects the same CPU packages as the bundle.
  Batch adds refresh each version folder once. Check JSON results for a `warning` after
  storage and run `docrag-ingest index` if the refresh failed.
- OneDrive compares the latest document by source and relative path. If a generated timestamp is reused, the writer adds a sequence number to keep the versions distinct. SharePoint checkpoints are scoped
  to the source and destination. Resolve conflicts before rerunning a sync.
- On a partial failure, `docrag-ingest add` prints JSON results for completed files and exits
  nonzero. Check stderr for the failure. For crash cleanup, stop writers on every host,
  then run `docrag-ingest clean-stages` with the original store config. It replays pending
  publication before removing abandoned stages and empty raw and Markdown version directories.

### Check for duplicate latest versions

Run `docrag find .` against each store before upgrading and review warnings for
`conflicting latest versions`. The warnings list each affected path, including names that differ
only by case across versions. Back up the store and verify the current original with its owner.
For a local case-only rename, ingest the verified original under a fresh version label to supersede
both older claims. For a Graph reservation, publish the next revision through SharePoint sync.
Run the check again before relying on default searches.

## Original files and GitHub imports

Set global keys above any tables. Originals are disabled by default. For example,

```toml
allow_originals = ["docs/acme/widget", "feedback/acme/widget"]
github_base_url = "https://github.com"
github_token_env = "GITHUB_TOKEN"
```

Only the listed exact triples grant access, across all their versions and
local sources. Use separate server configs for different trust boundaries.
Remote access is decided on the server. Everyone who can reach it can fetch
those files. Protect the endpoint and filesystem accordingly. Markdown,
figures, source citations and content hashes remain readable independently.
Denied raw paths are omitted from stat and repair diagnostics. A denied or
missing original gives the same HTTP 404. The reader checks the manifest and
hash, caps originals at 128 MiB and renders one PNG per call up to 1600 pixels
on the longest side. MCP embedded files are limited to 1 MiB.
For how agents and people read originals, with examples, see
[Reading original files](USER_GUIDE.md#reading-original-files).

Install Git on the writer host for GitHub imports. Omit github_token_env
for public repositories. For private repositories provision a read-only
token through the named environment variable. Git receives the authorization
header through process environment only. Use an HTTPS Enterprise base without
credentials or redirects. Local tests can use a file:/// base containing
OWNER/REPO.git. GitHub imports use max_upload_mb per file, max_archive_files
for the selection and max_unpacked_gb for total selected blob sizes. The file
count is checked before any file is downloaded. Sizes are checked one importable
file at a time, so a refused import has downloaded at most the files before the
one that broke a limit, plus that file. This relies on partial clone
(`--filter=blob:none`), which GitHub and GitHub Enterprise support. A Git server
without it (`uploadpack.allowFilter` off) sends every file at the commit before
any limit applies, although the limits still stop the import. Git's transfer of
trees and commits is not bounded. The Rust ingest
command needs allow_upload. Run it on the writer host for GitHub imports.

## Experimental docmill converter

Docling remains the default. docmill is a separate project. From 0.5.0 the glibc and Windows `-no-python`
bundles carry a docmill built with Docling's own pipeline (layout and table models, docling-parse), which
converts as Docling does; see [Without Python](#without-python-the-rust-writer-experimental). Elsewhere, and for
the Python writer, operators build or obtain the **full** binary from the docmill project.
The docmill converter is experimental and not yet supported for production.

On Windows, unpack the `-no-python` zip, then keep `docmill.exe`, `docling-parse-resources\` and a
`docling-models\` folder beside `docrag.exe`: download `docrag-<ver>-docling-models.tar.gz` from the release,
check it against `SHA256SUMS`, and unpack it with `tar -xzf docrag-<ver>-docling-models.tar.gz -C docling-models`.
Set `docmill_binary = "docmill.exe"` (relative to `docrag.toml`, so keep the config in the same folder).
The bundled docmill uses the Microsoft Visual C++ runtime (the "Visual C++ Redistributable", present on most
machines).
Use a trusted full build with drawing support and embedded DoclingDocument JSON output on the writer host.
The geometry-only build can miss drawings. A writer installed with `install.sh --docmill` has no Docling or
torch; any other writer keeps the normal Python dependencies.
Set these global keys above any tables in `docrag.toml` on that host.

```toml
converter = "docmill"
docmill_binary = "/opt/docmill/bin/docmill"
```

The writer checks `DOCRAG_DOCMILL` first, then `docmill_binary` (relative paths resolve
beside the config), then `docmill` on PATH. Use a trusted executable supporting embedded
DoclingDocument JSON. docrag 0.4.0 to 0.4.2 were tested with docmill 0.3.0 rc2 (schema 1.13.0); docrag 0.5.0 was tested with the
docmill it ships (commit f2f7e06, `docling` feature). Allow temporary space for JSON and
images. The manifest records `docmill/schema-<version>` in `docling_version`.

Local `docrag ingest` and the writer's add and sync commands accept `--converter docling`
or `--converter docmill`. The server controls remote conversions. A missing binary,
failed conversion or PDF with zero pages (including password-protected files that
produce empty output) fails ingestion without automatic fallback.

## Experimental Rust exporter

The writer can hand the converted document to `docrag export-md`, the Rust exporter, instead of writing the
Markdown with docling-core. It writes the same Markdown byte for byte and figures with the same pixels (their PNG
bytes differ), and it is much faster on long PDFs. It is off by default and not yet supported for production.

```toml
exporter = "rust"   # default "python"
```

The writer runs `DOCRAG_BIN` if set, else `docrag` on PATH; `docrag ingest` and `docrag serve` pass their own
path. Figure captions (`--caption-url`) work with either exporter; only the Python one needs the captions
extra. `scripts/export_parity.py` compares
the two exporters on any set of documents.

`indexer = "rust"` (default `"python"`) moves the search index to Rust: `docrag-ingest index` and the refresh
after `add` run `docrag index-build`, which checks, builds, signs and publishes each version folder's index
under the writer's locks. The chunks are identical; vectors from the `bge-small-en-v1.5` model agree only to
within rounding, so each index records its builder and the other builder treats it as stale. Switching
`indexer` rebuilds nothing by itself: an `add` rebuilds only the version folders it touches, so the store keeps
indexes from both builders until you run a full `docrag-ingest index` (or `docrag index-build`), which rebuilds
every index once. Run it right after switching, and plan the time on a large store. Use a build with the ONNX model (not the static `linux-x86_64` bundle) for that
model.

`writer = "rust"` (default `"python"`) makes `docrag ingest` and server uploads publish with `docrag writer-add`,
the Rust port of `docrag-ingest add`: the same arguments, results and exit codes, the same locks and journal, and
the same store byte for byte (`tests/test_writer_publish_rust.py`), archives included. Both writers can take
turns on one store. `docrag ingest --from-github` publishes through it too. `docrag-ingest onedrive` and
`docrag-ingest sharepoint` always use the Python writer, whatever `writer` says. Every `docrag-ingest` command
also exists in docrag, done by the Rust writer whatever `writer` says, with the same arguments, output and exit
codes: `docrag add`, `docrag init`, `docrag clean-stages`, `docrag index` (with the configured `indexer`),
`docrag onedrive` and `docrag sharepoint` (hidden while experimental). So `ingest_command = ["docrag"]` runs a
store with no Python. Like Python, an add of several files, and a OneDrive or SharePoint sync run, publishes them
in groups of up to 500 with one journal each. It converts with docmill: Docling is a Python library, so `converter = "docling"` (the default) and
`--converter docling` convert with docmill too, and the writer says so once on stderr; the manifest's
`docling_version` names docmill's schema. `--ocr` is then accepted (docmill reads pages without a text layer
itself). It refuses, with a plain message, what it cannot do yet: Markdown that links images. It reads the words a
PDF prints inside each figure with the pdfium library beside `docrag` (see [Getting it](#getting-it)); without it,
and always in the static bundle, a PDF that keeps a figure (96 px or more) is refused. With `search = true` it
refreshes each touched version folder's index after the add:
in process with `indexer = "rust"` (set it beside `writer = "rust"` for a store with no Python), otherwise by
running `docrag-ingest index`. A failed refresh is a warning on the result; the documents stay stored. SIGTERM
or Ctrl+C stops an add as with Python: the running docmill is killed, a publication already begun finishes, and
the add exits 1 with "Add interrupted. Published N of M files."; rerun the same command to add the rest. The
syncs and `--from-github` stop the same way at their next file.

Both exporters write docmill's documents as Docling's: words docmill's OCR reads inside a figure are no
longer listed under it (stores written before 0.5.0 may hold `> [text in figure, read by OCR: …]` lines).
Measured against Docling on the 0.5.0 corpus, the bundled docmill matches on every HTML, PPTX and XLSX file,
99.94% of DOCX files and 299 of 301 PDFs. `--ocr` is for Docling, which stays the tested path for scans.
