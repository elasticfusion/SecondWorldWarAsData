"""Owner decision Q18 (2026-12-07): a Wikimedia HTTP 403 STOPS the run and alerts a human.

The stop is ``WikimediaBlocked`` (a ``grok_models.ServiceUnreachable``: a BaseException, so no
``except Exception`` turns it into "not found"; ``stop_cause.run_main`` holds the book: EXIT_CONFIG).
Also: disambiguation pages are never an entity's article.
"""

import logging

import pytest
import requests

from src.enrichment import _wikipedia_common as WCOM
from src.utils import grok_models, observe, stop_cause
from src.utils import wikimedia_client as WC


class _Resp:
    def __init__(self, status=403, text="Please set a user-agent"):
        self.status_code, self.text, self.headers = status, text, {}


@pytest.fixture
def served(monkeypatch):
    """Replace the network send: .calls counts requests, .status is the answer."""

    class S:
        calls = 0
        status = 403

    def send(provider, endpoint, subject, request):
        S.calls += 1
        return _Resp(S.status)

    monkeypatch.setattr(WC, "_send", send)
    monkeypatch.setattr(WC, "_pace", lambda host: None)
    observe.reset_counted_warnings()
    WC.reset_state()
    return S


def _get(subject="Patton"):
    return WC.wikimedia_get("wikipedia", WC.WIKIPEDIA_API, subject=subject)


def test_403_raises_a_run_stop_not_an_exception(served):
    with pytest.raises(WC.WikimediaBlocked) as ei:
        _get()
    assert isinstance(ei.value, grok_models.ServiceUnreachable)
    assert not isinstance(ei.value, Exception)  # no fail-safe handler can absorb it


def test_no_further_wikimedia_call_after_a_403(served):
    with pytest.raises(WC.WikimediaBlocked):
        _get()
    served.status = 200
    for subject in ("A", "B"):
        with pytest.raises(WC.WikimediaBlocked):
            _get(subject)
    with pytest.raises(WC.WikimediaBlocked):
        WC.wikimedia_json_or_transient("wikipedia", WC.WIKIPEDIA_API, {}, "C")
    assert served.calls == 1


def test_one_actionable_alert_names_host_user_agent_and_checks(served, caplog):
    caplog.set_level(logging.WARNING)
    for _ in range(3):
        with pytest.raises(WC.WikimediaBlocked):
            _get()
    lines = [
        r.message for r in caplog.records if "OBSERV wikimedia.blocked" in r.message
    ]
    assert len(lines) == 1
    line = lines[0]
    assert "status=error" in line
    assert "en.wikipedia.org" in line
    assert "SecondWorldWarAsData" in line  # the User-Agent in use
    for hint in ("WIKIMEDIA_CONTACT", "BlockList", "Etiquette", "Please"):
        assert hint in line


def test_403_on_a_redirect_hop_also_stops(monkeypatch, served):
    answers = [_Resp(302), _Resp(403)]
    monkeypatch.setattr(WC, "_send", lambda *a, **k: answers.pop(0))
    answers[0].headers = {"Location": "https://commons.wikimedia.org/w/api.php"}
    with pytest.raises(WC.WikimediaBlocked):
        _get()


def test_json_helpers_do_not_swallow_the_stop(served):
    for call in (
        lambda: WC.wikipedia_json_or_transient({}, "x"),
        lambda: WC.wikimedia_json("wikipedia", WC.WIKIPEDIA_API, {}, "x"),
    ):
        WC.reset_state()
        with pytest.raises(WC.WikimediaBlocked):
            call()


def test_lookup_wikipedia_page_does_not_turn_the_stop_into_transient_or_miss(served):
    with pytest.raises(WC.WikimediaBlocked):
        WCOM.lookup_wikipedia_page(
            "Sherman", subject="equipment", accept_page=lambda p, t: p
        )


def test_fetch_commons_license_does_not_swallow_the_stop(served):
    with pytest.raises(WC.WikimediaBlocked):
        WCOM.fetch_commons_license("X.jpg")


def test_run_main_holds_the_book_for_the_operator(served):
    def main():
        _get()

    # held (EXIT_CONFIG), never deferred-and-resumed into the same 403
    assert stop_cause.run_main(main) == stop_cause.EXIT_CONFIG


def test_other_transport_errors_stay_transient(monkeypatch, served):
    def boom(provider, endpoint, subject, request):
        return WC._transient(provider, subject, "fetch_error", error="X")

    monkeypatch.setattr(WC, "_send", boom)
    assert _get() is WC.TRANSIENT
    assert issubclass(requests.RequestException, Exception)


# --- disambiguation -------------------------------------------------------------------------


def test_is_disambiguation_reads_pageprops():
    assert WCOM.is_disambiguation({"pageprops": {"disambiguation": ""}})
    assert not WCOM.is_disambiguation({"pageprops": {"wikibase_item": "Q1"}})
    assert not WCOM.is_disambiguation({})


def test_page_params_request_the_disambiguation_prop():
    assert "pageprops" in WCOM._PAGE_PARAMS["prop"]
    assert WCOM._PAGE_PARAMS["ppprop"] == "disambiguation"


def test_lookup_skips_a_disambiguation_page(monkeypatch):
    page = {
        "title": "Sherman",
        "extract": "Sherman may refer to: M4 Sherman tank in World War II",
        "pageprops": {"disambiguation": ""},
    }
    monkeypatch.setattr(WCOM, "_cached_article", lambda s, t: None)
    monkeypatch.setattr(
        WC,
        "wikimedia_json_or_transient",
        lambda *a, **k: {"query": {"pages": {"1": page}}},
    )
    seen = []
    out = WCOM.lookup_wikipedia_page(
        "Sherman", subject="equipment", accept_page=lambda p, t: seen.append(p) or p
    )
    assert out is None and not seen  # a genuine miss; accept_page never saw it


# --- review fixes -------------------------------------------------------------------------------


def test_the_alert_excerpt_is_scrubbed(monkeypatch, served, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(_Resp.__init__, "__defaults__", (403, "bad\u202e\x1b[31m text"))
    with pytest.raises(WC.WikimediaBlocked):
        _get()
    line = [
        r.message for r in caplog.records if "OBSERV wikimedia.blocked" in r.message
    ][0]
    assert "\u202e" not in line and "\x1b" not in line


def test_docs_say_the_book_is_held_not_deferred():
    doc = WC.__doc__ + WC.WikimediaBlocked.__doc__
    assert "EXIT_CONFIG" in doc and "EXIT_CONNECTIVITY" not in doc
    assert "rate_limited / blocked" not in WC._transient.__doc__


def test_pool_cancels_queued_people_when_a_stop_is_raised():
    """A WikimediaBlocked out of future.result() must not leave the queued people to run."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from src.utils.pool_abort import cancel_queued_on_abort

    ran, gate = [], threading.Event()

    def work(i):
        if i == 0:
            gate.wait(5)
            raise WC.WikimediaBlocked("stop")
        ran.append(i)
        time.sleep(0.05)

    with pytest.raises(WC.WikimediaBlocked):
        with ThreadPoolExecutor(max_workers=1) as pool, cancel_queued_on_abort(pool):
            futures = [pool.submit(work, i) for i in range(6)]
            gate.set()
            for f in futures:
                f.result()
    assert len(ran) <= 1  # at most the one already running; the rest never started


def test_both_enrichment_pools_use_the_cancelling_guard():
    import inspect

    import src.extraction.bio_enrich_parallel as bep
    import src.extraction.enrich_biographies as eb

    assert "cancel_queued_on_abort" in inspect.getsource(eb._enrich_people_parallel)
    assert "cancel_queued_on_abort" in inspect.getsource(bep)


def test_enrich_people_parallel_stops_queued_people_on_a_block(monkeypatch, tmp_path):
    import time

    import src.extraction.enrich_biographies as eb

    ran = []

    def fake(pf, client, flag):
        ran.append(pf)
        time.sleep(0.05)
        raise WC.WikimediaBlocked("stop")

    monkeypatch.setattr(eb, "enrich_person_biography", fake)
    files = [tmp_path / f"p{i}.json" for i in range(8)]
    with pytest.raises(WC.WikimediaBlocked):
        eb._enrich_people_parallel(files, object(), False, 1)
    assert len(ran) <= 2  # the one running (and one that slipped in), not all eight
