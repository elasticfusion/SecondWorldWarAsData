"""AV review round 9, SECURITY (fix/av-scan): a quarantine-reason record is bound to the exact
quarantine copy (its VersionId), the staged infected path writes its own ``av-infected`` record,
and the record's time window is bounded on both sides. The bucket-policy half is in
tests/unit/test_lambda_roles.py.
"""

import json
import os
from datetime import datetime, timezone

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from scripts import av_release as rel
from src.ingestion.av_scan import Verdict, scan_staged_binaries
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
from tests.test_av_scan_integrity import Scanner

AT = 10_000.0


def _release(b, **kw):
    return rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY, **kw)


def _ident(version="v1", etag='"e"'):
    return {"version_id": version, "etag": etag}


# --- M1(a): the record names the exact quarantine copy --------------------------------------------


def test_a_record_naming_the_current_quarantine_version_is_usable():
    b = VBucket({Q: b"doc"})
    assert _release(b)["review_category"] == "av-unscannable"


def test_a_record_without_a_quarantine_version_is_no_usable_record_and_the_override_works():
    b = VBucket({Q: b"doc"}, category="")
    b.objs[_reason(KEY)] = _reason_body("av-unscannable", etag=b.etag_of(b"doc"), qv="")
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        _release(b)
    assert _release(b, i_know_infected=True)["review_category"] == "none"


def test_a_forged_quarantine_copy_is_not_released_on_the_trigger_s_unscannable_record():
    """The pipeline-role attack: the trigger recorded an av-unscannable quarantine; a role that
    can PUT quarantine/<key> replaces it with an infected file. It is another VersionId.
    """
    b = VBucket({Q: b"unscannable doc"})
    b.put_object(Bucket="b", Key=Q, Body=b"unscannable doc")  # same bytes: ETag equal
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        _release(b)


def test_a_record_of_another_version_is_refused_even_with_a_matching_etag_and_time():
    rec = {"quarantine_version_id": "v-old", "etag": '"e"', "at": AT}
    assert rel._record_is_of(rec, _ident("v-new"), AT) is False
    assert rel._record_is_of(rec, _ident("v-old"), AT) is True


# --- L1: the time window is secondary, and bounded on both sides ----------------------------------


@pytest.mark.parametrize(
    "at, ok",
    [
        (AT - 61, False),
        (AT - 60, True),
        (AT + 300, True),
        (AT + 301, False),
        (None, False),
    ],
)
def test_the_record_time_must_be_within_the_window_of_the_copy(at, ok):
    rec = {"quarantine_version_id": "v1", "etag": '"e"'}
    if at is not None:
        rec["at"] = at
    assert rel._record_is_of(rec, _ident(), AT) is ok


def test_the_time_is_not_checked_when_s3_gives_no_last_modified():
    rec = {"quarantine_version_id": "v1", "etag": '"e"', "at": 1e12}
    assert rel._record_is_of(rec, _ident(), 0.0) is True


def test_a_record_far_after_the_copy_is_refused_through_the_release():
    class Late(VBucket):
        def head_object(self, Bucket, Key, **kw):
            head = super().head_object(Bucket, Key, **kw)
            if Key == Q:
                head["LastModified"] = datetime.fromtimestamp(AT, tz=timezone.utc)
            return head

    b = Late({Q: b"doc"}, category="")
    b.objs[_reason(KEY)] = _reason_body(
        "av-unscannable", etag=b.etag_of(b"doc"), at=AT + 3600, qv=b.versions[Q]
    )
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        _release(b)


# --- M1(a) writer side: the trigger records the copy's VersionId ----------------------------------


def test_the_trigger_records_the_version_of_the_quarantine_copy():
    b = VBucket({KEY: b"doc"})
    assert av._quarantine(
        b,
        "b",
        KEY,
        reason="av-unscannable: x",
        region="",
        expected_etag=b.etag_of(b"doc"),
    )
    rec = json.loads(b.objs[av.quarantine_reason_marker(KEY)])
    assert rec["quarantine_version_id"] == b.versions[Q] != ""
    # and that record releases (end to end), unlike one of an older quarantine of the key
    assert _release(b)["review_category"] == "av-unscannable"


# --- M2: the staged infected path writes its own record -------------------------------------------

STAGED = f"unscanned/{KEY}"


def _staged_infected(b):
    scan_staged_binaries(b, "b", [STAGED], Scanner(b, {STAGED: Verdict.INFECTED}))


def test_an_infected_staged_file_replaces_an_earlier_unscannable_record():
    b = VBucket({STAGED: b"virus"})
    old = _reason_body("av-unscannable", etag=b.etag_of(b"virus"), qv="v-earlier")
    b.objs[_reason(KEY)] = old
    _staged_infected(b)
    assert Q in b.objs and STAGED not in b.objs
    rec = json.loads(b.objs[_reason(KEY)])
    assert rec["category"] == "av-infected"
    assert rec["quarantine_version_id"] == b.versions[Q] != ""
    assert rec["etag"] == av._etag(b.etag_of(b"virus"))
    # the release refuses it without the override, and names the infection
    with pytest.raises(rel.ReleaseError, match="INFECTED"):
        _release(b)
    out = _release(b, i_know_infected=True)
    assert out["review_category"] == "av-infected"


def test_a_failed_infected_move_leaves_the_record_alone():
    b = VBucket({STAGED: b"virus"})
    b.fail_copy_to = ("quarantine/",)
    old = _reason_body("av-unscannable", etag="x", qv="v-earlier")
    b.objs[_reason(KEY)] = old
    _staged_infected(b)
    assert STAGED in b.objs and b.objs[_reason(KEY)] == old


def test_a_fetched_infected_binary_is_deleted_and_writes_no_reason_record():
    key = "output/photos/x.jpg"
    staged = f"unscanned/{key}"
    b = VBucket({staged: b"virus"})
    scan_staged_binaries(b, "b", [staged], Scanner(b, {staged: Verdict.INFECTED}))
    assert av.quarantine_reason_marker(key) not in b.objs


def test_a_submitter_identity_is_one_safe_key_segment_in_the_frozen_marker():
    """Round-10 security LOW-3: the identity is uploader-chosen metadata; it must not add path
    segments or odd characters to quarantine/frozen/<identity>.json."""
    from unittest import mock

    from src.ingestion import av_scan as av

    s3 = mock.Mock()
    with mock.patch.object(av, "_already_frozen_for", return_value=False):
        av.freeze_submitter(
            s3, "b", "../evil/x y\n", key="contentrepository/a.pdf", signature="Eicar"
        )
    marker = s3.put_object.call_args.kwargs["Key"]
    assert marker.startswith("quarantine/frozen/") and marker.endswith(".json")
    segment = marker[len("quarantine/frozen/") : -len(".json")]
    assert "/" not in segment and not segment.startswith(".")
    assert all(c.isalnum() or c in "._-" for c in segment)
