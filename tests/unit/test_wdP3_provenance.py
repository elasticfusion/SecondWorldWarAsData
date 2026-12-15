"""P3: event stamping counts per-event failures (one alert); unquoted observations keep honest
provenance (no paraphrase as original_text, window range, counted warning)."""

import json
from unittest.mock import patch

from src.extraction import event_provenance as ep
from src.extraction import windows as W
from src.extraction.weather_central import (
    _describe_unquoted,
    _extracted_data,
    _is_valid_weather_mention,
    _mention_statement,
)

E1 = "01HZX3K5V8QJ6N4R7T9W2Y0ABC"
E2 = "01HZX3K5V8QJ6N4R7T9W2Y0ABD"


def _ev(path, eid):
    path.write_text(
        json.dumps(
            {
                "Event": {
                    "EventID": eid,
                    "Sub-events": [{"Sub-eventID": "01HZX3K5V8QJ6N4R7T9W2Y0ABE"}],
                }
            }
        )
    )


def test_stamp_counts_every_outcome_and_alerts_once(tmp_path):
    c = tmp_path / "content" / "B"
    c.mkdir(parents=True)
    _ev(c / "a-event.json", E1)
    _ev(c / "b-event.json", E2)
    (c / "c-event.json").write_text("{not json")
    _ev(c / "d-event.json", E1)
    real = ep._write_event

    def flaky(f, sid):
        if f.name == "a-event.json":
            raise OSError("disk")
        return real(f, sid)

    with (
        patch.object(ep, "_build_event_section_index", return_value={E1: "S1"}),
        patch.object(ep, "_write_event", side_effect=flaky),
        patch("src.utils.observe.observe_error") as err,
    ):
        n = ep.stamp_event_source_sections(tmp_path)
    assert n == 1  # d stamped although a failed first / c unreadable
    assert (
        json.loads((c / "d-event.json").read_text())["Event"]["SourceSectionID"] == "S1"
    )
    assert err.call_count == 1
    kw = err.call_args.kwargs
    assert (kw["unknown_event"], kw["unreadable"], kw["write_failed"]) == (1, 1, 1)
    assert kw["scanned"] == 4 and kw["note"]


def test_stamp_clean_run_has_no_error(tmp_path):
    c = tmp_path / "content" / "B"
    c.mkdir(parents=True)
    _ev(c / "a-event.json", E1)
    with (
        patch.object(ep, "_build_event_section_index", return_value={E1: "S1"}),
        patch("src.utils.observe.observe_error") as err,
    ):
        assert ep.stamp_event_source_sections(tmp_path) == 1
    err.assert_not_called()


def test_settle_item_unquoted_records_window_not_paragraphs():
    text = {"Paragraph_001": "a", "Paragraph_002": "b", "Paragraph_003": "c"}
    item = {"weather_description": "fog", "paragraph_numbers": [1, 2, 3]}
    with patch("src.utils.observe.observe_warn_counted") as warn:
        nums = W.settle_item(item, text, "weather", "P001-P003")
    assert nums == [1, 2, 3]  # still usable for attribution
    assert item["paragraph_numbers"] == []
    assert item["quote_status"] == "unquoted"
    assert item["window"] == {"start": 1, "end": 3}
    assert warn.call_args.kwargs["key"] == ("weather",)
    assert warn.call_args.kwargs["note"]


def test_settle_item_unquoted_other_entity_gets_no_schema_keys():
    """Only weather's schema carries quote_status/window; another entity's item is not given keys
    its schema would refuse, but still loses the paragraph credit and is counted."""
    text = {"Paragraph_001": "a", "Paragraph_002": "b"}
    item = {"name": "x", "paragraph_numbers": [1, 2]}
    with patch("src.utils.observe.observe_warn_counted") as warn:
        nums = W.settle_item(item, text, "casualties", "P001-P002")
    assert nums == [1, 2]
    assert item["paragraph_numbers"] == []
    assert "quote_status" not in item and "window" not in item
    assert warn.call_args.kwargs["key"] == ("casualties",)


def test_settle_item_quoted_has_no_unquoted_marks():
    text = {"Paragraph_001": "The fog lifted at dawn."}
    item = {"original_text": "fog lifted at dawn"}
    with patch("src.utils.observe.observe_warn_counted") as warn:
        W.settle_item(item, text, "weather", "P001-P001")
    assert "quote_status" not in item
    warn.assert_not_called()


def test_describe_unquoted_never_copies_the_paraphrase():
    out = _describe_unquoted(
        {"S": [{"weather_description": "fog", "original_text": ""}]}
    )
    m = out["S"][0]
    assert m["original_text"] is None
    assert m["quote_status"] == "unquoted"
    assert _is_valid_weather_mention(
        {"date": "1944-06-06", "weather_description": "fog", **m}
    )[0]


def test_unquoted_provenance_persisted_and_quoted_untouched():
    m = {
        "weather_description": "fog",
        "original_text": None,
        "quote_status": "unquoted",
        "window": {"start": 1, "end": 3},
    }
    ed = _extracted_data(m, "B", "A")
    st = _mention_statement(m)
    for rec in (ed, st):
        assert rec["original_text"] is None
        assert rec["quote_status"] == "unquoted"
        assert rec["window"] == {"start": 1, "end": 3}
    q = _mention_statement({"weather_description": "fog", "original_text": "q"})
    assert "quote_status" not in q


def test_weather_schema_accepts_unquoted_fields():
    from jsonschema import Draft7Validator

    from src.schemas.weather_output import WEATHER_OUTPUT_SCHEMA

    props = WEATHER_OUTPUT_SCHEMA["properties"]
    for sch in (
        props["extracted_data"]["properties"],
        props["event_mentions"]["items"]["properties"],
    ):
        v = Draft7Validator({"type": "object", "properties": sch})
        assert not list(
            v.iter_errors(
                {
                    "quote_status": "unquoted",
                    "window": {"start": 1, "end": 2},
                    "original_text": None,
                }
            )
        )
        assert list(v.iter_errors({"quote_status": "bogus"}))
