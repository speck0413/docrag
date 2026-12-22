//! DoclingDocument JSON to Markdown, matching docling-core 2.110's `export_to_markdown` byte for byte.
//!
//! Copied from docmill (workspace 0.3.3 source on main, 2026-12-14): `docmill/src/serialize.rs` and the
//! `escape`/`fence`/`table` helpers in `docmill/src/lib.rs`. MIT License, Copyright (c) 2026 speck0413.
//! docmill ports Docling's serializer (docling-core, MIT, Copyright (c) 2024 International Business Machines).
//!
//! Changes from docmill, kept small so they can go back upstream:
//! - Only what docrag stores: placeholder pictures (with a caller-chosen placeholder), no plain text, no agent
//!   index, no compact tables, no docmill figure labels (docrag drops `docmill__` metadata before export).
//! - Page segments instead of page markers: the text is cut at page changes by offset, so a code block that
//!   contains `<!-- page: N -->` cannot move a cut.
//! - Fix: an item with no marker in a list whose first item is enumerated is numbered by its position
//!   (docling-core `first_item_is_enumerated`), not written as `-`.
//! - Fix: captions and footnotes of a table, picture or code item are written only with that item and without
//!   their own formatting or hyperlink, as docling-core's `serialize_captions` and `serialize_footnotes` do
//!   (docling-core skips them where they sit in the body tree).
//! - Fix: blocks inside a list item (code, a table, a paragraph, a sub-list next to them) are written after the
//!   item's text, indented to its content column with blank lines around them, as docling-core's
//!   `_serialize_list_continuations` does, instead of flush left. At any depth, a block that sits directly in a
//!   list is indented to the list's level, and a sub-list that follows a block of its list is not hung on an
//!   empty item (docling-core's list serializer).
//! - Fix: a table inside a table cell is flattened to its cells' text, joined with spaces and without its
//!   caption, as docling-core does for a table nested in a rich cell (`_collect_subtree_text`).
//! - Fix: with pages, an item with no location of its own is left out of every page (its children and captions
//!   are judged on their own), as docling-core's page filter does, instead of joining the page before it.
//! - Added: item meta (summary, description, keywords, topics, classification, molecule, custom fields) after
//!   the item, as docling-core's `MarkdownMetaSerializer` writes it; meta it places or formats otherwise is refused.
use serde_json::Value as V;
use std::collections::{BTreeMap, HashSet};

fn array(v: &V) -> &[V] {
    v.as_array().map_or(&[], Vec::as_slice)
}
fn string(v: &V) -> &str {
    v.as_str().unwrap_or_default()
}
fn index(v: &V) -> usize {
    v.as_u64().unwrap_or_default() as usize
}
/// An item outside the body layer (furniture, background, invisible, notes), which docling-core's Markdown leaves
/// out by default.
fn hidden(n: &V) -> bool {
    n["content_layer"].as_str().is_some_and(|l| l != "body")
}
fn destination(url: &str) -> String {
    let mut out = String::new();
    for (i, c) in url.char_indices() {
        if c.is_ascii_control() || " ()<>\"\\".contains(c) {
            out += &format!("%{:02X}", c as u32)
        } else if c == '&'
            && url[i + 1..].split_once(';').is_some_and(|(entity, _)| {
                !entity.is_empty() && entity.chars().all(|c| c.is_ascii_alphanumeric() || c == '#')
            })
        {
            out += "&amp;"
        } else {
            out.push(c)
        }
    }
    out
}
/// A hyperlink as docling-core reads (`AnyUrl | Path`) and writes (`hyperlink_uri`) it: the URL pydantic makes of
/// it (pydantic-core parses with this same WHATWG `url` crate), else the POSIX path Python makes of it.
fn link(s: &str) -> String {
    // pydantic-core's `url` predates percent-encoding `^` in paths, so `^` goes through as a stand-in it keeps.
    const KEPT: char = '\u{E000}';
    if let Ok(u) = url::Url::parse(s) {
        let kept = (s.contains('^') && !s.contains(KEPT)).then(|| url::Url::parse(&s.replace('^', "\u{E000}")).ok());
        return match kept.flatten() {
            Some(k) => String::from(k).replace("%EE%80%80", "^"),
            None => u.into(),
        };
    }
    native_path(s)
}
/// docling-core keeps any other hyperlink as a native `Path` and writes `as_posix()`: `PurePosixPath` here, with
/// empty and "." parts dropped, exactly two leading slashes kept, and nothing at all as ".".
#[cfg(not(windows))]
fn native_path(s: &str) -> String {
    let lead = if s.starts_with("//") && !s.starts_with("///") { "//" } else if s.starts_with('/') { "/" } else { "" };
    let body = s.split('/').filter(|p| !p.is_empty() && *p != ".").collect::<Vec<_>>().join("/");
    if lead.is_empty() && body.is_empty() { ".".into() } else { format!("{lead}{body}") }
}
/// On Windows, `PureWindowsPath`: `\` separates too, a drive letter (`C:`) or UNC share (`//host/share`, which
/// always has a root) leads, empty and "." parts are dropped, and nothing at all is ".".
#[cfg(windows)]
fn native_path(s: &str) -> String {
    let s = s.replace('\\', "/");
    let b = s.as_bytes();
    let (drive, rest) = if s.starts_with("//") && b.get(2).is_some_and(|&c| c != b'/') {
        let server = s[2..].find('/').map_or(s.len(), |i| i + 2);
        let share = s.get(server + 1..).and_then(|t| t.find('/')).map_or(s.len(), |i| i + server + 1);
        (&s[..share], &s[share..])
    } else if b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':' {
        (&s[..2], &s[2..])
    } else {
        ("", s.as_str())
    };
    let root = if rest.starts_with('/') || (drive.starts_with("//") && drive[2..].contains('/')) { "/" } else { "" };
    let body = rest.split('/').filter(|p| !p.is_empty() && *p != ".").collect::<Vec<_>>().join("/");
    if drive.is_empty() && root.is_empty() && body.is_empty() { ".".into() } else { format!("{drive}{root}{body}") }
}
fn safe(url: &str) -> bool {
    let s = url.trim().replace(['\n', '\r', '\t'], "").to_ascii_lowercase();
    s.split_once(':').is_none_or(|(scheme, _)| {
        scheme.len() == 1
            || scheme.contains(['/', '?', '#'])
            || matches!(scheme, "https" | "http" | "mailto" | "ftp" | "tel" | "ftps" | "file" | "sftp")
    })
}
fn decorate(t: String, node: &V) -> String {
    let core = t.trim();
    if core.is_empty() {
        return t;
    }
    let mut s = core.to_owned();
    for (k, marker) in [("bold", "**"), ("italic", "*"), ("strikethrough", "~~")] {
        if node["formatting"][k] == true {
            s = format!("{marker}{s}{marker}")
        }
    }
    if let Some(href) = node["hyperlink"].as_str().map(link).filter(|v| safe(v)) {
        s = format!("[{s}]({})", destination(&href))
    }
    format!("{}{s}{}", &t[..t.len() - t.trim_start().len()], &t[t.trim_end().len()..])
}
fn code(t: &str, lang: &str, inline: bool) -> String {
    if inline {
        let f = fence(t, 1);
        let pad = if t.starts_with('`') || t.ends_with('`') || t.starts_with(' ') && t.ends_with(' ') && !t.trim().is_empty() {
            " "
        } else {
            ""
        };
        format!("{f}{pad}{t}{pad}{f}")
    } else {
        let f = fence(t, 3);
        let lang = if lang == "unknown" { String::new() } else { lang.to_lowercase() };
        format!("{f}{lang}\n{t}\n{f}")
    }
}
fn escape(s: &str) -> String {
    let mut out = String::new();
    let mut image_end = 0;
    for (i, c) in s.char_indices() {
        if c == '!' && s[i..].starts_with("![") {
            let line = s[i..].lines().next().unwrap_or_default();
            if let Some((_, url)) = line.split_once("](") {
                if let Some((_, suffix)) = url.split_once(')') {
                    image_end = i + line.len() - suffix.len();
                }
            }
        }
        match c {
            '_' if i >= image_end && !s[..i].ends_with('\\') => out += "\\_",
            '&' => out += "&amp;",
            '<' => out += "&lt;",
            '>' => out += "&gt;",
            _ => out.push(c),
        }
    }
    out
}
fn fence(s: &str, min: usize) -> String {
    let longest = s.split(|c| c != '`').map(str::len).max().unwrap_or(0);
    "`".repeat(min.max(longest + 1))
}
/// Python's `textwrap.indent`: prefix every line that is not only whitespace.
fn indent(text: &str, prefix: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for line in text.split_inclusive('\n') {
        if line.chars().any(|c| !super::py_space(c)) {
            out.push_str(prefix)
        }
        out.push_str(line)
    }
    out
}

/// The zero of each run of Unicode decimal digits (category Nd) outside ASCII, from Python's `unicodedata` 15.1.
const DIGIT_ZEROS: [u32; 67] = [
    0x660, 0x6f0, 0x7c0, 0x966, 0x9e6, 0xa66, 0xae6, 0xb66, 0xbe6, 0xc66, 0xce6, 0xd66, 0xde6, 0xe50, 0xed0, 0xf20,
    0x1040, 0x1090, 0x17e0, 0x1810, 0x1946, 0x19d0, 0x1a80, 0x1a90, 0x1b50, 0x1bb0, 0x1c40, 0x1c50, 0xa620, 0xa8d0,
    0xa900, 0xa9d0, 0xa9f0, 0xaa50, 0xabf0, 0xff10, 0x104a0, 0x10d30, 0x11066, 0x110f0, 0x11136, 0x111d0, 0x112f0,
    0x11450, 0x114d0, 0x11650, 0x116c0, 0x11730, 0x118e0, 0x11950, 0x11c50, 0x11d50, 0x11da0, 0x11f50, 0x16a60,
    0x16ac0, 0x16b50, 0x1d7ce, 0x1d7d8, 0x1d7e2, 0x1d7ec, 0x1d7f6, 0x1e140, 0x1e2f0, 0x1e4f0, 0x1e950, 0x1fbf0,
];

/// Python's `float()` reads any Unicode decimal digit (`٣` is 3): the ASCII digit for one, else the character.
fn ascii_digit(c: char) -> char {
    let n = c as u32;
    match DIGIT_ZEROS.iter().find(|&&zero| (zero..zero + 10).contains(&n)) {
        Some(zero) => char::from(b'0' + (n - zero) as u8),
        None => c,
    }
}

/// How tabulate types a cell docling-core aligns a column by (`_type`): nothing, `True`/`False`, a number, or text.
#[derive(Clone, Copy, PartialEq)]
enum Kind {
    Empty,
    Bool,
    Number,
    Text,
}
fn kind(s: &str) -> Kind {
    if s.is_empty() {
        Kind::Empty
    } else if s == "True" || s == "False" {
        Kind::Bool
    } else if thousands(s) || float(s) {
        Kind::Number
    } else {
        Kind::Text
    }
}
/// tabulate's `_isnumber_with_thousands_separator`, on the cell as it is: `1,500`, `-1,000.25`, `.5`.
fn thousands(s: &str) -> bool {
    let (int, frac) = s.split_once('.').map_or((s, None), |(i, f)| (i, Some(f)));
    if frac.is_some_and(|f| !f.bytes().all(|b| b.is_ascii_digit())) {
        return false;
    }
    if int.is_empty() {
        return frac.is_some_and(|f| !f.is_empty());
    }
    let mut groups = int.strip_prefix(['+', '-']).unwrap_or(int).split(',');
    let first = groups.next().unwrap_or_default();
    (1..=3).contains(&first.len())
        && first.bytes().all(|b| b.is_ascii_digit())
        && groups.all(|g| g.len() == 3 && g.bytes().all(|b| b.is_ascii_digit()))
}
/// tabulate's `_isint`/`_isnumber`: Python's `float()` reads it (any Unicode decimal digit, `_` between digits,
/// spaces around), and it is no overflow to infinity unless spelled `inf`, `-inf` or `nan`.
fn float(raw: &str) -> bool {
    let s: String = raw.trim().chars().map(ascii_digit).collect();
    let bytes = s.as_bytes();
    for (i, &b) in bytes.iter().enumerate() {
        if b == b'_' && (i == 0 || !bytes[i - 1].is_ascii_digit() || !bytes.get(i + 1).is_some_and(u8::is_ascii_digit)) {
            return false;
        }
    }
    let special = ["inf", "-inf", "nan"].contains(&raw.to_lowercase().as_str());
    s.replace('_', "").parse::<f64>().is_ok_and(|v| v.is_finite() || special)
}
fn table(rows: &[Vec<String>]) -> String {
    let n = rows.iter().map(Vec::len).max().unwrap_or(0);
    if n == 0 {
        return String::new();
    }
    let mut widths = vec![0; n];
    let mut kinds = vec![vec![]; n];
    let mut grid = Vec::new();
    for (i, row) in rows.iter().enumerate() {
        let mut r = vec![String::new(); n];
        for (j, v) in row.iter().enumerate() {
            let raw = v.replace(['\r', '\n'], " ").replace('|', "&#124;");
            // docling-core types a column by its body cells as they are (a cell of spaces is text); tabulate then
            // strips body cells but pads the header row as it is (`_align_header`), spaces and all.
            if i > 0 {
                kinds[j].push(kind(&raw))
            }
            r[j] = if i == 0 { raw } else { raw.trim().to_owned() };
            widths[j] = widths[j].max(r[j].chars().count() + if i == 0 { 2 } else { 0 });
        }
        grid.push(r)
    }
    // Right-aligned when the column's type is a number (`True` counts as an int there, though all `bool` is not).
    let right: Vec<bool> = kinds.iter().map(|k| !k.contains(&Kind::Text) && k.contains(&Kind::Number)).collect();
    let mut lines = vec![];
    for (i, r) in grid.iter().enumerate() {
        let mut line = String::from("|");
        for (j, v) in r.iter().enumerate() {
            let w = widths[j];
            // Padded by hand: a width in `format!` panics above 65,535, and one long cell is wider.
            let pad = " ".repeat(w - v.chars().count());
            let (before, after) = if right[j] { (pad.as_str(), "") } else { ("", pad.as_str()) };
            for part in [" ", before, v.as_str(), after, " |"] {
                line.push_str(part)
            }
        }
        lines.push(line);
        if i == 0 {
            lines.push(format!("|{}|", widths.iter().map(|w| "-".repeat(*w + 2)).collect::<Vec<_>>().join("|")))
        }
    }
    lines.join("\n")
}

/// docling-core's Markdown table: the grid of `data` (TableData), each cell's text from `cell_text`.
fn grid<'a>(data: &'a V, mut cell_text: impl FnMut(&'a V) -> String) -> String {
    let (h, w) = (index(&data["num_rows"]), index(&data["num_cols"]));
    // `check::document` refused the document if its grids hold more than `MAX_TABLE_CELLS`.
    if w == 0 || h == 0 {
        return String::new();
    }
    let mut rows = vec![vec![String::new(); w]; h];
    let mut headers = vec![false; h];
    let mut body = vec![false; h];
    let mut flagged_below = false;
    let first = array(&data["table_cells"]).iter().map(|c| index(&c["start_col_offset_idx"])).min().unwrap_or(0);
    for c in array(&data["table_cells"]) {
        let text = cell_text(c);
        let i = index(&c["start_row_offset_idx"]);
        let j = index(&c["start_col_offset_idx"]);
        let end = index(&c["end_col_offset_idx"]).min(w);
        if j >= end || i >= h {
            continue;
        }
        if c["column_header"] == true {
            headers[i] = true;
            flagged_below |= i > 0 && j == first
        } else if j != first && !string(&c["text"]).trim().is_empty() {
            body[i] = true
        }
        for row in rows.iter_mut().take(index(&c["end_row_offset_idx"])).skip(i) {
            row[j..end].fill(text.clone());
        }
    }
    let mut count = (0..h).take_while(|&i| headers[i] && (!(flagged_below || i > 0) || !body[i])).count();
    if count == 0 && !headers[1..].contains(&true) {
        count = 1
    }
    if count != 1 {
        let head = (0..w)
            .map(|j| {
                let mut parts = rows[..count].iter().map(|r| r[j].as_str()).filter(|s| !s.is_empty()).collect::<Vec<_>>();
                parts.dedup();
                parts.join(" - ")
            })
            .collect();
        rows.splice(..count, [head]);
    }
    table(&rows)
}

/// Python's `repr(float)`: the shortest digits that read back, fixed between 1e-4 and 1e16, else `1e-05` style.
fn py_float(f: f64) -> String {
    let sci = format!("{f:e}");
    let (mantissa, exp) = sci.split_once('e').unwrap_or((&sci, "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let (sign, mantissa) = mantissa.strip_prefix('-').map_or(("", mantissa), |m| ("-", m));
    let digits: String = mantissa.chars().filter(char::is_ascii_digit).collect();
    if !(-4..16).contains(&exp) {
        let (first, rest) = mantissa.split_at(1);
        let rest = rest.strip_prefix('.').map_or(String::new(), |r| format!(".{r}"));
        let sign_e = if exp < 0 { "-" } else { "+" };
        return format!("{sign}{first}{rest}e{sign_e}{:02}", exp.abs());
    }
    let point = exp + 1; // digits before the decimal point
    if point <= 0 {
        format!("{sign}0.{}{digits}", "0".repeat((-point) as usize))
    } else if point as usize >= digits.len() {
        format!("{sign}{digits}{}.0", "0".repeat(point as usize - digits.len()))
    } else {
        format!("{sign}{}.{}", &digits[..point as usize], &digits[point as usize..])
    }
}

/// Python's `repr` of a JSON value, for the forms docmill and Docling write; None for one the Rust exporter does not
/// reproduce (a string with characters Python may escape, or an object of more than one key, whose order the
/// parsed JSON no longer holds).
fn py_repr(v: &V) -> Option<String> {
    Some(match v {
        V::Null => "None".into(),
        V::Bool(b) => if *b { "True" } else { "False" }.into(),
        V::Number(n) => match (n.as_i64(), n.as_u64()) {
            (Some(i), _) => i.to_string(),
            (_, Some(u)) => u.to_string(),
            _ => py_float(n.as_f64()?),
        },
        V::String(s) => {
            if s.chars().any(|c| !(' '..='~').contains(&c) && !"\n\r\t".contains(c)) {
                return None;
            }
            let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
            let mut out = String::from(quote);
            for c in s.chars() {
                match c {
                    '\\' => out += "\\\\",
                    '\n' => out += "\\n",
                    '\r' => out += "\\r",
                    '\t' => out += "\\t",
                    _ if c == quote => {
                        out.push('\\');
                        out.push(c)
                    }
                    _ => out.push(c),
                }
            }
            out.push(quote);
            out
        }
        V::Array(items) => format!("[{}]", items.iter().map(py_repr).collect::<Option<Vec<_>>>()?.join(", ")),
        V::Object(map) if map.len() <= 1 => {
            let pairs: Option<Vec<String>> =
                map.iter().map(|(k, v)| Some(format!("{}: {}", py_repr(&V::from(k.as_str()))?, py_repr(v)?))).collect();
            format!("{{{}}}", pairs?.join(", "))
        }
        V::Object(_) => return None,
    })
}

/// The meta fields docling-core models, in its field order (`BaseMeta`, then `FloatingMeta`, then `PictureMeta`);
/// a custom field (`namespace__name`) follows them.
const META_FIELDS: [&str; 10] =
    ["summary", "language", "entities", "keywords", "topics", "description", "classification", "molecule", "tabular_chart", "code"];

/// docling-core `MarkdownMetaSerializer.serialize` without `mark_meta`: each field's text, blank lines between.
fn meta_text(me: &str, meta: &V) -> Result<String, String> {
    let cannot = |k: &str| {
        format!("Item {me} has meta field {k}, which docrag cannot write yet. Report this document \
                 and this message to the docrag maintainers.")
    };
    let Some(map) = meta.as_object() else { return Ok(String::new()) };
    let custom = map.keys().map(String::as_str).filter(|k| !META_FIELDS.contains(k));
    let mut parts = Vec::new();
    let mut custom_parts = 0;
    for k in META_FIELDS.iter().copied().chain(custom) {
        let v = &map.get(k).unwrap_or(&V::Null);
        if v.is_null() {
            continue;
        }
        let text = match k {
            "summary" | "description" => string(&v["text"]).to_owned(),
            "keywords" | "topics" => array(&v["values"]).iter().map(string).collect::<Vec<_>>().join(", "),
            "molecule" => string(&v["smi"]).to_owned(),
            "classification" => {
                // `get_main_prediction`: the first of the highest confidence, else the first.
                let predictions = array(&v["predictions"]);
                let mut best: Option<(usize, f64)> = None;
                for (i, p) in predictions.iter().enumerate() {
                    if let Some(c) = p["confidence"].as_f64() {
                        if best.is_none_or(|(_, b)| c > b) {
                            best = Some((i, c));
                        }
                    }
                }
                let name = string(&predictions.get(best.map_or(0, |b| b.0)).unwrap_or(&V::Null)["class_name"]);
                // `_humanize_text`: underscores to spaces, then `str.capitalize`.
                let words = name.replace("__", "_").replace('_', " ");
                let mut chars = words.chars();
                chars.next().map_or(String::new(), |c| c.to_uppercase().chain(chars.flat_map(char::to_lowercase)).collect())
            }
            "tabular_chart" => {
                // A temporary document's table of `chart_data`, as `TableItem.export_to_markdown(doc)` writes it.
                // `TableData` refuses an oversized grid as the document's own tables do.
                let data = &v["chart_data"];
                let size = |k: &str| data[k].as_i64().unwrap_or(0) as i128;
                let (rows, cols) = (size("num_rows"), size("num_cols"));
                let (h, w) = (rows.max(0), cols.max(0));
                let limit = super::check::MAX_TABLE;
                if h > limit || w > limit || h * w > limit {
                    return Err(format!("Table of {rows}x{cols} cells exceeds the limit of {limit} cells"));
                }
                grid(data, |c| string(&c["text"]).into()).trim_matches(super::py_space).to_owned()
            }
            "language" | "entities" | "code" => return Err(cannot(k)),
            // `str(value or "")`: a string as it is, any other value as Python writes it, nothing for an empty one.
            _ => {
                let text = match v {
                    V::String(s) => s.clone(),
                    V::Bool(false) => String::new(),
                    V::Number(n) if n.as_f64() == Some(0.0) => String::new(),
                    V::Array(a) if a.is_empty() => String::new(),
                    V::Object(o) if o.is_empty() => String::new(),
                    _ => py_repr(v).ok_or_else(|| cannot(k))?,
                };
                custom_parts += usize::from(!text.is_empty());
                text
            }
        };
        if !text.is_empty() {
            parts.push(text);
        }
    }
    // Python writes custom fields in the order the JSON gives them, which the parsed document no longer holds.
    if custom_parts > 1 {
        return Err(format!("Item {me} has more than one custom meta field, which docrag cannot write in order \
                            yet. Report this document and this message to the docrag maintainers."));
    }
    Ok(parts.join("\n\n"))
}

// A nonempty fragment owns its leading separator. Emit it only when a
// descendant actually writes text. Inline groups and table cells are
// rendered off to the side, then recorded once at their final position.
#[derive(Default)]
struct Render {
    text: String,
    /// Record a cut (page, offset) wherever the page changes. Only the top-level render does.
    pages: bool,
    cuts: Vec<(usize, usize)>,
    last_page: usize,
}

impl Render {
    fn emit(&mut self, sep: &str, value: &str, page: usize) {
        if self.pages && page > 0 && self.last_page != page {
            self.cuts.push((page, self.text.len()));
        }
        if page > 0 {
            self.last_page = page;
        }
        self.text.push_str(sep);
        self.text.push_str(value);
    }
}

#[derive(Default, Clone, Copy)]
struct Scope {
    depth: usize,
    level: usize,
    inline: bool,
    page: usize,
    /// Inside a track that has a location: its items, which have none of their own, are on the track's page.
    in_track: bool,
}
/// How an item is reached: through the tree, or as one of a floating item's captions or footnotes.
#[derive(Clone, Copy, PartialEq)]
enum Role {
    Tree,
    Attached,
}
struct Writer<'a> {
    doc: &'a V,
    placeholder: &'a str,
    office: bool,
    part_number: usize,
    seen: HashSet<&'a str>,
    /// Captions and footnotes of any item reachable from the body (docling-core `_captions_of_some_item`).
    attached: HashSet<&'a str>,
    /// The last list item written had blocks after its text: docling-core leaves a blank line before the next item.
    gap: bool,
    /// Rendering a rich table cell: a table met inside is flattened (docling-core `_nested_in_table`).
    in_cell: usize,
    /// Writing page segments: a code item on no page is left out, so docling-core never resolves its footnotes
    /// (it does resolve those of a table or picture on no page).
    paged: bool,
    /// Writing the items of a list (at any depth): docling-core places their meta in ways not copied here.
    lists: usize,
    /// Why the document cannot be written as docling-core writes it; the first reason wins.
    error: Option<String>,
}
impl<'a> Writer<'a> {
    fn fail(&mut self, reason: String) {
        self.error.get_or_insert(reason);
    }
    /// docling-core's `MarkdownMetaSerializer` after an item's own part: its meta fields, each on its own
    /// paragraph. A caption or footnote written with its item, or an item left out of the page, shows none.
    /// Meta where docling-core places it differently (on a list item, a group or an indented item in a list, in an
    /// inline group, or a group's meta, which docling-core repeats on each page it spans) is refused rather than
    /// misplaced. A block of a list at its first level, or of a list item (indented with it), is written as outside.
    fn meta(&mut self, n: &V, place: (Role, bool, bool, usize), sep: &str, page: usize, out: &mut Render) {
        let (role, excluded, inline, level) = place;
        if role == Role::Attached || excluded || !n["meta"].is_object() {
            return;
        }
        let me = string(&n["self_ref"]);
        let text = match meta_text(me, &n["meta"]) {
            Ok(text) => text,
            Err(e) => return self.fail(e),
        };
        if text.is_empty() {
            return;
        }
        let group = me.starts_with("#/groups/") || me == "#/body";
        let in_list = self.lists > 0 && (group || level > 0 || n["label"] == "list_item");
        if in_list || inline || group && self.paged
            || matches!(string(&n["label"]), "list" | "ordered_list" | "inline")
        {
            return self.fail(format!("Item {me} has meta where docling-core writes it in a way docrag does not \
                                      copy yet. Report this document and this message to the docrag maintainers."));
        }
        out.emit(sep, &text, page);
    }
    /// docling-core's page filter (`get_excluded_refs` with `pages`): a document item with no location of its own,
    /// outside a located track, is on no page and left out; its captions and children are judged on their own.
    fn excluded(&self, n: &V, in_track: bool) -> bool {
        let me = string(&n["self_ref"]);
        self.paged
            && !in_track
            && array(&n["prov"]).is_empty()
            && !(me.starts_with("#/groups/") || me == "#/body" || me == "#/furniture")
    }
    /// docling-core `_collect_subtree_text`: every text in the subtree joined with spaces (an inline group's runs
    /// as they are); a table gives its grid cells' text, a cell repeated in each slot it spans, rich cells once.
    fn flat(&mut self, n: &'a V, depth: usize) -> String {
        if depth > super::check::MAX_DEPTH {
            self.fail(super::check::too_deep());
            return String::new();
        }
        if hidden(n) {
            return String::new();
        }
        let mut parts: Vec<String> = Vec::new();
        if n["label"] == "table" {
            if self.excluded(n, false) {
                return String::new();
            }
            let data = &n["data"];
            let (h, w) = (index(&data["num_rows"]), index(&data["num_cols"]));
            // `check::document` refused the document if its grids hold more than `MAX_TABLE_CELLS`.
            let mut grid: Vec<Option<&V>> = vec![None; h * w];
            for c in array(&data["table_cells"]) {
                for i in index(&c["start_row_offset_idx"])..index(&c["end_row_offset_idx"]).min(h) {
                    for j in index(&c["start_col_offset_idx"])..index(&c["end_col_offset_idx"]).min(w) {
                        grid[i * w + j] = Some(c)
                    }
                }
            }
            let mut rich = HashSet::new();
            for c in grid.into_iter().flatten() {
                let text = match self.resolve(&c["ref"]) {
                    Some(group) => {
                        if !rich.insert((index(&c["start_row_offset_idx"]), index(&c["start_col_offset_idx"]))) {
                            continue;
                        }
                        self.flat(group, depth + 1)
                    }
                    None => string(&c["text"]).to_owned(),
                };
                if !text.is_empty() {
                    parts.push(text)
                }
            }
            return parts.join(" ");
        }
        let text = string(&n["text"]);
        if string(&n["self_ref"]).starts_with("#/texts/") && !text.is_empty() && !self.excluded(n, false) {
            parts.push(text.to_owned())
        }
        for r in array(&n["children"]) {
            if let Some(child) = self.resolve(r) {
                let t = self.flat(child, depth + 1);
                if !t.is_empty() {
                    parts.push(t)
                }
            }
        }
        parts.join(if n["label"] == "inline" { "" } else { " " })
    }
    fn mark_seen(&mut self, n: &'a V, depth: usize) {
        self.seen.insert(string(&n["self_ref"]));
        for r in array(&n["children"]) {
            if let Some(child) = self.resolve(r) {
                if depth >= super::check::MAX_DEPTH {
                    return self.fail(super::check::too_deep());
                }
                self.mark_seen(child, depth + 1)
            }
        }
    }
    fn resolve(&self, r: &V) -> Option<&'a V> {
        self.doc.pointer(string(&r["$ref"]).strip_prefix('#')?)
    }
    /// docling-core's list serializer writes every descendant of a list that is not inside one of its items or a
    /// group as one of the list's own parts: a child of the list, or of a text item (a heading) in the list.
    fn in_list(&self, n: &V, owner: Option<&'a V>) -> bool {
        let mut parent = owner.or_else(|| self.resolve(&n["parent"]));
        for _ in 0..super::check::MAX_DEPTH {
            match parent {
                Some(p) if p["label"] == "list" => return true,
                Some(p) if string(&p["self_ref"]).starts_with("#/texts/") && p["label"] != "list_item" => {
                    parent = self.resolve(&p["parent"])
                }
                _ => return false,
            }
        }
        false
    }
    fn grid(&mut self, data: &'a V, depth: usize) -> String {
        grid(data, |c| match self.resolve(&c["ref"]) {
            Some(group) => {
                self.in_cell += 1;
                let text = self.detached(group, depth + 1, false, 0);
                self.in_cell -= 1;
                text
            }
            None => string(&c["text"]).into(),
        })
    }
    fn detached(&mut self, n: &'a V, depth: usize, inline: bool, level: usize) -> String {
        let mut render = Render::default();
        self.node(n, Scope { depth, level, inline, page: 0, in_track: false }, "", Role::Tree, &mut render);
        render.text
    }
    /// docling-core numbers an item without a marker by its position when the list's first item is enumerated.
    fn numbered(&self, n: &V, list: Option<&V>) -> Option<String> {
        let list = list.filter(|p| matches!(string(&p["label"]), "list" | "ordered_list"))?;
        let children = array(&list["children"]);
        let first = children.first().and_then(|r| self.resolve(r))?;
        if first["label"] != "list_item" || first["enumerated"] != true {
            return None;
        }
        let pos = children.iter().position(|r| r["$ref"] == n["self_ref"]).map_or(0, |i| i + 1);
        Some(format!("{pos}."))
    }
    /// An attached caption or footnote is written only with its item, and without its own formatting or hyperlink.
    fn node(&mut self, n: &'a V, scope: Scope, before: &str, role: Role, out: &mut Render) {
        let Scope { depth, level, inline, .. } = scope;
        let me = string(&n["self_ref"]);
        if depth > super::check::MAX_DEPTH {
            return self.fail(super::check::too_deep());
        }
        if hidden(n)
            || role == Role::Tree && me.starts_with("#/texts/") && self.attached.contains(me)
            || !self.seen.insert(me)
        {
            return;
        }
        let caption = role == Role::Attached;
        let label = string(&n["label"]);
        let mut page = index(&n["prov"][0]["page_no"]);
        if page == 0 {
            page = scope.page;
            // Office rich text can be in groups with no provenance at all.
            // Each top-level slide or sheet still owns a logical page.
            if depth == 1 && matches!(label, "chapter" | "sheet") && self.office {
                self.part_number += 1;
                page = self.part_number;
            }
        }
        let in_track = scope.in_track || me.starts_with("#/tracks/") && !array(&n["prov"]).is_empty();
        let excluded = self.excluded(n, scope.in_track);
        let owner = if matches!(label, "table" | "picture" | "caption" | "list_item") {
            let parent = self.resolve(&n["parent"]);
            if label == "caption" && parent.is_some_and(|p| matches!(string(&p["label"]), "table" | "picture")) {
                parent.and_then(|p| self.resolve(&p["parent"]))
            } else {
                parent
            }
        } else {
            None
        };
        let start = out.text.len();
        let sep = |out: &Render| {
            if out.text.len() == start {
                before
            } else {
                match label {
                    "inline" => "",
                    "list" | "list_item" => "\n",
                    _ => "\n\n",
                }
            }
        };
        if self.in_cell > 0 && label == "table" {
            let text = self.flat(n, depth);
            self.mark_seen(n, depth);
            if !text.is_empty() {
                out.emit(before, &text, page);
            }
            return;
        }
        let inner = Scope { depth: depth + 1, level, inline: true, page, in_track };
        if label != "code" {
            for cap in array(&n["captions"]) {
                if let Some(v) = self.resolve(cap) {
                    self.node(v, inner, sep(out), Role::Attached, out)
                }
            }
        }
        let mut children = array(&n["children"]);
        let mut text = string(&n["text"]);
        let heading = matches!(label, "section_header" | "title");
        let mut value = if excluded {
            if matches!(label, "table" | "document_index" | "picture") {
                children = &[];
            }
            String::new()
        } else {
            match label {
                "table" | "document_index" => {
                    children = &[];
                    self.grid(&n["data"], depth)
                }
                "picture" => {
                    children = &[];
                    self.placeholder.to_owned()
                }
                "code" => {
                    let block = code(text, string(&n["code_language"]), inline || n["hyperlink"].is_string());
                    if caption { block } else { decorate(block, n) }
                }
                "formula" if text.is_empty() && !string(&n["orig"]).is_empty() => "<!-- formula-not-decoded -->".to_owned(),
                "formula" if !text.is_empty() => {
                    if inline {
                        format!("${text}$")
                    } else {
                        format!("$${text}$$")
                    }
                }
                _ if text.is_empty()
                    && (heading || label == "list_item")
                    && children.first().and_then(|r| self.resolve(r)).is_some_and(|v| v["label"] == "inline") =>
                {
                    let group = self.resolve(&children[0]).unwrap();
                    children = &children[1..];
                    self.detached(group, depth + 1, true, level)
                }
                _ => {
                    let collapsed;
                    if heading {
                        collapsed = text.replace('\n', " ");
                        text = &collapsed
                    }
                    // A checkbox is a task-list item, its box followed by a space unless the text brings its own.
                    let boxed;
                    if let Some(mark) = match label {
                        "checkbox_selected" => Some("x"),
                        "checkbox_unselected" => Some(" "),
                        _ => None,
                    } {
                        let space = if text.starts_with(char::is_whitespace) { "" } else { " " };
                        boxed = format!("- [{mark}]{space}{text}");
                        text = &boxed
                    }
                    if caption {
                        escape(text) // docling-core's `post_process` alone: no hard line breaks, no decoration
                    } else {
                        let s = escape(text).split("\n\n").map(|s| s.replace('\n', "  \n")).collect::<Vec<_>>().join("\n\n");
                        decorate(s, n)
                    }
                }
        }
        };
        if heading && !excluded {
            value = value.replace("  \n", " ");
            // `_format_heading`: no `#` in a table cell, where Markdown has no headings.
            if self.in_cell == 0 {
                let k = if label == "title" { 1 } else { index(&n["level"]).min(5) + 1 };
                value = format!("{} {value}", "#".repeat(k))
            }
        }
        let consumed = children.len() < array(&n["children"]).len();
        if label == "list_item" && !excluded {
            let marker = string(&n["marker"]);
            let m = if matches!(marker, "-" | "+" | "*")
                || marker.strip_suffix('.').is_some_and(|s| !s.is_empty() && s.chars().all(|c| ascii_digit(c).is_ascii_digit()))
            {
                marker.to_owned()
            } else if marker.chars().any(char::is_alphanumeric) {
                format!("- {marker}")
            } else if let Some(number) = marker.is_empty().then(|| self.numbered(n, owner)).flatten() {
                number
            } else {
                "-".into()
            };
            let pad = "    ".repeat(level);
            // docling-core `_serialize_list_continuations`: unless every child is a list, all children are blocks
            // written after the text at the content column (the first marker's width plus one).
            let blocks = children.iter().filter_map(|r| self.resolve(r)).any(|c| {
                !matches!(string(&c["label"]), "list" | "ordered_list") && !self.seen.contains(string(&c["self_ref"]))
            });
            if blocks {
                let column = " ".repeat(m.split(' ').next().unwrap_or("").len() + 1);
                let kids: Vec<&V> = children.iter().filter_map(|r| self.resolve(r)).collect();
                let parts: Vec<String> = kids
                    .into_iter()
                    .map(|c| self.detached(c, depth + 1, false, 0))
                    .filter(|t| !t.is_empty())
                    .map(|t| indent(&t, &column))
                    .collect();
                self.gap = false;
                let first_sep = if string(&n["text"]).is_empty() && !consumed { "\n" } else { "\n\n" };
                let item = format!("{m} {value}{first_sep}{}", parts.join("\n\n"));
                out.emit(sep(out), &indent(&item, &pad), page);
                self.gap = true;
                self.meta(n, (role, excluded, inline, level), "", page, out);
                return;
            }
            // docling-core hangs a sub-list on an empty item only when nothing of the outer list came before it
            // (`_sublist_child_of_part` before any `item_seen`); after a table or an item it is indented as is.
            // `_fold_orphan_sublist` puts that item's marker on the sub-list's first line, and so on outwards while
            // each list is in turn the first thing of its parent list.
            let mut folds = Vec::new();
            let mut inner = owner.filter(|p| p["children"][0]["$ref"] == n["self_ref"]);
            while let Some(p) = inner.filter(|_| folds.len() < level) {
                let Some(g) = self.resolve(&p["parent"]).filter(|g| g["label"] == "list") else { break };
                let kids = array(&g["children"]);
                let pos = kids.iter().position(|r| r["$ref"] == p["self_ref"]).unwrap_or(0);
                if !kids[..pos].iter().filter_map(|r| self.resolve(r)).all(hidden) {
                    break;
                }
                // `_orphan_sublist_marker`: numbered by position when the list's first child is a numbered item.
                let numbered = kids.first().and_then(|r| self.resolve(r)).is_some_and(|f| {
                    f["label"] == "list_item" && f["enumerated"] == true
                });
                let marker = if numbered { format!("{}.", pos + 1) } else { "-".to_owned() };
                let gap = " ".repeat(4usize.saturating_sub(marker.chars().count()).clamp(1, 4));
                folds.push(format!("{marker}{gap}"));
                inner = Some(g);
            }
            folds.reverse();
            let first = if folds.is_empty() {
                pad.clone()
            } else {
                format!("{}{}", "    ".repeat(level - folds.len()), folds.concat())
            };
            value = format!("{first}{m} {}", value.replace('\n', &format!("\n{pad}")))
        } else if !value.is_empty() && !value.starts_with(' ') && self.in_list(n, owner) {
            // docling-core's list serializer indents every other child of a list (a code block, a table, a
            // paragraph) to the list's level, as `textwrap.indent` does.
            value = indent(&value, &" ".repeat(level * 4))
        }
        if !value.is_empty() {
            out.emit(sep(out), &value, page);
        }
        // docling-core `serialize_footnotes` resolves a floating item's footnotes when it writes the item, and
        // writes those that are text items.
        let floating = label == "code" || me.starts_with("#/tables/") || me.starts_with("#/pictures/");
        let mut attached = Vec::new();
        for r in array(&n["footnotes"]) {
            match super::check::resolve(self.doc, string(&r["$ref"])) {
                Ok(super::check::Obj::Item(v, "texts")) => attached.push(v),
                Err(e) if floating && !(self.paged && page == 0 && label == "code") => return self.fail(e),
                _ => {}
            }
        }
        let trailing = if label == "code" { array(&n["captions"]) } else { &[] };
        attached.extend(trailing.iter().filter_map(|r| self.resolve(r)));
        let kids: Vec<&'a V> = children.iter().filter_map(|r| self.resolve(r)).collect();
        let list = matches!(label, "list" | "ordered_list");
        // Meta follows an item's own text, a floating item's footnotes and captions too, and a group's children.
        let place = (role, excluded, inline, level);
        let group = me.starts_with("#/groups/") || me == "#/body";
        if !group && !floating {
            self.meta(n, place, sep(out), page, out);
        }
        let own = attached.len();
        let steps: Vec<(&'a V, Role)> =
            attached.into_iter().map(|c| (c, Role::Attached)).chain(kids.into_iter().map(|c| (c, Role::Tree))).collect();
        let steps_len = steps.len();
        self.lists += usize::from(list);
        // A text item in a list (a heading) hands its children to the list as parts of their own.
        let listed = !group && label != "list_item" && me.starts_with("#/texts/") && self.in_list(n, owner);
        for (i, (child, role)) in steps.into_iter().enumerate() {
            if floating && i == own {
                self.meta(n, place, sep(out), page, out);
            }
            let nested = usize::from(matches!(label, "list" | "list_item") && child["label"] == "list");
            let gap = std::mem::take(&mut self.gap) && list && out.text.len() != start;
            let joined = role == Role::Tree && (list || listed) && out.text.len() != start;
            let before = if joined && child["label"] == "inline" {
                // The list serializer appends an inline group to the part before it, after a space when the group
                // belongs to a text item with text.
                if listed && !string(&n["text"]).is_empty() { " " } else { "" }
            } else if joined && listed {
                "\n"
            } else if gap {
                "\n\n"
            } else {
                sep(out)
            };
            self.node(child, Scope { inline: label == "inline", level: level + nested, ..inner }, before, role, out)
        }
        if floating && steps_len == own {
            self.meta(n, place, sep(out), page, out);
        }
        if list {
            self.lists -= 1;
            self.gap = false
        }
        if group {
            self.meta(n, place, sep(out), page, out);
        }
    }
}

/// The document as docling-core's whole-document export writes it, with `placeholder` for each picture.
pub fn markdown(doc: &V, placeholder: &str) -> Result<String, String> {
    Ok(render(doc, placeholder, false)?.text)
}

/// Each page's Markdown as docling-core's `export_to_markdown(page_no=p)` writes it, keyed by page number.
/// An item with no location of its own is on no page and left out, as docling-core leaves it out.
pub fn pages(doc: &V, placeholder: &str) -> Result<BTreeMap<usize, String>, String> {
    let out = render(doc, placeholder, true)?;
    let mut pages: BTreeMap<usize, Vec<&str>> = BTreeMap::new();
    for (i, &(page, start)) in out.cuts.iter().enumerate() {
        let end = out.cuts.get(i + 1).map_or(out.text.len(), |c| c.1);
        pages.entry(page).or_default().push(out.text[start..end].trim_matches('\n'));
    }
    Ok(pages.into_iter().map(|(p, parts)| (p, parts.join("\n\n"))).collect())
}

/// The whole document, or why it cannot be written as docling-core writes it: never part of it.
fn render(doc: &V, placeholder: &str, by_page: bool) -> Result<Render, String> {
    let mut out = Render { pages: by_page, ..Default::default() };
    let mime = string(&doc["origin"]["mimetype"]);
    let mut attached = HashSet::new();
    collect_attached(doc, &doc["body"], 0, &mut attached)?;
    let mut writer = Writer {
        doc,
        placeholder,
        seen: HashSet::new(),
        attached,
        gap: false,
        in_cell: 0,
        office: mime.contains("presentationml") || mime.contains("spreadsheetml"),
        part_number: 0,
        paged: by_page,
        lists: 0,
        error: None,
    };
    writer.node(&doc["body"], Scope::default(), "", Role::Tree, &mut out);
    match writer.error {
        Some(reason) => Err(reason),
        None => Ok(out),
    }
}

/// The captions and footnotes of every item reachable from the body, pictures' children included, all layers.
fn collect_attached<'a>(doc: &'a V, n: &'a V, depth: usize, out: &mut HashSet<&'a str>) -> Result<(), String> {
    if depth > super::check::MAX_DEPTH {
        return Err(super::check::too_deep());
    }
    for key in ["captions", "footnotes"] {
        out.extend(array(&n[key]).iter().filter_map(|r| r["$ref"].as_str()));
    }
    for r in array(&n["children"]) {
        if let Some(child) = string(&r["$ref"]).strip_prefix('#').and_then(|p| doc.pointer(p)) {
            collect_attached(doc, child, depth + 1, out)?
        }
    }
    Ok(())
}
