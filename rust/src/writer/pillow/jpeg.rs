//! JpegImagePlugin.py and the libjpeg-turbo 3.2 decoder it drives (JpegDecode.c), with the settings Pillow uses:
//! the default colour space guess, the "islow" integer IDCT, fancy upsampling, and no scaling. Huffman and
//! arithmetic coding, sequential and progressive, and the lossless process are all read as libjpeg-turbo reads
//! them, including its handling of damaged data (zero bits after a marker, resynchronising at restart markers).
//! Every failure here is an OSError in Python.

use super::{be16, bomb_check, to_rgba, Failure, Mode, Result, Rgba, Transparency};

const OS: Failure = Failure::Os;

pub fn open(data: &[u8]) -> Result<Rgba> {
    let header = python_open(data)?;
    let (w, h) = (header.width as usize, header.height as usize);
    bomb_check(w as u64, h as u64)?;
    let samples = decode(data, header.layers)?;
    let n = w * h;
    let image = match header.layers {
        1 => Mode::L(samples),
        3 => {
            let mut v = Vec::with_capacity(n * 4);
            for p in samples.as_chunks::<3>().0 {
                v.extend_from_slice(&[p[0], p[1], p[2], 255]);
            }
            Mode::Rgb(v)
        }
        // rawmode "CMYK;I": Adobe's inverted CMYK.
        _ => Mode::Cmyk(samples.iter().map(|&v| !v).collect()),
    };
    Ok(Rgba { width: header.width, height: header.height, pixels: to_rgba(image, &Transparency::None)?, icc: header.icc })
}

struct Header {
    width: u32,
    height: u32,
    layers: u8,
    icc: Option<Vec<u8>>,
}

/// `JpegImageFile._open`: the markers up to the first scan, as Python reads them.
fn python_open(data: &[u8]) -> Result<Header> {
    let mut pos = 3;
    let mut s: Vec<u8> = vec![0xff];
    let (mut width, mut height, mut layers) = (0u32, 0u32, 0u8);
    let mut icclist: Vec<&[u8]> = Vec::new();
    let mut icc: Option<Vec<u8>> = None;
    let mut seen_sof = false;
    let read = |pos: &mut usize, n: usize| -> &[u8] {
        let b = &data[(*pos).min(data.len())..(*pos + n).min(data.len())];
        *pos += b.len();
        b
    };
    // A segment: its two length bytes, then `_safe_read(length - 2)`.
    let segment = |pos: &mut usize| -> Result<&[u8]> {
        let len = be16(read(pos, 2), 0).ok_or(OS)? as i64 - 2;
        if len < 0 {
            return Err(OS); // fp.read(negative) reads the rest: never a valid JPEG here
        }
        let body = data.get(*pos..*pos + len as usize).ok_or(OS)?;
        *pos += len as usize;
        Ok(body)
    };
    loop {
        if s.is_empty() {
            return Err(OS); // the file ended before a scan: no tile to load
        }
        if s[0] != 0xff {
            s = read(&mut pos, 1).to_vec();
            continue;
        }
        s.extend_from_slice(read(&mut pos, 1));
        if s.len() < 2 {
            return Err(OS);
        }
        let marker = u16::from_be_bytes([s[0], s[1]]);
        match marker {
            0xffc0..=0xffcf if marker != 0xffc4 && marker != 0xffc8 && marker != 0xffcc => {
                let b = segment(&mut pos)?;
                height = be16(b, 1).ok_or(OS)? as u32;
                width = be16(b, 3).ok_or(OS)? as u32;
                if *b.first().ok_or(OS)? != 8 {
                    return Err(OS);
                }
                layers = *b.get(5).ok_or(OS)?;
                if !matches!(layers, 1 | 3 | 4) {
                    return Err(OS);
                }
                seen_sof = true;
                if !icclist.is_empty() {
                    icclist.sort();
                    let count = *icclist[0].get(13).ok_or(OS)? as usize;
                    icc = if count == icclist.len() {
                        Some(icclist.iter().flat_map(|p| p[14..].iter().copied()).collect())
                    } else {
                        None
                    };
                    icclist.clear();
                }
            }
            0xffde => {
                // DHP is read as a frame header too.
                let b = segment(&mut pos)?;
                height = be16(b, 1).ok_or(OS)? as u32;
                width = be16(b, 3).ok_or(OS)? as u32;
                if *b.first().ok_or(OS)? != 8 {
                    return Err(OS);
                }
                layers = *b.get(5).ok_or(OS)?;
                if !matches!(layers, 1 | 3 | 4) {
                    return Err(OS);
                }
                seen_sof = true;
            }
            0xffdb => {
                let mut b = segment(&mut pos)?;
                while !b.is_empty() {
                    let len = 1 + if b[0] / 16 == 0 { 64 } else { 128 };
                    if b.len() < len {
                        return Err(OS);
                    }
                    b = &b[len..];
                }
            }
            0xffe0..=0xffef => {
                let b = segment(&mut pos)?;
                if marker == 0xffe2 && b.starts_with(b"ICC_PROFILE\0") {
                    icclist.push(b);
                }
            }
            0xffc4 | 0xffcc | 0xffda | 0xffdc | 0xffdd | 0xffdf | 0xfffe => {
                segment(&mut pos)?;
                if marker == 0xffda {
                    break;
                }
            }
            0xffc8 | 0xffd0..=0xffd9 | 0xfff0..=0xfffd => {}
            0xffff => {
                s = vec![0xff];
                continue;
            }
            0xff00 => {
                s = read(&mut pos, 1).to_vec();
                continue;
            }
            _ => return Err(OS), // "no marker found"
        }
        s = read(&mut pos, 1).to_vec();
    }
    if !seen_sof || width == 0 || height == 0 {
        return Err(OS);
    }
    Ok(Header { width, height, layers, icc: icc.filter(|p| !p.is_empty()) })
}

// ---------- libjpeg-turbo ----------

/// `jpeg_natural_order`, with the 16 extra entries that keep corrupt data inside the block.
pub(super) const NATURAL: [usize; 80] = [
    0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14, 21,
    28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61,
    54, 47, 55, 62, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63,
];

#[derive(Clone)]
struct HuffTable {
    bits: [u8; 17],
    values: [u8; 256],
}

/// `d_derived_tbl`.
pub(super) struct Derived {
    maxcode: [i64; 18],
    valoffset: [i64; 18],
    values: [u8; 256],
}

/// A block of an MCU: (component, block row, block column).
pub(super) type Block = (usize, usize, usize);

impl Derived {
    fn new(t: &HuffTable, dc: bool, lossless: bool) -> Result<Derived> {
        let mut size = Vec::with_capacity(257);
        for (l, &count) in t.bits.iter().enumerate().skip(1).take(16) {
            if size.len() + count as usize > 256 {
                return Err(OS);
            }
            size.extend(std::iter::repeat_n(l as u32, count as usize));
        }
        let mut codes = Vec::with_capacity(size.len());
        let mut code: u32 = 0;
        let mut si = size.first().copied().unwrap_or(0);
        let mut p = 0;
        while p < size.len() {
            while p < size.len() && size[p] == si {
                codes.push(code);
                code += 1;
                p += 1;
            }
            if code as u64 >= 1u64 << si {
                return Err(OS);
            }
            code <<= 1;
            si += 1;
        }
        let mut d = Derived { maxcode: [-1; 18], valoffset: [0; 18], values: t.values };
        let mut p = 0usize;
        for l in 1..=16 {
            if t.bits[l] != 0 {
                d.valoffset[l] = p as i64 - codes[p] as i64;
                p += t.bits[l] as usize;
                d.maxcode[l] = codes[p - 1] as i64;
            }
        }
        d.maxcode[17] = 0xFFFFF;
        if dc && t.values[..size.len()].iter().any(|&v| v > if lossless { 16 } else { 15 }) {
            return Err(OS);
        }
        Ok(d)
    }
}

const STD_DC: [([u8; 17], &[u8]); 2] = [
    ([0, 0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0], &[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]),
    ([0, 0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0], &[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]),
];
const STD_AC: [([u8; 17], &[u8]); 2] = [
    ([0, 0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7d], &[
        0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61, 0x07, 0x22, 0x71,
        0x14, 0x32, 0x81, 0x91, 0xa1, 0x08, 0x23, 0x42, 0xb1, 0xc1, 0x15, 0x52, 0xd1, 0xf0, 0x24, 0x33, 0x62, 0x72,
        0x82, 0x09, 0x0a, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x25, 0x26, 0x27, 0x28, 0x29, 0x2a, 0x34, 0x35, 0x36, 0x37,
        0x38, 0x39, 0x3a, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49, 0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59,
        0x5a, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a, 0x83,
        0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9a, 0xa2, 0xa3,
        0xa4, 0xa5, 0xa6, 0xa7, 0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0xba, 0xc2, 0xc3,
        0xc4, 0xc5, 0xc6, 0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda, 0xe1, 0xe2,
        0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9, 0xea, 0xf1, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8, 0xf9, 0xfa,
    ]),
    ([0, 0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 0x77], &[
        0x00, 0x01, 0x02, 0x03, 0x11, 0x04, 0x05, 0x21, 0x31, 0x06, 0x12, 0x41, 0x51, 0x07, 0x61, 0x71, 0x13, 0x22,
        0x32, 0x81, 0x08, 0x14, 0x42, 0x91, 0xa1, 0xb1, 0xc1, 0x09, 0x23, 0x33, 0x52, 0xf0, 0x15, 0x62, 0x72, 0xd1,
        0x0a, 0x16, 0x24, 0x34, 0xe1, 0x25, 0xf1, 0x17, 0x18, 0x19, 0x1a, 0x26, 0x27, 0x28, 0x29, 0x2a, 0x35, 0x36,
        0x37, 0x38, 0x39, 0x3a, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49, 0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58,
        0x59, 0x5a, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a,
        0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9a,
        0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0xba,
        0xc2, 0xc3, 0xc4, 0xc5, 0xc6, 0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda,
        0xe2, 0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9, 0xea, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8, 0xf9, 0xfa,
    ]),
];

fn std_table(t: &([u8; 17], &[u8])) -> HuffTable {
    let mut values = [0u8; 256];
    values[..t.1.len()].copy_from_slice(t.1);
    HuffTable { bits: t.0, values }
}

pub(super) struct Component {
    id: u8,
    pub(super) h: usize,
    pub(super) v: usize,
    tq: usize,
    /// The quantization table, latched when the component's first scan starts.
    q: Option<[u16; 64]>,
    /// width_in_blocks / height_in_blocks, and the block grid as allocated (padded to whole MCUs).
    bw: usize,
    bh: usize,
    pub(super) grid_w: usize,
    pub(super) grid_h: usize,
    /// downsampled_width / downsampled_height.
    pub(super) dw: usize,
    pub(super) dh: usize,
    pub(super) coefs: Vec<[i16; 64]>,
    /// Lossless: the undifferenced samples.
    pub(super) samples: Vec<u16>,
    pub(super) dc_tbl: usize,
    pub(super) ac_tbl: usize,
    coef_bits: [i32; 64],
    /// The coefficient bits before the component's latest scan (`coef_bits[ci + num_components]`).
    prev_bits: [i32; 10],
}

/// Pillow hands the decoder the file in pieces of this size (`ImageFile.MAXBLOCK`).
const BLOCK: usize = 65536;

/// The compressed data, read as libjpeg's source manager and marker reader see it.
pub(super) struct Input<'a> {
    data: &'a [u8],
    pub(super) pos: usize,
    /// The end of the data Pillow has handed over so far. Reading past it suspends the decoder until Pillow reads
    /// the next piece; the end of the file then means a truncated file.
    window: usize,
    /// While set (arithmetic decoding), reading past the window is an error: those decoders cannot suspend.
    pub(super) no_suspend: bool,
    /// While set (`jpeg_finish_decompress` after the image is out), reading past the window suspends for good: the
    /// read fails with `suspended` set, and Pillow keeps the image.
    finishing: bool,
    suspended: bool,
}

impl Input<'_> {
    /// INPUT_BYTE.
    pub(super) fn byte(&mut self) -> Result<u8> {
        if self.finishing && self.pos >= self.window.min(self.data.len()) {
            self.suspended = true;
            return Err(OS);
        }
        if self.pos >= self.window {
            if self.no_suspend {
                return Err(OS);
            }
            self.window += BLOCK;
        }
        let b = *self.data.get(self.pos).ok_or(OS)?;
        self.pos += 1;
        Ok(b)
    }

    /// `get_byte` in jdarith.c.
    pub(super) fn byte_no_suspend(&mut self) -> Result<u8> {
        if self.pos >= self.window {
            return Err(OS);
        }
        self.byte()
    }

    fn u16(&mut self) -> Result<usize> {
        Ok(((self.byte()? as usize) << 8) | self.byte()? as usize)
    }

    /// `next_marker`: skip anything up to the next marker.
    pub(super) fn next_marker(&mut self) -> Result<u8> {
        loop {
            let mut c = self.byte()?;
            while c != 0xff {
                c = self.byte()?;
            }
            loop {
                c = self.byte()?;
                if c != 0xff {
                    break;
                }
            }
            if c != 0 {
                return Ok(c);
            }
        }
    }

    fn skip(&mut self, n: usize) -> Result<()> {
        if self.finishing && self.pos + n > self.window.min(self.data.len()) {
            self.suspended = true;
            return Err(OS);
        }
        if self.pos + n > self.data.len() {
            return Err(OS);
        }
        self.pos += n;
        while self.pos > self.window {
            self.window += BLOCK;
        }
        Ok(())
    }
}

/// The entropy decoders' bit buffer (`bitread_working_state`).
pub(super) struct Bits {
    buffer: u64,
    left: u32,
    /// A marker met in the data (`unread_marker`); 0 when none.
    pub(super) marker: u8,
    /// `insufficient_data`: a marker cut the scan short.
    pub(super) short: bool,
}

const MIN_GET_BITS: u32 = 57;

impl Bits {
    pub(super) fn new() -> Bits {
        Bits { buffer: 0, left: 0, marker: 0, short: false }
    }

    /// `jpeg_fill_bit_buffer`: load whole bytes; at a marker, supply zeros once the real bits run out.
    fn fill(&mut self, input: &mut Input, need: u32) -> Result<()> {
        if self.marker == 0 {
            while self.left < MIN_GET_BITS {
                let mut c = input.byte()?;
                if c == 0xff {
                    loop {
                        c = input.byte()?;
                        if c != 0xff {
                            break;
                        }
                    }
                    if c == 0 {
                        c = 0xff;
                    } else {
                        self.marker = c;
                        break;
                    }
                }
                self.buffer = (self.buffer << 8) | c as u64;
                self.left += 8;
            }
        }
        if self.marker != 0 && need > self.left {
            self.short = true;
            self.buffer <<= MIN_GET_BITS - self.left;
            self.left = MIN_GET_BITS;
        }
        Ok(())
    }

    pub(super) fn get(&mut self, input: &mut Input, n: u32) -> Result<u32> {
        if n == 0 {
            return Ok(0);
        }
        if self.left < n {
            self.fill(input, n)?;
        }
        self.left -= n;
        Ok(((self.buffer >> self.left) & ((1u64 << n) - 1)) as u32)
    }

    /// HUFF_DECODE (`jpeg_huff_decode`): a code that matches nothing in 16 bits decodes as 0.
    pub(super) fn huff(&mut self, input: &mut Input, t: &Derived) -> Result<u8> {
        // HUFF_LOOKAHEAD: libjpeg refills below 8 bits, which decides where it runs out of a truncated file.
        if self.left < 8 {
            self.fill(input, 0)?;
        }
        let mut code = self.get(input, 1)? as i64;
        let mut l = 1;
        while code > t.maxcode[l] {
            code = (code << 1) | self.get(input, 1)? as i64;
            l += 1;
        }
        if l > 16 {
            return Ok(0);
        }
        Ok(t.values[((code + t.valoffset[l]) & 0xff) as usize])
    }
}

/// HUFF_EXTEND.
pub(super) fn extend(r: u32, s: u32) -> i32 {
    if s == 0 {
        return 0;
    }
    if r < 1 << (s - 1) { r as i32 + ((-1i32) << s) + 1 } else { r as i32 }
}

#[derive(Clone, Copy, PartialEq)]
pub(super) enum Process {
    Sequential,
    Progressive,
    Lossless,
}

pub(super) struct Decoder<'a> {
    pub(super) input: Input<'a>,
    width: usize,
    height: usize,
    pub(super) process: Process,
    arithmetic: bool,
    pub(super) comps: Vec<Component>,
    max_h: usize,
    max_v: usize,
    pub(super) mcus_x: usize,
    pub(super) mcus_y: usize,
    qt: [Option<[u16; 64]>; 4],
    dc: [Option<HuffTable>; 4],
    ac: [Option<HuffTable>; 4],
    pub(super) arith_dc_l: [u8; 16],
    pub(super) arith_dc_u: [u8; 16],
    pub(super) arith_ac_k: [u8; 16],
    pub(super) restart_interval: usize,
    jfif: bool,
    adobe: Option<u8>,
    /// Lossless: the predictor and point transform of the (one) scan.
    lossless_scans: usize,
    started: bool,
    /// `input_scan_number`, and `last_good_iMCU_row`: the last iMCU row decoded before any data ran short.
    scan_number: usize,
    pub(super) last_good: usize,
    /// The image is one sequential scan of every component, output as it is decoded.
    pub(super) single_scan: bool,
}

#[derive(Clone)]
pub(super) struct Scan {
    pub(super) comps: Vec<usize>,
    pub(super) ss: usize,
    pub(super) se: usize,
    pub(super) ah: u32,
    pub(super) al: u32,
}

/// The colour spaces libjpeg distinguishes here.
#[derive(Clone, Copy, PartialEq)]
enum Space {
    Gray,
    YCbCr,
    Rgb,
    Cmyk,
    Ycck,
}

fn decode(data: &[u8], layers: u8) -> Result<Vec<u8>> {
    let mut d = Decoder {
        input: Input { data, pos: 0, window: BLOCK, no_suspend: false, finishing: false, suspended: false },
        width: 0,
        height: 0,
        process: Process::Sequential,
        arithmetic: false,
        comps: Vec::new(),
        max_h: 1,
        max_v: 1,
        mcus_x: 0,
        mcus_y: 0,
        qt: [None; 4],
        dc: [None, None, None, None],
        ac: [None, None, None, None],
        arith_dc_l: [0; 16],
        arith_dc_u: [1; 16],
        arith_ac_k: [5; 16],
        restart_interval: 0,
        jfif: false,
        adobe: None,
        lossless_scans: 0,
        started: false,
        scan_number: 0,
        last_good: 0,
        single_scan: false,
    };
    // first_marker: SOI exactly at the start.
    if d.input.byte()? != 0xff || d.input.byte()? != 0xd8 {
        return Err(OS);
    }
    let mut marker = 0u8;
    let mut scans = 0usize;
    loop {
        if marker == 0 {
            marker = d.input.next_marker()?;
        }
        match marker {
            0xd8 => return Err(OS), // a second SOI
            0xc0 | 0xc1 | 0xc2 | 0xc3 | 0xc9 | 0xca | 0xcb => d.sof(marker)?,
            0xc5..=0xc7 | 0xc8 | 0xcd..=0xcf => return Err(OS),
            0xc4 => d.dht()?,
            0xcc => d.dac()?,
            0xdb => d.dqt()?,
            0xdd => {
                if d.input.u16()? != 4 {
                    return Err(OS);
                }
                d.restart_interval = d.input.u16()?;
            }
            0xe0 | 0xee => d.app(marker)?,
            0xe1..=0xef | 0xfe | 0xdc => {
                let len = d.input.u16()?;
                d.input.skip(len.saturating_sub(2))?;
            }
            0xd0..=0xd7 | 0x01 => {}
            0xda => {
                if d.comps.is_empty() {
                    return Err(OS);
                }
                let scan = d.sos()?;
                if !d.started {
                    d.start(layers)?;
                }
                scans += 1;
                d.scan_number = scans;
                // A single scan holding every component of a sequential image is output as it is decoded.
                d.single_scan = scans == 1 && d.process != Process::Progressive && scan.comps.len() == d.comps.len();
                marker = d.scan(&scan)?;
                if d.single_scan {
                    let image = d.output(layers, false)?;
                    d.finish(marker)?;
                    return Ok(image);
                }
                continue;
            }
            0xd9 => {
                if scans == 0 {
                    return Err(OS);
                }
                break;
            }
            _ => return Err(OS),
        }
        marker = 0;
    }
    if d.process == Process::Progressive {
        // Block smoothing applies only while some of the lowest coefficients are still unknown or inexact.
        if d.smoothing_ok() {
            return d.output(layers, true);
        }
    }
    d.output(layers, false)
}

impl Decoder<'_> {
    fn sof(&mut self, marker: u8) -> Result<()> {
        if !self.comps.is_empty() {
            return Err(OS);
        }
        self.process = match marker {
            0xc2 | 0xca => Process::Progressive,
            0xc3 | 0xcb => Process::Lossless,
            _ => Process::Sequential,
        };
        self.arithmetic = marker >= 0xc9;
        let len = self.input.u16()?;
        let precision = self.input.byte()?;
        self.height = self.input.u16()?;
        self.width = self.input.u16()?;
        let n = self.input.byte()? as usize;
        if len < 8 || len - 8 != n * 3 {
            return Err(OS);
        }
        if self.width == 0 || self.height == 0 || n == 0 {
            return Err(OS);
        }
        if precision != 8 || n > 10 || self.width > 65500 || self.height > 65500 {
            return Err(OS);
        }
        for _ in 0..n {
            let id = self.input.byte()?;
            let hv = self.input.byte()?;
            let tq = self.input.byte()? as usize;
            let (h, v) = ((hv >> 4) as usize, (hv & 15) as usize);
            if !(1..=4).contains(&h) || !(1..=4).contains(&v) {
                return Err(OS);
            }
            self.comps.push(Component {
                id, h, v, tq: tq & 3, q: None, bw: 0, bh: 0, grid_w: 0, grid_h: 0, dw: 0, dh: 0, coefs: Vec::new(),
                samples: Vec::new(), dc_tbl: 0, ac_tbl: 0, coef_bits: [-1; 64], prev_bits: [-1; 10],
            });
            if tq > 3 {
                return Err(OS);
            }
        }
        Ok(())
    }

    fn dht(&mut self) -> Result<()> {
        let mut len = self.input.u16()? as i64 - 2;
        while len > 16 {
            let index = self.input.byte()?;
            let mut bits = [0u8; 17];
            let mut count = 0usize;
            for b in bits.iter_mut().skip(1) {
                *b = self.input.byte()?;
                count += *b as usize;
            }
            len -= 17;
            if count > 256 || count as i64 > len {
                return Err(OS);
            }
            let mut values = [0u8; 256];
            for v in values.iter_mut().take(count) {
                *v = self.input.byte()?;
            }
            len -= count as i64;
            let (ac, i) = (index & 0x10 != 0, (index & !0x10) as usize);
            if i >= 4 {
                return Err(OS);
            }
            let t = Some(HuffTable { bits, values });
            if ac { self.ac[i] = t } else { self.dc[i] = t }
        }
        if len != 0 {
            return Err(OS);
        }
        Ok(())
    }

    fn dac(&mut self) -> Result<()> {
        let mut len = self.input.u16()? as i64 - 2;
        while len > 0 {
            let index = self.input.byte()? as usize;
            let val = self.input.byte()?;
            len -= 2;
            if index >= 32 {
                return Err(OS);
            }
            if index >= 16 {
                self.arith_ac_k[index - 16] = val;
            } else {
                self.arith_dc_l[index] = val & 0x0f;
                self.arith_dc_u[index] = val >> 4;
                if self.arith_dc_l[index] > self.arith_dc_u[index] {
                    return Err(OS);
                }
            }
        }
        if len != 0 {
            return Err(OS);
        }
        Ok(())
    }

    fn dqt(&mut self) -> Result<()> {
        let mut len = self.input.u16()? as i64 - 2;
        while len > 0 {
            len -= 1;
            let n = self.input.byte()?;
            let (prec, i) = (n >> 4, (n & 15) as usize);
            if i >= 4 {
                return Err(OS);
            }
            let mut table = [0u16; 64];
            let count = if prec != 0 {
                if len < 128 {
                    table = [1; 64];
                    (len >> 1) as usize
                } else {
                    64
                }
            } else if len < 64 {
                table = [1; 64];
                len as usize
            } else {
                64
            };
            for &at in NATURAL.iter().take(count) {
                table[at] = if prec != 0 { self.input.u16()? as u16 } else { self.input.byte()? as u16 };
            }
            len -= count as i64 * if prec != 0 { 2 } else { 1 };
            self.qt[i] = Some(table);
        }
        if len != 0 {
            return Err(OS);
        }
        Ok(())
    }

    /// `get_interesting_appn`: the JFIF and Adobe markers that settle the colour space.
    fn app(&mut self, marker: u8) -> Result<()> {
        let len = self.input.u16()?.saturating_sub(2);
        let want = if marker == 0xe0 { 14 } else { 12 };
        let n = len.min(want);
        let start = self.input.pos;
        self.input.skip(n)?;
        let b = &self.input.data[start..start + n];
        if marker == 0xe0 && n >= 14 && b.starts_with(b"JFIF\0") {
            self.jfif = true;
        } else if marker == 0xee && n >= 12 && b.starts_with(b"Adobe") {
            self.adobe = Some(b[11]);
        }
        self.input.skip(len - n)
    }

    fn sos(&mut self) -> Result<Scan> {
        let len = self.input.u16()?;
        let n = self.input.byte()? as usize;
        if len != n * 2 + 6 || !(1..=4).contains(&n) {
            return Err(OS);
        }
        let mut comps = Vec::with_capacity(n);
        for _ in 0..n {
            let id = self.input.byte()?;
            let t = self.input.byte()?;
            let ci = self.comps.iter().position(|c| c.id == id).ok_or(OS)?;
            if comps.contains(&ci) {
                return Err(OS);
            }
            self.comps[ci].dc_tbl = (t >> 4) as usize;
            self.comps[ci].ac_tbl = (t & 15) as usize;
            comps.push(ci);
        }
        let ss = self.input.byte()? as usize;
        let se = self.input.byte()? as usize;
        let a = self.input.byte()?;
        let scan = Scan { comps, ss, se, ah: (a >> 4) as u32, al: (a & 15) as u32 };
        // per_scan_setup: at most 10 blocks in an MCU.
        if scan.comps.len() > 1 {
            let blocks: usize = scan.comps.iter().map(|&c| self.comps[c].h * self.comps[c].v).sum();
            if blocks > 10 {
                return Err(OS);
            }
        }
        Ok(scan)
    }

    /// `jpeg_start_decompress` setup: dimensions, sampling, the colour conversion, and the standard Huffman tables
    /// for sequential images that lack their own.
    fn start(&mut self, layers: u8) -> Result<()> {
        self.started = true;
        if self.comps.len() != layers as usize {
            return Err(OS);
        }
        self.max_h = self.comps.iter().map(|c| c.h).max().unwrap();
        self.max_v = self.comps.iter().map(|c| c.v).max().unwrap();
        let block = if self.process == Process::Lossless { 1 } else { 8 };
        self.mcus_x = self.width.div_ceil(self.max_h * block);
        self.mcus_y = self.height.div_ceil(self.max_v * block);
        let (w, h, mh, mv, mx, my) = (self.width, self.height, self.max_h, self.max_v, self.mcus_x, self.mcus_y);
        for c in &mut self.comps {
            c.bw = (w * c.h).div_ceil(mh * block);
            c.bh = (h * c.v).div_ceil(mv * block);
            c.dw = (w * c.h).div_ceil(mh);
            c.dh = (h * c.v).div_ceil(mv);
            c.grid_w = mx * c.h;
            c.grid_h = my * c.v;
            if self.process == Process::Lossless {
                c.samples = vec![0; c.grid_w * c.grid_h];
            } else {
                c.coefs = vec![[0i16; 64]; c.grid_w * c.grid_h];
            }
            // The upsampler must handle each component's ratio.
            let (ho, vo) = (mh, mv);
            let ok = (c.h == ho && c.v == vo)
                || (c.h * 2 == ho && c.v == vo)
                || (c.h == ho && c.v * 2 == vo && block == 8)
                || (c.h * 2 == ho && c.v * 2 == vo)
                || (ho % c.h == 0 && vo % c.v == 0);
            if !ok {
                return Err(OS);
            }
        }
        let space = self.space()?;
        if self.process == Process::Lossless && matches!(space, Space::YCbCr | Space::Ycck) {
            return Err(OS); // no lossy colour conversion of lossless data
        }
        if self.process == Process::Sequential && !self.arithmetic {
            for i in 0..2 {
                if self.dc[i].is_none() {
                    self.dc[i] = Some(std_table(&STD_DC[i]));
                }
                if self.ac[i].is_none() {
                    self.ac[i] = Some(std_table(&STD_AC[i]));
                }
            }
        }
        Ok(())
    }

    /// `default_decompress_parms`, then the converter check for Pillow's output space.
    fn space(&self) -> Result<Space> {
        Ok(match self.comps.len() {
            1 => Space::Gray,
            3 => {
                if self.jfif {
                    Space::YCbCr
                } else if let Some(t) = self.adobe {
                    if t == 0 { Space::Rgb } else { Space::YCbCr }
                } else {
                    let ids = (self.comps[0].id, self.comps[1].id, self.comps[2].id);
                    if ids == (82, 71, 66) || self.process == Process::Lossless {
                        Space::Rgb
                    } else {
                        Space::YCbCr
                    }
                }
            }
            4 => match self.adobe {
                Some(0) | None => Space::Cmyk,
                _ => Space::Ycck,
            },
            _ => return Err(OS),
        })
    }

    /// Latch quantization tables, check the scan, and decode it. Returns the marker that ended it.
    fn scan(&mut self, scan: &Scan) -> Result<u8> {
        if self.process != Process::Lossless {
            for &ci in &scan.comps {
                if self.comps[ci].q.is_none() {
                    self.comps[ci].q = Some(self.qt[self.comps[ci].tq].ok_or(OS)?);
                }
            }
        }
        if self.process == Process::Progressive {
            self.check_progression(scan)?;
        }
        if self.process == Process::Lossless {
            self.lossless_scans += 1;
        }
        if self.arithmetic {
            super::jpeg_arith::scan(self, scan)
        } else {
            self.huffman_scan(scan)
        }
    }

    /// start_pass_phuff_decoder's checks and coefficient bit bookkeeping.
    fn check_progression(&mut self, scan: &Scan) -> Result<()> {
        let dc = scan.ss == 0;
        let mut bad = if dc { scan.se != 0 } else { scan.ss > scan.se || scan.se >= 64 || scan.comps.len() != 1 };
        if scan.ah != 0 && scan.al != scan.ah - 1 {
            bad = true;
        }
        if scan.al > 13 {
            bad = true;
        }
        if bad {
            return Err(OS);
        }
        let first_scan = self.scan_number <= 1;
        for &ci in &scan.comps {
            let c = &mut self.comps[ci];
            for i in scan.ss.min(1)..=scan.se.max(9) {
                if i < 10 {
                    c.prev_bits[i] = if first_scan { 0 } else { c.coef_bits[i] };
                }
            }
            for b in &mut c.coef_bits[scan.ss..=scan.se] {
                *b = scan.al as i32;
            }
        }
        Ok(())
    }

    /// The blocks of each MCU, for an interleaved scan or one component.
    pub(super) fn mcu_blocks(&self, scan: &Scan) -> (usize, usize, Vec<Vec<Block>>) {
        if scan.comps.len() == 1 {
            let c = &self.comps[scan.comps[0]];
            let (bw, bh) = if self.process == Process::Lossless { (c.dw, c.dh) } else { (c.bw, c.bh) };
            (bw, bh, vec![vec![(scan.comps[0], 0, 0)]])
        } else {
            let mut blocks = Vec::new();
            for &ci in &scan.comps {
                let c = &self.comps[ci];
                for v in 0..c.v {
                    for h in 0..c.h {
                        blocks.push((ci, v, h));
                    }
                }
            }
            (self.mcus_x, self.mcus_y, vec![blocks])
        }
    }

    /// Block index for MCU (mx, my) and its block offsets.
    pub(super) fn block_at(&self, scan: &Scan, ci: usize, mx: usize, my: usize, v: usize, h: usize) -> usize {
        let c = &self.comps[ci];
        if scan.comps.len() == 1 { my * c.grid_w + mx } else { (my * c.v + v) * c.grid_w + mx * c.h + h }
    }

    fn huffman_scan(&mut self, scan: &Scan) -> Result<u8> {
        let lossless = self.process == Process::Lossless;
        let progressive = self.process == Process::Progressive;
        let dc_first = progressive && scan.ss == 0 && scan.ah == 0;
        let ac = progressive && scan.ss != 0;
        let mut dc_t: Vec<Option<Derived>> = Vec::new();
        let mut ac_t: Vec<Option<Derived>> = Vec::new();
        for &ci in &scan.comps {
            let c = &self.comps[ci];
            let need_dc = !progressive || dc_first;
            let need_ac = if progressive { ac } else { !lossless };
            dc_t.push(if need_dc {
                let t = self.dc.get(c.dc_tbl).and_then(|t| t.as_ref()).ok_or(OS)?;
                Some(Derived::new(t, true, lossless)?)
            } else {
                None
            });
            ac_t.push(if need_ac {
                let t = self.ac.get(c.ac_tbl).and_then(|t| t.as_ref()).ok_or(OS)?;
                Some(Derived::new(t, false, lossless)?)
            } else {
                None
            });
        }
        if lossless {
            return super::jpeg_lossless::huffman_scan(self, scan, &dc_t);
        }
        let (cols, rows, blocks) = self.mcu_blocks(scan);
        let blocks = &blocks[0];
        let mut bits = Bits::new();
        let mut last_dc = vec![0i32; scan.comps.len()];
        let mut eobrun: u32 = 0;
        let mut restarts_to_go = self.restart_interval;
        let mut next_restart = 0u8;
        let slot = |ci: usize| scan.comps.iter().position(|&c| c == ci).unwrap();
        let imcu_rows = if scan.comps.len() == 1 { self.comps[scan.comps[0]].v } else { 1 };
        for my in 0..rows {
            for mx in 0..cols {
                if !bits.short {
                    self.last_good = my / imcu_rows;
                }
                if self.restart_interval != 0 {
                    if restarts_to_go == 0 {
                        self.restart(&mut bits, &mut next_restart)?;
                        last_dc.fill(0);
                        eobrun = 0;
                        restarts_to_go = self.restart_interval;
                    }
                    restarts_to_go -= 1;
                }
                if progressive && scan.ss == 0 && scan.ah != 0 {
                    // DC refinement: the bits are read even after a marker (they are zeros then).
                    let p1 = 1i16 << scan.al;
                    for &(ci, v, h) in blocks {
                        let at = self.block_at(scan, ci, mx, my, v, h);
                        if bits.get(&mut self.input, 1)? != 0 {
                            self.comps[ci].coefs[at][0] |= p1;
                        }
                    }
                    continue;
                }
                if bits.short {
                    continue;
                }
                for &(ci, v, h) in blocks {
                    let k = slot(ci);
                    let at = self.block_at(scan, ci, mx, my, v, h);
                    if !progressive {
                        let block = &mut self.comps[ci].coefs[at];
                        let s = bits.huff(&mut self.input, dc_t[k].as_ref().unwrap())? as u32;
                        let r = bits.get(&mut self.input, s)?;
                        last_dc[k] = last_dc[k].wrapping_add(extend(r, s));
                        block[0] = last_dc[k] as i16;
                        let t = ac_t[k].as_ref().unwrap();
                        let mut i = 1;
                        while i < 64 {
                            let sym = bits.huff(&mut self.input, t)? as u32;
                            let (r, s) = (sym >> 4, sym & 15);
                            if s != 0 {
                                i += r as usize;
                                let v = bits.get(&mut self.input, s)?;
                                block[NATURAL[i]] = extend(v, s) as i16;
                            } else {
                                if r != 15 {
                                    break;
                                }
                                i += 15;
                            }
                            i += 1;
                        }
                    } else if dc_first {
                        let s = bits.huff(&mut self.input, dc_t[k].as_ref().unwrap())? as u32;
                        let r = bits.get(&mut self.input, s)?;
                        last_dc[k] = last_dc[k].wrapping_add(extend(r, s));
                        self.comps[ci].coefs[at][0] = (last_dc[k] << scan.al) as i16;
                    } else if scan.ah == 0 {
                        // AC first
                        if eobrun > 0 {
                            eobrun -= 1;
                            continue;
                        }
                        let t = ac_t[k].as_ref().unwrap();
                        let mut i = scan.ss;
                        while i <= scan.se {
                            let sym = bits.huff(&mut self.input, t)? as u32;
                            let (r, s) = (sym >> 4, sym & 15);
                            if s != 0 {
                                i += r as usize;
                                let v = bits.get(&mut self.input, s)?;
                                self.comps[ci].coefs[at][NATURAL[i]] = (extend(v, s) << scan.al) as i16;
                            } else if r == 15 {
                                i += 15;
                            } else {
                                eobrun = 1 << r;
                                if r != 0 {
                                    eobrun += bits.get(&mut self.input, r)?;
                                }
                                eobrun -= 1;
                                break;
                            }
                            i += 1;
                        }
                    } else {
                        self.ac_refine(&mut bits, ac_t[k].as_ref().unwrap(), scan, ci, at, &mut eobrun)?;
                    }
                }
            }
        }
        self.end_of_scan(&mut bits)
    }

    fn ac_refine(&mut self, bits: &mut Bits, t: &Derived, scan: &Scan, ci: usize, at: usize, eobrun: &mut u32) -> Result<()> {
        let p1 = 1i16 << scan.al;
        let m1 = (-1i16) << scan.al;
        let mut k = scan.ss;
        let refine = |bits: &mut Bits, input: &mut Input, coef: &mut i16| -> Result<()> {
            if bits.get(input, 1)? != 0 && *coef & p1 == 0 {
                *coef = if *coef >= 0 { coef.wrapping_add(p1) } else { coef.wrapping_add(m1) };
            }
            Ok(())
        };
        if *eobrun == 0 {
            while k <= scan.se {
                let sym = bits.huff(&mut self.input, t)? as u32;
                let (mut r, s) = ((sym >> 4) as i32, sym & 15);
                let mut value = 0i16;
                if s != 0 {
                    value = if bits.get(&mut self.input, 1)? != 0 { p1 } else { m1 };
                } else if r != 15 {
                    *eobrun = 1 << r;
                    if r != 0 {
                        *eobrun += bits.get(&mut self.input, r as u32)?;
                    }
                    break;
                }
                loop {
                    let pos = NATURAL[k];
                    let coef = &mut self.comps[ci].coefs[at][pos];
                    if *coef != 0 {
                        refine(bits, &mut self.input, coef)?;
                    } else {
                        r -= 1;
                        if r < 0 {
                            break;
                        }
                    }
                    k += 1;
                    if k > scan.se {
                        break;
                    }
                }
                if s != 0 {
                    let pos = NATURAL[k];
                    self.comps[ci].coefs[at][pos] = value;
                }
                k += 1;
            }
        }
        if *eobrun > 0 {
            while k <= scan.se {
                let pos = NATURAL[k];
                let coef = &mut self.comps[ci].coefs[at][pos];
                if *coef != 0 {
                    refine(bits, &mut self.input, coef)?;
                }
                k += 1;
            }
            *eobrun -= 1;
        }
        Ok(())
    }

    /// `process_restart`: drop the buffered bits, then find the expected restart marker (`read_restart_marker`,
    /// `jpeg_resync_to_restart`).
    pub(super) fn restart(&mut self, bits: &mut Bits, next: &mut u8) -> Result<()> {
        bits.buffer = 0;
        bits.left = 0;
        let mut marker = if bits.marker == 0 { self.input.next_marker()? } else { bits.marker };
        bits.marker = 0;
        let desired = *next;
        if marker != 0xd0 + desired {
            loop {
                let ahead = marker == 0xd0 + ((desired + 1) & 7) || marker == 0xd0 + ((desired + 2) & 7);
                let action = if marker < 0xc0 {
                    2
                } else if !(0xd0..=0xd7).contains(&marker) || ahead {
                    3
                } else if marker == 0xd0 + (desired.wrapping_sub(1) & 7) || marker == 0xd0 + (desired.wrapping_sub(2) & 7) {
                    2
                } else {
                    1
                };
                match action {
                    1 => break,
                    2 => marker = self.input.next_marker()?,
                    _ => {
                        bits.marker = marker; // left for the next reader
                        break;
                    }
                }
            }
        }
        *next = (*next + 1) & 7;
        if bits.marker == 0 {
            bits.short = false;
        }
        Ok(())
    }

    pub(super) fn end_of_scan(&mut self, bits: &mut Bits) -> Result<u8> {
        if bits.marker != 0 || self.single_scan {
            return Ok(bits.marker); // after a single scan, jpeg_finish_decompress looks for the next marker
        }
        self.input.next_marker()
    }

    /// `jpeg_finish_decompress` after a single-scan image: the markers up to EOI, read only as far as Pillow has
    /// handed over data. A marker that cannot follow the scan fails the image; running out of data does not.
    fn finish(&mut self, marker: u8) -> Result<()> {
        self.input.finishing = true;
        match self.trailing_markers(marker) {
            Err(_) if self.input.suspended => Ok(()),
            other => other,
        }
    }

    fn trailing_markers(&mut self, mut marker: u8) -> Result<()> {
        loop {
            if marker == 0 {
                marker = self.input.next_marker()?;
            }
            match marker {
                0xd9 => return Ok(()),
                0xd0..=0xd7 | 0x01 => {}
                0xc4 => self.dht()?,
                0xcc => self.dac()?,
                0xdb => self.dqt()?,
                0xdd => {
                    if self.input.u16()? != 4 {
                        return Err(OS);
                    }
                    self.input.u16()?;
                }
                0xe0 | 0xee => self.app(marker)?,
                0xe1..=0xef | 0xfe | 0xdc => {
                    let len = self.input.u16()?;
                    self.input.skip(len.saturating_sub(2))?;
                }
                0xda => {
                    self.sos()?;
                    return Err(OS); // JERR_EOI_EXPECTED: no second scan
                }
                _ => return Err(OS), // a second SOI or SOF, or an unknown marker
            }
            marker = 0;
        }
    }

    /// `smoothing_ok`.
    fn smoothing_ok(&self) -> bool {
        const Q: [usize; 10] = [0, 1, 8, 16, 9, 2, 3, 10, 17, 24];
        let mut useful = false;
        for c in &self.comps {
            let Some(q) = c.q else { return false };
            if Q.iter().any(|&i| q[i] == 0) {
                return false;
            }
            if c.coef_bits[0] < 0 {
                return false;
            }
            if c.coef_bits[1..10].iter().any(|&b| b != 0) {
                useful = true;
            }
        }
        useful
    }

    /// IDCT, upsampling and colour conversion, as rows of Pillow's rawmode.
    fn output(&self, layers: u8, smooth: bool) -> Result<Vec<u8>> {
        let space = self.space()?;
        let planes: Vec<Vec<u8>> = self
            .comps
            .iter()
            .map(|c| {
                if self.process == Process::Lossless {
                    c.samples.iter().map(|&s| s as u8).collect()
                } else if smooth {
                    smoothed_plane(self, c)
                } else {
                    plane(c)
                }
            })
            .collect();
        let fancy = self.process != Process::Lossless;
        let (w, h) = (self.width, self.height);
        let up: Vec<Vec<u8>> = self
            .comps
            .iter()
            .zip(&planes)
            .map(|(c, p)| upsample(c, p, c.grid_w * if fancy { 8 } else { 1 }, self.max_h, self.max_v, w, h, fancy))
            .collect();
        let n = w * h;
        let mut out = Vec::with_capacity(n * layers as usize);
        match space {
            Space::Gray => out.extend_from_slice(&up[0]),
            Space::Rgb => {
                for i in 0..n {
                    out.extend_from_slice(&[up[0][i], up[1][i], up[2][i]]);
                }
            }
            Space::Cmyk => {
                for i in 0..n {
                    out.extend_from_slice(&[up[0][i], up[1][i], up[2][i], up[3][i]]);
                }
            }
            Space::YCbCr | Space::Ycck => {
                let t = YccTables::new();
                let clamp = |v: i32| v.clamp(0, 255) as u8;
                for i in 0..n {
                    let (y, cb, cr) = (up[0][i] as i32, up[1][i] as usize, up[2][i] as usize);
                    let r = y + t.cr_r[cr];
                    let g = y + ((t.cb_g[cb] + t.cr_g[cr]) >> 16) as i32;
                    let b = y + t.cb_b[cb];
                    if space == Space::YCbCr {
                        out.extend_from_slice(&[clamp(r), clamp(g), clamp(b)]);
                    } else {
                        out.extend_from_slice(&[clamp(255 - r), clamp(255 - g), clamp(255 - b), up[3][i]]);
                    }
                }
            }
        }
        Ok(out)
    }
}

/// `decompress_smooth_data`: blocks whose low coefficients are still unknown or inexact get estimates from the
/// DC values of the 5x5 blocks around them before the IDCT.
fn smoothed_plane(d: &Decoder, c: &Component) -> Vec<u8> {
    let q = c.q.unwrap();
    let stride = c.grid_w * 8;
    let mut out = vec![0u8; stride * c.grid_h * 8];
    let latch: [i32; 10] = c.coef_bits[..10].try_into().unwrap();
    let prev_latch: [i32; 10] = if d.scan_number > 1 { c.prev_bits } else { [-1; 10] };
    let total = d.mcus_y as i64;
    let dc = |row: usize, col: usize| c.coefs[row * c.grid_w + col][0] as i64;
    let q_at = |i: usize| q[i] as i64;
    for imcu in 0..d.mcus_y {
        let block_rows = if imcu + 1 < d.mcus_y || c.bh.is_multiple_of(c.v) { c.v } else { c.bh % c.v };
        let bits = if imcu > d.last_good { &prev_latch } else { &latch };
        let change_dc = bits[1..10].iter().all(|&b| b == -1);
        let image_block_rows = block_rows as i64 * total;
        for block_row in 0..block_rows {
            let actual = imcu * c.v + block_row;
            let ibr = (imcu * block_rows + block_row) as i64;
            let prev = if ibr > 0 { actual - 1 } else { actual };
            let prev2 = if ibr > 1 { actual - 2 } else { prev };
            let next = if ibr < image_block_rows - 1 { actual + 1 } else { actual };
            let next2 = if ibr < image_block_rows - 2 { actual + 2 } else { next };
            let rows = [prev2, prev, actual, next, next2];
            // DC[r][k]: row r of the window (prev2 .. next2), column k (the block, two left .. two right).
            let mut w = [[0i64; 5]; 5];
            for (r, &row) in rows.iter().enumerate() {
                w[r] = [dc(row, 0); 5];
            }
            let last = c.bw - 1;
            for col in 0..c.bw {
                let mut ws = c.coefs[actual * c.grid_w + col];
                if col == 0 && col < last {
                    for (r, &row) in rows.iter().enumerate() {
                        w[r][3] = dc(row, 1);
                        w[r][4] = dc(row, 1);
                    }
                }
                if col + 1 < last {
                    for (r, &row) in rows.iter().enumerate() {
                        w[r][4] = dc(row, col + 2);
                    }
                }
                let dcv = |n: usize| w[(n - 1) / 5][(n - 1) % 5];
                let predict = |num: i64, qv: i64, al: i32| -> i16 {
                    let mut pred = if num >= 0 { ((qv << 7) + num) / (qv << 8) } else { ((qv << 7) - num) / (qv << 8) };
                    if al > 0 && pred >= 1 << al {
                        pred = (1 << al) - 1;
                    }
                    (if num >= 0 { pred } else { -pred }) as i16
                };
                let q00 = q_at(0);
                let (d1, d2, d3, d4, d5) = (dcv(1), dcv(2), dcv(3), dcv(4), dcv(5));
                let (d6, d7, d8, d9, d10) = (dcv(6), dcv(7), dcv(8), dcv(9), dcv(10));
                let (d11, d12, d13, d14, d15) = (dcv(11), dcv(12), dcv(13), dcv(14), dcv(15));
                let (d16, d17, d18, d19, d20) = (dcv(16), dcv(17), dcv(18), dcv(19), dcv(20));
                let (d21, d22, d23, d24, d25) = (dcv(21), dcv(22), dcv(23), dcv(24), dcv(25));
                if bits[1] != 0 && ws[1] == 0 {
                    let num = q00 * if change_dc {
                        -d1 - d2 + d4 + d5 - 3 * d6 + 13 * d7 - 13 * d9 + 3 * d10 - 3 * d11 + 38 * d12 - 38 * d14
                            + 3 * d15 - 3 * d16 + 13 * d17 - 13 * d19 + 3 * d20 - d21 - d22 + d24 + d25
                    } else {
                        -7 * d11 + 50 * d12 - 50 * d14 + 7 * d15
                    };
                    ws[1] = predict(num, q_at(1), bits[1]);
                }
                if bits[2] != 0 && ws[8] == 0 {
                    let num = q00 * if change_dc {
                        -d1 - 3 * d2 - 3 * d3 - 3 * d4 - d5 - d6 + 13 * d7 + 38 * d8 + 13 * d9 - d10 + d16 - 13 * d17
                            - 38 * d18 - 13 * d19 + d20 + d21 + 3 * d22 + 3 * d23 + 3 * d24 + d25
                    } else {
                        -7 * d3 + 50 * d8 - 50 * d18 + 7 * d23
                    };
                    ws[8] = predict(num, q_at(8), bits[2]);
                }
                if bits[3] != 0 && ws[16] == 0 {
                    let num = q00 * if change_dc {
                        d3 + 2 * d7 + 7 * d8 + 2 * d9 - 5 * d12 - 14 * d13 - 5 * d14 + 2 * d17 + 7 * d18 + 2 * d19 + d23
                    } else {
                        -d3 + 13 * d8 - 24 * d13 + 13 * d18 - d23
                    };
                    ws[16] = predict(num, q_at(16), bits[3]);
                }
                if bits[4] != 0 && ws[9] == 0 {
                    let num = q00 * if change_dc {
                        -d1 + d5 + 9 * d7 - 9 * d9 - 9 * d17 + 9 * d19 + d21 - d25
                    } else {
                        d10 + d16 - 10 * d17 + 10 * d19 - d2 - d20 + d22 - d24 + d4 - d6 + 10 * d7 - 10 * d9
                    };
                    ws[9] = predict(num, q_at(9), bits[4]);
                }
                if bits[5] != 0 && ws[2] == 0 {
                    let num = q00 * if change_dc {
                        2 * d7 - 5 * d8 + 2 * d9 + d11 + 7 * d12 - 14 * d13 + 7 * d14 + d15 + 2 * d17 - 5 * d18 + 2 * d19
                    } else {
                        -d11 + 13 * d12 - 24 * d13 + 13 * d14 - d15
                    };
                    ws[2] = predict(num, q_at(2), bits[5]);
                }
                if change_dc {
                    if bits[6] != 0 && ws[3] == 0 {
                        ws[3] = predict(q00 * (d7 - d9 + 2 * d12 - 2 * d14 + d17 - d19), q_at(3), bits[6]);
                    }
                    if bits[7] != 0 && ws[10] == 0 {
                        ws[10] = predict(q00 * (d7 - 3 * d8 + d9 - d17 + 3 * d18 - d19), q_at(10), bits[7]);
                    }
                    if bits[8] != 0 && ws[17] == 0 {
                        ws[17] = predict(q00 * (d7 - d9 - 3 * d12 + 3 * d14 + d17 - d19), q_at(17), bits[8]);
                    }
                    if bits[9] != 0 && ws[24] == 0 {
                        ws[24] = predict(q00 * (d7 + 2 * d8 + d9 - d17 - 2 * d18 - d19), q_at(24), bits[9]);
                    }
                    let num = q00
                        * (-2 * d1 - 6 * d2 - 8 * d3 - 6 * d4 - 2 * d5 - 6 * d6 + 6 * d7 + 42 * d8 + 6 * d9 - 6 * d10
                            - 8 * d11 + 42 * d12 + 152 * d13 + 42 * d14 - 8 * d15 - 6 * d16 + 6 * d17 + 42 * d18
                            + 6 * d19 - 6 * d20 - 2 * d21 - 6 * d22 - 8 * d23 - 6 * d24 - 2 * d25);
                    ws[0] = predict(num, q00, 0);
                }
                idct_islow(&ws, &q, &mut out[actual * 8 * stride + col * 8..], stride);
                for r in &mut w {
                    r.copy_within(1..5, 0);
                }
            }
        }
    }
    out
}

/// `build_ycc_rgb_table`.
struct YccTables {
    cr_r: [i32; 256],
    cb_b: [i32; 256],
    cr_g: [i64; 256],
    cb_g: [i64; 256],
}

impl YccTables {
    fn new() -> YccTables {
        const HALF: i64 = 1 << 15;
        let fix = |x: f64| (x * 65536.0 + 0.5) as i64;
        let mut t = YccTables { cr_r: [0; 256], cb_b: [0; 256], cr_g: [0; 256], cb_g: [0; 256] };
        for i in 0..256 {
            let x = i as i64 - 128;
            t.cr_r[i] = ((fix(1.40200) * x + HALF) >> 16) as i32;
            t.cb_b[i] = ((fix(1.77200) * x + HALF) >> 16) as i32;
            t.cr_g[i] = -fix(0.71414) * x;
            t.cb_g[i] = -fix(0.34414) * x + HALF;
        }
        t
    }
}

/// The component's samples: every block through the islow IDCT, `grid_w * 8` samples per row.
fn plane(c: &Component) -> Vec<u8> {
    let q = c.q.unwrap_or([0; 64]);
    let stride = c.grid_w * 8;
    let mut out = vec![0u8; stride * c.grid_h * 8];
    for by in 0..c.grid_h {
        for bx in 0..c.grid_w {
            idct_islow(&c.coefs[by * c.grid_w + bx], &q, &mut out[by * 8 * stride + bx * 8..], stride);
        }
    }
    out
}

/// `jpeg_idct_islow` as Pillow's x86-64 libjpeg-turbo runs it: `jsimd_idct_islow_sse2` / `_avx2` (the same
/// arithmetic). For coefficients a real encoder writes this equals the C code; for damaged data its 16-bit lanes
/// wrap and saturate where the C code's wider integers and range-limit table do not, and Pillow's pixels follow the
/// SIMD code. Dequantization keeps the low 16 bits, sums wrap at 16 bits, each pass saturates its results to 16
/// bits, and the output saturates to the sample range.
pub(super) fn idct_islow(coef: &[i16; 64], q: &[u16; 64], out: &mut [u8], stride: usize) {
    let dq = |i: usize| (coef[i] as i32).wrapping_mul(q[i] as i32) as i16;
    let mut ws = [0i16; 64];
    if coef[8..].iter().all(|&c| c == 0) {
        // AC terms all zero (in the whole block): each column is its DC value, shifted within 16 bits.
        for col in 0..8 {
            let dc = dq(col).wrapping_shl(2);
            for row in 0..8 {
                ws[row * 8 + col] = dc;
            }
        }
    } else {
        for col in 0..8 {
            let column = dodct(std::array::from_fn(|row| dq(row * 8 + col)), 11);
            for (row, v) in column.into_iter().enumerate() {
                ws[row * 8 + col] = v;
            }
        }
    }
    for row in 0..8 {
        let values = dodct(std::array::from_fn(|x| ws[row * 8 + x]), 18);
        for (x, v) in values.into_iter().enumerate() {
            out[row * stride + x] = (v.clamp(-128, 127) + 128) as u8;
        }
    }

    /// The `DODCT` macro on one column or row: products summed in pairs into 32 bits (`pmaddwd`), descaled and
    /// saturated back to 16 bits (`packssdw`).
    fn dodct(i: [i16; 8], n: u32) -> [i16; 8] {
        const F_0_298: i32 = 2446;
        const F_0_390: i32 = 3196;
        const F_0_541: i32 = 4433;
        const F_0_765: i32 = 6270;
        const F_0_899: i32 = 7373;
        const F_1_175: i32 = 9633;
        const F_1_501: i32 = 12299;
        const F_1_847: i32 = 15137;
        const F_1_961: i32 = 16069;
        const F_2_053: i32 = 16819;
        const F_2_562: i32 = 20995;
        const F_3_072: i32 = 25172;
        let madd = |a: i16, ca: i32, b: i16, cb: i32| (a as i32 * ca).wrapping_add(b as i32 * cb);
        // Even part.
        let tmp3 = madd(i[2], F_0_541 + F_0_765, i[6], F_0_541);
        let tmp2 = madd(i[6], F_0_541 - F_1_847, i[2], F_0_541);
        let tmp0 = (i[0].wrapping_add(i[4]) as i32) << 13;
        let tmp1 = (i[0].wrapping_sub(i[4]) as i32) << 13;
        let (tmp10, tmp13) = (tmp0.wrapping_add(tmp3), tmp0.wrapping_sub(tmp3));
        let (tmp11, tmp12) = (tmp1.wrapping_add(tmp2), tmp1.wrapping_sub(tmp2));
        // Odd part.
        let (z3, z4) = (i[7].wrapping_add(i[3]), i[5].wrapping_add(i[1]));
        let z3 = madd(z3, F_1_175 - F_1_961, z4, F_1_175);
        let z4 = madd(z4, F_1_175 - F_0_390, i[7].wrapping_add(i[3]), F_1_175);
        let odd0 = madd(i[7], F_0_298 - F_0_899, i[1], -F_0_899).wrapping_add(z3);
        let odd1 = madd(i[5], F_2_053 - F_2_562, i[3], -F_2_562).wrapping_add(z4);
        let odd3 = madd(i[7], -F_0_899, i[1], F_1_501 - F_0_899).wrapping_add(z4);
        let odd2 = madd(i[5], -F_2_562, i[3], F_3_072 - F_2_562).wrapping_add(z3);
        let d = |x: i32| (x.wrapping_add(1 << (n - 1)) >> n).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
        [
            d(tmp10.wrapping_add(odd3)),
            d(tmp11.wrapping_add(odd2)),
            d(tmp12.wrapping_add(odd1)),
            d(tmp13.wrapping_add(odd0)),
            d(tmp13.wrapping_sub(odd0)),
            d(tmp12.wrapping_sub(odd1)),
            d(tmp11.wrapping_sub(odd2)),
            d(tmp10.wrapping_sub(odd3)),
        ]
    }
}

/// jdsample.c: one component brought to full size (`w` x `h`). Rows above and below the component's samples
/// repeat its first and last rows, as the main controller's context rows do.
#[allow(clippy::too_many_arguments)]
fn upsample(c: &Component, plane: &[u8], stride: usize, max_h: usize, max_v: usize, w: usize, h: usize, fancy: bool) -> Vec<u8> {
    let mut out = vec![0u8; w * h];
    let at = |x: usize, y: usize| plane[y * stride + x] as i32;
    let last = c.dh - 1;
    let row = |y: isize| (y.max(0) as usize).min(last);
    if c.h == max_h && c.v == max_v {
        for y in 0..h {
            out[y * w..(y + 1) * w].copy_from_slice(&plane[y * stride..y * stride + w]);
        }
    } else if c.h * 2 == max_h && c.v == max_v {
        for y in 0..h {
            let o = &mut out[y * w..(y + 1) * w];
            if fancy && c.dw > 2 {
                let mut line = Vec::with_capacity(c.dw * 2);
                let n = c.dw;
                let v0 = at(0, y);
                line.push(v0);
                line.push((v0 * 3 + at(1, y) + 2) >> 2);
                for x in 1..n - 1 {
                    let v = at(x, y) * 3;
                    line.push((v + at(x - 1, y) + 1) >> 2);
                    line.push((v + at(x + 1, y) + 2) >> 2);
                }
                let v = at(n - 1, y);
                line.push((v * 3 + at(n - 2, y) + 1) >> 2);
                line.push(v);
                for (d, s) in o.iter_mut().zip(line) {
                    *d = s as u8;
                }
            } else {
                for (x, d) in o.iter_mut().enumerate() {
                    *d = at(x / 2, y) as u8;
                }
            }
        }
    } else if c.h == max_h && c.v * 2 == max_v && fancy {
        for y in 0..h {
            let (inrow, lower) = (y / 2, y % 2 == 1);
            let other = row(inrow as isize + if lower { 1 } else { -1 });
            let bias = if lower { 2 } else { 1 };
            for x in 0..w {
                out[y * w + x] = ((at(x, inrow) * 3 + at(x, other) + bias) >> 2) as u8;
            }
        }
    } else if c.h * 2 == max_h && c.v * 2 == max_v {
        if fancy && c.dw > 2 {
            let n = c.dw;
            let mut line = Vec::with_capacity(n * 2);
            for y in 0..h {
                let (inrow, lower) = (y / 2, y % 2 == 1);
                let other = row(inrow as isize + if lower { 1 } else { -1 });
                let sum = |x: usize| at(x, inrow) * 3 + at(x, other);
                line.clear();
                let (mut this, next) = (sum(0), sum(1));
                line.push((this * 4 + 8) >> 4);
                line.push((this * 3 + next + 7) >> 4);
                let mut lastsum = this;
                this = next;
                for x in 2..n {
                    let next = sum(x);
                    line.push((this * 3 + lastsum + 8) >> 4);
                    line.push((this * 3 + next + 7) >> 4);
                    lastsum = this;
                    this = next;
                }
                line.push((this * 3 + lastsum + 8) >> 4);
                line.push((this * 4 + 7) >> 4);
                for (d, &s) in out[y * w..(y + 1) * w].iter_mut().zip(&line) {
                    *d = s as u8;
                }
            }
        } else {
            for y in 0..h {
                for x in 0..w {
                    out[y * w + x] = at(x / 2, y / 2) as u8;
                }
            }
        }
    } else {
        let (he, ve) = (max_h / c.h, max_v / c.v);
        for y in 0..h {
            for x in 0..w {
                out[y * w + x] = at(x / he, y / ve) as u8;
            }
        }
    }
    out
}

