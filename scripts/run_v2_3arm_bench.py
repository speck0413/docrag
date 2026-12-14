#!/usr/bin/env python3
"""Benchmark over eval/v2_benchmark_suite.json, one arm per way of reaching the documents.

  control     no tools at all
  originals   Read/Grep/Glob over BENCH_ORIGINALS: the original PDF, Office, HTML and Markdown files, laid out with
              scripts/make_originals_copy.py (no conversion; citations to PDFs are by page)
  native      Read/Grep/Glob over BENCH_MD (no Bash, no web, no docrag); give it an uncompressed store
  docrag_mcp  only the read-only `docrag mcp` server, backed by a local `docrag serve`
  docrag_cli  only the `docrag` command line through Bash (every other command is refused) and Read (to view the
              figure PNGs `docrag image` downloads), against the same `docrag serve`: the agent scripts the reads
              in its own shell instead of calling MCP tools

With ANTHROPIC_API_KEY set, every arm runs `claude --bare` (no CLAUDE.md, memory, hooks or plugins); without
it, runs use the signed-in account and the result says "hermetic": false. Every arm uses `--strict-mcp-config`
(no MCP server except the one the arm names), from an empty folder unless the arm reads files, and
with the same base instructions; the docrag arm adds the docrag skill. `--bare` authenticates only
with ANTHROPIC_API_KEY. Grading is deterministic (scripts/grader.py). The result records "code_tree": the git
tree of the working copy, or BENCH_CODE_TREE when set (e.g. when running a frozen copy outside git).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
from grader import build_json_instruction, grade_structured  # noqa: E402

DOCRAG = Path(os.environ.get("BENCH_DOCRAG") or REPO / "target" / "release" / "docrag")
MD_ROOT = Path(os.environ.get("BENCH_MD") or REPO / "corpus_v4" / "md").resolve()  # the server runs elsewhere
# the Markdown store docrag serves: the same documents as MD_ROOT, compressed (MD_ROOT may be a plain copy)
STORE_MD = Path(os.environ.get("BENCH_STORE_MD") or REPO / "corpus_v4" / "md").resolve()
# another converter's store names its figures differently: give it a suite whose "figures" name that store's PNGs
SUITE = Path(os.environ.get("BENCH_SUITE") or REPO / "eval" / "v2_benchmark_suite.json")
ORIGINALS = Path(os.environ["BENCH_ORIGINALS"]).resolve() if os.environ.get("BENCH_ORIGINALS") else None


def _code_tree() -> str | None:
    """The git tree of the working copy (uncommitted changes included, eval/benchmark_*.json results left out),
    so a run names the code it measured."""
    if os.environ.get("BENCH_CODE_TREE"):
        return os.environ["BENCH_CODE_TREE"]
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git = ["git", "-C", str(REPO)]
        try:
            subprocess.run(git + ["read-tree", "HEAD"], env=env, check=True, capture_output=True)
            subprocess.run(git + ["add", "-A"], env=env, check=True, capture_output=True)
            # leave result files out, so writing one run's results doesn't change the next run's recorded tree
            subprocess.run(git + ["rm", "-q", "--cached", "--ignore-unmatch", "--", "eval/benchmark_*.json"],
                           env=env, check=True, capture_output=True)
            return subprocess.run(git + ["write-tree"], env=env, check=True, capture_output=True,
                                  text=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None
SKILL_TEXT = (REPO / "plugin" / "skills" / "docrag" / "SKILL.md").read_text(encoding="utf-8")
def _free_port() -> int:
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


PORT = _free_port()  # a fixed port let two concurrent runs share (and stop) one server
BASE = ("Answer the question using only what you can verify with the tools you have. "
        "Use NOT_DOCUMENTED for any fact you cannot find. Follow the JSON output schema exactly.")
ARMS = tuple(os.environ.get("BENCH_ARMS", "control,native,docrag_mcp").split(","))
KNOWN_ARMS = ("control", "originals", "native", "docrag_mcp", "docrag_cli")
if set(ARMS) - set(KNOWN_ARMS):
    sys.exit(f"Unknown arm {', '.join(sorted(set(ARMS) - set(KNOWN_ARMS)))}: BENCH_ARMS takes {', '.join(KNOWN_ARMS)}.")
if "native" in ARMS and MD_ROOT.is_relative_to(REPO):
    # the native arm runs in MD_ROOT with Read/Grep/Glob: inside the repo it could find the answer key in eval/
    sys.exit("Run the native arm on a copy of the store outside the repository (BENCH_MD=/elsewhere/md).")
if "originals" in ARMS and (ORIGINALS is None or ORIGINALS.is_relative_to(REPO)):
    sys.exit("The originals arm needs BENCH_ORIGINALS, a folder outside the repository made with "
             "scripts/make_originals_copy.py.")
REPEATS = int(os.environ.get("BENCH_REPEATS") or 1)  # runs per question, arm and model
CONFIGS = [("haiku (medium)", "haiku", "medium"), ("sonnet (low)", "sonnet", "low")]
if os.environ.get("BENCH_MODELS"):
    CONFIGS = [c for c in CONFIGS if c[1] in os.environ["BENCH_MODELS"].split(",")]
# --bare (no CLAUDE.md, memory, hooks, plugins) needs ANTHROPIC_API_KEY. Without one, fall back to the signed-in
# account and only local settings of the empty run folder; results are then marked not fully hermetic.
BARE = bool(os.environ.get("ANTHROPIC_API_KEY"))


def main() -> None:
    if not BARE:
        print("warning: ANTHROPIC_API_KEY not set; running without --bare (not fully hermetic)", flush=True)
    work = Path(tempfile.mkdtemp(prefix="docrag-bench-"))
    empty = work / "empty"
    empty.mkdir()
    no_mcp = work / "no_mcp.json"
    no_mcp.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    cfg = work / "docrag.toml"
    cfg.write_text(f'mode = "remote"\nserver_url = "http://127.0.0.1:{PORT}"\n', encoding="utf-8")
    docrag_mcp = work / "docrag_mcp.json"
    docrag_mcp.write_text(json.dumps({"mcpServers": {"docrag": {
        "command": str(DOCRAG), "args": ["--config", str(cfg), "mcp"]}}}), encoding="utf-8")

    cli = work / "cli"  # the docrag_cli arm runs here: ./docrag.toml points at the server, docrag is on PATH
    (cli / "bin").mkdir(parents=True)
    (cli / "docrag.toml").write_text(cfg.read_text(encoding="utf-8"), encoding="utf-8")
    (cli / "bin" / "docrag").symlink_to(DOCRAG)
    cli_env = {**os.environ, "PATH": f"{cli / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"}

    srv = subprocess.Popen([str(DOCRAG), "serve", "--md", str(STORE_MD), "--host", "127.0.0.1", "--port", str(PORT)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, cwd=empty)
    for _ in range(80):
        if srv.poll() is not None:  # our server exited (e.g. the port was taken): never use someone else's
            sys.exit("docrag serve did not start")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/v1/health", timeout=1)
            break
        except OSError:
            time.sleep(0.25)
    else:
        srv.terminate()
        sys.exit("docrag serve did not start")

    qs = json.loads(SUITE.read_text(encoding="utf-8"))
    if os.environ.get("BENCH_QIDS"):
        qs = [q for q in qs if q["id"] in os.environ["BENCH_QIDS"].split(",")]

    def run_one(label: str, model: str, effort: str, arm: str, q: dict) -> dict:
        cmd = ["claude", *(["--bare"] if BARE else ["--setting-sources", "local"]), "-p", q["question"] + build_json_instruction(q, arm == "originals"), "--model", model,
               "--effort", effort, "--output-format", "json", "--permission-mode", "bypassPermissions",
               "--strict-mcp-config"]
        if arm == "control":
            cwd, cmd = empty, cmd + ["--tools", "", "--mcp-config", str(no_mcp), "--system-prompt", BASE]
        elif arm == "originals":
            cwd, cmd = ORIGINALS, cmd + ["--tools", "Read,Grep,Glob", "--mcp-config", str(no_mcp), "--system-prompt", BASE]
        elif arm == "native":
            cwd, cmd = MD_ROOT, cmd + ["--tools", "Read,Grep,Glob", "--mcp-config", str(no_mcp), "--system-prompt", BASE]
        elif arm == "docrag_cli":  # "dontAsk" refuses every tool call the allow rules don't name
            cmd[cmd.index("bypassPermissions")] = "dontAsk"
            cwd, cmd = cli, cmd + ["--tools", "Bash,Read", "--allowedTools", "Bash(docrag:*)", "Read",
                                   "--mcp-config", str(no_mcp), "--system-prompt",
                                   BASE + "\n\nThe docrag command is on PATH; run `docrag --help` for its commands. Bash runs only plain `docrag ...` "
                                   "commands: no pipes, redirects, `cd` or other programs. View PNGs with Read.\n\n"
                                   + SKILL_TEXT]
        else:  # docrag_mcp
            cwd, cmd = empty, cmd + ["--tools", "", "--mcp-config", str(docrag_mcp),
                                     "--system-prompt", BASE + "\n\n" + SKILL_TEXT]
        t0 = time.perf_counter()
        model_ids: list[str] = []
        try:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600,
                                  env=cli_env if arm == "docrag_cli" else None)
            stdout, stderr = proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:  # one hung call must not lose the whole run
            stdout, stderr, proc = "", "TIMEOUT after 600 s", None
        wall = round(time.perf_counter() - t0, 2)
        try:
            d = json.loads(stdout)
            ans, cost, turns = d.get("result") or "", float(d.get("total_cost_usd") or 0), int(d.get("num_turns") or 0)
            model_ids = sorted(d.get("modelUsage") or {})
            usage = {k: int(v) for k, v in (d.get("usage") or {}).items() if isinstance(v, int)}
            failed = bool(d.get("is_error")) or proc is None or proc.returncode != 0
        except ValueError:
            ans, cost, turns, usage = stdout.strip() or stderr.strip(), 0.0, 0, {}
            failed = True  # no answer from the model at all: an execution failure, not a wrong answer
        return {"model": label, "model_ids": model_ids, "failed": failed, "arm": arm, "qid": q["id"], "bucket": q["bucket"],
                "variant": q["variant"], "turns": turns, "usage": usage, "cost_usd": round(cost, 4), "wall_s": wall, "answer": ans,
                **grade(ans, q, arm)}

    results = []
    out = Path(os.environ.get("BENCH_OUT") or REPO / "eval" / f"results_v2_3arm_{'bare' if BARE else 'oauth'}.json")
    code_tree = _code_tree()  # before any result file exists, so results never change the recorded tree
    partial = out.with_suffix(f".{time.strftime('%Y%m%d-%H%M%S')}.partial.jsonl")  # never overwrite an earlier run
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(run_one, lbl, m, eff, arm, q): rep for rep in range(REPEATS)
                    for lbl, m, eff in CONFIGS for arm in ARMS for q in qs}
            for fut in concurrent.futures.as_completed(futs):
                r = {**fut.result(), "repeat": futs[fut]}
                results.append(r)
                with partial.open("a", encoding="utf-8") as fh:  # survives Ctrl-C or a crash before the end
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                print(f"  [{r['model']:14s} | {r['arm']:10s}] {r['qid']:30s} cited={r['right_and_cited']}/"
                      f"{r['facts_total']} raw={r['total_right']}/{r['facts_total']} forb={len(r['forbidden_hit'])} "
                      f"wall={r['wall_s']:5.1f}s", flush=True)
    finally:
        srv.terminate()
        srv.wait(timeout=5)
        shutil.rmtree(work, ignore_errors=True)  # the per-run config and empty folder

    results.sort(key=lambda r: (r["model"], r["arm"], r["qid"], r["repeat"]))
    # every cited file's SHA-256, so a later regrade can prove it reads the same corpus
    corpus = {arm: {c: d for c in cited_files(results, arm) if (d := file_digest(root, c))}
              for arm, root in arm_roots().items() if root is not None and any(r["arm"] == arm for r in results)}
    out.write_text(json.dumps({"corpus_sha256": corpus, "hermetic": BARE, "code_tree": code_tree, "docrag_sha256": hashlib.sha256(
                                   DOCRAG.read_bytes()).hexdigest(), "repeats": REPEATS, "md_root": MD_ROOT.name,
                               "originals": ORIGINALS.name if ORIGINALS else None,
                               "suite": SUITE.name, "results": results},
                              indent=2), encoding="utf-8")
    partial.unlink(missing_ok=True)
    summarize(results, qs, REPEATS)


def grade(ans: str, q: dict, arm: str) -> dict:
    if arm == "originals":  # PDF figure pages and Office text come from the converted store of the same files
        return grade_structured(ans, q, md_root=ORIGINALS, md_store=STORE_MD)
    if arm in ("docrag_mcp", "docrag_cli"):  # docrag cites the store it serves (".md.zst"), which a plain copy doesn't have
        return grade_structured(ans, q, md_root=STORE_MD)
    return grade_structured(ans, q, md_root=MD_ROOT)


def summarize(results: list[dict], qs: list[dict], repeats: int) -> None:
    """Print the table; exit 1 when any run failed to execute, so such a run is never published by mistake."""
    failures = [r for r in results if r["failed"]]
    if failures:
        print(f"\nWARNING: {len(failures)} run(s) failed to execute (timeout, error or no JSON). They are marked "
              '"failed": true and left out of the table below; rerun them (BENCH_QIDS=...) before publishing.', file=sys.stderr)
    buckets = sorted({q["bucket"] for q in qs})
    print(f"\n{repeats} run(s) per question; counts are totals over the runs that executed")
    print("Score = facts answered right AND cited, as a % of all facts asked (count in brackets). A fact whose right")
    print('answer is "not documented" needs no citation. Cost is per question.')
    print("\n| Model | Arm | Score | Right uncited | Trap hits | " + " | ".join(buckets) + " | Failed runs | Cost | Avg wall |")
    print("|---|---|---:|---:|---:|" + "---:|" * len(buckets) + "---:|---:|---:|")
    for lbl, _, _ in CONFIGS:
        for arm in ARMS:
            every = [r for r in results if r["model"] == lbl and r["arm"] == arm]
            sub = [r for r in every if not r["failed"]]
            if not sub:
                continue
            tot = sum(r["facts_total"] for r in sub)
            rc = sum(r["right_and_cited"] for r in sub)
            cells = []
            for b in buckets:
                bs = [r for r in sub if r["bucket"] == b]
                cells.append(f"{sum(r['right_and_cited'] for r in bs)}/{sum(r['facts_total'] for r in bs)}")
            print(f"| {lbl} | `{arm}` | {100 * rc / tot:.1f}% ({rc}/{tot}) | {sum(r['right_uncited'] for r in sub)} | "
                  f"{sum(len(r['forbidden_hit']) for r in sub)} | " + " | ".join(cells) +
                  f" | {len(every) - len(sub)} | ${sum(r['cost_usd'] for r in sub) / len(sub):.4f} | "
                  f"{sum(r['wall_s'] for r in sub) / len(sub):.1f}s |")
    if failures:
        sys.exit(1)


def file_digest(root: Path, rel: str) -> str:
    """SHA-256 of a cited file as the grader reads it (stored Markdown may be compressed), or "" if absent."""
    for f in (root / rel, root / (rel + ".zst")):
        if f.is_file():
            return hashlib.sha256(f.read_bytes()).hexdigest()
    return ""


def cited_files(results: list[dict], arm: str) -> list[str]:
    """Store-relative files that verified citations of this arm named (at most 200)."""
    from grader import CITE_PART_RX, _pdf_pages, extract_json_block

    def citations(r: dict) -> dict:
        found = extract_json_block(r["answer"]).get("citations")
        return found if isinstance(found, dict) else {}
    cited = {re.sub(r":\d+(?:-\d+)?$", "", part).lstrip("/")
             for r in results if r["arm"] == arm
             for fid, verdict in r["details"].items() if verdict.startswith("OK_CITED")
             for part in CITE_PART_RX.findall(_pdf_pages(str(citations(r).get(fid, ""))))}
    return sorted(c for c in cited if not Path(c).is_absolute() and not c.startswith("tmp/"))[:200]


def arm_roots() -> dict[str, Path | None]:
    return {"native": MD_ROOT, "control": MD_ROOT, "docrag_mcp": STORE_MD, "docrag_cli": STORE_MD,
            "originals": ORIGINALS}


def regrade(path: Path) -> None:
    """Grade saved answers again with the current grader (BENCH_REGRADE=file, BENCH_MD=the store they used)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    qs = {q["id"]: q for q in json.loads(SUITE.read_text(encoding="utf-8"))}
    # a missing or wrong store would silently grade every citation as uncited and overwrite the saved grades
    arms = {r["arm"] for r in data["results"]}
    need = arm_roots()
    for arm in sorted(arms):
        root = need.get(arm)
        if arm == "originals" and root is None:
            sys.exit("These results include the originals arm: set BENCH_ORIGINALS to the originals copy they used.")
        if root is not None and not (root.is_dir() and next(
                (f for f in root.rglob("*") if f.is_file() and not f.name.startswith(".")
                 and (arm == "originals" or ".md" in f.suffixes)), None)):
            sys.exit(f"{root} has no documents, so the {arm} answers can't be checked. Set BENCH_MD, "
                     "BENCH_STORE_MD or BENCH_ORIGINALS to the copies the run used.")
    # the right corpus holds the files that earlier verified citations named
    fingerprints = {}
    for arm in sorted(arms):
        root = need.get(arm)
        if root is None:
            continue
        cited = cited_files(data["results"], arm)
        # A recorded fingerprint (cited file -> SHA-256) must match exactly; a file regraded before fingerprints
        # existed must at least hold most cited files, and is fingerprinted now.
        recorded = data.get("corpus_sha256", {}).get(arm)
        if recorded:
            wrong = sorted(c for c, digest in recorded.items() if file_digest(root, c) != digest)
            if wrong:
                sys.exit(f"{root} differs from the corpus these {arm} answers were graded on ({len(wrong)} of "
                         f"{len(recorded)} cited files changed or missing, e.g. {wrong[0]}). Set BENCH_MD, "
                         "BENCH_STORE_MD or BENCH_ORIGINALS to the copies the run used.")
            fingerprints[arm] = recorded
            continue
        found = {c: d for c in cited if (d := file_digest(root, c))}  # as the grader reads them
        if cited and len(found) < 0.8 * len(cited):
            sys.exit(f"{root} holds only {len(found)} of {len(cited)} files these {arm} answers cited, so it isn't the "
                     "corpus they used. Set BENCH_MD, BENCH_STORE_MD or BENCH_ORIGINALS to the copies the run used.")
        fingerprints[arm] = found
    missing = sorted({r["qid"] for r in data["results"]} - qs.keys())
    if missing:
        sys.exit(f"{SUITE} has no question {', '.join(missing)}: set BENCH_SUITE to the suite the run used.")
    for r in data["results"] + data.get("superseded", []):  # superseded rows are regraded too, never counted
        r.update(grade(r["answer"], qs[r["qid"]], r["arm"]))
    data["corpus_sha256"] = {**data.get("corpus_sha256", {}), **fingerprints}
    data["regraded_with_grader_sha256"] = hashlib.sha256((REPO / "scripts" / "grader.py").read_bytes()).hexdigest()
    tmp = path.with_name(path.name + ".regrade.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # all or nothing
    summarize(data["results"], list(qs.values()), data["repeats"])


if __name__ == "__main__":
    if os.environ.get("BENCH_REGRADE"):
        regrade(Path(os.environ["BENCH_REGRADE"]))
    else:
        main()
