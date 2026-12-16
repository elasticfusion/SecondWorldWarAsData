"""Dates validated against the requirements (2026-12-16, owner "fix them all"): 555 stored dates on
dev, 1,600 mentions: provenance and links all sound, but dates claimed more precision than the
source states (a season stored as a day, a month as its first day, a year as January 1st, a year or
month form labelled "exact", two forms the resolver could not bound). The record's identity
(date_start) is untouched; its interval and label are honest."""

import json
import os
from pathlib import Path

os.environ.setdefault("S3_BUCKET", "test-bucket")

import pytest  # noqa: E402

from src.extraction import date_precision as dp  # noqa: E402
from src.extraction.date_resolution import resolve_date_interval  # noqa: E402


def _r(ds, prec, text, end=None):
    new, _ = dp.refine(
        {
            "date_start": ds,
            "date_end": end,
            "date_precision": prec,
            "original_text": text,
        }
    )
    return (
        new["resolved_earliest"][:10] if new["resolved_earliest"] else None,
        new["resolved_latest"][:10] if new["resolved_latest"] else None,
        new["date_precision"],
    )


@pytest.mark.parametrize(
    "ds,prec,text,want",
    [
        # a season Grok wrote as a day
        (
            "1940-06-21",
            "summer",
            "the summer of 1940",
            ("1940-06-01", "1940-08-31", "summer"),
        ),
        (
            "1941-03-20",
            "spring",
            "during the spring of 1941",
            ("1941-03-01", "1941-05-31", "spring"),
        ),
        # a month / a year written as the first day
        (
            "1919-05-01",
            "exact",
            "In May 1919 Marshall was appointed",
            ("1919-05-01", "1919-05-31", "month"),
        ),
        (
            "1933-01-01",
            "exact",
            "in 1933 was made Chief",
            ("1933-01-01", "1933-12-31", "year"),
        ),
        # a day that IS stated stays a day
        (
            "1944-06-01",
            "exact",
            "On 1 June 1944 the division",
            ("1944-06-01", "1944-06-01", "exact"),
        ),
        (
            "1944-06-01",
            "exact",
            "on June 1st the division",
            ("1944-06-01", "1944-06-01", "exact"),
        ),
        (
            "1944-06-01",
            "exact",
            "on the first of June",
            ("1944-06-01", "1944-06-01", "exact"),
        ),
        # "June 1944" and "the 1st Division" do not state day 1
        (
            "1944-06-01",
            "exact",
            "In June 1944 the 1st Division",
            ("1944-06-01", "1944-06-30", "month"),
        ),
        ("1944-06-06", "exact", "In June 1944", ("1944-06-06", "1944-06-06", "exact")),
        # early/mid/late: the third of the month the quote names, else of the stated year, else unresolved
        (
            "1941-01-01",
            "early",
            "early in January 1941",
            ("1941-01-01", "1941-01-10", "early"),
        ),
        ("1941-05-05", "late", "late in 1941", ("1941-09-01", "1941-12-31", "late")),
        ("1700-01-01", "early", "since the eighteenth century", (None, None, "early")),
        # self-describing forms: labelled for what they are
        ("1917", "exact", "in 1917", ("1917-01-01", "1917-12-31", "year")),
        ("1940-11", "exact", "in November 1940", ("1940-11-01", "1940-11-30", "month")),
        # forms the resolver could not bound
        (
            "1943-Q2",
            "exact",
            "the second quarter of 1943",
            ("1943-04-01", "1943-06-30", "quarter"),
        ),
        (
            "late-1944-06-09",
            "late",
            "at the end of 9 June",
            ("1944-06-09", "1944-06-09", "late"),
        ),
    ],
)
def test_the_interval_and_label_say_only_what_the_source_states(ds, prec, text, want):
    assert _r(ds, prec, text) == want


def test_a_stated_range_is_left_alone():
    assert _r("1940-09", "exact", "September and October", end="1940-10")[:2] == (
        "1940-09-01",
        "1940-10-31",
    )


def test_a_label_the_model_left_empty_stays_empty_for_a_stated_day():
    assert _r("1944-01-30", None, "A week later, with the publication")[2] is None


def test_the_identity_is_never_changed():
    record = {
        "date_start": "1940-06-21",
        "date_precision": "summer",
        "original_text": "the summer of 1940",
    }
    dp.apply_refined(record)
    assert record["date_start"] == "1940-06-21"
    assert record["resolved_earliest"].startswith("1940-06-01")


def test_a_capitalised_month_only_a_verb_is_not_a_month():
    assert dp.names_month("In May 1919", 5) and not dp.names_month("he may go", 5)
    assert not dp.names_month("the march on Paris", 3) and dp.names_month(
        "In March 1944", 3
    )
    assert dp.names_month("on 6 Jun. 1944", 6)


def test_the_resolver_reads_quarters_and_a_day_with_a_third():
    assert resolve_date_interval("1943-q2")[:2] == (
        "1943-04-01T00:00:00",
        "1943-06-30T23:59:59",
    )
    assert resolve_date_interval("late-1944-06-09")[2] == "precision_rule"


def _tree(tmp_path, records):
    d = tmp_path / "dates"
    d.mkdir(parents=True)
    for name, rec in records.items():
        (d / name).write_text(json.dumps(rec))
    return tmp_path


def test_the_stored_dates_are_repaired_once(tmp_path):
    rec = {
        "DateID": "01M9CC1MWZ3JD1E0N12H7T537T",
        "date_start": "1919-05-01",
        "date_precision": "exact",
        "original_text": "In May 1919 Marshall was appointed aide",
        "resolved_earliest": "1919-05-01T00:00:00",
        "resolved_latest": "1919-05-01T23:59:59",
        "resolution_method": "precision_rule",
        "event_mentions": [],
    }
    good = dict(
        rec,
        DateID="01M9CC1MWZ3JD1E0N12H7T537U",
        date_start="1919-05-06",
        original_text="On 6 May 1919",
        resolved_earliest="1919-05-06T00:00:00",
        resolved_latest="1919-05-06T23:59:59",
    )
    out = _tree(tmp_path, {"19190501_a.json": rec, "19190506_b.json": good})
    from src.extraction import date_precision

    counts = date_precision.repair_dates(out)
    assert counts["dates_checked"] == 2 and counts["dates_refined"] == 1
    fixed = json.loads((out / "dates" / "19190501_a.json").read_text())
    assert fixed["date_precision"] == "month" and fixed["resolved_latest"].startswith(
        "1919-05-31"
    )
    assert fixed["date_start"] == "1919-05-01"
    assert date_precision.repair_dates(out)["dates_refined"] == 0  # idempotent


def test_the_link_pass_runs_the_date_repair():
    import inspect

    from src.extraction import sub_event_links

    assert "date_precision.repair_dates" in inspect.getsource(
        sub_event_links.link_sub_events
    )


def test_an_empty_label_stays_empty_for_a_month_form():
    assert _r("1944-06", None, "in June 1944")[2] is None


def test_a_quote_that_names_another_month_is_never_widened_to_the_year():
    # reviewer: "early in July 1944" on an early / 1944-09-01 record was widened to Jan-Apr
    assert _r("1944-09-01", "early", "early in July 1944")[:2] == (None, None)
    # "March 1933" on a 1933-01-01 record: the day stands as stated (nothing is collapsed to 1933)
    assert _r("1933-01-01", "exact", "in March 1933 he")[:2] == (
        "1933-01-01",
        "1933-01-01",
    )


def test_a_first_day_inside_a_range_and_sept_are_recognised():
    assert _r("1944-06-01", "exact", "from 1 to 3 June 1944")[2] == "exact"
    assert _r("1944-06-01", "exact", "on 1-3 June")[2] == "exact"
    assert dp.names_month("Sept. 1944", 9) and dp.names_month("Sept 1944", 9)
    assert dp.names_month("Sep. 1944", 9)
    assert _r("1944-09-01", "early", "early Sept. 1944")[:2] == (
        "1944-09-01",
        "1944-09-10",
    )


def test_the_year_is_a_whole_number_in_the_text():
    assert _r("1933-01-01", "exact", "the 11933rd item")[:2] == (
        "1933-01-01",
        "1933-01-01",
    )


def test_a_day_with_a_stated_time_is_not_collapsed():
    new, _ = dp.refine(
        {
            "date_start": "1944-06-01",
            "date_precision": "exact",
            "time_start": "05:00",
            "original_text": "In June 1944 at 0500",
        }
    )
    assert new["resolved_earliest"].startswith("1944-06-01T05:00")
    assert new["resolved_latest"].startswith("1944-06-01T05:00")


def test_a_derived_label_is_rejudged_when_a_later_mention_states_the_day():
    record = {
        "date_start": "1919-05-01",
        "date_precision": "exact",
        "original_text": "In May 1919 Marshall was appointed",
        "event_mentions": [],
    }
    dp.apply_refined(record)
    assert record["date_precision"] == "month"
    record["event_mentions"].append({"original_text": "He arrived on 1 May 1919"})
    dp.apply_refined(record)
    assert record["date_precision"] == "exact"
    assert record["resolved_latest"].startswith("1919-05-01T23:59")
