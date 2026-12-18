//! `Image.open(path, formats=["PNG", "JPEG", "GIF", "BMP", "WEBP"]).convert("RGBA").save(dest)` as Pillow 13 does
//! it, for images imported with Markdown (0.4's ingest.py `_linked_images`): the same decoders' pixels, the same RGBA
//! conversion, and the same PNG bytes (Pillow's row filters, its zlib settings, its chunks). Each reader follows
//! the Pillow plugin it is named after; `jpeg.rs` follows libjpeg-turbo, which Pillow's JPEG reader drives.

mod bmp;
mod deflate;
mod gif;
mod jpeg;
mod jpeg_arith;
mod jpeg_lossless;
mod png;
mod webp;

use std::io;
use std::path::Path;

/// Pillow's `Image.MAX_IMAGE_PIXELS`: an image over twice this many pixels is a decompression bomb.
const MAX_IMAGE_PIXELS: u64 = 89_478_485;

/// How a conversion fails, by the Python exception it mirrors.
#[derive(Debug)]
pub enum Failure {
    /// `OSError` or `DecompressionBombError`: Python reports "Cannot import an image ... Check the image format and
    /// dimensions."
    Os,
    /// Any other exception from Pillow (`ValueError`, `SyntaxError`): its text becomes the reason.
    Other(String),
    /// Writing the figure failed.
    Io(io::Error),
}

pub type Result<T> = std::result::Result<T, Failure>;

/// An image converted to RGBA, with the ICC profile Pillow keeps in `info` (saved again as `iCCP`).
pub struct Rgba {
    pub width: u32,
    pub height: u32,
    pub pixels: Vec<u8>,
    pub icc: Option<Vec<u8>>,
}

/// `Image._decompression_bomb_check`.
fn bomb_check(width: u64, height: u64) -> Result<()> {
    if width * height > 2 * MAX_IMAGE_PIXELS {
        return Err(Failure::Os);
    }
    Ok(())
}

/// Convert the image at `src` and write it to `dest` as Pillow's `convert("RGBA").save(dest)` writes it.
pub fn convert_to_png(src: &Path, dest: &Path) -> Result<()> {
    let data = std::fs::read(src).map_err(|_| Failure::Os)?;
    let image = open(&data)?;
    let png = png::encode(&image);
    std::fs::write(dest, png).map_err(Failure::Io)
}

/// `Image.open(..., formats=[...])`: the first plugin, in that order, whose `_accept` takes the first bytes.
fn open(data: &[u8]) -> Result<Rgba> {
    if data.starts_with(b"\x89PNG\r\n\x1a\n") {
        png::open(data)
    } else if data.starts_with(b"\xff\xd8\xff") {
        jpeg::open(data)
    } else if data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a") {
        gif::open(data)
    } else if data.starts_with(b"BM") {
        bmp::open(data)
    } else if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WEBP" {
        webp::open(data)
    } else {
        Err(Failure::Os) // UnidentifiedImageError
    }
}

/// Big-endian readers that fail as Python's `struct.error` would (a short read).
fn be32(d: &[u8], at: usize) -> Option<u32> {
    d.get(at..at + 4).map(|b| u32::from_be_bytes([b[0], b[1], b[2], b[3]]))
}

fn be16(d: &[u8], at: usize) -> Option<u16> {
    d.get(at..at + 2).map(|b| u16::from_be_bytes([b[0], b[1]]))
}

fn le32(d: &[u8], at: usize) -> Option<u32> {
    d.get(at..at + 4).map(|b| u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
}

fn le16(d: &[u8], at: usize) -> Option<u16> {
    d.get(at..at + 2).map(|b| u16::from_le_bytes([b[0], b[1]]))
}

/// A Pillow palette: 256 RGBA entries, opaque black where the file gives none (`ImagingPaletteNew`).
#[derive(Clone)]
struct Palette([[u8; 4]; 256]);

impl Palette {
    fn new() -> Self {
        Palette([[0, 0, 0, 255]; 256])
    }

    /// `putpalette("RGB", rawmode, data)` with 3 or 4 bytes per entry (`RGB`, `BGR`, `BGRX`); more than 256
    /// entries is Pillow's ValueError.
    fn from_raw(data: &[u8], step: usize, bgr: bool) -> Result<Self> {
        let bits = step * 8;
        if data.len() * 8 / bits > 256 {
            return Err(Failure::Other("invalid palette size".into()));
        }
        let mut p = Palette::new();
        for (i, e) in data.chunks_exact(step).enumerate() {
            p.0[i] = if bgr { [e[2], e[1], e[0], 255] } else { [e[0], e[1], e[2], 255] };
        }
        Ok(p)
    }
}

/// A decoded image in the Pillow mode its plugin opened it in, with `info["transparency"]`.
enum Mode {
    /// "1": 0 or 255 per pixel.
    One(Vec<u8>),
    L(Vec<u8>),
    LA(Vec<u8>),
    /// "I;16": native 16-bit values.
    I16(Vec<u16>),
    P(Vec<u8>, Box<Palette>),
    /// "RGB", "RGBA" and "CMYK": 4 bytes per pixel, as Pillow stores them.
    Rgb(Vec<u8>),
    Rgba(Vec<u8>),
    Cmyk(Vec<u8>),
}

/// `info["transparency"]` as the plugins store it.
enum Transparency {
    None,
    Int(i64),
    Bytes(Vec<u8>),
    Rgb(u16, u16, u16),
}

/// `image.convert("RGBA")` (Image.convert, with its transparency handling, and libImaging Convert.c).
fn to_rgba(mode: Mode, transparency: &Transparency) -> Result<Vec<u8>> {
    // convert_transparent: pixels whose converted RGBA equals the color (alpha 255) become transparent (alpha 0).
    fn transparent(mut out: Vec<u8>, r: i64, g: i64, b: i64) -> Vec<u8> {
        let key = [r as u8, g as u8, b as u8, 255];
        for px in out.as_chunks_mut::<4>().0 {
            if *px == key {
                px[3] = 0;
            }
        }
        out
    }
    let gray = |values: &mut dyn Iterator<Item = u8>| -> Vec<u8> { values.flat_map(|v| [v, v, v, 255]).collect() };
    Ok(match mode {
        Mode::One(v) => {
            let out = gray(&mut v.iter().map(|&x| if x != 0 { 255 } else { 0 }));
            match transparency {
                Transparency::Int(t) => transparent(out, *t, *t, *t),
                _ => out,
            }
        }
        Mode::L(v) => {
            let out = gray(&mut v.iter().copied());
            match transparency {
                Transparency::Int(t) => transparent(out, *t, *t, *t),
                _ => out,
            }
        }
        Mode::I16(v) => {
            // No direct I;16 to RGBA: through "L" (I16L_L) without transparency, I16_RGB with it; both clip at 255.
            let out = gray(&mut v.iter().map(|&x| if x > 255 { 255 } else { x as u8 }));
            match transparency {
                Transparency::Int(t) => transparent(out, *t, *t, *t),
                _ => out,
            }
        }
        Mode::LA(v) => v.as_chunks::<2>().0.iter().flat_map(|p| [p[0], p[0], p[0], p[1]]).collect(),
        Mode::P(v, mut palette) => {
            match transparency {
                Transparency::Bytes(t) => {
                    if t.len() > 256 {
                        return Err(Failure::Other("palette index out of range".into()));
                    }
                    for (i, &a) in t.iter().enumerate() {
                        palette.0[i][3] = a;
                    }
                }
                Transparency::Int(t) => {
                    if !(0..256).contains(t) {
                        return Err(Failure::Other("palette index out of range".into()));
                    }
                    palette.0[*t as usize][3] = 0;
                }
                _ => {}
            }
            v.iter().flat_map(|&i| palette.0[i as usize]).collect()
        }
        Mode::Rgb(mut v) => {
            for px in v.as_chunks_mut::<4>().0 {
                px[3] = 255;
            }
            match transparency {
                Transparency::Rgb(r, g, b) => transparent(v, *r as i64, *g as i64, *b as i64),
                _ => v,
            }
        }
        Mode::Rgba(v) => v,
        Mode::Cmyk(v) => {
            let mut out = Vec::with_capacity(v.len());
            for px in v.as_chunks::<4>().0 {
                let nk = 255 - px[3] as i32;
                let muldiv = |a: i32| {
                    let t = a * nk + 128;
                    ((t >> 8) + t) >> 8
                };
                let c = |x: u8| (nk - muldiv(x as i32)).clamp(0, 255) as u8;
                out.extend_from_slice(&[c(px[0]), c(px[1]), c(px[2]), 255]);
            }
            out
        }
    })
}
