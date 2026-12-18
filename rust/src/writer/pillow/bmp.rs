//! BmpImagePlugin.py (with its RLE decoder) and libImaging's raw decoder with the BMP unpackers.

use super::{bomb_check, le16, le32, to_rgba, Failure, Mode, Palette, Result, Rgba, Transparency};

pub fn open(data: &[u8]) -> Result<Rgba> {
    let offset = le32(data, 10).ok_or(Failure::Os)? as usize;
    let header = le32(data, 14).ok_or(Failure::Os)? as usize;
    // _safe_read(header_size - 4); a size below 4 reads nothing.
    let body = data.get(18..18 + header.saturating_sub(4)).ok_or(Failure::Os)?;
    let mut pos = 18 + body.len();
    let field32 = |at: usize| le32(body, at).ok_or(Failure::Os);
    let (width, height, bits, compression, colors, padding, direction);
    let mut masks: Option<(u32, u32, u32, u32)> = None;
    if header == 12 {
        let f = |at| le16(body, at).map(u32::from).ok_or(Failure::Os);
        (width, height, bits, compression, colors, padding, direction) = (f(0)?, f(2)?, f(6)?, 0, 0, 3, -1);
        f(4)?;
    } else if matches!(header, 40 | 52 | 56 | 64 | 108 | 124) {
        let flip = *body.get(7).ok_or(Failure::Os)? == 0xff;
        direction = if flip { 1 } else { -1 };
        width = field32(0)?;
        height = if flip { field32(4)?.wrapping_neg() } else { field32(4)? };
        bits = le16(body, 10).ok_or(Failure::Os)? as u32;
        compression = field32(12)?;
        colors = field32(28)?;
        padding = 4;
        if compression == 3 {
            if body.len() >= 48 {
                let a = if body.len() >= 52 { field32(48)? } else { 0 };
                masks = Some((field32(36)?, field32(40)?, field32(44)?, a));
            } else {
                let mut m = [0u32; 3];
                for v in &mut m {
                    *v = le32(data, pos).ok_or(Failure::Os)?;
                    pos += 4;
                }
                masks = Some((m[0], m[1], m[2], 0));
            }
        }
    } else {
        return Err(Failure::Os);
    }
    let colors = if colors == 0 { 1u64 << bits.min(63) } else { colors as u64 };
    let mut start = if offset == 0 { pos } else { offset };
    if offset == 14 + header && bits <= 8 {
        start = (offset as u64 + padding as u64 * colors) as usize;
    }
    let (mut mode, mut raw) = match bits {
        1 => ("P", "P;1"),
        4 => ("P", "P;4"),
        8 => ("P", "P"),
        16 => ("RGB", "BGR;15"),
        24 => ("RGB", "BGR"),
        32 => ("RGB", "BGRX"),
        _ => return Err(Failure::Os),
    };
    let mut rle = None;
    match compression {
        3 => {
            let (r, g, b, a) = masks.unwrap();
            raw = match (bits, (r, g, b, a)) {
                (32, (0xFF0000, 0xFF00, 0xFF, 0)) => "BGRX",
                (32, (0xFF000000, 0xFF0000, 0xFF00, 0)) => "XBGR",
                (32, (0xFF000000, 0xFF00, 0xFF, 0)) => "BGXR",
                (32, (0xFF000000, 0xFF0000, 0xFF00, 0xFF)) => "ABGR",
                (32, (0xFF, 0xFF00, 0xFF0000, 0xFF000000)) => "RGBA",
                (32, (0xFF0000, 0xFF00, 0xFF, 0xFF000000)) => "BGRA",
                (32, (0xFF000000, 0xFF00, 0xFF, 0xFF0000)) => "BGAR",
                (32, (0, 0, 0, 0)) => "BGRA",
                (24, (0xFF0000, 0xFF00, 0xFF, _)) => "BGR",
                (16, (0xF800, 0x7E0, 0x1F, _)) => "BGR;16",
                (16, (0x7C00, 0x3E0, 0x1F, _)) => "BGR;15",
                _ => return Err(Failure::Os),
            };
            if raw.contains('A') {
                mode = "RGBA";
            }
        }
        0 => {}
        1 | 2 => rle = Some(compression == 2),
        _ => return Err(Failure::Os),
    }
    let mut palette = None;
    if mode == "P" {
        if !(1..=65536).contains(&colors) {
            return Err(Failure::Os);
        }
        let n = padding as usize * colors as usize;
        let p = &data[pos.min(data.len())..(pos + n).min(data.len())];
        let gray = (0..colors as usize).all(|i| {
            let val = if colors == 2 { [0u8, 255][i] } else { i as u8 }; // o8() keeps the low byte
            p.get(i * padding as usize..i * padding as usize + 3) == Some(&[val, val, val][..])
        });
        if gray {
            mode = if colors <= 2 { "1" } else { "L" };
            raw = mode;
        } else {
            palette = Some(p);
        }
    }
    bomb_check(width as u64, height as u64)?;
    if width == 0 || height == 0 {
        return Err(Failure::Os);
    }
    let (w, h) = (width as usize, height as usize);
    let per = match mode { "RGB" | "RGBA" => 4, _ => 1 };
    let mut canvas = vec![0u8; w * h * per];
    let row = |y: usize| if direction < 0 { h - 1 - y } else { y };
    if let Some(rle4) = rle {
        let indices = rle_decode(data, start, w, h, rle4);
        if indices.len() < w * h {
            // set_as_raw: "not enough image data"; complete rows were already placed, but the error stops the import.
            return Err(Failure::Other("not enough image data".into()));
        }
        for y in 0..h {
            let src = &indices[y * w..(y + 1) * w];
            let dst = &mut canvas[row(y) * w..(row(y) + 1) * w];
            if mode == "1" {
                // rawmode "L" into "1": unpack18
                for (d, &s) in dst.iter_mut().zip(src) {
                    *d = if s > 0 { 255 } else { 0 };
                }
            } else {
                dst.copy_from_slice(src);
            }
        }
    } else {
        let raw_bits: usize = match raw {
            "1" | "P;1" => 1,
            "P;4" => 4,
            "L" | "P" => 8,
            "BGR;15" | "BGR;16" => 16,
            "BGR" => 24,
            _ => 32,
        };
        let bytes = (w * raw_bits).div_ceil(8);
        let stride = ((w as u64 * bits as u64 + 31) >> 3) & !3;
        if (stride as usize) < bytes {
            return Err(Failure::Os); // IMAGING_CODEC_CONFIG
        }
        let stride = stride as usize;
        for y in 0..h {
            let at = start + y * stride;
            let src = data.get(at..at + bytes).ok_or(Failure::Os)?; // "image file is truncated"
            let dst = &mut canvas[row(y) * w * per..(row(y) + 1) * w * per];
            unpack(raw, src, dst);
        }
    }
    let image = match mode {
        "1" => Mode::One(canvas),
        "L" => Mode::L(canvas),
        "P" => Mode::P(canvas, Box::new(Palette::from_raw(palette.unwrap(), padding as usize, true)?)),
        "RGBA" => Mode::Rgba(canvas),
        _ => Mode::Rgb(canvas),
    };
    Ok(Rgba { width, height, pixels: to_rgba(image, &Transparency::None)?, icc: None })
}

/// The unpackers for the BMP raw modes, into 1 byte ("1", "L", "P") or 4 bytes per pixel.
fn unpack(raw: &str, src: &[u8], dst: &mut [u8]) {
    let n = if matches!(raw, "1" | "P;1" | "P;4" | "L" | "P") { dst.len() } else { dst.len() / 4 };
    match raw {
        "1" | "P;1" => {
            for (x, d) in dst.iter_mut().enumerate() {
                let bit = (src[x / 8] >> (7 - x % 8)) & 1;
                *d = if raw == "1" { bit * 255 } else { bit };
            }
        }
        "P;4" => {
            for (x, d) in dst.iter_mut().enumerate() {
                *d = (src[x / 2] >> (4 - 4 * (x % 2))) & 15;
            }
        }
        "L" | "P" => dst.copy_from_slice(&src[..n]),
        "BGR;15" | "BGR;16" => {
            for (x, d) in dst.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                let p = src[2 * x] as u32 + ((src[2 * x + 1] as u32) << 8);
                let (r, g) = if raw == "BGR;15" {
                    (((p >> 10) & 31) * 255 / 31, ((p >> 5) & 31) * 255 / 31)
                } else {
                    (((p >> 11) & 31) * 255 / 31, ((p >> 5) & 63) * 255 / 63)
                };
                d.copy_from_slice(&[r as u8, g as u8, ((p & 31) * 255 / 31) as u8, 255]);
            }
        }
        "BGR" => {
            for (x, d) in dst.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                let s = &src[3 * x..3 * x + 3];
                d.copy_from_slice(&[s[2], s[1], s[0], 255]);
            }
        }
        _ => {
            for (x, d) in dst.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                let s = &src[4 * x..4 * x + 4];
                d.copy_from_slice(&match raw {
                    "BGRX" => [s[2], s[1], s[0], 255],
                    "XBGR" => [s[3], s[2], s[1], 255],
                    "BGXR" => [s[3], s[1], s[0], 255],
                    "ABGR" => [s[3], s[2], s[1], s[0]],
                    "RGBA" => [s[0], s[1], s[2], s[3]],
                    "BGRA" => [s[2], s[1], s[0], s[3]],
                    _ => [s[3], s[1], s[0], s[2]], // BGAR
                });
            }
        }
    }
}

/// `BmpRleDecoder.decode`: one palette index per pixel, rows in file order.
fn rle_decode(src: &[u8], start: usize, w: usize, h: usize, rle4: bool) -> Vec<u8> {
    let dest = w * h;
    let mut data: Vec<u8> = Vec::with_capacity(dest);
    let mut x = 0usize;
    let mut p = start;
    while data.len() < dest {
        let (Some(&count), Some(&byte)) = (src.get(p), src.get(p + 1)) else { break };
        p += 2;
        if count != 0 {
            let n = if x + count as usize > w { w.saturating_sub(x) } else { count as usize };
            if rle4 {
                for i in 0..n {
                    data.push(if i % 2 == 0 { byte >> 4 } else { byte & 15 });
                }
            } else {
                data.extend(std::iter::repeat_n(byte, n));
            }
            x += n;
        } else if byte == 0 {
            while !data.len().is_multiple_of(w) {
                data.push(0);
            }
            x = 0;
        } else if byte == 1 {
            break;
        } else if byte == 2 {
            let Some(d) = src.get(p..p + 2) else { break };
            p += 2;
            let (right, up) = (d[0] as usize, d[1] as usize);
            let n = (dest - data.len()).min(right + up * w);
            data.extend(std::iter::repeat_n(0, n));
            x = data.len() % w;
        } else {
            let count = (dest - data.len()).min(byte as usize);
            let want = if rle4 { count.div_ceil(2) } else { count };
            let got = &src[p.min(src.len())..(p + want).min(src.len())];
            p += got.len();
            if rle4 {
                for (i, &b) in got.iter().enumerate() {
                    data.push(b >> 4);
                    if i * 2 + 1 < count {
                        data.push(b & 15);
                    }
                }
            } else {
                data.extend_from_slice(got);
            }
            if got.len() < want || data.len() == dest {
                break;
            }
            x += byte as usize;
            // Absolute runs end on a 16-bit boundary of the file (`fd.tell() % 2`).
            if !p.is_multiple_of(2) {
                p += 1;
            }
        }
    }
    data
}
