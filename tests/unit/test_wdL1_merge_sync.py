"""Group L1: merged-away S3 deletes wait for failed uploads; merge undo backups reach S3."""

import json
import os
from unittest import mock

import pytest

pytestmark = pytest.mark.usefixtures("no_cache_table")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402
from src.dedup import merge as M  # noqa: E402


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    monkeypatch.setattr(ee, "_downloaded_keys", {})
    monkeypatch.setattr(ee, "_synced_at", {})
    monkeypatch.setattr(ee, "_synced_etag", {})
    monkeypatch.setattr(ee, "_deleted_keys", set())
    s3 = mock.Mock()
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    sent = []
    monkeypatch.setattr(ee, "observe_error", lambda s, e, **k: sent.append((e, k)))
    monkeypatch.setattr(ee, "_sync_diagnostics_cache", lambda: None)
    monkeypatch.setattr(ee, "_unchanged_downloads", lambda: set())
    monkeypatch.setattr(ee, "_changed_in_s3_since_download", lambda s3, k: False)
    return tmp_path, s3, sent


def _merged_loser(root):
    key = "output/people/loser.json"
    ee._deleted_keys.add(key)
    return key


def test_deletes_run_when_nothing_failed(work):
    root, s3, sent = work
    key = _merged_loser(root)
    ee._final_sync_phase23("phase3")
    s3.delete_object.assert_called_once_with(Bucket=ee.BUCKET, Key=key)
    assert sent == []


def test_lock_timeout_defers_deletes_alerts_and_still_raises(work, monkeypatch):
    root, s3, sent = work
    key = _merged_loser(root)
    (root / "output" / "people").mkdir(parents=True)

    def up(d, prefix, **kw):
        if prefix == "output/people":
            raise ee.RecordLockTimeout("1 shared record(s) not uploaded: x")
        return 0, []

    monkeypatch.setattr(ee, "s3_sync_up", up)
    with pytest.raises(ee.RecordLockTimeout):
        ee._final_sync_phase23("phase3")
    s3.delete_object.assert_not_called()
    assert key in ee._deleted_keys  # still tracked: a later sync re-attempts
    # the record lock alerts (record_lock.timeout) and the task fails: no second SNS alert
    assert [e for e, _ in sent] == []
    # a later sync with no failure deletes it
    monkeypatch.setattr(ee, "s3_sync_up", lambda d, p, **kw: (0, []))
    ee._final_sync_phase23("phase3")
    s3.delete_object.assert_called_once()


def test_backups_upload_to_s3_before_deletes(work, monkeypatch):
    root, s3, sent = work
    _merged_loser(root)
    b = root / "dedup" / "backups" / "people"
    b.mkdir(parents=True)
    (b / "loser.json").write_text("{}")
    order = []
    monkeypatch.setattr(
        ee, "s3_sync_up", lambda d, p, **kw: (order.append(p), (1, []))[1]
    )
    s3.delete_object.side_effect = lambda **k: order.append("delete")
    ee._final_sync_phase23("phase3")
    assert order.index("dedup/backups") < order.index("delete")


def test_backup_upload_failure_defers_deletes(work, monkeypatch):
    root, s3, sent = work
    _merged_loser(root)
    (root / "dedup" / "backups").mkdir(parents=True)

    def up(d, prefix, **kw):
        if prefix == "dedup/backups":
            raise RuntimeError("denied")
        return 0, []

    monkeypatch.setattr(ee, "s3_sync_up", up)
    ee._final_sync_phase23("phase3")  # no lock failure: no raise
    s3.delete_object.assert_not_called()
    # one alert, with the action (no retry happens: nothing raised)
    assert [e for e, _ in sent] == ["merge_backup_upload_failed"]
    note = [k for e, k in sent][0]["note"]
    assert "s3:PutObject on dedup/backups/" in note and "re-run the phase" in note
    assert "Nothing to do" not in note


def test_nothing_pending_means_no_deferred_alert(work, monkeypatch):
    root, s3, sent = work
    ee._alert_merged_delete_deferred(set(), True, True)
    assert sent == []


# --- merge.py -----------------------------------------------------------------------------


def _place(root, fname, **extra):
    d = root / "output" / "places"
    d.mkdir(parents=True, exist_ok=True)
    (d / fname).write_text(json.dumps({"PlaceID": fname, **extra}))
    return d / fname


def test_record_merge_writes_scheme_and_record(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "bk")
    loser = _place(tmp_path, "loser.json")
    winner = _place(tmp_path, "winner.json")
    assert M._record_merge(loser, winner, b'{"old":1}', "L", "W")
    b = tmp_path / "dedup" / "backups" / "places"
    assert (b / "winner.json.pre-merge.loser.json").read_bytes() == b'{"old":1}'
    rec = json.loads((b / "loser.json.merge.json").read_text())
    assert (
        rec["entity"] == "places" and rec["loser_id"] == "L" and rec["winner_id"] == "W"
    )
    assert rec["loser_file"] == "loser.json" and rec["winner_file"] == "winner.json"
    assert rec["source"] == "pipeline-dedup" and rec["book"] == "bk"
    assert rec["winner_pre_merge_file"] == "winner.json.pre-merge.loser.json"
    assert rec["merged_at"].endswith("+00:00")


def test_record_merge_failure_alerts_and_blocks(tmp_path):
    loser = _place(tmp_path, "loser.json")
    with (
        mock.patch.object(M, "observe_error") as oe,
        mock.patch.object(M.Path, "mkdir", side_effect=OSError("full")),
    ):
        assert not M._record_merge(loser, loser, None, "L", "W")
    assert oe.call_args.args[:2] == ("dedup", "merge_record_failed")


def test_guarded_write_uses_the_return_value(tmp_path):
    f = _place(tmp_path, "w.json")
    with mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False):
        assert M._write_entity_guarded(f, {}) is False
    with mock.patch("src.utils.file_lock.write_json_with_lock", return_value=True):
        assert M._write_entity_guarded(f, {}) is True


def test_failed_merge_record_keeps_the_loser(tmp_path):
    loser = _place(tmp_path, "loser.json", name="a")
    _place(tmp_path, "winner.json", name="b")
    d = loser.parent
    people = [{"filename": "winner.json", "name": "b"}, {"filename": "loser.json"}]
    with (
        mock.patch.object(M, "_write_entity_guarded", return_value=True),
        mock.patch.object(M, "_backup_before_delete", return_value=True),
        mock.patch.object(M, "_record_merge", return_value=False),
        mock.patch.object(M, "_rebase_refs_for_merge"),
    ):
        M.merge_generic(d, people, 0, id_field="PlaceID")
    assert loser.exists()
