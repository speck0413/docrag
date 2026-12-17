"""install.sh: a server installed into a folder the user owns, with root steps written out for IT."""
import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from conftest import PDFIUM, REPO, RUST, add, free_port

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
        shutil.copy(PDFIUM, b / "libpdfium.so")  # and pdfium, as the glibc bundle holds it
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
                (tools / name).write_text('#!/bin/sh\ncase "$*" in *is-active*) echo inactive; exit 3 ;; esac\nexit 0\n')
                (tools / name).chmod(0o755)
            (tools / "sudo").write_text("#!/bin/sh\nexit 1\n")  # never the real sudo: no rules for this user
            (tools / "sudo").chmod(0o755)
        env = {**env, "PATH": f"{tools}{os.pathsep}{env.get('PATH', '')}"}
    home = b.parent / "home"  # never the developer's own config or user units
    home.mkdir(exist_ok=True)
    env = {**env, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    env.setdefault("DOCRAG_SYSTEMD_RUN", str(b.parent))  # booted with systemd, so the stand-in is always asked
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

        # An upgrade waits while the server started with start.sh runs, then keeps the user's edits.
        with (folder / "start.sh").open("a") as f:
            f.write("# my tweak\n")
        shutil.copy(b / "docrag", b / "docrag.new")
        with (b / "docrag.new").open("ab") as f:
            f.write(b"\0")  # a different build
        (b / "docrag.new").replace(b / "docrag")
        r = run(b, ["--reader-only", "--service", "system", str(folder)], env)
        assert r.returncode == 1 and "a server started with start.sh" in r.stderr
        proc.terminate()
        proc.wait(timeout=10)
        r = run(b, ["--reader-only", "--service", "system", str(folder)], env)
        assert r.returncode == 0, r.stderr
        assert r.stdout.count("Kept your") == 3
        assert (folder / "start.sh").read_text().endswith("# my tweak\n")
        assert (folder / "bin" / "docrag").read_bytes() == (b / "docrag").read_bytes()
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
    assert r.returncode == 1 and "sudo tee /etc/systemd/system" in r.stdout, r.stderr  # IT still has the unit to add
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
    (tools / "systemctl").write_text(f'#!/bin/sh\necho "$*" >> "{log}"\ncase "$*" in *" cat "*) {cat} ;; '
                                     f'*is-active*) echo inactive; exit 3 ;; esac\nexit 0\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho no\n")
    (tools / "sudo").write_text("#!/bin/sh\nexit 1\n")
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
    assert r.returncode == 1 and f"--reader-only --service system --port 19001 {tmp_path / 'new'}" in r.stdout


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
    assert not (folder / "store").exists()  # a reader keeps no store of its own
    assert "umask 027" in (folder / "env.sh").read_text()


def test_a_failed_user_service_registration_is_a_failure(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    tools = tmp_path / "systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *show-environment*) exit 0 ;; *link*) echo "Failed to connect to bus" >&2; exit 1 ;; esac\nexit 1\n')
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
    assert (folder / "venv" / "previous").read_text() == "the old writer" and not (folder / ".upgrade").exists()


FAKE_PYTHON = r"""#!/bin/sh
# A stand-in for python3.12 and the venv it makes: version checks pass, venv copies this file,
# pip writes a docrag-ingest that reports its configuration (or fails when FAKE_PIP_FAIL is set).
case "$1" in
  -c) exit 0 ;;
  -I) [ "$2" = -c ] && { [ "${FAKE_WRITER_VERSION:?}" = "$4" ]; exit $?; }; cat > /dev/null; exit 0 ;;
  -m) case "$2" in
        venv) mkdir -p "$3/bin"; cp "$0" "$3/bin/python"; exit 0 ;;
        pip) [ -z "${FAKE_PIP_FAIL:-}" ] || { echo "pip: no network" >&2; exit 1; }
             [ -z "${FAKE_PIP_SLOW:-}" ] || { touch "$FAKE_PIP_SLOW"; sleep 60; }
             printf '#!/bin/sh\necho "$*" >> "${FAKE_WRITER_LOG:-/dev/null}"\n[ -z "${FAKE_INIT_FAIL:-}" ] || [ "$1" != init ] || { echo "the share is read-only" >&2; exit 1; }\n[ -z "${REAL_WRITER:-}" ] || exec $REAL_WRITER "$@"\n[ "$1" != init ] || { mkdir -p "$3" "$5" "$7" && touch "$3/.docrag-owner"; }\necho "config=$DOCRAG_CONFIG tmp=$TMPDIR args=$*"\n' > "$(dirname "$0")/docrag-ingest"
             chmod +x "$(dirname "$0")/docrag-ingest"; exit 0 ;;
      esac ;;
esac
exit 0
"""


def writer_install(tmp_path: Path, env: dict[str, str], keep_config: bool = False) -> tuple[Path, Path, dict[str, str]]:
    b = bundle(tmp_path)
    tools = tmp_path / "python-bin"
    tools.mkdir()
    (tools / "python3.12").write_text(FAKE_PYTHON)
    (tools / "python3.12").chmod(0o755)
    version = subprocess.run([str(b / "docrag"), "--version"], capture_output=True, text=True).stdout.split()[1]
    path_env = {**env, "PATH": f"{tools}{os.pathsep}{env['PATH']}", "FAKE_WRITER_VERSION": version}
    if not keep_config:
        path_env.pop("DOCRAG_CONFIG", None)
    folder = tmp_path / "docrag"
    r = run(b, ["--service", "system", str(folder)], path_env)
    assert r.returncode == 0, r.stdout + r.stderr
    return b, folder, path_env


def test_only_a_first_install_creates_the_store_and_never_over_a_missing_mount(tmp_path: Path, env: dict[str, str]):
    import sys

    log = tmp_path / "writer.log"
    real = {**env, "FAKE_WRITER_LOG": str(log), "REAL_WRITER": f"{sys.executable} -m docrag_ingest",
            "DOCRAG_CONFIG": str(tmp_path / "stale.toml")}  # the caller's config never reaches the writer
    b, folder, path_env = writer_install(tmp_path, real, keep_config=True)
    store = folder / "store"
    assert log.read_text() == f"init --md {store}/md --raw {store}/raw --archive {store}/archive\n"
    owner = (store / "md/.docrag-owner").read_bytes()
    assert all((store / role).stat().st_mode & 0o007 == 0 for role in ("md", "raw", "archive"))
    assert all((store / role / ".docrag-owner").is_file() for role in ("raw", "archive"))
    r = run(b, [str(folder)], path_env)  # an upgrade leaves a marked store alone
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Add documents (the service also starts on the empty store)" in r.stdout
    assert log.read_text().count("init") == 1 and (store / "md/.docrag-owner").read_bytes() == owner
    (store / "md").rename(tmp_path / "unmounted")  # the store's disk is missing: an empty mount point
    (store / "md").mkdir()
    r = run(b, [str(folder)], path_env)
    assert r.returncode == 1 and "holds no docrag store. If the store's disk isn't mounted, mount it" in r.stdout
    assert not list((store / "md").iterdir()) and log.read_text().count("init") == 1
    assert "docrag store" not in (folder / "IT-REQUEST.txt").read_text()


def test_a_failed_first_store_is_reported_as_a_failure_not_for_it(tmp_path: Path, env: dict[str, str]):
    import sys

    b = bundle(tmp_path)
    tools = tmp_path / "python-bin"
    tools.mkdir()
    (tools / "python3.12").write_text(FAKE_PYTHON)
    (tools / "python3.12").chmod(0o755)
    version = subprocess.run([str(b / "docrag"), "--version"], capture_output=True, text=True).stdout.split()[1]
    path_env = {**env, "PATH": f"{tools}{os.pathsep}{env['PATH']}", "FAKE_WRITER_VERSION": version,
                "FAKE_INIT_FAIL": "1"}
    folder = tmp_path / "docrag"
    r = run(b, ["--service", "system", str(folder)], path_env)
    assert r.returncode == 1
    assert f"Creating the store in {folder}/store failed: the share is read-only" in r.stdout
    cmd = f"mkdir -p '{folder}/store' && '{folder}/bin/docrag-ingest' --config '{folder}/docrag.toml' init"
    assert f"Fix that, then run: {cmd}" in r.stdout
    assert "read-only" not in (folder / "IT-REQUEST.txt").read_text() and "Start it" not in r.stdout
    log = tmp_path / "writer.log"  # a retry never makes the store itself: it cannot tell new from unmounted
    retry = run(b, [str(folder)], {**path_env, "FAKE_INIT_FAIL": "", "FAKE_WRITER_LOG": str(log)})
    assert retry.returncode == 1 and not log.exists()
    assert f"Only if this is a new store (a first install that stopped early" in retry.stdout and cmd in retry.stdout
    made = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                          env={**path_env, "FAKE_INIT_FAIL": "", "REAL_WRITER": f"{sys.executable} -m docrag_ingest"})
    assert made.returncode == 0, made.stderr  # the printed command works as printed
    assert run(b, [str(folder)], {**path_env, "FAKE_INIT_FAIL": ""}).returncode == 0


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
    assert marker.read_text() == "the installed writer" and not (folder / ".upgrade").exists()

    # A run killed part-way through (no trap ran): the next run puts the kept writer back first.
    (folder / ".upgrade" / "prev").mkdir(parents=True)
    (folder / "venv").rename(folder / ".upgrade" / "prev" / "venv")
    (folder / "venv" / "bin").mkdir(parents=True)
    (folder / "venv" / "bin" / "docrag-ingest").write_text("#!/bin/sh\n")  # unfinished, though it has its script
    r = run(b, [str(folder)], {**path_env, "FAKE_PIP_FAIL": "1"})
    assert r.returncode != 0 and marker.read_text() == "the installed writer"

    r = run(b, [str(folder)], path_env)  # a good upgrade replaces it and leaves nothing behind
    assert r.returncode == 0, r.stderr
    assert not marker.exists() and not (folder / ".upgrade").exists()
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
    assert marker.read_text() == "the installed writer" and not (folder / ".upgrade").exists()
    assert not list((folder / "bin").glob("*.new"))

    # A copy that runs out of space part-way and still exits 0: the staged reader is checked, nothing changes.
    real_cp = shutil.which("cp")
    tools = tmp_path / "short-cp"
    tools.mkdir()
    (tools / "cp").write_text(f'#!/bin/sh\ncase "$2" in */.upgrade/new/docrag) head -c 8 "$1" > "$2"; exit 0 ;; esac\n'
                              f'exec {real_cp} "$@"\n')
    (tools / "cp").chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == reader and marker.read_text() == "the installed writer"

    # The last rename of the switch-over fails: the reader and writer both go back to the previous version.
    old_wrapper = (folder / "bin" / "docrag-ingest").read_bytes()
    (b / "docrag").write_bytes((b / "docrag").read_bytes())  # a new reader file with the same version
    newer = b / "docrag"
    newer.write_bytes(reader + b"\0")  # differs from the installed one, still runs
    newer.chmod(0o755)
    real_mv = shutil.which("mv")
    tools = tmp_path / "failing-mv"
    tools.mkdir()
    (tools / "mv").write_text(f'#!/bin/sh\ncase "$3" in */bin/docrag-ingest) exit 1 ;; esac\nexec {real_mv} "$@"\n')
    (tools / "mv").chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == reader, "the new reader must not stay with the old writer"
    assert (folder / "bin" / "docrag-ingest").read_bytes() == old_wrapper
    assert marker.read_text() == "the installed writer" and not (folder / ".upgrade").exists()


def test_upgrades_wait_until_docrag_is_stopped(tmp_path: Path, env: dict[str, str]):
    import time

    b, folder, path_env = writer_install(tmp_path, env)
    tools = tmp_path / "active-systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *is-active*) echo active ;; esac\nexit 0\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho yes\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "service is active. Stop it first (sudo systemctl stop docrag.service)" in r.stderr

    writer = folder / "venv" / "bin" / "busy"
    writer.write_text("#!/bin/sh\nsleep 30\n")
    writer.chmod(0o755)
    proc = subprocess.Popen([str(writer)])
    try:
        time.sleep(0.2)
        r = run(b, [str(folder)], path_env)
        assert r.returncode == 1 and f"docrag from {folder} is still running" in r.stderr
    finally:
        proc.kill()
        proc.wait()
    assert run(b, [str(folder)], path_env).returncode == 0


def test_check_fails_without_a_user_service_manager(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    tools = tmp_path / "nobus-systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\necho "Failed to connect to bus" >&2\nexit 1\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho yes\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    r = run(b, ["--check", "--reader-only", str(tmp_path / "docrag")], {**env, "PATH": f"{tools}{os.pathsep}{env['PATH']}"})
    assert r.returncode == 1 and "A user service manager for" in r.stdout and "--service system" in r.stdout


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


def test_one_install_at_a_time_and_any_hangup_rolls_back(tmp_path: Path, env: dict[str, str]):
    import fcntl
    import signal
    import time

    b, folder, path_env = writer_install(tmp_path, env)
    marker = folder / "venv" / "working"
    marker.write_text("the installed writer")
    with open(folder / ".install.lock", "a") as held:  # another install.sh is working on this folder
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = run(b, [str(folder)], path_env)
    assert r.returncode == 1 and "Another install.sh is working on" in r.stderr and marker.exists()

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
    os.killpg(proc.pid, signal.SIGHUP)  # the SSH session drops during the download
    _, err = proc.communicate(timeout=30)
    assert proc.returncode != 0 and "previous version is still in place" in err
    assert marker.read_text() == "the installed writer" and not (folder / ".upgrade").exists()


def test_start_sh_serves_its_own_store_whatever_the_shell_has(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    reader = folder / "bin" / "docrag"
    reader.write_text('#!/bin/sh\necho "config=$DOCRAG_CONFIG tmp=$TMPDIR"\n')
    out = subprocess.run([BASH, str(folder / "start.sh")], capture_output=True, text=True,
                         env={**path_env, "DOCRAG_CONFIG": str(tmp_path / "other.toml"), "TMPDIR": "/tmp"}).stdout
    assert out.strip() == f"config={folder}/docrag.toml tmp={folder}/tmp"


def test_a_stopping_service_blocks_upgrades_and_an_open_port_needs_no_firewall_step(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    tools = tmp_path / "stopping-systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *is-active*) echo deactivating; exit 3 ;; *" cat "*) exit 1 ;; esac\nexit 0\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho yes\n")
    (tools / "firewall-cmd").write_text('#!/bin/sh\ncase "$*" in *--query-port=8400/tcp*) echo yes ;; *) echo no ;; esac\n')
    for tool in tools.iterdir():
        tool.chmod(0o755)
    tool_env = {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"}
    r = run(b, [str(folder)], tool_env)
    assert r.returncode == 1 and "service is deactivating" in r.stderr

    fresh = tmp_path / "fresh"
    r = run(b, ["--check", "--reader-only", "--host", "0.0.0.0", "--port", "8400", str(fresh)], tool_env)
    assert r.returncode == 0 and "firewall-cmd" not in r.stdout, r.stdout  # IT already opened it
    r = run(b, ["--check", "--reader-only", "--host", "0.0.0.0", "--port", "8401", str(fresh)], tool_env)
    assert r.returncode == 0 and "sudo firewall-cmd --permanent --add-port=8401/tcp" in r.stdout


def test_a_new_writer_must_match_the_reader_and_docmill_may_move(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    marker = folder / "venv" / "working"
    marker.write_text("the installed writer")
    r = run(b, [str(folder)], {**path_env, "FAKE_WRITER_VERSION": "0.0.1"})  # pip left an older writer
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert marker.read_text() == "the installed writer"

    r = run(b, ["--service", "user", str(folder)], path_env)
    assert r.returncode == 1 and "install into a new folder" in r.stderr and "Edit start.sh" not in r.stderr
    record = (folder / ".docrag-install").read_text()
    (folder / ".docrag-install.tmp").write_text("partial")  # a record write that was cut off
    assert run(b, [str(folder)], path_env).returncode == 0
    assert (folder / ".docrag-install").read_text() == record and not (folder / ".docrag-install.tmp").exists()

    dm = tmp_path / "docmill-install"
    old, new = tmp_path / "old-docmill", tmp_path / "new-docmill"
    for exe in (old, new):
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    assert run(b, ["--docmill", str(old), "--service", "system", str(dm)], path_env).returncode == 0
    old.unlink()  # docmill moved
    r = run(b, [str(dm)], path_env)
    assert r.returncode == 1 and "Pass the path to your docmill program" in r.stderr
    r = run(b, ["--docmill", str(new), str(dm)], path_env)
    assert r.returncode == 0 and f'docmill_binary = "{new}"' in r.stdout
    assert f"docmill={new}" in (dm / ".docrag-install").read_text()


def test_an_unknown_service_state_blocks_upgrades(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    tools = tmp_path / "nobus-systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\necho "Failed to connect to bus" >&2\nexit 1\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho yes\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    reader = (folder / "bin" / "docrag").read_bytes()
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "Couldn't ask systemd whether the docrag service is running" in r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == reader


def test_a_second_install_that_raced_the_first_is_refused(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    # The record changes between this run's first look and its lock: simulate by a stand-in flock that rewrites it.
    real = shutil.which("flock")
    tools = tmp_path / "racing-flock"
    tools.mkdir()
    (tools / "flock").write_text(f'#!/bin/sh\nsed -i s/upload=false/upload=true/ "{folder}/.docrag-install"\nexec {real} "$@"\n')
    (tools / "flock").chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "Another install.sh changed" in r.stderr


def test_cleanup_after_commit_never_restores_and_retries_and_activated_venvs_are_handled(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    marker = folder / "venv" / "new-writer"
    marker.write_text("the committed writer")
    # Cut off while deleting a committed transaction: a half-deleted old venv must never come back.
    for leftover in (folder / ".upgrade", folder / ".upgrade.done"):
        (leftover / "prev" / "venv" / "lib").mkdir(parents=True)
        (leftover / "committed").touch()
        if leftover.name == ".upgrade.done":
            (leftover / "committed").unlink()  # the marker may already be gone there
        r = run(b, [str(folder)], {**path_env, "FAKE_PIP_FAIL": "1"})
        assert r.returncode != 0 and marker.read_text() == "the committed writer"
        assert not leftover.exists() and not (folder / ".upgrade").exists()

    # The installed venv activated in the calling shell: refused before anything moves.
    shutil.copy(folder / "venv" / "bin" / "python", folder / "venv" / "bin" / "python3.12")
    r = run(b, [str(folder)], {**path_env, "PATH": f"{folder / 'venv' / 'bin'}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "Run deactivate" in r.stderr and marker.exists()

    # Not booted with systemd: no service can be running, whatever systemctl says.
    tools = tmp_path / "active-anyway"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *is-active*) echo active ;; esac\nexit 0\n')
    (tools / "systemctl").chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}",
                               "DOCRAG_SYSTEMD_RUN": str(tmp_path / "no-systemd")})
    assert r.returncode == 0, r.stderr

    # A first install interrupted before it wrote anything but its lock can be run again.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / ".install.lock").touch()
    r = run(b, ["--reader-only", "--service", "system", str(fresh)], env)
    assert r.returncode == 0, r.stderr


def test_relative_programs_count_as_running_and_a_rolled_back_upgrade_keeps_its_record(tmp_path: Path, env: dict[str, str]):
    import time

    b, folder, path_env = writer_install(tmp_path, env)
    busy = folder / "venv" / "bin" / "busy"
    busy.write_text("#!/bin/sh\nsleep 30\n")
    busy.chmod(0o755)
    proc = subprocess.Popen(["venv/bin/busy"], cwd=folder)  # started with a relative path
    try:
        time.sleep(0.2)
        r = run(b, [str(folder)], path_env)
        assert r.returncode == 1 and "is still running" in r.stderr
    finally:
        proc.kill()
        proc.wait()

    dm = tmp_path / "dm"
    old, new = tmp_path / "old-docmill", tmp_path / "new-docmill"
    for exe in (old, new):
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    assert run(b, ["--docmill", str(old), "--service", "system", str(dm)], path_env).returncode == 0
    record = (dm / ".docrag-install").read_text()
    r = run(b, ["--docmill", str(new), str(dm)], {**path_env, "FAKE_PIP_FAIL": "1"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert (dm / ".docrag-install").read_text() == record  # the new path wasn't recorded


def test_a_too_new_python_is_called_too_new(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    tools = tmp_path / "py314-bin"
    tools.mkdir()
    # Only a python3 3.14 and apt-get: no supported Python on PATH.
    (tools / "python3").write_text('#!/bin/sh\ncase "$2" in *"< (3, 14)"*) exit 0 ;; *print*) echo 3.14 ;; esac\nexit 1\n')
    (tools / "apt-get").write_text("#!/bin/sh\nexit 0\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    for tool in ("realpath", "readlink", "grep", "cut", "tail", "ls", "dirname", "id", "uname", "df", "awk", "sort", "head", "sed", "cat"):
        if found := shutil.which(tool):
            (tools / tool).symlink_to(found)
    r = run(b, ["--check", "--service", "system", str(tmp_path / "docrag")], {**env, "PATH": str(tools)})
    assert r.returncode == 1 and "is 3.14, which is too new" in r.stdout and "deadsnakes" not in r.stdout, r.stdout


def test_kept_files_are_written_whole_and_recovery_comes_before_the_checks(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    fresh = tmp_path / "fresh"
    real = shutil.which("chmod")
    tools = tmp_path / "failing-chmod"
    tools.mkdir()
    (tools / "chmod").write_text(f'#!/bin/sh\ncase "$2" in */start.sh.install-sh-tmp) exit 1 ;; esac\nexec {real} "$@"\n')
    (tools / "chmod").chmod(0o755)
    r = run(b, ["--reader-only", "--service", "system", str(fresh)], {**env, "PATH": f"{tools}{os.pathsep}{env['PATH']}"})
    assert r.returncode != 0 and not (fresh / "start.sh").exists()  # never a half-written start.sh
    r = run(b, ["--reader-only", "--service", "system", str(fresh)], env)
    assert r.returncode == 0 and "serve --host" in (fresh / "start.sh").read_text()

    dm = tmp_path / "dm"
    docmill = tmp_path / "docmill"
    docmill.write_text("#!/bin/sh\n")
    docmill.chmod(0o755)
    assert run(b, ["--docmill", str(docmill), "--service", "system", str(dm)], path_env).returncode == 0
    marker = dm / "venv" / "working"
    marker.write_text("the installed writer")
    (dm / ".upgrade" / "prev").mkdir(parents=True)  # an upgrade killed mid-way...
    (dm / "venv").rename(dm / ".upgrade" / "prev" / "venv")
    (dm / "venv" / "bin").mkdir(parents=True)
    docmill.unlink()  # ...and then docmill went away
    r = run(b, [str(dm)], path_env)
    assert r.returncode == 1 and "is not an executable file" in r.stderr
    assert marker.read_text() == "the installed writer" and not (dm / ".upgrade").exists()


def test_recovery_only_in_its_own_folder_and_under_the_lock(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    foreign = tmp_path / "foreign"  # not a docrag install: its .upgrade folders are someone else's
    for name in (".upgrade", ".upgrade.done"):
        (foreign / name).mkdir(parents=True)
        (foreign / name / "sentinel").write_text("keep me")
    r = run(b, ["--reader-only", "--service", "system", str(foreign)], env)
    assert r.returncode == 1 and "didn't put there" in r.stderr
    assert (foreign / ".upgrade" / "sentinel").exists() and (foreign / ".upgrade.done" / "sentinel").exists()

    # An upgrade stopped by another run after this one's first look: settled under the lock, never reused.
    (tmp_path / "w").mkdir()
    b2, folder, path_env = writer_install(tmp_path / "w", env)
    marker = folder / "venv" / "working"
    marker.write_text("the installed writer")
    real = shutil.which("flock")
    tools = tmp_path / "late-flock"
    tools.mkdir()
    (tools / "flock").write_text(f"""#!/bin/sh
f={folder}
mkdir -p "$f/.upgrade/prev" && mv "$f/venv" "$f/.upgrade/prev/venv" && mkdir -p "$f/venv/bin"
exec {real} "$@"
""")
    (tools / "flock").chmod(0o755)
    r = run(b2, [str(folder)], {**path_env, "FAKE_PIP_FAIL": "1", "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode != 0 and marker.read_text() == "the installed writer"
    assert not (folder / ".upgrade").exists()

    # A first install stopped while writing its record can simply be run again.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / ".install.lock").touch()
    (fresh / ".docrag-install.tmp").write_text("folder=")
    r = run(b, ["--reader-only", "--service", "system", str(fresh)], env)
    assert r.returncode == 0, r.stderr
    assert "sudo tee /etc/sudoers.d/docrag" in (fresh / "IT-REQUEST.txt").read_text()


def test_nothing_is_settled_before_the_record_is_trusted_and_the_service_stopped(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    marker = folder / "venv" / "working"
    marker.write_text("the installed writer")
    (folder / ".upgrade" / "prev" / "venv").mkdir(parents=True)  # an older writer kept by a stopped upgrade

    record = (folder / ".docrag-install").read_text()
    (folder / ".docrag-install").write_text("")  # a damaged record: refuse, and touch nothing
    r = run(b, [str(folder)], path_env)
    assert r.returncode == 1 and "is damaged" in r.stderr and marker.exists() and (folder / ".upgrade").exists()
    (folder / ".docrag-install").write_text(record)

    copy = tmp_path / "copy"  # a copy of the install: refuse, and touch nothing in it
    shutil.copytree(folder, copy, symlinks=True)
    (copy / ".upgrade.done").mkdir()
    r = run(b, [str(copy)], path_env)
    assert r.returncode == 1 and "is a copy" in r.stderr
    assert (copy / ".upgrade.done").exists() and (copy / ".upgrade").exists() and (copy / "venv" / "working").exists()

    tools = tmp_path / "running-systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *is-active*) echo active ;; esac\nexit 0\n')
    (tools / "systemctl").chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "service is active" in r.stderr
    assert marker.exists() and (folder / ".upgrade" / "prev" / "venv").exists()  # nothing swapped under it

    r = run(b, [str(folder)], {**path_env, "FAKE_PIP_FAIL": "1"})  # once stopped, the old writer comes back
    assert "An earlier install stopped part-way" in r.stdout and not (folder / ".upgrade").exists()


# --- --no-python: the Rust writer in docrag itself, without Python, uv or pip ------------------------------------

def no_python_bundle(tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    """A bundle without the Python wheel (as release.yml's no-python variant), and a PATH on which every Python,
    pip or uv logs that it ran and fails, so a test can show the install and the writer never use one."""
    b = bundle(tmp_path)
    shutil.rmtree(b / "python")
    traps = tmp_path / "python-traps"
    traps.mkdir()
    log = tmp_path / "python-ran.log"
    for name in ("python", "python3", "python3.11", "python3.12", "python3.13", "pip", "pip3", "uv", "uvx"):
        (traps / name).write_text(f'#!/bin/sh\necho "$0 $*" >> "{log}"\nexit 97\n')
        (traps / name).chmod(0o755)
    return b, {"PATH": f"{traps}{os.pathsep}{os.environ['PATH']}"}, log


def fake_docmill(tmp_path: Path, text: str = "UVLO_THRESHOLD 2.7 V") -> Path:
    """A docmill stand-in (a shell script, no Python) that writes one fixed DoclingDocument for any input."""
    from docling_core.types.doc import DoclingDocument

    doc = DoclingDocument(name="note")
    doc.add_text(label="text", text=text)
    fixture = tmp_path / "docmill-output.json"
    fixture.write_text(json.dumps(doc.export_to_dict()))  # as docmill writes it: field aliases such as $ref
    exe = tmp_path / "docmill-bin" / "docmill"
    exe.parent.mkdir(exist_ok=True)
    exe.write_text(f'#!/bin/sh\nfor a; do out=$a; done\nname=$(basename "$2")\ncp "{fixture}" "$out/${{name%.*}}.json"\n')
    exe.chmod(0o755)
    return exe


def serve_once(folder: Path, port: int, env: dict[str, str]) -> None:
    """Start the install's start.sh, check its health, and stop it."""
    proc = subprocess.Popen([BASH, str(folder / "start.sh")], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(200):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=1) as h:
                    assert h.status == 200 and b'"ok":true' in h.read()
                return
            except OSError:
                assert proc.poll() is None, proc.stderr.read()
                time.sleep(0.05)
        pytest.fail("start.sh did not start the server")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def writer_add(folder: Path, source: Path, version: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    """The add command install.sh prints for a --no-python install, run as printed."""
    return subprocess.run([BASH, "-c", f"(. {folder}/env.sh && docrag add {source} --vendor acme --tool widget "
                                       f"--version {version})"], env=env, capture_output=True, text=True, timeout=120)


def test_no_python_install_serves_adds_and_upgrades_without_python(tmp_path: Path, env: dict[str, str]):
    b, traps, ran = no_python_bundle(tmp_path)
    docmill = fake_docmill(tmp_path)
    env = {k: v for k, v in env.items() if k != "PYTHONPATH"} | traps
    folder = tmp_path / "srv" / "docrag"
    port = free_port()
    r = run(b, ["--check", "--no-python", "--docmill", str(docmill), "--service", "system", "--port", str(port),
                str(folder)], env)
    assert r.returncode == 1 and "Nothing is missing" in r.stdout, r.stdout + r.stderr  # only IT's unit is left
    assert "reading and writing with docmill, without Python" in r.stdout and "sudo tee /etc/systemd" in r.stdout
    assert "pypi" not in r.stdout and "python3" not in r.stdout and not folder.exists()

    r = run(b, ["--no-python", "--docmill", str(docmill), "--service", "system", "--port", str(port), str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (folder / "venv").exists() and not (folder / "bin" / "docrag-ingest").exists()
    config = (folder / "docrag.toml").read_text()
    for line in ('writer = "rust"', 'exporter = "rust"', 'indexer = "rust"', 'converter = "docmill"',
                 f'docmill_binary = "{docmill}"', "allow_upload = false"):
        assert f"\n{line}" in config, config
    assert "ingest_command" not in config
    assert "mode=rust\n" in (folder / ".docrag-install").read_text()
    store = folder / "store"
    assert all((store / role / ".docrag-owner").is_file() for role in ("md", "raw", "archive"))
    assert all((store / role).stat().st_mode & 0o007 == 0 for role in ("md", "raw", "archive"))
    assert f"(. {folder}/env.sh && docrag add manual.pdf" in r.stdout
    request = (folder / "IT-REQUEST.txt").read_text()
    assert "sudo tee /etc/systemd/system/docrag.service" in request and "Rust writer" in request

    serve_once(folder, port, env)  # the service starts on the empty store the install made
    note = tmp_path / "note.html"
    note.write_text("<p>UVLO_THRESHOLD 2.7 V</p>")
    added = writer_add(folder, note, "1", env)
    assert added.returncode == 0, added.stderr

    newer = b / "docrag"  # an upgrade from a newer bundle: same version, different file
    newer.write_bytes(newer.read_bytes() + b"\0")
    r = run(b, [str(folder)], env)  # a bare re-run keeps the mode and every choice
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("Kept your") == 3 and "without Python" in r.stdout
    assert (folder / "bin" / "docrag").read_bytes() == newer.read_bytes()
    assert not (folder / ".upgrade").exists() and not (folder / ".upgrade.done").exists()
    assert writer_add(folder, note, "1.1", env).returncode == 0
    grep = subprocess.run([BASH, "-c", f". {folder}/env.sh && docrag grep UVLO_THRESHOLD --all-versions"], env=env,
                          capture_output=True, text=True)
    assert grep.returncode == 0 and "acme/widget/v1/note.md" in grep.stdout and "acme/widget/v1.1/note.md" in grep.stdout, grep
    serve_once(folder, port, env)
    assert not ran.exists(), ran.read_text()  # no Python, pip or uv ran at any point


def test_no_python_choices_are_checked_and_kept(tmp_path: Path, env: dict[str, str]):
    b, traps, ran = no_python_bundle(tmp_path)
    env = env | traps
    docmill = fake_docmill(tmp_path)
    folder = tmp_path / "docrag"
    for args, message in ([["--no-python"], "this bundle has none. Pass your docmill executable with --docmill"],
                          [["--no-python", "--reader-only"], "leave out one of them"],
                          [["--no-python", "--docmill", str(tmp_path / "missing")], "is not an executable file"],
                          [[], "no Python wheel"]):
        r = run(b, [*args, "--service", "system", str(folder)], env)
        assert r.returncode == 1 and message in r.stderr and not folder.exists(), r.stderr
    assert "or pass --no-python" in r.stderr  # the Python-free bundle says how to use it

    assert run(b, ["--no-python", "--docmill", str(docmill), "--service", "system", str(folder)], env).returncode == 0
    for args, message in ((["--reader-only"], "installed with mode rust"),
                          (["--allow-upload"], "installed with --allow-upload"),
                          (["--port", "9000"], "installed with --port")):
        r = run(b, [*args, str(folder)], env)
        assert r.returncode == 1 and message in r.stderr, r.stderr
    moved = tmp_path / "elsewhere" / "docmill"  # docmill moved: --docmill alone keeps the mode and says what to edit
    moved.parent.mkdir()
    shutil.copy(docmill, moved)
    r = run(b, ["--docmill", str(moved), str(folder)], env)
    assert r.returncode == 0, r.stderr
    assert f"docmill is now {moved}" in r.stdout and f"docmill={moved}\n" in (folder / ".docrag-install").read_text()

    reader = tmp_path / "reader"
    assert run(b, ["--reader-only", "--service", "system", str(reader)], env).returncode == 0
    r = run(b, ["--no-python", "--docmill", str(docmill), str(reader)], env)
    assert r.returncode == 1 and "installed with mode reader" in r.stderr

    record = folder / ".docrag-install"
    record.write_text(record.read_text().replace(f"docmill={moved}", "docmill="))
    r = run(b, [str(folder)], env)
    assert r.returncode == 1 and "is damaged (rust mode without a docmill path)" in r.stderr
    assert not ran.exists(), ran.read_text()


def bundled_docmill(tmp_path: Path, b: Path) -> dict[str, str]:
    """A bundle's docmill, as release.yml packs it: docmill, docling-parse's resources and the models' pins, with
    stand-in models served from a file:// URL (DOCRAG_DOCLING_MODELS_URL), so no test reaches the network."""
    import hashlib
    import tarfile

    shutil.copy(fake_docmill(tmp_path), b / "docmill")
    (b / "docling-parse-resources" / "glyphs").mkdir(parents=True)
    (b / "docling-parse-resources" / "glyphs" / "standard.json").write_text("{}")
    models = tmp_path / "models-src"
    models.mkdir()
    (models / "tableformer").mkdir()
    for name, data in (("heron.onnx", b"layout"), ("tableformer/encoder.onnx", b"tables"),
                       ("LICENSE-APACHE", b"Apache-2.0")):
        (models / name).write_bytes(data)
    (b / "docling-models.sums").write_text("".join(
        f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(models).as_posix()}\n"
        for f in sorted(models.rglob("*")) if f.is_file()))
    tarball = tmp_path / "docling-models.tar.gz"
    with tarfile.open(tarball, "w:gz") as t:
        t.add(models, arcname=".")
    return {"DOCRAG_DOCLING_MODELS_URL": tarball.as_uri()}


def test_no_python_installs_a_bundled_docmill_with_the_other_programs(tmp_path: Path, env: dict[str, str]):
    b, traps, ran = no_python_bundle(tmp_path)
    env = env | traps | bundled_docmill(tmp_path, b)
    folder = tmp_path / "docrag"
    r = run(b, ["--check", "--no-python", "--service", "system", str(folder)], env)
    assert "downloads docmill's models (about 410 MB) from file://" in r.stdout, r.stdout
    r = run(b, ["--no-python", "--service", "system", str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (folder / "bin" / "docmill").read_bytes() == (b / "docmill").read_bytes()
    models = folder / "bin" / "docling-models"
    assert sorted(p.name for p in models.iterdir()) == ["LICENSE-APACHE", "docling-parse-resources", "heron.onnx",
                                                         "tableformer"]
    assert (models / "tableformer" / "encoder.onnx").read_bytes() == b"tables"
    assert (models / "docling-parse-resources" / "glyphs" / "standard.json").read_text() == "{}"
    assert f'docmill_binary = "{folder}/bin/docmill"' in (folder / "docrag.toml").read_text()
    note = tmp_path / "note.html"
    note.write_text("<p>x</p>")
    added = writer_add(folder, note, "1", env)
    assert added.returncode == 0, added.stderr

    installed = (folder / "bin" / "docrag").read_bytes()
    (b / "docmill").write_text((b / "docmill").read_text() + "# a newer docmill\n")
    newer = b / "docrag"
    newer.write_bytes(installed + b"\0")
    (b / "docmill").chmod(0o111)  # executable but unreadable: copying it fails part-way through the upgrade
    try:
        r = run(b, [str(folder)], env)
        assert r.returncode != 0 and "previous version is still in place" in r.stderr, r.stdout + r.stderr
        assert (folder / "bin" / "docrag").read_bytes() == installed and not (folder / ".upgrade").exists()
    finally:
        (b / "docmill").chmod(0o755)
    offline = env | {"DOCRAG_DOCLING_MODELS_URL": (tmp_path / "nowhere.tar.gz").as_uri()}
    r = run(b, [str(folder)], offline)  # the bundle's newer docmill comes with the upgrade; the models are kept
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Downloading" not in r.stdout and (models / "heron.onnx").read_bytes() == b"layout"
    assert (folder / "bin" / "docmill").read_text().endswith("# a newer docmill\n")
    assert (folder / "bin" / "docrag").read_bytes() == newer.read_bytes()

    (models / "heron.onnx").write_bytes(b"damaged")  # models that no longer match the pins are downloaded again,
    r = run(b, [str(folder)], offline)  # and when that fails the install stops with the old set in place
    assert r.returncode != 0 and "could not download" in r.stderr and "set DOCRAG_DOCLING_MODELS_URL" in r.stderr
    assert (models / "heron.onnx").read_bytes() == b"damaged" and not (folder / ".upgrade").exists()
    r = run(b, [str(folder)], env)
    assert r.returncode == 0 and (models / "heron.onnx").read_bytes() == b"layout", r.stdout + r.stderr

    (b / "docling-models.sums").write_text((b / "docling-models.sums").read_text().replace("heron", "other"))
    r = run(b, [str(folder)], env)  # a download that is not what the bundle pins is refused
    assert r.returncode != 0 and "does not hold the models this release pins" in r.stderr
    assert (models / "heron.onnx").read_bytes() == b"layout"

    (b / "docling-models.sums").unlink()
    r = run(b, [str(folder)], env)
    assert r.returncode == 1 and "without docling-models.sums or docling-parse-resources" in r.stderr
    (b / "docmill").unlink()  # a later bundle without docmill: say what to pass instead
    r = run(b, [str(folder)], env)
    assert r.returncode == 1 and "this bundle has none" in r.stderr
    assert not ran.exists(), ran.read_text()


@pytest.mark.parametrize("kind", ["link", "parent"])
def test_no_python_refuses_a_models_archive_with_more_than_files(kind, tmp_path: Path, env: dict[str, str]):
    import io
    import tarfile

    b, traps, _ = no_python_bundle(tmp_path)
    env = env | traps | bundled_docmill(tmp_path, b)
    tarball = Path(env["DOCRAG_DOCLING_MODELS_URL"].removeprefix("file://"))
    with tarfile.open(tarball, "r:gz") as t:
        members = [(m, t.extractfile(m).read() if m.isfile() else None) for m in t.getmembers()]
    with tarfile.open(tarball, "w:gz") as t:
        for m, data in members:
            t.addfile(m, io.BytesIO(data) if data is not None else None)
        if kind == "link":
            link = tarfile.TarInfo("escape")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            t.addfile(link)
        else:
            out = tarfile.TarInfo("../outside.onnx")
            out.size = 1
            t.addfile(out, io.BytesIO(b"x"))
    folder = tmp_path / "docrag"
    r = run(b, ["--no-python", "--service", "system", str(folder)], env)
    assert r.returncode != 0 and "previous version is still in place" in r.stderr, r.stdout + r.stderr
    assert not (folder / "bin" / "docling-models").exists() and not (folder / "bin" / "docmill").exists()
    assert not list(folder.rglob("outside.onnx")) and not list(folder.rglob("escape"))


def test_no_python_upgrade_never_makes_a_store_over_a_missing_mount(tmp_path: Path, env: dict[str, str]):
    b, traps, _ = no_python_bundle(tmp_path)
    env = env | traps
    folder = tmp_path / "docrag"
    docmill = fake_docmill(tmp_path)
    assert run(b, ["--no-python", "--docmill", str(docmill), "--service", "system", str(folder)], env).returncode == 0
    store = folder / "store"
    (store / "md").rename(tmp_path / "unmounted")
    (store / "md").mkdir()
    r = run(b, [str(folder)], env)
    assert r.returncode == 1 and "holds no docrag store. If the store's disk isn't mounted, mount it" in r.stdout
    assert not list((store / "md").iterdir())
    cmd = f"mkdir -p '{folder}/store' && '{folder}/bin/docrag' --config '{folder}/docrag.toml' init"
    assert cmd in r.stdout
    shutil.rmtree(store)  # a first install that stopped early: the printed command makes the store as printed
    made = subprocess.run([BASH, "-c", cmd], capture_output=True, text=True, env=env)
    assert made.returncode == 0, made.stderr
    assert run(b, [str(folder)], env).returncode == 0


def test_no_python_install_carries_pdfium_for_figure_text(tmp_path: Path, env: dict[str, str]):
    """A glibc --no-python install puts the bundle's libpdfium.so beside docrag (installed, upgraded and rolled back
    with the other programs), and the Rust writer reads the words a PDF prints inside its figures from it."""
    import sys

    import zstandard
    from test_figtext_rust import STATIC, figure_pdf
    from test_writer_publish_rust import FAKE

    b, traps, ran = no_python_bundle(tmp_path)
    if not (b / "libonnxruntime.so.1").is_file():  # this build links ONNX Runtime in; the bundle check only needs the file
        (b / "libonnxruntime.so.1").write_bytes(b"placeholder: this docrag never loads it")
        shutil.copy(PDFIUM, b / "libpdfium.so")
    # The docmill stand-in returns what the fake docmill makes of this PDF (its figure locations); it runs no Python.
    pdf = tmp_path / "board.pdf"
    pdf.write_bytes(figure_pdf())
    fake, made = tmp_path / "fake-docmill.py", tmp_path / "made"
    fake.write_text(FAKE)
    made.mkdir()
    subprocess.run([sys.executable, str(fake), "convert", str(pdf), "--to", "json", "--image-export-mode", "embedded",
                    "-o", str(made)], check=True)
    docmill = tmp_path / "docmill-bin" / "docmill"
    docmill.parent.mkdir()
    docmill.write_text(f'#!/bin/sh\nfor a; do out=$a; done\ncp "{made}/board.json" "$out/board.json"\n')
    docmill.chmod(0o755)
    env = {k: v for k, v in env.items() if k not in ("PYTHONPATH", "DOCRAG_PDFIUM")} | traps  # only the installed copy
    folder = tmp_path / "docrag"
    r = run(b, ["--no-python", "--docmill", str(docmill), "--service", "system", str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (folder / "bin" / "libpdfium.so").read_bytes() == PDFIUM.read_bytes()

    def figure_words(version: str) -> str:
        added = writer_add(folder, pdf, version, env)
        if STATIC:  # the static build cannot load the library: refused, with what to do
            assert added.returncode == 1 and "linux-x86_64-glibc" in added.stderr, added.stderr
            return ""
        assert added.returncode == 0, added.stderr
        md, = folder.glob(f"store/md/**/v{version}/board.md.zst")
        return zstandard.ZstdDecompressor().decompressobj().decompress(md.read_bytes()).decode()

    expected = "> [text in figure, from the PDF: VIN 3.3 V · GND · ± 5 % 25 °C µA]"
    assert expected in figure_words("1") or STATIC

    installed = (folder / "bin" / "docrag").read_bytes()
    (b / "docrag").write_bytes(installed + b"\0")
    (b / "libpdfium.so").chmod(0)  # unreadable: copying it fails part-way through the upgrade
    try:
        r = run(b, [str(folder)], env)
        assert r.returncode != 0 and "previous version is still in place" in r.stderr, r.stdout + r.stderr
        assert (folder / "bin" / "docrag").read_bytes() == installed and not (folder / ".upgrade").exists()
        assert (folder / "bin" / "libpdfium.so").read_bytes() == PDFIUM.read_bytes()
    finally:
        (b / "libpdfium.so").chmod(0o644)
    r = run(b, [str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == installed + b"\0"
    assert (folder / "bin" / "libpdfium.so").read_bytes() == PDFIUM.read_bytes()
    assert expected in figure_words("2") or STATIC
    assert not ran.exists(), ran.read_text()
