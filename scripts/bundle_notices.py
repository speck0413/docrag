"""Collect license texts from the Cargo sources for this exact bundle target."""
from pathlib import Path
import json
import subprocess
import sys
import zipfile


# The pypdfium2 wheel's license folders that do not apply to the pdfium build docrag ships.
PDFIUM_SKIP = ("android/", "cibw_musl/", "pbin_musl/", "v8_xfa/")


def pdfium_notices(wheel):
    """The license texts in the pypdfium2 wheel whose pdfium library ships beside docrag."""
    sections = []
    with zipfile.ZipFile(wheel) as archive:
        version = Path(wheel).name.split("-")[1]
        for name in sorted(archive.namelist()):
            _, sep, rel = name.partition(".dist-info/licenses/")
            if sep and not name.endswith("/") and not rel.startswith(tuple("BUILD_LICENSES/" + d for d in PDFIUM_SKIP)):
                sections.extend([f"pdfium (pypdfium2 {version}) / {rel}", archive.read(name).decode("utf-8-sig", errors="replace")])
    if not sections:
        raise ValueError(f"No license files in {wheel}")
    return sections


def collect(target, features, wheel=None, pdfium=None):
    tree = subprocess.check_output([
        "cargo", "tree", "--locked", "--offline", "--target", target, *features,
        "--edges", "normal", "--prefix", "none", "--no-dedupe", "--format", "{p}|{l}",
    ], text=True)
    metadata = json.loads(subprocess.check_output([
        "cargo", "metadata", "--locked", "--offline", "--format-version", "1",
        "--filter-platform", target, *features,
    ]))
    roots = {(p["name"], p["version"]): Path(p["manifest_path"]).parent for p in metadata["packages"]}
    sections = ["Third-party licenses and notices for the docrag binary"]
    if target.endswith("-musl"):
        sections.extend(["=== musl libc (MIT) ===", Path(__file__).with_name("musl-COPYRIGHT").read_text(encoding="utf-8")])
    apache = None
    for row in sorted(set(tree.splitlines())):
        package, license_id = row.split("|")
        name, version, *_ = package.split()
        if name == "docrag":
            continue
        root = roots[name, version[1:]]
        files = sorted(f for f in root.iterdir() if f.name.lower().startswith(
            ("license", "licence", "notice", "copying", "unlicense")))
        if name == "zstd-sys":
            files.append(root / "zstd/LICENSE")
        if name == "onig_sys":
            files.append(root / "oniguruma/COPYING")
        if name == "ort-sys":
            if wheel is None or not Path(wheel).is_file():
                raise SystemExit("The ONNX Runtime notice wheel is missing. Download it with "
                                 "python -m pip download --only-binary=:all: --no-deps --python-version 3.12 "
                                 "onnxruntime==1.31.0 -d ort-notices")
            # Match the native binary selected by ort-sys, independently of Python fastembed.
            dist = (root / "build/download/dist.tsv").read_text()
            with zipfile.ZipFile(wheel) as archive:
                version = Path(wheel).name.split("-")[1]
                assert f"ms@{version}/{target}" in dist
                for filename in ("LICENSE", "ThirdPartyNotices.txt"):
                    sections.extend([f"ONNX Runtime {version} / {filename}",
                                     archive.read("onnxruntime/" + filename).decode("utf-8-sig")])
        sections.append(f"=== {package} ({license_id}) ===")
        # alloc-stdlib is a subcrate of dropbox/rust-alloc-no-stdlib. Its
        # 0.2.4 package omits the root LICENSE shipped in alloc-no-stdlib 2.0.4.
        if (name, version) == ("alloc-stdlib", "v0.2.4") and not files:
            sections.append(Path(__file__).with_name("alloc-stdlib-LICENSE").read_text(encoding="utf-8"))
            continue
        if not files:
            if "Apache-2.0" not in license_id:
                raise ValueError(f"Missing license text for {package}")
            sections.append("Distributed under Apache-2.0. See the Apache License below.")
        for path in files:
            for f in sorted(path.rglob("*")) if path.is_dir() else [path]:
                if f.is_file():
                    body = f.read_text(encoding="utf-8-sig", errors="replace")
                    if "Apache License" in body and "END OF TERMS AND CONDITIONS" in body:
                        apache = body
                    sections.extend([f.relative_to(root).as_posix(), body])
    if not apache:
        raise ValueError("Missing Apache license")
    if pdfium:
        sections.extend(pdfium_notices(pdfium))
    return "\n\n".join([*sections, apache])


if __name__ == "__main__":
    output, target, *features = sys.argv[1:]
    wheel = next(Path("ort-notices").glob("onnxruntime-*.whl"), None)
    pdfium = next(Path("pdfium-wheel").glob("pypdfium2-*.whl"), None)
    if pdfium is None and not target.endswith("-musl"):
        raise SystemExit("The pypdfium2 wheel with pdfium is missing. Run the release workflow's pdfium step, which "
                         "downloads it into pdfium-wheel/.")
    notices = collect(target, features, wheel, pdfium)
    Path(output).write_text(notices, encoding="utf-8")
    print(f"{target}: wrote {output} ({len(notices.splitlines())} lines)")
