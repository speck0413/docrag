//! Ingest-time figure captions from an OpenAI-compatible vision model (as docrag 0.4's `vision.py`). Never runs
//! at read time.
//!
//! Captions exist only to make figures findable with grep; answers must come from the PNG itself. The request,
//! the 120 s timeouts, the two retries and their delays, and the error texts are those of the `openai` client the
//! docrag 0.4's Python writer used, so a store captioned by 0.4 or by docrag reads the same.

use crate::writer::fs::Shown;
use base64::Engine as _;
use serde_json::{json, Value as V};
use std::path::Path;
use std::sync::mpsc;
use std::time::{Duration, SystemTime};

/// The prompt Python reads from `prompts/figure_caption.txt`, the same file.
const PROMPT: &str = include_str!("../../prompts/figure_caption.txt");
/// `OpenAI(timeout=120.0)`: httpx's connect, read and write timeouts.
const TIMEOUT: Duration = Duration::from_secs(120);
/// The openai client's `DEFAULT_MAX_RETRIES`, `INITIAL_RETRY_DELAY`, `MAX_RETRY_DELAY` and `MAX_RETRY_AFTER_DELAY`.
const MAX_RETRIES: u32 = 2;
const INITIAL_RETRY_DELAY: f64 = 0.5;
const MAX_RETRY_DELAY: f64 = 8.0;
pub(crate) const MAX_RETRY_AFTER_DELAY: f64 = 120.0;
const MAX_TOKENS: u32 = 2048;

/// Where captions come from (`--caption-url`, `--caption-model`).
pub struct Captioner<'a> {
    pub url: &'a str,
    pub model: &'a str,
}

/// The sentence the writer stops with when a termination signal arrives during a caption request.
pub const INTERRUPTED: &str = "Add interrupted.";

impl Captioner<'_> {
    /// `caption_figure`: a Markdown blockquote marked machine-generated and unverified, or the error text Python's
    /// exception gives.
    pub fn figure(&self, img: &Path, source_page: usize, existing_caption: &str) -> Result<String, String> {
        self.figure_with(img, source_page, existing_caption, TIMEOUT)
    }

    fn figure_with(&self, img: &Path, source_page: usize, existing_caption: &str, timeout: Duration) -> Result<String, String> {
        // Python reads the file in text mode: universal newlines (a Windows checkout has CRLF).
        let prompt = PROMPT.replace("\r\n", "\n").replace('\r', "\n");
        let mut prompt = prompt.trim_matches(super::py_space).to_owned();
        if !existing_caption.is_empty() {
            prompt += &format!("\nOriginal document caption: {existing_caption}");
        }
        if source_page > 0 {
            prompt += &format!("\nSource page: p.{source_page}");
        }
        let png = std::fs::read(img).map_err(|e| format!("Cannot read {}: {e}", img.shown()))?;
        let b64 = base64::engine::general_purpose::STANDARD.encode(png);
        let body = json!({
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": format!("data:image/png;base64,{b64}")}},
            ]}],
            "max_tokens": MAX_TOKENS,
            "temperature": 0.0,
        });
        let text = content(&post(&endpoint(self.url), &body, timeout)?)?;
        let text = text.trim_matches(super::py_space);
        let page = if source_page > 0 { format!(", p.{source_page}") } else { String::new() };
        Ok(format!("> [figure caption — {}, unverified{page}]\n> {}", self.model, splitlines(text).join("\n> ")))
    }
}

/// The openai client's URL: the base URL with a trailing slash, then `chat/completions`.
fn endpoint(base: &str) -> String {
    let sep = if base.ends_with('/') { "" } else { "/" };
    format!("{base}{sep}chat/completions")
}

/// Python's `str.splitlines()`.
fn splitlines(s: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut chars = s.char_indices().peekable();
    while let Some((i, c)) = chars.next() {
        if matches!(c, '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}') {
            out.push(&s[start..i]);
            start = i + c.len_utf8();
            if c == '\r' && chars.peek().is_some_and(|&(_, n)| n == '\n') {
                chars.next();
                start += 1;
            }
        }
    }
    if start < s.len() {
        out.push(&s[start..]);
    }
    out
}

/// Python's type name for a JSON value as the openai client leaves it.
fn py_type(v: &V) -> &'static str {
    match v {
        V::Null => "NoneType",
        V::Bool(_) => "bool",
        V::Number(n) if n.is_f64() => "float",
        V::Number(_) => "int",
        V::String(_) => "str",
        V::Array(_) => "list",
        V::Object(_) => "dict",
    }
}

/// Python's truth value of a JSON value.
fn truthy(v: &V) -> bool {
    match v {
        V::Null => false,
        V::Bool(b) => *b,
        V::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        V::String(s) => !s.is_empty(),
        V::Array(a) => !a.is_empty(),
        V::Object(o) => !o.is_empty(),
    }
}

/// `resp.choices[0].message.content or ""`, failing with the text of the exception Python raises.
fn content(data: &V) -> Result<String, String> {
    let V::Object(data) = data else {
        return Err(format!("'{}' object has no attribute 'choices'", py_type(data)));
    };
    let first = match data.get("choices").unwrap_or(&V::Null) {
        V::Null => return Err("'NoneType' object is not subscriptable".into()),
        V::Array(a) => a.first().ok_or("list index out of range")?,
        V::Object(_) => return Err("0".into()), // KeyError: 0
        other => return Err(format!("'{}' object is not subscriptable", py_type(other))),
    };
    let V::Object(choice) = first else {
        return Err(format!("'{}' object has no attribute 'message'", py_type(first)));
    };
    let message = choice.get("message").unwrap_or(&V::Null);
    let V::Object(message) = message else {
        return Err(format!("'{}' object has no attribute 'content'", py_type(message)));
    };
    match message.get("content").unwrap_or(&V::Null) {
        V::String(s) => Ok(s.clone()),
        v if !truthy(v) => Ok(String::new()),
        v => Err(format!("'{}' object has no attribute 'strip'", py_type(v))),
    }
}

/// What one attempt ended with.
enum Attempt {
    /// A 2xx answer's content type and body.
    Answer(String, Vec<u8>),
    /// A 4xx or 5xx answer: status, body and whether the openai client retries it, after how long a server-directed
    /// delay (seconds).
    Status(u16, Vec<u8>, bool, Option<f64>),
    Timeout,
    Connection,
}

/// `_parse_retry_after_header`: `retry-after-ms`, then `retry-after` in seconds or as an HTTP date.
pub(crate) fn retry_after(headers: &ureq::http::HeaderMap) -> Option<f64> {
    let get = |name: &str| headers.get(name).and_then(|v| v.to_str().ok());
    for (name, divisor) in [("retry-after-ms", 1000.0), ("retry-after", 1.0)] {
        if let Some(delay) = get(name).and_then(|v| v.trim().parse::<f64>().ok()) {
            return Some(delay / divisor);
        }
    }
    let date = httpdate::parse_http_date(get("retry-after")?.trim()).ok()?;
    let now = SystemTime::now();
    Some(match date.duration_since(now) {
        Ok(ahead) => ahead.as_secs_f64(),
        Err(behind) => -behind.duration().as_secs_f64(),
    })
}

/// `_should_retry` for a 4xx or 5xx answer.
fn should_retry(code: u16, headers: &ureq::http::HeaderMap, delay: Option<f64>) -> bool {
    if delay.is_some_and(|d| d.is_finite() && d > MAX_RETRY_AFTER_DELAY) {
        return false;
    }
    match headers.get("x-should-retry").and_then(|v| v.to_str().ok()) {
        Some("true") => return true,
        Some("false") => return false,
        _ => {}
    }
    matches!(code, 408 | 409 | 429) || code >= 500
}

fn attempt(url: &str, body: &V, timeout: Duration) -> Attempt {
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .http_status_as_error(false)
        .timeout_resolve(Some(timeout))
        .timeout_connect(Some(timeout))
        .timeout_per_read(Some(timeout))
        .timeout_per_write(Some(timeout))
        .build()
        .into();
    let transport = |e: ureq::Error| match e {
        ureq::Error::Timeout(_) => Attempt::Timeout,
        ureq::Error::Io(io) if io.kind() == std::io::ErrorKind::TimedOut => Attempt::Timeout,
        _ => Attempt::Connection,
    };
    let sent = agent
        .post(url)
        .header("Authorization", "Bearer none")
        .header("Accept", "application/json")
        .header("Content-Type", "application/json")
        .send(body.to_string());
    let mut response = match sent {
        Ok(r) => r,
        Err(e) => return transport(e),
    };
    let code = response.status().as_u16();
    let headers = response.headers().clone();
    let bytes = match response.body_mut().with_config().limit(u64::MAX).read_to_vec() {
        Ok(b) => b,
        Err(e) => return transport(e),
    };
    if code >= 400 {
        let delay = retry_after(&headers);
        return Attempt::Status(code, bytes, should_retry(code, &headers, delay), delay);
    }
    let kind = headers.get("content-type").and_then(|v| v.to_str().ok()).unwrap_or("*");
    Attempt::Answer(kind.split(';').next().unwrap_or_default().to_owned(), bytes)
}

/// `_calculate_retry_timeout`: a server-directed delay up to two minutes, else 0.5 s doubling per retry up to 8 s,
/// less up to 25 %.
pub(crate) fn retry_delay(retries_taken: u32, server: Option<f64>) -> Duration {
    if let Some(d) = server.filter(|d| d.is_finite() && *d > 0.0 && *d <= MAX_RETRY_AFTER_DELAY) {
        return Duration::from_secs_f64(d);
    }
    let base = (INITIAL_RETRY_DELAY * 2f64.powi(retries_taken as i32)).min(MAX_RETRY_DELAY);
    let nanos = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).map_or(0, |d| d.subsec_nanos());
    let jitter = 1.0 - 0.25 * (nanos % 1_000_000) as f64 / 1_000_000.0;
    Duration::from_secs_f64(base * jitter)
}

/// Run `work` on its own thread, giving up when the writer is told to stop.
fn unless_stopped<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> Result<T, String> {
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(work());
    });
    loop {
        match rx.recv_timeout(Duration::from_millis(20)) {
            Ok(v) => return Ok(v),
            Err(mpsc::RecvTimeoutError::Timeout) if crate::writer::stop::stopping() => return Err(INTERRUPTED.into()),
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => return Err("The caption request failed.".into()),
        }
    }
}

/// Sleep `d`, or stop early when the writer is told to stop.
pub(crate) fn sleep_unless_stopped(d: Duration) -> Result<(), String> {
    let until = std::time::Instant::now() + d;
    while let Some(left) = until.checked_duration_since(std::time::Instant::now()).filter(|l| !l.is_zero()) {
        if crate::writer::stop::stopping() {
            return Err(INTERRUPTED.into());
        }
        std::thread::sleep(left.min(Duration::from_millis(20)));
    }
    Ok(())
}

/// The openai client's `chat.completions.create`: the parsed answer, or the text of its exception.
fn post(url: &str, body: &V, timeout: Duration) -> Result<V, String> {
    for retries_taken in 0..=MAX_RETRIES {
        let retry = retries_taken < MAX_RETRIES;
        let (u, b) = (url.to_owned(), body.clone());
        match unless_stopped(move || attempt(&u, &b, timeout))? {
            Attempt::Timeout | Attempt::Connection if retry => sleep_unless_stopped(retry_delay(retries_taken, None))?,
            Attempt::Timeout => return Err("Request timed out.".into()),
            Attempt::Connection => return Err("Connection error.".into()),
            Attempt::Status(_, _, true, delay) if retry => sleep_unless_stopped(retry_delay(retries_taken, delay))?,
            Attempt::Status(code, bytes, _, _) => return Err(status_message(code, &bytes)),
            Attempt::Answer(kind, bytes) => {
                let parsed = serde_json::from_slice::<V>(&bytes);
                if kind.ends_with("json") {
                    // httpx's `response.json()` is `json.loads(bytes)`: its exception's text, where it fails.
                    return parsed.map_err(|e| {
                        py_json_error(&bytes).unwrap_or_else(|| format!("The caption server answered with invalid JSON ({e})."))
                    });
                }
                // Python reads a non-JSON content type as JSON when it parses, else as text.
                return Ok(parsed.unwrap_or_else(|_| V::String(String::from_utf8_lossy(&bytes).into_owned())));
            }
        }
    }
    unreachable!("the last attempt returns")
}

/// The text of the exception Python's `json.loads(bytes)` raises for `bytes`: the UTF-8 `UnicodeDecodeError`, or the
/// `JSONDecodeError` of CPython's C scanner (`_json.c`, Python 3.11 and 3.12 wording) with its line, column and
/// character position. None where Python would read it (NaN, a lone surrogate escape, deep nesting) or decodes
/// it otherwise (a UTF-16 or UTF-32 body).
fn py_json_error(bytes: &[u8]) -> Option<String> {
    let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes); // `detect_encoding`: utf-8-sig
    if bytes.len() >= 2 && (bytes[0] == 0 || bytes[1] == 0 || bytes.starts_with(b"\xff\xfe") || bytes.starts_with(b"\xfe\xff")) {
        return None;
    }
    let text = match std::str::from_utf8(bytes) {
        Ok(text) => text,
        Err(e) => return Some(py_utf8_error(bytes, &e)),
    };
    let s: Vec<char> = text.chars().collect();
    let failure = |msg: &str, pos: usize| {
        let before = &s[..pos];
        let line = before.iter().filter(|&&c| c == '\n').count() + 1;
        let col = pos - before.iter().rposition(|&c| c == '\n').map_or(0, |i| i + 1) + 1;
        Some(format!("{msg}: line {line} column {col} (char {pos})"))
    };
    let mut scanner = PyScanner { s: &s, depth: 0 };
    let start = scanner.ws(0);
    match scanner.value(start) {
        Err(Fail::Stop(pos)) => failure("Expecting value", pos),
        Err(Fail::Msg(msg, pos)) => failure(msg, pos),
        Err(Fail::Python) => None,
        Ok(end) => {
            let end = scanner.ws(end);
            if end != s.len() { failure("Extra data", end) } else { None }
        }
    }
}

/// `UnicodeDecodeError` text of Python's UTF-8 decoder at the first bad sequence.
fn py_utf8_error(bytes: &[u8], e: &std::str::Utf8Error) -> String {
    let at = e.valid_up_to();
    let (len, reason) = match e.error_len() {
        None => (bytes.len() - at, "unexpected end of data"),
        Some(n) if matches!(bytes[at], 0x80..=0xc1 | 0xf5..=0xff) => (n, "invalid start byte"),
        Some(n) => (n, "invalid continuation byte"),
    };
    if len == 1 {
        format!("'utf-8' codec can't decode byte 0x{:02x} in position {at}: {reason}", bytes[at])
    } else {
        format!("'utf-8' codec can't decode bytes in position {at}-{}: {reason}", at + len - 1)
    }
}

enum Fail {
    /// `StopIteration(pos)`: no value starts there ("Expecting value").
    Stop(usize),
    Msg(&'static str, usize),
    /// Python reads what serde_json refuses: no Python error to give.
    Python,
}

/// CPython's C JSON scanner, reduced to finding where and why it fails. Positions count characters.
struct PyScanner<'a> {
    s: &'a [char],
    depth: usize,
}

impl PyScanner<'_> {
    fn at(&self, i: usize) -> Option<char> {
        self.s.get(i).copied()
    }

    fn ws(&self, mut i: usize) -> usize {
        while matches!(self.at(i), Some(' ' | '\t' | '\n' | '\r')) {
            i += 1;
        }
        i
    }

    fn word(&self, i: usize, w: &str) -> bool {
        w.chars().enumerate().all(|(k, c)| self.at(i + k) == Some(c))
    }

    /// `scan_once_unicode`: the end of the value starting at `i`.
    fn value(&mut self, i: usize) -> Result<usize, Fail> {
        match self.at(i) {
            None => Err(Fail::Stop(i)),
            Some('"') => self.string(i + 1),
            Some('{') | Some('[') if self.depth >= 100 => Err(Fail::Python), // serde's limit; Python goes deeper
            Some('{') => {
                self.depth += 1;
                let end = self.object(i + 1);
                self.depth -= 1;
                end
            }
            Some('[') => {
                self.depth += 1;
                let end = self.array(i + 1);
                self.depth -= 1;
                end
            }
            Some('n') if self.word(i, "null") => Ok(i + 4),
            Some('t') if self.word(i, "true") => Ok(i + 4),
            Some('f') if self.word(i, "false") => Ok(i + 5),
            Some('N') if self.word(i, "NaN") => Err(Fail::Python),
            Some('I') if self.word(i, "Infinity") => Err(Fail::Python),
            Some('-') if self.word(i + 1, "Infinity") => Err(Fail::Python),
            Some(_) => self.number(i),
        }
    }

    /// `_match_number_unicode`.
    fn number(&self, start: usize) -> Result<usize, Fail> {
        let digit = |i: usize| self.at(i).is_some_and(|c| c.is_ascii_digit());
        let mut i = start;
        if self.at(i) == Some('-') {
            i += 1;
        }
        match self.at(i) {
            Some('1'..='9') => {
                while digit(i) {
                    i += 1;
                }
            }
            Some('0') => i += 1,
            _ => return Err(Fail::Stop(start)),
        }
        if self.at(i) == Some('.') && digit(i + 1) {
            i += 1;
            while digit(i) {
                i += 1;
            }
        }
        if matches!(self.at(i), Some('e' | 'E')) {
            let mut j = i + 1;
            if matches!(self.at(j), Some('+' | '-')) {
                j += 1;
            }
            if digit(j) {
                while digit(j) {
                    j += 1;
                }
                i = j;
            }
        }
        Ok(i)
    }

    /// `_parse_object_unicode`, from just after `{`.
    fn object(&mut self, i: usize) -> Result<usize, Fail> {
        let mut i = self.ws(i);
        if self.at(i) == Some('}') {
            return Ok(i + 1);
        }
        loop {
            if self.at(i) != Some('"') {
                return Err(Fail::Msg("Expecting property name enclosed in double quotes", i));
            }
            i = self.ws(self.string(i + 1)?);
            if self.at(i) != Some(':') {
                return Err(Fail::Msg("Expecting ':' delimiter", i));
            }
            let start = self.ws(i + 1);
            let end = self.value(start)?;
            i = self.ws(end);
            match self.at(i) {
                Some('}') => return Ok(i + 1),
                Some(',') => i = self.ws(i + 1),
                _ => return Err(Fail::Msg("Expecting ',' delimiter", i)),
            }
        }
    }

    /// `_parse_array_unicode`, from just after `[`.
    fn array(&mut self, i: usize) -> Result<usize, Fail> {
        let mut i = self.ws(i);
        if self.at(i) == Some(']') {
            return Ok(i + 1);
        }
        loop {
            let end = self.value(i)?;
            i = self.ws(end);
            match self.at(i) {
                Some(']') => return Ok(i + 1),
                Some(',') => i = self.ws(i + 1),
                _ => return Err(Fail::Msg("Expecting ',' delimiter", i)),
            }
        }
    }

    /// `scanstring_unicode` (strict), from just after the opening quote.
    fn string(&self, mut end: usize) -> Result<usize, Fail> {
        let begin = end - 1;
        let hex = |i: usize| self.at(i).and_then(|c| c.to_digit(16));
        loop {
            let mut next = end;
            let c = loop {
                match self.at(next) {
                    None => return Err(Fail::Msg("Unterminated string starting at", begin)),
                    Some(c @ ('"' | '\\')) => break c,
                    Some(c) if (c as u32) <= 0x1f => return Err(Fail::Msg("Invalid control character at", next)),
                    Some(_) => next += 1,
                }
            };
            next += 1;
            if c == '"' {
                return Ok(next);
            }
            match self.at(next) {
                None => return Err(Fail::Msg("Unterminated string starting at", begin)),
                Some('u') => {
                    next += 1;
                    end = next + 4;
                    if end >= self.s.len() {
                        return Err(Fail::Msg("Invalid \\uXXXX escape", next - 1));
                    }
                    let mut code = 0;
                    for k in next..end {
                        code = code * 16 + hex(k).ok_or(Fail::Msg("Invalid \\uXXXX escape", end - 5))?;
                    }
                    if (0xd800..0xdc00).contains(&code)
                        && end + 6 < self.s.len()
                        && self.at(end) == Some('\\')
                        && self.at(end + 1) == Some('u')
                    {
                        let mut low = 0;
                        for k in end + 2..end + 6 {
                            low = low * 16 + hex(k).ok_or(Fail::Msg("Invalid \\uXXXX escape", end + 1))?;
                        }
                        if (0xdc00..0xe000).contains(&low) {
                            end += 6;
                        } else {
                            return Err(Fail::Python); // a lone surrogate, which serde refuses
                        }
                    } else if (0xd800..0xe000).contains(&code) {
                        return Err(Fail::Python);
                    }
                }
                Some('"' | '\\' | '/' | 'b' | 'f' | 'n' | 'r' | 't') => end = next + 1,
                Some(_) => return Err(Fail::Msg("Invalid \\escape", next - 1)),
            }
        }
    }
}

/// `_parse_status_error_response`: `Error code: N`, then ` - <message>` from a JSON body's error message.
fn status_message(code: u16, bytes: &[u8]) -> String {
    let text = String::from_utf8_lossy(bytes);
    let mut msg = format!("Error code: {code}");
    if let Ok(body) = serde_json::from_str::<V>(text.trim_matches(super::py_space)) {
        let error = if body.is_object() { body.get("error").unwrap_or(&body) } else { &V::Null };
        if let Some(m) = error.get("message").and_then(V::as_str).filter(|m| !m.is_empty()) {
            msg += &format!(" - {m}");
        }
    }
    msg
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::TcpListener;
    use std::sync::{Arc, Mutex};

    #[test]
    fn json_errors_read_as_python_raises_them() {
        // `str(exc)` of `json.loads(bytes)`, Python 3.11 and 3.12 (3.13 words a trailing comma differently).
        let cases: [(&[u8], &str); 27] = [
            (b"", "Expecting value: line 1 column 1 (char 0)"),
            (b"not json", "Expecting value: line 1 column 1 (char 0)"),
            (b"{", "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"),
            (b"[", "Expecting value: line 1 column 2 (char 1)"),
            (b"{\"a\": }", "Expecting value: line 1 column 7 (char 6)"),
            (b"{\"a\" 1}", "Expecting ':' delimiter: line 1 column 6 (char 5)"),
            (b"{\"a\": 1 \"b\": 2}", "Expecting ',' delimiter: line 1 column 9 (char 8)"),
            (b"[1 2]", "Expecting ',' delimiter: line 1 column 4 (char 3)"),
            (b"{\"choices\": [}", "Expecting value: line 1 column 14 (char 13)"),
            (b"\"abc", "Unterminated string starting at: line 1 column 1 (char 0)"),
            (b"\"a\\qb\"", "Invalid \\escape: line 1 column 3 (char 2)"),
            (b"\"a\\u12\"", "Invalid \\uXXXX escape: line 1 column 4 (char 3)"),
            (b"\"a\\u12g4\"", "Invalid \\uXXXX escape: line 1 column 4 (char 3)"),
            (b"\"\x01\"", "Invalid control character at: line 1 column 2 (char 1)"),
            (b"01", "Extra data: line 1 column 2 (char 1)"),
            (b"1.", "Extra data: line 1 column 2 (char 1)"),
            (b"-", "Expecting value: line 1 column 1 (char 0)"),
            (b"tru", "Expecting value: line 1 column 1 (char 0)"),
            (b"{\"a\":1}x", "Extra data: line 1 column 8 (char 7)"),
            (b"\xff", "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"),
            (b"\xe4A", "'utf-8' codec can't decode byte 0xe4 in position 0: invalid continuation byte"),
            (b"\xf0\x9fA", "'utf-8' codec can't decode bytes in position 0-1: invalid continuation byte"),
            (b"\xe4\xb8", "'utf-8' codec can't decode bytes in position 0-1: unexpected end of data"),
            (b"{\"a\":\n  [1,\n   x]}", "Expecting value: line 3 column 4 (char 15)"),
            (b"\"\\ud800\\u12x4\"", "Invalid \\uXXXX escape: line 1 column 9 (char 8)"),
            (b"\xef\xbb\xbf{", "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"),
            (b"  \n  ", "Expecting value: line 2 column 3 (char 5)"),
        ];
        for (body, text) in cases {
            assert_eq!(py_json_error(body).as_deref(), Some(text), "{:?}", String::from_utf8_lossy(body));
        }
        // Python reads these (or reads them otherwise): no Python error to copy.
        for body in [&b"NaN"[..], b"[-Infinity]", b"\"\\ud800\"", b"{\"a\": 1}", b"\xff\xfe{\x00"] {
            assert_eq!(py_json_error(body), None, "{:?}", String::from_utf8_lossy(body));
        }
    }

    #[test]
    fn python_lines_and_values() {
        assert_eq!(splitlines("a\r\nb\rc\u{2028}d\n"), ["a", "b", "c", "d"]);
        assert_eq!(splitlines(""), Vec::<&str>::new());
        assert_eq!(splitlines("a\n\nb"), ["a", "", "b"]);
        assert_eq!(endpoint("http://h/v1"), "http://h/v1/chat/completions");
        assert_eq!(endpoint("http://h/v1/"), "http://h/v1/chat/completions");
        for (data, want) in [
            (json!({"choices": [{"message": {"content": "x"}}]}), Ok("x".to_owned())),
            (json!({"choices": [{"message": {"content": null}}]}), Ok(String::new())),
            (json!({"choices": [{"message": {"content": {}}}]}), Ok(String::new())),
            (json!({"choices": [{"message": {}}]}), Ok(String::new())),
            (json!({"choices": []}), Err("list index out of range".to_owned())),
            (json!({}), Err("'NoneType' object is not subscriptable".to_owned())),
            (json!({"choices": {}}), Err("0".to_owned())),
            (json!({"choices": [1]}), Err("'int' object has no attribute 'message'".to_owned())),
            (json!({"choices": [{}]}), Err("'NoneType' object has no attribute 'content'".to_owned())),
            (json!({"choices": [{"message": "hi"}]}), Err("'str' object has no attribute 'content'".to_owned())),
            (json!({"choices": [{"message": {"content": 1.5}}]}), Err("'float' object has no attribute 'strip'".to_owned())),
            (json!({"choices": [{"message": {"content": ["a"]}}]}), Err("'list' object has no attribute 'strip'".to_owned())),
            (json!([1]), Err("'list' object has no attribute 'choices'".to_owned())),
            (json!(null), Err("'NoneType' object has no attribute 'choices'".to_owned())),
        ] {
            assert_eq!(content(&data), want, "{data}");
        }
        assert_eq!(status_message(400, br#"{"error": {"message": "bad"}}"#), "Error code: 400 - bad");
        assert_eq!(status_message(400, br#" {"message": "top"} "#), "Error code: 400 - top");
        assert_eq!(status_message(400, br#"{"error": "flat"}"#), "Error code: 400");
        assert_eq!(status_message(500, b"oops"), "Error code: 500");
    }

    #[test]
    fn retry_delays_follow_the_openai_client() {
        for n in 0..5 {
            let want = (0.5 * 2f64.powi(n)).min(8.0);
            let d = retry_delay(n as u32, None).as_secs_f64();
            assert!(d <= want && d >= want * 0.75, "{n}: {d}");
        }
        assert_eq!(retry_delay(0, Some(3.0)), Duration::from_secs(3));
        assert!(retry_delay(0, Some(121.0)) < Duration::from_secs(1));
        let mut h = ureq::http::HeaderMap::new();
        h.insert("retry-after-ms", "1500".parse().unwrap());
        assert_eq!(retry_after(&h), Some(1.5));
        assert!(should_retry(503, &h, Some(1.5)) && !should_retry(503, &h, Some(121.0)) && !should_retry(400, &h, None));
        h.insert("x-should-retry", "true".parse().unwrap());
        assert!(should_retry(400, &h, None));
        h.insert("x-should-retry", "false".parse().unwrap());
        assert!(!should_retry(500, &h, None));
    }

    /// A caption server that answers each connection with the next of `answers` (or never answers, for `None`), and
    /// keeps the request bodies.
    fn server(answers: Vec<Option<&'static str>>) -> (String, Arc<Mutex<Vec<String>>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/v1", listener.local_addr().unwrap());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let kept = seen.clone();
        std::thread::spawn(move || {
            for (stream, answer) in listener.incoming().zip(answers) {
                let mut stream = stream.unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut len = 0;
                let mut head = String::new();
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    if let Some(v) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        len = v.trim().parse().unwrap();
                    }
                    head += &line;
                    if line == "\r\n" {
                        break;
                    }
                }
                let mut body = vec![0; len];
                reader.read_exact(&mut body).unwrap();
                kept.lock().unwrap().push(head + &String::from_utf8(body).unwrap());
                match answer {
                    Some(a) => stream.write_all(a.as_bytes()).unwrap(),
                    // Hold the connection open without answering, and take the next one.
                    None => drop(std::thread::spawn(move || {
                        std::thread::sleep(Duration::from_secs(2));
                        drop(stream)
                    })),
                }
            }
        });
        (url, seen)
    }

    fn reply(code: &str, body: &str) -> String {
        format!("HTTP/1.1 {code}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len())
    }

    #[test]
    fn captions_retry_and_fail_as_python_does() {
        let dir = tempfile::tempdir().unwrap();
        let img = dir.path().join("fig_001.png");
        std::fs::write(&img, b"\x89PNG").unwrap();
        let ok = reply("200 OK", r#"{"choices": [{"message": {"content": " one\r\ntwo \n"}}]}"#).leak();
        let busy = reply("503 Service Unavailable", r#"{"error": {"message": "busy"}}"#).leak();
        let (url, seen) = server(vec![Some(busy), Some(ok)]);
        let c = Captioner { url: &url, model: "m" };
        assert_eq!(c.figure_with(&img, 2, "Cap", TIMEOUT).unwrap(), "> [figure caption — m, unverified, p.2]\n> one\n> two");
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 2);
        assert!(seen[1].starts_with("POST /v1/chat/completions HTTP/1.1\r\n"));
        assert!(seen[1].contains("authorization: Bearer none\r\n") || seen[1].contains("Authorization: Bearer none\r\n"));
        let body: V = serde_json::from_str(&seen[1][seen[1].find("\r\n\r\n").unwrap() + 4..]).unwrap();
        assert_eq!(body["model"], "m");
        assert_eq!(body["max_tokens"], 2048);
        assert_eq!(body["temperature"], 0.0);
        let prompt = body["messages"][0]["content"][0]["text"].as_str().unwrap();
        assert!(prompt.ends_with("clearly legible.\nOriginal document caption: Cap\nSource page: p.2"));
        assert_eq!(body["messages"][0]["content"][1]["image_url"]["url"], "data:image/png;base64,iVBORw==");

        // Three 5xx answers: two retries, then the client's error.
        let (url, seen) = server(vec![Some(busy); 3]);
        let c = Captioner { url: &url, model: "m" };
        assert_eq!(c.figure_with(&img, 0, "", TIMEOUT).unwrap_err(), "Error code: 503 - busy");
        assert_eq!(seen.lock().unwrap().len(), 3);
        // A 4xx answer is not retried.
        let bad = reply("400 Bad Request", r#"{"error": {"message": "no image"}}"#).leak();
        let (url, seen) = server(vec![Some(bad)]);
        let c = Captioner { url: &url, model: "m" };
        assert_eq!(c.figure_with(&img, 0, "", TIMEOUT).unwrap_err(), "Error code: 400 - no image");
        assert_eq!(seen.lock().unwrap().len(), 1);
        // A server that never answers times out on every attempt.
        let (url, seen) = server(vec![None; 3]);
        let c = Captioner { url: &url, model: "m" };
        assert_eq!(c.figure_with(&img, 0, "", Duration::from_millis(300)).unwrap_err(), "Request timed out.");
        assert_eq!(seen.lock().unwrap().len(), 3);
        // Nothing listening.
        let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        let url = format!("http://127.0.0.1:{port}/v1");
        let c = Captioner { url: &url, model: "m" };
        assert_eq!(c.figure_with(&img, 0, "", TIMEOUT).unwrap_err(), "Connection error.");
    }
}
