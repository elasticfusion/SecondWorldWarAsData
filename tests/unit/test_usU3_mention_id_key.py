"""U3: batch mentions carry the entity's own mention id key; a refused mention is not counted."""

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


@pytest.mark.parametrize(
    "id_field,key",
    [
        ("DateID", "DateMentionID"),
        ("PlaceID", "MentionID"),
        ("GroupID", "MentionID"),
        ("PersonID", "MentionID"),
    ],
)
def test_mention_id_key_per_entity(id_field, key):
    assert bp.mention_id_key(id_field) == key


def test_dates_mention_is_written_under_date_mention_id(tmp_path):
    f, idf, rec = _record("dates", tmp_path)
    ok = bp._add_event_mention_batch(
        rec, f, new_ulid(), "se", new_ulid(), "ev", META, id_field=idf
    )
    assert ok is True
    (m,) = json.loads(f.read_text(encoding="utf-8"))["event_mentions"]
    assert "DateMentionID" in m and "MentionID" not in m


def test_places_mention_keeps_mention_id(tmp_path):
    f, idf, rec = _record("places", tmp_path)
    assert bp._add_event_mention_batch(
        rec, f, new_ulid(), "se", new_ulid(), "ev", META, id_field=idf
    )
    (m,) = json.loads(f.read_text(encoding="utf-8"))["event_mentions"]
    assert "MentionID" in m


def test_repeat_mention_is_still_processed(tmp_path):
    f, idf, rec = _record("dates", tmp_path)
    args = (rec, f, new_ulid(), "se", new_ulid(), "ev", META)
    assert bp._add_event_mention_batch(*args, id_field=idf)
    assert bp._add_event_mention_batch(*args, id_field=idf)  # repeat: not a refusal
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


def test_id_field_is_required():
    with pytest.raises(TypeError):
        bp._add_event_mention_batch({}, None, "s", "n", "e", "n", META)  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        bp._add_event_mention_batch({}, None, "s", "n", "e", "n", META, id_field="")  # type: ignore[arg-type]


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
                rec, f, new_ulid(), "se", new_ulid(), "ev", META, id_field=idf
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
