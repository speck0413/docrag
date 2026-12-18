"""Collect license texts from the Cargo sources for this exact bundle target.

    bundle_notices.py OUTPUT TARGET [FEATURES...]                                      docrag
    bundle_notices.py --docmill DOCMILL_SRC DOCLING_PARSE_BUILD OUTPUT TARGET [FEATURES...]   the bundled docmill
"""
from pathlib import Path
import json
import os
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


# docling-parse's native libraries, linked into docmill, as its build tree (scripts/build-docling-parse.sh) holds them.
DOCLING_PARSE_LICENSES = (
    ("docling-parse (MIT)", "src/LICENSE"),
    ("qpdf (Apache-2.0)", "build/extlib_qpdf-v12.4.2/src/extlib_qpdf/LICENSE.txt"),
    ("qpdf", "build/extlib_qpdf-v12.4.2/src/extlib_qpdf/NOTICE.md"),
    ("libjpeg-turbo (BSD-3-Clause, IJG, Zlib)", "src/externals/share/doc/libjpeg-turbo/LICENSE.md"),
    ("libjpeg-turbo", "src/externals/share/doc/libjpeg-turbo/README.ijg"),
    ("OpenJPEG (BSD-2-Clause)", "build/extlib_openjpeg/src/extlib_openjpeg/LICENSE"),
    ("Little CMS (MIT)", "build/extlib_lcms2/src/extlib_lcms2/LICENSE"),
    ("FreeType (FTL)", "build/extlib_freetype/src/extlib_freetype/LICENSE.TXT"),
    ("FreeType", "build/extlib_freetype/src/extlib_freetype/docs/FTL.TXT"),
    ("Blend2D (Zlib)", "build/_deps/blend2d-src/LICENSE.md"),
    ("AsmJit (Zlib)", "build/asmjit-src/LICENSE.md"),
    ("loguru (public domain)", "build/_deps/logurugitrepo-src/LICENSE"),
    ("nlohmann/json (MIT)", "build/extlib_json/src/extlib_json/LICENSE.MIT"),
    ("utf8 (MIT)", "build/extlib_utf8/src/extlib_utf8/LICENSE"),
)


def docling_parse_notices(build, zlib=None):
    """The license texts of docling-parse and the C and C++ libraries it links into docmill."""
    sections = []
    for title, rel in DOCLING_PARSE_LICENSES:
        sections.extend([f"=== {title} / {Path(rel).name} ===", (Path(build) / rel).read_text(encoding="utf-8-sig", errors="replace")])
    sections.extend(["=== pdfium_jbig2 (BSD-3-Clause) ===",
                     "docling-parse's JBIG2 decoder is PDFium's; PDFium's license is with the pdfium notices of the docrag bundle."])
    if zlib:  # Windows links zlib statically (vcpkg's port, with its copyright file)
        sections.extend(["=== zlib (Zlib) ===", Path(zlib).read_text(encoding="utf-8-sig", errors="replace")])
    return sections


def collect(target, features, wheel=None, pdfium=None, cwd=None, title="the docrag binary"):
    tree = subprocess.check_output([
        "cargo", "tree", "--locked", "--offline", "--target", target, *features,
        "--edges", "normal", "--prefix", "none", "--no-dedupe", "--format", "{p}|{l}",
    ], text=True, cwd=cwd)
    # `cargo metadata` takes the features but not a package (`-p NAME`), which `cargo tree` needs in a workspace.
    shared = [f for i, f in enumerate(features) if f != "-p" and (i == 0 or features[i - 1] != "-p")]
    metadata = json.loads(subprocess.check_output([
        "cargo", "metadata", "--locked", "--offline", "--format-version", "1",
        "--filter-platform", target, *shared,
    ], cwd=cwd))
    roots = {(p["name"], p["version"]): Path(p["manifest_path"]).parent for p in metadata["packages"]}
    # The workspace's own crates (no registry or git source).
    local = {"docrag"} | {p["name"] for p in metadata["packages"] if "source" in p and p["source"] is None}
    sections = [f"Third-party licenses and notices for {title}"]
    if target.endswith("-musl"):
        sections.extend(["=== musl libc (MIT) ===", Path(__file__).with_name("musl-COPYRIGHT").read_text(encoding="utf-8")])
    apache = mpl = None
    mpl_needed = False
    for row in sorted(set(tree.splitlines())):
        package, license_id = row.split("|")
        name, version, *_ = package.split()
        if name in local:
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
            if "Apache-2.0" in license_id:
                sections.append("Distributed under Apache-2.0. See the Apache License below.")
            elif license_id == "MPL-2.0":  # e.g. selectors, published without its license file
                mpl_needed = True
                sections.append("Distributed under MPL-2.0. See the Mozilla Public License below.")
            else:
                raise ValueError(f"Missing license text for {package}")
        for path in files:
            for f in sorted(path.rglob("*")) if path.is_dir() else [path]:
                if f.is_file():
                    body = f.read_text(encoding="utf-8-sig", errors="replace")
                    if "Apache License" in body and "END OF TERMS AND CONDITIONS" in body:
                        apache = body
                    if "Mozilla Public License Version 2.0" in body:
                        mpl = body
                    sections.extend([f.relative_to(root).as_posix(), body])
    if not apache:
        raise ValueError("Missing Apache license")
    if mpl_needed and not mpl:
        raise ValueError("Missing Mozilla Public License")
    if pdfium:
        sections.extend(pdfium_notices(pdfium))
    return "\n\n".join([*sections, apache, *([mpl] if mpl_needed else [])])


if __name__ == "__main__":
    if sys.argv[1] == "--docmill":
        src, build, output, target, *features = sys.argv[2:]
        wheel = next(Path("ort-notices").glob("onnxruntime-*.whl"), None)
        notices = collect(target, features, wheel, cwd=src, title="docmill (docmill's own license: LICENSE and NOTICE)")
        own = [f"=== docmill / {f} ===\n\n" + (Path(src) / f).read_text(encoding="utf-8") for f in ("LICENSE", "NOTICE")
               if (Path(src) / f).is_file()]
        zlib = os.environ.get("ZLIB_ROOT") and Path(os.environ["ZLIB_ROOT"]) / "copyright"
        notices = "\n\n".join([*own, notices, *docling_parse_notices(build, zlib)])
        Path(output).write_text(notices, encoding="utf-8")
        print(f"{target}: wrote {output} ({len(notices.splitlines())} lines)")
        sys.exit()
    output, target, *features = sys.argv[1:]
    wheel = next(Path("ort-notices").glob("onnxruntime-*.whl"), None)
    pdfium = next(Path("pdfium-wheel").glob("pypdfium2-*.whl"), None)
    if pdfium is None and not target.endswith("-musl"):
        raise SystemExit("The pypdfium2 wheel with pdfium is missing. Run the release workflow's pdfium step, which "
                         "downloads it into pdfium-wheel/.")
    notices = collect(target, features, wheel, pdfium)
    Path(output).write_text(notices, encoding="utf-8")
    print(f"{target}: wrote {output} ({len(notices.splitlines())} lines)")
