"""Release gates use the same metadata as installed clients."""
import json
import os
import subprocess
import tomllib

import yaml

from conftest import PDFIUM, REPO, RUST

# Versions move together (AGENTS.md rule 7): Cargo.toml leads.
__version__ = tomllib.loads((REPO / "Cargo.toml").read_text())["package"]["version"]


def test_release_versions(tmp_path, env):
    assert json.loads((REPO / "plugin/.claude-plugin/plugin.json").read_text())["version"] == __version__
    assert json.loads((REPO / ".claude-plugin/marketplace.json").read_text())["plugins"][0]["version"] == __version__
    assert subprocess.check_output([RUST, "--version"], cwd=tmp_path, env=env, text=True).split()[-1] == __version__
    for gone in ("src/docrag_ingest", "constraints.txt"):  # docrag has no Python
        assert not (REPO / gone).exists()
    # The tests' environment only: never built or installed, and with requires-python so that uv on a newer Python
    # does not rewrite uv.lock (CI uses 3.12).
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text())
    assert pyproject["tool"]["uv"]["package"] is False
    assert pyproject["project"]["requires-python"] == ">=3.12"
    assert '\nrequires-python = ">=3.12"\n' in (REPO / "uv.lock").read_text()
    if os.getenv("GITHUB_REF_TYPE") == "tag":
        assert os.environ["GITHUB_REF_NAME"] == "v" + __version__
        assert not __version__.endswith("-dev"), "Tag a release version, not a development one."


def test_static_server_cannot_advertise_onnx(tmp_path, env):
    static = os.getenv("CI_STATIC") == "true"
    from conftest import Server, add, write_cfg
    src = tmp_path / "x.md"
    src.write_text("abc")
    assert add(tmp_path, [src], tmp_path, env, extra=["--index"]).returncode == 0
    idx = next((tmp_path / "md").rglob(".docrag-index"))
    meta = json.loads((idx / "meta.json").read_bytes())
    meta.update(model="bge-small-en-v1.5" if static else "unavailable", dim=384)
    import hashlib
    vectors = bytes(384 * 4)
    meta["vectors_sha256"] = hashlib.sha256(vectors).hexdigest()
    (idx / "vectors.f32").write_bytes(vectors)
    (idx / "meta.json").write_text(json.dumps(meta))
    server = Server(write_cfg(tmp_path, md=tmp_path / "md", search=True), dict(env, DOCRAG_EMBED_MODEL=meta["model"]))
    try:
        assert server.get("/v1/health")[1]["search"] is False
        status, result = server.post("/v1/search", {"query": "abc"})
        assert status >= 400 and result["error"] and "hits" not in result
    finally:
        server.stop()


def test_lockfile_and_docs_name_one_program():
    assert __version__ == "0.5.1"
    packages = tomllib.loads((REPO / "Cargo.lock").read_text(encoding="utf-8"))["package"]
    assert [p["version"] for p in packages if p["name"] == "docrag"] == [__version__]
    for path in ("README.md", "docs/DEPLOYMENT.md", "docs/USER_GUIDE.md", "docrag.toml", ".github/workflows/release.yml"):
        text = (REPO / path).read_text(encoding="utf-8")
        assert "pip install" not in text, path
        # release.yml names docrag-ingest only to check an upgrade removed it.
        assert "docrag-ingest" not in text or path.endswith("release.yml"), path


def test_release_guidance_and_eval_privacy():
    import re

    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "BENCHMARK_REPORT.md" in readme
    # The checksum example names this release's bundle.
    assert f"$file = 'docrag-{__version__.removesuffix('-dev')}-windows-x86_64.zip'" in readme
    # The example config names none of the keys docrag refuses since 0.5.0.
    example = (REPO / "docrag.toml").read_text(encoding="utf-8")
    assert "development" not in example
    assert not re.search(r"^#? ?(writer|ingest_command|converter|exporter|indexer) *=", example, re.M)
    series = __version__.rsplit(".", 1)[0]  # patch releases keep their series' benchmark
    if not __version__.endswith("-dev"):  # a development stream is benchmarked before its release
        assert f"v{series}." in (REPO / "BENCHMARK_REPORT.md").read_text(encoding="utf-8")
    for file in (REPO / "eval").glob("*.json"):
        assert not re.search(r"(?i)(?:/(?:home|users)/|[a-z]:[\\/]+users[\\/]+)", file.read_text(encoding="utf-8"))


def test_published_upgrade_options(tmp_path, env):
    import sys
    from conftest import docrag, ingest

    (tmp_path / "CHANGELOG.md").write_bytes((REPO / "CHANGELOG.md").read_bytes())
    # The upgrade options were published with 0.4.0.
    notes = subprocess.check_output([sys.executable, REPO / "scripts/release_notes.py", "0.4.0", "2026-12-12"],
                                    cwd=tmp_path, env=env, text=True)
    help_text = docrag(["grep", "--help"], tmp_path, env).stdout
    for option in ("--unscoped", "--with-supplemental", "-e"):
        assert option in notes and option in help_text
    assert "PATHS" in help_text
    for key in ("max_archive_files", "max_unpacked_gb", "warn_unscoped_docs"):
        assert key in notes
    assert "clean-stages" in notes and ".stage-*" in notes
    assert ingest(["clean-stages", "--help"], tmp_path, env).returncode == 0


def test_scale_generator(tmp_path, env):
    import sys
    from conftest import docrag

    folder = tmp_path / "scale"
    subprocess.run([sys.executable, REPO / "scripts/gen_scale_store.py", folder, "2", "--categories", "3",
                    "--vendors", "2"], cwd=tmp_path, env=env, check=True)
    rows = json.loads(docrag(["sources", "--json"], folder, env).stdout)
    assert [row["docs"] for row in rows] == [2, 2, 2]
    hit = docrag(["search", "voltage", "/cat02"], folder, env)
    assert not hit.returncode and "cat02/v/t/v1/vendor" in hit.stdout and "cat01" not in hit.stdout


def test_shipped_config_disables_search_and_upload(tmp_path, env):
    from conftest import docrag

    config = (REPO / "docrag.toml").read_bytes()
    (tmp_path / "docrag.toml").write_bytes(config)
    (tmp_path / tomllib.loads(config.decode())["paths"]["md_dir"]).mkdir(parents=True)
    source = tmp_path / "manual.md"
    source.write_text("test")
    result = docrag(["ingest", str(source), "--vendor", "a", "--tool", "b", "--version", "1"], tmp_path, env)
    assert result.returncode == 1 and "allow_upload" in result.stderr
    result = docrag(["search", "test"], tmp_path, env)
    assert result.returncode == 1 and "search" in result.stderr.lower()


def test_bundle_gates_and_fixture():
    import re
    import pypdfium2

    jobs = yaml.safe_load((REPO / ".github/workflows/release.yml").read_text())["jobs"]
    assert set(jobs["bundle"]["needs"]) == {"tests", "docmill", "docling-models"}
    assert jobs["release"]["needs"] == ["bundle", "docling-models"]
    assert "if" not in jobs["release"]  # every run checks the checksums and notes; only a tag publishes
    checks, publish = [step for step in jobs["release"]["steps"] if "name" in step]
    assert "sha256sum -c SHA256SUMS" in checks["run"] and "if" not in checks
    assert publish["if"] == "github.ref_type == 'tag'" and "gh release create" in publish["run"]
    tag_check = next(step for step in jobs["tests"]["steps"] if "Cargo.toml" in step.get("name", ""))
    assert tag_check["if"] == "github.ref_type == 'tag'" and 'v$version' in tag_check["run"]
    steps = jobs["tests"]["steps"]
    assert any(step.get("with", {}).get("components") == "clippy" for step in steps)
    lint, = [step["run"] for step in steps if step.get("run", "").startswith("cargo clippy")]
    assert "--all-targets" in lint and "matrix.static && '--no-default-features'" in lint
    assert lint.endswith("-- -D warnings")
    matrix = jobs["tests"]["strategy"]["matrix"]
    assert matrix == {"static": [False, True]}  # both Rust feature sets; the tests' one Python
    targets = jobs["bundle"]["strategy"]["matrix"]["include"]
    assert {t["platform"]: (t["os"], t["features"]) for t in targets} == {
        "windows-x86_64": ("windows-latest", ""), "linux-x86_64": ("ubuntu-24.04", "--no-default-features"),
        "linux-x86_64-glibc": ("ubuntu-latest", "")}
    glibc, = [t for t in targets if "container" in t]
    # Built on the oldest supported glibc, from a pinned image, against a checksummed ONNX Runtime shared library.
    assert re.fullmatch(r"docker\.io/rockylinux/rockylinux:9@sha256:[0-9a-f]{64}", glibc["container"])
    assert jobs["bundle"]["container"] == "${{ matrix.container }}"
    ort, = [s["run"] for s in jobs["bundle"]["steps"] if "ORT_LIB_LOCATION=" in s.get("run", "")]
    assert "sha256sum -c" in ort and "onnxruntime-linux-x64-1.31.0.tgz" in ort and "rpath,$ORIGIN" in ort
    # pdfium ships beside docrag in the Windows and glibc bundles: the library of the very pypdfium2 wheel uv.lock
    # pins (same URL and SHA-256), the one the tests run with.
    pdfium, = [s for s in jobs["bundle"]["steps"] if "PDFIUM_LIB=" in s.get("run", "")]
    assert pdfium["if"] == "matrix.pdfium" and "sha256sum -c" in pdfium["run"]
    lock = (REPO / "uv.lock").read_text()
    pinned = re.search(r'name = "pypdfium2"\nversion = "([^"]+)"', lock).group(1)
    assert {t["platform"] for t in targets if "pdfium" in t} == {"windows-x86_64", "linux-x86_64-glibc"}
    for t in targets:
        if "pdfium" in t:
            assert f'{{ url = "{t["pdfium"]}", hash = "sha256:{t["pdfium_sha256"]}"' in lock
            assert f"/pypdfium2-{pinned}-" in t["pdfium"]
    assert pinned == "5.15.2"  # the version smoke_bundle.py checks the notices for
    bundle_runs = "\n".join(step.get("run", "") for step in jobs["bundle"]["steps"])
    assert bundle_runs.count('cp "$PDFIUM_LIB"') == 2  # beside the tested binary, and into the bundle
    for job in jobs.values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])
                if step["uses"].startswith("dtolnay/rust-toolchain@"):
                    assert step["with"]["toolchain"] == "1.93.1"
    commands = {job: "\n".join(step.get("run", "") for step in data["steps"]) for job, data in jobs.items()}
    for job in ("tests", "bundle"):
        assert commands[job].index("cargo build") < commands[job].index("pytest tests -q")
    assert "production-pdf" not in jobs  # Docling's Python pipeline left with the Python writer
    assert commands["bundle"].index("bundle_notices.py") < commands["bundle"].index("scripts/smoke_bundle.py")
    assert 'scripts/release_notes.py "$ver" "$tag_date" "$d/CHANGELOG.md"' in commands["bundle"]
    assert commands["release"].index("scripts/release_notes.py") < commands["release"].index("--notes-file notes.md")
    pdf = pypdfium2.PdfDocument(REPO / "tests/fixtures/stations.pdf")
    try:
        assert len(pdf) and pdf[0].get_width() > 0
    finally:
        pdf.close()


def test_every_bundle_is_smoke_tested_and_installed_without_python():
    """One bundle per platform, with no Python in it: each extracted archive converts a PDF, a Word document and
    Markdown with an image and reads them back, searching where the bundle can; install.sh installs it on Linux
    with every Python trapped."""
    steps = yaml.safe_load((REPO / ".github/workflows/release.yml").read_text())["jobs"]["bundle"]["steps"]
    run = {step.get("name", ""): step.get("run", "") for step in steps}
    assemble = run["Assemble one folder with everything"]
    assert "python/" not in assemble and ".whl" not in assemble and "no-python" not in "\n".join(run.values())
    assert 'cp "$PDFIUM_LIB" "$d/"' in assemble
    smoke = next(r for n, r in run.items() if n.startswith("Test each extracted bundle"))
    assert 'dist/"$BUNDLE".*' in smoke and "scripts/smoke_bundle.py --docmill" in smoke
    assert "--docx ../../pump.docx --figures ../../figures" in smoke
    assert "sha256sum -c --quiet ../docling-models.sums" in smoke  # the bundle's docmill, with the release's models
    assert "docmill-build/docmill" in smoke  # the static bundle borrows the glibc build
    install = next(r for n, r in run.items() if n.startswith("Install a server with install.sh"))
    for needed in ("python-traps", '"${as[@]}" "${nopy[@]}" ./install.sh', "/v1/search", "add 1.1", "stations.pdf",
                   'cmp libpdfium.so "$f/bin/libpdfium.so"', "DOCRAG_DOCLING_MODELS_URL=file://"):
        assert needed in install
    names = list(run)
    assert names.index(next(n for n in names if n.startswith("Test each extracted bundle"))) \
        < names.index(next(n for n in names if n.startswith("Install a server with install.sh")))
    script = (REPO / "scripts/smoke_bundle.py").read_text(encoding="utf-8")
    for needed in ('"add"', '"read"', '"grep"', '"search"', '"image"', "stations.pdf", "args.docx", "![Pinout]"):
        assert needed in script


def test_production_guidance():
    deploy = (REPO / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    client = tomllib.loads(deploy.split("named `notes-upload.toml`")[1].split("```toml")[1].split("```")[0])
    assert client == {"mode": "remote", "server_url": "http://docs-server:8321", "allow_upload": True}
    assert "docrag --config notes-upload.toml ingest" in deploy
    for phrase in ("Sites.Selected", "offline_access", ".sharepoint_tokens-", "0600"):
        assert phrase in deploy


def test_native_bundle_checks(monkeypatch, tmp_path):
    import runpy

    notice = runpy.run_path(str(REPO / "scripts/bundle_notices.py"))
    # The collector needs an Apache dependency even in this isolated fixture.
    with_apache = "example v1|Apache-2.0"
    pkg = tmp_path / "registry/src/registry/example-1"
    pkg.mkdir(parents=True)
    metadata = json.dumps({"packages": [{"name": "example", "version": "1", "manifest_path": str(pkg / "Cargo.toml")}]})
    monkeypatch.setattr(subprocess, "check_output", lambda cmd, **kw: with_apache if cmd[1] == "tree" else metadata)
    (pkg / "LICENSE").write_text("Apache License END OF TERMS AND CONDITIONS")
    linux = notice["collect"]("x86_64-unknown-linux-musl", [])
    assert "Rich Felker" in linux and "Permission is hereby granted" in linux
    assert "Rich Felker" not in notice["collect"]("x86_64-pc-windows-msvc", [])


def test_release_target_notices(tmp_path, monkeypatch):
    import runpy
    import zipfile

    monkeypatch.chdir(REPO)
    collect = runpy.run_path(str(REPO / "scripts/bundle_notices.py"))["collect"]
    # Only the separately downloaded native wheel is a fixture. Cargo reads
    # the actual locked packages and their license files for both bundles.
    wheel = tmp_path / "onnxruntime-1.31.0-fixture.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name in ("LICENSE", "ThirdPartyNotices.txt"):
            archive.writestr("onnxruntime/" + name, "native fixture")
    for target, flags in (("x86_64-unknown-linux-musl", ["--no-default-features"]),
                          ("x86_64-pc-windows-msvc", [])):
        notices = collect(target, flags, wheel)
        assert ("native fixture" in notices) == (not flags)
        section = notices.split("=== alloc-stdlib v0.2.4 (BSD-3-Clause) ===")[1].split("===")[0]
        assert "2016 Dropbox, Inc." in section and "THIS SOFTWARE IS PROVIDED" in section


SMOKE_DOCMILL = r'''
# The tests' stand-in docmill, reading the text of a real PDF (pdfium) or Word document (python-docx) first.
import sys, tempfile
from pathlib import Path
src = Path(sys.argv[2])
if src.suffix in (".pdf", ".docx") and b"%fake-pictures " not in src.read_bytes():
    if src.suffix == ".pdf":
        import pypdfium2
        text = "\n".join(page.get_textpage().get_text_range() for page in pypdfium2.PdfDocument(src))
    else:
        import docx
        text = "\n".join(p.text for p in docx.Document(src).paragraphs)
    copy = Path(tempfile.mkdtemp()) / src.name
    copy.write_text(text, encoding="utf-8")
    sys.argv[2] = str(copy)
'''


def test_bundle_smoke_runs_offline(tmp_path, env, monkeypatch):
    import runpy
    import shutil
    import sys

    import docx
    from test_figtext_rust import figure_pdf
    from test_writer_publish_rust import FAKE

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.chdir(bundle)
    monkeypatch.setenv("GITHUB_SHA", "fixture")
    monkeypatch.setenv("DOCRAG_CONFIG", "unrelated.toml")
    monkeypatch.setenv("DOCRAG_EMBED_MODEL", "hash")
    monkeypatch.delenv("DOCRAG_DOCMILL", raising=False)
    shutil.copy2(RUST, bundle / RUST.name)
    # Every build with search is laid out as the glibc and Windows bundles are: ONNX Runtime beside docrag (a
    # stand-in where the build links it in, as a local one does), and pdfium. The static build is the MUSL bundle.
    native = os.getenv("CI_STATIC") != "true"
    ort = RUST.with_name("libonnxruntime.so.1")
    if ort.is_file():
        shutil.copy2(ort, bundle / ort.name)
    elif native and os.name != "nt":
        (bundle / ort.name).write_text("linked into docrag")
    notices = "zstd/LICENSE musl libc (MIT) Rich Felker"
    if native:  # pdfium and docmill's files, as the Windows and glibc bundles hold them
        shutil.copy2(PDFIUM, bundle / PDFIUM.name)
        notices = ("zstd/LICENSE ONNX Runtime 1.31.0 / ThirdPartyNotices.txt oniguruma/COPYING "
                   "pdfium (pypdfium2 5.15.2) / BUILD_LICENSES/pdfium.txt")
        (bundle / ("docmill.exe" if os.name == "nt" else "docmill")).write_text("the bundle's docmill")
        (bundle / "DOCMILL_NOTICES.txt").write_text("docling-parse (MIT)")
        (bundle / "docling-parse-resources").mkdir()
        (bundle / "docling-models.sums").write_text("")
    (bundle / "THIRD_PARTY_NOTICES.txt").write_text(notices)
    for document in ("README.md", "BENCHMARK_REPORT.md"):
        (bundle / document).write_text("/tree/fixture/scripts) /tree/fixture/eval)")
    shutil.copy2(REPO / "docrag.toml", bundle / "docrag.toml")
    program = tmp_path / "docmill.py"
    program.write_text(f"#!{sys.executable}\n" + SMOKE_DOCMILL + FAKE)
    program.chmod(0o700)
    if os.name == "nt":  # Windows runs no shebang scripts
        program = tmp_path / "docmill.cmd"
        program.write_text(f'@"{sys.executable}" "{tmp_path / "docmill.py"}" %*')
    word = docx.Document()
    word.add_heading("Pump", 1)
    word.add_paragraph("Flow 12 m3/h")
    word.save(tmp_path / "pump.docx")
    figures = tmp_path / "figures"
    figures.mkdir()
    (figures / "board.pdf").write_bytes(figure_pdf())
    (figures / "fake.py").write_text(FAKE)
    subprocess.run([sys.executable, figures / "fake.py", "convert", figures / "board.pdf", "--to", "json",
                    "--image-export-mode", "embedded", "-o", figures], check=True, env=env)
    commands = []

    def hermetic(call):
        def execute(args, **kwargs):
            if args[0] == bundle / RUST.name:
                assert "DOCRAG_CONFIG" not in os.environ
                assert os.getenv("DOCRAG_EMBED_MODEL") == (None if native else "hash")
                # Check the smoke script's model selection, then use the hermetic test environment.
                commands.append(args[1])
                kwargs["env"] = env
            return call(args, **kwargs)
        return execute

    for name in ("check_output", "run", "Popen"):
        monkeypatch.setattr(subprocess, name, hermetic(getattr(subprocess, name)))
    monkeypatch.setattr(sys, "argv", ["smoke_bundle.py", "--docmill", str(program), "--docx", str(tmp_path / "pump.docx"),
                                      "--figures", str(figures)])
    runpy.run_path(str(REPO / "scripts/smoke_bundle.py"))
    assert {"init", "add", "ingest", "read", "stat", "grep", "find", "image", "serve"} <= set(commands)
    assert ("search" in commands) == native


def test_release_operating_limits():
    import re

    deploy = (REPO / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    assert deploy.index("useradd --system --user-group") < deploy.index("install -d -o docrag")
    server = deploy.split("## Server\n")[1].split("\n## ")[0]
    minimal, hardening = server.split("### Hardening")
    assert "docrag serve" in minimal.split("### Minimal")[1]
    assert "TMPDIR" in hardening and "max_conversions" in hardening
    for path in ("docs/DEPLOYMENT.md", "docs/USER_GUIDE.md", "docrag.toml"):
        text = (REPO / path).read_text(encoding="utf-8")
        assert re.search(r"\bconversion_timeout_secs\s*=\s*3600\b", text)


def test_bundle_ignores_keep_fixtures_visible(tmp_path, env):
    (tmp_path / ".gitignore").write_bytes((REPO / ".gitignore").read_bytes())
    git = ["git", "-c", "core.excludesFile=" + os.devnull]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, env=env, check=True)
    bundles = ["docrag." + suffix for suffix in ("zip", "tar.gz", "tar.zst")]
    fixtures = ["tests/fixtures/" + name for name in bundles]
    ignored = subprocess.check_output([*git, "check-ignore", *bundles, *fixtures], cwd=tmp_path, env=env, text=True)
    assert ignored.splitlines() == bundles


def test_deployment_examples_use_distinct_inputs():
    import re

    guide = (REPO / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    examples = re.findall(r"(?:add|ingest) (\S+\.pdf) --vendor acme --tool widget --version ([\w.]+)", guide)
    assert len(examples) >= 3
    assert len({os.path.basename(name) for name, _ in examples}) == len({v for _, v in examples}) == len(examples)


def test_service_account_imports_use_private_tmpdir():
    commands = []
    for doc in (REPO / "docs").rglob("*.md"):
        for line in doc.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
            if "sudo -u docrag " in line and "docrag " in line.split("sudo -u docrag ", 1)[1] and " add " in line:
                commands.append(line)
    assert commands
    for command in commands:
        assert "TMPDIR=/srv/docrag/tmp" in command.split("sudo -u docrag ", 1)[1].split(" add ", 1)[0]


def test_missing_windows_notice_wheel(tmp_path, monkeypatch):
    import runpy
    import pytest

    collect = runpy.run_path(str(REPO / "scripts/bundle_notices.py"))["collect"]
    metadata = json.dumps({"packages": [{"name": "ort-sys", "version": "1", "manifest_path": str(tmp_path / "Cargo.toml")}]})
    monkeypatch.setattr(subprocess, "check_output", lambda cmd, **kw: "ort-sys v1|MIT" if cmd[1] == "tree" else metadata)
    workflow = (REPO / ".github/workflows/release.yml").read_text()
    command = next(line.strip() for line in workflow.splitlines() if "pip download" in line and "ort-notices" in line)
    with pytest.raises(SystemExit) as exc:
        collect("x86_64-pc-windows-msvc", [])
    assert command in str(exc.value)


def test_pdfium_notices(tmp_path):
    import runpy
    import zipfile

    notices = runpy.run_path(str(REPO / "scripts/bundle_notices.py"))["pdfium_notices"]
    wheel = tmp_path / "pypdfium2-5.15.2-py3-none-fixture.whl"
    lic = "pypdfium2-5.15.2.dist-info/licenses/"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name in ("BUILD_LICENSES/pdfium.txt", "BUILD_LICENSES/pbin_and_sbuild/brotli.txt", "LICENSES/BSD-3-Clause.txt",
                     "BUILD_LICENSES/android/libunwind.txt", "BUILD_LICENSES/v8_xfa/v8.txt", "BUILD_LICENSES/pbin_musl/musl.txt"):
            archive.writestr(lic + name, "text of " + name)
        archive.writestr("pypdfium2_raw/libpdfium.so", "library")
    sections = notices(wheel)
    assert sections[::2] == [f"pdfium (pypdfium2 5.15.2) / {n}" for n in (
        "BUILD_LICENSES/pbin_and_sbuild/brotli.txt", "BUILD_LICENSES/pdfium.txt", "LICENSES/BSD-3-Clause.txt")]
    assert sections[3] == "text of BUILD_LICENSES/pdfium.txt"


def test_glibc_and_windows_bundles_carry_the_pinned_docmill():
    """docmill, built from one pinned commit with docling-parse, ships in the glibc and Windows bundles
    with docling-parse's resources, docmill's notices and the models' pins; the models are exported in CI, checked
    against those pins, converted with in a smoke test, and published beside the bundles in SHA256SUMS."""
    import re

    workflow = yaml.safe_load((REPO / ".github/workflows/release.yml").read_text())
    jobs = workflow["jobs"]
    assert re.fullmatch(r"[0-9a-f]{40}", workflow["env"]["DOCMILL_COMMIT"])
    for job in ("docmill", "docling-models"):
        checkout, = [s for s in jobs[job]["steps"] if s.get("with", {}).get("repository") == "speck0413/docmill"]
        assert checkout["with"]["ref"] == "${{ env.DOCMILL_COMMIT }}"

    def run(job):
        return "\n".join(s.get("run", "") for s in jobs[job]["steps"])

    # The CLI's feature: `docmill/docling` alone builds the pipeline into the library but leaves the CLI on
    # docmill's own PDF reader. The job proves the pipeline is in by a PDF refused for missing models.
    assert "--features docmill-cli/docling" in run("docmill") and "--locked" in run("docmill")
    assert "DOCMILL_DOCLING_MODELS=no-models" in run("docmill") and 'grep -q "heron.onnx is missing"' in run("docmill")
    assert "bundle_notices.py --docmill" in run("docmill")
    models = run("docling-models")
    assert models.index("export-docling-models.sh") < models.index('sha256sum -c "$GITHUB_WORKSPACE/docling-models.sums"')
    assert {"docmill", "docling-models"} <= set(jobs["bundle"]["needs"])
    targets = jobs["bundle"]["strategy"]["matrix"]["include"]
    assert {t["platform"]: t.get("docmill") for t in targets} == {
        "windows-x86_64": "docmill.exe", "linux-x86_64": None, "linux-x86_64-glibc": "docmill"}
    steps = {s.get("name", ""): s.get("run", "") for s in jobs["bundle"]["steps"]}
    assemble = steps["Assemble one folder with everything"]
    assert 'docmill-build/DOCMILL_NOTICES.txt docling-models.sums "$d/"' in assemble
    assert 'cp -r docmill-build/docling-parse-resources "$d/"' in assemble
    smoke = next(r for n, r in steps.items() if n.startswith("Test each extracted bundle"))
    assert "sha256sum -c --quiet ../docling-models.sums" in smoke
    assert "stations.pdf" in (REPO / "scripts/smoke_bundle.py").read_text(encoding="utf-8")
    install = next(r for n, r in steps.items() if n.startswith("Install a server with install.sh"))
    assert "DOCRAG_DOCLING_MODELS_URL=file://" in install and "stations.pdf" in install
    # The release publishes the bundles and the models, not the docmill builds the bundles took docmill from.
    release = jobs["release"]
    assert "docling-models" in release["needs"]
    downloads = [s["with"] for s in release["steps"] if s.get("uses", "").startswith("actions/download-artifact@")]
    assert {d.get("pattern") or d.get("name") for d in downloads} == {"linux-*", "windows-*", "docling-models"}
    # install.sh downloads the models of the version it installs, from the same release, which sums them.
    assert "releases/download/v$version/docrag-$version-docling-models.tar.gz" in (REPO / "install.sh").read_text()
    # root's files in the archive, so unpacking it as root never gives the models to whoever has the runner's uid
    assert 'tar --owner=0 --group=0 --numeric-owner -czf "dist/docrag-$ver-docling-models.tar.gz"' in models and "*.tar.gz" in run("release")


def test_docmill_notices(tmp_path, monkeypatch):
    """docmill's notices: its crates (workspace crates skipped, an MPL crate without its file gets the MPL text
    another crate ships), docling-parse and every native library it links in, and zlib where it is static."""
    import runpy

    notices = runpy.run_path(str(REPO / "scripts/bundle_notices.py"))
    build = tmp_path / "dp"
    for title, rel in notices["DOCLING_PARSE_LICENSES"]:
        (build / rel).parent.mkdir(parents=True, exist_ok=True)
        (build / rel).write_text(f"license of {rel}")
    zlib = tmp_path / "copyright"
    zlib.write_text("zlib license")
    sections = notices["docling_parse_notices"](build, zlib)
    text = "\n".join(sections)
    for name in ("docling-parse (MIT)", "qpdf", "libjpeg-turbo", "OpenJPEG", "Little CMS", "FreeType", "Blend2D",
                 "AsmJit", "loguru", "nlohmann/json", "utf8", "pdfium_jbig2", "zlib license"):
        assert name in text
    assert "zlib" not in "\n".join(notices["docling_parse_notices"](build))

    packages = []
    tree = []
    for name, lic, body in (("docmill-cli", "MIT", None), ("apache", "Apache-2.0", "Apache License END OF TERMS AND CONDITIONS"),
                            ("cssparser", "MPL-2.0", "Mozilla Public License Version 2.0 text"),
                            ("selectors", "MPL-2.0", None)):
        root = tmp_path / "crates" / name
        root.mkdir(parents=True)
        if body:
            (root / "LICENSE").write_text(body)
        packages.append({"name": name, "version": "1", "manifest_path": str(root / "Cargo.toml"),
                         "source": None if name == "docmill-cli" else "registry+https://github.com/rust-lang/crates.io-index"})
        tree.append(f"{name} v1|{lic}")
    calls = []

    def fake(cmd, **kw):
        calls.append((cmd, kw.get("cwd")))
        return "\n".join(tree) if cmd[1] == "tree" else json.dumps({"packages": packages})

    monkeypatch.setattr(subprocess, "check_output", fake)
    out = notices["collect"]("x86_64-unknown-linux-gnu", ["-p", "docmill-cli", "--features", "docmill-cli/docling"],
                             cwd=tmp_path / "src", title="docmill")
    assert "docmill-cli v1" not in out and "=== selectors v1 (MPL-2.0) ===" in out
    assert out.rstrip().endswith("Mozilla Public License Version 2.0 text")
    # cargo metadata takes the features but not the package; both run in docmill's source.
    assert "-p" in calls[0][0] and "-p" not in calls[1][0] and "--features" in calls[1][0]
    assert {cwd for _, cwd in calls} == {tmp_path / "src"}
