"""Draw docs/architecture.png, the one-program picture README.md and docs/DEPLOYMENT.md show.

    uv run --frozen python docs/architecture.py

Uses Pillow (in the test harness's dev group) and DejaVu Sans when the system has it, else Pillow's own font.
Edit the boxes below and run it again; commit the script and the PNG together.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).with_name("architecture.png")
W, H = 1500, 960
INK, MUTED, WHITE = "#1f2430", "#4a5263", "#ffffff"
RUST, RUST_BG = "#b9531f", "#fff7ee"
STORE, STORE_BG = "#454e5e", "#f5f7fa"
BESIDE, BESIDE_BG = "#2b68ad", "#eef4fc"
LOCAL, LOCAL_BG = "#2e8350", "#eefaf2"
SERVER, SERVER_BG = "#6a46bd", "#f6f2fd"


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for folder in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "/usr/share/fonts/TTF"):
        if (Path(folder) / name).is_file():
            return ImageFont.truetype(str(Path(folder) / name), size)
    return ImageFont.load_default(size)


img = Image.new("RGB", (W, H), WHITE)
d = ImageDraw.Draw(img)


def panel(x0, y0, x1, y1, color, bg, title, sub=None):
    """A big box with a coloured header band."""
    d.rounded_rectangle((x0, y0, x1, y1), 14, fill=bg, outline=color, width=3)
    band = y0 + (58 if sub else 44)
    d.rounded_rectangle((x0, y0, x1, band), 14, fill=color)
    d.rectangle((x0, band - 14, x1, band), fill=color)
    d.text((x0 + 16, y0 + 9), title, font=font(21, True), fill=WHITE)
    if sub:
        d.text((x0 + 16, y0 + 36), sub, font=font(14), fill=WHITE)


def card(x0, y0, x1, color, title, lines):
    """A small box: a bold title and plain lines. Returns its bottom edge."""
    y1 = y0 + 38 + 21 * len(lines)
    d.rounded_rectangle((x0, y0, x1, y1), 9, fill=WHITE, outline=color, width=2)
    d.text((x0 + 12, y0 + 8), title, font=font(16, True), fill=color)
    for i, line in enumerate(lines):
        d.text((x0 + 12, y0 + 33 + 21 * i), line, font=font(14), fill=INK)
    return y1


def arrow(points, color, label=None, at=None):
    d.line(points, fill=color, width=3, joint="curve")
    (xa, ya), (xb, yb) = points[-2], points[-1]
    if xa == xb:
        s = 1 if yb > ya else -1
        head = [(xb, yb), (xb - 7, yb - 12 * s), (xb + 7, yb - 12 * s)]
    else:
        s = 1 if xb > xa else -1
        head = [(xb, yb), (xb - 12 * s, yb - 7), (xb - 12 * s, yb + 7)]
    d.polygon(head, fill=color)
    if label:
        f = font(15, True)
        x, y = at
        box = d.textbbox((x, y), label, font=f)
        d.rectangle((box[0] - 4, box[1] - 3, box[2] + 4, box[3] + 3), fill=WHITE)
        d.text((x, y), label, font=f, fill=color)


d.text((30, 18), "docrag: one program", font=font(30, True), fill=INK)
d.text((30, 58), "One Rust binary reads and writes the store; no Python. The files on disk are the contract between "
       "the writer and the readers.", font=font(15), fill=MUTED)

# Row 1: the binary.
panel(30, 92, 1470, 445, RUST, RUST_BG, "docrag  ·  one Rust binary",
      "CLI, MCP server and HTTP server read the store; docrag add writes it")
d.text((50, 162), "WRITES", font=font(14, True), fill=RUST)
d.text((790, 162), "READS", font=font(14, True), fill=RUST)
writer_bottom = card(50, 184, 730, RUST, "docrag add  (the writer)", [
    "originals kept byte for byte, read-only, in raw/",
    "Markdown + figure PNGs + a manifest per version, in md/",
    "versions, latest per document; --replace moves the old original to archive/",
    "store lock, atomic renames, interrupted work replayed",
    "search index only when search = true  ·  also: init, index, clean-stages",
])
card(50, writer_bottom + 16, 730, RUST, "docrag ingest  ·  server uploads  ·  syncs", [
    "hand each file to docrag add, run as a child (exit 3: exists, pass --replace)",
    "uploads only with allow_upload = true  ·  SharePoint, OneDrive, GitHub",
])
y = card(790, 184, 1450, RUST, "CLI", [
    "ls  find  grep  read  stat  sources  image  original  search",
    "several stores at once ([[sources]])",
])
y = card(790, y + 14, 1450, RUST, "MCP server  (docrag mcp)", ["same tools, read-only; figures come back as images"])
card(790, y + 14, 1450, RUST, "HTTP server  (docrag serve)", [
    "the same answers for remote clients; no login or TLS: put a proxy in front",
])

# Row 2: what sits beside the binary, and the store.
panel(30, 530, 740, 800, BESIDE, BESIDE_BG, "Beside docrag, in the same folder",
      "in the glibc Linux and Windows bundles; the static Linux bundle has none")
y = card(50, 600, 720, BESIDE, "docmill  (converter for PDF, Office and HTML)", [
    "Docling's standard pipeline, no Python",
    "docling-models/: heron layout + TableFormer, as ONNX (a separate download)",
    "docling-parse resources",
])
card(50, y + 14, 375, BESIDE, "pdfium library", ["words printed inside", "PDF figures"])
card(395, y + 14, 720, BESIDE, "ONNX Runtime library", ["runs docmill's models and", "the search model"])

panel(800, 530, 1470, 800, STORE, STORE_BG, "The store on disk", "local disk or a network share")
f, fb = font(16), font(16, True)
rows = [("raw/", "originals, read-only"), ("md/", "Markdown, figures, a manifest per version"),
        ("archive/", "replaced originals"), (".docrag-index/", "optional search index, in md/")]
for i, (name, what) in enumerate(rows):
    d.text((822, 608 + 34 * i), name, font=fb, fill=INK)
    d.text((980, 608 + 34 * i), what, font=f, fill=INK)
d.text((822, 756), "the contract: docs/STORE_FORMAT.md", font=font(15, True), fill=STORE)

# Arrows.
arrow([(390, 445), (390, 530)], BESIDE, "runs docmill, reads its JSON", (402, 477))
arrow([(700, 445), (700, 488), (900, 488), (900, 530)], RUST, "writes", (760, 477))
arrow([(1300, 530), (1300, 445)], STORE, "reads", (1312, 477))

# Row 3: the two ways to run it.
d.rounded_rectangle((30, 830, 740, 940), 12, fill=LOCAL_BG, outline=LOCAL, width=2)
d.text((46, 840), "Standalone", font=font(19, True), fill=LOCAL)
for i, line in enumerate(["One computer; the store on a local disk or a network share.",
                          "Readers need only docrag. Whoever adds documents also needs docmill.",
                          "Access is whatever the folder permissions allow."]):
    d.text((46, 868 + 22 * i), line, font=font(14), fill=INK)
d.rounded_rectangle((760, 830, 1470, 940), 12, fill=SERVER_BG, outline=SERVER, width=2)
d.text((776, 840), "Server", font=font(19, True), fill=SERVER)
for i, line in enumerate(["docrag serve owns the store; clients use HTTP (no share, no docmill).",
                          "A client's docrag ingest uploads; the server's docrag add converts and stores.",
                          "Same docrag.toml either way; the mode is chosen in config."]):
    d.text((776, 868 + 22 * i), line, font=font(14), fill=INK)

img.save(OUT, optimize=True)
print(OUT)
