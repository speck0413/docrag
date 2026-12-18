"""Write rust/src/export/docling_core.json: what the Rust exporter needs to check DoclingDocument JSON as
docling-core does (`rust/src/export/schema.rs`). Rerun after upgrading docling-core; `tests/test_export_rust.py`
fails while the file is out of date.

    uv run python scripts/docling_core_schema.py
"""
import importlib.metadata
import json
import mimetypes
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "rust" / "src" / "export" / "docling_core.json"


def asset() -> dict:
    from docling_core.types.doc import DoclingDocument
    from docling_core.types.doc.common.origin import DocumentOrigin
    from docling_core.types.doc.common.reference import MEDIA_EXTENSIONS

    extra = DocumentOrigin._extra_mimetypes
    extra = getattr(extra, "default", extra)
    return {
        "docling_core": importlib.metadata.version("docling-core"),
        "schema": DoclingDocument.model_json_schema(),
        # Python's built-in table (`mimetypes._types_map_default`, written with 3.13), so the check is the same on
        # every machine; Python also reads the system's MIME files, so it may accept a few more.
        "image_mimetypes": sorted(set(mimetypes._types_map_default.values())),
        "origin_mimetypes": sorted(set(mimetypes._types_map_default.values()) | set(extra)),
        "media_mimetypes": sorted(MEDIA_EXTENSIONS),
    }


if __name__ == "__main__":
    OUT.write_text(json.dumps(asset(), sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    print(OUT)
