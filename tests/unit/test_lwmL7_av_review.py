"""L7: infected-move failure alert says infected + still in unscanned/; review markers do not collide."""

import json
from unittest.mock import MagicMock

from src.ingestion import av_scan, review_reject
from src.ingestion.av_scan import AvOutcome, ScanResult, Verdict


class S3:
    def __init__(self, copy_fail=False, bucket_ok=True):
        self.puts = {}
        self.copy_fail, self.bucket_ok = copy_fail, bucket_ok

    def head_bucket(self, **kw):
        if not self.bucket_ok:
            raise RuntimeError("no bucket")

    def put_object(self, Bucket, Key, Body=b""):
        self.puts[Key] = Body

    def head_object(self, Bucket, Key, **kw):
        return {"ContentLength": 1, "ETag": '"e"', "Metadata": {}}

    def copy_object(self, **kw):
        if self.copy_fail:
            raise RuntimeError("denied")

    def delete_object(self, **kw):
        pass


def _run(monkeypatch, s3):
    err = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_error", err)
    rej, frz = MagicMock(), MagicMock()
    monkeypatch.setattr(av_scan, "reject_to_review", rej)
    monkeypatch.setattr(av_scan, "freeze_submitter", frz)
    monkeypatch.setattr(av_scan, "_submitter_identity", lambda *a: "who")
    monkeypatch.setattr(av_scan._time, "sleep", lambda s: None)
    r = ScanResult(
        key="unscanned/up/b.pdf", verdict=Verdict.INFECTED, signature="Eicar"
    )
    out = AvOutcome()
    av_scan._infected(r, out, s3, "b", "r", "up/b.pdf")
    return err, rej, out


def test_failed_move_alert_says_infected_and_unscanned(monkeypatch):
    err, rej, out = _run(monkeypatch, S3(copy_fail=True))
    rej.assert_not_called()
    notes = [c.kwargs.get("note", "") for c in err.call_args_list]
    assert any("INFECTED" in n and "unscanned/" in n for n in notes)
    assert out.quarantined_keys == ["unscanned/up/b.pdf"]


def test_unwritable_quarantine_prefix_alerts_infected(monkeypatch):
    err, rej, out = _run(monkeypatch, S3(bucket_ok=False))
    rej.assert_not_called()
    assert any("INFECTED" in c.kwargs.get("note", "") for c in err.call_args_list)


def _reject(book, key, category="intake"):
    s3 = MagicMock()
    mk = review_reject.reject_to_review(s3, "b", key, book, "why", category=category)
    return mk, json.loads(s3.put_object.call_args.kwargs["Body"])


def test_two_rejects_of_one_book_get_distinct_markers():
    a, _ = _reject("Book", "uploads/a.pdf")
    b, _ = _reject("Book", "uploads/b.pdf")
    assert a != b and a.startswith("needs-review/intake/Book-")


def test_same_key_is_idempotent_and_unnamed_books_differ():
    assert _reject("Book", "k")[0] == _reject("Book", "k")[0]
    assert _reject("", "x1")[0] != _reject("", "x2")[0]


def test_state_categories_keep_book_name_so_readers_work():
    assert _reject("Book", "k", "metadata")[0] == "needs-review/metadata/Book.json"
    assert (
        _reject("Book", "k", "phase3-validation")[0]
        == "needs-review/phase3-validation/Book.json"
    )
    s3 = MagicMock()
    review_reject.clear_metadata_gap(s3, "b", "Book")
    assert s3.delete_object.call_args.kwargs["Key"] == "needs-review/metadata/Book.json"


def test_unnamed_state_marker_gets_hash():
    assert _reject("", "k1", "metadata")[0] != _reject("", "k2", "metadata")[0]
