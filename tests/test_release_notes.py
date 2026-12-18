"""Operational promises in the docs, and release notes taken from CHANGELOG.md."""
import configparser
import json
import re
import subprocess
import sys
from datetime import date

import pytest

from conftest import REPO, docrag

# The version being released, as Cargo.toml names it (versions move together; AGENTS.md rule 7).
__version__ = re.search(r'^version = "([^"]+)"', (REPO / "Cargo.toml").read_text(encoding="utf-8"), re.M)[1]


@pytest.mark.parametrize("document", ["README.md", "docs/DEPLOYMENT.md"])
def test_static_linux_search_guidance(document):
    text = " ".join((REPO / document).read_text(encoding="utf-8").split())
    assert "cannot run semantic search locally" in text
    assert "search through a docrag server" in text
    assert "linux-x86_64-glibc" in text and "libonnxruntime.so.1" in text


def test_service_unit_and_mounts():
    deploy = (REPO / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    unit = configparser.ConfigParser()
    unit.read_string(deploy.split("```ini\n")[1].split("```")[0])
    service = unit["Service"]
    base = service["WorkingDirectory"]
    assert set(unit["Unit"]["RequiresMountsFor"].split()) >= {f"{base}/{d}" for d in ("md", "raw", "archive")}
    assert service["ExecStart"].split()[:2] == ["/usr/local/bin/docrag", "serve"]
    assert service["Environment"] == f"TMPDIR={base}/tmp"
    assert service["User"] == "docrag" and service["Restart"] == "on-failure"
    assert service.getint("LimitNOFILE") > 512
    assert unit["Install"]["WantedBy"] == "multi-user.target"
    assert "`docrag init`" in deploy.split("## Server")[1].split("docrag serve")[0]  # the writer is docrag itself
    assert "unregistered stage" in deploy and "clean-stages" in deploy
    assert "empty mountpoint" in deploy and ".docrag-owner" in deploy


def test_example_store_and_missing_path(tmp_path, env):
    from conftest import add, write_cfg
    source = tmp_path / "datasheet.md"  # README's example path, from a source docrag converts without docmill
    source.write_text("# TMP102\n\ntext\n", encoding="utf-8")
    made = add(tmp_path / "store", [source], tmp_path, env, vendor="ti", tool="tmp102", version="A")
    assert made.returncode == 0, made.stderr
    path = json.loads(made.stdout)["results"][0]["path"]
    result = docrag(["stat", path, "absent.md"], write_cfg(tmp_path, md=tmp_path / "store" / "md"), env)
    good, bad = json.loads(result.stdout)
    assert result.returncode == 1 and bad["error"] and good["version"] == "vA"
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert good["path"] in readme and good["path"].removesuffix(".md.zst") + "_assets/" in readme


@pytest.mark.parametrize("document", ["README.md", "docs/DEPLOYMENT.md"])
def test_copyable_commands_name_this_release(document):
    """Commands people copy (a tag to check out, a bundle to unpack or verify) name the version being released."""
    text = (REPO / document).read_text(encoding="utf-8")
    blocks = "\n".join(re.findall(r"^```[a-z]*\n(.*?)^```", text, flags=re.S | re.M))
    named = set(re.findall(r"(?:docrag-|checkout v|/v)(\d+\.\d+\.\d+\S*?)(?=[-/'\s]|\.tar|\.zip)", blocks))
    assert named <= {__version__.removesuffix("-dev")}, named


def test_sync_commands_are_docrags_own():
    """One writer since 0.5.0: the syncs and the index are docrag commands, and no docrag-ingest is left to name."""
    text = " ".join((REPO / "docs/DEPLOYMENT.md").read_text(encoding="utf-8").split())
    assert "`docrag onedrive" in text and "`docrag sharepoint" in text and "`docrag index`" in text
    assert "docrag-ingest" not in text


def test_local_outputs_ignored(tmp_path):
    # Use an isolated repository so global exclusions and the working tree cannot mask a regression.
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_bytes((REPO / ".gitignore").read_bytes())
    paths = ["council-context/a", "wheel/a.whl", "ort-notices/a", "smoke-linux/a", "smoke-test.log", "corpus-example/a"]
    result = subprocess.check_output(["git", "-c", "core.excludesFile=", "check-ignore", *paths, "README.md"],
                                     cwd=tmp_path, text=True)
    assert result.splitlines() == paths


@pytest.mark.parametrize("heading", [None, "Unreleased", "2026-12-10", "- 2026-12-10"])
def test_release_history(tmp_path, env, heading):
    source = (REPO / "CHANGELOG.md").read_text(encoding="utf-8") if heading is None else (
        f"## {__version__.removesuffix('-dev')} {heading}\n\nTagged notes\n\n## 0.3.0\n\nOld notes\n")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(source, encoding="utf-8")
    notes = subprocess.check_output([sys.executable, REPO / "scripts/release_notes.py", __version__, "2026-12-12"],
                                    cwd=tmp_path, env=env, text=True)
    stamp, body = notes.split("\n\n", 1)
    assert date.fromisoformat(stamp) and "Unreleased" not in notes and "## 0.3.0" not in notes
    if heading:
        assert stamp == ("2026-12-12" if heading == "Unreleased" else "2026-12-10")
        assert body.strip() == "Tagged notes"
    else:
        section = source.split(f"## {__version__.removesuffix('-dev')}", 1)[1].split("\n## ", 1)[0]
        assert body.strip() == section.strip().partition("\n")[2].strip()
    bundled = tmp_path / "bundle.md"
    subprocess.run([sys.executable, REPO / "scripts/release_notes.py", __version__, "2026-12-12", bundled],
                   cwd=tmp_path, env=env, check=True)
    assert bundled.read_text(encoding="utf-8") == source.replace("Unreleased", stamp, 1)
    assert changelog.read_text(encoding="utf-8") == source
