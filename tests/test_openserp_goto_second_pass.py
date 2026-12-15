"""A fresh Google /goto is "not ready" for 1-2 minutes; step 5 comes back for it (2026-12-12).

Seen from the ECS NAT: right after a search, google.com/goto answers a ~28 KB "please wait" page
(HTTP 200 with a ``delayMillis`` timer); 60-120 s later the same link answers the 302. Resolving
within seconds dropped every Google result (33 of 33 in one run) AND stamped the entity searched on
its other engines' rows. Now, in an entity search, the answer is held, the entity's search stops
(``EntityDeferred``), and the step runs a second pass once the links are old enough, reading the
held answer back (no new OpenSERP query). Every other caller keeps the old outage behaviour.
"""

import inspect
from types import SimpleNamespace
from unittest import mock

import pytest

from src.enrichment import openserp_enrichment as oe
from src.utils import search_redirect as sr
from src.utils import service_outage

GOTO = "https://www.google.com/goto?url=CAESgQEBxCJF11Ld7vUm0HEeZLDKiAQqBrkR"
TARGET = "https://en.wikipedia.org/wiki/Russell_Reeder"
OTHER = {
    "url": "https://www.army.mil/article/1",
    "title": "Reeder",
    "description": "d",
}
_GET = "src.utils.url_hygiene.safe_get_with_reason"


def _resp(status, location="", content=b""):
    headers = {"Location": location} if location else {}
    return (
        SimpleNamespace(status_code=status, headers=headers, content=content),
        "ok",
    )


# Google's "please wait" page (its timer is how it is told apart from a CAPTCHA 200)
WAIT_PAGE = _resp(200, content=b"<script>var a={delayMillis:1500,challengeString:''}")
CAPTCHA = _resp(200, content=b"<html>unusual traffic from your computer network</html>")
REDIRECT = _resp(302, TARGET)


class _Backend:
    def __init__(self):
        self.store = {}

    def get(self, k):
        return self.store.get(k)

    def put(self, k, v, ttl_days=30):
        self.store[k] = v


@pytest.fixture
def env(monkeypatch, tmp_path):
    service_outage.reset()
    oe._drop_held()
    backend = _Backend()
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    monkeypatch.setattr(oe, "_goto_ready_seconds", lambda: 0.0)
    # one result page per search: these pin the held-answer mechanism of a page
    monkeypatch.setattr(oe, "_paging_limits", lambda: (5, 1))
    calls = []

    def live(query, url, limit, start, cfg, images=False, hold=None):
        calls.append(query)
        raw = [{"url": GOTO, "title": "Russell Reeder", "description": "d"}, OTHER]
        not_ready = [] if hold is not None else None
        mapped = oe._unwrapped(raw, not_ready=not_ready)
        if not_ready and hold is not None:
            hold.append(raw)
        return mapped

    monkeypatch.setattr(oe, "_live_search", live)
    oe.reset_circuit()
    yield SimpleNamespace(backend=backend, calls=calls, root=tmp_path)
    oe._drop_held()
    service_outage.reset()


def _entity_search(root, query="Russell Reeder"):
    """One query inside an entity search (as ``_search_entity`` runs it): (rows or None when
    the entity was deferred, its trace)."""
    trace = oe._new_trace("people", "f.json", {"PersonID": "01X"}, "Russell Reeder")
    token = oe._output_root.set(root)
    try:
        with oe._tracing(trace):
            try:
                return oe.prefetch_search(query, "http://openserp", limit=5), trace
            except oe.EntityDeferred:
                return None, trace
    finally:
        oe._output_root.reset(token)


def test_googles_wait_page_is_not_ready_a_deferral_for_a_caller_that_can_wait():
    with mock.patch(_GET, return_value=WAIT_PAGE):
        with service_outage.watch() as scope:
            waiting = []
            assert sr.unwrap_results([{"url": GOTO}], not_ready=waiting) == []
    assert waiting == [GOTO]
    assert scope == [sr.SERVICE]  # the work item is not cached / not a miss
    assert sr.SERVICE not in service_outage.this_run()["failed"]  # not reported down


def test_for_any_other_caller_the_wait_page_is_still_an_outage():
    # the bibliography, Amazon and SQS-worker paths never come back: "please wait" stays loud
    with mock.patch(_GET, return_value=WAIT_PAGE):
        with service_outage.watch() as scope:
            assert sr.unwrap_results([{"url": GOTO}]) == []
    assert scope == [sr.SERVICE]
    assert sr.SERVICE in service_outage.this_run()["failed"]


def test_a_200_that_is_not_the_wait_page_is_an_outage_even_for_a_caller_that_can_wait():
    with mock.patch(_GET, return_value=CAPTCHA):
        waiting = []
        assert sr.unwrap_results([{"url": GOTO}], not_ready=waiting) == []
    assert waiting == []
    assert sr.SERVICE in service_outage.this_run()["failed"]


def test_the_body_cap_fits_googles_wait_page():
    # a ~28 KB body over the old 4 KB cap was read as an error, never as the 200 it is
    with mock.patch(_GET, return_value=WAIT_PAGE) as get:
        sr.unwrap(GOTO)
    assert get.call_args.kwargs["max_bytes"] >= 64 * 1024


def test_a_not_ready_answer_is_held_not_cached_and_the_entity_search_stops(env):
    with mock.patch(_GET, return_value=WAIT_PAGE):
        rows, trace = _entity_search(env.root)
    assert rows is None  # EntityDeferred: no further query or Grok call for this entity
    assert oe.held_answers() == 1
    assert env.backend.store == {}  # a partial answer is never cached
    assert trace["queries"][-1]["status"] == "deferred"


def test_the_second_pass_reads_the_held_answer_back_resolves_and_caches_it(env):
    with mock.patch(_GET, return_value=WAIT_PAGE):
        _entity_search(env.root)
    with mock.patch(_GET, return_value=REDIRECT):
        rows, trace = _entity_search(env.root)
    assert env.calls == ["Russell Reeder"]  # OpenSERP was asked once, not twice
    assert {r["url"] for r in rows} == {TARGET, OTHER["url"]}
    assert trace["queries"][-1]["status"] == "results"
    assert oe.held_answers() == 0 and len(env.backend.store) == 1


def test_still_not_ready_after_the_wait_is_an_outage_and_the_entity_stays_unsearched(
    env,
):
    with mock.patch(_GET, return_value=WAIT_PAGE):
        _entity_search(env.root)
        rows, trace = _entity_search(env.root)
    assert rows is None and trace["queries"][-1]["status"] == "deferred"
    assert sr.SERVICE in service_outage.this_run()["failed"]
    assert env.backend.store == {}


def test_a_held_answer_too_young_is_never_searched_again_meanwhile(env, monkeypatch):
    with mock.patch(_GET, return_value=WAIT_PAGE):
        _entity_search(env.root)
    monkeypatch.setattr(oe, "_goto_ready_seconds", lambda: 3600.0)
    rows, trace = _entity_search(
        env.root
    )  # another entity with the same query, too soon
    assert rows is None and env.calls == ["Russell Reeder"]  # no second OpenSERP query
    assert oe.held_answers() == 1


def test_a_search_outside_an_entity_search_never_holds_or_defers(env):
    # e.g. the SQS worker's prefetch: no second pass would ever read a held answer back
    trace = oe._new_trace("people", "", {}, "")
    with mock.patch(_GET, return_value=WAIT_PAGE), oe._tracing(trace):
        rows = oe.prefetch_search("Russell Reeder", "http://openserp", limit=5)
    assert rows == [OTHER] and oe.held_answers() == 0
    assert sr.SERVICE in service_outage.this_run()["failed"]  # an outage, as before
    assert env.backend.store == {}


def test_a_deferred_entity_is_left_unsearched_and_counted(monkeypatch, tmp_path):
    def search():
        raise oe.EntityDeferred("q")

    before = oe._metric_value("entities_deferred")
    assert (
        oe._search_entity(
            "people", "f.json", {"PersonID": "01X"}, "N", tmp_path, search
        )
        is None
    )
    assert oe._metric_value("entities_deferred") == before + 1
    assert oe._output_root.get() is None  # reset whatever happened


def test_the_step_runs_a_second_pass_only_when_answers_are_held(monkeypatch):
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    monkeypatch.setattr(oe, "_goto_ready_seconds", lambda: 0.0)
    oe._drop_held()
    runs = []

    def driver():
        runs.append(1)
        if len(runs) == 1:
            oe._hold_answer("s", "k", [{"url": GOTO}])
        else:
            oe._take_held("s", "k")
        return 1

    assert oe._with_goto_second_pass(driver)() == 2
    assert len(runs) == 2 and len(slept) == 1

    runs.clear()
    assert oe._with_goto_second_pass(lambda: runs.append(1) or 0)() == 0
    assert len(runs) == 1  # nothing held: no second pass


def test_the_second_pass_never_doubles_the_max_items_budget(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(oe, "_goto_ready_seconds", lambda: 0.0)
    oe._drop_held()
    budgets = []

    def driver(people_dir, openserp_url, grok_client=None, max_items=None):
        budgets.append(max_items)
        if len(budgets) == 1:
            oe._metric("entities_deferred", 2)
            oe._hold_answer("s", "k", [{"url": GOTO}])
        return 0

    oe._with_goto_second_pass(driver)("dir", "u", None, 50)
    assert budgets == [50, 2]  # the second pass: only the 2 deferred entities


def test_answers_held_in_the_second_pass_are_dropped_and_said(monkeypatch, caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()  # a counted warning another test logged first must not hide this one
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(oe, "_goto_ready_seconds", lambda: 0.0)
    oe._drop_held()

    def driver():
        oe._hold_answer("s", "k", [{"url": GOTO}])  # held again in every pass
        return 0

    oe._with_goto_second_pass(driver)()
    assert oe.held_answers() == 0
    assert "goto_second_pass_done" in caplog.text and "goto_held_left" in caplog.text


@pytest.mark.parametrize(
    "name", ["people", "equipment", "source_sections", "groups", "places"]
)
def test_every_openserp_step_has_the_second_pass_and_a_max_items_parameter(name):
    fn = getattr(oe, f"enrich_{name}_with_openserp")
    assert fn.__wrapped__.__name__ == f"enrich_{name}_with_openserp"
    assert "max_items" in inspect.signature(fn.__wrapped__).parameters
