#!/usr/bin/env python3
"""Review council: several independent reviewers judge the project, then one merged verdict.

Members (in parallel, each on its own snapshot of the repo, uncommitted changes included), all Claude Opus:
  code     correctness and safety
  ops      deploy it from the docs alone, both modes
  release  release hygiene and evidence of quality
Then Claude Opus merges the reports into verdict.md (deduplicated findings, one verdict per audience).
Findings are rated by risk: only what is likely or harmful in real use can block; low-likelihood, low-impact
cases (forced faults, injected errors, planted files) are nits at most.

Usage:
  scripts/council.py                                  # production release readiness of the working tree
  scripts/council.py --base v0.3.0                    # ...and review the changes since v0.3.0 in particular
  scripts/council.py --members code --question "Is the new archive code safe?"
  scripts/council.py --base v0.3.0 --context council/<earlier>/verdict.md   # check earlier findings were fixed

Reports go to council/<timestamp>/ (gitignored). Snapshots live in a temp folder and are removed afterwards
(--keep to inspect them). Reviewers may build and test inside their snapshot but never touch the real repo.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

COMMON = """You are the "{name}" member of a review council. The question: {question}
Your working directory is a snapshot of the repository{changes}. You may build, run tests and write scratch files
inside it, but do not commit, push or tag anything, and do not touch files outside it except package caches.
Read AGENTS.md first if it exists: it states scope (what is out of scope by design must not be reported),
architecture and rules. Verify each finding concretely (a reproducer, a failing command or an exact code path)
before reporting it.

Rate each finding by risk, that is how likely it is in real use times how much harm it does:
- blocker: likely in normal use, or severe harm (data loss, corruption, security) on a realistic path;
- should-fix: a realistic path with moderate harm;
- nit: everything else, including cases that need forced faults, injected errors, planted files or other
  contrived conditions to reach. Spend your time on the first two; list nits briefly, without reproducing them.
Say for each finding how it would happen in real use.

Your lens: {lens}

Report in Markdown, under {words} words: findings ranked blocker / should-fix / nit, each with file:line and a
one-line failure scenario; then what you checked and found sound; then your verdict for each audience:
internal pilot and production release, each one of READY / READY WITH FIXES (list them) / NOT READY."""

LENSES = {
    "code": "CODE CORRECTNESS AND SAFETY. Hunt for bugs that would hurt a real deployment: data loss, corruption, "
            "crash recovery, concurrency, resource limits, unsafe input handling (archives, uploads, paths), error "
            "handling, and whether tests actually cover the risky paths. Run the test suite.",
    "ops": "DEPLOYMENT AND OPERATIONS. Can someone who has never seen this project install and run it from the docs "
           "alone? Build it from this snapshot and follow only the docs (README, docs/, example config) in every "
           "documented mode; try the documented commands exactly as written. Note every doc error, missing step, "
           "confusing message and failure, with the exact command and output.",
    "release": "RELEASE HYGIENE AND EVIDENCE OF QUALITY. Versions and license consistent everywhere; release "
               "workflow and what the published bundles contain; tests: run them and judge coverage against what "
               "README/AGENTS.md claim; quality evidence (benchmarks) and whether it supports the release, for "
               "which audience; repo hygiene (secrets, large files, .gitignore).",
}

MERGE = """You chair a review council. Below are the members' reports on: {question}
Merge them into one verdict, in Markdown:
1. A one-paragraph verdict, then one line each for internal pilot and production release:
   READY / READY WITH FIXES / NOT READY.
2. A table of findings, deduplicated across members (note which members raised each), severity
   blocker / should-fix / nit, with file:line and a one-line description. Most severe first. Where members
   disagree, say so and judge it from the evidence they give. Rate by risk (likelihood in real use times
   harm): a case that needs forced faults, injected errors, planted files or other contrived conditions is a
   nit, never a blocker, whatever a member called it. NOT READY needs at least one realistic blocker.
3. "Must do before production": a short ordered list.
4. What the members agree is sound.
Do not invent findings; use only what the reports contain.

{reports}"""


def snapshot(dest: Path) -> None:
    """Worktree at a commit of the current working tree (tracked + untracked, not ignored), without touching HEAD,
    the index or any branch."""
    with tempfile.NamedTemporaryFile() as idx:
        env = {**os.environ, "GIT_INDEX_FILE": idx.name}
        git = lambda *a: subprocess.run(["git", *a], cwd=REPO, env=env, check=True, capture_output=True,
                                        text=True).stdout.strip()
        git("read-tree", "HEAD")
        git("add", "-A")
        tree = git("write-tree")
        commit = git("commit-tree", tree, "-p", "HEAD", "-m", "council snapshot")
    subprocess.run(["git", "worktree", "add", "--detach", str(dest), commit], cwd=REPO, check=True,
                   capture_output=True)


def run_member(name: str, wt: Path, out: Path, question: str, base: str | None, timeout: int,
               claude_model: str, context: list[str]) -> tuple[str, str]:
    lens = LENSES[name]
    changes = (f"; review the changes since {base} in particular (`git diff {base}`), "
               "as well as the project as a whole") if base else ""
    prompt = COMMON.format(name=name, question=question, changes=changes, lens=lens, words=450)
    if context:
        prompt += ("\n\nEarlier council material is in ./council-context/ (not part of the project): check that "
                   "the findings listed there were really fixed, and say which were not.")
    report = out / f"{name}.md"
    log = out / f"{name}.log"
    cmd = ["claude", "-p", prompt, "--allowedTools", "Read Grep Glob Bash WebFetch",
           "--disallowedTools", "Edit Write NotebookEdit", "--strict-mcp-config", "--model", claude_model]
    try:
        with log.open("w") as lf:
            r = subprocess.run(cmd, cwd=wt, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=lf,
                               text=True, timeout=timeout)
        report.write_text(r.stdout)
        status = "done" if r.returncode == 0 and report.exists() and report.stat().st_size else f"failed ({r.returncode})"
    except subprocess.TimeoutExpired:
        status = f"timed out after {timeout // 60} min"
    print(f"  {name:8s} {status}", flush=True)
    return name, status


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--question", default="Is this project ready for a production release?")
    ap.add_argument("--base", help="git ref whose changes since then get special attention")
    ap.add_argument("--members", default=",".join(LENSES), help=f"comma list from {', '.join(LENSES)}")
    ap.add_argument("--timeout-min", type=int, default=60, help="per member (default 60)")
    ap.add_argument("--claude-model", default="opus", help="model for the members and the chair (default opus)")
    ap.add_argument("--keep", action="store_true", help="keep the snapshots")
    ap.add_argument("--context", action="append", default=[], metavar="FILE",
                    help="extra file every reviewer gets (e.g. an earlier verdict); copied into each snapshot as "
                         "council-context/<name>. Repeatable.")
    a = ap.parse_args()

    members = [m.strip() for m in a.members.split(",") if m.strip()]
    if unknown := [m for m in members if m not in LENSES]:
        sys.exit(f"unknown member(s): {', '.join(unknown)}")
    if not shutil.which("claude"):
        sys.exit("claude is not on PATH")

    out = REPO / "council" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    snaps = Path(tempfile.mkdtemp(prefix="council-"))
    print(f"council: {', '.join(members)}\nreports: {out}", flush=True)
    try:
        for m in members:
            snapshot(snaps / m)
            for i, f in enumerate(a.context, 1):
                dest = snaps / m / "council-context" / f"{i}-{Path(f).parent.name}-{Path(f).name}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
        with concurrent.futures.ThreadPoolExecutor(len(members)) as ex:
            results = list(ex.map(lambda m: run_member(m, snaps / m, out, a.question, a.base,
                                                       a.timeout_min * 60, a.claude_model, a.context), members))
    finally:
        if not a.keep:
            # Members may leave read-only test stores behind, which make `git worktree remove` fail: make the
            # snapshots writable first, remove them, and prune any registration left behind.
            for d, dirs, files in os.walk(snaps):
                for name in dirs + files:
                    path = Path(d) / name
                    if not path.is_symlink():
                        path.chmod(path.stat().st_mode | 0o700)
            for m in members:
                subprocess.run(["git", "worktree", "remove", "--force", str(snaps / m)], cwd=REPO,
                               capture_output=True)
            shutil.rmtree(snaps, ignore_errors=True)
            subprocess.run(["git", "worktree", "prune"], cwd=REPO, capture_output=True)
            if snaps.exists():
                print(f"warning: could not remove {snaps}; delete it to free /tmp", file=sys.stderr)

    reports = "\n\n".join(f"## Report from {m} ({s})\n\n" + ((out / f"{m}.md").read_text()
                          if (out / f"{m}.md").exists() else "(no report)") for m, s in results)
    cmd = ["claude", "-p", MERGE.format(question=a.question, reports=reports), "--tools", "", "--model",
           a.claude_model]
    r = subprocess.run(cmd, cwd=out, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    chair_ok = r.returncode == 0 and bool(r.stdout.strip())
    (out / "verdict.md").write_text(r.stdout if chair_ok else f"(chair failed: {r.stderr[-500:]})")
    print(f"verdict: {out / 'verdict.md'}" if chair_ok else f"chair failed; member reports are in {out}")
    return 0 if chair_ok and all(s == "done" for _, s in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
