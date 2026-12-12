"""A Grokipedia outage (429 / 5xx / timeout / network error) is never recorded as "not found":
the person stays unstamped so the next enrichment pass re-asks ("deferred yes, dropped never").
"""

import json

import pytest
import requests

from src.extraction import enrich_biographies as eb
from src.utils import search_cache as SC
from src.utils import service_outage

NAME = "Matthew B. Ridgway"


@pytest.fixture
def person(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text(
        json.dumps({"PersonID": "01H", "name": NAME, "biographical_profile": {}})
    )
    monkeypatch.setattr(SC, "get_cached", lambda s, q: None)
    monkeypatch.setattr(SC, "cache_result", lambda *a, **k: None)
    monkeypatch.setattr(eb, "search_wikipedia", lambda n, *a, **k: None)
    monkeypatch.setattr(eb, "_follow_references", lambda *a, **k: False)
    monkeypatch.setattr(eb, "_queue_suggested_urls", lambda *a, **k: None)
    monkeypatch.setattr(eb, "_source_award_citations", lambda *a, **k: None)
    monkeypatch.setattr(
        eb, "_derive_and_validate_title_memberships", lambda *a, **k: None
    )
    return f


@pytest.fixture
def outages(monkeypatch):
    seen = []
    monkeypatch.setattr(
        service_outage,
        "failed",
        lambda svc, op, reason, **k: seen.append((svc, reason)),
    )
    return seen


def _status(f):
    return json.loads(f.read_text()).get("enrichment_status")


def _raiser(exc):
    def scan(name, timeout):
        raise exc

    return scan


@pytest.mark.parametrize(
    "scan,reason",
    [
        (lambda n, t: SC.TRANSIENT, "http_status"),  # 429 / 5xx
        (_raiser(requests.Timeout("slow")), "timeout"),
        (_raiser(requests.ConnectionError("reset")), "error:ConnectionError"),
        (_raiser(OSError("socket")), "error:OSError"),
    ],
)
def test_outage_leaves_person_unstamped_and_is_reported(
    person, outages, monkeypatch, scan, reason
):
    monkeypatch.setattr(eb, "_grokipedia_query_scan", scan)
    assert eb.enrich_person_biography(person, object()) is False
    assert _status(person) is None  # no not_found
    assert "last_enrichment_search" not in json.loads(person.read_text())
    assert outages == [("grokipedia", reason)]


@pytest.mark.parametrize("exc", [TypeError("bug"), ValueError("bug"), KeyError("k")])
def test_code_bug_is_not_an_outage_and_propagates(person, outages, monkeypatch, exc):
    """A code bug must reach the caller's per-person error handling, not defer for ever."""
    monkeypatch.setattr(eb, "_grokipedia_query_scan", _raiser(exc))
    with pytest.raises(type(exc)):
        eb.search_grokipedia(NAME)
    with pytest.raises(type(exc)):
        eb.enrich_person_biography(person, object())
    assert outages == []  # not reported as a grokipedia outage
    assert _status(person) is None  # and not stamped not_found either


def test_legacy_cached_search_page_with_transient_article_is_an_outage(
    person, outages, monkeypatch
):
    monkeypatch.setattr(SC, "get_cached", lambda s, q: "<html>x</html>")
    monkeypatch.setattr(eb, "_match_grokipedia_page", lambda *a: "Matthew_Ridgway")
    monkeypatch.setattr(eb, "_grokipedia_article", lambda *a: SC.TRANSIENT)
    assert eb.enrich_person_biography(person, object()) is False
    assert _status(person) is None
    assert [s for s, _ in outages] == ["grokipedia"]


def test_timeout_retries_before_reporting(monkeypatch, outages):
    calls = []

    def scan(n, t):
        calls.append(1)
        raise requests.Timeout("slow")

    monkeypatch.setattr(SC, "get_cached", lambda s, q: None)
    monkeypatch.setattr(eb, "_grokipedia_query_scan", scan)
    assert eb.search_grokipedia(NAME, max_retries=2) is None
    assert len(calls) == 2 and len(outages) == 1


def test_genuine_miss_is_still_not_found(person, outages, monkeypatch):
    monkeypatch.setattr(eb, "_grokipedia_query_scan", lambda n, t: None)
    assert eb.enrich_person_biography(person, object()) is False
    assert _status(person) == "not_found"
    assert outages == []


def test_hit_is_still_enriched(person, outages, monkeypatch):
    monkeypatch.setattr(eb, "_grokipedia_query_scan", lambda n, t: "Article text.")
    monkeypatch.setattr(
        eb, "extract_biographical_data", lambda *a, **k: {"rank": "General"}
    )
    monkeypatch.setattr(eb, "_merge_enrichment", lambda prof, data: True)
    eb.enrich_person_biography(person, object())
    assert _status(person) == "enriched"
    assert outages == []
