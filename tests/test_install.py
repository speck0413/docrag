"""install.sh: a server installed into a folder the user owns, with root steps written out for IT.

docrag is one program since 0.5.0: every install here runs with each Python, pip and uv on PATH replaced by a
stand-in that logs and fails, and `run` checks that none of them ran."""
import json
import os
import shutil
import signal
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from conftest import PDFIUM, REPO, RUST, add, free_port

pytestmark = pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0,
                                reason="install.sh is for Linux bundles and refuses root; CI's Rocky smoke step runs it as a user")
BASH = shutil.which("bash") or "/bin/bash"
PYTHONS = ("python", "python3", "python3.11", "python3.12", "python3.13", "pip", "pip3", "uv", "uvx")


def bundle(tmp_path: Path) -> Path:
    """A bundle as release.yml packs it, without docmill (as the static linux-x86_64 one); see bundled_docmill."""
    b = tmp_path / "bundle"
    b.mkdir()
    shutil.copy(REPO / "install.sh", b / "install.sh")
    shutil.copy(RUST, b / "docrag")
    if (RUST.parent / "libonnxruntime.so.1").is_file():  # the glibc build loads it from beside the binary
        shutil.copy(RUST.parent / "libonnxruntime.so.1", b / "libonnxruntime.so.1")
        shutil.copy(PDFIUM, b / "libpdfium.so")  # and pdfium, as the glibc bundle holds it
    shutil.copytree(REPO / "templates", b / "templates")
    return b


def python_traps(root: Path) -> tuple[Path, Path]:
    """A folder of Python, pip and uv stand-ins that log that they ran and fail, and their log."""
    traps, log = root / "python-traps", root / "python-ran.log"
    if not traps.is_dir():
        traps.mkdir()
        for name in PYTHONS:
            (traps / name).write_text(f'#!/bin/sh\necho "$0 $*" >> "{log}"\nexit 97\n')
            (traps / name).chmod(0o755)
    return traps, log


def install_env(b: Path, env: dict[str, str]) -> dict[str, str]:
    """The environment `run` gives install.sh: Python trapped, a home of its own, and, unless a test supplies its own,
    systemctl and loginctl stand-ins that do nothing, so no test (not even one run against a broken installer) can
    register a service in the real user session."""
    traps, _ = python_traps(b.parent)
    path = f"{traps}{os.pathsep}{env.get('PATH', '')}"
    if "systemd-bin" not in path:
        tools = b.parent / "default-systemd-bin"
        if not tools.is_dir():
            tools.mkdir()
            for name in ("systemctl", "loginctl"):
                (tools / name).write_text('#!/bin/sh\ncase "$*" in *is-active*) echo inactive; exit 3 ;; esac\nexit 0\n')
                (tools / name).chmod(0o755)
            (tools / "sudo").write_text("#!/bin/sh\nexit 1\n")  # never the real sudo: no rules for this user
            (tools / "sudo").chmod(0o755)
        path = f"{tools}{os.pathsep}{path}"
    home = b.parent / "home"  # never the developer's own config or user units
    home.mkdir(exist_ok=True)
    env = {**env, "PATH": path, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    env.setdefault("DOCRAG_SYSTEMD_RUN", str(b.parent))  # booted with systemd, so the stand-in is always asked
    return env


def run(b: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    """Run install.sh, and check that no Python, pip or uv ran."""
    r = subprocess.run([BASH, str(b / "install.sh"), *args], env=install_env(b, env), capture_output=True, text=True,
                       timeout=120, stdin=subprocess.DEVNULL)
    _, log = python_traps(b.parent)
    assert not log.exists(), log.read_text()
    return r


def start(b: Path, args: list[str], env: dict[str, str]) -> subprocess.Popen:
    """install.sh in its own session, to be interrupted."""
    return subprocess.Popen([BASH, str(b / "install.sh"), *args], start_new_session=True, env=install_env(b, env),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def stand_in(tmp_path: Path, name: str, script: str) -> dict[str, str]:
    """A PATH entry with one program replaced by `script` (the real one is $REAL in it)."""
    tools = tmp_path / f"stand-in-{name}"
    tools.mkdir()
    (tools / name).write_text(f"#!/bin/sh\nREAL={shutil.which(name)}\n{script}")
    (tools / name).chmod(0o755)
    return {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}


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


def writer_install(tmp_path: Path, env: dict[str, str], bundled: bool = False) -> tuple[Path, Path, dict[str, str]]:
    """A writer installed as a system service: with the bundle's docmill, or with --docmill and a stand-in."""
    b = bundle(tmp_path)
    env = {k: v for k, v in env.items() if k != "DOCRAG_CONFIG"}
    args = ["--service", "system"]
    if bundled:
        env |= bundled_docmill(tmp_path, b)
    else:
        args += ["--docmill", str(fake_docmill(tmp_path))]
    folder = tmp_path / "docrag"
    r = run(b, [*args, str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    return b, folder, env


def newer(b: Path) -> bytes:
    """The bundle's docrag replaced by a different build of the same version; returns its bytes."""
    data = (b / "docrag").read_bytes() + b"\0"
    (b / "docrag").write_bytes(data)
    return data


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
    """The add command install.sh prints for a writer, run as printed, with Python trapped."""
    traps, log = python_traps(folder.parent)
    r = subprocess.run([BASH, "-c", f"(. {folder}/env.sh && docrag add {source} --vendor acme --tool widget "
                                    f"--version {version})"], env={**env, "PATH": f"{traps}{os.pathsep}{env['PATH']}"},
                       capture_output=True, text=True, timeout=120)
    assert not log.exists(), log.read_text()
    return r


def wait_for(path: Path) -> None:
    for _ in range(400):
        if path.exists():
            return
        time.sleep(0.05)
    pytest.fail(f"{path} never appeared")


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root can write anywhere")
def test_check_lists_root_steps_for_it_and_changes_nothing(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    env = env | bundled_docmill(tmp_path, b)
    tools = tmp_path / "path"  # no curl on PATH for the models, and a package manager to name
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
        assert "sudo dnf install -y curl" in r.stdout
        assert f"sudo install -d -o {me} -g {group} -m 0750 {folder}" in r.stdout
        assert "sudo tee /etc/systemd/system/docrag.service" in r.stdout  # IT gets it all in one request
        assert "Nothing was changed" in r.stdout and not folder.exists()
        assert "python" not in r.stdout.lower() and "pip" not in r.stdout

        (tools / "dnf").rename(tools / "apt-get")  # Debian and Ubuntu
        r = run(b, ["--check", "--service", "system", str(folder)], {**env, "PATH": str(tools)})
        assert "sudo apt-get install -y curl" in r.stdout and "dnf" not in r.stdout

        r = run(b, ["--service", "system", str(folder)], {**env, "PATH": str(tools)})
        assert r.returncode == 1 and "Nothing was installed" in r.stdout and not folder.exists()
    finally:
        parent.chmod(0o755)
    # Writable now, but still no curl: a writer install stops rather than leave a writer without its models.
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
    config = (folder / "docrag.toml").read_text()
    assert "allow_upload = false" in config and "docmill_binary" not in config
    assert not (folder / "bin" / "docmill").exists()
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
        newer(b)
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
    assert "reading and writing" in r.stdout and "Nothing is missing" in r.stdout and not folder.exists()
    assert "python" not in r.stdout.lower() and "pip" not in r.stdout and "pytorch" not in r.stdout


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
    assert not (folder / "bin" / "docrag-ingest").exists() and not (folder / "bin" / "docmill").exists()
    for args, message in ((["--port", "9000"], "installed with --port"),
                          (["--allow-upload"], "installed with --allow-upload"),
                          (["--docmill", str(RUST)], "installed with mode reader")):
        r = run(b, [*args, str(folder)], env)
        assert r.returncode == 1 and message in r.stderr, r.stderr

    r = run(b, ["--reader-only", "--allow-upload", str(tmp_path / "other")], env)
    assert r.returncode == 1 and "needs the writer" in r.stderr
    docmill = fake_docmill(tmp_path)
    upload = tmp_path / "upload"
    assert run(b, ["--allow-upload", "--docmill", str(docmill), "--service", "system", str(upload)], env).returncode == 0
    assert "allow_upload = true" in (upload / "docrag.toml").read_text()
    assert "upload=true\n" in (upload / ".docrag-install").read_text()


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


def test_a_writer_install_without_a_docmill_changes_nothing(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)  # as the static linux-x86_64 bundle: no docmill
    folder = tmp_path / "docrag"
    for args in ([], ["--check"]):
        r = run(b, [*args, "--service", "system", str(folder)], env)
        assert r.returncode == 1 and not folder.exists()
        assert ("The writer converts with docmill, and this bundle has none. Pass your docmill executable with "
                "--docmill PATH, or use the linux-x86_64-glibc bundle, which carries one.") in r.stderr
    r = run(b, ["--no-python", str(folder)], env)  # 0.5.0 test builds' option is gone with Python
    assert r.returncode == 1 and "Unknown option --no-python" in r.stderr and not folder.exists()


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


def test_only_a_first_install_creates_the_store_and_never_over_a_missing_mount(tmp_path: Path, env: dict[str, str]):
    stale = {**env, "DOCRAG_CONFIG": str(tmp_path / "stale.toml")}  # the caller's config never reaches init
    b = bundle(tmp_path)
    folder = tmp_path / "docrag"
    r = run(b, ["--docmill", str(fake_docmill(tmp_path)), "--service", "system", str(folder)], stale)
    assert r.returncode == 0, r.stdout + r.stderr
    store = folder / "store"
    owner = (store / "md/.docrag-owner").read_bytes()
    assert all((store / role).stat().st_mode & 0o007 == 0 for role in ("md", "raw", "archive"))
    assert all((store / role / ".docrag-owner").is_file() for role in ("raw", "archive"))
    assert not (tmp_path / "stale.toml").exists()
    r = run(b, [str(folder)], stale)  # an upgrade leaves a marked store alone
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Add documents (the service also starts on the empty store)" in r.stdout
    assert (store / "md/.docrag-owner").read_bytes() == owner
    (store / "md").rename(tmp_path / "unmounted")  # the store's disk is missing: an empty mount point
    (store / "md").mkdir()
    r = run(b, [str(folder)], stale)
    assert r.returncode == 1 and "holds no docrag store. If the store's disk isn't mounted, mount it" in r.stdout
    assert not list((store / "md").iterdir())
    assert "docrag store" not in (folder / "IT-REQUEST.txt").read_text()


def test_a_failed_first_store_is_reported_as_a_failure_not_for_it(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "docrag"
    docmill = fake_docmill(tmp_path)
    # The store's folder comes out read-only (a read-only share), so docrag init cannot make md, raw and archive.
    readonly = stand_in(tmp_path, "mkdir", '"$REAL" "$@" || exit\nfor a; do case "$a" in */docrag/store) chmod 0500 "$a" ;; esac; done\n')
    r = run(b, ["--docmill", str(docmill), "--service", "system", str(folder)],
            {**env, "PATH": f"{readonly['PATH']}{os.pathsep}{env['PATH']}"})
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"Creating the store in {folder}/store failed: " in r.stdout
    cmd = f"mkdir -p '{folder}/store' && '{folder}/bin/docrag' --config '{folder}/docrag.toml' init"
    assert f"Fix that, then run: {cmd}" in r.stdout
    assert "Creating the store" not in (folder / "IT-REQUEST.txt").read_text() and "Start it" not in r.stdout
    (folder / "store").chmod(0o750)
    retry = run(b, [str(folder)], env)  # a retry never makes the store itself: it cannot tell new from unmounted
    assert retry.returncode == 1 and not (folder / "store" / "md").exists()
    assert f"Only if this is a new store (a first install that stopped early" in retry.stdout and cmd in retry.stdout
    made = subprocess.run([BASH, "-c", cmd], capture_output=True, text=True, env=env)
    assert made.returncode == 0, made.stderr  # the printed command works as printed
    assert run(b, [str(folder)], env).returncode == 0


def test_env_sh_keeps_a_given_config_and_programs_refuse_to_run_from_a_copy(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    show = f'. {folder}/env.sh && echo "config=$DOCRAG_CONFIG tmp=$TMPDIR"'
    bare = {k: v for k, v in path_env.items() if k not in ("DOCRAG_CONFIG", "TMPDIR")}
    out = subprocess.run([BASH, "-c", show], env=bare, capture_output=True, text=True).stdout
    assert out.strip() == f"config={folder}/docrag.toml tmp={folder}/tmp"
    other, job_tmp = tmp_path / "other.toml", tmp_path / "job-tmp"  # a job's own configuration and TMPDIR win
    out = subprocess.run([BASH, "-c", show], env={**bare, "DOCRAG_CONFIG": str(other), "TMPDIR": str(job_tmp)},
                         capture_output=True, text=True).stdout
    assert out.strip() == f"config={other} tmp={job_tmp}"

    copy = tmp_path / "copy"
    shutil.copytree(folder, copy, symlinks=True)
    (copy / "env.sh").unlink()
    r = subprocess.run([BASH, str(copy / "start.sh")], env=path_env, capture_output=True, text=True)
    assert r.returncode == 1 and "belongs to the install in" in r.stderr


def test_any_failed_writer_upgrade_restores_the_working_writer(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env, bundled=True)
    reader, docmill = (folder / "bin" / "docrag").read_bytes(), (folder / "bin" / "docmill").read_bytes()
    models = folder / "bin" / "docling-models"
    new_reader = newer(b)
    (b / "docmill").write_text((b / "docmill").read_text() + "# a newer docmill\n")
    # The models' switch-over fails after the programs moved and the old models were set aside.
    fault = stand_in(tmp_path, "mv", 'case "$1" in */.upgrade/new/docling-models) exit 1 ;; esac\nexec "$REAL" "$@"\n')
    fault_env = {**path_env, "PATH": f"{fault['PATH']}{os.pathsep}{path_env['PATH']}"}
    r = run(b, [str(folder)], fault_env)
    assert r.returncode != 0 and "previous version is still in place" in r.stderr, r.stdout + r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == reader and (folder / "bin" / "docmill").read_bytes() == docmill
    assert (models / "heron.onnx").read_bytes() == b"layout" and not (folder / ".upgrade").exists()

    # A run killed part-way through (no trap ran): the next run puts the kept programs and models back first.
    prev = folder / ".upgrade" / "prev"
    prev.mkdir(parents=True)
    (folder / "bin" / "docrag").rename(prev / "docrag")
    (folder / "bin" / "docrag").write_bytes(b"unfinished")
    models.rename(prev / "docling-models")
    models.mkdir()
    r = run(b, [str(folder)], fault_env)
    assert r.returncode != 0 and "An earlier install stopped part-way" in r.stdout
    assert (folder / "bin" / "docrag").read_bytes() == reader and (models / "heron.onnx").read_bytes() == b"layout"

    r = run(b, [str(folder)], path_env)  # a good upgrade replaces them and leaves nothing behind
    assert r.returncode == 0, r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == new_reader
    assert (folder / "bin" / "docmill").read_text().endswith("# a newer docmill\n")
    assert not (folder / ".upgrade").exists() and not (folder / ".upgrade.done").exists()


def test_upgrades_are_all_or_nothing_even_when_interrupted(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env, bundled=True)
    reader, docmill = (folder / "bin" / "docrag").read_bytes(), (folder / "bin" / "docmill").read_bytes()
    models = folder / "bin" / "docling-models"

    (folder / "bin").chmod(0o500)  # the new reader can't be staged: nothing may change
    try:
        r = run(b, [str(folder)], path_env)
    finally:
        (folder / "bin").chmod(0o750)
    assert r.returncode != 0 and (folder / "bin" / "docrag").read_bytes() == reader

    (models / "heron.onnx").write_bytes(b"damaged")  # so the upgrade downloads the models again
    started = tmp_path / "download-started"
    slow = stand_in(tmp_path, "curl", f'touch "{started}"\nsleep 60\n')
    proc = start(b, [str(folder)], {**path_env, "PATH": f"{slow['PATH']}{os.pathsep}{path_env['PATH']}"})
    wait_for(started)
    os.killpg(proc.pid, signal.SIGTERM)  # Ctrl-C or a closed session in the middle of the download
    _, err = proc.communicate(timeout=30)
    assert proc.returncode != 0 and "previous version is still in place" in err
    assert (models / "heron.onnx").read_bytes() == b"damaged" and not (folder / ".upgrade").exists()
    assert (folder / "bin" / "docrag").read_bytes() == reader and not list((folder / "bin").glob("*.new"))
    assert run(b, [str(folder)], path_env).returncode == 0  # the models are whole again
    assert (models / "heron.onnx").read_bytes() == b"layout"

    # A copy that runs out of space part-way and still exits 0: the staged reader is checked, nothing changes.
    short = stand_in(tmp_path, "cp", 'case "$2" in */.upgrade/new/docrag) head -c 8 "$1" > "$2"; exit 0 ;; esac\n'
                                     'exec "$REAL" "$@"\n')
    newer(b)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{short['PATH']}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == reader

    # The last rename of the switch-over fails: the reader and docmill both go back to the previous version.
    (b / "docmill").write_text((b / "docmill").read_text() + "# a newer docmill\n")
    last = stand_in(tmp_path, "mv", 'case "$3" in */bin/docmill) exit 1 ;; esac\nexec "$REAL" "$@"\n')
    r = run(b, [str(folder)], {**path_env, "PATH": f"{last['PATH']}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == reader, "the new reader must not stay with the old docmill"
    assert (folder / "bin" / "docmill").read_bytes() == docmill and not (folder / ".upgrade").exists()


def test_upgrades_wait_until_docrag_is_stopped(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    tools = tmp_path / "active-systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *is-active*) echo active ;; esac\nexit 0\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho yes\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "service is active. Stop it first (sudo systemctl stop docrag.service)" in r.stderr

    writer = folder / "bin" / "docrag-busy"  # a docrag add (or docrag ingest) still running
    writer.write_text("#!/bin/sh\nsleep 30\n")
    writer.chmod(0o755)
    proc = subprocess.Popen([str(writer)])
    try:
        time.sleep(0.2)
        r = run(b, [str(folder)], path_env)
        assert r.returncode == 1 and f"docrag from {folder} is still running (process {proc.pid})" in r.stderr
    finally:
        proc.kill()
        proc.wait()
    # The shell that starts install.sh may name docrag in its own command line, which is no running docrag.
    r = subprocess.run([BASH, "-c", f'"{folder}/bin/docrag" --version; "{BASH}" "{b}/install.sh" "{folder}"; exit $?'],
                       env=install_env(b, path_env), capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr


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


def test_docrag_ingest_hands_its_add_the_configuration_it_found(tmp_path: Path, env: dict[str, str]):
    work = tmp_path / "work"
    work.mkdir()
    store = tmp_path / "store"
    (work / "docrag.toml").write_text(
        f"allow_upload = true\n[paths]\nmd_dir = {json.dumps(str(store / 'md'))}\n"
        f"raw_dir = {json.dumps(str(store / 'raw'))}\narchive_dir = {json.dumps(str(store / 'archive'))}\n")
    (work / "a.md").write_text("# A\n")
    clean = {k: v for k, v in env.items() if k != "DOCRAG_CONFIG"}
    store.mkdir()
    r = subprocess.run([str(RUST), "init"], cwd=work, env=clean, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    r = subprocess.run([str(RUST), "ingest", "a.md", "--vendor", "v", "--tool", "t", "--version", "1"], cwd=work,
                       env=clean, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr  # found in the working folder, and still passed on to docrag add
    assert list(store.glob("md/**/v1/a.md.zst")) and list(store.glob("raw/**/a.md"))


def test_one_install_at_a_time_and_any_hangup_rolls_back(tmp_path: Path, env: dict[str, str]):
    import fcntl

    b, folder, path_env = writer_install(tmp_path, env, bundled=True)
    reader = (folder / "bin" / "docrag").read_bytes()
    newer(b)
    with open(folder / ".install.lock", "a") as held:  # another install.sh is working on this folder
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = run(b, [str(folder)], path_env)
    assert r.returncode == 1 and "Another install.sh is working on" in r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == reader

    models = folder / "bin" / "docling-models"
    (models / "heron.onnx").write_bytes(b"damaged")
    started = tmp_path / "download-started"
    slow = stand_in(tmp_path, "curl", f'touch "{started}"\nsleep 60\n')
    proc = start(b, [str(folder)], {**path_env, "PATH": f"{slow['PATH']}{os.pathsep}{path_env['PATH']}"})
    wait_for(started)
    os.killpg(proc.pid, signal.SIGHUP)  # the SSH session drops during the download
    _, err = proc.communicate(timeout=30)
    assert proc.returncode != 0 and "previous version is still in place" in err
    assert (folder / "bin" / "docrag").read_bytes() == reader and (models / "heron.onnx").read_bytes() == b"damaged"
    assert not (folder / ".upgrade").exists()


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


def test_reruns_keep_the_service_and_record_and_docmill_may_move(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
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
    assert f'\ndocmill_binary = "{old}"\n' in (dm / "docrag.toml").read_text()
    old.unlink()  # docmill moved
    r = run(b, [str(dm)], path_env)
    assert r.returncode == 1 and "Pass the path to your docmill program" in r.stderr
    r = run(b, ["--docmill", str(new), str(dm)], path_env)
    assert r.returncode == 0 and f'docmill_binary = "{new}"' in r.stdout  # docrag.toml is the owner's to edit
    assert f"docmill={new}" in (dm / ".docrag-install").read_text()
    assert f'docmill_binary = "{old}"' in (dm / "docrag.toml").read_text()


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
    racing = stand_in(tmp_path, "flock", f'sed -i s/upload=false/upload=true/ "{folder}/.docrag-install"\nexec "$REAL" "$@"\n')
    r = run(b, [str(folder)], {**path_env, "PATH": f"{racing['PATH']}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "Another install.sh changed" in r.stderr


def test_cleanup_after_commit_never_restores_and_retries_are_handled(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    committed = (folder / "bin" / "docrag").read_bytes()
    docmill = Path((folder / ".docrag-install").read_text().split("docmill=")[1].splitlines()[0])
    script = docmill.read_bytes()
    # Cut off while deleting a committed transaction: a half-deleted old docrag must never come back.
    for leftover in (folder / ".upgrade", folder / ".upgrade.done"):
        (leftover / "prev").mkdir(parents=True)
        (leftover / "prev" / "docrag").write_bytes(b"the old docrag, half deleted")
        (leftover / "committed").touch()
        if leftover.name == ".upgrade.done":
            (leftover / "committed").unlink()  # the marker may already be gone there
        docmill.unlink()  # this run stops after settling, before it installs anything
        r = run(b, [str(folder)], path_env)
        assert r.returncode != 0 and "is not an executable file" in r.stderr
        assert (folder / "bin" / "docrag").read_bytes() == committed
        assert not leftover.exists() and not (folder / ".upgrade").exists()
        docmill.write_bytes(script)
        docmill.chmod(0o755)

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
    b, folder, path_env = writer_install(tmp_path, env)
    busy = folder / "bin" / "docrag-busy"
    busy.write_text("#!/bin/sh\nsleep 30\n")
    busy.chmod(0o755)
    proc = subprocess.Popen(["bin/docrag-busy"], cwd=folder)  # started with a relative path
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
    fault = stand_in(tmp_path, "touch", 'case "$1" in */.upgrade/committed) exit 1 ;; esac\nexec "$REAL" "$@"\n')
    r = run(b, ["--docmill", str(new), str(dm)], {**path_env, "PATH": f"{fault['PATH']}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr
    assert (dm / ".docrag-install").read_text() == record  # the new path wasn't recorded


def test_kept_files_are_written_whole_and_recovery_comes_before_the_checks(tmp_path: Path, env: dict[str, str]):
    b, folder, path_env = writer_install(tmp_path, env)
    fresh = tmp_path / "fresh"
    failing = stand_in(tmp_path, "chmod", 'case "$2" in */start.sh.install-sh-tmp) exit 1 ;; esac\nexec "$REAL" "$@"\n')
    r = run(b, ["--reader-only", "--service", "system", str(fresh)], {**env, "PATH": f"{failing['PATH']}{os.pathsep}{env['PATH']}"})
    assert r.returncode != 0 and not (fresh / "start.sh").exists()  # never a half-written start.sh
    r = run(b, ["--reader-only", "--service", "system", str(fresh)], env)
    assert r.returncode == 0 and "serve --host" in (fresh / "start.sh").read_text()

    dm = tmp_path / "dm"
    docmill = tmp_path / "docmill"
    docmill.write_text("#!/bin/sh\n")
    docmill.chmod(0o755)
    assert run(b, ["--docmill", str(docmill), "--service", "system", str(dm)], path_env).returncode == 0
    installed = (dm / "bin" / "docrag").read_bytes()
    (dm / ".upgrade" / "prev").mkdir(parents=True)  # an upgrade killed mid-way...
    (dm / "bin" / "docrag").rename(dm / ".upgrade" / "prev" / "docrag")
    (dm / "bin" / "docrag").write_bytes(b"unfinished")
    docmill.unlink()  # ...and then docmill went away
    r = run(b, [str(dm)], path_env)
    assert r.returncode == 1 and "is not an executable file" in r.stderr
    assert (dm / "bin" / "docrag").read_bytes() == installed and not (dm / ".upgrade").exists()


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
    late = stand_in(tmp_path, "flock", f"""f={folder}
mkdir -p "$f/.upgrade/prev" && mv "$f/bin/docrag" "$f/.upgrade/prev/docrag" && printf unfinished > "$f/bin/docrag"
exec "$REAL" "$@"
""")
    r = run(b2, [str(folder)], {**path_env, "PATH": f"{late['PATH']}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 0 and "An earlier install stopped part-way" in r.stdout, r.stdout + r.stderr
    assert (folder / "bin" / "docrag").read_bytes() == (b2 / "docrag").read_bytes()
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
    (folder / ".upgrade" / "prev").mkdir(parents=True)  # an older docrag kept by a stopped upgrade
    (folder / "bin" / "docrag").rename(folder / ".upgrade" / "prev" / "docrag")
    (folder / "bin" / "docrag").write_bytes(b"half new")

    record = (folder / ".docrag-install").read_text()
    (folder / ".docrag-install").write_text("")  # a damaged record: refuse, and touch nothing
    r = run(b, [str(folder)], path_env)
    assert r.returncode == 1 and "is damaged" in r.stderr and (folder / ".upgrade").exists()
    assert (folder / "bin" / "docrag").read_bytes() == b"half new"
    (folder / ".docrag-install").write_text(record)

    copy = tmp_path / "copy"  # a copy of the install: refuse, and touch nothing in it
    shutil.copytree(folder, copy, symlinks=True)
    (copy / ".upgrade.done").mkdir()
    r = run(b, [str(copy)], path_env)
    assert r.returncode == 1 and "is a copy" in r.stderr
    assert (copy / ".upgrade.done").exists() and (copy / ".upgrade").exists()
    assert (copy / "bin" / "docrag").read_bytes() == b"half new"

    tools = tmp_path / "running-systemd-bin"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *is-active*) echo active ;; esac\nexit 0\n')
    (tools / "systemctl").chmod(0o755)
    r = run(b, [str(folder)], {**path_env, "PATH": f"{tools}{os.pathsep}{path_env['PATH']}"})
    assert r.returncode == 1 and "service is active" in r.stderr
    assert (folder / ".upgrade" / "prev" / "docrag").exists()  # nothing swapped under it
    assert (folder / "bin" / "docrag").read_bytes() == b"half new"

    r = run(b, [str(folder)], path_env)  # once stopped, the old docrag comes back, then the upgrade runs
    assert r.returncode == 0 and "An earlier install stopped part-way" in r.stdout, r.stdout + r.stderr
    assert not (folder / ".upgrade").exists() and (folder / "bin" / "docrag").read_bytes() == (b / "docrag").read_bytes()


# --- The writer: docrag itself, converting with docmill ----------------------------------------------------------

def test_writer_install_serves_adds_and_upgrades(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    docmill = fake_docmill(tmp_path)
    folder = tmp_path / "srv" / "docrag"
    port = free_port()
    r = run(b, ["--check", "--docmill", str(docmill), "--service", "system", "--port", str(port), str(folder)], env)
    assert r.returncode == 1 and "Nothing is missing" in r.stdout, r.stdout + r.stderr  # only IT's unit is left
    assert "reading and writing" in r.stdout and "sudo tee /etc/systemd" in r.stdout
    assert "pypi" not in r.stdout and "python" not in r.stdout.lower() and not folder.exists()

    r = run(b, ["--docmill", str(docmill), "--service", "system", "--port", str(port), str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (folder / "venv").exists() and not (folder / "bin" / "docrag-ingest").exists()
    config = (folder / "docrag.toml").read_text()
    for line in (f'docmill_binary = "{docmill}"', "allow_upload = false"):
        assert f"\n{line}" in config, config
    for key in ("ingest_command", "writer", "exporter", "indexer", "converter"):
        assert f"\n{key} " not in config, config  # keys docrag refuses since 0.5.0
    assert "mode=writer\n" in (folder / ".docrag-install").read_text()
    store = folder / "store"
    assert all((store / role / ".docrag-owner").is_file() for role in ("md", "raw", "archive"))
    assert all((store / role).stat().st_mode & 0o007 == 0 for role in ("md", "raw", "archive"))
    assert f"(. {folder}/env.sh && docrag add manual.pdf" in r.stdout
    request = (folder / "IT-REQUEST.txt").read_text()
    assert "sudo tee /etc/systemd/system/docrag.service" in request and "python" not in request.lower()

    serve_once(folder, port, env)  # the service starts on the empty store the install made
    note = tmp_path / "note.html"
    note.write_text("<p>UVLO_THRESHOLD 2.7 V</p>")
    added = writer_add(folder, note, "1", env)
    assert added.returncode == 0, added.stderr

    new_reader = newer(b)  # an upgrade from a newer bundle: same version, different file
    r = run(b, [str(folder)], env)  # a bare re-run keeps the mode and every choice
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("Kept your") == 3 and "reading and writing" in r.stdout
    assert (folder / "bin" / "docrag").read_bytes() == new_reader
    assert (folder / "docrag.toml").read_text() == config
    assert not (folder / ".upgrade").exists() and not (folder / ".upgrade.done").exists()
    assert writer_add(folder, note, "1.1", env).returncode == 0
    grep = subprocess.run([BASH, "-c", f". {folder}/env.sh && docrag grep UVLO_THRESHOLD --all-versions"], env=env,
                          capture_output=True, text=True)
    assert grep.returncode == 0 and "acme/widget/v1/note.md" in grep.stdout and "acme/widget/v1.1/note.md" in grep.stdout, grep
    serve_once(folder, port, env)


def test_writer_choices_are_checked_and_kept(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    docmill = fake_docmill(tmp_path)
    folder = tmp_path / "docrag"
    for args, message in ([[], "this bundle has none. Pass your docmill executable with --docmill"],
                          [["--docmill", str(tmp_path / "missing")], "is not an executable file"]):
        r = run(b, [*args, "--service", "system", str(folder)], env)
        assert r.returncode == 1 and message in r.stderr and not folder.exists(), r.stderr

    assert run(b, ["--docmill", str(docmill), "--service", "system", str(folder)], env).returncode == 0
    for args, message in ((["--reader-only"], "installed with mode writer"),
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
    r = run(b, ["--docmill", str(docmill), str(reader)], env)
    assert r.returncode == 1 and "installed with mode reader" in r.stderr

    record = folder / ".docrag-install"
    record.write_text(record.read_text().replace(f"docmill={moved}", "docmill="))
    r = run(b, [str(folder)], env)
    assert r.returncode == 1 and "is damaged (writer mode without a docmill path)" in r.stderr


def test_writer_installs_a_bundled_docmill_with_the_other_programs(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    env = env | bundled_docmill(tmp_path, b)
    folder = tmp_path / "docrag"
    r = run(b, ["--check", "--service", "system", str(folder)], env)
    assert "Installing gets docmill's models (about 360 MB, 390 MB unpacked) from file://" in r.stdout, r.stdout
    r = run(b, ["--service", "system", str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"Getting docmill's models (about 360 MB, 390 MB unpacked) from {env['DOCRAG_DOCLING_MODELS_URL']}..." in r.stdout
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
    new_reader = newer(b)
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
    assert "Getting docmill's models" not in r.stdout and (models / "heron.onnx").read_bytes() == b"layout"
    assert (folder / "bin" / "docmill").read_text().endswith("# a newer docmill\n")
    assert (folder / "bin" / "docrag").read_bytes() == new_reader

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
    (tmp_path / "own").mkdir()
    own = fake_docmill(tmp_path / "own")  # the operator's docmill takes over; the bundle's old one goes
    r = run(b, ["--docmill", str(own), str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (folder / "bin" / "docmill").exists() and f'Set docmill_binary = "{own}"' in r.stdout


@pytest.mark.parametrize("kind", ["link", "parent"])
def test_writer_refuses_a_models_archive_with_more_than_files(kind, tmp_path: Path, env: dict[str, str]):
    import io
    import tarfile

    b = bundle(tmp_path)
    env = env | bundled_docmill(tmp_path, b)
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
    r = run(b, ["--service", "system", str(folder)], env)
    assert r.returncode != 0 and f"docrag is not installed in {folder} yet" in r.stderr, r.stdout + r.stderr
    assert "previous version" not in r.stderr
    assert not (folder / "bin" / "docling-models").exists() and not (folder / "bin" / "docmill").exists()
    assert not list(folder.rglob("outside.onnx")) and not list(folder.rglob("escape"))


def test_writer_upgrade_prints_a_working_init_for_a_missing_store(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    folder = tmp_path / "docrag"
    docmill = fake_docmill(tmp_path)
    assert run(b, ["--docmill", str(docmill), "--service", "system", str(folder)], env).returncode == 0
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


def test_writer_install_carries_pdfium_for_figure_text(tmp_path: Path, env: dict[str, str]):
    """A glibc install puts the bundle's libpdfium.so beside docrag (installed, upgraded and rolled back with the
    other programs), and the writer reads the words a PDF prints inside its figures from it."""
    import sys

    import zstandard
    from test_figtext_rust import STATIC, figure_pdf
    from test_writer_publish_rust import FAKE

    b = bundle(tmp_path)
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
    env = {k: v for k, v in env.items() if k != "DOCRAG_PDFIUM"}  # only the installed copy
    folder = tmp_path / "docrag"
    r = run(b, ["--docmill", str(docmill), "--service", "system", str(folder)], env)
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
    new_reader = newer(b)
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
    assert (folder / "bin" / "docrag").read_bytes() == new_reader
    assert (folder / "bin" / "libpdfium.so").read_bytes() == PDFIUM.read_bytes()
    assert expected in figure_words("2") or STATIC


# --- Upgrading a 0.4 install: its Python writer goes, the store stays ------------------------------------------

def wrapper_04(folder: Path) -> str:
    """bin/docrag-ingest as 0.4's install.sh wrote it."""
    return f"""#!/usr/bin/env bash
# Runs the writer with the same environment as the service. A configuration passed in (docrag ingest --config,
# or DOCRAG_CONFIG) is kept; otherwise env.sh names this install's own. Without env.sh it would not know its store.
set -eu
here=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd -P)
if [ "$here" != "{folder}" ]; then
  echo "docrag-ingest: this writer belongs to the install in {folder}, not $here (a copy?). Run install.sh for $here instead." >&2
  exit 1
fi
given_config=${{DOCRAG_CONFIG:-}} given_tmp=${{TMPDIR:-}}
. "{folder}/env.sh"
[ -z "$given_config" ] || export DOCRAG_CONFIG="$given_config"
[ -z "$given_tmp" ] || export TMPDIR="$given_tmp"
exec "{folder}/venv/bin/docrag-ingest" "$@"
"""


def toml_04(folder: Path, mode: str, docmill: Path | None, user: str = "") -> str:
    """docrag.toml as 0.4's install.sh wrote it for `mode` (and 0.5.0 test builds for rust), with the owner's `user`
    lines after max_conversions."""
    keys = {"full": [f'ingest_command = ["{folder}/bin/docrag-ingest"]'],
            "docmill": [f'ingest_command = ["{folder}/bin/docrag-ingest"]', 'converter = "docmill"',
                        f'docmill_binary = "{docmill}"'],
            "rust": ['writer = "rust"              # bin/docrag writes the store itself: no Python', 'exporter = "rust"',
                     'indexer = "rust"', 'converter = "docmill"', f'docmill_binary = "{docmill}"']}[mode]
    return "\n".join([
        "# docrag server configuration. Every key is described in share/docs/DEPLOYMENT.md.",
        "allow_upload = false         # true: anyone who can reach the server may add documents (no logins)",
        "search = false               # true once you have built an index: bin/docrag-ingest index",
        "max_conversions = 4          # about 4 GB of RAM each",
        *([user] if user else []),
        *keys,
        "",
        "[paths]                      # relative to this file",
        'md_dir = "store/md"',
        'raw_dir = "store/raw"',
        'archive_dir = "store/archive"',
        "# my own note at the end",
        ""])


def install_04(tmp_path: Path, env: dict[str, str], mode: str = "full", docmill: Path | None = None) -> Path:
    """A folder as 0.4's install.sh left it: its record, an older docrag, the venv with the Python writer, the
    wrapper, env.sh, start.sh, docrag.toml, and a store with one document."""
    folder = tmp_path / "docrag"
    for sub in ("bin", "share", "cache", "tmp"):
        (folder / sub).mkdir(parents=True)
    (folder / "tmp").chmod(0o700)
    (folder / "bin" / "docrag").write_bytes(RUST.read_bytes() + b"\0docrag 0.4.1")
    (folder / "bin" / "docrag").chmod(0o755)
    if mode != "rust":  # 0.5.0 test builds (--no-python) had no venv
        venv = folder / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "lib" / "python3.12" / "site-packages" / "docrag_ingest").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\nversion = 3.12.3\n")
        (venv / "bin" / "python").symlink_to("/usr/bin/python3.12")
        (venv / "bin" / "docrag-ingest").write_text(f"#!{venv}/bin/python\nfrom docrag_ingest.cli import main\nmain()\n")
        (venv / "bin" / "docrag-ingest").chmod(0o755)
        (venv / "lib" / "python3.12" / "site-packages" / "docrag_ingest" / "__init__.py").write_text('__version__ = "0.4.1"\n')
        (folder / "bin" / "docrag-ingest").write_text(wrapper_04(folder))
        (folder / "bin" / "docrag-ingest").chmod(0o755)
    (folder / "env.sh").write_text(
        "# Environment for the docrag service and for bin/docrag-ingest. Edit freely; install.sh keeps it.\n"
        f'export DOCRAG_CONFIG="${{DOCRAG_CONFIG:-{folder}/docrag.toml}}"\nexport PATH="{folder}/bin:$PATH"\n'
        f'export TMPDIR="${{TMPDIR:-{folder}/tmp}}"\numask 027\n')
    (folder / "env.sh").chmod(0o600)
    (folder / "start.sh").write_text(
        f'#!/usr/bin/env bash\nset -eu\nunset DOCRAG_CONFIG TMPDIR\n. "{folder}/env.sh"\ncd "{folder}"\n'
        f'exec "{folder}/bin/docrag" serve --host 127.0.0.1 --port 8321\n')
    (folder / "start.sh").chmod(0o750)
    (folder / "docrag.toml").write_text(toml_04(folder, mode, docmill, user="max_upload_mb = 2048         # mine"))
    (folder / "docrag.toml").chmod(0o640)
    (folder / ".docrag-install").write_text(f"folder={folder}\nmode={mode}\nhost=127.0.0.1\nport=8321\n"
                                            f"service=system\ndocmill={docmill or ''}\nupload=false\n")
    store = folder / "store"
    store.mkdir()
    made = subprocess.run([str(RUST), "init", "--md", str(store / "md"), "--raw", str(store / "raw"), "--archive",
                           str(store / "archive")], env=env, capture_output=True, text=True)
    assert made.returncode == 0, made.stderr
    note = tmp_path / "manual.md"
    note.write_text("# Manual\n\nUVLO_THRESHOLD 2.7 V\n")
    assert add(store, [note], tmp_path, env).returncode == 0
    return folder


def snapshot(root: Path) -> dict[str, tuple[int, bytes | str | None]]:
    """Every entry under root: mode and contents (a link's target; None for a folder)."""
    out = {}
    for p in sorted(root.rglob("*")):
        mode = p.lstat().st_mode
        out[p.relative_to(root).as_posix()] = (mode, os.readlink(p) if p.is_symlink() else
                                               None if p.is_dir() else p.read_bytes())
    return out


@pytest.mark.parametrize("mode, docmill_from", [("full", "bundle"), ("full", "option"), ("docmill", "record"),
                                                ("rust", "record")])
def test_a_0_4_install_upgrades_to_the_one_program(mode, docmill_from, tmp_path: Path, env: dict[str, str]):
    """0.4 with Docling (full) upgraded from the glibc bundle (its docmill) or the static one (--docmill), 0.4 with
    --docmill, and 0.5.0 test builds (rust): the Python writer install.sh made goes, the lines it wrote in
    docrag.toml go, docmill_binary comes in, and the store and the owner's edits stay byte for byte."""
    b = bundle(tmp_path)
    env = {k: v for k, v in env.items() if k != "DOCRAG_CONFIG"}
    args = []
    own = fake_docmill(tmp_path)
    if docmill_from == "bundle":
        (tmp_path / "b").mkdir()
        env |= bundled_docmill(tmp_path / "b", b)
    folder = install_04(tmp_path, env, mode, own if docmill_from == "record" else None)
    if docmill_from == "option":
        args = ["--docmill", str(own)]
    docmill = folder / "bin" / "docmill" if docmill_from == "bundle" else own
    store, config = snapshot(folder / "store"), (folder / "docrag.toml").read_text()
    env_sh, start_sh = (folder / "env.sh").read_text(), (folder / "start.sh").read_text()

    r = run(b, ["--check", *args, str(folder)], env)
    assert "reading and writing" in r.stdout and "Nothing is missing" in r.stdout, r.stdout + r.stderr
    assert "python" not in r.stdout.lower() and "kept" not in r.stdout
    r = run(b, [*args, str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (folder / "venv").exists() and not (folder / "bin" / "docrag-ingest").exists()
    assert "was kept" not in r.stdout and "docmill is now" not in r.stdout
    want = config.replace("# true once you have built an index: bin/docrag-ingest index",
                          "# true once you have built an index: bin/docrag index")
    for line in (f'ingest_command = ["{folder}/bin/docrag-ingest"]\n', 'converter = "docmill"\n',
                 'writer = "rust"              # bin/docrag writes the store itself: no Python\n',
                 'exporter = "rust"\n', 'indexer = "rust"\n'):
        want = want.replace(line, "")
    if mode == "full":
        want = want.replace("\n[paths]", f'\ndocmill_binary = "{docmill}"\n\n[paths]')
    assert (folder / "docrag.toml").read_text() == want
    assert (folder / "docrag.toml").stat().st_mode & 0o777 == 0o640
    assert f"mode=writer\n" in (folder / ".docrag-install").read_text()
    assert f"docmill={docmill}\n" in (folder / ".docrag-install").read_text()
    assert snapshot(folder / "store") == store
    assert (folder / "env.sh").read_text() == env_sh.replace(  # only the first line, which named the 0.4 writer
        "# Environment for the docrag service and for bin/docrag-ingest. Edit",
        "# Environment for the docrag service and for docrag in your shell. Edit")
    assert (folder / "env.sh").stat().st_mode & 0o777 == 0o600 and (folder / "start.sh").read_text() == start_sh
    assert (folder / "bin" / "docrag").read_bytes() == (b / "docrag").read_bytes()
    assert not (folder / ".upgrade").exists() and not (folder / ".upgrade.done").exists()

    note = tmp_path / "note.html"  # docrag accepts the upgraded docrag.toml and adds with its docmill
    note.write_text("<p>UVLO_THRESHOLD 2.7 V</p>")
    added = writer_add(folder, note, "2", env)
    assert added.returncode == 0, added.stderr
    grep = subprocess.run([BASH, "-c", f". {folder}/env.sh && docrag grep UVLO_THRESHOLD --all-versions"], env=env,
                          capture_output=True, text=True)
    assert "acme/widget/v1.0/manual.md" in grep.stdout and "acme/widget/v2/note.md" in grep.stdout, grep
    r = run(b, [*args, str(folder)], env)  # a re-run changes nothing more
    assert r.returncode == 0 and (folder / "docrag.toml").read_text() == want, r.stdout + r.stderr


def test_a_0_4_writer_install_sh_did_not_make_is_kept(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    env = {k: v for k, v in env.items() if k != "DOCRAG_CONFIG"}
    docmill = fake_docmill(tmp_path)
    folder = install_04(tmp_path, env, "docmill", docmill)
    (folder / "venv" / "pyvenv.cfg").unlink()  # not a venv install.sh made
    (folder / "bin" / "docrag-ingest").write_text("#!/bin/sh\nexec /opt/our-writer/docrag-ingest \"$@\"\n")
    with (folder / "docrag.toml").open("a") as f:
        f.write('exporter = "python"\n')  # the owner's own line, which docrag refuses
    config = (folder / "docrag.toml").read_text()
    r = run(b, [str(folder)], env)  # a server that could not start is never switched in
    assert r.returncode == 1 and "docrag.toml: Remove exporter from" in r.stderr, r.stdout + r.stderr
    assert "previous version is still in place" in r.stderr and (folder / "docrag.toml").read_text() == config
    assert b"docrag 0.4.1" in (folder / "bin" / "docrag").read_bytes()[-20:]
    (folder / "docrag.toml").write_text(config.replace('exporter = "python"\n', ""))
    venv, wrapper = snapshot(folder / "venv"), (folder / "bin" / "docrag-ingest").read_bytes()
    r = run(b, [str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert snapshot(folder / "venv") == venv and (folder / "bin" / "docrag-ingest").read_bytes() == wrapper
    assert f"{folder}/venv was kept: install.sh did not make it" in r.stdout
    assert f"{folder}/bin/docrag-ingest was kept: install.sh did not write it" in r.stdout
    config = (folder / "docrag.toml").read_text()
    assert "ingest_command" not in config and 'converter = "docmill"' not in config
    assert f'docmill_binary = "{docmill}"' in config
    r = run(b, [str(folder)], env)  # later runs are a 0.5 writer's: no notes about 0.4 any more
    assert r.returncode == 0 and "was kept" not in r.stdout


def test_a_failed_0_4_upgrade_puts_the_python_writer_back_exactly(tmp_path: Path, env: dict[str, str]):
    b = bundle(tmp_path)
    env = {k: v for k, v in env.items() if k != "DOCRAG_CONFIG"}
    folder = install_04(tmp_path, env)
    docmill = fake_docmill(tmp_path)
    kept = ("venv", "bin/docrag-ingest", "bin/docrag", "docrag.toml", "env.sh", ".docrag-install", "store")

    def state() -> dict:
        return {name: snapshot(folder / name) if (folder / name).is_dir() else
                ((folder / name).stat().st_mode, (folder / name).read_bytes()) for name in kept}

    before = state()
    busy = folder / "venv" / "bin" / "busy"  # the 0.4 writer still running: refused before anything changes
    busy.write_text("#!/bin/sh\nsleep 30\n")
    busy.chmod(0o755)
    proc = subprocess.Popen([str(busy)])
    try:
        time.sleep(0.2)
        r = run(b, ["--docmill", str(docmill), str(folder)], env)
        assert r.returncode == 1 and "is still running" in r.stderr and "0.4 docrag-ingest" in r.stderr
    finally:
        proc.kill()
        proc.wait()
    busy.unlink()
    assert state() == before

    # The commit marker can't be written: everything has switched over by then, and everything goes back.
    fault = stand_in(tmp_path, "touch", 'case "$1" in */.upgrade/committed) exit 1 ;; esac\nexec "$REAL" "$@"\n')
    r = run(b, ["--docmill", str(docmill), str(folder)], {**env, "PATH": f"{fault['PATH']}{os.pathsep}{env['PATH']}"})
    assert r.returncode != 0 and "previous version is still in place" in r.stderr, r.stdout + r.stderr
    assert state() == before and not (folder / ".upgrade").exists()

    # Killed at the same point (no trap runs): the next run puts it all back before anything else.
    (tmp_path / "killing").mkdir()
    kill = stand_in(tmp_path / "killing", "touch",
                    'case "$1" in */.upgrade/committed) kill -KILL "$PPID"; exit 1 ;; esac\nexec "$REAL" "$@"\n')
    r = run(b, ["--docmill", str(docmill), str(folder)], {**env, "PATH": f"{kill['PATH']}{os.pathsep}{env['PATH']}"})
    assert r.returncode != 0 and (folder / ".upgrade").exists() and not (folder / "venv").exists()
    r = run(b, ["--docmill", str(docmill), str(folder)], env)
    assert "An earlier install stopped part-way; put the previous version back." in r.stdout, r.stdout + r.stderr
    assert r.returncode == 1 and "Run this again" in r.stderr  # it read the interrupted run's record first
    assert state() == before and not (folder / ".upgrade").exists()

    r = run(b, ["--docmill", str(docmill), str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (folder / "venv").exists() and not (folder / "bin" / "docrag-ingest").exists()
    assert snapshot(folder / "store") == before["store"]


def test_a_0_4_reader_gets_its_search_comment_and_env_sh_line_updated(tmp_path: Path, env: dict[str, str]):
    """A 0.4 reader's kept files named docrag-ingest in two comments install.sh wrote; an upgrade updates just those."""
    b = bundle(tmp_path)
    folder = tmp_path / "docrag"
    assert run(b, ["--reader-only", "--service", "system", str(folder)], env).returncode == 0
    toml, env_sh = folder / "docrag.toml", folder / "env.sh"
    old_toml = "\n".join("search = true                # true once the writer's host has built an index (docrag-ingest index)"
                         if line.startswith("search =") else line for line in toml.read_text().split("\n"))
    toml.write_text(old_toml)
    old_env = "# Environment for the docrag service and for bin/docrag-ingest. Edit freely; install.sh keeps it.\n# mine\n"
    env_sh.write_text(old_env)
    r = run(b, [str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert toml.read_text() == old_toml.replace("(docrag-ingest index)", "(docrag index)")
    assert env_sh.read_text() == old_env.replace("for bin/docrag-ingest.", "for docrag in your shell.")
    assert env_sh.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failure", ["offline", "truncated"])
def test_a_first_install_that_fails_on_the_models_can_be_retried(failure, tmp_path: Path, env: dict[str, str]):
    """A first install that stops while getting the models installed nothing, says so, and a retry with the models
    (as its message advises) finishes it: programs, models and the store, as if the first run had worked."""
    b = bundle(tmp_path)
    good = env | bundled_docmill(tmp_path, b)
    if failure == "offline":
        bad = good | {"DOCRAG_DOCLING_MODELS_URL": (tmp_path / "nowhere.tar.gz").as_uri()}
    else:
        cut = tmp_path / "cut.tar.gz"
        cut.write_bytes(Path(good["DOCRAG_DOCLING_MODELS_URL"].removeprefix("file://")).read_bytes()[:40])
        bad = good | {"DOCRAG_DOCLING_MODELS_URL": cut.as_uri()}
    folder = tmp_path / "docrag"
    r = run(b, ["--service", "system", str(folder)], bad)
    assert r.returncode != 0, r.stdout + r.stderr
    assert f"the install did not finish, so docrag is not installed in {folder} yet" in r.stderr
    assert "previous version" not in r.stderr
    assert not (folder / "bin" / "docrag").exists() and not (folder / "bin" / "docmill").exists()
    assert "finished=no\n" in (folder / ".docrag-install").read_text()

    for args in (["--check"], []):  # the bundle's docmill, recorded but not yet installed, is no reason to refuse
        r = run(b, [*args, str(folder)], bad)
        assert "is not an executable file" not in r.stderr and r.returncode != 0, r.stdout + r.stderr
    assert "reading and writing" in run(b, ["--check", str(folder)], good).stdout

    r = run(b, [str(folder)], good)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (folder / "bin" / "docmill").read_bytes() == (b / "docmill").read_bytes()
    assert (folder / "bin" / "docling-models" / "heron.onnx").read_bytes() == b"layout"
    assert (folder / "store" / "md" / ".docrag-owner").is_file() and "Add documents" in r.stdout
    assert "finished" not in (folder / ".docrag-install").read_text()
    assert f"docmill={folder}/bin/docmill\n" in (folder / ".docrag-install").read_text()
    note = tmp_path / "note.html"
    note.write_text("<p>x</p>")
    assert writer_add(folder, note, "1", good).returncode == 0
    (folder / "store" / "md").rename(tmp_path / "unmounted")  # finished now: a later run never makes the store
    (folder / "store" / "md").mkdir()
    r = run(b, [str(folder)], good)
    assert r.returncode == 1 and "holds no docrag store" in r.stdout and not list((folder / "store" / "md").iterdir())


def test_a_writer_without_a_host_font_gets_it_from_it_as_advice(tmp_path: Path, env: dict[str, str]):
    """docling-parse draws text a PDF doesn't embed with a host font: with none where it looks, the writer's --check
    and IT-REQUEST.txt name the package, without failing --check or the install. A reader converts nothing."""
    b = bundle(tmp_path)
    tools = tmp_path / "systemd-bin"  # a user service that needs nothing from IT, and dnf as the package manager
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\ncase "$*" in *is-active*) echo inactive; exit 3 ;; *" cat "*) exit 1 ;; esac\nexit 0\n')
    (tools / "loginctl").write_text("#!/bin/sh\necho yes\n")
    (tools / "dnf").write_text("#!/bin/sh\nexit 0\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    no_fonts = tmp_path / "no-fonts"
    no_fonts.mkdir()
    base = {k: v for k, v in env.items() if k not in ("XDG_DATA_HOME", "DOCLING_PARSE_FALLBACK_FONT")}
    base |= {"PATH": f"{tools}{os.pathsep}{env['PATH']}", "DOCRAG_FONT_DIRS": str(no_fonts)}
    docmill = fake_docmill(tmp_path)
    folder = tmp_path / "docrag"
    package = "sudo dnf install -y dejavu-sans-fonts"

    r = run(b, ["--check", "--docmill", str(docmill), str(folder)], base)
    assert r.returncode == 0, r.stdout + r.stderr  # advice: the writer runs without a font
    assert "Nothing is missing" in r.stdout and f"Commands for IT, in order:\n  {package}\n" in r.stdout
    assert "No font is installed where docmill looks" in r.stdout and f"IT can install one: {package}" in r.stdout
    assert package not in run(b, ["--check", "--reader-only", str(folder)], base).stdout

    fonts = tmp_path / "fonts-here"  # where docling-parse looks: its fixed distro paths are under these folders
    (fonts / "truetype" / "dejavu").mkdir(parents=True)
    font = fonts / "truetype" / "dejavu" / "DejaVuSans.ttf"
    font.write_bytes(b"\0\1\0\0")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "LiberationSans-Regular.ttf").symlink_to(font)
    xdg = tmp_path / "xdg"
    (xdg / "fonts").mkdir(parents=True)
    (xdg / "fonts" / "any.ttc").write_bytes(b"x")
    home_fonts = b.parent / "home" / ".fonts"  # the home install.sh runs with
    for found in ({"DOCLING_PARSE_FALLBACK_FONT": str(font)}, {"DOCRAG_FONT_DIRS": f"{no_fonts} {fonts}"},
                  {"DOCRAG_FONT_DIRS": str(linked)}, {"XDG_DATA_HOME": str(xdg)}, "home"):
        if found == "home":
            home_fonts.mkdir(parents=True)
            (home_fonts / "Mine.OTF").write_bytes(b"x")
            found = {}
        r = run(b, ["--check", "--docmill", str(docmill), str(folder)], base | found)
        assert r.returncode == 0 and "dejavu" not in r.stdout and "No font" not in r.stdout, (found, r.stdout)
    shutil.rmtree(home_fonts)

    r = run(b, ["--docmill", str(docmill), str(folder)], base)
    assert r.returncode == 0 and "Start it" in r.stdout, r.stdout + r.stderr
    request = (folder / "IT-REQUEST.txt").read_text()
    assert f"  {package}\n" in request and "No font is installed where docmill looks" in request
