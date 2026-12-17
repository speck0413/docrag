//! The checks docling-core 2.110 makes on a DoclingDocument, so the Rust exporter refuses what the Python writer
//! refuses (`DoclingDocument.model_validate`, then the references its export resolves), with the same reason.
//!
//! Python's reason is the text of the exception docling-core raises, collapsed to one line: `list index out of
//! range` for a reference past the end of its list, for instance. A pydantic validation error adds the field path
//! and the input around docling-core's own sentence; here that sentence alone is given.
use serde_json::Value as V;
use std::collections::HashSet;

/// docling-core `settings.max_table_cells`: the most rows, columns or grid cells one table may declare.
pub const MAX_TABLE: i128 = 1_000_000;
/// docling-core `settings.max_total_table_cells`: the most grid cells all tables of a document may declare.
pub const MAX_TABLE_CELLS: i128 = 5_000_000;
/// How deep the exporter follows items. docling-core's own walks stop near this depth with a RecursionError.
pub const MAX_DEPTH: usize = 256;
/// The DoclingDocument fields that hold items, in the order docling-core validates them.
const COLLECTIONS: [&str; 9] =
    ["groups", "texts", "pictures", "tables", "key_value_items", "form_items", "field_regions", "field_items", "tracks"];
/// docling-core `_JSON_POINTER_REGEX`, which every reference must match.
const POINTER: &str = r"^#(?:/([\w-]+)(?:/(\d+))?)?$";

pub fn too_deep() -> String {
    format!("The document nests items more than {MAX_DEPTH} levels deep, deeper than docrag can export.")
}

fn array(v: &V) -> &[V] {
    v.as_array().map_or(&[], Vec::as_slice)
}
fn string(v: &V) -> &str {
    v.as_str().unwrap_or_default()
}
/// A table dimension as Python reads it (0 when absent).
fn int(v: &V) -> i128 {
    v.as_i64().map(i128::from).or(v.as_u64().map(i128::from)).unwrap_or(0)
}

/// What docling-core's `RefItem.resolve` returns: an item (with the document field it sits in) or another Python
/// object, named by its type.
#[derive(Clone, Copy)]
pub enum Obj<'a> {
    Item(&'a V, &'static str),
    Other(&'static str),
}

impl<'a> Obj<'a> {
    /// Python's `obj.attr` on what a reference resolved to: an item, or the AttributeError's text.
    pub fn item(self, attr: &str) -> Result<&'a V, String> {
        match self {
            Obj::Item(v, _) => Ok(v),
            Obj::Other(t) => Err(format!("'{t}' object has no attribute '{attr}'")),
        }
    }
    fn is(self, node: &V) -> bool {
        matches!(self, Obj::Item(v, _) if std::ptr::eq(v, node))
    }
}

/// `RefItem.resolve`: `#/texts/3` is `doc.texts[3]`, `#/body` is `doc.body`.
pub fn resolve<'a>(doc: &'a V, cref: &str) -> Result<Obj<'a>, String> {
    let parts: Vec<&str> = cref.split('/').collect();
    let name = parts.get(1).copied().unwrap_or_default();
    let collection = COLLECTIONS.iter().copied().find(|c| *c == name);
    let text = || doc[name].as_str().map(|s| s.chars().count()).unwrap_or_default();
    let origin = if doc["origin"].is_object() { "DocumentOrigin" } else { "NoneType" };
    match parts.len() {
        3 => {
            // An index too large for usize is past the end too. (A non-ASCII digit is one Python reads; such a
            // reference is not one docmill writes.)
            let index = parts[2].parse::<usize>().ok();
            match name {
                _ if collection.is_some() => match index.and_then(|i| array(&doc[name]).get(i)) {
                    Some(item) => Ok(Obj::Item(item, collection.unwrap_or_default())),
                    None => Err("list index out of range".into()),
                },
                "body" | "furniture" => Err("'GroupItem' object is not subscriptable".into()),
                "schema_name" | "version" | "name" if index.is_some_and(|i| i < text()) => Ok(Obj::Other("str")),
                "schema_name" | "version" | "name" => Err("string index out of range".into()),
                // A missing page is a KeyError, whose text is the key.
                "pages" => match index {
                    Some(i) if doc["pages"].get(i.to_string()).is_some() => Ok(Obj::Other("PageItem")),
                    _ => Err(index.map_or_else(|| parts[2].to_owned(), |i| i.to_string())),
                },
                "origin" => Err(format!("'{origin}' object is not subscriptable")),
                _ => Err(format!("'DoclingDocument' object has no attribute '{name}'")),
            }
        }
        2 => match name {
            _ if collection.is_some() => Ok(Obj::Other("list")),
            "body" => Ok(Obj::Item(&doc["body"], "body")),
            "furniture" => Ok(Obj::Item(&doc["furniture"], "furniture")),
            "schema_name" | "version" | "name" => Ok(Obj::Other("str")),
            "pages" => Ok(Obj::Other("dict")),
            "origin" => Ok(Obj::Other(origin)),
            _ => Err(format!("'DoclingDocument' object has no attribute '{name}'")),
        },
        n => Err(format!("Unsupported number of path components: {n}")),
    }
}

/// `item.parent.resolve(doc)`.
fn parent<'a>(doc: &'a V, item: &V) -> Result<Obj<'a>, String> {
    match item["parent"]["$ref"].as_str() {
        Some(cref) => resolve(doc, cref),
        None => Err("'NoneType' object has no attribute 'resolve'".into()),
    }
}

/// Whether `s` matches docling-core's JSON pointer pattern (pydantic's regex: `\w` and `\d` are Unicode).
fn pointer(s: &str) -> bool {
    let word = |c: char| c.is_alphanumeric() || c == '_' || c == '-';
    let digit = |c: char| c.is_ascii_digit() || !c.is_ascii() && c.is_numeric();
    let Some(rest) = s.strip_prefix('#') else { return false };
    if rest.is_empty() {
        return true;
    }
    let Some(rest) = rest.strip_prefix('/') else { return false };
    let (name, index) = match rest.split_once('/') {
        Some((name, index)) => (name, Some(index)),
        None => (rest, None),
    };
    !name.is_empty() && name.chars().all(word) && index.is_none_or(|i| !i.is_empty() && i.chars().all(digit))
}

/// pydantic's `input_value=` for a string: Python's repr, its middle cut out past 50 characters.
fn input_value(s: &str) -> String {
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
    let chars: Vec<char> = out.chars().collect();
    if chars.len() <= 50 {
        return out;
    }
    format!("{}...{}", chars[..25].iter().collect::<String>(), chars[chars.len() - 24..].iter().collect::<String>())
}

fn bad_pointer(s: &str) -> String {
    format!("String should match pattern '{POINTER}' [type=string_pattern_mismatch, input_value={}, input_type=str]",
            input_value(s))
}

/// Every reference an item holds must be a JSON pointer, as pydantic checks when it reads the document.
fn pointers(item: &V, collection: bool) -> Result<(), String> {
    match item.get("self_ref") {
        Some(V::String(s)) if !pointer(s) => return Err(bad_pointer(s)),
        None if collection => return Err("Field required".into()),
        _ => {}
    }
    let refs = item.get("parent").into_iter().chain(
        ["children", "captions", "references", "footnotes"].iter().flat_map(|k| array(&item[*k])),
    );
    let cells = array(&item["data"]["table_cells"]).iter().filter_map(|c| c.get("ref"));
    for r in refs.chain(cells) {
        if let Some(s) = r["$ref"].as_str().filter(|s| !pointer(s)) {
            return Err(bad_pointer(s));
        }
    }
    Ok(())
}

/// docling-core `validate_tree`: every child points back to its parent and is reached through one reference
/// only, and a table's rich cells are its own children. Walked depth first, as Python recurses.
fn tree<'a>(doc: &'a V, root: &'a V, table: bool) -> Result<(), String> {
    let mut visited: HashSet<&str> = HashSet::from([string(&root["self_ref"])]);
    let mut stack = vec![(root, table, 0usize)];
    while let Some(top) = stack.last_mut() {
        let (node, table, next) = *top;
        let me = string(&node["self_ref"]);
        if let Some(r) = array(&node["children"]).get(next) {
            top.2 += 1;
            let cref = string(&r["$ref"]);
            if !visited.insert(cref) {
                return Err(format!("Document hierarchy is inconsistent. {me} references {cref}, which is already \
                                    reachable through another reference"));
            }
            let found = resolve(doc, cref)?;
            let child = found.item("parent")?;
            let up = parent(doc, child)?;
            if !up.is(node) {
                let them = string(&up.item("self_ref")?["self_ref"]);
                return Err(format!("Document hierarchy is inconsistent. {me} has child {} with parent {them}",
                                   string(&child["self_ref"])));
            }
            stack.push((child, matches!(found, Obj::Item(_, "tables")), 0));
            continue;
        }
        if table {
            let children: HashSet<&str> = array(&node["children"]).iter().map(|r| string(&r["$ref"])).collect();
            let mut seen = HashSet::new();
            for r in array(&node["data"]["table_cells"]).iter().filter_map(|c| c.get("ref")).filter(|r| !r.is_null()) {
                let cref = string(&r["$ref"]);
                let shared = !seen.insert(cref);
                let item = resolve(doc, cref)?.item("parent")?;
                let up = if item["parent"].is_null() { None } else { Some(parent(doc, item)?) };
                if shared || up.is_none_or(|p| !p.is(node)) || !children.contains(cref) {
                    let them = string(&parent(doc, item)?.item("self_ref")?["self_ref"]);
                    return Err(format!("Document hierarchy is inconsistent. {me} has cell {cref} with parent {them}"));
                }
            }
        }
        stack.pop();
    }
    Ok(())
}

/// What `DoclingDocument.model_validate` refuses about references and tables, in the order it checks them.
pub fn document(doc: &V) -> Result<(), String> {
    for root in ["furniture", "body"] {
        pointers(&doc[root], false)?;
    }
    for c in COLLECTIONS {
        for item in array(&doc[c]) {
            pointers(item, true)?;
            if c == "tables" {
                let (rows, cols) = (int(&item["data"]["num_rows"]), int(&item["data"]["num_cols"]));
                let (h, w) = (rows.max(0), cols.max(0));
                if h > MAX_TABLE || w > MAX_TABLE || h * w > MAX_TABLE {
                    return Err(format!("Table of {rows}x{cols} cells exceeds the limit of {MAX_TABLE} cells"));
                }
            }
        }
    }
    let mut seen = HashSet::new();
    for c in COLLECTIONS {
        for item in array(&doc[c]) {
            let me = string(&item["self_ref"]);
            if !seen.insert(me) {
                return Err(format!("Duplicate ref: {me}"));
            }
        }
    }
    // Each table passed MAX_TABLE, so the sum cannot overflow.
    let cells: i128 = array(&doc["tables"])
        .iter()
        .map(|t| int(&t["data"]["num_rows"]).max(0) * int(&t["data"]["num_cols"]).max(0))
        .sum();
    if cells > MAX_TABLE_CELLS {
        return Err(format!("Document tables declare {cells} cells in total, exceeding the limit of {MAX_TABLE_CELLS}"));
    }
    tree(doc, &doc["body"], false)?;
    tree(doc, &doc["furniture"], false)?;
    // `_validate_field_items`: a field item has at most one key.
    for item in array(&doc["field_items"]) {
        let mut keys = 0;
        for r in array(&item["children"]) {
            keys += usize::from(resolve(doc, string(&r["$ref"]))?.item("label")?["label"] == "field_key");
        }
        if keys > 1 {
            return Err(format!("Field item {} has {keys} keys, at most one is allowed", string(&item["self_ref"])));
        }
    }
    Ok(())
}

/// What docling-core repairs when it reads a document, which the Rust writer does not copy: it refuses such a
/// document instead of writing it differently. A list item outside a list is moved into a new one
/// (`validate_misplaced_list_items`), `annotations` move into `meta`, and documents older than schema 1.11 get
/// spaces between inline runs (1.0.0: page headers and footers move to the furniture).
pub fn repaired(doc: &V) -> Result<(), String> {
    let refuse = |what: String| Err(format!("{what} Report this document and this message to the docrag maintainers."));
    let mut stack: Vec<&V> = vec![&doc["body"]];
    while let Some(node) = stack.pop() {
        for r in array(&node["children"]) {
            if let Ok(Obj::Item(child, _)) = resolve(doc, string(&r["$ref"])) {
                stack.push(child);
            }
        }
        if node["label"] == "list_item" && string(&node["self_ref"]).starts_with("#/texts/") {
            let up = parent(doc, node).ok().and_then(|p| p.item("label").ok());
            if !up.is_some_and(|p| string(&p["self_ref"]).starts_with("#/groups/") && matches!(string(&p["label"]), "list" | "ordered_list")) {
                return refuse(format!("List item {} is not in a list. docling-core moves it into one, which the Rust \
                                       writer does not do yet.", string(&node["self_ref"])));
            }
        }
    }
    for item in array(&doc["pictures"]).iter().chain(array(&doc["tables"])) {
        if !array(&item["annotations"]).is_empty() {
            return refuse(format!("{} has annotations, which docling-core moves into meta and the Rust writer does \
                                   not yet.", string(&item["self_ref"])));
        }
    }
    let version = string(&doc["version"]);
    let minor = version.split('.').nth(1).and_then(|m| m.parse::<u64>().ok()).unwrap_or(u64::MAX);
    let legacy = minor < 11 && array(&doc["groups"]).iter().any(|g| g["label"] == "inline")
        || version == "1.0.0" && array(&doc["texts"]).iter().any(|t| matches!(string(&t["label"]), "page_header" | "page_footer"));
    if legacy {
        return refuse(format!("The document uses schema {version}, which docling-core updates as it reads it and the \
                               Rust writer does not."));
    }
    Ok(())
}

/// The captions docling-core's Markdown export resolves before it writes anything (`_satellite_descendants`):
/// those of every floating item reached from the body, each with its subtree.
pub fn captions(doc: &V) -> Result<(), String> {
    if array(&doc["body"]["children"]).is_empty() {
        return Ok(());
    }
    // The body tree passed `document`, so its references resolve.
    let mut holders = Vec::new();
    let mut stack: Vec<(&V, usize)> = vec![(&doc["body"], 0)];
    while let Some((node, depth)) = stack.pop() {
        if depth > MAX_DEPTH {
            return Err(too_deep());
        }
        holders.push(node);
        for r in array(&node["children"]).iter().rev() {
            if let Ok(Obj::Item(child, _)) = resolve(doc, string(&r["$ref"])) {
                stack.push((child, depth + 1));
            }
        }
    }
    for holder in holders {
        let me = string(&holder["self_ref"]);
        let floating = ["#/tables/", "#/pictures/", "#/key_value_items/", "#/form_items/"].iter().any(|p| me.starts_with(p))
            || me.starts_with("#/texts/") && holder["label"] == "code";
        if !floating {
            continue;
        }
        for cap in array(&holder["captions"]) {
            let root = resolve(doc, string(&cap["$ref"]))?.item("content_layer")?;
            subtree(doc, root)?;
        }
    }
    Ok(())
}

/// docling-core `iterate_items(root)`: resolve every reference below `root`, skipping what is not an item.
fn subtree(doc: &V, root: &V) -> Result<(), String> {
    let mut stack = vec![(root, 0usize)];
    while let Some((node, depth)) = stack.pop() {
        if depth > MAX_DEPTH {
            return Err(too_deep());
        }
        for r in array(&node["children"]).iter().rev() {
            if let Obj::Item(child, _) = resolve(doc, string(&r["$ref"]))? {
                stack.push((child, depth + 1));
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn pointers_follow_pydantic() {
        for ok in ["#", "#/body", "#/texts/0", "#/a-b_c/12", "#/tëxts/0", "#/texts/٣"] {
            assert!(pointer(ok), "{ok}");
        }
        for bad in ["", "texts/0", "#/", "#/texts/", "#/texts/0/", "#/texts/-1", "#/a b/0"] {
            assert!(!pointer(bad), "{bad}");
        }
        assert_eq!(input_value("it's"), "\"it's\"");
        assert_eq!(input_value(&"x".repeat(70)), format!("'{}...{}'", "x".repeat(24), "x".repeat(23)));
    }

    #[test]
    fn resolve_follows_python() {
        let doc = json!({"name": "x", "texts": [{"self_ref": "#/texts/0"}], "body": {}});
        assert!(matches!(resolve(&doc, "#/texts/0"), Ok(Obj::Item(_, "texts"))));
        assert_eq!(resolve(&doc, "#/texts/1").err().unwrap(), "list index out of range");
        assert_eq!(resolve(&doc, "#/pictures/0").err().unwrap(), "list index out of range");
        assert_eq!(resolve(&doc, "#/foo/0").err().unwrap(), "'DoclingDocument' object has no attribute 'foo'");
        assert_eq!(resolve(&doc, "#/body/0").err().unwrap(), "'GroupItem' object is not subscriptable");
        assert_eq!(resolve(&doc, "#").err().unwrap(), "Unsupported number of path components: 1");
        assert_eq!(resolve(&doc, "#/texts").unwrap().item("parent").err().unwrap(),
                   "'list' object has no attribute 'parent'");
    }
}
