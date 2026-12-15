"""U2: equipment Wikipedia enrichment writes external_data.wikipedia_url (schema-valid)."""

import jsonschema
import pytest

from src.enrichment import equipment_wikipedia as eq
from src.schemas.equipment_output import EQUIPMENT_OUTPUT_SCHEMA as SCHEMA  # noqa: N811

RESULT = {
    "wikipedia_url": "https://en.wikipedia.org/wiki/M4_Sherman",
    "extract": "tank " * 200,
    "image": "https://x/a.jpg",
    "license": "CC0",
}


@pytest.mark.parametrize(
    "start", [{}, {"external_data": None}, {"external_data": {"grokipedia_url": "g"}}]
)
def test_url_goes_under_external_data_and_keeps_siblings(start):
    rec = eq._apply_equipment_wikipedia(dict(start), RESULT)
    assert "wikipedia_url" not in rec
    assert rec["external_data"]["wikipedia_url"] == RESULT["wikipedia_url"]
    if start.get("external_data"):
        assert rec["external_data"]["grokipedia_url"] == "g"
    assert rec["enrichment_status"] == "enriched"
    assert len(rec["wikipedia_extract"]) == 500


def test_miss_stamps_checked_and_writes_no_url():
    rec = eq._apply_equipment_wikipedia({}, None)
    assert "wikipedia_checked_at" in rec
    assert "external_data" not in rec and "wikipedia_url" not in rec


def test_written_properties_are_accepted_by_the_schema():
    rec = eq._apply_equipment_wikipedia({}, RESULT)
    props = SCHEMA["properties"]
    for key in ("external_data", "wikipedia_extract", "wikipedia_checked_at", "images"):
        assert key in props
    assert "wikipedia_url" not in props  # why the top-level write was refused
    jsonschema.validate(
        {
            k: rec[k]
            for k in ("external_data", "wikipedia_extract", "wikipedia_checked_at")
        },
        {**SCHEMA, "required": []},
    )
