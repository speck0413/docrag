//! Bounded original downloads and one-page PDF rasterization.
use crate::store;
use std::io::Read;
use std::path::Path;

pub const MISSING: &str = "Original unavailable. Use the Markdown citation instead.";
pub const LIMIT: u64 = 128 << 20;
pub const BLOB: u64 = 1 << 20;
const LARGE: &str = "Original exceeds the size limit. Use Markdown or ask for a smaller file.";

#[derive(PartialEq)]
pub struct File {
    pub name: String,
    pub bytes: Vec<u8>,
}

pub fn bounded(reader: impl Read, limit: u64) -> Result<Vec<u8>, String> {
    let mut bytes = Vec::new();
    reader
        .take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| MISSING)?;
    if bytes.len() as u64 > limit {
        return Err(LARGE.into());
    }
    Ok(bytes)
}

pub fn fetch(
    md: &Path,
    roots: &store::Originals,
    rel: &str,
    page: Option<usize>,
    limit: u64,
) -> Result<File, String> {
    let (name, bytes) = store::original_bytes(md, roots, rel, limit)?;
    let bytes = match page {
        None => bytes,
        Some(n) if name.to_ascii_lowercase().ends_with(".pdf") => {
            std::panic::catch_unwind(|| render(bytes, n)).map_err(|_| INVALID)??
        }
        Some(_) => return Err("Only PDFs have pages. Omit the page number.".into()),
    };
    Ok(File { name, bytes })
}

const INVALID: &str = "Cannot render this PDF. Check the original or use Markdown.";

fn render(bytes: Vec<u8>, number: usize) -> Result<Vec<u8>, String> {
    let pdf = hayro::hayro_syntax::Pdf::new(bytes).map_err(|_| INVALID)?;
    let page = number
        .checked_sub(1)
        .and_then(|i| pdf.pages().get(i))
        .ok_or("Page outside the PDF. Choose a page starting at 1.")?;
    let (w, h) = page.render_dimensions();
    let scale = (1599.0 / w.max(h)).min(2.0);
    if ![w, h].iter().all(|v| (1.0..=1600.0).contains(&(v * scale))) {
        return Err(INVALID.into());
    }
    let pixmap = hayro::render(
        page,
        &hayro::RenderCache::new(),
        &Default::default(),
        &Default::default(),
        &hayro::PixmapSettings {
            x_scale: scale,
            y_scale: scale,
            bg_color: hayro::vello_cpu::color::palette::css::WHITE,
        },
    );
    let mut png = Vec::new();
    let mut enc = png::Encoder::new(&mut png, pixmap.width().into(), pixmap.height().into());
    enc.set_color(png::ColorType::Rgba);
    enc.write_header()
        .and_then(|mut writer| writer.write_image_data(pixmap.data_as_u8_slice()))
        .map_err(|_| INVALID)?;
    Ok(png)
}
