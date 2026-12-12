"""RA: own-key repair is top-level only, mention references are never minted, related_places
items without an id are dropped, and sub-event key spellings fingerprint alike."""

import re

from src.extraction.places import drop_idless_related_places
from src.schemas.version_steps import rename_mention_sub_event
from src.utils.entity_records import (
    canonical_event_mention,
    merge_mentions,
    mention_identity,
)
from src.utils.json_validator import fix_invalid_ulids

ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def test_top_level_own_key_minted():
    out = fix_invalid_ulids({"PlaceID": "bad"}, "PlaceID")
    assert ULID_RE.match(out["PlaceID"])


def test_list_of_records_own_key_minted():
    out = fix_invalid_ulids([{"PlaceID": "bad"}, {"PlaceID": "bad"}], "PlaceID")
    assert ULID_RE.match(out[0]["PlaceID"]) and out[0]["PlaceID"] == out[1]["PlaceID"]


def test_nested_same_named_keys_are_references():
    rec = {
        "PlaceID": "bad",
        "related_places": [{"PlaceID": "bad2", "relationship": "near"}],
        "containedInPlace": [{"PlaceID": "bad3"}],
        "containsPlace": [{"PlaceID": ULID}],
    }
    out = fix_invalid_ulids(rec, "PlaceID")
    assert ULID_RE.match(out["PlaceID"])
    assert out["related_places"][0]["PlaceID"] is None
    assert out["containedInPlace"][0]["PlaceID"] is None
    assert out["containsPlace"][0]["PlaceID"] == ULID


def test_nested_person_and_group_references():
    out = fix_invalid_ulids(
        {"GroupID": "x", "members": [{"GroupID": "y", "PersonID": "z"}]}, "GroupID"
    )
    assert ULID_RE.match(out["GroupID"])
    assert out["members"][0] == {"GroupID": None, "PersonID": None}


def test_legacy_mention_ids_are_neither_minted_nor_dropped():
    rec = {
        "PersonID": ULID,
        "event_mentions": [
            {
                "MentionID": "bad",
                "PlaceMentionID": "bad",
                "DateMentionID": "bad",
                "WeatherMentionID": "bad",
                "PeopleGroupMentionID": "bad",
            }
        ],
    }
    m = fix_invalid_ulids(rec, "PersonID")["event_mentions"][0]
    # D38: no mention id exists any more, so none is minted and none is dropped: an old record's
    # legacy keys are left exactly as they are
    for k in (
        "MentionID",
        "PlaceMentionID",
        "DateMentionID",
        "WeatherMentionID",
        "PeopleGroupMentionID",
    ):
        assert m[k] == "bad"


def test_no_own_mention_keys_by_default_but_extra_own_keys_still_mint():
    out = fix_invalid_ulids([{"EventMentionID": "bad", "FooMentionID": "bad"}])
    assert out[0] == {
        "EventMentionID": "bad",
        "FooMentionID": "bad",
    }  # nothing is minted
    out = fix_invalid_ulids({"DateMentionID": "bad"}, extra_own_keys={"DateMentionID"})
    assert ULID_RE.match(out["DateMentionID"])


def test_drop_idless_related_places_counted(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.extraction.places.observe_warn_counted", lambda *a, **k: calls.append(a)
    )
    rec = {
        "related_places": [{"PlaceID": None}, {"PlaceID": ULID, "relationship": "x"}]
    }
    assert drop_idless_related_places(rec) == 1
    assert rec["related_places"] == [{"PlaceID": ULID, "relationship": "x"}]
    assert len(calls) == 1
    assert drop_idless_related_places({}) == 0


def test_fingerprint_same_for_old_and_new_spelling():
    old = {"Sub-eventID": ULID, "EventID": ULID, "role": "commander"}
    new = {"Sub_eventID": ULID, "EventID": ULID, "role": "commander"}
    assert mention_identity(old) == mention_identity(new)
    into = [old]
    assert merge_mentions(into, [new]) == 0
    assert len(into) == 1


def test_canonical_falsy_new_value_promotes_old():
    out = canonical_event_mention({"Sub_eventID": None, "Sub-eventID": ULID})
    assert out == {"Sub_eventID": ULID}
    out = canonical_event_mention({"Sub_eventID": "", "Sub-eventID": ULID})
    assert out == {"Sub_eventID": ULID}


def test_canonical_conflicting_truthy_values_both_kept():
    m = {"Sub_eventID": "A", "Sub-eventID": "B"}
    assert canonical_event_mention(m) == m


def test_rename_falsy_new_value_promotes_old():
    rec = {"event_mentions": [{"Sub_eventID": None, "Sub-eventID": ULID}]}
    assert rename_mention_sub_event(rec)["event_mentions"][0] == {"Sub_eventID": ULID}
    rec = {"event_mentions": [{"Sub_eventID": "A", "Sub-eventID": "B"}]}
    assert rename_mention_sub_event(rec)["event_mentions"][0] == {
        "Sub_eventID": "A",
        "Sub-eventID": "B",
    }
