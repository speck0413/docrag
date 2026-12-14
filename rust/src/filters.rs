use crate::engine::pct_encode;
use crate::store;
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Default, Clone, clap::Args)]
pub struct Filters {
    /// Comma-separated paths. * matches one level. Example: /docs,notes::/internal
    #[arg(value_delimiter=',', value_name="PATHS",value_parser=trim_path)]
    pub paths: Vec<String>,
}

fn trim_path(s: &str) -> Result<String, String> {
    Ok(s.trim().to_string())
}

#[derive(Default, Clone, clap::Args, Deserialize)]
#[serde(default)]
pub struct Selection {
    /// Include supplemental stores (read commands only).
    #[arg(long, global = true)]
    pub with_supplemental: bool,
    /// Ignore configured path defaults (read commands only).
    #[arg(long, global = true)]
    pub unscoped: bool,
}

#[derive(Default, Deserialize, Serialize)]
pub struct Miss {
    prefix: String,
    names: BTreeSet<String>,
    detail: String,
}

impl Miss {
    pub fn message(&self, spec: &str) -> String {
        let names = self.names.iter().take(20).cloned().collect::<Vec<_>>().join(", ");
        format!(
            "Path '{spec}' not found. Under /{}: {}. Check docrag ls. {}",
            self.prefix,
            if names.is_empty() { "none" } else { &names },
            self.detail
        )
        .trim_end()
        .to_owned()
    }
    pub fn outside(&mut self, default: &str, path: &str) {
        let mut prefix = Vec::new();
        for (a, b) in default.split('/').zip(path.split('/')) {
            if a != b && a != "*" && b != "*" {
                self.merge(Self {
                    prefix: prefix.join("/"),
                    names: BTreeSet::from([a.into()]),
                    detail: String::new(),
                });
                break;
            }
            prefix.push(if a == "*" { b } else { a });
        }
    }
    pub fn merge(&mut self, other: Self) {
        let depth = |s: &str| Path::new(s).components().count();
        if depth(&other.prefix) > depth(&self.prefix) {
            *self = other;
        } else if self.prefix == other.prefix {
            self.names.extend(other.names);
            if self.detail.is_empty() {
                self.detail = other.detail;
            }
        }
    }
}

pub fn normalize_config(spec: &str) -> Result<String, String> {
    let path = normalize(spec)?;
    if !path.is_empty() && path.split('/').any(|s| s != "*" && !store::component(s)) {
        return Err(format!(
            "Invalid path '{spec}'. Use slash-separated portable names or * for one segment."
        ));
    }
    Ok(path)
}

pub fn normalize(spec: &str) -> Result<String, String> {
    if spec.contains("//") {
        return Err(format!("Invalid path '{spec}'. Use one slash between names."));
    }
    let path = spec.strip_prefix("./").unwrap_or(spec);
    let path = path.strip_prefix('/').unwrap_or(path);
    let path = path.strip_suffix('/').unwrap_or(path);
    if matches!(path, "" | ".") {
        return Ok(String::new());
    }
    if path.contains([',', '\\', '\0'])
        || path.split('/').any(|s| {
            s.is_empty()
                || s.starts_with('.')
                || !matches!(Path::new(s).components().next(), Some(std::path::Component::Normal(_)))
        })
    {
        return Err(format!(
            "Invalid path '{spec}'. Use slash-separated names or * for one segment."
        ));
    }
    Ok(path.into())
}

fn children(dir: &Path) -> Result<Vec<String>, String> {
    let error = |e| format!("Cannot list {}. Check permissions and retry. {e}", dir.display());
    let mut names = Vec::new();
    for entry in fs::read_dir(dir).map_err(error)? {
        let entry = entry.map_err(error)?;
        let name = entry.file_name().to_string_lossy().into_owned();
        if store::is_hidden(&name) {
            continue;
        }
        let kind = entry.file_type().map_err(error)?;
        if kind.is_dir() || (kind.is_file() && store::is_searchable_name(&name)) {
            names.push(name)
        }
    }
    names.sort();
    Ok(names)
}

// Resolve literals without enumerating siblings. Never follow a symlink, even
// at the starting point of a subsequent WalkDir.
fn expand(root: &Path, path: &str) -> Result<Result<Vec<PathBuf>, Miss>, String> {
    let mut dirs = vec![root.to_owned()];
    for part in path.split('/').filter(|p| !p.is_empty()) {
        let legacy = part != "*" && !store::component(part);
        let mut next = Vec::new();
        for dir in &dirs {
            if !dir.is_dir() {
                continue;
            }
            if part == "*" {
                next.extend(children(dir)?.into_iter().map(|s| dir.join(s)));
                continue;
            }
            let mut candidate = dir.join(part);
            if store::is_searchable_name(part)
                && !candidate
                    .try_exists()
                    .map_err(|e| format!("Check permissions for {part}. {e}"))?
            {
                candidate = dir.join(
                    part.strip_suffix(".zst")
                        .map(str::to_owned)
                        .unwrap_or_else(|| format!("{part}.zst")),
                );
            }
            // A nonportable literal must have the same manifest backing as a direct read.
            if legacy {
                let Some(rel) = store::rel_of(root, &candidate) else {
                    continue;
                };
                if store::safe_join(root, &rel).is_err() {
                    continue;
                }
            }
            match fs::symlink_metadata(&candidate) {
                Ok(m) if m.is_dir() || (m.is_file() && store::is_searchable_name(part)) => next.push(candidate),
                Ok(_) => (),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
                Err(e) => return Err(format!("Cannot open {path}. Check permissions and retry. {e}")),
            }
        }
        if next.is_empty() {
            let dir = &dirs[0];
            let prefix = store::rel_of(root, dir).unwrap_or_default();
            let mut miss = Miss {
                prefix,
                ..Default::default()
            };
            if dir.is_dir() {
                miss.names = children(dir)?.into_iter().take(20).collect();
                if miss.prefix.split('/').count() >= 4 && !path.contains('*') {
                    let folder = miss.prefix.split('/').take(4).collect::<Vec<_>>().join("/");
                    if let Some(file) = crate::manifest::load(root, &folder)? {
                        match file.selected(&folder, path.splitn(5, '/').nth(4).unwrap_or(""), true) {
                            Ok(rows) => {
                                if let Some(row) = rows.iter().find(|r| {
                                    Path::new(&r.md_path).starts_with(path)
                                        || r.md_path.strip_suffix(".zst") == Some(path)
                                }) {
                                    miss.detail = format!("Missing Markdown at {}. Restore it and retry.", row.md_path);
                                }
                            }
                            Err(e) => {
                                miss.detail =
                                    format!("Cannot read {folder}/manifest.tsv. {e} Restore the manifest and retry.")
                            }
                        }
                    }
                }
            }
            return Ok(Err(miss));
        }
        dirs = next;
    }
    Ok(Ok(dirs))
}

pub fn intersect(a: &str, b: &str) -> Option<String> {
    let mut parts: Vec<_> = a.split('/').filter(|p| !p.is_empty()).collect();
    for (i, p) in b.split('/').filter(|p| !p.is_empty()).enumerate() {
        if i == parts.len() {
            parts.push(p)
        } else if parts[i] == "*" {
            parts[i] = p
        } else if p != "*"
            && parts[i] != p
            && !(store::is_searchable_name(p)
                && p.strip_suffix(".zst").unwrap_or(p) == parts[i].strip_suffix(".zst").unwrap_or(parts[i]))
        {
            return None;
        }
    }
    Some(parts.join("/"))
}

impl Filters {
    pub fn parse(s: &str) -> Self {
        Self {
            paths: s
                .split(',')
                .map(str::trim)
                .filter(|p| !p.is_empty())
                .map(String::from)
                .collect(),
        }
    }
    pub fn local(s: &str) -> Result<Self, String> {
        let paths = Self::parse(s)
            .paths
            .iter()
            .map(|p| normalize(p))
            .collect::<Result<_, _>>()?;
        Ok(Self { paths })
    }
    pub fn active(&self) -> bool {
        !self.paths.is_empty() && !self.paths.iter().any(String::is_empty)
    }
    pub fn wire(&self) -> String {
        self.paths.iter().map(|p| format!("/{p}")).collect::<Vec<_>>().join(",")
    }
    pub fn query(&self) -> String {
        format!("&paths={}", pct_encode(&self.wire()))
    }
    pub fn discover(&self, root: &Path) -> Result<Vec<Option<Miss>>, String> {
        self.paths.iter().map(|p| Ok(expand(root, p)?.err())).collect()
    }
    pub fn roots(&self, root: &Path) -> Result<Vec<PathBuf>, String> {
        if self.paths.is_empty() {
            return Ok(vec![root.to_owned()]);
        }
        let mut roots = BTreeSet::new();
        for p in &self.paths {
            for dir in expand(root, p)?.map_err(|m| m.message(p))? {
                roots.insert(dir);
            }
        }
        Ok(disjoint(roots))
    }
    pub fn ancestors(root: &Path, roots: &[PathBuf], depth: usize) -> Vec<PathBuf> {
        disjoint(
            roots
                .iter()
                .map(|p| {
                    root.join(
                        p.strip_prefix(root)
                            .unwrap()
                            .components()
                            .take(depth)
                            .collect::<PathBuf>(),
                    )
                })
                .collect(),
        )
    }
    pub fn includes(&self, path: &str) -> bool {
        if !self.active() {
            return true;
        }
        let path = path.trim_start_matches('/');
        self.paths.iter().any(|spec| {
            let mut parts = path.split(['/', '\\']);
            spec.split('/').all(|p| {
                parts.next().is_some_and(|v| {
                    p == "*"
                        || p == v
                        || (p.trim_end_matches(".zst") == v.trim_end_matches(".zst") && store::is_searchable_name(p))
                })
            })
        })
    }
    pub fn describe(&self, name: &str) -> String {
        let paths = if self.active() {
            self.paths
                .iter()
                .map(|p| format!("/{p}"))
                .collect::<Vec<_>>()
                .join(", ")
        } else {
            "/".into()
        };
        format!("{name} (paths {paths})")
    }
}

fn disjoint(roots: BTreeSet<PathBuf>) -> Vec<PathBuf> {
    let mut result = Vec::new();
    for root in roots {
        if !result.last().is_some_and(|prev: &PathBuf| root.starts_with(prev)) {
            result.push(root)
        }
    }
    result
}

pub fn statement(sources: &[String], skipped: &[String], versions: &[String], all: bool) -> String {
    let mut text = format!("Scope: {}.", sources.join(" + "));
    if !versions.is_empty() {
        text.push_str(&format!(" Versions: {}.", versions.join(", ")))
    } else {
        text.push_str(if all {
            " All versions."
        } else {
            " Latest versions only."
        })
    }
    if !skipped.is_empty() {
        text.push_str(&format!(" Skipped supplemental sources: {}.", skipped.join(", ")))
    }
    text
}
pub type Counts = std::collections::BTreeMap<String, usize>;

pub fn add_counts(counts: &mut Counts, other: Counts) {
    for (category, n) in other {
        *counts.entry(category).or_default() += n;
    }
}

pub fn note(counts: &Counts, threshold: usize) -> Option<String> {
    let total: usize = counts.values().sum();
    if threshold == 0 || total <= threshold {
        return None;
    }
    fn number(n: usize) -> String {
        let mut s = n.to_string();
        for i in (1..s.len()).rev().skip(2).step_by(3) {
            s.insert(i, ',');
        }
        s
    }
    let groups = if counts.len() == 1 { "category" } else { "categories" };
    let details = counts
        .iter()
        .map(|(c, n)| format!("{c} {}", number(*n)))
        .collect::<Vec<_>>()
        .join(", ");
    Some(format!(
        "Searched {} documents in {} {groups} ({details}). Narrow with a path to search faster.",
        number(total),
        counts.len()
    ))
}

#[test]
fn threshold_is_strict_and_counts_are_grouped() {
    let counts = Counts::from([("docs".into(), 20_000), ("firmware".into(), 180_000)]);
    assert_eq!(note(&counts, 0), None);
    assert_eq!(note(&counts, 200_000), None);
    assert_eq!(note(&counts, 50_000).unwrap(),
        "Searched 200,000 documents in 2 categories (docs 20,000, firmware 180,000). Narrow with a path to search faster.");
}

#[derive(Default, clap::Args, Deserialize)]
#[serde(default)]
pub struct Versions {
    /// Select version labels (repeat or comma-separate)
    #[arg(short = 'V', long = "version", value_delimiter = ',')]
    pub versions: Vec<String>,
    #[arg(long)]
    pub all_versions: bool,
}

impl Versions {
    pub fn query(&self) -> String {
        let mut query = format!("&all_versions={}", self.all_versions);
        for v in &self.versions {
            query.push_str(&format!("&version={}", pct_encode(v)));
        }
        query
    }

    pub fn matches(&self, m: &store::Meta) -> bool {
        store::version_selected(m, &self.versions, self.all_versions)
    }
}
