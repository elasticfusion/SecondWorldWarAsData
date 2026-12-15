"""_page_verdict: one fetch per URL per run, recorded as provenance; an outage is never cached."""

from unittest.mock import patch

import pytest

from src.enrichment import bibliography_resolver as br

URL = "https://example.org/book"


@pytest.fixture(autouse=True)
def _fresh():
    br.reset_nara_run_state()
    yield
    br.reset_nara_run_state()


def _run(fetch_results, n=2):
    fetch = patch(
        "src.utils.url_hygiene.fetch_text_safe", side_effect=list(fetch_results)
    )
    host = patch("src.utils.url_hygiene.resolved_host_is_safe", return_value="1.2.3.4")
    ask = patch.object(br, "_ask_page_matches", return_value=True)
    rec = patch("src.utils.fetch_provenance.record_fetch_event")
    with fetch as f, host, ask, rec as r:
        out = [br._page_verdict(URL, "cite", None) for _ in range(n)]
    return out, f, r


def test_page_fetched_and_recorded_once_per_run():
    out, f, r = _run([("<html>x</html>", 200)])
    assert out == [True, True]
    assert f.call_count == 1
    assert r.call_count == 1
    kw = r.call_args.kwargs
    assert kw["provider"] == "bib-verify" and kw["endpoint"] == URL
    assert kw["http_status"] == 200 and kw["outcome"] == "hit"


def test_cached_page_still_fills_pages_for_a_match():
    pages = {}
    with (
        patch(
            "src.utils.url_hygiene.fetch_text_safe", return_value=("<p>t</p>", 200)
        ) as f,
        patch("src.utils.url_hygiene.resolved_host_is_safe", return_value="1.2.3.4"),
        patch.object(br, "_ask_page_matches", return_value=True),
        patch("src.utils.fetch_provenance.record_fetch_event"),
    ):
        br._page_verdict(URL, "a", None)
        br._page_verdict(URL, "b", None, pages)
    assert f.call_count == 1 and pages == {URL: "<p>t</p>"}


@pytest.mark.parametrize("bad", [(None, None), (None, 503), (None, 429)])
def test_outage_is_never_cached_and_is_recorded(bad):
    out, f, r = _run([bad, ("<html>x</html>", 200)])
    assert out == [None, True]
    assert f.call_count == 2 and r.call_count == 2
    assert r.call_args_list[0].kwargs["outcome"] in ("error", "miss")


def test_gone_page_is_cached_as_a_mismatch():
    out, f, _ = _run([(None, 404)])
    assert out == [False, False] and f.call_count == 1


def test_reset_clears_cache():
    _run([("<html>x</html>", 200)], n=1)
    assert br._page_cache
    br.reset_nara_run_state()
    assert not br._page_cache


def _once(text, url="https://example.org/p?token=abc"):
    with patch("src.utils.fetch_provenance.record_fetch_event") as r:
        out = br._fetch_page_once(url, lambda u, timeout: (text, 200))
    return out, r


def test_large_page_cached_truncated_but_returned_whole():
    big = "x" * (br._PAGE_SCAN_CHARS + 500)
    (text, _), _ = _once(big, "https://example.org/big")
    assert len(text) == len(big)
    assert len(br._page_cache["https://example.org/big"][0]) == br._PAGE_SCAN_CHARS


def test_total_cache_bound_honoured(monkeypatch):
    monkeypatch.setattr(br, "_PAGE_CACHE_MAX_CHARS", 100)
    _once("a" * 80, "https://example.org/a")
    _once("b" * 80, "https://example.org/b")
    assert "https://example.org/a" in br._page_cache
    assert "https://example.org/b" not in br._page_cache
    assert br._page_cache_chars == 80


def test_endpoint_is_redacted():
    _, r = _once("t")
    assert "abc" not in r.call_args.kwargs["endpoint"]
