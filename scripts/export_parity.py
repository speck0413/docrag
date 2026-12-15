"""Compare the Python exporter (`ingest._export`, docling-core) with the Rust one (`docrag export-md`) on the same
DoclingDocument, byte for byte. Phase 1 of the Rust writer gates on this.

For each input it writes both exports into OUT/<n>/{py,rs}/ and compares:
  markdown   the stored Markdown text, whole and page by page (`<!-- page: N -->` segments)
  zst        the `.md.zst` bytes (Python `store.stage_markdown` against Rust `--out x.md.zst`)
  figures    the same figure names, and the same decoded pixels (PNG bytes differ by encoder, by design)

Inputs are DoclingDocument JSON files, or originals with --convert (converted once with the chosen converter,
the JSON kept under OUT/graphs/). An original PDF also supplies the figure text both exporters print.

    uv run python scripts/export_parity.py --docrag target/release/docrag --out /tmp/parity FILE.json ...
    uv run python scripts/export_parity.py --convert docling --out /tmp/parity tests/fixtures/stations.pdf
    uv run python scripts/export_parity.py --docmill-json --out /tmp/parity docmill-output/*.json

--docmill-json: the graphs came from docmill. Drop docmill's metadata and list OCR words, as the writer does for
docmill. Prints one JSON line per input, then a summary line. Exit status 1 when anything differs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from docrag_ingest import ingest, store  # noqa: E402

MARK = re.compile(r"^<!-- page: (\d+) -->$", re.M)


def segments(text: str) -> dict[int, str]:
    cuts = list(MARK.finditer(text))
    out = {0: text[: cuts[0].start()] if cuts else text}
    for i, m in enumerate(cuts):
        out[int(m[1])] = text[m.end(): cuts[i + 1].start() if i + 1 < len(cuts) else len(text)]
    return out


def same_pixels(a: Path, b: Path) -> bool:
    from PIL import Image

    with Image.open(a) as x, Image.open(b) as y:
        return x.size == y.size and x.mode == y.mode and x.tobytes() == y.tobytes()


def load(path: Path, docmill_json: bool):
    from docling_core.types.doc import DoclingDocument

    data = json.loads(path.read_bytes())
    if docmill_json:
        ingest._drop_docmill_meta(data)
    return DoclingDocument.model_validate(data)


def compare(n: int, doc, label: str, pdf_path: Path | None, out: Path, *, docmill: bool) -> dict:
    name = re.sub(r"[^\w.-]", "_", Path(label).stem) + ".md.zst"
    row: dict = {"input": label}
    py_stage, rs_stage = out / str(n) / "py", out / str(n) / "rs"
    for stage in (py_stage, rs_stage):
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
    with ExitStack() as stack:
        pdf = None
        if pdf_path is not None:
            with suppress(Exception):
                import pypdfium2

                pdf = pypdfium2.PdfDocument(str(pdf_path))
                stack.callback(ingest._close, pdf)
        is_pdf = (doc.origin is not None and (doc.origin.mimetype or "").endswith("pdf")) or pdf_path is not None
        t = time.perf_counter()
        py = ingest._export(doc, py_stage, name, pdf, stack, "", "", index_pages=docmill and is_pdf, ocr_words=docmill)
        row["py_secs"] = round(time.perf_counter() - t, 2)
        t = time.perf_counter()
        rs = ingest._export_rust(doc, rs_stage, name, pdf, stack, ocr_words=docmill)
        row["rs_secs"] = round(time.perf_counter() - t, 2)  # includes saving the JSON for the Rust process

        # .md.zst: Python's store.stage_markdown against the Rust exporter writing it, from the same inputs.
        store.stage_markdown(py_stage / name, py.encode(), name, True)
        graph, words = out / str(n) / "graph.json", out / str(n) / "figure-text.json"
        from docling_core.types.doc import ImageRefMode

        doc.save_as_json(graph, image_mode=ImageRefMode.EMBEDDED, indent=None)
        cache: dict = {}
        words.write_text(json.dumps({p.self_ref: w for p in doc.pictures
                                     if (w := ingest._figure_text(pdf, p, cache, stack))}), encoding="utf-8")
        subprocess.run([os.environ["DOCRAG_BIN"], "export-md", str(graph), "--stage", str(out / str(n) / "zst"),
                        "--name", name, "--out", str(rs_stage / name), "--figure-text", str(words)]
                       + (["--ocr-words"] if docmill else []), check=True, stdout=subprocess.DEVNULL)
        graph.unlink()
        shutil.rmtree(out / str(n) / "zst", ignore_errors=True)
    (py_stage / "export.md").write_bytes(py.encode())
    (rs_stage / "export.md").write_bytes(rs.encode())
    a, b = segments(py), segments(rs)
    pages = sorted(set(a) - {0} | set(b) - {0})
    differ = [p for p in pages if a.get(p) != b.get(p)]
    row.update(identical=py == rs, pages=len(pages), pages_identical=len(pages) - len(differ),
               differing_pages=differ[:20], head_identical=a.get(0) == b.get(0))
    row["zst_identical"] = py == rs and (py_stage / name).read_bytes() == (rs_stage / name).read_bytes()

    assets = f"{ingest.store.assets_stem(name)}_assets"
    py_figs = sorted(p.name for p in (py_stage / assets).glob("*.png"))
    rs_figs = sorted(p.name for p in (rs_stage / assets).glob("*.png"))
    row["figures"] = len(py_figs)
    row["figures_identical"] = py_figs == rs_figs and all(
        same_pixels(py_stage / assets / f, rs_stage / assets / f) for f in py_figs)
    row["figure_bytes_identical"] = sum(
        (py_stage / assets / f).read_bytes() == (rs_stage / assets / f).read_bytes() for f in py_figs if f in rs_figs)
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("inputs", nargs="+", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--docrag", type=Path, help="docrag program (default: DOCRAG_BIN or target/release/docrag)")
    ap.add_argument("--convert", choices=("docling", "docmill"), help="the inputs are originals: convert them first")
    ap.add_argument("--docmill-json", action="store_true", help="the JSON inputs came from docmill")
    ap.add_argument("--keep", action="store_true", help="keep the exports of identical inputs")
    args = ap.parse_args()
    binary = args.docrag or os.environ.get("DOCRAG_BIN") or Path(__file__).resolve().parents[1] / "target/release/docrag"
    os.environ["DOCRAG_BIN"] = str(Path(binary).resolve())
    args.out.mkdir(parents=True, exist_ok=True)
    docmill = args.docmill_json or args.convert == "docmill"
    rows = []
    for n, src in enumerate(args.inputs):
        try:
            if args.convert:
                graph = args.out / "graphs" / f"{n}-{src.stem}.json"
                if graph.is_file():
                    doc = load(graph, False)
                else:
                    graph.parent.mkdir(parents=True, exist_ok=True)
                    doc = ingest._docmill(src, "docmill") if docmill else ingest._docling(src, ocr=False)
                    doc.save_as_json(graph, indent=None)
                pdf = src if src.suffix.lower() == ".pdf" else None
            else:
                doc, pdf = load(src, args.docmill_json), None
            row = compare(n, doc, str(src), pdf, args.out, docmill=docmill)
        except Exception as exc:  # one bad input must not stop a corpus run
            row = {"input": str(src), "error": " ".join(str(exc).split()) or type(exc).__name__}
        rows.append(row)
        print(json.dumps(row), flush=True)
        if row.get("identical") and row.get("figures_identical") and row.get("zst_identical") and not args.keep:
            shutil.rmtree(args.out / str(n), ignore_errors=True)
    ok = [r for r in rows if "error" not in r]
    summary = {
        "documents": len(rows), "errors": len(rows) - len(ok),
        "documents_identical": sum(bool(r["identical"]) for r in ok),
        "pages": sum(r["pages"] for r in ok), "pages_identical": sum(r["pages_identical"] for r in ok),
        "zst_identical": sum(bool(r["zst_identical"]) for r in ok),
        "figures": sum(r["figures"] for r in ok), "figure_sets_identical": sum(bool(r["figures_identical"]) for r in ok),
        "py_secs": round(sum(r["py_secs"] for r in ok), 1), "rs_secs": round(sum(r["rs_secs"] for r in ok), 1),
    }
    print(json.dumps({"summary": summary}), flush=True)
    (args.out / "summary.json").write_text(json.dumps({"rows": rows, "summary": summary}, indent=1), encoding="utf-8")
    good = summary["documents_identical"] == summary["zst_identical"] == summary["figure_sets_identical"] == len(rows)
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
