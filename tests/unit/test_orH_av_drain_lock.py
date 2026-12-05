"""The AV drain lock is atomic (If-None-Match / If-Match), owned by a token, and released only
by its owner. Uses moto (supports S3 conditional writes) plus a stub for error paths."""

import datetime as dt
from unittest import mock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from src.ingestion import av_scan

B = "bkt"
KEY = av_scan._DRAIN_LOCK_KEY


def _err(code, op="PutObject"):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, op)


@pytest.fixture
def s3():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=B)
        yield c


def _age_lock(s3, seconds):
    """Make the stored lock look `seconds` old by shifting the clock the module reads."""
    return mock.patch.object(
        av_scan._time,
        "time",
        return_value=dt.datetime.now(dt.timezone.utc).timestamp() + seconds,
    )


def test_second_drainer_is_refused_and_lock_body_has_token(s3):
    first = av_scan._acquire_drain_lock(s3, B)
    with (
        mock.patch.object(av_scan, "observe_info") as info,
        mock.patch.object(av_scan, "observe_error") as err,
    ):
        assert av_scan._acquire_drain_lock(s3, B) is None
    assert (
        first
        and first.token in s3.get_object(Bucket=B, Key=KEY)["Body"].read().decode()
    )
    assert info.call_args.args[:2] == ("av", "drain_locked")
    err.assert_not_called()


def test_stale_lock_is_taken_over_once(s3):
    old = av_scan._acquire_drain_lock(s3, B)
    with (
        _age_lock(s3, av_scan._DRAIN_LOCK_TTL + 60),
        mock.patch.object(av_scan, "observe_warn") as warn,
    ):
        mine = av_scan._acquire_drain_lock(s3, B)
    assert mine and mine.token != old.token
    assert warn.call_args.args[:2] == ("av", "drain_lock_stale")
    assert mine.token in s3.get_object(Bucket=B, Key=KEY)["Body"].read().decode()


def test_two_stale_takers_only_one_wins(s3):
    """Both read the same stale ETag; the second IfMatch put gets 412 and skips."""
    av_scan._acquire_drain_lock(s3, B)
    etag = s3.get_object(Bucket=B, Key=KEY)["ETag"]
    s3.put_object(Bucket=B, Key=KEY, Body=b"one", IfMatch=etag)  # taker A wins
    with pytest.raises(ClientError) as ei:
        s3.put_object(Bucket=B, Key=KEY, Body=b"two", IfMatch=etag)  # taker B loses
    assert av_scan._lock_held_by_other(ei.value)


def test_lost_takeover_race_skips_without_alert():
    c = mock.MagicMock()
    c.put_object.side_effect = [_err("PreconditionFailed"), _err("PreconditionFailed")]
    c.get_object.return_value = {
        "ETag": '"e"',
        "LastModified": dt.datetime.fromtimestamp(0, dt.timezone.utc),
    }
    with (
        mock.patch.object(av_scan, "observe_info") as info,
        mock.patch.object(av_scan, "observe_error") as err,
    ):
        assert av_scan._acquire_drain_lock(c, B) is None
    assert c.put_object.call_args.kwargs["IfMatch"] == '"e"'
    assert info.call_args.kwargs["reason"] == "lost_takeover_race"
    err.assert_not_called()


def test_conflict_409_means_held():
    c = mock.MagicMock()
    c.put_object.side_effect = _err("ConditionalRequestConflict")
    c.get_object.return_value = {
        "ETag": '"e"',
        "LastModified": dt.datetime.now(dt.timezone.utc),
    }
    with mock.patch.object(av_scan, "observe_error") as err:
        assert av_scan._acquire_drain_lock(c, B) is None
    err.assert_not_called()


@pytest.mark.parametrize("failing", ["put_object", "get_object"])
def test_other_failure_is_observe_error_and_skips(failing):
    c = mock.MagicMock()
    c.put_object.side_effect = _err("PreconditionFailed")
    if failing == "put_object":
        c.put_object.side_effect = _err("AccessDenied")
    else:
        c.get_object.side_effect = _err("AccessDenied", "GetObject")
    with mock.patch.object(av_scan, "observe_error") as err:
        assert av_scan._acquire_drain_lock(c, B) is None
    assert err.call_args.args[:2] == ("av", "drain_lock_failed")
    assert KEY in err.call_args.kwargs["note"]


def test_release_deletes_only_our_lock(s3):
    mine = av_scan._acquire_drain_lock(s3, B)
    av_scan._release_drain_lock(s3, B, mine)
    assert "Contents" not in s3.list_objects_v2(Bucket=B, Prefix=KEY)


def test_release_leaves_a_lock_taken_over_by_another(s3):
    mine = av_scan._acquire_drain_lock(s3, B)
    s3.put_object(Bucket=B, Key=KEY, Body=b"other-drainer")
    with mock.patch.object(av_scan, "observe_warn") as warn:
        av_scan._release_drain_lock(s3, B, mine)
    assert s3.get_object(Bucket=B, Key=KEY)["Body"].read() == b"other-drainer"
    assert warn.call_args.args[:2] == ("av", "drain_lock_lost")


def test_release_failure_is_said():
    c = mock.MagicMock()
    c.delete_object.side_effect = _err("AccessDenied", "DeleteObject")
    with mock.patch.object(av_scan, "observe_warn") as warn:
        av_scan._release_drain_lock(c, B, av_scan._DrainLock("t", '"e"'))
    assert warn.call_args.args[:2] == ("av", "drain_lock_release_failed")
    assert KEY in warn.call_args.kwargs["note"]


def test_drain_skips_scan_when_lock_unavailable(s3):
    av_scan._acquire_drain_lock(s3, B)
    with mock.patch.object(av_scan, "scan_staged_binaries") as scan:
        out = av_scan.drain_unscanned(s3, B, mock.MagicMock())
    scan.assert_not_called()
    assert not out.scanned


def test_takeover_uses_the_puts_etag_and_never_heads(s3):
    """The held lock carries the takeover put's ETag; a separate head (which a third drainer's
    takeover could answer) is never made, so our release cannot delete someone else's lock.
    """
    av_scan._acquire_drain_lock(s3, B)
    stub = mock.Mock(wraps=s3)
    stub.head_object.side_effect = AssertionError("head_object must not be called")
    with (
        _age_lock(s3, av_scan._DRAIN_LOCK_TTL + 60),
        mock.patch.object(av_scan, "observe_warn"),
    ):
        mine = av_scan._acquire_drain_lock(stub, B)
    assert mine is not None
    stub.head_object.assert_not_called()
    assert mine.etag == s3.get_object(Bucket=B, Key=KEY)["ETag"]
    # a third drainer takes over after us: our release must leave their lock in place
    s3.put_object(Bucket=B, Key=KEY, Body=b"third")
    with mock.patch.object(av_scan, "observe_warn"):
        av_scan._release_drain_lock(stub, B, mine)
    assert s3.get_object(Bucket=B, Key=KEY)["Body"].read() == b"third"
