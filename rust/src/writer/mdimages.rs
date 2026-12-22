//! Markdown that links images (0.4's ingest.py `_image_links`, `_prose_image_links`, `_multiline_alts` and
//! `_linked_images`): which links are prose, CommonMark's way, which images are copied into the stage as
//! `fig_NNN.png` (re-encoded as Pillow saves them, `pillow.rs`), how the Markdown is rewritten, the warnings, and the
//! image digest the manifest records. A line-by-line port: the same scan finds the same links, so the stored
//! Markdown, figures and warnings are byte-identical to docrag 0.4's Python writer's.

use super::{convert::guarded, fs as wfs, plan, Error, Result};
use crate::store;
use regex::Regex;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

/// Python's `\s` in a `str` pattern (Unicode whitespace plus the separators U+001C..U+001F, which Rust's `\s` lacks).
macro_rules! ws {
    () => {
        r"\t\n\x0B\x0C\r\x1C-\x1F \x{85}\x{A0}\x{1680}\x{2000}-\x{200A}\x{2028}\x{2029}\x{202F}\x{205F}\x{3000}"
    };
}
/// The same without the line feed (`[^\S\n]`).
macro_rules! ws_inline {
    () => {
        r"\t\x0B\x0C\r\x1C-\x1F \x{85}\x{A0}\x{1680}\x{2000}-\x{200A}\x{2028}\x{2029}\x{202F}\x{205F}\x{3000}"
    };
}

/// 0.4's `_IMAGE`, in the `regex` crate's syntax: its possessive whitespace runs become plain ones (they match
/// the same text here), and a space run inside a destination, which Python requires to be followed by a character
/// that is neither space nor `)`, is written together with that character.
const IMAGE: &str = concat!(
    r#"!\[((?:\\.|[^\[\]\\\n]|\[(?:\\.|[^\[\]\\\n])*\])*)\]\(["#, ws!(), r#"]*(?:<([^<>\n]+)>|((?:\\.|[^()"#, ws!(), r#"\\]|["#,
    ws_inline!(), r#"]+(?:\\.|[^()"#, ws!(), r#"\\]|"#,
    r#"\((?:\\.|[^()\n\\]|\((?:\\.|[^()\n\\])*\))*\))|\((?:\\.|[^()\n\\]|\((?:\\.|[^()\n\\])*\))*\))+?))"#,
    r#"(?:["#, ws!(), r#"]+("(?:\\.|[^"\n\\])*"|'(?:\\.|[^'\n\\])*'|\((?:\\.|[^()\n\\])*\)))?["#, ws!(), r#"]*\)"#
);
/// A reference-style image (`![alt][label]`), which Python reports and leaves as it is.
const REFERENCE: &str = r"!\[(?:\\.|[^\[\]\\\n]|\[(?:\\.|[^\[\]\\\n])*\])*\]\[[^\]\n]*\]";
/// `_LITERAL_SPANS` (multi-line mode) and `_LITERAL_START`.
/// Anchored, as Python's `match` is: a tag that is no literal span (`<xs:element name=…>`) must not send the search
/// on through the rest of the document, once per tag.
const LITERAL_SPANS: &str = concat!(r"(?m)\A(?:<!--.*?(?:-->|$)|<[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^", ws!(), r"<>]*>)");
const LITERAL_START: &str = r"<!--|<[A-Za-z][A-Za-z0-9+.\-]{1,31}:";

struct Rx {
    image: Regex,
    reference: Regex,
    spans: Regex,
    start: Regex,
    quote: Regex,
    heading: Regex,
    list_item: Regex,
    marker: Regex,
    block: Regex,
    rule: Regex,
    setext: Regex,
    aliasing: Regex,
    figure: Regex,
}

fn rx() -> &'static Rx {
    static RX: OnceLock<Rx> = OnceLock::new();
    RX.get_or_init(|| {
        let r = |p: &str| Regex::new(p).unwrap();
        // Python's `$` without MULTILINE: the end, or before a final line feed (`\n?\z`, consumed: only matched as
        // a whole or as a prefix, never for its end).
        Rx {
            image: r(IMAGE),
            reference: r(REFERENCE),
            spans: r(LITERAL_SPANS),
            start: r(LITERAL_START),
            quote: r(r"^(?: {0,3}>[ \t]?)*"),
            heading: r(r"^ {0,3}#{1,6}(?:[ \t]|\n?\z)"),
            list_item: r(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|\n?\z)"),
            marker: r(r"^( *)([-+*]|[0-9]{1,9}[.)])([ \t]*)"),
            block: r(r"^ {0,3}(?:#{1,6}(?:[ \t]|\n?\z)|<!--|(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|\n?\z))"),
            rule: r(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})\z"),
            setext: r(r"^ {0,3}(?:=+|-+)[ \t]*\z"),
            aliasing: r(r"^(?:.*/)?[^/]*_assets/fig_\d{3,}\.png\z"),
            figure: r(r"^(.*)/(fig_\d{3,}\.png)\z"),
        }
    })
}

/// One `_IMAGE` match: its span and groups 1 (alt), 2 (`<destination>`), 3 (plain destination) and 4 (title).
#[derive(Clone)]
pub struct Link {
    pub start: usize,
    pub end: usize,
    groups: [Option<(usize, usize)>; 4],
}

impl Link {
    fn group<'t>(&self, text: &'t str, i: usize) -> Option<&'t str> {
        self.groups[i - 1].map(|(s, e)| &text[s..e])
    }

    /// `match[2] or match[3]`.
    pub fn target<'t>(&self, text: &'t str) -> &'t str {
        self.group(text, 2).filter(|t| !t.is_empty()).or(self.group(text, 3)).unwrap_or("")
    }
}

/// `_IMAGE.finditer(text, start, end)`.
fn image_matches(text: &str, start: usize, end: usize) -> Vec<Link> {
    let hay = &text[..end];
    let mut out = Vec::new();
    let mut locs = rx().image.capture_locations();
    let mut pos = start;
    while pos <= hay.len() {
        let Some(m) = rx().image.captures_read_at(&mut locs, hay, pos) else { break };
        let groups = [1, 2, 3, 4].map(|i| locs.get(i));
        out.push(Link { start: m.start(), end: m.end(), groups });
        pos = m.end();
    }
    out
}

/// `_LITERAL_SPANS.match(text, pos, endpos)`: the literal span that starts exactly at `pos`.
fn span_at(text: &str, pos: usize, end: usize) -> Option<(usize, usize)> {
    rx().spans.find(&text[pos..end]).map(|m| (pos, pos + m.end()))
}

fn search(re: &Regex, text: &str, pos: usize, end: usize) -> Option<usize> {
    if pos > end {
        return None;
    }
    re.find_at(&text[..end], pos).map(|m| m.start())
}

/// `_indent`: leading columns, a tab counting to the next multiple of 4.
fn indent(line: &str) -> usize {
    let mut col = 0;
    for ch in line.bytes() {
        match ch {
            b' ' => col += 1,
            b'\t' => col += 4 - col % 4,
            _ => break,
        }
    }
    col
}

fn strip_crlf(s: &str) -> &str {
    s.trim_end_matches(['\r', '\n'])
}

/// `_content_start`: where a list item's content starts, as (column, index in the line).
fn content_start(item: &str) -> (usize, usize) {
    let line = strip_crlf(item);
    let c = rx().marker.captures(line).expect("a list item");
    let (lead, marker, gap) = (c[1].len(), c[2].len(), &c[3]);
    let start = lead + marker;
    let mut col = start;
    for ch in gap.bytes() {
        col += if ch == b' ' { 1 } else { 4 - col % 4 };
    }
    if line.len() > start + gap.len() && (1..=4).contains(&(col - start)) {
        return (col, start + gap.len());
    }
    (start + 1, start + gap.len().min(1))
}

/// `_FENCE.match(s)`: the fence run (` {0,3}` then three or more backticks with no backtick after them, or three or
/// more tildes).
fn fence(s: &str) -> Option<(u8, usize)> {
    let b = s.as_bytes();
    let lead = b.iter().take(3).take_while(|&&c| c == b' ').count();
    let ch = *b.get(lead)?;
    if ch != b'`' && ch != b'~' {
        return None;
    }
    let run = b[lead..].iter().take_while(|&&c| c == ch).count();
    if run < 3 || ch == b'`' && b[lead + run..].contains(&b'`') {
        return None;
    }
    Some((ch, run))
}

/// The compiled closing pattern: ` {0,3}` then at least `len` of `ch`, then only `[ \t\r\n]*`, matched whole.
fn closes(s: &str, (ch, len): (u8, usize)) -> bool {
    let b = s.as_bytes();
    let lead = b.iter().take(3).take_while(|&&c| c == b' ').count();
    let run = b[lead..].iter().take_while(|&&c| c == ch).count();
    run >= len && b[lead + run..].iter().all(|c| b" \t\r\n".contains(c))
}

/// Python's `str.strip()` is empty.
fn blank_str(s: &str) -> bool {
    s.chars().all(plan::py_space)
}

/// Backticks, prose and code: the inline code spans found by `prose`, in order.
struct Scan<'t> {
    text: &'t str,
    code: Vec<(usize, usize)>,
    links: Vec<Link>,
}

impl Scan<'_> {
    /// `prose(start, end)` inside `_prose_image_links`: the image links of one block, without those in code spans.
    fn prose(&mut self, mut start: usize, end: usize) {
        let text = self.text;
        let raw: Vec<(usize, usize)> = text[start..end]
            .match_indices('`')
            .fold(Vec::new(), |mut runs: Vec<(usize, usize)>, (i, _)| {
                let at = start + i;
                match runs.last_mut() {
                    Some(last) if last.1 == at => last.1 += 1,
                    _ => runs.push((at, at + 1)),
                }
                runs
            });
        let mut by_width: std::collections::HashMap<usize, Vec<usize>> = std::collections::HashMap::new();
        for (i, (s, e)) in raw.iter().enumerate() {
            by_width.entry(e - s).or_default().push(i);
        }
        let mut runs = Vec::new();
        let mut closes_at = std::collections::HashMap::new();
        let (mut pos, mut i, mut scanned) = (start, 0, start);
        while i < raw.len() {
            let (at, run_end) = raw[i];
            if at < pos {
                i += 1;
                continue;
            }
            // A comment or autolink that starts first wins (CommonMark): backticks inside it open no code span.
            if let Some(lit) = search(&rx().start, text, pos.max(scanned), at) {
                pos = match span_at(text, lit, end) {
                    Some((_, e)) if e > lit => e,
                    _ => lit + 1,
                };
                continue;
            }
            scanned = at;
            let mut slashes = 0;
            while at > pos + slashes && text.as_bytes()[at - slashes - 1] == b'\\' {
                slashes += 1;
            }
            let s = at + slashes % 2;
            let later = by_width.get(&(run_end - s)).map(Vec::as_slice).unwrap_or(&[]);
            let k = later.partition_point(|&x| x <= i);
            if s == run_end || k == later.len() {
                i += 1;
                continue;
            }
            let j = later[k];
            runs.push(s);
            pos = raw[j].1;
            closes_at.insert(s, pos);
            i = j + 1;
        }
        // Only the opening ! must be prose. Inline code can occur inside the alt text.
        let links = image_matches(text, start, end);
        let mut li = 0;
        for run in runs {
            if run < start {
                continue;
            }
            let Some(&close) = closes_at.get(&run) else { continue };
            while li < links.len() && links[li].start < run {
                self.links.push(links[li].clone());
                li += 1;
            }
            start = close;
            self.code.push((run, start));
            while li < links.len() && links[li].start < start {
                li += 1;
            }
        }
        self.links.extend_from_slice(&links[li..]);
    }

    /// `_prose_image_links`: fences take precedence over inline backtick runs.
    fn run(&mut self) {
        let text = self.text;
        let r = rx();
        let (mut start, mut offset) = (0usize, 0usize);
        let mut closing: Option<(u8, usize)> = None;
        let (mut fence_strip, mut fence_depth) = (0usize, 0usize);
        let (mut blank_before, mut list_col, mut in_code) = (true, 0usize, false);
        let mut depth_before = 0;
        for line in text.split_inclusive('\n') {
            let prefix = r.quote.find(line).map_or(0, |m| m.end());
            let depth = line[..prefix].matches('>').count();
            let body = &line[prefix..];
            let end = offset + line.len();
            let mut blank = blank_str(body);
            let mut fence_end = false;
            if closing.is_some() && depth < fence_depth {
                closing = None; // Leaving a quote also ends its unclosed fence.
            }
            let bare = strip_crlf(body);
            let thematic = closing.is_none() && r.rule.is_match(bare);
            let rule = thematic || (closing.is_none() && !blank_before && r.setext.is_match(bare));
            let item = !rule && r.list_item.is_match(body);
            let spaces = |n: usize| body.len() >= n && body.as_bytes()[..n].iter().all(|&c| c == b' ');
            let inner = if list_col > 0 && spaces(list_col) { &body[list_col..] } else { body };
            let marker_fence = if item { fence(&bare[content_start(body).1..]) } else { None };
            if let Some(open) = closing {
                let strip = if spaces(fence_strip) { &body[fence_strip..] } else { body };
                if depth == fence_depth && closes(strip, open) {
                    closing = None;
                    fence_end = true;
                }
                start = end;
                blank = false;
            } else if !blank && (body.starts_with("    ") || body.starts_with('\t'))
                && (in_code || (blank_before && list_col == 0))
            {
                self.prose(start, offset);
                start = end;
                in_code = true;
            } else if let Some((opening, by_marker)) = fence(inner).map(|f| (f, false)).or(marker_fence.map(|f| (f, true))) {
                if by_marker {
                    list_col = content_start(body).0;
                }
                self.prose(start, offset);
                fence_depth = depth;
                fence_strip = if by_marker { list_col } else { body.len() - inner.len() };
                if !by_marker && indent(body) < list_col {
                    list_col = 0; // a fence left of the list item's content ends the list
                }
                closing = Some(opening);
                start = end;
                in_code = false;
            } else if !blank {
                in_code = false;
                if item {
                    list_col = content_start(body).0;
                } else if thematic && indent(body) < list_col {
                    list_col = 0; // a thematic break left of the list item's content ends the list
                } else if blank_before && !(body.starts_with(' ') || body.starts_with('\t')) {
                    list_col = 0; // an unindented paragraph after a blank line ends the list
                }
            }
            let block = !rule && r.block.is_match(body);
            if start <= offset && (blank || block || rule || depth != depth_before) {
                // Code spans never cross a paragraph: pair backticks within each block.
                self.prose(start, offset);
                start = offset;
                if blank || rule || (block && !item) {
                    self.prose(offset, end);
                    start = end;
                }
            }
            depth_before = depth;
            // a heading is a whole block, so an indented line right after it starts code, as after a blank line
            blank_before = blank || rule || fence_end || (closing.is_none() && r.heading.is_match(body));
            offset = end;
        }
        self.prose(start, text.len());
    }
}

/// The prose image links of `text` (`_prose_image_links`) and the inline code spans the scan found.
fn prose_links(text: &str) -> (Vec<Link>, Vec<(usize, usize)>) {
    let mut scan = Scan { text, code: Vec::new(), links: Vec::new() };
    scan.run();
    (scan.links, scan.code)
}

/// `_image_links`: inline images in prose, as CommonMark reads them: not code, not an escaped `\![`, not inside an
/// autolink and not after an HTML comment opened on the same line. Also returns `_prose_image_links`' starts.
pub fn image_links(text: &str) -> (Vec<Link>, Vec<usize>) {
    let (prose, code) = prose_links(text);
    let in_code = |pos: usize| {
        let k = code.partition_point(|&(s, _)| s <= pos);
        k > 0 && code[k - 1].0 <= pos && pos < code[k - 1].1
    };
    let r = rx();
    let mut start = search(&r.start, text, 0, text.len());
    let mut span: Option<Option<(usize, usize)>> = None; // judged: Some(match or None)
    let mut out = Vec::new();
    for link in &prose {
        let at = link.start;
        let slashes = text.as_bytes()[..at].iter().rev().take_while(|&&c| c == b'\\').count();
        if slashes % 2 == 1 {
            continue;
        }
        while let Some(s) = start.filter(|&s| s < at) {
            if span.is_none() && !in_code(s) {
                span = Some(span_at(text, s, text.len()));
            }
            let judged = span.flatten();
            if judged.is_some_and(|(_, e)| e > at) {
                break; // the link is inside this literal span
            }
            let resume = match judged {
                None => s + 1,
                Some((_, e)) => e.max(s + 1),
            };
            start = search(&r.start, text, next_char(text, resume), text.len());
            span = None;
        }
        if start.is_some_and(|s| s < at) {
            continue;
        }
        out.push(link.clone());
    }
    (out, prose.iter().map(|l| l.start).collect())
}

/// A resume position inside a character moves to its end (Python counts characters; `s + 1` is the next one).
fn next_char(text: &str, mut i: usize) -> usize {
    while i < text.len() && !text.is_char_boundary(i) {
        i += 1;
    }
    i
}

/// `_multiline_alts`: alt texts of inline images whose brackets pair across a line break within one paragraph.
fn multiline_alts(text: &str) -> Vec<&str> {
    let b = text.as_bytes();
    let mut out = Vec::new();
    let mut pos = 0;
    while let Some(found) = text.get(pos..).and_then(|t| t.find("![")) {
        let at = pos + found;
        let (mut depth, mut i, mut crossed) = (1, at + 2, false);
        while i < b.len() {
            match b[i] {
                b'\\' => i += 1,
                b'\n' => {
                    let rest = &b[i + 1..];
                    let gap = rest.iter().take_while(|c| b" \t\r".contains(c)).count();
                    if rest.get(gap).is_none_or(|&c| c == b'\n') {
                        break;
                    }
                    crossed = true
                }
                b'[' => depth += 1,
                b']' => {
                    depth -= 1;
                    if depth == 0 {
                        if crossed && b.get(i + 1) == Some(&b'(') {
                            out.push(&text[at + 2..i]);
                        }
                        break;
                    }
                }
                _ => {}
            }
            i += 1;
        }
        pos = next_char(text, i + 1);
    }
    out
}

/// What `urlsplit` yields that the import looks at.
struct Url {
    scheme: bool,
    netloc: bool,
    path: String,
}

/// `urllib.parse.urlsplit` (Python 3.12+): leading C0 controls and spaces stripped, tabs and line breaks removed,
/// the scheme, a `//` network location, and the path before `?` and `#`.
fn urlsplit(link: &str) -> Result<Url> {
    let url: String = link.trim_start_matches(|c: char| c <= ' ').chars().filter(|c| !"\t\r\n".contains(*c)).collect();
    let mut rest = url.as_str();
    let mut scheme = false;
    if let Some(i) = rest.find(':') {
        let s = &rest[..i];
        if i > 0 && s.starts_with(|c: char| c.is_ascii_alphabetic())
            && s.chars().all(|c| c.is_ascii_alphanumeric() || "+-.".contains(c))
        {
            scheme = true;
            rest = &rest[i + 1..];
        }
    }
    let mut netloc = false;
    if let Some(after) = rest.strip_prefix("//") {
        let stop = after.find(['/', '?', '#']).unwrap_or(after.len());
        check_netloc(&after[..stop])?;
        netloc = stop > 0;
        rest = &after[stop..];
    }
    let rest = rest.split_once('#').map_or(rest, |(r, _)| r);
    let rest = rest.split_once('?').map_or(rest, |(r, _)| r);
    Ok(Url { scheme, netloc, path: rest.to_owned() })
}

/// The network location checks `urlsplit` makes (Python 3.12 and later): brackets pair up and hold an IPv6
/// address or an IPvFuture one. Its ValueError ends the add, as in Python.
fn check_netloc(netloc: &str) -> Result<()> {
    let invalid = || Err(Error::Invalid("Invalid IPv6 URL".into()));
    if netloc.contains('[') != netloc.contains(']') {
        return invalid();
    }
    let host_port = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let Some((before, bracketed)) = host_port.split_once('[') else { return Ok(()) };
    if !before.is_empty() {
        return invalid();
    }
    let (host, port) = bracketed.split_once(']').unwrap_or((bracketed, ""));
    if !port.is_empty() && !port.starts_with(':') {
        return invalid();
    }
    if let Some(rest) = host.strip_prefix('v') {
        let digits = rest.find(|c: char| !c.is_ascii_hexdigit()).unwrap_or(rest.len());
        if digits == 0 || !rest[digits..].starts_with('.') || rest[digits + 1..].is_empty() || rest.contains('\n') {
            return Err(Error::Invalid("IPvFuture address is invalid".into()));
        }
        return Ok(());
    }
    if host.parse::<std::net::Ipv4Addr>().is_ok() {
        return Err(Error::Invalid("An IPv4 address cannot be in brackets".into()));
    }
    let address = match host.split_once('%') {
        Some((_, scope)) if scope.is_empty() || scope.contains('%') => None,
        Some((address, _)) => Some(address),
        None => Some(host),
    };
    if address.is_none_or(|a| a.parse::<std::net::Ipv6Addr>().is_err()) {
        return Err(Error::Invalid(format!("{} does not appear to be an IPv4 or IPv6 address", py_repr(host))));
    }
    Ok(())
}

/// Python's `repr()` of a string, for the address in ipaddress's message.
fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => out.push_str(&format!("\\x{:02x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// `urllib.parse.unquote`: `%XX` escapes decoded as UTF-8, invalid sequences replaced.
fn unquote(s: &str) -> String {
    if !s.contains('%') {
        return s.to_owned();
    }
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            if let (Some(h), Some(l)) = ((b[i + 1] as char).to_digit(16), (b[i + 2] as char).to_digit(16)) {
                out.push((h * 16 + l) as u8);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `urllib.parse.quote` with its default safe `/`.
fn quote(s: &str) -> String {
    let mut out = String::new();
    for &c in s.as_bytes() {
        if c.is_ascii_alphanumeric() || b"_.-~/".contains(&c) {
            out.push(c as char);
        } else {
            out.push_str(&format!("%{c:02X}"));
        }
    }
    out
}

/// `re.sub(r"\\([!-/:-@[-`{-~])", r"\1", s)`: backslash escapes of ASCII punctuation removed.
fn unescape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        // The escaped character is taken with its backslash: in `\\_` the second backslash escapes nothing.
        match chars.next_if(|n| c == '\\' && n.is_ascii_punctuation()) {
            Some(escaped) => out.push(escaped),
            None => out.push(c),
        }
    }
    out
}

/// `posixpath.normpath`.
fn normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".into();
    }
    let initial = if path.starts_with("//") && !path.starts_with("///") { 2 } else if path.starts_with('/') { 1 } else { 0 };
    let mut parts: Vec<&str> = Vec::new();
    for p in path.split('/') {
        if p.is_empty() || p == "." {
            continue;
        }
        if p != ".." || (initial == 0 && parts.is_empty()) || parts.last() == Some(&"..") {
            parts.push(p);
        } else if !parts.is_empty() {
            parts.pop();
        }
    }
    let joined = format!("{}{}", "/".repeat(initial), parts.join("/"));
    if joined.is_empty() { ".".into() } else { joined }
}

/// `posixpath.join(a, b)`.
fn join(a: &str, b: &str) -> String {
    if b.starts_with('/') || a.is_empty() {
        b.to_owned()
    } else if a.ends_with('/') {
        format!("{a}{b}")
    } else {
        format!("{a}/{b}")
    }
}

/// The raster images a Markdown file links, ready to be converted into its stage.
pub struct Linked {
    /// `markdown-images-<sha256>` when an image was found ("" when none).
    pub marker: String,
    /// Some raster link points at no image the import found.
    pub missing: bool,
    /// The file's own warnings, in Python's order.
    pub warnings: Vec<String>,
    text: String,
    links: Vec<Link>,
    /// (link, copied image, figure name), in first-link order.
    images: Vec<(String, PathBuf, String)>,
}

/// Python `_linked_images(snapshot, src, root, warnings)`. `copies` is the private folder holding the snapshot.
pub fn linked_images(snapshot: &Path, src: &Path, root: Option<&Path>, copies: &Path) -> Result<Option<Linked>> {
    guarded(|| find_linked(snapshot, src, root, copies)).map_err(Error::Invalid)?
}

fn find_linked(snapshot: &Path, src: &Path, root: Option<&Path>, copies: &Path) -> Result<Option<Linked>> {
    // Keep the ordinary Markdown path streaming for large generated manuals.
    let mut file = wfs::os::open(snapshot)?;
    let mut buf = vec![0u8; 65536];
    let mut previous = 0u8;
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            return Ok(None);
        }
        if previous == b'!' && buf[0] == b'[' || memchr::memmem::find(&buf[..n], b"![").is_some() {
            break;
        }
        previous = buf[n - 1];
    }
    let text = String::from_utf8_lossy(&wfs::os::read(snapshot)?).into_owned();
    let name = src.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let (links, prose_starts) = image_links(&text);
    let mut warnings = Vec::new();
    let prose_at: std::collections::HashSet<usize> = links.iter().map(|l| l.start).collect();
    let outside_code: std::collections::HashSet<usize> = prose_starts.into_iter().collect();
    for m in image_matches(&text, 0, text.len()) {
        let target = m.target(&text);
        if !prose_at.contains(&m.start) && !urlsplit(target)?.scheme && is_raster(target) {
            let place = if outside_code.contains(&m.start) {
                "is escaped or inside an HTML comment or autolink"
            } else {
                "is inside code"
            };
            warnings.push(format!("Left image link {target} in {name} unchanged because it {place}."));
        }
    }
    for m in rx().reference.find_iter(&text) {
        warnings.push(format!("Left reference-style image {} in {name} unchanged. docrag imports inline image links \
                               only: write it as ![alt](file.png) to import the image.", m.as_str()));
    }
    // Alt text across a line break: CommonMark allows it, docrag's figure parsing does not.
    for alt in multiline_alts(&text) {
        let alt = alt.split(plan::py_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ");
        warnings.push(format!("Left image ![{alt}](…) in {name} unchanged because its alt text runs across lines. Put \
                               the whole link on one line to import the image."));
    }
    let mut images: Vec<(String, PathBuf, String)> = Vec::new();
    let mut seen = std::collections::HashSet::new();
    let mut slot = 0; // figures are numbered by link position, present or not
    let mut missing = false;
    let mut digest = ring::digest::Context::new(&ring::digest::SHA256);
    let mut aliasing: Vec<String> = Vec::new();
    for m in &links {
        let link = m.target(&text);
        if !seen.insert(link) {
            continue;
        }
        let url = urlsplit(link)?;
        if url.scheme || url.netloc || link.starts_with('/') {
            continue;
        }
        let target = unquote(&if m.group(&text, 2).is_some_and(|t| !t.is_empty()) { url.path } else { unescape(&url.path) });
        let raster = is_raster(&target);
        if raster {
            slot += 1;
        }
        if let (Some(root), true) = (root, raster) {
            let dir = relative_dir(src, root);
            let rel = normpath(&join(&dir, &target));
            if !rel.split('/').any(|p| p.starts_with('.')) && !rel.contains('\\') && !rel.contains(':') {
                let outside = || Error::Invalid(format!("Cannot import image {link} in {name} because it is a link or \
                                                         points outside the folder. Copy the image file into the folder \
                                                         instead."));
                let clean = store::clean_rel_name(&rel).map_err(|_| outside())?;
                let path = wfs::contained(root, &clean).map_err(|e| match e {
                    Error::Invalid(_) => outside(),
                    other => other,
                })?;
                if let Some(path) = in_either_form(root, path, &clean) {
                    let copy = copies.join(format!(".image-{slot}"));
                    fs::copy(&path, &copy)?;
                    digest.update(format!("{slot}:").as_bytes());
                    digest.update(ring::digest::digest(&ring::digest::SHA256, link.as_bytes()).as_ref());
                    digest.update(wfs::file_hash(&copy)?.as_bytes());
                    images.push((link.to_owned(), copy, format!("fig_{slot:03}.png")));
                    continue;
                }
            }
        }
        missing = missing || raster;
        // A link left as it is stays in the stored Markdown, so it must not look like a figure docrag generates.
        if raster && rx().aliasing.is_match(&normpath(&target)) {
            aliasing.push(link.to_owned());
        }
        warnings.push(format!("Missing image {link} in {name}. Upload the folder or archive with its raster images."));
    }
    if let Some(first) = aliasing.first() {
        let shape = "looks like a generated figure (name_assets/fig_NNN.png), so readers could cite an unrelated image";
        if root.is_none() {
            return Err(Error::Invalid(format!("Cannot import {name} on its own because its image link {first} {shape}. \
                                               Add the folder that holds {name} and its images instead, or remove the \
                                               link.")));
        }
        return Err(Error::Invalid(format!("Cannot import {name} because image link {first} is missing and {shape}. \
                                           Supply the image or remove the link.")));
    }
    let marker = if images.is_empty() { String::new() } else { format!("markdown-images-{}", hex(digest.finish().as_ref())) };
    Ok(Some(Linked { marker, missing, warnings, text, links, images }))
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// The image file a link names. A file system that keeps names byte for byte can hold the name in another Unicode
/// form than the link (a macOS archive, say): then the one entry that is the same name in NFC, folder by folder.
fn in_either_form(root: &Path, path: PathBuf, rel: &str) -> Option<PathBuf> {
    if path.is_file() {
        return Some(path);
    }
    if rel.is_ascii() {
        return None;
    }
    let mut at = root.to_path_buf();
    for part in rel.split('/') {
        let exact = at.join(part);
        at = if exact.exists() { exact } else {
            let mut same = fs::read_dir(&at).ok()?.flatten().filter(|e| {
                e.file_type().is_ok_and(|t| !t.is_symlink())
                    && e.file_name().to_str().is_some_and(|n| store::nfc(n) == store::nfc(part))
            });
            let only = same.next()?.path();
            if same.next().is_some() {
                return None;
            }
            only
        };
    }
    at.is_file().then_some(at)
}

fn is_raster(target: &str) -> bool {
    super::unpack::IMAGE_EXTS.contains(&plan::ext_lower(target).as_str())
}

/// `src.parent.relative_to(root).as_posix()`.
fn relative_dir(src: &Path, root: &Path) -> String {
    let parent = src.parent().unwrap_or(Path::new(""));
    match parent.strip_prefix(root) {
        Ok(rel) if rel.as_os_str().is_empty() => ".".into(),
        Ok(rel) => rel.to_string_lossy().replace('\\', "/"),
        Err(_) => ".".into(),
    }
}

impl Linked {
    /// The `convert(stage, md_name)` Python hands the store: each image re-encoded as Pillow saves it into
    /// `<stem>_assets/`, and the Markdown with those links pointing at the figures. Returns (Markdown, marker).
    pub fn convert(&self, stage: &Path, md_name: &str, src_name: &str) -> Result<(String, String)> {
        guarded(|| self.write(stage, md_name, src_name)).map_err(Error::Invalid)?
    }

    fn write(&self, stage: &Path, md_name: &str, src_name: &str) -> Result<(String, String)> {
        let folder = format!("{}_assets", plan::assets_stem(md_name));
        wfs::os::create_dir(stage.join(&folder))?;
        for (_, path, name) in &self.images {
            super::pillow::convert_to_png(path, &stage.join(&folder).join(name)).map_err(|e| match e {
                super::pillow::Failure::Os => Error::Invalid(format!(
                    "Cannot import an image for {src_name}. Check the image format and dimensions.")),
                super::pillow::Failure::Other(reason) => Error::Invalid(reason),
                super::pillow::Failure::Io(e) => Error::Io(e),
            })?;
        }
        let text = &self.text;
        let mut out = String::with_capacity(text.len());
        let mut start = 0;
        for m in &self.links {
            out.push_str(&text[start..m.start]);
            match self.images.iter().find(|(link, _, _)| link == m.target(text)) {
                None => out.push_str(&text[m.start..m.end]),
                Some((_, _, figure)) => {
                    out.push_str(&format!("![{}](<{}/{figure}>)", m.group(text, 1).unwrap_or(""), quote(&folder)));
                    let raw = m.group(text, 4).unwrap_or("");
                    let inner = if raw.len() >= 2 { &raw[1..raw.len() - 1] } else { "" };
                    let unescaped = unescape(inner);
                    let title = unescaped.split(plan::py_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ");
                    if !title.is_empty() {
                        // The title stays searchable as text the reader can't mistake for link syntax.
                        let mut escaped = String::new();
                        for c in title.chars() {
                            if "\\`*_[]<>!()".contains(c) {
                                escaped.push('\\');
                            }
                            escaped.push(c);
                        }
                        out.push_str(&format!(" ({escaped})"));
                    }
                }
            }
            start = m.end;
        }
        out.push_str(&text[start..]);
        Ok((out, self.marker.clone()))
    }
}

/// `store.linked_figures`: the `fig_NNN.png` names the Markdown links in `folder` from prose.
pub fn linked_figures(text: &str, folder: &str) -> std::collections::BTreeSet<String> {
    let mut names = std::collections::BTreeSet::new();
    for link in image_links(text).0 {
        let target = unquote(link.target(text));
        if let Some(c) = rx().figure.captures(&target) {
            if &c[1] == folder {
                names.insert(c[2].to_owned());
            }
        }
    }
    names
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_escape_takes_the_next_character_with_it() {
        assert_eq!(unescape(r"C:\\_build\\*.c \*x \\\\srv \w \"), r"C:\_build\*.c *x \\srv \w \");
    }

    #[test]
    fn many_tags_that_are_no_autolink_take_linear_time() {
        // Each `<xs:` sent a search through the rest of the text: minutes for this 6 MB.
        let mut text = "<xs:element name=\"abcdefgh\" type=\"xs:string\" minOccurs=\"0\"/>\n".repeat(100_000);
        text += "\n![x](x.png) <http://a.b/![no](x.png)>\n";
        let start = std::time::Instant::now();
        assert_eq!(image_links(&text).0.len(), 1);
        assert!(start.elapsed().as_secs() < 20, "{:?}", start.elapsed());
    }
}
