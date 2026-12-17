//! `docrag export-md`: docrag's stored Markdown from DoclingDocument JSON, the Rust side of `ingest.py` `_export`.
//!
//! Writes the per-page layout (`<!-- page: N -->` before every page, empty pages included), one figure block per
//! kept picture with its PNG under `<stem>_assets/`, and the `.md.zst` or `.md` file. The Markdown itself comes
//! from `serialize`, a copy of docmill's docling-core serializer. The Python writer still publishes; it calls this
//! only when `exporter = "rust"` is configured, so a store can be built either way and compared byte for byte.
//!
//! Not here: the `text in figure, from the PDF` words (they need pdfium, so the caller passes them in). Machine
//! captions (`--caption-url`) come from `caption`.
pub mod caption;
pub mod check;
pub mod schema;
pub mod serialize;

use base64::Engine as _;
use serde_json::Value as V;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::Write;
use std::path::Path;

/// Figures smaller than this in either dimension are icons and rules, not figures (`MIN_FIGURE_PX` in Python).
const MIN_FIGURE_PX: u32 = 96;

pub struct Options<'a> {
    /// Marks each picture in the serializer's output until its figure block replaces it.
    pub placeholder: &'a str,
    /// Words the PDF prints inside each picture, by picture `self_ref` (pypdfium2 on the Python side).
    pub figure_text: &'a HashMap<String, String>,
    /// List the words of a picture's text children (docmill's OCR) when the PDF gave none.
    pub ocr_words: bool,
    /// Ask a vision model for a caption of each kept figure (`--caption-url`, `--caption-model`).
    pub caption: Option<&'a caption::Captioner<'a>>,
}

/// Python's `str.isspace`, which `str.split()` and `str.strip()` use. Rust's `char::is_whitespace` leaves out
/// the four separators U+001C to U+001F.
fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python's `" ".join(s.split())`.
pub(crate) fn words(s: &str) -> String {
    s.split(py_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")
}

/// `urllib.parse.quote(s)`: percent-encode every UTF-8 byte except letters, digits, `_.-~` and `/`.
fn quote(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || b"_.-~/".contains(&b) {
            out.push(b as char)
        } else {
            out += &format!("%{b:02X}")
        }
    }
    out
}

/// `store.assets_stem`: `sub/x.md.zst` -> `x`.
pub fn assets_stem(md_name: &str) -> &str {
    let base = md_name.rsplit('/').next().unwrap_or(md_name);
    let base = base.strip_suffix(".zst").unwrap_or(base);
    base.strip_suffix(".md").unwrap_or(base)
}

fn page_of(item: &V) -> usize {
    item["prov"][0]["page_no"].as_u64().unwrap_or(0) as usize
}

fn resolve<'a>(doc: &'a V, r: &V) -> Option<&'a V> {
    doc.pointer(r["$ref"].as_str()?.strip_prefix('#')?)
}

/// docling-core `fill_placeholders` as `ingest.py` defines it: each placeholder, in order, takes the matching
/// block ('' for a skipped figure). Extra blocks go under a Figures heading; extra placeholders are dropped.
pub fn fill_placeholders(md: &str, placeholder: &str, blocks: &[&str]) -> String {
    let mut parts = md.split(placeholder);
    let mut text = parts.next().unwrap_or_default().to_owned();
    let mut used = 0;
    for rest in parts {
        text += blocks.get(used).copied().unwrap_or_default();
        text += rest;
        used += 1;
    }
    let extra: Vec<&str> = blocks.iter().skip(used).copied().filter(|b| !b.is_empty()).collect();
    if !extra.is_empty() {
        text = format!("{}\n\n## Figures\n\n{}\n", text.trim_end_matches('\n'), extra.join("\n\n"));
    }
    text
}

/// The pictures docling-core's `iterate_items()` yields, in tree order: body-layer pictures reached from the body
/// through groups and items, but not through a picture's own children other than its captions.
fn body_pictures<'a>(doc: &'a V, node: &'a V, depth: usize, out: &mut Vec<&'a V>) {
    if depth > 512 {
        return;
    }
    let me = node["self_ref"].as_str().unwrap_or_default();
    let is_picture = me.starts_with("#/pictures/");
    if is_picture && node["content_layer"].as_str().unwrap_or("body") == "body" {
        out.push(node);
    }
    let captions: HashSet<&str> =
        node["captions"].as_array().into_iter().flatten().filter_map(|r| r["$ref"].as_str()).collect();
    for r in node["children"].as_array().into_iter().flatten() {
        if is_picture && !r["$ref"].as_str().is_some_and(|c| captions.contains(c)) {
            continue;
        }
        if let Some(child) = resolve(doc, r) {
            body_pictures(doc, child, depth + 1, out)
        }
    }
}

/// A picture's embedded PNG and its size, or None when it has no image. Pictures in the JSON carry their image
/// as a `data:` URI (Docling's `save_as_json(image_mode=EMBEDDED)`, docmill `--image-export-mode embedded`).
fn picture_png(pic: &V, number: usize) -> Result<Option<(Vec<u8>, u32, u32)>, String> {
    let Some(uri) = pic["image"]["uri"].as_str() else {
        return Ok(None);
    };
    let fail = |why: &str| format!("Picture {number} has {why}. Export this document with exporter = \"python\".");
    let encoded = uri.strip_prefix("data:").and_then(|u| u.split_once(',')).map(|(_, data)| data);
    let encoded = encoded.ok_or_else(|| fail("an image that is not embedded in the JSON"))?;
    let png = base64::engine::general_purpose::STANDARD
        .decode(encoded.as_bytes().iter().copied().filter(|b| !b.is_ascii_whitespace()).collect::<Vec<u8>>())
        .map_err(|_| fail("an embedded image that is not valid base64"))?;
    let mut reader = png::Decoder::new(std::io::Cursor::new(&png[..]))
        .read_info()
        .map_err(|_| fail("an embedded image that is not a PNG"))?;
    let (width, height) = (reader.info().width, reader.info().height);
    // Decode every frame row so a damaged PNG fails here, as Pillow's re-save does in the Python exporter.
    let mut buf = vec![0; reader.output_buffer_size().ok_or_else(|| fail("an embedded PNG too large to decode"))?];
    reader.next_frame(&mut buf).map_err(|_| fail("a damaged embedded PNG"))?;
    Ok(Some((png, width, height)))
}

/// docling-core `caption_text`: each caption's plain text, concatenated.
fn caption_text(doc: &V, pic: &V) -> Result<String, String> {
    fn subtree(doc: &V, item: &V, depth: usize) -> Result<String, String> {
        if depth > check::MAX_DEPTH {
            return Err(check::too_deep());
        }
        let mut parts: Vec<String> = Vec::new();
        if item["self_ref"].as_str().is_some_and(|r| r.starts_with("#/tables/")) {
            // docling-core reads a table's grid, where a spanning cell fills every slot it covers. The grid is
            // bounded by `check::document`.
            let data = &item["data"];
            let (h, w) = (data["num_rows"].as_u64().unwrap_or(0) as usize, data["num_cols"].as_u64().unwrap_or(0) as usize);
            let mut grid: Vec<Option<&V>> = vec![None; h * w];
            for c in data["table_cells"].as_array().into_iter().flatten() {
                let at = |k: &str| c[k].as_u64().unwrap_or(0) as usize;
                for r in at("start_row_offset_idx")..at("end_row_offset_idx").min(h) {
                    for col in at("start_col_offset_idx")..at("end_col_offset_idx").min(w) {
                        grid[r * w + col] = Some(c);
                    }
                }
            }
            let texts = grid.iter().flatten().filter_map(|c| c["text"].as_str()).filter(|t| !t.is_empty());
            return Ok(texts.collect::<Vec<_>>().join(" "));
        }
        if let Some(t) = item["text"].as_str().filter(|t| !t.is_empty()) {
            parts.push(t.to_owned());
        }
        for r in item["children"].as_array().into_iter().flatten() {
            if let check::Obj::Item(child, _) = check::resolve(doc, r["$ref"].as_str().unwrap_or_default())? {
                let t = subtree(doc, child, depth + 1)?;
                if !t.is_empty() {
                    parts.push(t);
                }
            }
        }
        Ok(parts.join(if item["label"] == "inline" { "" } else { " " }))
    }
    let mut text = String::new();
    for r in pic["captions"].as_array().into_iter().flatten() {
        let cap = check::resolve(doc, r["$ref"].as_str().unwrap_or_default())?.item("_get_plain_text")?;
        if cap["children"].as_array().is_none_or(Vec::is_empty) {
            text += cap["text"].as_str().unwrap_or_default();
        } else {
            text += &subtree(doc, cap, 0)?;
        }
    }
    Ok(text)
}

/// `_ocr_text`: the words of a picture's text children, as docmill's OCR left them.
fn ocr_text(doc: &V, pic: &V) -> Result<String, String> {
    let mut out = Vec::new();
    for r in pic["children"].as_array().into_iter().flatten() {
        let child = check::resolve(doc, r["$ref"].as_str().unwrap_or_default())?;
        if let Some(text) = child.item("text").ok().and_then(|c| c["text"].as_str()) {
            if !text.trim_matches(py_space).is_empty() {
                out.push(words(text));
            }
        }
    }
    Ok(out.join(" · "))
}

/// Export `doc` as docrag stores it, writing figures under `stage/<stem>_assets/`. Returns the Markdown.
pub fn export(doc: &V, stage: &Path, md_name: &str, opts: &Options) -> Result<String, String> {
    if doc["schema_name"] != "DoclingDocument" || !doc["body"].is_object() {
        return Err("The input is not DoclingDocument JSON. Pass a file saved by Docling or docmill.".into());
    }
    check::document(doc)?;
    let stem = assets_stem(md_name);
    let assets = stage.join(format!("{stem}_assets"));
    let pictures = doc["pictures"].as_array().map_or(&[][..], Vec::as_slice);

    // One block per picture, numbered by its position in the document; '' when skipped (too small or no image).
    let mut blocks: Vec<(usize, String)> = Vec::with_capacity(pictures.len());
    for (i, pic) in pictures.iter().enumerate() {
        let number = i + 1;
        let page = page_of(pic);
        let Some((png, width, height)) = picture_png(pic, number)? else {
            if pic["prov"].as_array().is_some_and(|p| !p.is_empty())
                && doc["pages"][page.to_string()]["image"]["uri"].is_string()
            {
                return Err(format!("Picture {number} has no image of its own, only its page does. Export this \
                                    document with exporter = \"python\"."));
            }
            blocks.push((page, String::new()));
            continue;
        };
        if width < MIN_FIGURE_PX || height < MIN_FIGURE_PX {
            blocks.push((page, String::new()));
            continue;
        }
        fs::create_dir_all(&assets).map_err(|e| format!("Cannot create {}: {e}", assets.display()))?;
        let name = format!("fig_{number:03}.png");
        fs::write(assets.join(&name), &png).map_err(|e| format!("Cannot write {}: {e}", assets.join(&name).display()))?;
        let cap = words(&caption_text(doc, pic)?);
        let mut tag = if page > 0 { format!("fig_{number:03} (p.{page})") } else { format!("fig_{number:03}") };
        if !cap.is_empty() {
            tag += ": ";
            tag += &cap.replace('\\', "\\\\").replace('[', "\\[").replace(']', "\\]");
        }
        let mut block = format!("![{tag}](<{}_assets/{name}>)", quote(stem));
        let from_pdf = pic["self_ref"].as_str().and_then(|r| opts.figure_text.get(r)).filter(|w| !w.is_empty());
        if let Some(w) = from_pdf {
            block += &format!("\n> [text in figure, from the PDF: {w}]");
        } else if opts.ocr_words {
            let w = ocr_text(doc, pic)?;
            if !w.is_empty() {
                block += &format!("\n> [text in figure, read by OCR: {w}]");
            }
        }
        if let Some(c) = opts.caption {
            // Captioning is best effort; the figure itself is kept.
            match c.figure(&assets.join(&name), page, &cap) {
                Ok(text) => block += &format!("\n{text}"),
                Err(_) if crate::writer::stop::stopping() => return Err(caption::INTERRUPTED.into()),
                Err(e) => block += &format!("\n> [figure caption failed: {e}]"),
            }
        }
        blocks.push((page, block));
    }

    // Placeholders follow the body tree, so fill them with the body pictures in that order, each under the page
    // the exporter places it on: its first provenance page.
    let block_of: HashMap<&str, &str> = pictures
        .iter()
        .zip(&blocks)
        .map(|(pic, (_, block))| (pic["self_ref"].as_str().unwrap_or_default(), block.as_str()))
        .collect();
    let mut in_tree = Vec::new();
    body_pictures(doc, &doc["body"], 0, &mut in_tree);
    let mut all: Vec<&str> = Vec::new();
    let mut by_page: HashMap<usize, Vec<&str>> = HashMap::new();
    for pic in in_tree {
        let me = pic["self_ref"].as_str().unwrap_or_default();
        if block_of.contains_key(me) {
            all.push(me);
            by_page.entry(page_of(pic)).or_default().push(me);
        }
    }
    let mut placed: HashSet<&str> = HashSet::new();
    let ph = opts.placeholder;
    check::captions(doc)?;

    let mut pages: Vec<usize> =
        doc["pages"].as_object().into_iter().flatten().filter_map(|(k, _)| k.parse::<usize>().ok()).collect();
    pages.sort_unstable();
    pages.dedup();
    if pages.is_empty() {
        let md = serialize::markdown(doc, ph)?;
        placed.extend(all.iter().copied());
        let mut order: Vec<&str> = all.iter().map(|r| block_of[r]).collect();
        order.extend(
            pictures
                .iter()
                .filter_map(|p| p["self_ref"].as_str())
                .filter(|r| !placed.contains(r))
                .map(|r| block_of[r])
                .filter(|b| !b.is_empty()),
        );
        return Ok(fill_placeholders(&md, ph, &order));
    }

    let segments = serialize::pages(doc, ph)?;
    let mut parts: Vec<String> = Vec::with_capacity(pages.len());
    for p in &pages {
        let refs = by_page.get(p).map_or(&[][..], Vec::as_slice);
        placed.extend(refs.iter().copied());
        let order: Vec<&str> = refs.iter().map(|r| block_of[r]).collect();
        let md = segments.get(p).map_or("", String::as_str);
        parts.push(format!("<!-- page: {p} -->\n\n{}", fill_placeholders(md, ph, &order).trim_matches('\n')));
    }
    // A picture outside the body tree (a header picture in the furniture layer) goes at the end of its own page;
    // one with no page goes before the first marker, claiming none.
    let mut unplaced: BTreeMap<usize, Vec<&str>> = BTreeMap::new();
    for (pic, (page, block)) in pictures.iter().zip(&blocks) {
        if !block.is_empty() && !placed.contains(pic["self_ref"].as_str().unwrap_or_default()) {
            let at = if pages.binary_search(page).is_ok() { *page } else { 0 };
            unplaced.entry(at).or_default().push(block);
        }
    }
    for (at, p) in pages.iter().enumerate() {
        if let Some(extra) = unplaced.get(p) {
            parts[at] = fill_placeholders(&parts[at], ph, extra);
        }
    }
    let mut text = parts.join("\n\n") + "\n";
    if let Some(extra) = unplaced.get(&0) {
        text = fill_placeholders("", ph, extra).trim_start_matches('\n').to_owned() + "\n" + &text;
    }
    Ok(text)
}

/// Write the Markdown as `store.stage_markdown` does: zstd level 3 with a checksum for `.zst`, else plain.
pub fn write_markdown(path: &Path, text: &str) -> Result<(), String> {
    let fail = |e: std::io::Error| format!("Cannot write {}: {e}", path.display());
    let file = fs::File::create(path).map_err(fail)?;
    if path.extension().is_some_and(|e| e == "zst") {
        let mut enc = zstd::stream::Encoder::new(file, 3).map_err(fail)?;
        enc.include_checksum(true).map_err(fail)?;
        for line in text.split_inclusive('\n') {
            enc.write_all(line.as_bytes()).map_err(fail)?;
        }
        enc.finish().map_err(fail)?.sync_all().map_err(fail)
    } else {
        let mut file = file;
        file.write_all(text.as_bytes()).map_err(fail)?;
        file.sync_all().map_err(fail)
    }
}

/// A random placeholder per run, so no text in a document (such as a literal `<!-- image -->`) can take a
/// picture's place.
pub fn placeholder() -> String {
    use ring::rand::SecureRandom;
    let mut bytes = [0u8; 16];
    ring::rand::SystemRandom::new().fill(&mut bytes).expect("system random source");
    format!("<!-- docrag-picture-{} -->", bytes.iter().map(|b| format!("{b:02x}")).collect::<String>())
}

/// `docrag export-md GRAPH --stage DIR --name NAME --out FILE [--figure-text JSON] [--ocr-words]`.
pub fn run(graph: &Path, stage: &Path, md_name: &str, out: &Path, figure_text: Option<&Path>, ocr_words: bool,
           caption: Option<&caption::Captioner>) -> Result<(), String> {
    let read = |p: &Path| fs::read(p).map_err(|e| format!("Cannot read {}: {e}", p.display()));
    let mut doc: V = serde_json::from_slice(&read(graph)?)
        .map_err(|e| format!("{} is not valid JSON ({e}). Pass DoclingDocument JSON.", graph.display()))?;
    if doc["schema_name"] != "DoclingDocument" || !doc["body"].is_object() {
        return Err("The input is not DoclingDocument JSON. Pass a file saved by Docling or docmill.".into());
    }
    schema::validate(&mut doc)?;
    let figure_text: HashMap<String, String> = match figure_text {
        Some(p) => serde_json::from_slice(&read(p)?).map_err(|e| {
            format!("{} is not a JSON object of picture references to text ({e}).", p.display())
        })?,
        None => HashMap::new(),
    };
    let ph = placeholder();
    let text = export(&doc, stage, md_name, &Options { placeholder: &ph, figure_text: &figure_text, ocr_words, caption })?;
    write_markdown(out, &text)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn python_whitespace_and_quoting() {
        assert_eq!(words(" a\u{1f}b\u{a0} c\n"), "a b c");
        assert_eq!(quote("a b/ü_~"), "a%20b/%C3%BC_~");
        assert_eq!(assets_stem("sub/x.md.zst"), "x");
        assert_eq!(assets_stem("x.txt"), "x.txt");
    }

    #[test]
    fn fill_matches_python() {
        assert_eq!(fill_placeholders("a P b P c P", "P", &["1", ""]), "a 1 b  c ");
        assert_eq!(fill_placeholders("a\n\n", "P", &["1", "", "2"]), "a\n\n## Figures\n\n1\n\n2\n");
        assert_eq!(fill_placeholders("", "P", &["1"]), "\n\n## Figures\n\n1\n");
    }

    fn list_doc(second_enumerated: bool) -> V {
        let item = |i: usize, marker: &str, enumerated: bool| {
            json!({"self_ref": format!("#/texts/{i}"), "parent": {"$ref": "#/groups/0"}, "children": [],
                   "content_layer": "body", "label": "list_item", "prov": [], "orig": "x", "text": format!("item {i}"),
                   "enumerated": enumerated, "marker": marker})
        };
        json!({"schema_name": "DoclingDocument", "body": {"self_ref": "#/body", "children": [{"$ref": "#/groups/0"}],
               "content_layer": "body", "label": "unspecified"},
               "groups": [{"self_ref": "#/groups/0", "parent": {"$ref": "#/body"}, "label": "list", "content_layer": "body",
                           "children": [{"$ref": "#/texts/0"}, {"$ref": "#/texts/1"}]}],
               "texts": [item(0, "1.", true), item(1, "", second_enumerated)], "pictures": [], "tables": [], "pages": {}})
    }

    #[test]
    fn unmarked_item_after_enumerated_first_item_is_numbered() {
        assert_eq!(serialize::markdown(&list_doc(false), "P").unwrap(), "1. item 0\n2. item 1");
    }

    #[test]
    fn caption_hyperlink_is_not_written() {
        let doc = json!({"schema_name": "DoclingDocument",
            "body": {"self_ref": "#/body", "children": [{"$ref": "#/pictures/0"}], "label": "unspecified"},
            "texts": [{"self_ref": "#/texts/0", "parent": {"$ref": "#/pictures/0"}, "children": [], "label": "caption",
                       "prov": [], "orig": "Figure 1", "text": "Figure 1", "hyperlink": "https://example.com/f1",
                       "formatting": {"bold": true}}],
            "pictures": [{"self_ref": "#/pictures/0", "parent": {"$ref": "#/body"}, "children": [{"$ref": "#/texts/0"}],
                          "label": "picture", "prov": [], "captions": [{"$ref": "#/texts/0"}]}],
            "groups": [], "tables": [], "pages": {}});
        assert_eq!(serialize::markdown(&doc, "P").unwrap(), "Figure 1\n\nP");
    }
}
