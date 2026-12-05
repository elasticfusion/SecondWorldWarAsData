"""review_queue.json is shared: the resolver's write must not wipe supplemental's entries."""

import json
import threading

from src.enrichment.bibliography_resolver import (
    REVIEW_QUEUE_ORIGIN,
    _queue_entry,
    _write_review_queue,
)
from src.extraction.supplemental import _append_to_review_queue


def _read(d):
    return json.loads((d / "review_queue.json").read_text())


def _supp(n):
    return {"text": f"ambiguous {n}", "classification": "ambiguous"}


def test_supplemental_survives_empty_resolver_write(tmp_path):
    _append_to_review_queue(tmp_path, [_supp(1)])
    _write_review_queue(tmp_path, [])
    assert _read(tmp_path) == [_supp(1)]


def test_supplemental_survives_nonempty_and_stale_dropped(tmp_path):
    _append_to_review_queue(tmp_path, [_supp(1)])
    old = _queue_entry("a.json", {"citation": {}})
    _write_review_queue(tmp_path, [old])
    new = _queue_entry("b.json", {"citation": {}})
    _write_review_queue(tmp_path, [new])
    q = _read(tmp_path)
    assert _supp(1) in q
    assert [e["file"] for e in q if e.get("origin") == REVIEW_QUEUE_ORIGIN] == [
        "b.json"
    ]
    _write_review_queue(tmp_path, [])
    assert _read(tmp_path) == [_supp(1)]


def test_untagged_legacy_kept_unless_requeued(tmp_path):
    (tmp_path / "review_queue.json").write_text(
        json.dumps(
            [{"file": "a.json", "reason": "x"}, {"file": "z.json", "reason": "y"}]
        )
    )
    _write_review_queue(tmp_path, [_queue_entry("a.json", {})])
    files = [(e["file"], e.get("origin")) for e in _read(tmp_path)]
    assert files == [("z.json", None), ("a.json", REVIEW_QUEUE_ORIGIN)]


def test_concurrent_append_and_resolver_write_lose_nothing(tmp_path):
    n = 20
    ts = [
        threading.Thread(target=_append_to_review_queue, args=(tmp_path, [_supp(i)]))
        for i in range(n)
    ]
    ts += [
        threading.Thread(
            target=_write_review_queue, args=(tmp_path, [_queue_entry("r.json", {})])
        )
        for _ in range(5)
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    q = _read(tmp_path)
    assert sorted(e["text"] for e in q if "text" in e) == sorted(
        _supp(i)["text"] for i in range(n)
    )
    assert sum(e.get("origin") == REVIEW_QUEUE_ORIGIN for e in q) == 1


def test_corrupt_file_is_set_aside_not_silently_lost(tmp_path):
    (tmp_path / "review_queue.json").write_text("{not json")
    _write_review_queue(tmp_path, [_queue_entry("a.json", {})])
    assert list(
        tmp_path.glob(".review_queue.json.corrupt-*")
    )  # locked_json alerts centrally
    assert len(_read(tmp_path)) == 1
