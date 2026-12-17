//! GifImagePlugin.py (the first frame) and libImaging's GifDecode.c.

use super::{bomb_check, le16, to_rgba, Failure, Mode, Palette, Result, Rgba, Transparency};

/// `_is_palette_needed`: a palette that is not the gray ramp 0, 1, 2, ... (a short last entry is IndexError).
fn palette_needed(p: &[u8]) -> Result<bool> {
    for i in (0..p.len()).step_by(3) {
        let e = p.get(i..i + 3).ok_or(Failure::Os)?;
        if !(i / 3 == e[0] as usize && e[0] == e[1] && e[1] == e[2]) {
            return Ok(true);
        }
    }
    Ok(false)
}

pub fn open(data: &[u8]) -> Result<Rgba> {
    let header = data.get(..13).ok_or(Failure::Os)?;
    let (mut width, mut height) = (le16(header, 6).unwrap() as u32, le16(header, 8).unwrap() as u32);
    let flags = header[10];
    let mut pos = 13;
    let mut global: Option<Vec<u8>> = None;
    if flags & 128 != 0 {
        let bits = (flags & 7) + 1;
        let p = &data[pos.min(data.len())..(pos + (3 << bits)).min(data.len())];
        pos += p.len();
        if palette_needed(p)? {
            global = Some(p.to_vec());
        }
    }
    // _seek(0): extensions, then the first image descriptor.
    let byte = |pos: usize| data.get(pos).copied();
    // `data()`: one sub-block; None at a terminator or the end of the file.
    let sub_block = |pos: &mut usize| -> Option<&[u8]> {
        let n = byte(*pos)? as usize;
        if n == 0 {
            *pos += 1;
            return None;
        }
        let block = &data[(*pos + 1).min(data.len())..(*pos + 1 + n).min(data.len())];
        *pos += 1 + n;
        Some(block)
    };
    let first = byte(pos);
    if first.is_none() || first == Some(b';') {
        return Err(Failure::Os); // EOFError("no more images in GIF file") while opening
    }
    let mut transparency: Option<u8> = None;
    let mut local: Option<Option<Vec<u8>>> = None; // Some(None): a local palette that is the gray ramp
    let (x0, y0, x1, y1, interlace, bits);
    loop {
        let Some(s) = byte(pos) else { return Err(Failure::Os) };
        pos += 1;
        match s {
            b';' => return Err(Failure::Os), // "image not found in GIF frame"
            b'!' => {
                let Some(label) = byte(pos) else { return Err(Failure::Os) };
                pos += 1;
                let block = sub_block(&mut pos);
                if label == 249 {
                    if let Some(block) = block {
                        let flags = *block.first().ok_or(Failure::Os)?;
                        if flags & 1 != 0 {
                            transparency = Some(*block.get(3).ok_or(Failure::Os)?);
                        }
                        le16(block, 1).ok_or(Failure::Os)?;
                    }
                } else if label == 254 {
                    let mut block = block;
                    while block.is_some() {
                        block = sub_block(&mut pos);
                    }
                    continue;
                }
                if block.is_some() {
                    while sub_block(&mut pos).is_some() {}
                }
            }
            b',' => {
                let d = data.get(pos..pos + 9).ok_or(Failure::Os)?;
                pos += 9;
                let (a, b) = (le16(d, 0).unwrap() as u32, le16(d, 2).unwrap() as u32);
                let (c, e) = (a + le16(d, 4).unwrap() as u32, b + le16(d, 6).unwrap() as u32);
                if c > width || e > height {
                    let size = (c.max(width), e.max(height));
                    bomb_check(size.0 as u64, size.1 as u64)?;
                    (width, height) = size;
                }
                let flags = d[8];
                interlace = flags & 64 != 0;
                if flags & 128 != 0 {
                    let bits = (flags & 7) + 1;
                    let p = &data[pos.min(data.len())..(pos + (3 << bits)).min(data.len())];
                    pos += p.len();
                    local = Some(if palette_needed(p)? { Some(p.to_vec()) } else { None });
                }
                bits = *data.get(pos).ok_or(Failure::Os)?;
                pos += 1;
                (x0, y0, x1, y1) = (a, b, c, e);
                break;
            }
            _ => {}
        }
    }
    if width == 0 || height == 0 {
        return Err(Failure::Os);
    }
    bomb_check(width as u64, height as u64)?;
    let palette = match local {
        Some(local) => local,
        None => global,
    };
    // load_prepare: the canvas is filled with the transparent index, else zero.
    let (w, h) = (width as usize, height as usize);
    let mut canvas = vec![transparency.unwrap_or(0); w * h];
    lzw(&data[pos..], bits, interlace, &mut canvas, w, (x0 as usize, y0 as usize, x1 as usize, y1 as usize))?;
    let t = transparency.map_or(Transparency::None, |t| Transparency::Int(t as i64));
    let mode = match palette {
        Some(p) => Mode::P(canvas, Box::new(Palette::from_raw(&p, 3, false)?)),
        None => Mode::L(canvas),
    };
    Ok(Rgba { width, height, pixels: to_rgba(mode, &t)?, icc: None })
}

/// GifDecode.c, with transparency -1 (the first frame writes every pixel). It reads on past an end code; running
/// out of data before the last row is the truncated-file OSError.
fn lzw(data: &[u8], bits: u8, interlace: bool, canvas: &mut [u8], w: usize, tile: (usize, usize, usize, usize)) -> Result<()> {
    const TABLE: usize = 4096;
    if bits > 12 {
        return Err(Failure::Os);
    }
    let (x0, y0, x1, y1) = tile;
    let (xsize, ysize) = (x1 - x0, y1 - y0);
    if xsize == 0 || ysize == 0 {
        return Ok(());
    }
    let clear = 1usize << bits;
    let end = clear + 1;
    let (mut interlace, mut step) = (if interlace { 1 } else { 0 }, if interlace { 8 } else { 1 });
    let (mut x, mut y) = (0usize, 0usize);
    let mut link = [0u16; TABLE];
    let mut value = [0u8; TABLE];
    let mut stack: Vec<u8> = Vec::with_capacity(TABLE);
    let (mut next, mut codesize, mut codemask) = (0usize, 0u32, 0usize);
    let mut state = 1;
    let (mut lastdata, mut lastcode) = (0u8, 0usize);
    let (mut bitbuffer, mut bitcount, mut blocksize) = (0u64, 0u32, 0usize);
    let mut ptr = 0usize;
    loop {
        if state == 1 {
            next = clear + 2;
            codesize = bits as u32 + 1;
            codemask = (1 << codesize) - 1;
            state = 2;
        }
        while bitcount < codesize {
            if blocksize > 0 {
                let c = *data.get(ptr).ok_or(Failure::Os)?;
                ptr += 1;
                blocksize -= 1;
                bitbuffer |= (c as u64) << bitcount;
                bitcount += 8;
            } else {
                // A new sub-block, decoded only once it is all there.
                let c = *data.get(ptr).ok_or(Failure::Os)? as usize;
                if data.len() < ptr + c + 1 {
                    return Err(Failure::Os);
                }
                blocksize = c;
                ptr += 1;
            }
        }
        let mut c = (bitbuffer as usize) & codemask;
        bitbuffer >>= codesize;
        bitcount -= codesize;
        if c == clear {
            if state != 2 {
                state = 1;
            }
            continue;
        }
        if c == end {
            continue; // the decoder returns and is called again with the bytes that follow
        }
        stack.clear();
        if state == 2 {
            if c > clear {
                return Err(Failure::Os);
            }
            lastdata = c as u8;
            lastcode = c;
            stack.push(lastdata);
            state = 3;
        } else {
            let thiscode = c;
            if c > next {
                return Err(Failure::Os);
            }
            if c == next {
                stack.push(lastdata);
                c = lastcode;
            }
            while c >= clear {
                if stack.len() >= TABLE || c >= TABLE {
                    return Err(Failure::Os);
                }
                stack.push(value[c]);
                c = link[c] as usize;
            }
            lastdata = c as u8;
            stack.push(lastdata);
            if next < TABLE {
                value[next] = c as u8;
                link[next] = lastcode as u16;
                if next == codemask && codesize < 12 {
                    codesize += 1;
                    codemask = (1 << codesize) - 1;
                }
                next += 1;
            }
            lastcode = thiscode;
        }
        // The string was collected back to front.
        for &p in stack.iter().rev() {
            canvas[(y0 + y) * w + x0 + x] = p;
            x += 1;
            if x >= xsize {
                x = 0;
                y += step;
                while y >= ysize {
                    match interlace {
                        1 => {
                            y = 4;
                            interlace = 2;
                        }
                        2 => {
                            step = 4;
                            y = 2;
                            interlace = 3;
                        }
                        3 => {
                            step = 2;
                            y = 1;
                            interlace = 0;
                        }
                        _ => return Ok(()),
                    }
                }
            }
        }
    }
}
