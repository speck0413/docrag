"""TEMPORARY diagnostic (removed before merge): how docrag add answers Ctrl-Break on Windows while docmill hangs."""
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
time.sleep(6)
print("stage:", (job / "stage").read_text() if (job / "stage").exists() else None, "alive:", p.poll())
t = time.time()
os.kill(p.pid, signal.CTRL_BREAK_EVENT)
try:
    p.wait(timeout=20)
    print("exit", p.returncode, "after", round(time.time() - t, 2))
except subprocess.TimeoutExpired:
    print("no exit in 20 s")
    p.kill()
    p.wait()
out.seek(0)
err.seek(0)
print("stdout:", out.read().decode(errors="replace"))
print("stderr:", err.read().decode(errors="replace"))
print("log:", log.read_text() if log.exists() else None)
