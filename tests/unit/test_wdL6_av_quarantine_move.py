"""av_scan move helper: retry, verify-before-delete, >5 GB managed copy, failure alert (group L6)."""

from unittest.mock import MagicMock

import pytest

from src.ingestion import av_scan
from src.ingestion.av_scan import AvOutcome, ScanResult, Verdict


class FakeS3:
    def __init__(self, size=10, copy_fail=0, delete_fail=0, dest_size=None):
        self.objs = {"up/book.pdf": size}
        self.copy_fail, self.delete_fail, self.dest_size = (
            copy_fail,
            delete_fail,
            dest_size,
        )
        self.calls = []
        self.etags = {}
        self.extra = []
        self.markers = {}

    def head_object(self, Bucket, Key):
        if Key not in self.objs:
            raise KeyError(Key)
        return {"ContentLength": self.objs[Key], "ETag": self.etags.get(Key, '"e1"')}

    def _do_copy(self, src, dest, extra=None):
        self.extra.append(extra)
        if extra and extra.get("CopySourceIfMatch") != self.etags.get(src, '"e1"'):
            raise RuntimeError("PreconditionFailed")
        if self.copy_fail:
            self.copy_fail -= 1
            raise RuntimeError("boom")
        size = self.objs[src]
        self.objs[dest] = size if self.dest_size is None else self.dest_size

    def copy_object(self, Bucket, CopySource, Key, **extra):
        self.calls.append("copy_object")
        self._do_copy(CopySource["Key"], Key, extra)

    def copy(self, CopySource, Bucket, Key, ExtraArgs=None):
        self.calls.append("copy")
        self._do_copy(CopySource["Key"], Key, ExtraArgs)

    def delete_object(self, Bucket, Key):
        self.calls.append("delete")
        if self.delete_fail:
            self.delete_fail -= 1
            raise RuntimeError("denied")
        del self.objs[Key]

    def put_object(self, **kw):
        pass

    def head_bucket(self, **kw):
        pass


@pytest.fixture
def alerts(monkeypatch):
    m = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_error", m)
    return m


def _move(s3, sleep=None):
    return av_scan._move_object(
        s3,
        "b",
        "up/book.pdf",
        "quarantine/up/book.pdf",
        sleep=sleep or (lambda s: None),
    )


def test_copy_succeeds_on_second_attempt(alerts):
    sleeps = []
    s3 = FakeS3(copy_fail=1)
    assert _move(s3, sleeps.append) is True
    assert sleeps == [av_scan._MOVE_BACKOFF_SECONDS]
    assert "up/book.pdf" not in s3.objs and "quarantine/up/book.pdf" in s3.objs
    alerts.assert_not_called()


def test_permanent_copy_failure_alerts_and_keeps_file(alerts):
    s3 = FakeS3(copy_fail=99)
    assert _move(s3) is False
    assert "up/book.pdf" in s3.objs and "delete" not in s3.calls
    alerts.assert_called_once()
    args, kw = alerts.call_args
    assert args[:2] == ("av", "quarantine_move_failed")
    assert kw["key"] == "up/book.pdf" and "NOT moved" in kw["note"]


def test_permanent_delete_failure_alerts(alerts):
    s3 = FakeS3(delete_fail=99)
    assert _move(s3) is False
    assert "up/book.pdf" in s3.objs
    assert alerts.call_args.kwargs["step"] == "delete"


def test_over_5gb_uses_managed_copy(alerts):
    s3 = FakeS3(size=av_scan._COPY_OBJECT_MAX_BYTES + 1)
    assert _move(s3) is True
    assert "copy" in s3.calls and "copy_object" not in s3.calls


def test_small_file_uses_copy_object(alerts):
    s3 = FakeS3()
    assert _move(s3) is True
    assert "copy_object" in s3.calls and "copy" not in s3.calls


def test_size_mismatch_never_deletes_original(alerts):
    s3 = FakeS3(dest_size=3)
    assert _move(s3) is False
    assert "delete" not in s3.calls and "up/book.pdf" in s3.objs
    alerts.assert_called_once()


def test_quarantine_returns_false_on_failure(alerts, monkeypatch):
    monkeypatch.setattr(av_scan, "reject_to_review", MagicMock())
    monkeypatch.setattr(av_scan._time, "sleep", lambda s: None)
    s3 = FakeS3(copy_fail=99)
    ok = av_scan._quarantine(
        s3, "b", "up/book.pdf", reason="av", region="us-east-1", sleep=lambda s: None
    )
    assert ok is False and "up/book.pdf" in s3.objs


def test_infected_honours_failed_move(alerts, monkeypatch):
    rej, frz = MagicMock(), MagicMock()
    monkeypatch.setattr(av_scan, "reject_to_review", rej)
    monkeypatch.setattr(av_scan, "freeze_submitter", frz)
    monkeypatch.setattr(av_scan, "_submitter_identity", lambda *a: "who")
    monkeypatch.setattr(av_scan._time, "sleep", lambda s: None)
    s3 = FakeS3(copy_fail=99)
    s3.objs = {"unscanned/up/book.pdf": 10}
    r = ScanResult(
        key="unscanned/up/book.pdf", verdict=Verdict.INFECTED, signature="Eicar"
    )
    out = AvOutcome()
    av_scan._infected(r, out, s3, "b", "us-east-1", "up/book.pdf")
    rej.assert_not_called()
    frz.assert_called_once()  # frozen even though the move failed (identity read first)
    assert out.quarantined_keys == ["unscanned/up/book.pdf"]
    assert "quarantine/up/book.pdf" not in out.quarantined_keys


def test_infected_success_rejects_and_freezes(alerts, monkeypatch):
    rej, frz = MagicMock(), MagicMock()
    monkeypatch.setattr(av_scan, "reject_to_review", rej)
    monkeypatch.setattr(av_scan, "freeze_submitter", frz)
    monkeypatch.setattr(av_scan, "_submitter_identity", lambda *a: "who")
    s3 = FakeS3()
    s3.objs = {"unscanned/up/book.pdf": 10}
    r = ScanResult(
        key="unscanned/up/book.pdf", verdict=Verdict.INFECTED, signature="Eicar"
    )
    out = AvOutcome()
    av_scan._infected(r, out, s3, "b", "us-east-1", "up/book.pdf")
    rej.assert_called_once()
    frz.assert_called_once()
    assert out.quarantined_keys == ["quarantine/up/book.pdf"]


def test_quarantine_failed_move_writes_no_review_marker_and_says_no_retry(
    alerts, monkeypatch
):
    rej = MagicMock()
    monkeypatch.setattr(av_scan, "reject_to_review", rej)
    s3 = FakeS3(copy_fail=99)
    assert not av_scan._quarantine(
        s3, "b", "up/book.pdf", reason="av", region="r", sleep=lambda s: None
    )
    rej.assert_not_called()
    note = alerts.call_args.kwargs["note"]
    assert "nothing retries" in note and "next drain retries" not in note


def test_quarantine_success_still_rejects(alerts, monkeypatch):
    rej = MagicMock()
    monkeypatch.setattr(av_scan, "reject_to_review", rej)
    s3 = FakeS3()
    assert av_scan._quarantine(s3, "b", "up/book.pdf", reason="av", region="r")
    rej.assert_called_once()


def test_staged_move_failure_note_keeps_next_drain_wording(alerts):
    s3 = FakeS3(copy_fail=99)
    _move(s3)
    assert "next drain retries" in alerts.call_args.kwargs["note"]


def test_copy_is_conditional_on_the_inspected_etag(alerts):
    s3 = FakeS3()
    assert _move(s3) is True
    assert s3.extra[0] == {"CopySourceIfMatch": '"e1"'}


def test_object_replaced_before_copy_is_not_moved(alerts):
    s3 = FakeS3()
    real_head = s3.head_object

    def head(Bucket, Key):
        out = real_head(Bucket, Key)
        if Key == "up/book.pdf" and not s3.etags:
            s3.etags[Key] = '"replaced"'  # overwritten right after the first check
        return out

    s3.head_object = head
    _move(s3)
    # the first copy was refused (precondition); only a fresh inspection of the new object moves it
    assert s3.extra[0] == {"CopySourceIfMatch": '"e1"'}
    assert s3.calls.count("copy_object") >= 2


def test_over_5gb_copy_passes_etag_condition(alerts):
    s3 = FakeS3(size=av_scan._COPY_OBJECT_MAX_BYTES + 1)
    assert _move(s3) is True
    assert s3.extra[0] == {"CopySourceIfMatch": '"e1"'}


def test_single_part_etag_mismatch_on_copy_fails(alerts):
    s3 = FakeS3()
    real = s3._do_copy

    def bad(src, dest, extra=None):
        real(src, dest, extra)
        s3.etags[dest] = '"other"'

    s3._do_copy = bad
    assert _move(s3) is False and "delete" not in s3.calls


class _Body:
    def __init__(self, b):
        self.b = b

    def read(self):
        return self.b


def test_freeze_is_once_per_key(monkeypatch):
    import json as _json

    store = {}
    s3 = MagicMock()
    s3.put_object.side_effect = lambda Bucket, Key, Body: store.__setitem__(Key, Body)
    s3.get_object.side_effect = lambda Bucket, Key: (
        {"Body": _Body(store[Key])} if Key in store else (_ for _ in ()).throw(KeyError)
    )
    sns = MagicMock()  # the one publisher (observe.publish_alert) stands in for SNS
    sns.publish = MagicMock(return_value=True)
    monkeypatch.setattr(av_scan, "publish_alert", sns.publish)
    for _ in range(3):
        av_scan.freeze_submitter(s3, "b", "who", key="k1", signature="E", region="r")
    assert s3.put_object.call_count == 1 and sns.publish.call_count == 1
    av_scan.freeze_submitter(s3, "b", "who", key="k2", signature="E", region="r")
    assert s3.put_object.call_count == 2
    assert _json.loads(store["quarantine/frozen/who.json"])["trigger_key"] == "k2"


def test_the_alert_names_the_s3_error_and_the_kind_of_move(alerts):
    """2026-12-11: the alert said only "ClientError" for a 403 on the copy's read-back."""
    from botocore.exceptions import ClientError

    class Denied(FakeS3):
        def head_object(self, Bucket, Key):
            if Key.startswith("find-pages/"):
                raise ClientError({"Error": {"Code": "403"}}, "HeadObject")
            return super().head_object(Bucket=Bucket, Key=Key)

    s3 = Denied()
    s3.objs["unscanned/find-pages/pages/x.html"] = s3.objs.pop("up/book.pdf")
    ok = av_scan._move_object(
        s3,
        "b",
        "unscanned/find-pages/pages/x.html",
        "find-pages/pages/x.html",
        sleep=lambda s: None,
    )
    assert ok is False
    kw = alerts.call_args.kwargs
    assert kw["error"] == "403" and kw["move"] == "promote"
    assert "s3:GetObject" in kw["note"] and "find-pages/" in kw["note"]
