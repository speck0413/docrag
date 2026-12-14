"""install.sh: a server installed into a folder the user owns, with root steps written out for IT."""
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from conftest import REPO, RUST, add, free_port

pytestmark = pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0,
                                reason="install.sh is for Linux bundles and refuses root; CI's Rocky smoke step runs it as a user")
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
    """Run install.sh. Unless a test supplies its own, systemctl and loginctl are stand-ins that do nothing, so no
    test (not even one run against a broken installer) can register a service in the real user session."""
    if "systemd-bin" not in env.get("PATH", ""):
        tools = b.parent / "default-systemd-bin"
        if not tools.is_dir():
            tools.mkdir()
            for name in ("systemctl", "loginctl"):
                (tools / name).write_text("#!/bin/sh\nexit 0\n")
                (tools / name).chmod(0o755)
        env = {**env, "PATH": f"{tools}{os.pathsep}{env.get('PATH', '')}"}
    home = b.parent / "home"  # never the developer's own config or user units
    home.mkdir(exist_ok=True)
    env = {**env, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    return subprocess.run([BASH, str(b / "install.sh"), *args], env=env, capture_output=True, text=True,
                          timeout=120, stdin=subprocess.DEVNULL)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root can write anywhere")
def test_check_lists_root_steps_for_it_and_changes_nothing(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    tools = tmp_path / "path"  # no Python on PATH, and a package manager to name
    tools.mkdir()
    for tool in ("realpath", "readlink", "grep", "cut", "tail", "ls", "dirname", "id", "uname", "df", "awk", "sort", "head", "sed", "cat"):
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
        assert r.returncode == 1, r.stderr  # something is missing, so scripts can gate on --check
        assert "sudo dnf install -y python3.12" in r.stdout
        assert f"sudo install -d -o {me} -g {group} -m 0750 {folder}" in r.stdout
        assert "sudo tee /etc/systemd/system/docrag.service" in r.stdout  # IT gets it all in one request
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
    request = (folder / "IT-REQUEST.txt").read_text()
    assert "sudo tee /etc/systemd/system/docrag.service" in request and f"ExecStart=" in request
    assert f"User={os.environ.get('USER') or __import__('pwd').getpwuid(os.getuid()).pw_name}" in request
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
    assert r.returncode == 1 and "isn't this folder's" in r.stderr and not (tmp_path / "second").exists()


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


def test_a_failed_user_service_registration_is_a_failure(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    tools = tmp_path / "systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *link*) echo "Failed to connect to bus" >&2; exit 1 ;; esac\nexit 1\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho yes\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    r = run(b, ["--reader-only", str(tmp_path / "docrag")], {**env, "PATH": f"{tools}{os.pathsep}{env['PATH']}"})
    assert r.returncode == 1 and "Failed to connect to bus" in r.stdout and "Start it" not in r.stdout


def test_root_damaged_records_and_copied_installs_are_refused(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    fake_root = tmp_path / "root-bin"
    fake_root.mkdir()
    (fake_root / "id").write_text('#!/bin/sh\n[ "$1" = -u ] && echo 0 || exec /usr/bin/id "$@"\n')
    (fake_root / "id").chmod(0o755)
    r = run(b, ["--reader-only", str(tmp_path / "x")], {**env, "PATH": f"{fake_root}{os.pathsep}{env['PATH']}"})
    assert r.returncode == 1 and "not as root" in r.stderr and not (tmp_path / "x").exists()

    folder = tmp_path / "docrag"
    assert run(b, ["--reader-only", "--service", "system", str(folder)], env).returncode == 0
    copy = tmp_path / "copy"
    shutil.copytree(folder, copy, symlinks=True)
    r = run(b, [str(copy)], env)
    assert r.returncode == 1 and "is a copy of the install in" in r.stderr

    record = folder / ".docrag-install"
    record.write_text(record.read_text().replace("mode=reader", "mode=typo"))
    r = run(b, ["--check", str(folder)], env)
    assert r.returncode == 1 and "is damaged (mode=typo" in r.stderr


def test_a_failed_writer_upgrade_puts_the_previous_writer_back(tmp_path: Path, env: dict[str, str]):
    import sys

    b = bundle(tmp_path)  # its wheel is a placeholder, so installing from it fails before any download
    folder = tmp_path / "docrag"
    docmill = tmp_path / "docmill"
    docmill.write_text("#!/bin/sh\n")
    docmill.chmod(0o755)
    (folder / "venv" / "bin").mkdir(parents=True)
    (folder / "venv" / "bin" / "python").write_text("#!/bin/sh\nexit 1\n")  # a writer on an unusable Python
    (folder / "venv" / "bin" / "python").chmod(0o755)
    (folder / "venv" / "previous").write_text("the old writer")
    (folder / ".docrag-install").write_text(f"folder={folder}\nmode=docmill\nhost=127.0.0.1\nport=8321\n"
                                            f"service=system\ndocmill={docmill}\nupload=false\n")
    path = f"{Path(sys.executable).parent}{os.pathsep}{env['PATH']}"
    r = run(b, [str(folder)], {**env, "PATH": path})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr, r.stdout + r.stderr
    assert (folder / "venv" / "previous").read_text() == "the old writer" and not (folder / "venv.old").exists()


FAKE_PYTHON = r"""#!/bin/sh
# A stand-in for python3.12 and the venv it makes: version checks pass, venv copies this file,
# pip writes a docrag-ingest that reports its configuration (or fails when FAKE_PIP_FAIL is set).
case "$1" in
  -c) exit 0 ;;
  -I) cat > /dev/null; exit 0 ;;
  -m) case "$2" in
        venv) mkdir -p "$3/bin"; cp "$0" "$3/bin/python"; exit 0 ;;
        pip) [ -z "${FAKE_PIP_FAIL:-}" ] || { echo "pip: no network" >&2; exit 1; }
             [ -z "${FAKE_PIP_SLOW:-}" ] || { touch "$FAKE_PIP_SLOW"; sleep 60; }
             printf '#!/bin/sh\necho "config=$DOCRAG_CONFIG tmp=$TMPDIR args=$*"\n' > "$(dirname "$0")/docrag-ingest"
             chmod +x "$(dirname "$0")/docrag-ingest"; exit 0 ;;
      esac ;;
esac
exit 0
"""


def writer_install(tmp_path: Path, env: dict[str, str]) -> tuple[Path, Path, dict[str, str]]:
    b = bundle(tmp_path)
    tools = tmp_path / "python-bin"
    tools.mkdir()
    (tools / "python3.12").write_text(FAKE_PYTHON)
    (tools / "python3.12").chmod(0o755)
    path_env = {**env, "PATH": f"{tools}{os.pathsep}{env['PATH']}"}
    path_env.pop("DOCRAG_CONFIG", None)
    folder = tmp_path / "docrag"
    r = run(b, ["--service", "system", str(folder)], path_env)
    assert r.returncode == 0, r.stdout + r.stderr
    return b, folder, path_env


def test_the_writer_keeps_a_given_config_and_refuses_to_run_from_a_copy(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    wrapper = folder / "bin" / "docrag-ingest"
    out = subprocess.run([str(wrapper), "add", "x"], env=path_env, capture_output=True, text=True).stdout
    assert f"config={folder}/docrag.toml " in out and out.rstrip().endswith("args=add x")
    other = tmp_path / "other.toml"  # docrag --config other.toml ingest passes it this way; its limits must hold
    out = subprocess.run([str(wrapper), "add", "x"], env={**path_env, "DOCRAG_CONFIG": str(other)},
                         capture_output=True, text=True).stdout
    assert f"config={other} " in out
    job_tmp = tmp_path / "job-tmp"  # docrag gives each writer job a private TMPDIR and cleans it up afterwards
    out = subprocess.run([str(wrapper), "add", "x"], env={**path_env, "TMPDIR": str(job_tmp)},
                         capture_output=True, text=True).stdout
    assert f"tmp={job_tmp} " in out

    copy = tmp_path / "copy"
    shutil.copytree(folder, copy, symlinks=True)
    (copy / "env.sh").unlink()
    for script in (copy / "bin" / "docrag-ingest", copy / "start.sh"):
        r = subprocess.run([BASH, str(script), "add", "x"], env=path_env, capture_output=True, text=True)
        assert r.returncode == 1 and "belongs to the install in" in r.stderr and "config=" not in r.stdout


def test_any_failed_writer_upgrade_restores_the_working_writer(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    marker = folder / "venv" / "working"
    marker.write_text("the installed writer")
    r = run(b, [str(folder)], {**path_env, "FAKE_PIP_FAIL": "1"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert marker.read_text() == "the installed writer" and not (folder / "venv.old").exists()

    # A run killed part-way through the swap: the next run keeps the complete writer, never deletes it.
    (folder / "venv").rename(folder / "venv.old")
    (folder / "venv" / "bin").mkdir(parents=True)
    r = run(b, [str(folder)], {**path_env, "FAKE_PIP_FAIL": "1"})
    assert r.returncode != 0 and marker.read_text() == "the installed writer"

    r = run(b, [str(folder)], path_env)  # a good upgrade replaces it and leaves nothing behind
    assert r.returncode == 0, r.stderr
    assert not marker.exists() and not (folder / "venv.old").exists()
    assert (folder / "venv" / "bin" / "docrag-ingest").is_file()


def test_upgrades_are_all_or_nothing_even_when_interrupted(tmp_path: Path, env: dict[str, str]):
    import signal
    import time

    b, folder, path_env = writer_install(tmp_path, env)
    marker = folder / "venv" / "working"
    marker.write_text("the installed writer")
    reader = (folder / "bin" / "docrag").read_bytes()

    (folder / "bin").chmod(0o500)  # the new reader can't be staged: nothing may change
    try:
        r = run(b, [str(folder)], path_env)
    finally:
        (folder / "bin").chmod(0o750)
    assert r.returncode != 0 and marker.read_text() == "the installed writer"
    assert (folder / "bin" / "docrag").read_bytes() == reader

    started = tmp_path / "pip-started"
    home = b.parent / "home"
    proc = subprocess.Popen([BASH, str(b / "install.sh"), str(folder)], start_new_session=True,
                            env={**path_env, "FAKE_PIP_SLOW": str(started), "HOME": str(home),
                                 "XDG_CONFIG_HOME": str(home / ".config"),
                                 "PATH": f"{b.parent / 'default-systemd-bin'}{os.pathsep}{path_env['PATH']}"},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for _ in range(400):
        if started.exists():
            break
        time.sleep(0.05)
    os.killpg(proc.pid, signal.SIGTERM)  # Ctrl-C or a closed session in the middle of pip
    _, err = proc.communicate(timeout=30)
    assert proc.returncode != 0 and "previous version is still in place" in err
    assert marker.read_text() == "the installed writer" and not (folder / "venv.old").exists()
    assert not list((folder / "bin").glob("*.new"))

    # Killed so hard that no trap ran: a finished writer in venv.old, an unfinished one (with its script) in venv.
    (folder / "venv").rename(folder / "venv.old")
    (folder / "venv" / "bin").mkdir(parents=True)
    (folder / "venv" / "bin" / "docrag-ingest").write_text("#!/bin/sh\n")
    r = run(b, [str(folder)], {**path_env, "FAKE_PIP_FAIL": "1"})
    assert r.returncode != 0 and marker.read_text() == "the installed writer"


def test_docrag_hands_the_writer_the_configuration_it_found(tmp_path: Path, env: dict[str, str]):
    import json
    import sys

    work = tmp_path / "work"
    work.mkdir()
    seen = tmp_path / "seen.txt"
    writer = tmp_path / "writer.py"
    writer.write_text(f"import json, os\nopen({str(seen)!r}, 'w').write(os.environ.get('DOCRAG_CONFIG', ''))\n"
                      "print(json.dumps({'results': []}))\n")
    store = tmp_path / "store"
    (work / "docrag.toml").write_text(
        f"allow_upload = true\ningest_command = {json.dumps([sys.executable, str(writer)])}\n"
        f"[paths]\nmd_dir = {json.dumps(str(store / 'md'))}\nraw_dir = {json.dumps(str(store / 'raw'))}\n"
        f"archive_dir = {json.dumps(str(store / 'archive'))}\n")
    (work / "a.md").write_text("# A\n")
    clean = {k: v for k, v in env.items() if k != "DOCRAG_CONFIG"}
    r = subprocess.run([str(RUST), "ingest", "a.md", "--vendor", "v", "--tool", "t", "--version", "1"], cwd=work,
                       env=clean, capture_output=True, text=True, timeout=60)
    assert seen.exists(), r.stderr
    assert seen.read_text() == str(work / "docrag.toml")  # found in the working folder, and still passed on
