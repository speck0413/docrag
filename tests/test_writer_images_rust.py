"""The Rust writer imports Markdown that links images as the Python writer does: the same links are imported,
renamed, re-encoded and rewritten, with the same warnings, limits and errors, and the stores match byte for byte,
figures included (the Rust writer re-encodes each image as Pillow's PNG encoder does, on the same zlib).

The images cover every kind Pillow reads for the import (tests/image_kinds.py). JPEG pixels follow Pillow's
libjpeg-turbo on x86-64, whose inverse DCT is SIMD code: for coefficients a real encoder writes it equals libjpeg's
C code, and for damaged data the Rust writer follows the SIMD code too."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from conftest import docrag, ingest, write_cfg
from image_kinds import damaged, kinds
from test_writer_publish_rust import ARGS, add, both, setup, stores, write  # noqa: F401 (setup is a fixture)


def exact_tree(root: Path) -> dict:
    """Every entry of a store, byte for byte, masking only what the format says varies."""
    import re

    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        mode = stat.S_IMODE(path.lstat().st_mode)
        if path.is_dir():
            out[rel] = ("dir", mode)
        elif path.name in (".publication", ".ingest.lock", ".owner.lock"):
            out[rel] = ("varies", mode)
        elif path.name == ".docrag-owner":
            out[rel] = (re.sub(rb"[0-9a-f]{32}", b"ID", path.read_bytes()), mode)
        else:
            out[rel] = (path.read_bytes(), mode)
    return out


def pixels(a, b) -> str:
    """For two PNG figures: how many pixels differ, and the first one."""
    if not (isinstance(a, bytes) and a.startswith(b"\x89PNG")):
        return ""
    from PIL import Image

    pa, pb = (Image.open(io.BytesIO(x)).convert("RGBA") for x in (a, b))
    if pa.size != pb.size:
        return f"; sizes {pa.size} vs {pb.size}"
    da, db = pa.tobytes(), pb.tobytes()
    bad = [i // 4 for i in range(0, len(da), 4) if da[i:i + 4] != db[i:i + 4]]
    if not bad:
        return "; same pixels"
    x, y = bad[0] % pa.width, bad[0] // pa.width
    return f"; {len(bad)} pixels differ, first at ({x}, {y}): {pa.getpixel((x, y))} vs {pb.getpixel((x, y))}"


def same_stores(tmp_path: Path) -> dict:
    py, rs = (exact_tree(p) for p in stores(tmp_path).values())
    assert py.keys() == rs.keys()
    # Names, sizes and the first differing byte only: pytest's diff of two large byte strings can take hours.
    differ = []
    for key in py:
        a, b = py[key][0], rs[key][0]
        if py[key] != rs[key]:
            at = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            differ.append(f"{key}: {len(a)} vs {len(b)} bytes, first difference at {at}{pixels(a, b)}")
    assert differ == []
    return py


def figures(tree: dict) -> list[str]:
    return [k for k in tree if k.endswith(".png") and "_assets/" in k]


def test_every_image_kind_is_imported_byte_for_byte(setup, pytestconfig):
    setup_config = pytestconfig
    tmp_path, env = setup
    images = kinds()
    links = "\n".join(f"![{name}](img/{name})" for name in images)
    docs = write(tmp_path / "docs", {"guide.md": f"# Every kind\n\n{links}\n",
                                     **{f"img/{name}": data for name, data in images.items()}})
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    row, = json.loads(r.stdout)["results"]
    assert "warnings" not in row, row
    if os.name == "nt":  # TEMPORARY: dump Pillow's figure of the large JPEG for offline comparison
        import base64

        from _pytest.faulthandler import fault_handler_stderr_fd_key
        fd = setup_config.stash.get(fault_handler_stderr_fd_key, None)
        names = list(images)
        fig = f"fig_{names.index('jpeg_large.jpg') + 1:03d}.png"
        data = next((tmp_path / "py").rglob(fig)).read_bytes()
        text = base64.b64encode(data).decode()
        with os.fdopen(os.dup(fd), "w") as out:
            out.write("\nDUMPSTART\n")
            for i in range(0, len(text), 4000):
                out.write("DUMP " + text[i:i + 4000] + "\n")
            out.write("DUMPEND\n")
    tree = same_stores(tmp_path)
    assert len(figures(tree)) == len(images)
    text = next(v[0] for k, v in tree.items() if k.endswith("guide.md.zst"))
    assert text  # compressed Markdown, compared above


@pytest.mark.parametrize("name", sorted(damaged()))
def test_damaged_images_are_refused_as_python_refuses(setup, name):
    tmp_path, env = setup
    docs = write(tmp_path / "docs", {"page.md": f"# Broken\n\n![x](img/{name})\n", f"img/{name}": damaged()[name]})
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 1, r.stdout
    assert "Could not finish page.md" in r.stderr
    same_stores(tmp_path)


LINKS = """# Links

![first](img/a.png "A *title* (here)") and ![again](img/a.png 'other title') and ![bare](img/a.png)
![angle](<img/b c.png>) ![encoded](img/b%20c.png) ![escaped](img/d\\_e.png)
![dotted](./img/f.jpg) ![around](sub/../img/f.jpg) ![missing](img/none.png) ![hidden](.hidden/x.png)
![colon](img/a:b.png) ![remote](https://example.com/x.png) ![absolute](/abs.png) ![host](//host/x.png)
![text](notes.txt) ![nested [brackets]](img/g.gif) ![paren](img/h(1).bmp)

Shown as code: `![code](img/a.png)` and

    ![indented](img/a.png)

```markdown
![fenced](img/f.jpg)
```

\\![escaped bang](img/a.png) <!-- ![comment](img/a.png) --> <https://e.com/![x](img/a.png)>

![reference][r] and ![alt
across lines](img/a.png)

[r]: img/a.png
"""


def test_links_warnings_and_rewrites_match(setup):
    tmp_path, env = setup
    images = kinds()
    docs = write(tmp_path / "docs", {
        "links.md": LINKS,
        "sub/page.md": "# Sub\n![up](../img/a.png) ![here](pic.webp)\n",
        "sub/pic.webp": images["webp_lossy.webp"],
        "img/a.png": images["png_RGBA.png"],
        "img/b c.png": images["png_P.png"],
        "img/d_e.png": images["png_L.png"],
        "img/f.jpg": images["jpeg_sub2.jpg"],
        "img/g.gif": images["gif_P.gif"],
        "img/h(1).bmp": images["bmp_RGB.bmp"],
        ".hidden/x.png": images["png_1.png"],
        "notes.txt": "plain\n",
    })
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 0, r.stderr
    rows = {row["path"].rsplit("/", 1)[1]: row for row in json.loads(r.stdout)["results"]}
    warnings = rows["links.md.zst"]["warnings"]
    assert any("Missing image img/none.png" in w for w in warnings)
    assert any("inside code" in w for w in warnings) and any("reference-style" in w for w in warnings)
    assert any("alt text runs across lines" in w for w in warnings)
    assert any("escaped or inside an HTML comment or autolink" in w for w in warnings)
    tree = same_stores(tmp_path)
    assert len(figures(tree)) == 10
    # A single file brings no images: its links are reported missing and left as they are.
    r = both(tmp_path, env, str(docs / "sub" / "page.md"), *ARGS, "--version", "2")
    assert r.returncode == 0 and len(json.loads(r.stdout)["results"][0]["warnings"]) == 2
    same_stores(tmp_path)


def test_link_refusals_match(setup):
    tmp_path, env = setup
    png = kinds()["png_RGB.png"]
    docs = write(tmp_path / "docs", {
        "alias.md": "![x](old_assets/fig_001.png)\n",
        "ok.md": "![x](pic.png)\n", "pic.png": png,
    })
    r = both(tmp_path, env, str(docs / "alias.md"), *ARGS, "--version", "1")
    assert r.returncode == 1 and "on its own because its image link old_assets/fig_001.png" in r.stderr
    r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
    assert r.returncode == 1 and "because image link old_assets/fig_001.png is missing" in r.stderr
    # urlsplit's own refusals end the add, as in Python.
    for link, says in [("http://[bad/a.png", "Invalid IPv6 URL"), ("//x[::1]/a.png", "Invalid IPv6 URL"),
                       ("//[::1]x/a.png", "Invalid IPv6 URL"), ("http://[1.2.3.4]/a.png", "IPv4 address"),
                       ("//[nothost]/a.png", "does not appear to be an IPv4 or IPv6 address"),
                       ("//[v1x]/a.png", "IPvFuture")]:
        bad = write(tmp_path / "bad", {"url.md": f"![x]({link})\n"})
        r = both(tmp_path, env, str(bad / "url.md"), *ARGS, "--version", "1")
        assert r.returncode == 1 and says in r.stderr, (link, r.stderr)
    fine = write(tmp_path / "fine", {"url.md": "![x](//[::1]:8/a.png) ![y](http://[fe80::1%25eth0]/b.png)\n"})
    assert both(tmp_path, env, str(fine / "url.md"), *ARGS, "--version", "1").returncode == 0
    if os.name != "nt":
        (docs / "alias.md").unlink()
        outside = write(tmp_path / "outside", {"secret.png": png})
        (docs / "link.png").symlink_to(outside / "secret.png")
        (docs / "ok.md").write_text("![x](link.png)\n")
        r = both(tmp_path, env, str(docs), *ARGS, "--version", "1")
        assert r.returncode == 1 and "is a link or points outside the folder" in r.stderr, r.stderr
    same_stores(tmp_path)


def test_reimports_replacements_and_missing_images_match(setup):
    tmp_path, env = setup
    images = kinds()
    docs = write(tmp_path / "docs", {"guide.md": "# G\n![a](a.png) ![b](b.jpg)\n", "a.png": images["png_RGB.png"],
                                     "b.jpg": images["jpeg_sub0.jpg"]})

    def run(*args, code=0, says=""):
        r = both(tmp_path, env, *args, *ARGS, "--version", "1")
        assert r.returncode == code and says in r.stderr, r.stderr
        same_stores(tmp_path)
        return r

    run(str(docs))
    r = run(str(docs))
    assert json.loads(r.stdout)["results"][0]["status"] == "already_ingested"
    run(str(docs), "--reconvert")
    # The Markdown alone, changed, would lose published figures.
    (docs / "guide.md").write_bytes(b"# G\n![a](a.png) ![b](b.jpg)\nMore.\n")
    run(str(docs / "guide.md"), code=1, says="Cannot import guide.md over a document with figures")
    run(str(docs / "guide.md"), "--replace", code=1, says="over a document with figures")
    (docs / "guide.md").write_bytes(b"# G\n![a](a.png) ![b](b.jpg)\n")
    (docs / "a.png").write_bytes(images["png_L.png"])
    run(str(docs), code=3, says="would change its published figure fig_001.png")
    run(str(docs), "--replace")
    assert any("archive/" in k and "_assets/markdown-images-" in k for k in exact_tree(tmp_path / "rs"))
    # Text first, figures later: the import completes the document.
    (docs / "other.md").write_bytes(b"# O\n![a](a.png)\n")
    (docs / "a.png").rename(tmp_path / "a.png")
    (docs / "b.jpg").unlink()
    run(str(docs / "other.md"))
    (tmp_path / "a.png").rename(docs / "a.png")
    run(str(docs), "--replace", code=1, says="some linked images are missing")
    (docs / "b.jpg").write_bytes(images["jpeg_sub0.jpg"])
    run(str(docs), "--replace")


def test_archives_bring_their_images(setup):
    tmp_path, env = setup
    images = kinds()
    members = {"manual/guide.md": b"# G\n![a](img/a.gif) ![up](../top.png)\n", "manual/img/a.gif": images["gif_P.gif"],
               "top.png": images["png_LA.png"], "notes.md": b"![a](manual/img/a.gif)\n"}
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    tarred = io.BytesIO()
    with tarfile.open(fileobj=tarred, mode="w:gz") as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    inputs = write(tmp_path / "in", {"docs.zip": zipped.getvalue(), "more/docs.tar.gz": tarred.getvalue()})
    for version, path in (("1", inputs / "docs.zip"), ("2", inputs / "more")):
        r = both(tmp_path, env, str(path), *ARGS, "--version", version)
        assert r.returncode == 0, r.stderr
    assert len(figures(same_stores(tmp_path))) == 6


def test_github_import_brings_images(tmp_path, env):
    """`--from-github` with images: the Rust writer's GitHub import stores what Python's stores."""
    images = kinds()
    repo = tmp_path / "host/org/manual.git"
    repo.mkdir(parents=True)
    clean = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "none"))
    files = {"docs/a.md": b"# A\n![plot](img/plot.png) ![photo](../photo.jpg) ![none](gone.png)\n",
             "docs/img/plot.png": images["png_P_alphas.png"], "photo.jpg": images["jpeg_sub1.jpg"]}
    script = b"commit refs/heads/main\ncommitter Fixture <test@example.invalid> 1000000000 +0000\ndata 3\none\n"
    for name, data in files.items():
        script += f"M 100644 inline {name}\ndata {len(data)}\n".encode() + data + b"\n"
    for args, given in ((["init", "--bare", "-q", "-b", "main"], None), (["fast-import", "--quiet"], script)):
        subprocess.run(["git", *args], cwd=repo, env=clean, check=True, input=given, timeout=120,
                       stdin=None if given is not None else subprocess.DEVNULL)
    base = f'github_base_url="{repo.parents[1].as_uri()}"'
    out = {}
    for w in ("py", "rs"):
        (tmp_path / w).mkdir()
        cfg = write_cfg(tmp_path / f"cfg-{w}", md=tmp_path / w / "md", extra=base)
        args = ["--from-github", "org/manual", "--vendor", "v", "--tool", "t", "--version", "1"]
        r = ingest(["add", *args], cfg, env) if w == "py" else docrag(["writer-add", *args], cfg, env)
        assert r.returncode == 0, r.stderr
        out[w] = r.stdout.replace(str(tmp_path / w), "STORE")
    assert out["py"] == out["rs"]
    assert "Missing image gone.png" in out["rs"]
    assert len(figures(same_stores(tmp_path))) == 2
