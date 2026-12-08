"""Build the ~165 MB breaking-point corpus under corpus_large/md/:
- ALL 11,926 real PHP 8.4 manual HTML files (155 MB raw) converted in parallel to clean Markdown
- Full 650-page Raspberry Pi RP2040 Datasheet PDF (6.5 MB) with page anchors + rendered diagram PNGs
- Heavy enterprise DOCX (80 sec), PPTX (50 slides), XLSX (8k rows), CSV (50k rows)
- Generates corpus_large/md/manifest.tsv
"""

from __future__ import annotations

import concurrent.futures
import re
import time
from pathlib import Path

from bs4 import BeautifulSoup

PHP_SRC = Path("corpus/php_full_archive")
MD_ROOT = Path("corpus_large/md")


def _convert_one_html(args: tuple[str, str]) -> tuple[str, str, str]:
    src_s, dst_s = args
    src = Path(src_s)
    dst = Path(dst_s)
    html = src.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav"]):
        tag.decompose()
    title_el = soup.find("h1") or soup.find("title")
    title = (title_el.get_text(" ", strip=True) if title_el else src.stem).replace("\t", " ").replace("\n", " ")[:120]
    headings = [
        h.get_text(" ", strip=True).replace("\t", " ").replace("\n", " ")
        for h in soup.find_all(["h1", "h2", "h3"])[:8]
    ]
    text = soup.get_text("\n", strip=True)
    # Collapse excess blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(f"# {title}\n\n{text}\n", encoding="utf-8")
    return (dst.relative_to(MD_ROOT).as_posix(), title, " | ".join(headings))


def build_rp2040() -> list[tuple[str, str, str]]:
    import pypdfium2 as pdfium

    pdf_path = Path("corpus_large/raw/docs/rpi/rp2040/latest/rp2040-datasheet.pdf")
    out_dir = MD_ROOT / "docs/rpi/rp2040/latest"
    assets_dir = out_dir / "rp2040_assets"
    out_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    pdf = pdfium.PdfDocument(str(pdf_path))
    n_pages = len(pdf)
    # Chunk into 25-page Markdown sections (like chapters) so both grep and read_md handle 650 pages cleanly
    records: list[tuple[str, str, str]] = []
    block_size = 25
    for start in range(0, n_pages, block_size):
        end = min(n_pages, start + block_size)
        parts = [f"# RP2040 Datasheet — Pages {start+1} to {end}\n"]
        headings: list[str] = []
        for pno in range(start, end):
            page = pdf[pno]
            txt = page.get_textpage().get_text_range()
            parts.append(f"\n<!-- page:{pno+1} -->\n## Page {pno+1}\n{txt}\n")
            for line in txt.splitlines()[:6]:
                if re.match(r"^\d+\.\d+(\.\d+)?\.\s+\S+", line.strip()):
                    headings.append(line.strip()[:80])
            # Render pages containing key architectural figures (Bus Fabric, DMA, PIO, ADC) as PNGs for lazy VLM!
            if any(k in txt for k in ("Figure 2.", "Figure 3.", "Figure 4.", "Figure 5.", "Figure 43", "Figure 44", "Figure 13", "Figure 16", "Block diagram", "AHB-Lite")):
                if pno + 1 in (13, 18, 22, 92, 95, 315, 318, 560, 561, 562):
                    bmp = page.render(scale=1.5)
                    img_path = assets_dir / f"page_{pno+1:03d}.png"
                    bmp.to_pil().save(img_path)
                    parts.append(f"\n![RP2040 Page {pno+1} Diagram](rp2040_assets/page_{pno+1:03d}.png)\n")

        fname = f"rp2040_p{start+1:03d}_{end:03d}.md"
        (out_dir / fname).write_text("\n".join(parts), encoding="utf-8")
        rel = f"docs/rpi/rp2040/latest/{fname}"
        title = f"RP2040 Datasheet pp.{start+1}-{end}"
        records.append((rel, title, " | ".join(headings[:10])))
    print(f"RP2040: {n_pages} pages -> {len(records)} section MDs + {len(list(assets_dir.glob('*.png')))} diagram PNGs")
    return records


def build_heavy_office_md() -> list[tuple[str, str, str]]:
    from docling.document_converter import DocumentConverter

    conv = DocumentConverter()
    src_dir = Path("corpus_large/raw/docs/acme/enterprise-suite/rev3")
    out_dir = MD_ROOT / "docs/acme/enterprise-suite/rev3"
    out_dir.mkdir(parents=True, exist_ok=True)
    records = []
    for p in sorted(src_dir.iterdir()):
        out_p = out_dir / p.with_suffix(".md").name
        if p.suffix.lower() == ".csv":
            # Keep CSV compact (native CSV inside code block or verbatim) instead of 3x padded MD tables
            out_p = out_dir / p.name
            out_p.write_bytes(p.read_bytes())
            records.append((out_p.relative_to(MD_ROOT).as_posix(), p.stem, "lot_id,wafer,board_sn,refdes,i2c_addr,status"))
        else:
            res = conv.convert(str(p))
            md = res.document.export_to_markdown()
            out_p.write_text(md, encoding="utf-8")
            records.append((out_p.relative_to(MD_ROOT).as_posix(), p.stem, p.suffix.lstrip(".")))
    print(f"Heavy Office/CSV: {len(records)} files ready")
    return records


def main() -> None:
    t0 = time.perf_counter()
    MD_ROOT.mkdir(parents=True, exist_ok=True)

    # 1. All 11,926 PHP HTML files in parallel
    php_dst = MD_ROOT / "docs/php/manual/8.4"
    php_dst.mkdir(parents=True, exist_ok=True)
    jobs = [(str(p), str(php_dst / p.with_suffix(".md").name)) for p in sorted(PHP_SRC.glob("*.html"))]
    print(f"Converting {len(jobs)} PHP HTML files across 16 workers...")
    with concurrent.futures.ProcessPoolExecutor(max_workers=16) as ex:
        php_recs = list(ex.map(_convert_one_html, jobs, chunksize=64))
    print(f"PHP done in {time.perf_counter() - t0:.1f}s")

    # 2. RP2040 650-page PDF
    rp_recs = build_rp2040()

    # 3. Heavy Office/CSV
    off_recs = build_heavy_office_md()

    # Write manifest.tsv
    rows = ["doc_id\tpriority\tcategory\tvendor\ttool\tversion\tmd_path\traw_path\ttitle\theadings"]
    doc_id = 1
    for rel, title, heads in php_recs:
        rows.append(f"{doc_id}\t1.0\tdocs\tphp\tmanual\t8.4\t{rel}\t{rel}\t{title}\t{heads}")
        doc_id += 1
    for rel, title, heads in rp_recs:
        rows.append(f"{doc_id}\t1.0\tdocs\trpi\trp2040\tlatest\t{rel}\t{rel}\t{title}\t{heads}")
        doc_id += 1
    for rel, title, heads in off_recs:
        rows.append(f"{doc_id}\t1.0\tdocs\tacme\tenterprise-suite\trev3\t{rel}\t{rel}\t{title}\t{heads}")
        doc_id += 1

    (MD_ROOT / "manifest.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"TOTAL: {doc_id-1} docs in {time.perf_counter() - t0:.1f}s")


if __name__ == "__main__":
    main()
