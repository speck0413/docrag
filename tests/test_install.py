"""install.sh: a server installed into a folder the user owns, with root steps written out for IT."""
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from conftest import REPO, RUST, add, free_port

pytestmark = pytest.mark.skipif(os.name == "nt", reason="install.sh is for Linux bundles")
BASH = shutil.which("bash") or "/bin/bash"


def bundle(tmp_path: Path) -> Path:
    b = tmp_path / "bundle"
    b.mkdir()
    shutil.copy(REPO / "install.sh", b / "install.sh")
    shutil.copy(RUST, b / "docrag")
    if (RUST.parent / "libonnxruntime.so.1").is_file():  # the glibc build loads it from beside the binary
        shutil.copy(RUST.parent / "libonnxruntime.so.1", b / "libonnxruntime.so.1")
    shutil.copytree(REPO / "templates", b / "templates")
    (b / "python").mkdir()
    (b / "python" / "docrag_ingest-0-py3-none-any.whl").write_bytes(b"placeholder: these tests never pip install")
    return b


def run(b: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run([BASH, str(b / "install.sh"), *args], env=env, capture_output=True, text=True,
                          timeout=120, stdin=subprocess.DEVNULL)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root can write anywhere")
def test_check_lists_root_steps_for_it_and_changes_nothing(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    tools = tmp_path / "path"  # no Python on PATH, and a package manager to name
    tools.mkdir()
    for tool in ("realpath", "ls", "dirname", "id", "uname", "df", "awk", "sort", "head", "sed", "cat"):
        if found := shutil.which(tool):
            (tools / tool).symlink_to(found)
    (tools / "dnf").write_text("#!/bin/sh\nexit 0\n")
    (tools / "dnf").chmod(0o755)
    parent = tmp_path / "locked"
    parent.mkdir(mode=0o555)
    folder = parent / "docrag"
    import grp
    import pwd

    me, group = pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name
    try:
        r = run(b, ["--check", "--service", "system", str(folder)], {**env, "PATH": str(tools)})
        assert r.returncode == 0, r.stderr
        assert "sudo dnf install -y python3.12" in r.stdout
        assert f"sudo install -d -o {me} -g {group} -m 0750 {folder}" in r.stdout
        assert f"sudo install -m 0644 {folder}/docrag.service /etc/systemd/system/docrag.service" in r.stdout
        assert "Nothing was changed" in r.stdout and not folder.exists()

        r = run(b, ["--service", "system", str(folder)], {**env, "PATH": str(tools)})
        assert r.returncode == 1 and "Nothing was installed" in r.stdout and not folder.exists()
    finally:
        parent.chmod(0o755)
    # Writable now, but still no Python: a writer install stops rather than leave a config naming a missing writer.
    r = run(b, ["--service", "system", str(folder)], {**env, "PATH": str(tools)})
    assert r.returncode == 1 and "Nothing was installed" in r.stdout and not folder.exists()

    r = run(b, ["--port", "80", str(folder)], env)
    assert r.returncode == 1 and "from 1024 to 65535" in r.stderr and "Traceback" not in r.stderr


def test_reader_install_serves_from_its_folder_and_keeps_edits(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "opt" / "docrag"
    port = free_port()
    r = run(b, ["--reader-only", "--service", "system", "--port", str(port), str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (folder / "bin" / "docrag").stat().st_mode & 0o111
    assert "allow_upload = false" in (folder / "docrag.toml").read_text()
    unit = (folder / "docrag.service").read_text()
    assert f"ExecStart=/usr/bin/bash {folder}/start.sh" in unit and "User=" in unit
    assert f"sudo install -m 0644 {folder}/docrag.service" in (folder / "IT-REQUEST.txt").read_text()
    assert (folder / "tmp").stat().st_mode & 0o777 == 0o700

    note = tmp_path / "note.md"
    note.write_text("# Note\nUVLO_THRESHOLD 2.7 V\n", encoding="utf-8")
    assert add(folder / "store", [note], tmp_path, env).returncode == 0
    proc = subprocess.Popen([BASH, str(folder / "start.sh")], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(200):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=1) as h:
                    assert h.status == 200
                break
            except OSError:
                assert proc.poll() is None, proc.stderr.read()
                time.sleep(0.05)
        else:
            pytest.fail("start.sh did not start the server")

        # An upgrade while the service runs replaces the program and keeps the user's edits.
        with (folder / "start.sh").open("a") as f:
            f.write("# my tweak\n")
        shutil.copy(b / "docrag", b / "docrag.new")
        with (b / "docrag.new").open("ab") as f:
            f.write(b"\0")  # a different build
        (b / "docrag.new").replace(b / "docrag")
        r = run(b, ["--reader-only", "--service", "system", str(folder)], env)
        assert r.returncode == 0, r.stderr
        assert r.stdout.count("Kept your") == 3
        assert (folder / "start.sh").read_text().endswith("# my tweak\n")
        assert (folder / "bin" / "docrag").read_bytes() == (b / "docrag").read_bytes()
        assert proc.poll() is None  # the running server is unaffected until restarted
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_docmill_install_is_checked_before_anything_changes(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "opt" / "docrag"
    docmill = tmp_path / "docmill"
    docmill.write_text("#!/bin/sh\n")
    for args, message in ([["--docmill", str(tmp_path / "missing")], "is not an executable file"],
                          [["--docmill", str(docmill)], "is not an executable file"],
                          [["--docmill", str(docmill), "--reader-only"], "leave out --reader-only"]):
        r = run(b, [*args, str(folder)], env)
        assert r.returncode == 1 and message in r.stderr and not folder.exists(), r.stderr
    docmill.chmod(0o755)
    r = run(b, ["--check", "--docmill", str(docmill), "--service", "system", str(folder)], env)
    assert r.returncode == 0, r.stderr
    assert "with docmill" in r.stdout and "about 400 MB" in r.stdout and "pytorch" not in r.stdout


def test_install_never_touches_a_folder_it_did_not_make(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "shared"
    (folder / "docs").mkdir(parents=True)
    (folder / "docs" / "theirs.txt").write_text("keep me")
    r = run(b, ["--reader-only", "--service", "system", str(folder)], env)
    assert r.returncode == 1 and "didn't put there" in r.stderr
    assert (folder / "docs" / "theirs.txt").read_text() == "keep me" and sorted(os.listdir(folder)) == ["docs"]

    for bad in ("with space", 'quo"te'):
        r = run(b, ["--reader-only", str(tmp_path / bad)], env)
        assert r.returncode == 1 and "no spaces or quotes" in r.stderr and not (tmp_path / bad).exists()


def test_uploads_are_off_unless_asked_and_reruns_keep_the_first_choices(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "srv" / "docrag"
    port = str(free_port())
    r = run(b, ["--reader-only", "--service", "system", "--host", "0.0.0.0", "--port", port,
                str(tmp_path / "srv" / "x" / ".." / "docrag")], env)
    assert r.returncode == 0, r.stderr
    assert "allow_upload = false" in (folder / "docrag.toml").read_text()
    assert f"ExecStart=/usr/bin/bash {folder}/start.sh" in (folder / "docrag.service").read_text()  # no ".."
    assert "point md_dir" in r.stdout.lower()
    assert (folder / "share" / "templates").is_dir()

    r = run(b, ["--service", "system", str(folder)], env)  # a bare re-run keeps the address and the mode
    assert r.returncode == 0, r.stderr
    assert f"--host 0.0.0.0 --port {port}" in (folder / "start.sh").read_text() and f":{port}/v1/health" in r.stdout
    assert not (folder / "bin" / "docrag-ingest").exists()
    for args, message in ((["--port", "9000"], "installed with --port"),
                          (["--allow-upload"], "installed with --allow-upload"),
                          (["--docmill", str(RUST)], "installed with mode reader")):
        r = run(b, [*args, str(folder)], env)
        assert r.returncode == 1 and message in r.stderr, r.stderr

    r = run(b, ["--reader-only", "--allow-upload", str(tmp_path / "other")], env)
    assert r.returncode == 1 and "needs the writer" in r.stderr


def fake_systemd(tmp_path: Path, other_unit: str = "") -> tuple[Path, Path]:
    """systemctl and loginctl stand-ins that log their arguments, so tests never touch a real user session."""
    tools = tmp_path / "systemd-bin"
    tools.mkdir(parents=True)
    log = tmp_path / "systemctl.log"
    cat = f"printf '[Unit]\\nDescription={other_unit}\\n'; exit 0" if other_unit else "exit 1"
    (tools / "systemctl").write_text(f'#!/bin/sh\necho "$*" >> "{log}"\ncase "$*" in *" cat "*) {cat} ;; esac\nexit 0\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho no\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    return tools, log


def test_the_default_user_service_is_linked_and_never_takes_another_folders(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "home" / "docrag"
    tools, log = fake_systemd(tmp_path)
    path_env = {**env, "PATH": f"{tools}{os.pathsep}{env['PATH']}"}
    r = run(b, ["--reader-only", str(folder)], path_env)
    assert r.returncode == 0, r.stderr
    assert f"--user link {folder}/docrag.service" in log.read_text() and "--user enable docrag.service" in log.read_text()
    assert "sudo loginctl enable-linger" in (folder / "IT-REQUEST.txt").read_text()
    unit = (folder / "docrag.service").read_text()
    assert "User=" not in unit and "WantedBy=default.target" in unit and "UMask=0027" in unit

    tools2, _ = fake_systemd(tmp_path / "x", other_unit="docrag documentation server (/srv/elsewhere)")
    r = run(b, ["--reader-only", str(tmp_path / "second")],
            {**env, "PATH": f"{tools2}{os.pathsep}{env['PATH']}"})
    assert r.returncode == 1 and "for another folder" in r.stderr and not (tmp_path / "second").exists()


def test_preflight_refuses_unreadable_folders_broken_bundles_and_damaged_records(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "keep").write_text("theirs")
    hidden.chmod(0o300)  # writable and searchable, but can't be listed
    try:
        if os.geteuid() != 0:
            r = run(b, ["--reader-only", str(hidden)], env)
            assert r.returncode == 1 and "can't be listed" in r.stderr
    finally:
        hidden.chmod(0o755)
    assert sorted(os.listdir(hidden)) == ["keep"]

    folder = tmp_path / "docrag"
    assert run(b, ["--reader-only", "--service", "system", str(folder)], env).returncode == 0
    before = (folder / "bin" / "docrag").read_bytes()
    broken = tmp_path / "broken"
    shutil.copytree(b, broken)
    (broken / "docrag").write_text("#!/bin/sh\nexit 127\n")
    r = run(broken, [str(folder)], env)
    assert r.returncode == 1 and "doesn't run on this machine" in r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == before

    (folder / ".docrag-install").write_text("mode=reader\n")
    r = run(b, [str(folder)], env)
    assert r.returncode == 1 and "is damaged" in r.stderr

    r = run(b, ["--check", "--reader-only", "--service", "system", "--port", "19001", str(tmp_path / "new")], env)
    assert r.returncode == 0 and f"--reader-only --service system --port 19001 {tmp_path / 'new'}" in r.stdout


def test_a_writer_install_without_a_wheel_changes_nothing(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    shutil.rmtree(b / "python")
    folder = tmp_path / "docrag"
    r = run(b, ["--service", "system", str(folder)], env)
    assert r.returncode == 1 and "no Python wheel" in r.stderr and not folder.exists()


def test_the_docmill_requirements_come_from_the_wheel_minus_docling_and_torch(tmp_path: Path):
    import sys
    import zipfile

    script = (REPO / "install.sh").read_text().split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    wheel = tmp_path / "docrag_ingest-9-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr("docrag_ingest-9.dist-info/METADATA", "\n".join([
            "Metadata-Version: 2.4", "Name: docrag-ingest", "Version: 9",
            "Requires-Dist: docling>=2.157.0",
            "Requires-Dist: docling-core>=2.110.0",
            "Requires-Dist: torch==2.15.0+cpu; sys_platform == 'linux'",
            "Requires-Dist: Torchvision==0.29.2+cpu; sys_platform == 'linux'",
            "Requires-Dist: pypdfium2",
            "Requires-Dist: fastembed>=0.5.0; extra == 'search'",
            "Requires-Dist: onnx; python_version < '3.13' and extra == \"search\"",
            "Requires-Dist: openai>=1.60.0; extra == 'captions'", ""]))
    out = subprocess.run([sys.executable, "-I", "-", str(wheel)], input=script, capture_output=True, text=True,
                         check=True).stdout.splitlines()
    assert out == ["docling-core>=2.110.0", "pypdfium2", "fastembed>=0.5.0", "onnx; python_version < '3.13'"]


def test_installed_files_are_not_world_readable(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "docrag"
    assert run(b, ["--reader-only", "--service", "system", str(folder)], {**env}).returncode == 0
    assert (folder / "env.sh").stat().st_mode & 0o777 == 0o600
    assert (folder / "docrag.toml").stat().st_mode & 0o007 == 0
    assert (folder / "store" / "md").stat().st_mode & 0o007 == 0
    assert "umask 027" in (folder / "env.sh").read_text()
