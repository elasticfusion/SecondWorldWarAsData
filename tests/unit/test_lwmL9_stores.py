"""L9: artifact_store, record_lock, record_merge lost-write fixes."""

import math
from unittest.mock import MagicMock

import pytest

from src.utils import artifact_store, record_lock
from src.utils.record_merge import merge_records

PROV = {"url": "https://ex.com/a.jpg"}


def _store(tmp_path, data=b"abc", **kw):
    args = dict(
        source="s", artifact_id="id1", filename="f.jpg", provenance=PROV, root=tmp_path
    )
    args.update(kw)
    return artifact_store.store_master(data, **args)


def test_store_requires_provenance(tmp_path, monkeypatch):
    seen = MagicMock()
    monkeypatch.setattr(artifact_store, "observe_warn_counted", seen)
    assert _store(tmp_path, provenance=None) is None
    assert seen.call_args.args[:2] == ("artifact_store", "no_provenance")
    assert not list(tmp_path.rglob("*.jpg"))


def test_identical_rewrite_is_noop(tmp_path, monkeypatch):
    err = MagicMock()
    monkeypatch.setattr(artifact_store, "observe_error", err)
    first = _store(tmp_path)
    assert _store(tmp_path) == first
    err.assert_not_called()


def test_different_bytes_kept_as_history(tmp_path):
    first = _store(tmp_path)
    second = _store(tmp_path, data=b"other", provenance={"url": "u2"})
    assert (tmp_path / first["local_path"]).read_bytes() == b"abc"
    assert second["local_path"] != first["local_path"]
    assert (tmp_path / second["local_path"]).read_bytes() == b"other"
    assert second["provenance"] == {"url": "u2"}
    assert [h["sha256"] for h in second["history"]] == [first["sha256"]]
    assert second["history"][0]["provenance"] == PROV
    # the first bytes again: becomes current, nothing duplicated or rewritten
    third = _store(tmp_path)
    assert third["local_path"] == first["local_path"]
    assert [h["local_path"] for h in third["history"]] == [second["local_path"]]


def test_different_extension_keeps_both(tmp_path):
    first = _store(tmp_path)
    second = _store(tmp_path, data=b"png", filename="f.png")
    assert (tmp_path / first["local_path"]).read_bytes() == b"abc"
    assert (tmp_path / second["local_path"]).read_bytes() == b"png"
    assert second["history"][0]["local_path"] == first["local_path"]


def test_old_manifest_without_history_still_read(tmp_path):
    first = _store(tmp_path)
    mp = tmp_path / "s" / "id1" / "manifest.json"
    import json

    m = json.loads(mp.read_text())
    del m["history"]
    mp.write_text(json.dumps(m))
    assert _store(tmp_path)["sha256"] == first["sha256"]
    new = _store(tmp_path, data=b"zz")
    assert len(new["history"]) == 1


def test_concurrent_writers_keep_every_original(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    payloads = [f"data-{i}".encode() for i in range(8)]
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda d: _store(tmp_path, data=d), payloads))
    assert all(results)
    import json

    m = json.loads((tmp_path / "s" / "id1" / "manifest.json").read_text())
    shas = {m["sha256"]} | {h["sha256"] for h in m["history"]}
    assert len(shas) == 8
    assert (tmp_path / m["local_path"]).read_bytes() in payloads
    assert len(list((tmp_path / "s" / "id1" / "original").iterdir())) == 8


def test_sanitised_id_collision_refused(tmp_path, monkeypatch):
    err = MagicMock()
    monkeypatch.setattr(artifact_store, "observe_error", err)
    assert _store(tmp_path, artifact_id="a/b") is not None
    assert _store(tmp_path, artifact_id="a_b", data=b"zzz") is None
    assert err.call_args.args[1] == "id_collision"


def test_writes_are_atomic_and_failure_alerts(tmp_path, monkeypatch):
    calls = []
    real = artifact_store.atomic_write_bytes
    monkeypatch.setattr(
        artifact_store,
        "atomic_write_bytes",
        lambda p, b: (calls.append(p.name), real(p, b)),
    )
    _store(tmp_path)
    assert calls == ["f.jpg", "manifest.json"]
    warn = MagicMock()
    monkeypatch.setattr(artifact_store, "observe_warn_counted", warn)
    monkeypatch.setattr(
        artifact_store, "atomic_write_bytes", MagicMock(side_effect=OSError("full"))
    )
    assert _store(tmp_path, artifact_id="new") is None
    assert warn.call_args.args[1] == "store_failed"


class _CondFail(Exception):
    pass


_CondFail.__name__ = "ConditionalCheckFailedException"


def test_bad_wait_env_falls_back(monkeypatch):
    warn = MagicMock()
    monkeypatch.setattr(record_lock, "observe_warn", warn)
    for bad in ("nan", "inf", "-5", "x"):
        monkeypatch.setenv(record_lock.WAIT_ENV, bad)
        assert record_lock._wait_seconds() == record_lock.WAIT_SECONDS
    assert warn.call_count == 4
    monkeypatch.setenv(record_lock.WAIT_ENV, "3")
    assert record_lock._wait_seconds() == 3.0


def test_nan_wait_arg_rejected():
    with pytest.raises(ValueError):
        with record_lock.record_lock(MagicMock(), "k", wait_s=math.nan):
            pass


def test_lock_lost_alert_and_lease(monkeypatch):
    warn = MagicMock()
    monkeypatch.setattr(record_lock, "observe_warn", warn)
    table = MagicMock()
    table.delete_item.side_effect = _CondFail()
    with record_lock.record_lock(table, "k", wait_s=1, lease_s=300):
        pass
    item = table.put_item.call_args.kwargs["Item"]
    assert (
        item["expires_at"] - item["ttl"] < 0
        and item["ttl"] - item["expires_at"] == 2700
    )
    assert warn.call_args.args[1] == "lock_lost"
    assert "another task may have taken it" in warn.call_args.kwargs["note"]


def test_release_failed_is_warn(monkeypatch):
    warn = MagicMock()
    monkeypatch.setattr(record_lock, "observe_warn", warn)
    table = MagicMock()
    table.delete_item.side_effect = RuntimeError("net")
    with record_lock.record_lock(table, "k", wait_s=1):
        pass
    assert warn.call_args.args[1] == "release_failed"


def test_schema_version_takes_greater_numerically():
    base = {"_schema_version": "2.1", "a": 1}
    stored = {"_schema_version": "2.10", "a": 1}
    ours = {"_schema_version": "2.9", "a": 2}
    merged, _ = merge_records(base, stored, ours)
    assert merged["_schema_version"] == "2.10"
    merged, _ = merge_records(
        base, {"_schema_version": "2.2", "a": 1}, {"_schema_version": "2.9"}
    )
    assert merged["_schema_version"] == "2.9"


def test_identical_items_without_identity_not_collapsed():
    item = {"x": 1}
    base = {"l": []}
    stored = {"l": [{"y": 2}]}
    ours = {"l": [item, dict(item)]}
    merged, _ = merge_records(base, stored, ours)
    assert merged["l"].count(item) == 2 and {"y": 2} in merged["l"]


def test_duplicate_ids_fall_back_to_content_when_unique():
    base = {"l": []}
    stored = {"l": [{"PersonID": "1", "n": "a"}, {"PersonID": "1", "n": "b"}]}
    ours = {"l": [{"PersonID": "1", "n": "a"}, {"PersonID": "1", "n": "c"}]}
    merged, _ = merge_records(base, stored, ours)
    assert len(merged["l"]) == 3


def test_forged_row_ceiling_is_independent_of_the_callers_lease():
    for lease in (60, 300):
        table = MagicMock()
        with record_lock.record_lock(table, "k", wait_s=1, lease_s=lease):
            pass
        vals = table.put_item.call_args.kwargs["ExpressionAttributeValues"]
        item = table.put_item.call_args.kwargs["Item"]
        assert (
            vals[":far"] - (item["expires_at"] - lease) == 2 * record_lock.LEASE_MAX_S
        )


def test_short_lease_caller_does_not_take_a_legit_long_lock(monkeypatch):
    """A 300 s lock (expires now+300) is below the ceiling for a 60 s caller: not taken."""
    now = 1000
    row = {"expires_at": now + 300}
    attempts = []

    def put(**kw):
        v = kw["ExpressionAttributeValues"]
        attempts.append(v)
        free = row["expires_at"] < v[":now"] or row["expires_at"] > v[":far"]
        if not free:
            raise _CondFail()

    table = MagicMock()
    table.put_item.side_effect = put
    monkeypatch.setattr(record_lock, "observe_error", MagicMock())
    with pytest.raises(record_lock.RecordLockTimeout):
        with record_lock.record_lock(
            table, "k", wait_s=0, lease_s=60, clock=lambda: now, sleep=lambda s: None
        ):
            pass
    assert attempts and attempts[0][":far"] > row["expires_at"]


def test_lease_above_the_maximum_is_rejected():
    with pytest.raises(ValueError):
        with record_lock.record_lock(
            MagicMock(), "k", lease_s=record_lock.LEASE_MAX_S + 1
        ):
            pass


def test_schema_version_is_never_downgraded_when_only_ours_changed():
    base = {"_schema_version": "2.7", "a": 1}
    stored = {"_schema_version": "2.7", "a": 1}
    ours = {"_schema_version": "2.6", "a": 1}
    merged, conflicts = merge_records(base, stored, ours)
    assert merged["_schema_version"] == "2.7" and not conflicts
    merged, _ = merge_records(
        base, {"_schema_version": "2.6", "a": 1}, {"_schema_version": "2.7", "a": 1}
    )
    assert merged["_schema_version"] == "2.7"
