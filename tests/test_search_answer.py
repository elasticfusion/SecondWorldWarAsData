"""A degraded search answer is not an answer (owner 2026-12-12).

Seen 2026-12-12 from the ECS NAT egress: Google and Yandex answered CAPTCHAs and OpenSERP's Bing
engine searched the first word only. These are the real results the probes got.
"""

from unittest import mock

import pytest

from src.utils import search_answer, service_outage

BIBLE = [
    {
        "title": "John 1 NIV - The Word Became Flesh - In the - Bible Gateway",
        "url": "https://www.biblegateway.com/passage/?search=John+1&version=NIV",
        "description": "In the beginning was the Word",
    },
    {
        "title": "John (given name) - Wikipedia",
        "url": "https://en.m.wikipedia.org/wiki/John_(given_name)",
    },
    {
        "title": "JOHN Definition & Meaning - Merriam-Webster",
        "url": "https://www.merriam-webster.com/dictionary/john",
    },
]
CARL = [
    {
        "title": "Carl's Jr. - Order Burgers, Breakfast",
        "url": "https://www.carlsjr.com/",
    },
    {
        "title": "Dr. Carl Spirazza, DO - Family Medicine Physician",
        "url": "https://www.healthgrades.com/physician/dr-carl-spirazza-x5wmh",
    },
    {
        "title": "Carl (name) - Wikipedia",
        "url": "https://en.wikipedia.org/wiki/Carl_(name)",
    },
]
SPAATZ = [
    {
        "title": "Spaatz, Carl - Britannica",
        "url": "https://www.britannica.com/biography/Carl-Spaatz",
        "description": "American air commander in World War II",
    },
    {
        "title": "Carl Spaatz - Wikipedia",
        "url": "https://en.wikipedia.org/wiki/Carl_Spaatz",
    },
    {
        "title": "General Carl A. Spaatz",
        "url": "https://www.af.mil/About-Us/Biographies/",
    },
]


@pytest.fixture(autouse=True)
def _fresh():
    search_answer.reset()
    yield
    search_answer.reset()


@pytest.mark.parametrize(
    "query, rows",
    [
        ("John W. Merrill Lt. Col. USA World War II military service", BIBLE),
        ("John Wilkes Rear Adm. United States WWII biography", BIBLE),
        ("Carl Spaatz WWII general biography", CARL),
    ],
)
def test_first_word_only_answers_are_degraded(query, rows):
    assert search_answer.degraded(query, rows) is True


@pytest.mark.parametrize(
    "query, rows",
    [
        ("Carl Spaatz WWII general biography", SPAATZ),  # a real answer
        ("Spaatz", CARL),  # one usable word: nothing to tell
        ("Carl Spaatz", []),  # nothing found is an answer
        # a match on any word but the first counts - the unit, "WWII" - not only the surname
        (
            "John W. Merrill 101st Airborne",
            [{"title": "101st Airborne Division history"}],
        ),
    ],
)
def test_real_or_undecidable_answers_are_not_degraded(query, rows):
    assert search_answer.degraded(query, rows) is False


def test_words_match_whole_never_inside_another_word():
    rows = [{"title": "John school colors"}] * 3  # "col" is not in "school" / "colors"
    assert search_answer.degraded("John Lt. Col.", rows) is True


def test_a_run_of_degraded_answers_stops_the_run(monkeypatch, caplog):
    from src.utils import grok_models

    monkeypatch.setattr(search_answer, "_stop_after", lambda: 3)
    stops = []
    monkeypatch.setattr(grok_models, "stop_run", lambda *a, **k: stops.append(a[2]))
    q = "Carl Spaatz WWII general biography"
    assert search_answer.check(q, CARL, "t") and search_answer.check(q, CARL, "t")
    assert not stops
    search_answer.check(q, CARL, "t")
    assert len(stops) == 1 and "first query word" in stops[0]
    assert "openserp.answer_degraded" in caplog.text and "CAPTCHA" in caplog.text


def test_a_real_answer_resets_the_streak(monkeypatch):
    from src.utils import grok_models

    monkeypatch.setattr(search_answer, "_stop_after", lambda: 2)
    monkeypatch.setattr(grok_models, "stop_run", mock.Mock(side_effect=AssertionError))
    q = "Carl Spaatz WWII general biography"
    search_answer.check(q, CARL, "t")
    assert search_answer.check(q, SPAATZ, "t") is False
    search_answer.check(q, CARL, "t")  # 1 again, not 2: no stop


@pytest.mark.parametrize(
    "raw, expect", [(None, 10), (0, 10), (-3, 10), ("x", 10), (4, 4)]
)
def test_the_stop_is_soft_coded(monkeypatch, raw, expect):
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda: {"openserp": {} if raw is None else {"degraded_stop_after": raw}},
    )
    assert search_answer._stop_after() == expect


def test_a_degraded_openserp_answer_is_never_cached(monkeypatch):
    """Through the real reader: OpenSERP answered 200 with Bing's first-word junk."""
    from types import SimpleNamespace

    from src.enrichment import openserp_enrichment as oe

    body = {
        "results": [{"url": r["url"], "title": r["title"], "snippet": ""} for r in CARL]
    }
    resp = SimpleNamespace(status_code=200, json=lambda: body)
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: resp
    )
    monkeypatch.setattr("time.sleep", lambda s: None)
    breaker = mock.Mock()
    monkeypatch.setattr(oe, "_breaker_record_failure", breaker)
    with pytest.raises(oe._SearchFailed):
        oe._live_search(
            "Carl Spaatz WWII general biography", "http://10.0.0.5:7001", 5, 0, {}
        )
    breaker.assert_not_called()  # OpenSERP answered: not its outage
    assert oe.get_metrics()["queries_degraded"] >= 1


def test_the_bibliography_reader_treats_it_as_no_answer(monkeypatch):
    from types import SimpleNamespace

    from src.enrichment import bibliography_resolver as br

    resp = SimpleNamespace(status_code=200, json=lambda: {"results": CARL})
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: resp
    )
    assert (
        br._openserp_fetch_results(
            None, "http://10.0.0.5:7001", "Carl Spaatz WWII general biography"
        )
        is None
    )


def test_a_first_word_only_image_answer_is_degraded():
    rows = [
        {"title": "Photo frames on sale", "page_url": "https://shop.example/photo"}
    ] * 3
    assert search_answer.degraded("Photo of Pietro Badoglio WWII", rows) is True


def test_accents_stems_and_plurals_match():
    rows = [
        {"title": "Dusseldorf in 1945"},
        {"title": "A biographical sketch"},
        {"title": "Photos"},
    ]
    assert search_answer.degraded("Patton Düsseldorf", rows) is False
    assert search_answer.degraded("Patton biography", rows) is False
    assert search_answer.degraded("Patton photo", rows) is False


def test_a_surname_close_to_a_dictionary_word_is_not_a_match():
    """Seen: "Merrill" must not match "Merriam-Webster" (a 5-letter stem did)."""
    assert (
        search_answer.degraded(
            "John W. Merrill Lt. Col. USA World War II military service", BIBLE
        )
        is True
    )


def test_too_few_results_to_tell():
    assert (
        search_answer.degraded("Carl Spaatz WWII general biography", CARL[:2]) is False
    )


def test_the_stop_names_its_cause_and_its_class(monkeypatch):
    from src.utils import grok_models

    monkeypatch.setattr(search_answer, "_stop_after", lambda: 1)
    monkeypatch.setattr(grok_models, "_stopped", {})
    with pytest.raises(grok_models.SearchDegraded):
        search_answer.check("Carl Spaatz WWII general biography", CARL, "t")
    assert issubclass(grok_models.SearchDegraded, grok_models.ServiceUnreachable)
    assert issubclass(grok_models.SearchDegraded, BaseException)
    assert not issubclass(
        grok_models.SearchDegraded, Exception
    )  # no fail-safe absorbs it
    monkeypatch.setattr(grok_models, "_stopped", {})


def test_the_stop_leaves_the_search_through_every_handler(monkeypatch):
    """ServiceUnreachable is a BaseException: _live_search's `except Exception` and
    prefetch_search's `except _SearchFailed` must let it through."""
    from types import SimpleNamespace

    from src.enrichment import openserp_enrichment as oe
    from src.utils import grok_models

    body = {
        "results": [{"url": r["url"], "title": r["title"], "snippet": ""} for r in CARL]
    }
    resp = SimpleNamespace(status_code=200, json=lambda: body)
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: resp
    )
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(search_answer, "_stop_after", lambda: 1)
    monkeypatch.setattr(grok_models, "_stopped", {})
    monkeypatch.setattr(oe, "_breaker_is_open", lambda: False)
    monkeypatch.setattr(
        "src.utils.search_cache.cached_answer", lambda s, k, live, **kw: live()
    )
    with pytest.raises(grok_models.SearchDegraded):
        oe.prefetch_search(
            "Carl Spaatz WWII general biography", "http://10.0.0.5:7001", 5
        )
    monkeypatch.setattr(grok_models, "_stopped", {})


def test_the_worker_says_degraded_engines_and_starts_a_fresh_streak(
    monkeypatch, caplog
):
    import openserp_worker as w
    from src.enrichment import openserp_enrichment as oe
    from src.utils import grok_models

    monkeypatch.setattr(w._shutdown, "wait", lambda s: None)
    search_answer._streak["n"] = 9
    grok_models._stopped["transient"] = {
        "cls": grok_models.SearchDegraded,
        "until": 9e12,
    }
    assert w._pause_on_outage(grok_models.SearchDegraded("openserp: x")) == "defer"
    assert (
        "openserp_worker.engines_degraded" in caplog.text and "CAPTCHA" in caplog.text
    )
    assert search_answer._streak["n"] == 0
    assert (
        "transient" not in grok_models._stopped
    )  # the process-wide Grok stop is over too
    assert (
        w._pause_on_outage(grok_models.ServiceUnreachable("openserp: down")) == "defer"
    )
    assert "openserp_worker.openserp_down" in caplog.text


def test_a_short_answer_does_not_reset_the_streak():
    """A degraded engine returning one or two junk rows must not keep clearing the count."""
    q = "Carl Spaatz WWII general biography"
    search_answer.check(q, CARL, "t")
    search_answer.check(
        q, SPAATZ[:2], "t"
    )  # too few to judge: neither counted nor reset
    assert search_answer._streak["n"] == 1


def test_the_answer_that_stops_the_run_is_counted(monkeypatch):
    from types import SimpleNamespace

    from src.enrichment import openserp_enrichment as oe
    from src.utils import grok_models

    body = {
        "results": [{"url": r["url"], "title": r["title"], "snippet": ""} for r in CARL]
    }
    resp = SimpleNamespace(status_code=200, json=lambda: body)
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: resp
    )
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(search_answer, "_stop_after", lambda: 1)
    monkeypatch.setattr(grok_models, "_stopped", {})
    oe.reset_metrics()
    with pytest.raises(grok_models.SearchDegraded):
        oe._live_search(
            "Carl Spaatz WWII general biography", "http://10.0.0.5:7001", 5, 0, {}
        )
    assert oe.get_metrics()["queries_degraded"] == 1
    monkeypatch.setattr(grok_models, "_stopped", {})


def test_known_blind_spot_foreign_pages_naming_only_the_subject():
    """Documented: foreign pages that name only "Patton" read as degraded (10 in a row stop a run;
    the book resumes on its own). A shared stem is no blind spot: "Biographie" is "biography".
    """
    rows = [
        {
            "title": "George S. Patton",
            "url": "https://de.wikipedia.org/wiki/George_S._Patton",
        },
        {"title": "Patton - Lebenslauf", "url": "https://example.de/patton"},
        {"title": "Patton (Film)", "url": "https://example.de/f/patton"},
    ]
    assert search_answer.degraded("Patton WWII general biography", rows) is True
    rows[2] = {"title": "Patton Biographie", "url": "https://example.de/b/patton"}
    assert search_answer.degraded("Patton WWII general biography", rows) is False


def test_the_worker_never_clears_another_callers_stop(monkeypatch):
    """Only the degraded-engines stop is the worker's to end; a funding stop stays."""
    import openserp_worker as w
    from src.utils import grok_models

    monkeypatch.setattr(w._shutdown, "wait", lambda s: None)
    monkeypatch.setattr(
        grok_models,
        "_stopped",
        {"transient": {"cls": grok_models.GrokFundsExhausted, "until": 9e12}},
    )
    w._pause_on_outage(grok_models.SearchDegraded("openserp: x"))
    assert grok_models.transient_stop_class() is grok_models.GrokFundsExhausted


def test_the_streak_starts_again_after_it_stops_the_run(monkeypatch):
    from src.utils import grok_models

    monkeypatch.setattr(search_answer, "_stop_after", lambda: 2)
    monkeypatch.setattr(grok_models, "_stopped", {})
    q = "Carl Spaatz WWII general biography"
    search_answer.check(q, CARL, "t")
    with pytest.raises(grok_models.SearchDegraded):
        search_answer.check(q, CARL, "t")
    assert search_answer._streak["n"] == 0  # a later answer starts a new count
    monkeypatch.setattr(grok_models, "_stopped", {})
