"""WL G9: people/people_groups merge fixes and registry keying."""

import json
from unittest.mock import MagicMock

from src.extraction import people as P
from src.extraction import people_groups as G


def test_awards_repeat_with_different_dates_kept():
    out = P._deduplicate_awards(
        [
            {"award": "Silver Star", "class": None, "date_awarded": "1944-06-06"},
            {"award": "Silver Star", "class": None, "date_awarded": "1945-02-01"},
        ]
    )
    assert len(out) == 2


def test_awards_same_award_merged_and_fields_filled():
    out = P._deduplicate_awards(
        [
            {"award": "Silver Star", "class": None, "date_awarded": "1944"},
            {
                "award": "Silver Star",
                "class": None,
                "date_awarded": "1944-06-06",
                "source_name": "Hall of Valor",
            },
        ]
    )
    assert len(out) == 1
    assert out[0]["date_awarded"] == "1944-06-06"
    assert out[0]["source_name"] == "Hall of Valor"


def test_awards_different_citations_kept():
    out = P._deduplicate_awards(
        [
            {"award": "Bronze Star", "citation_text": "for Bastogne"},
            {"award": "Bronze Star", "citation_text": "for Remagen"},
        ]
    )
    assert len(out) == 2


def test_ranks_earliest_date_wins_and_extra_keys_kept():
    out = P._deduplicate_ranks(
        [
            {"rank": "Captain", "date": "1944-09-01", "branch": "Army"},
            {"rank": "Captain", "date": "1944-03-01", "branch": "Army", "note": "x"},
            {"rank": "Captain", "date": None, "branch": "Army"},
        ]
    )
    assert len(out) == 1
    assert out[0]["date"] == "1944-03-01"
    assert out[0]["note"] == "x"


def test_merge_bio_keeps_group_affiliations_of_both():
    ex = {"group_affiliations": [{"group": "House"}]}
    new = {
        "group_affiliations": [
            {"group": "house", "GroupID": "G1"},
            {"group": "Senate"},
        ]
    }
    P._merge_bio_lists(ex, new)
    names = [a["group"] for a in ex["group_affiliations"]]
    assert names == ["House", "Senate"]
    assert ex["group_affiliations"][0]["GroupID"] == "G1"


def test_registry_is_per_book(tmp_path):
    a = tmp_path / "A" / "chapter1-event.json"
    b = tmp_path / "B" / "chapter1-event.json"
    for f in (a, b):
        f.parent.mkdir()
        f.write_text("{}")
    people_dir = tmp_path / "people"
    people_dir.mkdir()
    P._mark_event_processed(a, people_dir, {}, 1, 0)
    assert P._check_if_processed(a, people_dir) is True
    assert P._check_if_processed(b, people_dir) is False


def test_failed_sub_event_not_marked_processed(tmp_path, monkeypatch):
    ev = tmp_path / "b" / "chapter1-event.json"
    ev.parent.mkdir()
    ev.write_text(
        json.dumps(
            {
                "Chapter": "c",
                "Event": {"EventID": "E", "Sub-events": [{"Sub-eventID": "S"}]},
            }
        )
    )
    marked = MagicMock()
    alerts = MagicMock()
    monkeypatch.setattr(P, "_extract_people_for_sub_event", lambda *a, **k: None)
    monkeypatch.setattr(P, "_mark_event_processed", marked)
    monkeypatch.setattr(P, "observe_error", alerts)
    monkeypatch.setattr(P, "_record_recall_gaps_safe", lambda *a, **k: None)
    monkeypatch.setattr(P, "load_book_metadata", lambda *_: ("b", "a", "s"))
    monkeypatch.setattr(P, "observe_extraction", lambda *a, **k: None)
    P.extract_people(ev, MagicMock(), tmp_path / "out")
    marked.assert_not_called()
    assert alerts.call_args.args[1] == "event_not_marked_processed"


def test_merge_group_copies_scalar_and_list_fields_and_mentions():
    ex = {"event_mentions": [{"original_text": "a", "Sub_eventID": "S1"}]}
    new = {
        "event_mentions": [
            {"original_text": "a", "Sub_eventID": "S1", "MentionID": "M2"},
            {"original_text": "b", "Sub_eventID": "S1"},
        ],
        "aliases": ["X"],
        "constituent_units": ["u1"],
        "nationality": "US",
        "group_type": "unit",
        "parent_organization": "Army",
    }
    m = G._merge_group(ex, new)
    assert len(m["event_mentions"]) == 2
    assert m["aliases"] == ["X"] and m["constituent_units"] == ["u1"]
    assert (m["nationality"], m["group_type"], m["parent_organization"]) == (
        "US",
        "unit",
        "Army",
    )


def test_merge_list_by_id_counts_missing_ids(monkeypatch):
    seen = MagicMock()
    monkeypatch.setattr(G, "observe_warn_counted", seen)
    out = G._merge_list_by_id([], [{"x": 1}, {"PersonID": "P"}], "PersonID")
    assert out == [{"PersonID": "P"}]
    assert seen.call_args.args[1] == "merge_item_without_id"


def test_invalid_item_alert_and_coercion_failure_alert(monkeypatch):
    seen = MagicMock()
    monkeypatch.setattr(G, "observe_warn_counted", seen)
    assert G._validate_group_items([{"bogus": 1}]) == []
    assert seen.call_args.args[1] == "invalid_item_dropped"

    import src.schemas as S

    monkeypatch.setattr(
        S, "strip_unmodeled_keys", MagicMock(side_effect=RuntimeError("x"))
    )
    G._coerce_group_schema_keys({"group_name": "g"})
    assert seen.call_args.args[1] == "key_coercion_failed"
