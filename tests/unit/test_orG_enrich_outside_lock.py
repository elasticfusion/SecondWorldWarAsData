"""Orchestration G: equipment create/stub paths enrich with NO lock held; race re-check keeps one record."""

import json
import threading

import src.extraction.equipment as eq


def _lock_is_free() -> bool:
    """True when another thread can take the process-wide find-or-create lock."""
    got = []

    def probe():
        ok = eq._FIND_OR_CREATE_LOCK.acquire(timeout=2)
        got.append(ok)
        if ok:
            eq._FIND_OR_CREATE_LOCK.release()

    t = threading.Thread(target=probe)
    t.start()
    t.join(5)
    return bool(got and got[0])


def _reset(monkeypatch):
    monkeypatch.setattr(eq, "_CREATED_THIS_RUN", {})
    monkeypatch.setattr(eq, "_resolve_named_vessel", lambda *a, **k: False)


def test_create_enriches_outside_find_or_create_lock(tmp_path, monkeypatch):
    _reset(monkeypatch)
    seen = []

    def fake_enrich(rec, grok):
        seen.append(_lock_is_free())
        rec["enrichment_status"] = "enriched"

    monkeypatch.setattr(eq, "_enrich_on_identity", fake_enrich)
    index = {}
    out = eq.merge_or_create_equipment(
        {"common_name": "M4 Sherman"}, {"MentionID": "m1"}, tmp_path, index, object()
    )
    assert seen == [True]  # enriched once, lock free
    assert json.loads(out.read_text())["enrichment_status"] == "enriched"


def test_create_race_merges_into_winner_without_duplicate(tmp_path, monkeypatch):
    _reset(monkeypatch)
    calls = []

    def fake_enrich(rec, grok):
        calls.append(rec.get("common_name"))
        if len(calls) == 1:
            # another chapter creates the same type while this one is on the network
            eq.merge_or_create_equipment(
                {"common_name": "M4 Sherman"},
                {"MentionID": "other", "EventID": "e0", "Sub_eventID": "s0"},
                tmp_path,
                {},
                None,
            )
        rec["enrichment_status"] = "enriched"

    monkeypatch.setattr(eq, "_enrich_on_identity", fake_enrich)
    index = {}
    out = eq.merge_or_create_equipment(
        {"common_name": "M4 Sherman"},
        {"MentionID": "m1", "EventID": "e1", "Sub_eventID": "s1"},
        tmp_path,
        index,
        object(),
    )
    files = [p for p in tmp_path.glob("*.json")]
    assert files == [out]  # one record, no duplicate stub
    assert len(json.loads(out.read_text())["event_mentions"]) == 2


def test_autocreate_stub_enriches_outside_lock(tmp_path, monkeypatch):
    _reset(monkeypatch)
    seen = []

    def fake_enrich(rec, grok):
        seen.append(_lock_is_free())

    monkeypatch.setattr(eq, "_enrich_on_identity", fake_enrich)
    eid = eq._autocreate_minimal_equipment("M26 Pershing", {}, tmp_path, object())
    assert eid and seen == [True]
