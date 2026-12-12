"""D3 review-fix: min_len, picker errors, off-host redirects, cached-URL round trip."""

import types

import requests

from src.enrichment import grokipedia as G
from src.utils import observe as O
from src.utils.search_cache import TRANSIENT


def _cache(monkeypatch, seed=None):
    store = dict(seed or {})
    import src.utils.search_cache as sc

    monkeypatch.setattr(sc, "get_cached", lambda ns, k: store.get((ns, k)))
    monkeypatch.setattr(
        sc,
        "cache_result",
        lambda ns, k, v: store.__setitem__((ns, k), v or "NOT_FOUND"),
    )
    return store


def _warns(monkeypatch):
    calls = []
    monkeypatch.setattr(
        O, "observe_warn_counted", lambda *a, **k: calls.append((a, k)) or 1
    )
    return calls


def test_short_name_skipped_by_default_but_looked_up_with_min_len(monkeypatch):
    _cache(monkeypatch)
    monkeypatch.setattr(
        G, "fetch_search_body", lambda *a, **k: '<a href="/page/Ry">x</a>'
    )
    assert G.resolve_grokipedia_url_status("Ry") == (None, False)
    url, transient = G.resolve_grokipedia_url_status("Ry", min_len=1)
    assert url == "https://grokipedia.com/page/Ry" and not transient


def test_picker_error_alerts_and_is_not_cached_nor_transient(monkeypatch):
    store = _cache(monkeypatch)
    warns = _warns(monkeypatch)
    monkeypatch.setattr(G, "fetch_search_body", lambda *a, **k: "/page/X")

    def boom(body):
        raise ValueError("bad parse")

    assert G.resolve_grokipedia_url_status("Carentan", pick=boom) == (None, False)
    assert not store
    assert warns and warns[0][0][1] == "pick_failed"


def test_transport_error_still_transient(monkeypatch):
    store = _cache(monkeypatch)

    def boom(*a, **k):
        raise requests.Timeout("t")

    monkeypatch.setattr(G, "fetch_search_body", boom)
    assert G.resolve_grokipedia_url_status("Carentan") == (None, True)
    assert not store


def _resp(url):
    return types.SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok")


def test_off_host_redirect_is_transient_and_alerts(monkeypatch):
    import src.utils.fetch_provenance as fp

    warns = _warns(monkeypatch)
    monkeypatch.setattr(
        fp, "recorded_fetch", lambda *a, **k: _resp("https://evil.example/x")
    )
    assert G.fetch_search_body("q", subject="n") is TRANSIENT
    assert warns and warns[0][0][1] == "redirect_off_host"


def test_on_host_response_is_used(monkeypatch):
    import src.utils.fetch_provenance as fp

    monkeypatch.setattr(
        fp,
        "recorded_fetch",
        lambda *a, **k: _resp("https://www.grokipedia.com/search?q=a"),
    )
    monkeypatch.setattr(G, "response_text", lambda r: "BODY")
    assert G.fetch_search_body("q") == "BODY"


def test_cached_value_must_round_trip(monkeypatch):
    good = "https://grokipedia.com/page/James_M._Gavin"
    bad = "https://grokipedia.com/page/a b"  # not what grokipedia_page_url builds
    store = _cache(monkeypatch, {("grokipedia_url", "Gavin X"): good})
    monkeypatch.setattr(
        G, "fetch_search_body", lambda *a, **k: (_ for _ in ()).throw(AssertionError)
    )
    assert G.resolve_grokipedia_url_status("Gavin X") == (good, False)
    store[("grokipedia_url", "Gavin X")] = bad
    monkeypatch.setattr(
        G, "fetch_search_body", lambda *a, **k: '<a href="/page/Gavin_X">x</a>'
    )
    assert (
        G.resolve_grokipedia_url_status("Gavin X")[0]
        == "https://grokipedia.com/page/Gavin_X"
    )
