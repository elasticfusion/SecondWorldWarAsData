"""D3: Grokipedia search/page resolution and the Wikipedia API endpoint have ONE owner."""

import requests

from src.enrichment import grokipedia as G
from src.extraction import enrich_biographies as EB
from src.extraction import enrich_places as EP
from src.utils.search_cache import TRANSIENT


def _cache(monkeypatch):
    store = {}
    import src.utils.search_cache as sc

    monkeypatch.setattr(sc, "get_cached", lambda ns, k: store.get((ns, k)))
    monkeypatch.setattr(
        sc,
        "cache_result",
        lambda ns, k, v: store.__setitem__((ns, k), v if v else "NOT_FOUND"),
    )
    return store


def test_place_search_goes_through_owner_with_place_namespace_and_query(monkeypatch):
    seen = {}

    def fake(name, timeout=20, **kw):
        seen.update(name=name, timeout=timeout, **kw)
        return "https://grokipedia.com/page/Carentan", False

    monkeypatch.setattr(G, "resolve_grokipedia_url_status", fake)
    assert (
        EP._search_grokipedia_place("Carentan")
        == "https://grokipedia.com/page/Carentan"
    )
    assert seen["namespace"] == "grokipedia_place"  # cache key unchanged
    assert seen["query"] == "Carentan World War"
    assert seen["timeout"] == 15
    assert seen["pick"]('<a href="/page/Carentan">x</a>').endswith("/page/Carentan")


def test_place_outage_is_deferral_not_miss(monkeypatch):
    monkeypatch.setattr(
        G, "resolve_grokipedia_url_status", lambda *a, **k: (None, True)
    )
    assert EP._search_grokipedia_place_status("Carentan") is EP._TRANSIENT
    assert EP._search_grokipedia_place("Carentan") is None
    place = {"name": "Carentan", "grokipedia_checked_at": None}
    assert EP.enrich_place_from_grokipedia(place) is False
    assert "grokipedia_checked_at" not in place  # unstamped: re-asked next pass


def test_owner_outage_is_not_cached_and_miss_is_(monkeypatch):
    store = _cache(monkeypatch)
    monkeypatch.setattr(G, "fetch_search_body", lambda *a, **k: TRANSIENT)
    assert G.resolve_grokipedia_url_status(
        "Carentan", namespace="grokipedia_place"
    ) == (None, True)
    assert not store
    monkeypatch.setattr(G, "fetch_search_body", lambda *a, **k: "<html>none</html>")
    assert G.resolve_grokipedia_url_status(
        "Carentan", namespace="grokipedia_place"
    ) == (None, False)
    assert store[("grokipedia_place", "Carentan")] == "NOT_FOUND"


def test_owner_network_error_is_transient(monkeypatch):
    _cache(monkeypatch)

    def boom(*a, **k):
        raise requests.ConnectionError("reset")

    monkeypatch.setattr(G, "fetch_search_body", boom)
    assert G.resolve_grokipedia_url_status("Carentan") == (None, True)


def test_owner_ignores_non_url_cache_value(monkeypatch):
    store = _cache(monkeypatch)
    store[("grokipedia_place", "Carentan")] = (
        "Carentan Fact-checked by Grok The town..."
    )
    monkeypatch.setattr(
        G, "fetch_search_body", lambda *a, **k: '<a href="/page/Carentan">x</a>'
    )
    url, transient = G.resolve_grokipedia_url_status(
        "Carentan", namespace="grokipedia_place"
    )
    assert (url, transient) == ("https://grokipedia.com/page/Carentan", False)


def test_biography_scan_uses_owner_search_and_outage_defers(monkeypatch):
    queries = []

    def fake(q, timeout, subject=""):
        queries.append((q, subject))
        return TRANSIENT

    monkeypatch.setattr(G, "fetch_search_body", fake)
    _cache(monkeypatch)
    assert EB._grokipedia_query_scan("Matthew B. Ridgway", 5) is TRANSIENT
    assert [q for q, _ in queries] == [
        "Matthew B. Ridgway World War",
        "Ridgway World War",
    ]


def test_biography_scan_genuine_miss_negative_cached(monkeypatch):
    store = _cache(monkeypatch)
    monkeypatch.setattr(G, "fetch_search_body", lambda *a, **k: "<html>nothing</html>")
    assert EB._grokipedia_query_scan("Matthew B. Ridgway", 5) is None
    assert store[("grokipedia", "Matthew B. Ridgway")] == "NOT_FOUND"


def test_biography_scan_match_fetches_article_via_owner_url(monkeypatch):
    body = (
        '<a href="/page/Matthew_Ridgway" data-slug="Matthew_Ridgway" data-search-result-link="true" '
        'data-scroll-anchor-text="US Army general in World War II">x</a>'
    )
    monkeypatch.setattr(G, "fetch_search_body", lambda *a, **k: body)
    got = {}
    monkeypatch.setattr(
        EB, "_grokipedia_article", lambda n, slug, t: got.setdefault("slug", slug)
    )
    assert EB._grokipedia_query_scan("Matthew B. Ridgway", 5) == "Matthew_Ridgway"


def test_slug_roundtrip_and_cached_article_restores_slug():
    url = G.grokipedia_page_url("Karl_D\u00f6nitz")
    assert G.slug_from_page_url(url) == "Karl_D\u00f6nitz"
    assert G.slug_from_page_url("https://example.com/page/x") is None
    EB._unpack_article("Karl D\u00f6nitz", EB._pack_article(url, "text"))
    assert EB._grokipedia_slugs["Karl D\u00f6nitz"] == "Karl_D\u00f6nitz"


def test_wikipedia_endpoint_comes_from_wikimedia_client(monkeypatch):
    from src.utils import wikimedia_client as wc

    assert EB._build_wikipedia_request("X")[0] == wc.WIKIPEDIA_API
    import inspect

    for mod in (EB, EP):
        assert "https://en.wikipedia.org/w/api.php" not in inspect.getsource(mod)
    for mod in (EB, EP):
        assert "grokipedia.com" not in inspect.getsource(mod)
    assert G.GROKIPEDIA_SEARCH_URL == "https://grokipedia.com/search"
