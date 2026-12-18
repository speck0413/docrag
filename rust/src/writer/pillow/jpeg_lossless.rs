//! libjpeg-turbo's lossless process (jdlhuff.c, jddiffct.c, jdlossls.c) for 8-bit samples.

use super::jpeg::{Bits, Decoder, Derived, Scan};
use super::{Failure, Result};

const OS: Failure = Failure::Os;

/// Decode one lossless Huffman scan into the components' samples. Returns the marker that ended it.
pub(super) fn huffman_scan(d: &mut Decoder, scan: &Scan, tables: &[Option<Derived>]) -> Result<u8> {
    // start_pass_lossless
    if !(1..=7).contains(&scan.ss) || scan.se != 0 || scan.ah != 0 || scan.al >= 8 {
        return Err(OS);
    }
    let psv = scan.ss;
    let al = scan.al;
    let interleaved = scan.comps.len() > 1;
    let mcus_per_row = if interleaved { d.mcus_x } else { d.comps[scan.comps[0]].dw };
    if !d.restart_interval.is_multiple_of(mcus_per_row) {
        return Err(OS);
    }
    let restart_rows = d.restart_interval / mcus_per_row;
    let mut rows_to_go = restart_rows;
    let mut next_restart = 0u8;
    let mut bits = Bits::new();
    let total_imcu_rows = d.mcus_y;
    let ncomp = d.comps.len();
    let mut first_row = vec![true; ncomp];
    // The differences of the scan's components, then their undifferenced values.
    let mut diffs: Vec<Vec<i32>> = d.comps.iter().map(|c| vec![0; c.grid_w * c.grid_h]).collect();
    let mut undiff: Vec<Vec<i32>> = d.comps.iter().map(|c| vec![0; c.grid_w * c.grid_h]).collect();
    // The samples of one MCU: (component, row offset, column offset).
    let mut layout = Vec::new();
    for &ci in &scan.comps {
        let c = &d.comps[ci];
        let (mw, mh) = if interleaved { (c.h, c.v) } else { (1, 1) };
        for y in 0..mh {
            for x in 0..mw {
                layout.push((ci, y, x, mw));
            }
        }
    }
    let last: Vec<usize> = d.comps.iter().map(|c| if c.dh % c.v == 0 { c.v } else { c.dh % c.v }).collect();
    let last_rows = |ci: usize| last[ci];
    for imcu in 0..total_imcu_rows {
        let last = imcu == total_imcu_rows - 1;
        let mcu_rows = if interleaved { 1 } else if last { last_rows(scan.comps[0]) } else { d.comps[scan.comps[0]].v };
        for yoff in 0..mcu_rows {
            if d.restart_interval != 0
                && rows_to_go == 0 {
                    d.restart(&mut bits, &mut next_restart)?;
                    first_row.fill(true);
                    rows_to_go = restart_rows;
                }
            if bits.short {
                // The data ran out: the row's differences are zero, and prediction starts over.
                first_row.fill(true);
            } else {
                for mcu in 0..mcus_per_row {
                    for (k, &(ci, y, x, mw)) in layout.iter().enumerate() {
                        let slot = if interleaved { scan.comps.iter().position(|&c| c == ci).unwrap() } else { 0 };
                        let _ = k;
                        let t = tables[slot].as_ref().unwrap();
                        let s = bits.huff(&mut d.input, t)? as u32;
                        let diff = match s {
                            0 => 0,
                            16 => 32768,
                            _ => {
                                let r = bits.get(&mut d.input, s)?;
                                super::jpeg::extend(r, s)
                            }
                        };
                        let c = &d.comps[ci];
                        let row = imcu * c.v + if interleaved { y } else { yoff };
                        let col = mcu * mw + x;
                        diffs[ci][row * c.grid_w + col] = diff;
                    }
                }
            }
            if d.restart_interval != 0 {
                rows_to_go -= 1;
            }
        }
        // Undifference and scale the iMCU row, component by component, leaving out dummy samples and rows.
        for &ci in &scan.comps {
            let (v, gw, width) = (d.comps[ci].v, d.comps[ci].grid_w, d.comps[ci].dw);
            let rows = if last { last_rows(ci) } else { v };
            for r in 0..rows {
                let row = imcu * v + r;
                let at = row * gw;
                let diff = &diffs[ci][at..at + width];
                let prev: Vec<i32> = if row > 0 { undiff[ci][at - gw..at - gw + width].to_vec() } else { vec![0; width] };
                let out = &mut undiff[ci][at..at + width];
                if first_row[ci] {
                    let mut ra = (diff[0] + (1 << (8 - al - 1))) & 0xffff;
                    out[0] = ra;
                    for x in 1..width {
                        ra = (diff[x] + ra) & 0xffff;
                        out[x] = ra;
                    }
                    first_row[ci] = false;
                } else if psv == 1 {
                    let mut ra = (diff[0] + prev[0]) & 0xffff;
                    out[0] = ra;
                    for x in 1..width {
                        ra = (diff[x] + ra) & 0xffff;
                        out[x] = ra;
                    }
                } else {
                    let mut rb = prev[0];
                    let mut ra = (diff[0] + rb) & 0xffff;
                    out[0] = ra;
                    for x in 1..width {
                        let rc = rb;
                        rb = prev[x];
                        let p = match psv {
                            2 => rb,
                            3 => rc,
                            4 => ra + rb - rc,
                            5 => ra + ((rb - rc) >> 1),
                            6 => rb + ((ra - rc) >> 1),
                            _ => (ra + rb) >> 1,
                        };
                        ra = (diff[x] + p) & 0xffff;
                        out[x] = ra;
                    }
                }
                let samples = &mut d.comps[ci].samples[at..at + width];
                for (s, &u) in samples.iter_mut().zip(undiff[ci][at..at + width].iter()) {
                    *s = ((u << al) & 0xff) as u16;
                }
            }
        }
    }
    d.end_of_scan(&mut bits)
}
