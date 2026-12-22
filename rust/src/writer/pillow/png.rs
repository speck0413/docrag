//! PngImagePlugin.py and libImaging's ZipDecode.c / ZipEncode.c.

use super::deflate::{self, Zlib};
use super::{be16, be32, bomb_check, to_rgba, Failure, Mode, Palette, Result, Rgba, Transparency};

const MAGIC: &[u8] = b"\x89PNG\r\n\x1a\n";

/// The bytes Pillow writes for `image.save(path)` of an RGBA image: IHDR, `iCCP` when the image kept a profile,
/// IDAT in pieces of `max(65536, 4 * width)` bytes, IEND.
pub fn encode(image: &Rgba) -> Vec<u8> {
    let (w, h) = (image.width as usize, image.height as usize);
    let mut out = MAGIC.to_vec();
    let mut ihdr = Vec::with_capacity(13);
    ihdr.extend_from_slice(&image.width.to_be_bytes());
    ihdr.extend_from_slice(&image.height.to_be_bytes());
    ihdr.extend_from_slice(&[8, 6, 0, 0, 0]);
    chunk(&mut out, b"IHDR", &ihdr);
    if let Some(icc) = image.icc.as_ref().filter(|p| !p.is_empty()) {
        // zlib.compress(icc): CPython's zlib, level 6, memory level 8, default strategy.
        let mut data = b"ICC Profile\0\0".to_vec();
        data.extend(deflate::compress(Zlib::Classic, 6, 8, deflate::Z_DEFAULT_STRATEGY, 1 << 16, std::iter::once(&icc[..])));
        chunk(&mut out, b"iCCP", &data);
    }
    let rows = filter_rows(&image.pixels, w, h);
    // Pillow's buffer: ImageFile.MAXBLOCK, or four bytes a pixel of one row when that is more.
    let size = 65536.max(4 * w);
    let stream = deflate::compress(Zlib::pillow(), 6, 9, deflate::Z_FILTERED, size, rows.chunks(4 * w + 1));
    for piece in stream.chunks(size) {
        chunk(&mut out, b"IDAT", piece);
    }
    chunk(&mut out, b"IEND", b"");
    out
}

fn chunk(out: &mut Vec<u8>, id: &[u8], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(id);
    out.extend_from_slice(data);
    let mut crc = crc32fast::Hasher::new();
    crc.update(id);
    crc.update(data);
    out.extend_from_slice(&crc.finalize().to_be_bytes());
}

/// ZipEncode.c's filter choice for each RGBA row: none, up, sub (Pillow's "prior"), then Paeth, keeping the first
/// with the smallest sum of distances from zero. Average is tried only with `optimize`.
fn filter_rows(pixels: &[u8], w: usize, h: usize) -> Vec<u8> {
    let bytes = 4 * w;
    let bpp = 4;
    let mut out = Vec::with_capacity(h * (bytes + 1));
    let zero = vec![0u8; bytes];
    let dist = |v: u8| -> i32 { if v < 128 { v as i32 } else { 256 - v as i32 } };
    let (mut up, mut prior, mut paeth) = (vec![0u8; bytes], vec![0u8; bytes], vec![0u8; bytes]);
    for y in 0..h {
        let row = &pixels[y * bytes..(y + 1) * bytes];
        let prev = if y == 0 { &zero[..] } else { &pixels[(y - 1) * bytes..y * bytes] };
        let mut sum: i32 = 0;
        for &v in row {
            sum = sum.wrapping_add(dist(v));
        }
        let mut choice: (u8, &[u8]) = (0, row);
        if sum > 0 {
            let mut s: i32 = 0;
            for i in 0..bytes {
                up[i] = row[i].wrapping_sub(prev[i]);
                s = s.wrapping_add(dist(up[i]));
            }
            if s < sum {
                choice = (2, &up);
                sum = s;
            }
        }
        if sum > 0 {
            let mut s: i32 = 0;
            for i in 0..bytes {
                prior[i] = if i < bpp { row[i] } else { row[i].wrapping_sub(row[i - bpp]) };
                s = s.wrapping_add(dist(prior[i]));
            }
            if s < sum {
                choice = (1, &prior);
                sum = s;
            }
        }
        if sum > 0 {
            let mut s: i32 = 0;
            for i in 0..bytes {
                paeth[i] = if i < bpp {
                    row[i].wrapping_sub(prev[i])
                } else {
                    let (a, b, c) = (row[i - bpp] as i32, prev[i] as i32, prev[i - bpp] as i32);
                    let (pa, pb, pc) = ((b - c).abs(), (a - c).abs(), (a + b - 2 * c).abs());
                    let p = if pa <= pb && pa <= pc { a } else if pb <= pc { b } else { c };
                    row[i].wrapping_sub(p as u8)
                };
                s = s.wrapping_add(dist(paeth[i]));
            }
            if s < sum {
                choice = (4, &paeth);
            }
        }
        out.push(choice.0);
        out.extend_from_slice(choice.1);
    }
    out
}

// ---------- reading (PngImagePlugin.PngImageFile) ----------

/// `is_cid`: four word characters.
fn is_cid(id: &[u8]) -> bool {
    id.len() == 4 && id.iter().all(|c| c.is_ascii_alphanumeric() || *c == b'_')
}

/// `ImageFile._safe_read`: a short read is an OSError.
fn safe(data: &[u8], at: usize, len: usize) -> Result<&[u8]> {
    data.get(at..at.checked_add(len).ok_or(Failure::Os)?).ok_or(Failure::Os)
}

/// What the chunks before and after the image data set (`PngStream.im_*`).
struct Stream {
    size: Option<(u32, u32)>,
    /// (bits, color type) when Pillow has a mode for them.
    format: Option<(u8, u8)>,
    interlace: bool,
    palette: Option<Vec<u8>>,
    transparency: Transparency,
    icc: Option<Vec<u8>>,
    frames: Option<u32>,
    seq: Option<u32>,
    bbox: Option<(u32, u32, u32, u32)>,
}

impl Stream {
    fn mode_name(&self) -> Option<&'static str> {
        Some(match self.format? {
            (1, 0) => "1",
            (2 | 4 | 8, 0) => "L",
            (16, 0) => "I;16",
            (8 | 16, 2) => "RGB",
            (1 | 2 | 4 | 8, 3) => "P",
            (8, 4) => "LA",
            (16, 4) | (8 | 16, 6) => "RGBA",
            _ => return None,
        })
    }

    /// The chunk handlers (`chunk_*`). Returns Err(Ok(())) for IDAT/IEND (Python's EOFError).
    fn call(&mut self, id: &[u8], body: &[u8], before_idat: bool) -> std::result::Result<(), Result<()>> {
        let fail = |e| Err(Err(e));
        match id {
            b"IHDR" => {
                if body.len() < 13 {
                    return fail(Failure::Other("Truncated IHDR chunk".into()));
                }
                self.size = Some((be32(body, 0).unwrap(), be32(body, 4).unwrap()));
                let format = (body[8], body[9]);
                let known = matches!(format, (1 | 2 | 4 | 8 | 16, 0) | (8 | 16, 2) | (1 | 2 | 4 | 8, 3) | (8 | 16, 4) | (8 | 16, 6));
                if known {
                    self.format = Some(format);
                }
                if body[12] != 0 {
                    self.interlace = true;
                }
                if body[11] != 0 {
                    return fail(Failure::Os); // SyntaxError("unknown filter category"), during open
                }
            }
            b"IDAT" | b"IEND" => return Err(Ok(())),
            b"PLTE" => {
                if self.mode_name() == Some("P") {
                    self.palette = Some(body.to_vec());
                }
            }
            b"tRNS" => match self.mode_name() {
                Some("P") => {
                    if simple_palette(body) {
                        if let Some(i) = body.iter().position(|&c| c == 0) {
                            self.transparency = Transparency::Int(i as i64);
                        }
                    } else {
                        self.transparency = Transparency::Bytes(body.to_vec());
                    }
                }
                Some(m @ ("1" | "L" | "I;16" | "RGB")) => {
                    if body.len() < if m == "RGB" { 6 } else { 2 } {
                        return fail(Failure::Other("Truncated tRNS chunk".into()));
                    }
                    let v = |at| be16(body, at).unwrap() as i64;
                    self.transparency = match m {
                        "1" => Transparency::Int(if v(0) != 0 { 255 } else { 0 }),
                        "RGB" => Transparency::Rgb(v(0) as u16, v(2) as u16, v(4) as u16),
                        _ => Transparency::Int(v(0)),
                    };
                }
                _ => {}
            },
            b"iCCP" => {
                let i = body.iter().position(|&c| c == 0).map_or(-1, |i| i as isize);
                let method = *body.get((i + 1) as usize).ok_or(Err(Failure::Os))?;
                if method != 0 {
                    return fail(if before_idat { Failure::Os } else {
                        Failure::Other(format!("Unknown compression method {method} in iCCP chunk"))
                    });
                }
                let compressed = body.get((i + 2) as usize..).unwrap_or(&[]);
                self.icc = match inflate_limited(compressed, 1 << 20) {
                    Inflated::Done(p) => Some(p),
                    Inflated::TooLarge => {
                        return fail(Failure::Other("Decompressed data too large for PngImagePlugin.MAX_TEXT_CHUNK".into()))
                    }
                    Inflated::Broken => None,
                };
            }
            b"acTL" => {
                if body.len() < 8 {
                    return fail(Failure::Other("APNG contains truncated acTL chunk".into()));
                }
                let n = be32(body, 0).unwrap();
                if self.frames.is_some() {
                    self.frames = None;
                } else if n != 0 && n <= 0x8000_0000 {
                    self.frames = Some(n);
                }
            }
            b"fcTL" => {
                if body.len() < 26 {
                    return fail(Failure::Other("APNG contains truncated fcTL chunk".into()));
                }
                let seq = be32(body, 0).unwrap();
                let syntax = |m: &str| if before_idat { Failure::Os } else { Failure::Other(m.into()) };
                if self.seq.is_none() && seq != 0 || self.seq.is_some_and(|s| s.wrapping_add(1) != seq) {
                    return fail(syntax("APNG contains frame sequence errors"));
                }
                self.seq = Some(seq);
                let (w, h, px, py) = (be32(body, 4).unwrap() as u64, be32(body, 8).unwrap() as u64,
                                      be32(body, 12).unwrap() as u64, be32(body, 16).unwrap() as u64);
                let (iw, ih) = self.size.map_or((0, 0), |(a, b)| (a as u64, b as u64));
                if px + w > iw || py + h > ih {
                    return fail(syntax("APNG contains invalid frames"));
                }
                self.bbox = Some((px as u32, py as u32, (px + w) as u32, (py + h) as u32));
            }
            _ => {}
        }
        Ok(())
    }
}

/// `_simple_palette`: `^\xff*\x00\xff*$` (Python's `$` also matches before a final line feed).
fn simple_palette(s: &[u8]) -> bool {
    let body = |s: &[u8]| {
        let lead = s.iter().take_while(|&&c| c == 0xff).count();
        s.get(lead) == Some(&0) && s[lead + 1..].iter().all(|&c| c == 0xff)
    };
    body(s) || s.strip_suffix(b"\n").is_some_and(body)
}

enum Inflated {
    Done(Vec<u8>),
    TooLarge,
    Broken,
}

/// `_safe_zlib_decompress`: at most `limit` bytes (input left over is ValueError); a truncated stream gives what it
/// holds; a damaged one is zlib.error.
fn inflate_limited(data: &[u8], limit: usize) -> Inflated {
    let mut d = flate2::Decompress::new(true);
    let mut out = Vec::with_capacity(limit);
    let mut input = data;
    loop {
        let (before_in, before_out) = (d.total_in(), d.total_out());
        let status = match d.decompress_vec(input, &mut out, flate2::FlushDecompress::None) {
            Ok(s) => s,
            Err(_) => return Inflated::Broken,
        };
        input = &input[(d.total_in() - before_in) as usize..];
        if status == flate2::Status::StreamEnd {
            return Inflated::Done(out);
        }
        if out.len() == limit {
            return if input.is_empty() { Inflated::Done(out) } else { Inflated::TooLarge };
        }
        if d.total_in() == before_in && d.total_out() == before_out {
            return Inflated::Done(out);
        }
    }
}

pub fn open(data: &[u8]) -> Result<Rgba> {
    let mut s = Stream {
        size: None, format: None, interlace: false, palette: None, transparency: Transparency::None, icc: None,
        frames: None, seq: None, bbox: None,
    };
    // _open: chunks up to the first image data, each checked against its CRC.
    let mut pos = 8;
    let (idat_id, idat_at, idat_len) = loop {
        let header = data.get(pos..(pos + 8).min(data.len())).unwrap_or(&[]);
        let id = header.get(4..).unwrap_or(&[]);
        if header.len() < 4 || !is_cid(id) {
            return Err(Failure::Os); // struct.error / SyntaxError while opening
        }
        let len = be32(header, 0).unwrap() as usize;
        let at = pos + 8;
        let is_image = matches!(id, b"IDAT" | b"IEND") || id == b"fdAT";
        if is_image && id != b"fdAT" {
            break (id.to_vec(), at, len);
        }
        let body = safe(data, at, len)?;
        if id == b"fdAT" {
            // chunk_fdAT: the sequence number, then IDAT's handling.
            if len < 4 {
                return Err(Failure::Other("APNG contains truncated fDAT chunk".into()));
            }
            let seq = be32(body, 0).unwrap();
            if s.seq.is_none_or(|q| q.wrapping_add(1) != seq) {
                return Err(Failure::Os);
            }
            s.seq = Some(seq);
            break (id.to_vec(), at + 4, len - 4);
        }
        match s.call(id, body, true) {
            Ok(()) => {}
            Err(Ok(())) => unreachable!(),
            Err(Err(e)) => return Err(e),
        }
        // crc
        let crc = be32(data, at + len).ok_or(Failure::Os)?;
        let mut h = crc32fast::Hasher::new();
        h.update(id);
        h.update(body);
        if h.finalize() != crc {
            return Err(Failure::Os);
        }
        pos = at + len + 4;
    };
    if idat_id == b"IEND" {
        // No image data: `self.tile` stays empty and load() fails.
        let (Some(_), Some(_)) = (s.size, s.mode_name()) else { return Err(Failure::Os) };
        return Err(Failure::Os);
    }
    let (Some((width, height)), Some(mode)) = (s.size, s.mode_name()) else { return Err(Failure::Os) };
    if width == 0 || height == 0 {
        return Err(Failure::Os);
    }
    bomb_check(width as u64, height as u64)?;
    let (bits, color) = s.format.unwrap();
    // The tile: the whole image, or the first frame's box when an fcTL came first.
    let (x0, y0, x1, y1) = s.bbox.unwrap_or((0, 0, width, height));
    let (tw, th) = (x1 - x0, y1 - y0);
    if tw == 0 || th == 0 {
        return Err(Failure::Other("tile cannot extend outside image".into())); // ZipDecode's setimage
    }
    // load(): the image data of consecutive IDAT (or fdAT) chunks, decoded row by row.
    let mut feed = Feed { data, at: idat_at, left: idat_len, done: false };
    let channels: usize = match color { 0 | 3 => 1, 2 => 3, 4 => 2, _ => 4 };
    let pixel_bits = channels * bits as usize;
    let raw = zip_decode(&mut feed, tw as usize, th as usize, pixel_bits, s.interlace)?;
    // The palette was read at open; later chunks change only `info` (transparency, the profile).
    let palette = s.palette.take();
    let animated = s.frames.is_some_and(|n| n as u64 + u64::from(s.bbox.is_none()) > 1);
    // load_end: the chunks after the image data (no CRC checks), until IEND or the next frame.
    let mut pos = feed.at + feed.left;
    loop {
        pos += 4; // CRC
        let Some(header) = data.get(pos..pos + 8) else { break };
        let id = &header[4..];
        if !is_cid(id) {
            break;
        }
        let len = be32(header, 0).unwrap() as usize;
        let at = pos + 8;
        if id == b"IEND" || id == b"fcTL" && animated {
            break;
        }
        match id {
            b"IDAT" | b"fdAT" => {
                if id == b"fdAT" && len < 4 {
                    return Err(Failure::Other("APNG contains truncated fDAT chunk".into()));
                }
                if id == b"fdAT" {
                    let seq = be32(data, at).ok_or(Failure::Os)?;
                    if s.seq.is_none_or(|q| q.wrapping_add(1) != seq) {
                        return Err(Failure::Other("APNG contains frame sequence errors".into()));
                    }
                    s.seq = Some(seq);
                }
                safe(data, at, len)?;
            }
            _ => {
                let body = safe(data, at, len)?;
                if let Err(Err(e)) = s.call(id, body, false) {
                    return Err(e);
                }
            }
        }
        pos = at + len;
    }
    let (w, h) = (width as usize, height as usize);
    let mut out = Rgba { width, height, pixels: Vec::new(), icc: s.icc.take() };
    // Unpack the tile's rows into the mode's pixels; the canvas outside the tile stays zero.
    let row_bytes = (tw as usize * pixel_bits).div_ceil(8);
    let place = |canvas: &mut Vec<u8>, per: usize, unpack: &dyn Fn(&[u8], &mut [u8])| {
        for ty in 0..th as usize {
            let src = &raw[ty * row_bytes..(ty + 1) * row_bytes];
            let at = ((y0 as usize + ty) * w + x0 as usize) * per;
            unpack(src, &mut canvas[at..at + tw as usize * per]);
        }
    };
    let n = w * h;
    let image = match mode {
        "1" | "L" | "P" => {
            let mut v = vec![0u8; n];
            place(&mut v, 1, &|src, dst| {
                for (x, d) in dst.iter_mut().enumerate() {
                    let bit = x * bits as usize;
                    let sample = if bits == 8 { src[x] } else { (src[bit / 8] >> (8 - bits as usize - bit % 8)) & ((1 << bits) - 1) };
                    *d = match (mode, bits) {
                        ("1", _) => if sample != 0 { 255 } else { 0 },
                        ("L", 2) => sample * 0x55,
                        ("L", 4) => sample * 0x11,
                        _ => sample,
                    };
                }
            });
            match mode {
                "1" => Mode::One(v),
                "L" => Mode::L(v),
                _ => Mode::P(v, Box::new(match &palette {
                    Some(p) => Palette::from_raw(p, 3, false)?,
                    None => Palette::new(),
                })),
            }
        }
        "I;16" => {
            let mut v = vec![0u8; n * 2];
            place(&mut v, 2, &|src, dst| {
                for (x, d) in dst.as_chunks_mut::<2>().0.iter_mut().enumerate() {
                    d.copy_from_slice(&[src[2 * x], src[2 * x + 1]]);
                }
            });
            Mode::I16(v.as_chunks::<2>().0.iter().map(|b| u16::from_be_bytes([b[0], b[1]])).collect())
        }
        "LA" => {
            let mut v = vec![0u8; n * 2];
            place(&mut v, 2, &|src, dst| dst.copy_from_slice(&src[..dst.len()]));
            Mode::LA(v)
        }
        "RGB" => {
            let mut v = vec![0u8; n * 4];
            let step = if bits == 16 { 2 } else { 1 };
            place(&mut v, 4, &|src, dst| {
                for (x, d) in dst.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                    let p = x * 3 * step;
                    d.copy_from_slice(&[src[p], src[p + step], src[p + 2 * step], 255]);
                }
            });
            Mode::Rgb(v)
        }
        _ => {
            let mut v = vec![0u8; n * 4];
            place(&mut v, 4, &|src, dst| {
                for (x, d) in dst.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                    d.copy_from_slice(&match (color, bits) {
                        (4, _) => [src[4 * x], src[4 * x], src[4 * x], src[4 * x + 2]],
                        (_, 16) => [src[8 * x], src[8 * x + 2], src[8 * x + 4], src[8 * x + 6]],
                        _ => [src[4 * x], src[4 * x + 1], src[4 * x + 2], src[4 * x + 3]],
                    });
                }
            });
            Mode::Rgba(v)
        }
    };
    out.pixels = to_rgba(image, &s.transparency)?;
    Ok(out)
}

/// The image data as `load_read` hands it over: the rest of this IDAT (or fdAT), then the following ones.
struct Feed<'a> {
    data: &'a [u8],
    at: usize,
    left: usize,
    done: bool,
}

impl Feed<'_> {
    /// The next piece of data; Ok(None) when the next chunk is no image data; Err when the file ends.
    fn next(&mut self) -> Result<Option<&[u8]>> {
        while self.left == 0 {
            if self.done {
                return Ok(None);
            }
            let pos = self.at + 4; // CRC
            let header = self.data.get(pos..(pos + 8).min(self.data.len())).unwrap_or(&[]);
            if header.len() < 4 {
                return Err(Failure::Os); // struct.error: "image file is truncated"
            }
            let id = header.get(4..).unwrap_or(&[]);
            if !is_cid(id) {
                return Err(Failure::Other(format!("broken PNG file (chunk {})", py_bytes(id))));
            }
            let len = be32(header, 0).unwrap() as usize;
            match id {
                b"IDAT" | b"DDAT" => {
                    self.at = pos + 8;
                    self.left = len;
                }
                b"fdAT" => {
                    // chunk_fdAT reads the sequence number (never checked here)
                    self.at = pos + 8 + 4.min(len);
                    self.left = len.saturating_sub(4);
                }
                _ => {
                    self.done = true;
                    self.at = pos - 4;
                    return Ok(None);
                }
            }
        }
        // ImageFile.load reads at most `decodermaxblock` (64 KiB) at a time.
        let take = self.left.min(65536);
        let start = self.at.min(self.data.len());
        let end = (self.at + take).min(self.data.len());
        let piece = &self.data[start..end];
        self.at += take;
        self.left -= take;
        if piece.is_empty() && start == self.data.len() {
            return Err(Failure::Os); // "image file is truncated"
        }
        Ok(Some(piece))
    }
}

/// Python's `repr()` of a short bytes value.
fn py_bytes(b: &[u8]) -> String {
    let mut s = String::from("b'");
    for &c in b {
        match c {
            b'\\' => s.push_str("\\\\"),
            b'\'' => s.push_str("\\'"),
            b'\t' => s.push_str("\\t"),
            b'\n' => s.push_str("\\n"),
            b'\r' => s.push_str("\\r"),
            0x20..=0x7e => s.push(c as char),
            _ => s.push_str(&format!("\\x{c:02x}")),
        }
    }
    s.push('\'');
    s
}

/// Adam7 (ZipDecode.c's tables).
const STARTING_ROW: [usize; 7] = [0, 0, 4, 0, 2, 0, 1];
const STARTING_COL: [usize; 7] = [0, 4, 0, 2, 0, 1, 0];
const ROW_INCREMENT: [usize; 7] = [8, 8, 8, 4, 4, 2, 2];
const COL_INCREMENT: [usize; 7] = [8, 8, 4, 4, 2, 2, 1];

/// ZipDecode.c: inflate the image data and undo each row's filter, returning the tile's rows packed as the PNG
/// stores them (interlaced passes put back in place). The stream may end early, leaving zero rows.
fn zip_decode(feed: &mut Feed, w: usize, h: usize, pixel_bits: usize, interlaced: bool) -> Result<Vec<u8>> {
    let row_bytes = (w * pixel_bits).div_ceil(8);
    let mut image = vec![0u8; row_bytes * h];
    let bpp = pixel_bits.div_ceil(8);
    let pass_len = |pass: usize| -> usize {
        let cols = (w + COL_INCREMENT[pass] - 1 - STARTING_COL[pass]) / COL_INCREMENT[pass];
        if w <= STARTING_COL[pass] { 0 } else { (cols * pixel_bits).div_ceil(8) }
    };
    let mut pass = 0;
    let mut y = if interlaced { STARTING_ROW[0] } else { 0 };
    let mut row_len = if interlaced { pass_len(0) } else { row_bytes };
    if interlaced {
        // Skip passes with no pixels before the first row, as the decoder's first call does.
        while y >= h || row_len == 0 {
            pass += 1;
            if pass == 7 {
                return Ok(image);
            }
            y = STARTING_ROW[pass];
            row_len = pass_len(pass);
        }
    }
    let mut z = deflate::Inflater::new(Zlib::pillow());
    let mut buffer = vec![0u8; row_bytes + 1];
    let mut previous = vec![0u8; row_bytes + 1];
    let mut filled = 0usize;
    loop {
        let Some(mut input) = feed.next()? else {
            return Err(Failure::Os); // load_read has no more image data: "image file is truncated"
        };
        // ImagingZipDecode: inflate while this piece lasts, one row at a time.
        while !input.is_empty() {
            let (used, written, ended) = z.inflate(input, &mut buffer[filled..row_len + 1]).map_err(|_| Failure::Os)?;
            input = &input[used..];
            filled += written;
            if filled < row_len + 1 {
                break; // need more input data
            }
            unfilter(&mut buffer, &previous, row_len, bpp)?;
            if interlaced {
                let mut col = STARTING_COL[pass];
                let src = &buffer[1..];
                let dst = &mut image[y * row_bytes..(y + 1) * row_bytes];
                if pixel_bits >= 8 {
                    let step = pixel_bits / 8;
                    for i in (0..row_len).step_by(step) {
                        dst[col * step..col * step + step].copy_from_slice(&src[i..i + step]);
                        col += COL_INCREMENT[pass];
                    }
                } else {
                    let row_bits = ((w + offset(pass)) / COL_INCREMENT[pass]) * pixel_bits;
                    for i in (0..row_bits).step_by(pixel_bits) {
                        let value = (src[i / 8] << (i % 8)) >> (8 - pixel_bits);
                        let bit = col * pixel_bits;
                        let shift = 8 - pixel_bits - bit % 8;
                        dst[bit / 8] = dst[bit / 8] & !(((1u16 << pixel_bits) - 1) << shift) as u8 | value << shift;
                        col += COL_INCREMENT[pass];
                    }
                }
                y += ROW_INCREMENT[pass];
                while y >= h || row_len == 0 {
                    pass += 1;
                    if pass == 7 {
                        y = h;
                        break;
                    }
                    y = STARTING_ROW[pass];
                    row_len = pass_len(pass);
                    buffer.fill(0);
                }
            } else {
                image[y * row_bytes..(y + 1) * row_bytes].copy_from_slice(&buffer[1..]);
                y += 1;
            }
            filled = 0;
            if y >= h || ended {
                return Ok(image);
            }
            std::mem::swap(&mut buffer, &mut previous);
        }
    }
}
/// ZipDecode.c's `OFFSET` table for packed pixels in interlaced passes.
fn offset(pass: usize) -> usize {
    [7, 3, 3, 1, 1, 0, 0][pass]
}

fn unfilter(buffer: &mut [u8], previous: &[u8], row_len: usize, bpp: usize) -> Result<()> {
    match buffer[0] {
        0 => {}
        1 => {
            for i in bpp + 1..=row_len {
                buffer[i] = buffer[i].wrapping_add(buffer[i - bpp]);
            }
        }
        2 => {
            for i in 1..=row_len {
                buffer[i] = buffer[i].wrapping_add(previous[i]);
            }
        }
        3 => {
            for i in 1..=row_len.min(bpp) {
                buffer[i] = buffer[i].wrapping_add(previous[i] / 2);
            }
            for i in bpp + 1..=row_len {
                buffer[i] = buffer[i].wrapping_add(((buffer[i - bpp] as u16 + previous[i] as u16) / 2) as u8);
            }
        }
        4 => {
            for i in 1..=row_len.min(bpp) {
                buffer[i] = buffer[i].wrapping_add(previous[i]);
            }
            for i in bpp + 1..=row_len {
                let (a, b, c) = (buffer[i - bpp] as i32, previous[i] as i32, previous[i - bpp] as i32);
                let (pa, pb, pc) = ((b - c).abs(), (a - c).abs(), (a + b - 2 * c).abs());
                let p = if pa <= pb && pa <= pc { a } else if pb <= pc { b } else { c };
                buffer[i] = buffer[i].wrapping_add(p as u8);
            }
        }
        _ => return Err(Failure::Os),
    }
    Ok(())
}
