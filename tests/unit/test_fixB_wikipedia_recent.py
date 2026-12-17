"""Finding 2: an article url_registry calls "recently fetched" is never a miss, and the article is
recorded as searched only after the entity record was written."""

import json

import src.enrichment._wikipedia_common as wc
import src.utils.wikimedia_client as WC
from src.utils import search_cache

RESULT = {
    "extract": "A tank of WWII.",
    "wikipedia_url": "https://en.wikipedia.org/wiki/Panther",
    "image": "",
    "license": "unknown",
    "revision_id": 1234,  # a kept result without one is stale (test_wikipedia_revisions)
}


def _registry(monkeypatch, *, fetch_ok, finalized=None):
    monkeypatch.setattr(
        "src.utils.url_registry.should_fetch_content", lambda u: fetch_ok
    )

    def fin(url, **k):
        if finalized is not None:
            finalized.append(url)
        return url

    monkeypatch.setattr("src.utils.url_registry.finalize_searched", fin)


def _no_http(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(WC, "wikimedia_json_or_transient", boom)


def _accept(page, title):
    return dict(RESULT)


def _http(monkeypatch):
    data = {"query": {"pages": {"5": {"title": "Panther"}}}}
    monkeypatch.setattr(WC, "wikimedia_json_or_transient", lambda *a, **k: data)


def test_recently_fetched_article_returns_the_kept_result_not_a_miss(monkeypatch):
    _registry(monkeypatch, fetch_ok=True)
    _http(monkeypatch)
    first = wc.lookup_wikipedia_page(
        "Panther", subject="equipment", accept_page=_accept
    )
    assert first == RESULT
    # now the registry says "fetched <90d ago": a second entity sharing the article gets it
    _registry(monkeypatch, fetch_ok=False)
    _no_http(monkeypatch)
    again = wc.lookup_wikipedia_page(
        "Panther", subject="equipment", accept_page=_accept
    )
    assert again == RESULT


def test_recent_registry_without_a_kept_result_falls_through_to_a_real_fetch(
    monkeypatch,
):
    """A registry entry from before results were kept: fetch for real, never TRANSIENT."""
    _registry(monkeypatch, fetch_ok=False)
    _http(monkeypatch)
    out = wc.lookup_wikipedia_page("Panther", subject="equipment", accept_page=_accept)
    assert out == RESULT


def test_kept_result_outlives_the_30_day_default_for_the_registry_window(monkeypatch):
    from src.utils import url_registry

    _registry(monkeypatch, fetch_ok=True)
    _http(monkeypatch)
    seen = {}
    real = search_cache.cache_result

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)

    monkeypatch.setattr(search_cache, "cache_result", spy)
    wc.lookup_wikipedia_page("Panther", subject="equipment", accept_page=_accept)
    assert seen["positive_days"] == url_registry.RETENTION_DAYS
    assert url_registry.RETENTION_DAYS > search_cache.POSITIVE_TTL_DAYS


def test_genuine_miss_after_fall_through_is_not_transient(monkeypatch):
    _registry(monkeypatch, fetch_ok=False)
    _http(monkeypatch)
    out = wc.lookup_wikipedia_page(
        "Panther", subject="equipment", accept_page=lambda p, t: None
    )
    assert out is None


class _Lock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_page_result_does_not_finalize(monkeypatch):
    done = []
    _registry(monkeypatch, fetch_ok=True, finalized=done)
    wc.page_result({"title": "Panther", "extract": "x"}, "Panther", lambda f: None)
    assert done == []


def _entity_file(tmp_path):
    f = tmp_path / "e.json"
    f.write_text(json.dumps({"common_name": "Panther"}))
    return f


def _enrich(f, monkeypatch, written):
    monkeypatch.setattr(
        "src.enrichment.enrich_write.update_enriched", lambda *a, **k: written
    )
    return wc.enrich_file(
        f,
        scope="equipment_wikipedia",
        name_field="common_name",
        entity="equipment",
        namespace="equipment_ns",
        search=lambda name: dict(RESULT),
        apply=lambda rec, r: rec,
        label="equipment",
    )


def test_finalize_runs_after_a_successful_write(monkeypatch, tmp_path):
    done = []
    _registry(monkeypatch, fetch_ok=True, finalized=done)
    assert _enrich(_entity_file(tmp_path), monkeypatch, True) == (True, True)
    assert done == [RESULT["wikipedia_url"]]


def test_no_finalize_when_the_write_did_not_land(monkeypatch, tmp_path):
    done, seen = [], []
    _registry(monkeypatch, fetch_ok=True, finalized=done)
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: seen.append(a[:2])
    )
    assert _enrich(_entity_file(tmp_path), monkeypatch, False) == (True, False)
    assert done == []
    assert ("equipment_wikipedia", "enrichment_not_written") in seen


def test_finalize_happens_after_update_enriched_returns(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(
        "src.utils.url_registry.finalize_searched",
        lambda url, **k: order.append("finalize") or url,
    )
    monkeypatch.setattr(
        "src.enrichment.enrich_write.update_enriched",
        lambda *a, **k: order.append("write") or True,
    )
    wc.enrich_file(
        _entity_file(tmp_path),
        scope="s",
        name_field="common_name",
        entity="equipment",
        namespace="ns",
        search=lambda n: dict(RESULT),
        apply=lambda r, x: r,
        label="equipment",
    )
    assert order == ["write", "finalize"]


def test_record_article_searched_failure_is_observed(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: seen.append((a, k))
    )
    monkeypatch.setattr(
        "src.utils.url_registry.finalize_searched", lambda *a, **k: None
    )
    assert wc.record_article_searched(dict(RESULT)) is False
    assert seen[0][1]["note"]
