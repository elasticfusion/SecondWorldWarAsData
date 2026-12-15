"""``openserp.results_per_query`` sets how many results each OpenSERP query asks for (it was
ignored: every query asked for 5)."""

import logging
from unittest import mock

import pytest

import src.enrichment.openserp_enrichment as oe


def _limit_sent(monkeypatch, cfg, query="q"):
    monkeypatch.setattr(
        "src.utils.config.load_config", lambda *a, **k: {"openserp": cfg}
    )
    monkeypatch.setattr("time.sleep", lambda *_: None)
    oe.reset_circuit()
    sent = {}

    def fetch(*a, **k):
        sent.update(k["params"])
        return mock.Mock(status_code=200, json=lambda: [])

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fetch)
    oe._search_openserp(query, "http://serp")
    return sent["limit"]


def test_the_configured_number_of_results_is_asked_for(monkeypatch):
    assert _limit_sent(monkeypatch, {"results_per_query": 8}) == "8"


def test_the_default_is_five(monkeypatch):
    assert _limit_sent(monkeypatch, {}) == "5"


@pytest.mark.parametrize("bad", [0, 101, "10", 2.5, True, None])
def test_a_bad_value_is_said_and_the_default_used(monkeypatch, caplog, bad):
    from src.utils import observe

    monkeypatch.setattr(observe, "_counts", {})
    with caplog.at_level(logging.WARNING):
        assert _limit_sent(monkeypatch, {"results_per_query": bad}) == "5"
        assert _limit_sent(monkeypatch, {"results_per_query": bad}, "q2") == "5"
    assert caplog.text.count("bad_results_per_query") == 1  # said once, not per query


@pytest.mark.parametrize("edge", [1, 100])
def test_the_range_edges_are_accepted(monkeypatch, edge):
    assert _limit_sent(monkeypatch, {"results_per_query": edge}) == str(edge)


def test_the_shipped_configs_ask_for_ten_unique():
    """Owner 2026-12-15: the top 10 unique links per query, across engines."""
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    for path in (
        "config.yaml.example",
        "config/profiles/balanced.yaml",
        "config/profiles/performance-optimized.yaml",
        "config/profiles/review-all-data.yaml",
    ):
        with open(root / path, encoding="utf-8") as f:
            assert yaml.safe_load(f)["openserp"]["results_per_query"] == 10, path


def _pages(monkeypatch, answers, pages=3):
    """``prefetch_search`` over scripted result pages ({start: [urls]})."""
    asked = []

    def page(query, url, limit, start, images):
        asked.append(start)
        return [
            {"url": u, "title": u, "description": ""} for u in answers.get(start, [])
        ]

    monkeypatch.setattr(oe, "_search_page", page)
    monkeypatch.setattr(oe, "_paging_limits", lambda: (3, pages))
    return asked


def test_a_page_of_repeats_is_followed_by_the_next_until_the_limit_is_unique(
    monkeypatch,
):
    """Owner: "if bing returns 10 links but overlaps with google, it should keep going until 10
    is reached" (here 3 per page)."""
    asked = _pages(monkeypatch, {0: ["a", "b", "a"], 3: ["b", "c", "d"]})
    got = oe.prefetch_search("q", "http://o", limit=3)
    assert [r["url"] for r in got] == [
        "a",
        "b",
        "c",
    ]  # best-ranked first, cut at the limit
    assert asked == [0, 3]


def test_a_full_unique_page_asks_no_more_and_a_short_one_does(monkeypatch):
    asked = _pages(monkeypatch, {0: ["a", "b", "c"]})
    assert len(oe.prefetch_search("q", "http://o", limit=3)) == 3 and asked == [0]
    # a short page is not the end (the engines' merge often returns fewer): ask on
    asked = _pages(monkeypatch, {0: ["a", "b"], 3: ["c"]})
    assert [r["url"] for r in oe.prefetch_search("q", "http://o", limit=3)] == [
        "a",
        "b",
        "c",
    ]
    assert asked == [0, 3]


def test_an_empty_page_or_one_of_only_repeats_ends_the_search(monkeypatch):
    asked = _pages(monkeypatch, {0: ["a"], 3: []})
    oe.prefetch_search("q", "http://o", limit=3)
    assert asked == [0, 3]
    asked = _pages(
        monkeypatch,
        {
            0: ["https://a.example/x"],
            3: ["https://a.example/x", "https://A.EXAMPLE/x?utm_source=z"],
            6: ["https://z.example/"],
        },
    )
    oe.prefetch_search("q", "http://o", limit=3)
    assert asked == [0, 3]  # page 2 added nothing new: stop


def test_url_variants_are_one_page_and_rows_without_a_url_are_skipped(monkeypatch):
    """One page as ``page_identity.page_key`` defines it (host case, tracking parameters,
    fragment) - the project's one notion of "the same page"."""
    rows = {
        0: [
            {"url": "https://x.example/p", "title": "", "description": ""},
            {
                "url": "https://X.EXAMPLE/p?utm_source=a#top",
                "title": "",
                "description": "",
            },
            {"url": "", "title": "no url", "description": ""},
            {"url": "https://y.example/q", "title": "", "description": ""},
        ]
    }
    monkeypatch.setattr(oe, "_search_page", lambda q, u, lim, s, i: rows.get(s, []))
    monkeypatch.setattr(oe, "_paging_limits", lambda: (3, 3))
    got = [r["url"] for r in oe.prefetch_search("q", "http://o", limit=3)]
    assert got.count("https://y.example/q") == 1 and len(got) == 2


def test_excluded_sites_do_not_count_toward_the_ten(monkeypatch):
    asked = _pages(monkeypatch, {0: ["bad1", "bad2", "a"], 3: ["b", "c"]})
    monkeypatch.setattr(
        "src.utils.url_registry.is_domain_excluded", lambda host: "bad" in host
    )
    monkeypatch.setattr("src.utils.url_registry._host_of", lambda url: url)
    got = [r["url"] for r in oe.prefetch_search("q", "http://o", limit=3)]
    assert asked == [0, 3] and got == ["bad1", "bad2", "a", "b", "c"]  # 3 usable


def test_an_image_search_reads_one_page(monkeypatch):
    asked = _pages(monkeypatch, {0: ["a"], 3: ["b"]})
    oe.prefetch_search("q", "http://o", limit=3, images=True)
    assert asked == [0]


def test_a_search_is_one_trace_entry_even_when_a_later_page_fails(monkeypatch):
    """A later page that failed (or was left to the workers) never undoes the first page's
    results: the entity is judged on them, and the planner sees the missing page."""
    t = oe._new_trace("e", "", {}, "")

    def page(query, url, limit, start, images):
        if start == 0:
            oe._trace_query(query, "results", 2)
            return [
                {"url": "a", "title": "", "description": ""},
                {"url": "b", "title": "", "description": ""},
            ]
        oe._trace_query(query, "blocked")
        return []

    monkeypatch.setattr(oe, "_search_page", page)
    monkeypatch.setattr(oe, "_paging_limits", lambda: (3, 3))
    with oe._tracing(t):
        oe.prefetch_search("q", "http://o", limit=3)
    # a later page left to the workers: the entity stays unstamped (the next top-up asks it)
    assert t["queries"] == [{"query": "q", "status": "blocked", "results": 2}]


def test_a_later_page_that_failed_keeps_the_first_pages_results(monkeypatch):
    t = oe._new_trace("e", "", {}, "")

    def page(query, url, limit, start, images):
        if start == 0:
            oe._trace_query(query, "results", 1)
            return [{"url": "a", "title": "", "description": ""}]
        oe._trace_query(query, "error")
        return []

    monkeypatch.setattr(oe, "_search_page", page)
    monkeypatch.setattr(oe, "_paging_limits", lambda: (3, 3))
    with oe._tracing(t):
        oe.prefetch_search("q", "http://o", limit=3)
    assert t["queries"] == [{"query": "q", "status": "results", "results": 1}]


def test_the_planner_sees_a_later_page_missing_from_the_cache(monkeypatch):
    cached = {
        0: [{"url": "a", "title": "", "description": ""}],
    }
    monkeypatch.setattr(oe, "_paging_limits", lambda: (3, 3))
    monkeypatch.setattr(
        "src.utils.search_cache.peek_answer",
        lambda source, key: cached.get(__import__("json").loads(key)[2]),
    )
    assert not oe.search_is_cached(
        "q", False, 0, 3
    )  # page 2 would be read: not cached yet
    cached[3] = [
        {"url": "b", "title": "", "description": ""},
        {"url": "c", "title": "", "description": ""},
    ]
    assert oe.search_is_cached("q", False, 0, 3)  # enough unique by page 2
    cached[0] = []
    assert oe.search_is_cached("q", False, 0, 3)  # an empty first page ends it


def test_paging_stops_at_the_page_cap_and_starts_where_asked(monkeypatch):
    asked = _pages(monkeypatch, {s: [f"u{s}"] for s in range(0, 30, 3)}, pages=3)
    oe.prefetch_search("q", "http://o", limit=3)
    assert asked == [0, 3, 6]
    asked = _pages(monkeypatch, {s: [f"u{s}"] for s in range(0, 30, 3)}, pages=3)
    oe.prefetch_search("q", "http://o", limit=3, start=3)  # a deeper cursor
    assert asked == [3, 6]


def test_every_engine_is_asked_and_merged(monkeypatch):
    sent = {}

    class R:
        status_code = 200

        def json(self):
            return []

    def fetch(*a, params, **k):
        sent.update(params)
        return R()

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fetch)
    monkeypatch.setattr(oe, "_degraded", lambda *a: False)
    oe._live_search("q", "http://o", 10, 0, {"rate_limit_seconds": 0})
    assert sent["mode"] == "balanced" and sent["limit"] == "10"


def test_a_recorded_empty_answer_stays_a_cache_hit(monkeypatch):
    """``cached_answer`` keeps "the source has nothing" (a recorded null) as an answer."""
    from src.utils import search_cache as sc

    class B:
        store = {}

        def get(self, k):
            return self.store.get(k)

        def put(self, k, v, ttl_days=30):
            self.store[k] = v

    monkeypatch.setattr(sc, "_get_backend", lambda: B())
    asked = []
    assert sc.cached_answer("s", "q", lambda: asked.append(1)) is None
    assert sc.cached_answer("s", "q", lambda: asked.append(1)) is None
    assert asked == [1]  # asked once, the null remembered
    assert sc.peek_answer("s", "q") is None and sc.peek_answer("s", "other") is None
