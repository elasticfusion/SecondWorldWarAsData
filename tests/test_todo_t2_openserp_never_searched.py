"""TODO 3026-3057: an entity whose OpenSERP searches only errored on 5 different days raises
``openserp.entity_never_searched`` once (actionable), and is still retried."""

import pytest

from src.enrichment import openserp_enrichment as oe
from src.utils import search_cache

TRACE = {"entity": "people", "ids": {"PersonID": "01ABC"}, "name": "  John   Smith "}


@pytest.fixture
def days(monkeypatch):
    """Control the UTC day the counter sees."""
    state = {"d": 0}
    monkeypatch.setattr(
        search_cache, "utc_today_iso", lambda: f"2026-11-{10 + state['d']:02d}"
    )
    return state


@pytest.fixture
def errors(monkeypatch):
    seen = []
    monkeypatch.setattr(
        oe, "observe_error", lambda comp, ev, **kw: seen.append((comp, ev, kw))
    )
    return seen


def test_alert_raised_once_on_the_fifth_day(days, errors):
    counts = []
    for d in range(7):
        days["d"] = d
        counts.append(oe._count_unavailable_run(TRACE))
    assert counts == [1, 2, 3, 4, 5, 6, 7]
    assert len(errors) == 1  # exactly once, on the day the cap is reached
    comp, ev, kw = errors[0]
    assert (comp, ev) == ("openserp", "entity_never_searched")
    assert kw["days"] == oe.UNAVAILABLE_RUN_CAP == 5
    assert kw["entity"] == "people"
    assert kw["name"] == "John Smith"  # whitespace collapsed
    assert "still retried" in kw["note"] and "Check the OpenSERP service" in kw["note"]


def test_same_day_redelivery_is_not_another_run(days, errors):
    for _ in range(10):
        assert oe._count_unavailable_run(TRACE) == 1
    assert errors == []


def test_below_the_cap_nothing_is_raised(days, errors):
    for d in range(4):
        days["d"] = d
        oe._count_unavailable_run(TRACE)
    assert errors == []


def test_entities_are_counted_separately(days, errors):
    other = {"entity": "people", "ids": {"PersonID": "01XYZ"}, "name": "Other"}
    for d in range(5):
        days["d"] = d
        oe._count_unavailable_run(TRACE)
        assert oe._count_unavailable_run(other) == d + 1
    assert len(errors) == 2
    assert {e[2]["name"] for e in errors} == {"John Smith", "Other"}


def test_uncountable_run_returns_zero_and_raises_nothing(monkeypatch, errors):
    monkeypatch.setattr(search_cache, "bump_counter", lambda *a, **k: 0)
    assert oe._count_unavailable_run(TRACE) == 0
    assert errors == []
