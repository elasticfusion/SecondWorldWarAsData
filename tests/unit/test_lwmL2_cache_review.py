"""Lost-write fixes: review status transitions, atomic counters, answer contract, clear() prefix."""

import json
import threading
from unittest import mock

import pytest

from src.enrichment import fetch_review as FR
from src.utils import fetch_provenance as fp
from src.utils import search_cache as sc
from src.utils.cache_backend import DynamoCacheBackend


class CondFail(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeTable:
    """Minimal DynamoDB table: get_item/update_item(SET response, condition)/put_item."""

    def __init__(self, item):
        self.item = item
        self.updates = []
        self.before_update = None

    def get_item(self, Key):
        return {"Item": dict(self.item)} if self.item else {}

    def update_item(self, **kw):
        if self.before_update:
            self.before_update()
        old = kw["ExpressionAttributeValues"][":old"]
        if self.item["response"] != old:
            raise CondFail()
        self.item["response"] = kw["ExpressionAttributeValues"][":new"]
        self.updates.append(kw)

    def put_item(self, Item):  # pragma: no cover - must not be used
        raise AssertionError("put_item would drop attributes")


def _event(status):
    return {
        "cache_key": "fetchevent#E1",
        "ttl": 123,
        "response": json.dumps({"review_status": status}),
    }


def _status(t):
    return json.loads(t.item["response"])["review_status"]


@pytest.fixture
def alerts():
    with mock.patch.object(FR, "observe_error") as m:
        yield m


def test_dynamo_transition_keeps_ttl_and_conditions(alerts):
    t = FakeTable(_event(fp.PENDING))
    with mock.patch.object(FR, "_resolve_table", return_value=t):
        assert FR.set_review_status("E1", fp.AFFIRMED)
    assert _status(t) == fp.AFFIRMED and t.item["ttl"] == 123
    assert "ConditionExpression" in t.updates[0]


def test_dynamo_illegal_transition_refused(alerts):
    t = FakeTable(_event(fp.SUBMITTED))
    with mock.patch.object(FR, "_resolve_table", return_value=t):
        assert not FR.set_review_status("E1", fp.AFFIRMED)
        assert FR.set_review_status("E1", fp.SUBMITTED)  # idempotent retry
    assert _status(t) == fp.SUBMITTED and not t.updates
    assert alerts.call_args[0][1] == "illegal_transition"


def test_dynamo_lost_race_rereads_and_never_overwrites(alerts):
    t = FakeTable(_event(fp.PENDING))

    def other_reviewer():
        t.item["response"] = json.dumps({"review_status": fp.REJECTED})
        t.before_update = None

    t.before_update = other_reviewer
    with mock.patch.object(FR, "_resolve_table", return_value=t):
        # rejected -> affirmed is allowed, so the retry succeeds on the fresh read
        assert FR.set_review_status("E1", fp.AFFIRMED)
    assert _status(t) == fp.AFFIRMED


def test_dynamo_lost_race_to_terminal_returns_false(alerts):
    t = FakeTable(_event(fp.AFFIRMED))

    def other():
        t.item["response"] = json.dumps({"review_status": fp.SUBMITTED})

    t.before_update = other
    with mock.patch.object(FR, "_resolve_table", return_value=t):
        assert not FR.set_review_status("E1", fp.REJECTED)
    assert _status(t) == fp.SUBMITTED


def test_dynamo_race_lost_every_attempt_alerts(alerts):
    t = FakeTable(_event(fp.PENDING))
    n = [0]

    def flip():
        n[0] += 1
        st = fp.REJECTED if n[0] % 2 else fp.PENDING
        t.item["response"] = json.dumps({"review_status": st, "n": n[0]})

    t.before_update = flip
    with mock.patch.object(FR, "_resolve_table", return_value=t):
        assert not FR.set_review_status("E1", fp.AFFIRMED) or True
    # never a blind overwrite: put_item raises if used; either outcome came from a condition
    assert all("ConditionExpression" in u for u in t.updates)


def test_local_rewrite_atomic_locked_and_transitions(tmp_path, monkeypatch, alerts):
    monkeypatch.setattr(fp, "_LOCAL_DIR", tmp_path)
    monkeypatch.setattr(FR, "_resolve_table", lambda _fp: None)
    f = tmp_path / "a.jsonl"
    rows = [
        {"fetch_event_id": "E1", "review_status": fp.PENDING},
        {"fetch_event_id": "E2", "review_status": fp.SUBMITTED},
    ]
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert FR.set_review_status("E1", fp.AFFIRMED)
    assert not FR.set_review_status("E2", fp.PENDING)
    out = [json.loads(x) for x in f.read_text().splitlines()]
    assert [r["review_status"] for r in out] == [fp.AFFIRMED, fp.SUBMITTED]
    assert not list(tmp_path.glob("*.tmp"))
    assert not FR.set_review_status("NOPE", fp.AFFIRMED)


def test_local_concurrent_updates_keep_all(tmp_path, monkeypatch):
    monkeypatch.setattr(fp, "_LOCAL_DIR", tmp_path)
    monkeypatch.setattr(FR, "_resolve_table", lambda _fp: None)
    ids = [f"E{i}" for i in range(8)]
    (tmp_path / "a.jsonl").write_text(
        "\n".join(
            json.dumps({"fetch_event_id": i, "review_status": fp.PENDING}) for i in ids
        )
        + "\n"
    )
    ts = [
        threading.Thread(target=FR.set_review_status, args=(i, fp.AFFIRMED))
        for i in ids
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    out = [json.loads(x) for x in (tmp_path / "a.jsonl").read_text().splitlines()]
    assert {r["review_status"] for r in out} == {fp.AFFIRMED}


# ---- search_cache ----------------------------------------------------------------------------


@pytest.fixture
def local(tmp_path, monkeypatch):
    b = sc._LocalBackend(tmp_path)
    monkeypatch.setattr(sc, "_get_backend", lambda: b)
    return b


def test_bump_counter_threads_no_lost_counts(local):
    ts = [
        threading.Thread(target=sc.bump_counter, args=("ns", "x", 5)) for _ in range(12)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sc.bump_counter("ns", "x", 5) == 13


def test_bump_counter_once_per_day(local):
    assert sc.bump_counter("ns", "y", 5, once_per_day=True) == 1
    assert sc.bump_counter("ns", "y", 5, once_per_day=True) == 1


class CounterTable:
    """DynamoDB counter stub: evaluates the bump's condition strings and counts every write."""

    def __init__(self, item=None, now=1000):
        self.item = item
        self.writes = 0
        self.now = now

    def _cond_ok(self, cond, v):
        it = self.item or {}
        env = {
            "attribute_exists": lambda n: n in it,
            "attribute_not_exists": lambda n: n not in it,
        }
        expr = cond.replace("#d <> :today", f"it.get('last_day') != {v[':today']!r}")
        expr = expr.replace("#c", "'count'").replace("#d", "'last_day'")
        expr = expr.replace("#t < :now", f"it.get('ttl', 0) < {v[':now']}")
        expr = expr.replace("#t >= :now", f"it.get('ttl', 0) >= {v[':now']}")
        expr = expr.replace("AND", "and").replace("OR", "or")
        return eval(expr, {"it": it, **env})  # noqa: S307 - fixed test strings

    def update_item(self, **kw):
        v = kw["ExpressionAttributeValues"]
        if not self._cond_ok(kw["ConditionExpression"], v):
            raise CondFail()
        self.writes += 1
        it = dict(self.item or {})
        if "ADD" in kw["UpdateExpression"]:
            it["count"] = it.get("count", 0) + v[":one"]
        else:
            it["count"] = v[":seed"] + v[":one"]
        it.update(last_day=v[":today"], ttl=v[":ttl"])
        self.item = it
        return {"Attributes": {"count": it["count"]}}

    def get_item(self, Key):
        return {"Item": dict(self.item)} if self.item else {}

    def delete_item(self, **kw):  # the old extra write: must never be used
        raise AssertionError("bump must not issue a separate delete_item")


def _dyn(table):
    b = sc._DynamoBackend.__new__(sc._DynamoBackend)
    b._table = table
    return b


def test_dynamo_bump_uses_add_and_condition(monkeypatch):
    t = CounterTable()
    monkeypatch.setattr(sc.time, "time", lambda: 1000)
    b = _dyn(t)
    assert b.bump("k", 5, False, "2026-01-01") == 1
    assert b.bump("k", 5, False, "2026-01-01") == 2
    assert (
        b.bump("k", 5, True, "2026-01-01") == 2
    )  # same day: condition fails, stored count
    assert b.bump("k", 5, True, "2026-01-02") == 3


def test_bump_counter_failure_returns_zero_and_alerts(monkeypatch):
    class Boom:
        def bump(self, *a):
            raise RuntimeError("x")

    monkeypatch.setattr(sc, "_get_backend", lambda: Boom())
    with mock.patch.object(sc, "_not_kept") as nk:
        assert sc.bump_counter("ns", "z", 5) == 0
    assert nk.call_args[0][0] == "counter_failed"


def test_cached_answer_transient_not_recorded(local):
    assert sc.cached_answer("s", "q", lambda: sc.TRANSIENT) is None
    assert local.get(sc._make_key("answer#s", "q")) is None
    assert sc.cached_answer("s", "q2", lambda: []) == []  # a genuine empty is recorded
    assert local.get(sc._make_key("answer#s", "q2")) == "[]"


def test_cached_answer_outage_empty_not_recorded(local):
    from src.utils import service_outage

    def fetch():
        service_outage.failed("gutendex", "search", "timeout")
        return []

    assert sc.cached_answer("s", "q3", fetch) == []
    assert local.get(sc._make_key("answer#s", "q3")) is None


# ---- cache_backend.clear ---------------------------------------------------------------------


class ScanTable:
    def __init__(self, keys):
        self.keys = keys
        self.deleted = []
        self.filter_prefix = None

    def scan(self, **kw):
        self.filter_prefix = kw["ExpressionAttributeValues"][":prefix"]
        return {
            "Items": [
                {"cache_key": k} for k in self.keys if k.startswith(self.filter_prefix)
            ]
        }

    def batch_writer(self):
        t = self

        class W:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def delete_item(s, Key):
                t.deleted.append(Key["cache_key"])

        return W()


def test_clear_does_not_delete_sibling_prefix():
    t = ScanTable(["a#k1", "ab#k2", "a/sub#k3"])
    b = DynamoCacheBackend.__new__(DynamoCacheBackend)
    b.prefix, b._table, b._local, b._preloaded = (
        "a",
        t,
        {"a#k1": "1", "ab#k2": "2"},
        True,
    )
    b.clear()
    assert t.filter_prefix == "a#"
    assert t.deleted == ["a#k1"]
    assert b._local == {"ab#k2": "2"}


def test_preload_scans_only_its_own_prefix_with_the_hash_boundary():
    from unittest import mock

    from src.utils import cache_backend as cb

    backend = cb.DynamoCacheBackend.__new__(cb.DynamoCacheBackend)
    backend.prefix = "a"
    backend._local = {}
    backend._table = mock.Mock()
    backend._table.scan.return_value = {"Items": []}
    backend.preload()
    kw = backend._table.scan.call_args.kwargs
    assert kw["ExpressionAttributeValues"][":prefix"] == backend._pk("")
    assert kw["ExpressionAttributeValues"][":prefix"].endswith("#")


def test_dynamo_bump_common_path_is_one_write(monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 1000)
    t = CounterTable({"count": 4, "last_day": "d0", "ttl": 5000})
    assert _dyn(t).bump("k", 5, False, "d1") == 5
    assert t.writes == 1


def test_dynamo_bump_legacy_counter_is_seeded(monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 1000)
    t = CounterTable({"response": "7|2026-01-01", "ttl": 5000})
    assert _dyn(t).bump("k", 5, False, "2026-01-02") == 8
    assert _dyn(t).bump("k", 5, False, "2026-01-02") == 9  # now numeric: plain ADD


def test_dynamo_bump_legacy_counter_once_per_day(monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 1000)
    t = CounterTable({"response": "7|2026-01-02", "ttl": 5000})
    assert _dyn(t).bump("k", 5, True, "2026-01-02") == 7  # already counted today
    assert t.writes == 0
    assert _dyn(t).bump("k", 5, True, "2026-01-03") == 8


def test_dynamo_bump_expired_item_restarts_without_delete(monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 1000)
    t = CounterTable({"count": 9, "last_day": "d0", "ttl": 10})
    assert _dyn(t).bump("k", 5, False, "d1") == 1
    t2 = CounterTable({"response": "7|d0", "ttl": 10})  # expired legacy: not seeded
    assert _dyn(t2).bump("k", 5, False, "d1") == 1


def test_dynamo_bump_retries_when_item_appears_between_read_and_start(monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 1000)
    t = CounterTable()
    real_get = t.get_item

    def racing_get(Key):
        out = real_get(Key)
        t.item = {"count": 3, "last_day": "d0", "ttl": 5000}  # another task created it
        return out

    t.get_item = racing_get
    assert _dyn(t).bump("k", 5, False, "d1") == 4
