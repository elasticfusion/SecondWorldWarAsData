"""PR1: an unquoted equipment item keeps its sub-event; event_provenance not_event / empty index."""

import json
from pathlib import Path
from unittest.mock import patch

from src.extraction import equipment as eq_mod
from src.extraction import event_provenance as ep

P1 = "The 1st Battalion attacked at dawn."
P2 = "A Sherman tank was lost near the bridge."
P3 = "The bridge was captured by noon."


def _event():
    return {
        "Event": {
            "EventID": "E1",
            "Sub-events": [
                {"Sub-eventID": "S1", "Sub-event_fulltext": {"Paragraph_1": P1}},
                {
                    "Sub-eventID": "S2",
                    "Sub-event_fulltext": {"Paragraph_2": P2, "Paragraph_3": P3},
                },
            ],
        }
    }


def _se(event, sid):
    return next(s for s in event["Event"]["Sub-events"] if s["Sub-eventID"] == sid)


def _pinned(item, sid="S2"):
    ev = _event()
    out = eq_mod._pin_all([item], _se(ev, sid))
    return ev, out


def test_unquoted_item_carries_settled_sub_event_and_context():
    item = {"name": "Widget", "original_text": "", "paragraph_numbers": [1]}
    _ev, out = _pinned(item)
    assert len(out) == 1
    assert out[0]["paragraph_numbers"] == []
    assert out[0][eq_mod._SETTLED_SE] == "S2"
    assert out[0][eq_mod._CONTEXT_NUMS] == [2, 3]


def test_quoted_item_unchanged_by_context_keys():
    item = {
        "name": "Sherman",
        "original_text": "A Sherman tank was lost near the bridge.",
    }
    _ev, out = _pinned(item)
    assert out[0]["paragraph_numbers"] == [2]
    assert eq_mod._CONTEXT_NUMS not in out[0]


def _refine(item, ev, response):
    with patch.object(eq_mod, "_call_refine", return_value=response) as call:
        rec = eq_mod._refine_equipment_item(item, ev, None)
    return rec, call


def test_refine_unquoted_uses_window_context_and_clears_model_numbers():
    ev, out = _pinned({"name": "Widget", "original_text": ""})
    resp = {"common_name": "Sherman", "category": "armor", "paragraph_numbers": [1]}
    rec, call = _refine(out[0], ev, resp)
    assert rec["paragraph_numbers"] == []
    assert rec[eq_mod._SETTLED_SE] == "S2"
    assert P2 in call.call_args.args[2]
    assert "extended_text" not in rec  # context only, never stored as a citation


def test_refine_fallback_keeps_settled_sub_event():
    ev, out = _pinned({"name": "Widget", "original_text": ""})
    with patch.object(eq_mod, "_refine_equipment_item", side_effect=ValueError("x")):
        rec = eq_mod._refine_or_fallback(out[0], ev, None)
    assert rec["paragraph_numbers"] == []
    assert rec[eq_mod._SETTLED_SE] == "S2"


def test_find_sub_event_uses_settled_se_when_no_paragraphs():
    ev = _event()
    assert eq_mod._find_sub_event(ev, [], "S2")["Sub-eventID"] == "S2"
    assert eq_mod._find_sub_event(ev, []) == {}  # no guess (see test_wdU2)
    assert eq_mod._find_sub_event(ev, [], "gone") == {}


def test_private_keys_never_reach_validated_item():
    seen = {}

    def fake_validate(d, ctx=None):
        seen.update(d)
        return None

    data = {
        "common_name": "Sherman",
        eq_mod._SETTLED_SE: "S2",
        eq_mod._CONTEXT_NUMS: [2],
    }
    with patch.object(eq_mod, "_validate_and_gate_equipment", fake_validate):
        assert (
            eq_mod._prepare_equipment_item(
                data, _event(), {}, {}, {}, Path("."), {}, None
            )
            is None
        )
    assert eq_mod._SETTLED_SE not in seen and eq_mod._CONTEXT_NUMS not in seen
    assert seen["common_name"] == "Sherman"


def test_equipment_model_has_no_private_fields():
    assert not [f for f in eq_mod.EquipmentExtraction.model_fields if f.startswith("_")]


# --- event_provenance ----------------------------------------------------------------------


def _write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_load_event_distinguishes_unparseable_from_not_event(tmp_path):
    bad, other = tmp_path / "a-event.json", tmp_path / "b-event.json"
    _write(bad, "{nope")
    _write(other, json.dumps({"x": 1}))
    assert ep._load_event(bad) == (None, None)
    data, event = ep._load_event(other)
    assert data == {"x": 1} and event is None
    assert ep._stamp_one_event(bad, {}) == "unreadable"
    assert ep._stamp_one_event(other, {}) == "not_event"


def test_not_event_is_info_only_and_unreadable_alerts(tmp_path):
    _write(tmp_path / "content/b/c-event.json", json.dumps({"x": 1}))
    with (
        patch.object(ep, "_build_event_section_index", return_value={"E9": "S"}),
        patch("src.utils.observe.observe_error") as err,
        patch("src.utils.observe.observe_info") as info,
    ):
        ep.stamp_event_source_sections(tmp_path)
    err.assert_not_called()
    assert info.call_args.args[:2] == ("event_provenance", "not_event_files")
    _write(tmp_path / "content/b/d-event.json", "{nope")
    with (
        patch.object(ep, "_build_event_section_index", return_value={"E9": "S"}),
        patch("src.utils.observe.observe_error") as err,
    ):
        ep.stamp_event_source_sections(tmp_path)
    assert err.call_args.kwargs["unreadable"] == 1
    assert "not_event" not in err.call_args.kwargs


def test_empty_index_warns_once_with_action_and_no_error(tmp_path):
    _write(
        tmp_path / "content/b/c-event.json", json.dumps({"Event": {"EventID": "E1"}})
    )
    with (
        patch.object(ep, "_build_event_section_index", return_value={}),
        patch("src.utils.observe.observe_warn") as warn,
        patch("src.utils.observe.observe_error") as err,
    ):
        assert ep.stamp_event_source_sections(tmp_path) == 0
    err.assert_not_called()
    assert warn.call_count == 1
    assert "build the source sections" in warn.call_args.kwargs["note"]


def test_unknown_event_with_index_keeps_end_alert_with_action(tmp_path):
    _write(
        tmp_path / "content/b/c-event.json", json.dumps({"Event": {"EventID": "E1"}})
    )
    with (
        patch.object(ep, "_build_event_section_index", return_value={"E9": "S"}),
        patch("src.utils.observe.observe_error") as err,
    ):
        ep.stamp_event_source_sections(tmp_path)
    assert err.call_args.kwargs["unknown_event"] == 1
    assert "source-section creation" in err.call_args.kwargs["note"]
