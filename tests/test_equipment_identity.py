"""Equipment identity rules (owner 2026-12-16): caliber + origin, ammunition as a component,
generic class words belong to the operator, flagged attribution, idempotent repair."""

import json
from pathlib import Path

import pytest

from src.dedup.find_duplicate_equipment import _score_pair
from src.extraction import equipment_naming as naming
from src.extraction import equipment_repairs as repairs
from src.extraction.equipment import _apply_naming_rules

EQ1 = "01HZZZZZZZZZZZZZZZZZZZZZE1"
EQ2 = "01HZZZZZZZZZZZZZZZZZZZZZE2"
EV1 = "01HZZZZZZZZZZZZZZZZZZZZZV1"
EV2 = "01HZZZZZZZZZZZZZZZZZZZZZV2"


def _item(name, origin):
    return {"common_name": name, "country_of_origin": origin}


@pytest.mark.parametrize(
    "a,b",
    [
        ("57-mm AT gun", "57-mm antitank gun"),
        ("88-mm", "88-mm gun"),
        ("105-mm.", "105-mm. gun"),
    ],
)
def test_same_caliber_class_origin_are_duplicates(a, b):
    assert _score_pair(_item(a, "USA"), _item(b, "USA"))[0] >= 0.9


def test_flak_is_antiaircraft_and_pairs_with_the_88_gun():
    assert "antiaircraft" in naming.expand_abbreviations("88mm Flak")
    assert _score_pair(_item("88-mm gun", "DEU"), _item("88mm Flak", "DEU"))[0] >= 0.9


def test_differing_origins_are_not_duplicates():
    assert (
        _score_pair(_item("75-mm howitzer", "USA"), _item("75-mm howitzer", "DEU"))[0]
        == 0.0
    )


def test_different_calibers_are_not_duplicates():
    assert _score_pair(_item("105-mm gun", "USA"), _item("155-mm gun", "USA"))[0] < 0.5


def test_at_means_antitank():
    assert "antitank" in naming.expand_abbreviations("57-mm. AT gun").lower().replace(
        "-", ""
    )


def test_ammunition_helpers():
    assert naming.is_ammunition("88-mm. shells")
    assert naming.bare_caliber("88-mm. shells") == "88-mm"
    assert naming.fits_ammunition("88-mm. shells", "88-mm gun")
    assert not naming.fits_ammunition("88-mm. shells", "105-mm gun")
    assert not naming.is_ammunition("88-mm gun")


def test_conjunction_and_qualify():
    assert naming.is_conjunction("105-mm howitzer / 150-mm howitzer")
    assert naming.qualify_generic("artillery", "DEU") == "German artillery"
    assert naming.qualify_generic("artillery", None) == "artillery"


def test_apply_naming_rules_ammunition_becomes_component():
    data = {"common_name": "88-mm. shells"}
    mention = {"original_text": "88-mm. shells fell"}
    _apply_naming_rules(data, mention)
    assert mention["component"] == "ammunition"
    assert mention["component_name"] == "88-mm. shells"
    assert data["common_name"] == "88-mm"


def test_apply_naming_rules_generic_is_operator_qualified():
    data = {
        "common_name": "artillery",
        "category": "weapon",
        "country_of_origin": "USA",
    }
    mention = {"original_text": "artillery fired", "operating_country": "DEU"}
    _apply_naming_rules(data, mention)
    assert data["common_name"] == "German artillery"
    assert not data.get("country_of_origin")


def test_quote_names_item():
    rec = {"common_name": "88-mm gun"}
    assert repairs.quote_names_item(rec, {"original_text": "an 88-mm gun fired"})
    assert not repairs.quote_names_item(rec, {"original_text": "the road was mined"})
    # no usable name word: not judged
    assert repairs.quote_names_item({"common_name": "gun"}, {"original_text": "x"})


def _write(d: Path, rec):
    (d / f"{rec['EquipmentID']}.json").write_text(json.dumps(rec))


def _rec(eid, name, origin, mentions):
    return {
        "EquipmentID": eid,
        "common_name": name,
        "country_of_origin": origin,
        "event_mentions": mentions,
        "_schema_version": "2.34",
    }


def _mention(eid, quote, operator=None):
    m = {"EventID": eid, "original_text": quote}
    if operator:
        m["operating_country"] = operator
    return m


def test_repair_flags_context_and_is_idempotent(tmp_path):
    d = tmp_path / "equipment"
    d.mkdir()
    _write(
        d,
        _rec(
            EQ1,
            "88-mm gun",
            "DEU",
            [_mention(EV1, "an 88-mm gun"), _mention(EV2, "the road was mined")],
        ),
    )
    first = repairs.repair_equipment(tmp_path)
    second = repairs.repair_equipment(tmp_path)
    assert first["attribution_flagged"] == 1
    assert second["attribution_flagged"] == 0
    rec = json.loads((d / f"{EQ1}.json").read_text())
    flags = [m.get("attribution") for m in rec["event_mentions"]]
    assert flags == [None, "context"]
    assert len(rec["event_mentions"]) == 2  # never removed


def test_repair_splits_generic_by_operator(tmp_path):
    d = tmp_path / "equipment"
    d.mkdir()
    _write(
        d,
        _rec(
            EQ2,
            "artillery",
            None,
            [
                _mention(EV1, "artillery fired", "DEU"),
                _mention(EV2, "artillery replied", "USA"),
            ],
        ),
    )
    counts = repairs.repair_equipment(tmp_path)
    again = repairs.repair_equipment(tmp_path)
    names = sorted(
        json.loads(p.read_text())["common_name"]
        for p in d.glob("*.json")
        if p.name != "index.json"
    )
    assert names == ["American artillery", "German artillery"]
    assert counts["generic_split"] == 1
    assert again["generic_split"] == 0


def test_operator_split_records_are_not_duplicates():
    a = {"common_name": "German artillery", "alternate_names": ["artillery"]}
    b = {"common_name": "American artillery", "alternate_names": ["artillery"]}
    assert _score_pair(a, b)[0] == 0.0


def _load_all(d):
    return {
        p.name: json.loads(p.read_text())
        for p in d.glob("*.json")
        if p.name != "index.json"
    }


EQ3 = "01HZZZZZZZZZZZZZZZZZZZZZE3"
EQ4 = "01HZZZZZZZZZZZZZZZZZZZZZE4"
EV3 = "01HZZZZZZZZZZZZZZZZZZZZZV3"


def test_split_into_existing_operator_record_keeps_mentions_apart(tmp_path):
    """Review B1: the kept operator's record already exists; the moved mention must not come
    back with the merge (it reads the generic record from disk)."""
    d = tmp_path / "equipment"
    d.mkdir()
    _write(d, _rec(EQ3, "German artillery", None, [_mention(EV3, "German artillery")]))
    _write(
        d,
        _rec(
            EQ2,
            "artillery",
            None,
            [
                _mention(EV1, "artillery fired", "DEU"),
                _mention(EV3, "artillery shelled", "DEU"),
                _mention(EV2, "artillery replied", "USA"),
            ],
        ),
    )
    repairs.repair_equipment(tmp_path)
    by_name = {r["common_name"]: r for r in _load_all(d).values()}
    german = by_name["German artillery"]
    american = by_name["American artillery"]
    assert {m.get("operating_country") for m in american["event_mentions"]} == {"USA"}
    assert "USA" not in {m.get("operating_country") for m in german["event_mentions"]}
    assert "artillery" not in by_name


def test_ammunition_with_two_origins_is_not_placed(tmp_path):
    """Review M1: 75-mm shells fit the American and the German 75-mm: left for review."""
    d = tmp_path / "equipment"
    d.mkdir()
    _write(d, _rec(EQ1, "75-mm gun", "USA", [_mention(EV1, "a 75-mm gun")]))
    _write(d, _rec(EQ2, "75-mm gun", "DEU", [_mention(EV2, "a 75-mm gun")]))
    _write(d, _rec(EQ3, "75-mm shells", None, [_mention(EV3, "75-mm shells fell")]))
    counts = repairs.repair_equipment(tmp_path)
    assert counts["ammunition_merged"] == 0 and counts["ammunition_unplaced"] == 1
    shells = next(r for r in _load_all(d).values() if r["EquipmentID"] == EQ3)
    assert shells["event_mentions"][0]["component"] == "ammunition"


def test_ammunition_merges_into_its_one_weapon(tmp_path):
    d = tmp_path / "equipment"
    d.mkdir()
    _write(d, _rec(EQ1, "88-mm gun", "DEU", [_mention(EV1, "an 88-mm gun")]))
    _write(d, _rec(EQ3, "88-mm shells", None, [_mention(EV3, "88-mm shells fell")]))
    counts = repairs.repair_equipment(tmp_path)
    assert counts["ammunition_merged"] == 1
    gun = next(r for r in _load_all(d).values() if r["EquipmentID"] == EQ1)
    assert any(m.get("component") == "ammunition" for m in gun["event_mentions"])


def test_capacity_phrase_merges_into_its_carrier_only(tmp_path):
    d = tmp_path / "equipment"
    d.mkdir()
    quote = "an LCT designed to carry three 40-ton tanks"
    _write(
        d,
        _rec(
            EQ1, "LCT", "USA", [_mention(EV1, quote), _mention(EV2, "the LCT beached")]
        ),
    )
    _write(d, _rec(EQ3, "40-ton tank", None, [_mention(EV1, quote)]))
    _write(d, _rec(EQ4, "2.5-ton truck", "USA", [_mention(EV3, "a 2.5-ton truck")]))
    counts = repairs.repair_equipment(tmp_path)
    names = {r["common_name"] for r in _load_all(d).values()}
    assert counts["capacity_merged"] == 1
    assert "40-ton tank" not in names and "2.5-ton truck" in names


def test_attribution_needs_a_word_not_a_substring():
    rec = {"common_name": "mines"}
    assert not repairs.quote_names_item(rec, {"original_text": "he was determined"})
    assert repairs.quote_names_item(rec, {"original_text": "the road was mined"})


@pytest.mark.parametrize(
    "a,b",
    [
        ("US M4 Sherman", "American M4 Sherman"),
        ("Russian T-34", "Soviet T-34"),
        ("English Spitfire", "British Spitfire"),
        ("Allied artillery", "American artillery"),
        ("U.S. artillery", "American artillery"),
    ],
)
def test_one_nation_in_two_words_is_not_vetoed(a, b):
    from src.dedup.find_duplicate_equipment import _owners_differ

    assert not _owners_differ(a, b)


def test_us_with_periods_is_a_nation():
    from src.dedup.find_duplicate_equipment import _owners_differ

    assert naming.nation_of_word("U.S.") == "USA" and naming.owner_word("u.s.")
    assert _owners_differ("U.S. artillery", "German artillery")
    assert not _owners_differ("U.S. artillery", "American artillery")
    assert naming.qualify_generic("U.S. artillery", "USA") == "U.S. artillery"
