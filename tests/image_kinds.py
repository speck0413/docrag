"""Images of every kind the image import reads (Pillow's PNG, JPEG, GIF, BMP and WebP readers), and damaged ones,
made at test time: Pillow-written files in each mode, and hand-built PNG, BMP and JPEG streams for what Pillow does
not write (every PNG colour type and bit depth, interlacing, BMP bit fields and run-length data, arithmetic-coded,
lossless and YCCK JPEG, truncated progressive scans)."""

from __future__ import annotations

import io
import math
import struct
import zlib

from jpeg_streams import Component, encode


def _gradient(mode: str, size=(37, 23)):
    from PIL import Image

    w, h = size
    im = Image.new("RGBA", size)
    im.putdata([((x * 7 + y * 3) % 256, (x * 3 + y * 11) % 256, (x * y) % 256, (x * 5 + y * 9) % 256)
                for y in range(h) for x in range(w)])
    if mode == "RGBA":
        return im
    if mode == "P":
        return im.convert("RGB").quantize(colors=200)
    return im.convert(mode)


def _photo(size=(61, 45)):
    from PIL import Image

    w, h = size
    im = Image.new("RGB", size)
    im.putdata([(int(128 + 120 * math.sin(x / 5.0 + y / 9.0)), int(128 + 100 * math.cos(x / 7.0 - y / 4.0)),
                 (x * 4 + y * 2) % 256) for y in range(h) for x in range(w)])
    return im


def _save(im, fmt: str, **kw) -> bytes:
    b = io.BytesIO()
    im.save(b, fmt, **kw)
    return b.getvalue()


def _chunk(t: bytes, d: bytes) -> bytes:
    return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)


def _png(w, h, bits, color, interlace=0, extra=b"", cycle=True) -> bytes:
    """A PNG with each row filtered by the next of the five filters in turn."""
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    mask = (1 << bits) - 1

    def value(x, y, c):
        return ((x * 13 + y * 7 + c * 29) * 2654435761 >> 7) & mask

    def packed(xs, y):
        if bits == 16:
            return b"".join(struct.pack(">H", value(x, y, c)) for x in xs for c in range(channels))
        if bits == 8:
            return bytes(value(x, y, c) for x in xs for c in range(channels))
        out, acc, n = bytearray(), 0, 0
        for x in xs:
            acc, n = (acc << bits) | value(x, y, 0), n + bits
            if n == 8:
                out.append(acc)
                acc, n = 0, 0
        if n:
            out.append(acc << (8 - n))
        return bytes(out)

    def filtered(rows):
        out, prev, bpp = bytearray(), None, max(1, channels * bits // 8)
        for i, cur in enumerate(rows):
            f = i % 5 if cycle else 0
            enc = bytearray(len(cur))
            for x in range(len(cur)):
                a = cur[x - bpp] if x >= bpp else 0
                b = prev[x] if prev is not None else 0
                c = prev[x - bpp] if prev is not None and x >= bpp else 0
                p = a + b - c
                pred = [0, a, b, (a + b) // 2,
                        a if abs(p - a) <= abs(p - b) and abs(p - a) <= abs(p - c) else b if abs(p - b) <= abs(p - c)
                        else c][f]
                enc[x] = (cur[x] - pred) & 0xFF
            out += bytes([f]) + enc
            prev = cur
        return bytes(out)

    if interlace:
        data = b""
        for x0, y0, dx, dy in ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2),
                               (0, 1, 1, 2)):
            xs, ys = list(range(x0, w, dx)), list(range(y0, h, dy))
            if xs and ys:
                data += filtered([packed(xs, y) for y in ys])
    else:
        data = filtered([packed(range(w), y) for y in range(h)])
    ihdr = struct.pack(">IIBBBBB", w, h, bits, color, 0, 0, interlace)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + extra + _chunk(b"IDAT", zlib.compress(data))
            + _chunk(b"IEND", b""))


def _bmp(w, h, bits, rows, palette=b"", compression=0, header=40, masks=None, topdown=False) -> bytes:
    stride = ((w * bits + 31) >> 3) & ~3
    data = rows if compression in (1, 2) else b"".join(r + b"\0" * (stride - len(r)) for r in rows)
    info = struct.pack("<IiiHHIIiiII", header, w, -h if topdown else h, 1, bits, compression, len(data), 2835, 2835,
                       0, 0)
    if header > 40:
        info += struct.pack("<IIII", *(masks or (0, 0, 0, 0))) + b"\0" * (header - 56)
    elif masks:
        info += struct.pack("<III", *masks[:3])
    offset = 14 + len(info) + len(palette)
    return b"BM" + struct.pack("<IHHI", offset + len(data), 0, 0, offset) + info + palette + data


def _jpeg_scans(data: bytes) -> list[int]:
    """Where each scan (SOS) of a JPEG starts."""
    out, pos = [], 2
    while pos < len(data) - 1:
        marker = data[pos + 1]
        if marker == 0xD9:
            break
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        if marker == 0xDA:
            out.append(pos)
            pos += 2 + length
            while pos < len(data) - 1 and not (data[pos] == 0xFF and data[pos + 1] not in (0, *range(0xD0, 0xD8))):
                pos += 1
            continue
        pos += 2 + length
    return out


def _encoded_jpegs() -> dict[str, bytes]:
    def plane(k):
        return lambda x, y: (x * (3 + k) + y * (5 + 2 * k) + ((x * y) >> 2) * k) % 256

    def ycc(factors=((2, 2), (1, 1), (1, 1))):
        return [Component(i + 1, h, v, plane(i), table=min(i, 1)) for i, (h, v) in enumerate(factors)]

    gray = [Component(1, 1, 1, plane(0))]
    rgb = [Component(ord(ch), 1, 1, plane(i)) for i, ch in enumerate("RGB")]
    progression = [([0, 1, 2], 0, 0, 0, 1), ([0], 1, 5, 0, 2), ([2], 1, 63, 0, 1), ([1], 1, 63, 0, 1),
                   ([0], 6, 63, 0, 2), ([0], 1, 63, 2, 1), ([0, 1, 2], 0, 0, 1, 0), ([2], 1, 63, 1, 0),
                   ([1], 1, 63, 1, 0), ([0], 1, 63, 1, 0)]
    cases = {
        "arith": (ycc(), dict(arithmetic=True)),
        "arith_444_restart": (ycc(((1, 1), (1, 1), (1, 1))), dict(arithmetic=True, restart=2)),
        "arith_conditioning": (ycc(), dict(arithmetic=True, dac={0: (1, 4), 1: (0, 2), 16: 2, 17: 20})),
        "arith_gray_restart": (gray, dict(arithmetic=True, restart=3)),
        "arith_progressive": (ycc(), dict(arithmetic=True, progressive=progression)),
        "arith_progressive_restart": (ycc(), dict(arithmetic=True, restart=1, progressive=[
            ([0, 1, 2], 0, 0, 0, 0), ([0], 1, 63, 0, 1), ([1], 1, 63, 0, 0), ([2], 1, 63, 0, 0),
            ([0], 1, 63, 1, 0)])),
        "ycck": ([Component(i + 1, 1, 1, plane(i), table=min(i, 1)) for i in range(4)], dict(adobe=2, jfif=False)),
        "cmyk_adobe": ([Component(i + 1, 1, 1, plane(i)) for i in range(4)], dict(adobe=0, jfif=False)),
        "rgb_ids": (rgb, dict(jfif=False)),
        "rgb_adobe": ([Component(i + 1, 1, 1, plane(i)) for i in range(3)], dict(adobe=0, jfif=False)),
        "sampling_440": (ycc(((1, 2), (1, 1), (1, 1))), {}),
        "sampling_411": (ycc(((4, 1), (1, 1), (1, 1))), {}),
        "sampling_mixed": (ycc(((2, 2), (1, 2), (2, 1))), {}),
        "no_huffman_tables": (ycc(), dict(dht=False)),
        "restart": (ycc(), dict(restart=5)),
        "fine_quantizers": (ycc(), dict(scale=1)),
        "lossless_gray": (gray, dict(lossless=(1, 0), jfif=False)),
        "lossless_point_transform": (gray, dict(lossless=(4, 2), jfif=False)),
        "lossless_restart": (gray, dict(lossless=(7, 0), restart=37 * 2, jfif=False)),
        "lossless_rgb": (rgb, dict(lossless=(6, 1), jfif=False)),
    }
    for p in (2, 3, 5):
        cases[f"lossless_predictor{p}"] = (gray, dict(lossless=(p, 0), jfif=False))
    out = {f"enc_{name}.jpg": encode(37, 29, comps, **kw) for name, (comps, kw) in cases.items()}
    cut = encode(37, 29, ycc(), arithmetic=True, progressive=progression[:3])
    scans = _jpeg_scans(cut)
    out["enc_arith_progressive_cut.jpg"] = cut[:scans[2]] + b"\xff\xd9"
    out["enc_arith_progressive_cut_inside.jpg"] = cut[:scans[2] - 30] + b"\xff\xd9"
    return out


def kinds() -> dict[str, bytes]:
    """Every image kind the import reads, by file name."""
    from PIL import Image

    out = {}
    for mode in ("1", "L", "LA", "RGB", "RGBA", "P", "I;16"):
        out[f"png_{mode.replace(';', '')}.png"] = _save(_gradient(mode), "PNG")
    for bits in (1, 2, 4):
        out[f"png_P_bits{bits}.png"] = _save(_gradient("RGB").quantize(colors=1 << bits), "PNG", bits=bits)
    out["png_L_transparency.png"] = _save(_gradient("L"), "PNG", transparency=77)
    out["png_RGB_transparency.png"] = _save(_gradient("RGB"), "PNG", transparency=(0, 0, 0))
    out["png_P_transparency.png"] = _save(_gradient("P"), "PNG", transparency=5)
    out["png_P_alphas.png"] = _save(_gradient("P"), "PNG", transparency=bytes(range(0, 200, 3)))
    out["png_icc.png"] = _save(_gradient("RGB"), "PNG", icc_profile=b"profile bytes " * 20)
    out["png_large.png"] = _save(_photo((700, 300)), "PNG")
    out["png_wide.png"] = _save(_photo((20000, 3)), "PNG")
    out["png_large_photo.png"] = _save(_photo((900, 700)), "PNG")
    frames = [_gradient("RGBA", (30, 20)), _photo((30, 20)).convert("RGBA")]
    b = io.BytesIO()
    frames[0].save(b, "PNG", save_all=True, append_images=frames[1:], duration=100)
    out["png_animated.png"] = b.getvalue()
    palette = _chunk(b"PLTE", bytes((i * 37) % 256 for i in range(768)))
    for color, depths in ((0, (1, 2, 4, 8, 16)), (2, (8, 16)), (3, (1, 2, 4, 8)), (4, (8, 16)), (6, (8, 16))):
        for bits in depths:
            for interlace in (0, 1):
                out[f"hand_c{color}_b{bits}_i{interlace}.png"] = _png(13, 11, bits, color, interlace,
                                                                      palette if color == 3 else b"")
    out["hand_short_palette.png"] = _png(9, 9, 8, 3, extra=_chunk(b"PLTE", bytes(range(30))), cycle=False)
    out["hand_gray16_transparency.png"] = _png(9, 9, 16, 0, extra=_chunk(b"tRNS", struct.pack(">H", 300)))
    out["hand_rgb16_transparency.png"] = _png(9, 9, 16, 2, extra=_chunk(b"tRNS", struct.pack(">HHH", 1, 2, 3)))
    out["hand_bilevel_transparency.png"] = _png(9, 9, 1, 0, extra=_chunk(b"tRNS", struct.pack(">H", 1)))
    out["hand_palette_one_transparent.png"] = _png(9, 9, 4, 3, extra=palette + _chunk(b"tRNS", b"\xff\xff\x00\xff"))
    out["hand_1x1.png"] = _png(1, 1, 8, 6)

    photo = _photo()
    for sub in (0, 1, 2):
        out[f"jpeg_sub{sub}.jpg"] = _save(photo, "JPEG", subsampling=sub, quality=85)
        out[f"jpeg_sub{sub}_progressive.jpg"] = _save(photo, "JPEG", subsampling=sub, quality=70, progressive=True)
    out["jpeg_odd_size.jpg"] = _save(_photo((33, 17)), "JPEG", subsampling=2)
    out["jpeg_1x1.jpg"] = _save(_photo((1, 1)), "JPEG", subsampling=2)
    out["jpeg_narrow.jpg"] = _save(_photo((3, 70)), "JPEG", subsampling=1)
    out["jpeg_gray.jpg"] = _save(photo.convert("L"), "JPEG")
    out["jpeg_gray_progressive.jpg"] = _save(photo.convert("L"), "JPEG", progressive=True)
    out["jpeg_cmyk.jpg"] = _save(photo.convert("CMYK"), "JPEG")
    out["jpeg_cmyk_progressive.jpg"] = _save(photo.convert("CMYK"), "JPEG", progressive=True)
    out["jpeg_icc.jpg"] = _save(photo, "JPEG", icc_profile=b"p" * 70000)
    out["jpeg_q100.jpg"] = _save(photo, "JPEG", quality=100, subsampling=0)
    out["jpeg_q5.jpg"] = _save(photo, "JPEG", quality=5)
    out["jpeg_optimized.jpg"] = _save(photo, "JPEG", optimize=True)
    out["jpeg_restart.jpg"] = _save(photo, "JPEG", restart_marker_blocks=3)
    out["jpeg_large.jpg"] = _save(_photo((900, 700)), "JPEG", quality=95, progressive=True)
    out["jpeg_large_baseline.jpg"] = _save(_photo((900, 700)), "JPEG", quality=95)
    progressive = _save(_photo((80, 64)), "JPEG", progressive=True, quality=80)
    scans = _jpeg_scans(progressive)
    for k in (1, 2, 3, 5):
        out[f"jpeg_progressive_cut{k}.jpg"] = progressive[:scans[k]] + b"\xff\xd9"
    baseline = _save(_photo((64, 64)), "JPEG", quality=90)
    out["jpeg_cut.jpg"] = baseline[:len(baseline) * 2 // 3] + b"\xff\xd9"
    out.update(_encoded_jpegs())

    out["gif_P.gif"] = _save(_gradient("P"), "GIF")
    out["gif_L.gif"] = _save(_gradient("L"), "GIF")
    out["gif_transparency.gif"] = _save(_gradient("P"), "GIF", transparency=3)
    out["gif_L_transparency.gif"] = _save(_gradient("L"), "GIF", transparency=40)
    out["gif_interlaced.gif"] = _save(_photo((40, 30)).quantize(64), "GIF", interlace=True)
    out["gif_bilevel.gif"] = _save(_gradient("1"), "GIF")
    b = io.BytesIO()
    first = _photo((30, 20)).quantize(32)
    first.save(b, "GIF", save_all=True, append_images=[_gradient("P", (30, 20))], duration=100, loop=0)
    out["gif_animated.gif"] = b.getvalue()

    for mode in ("1", "L", "P", "RGB", "RGBA"):
        out[f"bmp_{mode}.bmp"] = _save(_gradient(mode), "BMP")
    w, h = 13, 7
    pal16 = b"".join(bytes((i * 16, 255 - i * 16, (i * 77) % 256, 0)) for i in range(16))
    pal256 = b"".join(bytes(((i * 3) % 256, (i * 5) % 256, (i * 7) % 256, 0)) for i in range(256))
    rows4 = [bytes(((x * 2 + y) % 16) << 4 | ((x * 2 + 1 + y) % 16) for x in range((w + 1) // 2)) for y in range(h)]
    out["bmp_4bit.bmp"] = _bmp(w, h, 4, rows4, pal16)
    out["bmp_4bit_top_down.bmp"] = _bmp(w, h, 4, rows4, pal16, topdown=True)
    out["bmp_1bit_colours.bmp"] = _bmp(w, h, 1, [bytes(((x * 37 + y * 11) & 0xFF) for x in range(2)) for y in range(h)],
                                       bytes((10, 20, 30, 0, 200, 100, 50, 0)))
    rows16 = [b"".join(struct.pack("<H", (x * 2311 + y * 977) & 0xFFFF) for x in range(w)) for y in range(h)]
    out["bmp_16bit.bmp"] = _bmp(w, h, 16, rows16)
    out["bmp_16bit_565.bmp"] = _bmp(w, h, 16, rows16, compression=3, masks=(0xF800, 0x7E0, 0x1F))
    rows32 = [b"".join(struct.pack("<I", (x * 2654435761 + y * 40503) & 0xFFFFFFFF) for x in range(w)) for y in range(h)]
    for i, m in enumerate([(0xFF0000, 0xFF00, 0xFF, 0), (0xFF000000, 0xFF0000, 0xFF00, 0xFF),
                           (0xFF, 0xFF00, 0xFF0000, 0xFF000000), (0xFF0000, 0xFF00, 0xFF, 0xFF000000)]):
        out[f"bmp_32bit_fields{i}.bmp"] = _bmp(w, h, 32, rows32, compression=3, masks=m, header=56)
    out["bmp_32bit.bmp"] = _bmp(w, h, 32, rows32)
    rows24 = [bytes(((x * 3 + c) * 41 + y * 13) & 0xFF for x in range(w) for c in range(3)) for y in range(h)]
    out["bmp_24bit_v5.bmp"] = _bmp(w, h, 24, rows24, header=124)
    out["bmp_24bit_core.bmp"] = (b"BM" + struct.pack("<IHHI", 0, 0, 0, 26) + struct.pack("<IHHHH", 12, w, h, 1, 24)
                                 + b"".join(r + b"\0" * (((w * 24 + 31) >> 3 & ~3) - len(r)) for r in rows24))
    rle8 = b"".join(bytes((3, y * 10, 0, 5)) + bytes(range(y, y + 5)) + b"\0" + bytes((4, 200, 0, 0))
                    for y in range(h)) + b"\0\x01"
    out["bmp_rle8.bmp"] = _bmp(w, h, 8, rle8, pal256, compression=1)
    rle4 = b"".join(bytes((5, 0x1F, 0, 5, 0x23, 0x45, 0x60, 0, 3, 0xA9, 0, 0)) for _ in range(h)) + b"\0\x01"
    out["bmp_rle4.bmp"] = _bmp(w, h, 4, rle4, pal16, compression=2)
    out["bmp_8bit_gray.bmp"] = _bmp(w, h, 8, [bytes(((x * 17 + y * 5) % 256) for x in range(w)) for y in range(h)],
                                    b"".join(bytes((i, i, i, 0)) for i in range(256)))

    for name, kw in (("lossy", {"quality": 80}), ("lossless", {"lossless": True}),
                     ("exact", {"lossless": True, "exact": True})):
        out[f"webp_{name}.webp"] = _save(photo, "WEBP", **kw)
        out[f"webp_{name}_alpha.webp"] = _save(_gradient("RGBA"), "WEBP", **kw)
    out["webp_icc.webp"] = _save(photo, "WEBP", icc_profile=b"icc!" * 33)
    for name, frames, kw in (("webp_animated.webp", [_gradient("RGBA", (30, 20)), _photo((30, 20))], {}),
                             ("webp_animated_lossless.webp", [_photo((30, 20)), _photo((30, 20)).rotate(90)],
                              {"lossless": True})):
        b = io.BytesIO()
        frames[0].save(b, "WEBP", save_all=True, append_images=frames[1:], duration=100, **kw)
        out[name] = b.getvalue()
    assert all(Image.open(io.BytesIO(data)).format for data in out.values())
    return out


def damaged() -> dict[str, bytes]:
    """Images the import refuses, each with the reason Python gives."""
    good = kinds()
    png = good["png_RGB.png"]
    out = {
        "not_an_image.png": b"plain text, not a picture\n",
        "png_truncated.png": png[:len(png) // 2],
        "png_bad_crc.png": png[:29] + bytes([png[29] ^ 1]) + png[30:],
        "png_huge.png": _chunk_png_header(30000, 30000),
        "bmp_rle_short.bmp": _bmp(13, 7, 8, bytes((5, 9, 0, 1)), b"\0" * 1024, compression=1),
        "jpeg_lossless_arith.jpg": encode(9, 9, [Component(1, 1, 1, lambda x, y: x * y)], lossless=(1, 0),
                                          arithmetic=True, jfif=False),
        "jpeg_lossless_ycc.jpg": encode(9, 9, [Component(i + 1, 1, 1, lambda x, y: x + y) for i in range(3)],
                                        lossless=(1, 0)),
        "gif_truncated.gif": good["gif_P.gif"][:40],
        "webp_truncated.webp": good["webp_lossy.webp"][:60],
    }
    return out


def _chunk_png_header(w: int, h: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(b"\0" * 64)) + _chunk(b"IEND", b""))
