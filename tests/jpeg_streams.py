"""JPEG files Pillow cannot write, for the image-import tests: arithmetic coding (sequential and progressive, with
conditioning tables), the lossless process, YCCK, unusual sampling factors, restart intervals and scans without
Huffman tables. The streams follow libjpeg's encoders (jcarith.c, jchuff.c, jcdiffct.c); what the tests check is
that both writers decode the same bytes to the same pixels."""

from __future__ import annotations

import io
import math
import struct

NATURAL = [0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7,
           14, 21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46,
           53, 60, 61, 54, 47, 55, 62, 63]

ARITAB = [  # (Qe, Next_Index_LPS, Next_Index_MPS, Switch_MPS), jaricom.c
    (0x5a1d, 1, 1, 1), (0x2586, 14, 2, 0), (0x1114, 16, 3, 0), (0x080b, 18, 4, 0), (0x03d8, 20, 5, 0),
    (0x01da, 23, 6, 0), (0x00e5, 25, 7, 0), (0x006f, 28, 8, 0), (0x0036, 30, 9, 0), (0x001a, 33, 10, 0),
    (0x000d, 35, 11, 0), (0x0006, 9, 12, 0), (0x0003, 10, 13, 0), (0x0001, 12, 13, 0), (0x5a7f, 15, 15, 1),
    (0x3f25, 36, 16, 0), (0x2cf2, 38, 17, 0), (0x207c, 39, 18, 0), (0x17b9, 40, 19, 0), (0x1182, 42, 20, 0),
    (0x0cef, 43, 21, 0), (0x09a1, 45, 22, 0), (0x072f, 46, 23, 0), (0x055c, 48, 24, 0), (0x0406, 49, 25, 0),
    (0x0303, 51, 26, 0), (0x0240, 52, 27, 0), (0x01b1, 54, 28, 0), (0x0144, 56, 29, 0), (0x00f5, 57, 30, 0),
    (0x00b7, 59, 31, 0), (0x008a, 60, 32, 0), (0x0068, 62, 33, 0), (0x004e, 63, 34, 0), (0x003b, 32, 35, 0),
    (0x002c, 33, 9, 0), (0x5ae1, 37, 37, 1), (0x484c, 64, 38, 0), (0x3a0d, 65, 39, 0), (0x2ef1, 67, 40, 0),
    (0x261f, 68, 41, 0), (0x1f33, 69, 42, 0), (0x19a8, 70, 43, 0), (0x1518, 72, 44, 0), (0x1177, 73, 45, 0),
    (0x0e74, 74, 46, 0), (0x0bfb, 75, 47, 0), (0x09f8, 77, 48, 0), (0x0861, 78, 49, 0), (0x0706, 79, 50, 0),
    (0x05cd, 48, 51, 0), (0x04de, 50, 52, 0), (0x040f, 50, 53, 0), (0x0363, 51, 54, 0), (0x02d4, 52, 55, 0),
    (0x025c, 53, 56, 0), (0x01f8, 54, 57, 0), (0x01a4, 55, 58, 0), (0x0160, 56, 59, 0), (0x0125, 57, 60, 0),
    (0x00f6, 58, 61, 0), (0x00cb, 59, 62, 0), (0x00ab, 61, 63, 0), (0x008f, 61, 32, 0), (0x5b12, 65, 65, 1),
    (0x4d04, 80, 66, 0), (0x412c, 81, 67, 0), (0x37d8, 82, 68, 0), (0x2fe8, 83, 69, 0), (0x293c, 84, 70, 0),
    (0x2379, 86, 71, 0), (0x1edf, 87, 72, 0), (0x1aa9, 87, 73, 0), (0x174e, 72, 74, 0), (0x1424, 72, 75, 0),
    (0x119c, 74, 76, 0), (0x0f6b, 74, 77, 0), (0x0d51, 75, 78, 0), (0x0bb6, 77, 79, 0), (0x0a40, 77, 48, 0),
    (0x5832, 80, 81, 1), (0x4d1c, 88, 82, 0), (0x438e, 89, 83, 0), (0x3bdd, 90, 84, 0), (0x34ee, 91, 85, 0),
    (0x2eae, 92, 86, 0), (0x299a, 93, 87, 0), (0x2516, 86, 71, 0), (0x5570, 88, 89, 1), (0x4ca9, 95, 90, 0),
    (0x44d9, 96, 91, 0), (0x3e22, 97, 92, 0), (0x3824, 99, 93, 0), (0x32b4, 99, 94, 0), (0x2e17, 93, 86, 0),
    (0x56a8, 95, 96, 1), (0x4f46, 101, 97, 0), (0x47e5, 102, 98, 0), (0x41cf, 103, 99, 0), (0x3c3d, 104, 100, 0),
    (0x375e, 99, 93, 0), (0x5231, 105, 102, 0), (0x4c0f, 106, 103, 0), (0x4639, 107, 104, 0), (0x415e, 103, 99, 0),
    (0x5627, 105, 106, 1), (0x50e7, 108, 107, 0), (0x4b85, 109, 103, 0), (0x5597, 110, 109, 0), (0x504f, 111, 107, 0),
    (0x5a10, 110, 111, 1), (0x5522, 112, 109, 0), (0x59eb, 112, 111, 1), (0x5a1d, 113, 113, 0),
]

COS = [[math.cos((2 * x + 1) * u * math.pi / 16) for x in range(8)] for u in range(8)]


def segment(marker: int, body: bytes) -> bytes:
    return struct.pack(">HH", 0xFF00 | marker, len(body) + 2) + body


def standard_tables() -> list[tuple[int, int, bytes, bytes]]:
    """The Huffman tables Pillow's baseline encoder writes (libjpeg's standard ones): (class, id, bits, values)."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buf, "JPEG")
    data, pos, out = buf.getvalue(), 2, []
    while data[pos + 1] != 0xDA:
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        if data[pos + 1] == 0xC4:
            body, i = data[pos + 4:pos + 2 + length], 0
            while i < len(body):
                bits = body[i + 1:i + 17]
                n = sum(bits)
                out.append((body[i] >> 4, body[i] & 15, bits, body[i + 17:i + 17 + n]))
                i += 17 + n
        pos += 2 + length
    return out


def codes(bits: bytes, values: bytes) -> dict[int, tuple[int, int]]:
    out, code, k = {}, 0, 0
    for length in range(1, 17):
        for _ in range(bits[length - 1]):
            out[values[k]] = (code, length)
            code, k = code + 1, k + 1
        code <<= 1
    return out


class BitWriter:
    def __init__(self, out: bytearray):
        self.out, self.acc, self.n = out, 0, 0

    def put(self, value: int, length: int) -> None:
        self.acc = (self.acc << length) | (value & ((1 << length) - 1))
        self.n += length
        while self.n >= 8:
            b = (self.acc >> (self.n - 8)) & 0xFF
            self.out.append(b)
            if b == 0xFF:
                self.out.append(0)
            self.n -= 8
        self.acc &= (1 << self.n) - 1

    def flush(self) -> None:
        if self.n:
            self.put((1 << (8 - self.n)) - 1, 8 - self.n)


class ArithWriter:
    """jcarith.c's arith_encode and finish_pass."""

    def __init__(self, out: bytearray):
        self.out = out
        self.c, self.a, self.sc, self.zc, self.ct, self.buffer = 0, 0x10000, 0, 0, 11, -1

    def zeros(self) -> None:
        self.out += b"\0" * self.zc
        self.zc = 0

    def encode(self, stats: list[int], i: int, val: int) -> None:
        sv = stats[i]
        qe, lps, mps, switch = ARITAB[sv & 0x7F]
        self.a -= qe
        if val != (sv >> 7):
            if self.a >= qe:
                self.c += self.a
                self.a = qe
            stats[i] = (sv & 0x80) ^ ((switch << 7) | lps)
        else:
            if self.a >= 0x8000:
                return
            if self.a < qe:
                self.c += self.a
                self.a = qe
            stats[i] = (sv & 0x80) ^ mps
        while True:
            self.a <<= 1
            self.c <<= 1
            self.ct -= 1
            if self.ct == 0:
                temp = self.c >> 19
                if temp > 0xFF:
                    if self.buffer >= 0:
                        self.zeros()
                        self.out.append((self.buffer + 1) & 0xFF)
                        if self.buffer + 1 == 0xFF:
                            self.out.append(0)
                    self.zc += self.sc
                    self.sc = 0
                    self.buffer = temp & 0xFF
                elif temp == 0xFF:
                    self.sc += 1
                else:
                    if self.buffer == 0:
                        self.zc += 1
                    elif self.buffer >= 0:
                        self.zeros()
                        self.out.append(self.buffer)
                    if self.sc:
                        self.zeros()
                        self.out += b"\xff\x00" * self.sc
                        self.sc = 0
                    self.buffer = temp & 0xFF
                self.c &= 0x7FFFF
                self.ct += 8
            if self.a >= 0x8000:
                break

    def finish(self) -> None:
        temp = (self.a - 1 + self.c) & 0xFFFF0000
        self.c = temp + 0x8000 if temp < self.c else temp
        self.c <<= self.ct
        if self.c & 0xF8000000:
            if self.buffer >= 0:
                self.zeros()
                self.out.append((self.buffer + 1) & 0xFF)
                if self.buffer + 1 == 0xFF:
                    self.out.append(0)
            self.zc += self.sc
            self.sc = 0
        else:
            if self.buffer == 0:
                self.zc += 1
            elif self.buffer >= 0:
                self.zeros()
                self.out.append(self.buffer)
            if self.sc:
                self.zeros()
                self.out += b"\xff\x00" * self.sc
                self.sc = 0
        if self.c & 0x7FFF800:
            self.zeros()
            self.out.append((self.c >> 19) & 0xFF)
            if (self.c >> 19) & 0xFF == 0xFF:
                self.out.append(0)
            if self.c & 0x7F800:
                self.out.append((self.c >> 11) & 0xFF)
                if (self.c >> 11) & 0xFF == 0xFF:
                    self.out.append(0)


def category(v: int) -> int:
    return abs(v).bit_length()


class Component:
    def __init__(self, cid: int, h: int, v: int, sample, tq: int = 0, table: int = 0):
        self.id, self.h, self.v, self.sample, self.tq, self.table = cid, h, v, sample, tq, table


def quant_table(scale: int) -> list[int]:
    return [max(1, min(255, (8 + (k % 8) + (k // 8)) * scale // 8)) for k in range(64)]


def encode(width: int, height: int, comps: list[Component], *, arithmetic=False, progressive=None, lossless=None,
           restart=0, adobe=None, jfif=True, dht=True, dac=None, scale=8) -> bytes:
    """A JPEG file. `progressive`: scans as (component indexes, Ss, Se, Ah, Al); `lossless`: (predictor, Pt);
    `adobe`: the APP14 transform; `dac`: {table: (L, U)} for DC and {table + 16: K} for AC conditioning."""
    hmax, vmax = max(c.h for c in comps), max(c.v for c in comps)
    mcux, mcuy = -(-width // (8 * hmax)), -(-height // (8 * vmax))
    if lossless:
        mcux, mcuy = -(-width // hmax), -(-height // vmax)
    qt = quant_table(scale)
    for c in comps:
        c.w, c.hgt = -(-width * c.h // hmax), -(-height * c.v // vmax)
        if lossless:
            continue
        c.bw, c.bh = mcux * c.h, mcuy * c.v
        c.coef = []
        for by in range(c.bh):
            row = []
            for bx in range(c.bw):
                s = [[c.sample(min(bx * 8 + x, c.w - 1), min(by * 8 + y, c.hgt - 1)) - 128 for x in range(8)]
                     for y in range(8)]
                block = [0] * 64
                for u in range(8):
                    for v in range(8):
                        acc = sum(s[y][x] * COS[v][x] * COS[u][y] for y in range(8) for x in range(8))
                        cu, cv = (1 / math.sqrt(2) if u == 0 else 1), (1 / math.sqrt(2) if v == 0 else 1)
                        block[u * 8 + v] = round(acc * cu * cv / 4 / qt[u * 8 + v])
                row.append(block)
            c.coef.append(row)

    out = bytearray(b"\xff\xd8")
    if jfif:
        out += segment(0xE0, b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0")
    if adobe is not None:
        out += segment(0xEE, b"Adobe" + struct.pack(">HHHB", 100, 0, 0, adobe))
    if not lossless:
        out += segment(0xDB, bytes([0]) + bytes(qt[NATURAL[k]] for k in range(64)))
    if lossless:
        sof = 0xCB if arithmetic else 0xC3
    elif progressive:
        sof = 0xCA if arithmetic else 0xC2
    else:
        sof = 0xC9 if arithmetic else 0xC1
    out += segment(sof, struct.pack(">BHHB", 8, height, width, len(comps))
                   + b"".join(bytes([c.id, c.h << 4 | c.v, 0 if lossless else c.tq]) for c in comps))
    tables = standard_tables()
    huff = {}
    for cls, tid, bits, values in tables:
        huff[(cls, tid)] = codes(bits, values)
    if not arithmetic and dht:
        out += segment(0xC4, b"".join(bytes([cls << 4 | tid]) + bits + values for cls, tid, bits, values in tables))
    if arithmetic and dac:
        out += segment(0xCC, b"".join(bytes([k >> 4 << 4 | (k & 15), v[1] << 4 | v[0] if isinstance(v, tuple) else v])
                                      for k, v in dac.items()))
    if restart:
        out += segment(0xDD, struct.pack(">H", restart))
    conditioning = dac or {}
    scans = progressive or [(list(range(len(comps))), 0, 0 if lossless else 63, 0, 0)]
    for idx, ss, se, ah, al in scans:
        sc = [comps[i] for i in idx]
        if lossless:
            ss = lossless[0]
            al = lossless[1]
        out += segment(0xDA, bytes([len(sc)]) + b"".join(bytes([c.id, c.table << 4 | c.table]) for c in sc)
                       + bytes([ss, se, ah << 4 | al]))
        data = bytearray()
        if lossless:
            _lossless_scan(data, comps, mcux, mcuy, hmax, vmax, lossless, restart, arithmetic, huff)
        else:
            _scan(data, sc, mcux, mcuy, ss, se, ah, al, restart, arithmetic, huff, conditioning)
        out += data
    out += b"\xff\xd9"
    return bytes(out)


def _units(sc, mcux, mcuy):
    """The scan's MCUs, each a list of (component, block x, block y)."""
    if len(sc) == 1:
        c = sc[0]
        return [[(c, bx, by)] for by in range(-(-c.hgt // 8)) for bx in range(-(-c.w // 8))]
    return [[(c, mx * c.h + x, my * c.v + y) for c in sc for y in range(c.v) for x in range(c.h)]
            for my in range(mcuy) for mx in range(mcux)]


def _shift(v: int, al: int) -> int:
    return v >> al if v >= 0 else -((-v) >> al)


def _scan(data, sc, mcux, mcuy, ss, se, ah, al, restart, arithmetic, huff, conditioning):
    units = _units(sc, mcux, mcuy)
    bits = None if arithmetic else BitWriter(data)
    coder = ArithWriter(data) if arithmetic else None
    state = {}

    def reset():
        state.update(last={c.id: 0 for c in sc}, ctx={c.id: 0 for c in sc},
                     dc={t: [0] * 64 for t in range(4)}, ac={t: [0] * 256 for t in range(4)}, fixed=[113], eobrun=0)

    reset()
    for n, unit in enumerate(units):
        if restart and n and n % restart == 0:
            if arithmetic:
                coder.finish()
            else:
                bits.flush()
            data += bytes([0xFF, 0xD0 + (n // restart - 1) % 8])
            if arithmetic:
                coder.__init__(data)
            reset()
        for c, bx, by in unit:
            block = c.coef[by][bx]
            if arithmetic:
                _arith_block(coder, state, c, block, ss, se, ah, al, conditioning)
            else:
                _huff_block(bits, state, c, block, huff)
    if arithmetic:
        coder.finish()
    else:
        bits.flush()


def _huff_block(bits, state, c, block, huff):
    dc, ac = huff[(0, c.table)], huff[(1, c.table)]
    diff = block[0] - state["last"][c.id]
    state["last"][c.id] = block[0]
    s = category(diff)
    bits.put(*dc[s])
    if s:
        bits.put(diff if diff > 0 else diff - 1, s)
    run = 0
    for k in range(1, 64):
        v = block[NATURAL[k]]
        if v == 0:
            run += 1
            continue
        while run > 15:
            bits.put(*ac[0xF0])
            run -= 16
        s = category(v)
        bits.put(*ac[run << 4 | s])
        bits.put(v if v > 0 else v - 1, s)
        run = 0
    if run:
        bits.put(*ac[0x00])


def _arith_block(e, state, c, block, ss, se, ah, al, conditioning):
    t = c.table
    if ss == 0 and ah == 0:  # DC (first or sequential)
        stats, L, U = state["dc"][t], *conditioning.get(t, (0, 1))
        v0 = _shift(block[0], al) if se == 0 else block[0]
        st = state["ctx"][c.id]
        v = v0 - state["last"][c.id]
        if v == 0:
            e.encode(stats, st, 0)
            state["ctx"][c.id] = 0
        else:
            state["last"][c.id] = v0
            e.encode(stats, st, 1)
            if v > 0:
                e.encode(stats, st + 1, 0)
                st += 2
                state["ctx"][c.id] = 4
            else:
                v = -v
                e.encode(stats, st + 1, 1)
                st += 3
                state["ctx"][c.id] = 8
            m = 0
            v -= 1
            if v:
                e.encode(stats, st, 1)
                m, v2, st = 1, v, 20
                v2 >>= 1
                while v2:
                    e.encode(stats, st, 1)
                    m <<= 1
                    st += 1
                    v2 >>= 1
            e.encode(stats, st, 0)
            if m < (1 << L) >> 1:
                state["ctx"][c.id] = 0
            elif m > (1 << U) >> 1:
                state["ctx"][c.id] += 8
            st += 14
            m >>= 1
            while m:
                e.encode(stats, st, 1 if m & v else 0)
                m >>= 1
        if se == 0:
            return
        ss = 1
    elif ss == 0:  # DC refinement
        e.encode(state["fixed"], 0, (block[0] >> al) & 1)
        return
    stats, K = state["ac"][t], conditioning.get(t + 16, 5)
    if ah == 0:  # AC first (or sequential)
        vals = [_shift(block[NATURAL[k]], al) for k in range(64)]
        ke = se
        while ke >= ss and vals[ke] == 0:
            ke -= 1
        k = ss
        while k <= ke:
            st = 3 * (k - 1)
            e.encode(stats, st, 0)
            while vals[k] == 0:
                e.encode(stats, st + 1, 0)
                st += 3
                k += 1
            e.encode(stats, st + 1, 1)
            v = vals[k]
            if v > 0:
                e.encode(state["fixed"], 0, 0)
            else:
                v = -v
                e.encode(state["fixed"], 0, 1)
            st += 2
            m = 0
            v -= 1
            if v:
                e.encode(stats, st, 1)
                m, v2 = 1, v >> 1
                if v2:
                    e.encode(stats, st, 1)
                    m <<= 1
                    st = 189 if k <= K else 217
                    v2 >>= 1
                    while v2:
                        e.encode(stats, st, 1)
                        m <<= 1
                        st += 1
                        v2 >>= 1
            e.encode(stats, st, 0)
            st += 14
            m >>= 1
            while m:
                e.encode(stats, st, 1 if m & v else 0)
                m >>= 1
            k += 1
        if k <= se:
            e.encode(stats, 3 * (k - 1), 1)
        return
    # AC refinement
    absval = [abs(block[NATURAL[k]]) for k in range(64)]
    ke = se
    while ke >= ss and not absval[ke] >> al:
        ke -= 1
    kex = ke
    while kex >= ss and not absval[kex] >> ah:
        kex -= 1
    k = ss
    while k <= ke:
        st = 3 * (k - 1)
        if k > kex:
            e.encode(stats, st, 0)
        while True:
            v = absval[k] >> al
            if v:
                if v >> 1:
                    e.encode(stats, st + 2, v & 1)
                else:
                    e.encode(stats, st + 1, 1)
                    e.encode(state["fixed"], 0, 1 if block[NATURAL[k]] < 0 else 0)
                break
            e.encode(stats, st + 1, 0)
            st += 3
            k += 1
        k += 1
    if k <= se:
        e.encode(stats, 3 * (k - 1), 1)


def _lossless_scan(data, comps, mcux, mcuy, hmax, vmax, lossless, restart, arithmetic, huff):
    """jcdiffct.c with one sample per component in each MCU (all sampling factors 1); `restart` counts MCUs."""
    predictor, pt = lossless
    bits = BitWriter(data)
    width, height = mcux, mcuy
    first_row = True
    for y in range(height):
        if restart and y and (y * width) % restart == 0:
            bits.flush()
            data += bytes([0xFF, 0xD0 + ((y * width) // restart - 1) % 8])
            first_row = True
        for x in range(width):
            for c in comps:
                s = lambda xx, yy: c.sample(xx, yy) >> pt  # noqa: E731
                if first_row:
                    px = 1 << (8 - pt - 1) if x == 0 else s(x - 1, y)
                elif x == 0:
                    px = s(x, y - 1)
                else:
                    ra, rb, rc = s(x - 1, y), s(x, y - 1), s(x - 1, y - 1)
                    px = [0, ra, rb, rc, ra + rb - rc, ra + ((rb - rc) >> 1), rb + ((ra - rc) >> 1),
                          (ra + rb) >> 1][predictor]
                diff = (s(x, y) - px) & 0xFFFF
                if diff >= 0x8000:
                    diff -= 0x10000
                n = category(diff)
                bits.put(*huff[(0, c.table)][n])
                if n and n < 16:
                    bits.put(diff if diff > 0 else diff - 1, n)
        first_row = False
    bits.flush()
