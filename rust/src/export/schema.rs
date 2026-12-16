//! What pydantic checks when docling-core reads DoclingDocument JSON (`DoclingDocument.model_validate`, which the
//! Python writer runs on docmill's output), so the Rust writer refuses the documents Python refuses and reads the
//! values Python reads.
//!
//! The structure comes from docling-core's own JSON schema, in `docling_core.json` (written by
//! `scripts/docling_core_schema.py`; `tests/test_export_rust.py` fails while it is out of date): every item type's
//! fields and types, required fields, unknown fields on items (`extra="forbid"`), literals and enums, patterns,
//! bounds, list lengths, URLs and unions. A value pydantic converts in lax mode (a number written as text, `3.0`
//! for 3, `1` or `"yes"` for true) is converted the same way, in place. The validators the schema cannot express
//! follow docling-core's code, each named where it is checked. `check::document` then checks references, tables
//! and the tree, as docling-core's model validators do.
//!
//! The reason is pydantic's for the first failure found, with its location and type
//! (`texts.3.text: Field required [type=missing]`); pydantic lists every failure, and names the union member in the
//! location (`texts.3.TextItem.text`).
use serde_json::{Map, Value as V};
use std::sync::OnceLock;

struct Asset {
    schema: V,
    image_mimetypes: Vec<String>,
    origin_mimetypes: Vec<String>,
    media_mimetypes: Vec<String>,
}

fn asset() -> &'static Asset {
    static ASSET: OnceLock<Asset> = OnceLock::new();
    ASSET.get_or_init(|| {
        let mut all: V = serde_json::from_str(include_str!("docling_core.json")).expect("docling_core.json is JSON");
        let list = |v: &mut V| -> Vec<String> { serde_json::from_value(v.take()).expect("a list of strings") };
        Asset {
            image_mimetypes: list(&mut all["image_mimetypes"]),
            origin_mimetypes: list(&mut all["origin_mimetypes"]),
            media_mimetypes: list(&mut all["media_mimetypes"]),
            schema: all["schema"].take(),
        }
    })
}

/// One pydantic error: where, what, and its error type.
struct Fail {
    loc: Vec<String>,
    msg: String,
    kind: &'static str,
}

type R = Result<(), Fail>;

/// The kind of a failure Python raises as a TypeError, KeyError or AttributeError rather than a ValidationError.
const RAW: &str = "raw";

/// docling-core's schema version (`CURRENT_VERSION`): a document of the same major and an older or equal minor is read.
pub const CURRENT: (u64, u64, &str) = (1, 13, "1.13.0");

/// Validate `doc` as `DoclingDocument.model_validate` does, converting what pydantic converts.
pub fn validate(doc: &mut V) -> Result<(), String> {
    let schema = &asset().schema;
    let mut check = Check { defs: schema["$defs"].as_object().expect("$defs"), loc: Vec::new() };
    check.value(schema, doc, false).map_err(|f| {
        let loc = if f.loc.is_empty() { String::new() } else { format!("{}: ", f.loc.join(".")) };
        // What a validator raises other than a ValueError reaches the caller as it is, without pydantic's wrapping.
        if f.kind == RAW {
            return format!("The document is not valid DoclingDocument JSON. {}", f.msg);
        }
        format!("The document is not valid DoclingDocument JSON. {loc}{} [type={}]", f.msg, f.kind)
    })?;
    // `check_version_is_compatible`, a field validator on `version`.
    let version = doc["version"].as_str().unwrap_or(CURRENT.2);
    let mut parts = version.split('.').map(|p| p.parse::<u64>().ok());
    match (parts.next().flatten(), parts.next().flatten()) {
        (Some(major), Some(minor)) if major == CURRENT.0 && minor <= CURRENT.1 => Ok(()),
        _ => Err(format!("Doc version {version} incompatible with SDK schema version {}", CURRENT.2)),
    }
}

struct Check<'s> {
    defs: &'s Map<String, V>,
    loc: Vec<String>,
}

fn kind_of(v: &V) -> &'static str {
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

/// pydantic's lax integer from text: digits with an optional sign, or a decimal number with no fraction (`3.0`).
fn int_text(s: &str) -> Option<V> {
    let s = s.trim();
    let digits = |t: &str| !t.is_empty() && t.bytes().all(|b| b.is_ascii_digit());
    let unsigned = s.strip_prefix(['+', '-']).unwrap_or(s);
    let (whole, fraction) = unsigned.split_once('.').unwrap_or((unsigned, ""));
    if !digits(whole) || !fraction.bytes().all(|b| b == b'0') {
        return None;
    }
    let text = if s.starts_with('-') { format!("-{whole}") } else { whole.to_owned() };
    text.parse::<i64>().ok().map(V::from).or_else(|| text.parse::<u64>().ok().map(V::from))
}

impl Check<'_> {
    fn fail(&self, kind: &'static str, msg: impl Into<String>) -> R {
        Err(Fail { loc: self.loc.clone(), msg: msg.into(), kind })
    }

    fn at<T>(&mut self, key: impl Into<String>, f: impl FnOnce(&mut Self) -> T) -> T {
        self.loc.push(key.into());
        let out = f(self);
        self.loc.pop();
        out
    }

    /// Check `v` against schema node `s`. `strict` is pydantic's first pass over a union: no conversions.
    fn value(&mut self, s: &V, v: &mut V, strict: bool) -> R {
        if let Some(name) = s["$ref"].as_str().and_then(|r| r.strip_prefix("#/$defs/")) {
            let defs = self.defs;
            let def = &defs[name];
            self.before(name, v)?;
            self.value(def, v, strict)?;
            return self.after(name, def, v);
        }
        if let Some(members) = s["anyOf"].as_array() {
            return self.union(members, v, strict);
        }
        if let (Some(members), Some(tag)) = (s["oneOf"].as_array(), s["discriminator"]["propertyName"].as_str()) {
            let mapping = &s["discriminator"]["mapping"];
            // A tag that is not text is shown as Python shows it (`None`, `7`), and matches nothing.
            let found = match v.get(tag) {
                None => return self.fail("union_tag_not_found", format!("Unable to extract tag using discriminator '{tag}'")),
                Some(V::String(t)) => t.clone(),
                Some(V::Null) => "None".into(),
                Some(V::Bool(b)) => if *b { "True" } else { "False" }.into(),
                Some(other) => other.to_string().replace('"', "'"),
            };
            let Some(target) = mapping[&found].as_str() else {
                let expected: Vec<String> = mapping.as_object().into_iter().flatten().map(|(k, _)| format!("'{k}'")).collect();
                return self.fail("union_tag_invalid", format!(
                    "Input tag '{found}' found using '{tag}' does not match any of the expected tags: {}",
                    expected.join(", ")));
            };
            let member = members.iter().find(|m| m["$ref"] == target).unwrap_or(&V::Null);
            return self.at(found, |c| c.value(member, v, strict));
        }
        if let Some(want) = s.get("const") {
            if v != want {
                return self.fail("literal_error", format!("Input should be {}", quoted(want)));
            }
            return Ok(());
        }
        if let Some(options) = s["enum"].as_array() {
            if !options.contains(v) {
                let names: Vec<String> = options.iter().map(quoted).collect();
                let (last, rest) = names.split_last().map_or(("", &[][..]), |(l, r)| (l.as_str(), r));
                let listed = if rest.is_empty() { last.to_owned() } else { format!("{} or {last}", rest.join(", ")) };
                // An Enum class carries its docstring; a `Literal[...]` does not.
                let kind = if s["description"].is_string() { "enum" } else { "literal_error" };
                return self.fail(kind, format!("Input should be {listed}"));
            }
            return Ok(());
        }
        match s["type"].as_str() {
            Some("object") => self.object(s, v, strict),
            Some("array") => self.array(s, v, strict),
            Some("string") => self.string(s, v),
            Some("integer") => self.number(s, v, strict, true),
            Some("number") => self.number(s, v, strict, false),
            Some("boolean") => self.boolean(v, strict),
            Some("null") if v.is_null() => Ok(()),
            Some("null") => self.fail("none_required", "Input should be None"),
            _ => Ok(()),
        }
    }

    /// pydantic's smart union: the first member that takes the value unchanged, else the first that takes it with
    /// conversions. The reported failure is the one that got furthest; pydantic reports them all.
    fn union(&mut self, members: &[V], v: &mut V, strict: bool) -> R {
        let mut best: Option<Fail> = None;
        let mut keep = |f: Fail| {
            if best.as_ref().is_none_or(|b| f.loc.len() > b.loc.len()) {
                best = Some(f);
            }
        };
        // Each try works on a copy: a member that fails must not leave the value changed for the next one.
        for m in members {
            let mut copy = v.clone();
            match self.value(m, &mut copy, true) {
                Ok(()) => {
                    *v = copy;
                    return Ok(());
                }
                // pydantic reports the lax pass's errors when there is one.
                Err(f) if strict => keep(f),
                Err(_) => {}
            }
        }
        if !strict {
            for m in members {
                let mut copy = v.clone();
                match self.value(m, &mut copy, false) {
                    Ok(()) => {
                        *v = copy;
                        return Ok(());
                    }
                    Err(f) => keep(f),
                }
            }
        }
        Err(best.unwrap_or(Fail { loc: self.loc.clone(), msg: "Input matches no union member".into(), kind: "union" }))
    }

    fn object(&mut self, s: &V, v: &mut V, strict: bool) -> R {
        let title = s["title"].as_str().unwrap_or("object");
        let Some(map) = v.as_object_mut() else {
            if s["additionalProperties"].is_object() {
                return self.fail("dict_type", "Input should be a valid dictionary");
            }
            return self.fail("model_type", format!("Input should be a valid dictionary or instance of {title}"));
        };
        let empty = Map::new();
        let properties = s["properties"].as_object().unwrap_or(&empty);
        for (key, field) in properties {
            if let Some(value) = map.get_mut(key) {
                self.at(key, |c| c.value(field, value, strict))?;
            } else if s["required"].as_array().is_some_and(|r| r.iter().any(|k| k == key)) {
                return self.at(key, |c| c.fail("missing", "Field required"));
            }
        }
        match &s["additionalProperties"] {
            V::Bool(false) => {
                if let Some(extra) = map.keys().find(|k| !properties.contains_key(*k)) {
                    return self.at(extra.clone(), |c| c.fail("extra_forbidden", "Extra inputs are not permitted"));
                }
            }
            // `dict[int, PageItem]`: each key is read as an integer, each value as the schema says.
            extra @ V::Object(_) => {
                let pages = std::mem::take(map);
                for (key, mut value) in pages {
                    let Some(number) = int_text(&key).filter(|_| !strict || key.bytes().all(|b| b.is_ascii_digit()))
                    else {
                        return self.at(key, |c| c.fail("int_parsing",
                            "Input should be a valid integer, unable to parse string as an integer"));
                    };
                    self.at(key, |c| c.value(extra, &mut value, strict))?;
                    // Two keys for the same number (`1`, `01`): the last one wins, as in a Python dict.
                    map.insert(number.to_string(), value);
                }
            }
            // pydantic's default, `extra="ignore"`: unknown fields are dropped.
            V::Null => map.retain(|k, _| properties.contains_key(k)),
            _ => {}
        }
        Ok(())
    }

    fn array(&mut self, s: &V, v: &mut V, strict: bool) -> R {
        let Some(items) = v.as_array_mut() else {
            if s["uniqueItems"] == true {
                return self.fail("value_error", "Value error, values must be a list of strings");
            }
            let what = if s["prefixItems"].is_array() { "tuple" } else { "list" };
            return self.fail(if what == "tuple" { "tuple_type" } else { "list_type" },
                             format!("Input should be a valid {what}"));
        };
        // `ensure_unique_list`, the BeforeValidator of every UniqueList docling-core declares: repeats are dropped.
        if s["uniqueItems"] == true {
            let mut seen: Vec<V> = Vec::new();
            items.retain(|x| !seen.contains(x) && {
                seen.push(x.clone());
                true
            });
        }
        if let Some(prefix) = s["prefixItems"].as_array() {
            for (i, (schema, item)) in prefix.iter().zip(items.iter_mut()).enumerate() {
                self.at(i.to_string(), |c| c.value(schema, item, strict))?;
            }
        } else {
            for (i, item) in items.iter_mut().enumerate() {
                self.at(i.to_string(), |c| c.value(&s["items"], item, strict))?;
            }
        }
        let n = items.len() as u64;
        let what = if s["prefixItems"].is_array() { "Tuple" } else { "List" };
        if let Some(min) = s["minItems"].as_u64().filter(|&m| n < m) {
            let unit = if min == 1 { "item" } else { "items" };
            return self.fail("too_short", format!("{what} should have at least {min} {unit} after validation, not {n}"));
        }
        if let Some(max) = s["maxItems"].as_u64().filter(|&m| n > m) {
            let unit = if max == 1 { "item" } else { "items" };
            return self.fail("too_long", format!("{what} should have at most {max} {unit} after validation, not {n}"));
        }
        Ok(())
    }

    fn string(&mut self, s: &V, v: &V) -> R {
        let Some(text) = v.as_str() else {
            if s["format"] == "uri" {
                return self.fail("url_type", "URL input should be a string or URL");
            }
            return self.fail("string_type", "Input should be a valid string");
        };
        if let Some(pattern) = s["pattern"].as_str() {
            static CACHE: OnceLock<std::sync::Mutex<std::collections::HashMap<String, regex::Regex>>> = OnceLock::new();
            let cache = CACHE.get_or_init(Default::default);
            let mut cache = cache.lock().unwrap_or_else(|e| e.into_inner());
            // docling-core's patterns use Python's named groups, which the `regex` crate reads as `(?P<..>)` too.
            let rx = cache.entry(pattern.to_owned()).or_insert_with(|| regex::Regex::new(pattern).expect("pattern"));
            if !rx.is_match(text) {
                return self.fail("string_pattern_mismatch", format!("String should match pattern '{pattern}'"));
            }
        }
        if let Some(min) = s["minLength"].as_u64().filter(|&m| (text.chars().count() as u64) < m) {
            let unit = if min == 1 { "character" } else { "characters" };
            return self.fail("string_too_short", format!("String should have at least {min} {unit}"));
        }
        // pydantic's AnyUrl parses with the same `url` crate; a `path` takes any text.
        if s["format"] == "uri" && url::Url::parse(text).is_err() {
            return self.fail("url_parsing", "Input should be a valid URL");
        }
        Ok(())
    }

    fn number(&mut self, s: &V, v: &mut V, strict: bool, integer: bool) -> R {
        let converted = match (&*v, integer) {
            (V::Number(n), true) if n.is_i64() || n.is_u64() => None,
            (V::Number(_), false) => None,
            (V::Number(n), true) if !strict => match n.as_f64() {
                Some(f) if f.is_finite() && f.fract() == 0.0 && f.abs() < 9.0e15 => Some(V::from(f as i64)),
                _ => return self.fail("int_from_float", "Input should be a valid integer, got a number with a fractional part"),
            },
            (V::Bool(b), _) if !strict => Some(if integer { V::from(u8::from(*b)) } else { V::from(f64::from(u8::from(*b))) }),
            (V::String(t), true) if !strict => match int_text(t) {
                Some(n) => Some(n),
                None => return self.fail("int_parsing", "Input should be a valid integer, unable to parse string as an integer"),
            },
            (V::String(t), false) if !strict => match t.trim().parse::<f64>().ok().filter(|f| f.is_finite()) {
                Some(f) => Some(V::from(f)),
                None => return self.fail("float_parsing", "Input should be a valid number, unable to parse string as a number"),
            },
            _ if integer => return self.fail("int_type", "Input should be a valid integer"),
            _ => return self.fail("float_type", "Input should be a valid number"),
        };
        if let Some(c) = converted {
            *v = c;
        }
        let x = v.as_f64().unwrap_or(0.0);
        let show = |b: &V| b.to_string();
        if let Some(min) = s.get("minimum").filter(|m| m.as_f64().is_some_and(|m| x < m)) {
            return self.fail("greater_than_equal", format!("Input should be greater than or equal to {}", show(min)));
        }
        if let Some(max) = s.get("maximum").filter(|m| m.as_f64().is_some_and(|m| x > m)) {
            return self.fail("less_than_equal", format!("Input should be less than or equal to {}", show(max)));
        }
        Ok(())
    }

    fn boolean(&mut self, v: &mut V, strict: bool) -> R {
        let read = match &*v {
            V::Bool(_) => return Ok(()),
            _ if strict => None,
            V::Number(n) => match n.as_f64() {
                Some(0.0) => Some(false),
                Some(1.0) => Some(true),
                _ => None,
            },
            V::String(t) => match t.to_lowercase().as_str() {
                "0" | "off" | "f" | "false" | "n" | "no" => Some(false),
                "1" | "on" | "t" | "true" | "y" | "yes" => Some(true),
                _ => None,
            },
            _ => return self.fail("bool_type", "Input should be a valid boolean"),
        };
        match read {
            Some(b) => {
                *v = V::Bool(b);
                Ok(())
            }
            None => self.fail("bool_parsing", "Input should be a valid boolean"),
        }
    }

    /// The `mode="before"` validators docling-core puts on these models.
    fn before(&mut self, name: &str, v: &mut V) -> R {
        let Some(map) = v.as_object_mut() else { return Ok(()) };
        match name {
            // `TableCell.from_dict_format`: a cell with no text takes its bbox token, else its text cells' tokens.
            "TableCell" | "RichTableCell" if !map.contains_key("text") => {
                let token = match map.get("bbox") {
                    None => V::from(""),
                    Some(V::Object(b)) => b.get("token").cloned().unwrap_or(V::from("")),
                    Some(other) => return self.fail(RAW, format!("'{}' object has no attribute 'get'", kind_of(other))),
                };
                let mut text = match token {
                    V::String(t) => t,
                    other => return self.fail(RAW, format!("object of type '{}' has no len()", kind_of(&other))),
                };
                if text.is_empty() {
                    match map.remove("text_cell_bboxes") {
                        Some(V::Array(cells)) if !cells.is_empty() => {
                            let tokens: Option<Vec<&str>> = cells.iter().map(|c| c["token"].as_str()).collect();
                            match tokens {
                                Some(t) => text = t.join(" "),
                                None => return self.fail(RAW, "Each text cell needs a token as text"),
                            }
                        }
                        None | Some(V::Null) | Some(V::Array(_)) => {}
                        Some(_) => return self.fail(RAW, "text_cell_bboxes must be a list of cells"),
                    }
                }
                map.insert("text".into(), V::String(text));
            }
            // `ListGroup.patch_ordered`: an ordered list is a list.
            "ListGroup" if map.get("label").is_some_and(|l| l == "ordered_list") => {
                map.insert("label".into(), V::from("list"));
            }
            // `DocumentOrigin.parse_hex_string`: a hash given as hex text is its number, cut to 64 bits.
            "DocumentOrigin" => {
                if let Some(V::String(hex)) = map.get("binary_hash") {
                    let digits = hex.trim();
                    let digits = digits.strip_prefix("0x").or_else(|| digits.strip_prefix("0X")).unwrap_or(digits);
                    let digits = digits.replace('_', "");
                    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_hexdigit()) {
                        let msg = format!("Value error, Invalid sha256 hexdigest: {hex}");
                        return self.at("binary_hash", |c| c.fail("value_error", msg));
                    }
                    let low = &digits[digits.len().saturating_sub(16)..];
                    map.insert("binary_hash".into(), V::from(u64::from_str_radix(low, 16).unwrap_or(0)));
                }
            }
            _ => {}
        }
        Ok(())
    }

    /// The `mode="after"` and field validators docling-core puts on these models.
    fn after(&mut self, name: &str, def: &V, v: &V) -> R {
        let value_error = |c: &mut Self, msg: String| c.fail("value_error", format!("Value error, {msg}"));
        let is_one_of = |m: &V, list: &[String]| m.as_str().is_some_and(|m| list.iter().any(|x| x == m));
        match name {
            // `TableCell.check_offset_ranges`.
            "TableCell" | "RichTableCell" => {
                for axis in ["row", "col"] {
                    let start = v[format!("start_{axis}_offset_idx")].as_i64().unwrap_or(0);
                    let end = v[format!("end_{axis}_offset_idx")].as_i64().unwrap_or(0);
                    if end < start {
                        return value_error(self, format!("end_{axis}_offset_idx ({end}) must be greater than or equal to \
                                                          start_{axis}_offset_idx ({start})"));
                    }
                }
            }
            // `ImageRef.validate_mimetype` and `DocumentOrigin.validate_mimetype` (Python's built-in MIME table).
            "ImageRef" if !is_one_of(&v["mimetype"], &asset().image_mimetypes) => {
                let m = v["mimetype"].as_str().unwrap_or_default().to_owned();
                return self.at("mimetype", |c| value_error(c, format!("'{m}' is not a valid MIME type")));
            }
            "DocumentOrigin" if !is_one_of(&v["mimetype"], &asset().origin_mimetypes) => {
                let m = v["mimetype"].as_str().unwrap_or_default().to_owned();
                return self.at("mimetype", |c| value_error(c, format!("'{m}' is not a valid MIME type")));
            }
            // `MediaRef._check_mimetype` and `_check_uri`.
            "MediaRef" => {
                if !is_one_of(&v["mimetype"], &asset().media_mimetypes) {
                    let m = v["mimetype"].as_str().unwrap_or_default().to_owned();
                    return self.at("mimetype", |c| value_error(c, format!("Unsupported media type: '{m}'")));
                }
                if url::Url::parse(v["uri"].as_str().unwrap_or_default()).is_ok_and(|u| u.scheme() == "data") {
                    return self.at("uri", |c| value_error(c, "data: URIs are not supported for media".into()));
                }
            }
            // `TrackItem._check_audio` and `_check_video`.
            "TrackItem" => {
                for (field, article) in [("audio", "an"), ("video", "a")] {
                    let m = v[field]["mimetype"].as_str().unwrap_or_default();
                    if v[field].is_object() && !m.starts_with(&format!("{field}/")) {
                        let msg = format!("Not {article} {field} media type: '{m}'");
                        return self.at(field, |c| value_error(c, msg));
                    }
                }
            }
            // `TrackSource.check_times`.
            "TrackSource" => {
                let (start, end) = (v["start_time"].as_f64(), v["end_time"].as_f64());
                if start.is_none() != end.is_none() {
                    return value_error(self, "A track cue must have both a start and an end time, or neither".into());
                }
                if let (Some(s), Some(e)) = (start, end) {
                    if e < s {
                        return value_error(self, "End time must not be earlier than start time".into());
                    }
                }
            }
            // `GraphData.validate_links`.
            "GraphData" => {
                let ids: Vec<&V> = v["cells"].as_array().into_iter().flatten().map(|c| &c["cell_id"]).collect();
                for link in v["links"].as_array().into_iter().flatten() {
                    for end in ["source_cell_id", "target_cell_id"] {
                        if !ids.contains(&&link[end]) {
                            let msg = format!("Invalid {end} {} in GraphLink", link[end]);
                            return self.at("links", |c| value_error(c, msg));
                        }
                    }
                }
            }
            _ => {}
        }
        // `_ExtraAllowingModel._validate_field_names`: a custom field is named `namespace__name`.
        if def["additionalProperties"] == true {
            let declared = def["properties"].as_object();
            for key in v.as_object().into_iter().flatten().map(|(k, _)| k) {
                if declared.is_some_and(|d| d.contains_key(key)) {
                    continue;
                }
                if !key.split_once("__").is_some_and(|(ns, field)| !ns.is_empty() && !field.is_empty()) {
                    return value_error(self, format!("Custom meta field name must be in format 'namespace__field_name' \
                                                      (e.g. 'my_corp__max_size'): {key}"));
                }
            }
        }
        Ok(())
    }
}

/// How pydantic names an expected literal: `'text'`.
fn quoted(v: &V) -> String {
    match v {
        V::String(s) => format!("'{s}'"),
        other => other.to_string(),
    }
}

/// Checks on hidden `docrag check-docling FILE...`: one JSON line per file, `{"file": ..., "error": null}` or the
/// reason it is refused. `tests/test_export_rust.py` runs it beside `DoclingDocument.model_validate`.
pub fn check_files(files: &[std::path::PathBuf]) -> String {
    let mut out = String::new();
    for file in files {
        let result = std::fs::read(file)
            .map_err(|e| e.to_string())
            .and_then(|b| serde_json::from_slice::<V>(&b).map_err(|e| e.to_string()))
            .and_then(|mut doc| {
                validate(&mut doc)?;
                super::check::document(&doc)
            });
        let line = serde_json::json!({"file": file.to_string_lossy(), "error": result.err()});
        out += &format!("{line}\n");
    }
    out
}
