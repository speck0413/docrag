"""Folder taxonomy & priority tiers (from docusearch-rs).

Layout under a corpus root:
    docs/{vendor}/{tool}/{version}/...
    src/{vendor}/{tool}/{version}/...
    feedback/...
    internal/...
    rules/...                 (NOT indexed — agent output/sorting preferences)
    user/{username}/{docs,src,feedback,internal,rules}/...

Priority order (highest -> lowest):
    user/*/feedback > user/*/internal > user/*/{docs,src} > feedback > internal > {docs,src}
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

SUPPORTED_EXTS = {".pdf", ".html", ".htm", ".docx", ".pptx", ".xlsx", ".csv", ".md"}

PRIORITY_WEIGHTS = {
    ("user", "feedback"): 30.0,
    ("user", "internal"): 20.0,
    ("user", "docs"): 10.0,
    ("user", "src"): 10.0,
    ("global", "feedback"): 3.0,
    ("global", "internal"): 2.0,
    ("global", "docs"): 1.0,
    ("global", "src"): 1.0,
}


@dataclass(frozen=True)
class SourceMeta:
    scope: str          # "global" | "user"
    username: str       # "" if global
    category: str       # "docs" | "src" | "feedback" | "internal"
    vendor: str
    tool: str
    version: str
    rel_path: str       # path relative to corpus root
    abs_path: Path

    @property
    def priority(self) -> float:
        return PRIORITY_WEIGHTS.get((self.scope, self.category), 1.0)


def _find_source_toml(file_path: Path, root: Path) -> dict | None:
    cur = file_path.parent
    while True:
        candidate = cur / ".docusearch-source.toml"
        if candidate.is_file():
            with candidate.open("rb") as f:
                return tomllib.load(f)
        if cur == root or cur.parent == cur:
            return None
        cur = cur.parent


def classify_path(file_path: Path, root: Path) -> SourceMeta | None:
    """Infer taxonomy metadata from path + optional .docusearch-source.toml."""
    rel = file_path.relative_to(root)
    parts = rel.parts
    if not parts:
        return None

    scope = "global"
    username = ""
    rest = parts

    if parts[0] == "user" and len(parts) >= 3:
        scope = "user"
        username = parts[1]
        rest = parts[2:]

    category = rest[0]
    if category == "rules":
        return None  # never indexed
    if category not in ("docs", "src", "feedback", "internal"):
        category = "docs"
        tail = rest
    else:
        tail = rest[1:]

    vendor = tail[0] if len(tail) >= 2 else "general"
    tool = tail[1] if len(tail) >= 3 else (tail[0] if len(tail) >= 2 else "general")
    version = tail[2] if len(tail) >= 4 else "latest"

    toml = _find_source_toml(file_path, root)
    if toml:
        category = str(toml.get("category", category))
        vendor = str(toml.get("vendor", vendor))
        tool = str(toml.get("tool", tool))
        version = str(toml.get("version", version))

    return SourceMeta(
        scope=scope,
        username=username,
        category=category,
        vendor=vendor,
        tool=tool,
        version=version,
        rel_path=rel.as_posix(),
        abs_path=file_path,
    )


def discover_sources(root: Path) -> list[SourceMeta]:
    """Walk `root` and return all indexable files with inferred taxonomy."""
    results: list[SourceMeta] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            continue
        meta = classify_path(path, root)
        if meta is not None:
            results.append(meta)
    return results
