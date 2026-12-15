"""Group G6: null-safe batch responses, relationship keys, dates dead-path removal, events fixes."""

import json
from unittest import mock

import pytest
from jsonschema import ValidationError

from src.extraction import batch_parallel as bp
from src.extraction import dates as dates_mod
from src.extraction import events as ev


def _place(d, name, pid):
    f = d / f"{name.replace(' ', '_')}.json"
    f.write_text(json.dumps({"PlaceID": pid, "related_places": []}))
    return f


# --- item 1: JSON nulls -------------------------------------------------------------------------
def test_null_lists_in_a_response_do_not_crash():
    out = bp._process_batch_response(
        {"places": [{"sub_event_id": None, "places": None}, None]},
        "places", "places", lambda o: "k", lambda o: {}, None, {}, "PlaceID",
        {}, "E", "n", {}, "places",
    )  # fmt: skip
    assert out == {"count": 0, "links": {}}
    assert (
        bp._process_batch_response(
            {"places": None}, "places", "places", lambda o: "k", lambda o: {}, None,
            {}, "PlaceID", {}, "E", "n", {}, "places",
        )["count"]
        == 0
    )  # fmt: skip
    assert bp._count_preserved_seids({"places": None}, "places") == 0


def test_null_relationship_fields_are_counted_not_raised(tmp_path):
    with mock.patch.object(bp, "observe_warn_counted") as warn:
        for rel in ({"type": "near", "from": None, "to": None}, {"type": None}, "x"):
            assert bp._process_one_relationship(rel, tmp_path, {}) is False
    reasons = {c.kwargs["reason"] for c in warn.call_args_list}
    assert reasons == {"missing_endpoint", "invalid_type", "not_an_object"}
    bp._process_place_relationships(
        {"places": [{"relationships": None}, {"relationships": [None]}]}, tmp_path, {}
    )
    bp._process_place_relationships({"places": None}, tmp_path, {})


# --- item 2: multi-word keys --------------------------------------------------------------------
def test_multi_word_place_relationship_is_written_with_the_index_key(tmp_path):
    from src.utils.text_utils import normalize_name

    a = _place(tmp_path, "Saint Lo", "01A")
    _place(tmp_path, "Omaha Beach", "01B")
    index = {
        normalize_name("Saint-Lô"): a.name,
        normalize_name("Omaha Beach"): "Omaha_Beach.json",
    }
    rel = {"type": "near", "from": "Saint-Lô", "to": "Omaha Beach"}
    assert bp._process_one_relationship(rel, tmp_path, index) is True
    assert json.loads(a.read_text())["related_places"] == [
        {"PlaceID": "01B", "relationship": "near"}
    ]


def test_unmatched_endpoint_is_counted(tmp_path):
    with mock.patch.object(bp, "observe_warn_counted") as warn:
        rel = {"type": "near", "from": "Nowhere Town", "to": "Else Where"}
        assert bp._process_one_relationship(rel, tmp_path, {}) is False
    assert warn.call_args.kwargs["reason"] == "unmatched_endpoint"


# --- item 3: dates ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "extract_dates",
        "_extract_dates_for_sub_event",
        "create_date_prompt",
        "_add_event_mention",
        "DateOutput",
        "_filter_invalid_dates",
    ],
)
def test_the_dead_legacy_dates_extractor_is_gone(name):
    assert not hasattr(dates_mod, name)


def test_zulu_z_only_for_a_zulu_source():
    f = dates_mod._build_normalized_datetime
    assert (
        f({"date_start": "1944-06-06", "time_start": "06:30"}) == "1944-06-06T06:30:00"
    )
    assert (
        f({"date_start": "1944-06-06", "time_start": "06:30", "time_source": "German"})
        == "1944-06-06T06:30:00"
    )
    assert (
        f({"date_start": "1944-06-06", "time_start": "06:30", "time_source": "Zulu"})
        == "1944-06-06T06:30:00Z"
    )
    assert f({"date_start": "1944-06-06"}) == "1944-06-06T00:00:00Z"
    assert f({"date_start": "summer-1944"}) is None


# --- item 4: events -----------------------------------------------------------------------------
def test_retry_prompt_names_the_real_key():
    p = ev._build_retry_prompt("p", "err", False)
    assert '"paragraph_numbers"' in p and '"paragraphs"' not in p


def test_no_processing_summary_writer():
    assert not hasattr(ev, "_write_processing_summary")


def test_a_chunk_validation_error_is_alerted_and_the_others_kept(tmp_path):
    paras = [{"absolute_number": i, "text": f"t{i}"} for i in range(1, 21)]
    parsed = {"book": "B", "chapter_title": "C", "paragraphs": paras}
    good = {"Event": {"Sub-events": []}}
    calls = iter([ValidationError("bad"), good, good])

    def chunk(*a):
        r = next(calls)
        if isinstance(r, Exception):
            raise r
        return r

    with (
        mock.patch.object(ev, "_extract_chunk", side_effect=chunk),
        mock.patch.object(ev, "_split_paragraphs", return_value=[[1], [2], [3]]),
        mock.patch.object(ev, "_merge_event_results", return_value={"Event": {}}),
        mock.patch.object(ev, "_save_event_output", return_value="saved") as save,
        mock.patch.object(ev, "observe_error") as alert,
    ):
        out = ev._auto_split_and_extract(
            parsed, tmp_path / "p.json", tmp_path, object()
        )
    assert out == "saved"
    assert alert.call_args.args[:2] == ("events", "chunk_invalid")
    assert alert.call_args.kwargs["chunk"] == 1
    assert save.call_args.args[0]["_partial"] is True
