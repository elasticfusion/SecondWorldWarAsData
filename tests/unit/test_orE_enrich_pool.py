"""_enrich_each: dedicated bounded pool, concurrency cap, Grok-using enrichments run one at a time."""

import asyncio
import threading
from pathlib import Path

import src.extraction.batch_parallel as bp


def _gauge():
    state = {"now": 0, "peak": 0, "threads": set()}
    lock = threading.Lock()

    def rec(_f):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            state["threads"].add(threading.current_thread().name)
        # no sleep: yield the GIL so overlapping callers (if any) are observed
        threading.Event().wait(0.01)
        with lock:
            state["now"] -= 1

    return rec, state


def _fresh(monkeypatch, n):
    monkeypatch.setattr(bp, "_SUB_EVENT_CONCURRENCY", n)
    monkeypatch.setattr(bp, "_enrich_pool", None)


async def _run(rec, callers=6):
    await asyncio.gather(
        *(bp._enrich_each([Path(f"f{i}")], rec) for i in range(callers))
    )


def test_cap_honoured_and_dedicated_pool(monkeypatch):
    _fresh(monkeypatch, 2)
    rec, st = _gauge()
    asyncio.run(_run(rec))
    pool = bp._enrich_pool
    try:
        assert pool is not None and pool._max_workers == 2
        assert 1 <= st["peak"] <= 2
        assert st["threads"] and all(t.startswith("enrich") for t in st["threads"])
    finally:
        pool.shutdown(wait=True)


def test_grok_enrichment_runs_one_at_a_time(monkeypatch):
    _fresh(monkeypatch, 4)
    rec, st = _gauge()
    rec.uses_grok_client = True
    asyncio.run(_run(rec))
    try:
        assert st["peak"] == 1
    finally:
        bp._enrich_pool.shutdown(wait=True)


def test_person_enricher_is_marked_and_delegates(monkeypatch):
    import src.extraction.people as people

    calls = []
    monkeypatch.setattr(
        people, "_enrich_person_batch_apply", lambda f, c: calls.append((f, c))
    )
    client = object()
    enrich = bp._person_enricher(client)
    assert bp._uses_grok_client(enrich)
    enrich(Path("p"))
    assert calls == [(Path("p"), client)]
    assert not bp._uses_grok_client(lambda f: None)


def test_batch_collect_propagates_from_serial_path(monkeypatch):
    from src.grok_client import BatchModeCollecting

    _fresh(monkeypatch, 3)

    def collecting(_f):
        raise BatchModeCollecting("k")

    collecting.uses_grok_client = True
    try:
        try:
            asyncio.run(bp._enrich_each([Path("a")], collecting))
            raise AssertionError("expected BatchModeCollecting")
        except BatchModeCollecting:
            pass
        # the serial slot was released: a following call is not blocked
        rec, st = _gauge()
        rec.uses_grok_client = True
        asyncio.run(bp._enrich_each([Path("b")], rec))
        assert st["peak"] == 1
    finally:
        bp._enrich_pool.shutdown(wait=True)
