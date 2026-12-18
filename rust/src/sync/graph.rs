//! Microsoft Graph for the SharePoint sync: delegated device-code sign-in with a private, rotated refresh token,
//! JSON requests and streamed downloads. Tokens never appear in messages, arguments or logs.
//!
//! `DOCRAG_GRAPH_URL` and `DOCRAG_LOGIN_URL` replace the Graph and sign-in addresses; tests point them at a fake
//! server on 127.0.0.1.

use crate::writer::fs::Shown;
use super::{atomic_write_private, lock, py_dumps};
use base64::Engine as _;
use serde_json::Value;
use std::io::{Read, Write};
use std::path::Path;
use std::time::Duration;

pub fn graph_base() -> String {
    std::env::var("DOCRAG_GRAPH_URL").unwrap_or_else(|_| "https://graph.microsoft.com/v1.0".into())
}

fn login_base(tenant_id: &str) -> String {
    let host = std::env::var("DOCRAG_LOGIN_URL").unwrap_or_else(|_| "https://login.microsoftonline.com".into());
    format!("{host}/{tenant_id}/oauth2/v2.0")
}

pub fn share_id(url: &str) -> String {
    "u!".to_string() + &base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(url.as_bytes())
}

fn agent(timeout_s: u64) -> ureq::Agent {
    ureq::Agent::config_builder()
        .http_status_as_error(false)
        .timeout_global(Some(Duration::from_secs(timeout_s)))
        .build()
        .into()
}

fn sent(result: Result<ureq::http::Response<ureq::Body>, ureq::Error>) -> Result<ureq::http::Response<ureq::Body>, String> {
    let response = result.map_err(|e| format!("Cannot reach Microsoft Graph. Check the network and retry. {e}"))?;
    let code = response.status().as_u16();
    if code >= 400 {
        return Err(format!("Microsoft Graph answered HTTP {code}. Check Graph access and retry."));
    }
    Ok(response)
}

pub fn graph_json(url: &str, token: &str) -> Result<Value, String> {
    let mut response = sent(
        agent(60)
            .get(url)
            .header("Authorization", format!("Bearer {token}"))
            .header("Accept", "application/json")
            .call(),
    )?;
    let mut body = Vec::new();
    response.body_mut().as_reader().read_to_end(&mut body)
        .map_err(|e| format!("Unreadable answer from Microsoft Graph. Retry the sync. {e}"))?;
    parse(&body).map_err(|e| format!("Unreadable answer from Microsoft Graph. Retry the sync. {e}"))
}

/// A Graph answer as Python's `json.loads` reads it, which accepts a lone surrogate escape (`"\udcff"`): each is
/// read as the stand-in `LONE_SURROGATES` gives it, so only the item it names is refused, as 0.4 refused it.
fn parse(body: &[u8]) -> serde_json::Result<Value> {
    serde_json::from_slice(body).or_else(|e| match with_lone_surrogates(body) {
        Some(fixed) => serde_json::from_slice(&fixed),
        None => Err(e),
    })
}

/// No Rust string holds a lone surrogate (U+D800..U+DFFF), which a Python string can: one stands in as the code
/// point `LONE_SURROGATES + (surrogate - 0xD800)`, the last 2048 of Supplementary Private Use Area-B.
pub const LONE_SURROGATES: u32 = 0x10F800;

/// The lone surrogate `c` stands in for, if any.
pub fn lone_surrogate(c: char) -> Option<u32> {
    (c as u32).checked_sub(LONE_SURROGATES).map(|offset| 0xD800 + offset)
}

/// The JSON text with each lone surrogate escape replaced by its stand-in. `None` when there is none, or when the
/// text already holds a stand-in code point (it could not be told apart).
fn with_lone_surrogates(body: &[u8]) -> Option<Vec<u8>> {
    let hex = |at: usize| -> Option<u32> {
        let digits = body.get(at..at + 4)?;
        u32::from_str_radix(std::str::from_utf8(digits).ok()?, 16).ok().filter(|_| digits.iter().all(u8::is_ascii_hexdigit))
    };
    let escape = |at: usize| -> Option<u32> { (body.get(at..at + 2)? == b"\\u").then(|| hex(at + 2)).flatten() };
    if body.windows(3).any(|w| w[0] == 0xF4 && w[1] == 0x8F && (0xA0..=0xBF).contains(&w[2])) {
        return None; // a stand-in written as UTF-8
    }
    let (mut out, mut i, mut changed) = (Vec::with_capacity(body.len()), 0, false);
    while i < body.len() {
        if body[i] != b'\\' {
            out.push(body[i]);
            i += 1;
            continue;
        }
        match escape(i) {
            Some(high @ 0xD800..=0xDBFF) if matches!(escape(i + 6), Some(0xDC00..=0xDFFF)) => {
                if high >= 0xDBFE {
                    return None; // a stand-in written as a surrogate pair
                }
                out.extend_from_slice(&body[i..i + 12]);
                i += 12;
            }
            Some(lone @ 0xD800..=0xDFFF) => {
                let stand_in = char::from_u32(LONE_SURROGATES + lone - 0xD800)?;
                out.extend_from_slice(stand_in.encode_utf8(&mut [0; 4]).as_bytes());
                changed = true;
                i += 6;
            }
            _ => {
                out.extend_from_slice(body.get(i..i + 2).unwrap_or(&body[i..]));
                i += 2;
            }
        }
    }
    changed.then_some(out)
}

/// Stream one file to `dest` in 1 MiB pieces; a short body is an error.
pub fn graph_download(url: &str, token: &str, dest: &Path) -> Result<(), String> {
    let mut response = sent(agent(300).get(url).header("Authorization", format!("Bearer {token}")).call())?;
    let expected = response
        .headers()
        .get("content-length")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse::<u64>().ok());
    let mut file = std::fs::File::create(dest).map_err(|e| format!("Cannot write {}. Check free space and retry. {e}", dest.shown()))?;
    let mut reader = response.body_mut().as_reader();
    let mut buf = vec![0u8; 1024 * 1024];
    let mut written = 0u64;
    loop {
        let n = reader.read(&mut buf).map_err(|e| format!("Incomplete SharePoint download. Retry the sync. {e}"))?;
        if n == 0 {
            break;
        }
        file.write_all(&buf[..n]).map_err(|e| format!("Cannot write {}. Check free space and retry. {e}", dest.shown()))?;
        written += n as u64;
    }
    if expected.is_some_and(|len| len != written) {
        return Err("Incomplete SharePoint download. Retry the sync.".into());
    }
    Ok(())
}

/// POST a form to the sign-in service: the JSON answer, or the JSON error of a 4xx answer.
fn token_post(url: &str, form: &[(&str, &str)]) -> Result<Result<Value, Value>, String> {
    let mut response = agent(30)
        .post(url)
        .send_form(form.iter().copied())
        .map_err(|e| format!("Cannot reach the Microsoft sign-in service. Check the network and retry. {e}"))?;
    let code = response.status().as_u16();
    let body: Value = serde_json::from_reader(response.body_mut().as_reader()).unwrap_or_default();
    Ok(if code < 400 { Ok(body) } else { Err(body) })
}

/// Serialize refreshes and atomically rotate a private, application-specific credential.
pub fn device_code_login(tenant_id: &str, client_id: &str, state_dir: &Path) -> Result<String, String> {
    let key = crate::store::sha256_hex(py_dumps(&serde_json::json!([tenant_id, client_id]), None, false).as_bytes());
    let _lock = lock(&state_dir.join(".sharepoint_tokens.lock"))?;
    let cache = state_dir.join(format!(".sharepoint_tokens-{key}"));
    let base = login_base(tenant_id);
    let tokens = if cache.exists() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&cache, std::fs::Permissions::from_mode(0o600));
        }
        let refresh = std::fs::read_to_string(&cache).map_err(|e| format!("Cannot read {}. Check permissions and retry. {e}", cache.shown()))?;
        let form = [("grant_type", "refresh_token"), ("client_id", client_id), ("refresh_token", refresh.as_str())];
        match token_post(&format!("{base}/token"), &form) {
            Ok(Ok(tokens)) => tokens,
            Ok(Err(error)) if error["error"] == "invalid_grant" => {
                return Err(format!("SharePoint authorization expired. Remove {} and sign in again interactively.", cache.shown()))
            }
            _ => return Err("Cannot refresh SharePoint access. Check the Entra application and retry.".into()),
        }
    } else {
        let tokens = interactive_login(&base, client_id)?;
        if tokens["refresh_token"].as_str().is_none_or(|t| t.is_empty()) {
            return Err("No refresh token issued. Check offline_access and sign in again.".into());
        }
        tokens
    };
    let Some(access) = tokens["access_token"].as_str().filter(|t| !t.is_empty()) else {
        return Err("No SharePoint access token issued. Check the app permissions and retry.".into());
    };
    if let Some(refresh) = tokens["refresh_token"].as_str().filter(|t| !t.is_empty()) {
        atomic_write_private(&cache, refresh.as_bytes())?;
    }
    Ok(access.to_string())
}

/// Delegated device-code sign-in by the uploader. Least privilege: Sites.Selected, granted per site.
fn interactive_login(base: &str, client_id: &str) -> Result<Value, String> {
    let form = [("client_id", client_id), ("scope", "Sites.Selected offline_access")];
    let dc = token_post(&format!("{base}/devicecode"), &form)?
        .map_err(|_| "SharePoint sign-in failed. Check app permissions and retry.".to_string())?;
    match dc["message"].as_str().filter(|m| !m.is_empty()) {
        Some(message) => eprintln!("{message}"),
        None => eprintln!("Open {} and enter {}", dc["verification_uri"].as_str().unwrap_or(""), dc["user_code"].as_str().unwrap_or("")),
    }
    let interval = dc["interval"].as_u64().or_else(|| dc["interval"].as_str().and_then(|s| s.parse().ok())).unwrap_or(5);
    let device = dc["device_code"].as_str().ok_or("SharePoint sign-in failed. Check app permissions and retry.")?;
    loop {
        std::thread::sleep(Duration::from_secs(interval));
        if crate::writer::stop::stopping() {
            return Err(super::INTERRUPTED.into()); // a signal ends the wait for the sign-in
        }
        let form = [
            ("grant_type", "urn:ietf:params:oauth:grant-type:device_code"),
            ("client_id", client_id),
            ("device_code", device),
        ];
        match token_post(&format!("{base}/token"), &form)? {
            Ok(tokens) => return Ok(tokens),
            Err(error) if error["error"] == "authorization_pending" || error["error"] == "slow_down" => continue,
            Err(_) => return Err("SharePoint sign-in failed. Check app permissions and retry.".into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_lone_surrogate_is_read_as_its_stand_in() {
        let value = parse(br#"{"name": "bad\udcff.md", "pair": "\ud83d\ude00", "slash": "\\udcff"}"#).unwrap();
        let name = value["name"].as_str().unwrap();
        assert_eq!(name.chars().filter_map(lone_surrogate).collect::<Vec<_>>(), vec![0xdcff]);
        assert_eq!(value["pair"], "\u{1F600}"); // a valid pair is the character it encodes
        assert_eq!(value["slash"], "\\udcff"); // an escaped backslash, then plain text
        assert_eq!(super::super::py_dumps(&value["name"], None, false), r#""bad\udcff.md""#);
        // A stand-in code point already in the answer could not be told apart: the answer is refused.
        assert!(parse("{\"a\": \"\\udcff\", \"b\": \"\u{10F900}\"}".as_bytes()).is_err());
        assert!(parse(br#"{"a": "\udcff", "b": "\udbfe\udd00"}"#).is_err());
        assert!(parse(br#"{"a": "\udcff"#).is_err());
    }
}
