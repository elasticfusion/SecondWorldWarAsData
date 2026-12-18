"""AV review round 9 (fix/av-scan): a quarantine-reason record is bound to the quarantined object
(its age and a non-empty ETag), a failed reason write overwrites the old record with "unknown",
the probe cadence is re-checked under the conditional write, the verdict time never goes back,
and a release copy is recognised by its checksum when S3 gives one.
"""

import json
import os
from datetime import datetime, timezone

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from scripts import av_release as rel
from tests import test_av_review_round3 as r3
from tests.test_av_release import (
    KEY,
    Q,
    WHO,
    WHY,
    VBucket,
    _quiet,  # noqa: F401 - autouse fixture of the release tests
    _reason,
    _reason_body,
)
from tests.test_av_review_round7 import _leftover, _src
from tests.test_av_review_round8 import _scanner
from tests.test_av_scan_integrity import Bucket, _client_error

UPLOAD = r3.UPLOAD
clock, alerts, _events = r3.clock, r3.alerts, r3._events

QUARANTINED_AT = 10_000.0
MP_ETAG = '"abcdef-2"'


class _MultipartQ(VBucket):
    """``quarantine/<key>`` is a multipart object (an ETag of its own) quarantined at a time."""

    def head_object(self, Bucket, Key, **kw):
        head = super().head_object(Bucket, Key, **kw)
        if Key == Q:
            head["ETag"] = MP_ETAG
            head["LastModified"] = datetime.fromtimestamp(
                QUARANTINED_AT, tz=timezone.utc
            )
        return head


def _release(b):
    return rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)


def _multipart(at, etag=MP_ETAG, category="av-unscannable"):
    b = _MultipartQ({Q: b"doc"}, category="")
    b.objs[_reason(KEY)] = _reason_body(category, etag=etag, at=at, qv=b.versions[Q])
    return b


# --- MEDIUM 1 ----------------------------------------------------------------------------------


def test_a_stale_record_with_a_multipart_etag_is_refused():
    b = _multipart(at=QUARANTINED_AT - 61)
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        _release(b)


@pytest.mark.parametrize(
    "at", [QUARANTINED_AT - 60, QUARANTINED_AT, QUARANTINED_AT + 5]
)
def test_a_fresh_record_with_a_multipart_etag_is_allowed(at):
    assert _release(_multipart(at=at))["review_category"] == "av-unscannable"


def test_a_stale_infected_record_does_not_release_a_multipart_file_either():
    b = _multipart(at=QUARANTINED_AT - 3600, category="av-unscannable")
    with pytest.raises(rel.ReleaseError, match="--i-know-infected"):
        _release(b)


def test_an_empty_recorded_etag_is_no_usable_record():
    b = _multipart(at=QUARANTINED_AT, etag="")
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        _release(b)
    single = VBucket({Q: b"doc"}, category="")
    single.objs[_reason(KEY)] = _reason_body("av-unscannable", etag="")
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        _release(single)


def test_a_record_without_a_time_is_stale_when_the_object_has_one():
    b = _multipart(at=QUARANTINED_AT)
    rec = json.loads(b.objs[_reason(KEY)])
    del rec["at"]
    b.objs[_reason(KEY)] = json.dumps(rec).encode()
    with pytest.raises(rel.ReleaseError):
        _release(b)


def _failing_reason_put(b, fail_all=False):
    real, puts = b.put_object, []

    def put(**k):
        if k["Key"].startswith(av.QUARANTINE_REASONS):
            puts.append(json.loads(k["Body"]))
            if fail_all or len(puts) == 1:
                raise _client_error("InternalError", "PutObject")
        return real(**k)

    b.put_object = put
    return puts


def test_a_failed_reason_write_overwrites_the_old_record_with_unknown(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    key = av.quarantine_reason_marker(UPLOAD)
    b.objs[key] = _reason_body("av-unscannable", etag=b.etag_of(b"doc"), at=1.0)
    puts = _failing_reason_put(b)
    av._write_quarantine_reason(
        b, "b", UPLOAD, "x", etag="e", version_id="v", quarantine_version_id="q1"
    )
    assert puts[1]["category"] == "unknown" and puts[1]["etag"] == ""
    assert json.loads(b.objs[key])["category"] == "unknown"  # updated, not deleted
    ((_, _, kw),) = _events(alerts, "quarantine_reason_write_failed")
    assert "overwritten with category unknown" in kw["note"]
    assert "s3:PutObject on av-scan/quarantine-reason/" in kw["note"]


def test_when_even_the_overwrite_fails_the_note_says_the_old_record_may_stand(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    _failing_reason_put(b, fail_all=True)
    av._write_quarantine_reason(
        b, "b", UPLOAD, "x", etag="e", version_id="v", quarantine_version_id="q1"
    )
    ((_, _, kw),) = _events(alerts, "quarantine_reason_write_failed")
    assert "could NOT be overwritten" in kw["note"]


def test_the_unknown_record_makes_a_release_refuse():
    b = VBucket({Q: b"doc"}, category="")
    b.objs[_reason(KEY)] = json.dumps(
        {"category": "unknown", "etag": "", "at": 1e12}
    ).encode()
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        _release(b)


# --- MINOR 2 ------------------------------------------------------------------------------------


def test_a_probe_another_drain_marked_in_the_meantime_is_not_repeated(clock, alerts):
    b = Bucket()
    b.objs[av.LAST_VERDICT_KEY] = json.dumps({"at": 1.0}).encode()

    def other_drain_probes(_key):  # wins the race between our read and our write
        b.objs[av.LAST_VERDICT_KEY] = json.dumps(
            {"at": 1.0, av._PROBE_FIELD: clock.time()}
        ).encode()

    b.before_put = other_drain_probes
    assert _scanner(b)._probe_due("b") is False
    assert json.loads(b.objs[av.LAST_VERDICT_KEY])[av._PROBE_FIELD] == clock.time()


def test_a_probe_is_due_once_and_then_not_for_the_cadence(clock, alerts):
    b = Bucket()
    scanner = _scanner(b)
    assert scanner._probe_due("b") is True
    assert scanner._probe_due("b") is False
    clock.now += av._AV_PROBE_EVERY_S + 1
    assert scanner._probe_due("b") is True


# --- MINOR 3 ------------------------------------------------------------------------------------


def test_the_verdict_time_never_goes_back(clock, alerts):
    b = Bucket()
    b.objs[av.LAST_VERDICT_KEY] = json.dumps({"at": 100.0, "x": 1}).encode()
    av.record_verdict_seen(b, "b", 50.0)
    assert json.loads(b.objs[av.LAST_VERDICT_KEY]) == {"at": 100.0, "x": 1}
    av.record_verdict_seen(b, "b", 150.0)
    assert json.loads(b.objs[av.LAST_VERDICT_KEY])["at"] == 150.0


# --- MINOR 4 ------------------------------------------------------------------------------------


def _with_checksums(src_sum, prod_sum, **kw):
    b, _ = _leftover(True, **kw)
    if prod_sum:
        b.checksums[KEY] = prod_sum
    src = dict(_src(b))
    if src_sum:
        src["checksum_sha256"] = src_sum
    return b, src


@pytest.mark.parametrize(
    "src_sum, prod_sum, expected",
    [
        ("AAA=", "AAA=", True),
        ("AAA=", "BBB=", False),
        ("AAA=", None, True),
        (None, "BBB=", True),
    ],
)
def test_a_multipart_copy_needs_a_matching_checksum_when_both_have_one(
    src_sum, prod_sum, expected
):
    b, src = _with_checksums(src_sum, prod_sum)
    prod = b.head_object(Bucket="b", Key=KEY, ChecksumMode="ENABLED")
    assert rel._prod_is_released_copy(b, "b", KEY, prod, src) is expected


def test_a_recorded_version_is_not_enough_when_the_checksums_differ():
    b, src = _with_checksums("AAA=", "BBB=")
    record = json.loads(b.objs[av.released_marker(KEY)])
    record["version_ids"] = [b.versions[KEY]]
    record["copy_started_at"] = 0
    b.objs[av.released_marker(KEY)] = json.dumps(record).encode()
    prod = b.head_object(Bucket="b", Key=KEY, ChecksumMode="ENABLED")
    assert rel._prod_is_released_copy(b, "b", KEY, prod, src) is False


@pytest.mark.parametrize("prod_sum, expected", [("AAA=", True), ("BBB=", False)])
def test_a_single_part_copy_also_needs_a_matching_checksum(prod_sum, expected):
    b = VBucket({Q: b"doc"})
    dry = _release(b)
    b.objs[KEY] = b"doc"
    b._bump(KEY)
    b.checksums[KEY] = prod_sum
    record = rel._new_record(
        KEY,
        [],
        WHO,
        "",
        WHY,
        "quarantine-unscannable",
        dry["version_id"],
        phase=rel.PHASE_PENDING,
        copy_started_at=1.0,
    )
    b.objs[av.released_marker(KEY)] = json.dumps(record).encode()
    src = {
        "etag": dry["etag"],
        "size": 3,
        "version_id": dry["version_id"],
        "checksum_sha256": "AAA=",
    }
    prod = b.head_object(Bucket="b", Key=KEY, ChecksumMode="ENABLED")
    assert rel._prod_is_released_copy(b, "b", KEY, prod, src) is expected


def test_the_identity_carries_the_checksum_only_when_s3_gives_one():
    head = {"ETag": '"e"', "VersionId": "v", "ContentLength": 3}
    assert "checksum_sha256" not in rel._identity(head, "q")
    got = rel._identity(dict(head, ChecksumSHA256="AAA="), "q")
    assert got["checksum_sha256"] == "AAA="


def test_the_release_heads_ask_for_the_checksum():
    seen = []
    b = VBucket({Q: b"doc"})
    real = b.head_object
    b.head_object = lambda **kw: seen.append(kw) or real(**kw)
    rel._head(b, "b", Q)
    assert seen[0].get("ChecksumMode") == "ENABLED"
