"""M1/L2: explicit PersonID/PlaceID must be a known id; lower-case echoes are restored (U5)."""

from unittest.mock import patch

from src import json_schemas as js
from src.extraction import casualties as c

KNOWN = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
INVENTED = "01BX5ZZKBKACTAV9WEVGEMMVRY"
SOLE = "01BX5ZZKBKACTAV9WEVGEMMVRZ"


def test_known_id_kept_without_warning():
    with patch.object(c, "observe_warn_counted") as w:
        assert c._resolve_direct_anchor(KNOWN, [], "PersonID", {"a": KNOWN}) == KNOWN
    w.assert_not_called()


def test_invented_id_rejected_and_warned():
    with patch.object(c, "observe_warn_counted") as w:
        assert c._resolve_direct_anchor(INVENTED, [], "PersonID", {"a": KNOWN}) is None
    assert w.call_args.kwargs["key"] == ("PersonID",)
    assert w.call_args.kwargs["note"]


def test_unknown_falls_back_to_sole_resolved_item():
    with patch.object(c, "observe_warn_counted"):
        got = c._resolve_direct_anchor(
            INVENTED, [{"PlaceID": SOLE}], "PlaceID", {"x": KNOWN}
        )
    assert got == SOLE


def test_set_direct_anchors_uses_both_indexes():
    cas = {"impacted_people": [], "impacted_places": []}
    data = {"PersonID": KNOWN, "PlaceID": INVENTED}
    with patch.object(c, "observe_warn_counted"):
        c._set_direct_anchors(cas, data, {"p": KNOWN}, {"q": SOLE})
    assert cas == {"impacted_people": [], "impacted_places": [], "PersonID": KNOWN}


def test_index_cache_follows_a_changed_index():
    idx = {"a": KNOWN}
    assert KNOWN in c._known_ids(idx)
    idx["b"] = INVENTED
    assert INVENTED in c._known_ids(idx)


def test_lowercase_echo_restored_quietly():
    item = {"PersonID": KNOWN.lower(), "PlaceID": "not-an-id"}
    with patch.object(js, "observe_warn_counted") as w:
        assert js.null_invalid_echoed_ids(item, "casualties") == 1
    assert item["PersonID"] == KNOWN
    assert item["PlaceID"] is None
    assert w.call_count == 1


def test_non_ascii_lookalike_cleared():
    item = {"PersonID": "ı" + KNOWN[1:].lower()}
    with patch.object(js, "observe_warn_counted"):
        js.null_invalid_echoed_ids(item, "casualties")
    assert item["PersonID"] is None
