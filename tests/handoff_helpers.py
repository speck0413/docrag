"""A fake docmill for the hand-over tests, and `put`/`index` to set up stores with `docrag add` and `docrag index`.

`docrag ingest` and server uploads run this program's own `docrag add`, and that add runs docmill, so a fake
docmill is where a test makes a conversion slow, hang, fail or stop its writer.

What the fake does depends on the first line of the input file:
  `hang`         records that it started, then waits until its writer is gone
  `freeze`       stops its writer (SIGSTOP, POSIX), so the writer cannot answer a stop request, then waits
  `kill <SIG>`   sends the signal to its writer, then waits until the writer is gone
  `slow`         takes 0.3 s
  `swap`         moves ./store aside and makes a ./store with the same folders but no store markers (another
                 storage mounted there), then converts. Windows cannot move folders a process has open, so there
                 it moves only the store's markers (.docrag-owner) aside, to ./offline
  `bad`          fails
  `noisy`        writes noise to its stdout and stderr, then converts
Anything else converts at once: the first line is the heading, the other lines paragraphs. $FAKE_DOCMILL_TEXT,
when set, is converted in place of the file's text (two stores' conversions of identical bytes can then differ).

Every run appends one JSON line to $FAKE_DOCMILL_LOG: its parent's process ID (`ppid`; on Windows a launcher or
cmd.exe, which runs the fake through a .cmd), the process ID of the docrag that ran it (`docrag`), start and end times, the input path,
the environment it got (TMPDIR, DOCRAG_WRITER_TMP, ORT_DISABLE_TELEMETRY) and the registered stage, if any."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

FAKE = r'''
import json
import os
import sys
import time
from pathlib import Path

src, out = Path(sys.argv[2]), Path(sys.argv[-1])
data = src.read_bytes()
first = data.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
writer = os.getppid()


def docrag_ancestor():
    """On Windows, the nearest docrag.exe above this process: the fake runs inside a .cmd (cmd.exe), and a virtual
    environment's python.exe is a launcher that starts the real interpreter as its child."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260)]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    entry = Entry()
    entry.dwSize = ctypes.sizeof(Entry)
    processes = {}
    try:
        ok = kernel32.Process32First(snapshot, ctypes.byref(entry))
        while ok:
            processes[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile.decode(errors="replace"))
            ok = kernel32.Process32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    pid = os.getppid()
    for _ in range(8):
        parent, exe = processes.get(pid, (None, ""))
        if exe.lower() == "docrag.exe" or parent is None:
            return pid if exe.lower() == "docrag.exe" else None
        pid = parent
    return None


# The docrag process that ran this docmill.
docrag = docrag_ancestor() if os.name == "nt" else writer
job = os.environ.get("DOCRAG_WRITER_TMP")
stage = Path(job, "stage") if job else None
entry = {"ppid": writer, "docrag": docrag, "start": time.time(), "src": str(src), "first": first,
         "TMPDIR": os.environ.get("TMPDIR"), "DOCRAG_WRITER_TMP": job,
         "ORT_DISABLE_TELEMETRY": os.environ.get("ORT_DISABLE_TELEMETRY", "unset"),
         "stage": stage.read_text() if stage and stage.is_file() else None}


def log(**more):
    with open(os.environ["FAKE_DOCMILL_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({**entry, **more, "end": time.time()}) + "\n")


def writer_alive():
    if os.name == "nt":  # os.kill(pid, 0) would send Ctrl-C there (signal 0 is CTRL_C_EVENT): ask for the exit code
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, docrag)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(writer, 0)
    except OSError:
        return False
    return os.getppid() == writer


def wait_for_writer():
    deadline = time.time() + 120
    while time.time() < deadline and writer_alive():
        time.sleep(0.05)


if first in ("hang", "freeze") or first.startswith("kill "):
    log(waiting=True)
    if first == "freeze":
        import signal
        os.kill(writer, signal.SIGSTOP)
    elif first.startswith("kill "):
        import signal
        os.kill(docrag, getattr(signal, first.split()[1]))  # on Windows, SIGTERM is TerminateProcess
    wait_for_writer()
    sys.exit(1)
if first == "slow":
    time.sleep(0.3)
if first == "swap" and os.name == "nt":  # Windows cannot move a store its writer has open: take its markers away
    for root in ("md", "raw", "archive"):
        os.makedirs(Path("offline", root))
        os.rename(Path("store", root, ".docrag-owner"), Path("offline", root, ".docrag-owner"))
elif first == "swap":  # another storage is mounted where the writer's store was, with the same folders
    os.rename("store", "offline")
    for folder in ("md/" + entry["stage"], "raw", "archive"):
        os.makedirs(Path("store", folder))
if first == "bad":
    log()
    sys.exit("broken document")
if first == "noisy":
    print("printed noise", flush=True)
    os.write(1, b"native noise\n")
    print("table warning", file=sys.stderr, flush=True)

from docling_core.types.doc import BoundingBox, DocItemLabel, DoclingDocument, ProvenanceItem, Size

text = os.environ.get("FAKE_DOCMILL_TEXT") or data.decode("utf-8", "replace")
lines = [line.strip() for line in text.splitlines() if line.strip()]
doc = DoclingDocument(name=src.stem)
paged = src.suffix.lower() == ".pdf"  # a PDF has pages, and its text a place on them
if paged:
    doc.add_page(page_no=1, size=Size(width=100, height=100))
prov = lambda: ProvenanceItem(page_no=1, charspan=(0, 1), bbox=BoundingBox(l=0, t=10, r=50, b=0)) if paged else None
doc.add_heading(text=lines[0] if lines else "Untitled", prov=prov())
for line in lines[1:]:
    doc.add_text(label=DocItemLabel.PARAGRAPH, text=line, prov=prov())
(out / (src.stem + ".json")).write_text(json.dumps(doc.export_to_dict()))
log()
'''


def fake_docmill(folder: Path, env: dict[str, str]) -> Path:
    """Install the fake as DOCRAG_DOCMILL in `env` (before a server starts, for uploads); returns its log file."""
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "fake-docmill.py"
    program.write_text(f"#!{sys.executable}\n" + FAKE, encoding="utf-8")
    program.chmod(0o700)
    if os.name == "nt":  # Windows runs no shebang scripts: wrap the fake in a .cmd
        program = folder / "fake-docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{folder / "fake-docmill.py"}" %*')
    log = folder / "docmill.log"
    env["DOCRAG_DOCMILL"] = str(program)
    env["FAKE_DOCMILL_LOG"] = str(log)
    return log


def runs(log: Path) -> list[dict]:
    """The fake's runs so far, oldest first."""
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def put(md: Path, name: str, data: bytes, env: dict[str, str], *, category: str = "docs", vendor: str = "v",
        tool: str = "t", version: str = "1", compress: bool = True, replace: bool = False, raw: Path | None = None,
        archive: Path | None = None) -> dict:
    """`docrag add` one file with `data` into the store at md (raw/ and archive/ beside it unless given) under the
    relative `name`; returns its result row. Other than .md and .txt, the file goes through DOCRAG_DOCMILL."""
    import subprocess
    import tempfile

    from conftest import RUST

    src = Path(tempfile.mkdtemp(prefix="put-", dir=env["TMPDIR"]))
    file = src / name.rsplit("/", 1)[-1]
    file.write_bytes(data)
    roots = ["--md", str(md), "--raw", str(raw or md.parent / "raw"), "--archive", str(archive or md.parent / "archive")]
    flags = [*(["--no-compress"] if not compress else []), *(["--replace"] if replace else [])]
    r = subprocess.run([str(RUST), "add", str(file), f"--name={name}", *roots, f"--category={category}",
                        f"--vendor={vendor}", f"--tool={tool}", f"--version={version}", "--no-index", *flags],
                       cwd=src, env=env, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    row, = json.loads(r.stdout)["results"]
    return row


def index(md: Path, env: dict[str, str]) -> None:
    """`docrag index` of the whole store at md (raw/ and archive/ beside it), whatever the configuration says."""
    import subprocess

    from conftest import RUST

    r = subprocess.run([str(RUST), "index", "--md", str(md), "--raw", str(md.parent / "raw"),
                        "--archive", str(md.parent / "archive")], cwd=env["TMPDIR"], env=env, capture_output=True,
                       text=True, timeout=300, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr


def manifest_paths(md: Path) -> list[str]:
    """The md_path of every row in the store's manifests, sorted."""
    return sorted(line.split("\t", 1)[0] for manifest in md.rglob("manifest.tsv")
                  for line in manifest.read_text(encoding="utf-8").splitlines()[1:])
