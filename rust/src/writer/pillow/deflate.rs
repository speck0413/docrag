//! The zlib streams Pillow and Python write, byte for byte. Deflate output differs between zlib implementations,
//! so each stream uses the one its Python counterpart uses:
//! - PNG image data (Pillow's ZipEncode.c): the zlib Pillow's wheel links. The Linux wheels load the system's
//!   `libz.so.1` (classic zlib on Debian, Ubuntu and RHEL), and the Windows and macOS wheels build zlib-ng 2.3.3
//!   in, whose algorithm `zlib-rs` ports.
//! - The `iCCP` profile (`zlib.compress` in Python): CPython's own zlib, classic zlib on every platform.
//!
//! Classic zlib comes from `libz-sys`, built from its bundled source.

use std::mem::MaybeUninit;

/// Which deflate implementation.
#[derive(Clone, Copy)]
pub enum Zlib {
    Classic,
    Ng,
}

impl Zlib {
    /// The one Pillow's own wheel uses on this platform.
    pub fn pillow() -> Zlib {
        if cfg!(any(windows, target_os = "macos")) { Zlib::Ng } else { Zlib::Classic }
    }
}

pub const Z_DEFAULT_STRATEGY: i32 = 0;
pub const Z_FILTERED: i32 = 1;

/// A zlib stream (window bits 15) of `chunks`, each handed to `deflate` in its own call as Pillow feeds rows, then
/// finished. Output goes to one buffer of `out_size` bytes that is emptied only when full, as Pillow's encoder does:
/// zlib-ng's medium level drops its look-ahead match when the buffer fills during a block flush, so where the buffer
/// fills changes the stream.
pub fn compress<'a>(zlib: Zlib, level: i32, mem_level: i32, strategy: i32, out_size: usize,
                    chunks: impl Iterator<Item = &'a [u8]>) -> Vec<u8> {
    let mut out = Out { stream: Vec::new(), buf: vec![0u8; out_size], pos: 0 };
    match zlib {
        Zlib::Classic => classic(level, mem_level, strategy, chunks, &mut out),
        Zlib::Ng => ng(level, mem_level, strategy, chunks, &mut out),
    }
    out.stream
}

/// The output buffer and the stream written so far.
struct Out {
    stream: Vec<u8>,
    buf: Vec<u8>,
    pos: usize,
}

impl Out {
    /// Counts `produced` bytes written at `pos`, and empties the buffer when it is full or `done`.
    fn wrote(&mut self, produced: usize, done: bool) {
        self.pos += produced;
        if self.pos == self.buf.len() || done {
            self.stream.extend_from_slice(&self.buf[..self.pos]);
            self.pos = 0;
        }
    }
}

fn ng<'a>(level: i32, mem_level: i32, strategy: i32, chunks: impl Iterator<Item = &'a [u8]>, out: &mut Out) {
    use zlib_rs::{Deflate, DeflateConfig, DeflateFlush, Method, Status, Strategy};
    let strategy = if strategy == Z_FILTERED { Strategy::Filtered } else { Strategy::Default };
    let mut d = Deflate::new_with_config(DeflateConfig { level, method: Method::Deflated, window_bits: 15, mem_level, strategy });
    let run = |d: &mut Deflate, mut input: &[u8], flush: DeflateFlush, out: &mut Out| loop {
        let (before_in, before_out) = (d.total_in(), d.total_out());
        let status = d.compress(input, &mut out.buf[out.pos..], flush).expect("valid deflate parameters");
        input = &input[(d.total_in() - before_in) as usize..];
        let end = status == Status::StreamEnd;
        out.wrote((d.total_out() - before_out) as usize, end);
        match flush {
            DeflateFlush::Finish if end => return,
            DeflateFlush::Finish => {}
            _ if input.is_empty() => return,
            _ => {}
        }
    };
    for chunk in chunks {
        run(&mut d, chunk, DeflateFlush::NoFlush, out);
    }
    run(&mut d, &[], DeflateFlush::Finish, out);
}

fn classic<'a>(level: i32, mem_level: i32, strategy: i32, chunks: impl Iterator<Item = &'a [u8]>, out: &mut Out) {
    use libz_sys::{deflate, deflateEnd, deflateInit2_, z_stream, zlibVersion, Z_DEFLATED, Z_FINISH, Z_NO_FLUSH, Z_OK,
                   Z_STREAM_END};
    let mut stream = MaybeUninit::<z_stream>::zeroed();
    let z = stream.as_mut_ptr();
    // SAFETY: a zeroed stream (null allocators select zlib's own) is what deflateInit2_ expects; every pointer handed
    // to deflate stays valid for the call, and the stream is ended before it goes out of scope.
    unsafe {
        let rc = deflateInit2_(z, level, Z_DEFLATED, 15, mem_level, strategy, zlibVersion(),
                               std::mem::size_of::<z_stream>() as i32);
        assert_eq!(rc, Z_OK, "valid deflate parameters");
        let run = |input: &[u8], flush: i32, out: &mut Out| {
            (*z).next_in = input.as_ptr() as *mut u8;
            (*z).avail_in = input.len() as u32;
            loop {
                let room = out.buf.len() - out.pos;
                (*z).next_out = out.buf[out.pos..].as_mut_ptr();
                (*z).avail_out = room as u32;
                let rc = deflate(z, flush);
                let end = rc == Z_STREAM_END;
                out.wrote(room - (*z).avail_out as usize, end);
                if flush == Z_FINISH {
                    if end {
                        return;
                    }
                } else if (*z).avail_in == 0 {
                    return;
                }
            }
        };
        for chunk in chunks {
            run(chunk, Z_NO_FLUSH, out);
        }
        run(&[], Z_FINISH, out);
        deflateEnd(z);
    }
}

/// zlib's `inflate` (a zlib stream, window bits 15), called as Pillow's ZipDecode.c calls it, on the zlib Pillow's
/// wheel uses: damaged data fails at the same byte, and a call stops where Pillow's does.
pub enum Inflater {
    Classic(Box<MaybeUninit<libz_sys::z_stream>>),
    Ng(zlib_rs::Inflate),
}

impl Inflater {
    pub fn new(zlib: Zlib) -> Inflater {
        match zlib {
            Zlib::Ng => Inflater::Ng(zlib_rs::Inflate::new(true, 15)),
            Zlib::Classic => {
                // Boxed: zlib keeps a pointer to the stream in its state and checks it on every call.
                let mut stream = Box::new(MaybeUninit::<libz_sys::z_stream>::zeroed());
                // SAFETY: a zeroed stream with null allocators is what inflateInit_ expects.
                let rc = unsafe {
                    libz_sys::inflateInit_(stream.as_mut_ptr(), libz_sys::zlibVersion(),
                                           std::mem::size_of::<libz_sys::z_stream>() as i32)
                };
                assert_eq!(rc, libz_sys::Z_OK, "inflate initialises");
                Inflater::Classic(stream)
            }
        }
    }

    /// One `inflate(Z_NO_FLUSH)` call: (input consumed, output written, the stream ended), or Err for a negative
    /// return code (a damaged stream, or no progress possible).
    pub fn inflate(&mut self, input: &[u8], out: &mut [u8]) -> Result<(usize, usize, bool), ()> {
        match self {
            Inflater::Ng(z) => {
                let (before_in, before_out) = (z.total_in(), z.total_out());
                let status = z.decompress(input, out, zlib_rs::InflateFlush::NoFlush).map_err(|_| ())?;
                if status == zlib_rs::Status::BufError {
                    return Err(());
                }
                Ok(((z.total_in() - before_in) as usize, (z.total_out() - before_out) as usize,
                    status == zlib_rs::Status::StreamEnd))
            }
            Inflater::Classic(stream) => {
                let z = stream.as_mut_ptr();
                // SAFETY: the stream was initialised in `new`; both buffers outlive the call.
                unsafe {
                    (*z).next_in = input.as_ptr() as *mut u8;
                    (*z).avail_in = input.len() as u32;
                    (*z).next_out = out.as_mut_ptr();
                    (*z).avail_out = out.len() as u32;
                    let rc = libz_sys::inflate(z, libz_sys::Z_NO_FLUSH);
                    if rc < 0 {
                        return Err(());
                    }
                    Ok((input.len() - (*z).avail_in as usize, out.len() - (*z).avail_out as usize,
                        rc == libz_sys::Z_STREAM_END))
                }
            }
        }
    }
}

impl Drop for Inflater {
    fn drop(&mut self) {
        if let Inflater::Classic(stream) = self {
            // SAFETY: initialised in `new`, ended once.
            unsafe {
                libz_sys::inflateEnd(stream.as_mut_ptr());
            }
        }
    }
}
