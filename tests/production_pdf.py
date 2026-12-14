"""Run explicitly after CI has downloaded the production models."""
import json

from conftest import REPO, docrag, write_cfg


def test_production_table(tmp_path, env, monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import TableFormerMode
    from docrag_ingest import ingest, store

    options = ingest._converter(False).format_to_options[InputFormat.PDF].pipeline_options
    assert options.do_table_structure and options.table_structure_options.mode == TableFormerMode.ACCURATE
    # Original one-page example distributed under the repository's MIT license.
    src = REPO / "tests/fixtures/stations.pdf"
    md = tmp_path / "md"
    cfg = write_cfg(tmp_path, md=md, allow_upload=True)
    result = docrag(["ingest", str(src), "--vendor", "sample", "--tool", "weather", "--version", "1"],
                    cfg, dict(env, HF_HUB_OFFLINE="1"))
    assert result.returncode == 0, result.stderr
    row, = json.loads(result.stdout)["results"]
    text = store.read_text_maybe_zst(md / row["path"])
    assert "<!-- page: 1 -->" in text and "Weather stations" in text
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in text.splitlines() if line.startswith("|")]
    assert rows[2:] == [["Elm Ridge", "328", "42"], ["Lake View", "125", "58"], ["Maple Hill", "417", "31"],
                        ["East Bay", "15", "82"], ["Pine Valley", "231", "45"]]
