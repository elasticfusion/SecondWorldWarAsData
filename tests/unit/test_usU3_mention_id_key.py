"""U3: batch mentions carry no mention id (D38); a refused mention is not counted."""

# pylint: disable=missing-function-docstring,import-outside-toplevel

import json
from unittest.mock import patch

import pytest

from src.extraction import batch_parallel as bp
from src.utils.ids import new_ulid

META = {"book": "B", "author": "A", "series": "S"}


def _record(kind: str, dirpath):
    d = dirpath / kind
    d.mkdir()
    f = d / "x.json"
    rid = new_ulid()
    idf = {"dates": "DateID", "places": "PlaceID"}[kind]
    rec = {idf: rid, "event_mentions": []}
    if kind == "dates":
        rec["date_start"] = "1944-06-06"
    else:
        rec["current_name"] = "Nancy"
    f.write_text(json.dumps(rec), encoding="utf-8")
    return f, idf, rec


def test_no_mention_id_key_is_left():
    """D38: no entity's mention carries an id of its own, so there is no per-entity id key."""
    assert not hasattr(bp, "mention_id_key") and not hasattr(bp, "_MENTION_ID_KEY")


@pytest.mark.parametrize("kind", ["dates", "places"])
def test_a_batch_mention_is_written_without_any_mention_id(tmp_path, kind):
    f, idf, rec = _record(kind, tmp_path)
    ok = bp._add_event_mention_batch(rec, f, new_ulid(), "se", new_ulid(), "ev", META)
    assert ok is True
    (m,) = json.loads(f.read_text(encoding="utf-8"))["event_mentions"]
    assert not [k for k in m if k.endswith("MentionID")]
    assert m["Sub_event_Name"] == "se"


def test_repeat_mention_is_still_processed(tmp_path):
    f, idf, rec = _record("dates", tmp_path)
    args = (rec, f, new_ulid(), "se", new_ulid(), "ev", META)
    assert bp._add_event_mention_batch(*args)
    assert bp._add_event_mention_batch(*args)  # repeat: not a refusal
    assert len(json.loads(f.read_text(encoding="utf-8"))["event_mentions"]) == 1


def _refusing(entity_file, fields, **kw):
    # merged, then the save was refused
    return {"event_mentions": [{"EventID": "e2"}]}, bp.MentionOutcome.REFUSED


def test_refused_mention_is_not_counted_or_linked(tmp_path):
    f, idf, _ = _record("dates", tmp_path)
    links: dict = {}
    seid, eid = new_ulid(), new_ulid()
    with (
        patch.object(bp, "add_event_mention_outcome", _refusing),
        patch.object(bp, "observe_warn_counted") as warn,
    ):
        ok = bp._process_entity_obj(
            {"date_start": "1944-06-06"},
            lambda o: "k",
            lambda o: {"date_start": "1944-06-06"},
            f.parent,
            {"k": f.name},
            idf,
            seid,
            "se",
            eid,
            "ev",
            META,
            "dates",
            links,
        )
    assert ok is False
    assert links == {}
    assert warn.call_args.args[:2] == ("batch_parallel", "mention_refused")
    assert warn.call_args.kwargs["note"]


def test_outcomes_added_repeat_and_wrapper(tmp_path):
    from src.utils.entity_records import MentionOutcome, add_event_mention
    from src.utils.entity_records import add_event_mention_outcome as outcome

    f, _, _ = _record("places", tmp_path)
    fields = {"EventID": new_ulid(), "Sub_eventID": new_ulid(), "original_text": "x"}
    assert outcome(f, dict(fields))[1] is MentionOutcome.ADDED
    assert outcome(f, dict(fields))[1] is MentionOutcome.REPEAT
    assert add_event_mention(f, dict(fields))[1] is False  # wrapper: repeat -> False


def test_future_schema_record_is_skipped_alerted_not_counted_or_linked(tmp_path):
    f, idf, rec = _record("places", tmp_path)
    links: dict = {}
    with (
        patch(
            "src.schemas.schema_contract.read_record",
            return_value=({"event_mentions": []}, "future"),
        ),
        patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        assert (
            bp._add_event_mention_batch(
                rec, f, new_ulid(), "se", new_ulid(), "ev", META
            )
            is False
        )
        ok = bp._process_entity_obj(
            {"current_name": "Nancy"},
            lambda o: "k",
            lambda o: {"current_name": "Nancy"},
            f.parent,
            {"k": f.name},
            idf,
            new_ulid(),
            "se",
            new_ulid(),
            "ev",
            META,
            "places",
            links,
        )
    assert ok is False and links == {}
    assert warn.call_args.args[:2] == (
        "entity_records",
        "mention_skipped_future_schema",
    )
    assert warn.call_args.kwargs["note"]
    assert json.loads(f.read_text(encoding="utf-8"))["event_mentions"] == []
