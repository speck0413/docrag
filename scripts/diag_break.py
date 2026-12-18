"""TEMPORARY diagnostic (removed before merge): how long docrag add takes to answer Ctrl-Break on Windows while
docmill hangs, and when it withdraws its stage."""
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, "tests")
from handoff_helpers import fake_docmill  # noqa: E402

rust = str(Path("target/release/docrag.exe").resolve())
for attempt in range(3):
    root = Path(tempfile.mkdtemp())
    env = dict(os.environ, DOCRAG_EMBED_MODEL="hash", DOCRAG_REPORT_PROGRESS="1")
    log = fake_docmill(root / "docmill", env)
    src = root / "in"
    (src / "sub").mkdir(parents=True)
    (src / "a.md").write_text("# Alpha\n")
    (src / "sub/b.html").write_text("hang\n")
    roots = ["--md", str(root / "md"), "--raw", str(root / "raw"), "--archive", str(root / "archive")]
    subprocess.run([rust, "init", *roots], env=env, check=True)
    job = root / "job"
    job.mkdir()
    env.update(TMPDIR=str(job), TMP=str(job), TEMP=str(job), DOCRAG_WRITER_TMP=str(job))
    out, err = open(root / "out", "w+b"), open(root / "err", "w+b")
    p = subprocess.Popen([rust, "add", str(src), *roots, "--category", "docs", "--vendor", "v", "--tool", "t",
                          "--version", "1", "--no-index"], env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                         creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    while not log.exists() and p.poll() is None:
        time.sleep(0.02)
    time.sleep(1)
    t = time.time()
    os.kill(p.pid, signal.CTRL_BREAK_EVENT)
    withdrawn = None
    while p.poll() is None and time.time() - t < 40:
        if withdrawn is None and not (job / "stage").exists():
            withdrawn = round(time.time() - t, 2)
        time.sleep(0.02)
    print(f"attempt {attempt}: stage withdrawn after {withdrawn} s, exit {p.poll()} after {round(time.time() - t, 2)} s")
    if p.poll() is None:
        p.kill()
        p.wait()
    err.seek(0)
    print("stderr:", err.read().decode(errors="replace")[:600])
