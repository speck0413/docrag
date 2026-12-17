//! WebPImagePlugin.py: libwebp's animation decoder (`WebPAnimDecoderNew`, then the first `GetNext`) hands Pillow the
//! first frame on a transparent black canvas, as RGBA, or as RGBX (alpha dropped) when `WebPGetFeatures` says the
//! file has no alpha. The container is checked as libwebp 1.6's demuxer checks it (demux.c), so the same files are
//! refused; the frame's pixels come from `image-webp`, which decodes lossy and lossless WebP as libwebp does.

use std::io::Cursor;

use super::{bomb_check, le32, Failure, Result, Rgba};

const OS: Failure = Failure::Os;
const MAX_CHUNK_PAYLOAD: u64 = 0xffff_fff6;
const MAX_IMAGE_AREA: u64 = 1 << 32;
const ALPHA_FLAG: u8 = 0x10;
const ANIMATION_FLAG: u8 = 0x02;
const ICCP_FLAG: u8 = 0x20;
const ALL_VALID_FLAGS: u8 = 0x3e;

fn u24(b: &[u8], at: usize) -> u64 {
    b[at] as u64 | (b[at + 1] as u64) << 8 | (b[at + 2] as u64) << 16
}

/// What `WebPGetFeatures` reports: the size and whether there is alpha.
struct Features {
    width: u64,
    height: u64,
    has_alpha: bool,
}

/// `VP8GetInfo` and `VP8LGetInfo` on a bitstream: its size and (lossless) alpha bit.
fn bitstream_info(data: &[u8], lossless: bool, chunk_size: u64) -> Option<(u64, u64, Option<bool>)> {
    if lossless {
        // VP8LCheckSignature, then ReadImageInfo's 40 bits.
        if data.len() < 5 || data[0] != 0x2f || data[4] >> 5 != 0 {
            return None;
        }
        let bits = le32(data, 1)? as u64;
        return Some(((bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1, Some(bits >> 28 & 1 == 1)));
    }
    if data.len() < 10 || data[3..6] != [0x9d, 0x01, 0x2a] {
        return None;
    }
    let bits = u24(data, 0);
    let (w, h) = (u16::from_le_bytes([data[6], data[7]]) & 0x3fff, u16::from_le_bytes([data[8], data[9]]) & 0x3fff);
    if bits & 1 != 0 || (bits >> 1) & 7 > 3 || (bits >> 4) & 1 == 0 || bits >> 5 >= chunk_size || w == 0 || h == 0 {
        return None;
    }
    Some((w as u64, h as u64, None))
}

/// `ParseHeadersInternal` as `WebPGetFeatures` runs it (no headers, not all data): `None` where it fails.
fn features(data: &[u8]) -> Option<Features> {
    if data.len() < 12 {
        return None;
    }
    let mut d = data;
    let mut riff_size = 0u64;
    if &d[..4] == b"RIFF" {
        if &d[8..12] != b"WEBP" {
            return None;
        }
        let size = le32(d, 4)? as u64;
        if !(12..=MAX_CHUNK_PAYLOAD).contains(&size) {
            return None;
        }
        riff_size = size;
        d = &d[12..];
    }
    if d.len() < 8 {
        return None;
    }
    let (mut canvas, mut flags, mut found_vp8x) = ((0, 0), 0u8, false);
    if &d[..4] == b"VP8X" {
        if le32(d, 4)? != 10 || d.len() < 18 {
            return None;
        }
        flags = d[8];
        canvas = (1 + u24(d, 12), 1 + u24(d, 15));
        if canvas.0 * canvas.1 >= MAX_IMAGE_AREA {
            return None;
        }
        d = &d[18..];
        found_vp8x = true;
    }
    if riff_size == 0 && found_vp8x {
        return None;
    }
    let mut has_alpha = flags & ALPHA_FLAG != 0;
    // ReturnWidthHeight: success, or running short after a VP8X header, reports the canvas.
    let short = |has_alpha| found_vp8x.then_some(Features { width: canvas.0, height: canvas.1, has_alpha });
    if found_vp8x && flags & ANIMATION_FLAG != 0 {
        return short(has_alpha);
    }
    if d.len() < 4 {
        return short(has_alpha);
    }
    let mut alpha_found = false;
    if found_vp8x || (riff_size == 0 && &d[..4] == b"ALPH") {
        // ParseOptionalChunks
        let mut total = 4 + 8 + 10u64;
        loop {
            if d.len() < 8 {
                return short(has_alpha || alpha_found);
            }
            let size = le32(d, 4)? as u64;
            if size > MAX_CHUNK_PAYLOAD {
                return None;
            }
            let disk = (8 + size + 1) & !1;
            total += disk;
            if riff_size > 0 && total > riff_size {
                return None;
            }
            if &d[..4] == b"VP8 " || &d[..4] == b"VP8L" {
                break;
            }
            if (d.len() as u64) < disk {
                return short(has_alpha || alpha_found);
            }
            if &d[..4] == b"ALPH" {
                alpha_found = true;
            }
            d = &d[disk as usize..];
        }
    }
    // ParseVP8Header
    if d.len() < 8 {
        return short(has_alpha || alpha_found);
    }
    let (lossless, chunk_size);
    if &d[..4] == b"VP8 " || &d[..4] == b"VP8L" {
        let size = le32(d, 4)? as u64;
        if riff_size >= 12 && size > riff_size - 12 {
            return None;
        }
        lossless = &d[..4] == b"VP8L";
        chunk_size = size;
        d = &d[8..];
    } else {
        lossless = d.len() >= 5 && d[0] == 0x2f && d[4] >> 5 == 0;
        chunk_size = d.len() as u64;
    }
    if chunk_size > MAX_CHUNK_PAYLOAD {
        return None;
    }
    if d.len() < if lossless { 5 } else { 10 } {
        return short(has_alpha || alpha_found);
    }
    let (w, h, lossless_alpha) = bitstream_info(d, lossless, chunk_size)?;
    if found_vp8x && canvas != (w, h) {
        return None;
    }
    if let Some(a) = lossless_alpha {
        has_alpha = a;
    }
    Some(Features { width: w, height: h, has_alpha: has_alpha || alpha_found })
}

/// A frame as the demuxer records it: where its image and alpha chunks are (offset of the chunk header, size with
/// the header and padding; 0 when absent).
#[derive(Default)]
struct Frame {
    x: u64,
    y: u64,
    width: u64,
    height: u64,
    frame_num: u32,
    complete: bool,
    image: (usize, usize),
    alpha: (usize, usize),
}

/// `WebPDemuxer` over a complete file: the canvas, the frames and the ICC profile it keeps.
struct Demux<'a> {
    buf: &'a [u8],
    start: usize,
    flags: u8,
    ext: bool,
    canvas: (u64, u64),
    frames: Vec<Frame>,
    icc: Option<&'a [u8]>,
}

type Parse = std::result::Result<(), ()>;

impl<'a> Demux<'a> {
    fn left(&self) -> usize {
        self.buf.len() - self.start
    }

    /// `SizeIsInvalid`: the size runs past the end of the RIFF chunk.
    fn invalid(&self, size: u64) -> bool {
        size > self.left() as u64
    }

    fn le32(&mut self) -> u64 {
        let v = le32(self.buf, self.start).unwrap() as u64;
        self.start += 4;
        v
    }

    fn le24(&mut self) -> u64 {
        let v = u24(self.buf, self.start);
        self.start += 3;
        v
    }

    /// `StoreFrame`: the image-bearing chunks from here on. `Err` is a parse error or a short file.
    fn store_frame(&mut self, frame_num: u32, min_size: u64, frame: &mut Frame) -> Parse {
        if self.left() < 8 || (self.left() as u64) < min_size {
            return Err(());
        }
        let (mut alpha_chunks, mut image_chunks) = (0, 0);
        loop {
            let chunk_start = self.start;
            let fourcc: [u8; 4] = self.buf[self.start..self.start + 4].try_into().unwrap();
            self.start += 4;
            let size = self.le32();
            if size > MAX_CHUNK_PAYLOAD {
                return Err(());
            }
            let padded = size + (size & 1);
            if self.invalid(padded) {
                return Err(());
            }
            let chunk_size = 8 + padded as usize;
            let mut done = false;
            match &fourcc {
                b"ALPH" if alpha_chunks == 0 => {
                    alpha_chunks += 1;
                    frame.alpha = (chunk_start, chunk_size);
                    frame.frame_num = frame_num;
                    self.start += padded as usize;
                }
                b"VP8L" if alpha_chunks > 0 => return Err(()),
                b"VP8 " | b"VP8L" if image_chunks == 0 => {
                    let f = features(&self.buf[chunk_start..chunk_start + chunk_size]).ok_or(())?;
                    image_chunks += 1;
                    frame.image = (chunk_start, chunk_size);
                    frame.width = f.width;
                    frame.height = f.height;
                    frame.frame_num = frame_num;
                    frame.complete = true;
                    self.start += padded as usize;
                }
                _ => {
                    self.start -= 8;
                    done = true;
                }
            }
            if self.left() == 0 {
                return Ok(());
            }
            if self.left() < 8 {
                return Err(());
            }
            if done {
                return Ok(());
            }
        }
    }

    /// `AddFrame`: the last frame must be complete.
    fn add_frame(&mut self, frame: Frame) -> Parse {
        if self.frames.last().is_some_and(|f| !f.complete) {
            return Err(());
        }
        self.frames.push(frame);
        Ok(())
    }

    /// `ParseSingleImage`.
    fn single_image(&mut self) -> Parse {
        if !self.frames.is_empty() || self.invalid(8) {
            return Err(());
        }
        let mut frame = Frame::default();
        self.store_frame(1, 0, &mut frame)?;
        if self.flags & ALPHA_FLAG == 0 && frame.alpha.1 > 0 {
            frame.alpha = (0, 0);
        }
        if !self.ext && frame.width > 0 && frame.height > 0 {
            self.canvas = (frame.width, frame.height);
        }
        self.add_frame(frame)
    }

    /// `ParseAnimationFrame`, with `size` the padded ANMF chunk size.
    fn animation_frame(&mut self, size: u64) -> Parse {
        if self.invalid(16) || size < 16 || self.left() < 16 {
            return Err(());
        }
        let mut frame = Frame { x: 2 * self.le24(), y: 2 * self.le24(), ..Frame::default() };
        frame.width = 1 + self.le24();
        frame.height = 1 + self.le24();
        self.start += 4; // duration, then the dispose and blend bits
        if frame.width * frame.height >= MAX_IMAGE_AREA {
            return Err(());
        }
        let start = self.start;
        let payload = size - 16;
        let frame_num = self.frames.len() as u32 + 1;
        self.store_frame(frame_num, payload, &mut frame)?;
        if (self.start - start) as u64 > payload {
            return Err(());
        }
        if self.flags & ANIMATION_FLAG != 0 && frame.frame_num > 0 {
            self.add_frame(frame)?;
        }
        Ok(())
    }

    /// `ParseVP8X` and `ParseVP8XChunks`.
    fn vp8x(&mut self) -> Parse {
        self.ext = true;
        self.start += 4;
        let size = self.le32();
        if !(10..=MAX_CHUNK_PAYLOAD).contains(&size) {
            return Err(());
        }
        let size = size + (size & 1);
        if self.invalid(size) {
            return Err(());
        }
        self.flags = self.buf[self.start];
        self.start += 4;
        self.canvas = (1 + self.le24(), 1 + self.le24());
        if self.canvas.0 * self.canvas.1 >= MAX_IMAGE_AREA {
            return Err(());
        }
        self.start += size as usize - 10;
        if self.left() < 8 {
            return Err(());
        }
        let animation = self.flags & ANIMATION_FLAG != 0;
        let mut anim_chunks = 0;
        loop {
            let chunk_start = self.start;
            let fourcc: [u8; 4] = self.buf[self.start..self.start + 4].try_into().unwrap();
            self.start += 4;
            let size = self.le32();
            if size > MAX_CHUNK_PAYLOAD {
                return Err(());
            }
            let padded = size + (size & 1);
            if self.invalid(padded) {
                return Err(());
            }
            match &fourcc {
                b"VP8X" => return Err(()),
                b"ALPH" | b"VP8 " | b"VP8L" => {
                    if anim_chunks > 0 || animation {
                        return Err(());
                    }
                    self.start -= 8;
                    self.single_image()?;
                }
                b"ANIM" if anim_chunks == 0 => {
                    if padded < 6 {
                        return Err(());
                    }
                    anim_chunks += 1;
                    self.start += padded as usize;
                }
                b"ANMF" => {
                    if anim_chunks == 0 {
                        return Err(());
                    }
                    self.animation_frame(padded)?;
                }
                _ => {
                    if &fourcc == b"ANIM" && padded < 6 {
                        return Err(());
                    }
                    if &fourcc == b"ICCP" && self.flags & ICCP_FLAG != 0 && self.icc.is_none() {
                        self.icc = Some(&self.buf[chunk_start + 8..chunk_start + 8 + size as usize]);
                    }
                    self.start += padded as usize;
                }
            }
            if self.left() == 0 {
                return Ok(());
            }
            if self.left() < 8 {
                return Err(());
            }
        }
    }

    /// `IsValidSimpleFormat` and `IsValidExtendedFormat` on a parsed file.
    fn valid(&self) -> bool {
        let Some(first) = self.frames.first() else { return false };
        if self.canvas.0 == 0 || self.canvas.1 == 0 {
            return false;
        }
        if !self.ext {
            return first.width > 0 && first.height > 0;
        }
        if self.flags & !ALL_VALID_FLAGS != 0 {
            return false;
        }
        let animation = self.flags & ANIMATION_FLAG != 0;
        self.frames.iter().all(|f| {
            if !animation && f.frame_num > 1 {
                return false;
            }
            // A complete file holds only complete frames.
            if !f.complete || (f.alpha.1 == 0 && f.image.1 == 0) {
                return false;
            }
            if f.alpha.1 > 0 && f.alpha.0 > f.image.0 {
                return false;
            }
            if f.width == 0 || f.height == 0 {
                return false;
            }
            if animation {
                f.width + f.x <= self.canvas.0 && f.height + f.y <= self.canvas.1
            } else {
                f.x == 0 && f.y == 0 && (f.width, f.height) == self.canvas
            }
        })
    }
}

/// `WebPDemux` on the whole file (never partial): `None` where it refuses the file.
fn demux(data: &[u8]) -> Option<Demux<'_>> {
    if data.len() < 20 || &data[..4] != b"RIFF" || &data[8..12] != b"WEBP" {
        return None;
    }
    let riff_size = le32(data, 4)? as u64;
    if !(8..=MAX_CHUNK_PAYLOAD).contains(&riff_size) || (data.len() as u64) < riff_size + 8 {
        return None;
    }
    let mut d = Demux {
        buf: &data[..riff_size as usize + 8],
        start: 12,
        flags: 0,
        ext: false,
        canvas: (0, 0),
        frames: Vec::new(),
        icc: None,
    };
    let parsed = match &data[12..16] {
        b"VP8X" => d.vp8x(),
        b"VP8 " | b"VP8L" => d.single_image(),
        _ => Err(()),
    };
    (parsed.is_ok() && d.valid()).then_some(d)
}

/// Decode a frame's chunks (an optional ALPH chunk, then VP8 or VP8L) to RGBA, as `WebPDecode` does.
fn decode_frame(alpha: Option<&[u8]>, image: &[u8], width: u64, height: u64) -> Result<Vec<u8>> {
    let mut parts: Vec<(&[u8], &[u8])> = Vec::new();
    let mut header;
    if let Some(a) = alpha {
        header = vec![ALPHA_FLAG, 0, 0, 0];
        header.extend_from_slice(&((width - 1) as u32).to_le_bytes()[..3]);
        header.extend_from_slice(&((height - 1) as u32).to_le_bytes()[..3]);
        parts.push((b"VP8X", &header));
        parts.push((b"ALPH", &a[8..8 + le32(a, 4).unwrap() as usize])); // the alpha data has its own size
    }
    // libwebp decodes the bitstream up to the end of the chunk, padding included.
    parts.push((&image[..4], &image[8..]));
    let file = riff(&parts);
    let mut d = image_webp::WebPDecoder::new(Cursor::new(&file)).map_err(|_| OS)?;
    if d.dimensions() != (width as u32, height as u32) {
        return Err(OS);
    }
    let size = d.output_buffer_size().ok_or(OS)?;
    let mut buf = vec![0u8; size];
    d.read_image(&mut buf).map_err(|_| OS)?;
    let n = width as usize * height as usize;
    Ok(if size == n * 4 { buf } else { buf.as_chunks::<3>().0.iter().flat_map(|p| [p[0], p[1], p[2], 255]).collect() })
}

/// A RIFF file around chunks.
fn riff(parts: &[(&[u8], &[u8])]) -> Vec<u8> {
    let mut body = b"WEBP".to_vec();
    for (id, data) in parts {
        body.extend_from_slice(id);
        body.extend_from_slice(&(data.len() as u32).to_le_bytes());
        body.extend_from_slice(data);
        if data.len() % 2 == 1 {
            body.push(0);
        }
    }
    let mut out = b"RIFF".to_vec();
    out.extend_from_slice(&(body.len() as u32).to_le_bytes());
    out.extend(body);
    out
}

/// `_get_size`: the size in the first 30 bytes, checked before the decoder is made.
fn header_size(s: &[u8]) -> Option<(u64, u64)> {
    let s = &s[..s.len().min(30)];
    match s.get(12..16)? {
        b"VP8 " if s.len() >= 30 && s[23..26] == [0x9d, 0x01, 0x2a] => Some((
            (u16::from_le_bytes([s[26], s[27]]) & 0x3fff) as u64,
            (u16::from_le_bytes([s[28], s[29]]) & 0x3fff) as u64,
        )),
        b"VP8X" if s.len() >= 30 => Some((u24(s, 24) + 1, u24(s, 27) + 1)),
        b"VP8L" if s.len() >= 25 && s[20] == 0x2f => {
            let bits = le32(s, 21)? as u64;
            Some(((bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1))
        }
        _ => None,
    }
}

pub fn open(data: &[u8]) -> Result<Rgba> {
    // _accept
    if data.len() < 16 || !matches!(&data[12..16], b"VP8 " | b"VP8X" | b"VP8L") {
        return Err(OS);
    }
    if let Some((w, h)) = header_size(data) {
        bomb_check(w, h)?;
    }
    let features = features(data).ok_or(OS)?;
    let d = demux(data).ok_or(OS)?;
    let (width, height) = d.canvas;
    bomb_check(width, height)?;
    // The first frame, decoded into a zeroed canvas at its offset.
    let f = &d.frames[0];
    let alpha = (f.alpha.1 > 0).then(|| &d.buf[f.alpha.0..f.alpha.0 + f.alpha.1]);
    let image = d.buf.get(f.image.0..f.image.0 + f.image.1).filter(|_| f.image.1 > 0).ok_or(OS)?;
    let frame = decode_frame(alpha, image, f.width, f.height)?;
    let mut pixels = vec![0u8; (width * height * 4) as usize];
    for y in 0..f.height as usize {
        let src = &frame[y * f.width as usize * 4..(y + 1) * f.width as usize * 4];
        let at = ((f.y as usize + y) * width as usize + f.x as usize) * 4;
        pixels[at..at + src.len()].copy_from_slice(src);
    }
    if !features.has_alpha {
        // rawmode "RGBX", then convert("RGBA").
        for px in pixels.as_chunks_mut::<4>().0 {
            px[3] = 255;
        }
    }
    let icc = d.icc.filter(|b| !b.is_empty()).map(<[u8]>::to_vec);
    Ok(Rgba { width: width as u32, height: height as u32, pixels, icc })
}
