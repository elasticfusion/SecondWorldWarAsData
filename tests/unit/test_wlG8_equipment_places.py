"""G8: deterministic equipment merge, no stamp on enrichment error, honest place coordinates."""

from unittest.mock import patch

from src.extraction import equipment as eq
from src.extraction import places as pl


def test_merge_keeps_first_description_and_its_source():
    ex = {"description": "first", "description_source_url": "u1", "subcategory": "tank"}
    eq._merge_equipment_fields(
        ex,
        {"description": "second", "description_source_url": "u2", "subcategory": "x"},
    )
    assert ex["description"] == "first"
    assert ex["description_source_url"] == "u1"
    assert ex["subcategory"] == "tank"


def test_merge_fills_empty_description_with_its_source():
    ex = {"description": ""}
    eq._merge_equipment_fields(
        ex, {"description": "new", "description_source_url": "u2"}
    )
    assert ex["description"] == "new" and ex["description_source_url"] == "u2"


def test_merge_specifications_existing_keys_win():
    ex = {"specifications": {"a": 1}}
    eq._merge_equipment_fields(ex, {"specifications": {"a": 2, "b": 3}})
    assert ex["specifications"] == {"a": 1, "b": 3}


def test_alternate_names_ordered_and_unhashable_ok():
    ex = {"alternate_names": ["b", "a"]}
    eq._merge_equipment_fields(ex, {"alternate_names": ["a", "c", {"x": 1}, {"x": 1}]})
    assert ex["alternate_names"] == ["b", "a", "c", {"x": 1}]


def test_variants_without_name_do_not_raise():
    ex = {"variants": [{"variant_name": "A", "n": 1}]}
    eq._merge_equipment_fields(
        ex,
        {"variants": [{"variant_name": "A", "n": 2}, {"n": 3}, {"variant_name": "B"}]},
    )
    names = [v.get("variant_name") for v in ex["variants"]]
    assert names == ["A", "B", None]
    assert ex["variants"][0]["n"] == 1


def test_every_cited_source_keeps_text():
    sources = [("A" * 9000, "http://g"), ("B" * 9000, "http://w")]
    captured = {}

    def fake_enrich(*a, **kw):
        captured.update(kw)
        return None

    with (
        patch.object(eq, "_apply_grokipedia_text", return_value=sources[0]),
        patch.object(eq, "_apply_wikipedia_text_extract", return_value=sources[1]),
        patch.object(eq, "_enrich_equipment_data", side_effect=fake_enrich),
    ):
        eq._enrich_from_encyclopedias({"category": "tank"}, "Tiger", object())
    text = captured["source_text"]
    assert "B" in text and "[http://w]" in text and len(text) < 6200


def test_enrich_failure_does_not_stamp():
    rec = {"common_name": "Tiger", "category": "tank"}
    with (
        patch.object(eq, "_is_enrichment_target", return_value=True),
        patch.object(eq, "_resolve_canonical_identity", return_value="Tiger"),
        patch(
            "src.enrichment.enrichment_gate.should_check_enrichment", return_value=True
        ),
        patch.object(eq, "_enrich_from_encyclopedias", side_effect=ValueError("boom")),
        patch.object(eq, "observe_warn_counted") as err,
    ):
        eq._enrich_on_identity(rec, object())
    assert "checked_at" not in str(rec) and "enrichment_status" not in rec
    assert err.call_args.args[:2] == ("equipment", "enrich_failed")
    assert err.call_args.kwargs["key"] == ("ValueError",)


def test_dropped_mention_alerts():
    with patch.object(pl, "observe_warn_counted") as w:
        assert not pl._is_valid_place_mention({"current_name": None})
        assert not pl._is_valid_place_mention(
            {"current_name": "X", "geography_type": "city"}
        )
    assert [c.kwargs["reason"] for c in w.call_args_list] == [
        "null_current_name",
        "null_coordinates",
    ]
    assert all(c.kwargs["note"] for c in w.call_args_list)


def test_zero_coordinate_is_kept():
    m = {"current_name": "Greenwich", "latitude": 51.4, "longitude": 0.0}
    assert pl._is_valid_place_mention(m)
    out = pl._process_place_mention(m)
    assert "bounding_box" in out


def test_llm_coordinates_have_no_invented_confidence():
    c = pl._llm_coordinates(1.0, 0.0)
    assert c["confidence"] is None and c["precision"] == "approximate"
    assert "geocode_source" not in c
