"""Owner Q7 (2026-12-07): Grok place geocoding is REQUEST-BOUND.

Each geocode request carries its own RequestID; an answer that does not echo it is never trusted
(``src/utils/request_identity``); the RequestID and model are stored in the place's geocode
provenance. Also pins the ``portrait_check`` kind registered for the portrait vision check.
"""

import json
import threading

from src import grok_client as gc
from src.enrichment import places_grok_geocode as g
from src.utils import request_identity as ri

REPLY = {"found": True, "latitude": 50.77, "longitude": 6.08, "confidence": 0.9}


class _Client(gc.GrokClient):
    """A real GrokClient (real stamping/verification/cache keys) whose network call is a script."""

    def __init__(self, replies):
        self.model = "m-default"
        self._model_map = {g.GEOCODE_KIND: "grok-geo"}
        self.batch_mode = False
        self._cache_lock = threading.RLock()
        self._identity_reasked = set()
        self._store = {}
        self.replies = list(replies)  # callables rid -> reply text
        self.asked = []

    def _bump(self, counter):  # stats counters are not under test
        pass

    def _get_cache(self, cache_type):  # one plain dict per kind
        return self._store.setdefault(cache_type, {})

    def chat_completion(
        self,
        prompt,
        system_prompt=None,
        temperature=0.1,
        use_cache=True,
        cache_type="default",
        cache_key=None,
    ):
        self.asked.append((prompt, cache_type))
        key = cache_key or self._make_cache_key(
            prompt, temperature, self._get_model(cache_type), system_prompt or ""
        )
        cache = self._get_cache(cache_type)
        if key not in cache:
            rid = ri._RID.search(prompt.rsplit(ri._MARK, 1)[-1]).group(1)
            cache[key] = self.replies.pop(0)(rid)
        return cache[key]


def _echo(**extra):
    return lambda rid: json.dumps({**REPLY, "RequestID": rid, **extra})


def test_kinds_are_registered_request_bound_without_a_book():
    for kind in ("place_geocode", "portrait_check"):
        assert kind in ri.REQUEST_BOUND and ri.is_request_bound(kind)
        assert not ri.is_bound(
            kind, "Some_Book"
        )  # RequestID only; BookID is DOC_BOUND's
        assert kind not in ri.BOOK_BOUND | ri.DOC_BOUND
    _, bid, rid = ri.stamp("P", "S", "place_geocode", None)
    assert bid == "" and len(rid) == 16


def test_the_request_carries_its_requestid_and_the_echo_is_stored():
    client = _Client([_echo()])
    result = g.ask_geocode(client, "Aachen?", "sys", "grok")
    prompt, kind = client.asked[0]
    assert kind == "place_geocode" and "RequestID" in prompt
    assert result.found and result.latitude == 50.77 and not result.unparsed
    assert result.model == "grok-geo"
    assert result.request_id == client.request_id_for("Aachen?", "sys", "place_geocode")
    place = {}
    g._apply_result(place, result)
    assert place["geocode_request_id"] == result.request_id
    assert place["geocode_model"] == "grok-geo"


def test_another_requests_answer_is_never_trusted():
    wrong = lambda rid: json.dumps({**REPLY, "RequestID": "0" * 16})  # noqa: E731
    client = _Client([wrong, wrong])
    result = g.ask_geocode(client, "Aachen?", "sys", "grok")
    assert result.unparsed and not result.found and not result.transient
    assert result.latitude is None and result.request_id is None
    assert "identity" in (result.note or "")
    assert client._store["place_geocode"] == {}  # evicted, never read again


def test_an_unechoed_answer_is_accepted_but_its_provenance_claims_no_requestid():
    client = _Client([lambda rid: json.dumps(REPLY)])
    result = g.ask_geocode(client, "Aachen?", "sys", "grok")
    assert result.found and result.model == "grok-geo"
    assert result.request_id is None  # not proven: never recorded as if it echoed
    place = {}
    g._apply_result(place, result)
    assert "geocode_request_id" not in place


def test_a_bare_array_answer_is_unusable_not_a_not_found():
    client = _Client([lambda rid: "[1, 2]", lambda rid: "[1, 2]"])
    result = g.ask_geocode(client, "Aachen?", "sys", "grok")
    assert result.unparsed and not result.found


def test_the_same_request_gets_the_same_id_in_any_book_scope():
    client = _Client([])
    plain = client.request_id_for("P", "S", "place_geocode")
    with gc.book_scope("Some_Book"):
        assert client.request_id_for("P", "S", "place_geocode") == plain
