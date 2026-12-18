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
        self.tags = {}
        self.delete_if_match = []

    def head_object(self, Bucket, Key, **kw):
        if Key not in self.objs:
            raise KeyError(Key)
        return {
            "ContentLength": self.objs[Key],
            "ETag": self.etags.get(Key, '"e1"'),
            "VersionId": "qv1",
        }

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
        return {"VersionId": "qv1"}  # the new copy's VersionId (versioned bucket)

    def copy(self, CopySource, Bucket, Key, ExtraArgs=None):
        self.calls.append("copy")
        self._do_copy(CopySource["Key"], Key, ExtraArgs)

    def delete_object(self, Bucket, Key, IfMatch=None):
        self.calls.append("delete")
        self.delete_if_match.append(IfMatch)
        if self.delete_fail:
            self.delete_fail -= 1
            raise RuntimeError("denied")
        if IfMatch is not None and IfMatch != self.etags.get(Key, '"e1"'):
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "DeleteObject")
        del self.objs[Key]

    def put_object(self, Bucket, Key, Body=b""):
        self.markers[Key] = Body

    def put_object_tagging(self, Bucket, Key, Tagging):
        self.tags[Key] = Tagging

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
    assert _move(s3, sleeps.append) == "qv1"
    assert sleeps == [av_scan._MOVE_BACKOFF_SECONDS]
    assert "up/book.pdf" not in s3.objs and "quarantine/up/book.pdf" in s3.objs
    alerts.assert_not_called()


def test_permanent_copy_failure_alerts_and_keeps_file(alerts):
    s3 = FakeS3(copy_fail=99)
    assert _move(s3) is None
    assert "up/book.pdf" in s3.objs and "delete" not in s3.calls
    alerts.assert_called_once()
    args, kw = alerts.call_args
    assert args[:2] == ("av", "quarantine_move_failed")
    assert kw["key"] == "up/book.pdf" and "NOT moved" in kw["note"]


def test_permanent_delete_failure_alerts(alerts):
    s3 = FakeS3(delete_fail=99)
    assert _move(s3) is None
    assert "up/book.pdf" in s3.objs
    assert alerts.call_args.kwargs["step"] == "delete"


def test_over_5gb_uses_managed_copy(alerts):
    s3 = FakeS3(size=av_scan._COPY_OBJECT_MAX_BYTES + 1)
    assert _move(s3) == "qv1"
    assert "copy" in s3.calls and "copy_object" not in s3.calls


def test_small_file_uses_copy_object(alerts):
    s3 = FakeS3()
    assert _move(s3) == "qv1"
    assert "copy_object" in s3.calls and "copy" not in s3.calls


def test_size_mismatch_never_deletes_original(alerts):
    s3 = FakeS3(dest_size=3)
    assert _move(s3) is None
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
        key="unscanned/up/book.pdf",
        verdict=Verdict.INFECTED,
        signature="Eicar",
        etag='"e1"',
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
        key="unscanned/up/book.pdf",
        verdict=Verdict.INFECTED,
        signature="Eicar",
        etag='"e1"',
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
    note = alerts.call_args_list[0].kwargs["note"]
    assert "BLOCKED in place" in note and "drain retries the move" in note
    assert "av=blocked" not in note  # no tag: a marker naming the blocked object's ETag
    # blocked in place: a marker the readers refuse and the drain retries
    assert av_scan.blocked_marker("up/book.pdf") in s3.markers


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


def test_the_original_is_deleted_only_if_it_is_still_the_copied_object(alerts):
    """m2: the delete is If-Match on the ETag that was copied."""
    s3 = FakeS3()
    assert _move(s3) == "qv1"
    assert s3.delete_if_match == ['"e1"']


def test_a_replacement_uploaded_after_the_copy_is_not_deleted(alerts):
    """m2: the verified copy is the result; the replacement stays and is said (counted)."""
    s3 = FakeS3()
    real = s3._do_copy

    def copy_then_replace(src, dest, extra=None):
        real(src, dest, extra)
        s3.etags[src] = (
            '"new-upload"'  # a new upload lands between the copy and the delete
        )

    s3._do_copy = copy_then_replace
    seen = []
    import src.ingestion.av_scan as m

    orig = m.observe
    m.observe = lambda *a, **k: seen.append((a, k))
    try:
        assert _move(s3) == "qv1"
    finally:
        m.observe = orig
    assert "up/book.pdf" in s3.objs and "quarantine/up/book.pdf" in s3.objs
    assert any(a[1] == "source_replaced" and k["key"] == "up/book.pdf" for a, k in seen)


def test_an_object_that_is_not_the_scanned_one_is_not_moved_and_not_retried(alerts):
    """M1: expected_etag is the scanner's; another ETag now -> no copy, no retry, no delete."""
    s3 = FakeS3()
    s3.etags["up/book.pdf"] = '"replaced"'
    sleeps = []
    ok = av_scan._move_object(
        s3,
        "b",
        "up/book.pdf",
        "quarantine/up/book.pdf",
        sleep=sleeps.append,
        expected_etag='"e1"',
    )
    assert ok is None and sleeps == []
    assert s3.calls == [] and "up/book.pdf" in s3.objs
    kw = alerts.call_args.kwargs
    assert kw["error"] == "ObjectChanged" and "replaced after the scan" in kw["note"]


def test_the_scanned_version_is_what_is_copied(alerts):
    s3 = FakeS3()
    seen = []
    real = s3.copy_object
    s3.copy_object = lambda **kw: (seen.append(kw["CopySource"]), real(**kw))[1]
    assert (
        av_scan._move_object(
            s3,
            "b",
            "up/book.pdf",
            "quarantine/up/book.pdf",
            sleep=lambda s: None,
            expected_etag='"e1"',
            version_id="v123",
        )
        == "qv1"
    )
    assert seen[0]["VersionId"] == "v123"


def test_copy_is_conditional_on_the_inspected_etag(alerts):
    s3 = FakeS3()
    assert _move(s3) == "qv1"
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
    assert _move(s3) == "qv1"
    assert s3.extra[0] == {"CopySourceIfMatch": '"e1"'}


def test_single_part_etag_mismatch_on_copy_fails(alerts):
    s3 = FakeS3()
    real = s3._do_copy

    def bad(src, dest, extra=None):
        real(src, dest, extra)
        s3.etags[dest] = '"other"'

    s3._do_copy = bad
    assert _move(s3) is None and "delete" not in s3.calls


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
        def head_object(self, Bucket, Key, **kw):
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
    assert ok is None
    kw = alerts.call_args.kwargs
    assert kw["error"] == "403" and kw["move"] == "promote"
    assert "s3:GetObject" in kw["note"] and "find-pages/" in kw["note"]


# --- R9 M1: the move returns the VersionId of the copy it made ----------------------------------


def test_the_copys_own_version_id_is_returned_and_the_read_back_is_of_that_version(
    alerts,
):
    """A forged put of quarantine/<key> between the copy and the read-back is another version:
    the read-back names the VersionId S3 answered for the copy."""
    s3 = FakeS3()
    real_copy, heads = s3.copy_object, []
    s3.copy_object = lambda **kw: (real_copy(**kw), {"VersionId": "copy-v9"})[1]
    real_head = s3.head_object
    s3.head_object = lambda Bucket, Key, **kw: (
        heads.append((Key, kw.get("VersionId"))) or real_head(Bucket, Key)
    )
    assert _move(s3) == "copy-v9"
    assert ("quarantine/up/book.pdf", "copy-v9") in heads


def test_an_unversioned_bucket_gives_an_empty_version_not_a_failure(alerts):
    s3 = FakeS3()
    real_copy = s3.copy_object
    s3.copy_object = lambda **kw: real_copy(**kw) and None  # no VersionId answered
    s3.head_object = lambda Bucket, Key, **kw: {
        "ContentLength": s3.objs[Key],
        "ETag": '"e1"',
    }
    assert _move(s3) == ""  # moved (not None); the reason record then binds nothing


def test_a_failed_move_returns_none_not_an_empty_version(alerts):
    assert _move(FakeS3(copy_fail=99)) is None
