"""Every entity merge unions mentions by ONE rule (src/utils/entity_records.merge_mentions) and keeps
each kept mention intact - its quote, locator and links are what provenance validation checks
(scripts/validate_provenance). Reviewed 2026-11-11: the Dedup Review UI used a different key and
deleted secondaries before writing the primary; bibliography collapsed every unnumbered note of a
sub-event into one."""

import copy
import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from src.utils.entity_records import (  # noqa: E402
    citation_identity,
    merge_mentions,
)


def _m(seid, text, mid, spelling="Sub_eventID", eid="E1", **kw):
    return {
        "MentionID": mid,
        "EventID": eid,
        spelling: seid,
        "original_text": text,
        **kw,
    }


# real ids for the merges, which bring each record to the current schema first (D2-7)
EV = "01M00000000000000000000001"
SE1, SE2 = "01M00000000000000000000051", "01M00000000000000000000052"
MA, MB, MC = (
    "01M0000000000000000000000A",
    "01M0000000000000000000000B",
    "01M0000000000000000000000C",
)


# --- the rule ------------------------------------------------------------------------------------


def test_the_same_statement_of_a_sub_event_is_one_mention():
    into = [_m("S1", "Gerow landed at Omaha.", "M1")]
    assert merge_mentions(into, [_m("S1", "gerow  landed at Omaha", "M2")]) == 0
    assert [m["MentionID"] for m in into] == ["M1"]


def test_every_distinct_statement_of_a_sub_event_is_kept():
    into = [_m("S1", "first statement", "M1")]
    assert merge_mentions(into, [_m("S1", "second statement", "M2")]) == 1
    assert [m["MentionID"] for m in into] == ["M1", "M2"]


def test_the_same_statement_in_another_sub_event_is_kept():
    into = [_m("S1", "heavy seas", "M1")]
    assert merge_mentions(into, [_m("S2", "heavy seas", "M2")]) == 1


def test_quote_less_mentions_are_told_apart_by_what_they_say():
    into = [_m("S1", "a statement", "M1"), _m("S1", "", "M2", context="rain at dawn")]
    # a different quote-less statement of the same sub-event is kept
    assert merge_mentions(into, [_m("S1", None, "M3", context="fog by noon")]) == 1
    # the same one re-applied (a resumed chapter mints a new MentionID) is not
    assert merge_mentions(into, [_m("S1", "", "M9", context="rain at dawn")]) == 0
    assert [m["MentionID"] for m in into] == ["M1", "M2", "M3"]


def test_a_re_applied_chapter_does_not_stack_quote_less_mentions(tmp_path):
    import json

    from src.extraction import batch_parallel as bp

    rec_file = tmp_path / "people" / "x.json"
    rec_file.parent.mkdir()
    record = {
        "name": "X",
        "PersonID": "01HZZZZZZZZZZZZZZZZZZZZZP1",
        "event_mentions": [],
    }
    rec_file.write_text(json.dumps(record))
    for _ in range(2):  # the same cached answer applied twice
        bp._add_event_mention_batch(
            record,
            rec_file,
            "01HZZZZZZZZZZZZZZZZZZZZZS1",
            "",
            "01HZZZZZZZZZZZZZZZZZZZZZE0",
            "C",
            {"book": "B"},
            source_obj=None,
        )
    assert len(json.loads(rec_file.read_text())["event_mentions"]) == 1


def test_both_sub_event_spellings_are_one_identity():
    into = [_m("S1", "q", "M1")]
    assert merge_mentions(into, [_m("S1", "q", "M2", spelling="Sub-eventID")]) == 0


def test_mentions_without_a_sub_event_are_told_apart_by_their_quote():
    into = [_m(None, "Force U was marshaled", "M1")]
    added = merge_mentions(
        into,
        [
            _m(None, "FORCE U  was marshaled.", "M2"),
            _m(None, "a different passage", "M3"),
        ],
    )
    assert added == 1 and [m["MentionID"] for m in into] == ["M1", "M3"]


def test_a_kept_mention_is_copied_untouched():
    m = _m("S2", "q", "M2", paragraph_numbers=[7], book="B", chapter="C")
    snapshot = copy.deepcopy(m)
    into = [_m("S1", "q", "M1")]
    merge_mentions(into, [m])
    assert into[-1] == snapshot


def test_unnumbered_notes_of_a_sub_event_are_distinct_citations():
    a = {
        "EventID": "E1",
        "Sub-eventID": "S1",
        "reference_number": "",
        "verbatim_reference": "A",
    }
    b = dict(a, verbatim_reference="B")
    into = [a]
    assert merge_mentions(into, [b], citation_identity) == 1
    numbered = dict(a, reference_number="4", verbatim_reference="text")
    assert citation_identity(numbered) == citation_identity(
        dict(numbered, verbatim_reference="x")
    )


def test_bibliography_reconcile_keeps_distinct_unnumbered_notes():
    from src.extraction.bibliography import _merge_bib_records

    m1 = {
        "EventID": "E1",
        "Sub-eventID": "S1",
        "reference_number": "",
        "verbatim_reference": "A",
    }
    m2 = dict(m1, verbatim_reference="B")
    merged = _merge_bib_records(
        [
            {"BibliographyID": "1", "mentions": [m1]},
            {"BibliographyID": "2", "mentions": [m2, m1]},
        ]
    )
    assert merged["mentions"] == [m1, m2]


# --- the merge paths use it ----------------------------------------------------------------------


def test_dedup_auto_merge_unions_by_the_rule(tmp_path):
    # real ids: the merge brings both records to the current schema first (D2-7)
    EV = "01M00000000000000000000001"
    SE1, SE2 = "01M00000000000000000000051", "01M00000000000000000000052"
    import json

    from src.dedup import merge as M

    d = tmp_path / "places"
    d.mkdir()
    a = {
        "PlaceID": "01M00000000000000000000001",
        "name": "Caen",
        "event_mentions": [_m(SE1, "q1", "01M0000000000000000000000A", eid=EV)],
    }
    b = {
        "PlaceID": "01M00000000000000000000002",
        "name": "caen",
        "event_mentions": [
            _m(SE1, "q1", "01M0000000000000000000000B", eid=EV),
            _m(SE2, "q2", "01M0000000000000000000000C", eid=EV, paragraph_numbers=[4]),
        ],
    }
    (d / "a.json").write_text(json.dumps(a))
    (d / "b.json").write_text(json.dumps(b))
    with (
        mock.patch.object(
            M,
            "_write_entity_guarded",
            side_effect=lambda f, data: f.write_text(json.dumps(data)) or True,
        ),
        mock.patch.object(M, "_backup_before_delete", return_value=True),
        mock.patch.object(M, "_notify_deletion"),
    ):
        M.merge_generic(
            d, [{"filename": "a.json"}, {"filename": "b.json"}], 0, "PlaceID"
        )
    merged = json.loads((d / "a.json").read_text())
    assert [m["MentionID"] for m in merged["event_mentions"]] == [
        "01M0000000000000000000000A",
        "01M0000000000000000000000C",
    ]
    assert merged["event_mentions"][1]["paragraph_numbers"] == [4]
    assert not (d / "b.json").exists()


def test_people_merge_unions_by_the_rule():
    from src.extraction.people import _merge_person

    existing = {"event_mentions": [_m("S1", "q", "M1")]}
    _merge_person(
        existing, {"event_mentions": [_m("S1", "q", "M2"), _m("S2", "y", "M3")]}
    )
    assert [m["MentionID"] for m in existing["event_mentions"]] == ["M1", "M3"]


@pytest.fixture
def ui():
    import lambda_handlers.dedup_ui_handler as h

    return h


def _storage(files):
    st = mock.Mock()
    st.read_json.side_effect = lambda path: copy.deepcopy(files[path])
    return st


def test_the_review_ui_merge_unions_by_the_rule_and_writes_before_deleting(
    ui, monkeypatch
):
    monkeypatch.setattr(ui, "_append_to_manifest", mock.Mock())
    monkeypatch.setattr(
        ui, "_rebase_event_refs", mock.Mock(return_value=ui.RebaseOutcome())
    )
    prefix = ui.ENTITY_PREFIXES["places"]
    st = _storage(
        {
            f"{prefix}/index.json": {},
            f"{prefix}/a.json": {
                "PlaceID": "01M00000000000000000000001",
                "name": "Caen",
                "event_mentions": [_m(SE1, "q1", MA, eid=EV)],
            },
            f"{prefix}/b.json": {
                "PlaceID": "01M00000000000000000000002",
                "name": "caen",
                "event_mentions": [
                    _m(SE1, "q1", MB, eid=EV),
                    _m(SE2, "q2", MC, eid=EV),
                ],
            },
        }
    )
    calls = []
    st.write_json.side_effect = lambda path, data: calls.append(("write", path, data))
    st.delete.side_effect = lambda path: calls.append(("delete", path))
    ui._merge_files("places", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st)
    kinds = [c[0] for c in calls]
    assert kinds[-1] == "delete" and set(kinds[:-1]) == {"write"}
    assert calls[0][1] == f"{prefix}/a.json"  # the survivor first, the index after it
    assert [m["MentionID"] for m in calls[0][2]["event_mentions"]] == [MA, MC]


def test_a_failed_primary_write_deletes_nothing(ui, monkeypatch):
    monkeypatch.setattr(ui, "_rebase_event_refs", mock.Mock())
    prefix = ui.ENTITY_PREFIXES["places"]
    st = _storage(
        {
            f"{prefix}/index.json": {},
            f"{prefix}/a.json": {
                "PlaceID": "01M00000000000000000000001",
                "event_mentions": [],
            },
            f"{prefix}/b.json": {
                "PlaceID": "01M00000000000000000000002",
                "event_mentions": [_m(SE2, "q", MC, eid=EV)],
            },
        }
    )
    st.write_json.side_effect = RuntimeError("s3 down")
    with pytest.raises(RuntimeError):
        ui._merge_files(
            "places", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st
        )
    st.delete.assert_not_called()
    ui._rebase_event_refs.assert_not_called()


def test_a_primary_write_the_guard_refuses_deletes_nothing(ui, monkeypatch):
    """M2: storage.write_json returning False (its guard refused) stops before any delete."""
    monkeypatch.setattr(ui, "_rebase_event_refs", mock.Mock())
    prefix = ui.ENTITY_PREFIXES["places"]
    st = _storage(
        {
            f"{prefix}/index.json": {},
            f"{prefix}/a.json": {
                "PlaceID": "01M00000000000000000000001",
                "name": "Caen",
            },
            f"{prefix}/b.json": {
                "PlaceID": "01M00000000000000000000002",
                "name": "caen",
                "event_mentions": [_m(SE2, "q", MC, eid=EV)],
            },
        }
    )
    st.write_json.return_value = False
    out = ui._merge_files(
        "places", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st
    )
    assert out["statusCode"] == 422
    st.delete.assert_not_called()
    ui._rebase_event_refs.assert_not_called()


# --- alt_title in both places (2026-11-14: 4 reconcile merges rejected by the write guard) -------


def test_a_merge_that_fills_alt_title_fills_both_copies():
    from src.extraction.bibliography import _merge_bib_records

    poor = {
        "BibliographyID": "1",
        "title": "KTB",
        "alt_title": None,
        "citation": {"title": "KTB", "alt_title": None},
        "mentions": [],
    }
    rich = {
        "BibliographyID": "2",
        "title": "KTB",
        "alt_title": "Fifteenth Army, War Diary",
        "citation": {"title": "KTB", "alt_title": "Fifteenth Army, War Diary"},
        "mentions": [],
    }
    merged = _merge_bib_records([poor, rich])
    assert (
        merged["alt_title"]
        == merged["citation"]["alt_title"]
        == "Fifteenth Army, War Diary"
    )
    assert poor["citation"]["alt_title"] is None  # the shard itself is untouched


def test_drifted_copies_are_aligned_on_merge():
    from src.extraction.bibliography import _merge_bib_records

    drifted = {
        "BibliographyID": "1",
        "alt_title": "top",
        "citation": {"alt_title": "cit"},
        "mentions": [],
    }
    merged = _merge_bib_records([drifted])
    assert merged["alt_title"] == merged["citation"]["alt_title"] == "cit"


def test_the_merged_record_passes_the_write_guard(tmp_path):
    from pathlib import Path

    from src.extraction.bibliography import _merge_bib_records
    from src.utils.file_lock import _bibliography_alt_title_ok

    poor = {
        "BibliographyID": "1",
        "alt_title": None,
        "citation": {"alt_title": None},
        "mentions": [],
    }
    rich = {
        "BibliographyID": "2",
        "alt_title": "X",
        "citation": {"alt_title": "X"},
        "mentions": [],
    }
    merged = _merge_bib_records([poor, rich])
    assert _bibliography_alt_title_ok(
        merged, "bibliography", Path("b.json"), "s", False
    )
