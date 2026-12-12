"""D23: ``map_mentions`` (the maps whose features show a place, unit or date) survive a merge."""

import json

import jsonschema
import pytest

from src.schemas import MAP_MENTION_ITEM
from src.utils.entity_records import map_mention_identity, merge_map_mentions

M1, M2, F1, F2, F3 = (
    "01ARZ3NDEKTSV4RRFFQ69G5FA1",
    "01ARZ3NDEKTSV4RRFFQ69G5FA2",
    "01ARZ3NDEKTSV4RRFFQ69G5FB1",
    "01ARZ3NDEKTSV4RRFFQ69G5FB2",
    "01ARZ3NDEKTSV4RRFFQ69G5FB3",
)


def _mm(map_id, feature_id, label="Stavelot"):
    return {
        "MapID": map_id,
        "MapFeatureID": feature_id,
        "feature_kind": "place",
        "original_label": label,
        "confidence": 0.7,
        "date_text": None,
    }


def test_the_secondarys_map_mentions_join_the_primarys_without_duplicates():
    primary = {"map_mentions": [_mm(M1, F1)]}
    secondary = {"map_mentions": [_mm(M1, F1), _mm(M2, F2, "Stavelot (Belgium)")]}
    assert merge_map_mentions(primary, secondary) == 1
    assert [m["MapFeatureID"] for m in primary["map_mentions"]] == [F1, F2]


def test_a_primary_with_none_takes_the_secondarys_and_nothing_to_add_changes_nothing():
    primary = {"name": "x"}
    assert merge_map_mentions(primary, {"map_mentions": [_mm(M1, F1)]}) == 1
    assert primary["map_mentions"] == [_mm(M1, F1)]
    other = {"name": "y"}
    assert merge_map_mentions(other, {"name": "z"}) == 0
    assert "map_mentions" not in other


def test_identity_is_the_map_and_the_feature():
    assert map_mention_identity(_mm(M1, F1)) != map_mention_identity(_mm(M2, F1))
    assert map_mention_identity(_mm(M1, F1)) == map_mention_identity(_mm(M1, F1, "x"))


def test_the_mention_schema_requires_both_ids_and_rejects_extras():
    jsonschema.validate(_mm(M1, F1), MAP_MENTION_ITEM)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"MapID": M1}, MAP_MENTION_ITEM)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**_mm(M1, F1), "x": 1}, MAP_MENTION_ITEM)


def test_a_generic_merge_keeps_the_secondarys_map_mentions(tmp_path):
    from src.dedup.merge import merge_generic

    d = tmp_path / "places"
    d.mkdir()
    a = {
        "PlaceID": "01ARZ3NDEKTSV4RRFFQ69G5FAA",
        "name": "Stavelot",
        "event_mentions": [],
        "map_mentions": [_mm(M1, F1)],
    }
    b = {
        "PlaceID": "01ARZ3NDEKTSV4RRFFQ69G5FAB",
        "name": "Stavelot",
        "event_mentions": [],
        "map_mentions": [_mm(M2, F2)],
    }
    (d / "A.json").write_text(json.dumps(a))
    (d / "B.json").write_text(json.dumps(b))
    members = [
        {"filename": "A.json", "name": "Stavelot"},
        {"filename": "B.json", "name": "Stavelot"},
    ]
    assert merge_generic(d, members, 0, "PlaceID") == "Stavelot"
    merged = json.loads((d / "A.json").read_text())
    assert sorted(m["MapFeatureID"] for m in merged["map_mentions"]) == [F1, F2]
