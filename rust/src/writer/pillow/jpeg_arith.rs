//! libjpeg-turbo's arithmetic decoder (jdarith.c), sequential and progressive. It cannot suspend: Pillow hands
//! libjpeg the file 64 KiB at a time, and an arithmetic-coded scan that needs a byte not yet handed over fails.

use super::jpeg::{Bits, Decoder, Input, Process, Scan, NATURAL};
use super::{Failure, Result};

const OS: Failure = Failure::Os;

/// `jpeg_aritab`: (Qe, Next_Index_LPS, Next_Index_MPS, Switch_MPS).
const ARITAB: [(i64, u8, u8, u8); 114] = [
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
];

struct Arith {
    c: i64,
    a: i64,
    ct: i32,
    /// `unread_marker`.
    marker: u8,
}

impl Arith {
    fn new(marker: u8) -> Arith {
        Arith { c: 0, a: 0, ct: -16, marker }
    }

    /// `arith_decode`.
    fn decode(&mut self, input: &mut Input, st: &mut u8) -> Result<u8> {
        while self.a < 0x8000 {
            self.ct -= 1;
            if self.ct < 0 {
                let mut data: i64 = 0;
                if self.marker == 0 {
                    let mut b = input.byte_no_suspend()?;
                    if b == 0xff {
                        loop {
                            b = input.byte_no_suspend()?;
                            if b != 0xff {
                                break;
                            }
                        }
                        if b == 0 {
                            data = 0xff;
                        } else {
                            self.marker = b;
                        }
                    } else {
                        data = b as i64;
                    }
                }
                self.c = (self.c << 8) | data;
                self.ct += 8;
                if self.ct < 0 {
                    self.ct += 1;
                    if self.ct == 0 {
                        self.a = 0x8000;
                    }
                }
            }
            self.a <<= 1;
        }
        let mut sv = *st;
        let (qe, lps, mps, switch) = ARITAB[(sv & 0x7f) as usize];
        let nl = (switch << 7) | lps;
        let nm = mps;
        let mut temp = self.a - qe;
        self.a = temp;
        temp <<= self.ct;
        if self.c >= temp {
            self.c -= temp;
            if self.a < qe {
                self.a = qe;
                *st = (sv & 0x80) ^ nm;
            } else {
                self.a = qe;
                *st = (sv & 0x80) ^ nl;
                sv ^= 0x80;
            }
        } else if self.a < 0x8000 {
            if self.a < qe {
                *st = (sv & 0x80) ^ nl;
                sv ^= 0x80;
            } else {
                *st = (sv & 0x80) ^ nm;
            }
        }
        Ok(sv >> 7)
    }
}

/// Decode one arithmetic-coded scan. Returns the marker that ended it.
pub(super) fn scan(d: &mut Decoder, scan: &Scan) -> Result<u8> {
    let progressive = d.process == Process::Progressive;
    if d.process == Process::Lossless {
        return Err(OS); // JERR_ARITH_NOTIMPL
    }
    let n = scan.comps.len();
    let dc_tbl: Vec<usize> = scan.comps.iter().map(|&c| d.comps[c].dc_tbl).collect();
    let ac_tbl: Vec<usize> = scan.comps.iter().map(|&c| d.comps[c].ac_tbl).collect();
    let uses_dc = !progressive || (scan.ss == 0 && scan.ah == 0);
    let uses_ac = !progressive || scan.ss != 0;
    if uses_dc && dc_tbl.iter().any(|&t| t >= 16) || uses_ac && ac_tbl.iter().any(|&t| t >= 16) {
        return Err(OS);
    }
    let mut dc_stats = vec![[0u8; 64]; 16];
    let mut ac_stats = vec![[0u8; 256]; 16];
    let mut fixed = 113u8;
    let mut last_dc = vec![0i32; n];
    let mut dc_context = vec![0usize; n];
    let mut e = Arith::new(0);
    let (cols, rows, blocks) = d.mcu_blocks(scan);
    let blocks = blocks[0].clone();
    let mut restarts_to_go = d.restart_interval;
    let mut next_restart = 0u8;
    let slot = |ci: usize| scan.comps.iter().position(|&c| c == ci).unwrap();
    let imcu_rows = if n == 1 { d.comps[scan.comps[0]].v } else { 1 };
    for my in 0..rows {
        for mx in 0..cols {
            d.last_good = my / imcu_rows; // the arithmetic decoder never runs short
            if d.restart_interval != 0 {
                if restarts_to_go == 0 {
                    // process_restart: find the marker (without suspending), then reset the statistics in use.
                    let mut bits = Bits::new();
                    bits.marker = e.marker;
                    d.input.no_suspend = true;
                    let found = d.restart(&mut bits, &mut next_restart);
                    d.input.no_suspend = false;
                    found?;
                    for k in 0..n {
                        if uses_dc {
                            dc_stats[dc_tbl[k]] = [0; 64];
                            last_dc[k] = 0;
                            dc_context[k] = 0;
                        }
                        if uses_ac {
                            ac_stats[ac_tbl[k]] = [0; 256];
                        }
                    }
                    e = Arith::new(bits.marker);
                    restarts_to_go = d.restart_interval;
                }
                restarts_to_go -= 1;
            }
            if progressive && scan.ss == 0 && scan.ah != 0 {
                // DC refinement: the next bit of each DC value, at a fixed probability.
                let p1 = 1i16 << scan.al;
                for &(ci, v, h) in &blocks {
                    let at = d.block_at(scan, ci, mx, my, v, h);
                    if e.decode(&mut d.input, &mut fixed)? != 0 {
                        d.comps[ci].coefs[at][0] |= p1;
                    }
                }
                continue;
            }
            if e.ct == -1 {
                continue; // after a decoding error nothing more is decoded
            }
            'blocks: for &(ci, v, h) in &blocks {
                let k = slot(ci);
                let at = d.block_at(scan, ci, mx, my, v, h);
                if uses_dc {
                    let t = dc_tbl[k];
                    let st = dc_context[k];
                    if e.decode(&mut d.input, &mut dc_stats[t][st])? == 0 {
                        dc_context[k] = 0;
                    } else {
                        let sign = e.decode(&mut d.input, &mut dc_stats[t][st + 1])? as usize;
                        let st = st + 2 + sign;
                        let mut st = st;
                        let mut m = e.decode(&mut d.input, &mut dc_stats[t][st])? as i32;
                        if m != 0 {
                            st = 20;
                            while e.decode(&mut d.input, &mut dc_stats[t][st])? != 0 {
                                m <<= 1;
                                if m == 0x8000 {
                                    e.ct = -1;
                                    break 'blocks;
                                }
                                st += 1;
                            }
                        }
                        let (lo, hi) = ((1i32 << d.arith_dc_l[t]) >> 1, (1i32 << d.arith_dc_u[t]) >> 1);
                        dc_context[k] = if m < lo { 0 } else if m > hi { 12 + sign * 4 } else { 4 + sign * 4 };
                        let mut v = m;
                        st += 14;
                        m >>= 1;
                        while m != 0 {
                            if e.decode(&mut d.input, &mut dc_stats[t][st])? != 0 {
                                v |= m;
                            }
                            m >>= 1;
                        }
                        v += 1;
                        if sign != 0 {
                            v = -v;
                        }
                        last_dc[k] = (last_dc[k] + v) & 0xffff;
                    }
                    let shift = if progressive { scan.al } else { 0 };
                    d.comps[ci].coefs[at][0] = (last_dc[k] << shift) as i16;
                }
                if !uses_ac {
                    continue;
                }
                let t = ac_tbl[k];
                if progressive && scan.ah != 0 {
                    let p1 = 1i16 << scan.al;
                    let m1 = (-1i16) << scan.al;
                    let block = &mut d.comps[ci].coefs[at];
                    let mut kex = scan.se;
                    while kex > 0 && block[NATURAL[kex]] == 0 {
                        kex -= 1;
                    }
                    let mut kk = scan.ss;
                    while kk <= scan.se {
                        let mut st = 3 * (kk - 1);
                        if kk > kex && e.decode(&mut d.input, &mut ac_stats[t][st])? != 0 {
                            break;
                        }
                        loop {
                            let coef = &mut block[NATURAL[kk]];
                            if *coef != 0 {
                                if e.decode(&mut d.input, &mut ac_stats[t][st + 2])? != 0 {
                                    *coef = if *coef < 0 { coef.wrapping_add(m1) } else { coef.wrapping_add(p1) };
                                }
                                break;
                            }
                            if e.decode(&mut d.input, &mut ac_stats[t][st + 1])? != 0 {
                                *coef = if e.decode(&mut d.input, &mut fixed)? != 0 { m1 } else { p1 };
                                break;
                            }
                            st += 3;
                            kk += 1;
                            if kk > scan.se {
                                e.ct = -1;
                                break 'blocks;
                            }
                        }
                        kk += 1;
                    }
                    continue;
                }
                let (first, last) = if progressive { (scan.ss, scan.se) } else { (1, 63) };
                let shift = if progressive { scan.al } else { 0 };
                let mut kk = first;
                while kk <= last {
                    let mut st = 3 * (kk - 1);
                    if e.decode(&mut d.input, &mut ac_stats[t][st])? != 0 {
                        break;
                    }
                    while e.decode(&mut d.input, &mut ac_stats[t][st + 1])? == 0 {
                        st += 3;
                        kk += 1;
                        if kk > last {
                            e.ct = -1;
                            break 'blocks;
                        }
                    }
                    let sign = e.decode(&mut d.input, &mut fixed)?;
                    st += 2;
                    let mut m = e.decode(&mut d.input, &mut ac_stats[t][st])? as i32;
                    if m != 0 && e.decode(&mut d.input, &mut ac_stats[t][st])? != 0 {
                        m <<= 1;
                        st = if kk <= d.arith_ac_k[t] as usize { 189 } else { 217 };
                        while e.decode(&mut d.input, &mut ac_stats[t][st])? != 0 {
                            m <<= 1;
                            if m == 0x8000 {
                                e.ct = -1;
                                break 'blocks;
                            }
                            st += 1;
                        }
                    }
                    let mut v = m;
                    st += 14;
                    m >>= 1;
                    while m != 0 {
                        if e.decode(&mut d.input, &mut ac_stats[t][st])? != 0 {
                            v |= m;
                        }
                        m >>= 1;
                    }
                    v += 1;
                    if sign != 0 {
                        v = -v;
                    }
                    d.comps[ci].coefs[at][NATURAL[kk]] = ((v as u32) << shift) as i16;
                    kk += 1;
                }
            }
        }
    }
    if e.marker != 0 || d.single_scan {
        return Ok(e.marker); // after a single scan, jpeg_finish_decompress looks for the next marker
    }
    d.input.next_marker()
}
