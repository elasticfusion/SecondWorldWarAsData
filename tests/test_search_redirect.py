"""A search engine's redirect is replaced by its target before anything else sees it (2026-12-11).

In one Phase 3 run 65 of 89 queued OpenSERP finds were ``google.com/goto?...`` redirects: fetched
as an empty 302 (redirects are never followed), summarized by Grok, queued for a person.
"""

from types import SimpleNamespace
from unittest import mock

import pytest

from src.utils import search_redirect as sr
from src.utils import service_outage


@pytest.fixture(autouse=True)
def _fresh_outages():
    service_outage.reset()
    yield
    service_outage.reset()


GOTO = (
    "https://www.google.com/goto?gsessionid=ee1ptNIpDXpDheTYharh3upDs1FAfrv6MFRVY9dYsB34"
    "&url=CAEShAEBxCJF1_F-IvDLRV"
)
TARGET = "https://www.britannica.com/biography/Carl-Spaatz"
_GET = "src.utils.url_hygiene.safe_get_with_reason"


def _ok(resp):
    """What safe_get_with_reason answers for a response."""
    return (resp, "ok")


def _resp(status=302, location=TARGET):
    return SimpleNamespace(
        status_code=status, headers={"Location": location} if location else {}
    )


@pytest.mark.parametrize(
    "url, wrapped",
    [
        (GOTO, True),
        ("https://google.co.uk/url?q=https://example.org/a", True),
        ("https://www.google.com/search?q=spaatz", False),
        ("https://maps.google.com/goto?x=1", False),  # another site
        ("https://www.britannica.com/goto", False),
        ("not a url", False),
        # look-alikes are pages like any other: never asked (security review 2026-12-11)
        ("https://google.evil.com/goto?x=1", False),
        ("https://google.com.evil/url?q=http://a.com", False),
        ("https://google.com.evil.io/goto", False),
        ("https://google.com@evil.com/goto", False),
        ("https://www.google.com/aclk?x=1", False),  # not a form OpenSERP answers with
    ],
)
def test_a_wrapper_is_known_by_its_host_and_path(url, wrapped):
    assert sr.is_wrapper(url) is wrapped


def test_a_goto_redirect_is_asked_once_and_its_location_is_the_result():
    with mock.patch(_GET, return_value=_ok(_resp())) as get:
        assert sr.unwrap(GOTO) == TARGET
    get.assert_called_once()
    assert get.call_args.args[0] == GOTO  # the SSRF-safe, not-followed fetch


def test_the_url_form_is_read_from_its_parameter_without_a_request():
    with mock.patch(_GET, side_effect=AssertionError("no request")):
        assert (
            sr.unwrap("https://www.google.com/url?q=https://example.org/a&sa=U")
            == "https://example.org/a"
        )


def test_a_page_is_left_alone_and_never_fetched():
    with mock.patch(_GET, side_effect=AssertionError("no request")):
        assert sr.unwrap(TARGET) == TARGET


@pytest.mark.parametrize(
    "resp",
    [
        _resp(302, ""),  # no Location
        _resp(302, "http://[bad"),  # a malformed Location (urljoin raises)
        _resp(302, "http://169.254.169.254/latest/meta-data/"),  # an unsafe target
        _resp(404, ""),  # one dead or expired link: a refusal, never an outage
        _resp(410, ""),
    ],
)
def test_a_wrapper_without_a_usable_target_is_dropped_and_said(resp, caplog):
    with mock.patch(_GET, return_value=_ok(resp)):
        with service_outage.watch() as outages:
            assert sr.unwrap(GOTO) == ""
    assert "search_redirect.unresolved" in caplog.text
    assert outages == []  # Google answered: a refusal, not an outage


def test_our_own_guard_refusing_the_redirect_is_not_an_outage():
    with mock.patch(_GET, return_value=(None, "blocked")):
        with service_outage.watch() as outages:
            assert sr.unwrap(GOTO) == ""
    assert outages == []


@pytest.mark.parametrize(
    "kw",
    [
        {"return_value": (None, "timeout")},
        {"return_value": (None, "error")},
        {"side_effect": RuntimeError("reset")},
        {"return_value": _ok(_resp(429, ""))},
        {"return_value": _ok(_resp(503, ""))},
        # seen 2026-12-12 from the ECS egress: ~1,200 /goto answered 200 (CAPTCHA / consent)
        {"return_value": _ok(_resp(200, ""))},
        {"return_value": _ok(_resp(403, ""))},
        # Google throttles a bot with a 302 to its /sorry page, not a 429 (review 2026-12-11)
        {
            "return_value": _ok(
                _resp(302, "https://www.google.com/sorry/index?continue=x")
            )
        },
        {"return_value": _ok(_resp(302, "https://consent.google.com/ml?x=1"))},
        {"return_value": _ok(_resp(302, "/search?q=x"))},  # relative: still Google
        {"return_value": _ok(_resp(302, GOTO))},  # a wrapper of a wrapper
    ],
)
def test_google_not_answering_is_an_outage_never_a_miss(kw):
    with mock.patch(_GET, **kw):
        with service_outage.watch() as outages:
            assert sr.unwrap(GOTO) == ""
    assert outages == [sr.SERVICE]


def test_an_answer_with_an_unanswered_redirect_is_not_cached(monkeypatch):
    """Review 2026-12-11: else a Google blip is kept as "nothing found" for the whole TTL."""
    from src.utils import search_cache

    store = {}
    backend = SimpleNamespace(
        get=store.get, set=lambda k, v, *a, **kw: store.__setitem__(k, v)
    )
    monkeypatch.setattr(search_cache, "_get_backend", lambda: backend)
    with mock.patch(_GET, return_value=(None, "error")):
        got = search_cache.cached_answer(
            "openserp", "q", lambda: sr.unwrap_results([{"url": GOTO}])
        )
    assert got == [] and store == {}


def test_many_wrappers_are_resolved_in_parallel_and_a_slow_one_does_not_stall_the_rest():
    import threading

    gate = threading.Barrier(3, timeout=5)  # 3 resolving at once, or this times out

    def slow(url, **k):
        gate.wait()
        return _ok(_resp(302, f"https://example.org/{url[-1]}"))

    rows = [{"url": GOTO + str(i)} for i in range(3)]
    with mock.patch(_GET, side_effect=slow):
        out = sr.unwrap_results(rows)
    assert sorted(r["url"] for r in out) == [
        f"https://example.org/{i}" for i in range(3)
    ]


def test_an_image_whose_source_page_is_lost_is_dropped():
    """An image without its source page has no provenance."""
    img = {"url": "https://img.example/x.jpg", "page_url": GOTO}
    with mock.patch(_GET, return_value=_ok(_resp(302, ""))):
        assert sr.unwrap_results([img], keys=("url", "page_url")) == []


def test_results_are_rewritten_or_dropped_and_never_changed_in_place():
    rows = [
        {"url": GOTO, "title": "Spaatz"},
        {"url": TARGET, "title": "direct"},
        {"url": GOTO + "x", "title": "gone"},
        "junk",
    ]
    answers = {GOTO: _resp(), GOTO + "x": _resp(302, "")}
    with mock.patch(_GET, side_effect=lambda u, **k: _ok(answers[u])):
        out = sr.unwrap_results(rows)
    assert [r["title"] for r in out] == ["Spaatz", "direct"]
    assert out[0]["url"] == TARGET and rows[0]["url"] == GOTO


# --- every OpenSERP reader goes through it -------------------------------------------------------


def _mapped_results(data, images=False):
    """What ``openserp_enrichment._live_search`` does with OpenSERP's reply."""
    from src.enrichment.openserp_enrichment import _mapped_rows, _unwrapped

    return _unwrapped(_mapped_rows(data, images))


def test_openserp_results_carry_the_target_not_the_wrapper():
    with mock.patch(_GET, return_value=_ok(_resp())):
        out = _mapped_results(
            {"results": [{"url": GOTO, "title": "t", "snippet": "s"}]}
        )
    assert out == [{"url": TARGET, "title": "t", "description": "s"}]


def test_an_image_result_with_a_wrapped_page_gets_the_page():
    img = {"image": {"url": "https://img.example/x.jpg"}, "source": {"page_url": GOTO}}
    with mock.patch(_GET, return_value=_ok(_resp())):
        [row] = _mapped_results({"results": [img]}, images=True)
    assert row["page_url"] == TARGET and row["url"] == "https://img.example/x.jpg"


def test_the_bibliography_resolver_gets_the_target():
    from src.enrichment import bibliography_resolver as br

    resp = SimpleNamespace(
        status_code=200, json=lambda: {"results": [{"url": GOTO, "title": "t"}]}
    )
    with (
        mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp),
        mock.patch(_GET, return_value=_ok(_resp())),
    ):
        assert br._openserp_fetch_results(None, "http://10.0.0.5:7001", "q") == [
            {"url": TARGET, "title": "t"}
        ]


def test_a_wrapper_is_never_queued_for_a_person(caplog):
    from src.utils import find_queue

    assert find_queue.is_queueable(TARGET) is True
    assert find_queue.is_queueable(GOTO) is False
    with mock.patch("src.utils.link_safety.is_flagged", return_value=False):
        assert find_queue._refusal("openserp-find", find_queue.RELEVANT, GOTO) is None
        assert find_queue._refusal("openserp-find", find_queue.RELEVANT, TARGET)
    assert "find_queue.wrapper_refused" in caplog.text  # a code gap is said


def test_an_answer_cached_before_the_fix_is_resolved_on_reading(monkeypatch):
    from src.enrichment import openserp_enrichment as oe

    monkeypatch.setattr(oe, "_breaker_is_open", lambda: False)
    monkeypatch.setattr(oe, "_trace_query", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.utils.search_cache.cached_answer",
        lambda *a, **k: [{"url": GOTO, "title": "t", "description": ""}],
    )
    monkeypatch.setattr(oe, "_live_search", mock.Mock(side_effect=AssertionError))
    with mock.patch(_GET, return_value=_ok(_resp())):
        out = oe.prefetch_search("spaatz", "http://10.0.0.5:7001", limit=5)
    assert [r["url"] for r in out] == [TARGET]


def test_the_amazon_search_reads_the_target():
    from src.extraction import supplemental_search as ss

    resp = SimpleNamespace(
        status_code=200,
        json=lambda: {"results": [{"url": GOTO, "title": "Book"}]},
    )
    amazon = "https://www.amazon.com/dp/0123456789"
    with (
        mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp),
        mock.patch(_GET, return_value=_ok(_resp(302, amazon))),
        mock.patch("time.sleep"),
    ):
        assert ss._amazon_candidates("Book", None, "http://10.0.0.5:7001", 5) == [
            (amazon, "Book")
        ]


def test_a_wrapper_from_an_old_cached_answer_never_marks_google_down(caplog):
    """Its token may have expired: a failure is counted, never an outage (else every read of an
    old cache entry would defer the book)."""
    with mock.patch(_GET, return_value=_ok(_resp(200, ""))):
        with service_outage.watch() as outages:
            assert sr.unwrap(GOTO, report_outage=False) == ""
            assert sr.unwrap_results([{"url": GOTO}], report_outage=False) == []
    assert outages == []
    assert (
        "reason=no_redirect_200" in caplog.text
        or "cached:no_redirect_200" in caplog.text
    )
