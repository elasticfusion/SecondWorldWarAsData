"""L10: a refused merge keeps the stored record; field conflicts are alerted (counted)."""

# ruff: noqa: F811

import json

from tests.test_shared_record_upload import (  # noqa: F401 - fixture + helpers
    BUCKET,
    KEY,
    Task,
    _held,
    _mention,
    _person,
    _put,
    _stored,
    aws,
)
from src.utils import shared_record_upload as sru


def test_a_merge_refusal_keeps_the_stored_record_and_holds_the_local_copy(
    aws, tmp_path, monkeypatch, caplog
):
    s3, table = aws
    _put(s3, _person(_mention("A", "one")))

    def refuse(*_a):
        raise ValueError("_schema_version differs")

    monkeypatch.setattr(sru, "merge_records", refuse)
    b = Task(tmp_path, "b", s3).new(_person(_mention("B", "two")))
    assert b.upload(table) == "quarantined"
    assert "record_lock.merge_refused status=error" in caplog.text
    assert [m["book"] for m in _stored(s3)["event_mentions"]] == ["A"]
    assert len(_held(s3)) == 1


def test_a_field_conflict_is_alerted_with_an_action_and_ours_is_kept(
    aws, tmp_path, monkeypatch
):
    s3, table = aws
    _put(s3, _person(name="Smith"))
    a = Task(tmp_path, "a", s3).download().edit(lambda r: r.update(name="Smyth"))
    s3.put_object(
        Bucket=BUCKET, Key=KEY, Body=json.dumps(_person(name="Smithe")).encode()
    )
    calls = []
    monkeypatch.setattr(
        sru, "observe_warn_counted", lambda *a, **k: calls.append((a, k))
    )
    assert a.upload(table) == "merged"
    ((args, kw),) = calls
    assert args == ("record_lock", "conflict") and kw["note"] and kw["record"] == KEY
    assert _stored(s3)["name"] == "Smyth"


def test_lease_scales_with_record_size(tmp_path):
    from src.utils import shared_record_upload as sru

    small = tmp_path / "s.json"
    small.write_bytes(b"{}")
    big = tmp_path / "b.json"
    big.write_bytes(b" " * 50_000_000)
    assert sru.lease_for(small) == 60
    assert sru.lease_for(big) == 360
    assert sru.lease_for(tmp_path / "missing.json") == 60


def test_repeated_quarantine_alerts_once_then_counts(aws, tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    s3, table = aws
    sru._ALERTED.clear()
    _put(s3, _person(_mention("A", "one")))

    def refuse(*_a):
        raise ValueError("_schema_version differs")

    monkeypatch.setattr(sru, "merge_records", refuse)
    err, warn = MagicMock(), MagicMock()
    monkeypatch.setattr(sru, "observe_error", err)
    monkeypatch.setattr(sru, "observe_warn_counted", warn)
    b = Task(tmp_path, "b", s3).new(_person(_mention("B", "two")))
    assert [b.upload(table) for _ in range(3)] == ["quarantined"] * 3
    assert err.call_count == 1
    assert warn.call_count == 2 and warn.call_args.args[1] == "quarantine_repeat"
    sru._ALERTED.clear()
