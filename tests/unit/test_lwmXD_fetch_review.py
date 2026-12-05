"""XD: local append vs. rewrite lock, batch submit vs. a concurrent reject, atomic write mode."""

import json
import os
import threading
from unittest import mock

import pytest

from src.enrichment import fetch_review as FR
from src.utils import fetch_provenance as fp


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(fp, "_LOCAL_DIR", tmp_path)
    monkeypatch.setattr(fp, "_table", lambda: None)
    monkeypatch.setattr(FR, "_resolve_table", lambda _fp: None)
    fp._LOCAL_SEEN.clear()
    return tmp_path


def _rec(i, status="affirmed"):
    return {
        "fetch_event_id": i,
        "provider": "p",
        "kind": fp.TEXTUAL,
        "review_status": status,
    }


def test_persist_append_waits_for_the_rewrite_lock(local):
    from src.utils.file_lock import _exclusive

    path = local / "p.jsonl"
    path.write_text(json.dumps(_rec("A")) + "\n")
    started, done = threading.Event(), threading.Event()

    def writer():
        started.set()
        fp._persist(_rec("B"))
        done.set()

    with _exclusive(path):
        t = threading.Thread(target=writer)
        t.start()
        started.wait(2)
        assert not done.wait(0.3)  # blocked while a rewrite holds the lock
    t.join(5)
    assert done.is_set()
    ids = [json.loads(x)["fetch_event_id"] for x in path.read_text().splitlines()]
    assert ids == ["A", "B"]


def test_write_lines_atomic_keeps_mode(local):
    p = local / "x.jsonl"
    p.write_text("old\n")
    os.chmod(p, 0o644)
    FR._write_lines_atomic(p, ["a", "b"])
    assert p.read_text() == "a\nb\n"
    assert (p.stat().st_mode & 0o777) == 0o644


def _result():
    return {"submitted": 0, "source_ids": [], "skipped": 0, "deduped": 0}


def test_find_rejected_before_upload_is_skipped_and_counted(local):
    (local / "p.jsonl").write_text(json.dumps(_rec("R", "rejected")) + "\n")
    client, res = mock.Mock(), _result()
    with mock.patch.object(FR, "observe_error") as err:
        FR._submit_one_find(_rec("R"), client, "b", res)
    client.put_object.assert_not_called()
    assert res["withdrawn"] == 1 and res["submitted"] == 0 and res["skipped"] == 0
    err.assert_not_called()


def test_find_rejected_after_upload_alerts_once_with_key(local):
    path = local / "p.jsonl"
    path.write_text(json.dumps(_rec("R")) + "\n")
    client, res = mock.Mock(), _result()

    def reject(**_):  # the reviewer rejects while the page is uploading
        path.write_text(json.dumps(_rec("R", "rejected")) + "\n")

    client.put_object.side_effect = reject
    with (
        mock.patch.object(FR, "_find_content_bytes", return_value=b"x"),
        mock.patch.object(FR, "claimed_content") as cc,
        mock.patch.object(FR, "observe_error") as err,
    ):
        cc.return_value.__enter__.return_value = True
        FR._submit_one_find(_rec("R"), client, "b", res)
    keys = [
        c.kwargs.get("key")
        for c in err.call_args_list
        if c.args[1] == "rejected_after_upload"
    ]
    assert len(keys) == 1 and keys[0].startswith("contentrepository/_system/")
    assert res["withdrawn"] == 1 and res["submitted"] == 0
    # already REJECTED, so no later batch lists it again
    assert FR.list_affirmed() == []


def test_unreadable_status_defers_the_find(local):
    client, res = mock.Mock(), _result()
    with mock.patch.object(FR, "_read_status", return_value=None):
        FR._submit_one_find(_rec("Z"), client, "b", res)
    client.put_object.assert_not_called()
    assert res["skipped"] == 1
