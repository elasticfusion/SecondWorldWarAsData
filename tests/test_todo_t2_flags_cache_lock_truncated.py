"""TODO 2474 (``truncated`` flag of the quarantine record), 2408 (a failing ``flags_for`` check keeps
owned flags), 2450 (``_identity_reasked`` / json counters mutated under their lock)."""

import os
import threading
from types import SimpleNamespace

os.environ.setdefault("S3_BUCKET", "test-bucket")

import pytest  # noqa: E402

import ecs_entrypoint as ecs  # noqa: E402
import src.grok_client as gc  # noqa: E402
from src.utils import semantic_flags as sf  # noqa: E402


# --- 2474: ecs_entrypoint._write_quarantine_record --------------------------------------------
@pytest.fixture
def written(monkeypatch):
    out = {}
    monkeypatch.setattr(ecs, "_s3_client", lambda: object())
    monkeypatch.setattr(
        "src.ingestion.review_reject.reject_to_review",
        lambda *a, **kw: out.update(kw),
    )
    return out


@pytest.mark.parametrize(
    "n, truncated",
    [
        (0, False),
        (ecs.QUARANTINE_MAX_FAILURES, False),
        (ecs.QUARANTINE_MAX_FAILURES + 1, True),
        (ecs.QUARANTINE_MAX_FAILURES + 50, True),
    ],
)
def test_quarantine_record_marks_when_the_failure_list_was_cut(written, n, truncated):
    fails = tuple(f"FAIL {i}" for i in range(n))
    check = ecs._PostSyncCheck(refreshed=True, problem="p", failures=fails)
    ecs._write_quarantine_record(check, "book", "msg", "rel")
    extra = written["extra"]
    assert extra["truncated"] is truncated
    assert extra["failure_count"] == n  # the true count is always kept
    assert len(extra["failures"]) == min(n, ecs.QUARANTINE_MAX_FAILURES)
    assert extra["failures"] == list(fails[: ecs.QUARANTINE_MAX_FAILURES])


# --- 2408: a failing flags check does not drop owned flags ------------------------------------
def test_failing_check_keeps_flags_already_owned(monkeypatch):
    failures = []
    monkeypatch.setattr(sf, "_flag_failed", lambda *a: failures.append(a))

    def boom(record):
        raise RuntimeError("validator broke")

    monkeypatch.setitem(sf._VALIDATORS, "places", boom)
    rec = {
        "latitude": 49.0,
        "longitude": 2.0,
        "quality_flags": ["geo_missing_coords", "foreign_flag"],
    }
    assert sf.flags_for("places", rec) == []  # fail-safe: no flags, no raise
    assert sf.annotate("places", rec) is rec
    assert rec["quality_flags"] == ["geo_missing_coords", "foreign_flag"]
    assert len(failures) == 2 and failures[0][:2] == ("check", "places")


def test_a_passing_check_still_clears_an_owned_flag():
    rec = {"latitude": 49.0, "longitude": 2.0, "quality_flags": ["geo_missing_coords"]}
    sf.annotate("places", rec)
    assert "quality_flags" not in rec


# --- 2450: GrokClient state mutated under the lock --------------------------------------------
class _SpyLock:
    def __init__(self):
        self._lock = threading.Lock()
        self.held = False

    def __enter__(self):
        self._lock.acquire()
        self.held = True
        return self

    def __exit__(self, *exc):
        self.held = False
        self._lock.release()


class _GuardedSet(set):
    """A set that records whether the lock was held at each mutation."""

    def __init__(self, lock):
        super().__init__()
        self.lock, self.unguarded = lock, []

    def add(self, item):
        if not self.lock.held:
            self.unguarded.append(("add", item))
        super().add(item)

    def discard(self, item):
        if not self.lock.held:
            self.unguarded.append(("discard", item))
        super().discard(item)


def _client():
    c = gc.GrokClient.__new__(gc.GrokClient)
    c._cache_lock = _SpyLock()
    c._identity_reasked = _GuardedSet(c._cache_lock)
    c.batch_mode = True
    c._observe_identity = lambda *a, **k: None
    c._get_cache = lambda t: {}
    return c


ASK = SimpleNamespace(cache_key="K", cache_type="events")


def test_identity_reask_set_is_mutated_under_the_cache_lock():
    c = _client()
    assert c._reask_on("mismatch", ASK, "rid") is True  # first mismatch: re-asked
    assert "K" in c._identity_reasked
    assert c._reask_on("mismatch", ASK, "rid") is False  # a second one is not
    c._settle_identity({"ok": 1}, "ok", ASK, ("b", "rid"))
    assert "K" not in c._identity_reasked
    assert c._identity_reasked.unguarded == []


def test_concurrent_reasks_of_one_key_allow_exactly_one():
    c = _client()
    results, barrier = [], threading.Barrier(12)

    def worker():
        barrier.wait()
        results.append(c._reask_on("mismatch", ASK, "rid"))

    ts = [threading.Thread(target=worker) for _ in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert results.count(True) == 1
    assert c._identity_reasked.unguarded == []


def test_json_counters_do_not_lose_increments_under_concurrency():
    c = gc.GrokClient.__new__(gc.GrokClient)
    c._json_repaired = 0

    def work():
        for _ in range(2000):
            c._bump("_json_repaired")

    ts = [threading.Thread(target=work) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert c._json_repaired == 16000
