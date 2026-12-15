"""docrag-ingest: the write side of docrag. Converts documents with Docling and builds the store the Rust
`docrag` client reads."""

import os

__version__ = "0.5.0-dev"

# ONNX Runtime (search embeddings, OCR) sends usage telemetry to Microsoft unless this is set. docrag makes no
# network calls of its own beyond the sources an operator names, so keep it off unless the operator chose otherwise.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
