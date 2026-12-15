"""E2: NARA refusals, unreadable pull# rows and Grok vision failures are never recorded as answers."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.enrichment import bibliography_resolver as br
from src.enrichment import nara_pull_list as npl
from src.enrichment import nara_vision as nv
from src.grok_client import BatchModeCollecting
from src.utils import service_outage
from src.utils.grok_models import GrokModelUnavailable

REC = {
    "status": "pulled",
    "by": "D",
    "at": 5,
    "notes": "Box",
    "history": [{"status": "pulled"}],
}


# --- bibliography_resolver ---------------------------------------------------------------------
def _resp(code):
    return SimpleNamespace(
        status_code=code, headers={"Content-Type": "text/html"}, text=""
    )


@pytest.fixture
def seen(monkeypatch):
    service_outage.reset()
    br._nara_auth_alerted[0] = False
    errors, warns = [], []
    monkeypatch.setattr(br, "observe_error", lambda *a, **k: errors.append((a, k)))
    monkeypatch.setattr(
        br, "observe_warn_counted", lambda *a, **k: warns.append((a, k))
    )
    return errors, warns


@pytest.mark.parametrize("code", [401, 403])
def test_a_refused_key_is_an_outage_alerted_once(seen, code):
    errors, _ = seen
    assert br._interpret_nara_response(_resp(code), "q") is None
    assert br._interpret_nara_response(_resp(code), "q") is None
    assert "nara" in service_outage.this_run()["failed"]
    assert len(errors) == 1
    assert "nara_api_key" in errors[0][1]["note"]


def test_a_malformed_request_is_a_counted_warning_not_an_answer(seen):
    errors, warns = seen
    assert br._interpret_nara_response(_resp(400), "my query") is None
    assert not errors and "nara" not in service_outage.this_run()["failed"]
    assert warns[0][1]["http_status"] == 400 and warns[0][1]["q"] == "my query"
    assert "malformed" in warns[0][1]["note"]


# --- nara_pull_list ----------------------------------------------------------------------------
class FakeTable:
    name = "t"

    def __init__(self, items):
        self.items = items
        self.puts = []
        self.batch_calls = []
        self.unprocessed_once = False
        self.meta = SimpleNamespace(client=self)

    def get_item(self, Key, ConsistentRead):
        it = self.items.get(Key["cache_key"])
        return {"Item": it} if it else {}

    def put_item(self, Item):
        self.puts.append(Item)

    def batch_get_item(self, RequestItems):
        keys = RequestItems["t"]["Keys"]
        self.batch_calls.append(len(keys))
        assert len(keys) <= 100
        if self.unprocessed_once and len(self.batch_calls) == 1:
            first, rest = keys[:1], keys[1:]
            got = [
                self.items[k["cache_key"]]
                for k in first
                if k["cache_key"] in self.items
            ]
            return {"Responses": {"t": got}, "UnprocessedKeys": {"t": {"Keys": rest}}}
        got = [self.items[k["cache_key"]] for k in keys if k["cache_key"] in self.items]
        return {"Responses": {"t": got}, "UnprocessedKeys": {}}


def _item(i):
    return npl.PullItem(item_id=f"nara-{i}", kind=npl.EXACT, record_group=1)


def _good(i):
    return {"cache_key": f"pull#nara-{i}", "response": json.dumps(REC)}


def test_apply_statuses_batches_100_keys_and_retries_unprocessed(monkeypatch):
    monkeypatch.setattr(npl.time, "sleep", lambda s: None)
    t = FakeTable({f"pull#nara-{i}": _good(i) for i in range(250)})
    t.unprocessed_once = True
    items = npl.apply_statuses([_item(i) for i in range(250)], t)
    assert all(i.status == "pulled" for i in items)
    assert max(t.batch_calls) <= 100 and not t.puts


def test_unprocessed_keys_that_never_clear_fail_loudly(monkeypatch):
    monkeypatch.setattr(npl.time, "sleep", lambda s: None)
    errs = []
    monkeypatch.setattr(npl, "observe_error", lambda *a, **k: errs.append(a))
    t = FakeTable({})
    t.batch_get_item = lambda RequestItems: {
        "Responses": {},
        "UnprocessedKeys": RequestItems,
    }
    with pytest.raises(OSError):
        npl.apply_statuses([_item(1)], t)
    assert errs[0][1] == "batch_get_unprocessed"


def test_a_corrupt_row_is_flagged_kept_and_refused_by_set_status(monkeypatch):
    warns, errs = [], []
    monkeypatch.setattr(
        npl, "observe_warn_counted", lambda *a, **k: warns.append((a, k))
    )
    monkeypatch.setattr(npl, "observe_error", lambda *a, **k: errs.append((a, k)))
    bad = {"cache_key": "pull#nara-1", "response": "{not json"}
    t = FakeTable({"pull#nara-1": bad, "pull#nara-2": _good(2)})
    items = npl.apply_statuses([_item(1), _item(2)], t)
    assert "UNREADABLE" in items[0].notes and items[1].status == "pulled"
    assert warns[0][1]["raw"] == "{not json"
    with pytest.raises(npl.UnreadablePullRow):
        npl.set_status(t, "nara-1", "requested", "D")
    assert t.puts == [] and t.items["pull#nara-1"] is bad
    assert errs[0][0][1] == "set_status_refused"
    assert "pull#nara-1" in errs[0][1]["note"]


def test_set_status_on_a_missing_row_still_creates_it():
    t = FakeTable({})
    npl.set_status(t, "nara-9", "requested", "D")
    assert len(t.puts) == 1


# --- nara_vision -------------------------------------------------------------------------------
PAGE = {"url": "https://x/p.jpg", "page": 1}


def _ask_with(monkeypatch, exc):
    monkeypatch.setattr(nv, "_image", lambda page: (b"img", ""))
    monkeypatch.setattr(nv, "_prompt", lambda *a: "p")
    grok = MagicMock()
    grok.extract_json_with_image_base64.side_effect = exc
    return nv._ask(PAGE, "cit", {}, grok)


def test_a_grok_failure_is_unchecked_with_a_counted_warning(monkeypatch):
    warns = []
    monkeypatch.setattr(
        nv, "observe_warn_counted", lambda *a, **k: warns.append((a, k))
    )
    out = _ask_with(monkeypatch, RuntimeError("boom"))
    assert out["verdict"] == nv.UNCHECKED and "RuntimeError" in out["reason"]
    assert warns and warns[0][1]["key"] == ("RuntimeError",)
    assert nv._combine([out]) == nv.UNCHECKED  # never evidence for or against


def test_run_stops_and_batch_collecting_still_propagate(monkeypatch):
    with pytest.raises(GrokModelUnavailable):
        _ask_with(monkeypatch, GrokModelUnavailable("m", "gone"))
    with pytest.raises(BatchModeCollecting):
        _ask_with(monkeypatch, BatchModeCollecting("q"))
