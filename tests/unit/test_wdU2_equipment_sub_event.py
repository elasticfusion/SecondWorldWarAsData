"""U2: equipment never fabricates a Sub_eventID and never guesses a sub-event."""

from unittest.mock import patch

import src.extraction.equipment as eq


def _se(sid, para):
    return {"Sub-eventID": sid, "Sub-event_fulltext": {f"Paragraph_{para}": "t"}}


def _ev(*subs):
    return {"Event": {"EventID": "E1", "Event_Name": "n", "Sub-events": list(subs)}}


def test_no_match_returns_empty_and_warns_by_reason():
    ev = _ev(_se("S1", 1), _se("S2", 2))
    with patch.object(eq, "observe_warn_counted") as w:
        assert eq._find_sub_event(ev, [99]) == {}
    assert w.call_args.kwargs["key"] == ("no_paragraph_match",)
    assert w.call_args.kwargs["note"]


def test_unsettled_unquoted_item_is_not_guessed():
    ev = _ev(_se("S1", 1), _se("S2", 2))
    with patch.object(eq, "observe_warn_counted") as w:
        assert eq._find_sub_event(ev, []) == {}
        assert eq._find_sub_event(ev, [], "gone") == {}
    assert w.call_args.kwargs["key"] == ("no_paragraphs_unsettled",)


def test_single_sub_event_is_unambiguous():
    ev = _ev(_se("S1", 1))
    with patch.object(eq, "observe_warn_counted") as w:
        assert eq._find_sub_event(ev, [99])["Sub-eventID"] == "S1"
        assert eq._find_sub_event(ev, [])["Sub-eventID"] == "S1"
    w.assert_not_called()


def test_match_and_settled_still_work():
    ev = _ev(_se("S1", 1), _se("S2", 2))
    assert eq._find_sub_event(ev, [2])["Sub-eventID"] == "S2"
    assert eq._find_sub_event(ev, [], "S2")["Sub-eventID"] == "S2"
    assert eq._find_sub_event({"Event": {}}, [1]) == {}


def test_build_mention_has_null_sub_event_id_not_a_minted_one(tmp_path):
    ev = _ev(_se("S1", 1), _se("S2", 2))
    item = eq.EquipmentExtraction(
        common_name="Sherman",
        category="armor",
        original_text="x",
        paragraph_numbers=[99],
    )
    with patch.object(eq, "observe_warn_counted"):
        m = eq._build_mention(item, ev, None, None, None, [], {}, tmp_path)
    assert m["Sub_eventID"] is None
    assert "Sub_event_Name" not in m
