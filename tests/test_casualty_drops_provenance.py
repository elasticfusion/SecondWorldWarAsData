"""Casualty drops are reported (one ``report_drop`` per item, with a reason class), an event that
dropped items is not marked processed (retried, then held), every casualty records the paragraph
that holds its quote, and the deterministic causes of drops are fixed."""

import json
import logging
import os
from pathlib import Path
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.extraction import casualties as C  # noqa: E402
from src.extraction import casualty_provenance as prov  # noqa: E402
from src.utils import drop_report as dr  # noqa: E402
from src.utils.chunked_extract import ChunksDropped  # noqa: E402

EV = "01HZZZZZZZZZZZZZZZZZZZZZE0"
S1, S2 = "01HZZZZZZZZZZZZZZZZZZZZZS1", "01HZZZZZZZZZZZZZZZZZZZZZS2"
REPORT = "src.extraction.casualty_provenance.report_drop"

PARSED = {
    "book": "B",
    "author": "A",
    "chapter_title": "The Sixth of June",
    "paragraphs": [
        {"absolute_number": 1, "text": "Gerow landed at Omaha."},
        {
            "absolute_number": 2,
            "text": "Fuel ran short again at dusk; three men were wounded.",
        },
        {"absolute_number": 3, "text": "Bradley watched from the Augusta."},
        {"absolute_number": 4, "text": "Rudder climbed; five were killed."},
    ],
}
REAL = {
    "Chapter": "The Sixth of June",
    "Event": {
        "EventID": EV,
        "Sub-events": [
            {
                "Sub-eventID": S1,
                "Sub-event_fulltext": {"Paragraph_001": "x", "Paragraph_002": "x"},
            },
            {
                "Sub-eventID": S2,
                "Sub-event_fulltext": {"Paragraph_003": "x", "Paragraph_004": "x"},
            },
        ],
    },
}


def _chapter(tmp_path):
    book = tmp_path / "content" / "Patton_at_the_Bulge"
    book.mkdir(parents=True)
    event_file = book / "c-event.json"
    event_file.write_text(json.dumps(REAL))
    (book / "c-parsed.json").write_text(json.dumps(PARSED))
    return event_file


class _ByWindow:
    """Answers each window by its id (keys echoed mangled); a window not named gets nothing."""

    batch_mode = False

    def __init__(self, answers):
        self.answers = answers
        self.prompts = []  # one per LIVE call (a cache hit asks nothing)
        self.cache = {}  # Grok's cache: cache_key -> answer (what _get_cache returns)

    def _get_cache(self, _cache_type="default"):
        return self.cache

    def extract_json(self, prompt, use_cache=True, cache_key=None, **_k):
        if use_cache and cache_key in self.cache:
            return self.cache[cache_key]
        self.prompts.append(prompt)
        answer = {}
        for window, items in self.answers.items():
            if f"[{window}]" in prompt:
                answer = {"mangled": items}
        if cache_key:
            self.cache[cache_key] = answer
        return answer


def _records(directory):
    return [
        json.loads(f.read_text())
        for f in directory.glob("*.json")
        if f.name != "index.json"
    ]


def _item(quote, **kw):
    return {
        "type": "killed",
        "side": "allied",
        "description": "d",
        "original_text": quote,
        **kw,
    }


# --- item 3: every dropped item is reported with its reason class -------------------------------


def test_a_quoteless_item_is_dropped_loudly_with_its_reason():
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV) as ledger:
        kept = C._validate_items(
            [_item("Q one."), _item(""), _item("   "), {"type": "killed"}],
            sub_event_id=S1,
        )
    assert [i["original_text"] for i in kept] == ["Q one."]
    assert ledger.dropped == 3
    calls = [(c.args[1], c.args[2]) for c in rep.call_args_list]
    assert calls.count((dr.MODEL_OUTPUT, "original_text")) == 2
    assert (dr.MODEL_OUTPUT, "description") in calls  # a missing required field
    first = rep.call_args_list[0]
    assert first.args[0] == "casualties"
    assert first.kwargs["sub_event_id"] == S1 and first.kwargs["event_id"] == EV


def test_a_value_outside_the_enum_is_model_output_and_a_null_list_is_not_a_drop():
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV):
        kept = C._validate_items(
            [
                _item("Q one.", type="killed in action"),
                _item("Q two.", impacted_equipment=None, impacted_people=None),
            ],
            sub_event_id=S1,
        )
    assert len(kept) == 1 and "impacted_equipment" not in kept[0]  # null = none
    (call,) = rep.call_args_list
    assert call.args[1:3] == (dr.MODEL_OUTPUT, "type")


def test_a_null_for_a_field_the_prompt_allows_is_a_prompt_contract_drop():
    # the schema accepts a null side/nationality/PersonID/PlaceID today (the prompt allows it); were
    # it tightened, the validator's rejection of that null is the prompt's gap, not the model's
    class _Null:
        validator, instance, message = "type", None, "None is not of type 'string'"

        def __init__(self, field):
            self.absolute_path = [field]

    for name in sorted(prov.PROMPT_ALLOWS_NULL):
        assert prov.classify_validation_error(_Null(name)) == (dr.PROMPT_CONTRACT, name)
    assert prov.classify_validation_error(_Null("type")) == (dr.MODEL_OUTPUT, "type")


def test_a_null_for_a_field_the_prompt_does_not_allow_is_model_output():
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV):
        C._validate_items([_item("Q.", type=None), _item("Q.", description=None)])
    assert [c.args[1:3] for c in rep.call_args_list] == [
        (dr.MODEL_OUTPUT, "type"),
        (dr.MODEL_OUTPUT, "description"),
    ]


def test_the_null_allow_list_is_what_the_prompt_says():
    text = Path("prompts/casualties.yaml").read_text()
    assert "leave both\n    null/unknown" in text  # the nationality / side sentence
    for name in ("PersonID", "PlaceID"):
        assert f'"{name}": "<COPY from Available entities' in text
    assert prov.PROMPT_ALLOWS_NULL == {"side", "nationality", "PersonID", "PlaceID"}


def test_unrecognised_validators_are_classed_code():
    class _E:
        validator = "additionalProperties"
        absolute_path = ["x"]
        message = "m"
        instance = 1

    assert prov.classify_validation_error(_E()) == (dr.CODE, "x")


def test_a_whole_answer_that_is_no_json_or_no_object_is_counted_as_dropped():
    from src.grok_client import GrokNoJsonError

    client = mock.Mock()
    client.extract_json.side_effect = GrokNoJsonError("prose")
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV) as ledger:
        assert C._call_and_parse_casualties(client, "P") == {}
        assert C._casualties_by_sub_event([1]) == {}
        assert C._casualties_by_sub_event({S1: "none"}) == {}
        assert C._casualties_by_sub_event({S1: _item("Q.")})[S1][0]["original_text"]
    assert ledger.dropped == 3
    assert [c.args[1:3] for c in rep.call_args_list] == [
        (dr.MODEL_OUTPUT, "no_json_object"),
        (dr.MODEL_OUTPUT, "not_a_dict"),
        (dr.MODEL_OUTPUT, "items"),
    ]


def test_retries_exhausted_is_a_counted_code_drop():
    client = mock.Mock()
    client.extract_json.side_effect = RuntimeError("boom")
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV) as ledger:
        assert C._call_and_parse_casualties(client, "P") == {}
    assert ledger.dropped == 1
    assert rep.call_args.args[1:3] == (dr.CODE, "retry_exhausted")


def test_a_dropped_item_keeps_the_event_unprocessed_and_the_rest_saved(tmp_path):
    event_file = _chapter(tmp_path)
    client = _ByWindow(
        {
            "P004-P004": [
                _item("five were killed"),
                _item("seven were drowned in the surf"),  # not in the text
            ]
        }
    )
    with (
        mock.patch(REPORT) as rep,
        mock.patch.object(C, "observe_error") as err,
        pytest.raises(ChunksDropped),
    ):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    (rec,) = _records(tmp_path / "casualties")  # the answered item is saved
    assert rec["original_text"] == "five were killed"
    (call,) = rep.call_args_list
    assert call.args[1:3] == (dr.MODEL_OUTPUT, "original_text")
    assert call.kwargs["event_id"] == EV and call.kwargs["sub_event_id"] == "P004-P004"
    assert call.kwargs["quote"].startswith("seven were drowned")
    events = {c.args[1]: c.kwargs for c in err.call_args_list}
    assert events["items_dropped_event"]["event_id"] == EV
    assert "re-run Phase 2" in events["items_dropped_event"]["note"]


def test_one_event_level_alert_and_no_per_sub_event_aggregate():
    with mock.patch(REPORT), mock.patch.object(C, "observe") as obs:
        C._validate_items([_item("")], sub_event_id=S1)
    assert not obs.called  # the event's drops are ONE alert (items_dropped_event)


def test_an_event_with_dropped_items_is_retried_then_held(tmp_path, monkeypatch):
    import phase2_extract as p2
    from src.utils import item_attempts as ia

    monkeypatch.setenv("BOOK_NAME", "Patton_at_the_Bulge")
    monkeypatch.setattr(ia, "max_failed_runs", lambda config=None: 3)
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    event_file = _chapter(tmp_path)
    cfg = {"casualties": {"enabled": True}}
    client = _ByWindow({"P004-P004": [_item("never in the text at all")]})  # one cache
    live = []
    for run in range(4):
        monkeypatch.setenv(ia.RUN_ID_ENV, ia.new_run_id())
        ia.reset_run_state()
        before = len(client.prompts)
        with mock.patch.object(ia, "observe_error"):
            p2._extract_casualties(
                event_file, client, tmp_path, cfg, logging.getLogger("t")
            )
        live.append(len(client.prompts) - before)
        done = p2._is_processed(tmp_path, "casualties", event_file.name)
        assert done is (run >= 2)  # unprocessed twice (retried), held on the third
    # each retry is a NEW ask for the window whose cached answer was bad (it was evicted; the
    # other windows' answers stay cached); once held, nothing is asked
    assert live[0] >= 1 and live[1] == live[2] == 1 and live[3] == 0, live
    assert p2._read_drop_notes(tmp_path, "casualties") == {
        event_file.name: "dropped, needs review"
    }


# --- item 5: the paragraph that holds the quote -------------------------------------------------


def test_a_window_casualty_cites_the_paragraph_that_holds_its_quote(tmp_path):
    event_file = _chapter(tmp_path)
    client = _ByWindow(
        {"P001-P003": [_item("Fuel ran short again at dusk; three men were wounded")]}
    )
    C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    (rec,) = _records(tmp_path / "casualties")
    # sub-event S1 holds paragraphs 1 and 2: the quote is in 2, not its first (1)
    assert rec["source"]["Sub-eventID"] == S1
    assert rec["source"]["paragraph_number"] == 2
    assert rec["source"]["paragraph_numbers"] == [2]
    assert rec["source"]["quote_status"] == "exact"
    assert rec["source"]["book"] == "Patton_at_the_Bulge"  # the folder's slug


def test_a_near_quote_is_stored_as_the_source_passage_and_marked_near(tmp_path):
    event_file = _chapter(tmp_path)
    client = _ByWindow(
        {
            "P001-P003": [
                _item("Fuel ran short again at dusk; three men were all wounded")
            ]
        }
    )
    C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    (rec,) = _records(tmp_path / "casualties")
    assert rec["source"]["quote_status"] == "near"
    assert rec["source"]["paragraph_numbers"] == [2]
    assert (
        rec["original_text"] == "Fuel ran short again at dusk; three men were wounded."
    )


SUB = {
    "Sub-eventID": S1,
    "Sub-event_fulltext": {
        "Paragraph_007": "Gerow landed.",
        "Paragraph_008": "Ten men were killed at the seawall that morning.",
    },
}


def test_the_sub_event_path_locates_the_quote_in_its_paragraphs():
    data = _item("Ten men were killed at the seawall")
    loc = C._quote_location(data, SUB, S1)
    assert loc == {"paragraph_numbers": [8], "quote_status": "exact"}
    near = C._quote_location(
        _item("Ten men were all killed at the seawall that morning"), SUB, S1
    )
    assert near["quote_status"] == "near" and near["paragraph_numbers"] == [8]


def test_an_unlocated_quote_is_kept_stamped_and_warned():
    data = _item("Twenty men drowned off Dog Green")
    with mock.patch.object(prov, "observe_warn_counted") as warn:
        loc = C._quote_location(data, SUB, S1)
    assert loc == {"paragraph_numbers": [], "quote_status": "unlocated"}
    assert "quote_unlocated" in warn.call_args.args
    assert "likely a quote the model made up" in warn.call_args.kwargs["note"]
    rec = C._build_casualty(
        data, EV, S1, "B", "Ch", None, {}, {}, {}, [], {}, location=loc
    )
    assert rec["source"]["quote_status"] == "unlocated"
    assert rec["source"]["paragraph_number"] is None


def test_a_casualty_without_a_quote_is_never_built_and_is_a_counted_drop():
    for blank in ("", "  ", None):
        with pytest.raises(prov.UnquotedCasualty):
            C._build_casualty(
                {"type": "killed", "description": "d", "original_text": blank},
                EV, S1, "B", "Ch", 1, {}, {}, {}, [],
            )  # fmt: skip
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV) as ledger:
        C._observe_build_failed(
            "Ch", S1, {"original_text": ""}, prov.UnquotedCasualty("blank")
        )
        C._observe_build_failed("Ch", S1, _item("Q."), KeyError("x"))
    assert ledger.dropped == 2
    assert [c.args[1] for c in rep.call_args_list] == [dr.MODEL_OUTPUT, dr.CODE]


# --- the deterministic causes -----------------------------------------------------------------


def test_a_count_with_a_comma_and_no_digit_does_not_crash():
    got = C._normalize_count_value("wounded, killed")
    assert got == {
        "value": None,
        "qualifier": "unknown",
        "count_basis": "unparseable_text",
        "original_text": "wounded, killed",
    }
    assert C._normalize_count_value(",")["value"] is None
    assert C._normalize_count_value("1,259,")["value"] == 1259


def test_a_null_count_stays_null_with_a_basis_and_zero_stays_zero():
    assert C._normalize_count_value(None) == {
        "value": None,
        "qualifier": "unknown",
        "count_basis": "not_stated",
    }
    assert C._normalize_counts({"killed": None})["killed"]["value"] is None
    assert (
        C._normalize_count_value({"value": None, "qualifier": "exact"})["qualifier"]
        == "unknown"
    )
    assert C._normalize_count_value(0) == {"value": 0, "qualifier": "exact"}


def test_a_plain_digit_string_is_exact_a_hedged_one_is_not():
    assert C._normalize_count_value("45") == {"value": 45, "qualifier": "exact"}
    assert C._normalize_count_value(" 1,259 ") == {"value": 1259, "qualifier": "exact"}
    assert C._normalize_count_value("about 45")["qualifier"] == "approximately"
    assert C._normalize_count_value("45 men")["qualifier"] == "approximately"


def test_the_organizations_context_is_built_from_the_real_index_shape():
    groups = [("01G0000000000000000000000A", "2nd Infantry Division", ("k",))]
    assert "2nd Infantry Division: 01G0000000000000000000000A" in C._format_index(
        "Organizations", groups
    )
    assert C._format_index("People", {"gerow": "01P"}) == "  People:\n    gerow: 01P\n"
    assert C._format_index("Organizations", []) == ""
    client = mock.Mock()
    client.extract_json.return_value = {}
    client._get_model = None
    C._batch_extract_casualties(
        [{"Sub-eventID": S1, "description": "Ten men were killed."}],
        client, {}, {"omaha": "01PL"}, {}, groups,
    )  # fmt: skip
    prompt = client.extract_json.call_args.args[0]
    assert "2nd Infantry Division: 01G0000000000000000000000A" in prompt
    assert "omaha: 01PL" in prompt


def test_a_prompt_render_failure_raises_and_is_alerted_not_replaced():
    with (
        mock.patch(
            "src.utils.prompt_loader.render_prompt", side_effect=KeyError("schema")
        ),
        mock.patch.object(C, "observe_error") as err,
        pytest.raises(KeyError),
    ):
        C._build_casualties_prompt("ctx", "block")
    assert err.call_args.args[:2] == ("casualties", "prompt_render_failed")
    assert "fix the prompt file" in err.call_args.kwargs["note"]


def test_the_rendered_prompt_requires_the_quote():
    prompt = C._build_casualties_prompt("ctx", "block")
    assert "original_text is REQUIRED" in prompt


def test_the_book_comes_from_the_slug_rule_not_camel_case_splitting():
    path = Path("/x/BreakoutAndPursuit/chapter1-event.json")
    assert C._book_name_from_path(path) == "BreakoutAndPursuit"
    assert C._book_name_from_path(Path("/x/Patton_at_the_Bulge/c-event.json")) == (
        "Patton_at_the_Bulge"
    )
    with mock.patch.object(C, "observe_warn_counted") as warn:
        assert C._book_name_from_path(Path("/x/My Book/c-event.json")) == "unknown"
    assert warn.call_args.args[:2] == ("casualties", "book_unknown")


def test_an_event_without_an_event_id_is_refused_loudly_and_held(monkeypatch):
    from src.extraction import casualties as c

    said = []
    monkeypatch.setattr(c, "observe_error", lambda *a, **k: said.append(a[1]))
    with pytest.raises(
        ChunksDropped
    ):  # phase2_extract counts it and holds it at the limit
        c._event_parts({"Sub-events": []}, "Book", "1")
    assert said == ["event_without_id"]
    event, subs, eid = c._event_parts(
        {"Event": {"EventID": "E1", "Sub-events": [1]}}, "B", "1"
    )
    assert (eid, subs) == ("E1", [1])


# --- cached answers that produced a drop are evicted -------------------------------------------


def _drop_run(tmp_path, items, patch_build=None):
    event_file = _chapter(tmp_path)
    client = _ByWindow({"P004-P004": items})
    with (
        mock.patch(REPORT),
        mock.patch.object(C, "observe_error"),
        mock.patch.object(prov, "observe_warn_counted") as warn,
        pytest.raises(ChunksDropped),
    ):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    return client, warn


def test_a_model_output_drop_evicts_only_its_chunks_cached_answer(tmp_path):
    items = [_item("five were killed"), _item("seven were drowned in the surf")]
    client, warn = _drop_run(tmp_path, items)
    asked = len(client.prompts)
    assert (
        asked >= 2 and len(client.cache) == asked - 1
    )  # the bad window's answer is gone
    evicted = [c for c in warn.call_args_list if c.args[1] == "answers_evicted"]
    assert evicted and evicted[0].kwargs["evicted"] == 1
    assert "no action needed" in evicted[0].kwargs["note"]


def test_a_code_only_drop_does_not_evict(tmp_path):
    event_file = _chapter(tmp_path)
    client = _ByWindow({"P004-P004": [_item("five were killed")]})
    with (
        mock.patch(REPORT),
        mock.patch.object(C, "observe_error"),
        mock.patch.object(C, "_build_casualty", side_effect=KeyError("x")),
        pytest.raises(ChunksDropped),
    ):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    assert len(client.cache) == len(
        client.prompts
    )  # nothing evicted: our bug, not its answer


def test_a_failed_eviction_is_alerted_not_raised():
    ledger = prov.DropLedger(event_id=EV, bad_keys={"k"})
    with mock.patch.object(prov, "observe_warn_counted") as warn:
        assert prov.evict_dropped_answers(object(), ledger) == 0
    assert warn.call_args.args[1] == "evict_failed"
    assert "clear_cache_entry" in warn.call_args.kwargs["note"]


# --- quotes with no words, and how a window quote settled ---------------------------------------


@pytest.mark.parametrize("quote", ["...", " . . . ", "\u2026", "!!", "--"])
def test_a_quote_with_no_words_is_no_quote(quote):
    assert not prov.has_quote(quote)
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV) as ledger:
        assert C._validate_items([_item(quote)], sub_event_id=S1) == []
    assert ledger.dropped == 1 and rep.call_args.args[1:3] == (
        dr.MODEL_OUTPUT,
        "original_text",
    )
    with pytest.raises(prov.UnquotedCasualty):
        C._build_casualty(
            {"type": "killed", "description": "d", "original_text": quote},
            EV, S1, "B", "Ch", 1, {}, {}, {}, [],
        )  # fmt: skip


def test_the_settle_outcome_maps_to_the_quote_status():
    assert prov.settled_location("exact", [2, 3]) == ([2, 3], "exact")
    assert prov.settled_location("repaired", [2]) == ([2], "near")
    assert prov.settled_location("named", [2]) == ([], "unlocated")
    assert prov.settled_location("unquoted", [1, 2]) == ([], "unlocated")
    item = {}
    C._stamp_settled(item, [4], "named")
    assert prov.take_location(item) == {
        "paragraph_numbers": [],
        "quote_status": "unlocated",
    }


def test_a_named_window_item_is_stored_unlocated_with_no_paragraph(tmp_path):
    from src.extraction import windows as W

    event_file = _chapter(tmp_path)
    # (casualty items carry no name key today, so the test names the description) the quote is
    # nowhere in the text; the item's name is: windows.settle stores the naming
    # sentence ("named"), which is not the statement's quote
    item = _item("zzz qqq nothing like the text", description="Rudder")
    client = _ByWindow({"P004-P004": [item]})
    with mock.patch.object(W, "_NAME_KEYS", ("description",)):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    (rec,) = _records(tmp_path / "casualties")
    assert rec["source"]["quote_status"] == "unlocated"
    assert rec["source"]["paragraph_numbers"] == []
    assert rec["source"]["paragraph_number"] is None


# --- a forged location, an oversized quote ------------------------------------------------------


def test_a_location_forged_by_the_model_is_ignored():
    forged = {"paragraph_numbers": [1], "quote_status": "exact"}
    (kept,) = C._validate_items(
        [{**_item("Q one."), prov.LOCATION_KEY: forged}], sub_event_id=S1
    )
    assert prov.LOCATION_KEY not in kept  # stripped before validation
    # and one that got into an item anyway is not believed: only the code's QuoteLocation is
    assert prov.take_location({prov.LOCATION_KEY: forged}) is None
    bad = prov.QuoteLocation(paragraph_numbers=[1] * 51, quote_status="exact")
    assert prov.take_location({prov.LOCATION_KEY: bad}) is None
    bad = prov.QuoteLocation(paragraph_numbers=[0], quote_status="exact")
    assert prov.take_location({prov.LOCATION_KEY: bad}) is None
    bad = prov.QuoteLocation(paragraph_numbers=[1], quote_status="verified")
    assert prov.take_location({prov.LOCATION_KEY: bad}) is None


def test_an_oversized_quote_is_dropped_and_never_matched():
    import time

    huge = "word " * 50_000
    with mock.patch(REPORT) as rep, prov.drop_ledger(EV):
        assert C._validate_items([_item(huge)], sub_event_id=S1) == []
    assert rep.call_args.args[1:3] == (dr.MODEL_OUTPUT, "original_text")
    start = time.monotonic()
    assert prov.locate_quote(huge, {"Paragraph_001": "word " * 100}) == (
        [],
        prov.UNLOCATED,
    )
    assert time.monotonic() - start < 1.0


# --- counts: nothing is cut down or overflows ---------------------------------------------------


def test_a_huge_or_overlong_count_is_unknown_never_truncated_or_a_crash():
    for bad in (10**400, 10**9 + 1, "9" * 5000, "123456789012", "about 99999999999"):
        got = C._normalize_count_value(bad)
        assert got["value"] is None and got["count_basis"] == "invalid_value", bad
    assert C._normalize_count_value(10**9) == {"value": 10**9, "qualifier": "exact"}
    assert C._normalize_count_value(float("inf"))["value"] is None


# --- misc ---------------------------------------------------------------------------------------


def test_a_drop_outside_a_ledger_is_one_counted_warning():
    with mock.patch(REPORT), mock.patch.object(prov, "observe_warn_counted") as warn:
        prov.drop_casualty(dr.CODE, "x", "m")
    assert warn.call_args.args[1] == "drop_without_ledger"


def test_the_identity_echo_is_not_a_sub_event():
    parsed = {"BookID": "B", "RequestID": "R", S1: [_item("Q.")]}
    with mock.patch(REPORT) as rep:
        got = C._casualties_by_sub_event(parsed)
    assert list(got) == [S1] and not rep.called


# --- round 2: batch collect pass, window word cap, real cache, count zeros ----------------------


class _Collecting(_ByWindow):
    """Like ``_ByWindow``, but a live call for a window in ``collect`` is only queued (batch
    collect pass): BatchModeCollecting. Remembers which window each cache key answered.
    """

    def __init__(self, answers):
        super().__init__(answers)
        self.collect = set()
        self.key_window = {}

    def extract_json(self, prompt, use_cache=True, cache_key=None, **k):
        if not (use_cache and cache_key in self.cache):
            from src.grok_client import BatchModeCollecting

            if any(f"[{w}]" in prompt for w in self.collect):
                raise BatchModeCollecting()
            import re

            m = re.search(r"\[(P\d+-P\d+)\]", prompt)
            if m:
                self.key_window[cache_key] = m.group(1)
        return super().extract_json(prompt, use_cache, cache_key, **k)


def test_a_batch_collect_pass_evicts_nothing_the_next_pass_does(tmp_path):
    # P004's cached answer holds an item the validator drops (model_output: its chunk is marked
    # bad while it is read); the other window is uncached and is only queued (batch collect pass)
    event_file = _chapter(tmp_path)
    bad = [_item("five were killed"), _item("five were killed", type="vaporised")]
    client = _Collecting({"P004-P004": bad})
    with (
        mock.patch(REPORT),
        mock.patch.object(C, "observe_error"),
        mock.patch.object(prov, "evict_dropped_answers"),  # seed the cache only
        pytest.raises(ChunksDropped),
    ):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    windows = {w: k for k, w in client.key_window.items()}
    other = next(
        w for w in windows if w != "P004-P004"
    )  # the window holding paragraph 2
    del client.cache[windows[other]]  # uncached again; the bad P004 answer stays cached
    client.collect = {other}
    with (
        mock.patch(REPORT) as rep,
        mock.patch.object(C, "observe_error"),
        pytest.raises(C.BatchModeCollecting),
    ):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    # the bad cached chunk was read (and dropped) on this pass, yet nothing was evicted
    assert rep.call_args_list
    assert windows["P004-P004"] in client.cache
    client.collect = set()
    with (
        mock.patch(REPORT),
        mock.patch.object(C, "observe_error"),
        pytest.raises(ChunksDropped),
    ):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    assert windows["P004-P004"] not in client.cache  # the non-collecting pass evicts it
    assert windows[other] in client.cache


def test_a_window_quote_over_the_word_cap_is_dropped_fast_and_unlocated(tmp_path):
    import time

    event_file = _chapter(tmp_path)
    quote = " ".join(["a"] * 1000)
    client = _ByWindow({"P004-P004": [_item(quote)]})
    start = time.monotonic()
    with (
        mock.patch(REPORT) as rep,
        mock.patch.object(C, "observe_error"),
        pytest.raises(ChunksDropped),
    ):
        C.extract_casualties(event_file, tmp_path, client)  # type: ignore[arg-type]
    assert time.monotonic() - start < 5.0
    assert any(
        c.args[1:3] == (dr.MODEL_OUTPUT, "original_text")
        and "over 300 words" in c.args[3]
        for c in rep.call_args_list
    )
    assert prov.locate_quote(quote, {"Paragraph_001": "a " * 50}) == (
        [],
        prov.UNLOCATED,
    )


def test_eviction_pops_the_entry_of_the_book_scoped_cache_of_a_real_client(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GROK_API_KEY", "test-key")  # no request is made
    from src.grok_client import GrokClient, book_scope
    from src.utils.cache_backend import DiskCacheBackend

    client = GrokClient(DiskCacheBackend(tmp_path / "c"))
    with book_scope("Patton_at_the_Bulge"):
        scoped = client._get_cache("casualties")
        scoped["k1"] = {"a": 1}  # pyright: ignore[reportArgumentType]
        scoped["k2"] = {"a": 2}  # pyright: ignore[reportArgumentType]
    ledger = prov.DropLedger(event_id=EV, bad_keys={"k1"}, book="Patton_at_the_Bulge")
    assert prov.evict_dropped_answers(client, ledger) == 1
    with book_scope("Patton_at_the_Bulge"):
        scoped = client._get_cache("casualties")
        assert "k1" not in scoped and "k2" in scoped


def test_leading_zeros_do_not_make_a_count_overlong():
    assert C._normalize_count_value("0000000000045") == {
        "value": 45,
        "qualifier": "exact",
    }
    assert C._normalize_count_value("0000000000")["value"] == 0
    assert C._normalize_count_value("1" + "0" * 10)["value"] is None
