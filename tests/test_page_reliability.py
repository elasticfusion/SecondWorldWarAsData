"""Grok grades every judged page's reliability as a source, 1 (high) to 5 (low) (owner 2026-12-12).

Baidu's answers "seemed to be AI slop", and nothing judged accuracy: both checks asked only "is it
about the subject". Now the page check (B) also grades the page; a page graded at or past
``openserp.reliability_reject_grade`` (default 5) is not queued, a queued find carries its grade,
and every grade is a row of the site-reliability dataset (statistics on SITES, to weigh them
before asking Grok later).
"""

import json
from unittest import mock

import pytest

from src.enrichment import openserp_enrichment as oe
from src.utils import url_fetch

URL = "https://www.example.org/boehm"
PAGE = url_fetch.FetchResult(
    url=URL,
    source=url_fetch.LIVE,
    content="<h1>Helmut Fred Boehm</h1><p>WWII veteran, 2nd Armored Division.</p>",
    final_url=URL,
    http_status=200,
)


def _grok(answer):
    gc = mock.MagicMock()
    gc.extract_json.return_value = answer
    return gc


def _process(gc):
    with (
        mock.patch.object(oe, "_verify_result", return_value=True),
        mock.patch("src.utils.url_fetch.fetch", return_value=PAGE),
        mock.patch(
            "src.utils.url_registry.finalize_searched", return_value=URL
        ) as registry,
        mock.patch.object(oe, "_url_verdict_cached", return_value=None),
        mock.patch.object(oe, "_cache_url_verdict"),
        mock.patch.object(oe.find_pages, "keep", return_value={"page_kept": True}),
    ):
        out = oe.process_positive_url(URL, "Boehm", "snippet", "Hermann Boehm", gc)
    return out, registry


@pytest.fixture
def dataset(tmp_path):
    """The entity being searched writes its grades under tmp_path (as _search_entity sets it)."""
    token = oe._output_root.set(tmp_path)
    trace = oe._new_trace("people", "p.json", {"PersonID": "01P"}, "Hermann Boehm")
    with oe._tracing(trace):
        yield tmp_path
    oe._output_root.reset(token)


def _rows(root):
    files = list((root / "review" / "site_reliability").rglob("*.jsonl"))
    return [json.loads(line) for f in files for line in f.read_text().splitlines()]


@pytest.mark.parametrize(
    "value, grade",
    [(1, 1), (5, 5), ("3", 3), (2.0, 2), (0, None), (6, None), (2.5, None)]
    + [(True, None), ("high", None), (None, None)],
)
def test_a_grade_is_an_integer_from_1_to_5(value, grade):
    assert oe._reliability_grade(value) == grade


def test_the_prompt_asks_for_a_1_high_to_5_low_grade_and_an_english_summary():
    system = oe._PAGE_VERDICT_SYSTEM
    assert "1 (high) to 5 (low)" in system and '"reliability": 1-5' in system
    assert "in English" in system


def test_a_reliable_relevant_page_is_queued_with_its_grade(dataset):
    gc = _grok(
        {
            "relevant": "YES",
            "summary": "A page about the admiral.",
            "reliability": 2,
            "reliability_reason": "museum biography",
        }
    )
    out, registry = _process(gc)
    assert out["reliability_grade"] == 2
    assert out["reliability_reason"] == "museum biography"
    assert registry.call_args.kwargs["relevant"] is True
    params = oe._find_params(out, None)
    assert params["reliability_grade"] == 2  # the reviewer sees it with the find


def test_an_unreliable_relevant_page_is_not_queued(dataset):
    before = oe.get_metrics().get("pages_unreliable", 0)
    gc = _grok(
        {
            "relevant": "YES",
            "summary": "A page about the admiral.",
            "reliability": 5,
            "reliability_reason": "AI-generated text",
        }
    )
    out, registry = _process(gc)
    assert out is None
    assert registry.call_args.kwargs["relevant"] is False
    assert oe.get_metrics()["pages_unreliable"] == before + 1


def test_the_reject_grade_is_configurable(dataset, monkeypatch):
    monkeypatch.setattr(oe, "_reliability_reject_grade", lambda: 4)
    gc = _grok(
        {
            "relevant": "YES",
            "summary": "A forum thread about the admiral.",
            "reliability": 4,
            "reliability_reason": "forum",
        }
    )
    assert _process(gc)[0] is None


def test_a_missing_grade_does_not_void_the_verdict(dataset):
    before = oe.get_metrics().get("pages_ungraded", 0)
    gc = _grok({"relevant": "YES", "summary": "A page about the admiral."})
    out, _ = _process(gc)
    assert out["summary"] == "A page about the admiral."
    assert out.get("reliability_grade") is None
    assert oe.get_metrics()["pages_ungraded"] == before + 1


def test_every_graded_page_is_a_row_of_the_site_dataset_relevant_or_not(dataset):
    _process(
        _grok(
            {
                "relevant": "NO",
                "summary": "",
                "reliability": 4,
                "reliability_reason": "social post",
            }
        )
    )
    (row,) = _rows(dataset)
    assert row["site"] == "example.org"  # the site, as site bans define it
    assert row["url"] == URL and row["grade"] == 4 and row["relevant"] == "NO"
    assert row["reason"] == "social post"
    assert row["entity"] == "people" and row["entity_ids"] == {"PersonID": "01P"}
    assert row["model"] and row["graded_at"]


def test_without_an_entity_being_searched_no_row_is_written(tmp_path):
    oe._record_grade(URL, "YES", 3, "r", "m")  # no output root set: metrics only
    assert not (tmp_path / "review").exists()
