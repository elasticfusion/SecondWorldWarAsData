"""AV scan integrity (deep-av-lock M1, M5, M6 + m3/m4): a verdict holds only for the bytes that were
scanned, an upload whose quarantine move fails is blocked (never processed) and retried, a file
ClamAV cannot scan completely is alerted once, and the result JSON is not trusted blindly.

The S3 here is a small in-memory bucket with content-derived ETags, so a replaced object really has
another ETag.
"""

import hashlib
import io
import json
import os
from datetime import datetime, timezone
from unittest import mock

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import src.ingestion.av_scan as av
from src.ingestion.av_scan import (
    AvOutcome,
    ScanResult,
    Verdict,
    drain_unscanned,
    scan_and_gate,
    scan_staged_binaries,
)


def _client_error(code, op):
    return ClientError({"Error": {"Code": code}}, op)


class Bucket:
    """A bucket with content-derived ETags, versions/checksums and conditional copy/delete."""

    def __init__(self, objs=None):
        self.objs = dict(objs or {})
        self.versions = (
            {}
        )  # key -> VersionId a HEAD reports (absent: an unversioned bucket)
        self.checksums = {}  # key -> ChecksumSHA256 a HEAD reports
        self.head_error = None  # (key prefix, code): a HEAD of such a key fails
        self.fail_copy_to = ()  # dest prefixes whose copy raises (a role problem)
        self.on_copy = None  # hook(src): runs just before the copy's precondition check
        self.before_put = (
            None  # hook(key): runs once inside a put, after the first check
        )
        self.copies = []
        self.copy_extras = (
            {}
        )  # dest key -> the copy's extra arguments (none: S3 default COPY)
        self.deletes = []

    @staticmethod
    def etag_of(body):
        return '"%s"' % hashlib.md5(body).hexdigest()  # nosec B324 - a test fake

    def head_bucket(self, Bucket):
        pass

    def head_object(self, Bucket, Key, **kw):
        if self.head_error and Key.startswith(self.head_error[0]):
            raise _client_error(self.head_error[1], "HeadObject")
        if Key not in self.objs:
            raise _client_error("404", "HeadObject")
        body = self.objs[Key]
        head = {
            "ContentLength": len(body),
            "ETag": self.etag_of(body),
            "Metadata": {},
        }
        if Key in self.versions:
            head["VersionId"] = self.versions[Key]
        if Key in self.checksums and kw.get("ChecksumMode") == "ENABLED":
            head["ChecksumSHA256"] = self.checksums[Key]
        return head

    def get_object(self, Bucket, Key, **kw):
        if Key not in self.objs:
            raise _client_error("NoSuchKey", "GetObject")
        return {
            "Body": io.BytesIO(self.objs[Key]),
            "ETag": self.etag_of(self.objs[Key]),
        }

    def put_object(self, Bucket, Key, Body=b"", **kw):
        if kw.get("IfNoneMatch") == "*" and Key in self.objs:
            raise _client_error("PreconditionFailed", "PutObject")
        if kw.get("IfMatch") and (
            Key not in self.objs or kw["IfMatch"] != self.etag_of(self.objs[Key])
        ):
            raise _client_error("PreconditionFailed", "PutObject")
        if self.before_put:  # hook(Key): a concurrent writer that wins the race
            hook, self.before_put = self.before_put, None
            hook(Key)
            if kw.get("IfMatch") and kw["IfMatch"] != self.etag_of(self.objs[Key]):
                raise _client_error("PreconditionFailed", "PutObject")
        self.objs[Key] = Body if isinstance(Body, bytes) else str(Body).encode()
        return {"ETag": self.etag_of(self.objs[Key])}

    def copy_object(self, Bucket, CopySource, Key, CopySourceIfMatch=None, **extra):
        src = CopySource["Key"]
        self.copy_extras[Key] = extra
        self.copies.append((src, Key, CopySourceIfMatch, CopySource.get("VersionId")))
        if self.on_copy:
            self.on_copy(src)
        if extra.get("IfNoneMatch") == "*" and Key in self.objs:
            raise _client_error("PreconditionFailed", "CopyObject")
        if Key.startswith(self.fail_copy_to):
            raise _client_error("AccessDenied", "CopyObject")
        if CopySourceIfMatch and CopySourceIfMatch != self.etag_of(self.objs[src]):
            raise _client_error("PreconditionFailed", "CopyObject")
        self.objs[Key] = self.objs[src]

    def delete_object(self, Bucket, Key, IfMatch=None):
        self.deletes.append((Key, IfMatch))
        if Key in self.objs and IfMatch and IfMatch != self.etag_of(self.objs[Key]):
            raise _client_error("PreconditionFailed", "DeleteObject")
        self.objs.pop(Key, None)

    def get_paginator(self, name):
        objs, etag_of = self.objs, self.etag_of

        class P:
            def paginate(self, Bucket, Prefix):
                yield {
                    "Contents": [
                        {
                            "Key": k,
                            "ETag": etag_of(objs[k]),
                            "LastModified": datetime(2026, 1, 1, tzinfo=timezone.utc),
                        }
                        for k in sorted(objs)
                        if k.startswith(Prefix)
                    ]
                }

        return P()


class Scanner:
    """Reports ``verdicts[key]`` with the ETag of the object AS IT IS WHEN SCANNED; ``during`` runs
    after that and before the verdicts are returned (an upload replacing the object)."""

    def __init__(self, bucket, verdicts, during=None, **result_kw):
        self.bucket, self.verdicts, self.during = bucket, verdicts, during
        self.result_kw = result_kw
        self.requested = []

    def scan(self, bucket, keys):
        self.requested.append(list(keys))
        out = [
            ScanResult(
                k,
                self.verdicts[k],
                signature="Eicar" if self.verdicts[k] is Verdict.INFECTED else "",
                etag=Bucket.etag_of(self.bucket.objs[k]),
                **self.result_kw,
            )
            for k in keys
            if k in self.verdicts
        ]
        if self.during:
            self.during()
        return out


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)
    monkeypatch.setattr(av._time, "sleep", lambda s: None)
    av._MOVE_ALERTS.reset()


@pytest.fixture
def alerts(monkeypatch):
    """Every observe_error / observe_warn / observe_warn_counted / observe call of av_scan."""
    seen = []

    def err(scope, event, **k):
        seen.append(("error", event, k))
        k.get("_delivered", []).append(True)

    monkeypatch.setattr("src.utils.observe.observe_error", err)
    monkeypatch.setattr(av, "observe_error", err)
    monkeypatch.setattr(
        av, "observe_warn", lambda s, e, **k: seen.append(("warn", e, k))
    )
    monkeypatch.setattr(
        av, "observe_warn_counted", lambda s, e, **k: seen.append(("warn", e, k))
    )
    monkeypatch.setattr(
        av, "observe", lambda s, e, **k: seen.append((k.get("status", ""), e, k))
    )
    return seen


def _events(alerts, event):
    return [a for a in alerts if a[1] == event]


STAGED = "unscanned/output/maps/files/a.jpg"
PROD = "output/maps/files/a.jpg"
UPLOAD = "contentrepository/user-x/book.pdf"


# --- M1: staged files (the drain) ---------------------------------------------------------------


def test_a_clean_file_unchanged_since_the_scan_is_promoted_with_conditional_copy_and_delete():
    b = Bucket({STAGED: b"scanned"})
    sc = Scanner(b, {STAGED: Verdict.CLEAN})
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert out.clean_keys == [PROD] and PROD in b.objs and STAGED not in b.objs
    etag = Bucket.etag_of(b"scanned")
    assert b.copies[0][2] == etag  # CopySourceIfMatch = the scanned ETag
    assert b.deletes == [
        (STAGED, etag)
    ]  # the original is deleted only if still that object


def test_an_object_replaced_after_the_scan_is_not_promoted(alerts):
    b = Bucket({STAGED: b"scanned"})
    sc = Scanner(
        b, {STAGED: Verdict.CLEAN}, during=lambda: b.objs.update({STAGED: b"EVIL"})
    )
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert PROD not in b.objs and b.objs[STAGED] == b"EVIL"  # stays in unscanned/
    assert out.clean_keys == [] and out.unscanned_keys == [STAGED]
    assert b.copies == []  # not even a copy attempt
    ((_, _, kw),) = _events(alerts, "scan_not_bound")
    assert kw["object"] == STAGED and "does not apply" in kw["note"]
    assert "object_changed" in kw["problem"]
    # counted as an ERROR verdict for the file, the next drain rescans it
    assert out.results[0].verdict is Verdict.ERROR


def test_an_object_replaced_between_the_check_and_the_copy_is_still_not_promoted():
    b = Bucket({STAGED: b"scanned"})
    sc = Scanner(b, {STAGED: Verdict.CLEAN})
    b.on_copy = lambda src: b.objs.update(
        {src: b"EVIL"}
    )  # the race window: copy's precondition
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert PROD not in b.objs and b.objs[STAGED] == b"EVIL"
    assert out.clean_keys == [] and STAGED in out.unscanned_keys


def test_a_replacement_uploaded_after_the_copy_survives_the_delete():
    b = Bucket({STAGED: b"scanned"})
    sc = Scanner(b, {STAGED: Verdict.CLEAN})
    real = b.copy_object

    def copy_then_replace(**kw):
        real(**kw)
        b.objs[STAGED] = b"NEW UPLOAD"

    b.copy_object = copy_then_replace
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert b.objs[PROD] == b"scanned"  # the verified copy is what was promoted
    assert b.objs[STAGED] == b"NEW UPLOAD"  # not deleted: it is scanned next
    assert out.clean_keys == [PROD]


def test_a_result_without_an_etag_clears_nothing(alerts):
    b = Bucket({STAGED: b"x"})
    sc = Scanner(b, {STAGED: Verdict.CLEAN})
    real = sc.scan
    sc.scan = lambda bucket, keys: [
        ScanResult(r.key, r.verdict) for r in real(bucket, keys)
    ]
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert out.clean_keys == [] and PROD not in b.objs
    assert "no ETag" in _events(alerts, "scan_not_bound")[0][2]["problem"]


def test_a_vanished_object_is_error_not_promoted(alerts):
    b = Bucket({STAGED: b"x"})
    sc = Scanner(b, {STAGED: Verdict.CLEAN}, during=lambda: b.objs.pop(STAGED))
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert out.clean_keys == [] and PROD not in b.objs


def test_an_infected_verdict_about_other_bytes_is_not_acted_on(alerts):
    """Replaced after the scan: the new object is not deleted/quarantined as the infected one."""
    b = Bucket({"unscanned/output/maps/files/v.jpg": b"virus"})
    k = "unscanned/output/maps/files/v.jpg"
    sc = Scanner(b, {k: Verdict.INFECTED}, during=lambda: b.objs.update({k: b"fine?"}))
    out = scan_staged_binaries(b, "b", [k], sc)
    assert b.objs[k] == b"fine?" and b.deletes == []
    assert out.quarantined_keys == [] and out.unscanned_keys == [k]


# --- M1: the upload gate ------------------------------------------------------------------------


def test_an_upload_replaced_after_the_scan_is_held_not_cleared_not_quarantined():
    b = Bucket({UPLOAD: b"scanned"})
    sc = Scanner(
        b, {UPLOAD: Verdict.CLEAN}, during=lambda: b.objs.update({UPLOAD: b"EVIL"})
    )
    out = scan_and_gate(b, "b", [UPLOAD], sc)
    assert out.clean_keys == [] and out.unscanned_keys == [UPLOAD]
    assert b.objs[UPLOAD] == b"EVIL" and "quarantine/" + UPLOAD not in b.objs
    assert not out.all_clear  # the caller does not advance it


def test_an_unchanged_upload_is_cleared():
    b = Bucket({UPLOAD: b"scanned"})
    out = scan_and_gate(b, "b", [UPLOAD], Scanner(b, {UPLOAD: Verdict.CLEAN}))
    assert out.clean_keys == [UPLOAD]


def test_an_infected_upload_is_quarantined_with_a_conditional_copy():
    b = Bucket({UPLOAD: b"virus"})
    out = scan_and_gate(b, "b", [UPLOAD], Scanner(b, {UPLOAD: Verdict.INFECTED}))
    assert out.quarantined_keys == [UPLOAD] and "quarantine/" + UPLOAD in b.objs
    assert b.copies[0][2] == Bucket.etag_of(b"virus")


# --- m4: unrequested and duplicate results ------------------------------------------------------


class Raw:
    def __init__(self, results):
        self.results = results

    def scan(self, bucket, keys):
        return self.results


def test_a_result_for_a_key_nobody_asked_about_is_ignored_and_counted(alerts):
    b = Bucket({STAGED: b"x", "unscanned/output/other.jpg": b"y"})
    extra = "unscanned/output/other.jpg"
    sc = Raw(
        [
            ScanResult(STAGED, Verdict.CLEAN, etag=Bucket.etag_of(b"x")),
            ScanResult(extra, Verdict.CLEAN, etag=Bucket.etag_of(b"y")),
        ]
    )
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert (
        out.clean_keys == [PROD]
        and extra in b.objs
        and "output/other.jpg" not in b.objs
    )
    assert _events(alerts, "unrequested_result")[0][2]["result_for"] == extra


@pytest.mark.parametrize(
    "order",
    [
        (Verdict.CLEAN, Verdict.INFECTED),
        (Verdict.INFECTED, Verdict.CLEAN),
        (Verdict.CLEAN, Verdict.ERROR, Verdict.INFECTED),
    ],
)
def test_duplicate_results_collapse_to_the_worst_verdict(order):
    etag = Bucket.etag_of(b"x")
    results = [ScanResult(STAGED, v, etag=etag) for v in order]
    got = av._one_result_per_key(results, [STAGED])
    assert [r.verdict for r in got] == [Verdict.INFECTED]


def test_error_outranks_clean_and_results_follow_the_request_order():
    got = av._one_result_per_key(
        [
            ScanResult("b", Verdict.CLEAN),
            ScanResult("a", Verdict.CLEAN),
            ScanResult("a", Verdict.ERROR),
        ],
        ["a", "b", "c"],
    )
    assert [(r.key, r.verdict) for r in got] == [
        ("a", Verdict.ERROR),
        ("b", Verdict.CLEAN),
        ("c", Verdict.ERROR),
    ]


def test_a_duplicate_clean_and_infected_is_not_promoted():
    b = Bucket({STAGED: b"x"})
    etag = Bucket.etag_of(b"x")
    sc = Raw(
        [
            ScanResult(STAGED, Verdict.CLEAN, etag=etag),
            ScanResult(STAGED, Verdict.INFECTED, etag=etag),
        ]
    )
    out = scan_staged_binaries(b, "b", [STAGED], sc)
    assert PROD not in b.objs and out.clean_keys == []


# --- M2: a file over ClamAV's limits is alerted ONCE -------------------------------------------


def _oversize_result(bucket, key, size=5_000_000_000):
    return ScanResult(
        key,
        Verdict.ERROR,
        detail=av.LIMITS_EXCEEDED,
        etag=Bucket.etag_of(bucket.objs[key]),
        size=size,
    )


def test_an_oversize_file_alerts_once_with_key_size_and_action(alerts):
    big = "unscanned/output/maps/files/big.tif"
    b = Bucket({big: b"x"})
    sc = Raw([_oversize_result(b, big)])
    for _ in range(3):  # three drains
        out = scan_staged_binaries(b, "b", [big], sc)
        assert (
            out.unscanned_keys == [big] and big in b.objs
        )  # never promoted, never deleted
    ((_, _, kw),) = _events(alerts, "file_too_large_to_scan")
    assert kw["key"] == big and kw["size"] == 5_000_000_000
    for must in (
        "AV_MAX_FILESIZE",
        "scan it offline",
        "delete the file",
        big,
        "5000000000",
    ):
        assert must in kw["note"]
    assert kw["escalate"] is True
    assert any(
        k.startswith(av.OVERSIZE_MARKERS) for k in b.objs
    )  # the once-only marker


def test_the_oversize_alert_repeats_for_a_replaced_file_of_the_same_name(alerts):
    big = "unscanned/output/maps/files/big.tif"
    b = Bucket({big: b"v1"})
    scan_staged_binaries(b, "b", [big], Raw([_oversize_result(b, big)]))
    b.objs[big] = b"v2"  # another file under the same key: other ETag, other marker
    av._MOVE_ALERTS.reset()
    scan_staged_binaries(b, "b", [big], Raw([_oversize_result(b, big)]))
    assert len(_events(alerts, "file_too_large_to_scan")) == 2


def test_an_oversize_upload_at_the_gate_is_alerted_too(alerts):
    b = Bucket({UPLOAD: b"x"})
    out = scan_and_gate(b, "b", [UPLOAD], Raw([_oversize_result(b, UPLOAD)]))
    assert out.unscanned_keys == [UPLOAD]  # fail-closed: not cleared
    assert _events(alerts, "file_too_large_to_scan")[0][2]["where"] == "upload gate"


def test_an_unwritable_oversize_marker_is_said_in_the_alert(alerts):
    big = "unscanned/output/maps/files/big.tif"
    b = Bucket({big: b"x"})
    real = b.put_object

    def put(Bucket, Key, **kw):
        if Key.startswith(av.OVERSIZE_MARKERS):
            raise _client_error("AccessDenied", "PutObject")
        real(Bucket=Bucket, Key=Key, **kw)

    b.put_object = put
    scan_staged_binaries(b, "b", [big], Raw([_oversize_result(b, big)]))
    assert (
        "marker could not be written"
        in _events(alerts, "file_too_large_to_scan")[0][2]["note"]
    )


# --- an oversize file that was alerted is held: no scanner task while its bytes are unchanged ---


BIG = "unscanned/output/maps/files/big.tif"


def _held_marker(bucket, key=BIG):
    return (
        f"{av.OVERSIZE_MARKERS}{key}.{av._etag(Bucket.etag_of(bucket.objs[key]))}.json"
    )


def _summary(alerts):
    return [a for a in alerts if a[1] == "drain_summary"][-1][2]


def test_a_marked_file_with_the_same_etag_is_not_sent_to_the_scanner(alerts):
    b = Bucket({BIG: b"x", STAGED: b"y"})
    b.objs[_held_marker(b)] = b"{}"
    sc = Scanner(b, {STAGED: Verdict.CLEAN})
    out = drain_unscanned(b, "b", sc)
    assert sc.requested == [[STAGED]]  # the held key never reaches the scanner
    assert BIG in b.objs and BIG not in out.unscanned_keys and out.clean_keys == [PROD]
    assert not b.copies or all(src != BIG for src, *_ in b.copies)  # never promoted
    assert out.held_oversize == 1
    assert _events(alerts, "file_too_large_to_scan") == []  # no repeated alert


def test_the_same_key_with_a_new_etag_is_scanned_again(alerts):
    b = Bucket({BIG: b"v1"})
    b.objs[_held_marker(b)] = b"{}"
    b.objs[BIG] = b"v2"  # replaced: the marker is for the old bytes
    sc = Scanner(b, {BIG: Verdict.CLEAN})
    out = drain_unscanned(b, "b", sc)
    assert sc.requested == [[BIG]] and out.held_oversize == 0
    assert out.clean_keys == ["output/maps/files/big.tif"]


def test_a_drain_where_every_file_is_held_launches_no_scanner(alerts):
    b = Bucket({BIG: b"x"})
    b.objs[_held_marker(b)] = b"{}"
    sc = Scanner(b, {BIG: Verdict.ERROR})
    out = drain_unscanned(b, "b", sc)
    assert sc.requested == []  # zero keys: no Fargate task
    assert out.held_oversize == 1 and out.unscanned_keys == [] and BIG in b.objs
    assert out.scanned is False


def test_the_drain_summary_counts_held_oversize_files(alerts):
    b = Bucket({BIG: b"x", STAGED: b"y"})
    b.objs[_held_marker(b)] = b"{}"
    drain_unscanned(b, "b", Scanner(b, {STAGED: Verdict.CLEAN}))
    fields = _summary(alerts)
    assert fields["held_oversize"] == 1 and fields["promoted"] == 1
    assert (
        _summary(alerts)
        and [a for a in alerts if a[1] == "drain_summary"][-1][0] == "ok"
    )


def test_an_unlistable_marker_prefix_scans_everything_and_says_so(alerts):
    b = Bucket({BIG: b"x"})
    b.objs[_held_marker(b)] = b"{}"
    real = b.get_paginator

    def pag(name):
        inner = real(name)

        class P:
            def paginate(self, Bucket, Prefix):
                if Prefix == av.OVERSIZE_MARKERS:
                    raise _client_error("AccessDenied", "ListObjectsV2")
                return inner.paginate(Bucket=Bucket, Prefix=Prefix)

        return P()

    b.get_paginator = pag
    sc = Scanner(b, {BIG: Verdict.ERROR})
    out = drain_unscanned(b, "b", sc)
    assert sc.requested == [[BIG]] and out.held_oversize == 0
    assert (
        "s3:ListBucket" in _events(alerts, "oversize_marker_list_failed")[0][2]["note"]
    )


def test_the_oversize_alert_tells_the_operator_how_to_release_or_remove_the_file(
    alerts,
):
    b = Bucket({BIG: b"x"})
    scan_staged_binaries(b, "b", [BIG], Raw([_oversize_result(b, BIG)]))
    note = _events(alerts, "file_too_large_to_scan")[0][2]["note"]
    for must in (
        "delete the marker",
        _held_marker(b),
        "held_oversize",
        "delete the file",
    ):
        assert must in note


# --- M5: a failed quarantine move blocks the upload (marker, no tag) and the drain retries -------


def _failed_quarantine(alerts_list=None):
    b = Bucket({UPLOAD: b"virus"})
    b.fail_copy_to = ("quarantine/",)
    out = scan_and_gate(b, "b", [UPLOAD], Scanner(b, {UPLOAD: Verdict.INFECTED}))
    return b, out


def test_a_failed_quarantine_writes_a_blocked_marker_with_the_etag_and_no_tag(alerts):
    b, out = _failed_quarantine()
    assert out.quarantined_keys == [UPLOAD] and out.infected_retry_keys == [UPLOAD]
    marker = json.loads(b.objs[av.blocked_marker(UPLOAD)])
    assert marker["key"] == UPLOAD and "av-infected" in marker["reason"]
    assert marker["etag"] == Bucket.etag_of(b"virus").strip('"')  # the blocked object
    assert not hasattr(
        b, "put_object_tagging"
    )  # nothing may tag: that wipes other tags
    (move,) = _events(alerts, "quarantine_move_failed")
    assert move[2]["escalate"] is True  # the one alert says it is still at its key
    assert "av=blocked" not in move[2]["note"] and "marker" in move[2]["note"]
    assert _events(alerts, "upload_blocked")[0][2]["blocked"] is True


def test_the_blocking_never_calls_a_tagging_api():
    class NoTags(Bucket):
        def __getattr__(self, name):
            assert "agging" not in name, name
            raise AttributeError(name)

    b = NoTags({UPLOAD: b"virus"})
    b.fail_copy_to = ("quarantine/",)
    scan_and_gate(b, "b", [UPLOAD], Scanner(b, {UPLOAD: Verdict.INFECTED}))
    assert av.refuse_blocked(b, "b", [UPLOAD]) == []
    drain_unscanned(b, "b", Scanner(b, {}))


def test_a_marker_that_cannot_be_written_is_alerted(alerts):
    b = Bucket({UPLOAD: b"virus"})
    b.fail_copy_to = ("quarantine/",)
    real = b.put_object

    def put(Bucket, Key, **kw):
        if Key.startswith(av.BLOCKED_MARKERS):
            raise _client_error("AccessDenied", "PutObject")
        return real(Bucket=Bucket, Key=Key, **kw)

    b.put_object = put
    scan_and_gate(b, "b", [UPLOAD], Scanner(b, {UPLOAD: Verdict.INFECTED}))
    ((_, _, kw),) = _events(alerts, "upload_block_marker_failed")
    assert "by hand" in kw["note"] and "will still process it" in kw["note"]
    assert _events(alerts, "upload_blocked")[0][0] == "error"


def test_refuse_blocked_drops_only_the_blocked_keys(alerts):
    b, _ = _failed_quarantine()
    b.objs["contentrepository/ok.pdf"] = b"y"
    got = av.refuse_blocked(
        b, "b", [UPLOAD, "contentrepository/ok.pdf", "contentrepository/gone.pdf"]
    )
    assert got == ["contentrepository/ok.pdf", "contentrepository/gone.pdf"]
    assert _events(alerts, "upload_refused")[0][2]["key"] == UPLOAD


def test_a_replacement_upload_with_another_etag_is_not_refused():
    b, _ = _failed_quarantine()
    b.objs[UPLOAD] = (
        b"a new, different upload"  # same key, another ETag: gated on its own event
    )
    assert av.refuse_blocked(b, "b", [UPLOAD]) == [UPLOAD]


def test_a_marker_without_an_etag_blocks_whatever_the_key_holds():
    b = Bucket({UPLOAD: b"x"})
    b.objs[av.blocked_marker(UPLOAD)] = b'{"key": "%s", "etag": ""}' % UPLOAD.encode()
    assert av.refuse_blocked(b, "b", [UPLOAD]) == []


def test_the_caller_s_listed_etag_is_used_without_a_head(alerts):
    b, _ = _failed_quarantine()
    b.head_error = (UPLOAD, "500")  # a HEAD would fail: the listing's ETag is enough
    etag = Bucket.etag_of(b"virus")
    assert av.refuse_blocked(b, "b", [UPLOAD], {UPLOAD: etag}) == []
    assert av.blocked_keys(b, "b", {UPLOAD: "other"}) == set()


def test_an_unreadable_marker_listing_raises_and_says_which_permission(alerts):
    """Not []: an empty list reads as "nothing to do" and the caller would ack its work."""
    b = Bucket({UPLOAD: b"x"})
    b.get_paginator = mock.Mock(
        side_effect=_client_error("AccessDenied", "ListObjectsV2")
    )
    with pytest.raises(av.BlockedCheckFailed):
        av.refuse_blocked(
            b,
            "b",
            [UPLOAD, "contentrepository/o.pdf"],
            then="the SQS record is retried",
        )
    ((_, _, kw),) = _events(alerts, "blocked_check_failed")
    assert "s3:ListBucket" in kw["note"] and kw["count"] == 2
    assert "the SQS record is retried" in kw["note"]
    assert "re-upload" not in kw["note"]  # nothing was dropped: no re-upload is needed


def test_an_unreadable_marker_body_raises_too(alerts):
    b, _ = _failed_quarantine()
    real = b.get_object

    def get(Bucket, Key, **kw):
        if Key.startswith(av.BLOCKED_MARKERS):
            raise _client_error("AccessDenied", "GetObject")
        return real(Bucket=Bucket, Key=Key, **kw)

    b.get_object = get
    with pytest.raises(av.BlockedCheckFailed):
        av.refuse_blocked(b, "b", [UPLOAD])
    assert _events(alerts, "blocked_check_failed")


def test_the_drain_retries_a_blocked_upload_and_clears_its_marker(alerts):
    b, _ = _failed_quarantine()
    b.fail_copy_to = ()  # the permission is fixed
    drain_unscanned(b, "b", Scanner(b, {}))
    assert UPLOAD not in b.objs and b.objs["quarantine/" + UPLOAD] == b"virus"
    assert av.blocked_marker(UPLOAD) not in b.objs
    assert _events(alerts, "blocked_quarantined")[0][2]["key"] == UPLOAD
    # the retry passes the marker's ETag: the copy is conditional on the blocked object
    assert b.copies[-1][2] == Bucket.etag_of(b"virus")


def test_a_retry_that_keeps_failing_stays_blocked_without_a_new_alert(alerts):
    b, _ = _failed_quarantine()
    before = len(_events(alerts, "quarantine_move_failed"))
    drain_unscanned(b, "b", Scanner(b, {}))
    assert UPLOAD in b.objs and av.blocked_marker(UPLOAD) in b.objs
    assert av.refuse_blocked(b, "b", [UPLOAD]) == []  # still blocked
    failed = _events(alerts, "quarantine_move_failed")[before:]
    assert [a[2]["escalate"] for a in failed] == [False]  # logged, not re-alerted
    assert _events(alerts, "blocked_retry")[0][0] == "warn"


def test_a_blocked_upload_that_is_gone_or_replaced_just_drops_its_marker(alerts):
    b, _ = _failed_quarantine()
    b.objs[UPLOAD] = b"a new upload"  # replaced: another ETag
    drain_unscanned(b, "b", Scanner(b, {}))
    assert av.blocked_marker(UPLOAD) not in b.objs and b.objs[UPLOAD] == b"a new upload"
    assert "quarantine/" + UPLOAD not in b.objs  # the replacement is NOT quarantined
    assert _events(alerts, "blocked_cleared")[0][2]["state"] == "replaced"
    # and a marker whose file is gone
    b.put_object("b", av.blocked_marker("contentrepository/none.pdf"), Body=b"{}")
    drain_unscanned(b, "b", Scanner(b, {}))
    assert av.blocked_marker("contentrepository/none.pdf") not in b.objs


def test_a_replacement_during_the_retry_blocks_nothing_and_drops_the_marker(alerts):
    """code minor 3: an ObjectChanged inside ``_quarantine`` must not block the replacement."""
    b, _ = _failed_quarantine()
    b.fail_copy_to = ()
    b.on_copy = lambda src: b.objs.__setitem__(UPLOAD, b"replaced just now")
    drain_unscanned(b, "b", Scanner(b, {}))
    assert b.objs[UPLOAD] == b"replaced just now"
    assert av.blocked_marker(UPLOAD) not in b.objs
    assert av.refuse_blocked(b, "b", [UPLOAD]) == [UPLOAD]


def test_an_object_changed_failure_at_the_gate_blocks_nothing(alerts):
    b = Bucket({UPLOAD: b"virus"})
    sc = Scanner(b, {UPLOAD: Verdict.INFECTED})
    b.on_copy = lambda src: b.objs.__setitem__(UPLOAD, b"replaced")
    scan_and_gate(b, "b", [UPLOAD], sc)
    assert av.blocked_marker(UPLOAD) not in b.objs  # the replacement is not blocked


def test_a_marker_list_failure_is_alerted_and_does_not_stop_the_drain(alerts):
    b = Bucket({STAGED: b"x"})
    real = b.get_paginator

    def paginator(name):
        class P:
            def paginate(self, Bucket, Prefix):
                if Prefix == av.BLOCKED_MARKERS:
                    raise _client_error("AccessDenied", "ListObjectsV2")
                return real(name).paginate(Bucket=Bucket, Prefix=Prefix)

        return P()

    b.get_paginator = paginator
    out = drain_unscanned(b, "b", Scanner(b, {STAGED: Verdict.CLEAN}))
    assert out.clean_keys == [PROD]
    assert "s3:ListBucket" in _events(alerts, "blocked_list_failed")[0][2]["note"]


# --- the trigger refuses a blocked key; the text gate -----------------------------------------


def _blocked_bucket():
    b = Bucket(
        {"contentrepository/a/bad.pdf": b"x", "contentrepository/a/ok.pdf": b"y"}
    )
    b.objs[av.blocked_marker("contentrepository/a/bad.pdf")] = json.dumps(
        {"key": "contentrepository/a/bad.pdf", "etag": Bucket.etag_of(b"x")}
    ).encode()
    return b


def test_the_trigger_never_processes_a_blocked_upload(monkeypatch):
    from lambda_handlers import trigger_handler as th

    b = _blocked_bucket()
    sent = []
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "_av_gate", lambda o, c, v, f=(), d=None: (o, c, v))
    monkeypatch.setattr(th, "_av_gate_text", lambda p, d=None: p)
    monkeypatch.setattr(th, "_submit_ocr_batch", lambda keys: sent.append(list(keys)))
    th._handle_content_topic(
        ["contentrepository/a/bad.pdf", "contentrepository/a/ok.pdf"]
    )
    assert sent == [["contentrepository/a/ok.pdf"]]


def test_a_batch_of_only_blocked_uploads_does_nothing(monkeypatch):
    from lambda_handlers import trigger_handler as th

    b = _blocked_bucket()
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    gate = mock.Mock()
    monkeypatch.setattr(th, "_av_gate", gate)
    th._handle_content_topic(["contentrepository/a/bad.pdf"])
    gate.assert_not_called()


def test_the_text_gate_scans_a_renamed_binary_and_passes_real_text(monkeypatch):
    from lambda_handlers import trigger_handler as th

    b = Bucket(
        {
            "contentrepository/a/real.md": b"# hello\n",
            "contentrepository/a/fake.txt": b"MZ\x90\x00",
        }
    )
    sc = Scanner(b, {"contentrepository/a/fake.txt": Verdict.INFECTED})
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    monkeypatch.setattr(th, "_make_av_scanner", lambda *a: sc)
    monkeypatch.setattr(th, "_add_av_totals", lambda *a, **k: None)
    monkeypatch.setattr(th, "_say_drain_left", lambda *a, **k: None)
    got = th._av_gate_text(
        ["contentrepository/a/real.md", "contentrepository/a/fake.txt"]
    )
    assert got == ["contentrepository/a/real.md"]
    assert sc.requested == [["contentrepository/a/fake.txt"]]  # only the renamed binary


def test_the_text_gate_alerts_and_raises_on_a_gate_error_without_touching_the_upload(
    monkeypatch, alerts
):
    from lambda_handlers import trigger_handler as th

    b = Bucket({"contentrepository/a/x.txt": b"hello"})
    before = dict(b.objs)
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(
        th, "observe_error", lambda s, e, **k: alerts.append(("error", e, k))
    )
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    monkeypatch.setattr(th, "_av_run_gate", mock.Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):  # the SQS record is retried
        th._av_gate_text(["contentrepository/a/x.txt"])
    ((_, _, kw),) = _events(alerts, "gate_failed")  # said, actionably
    assert kw["count"] == 1 and "trigger-dlq-not-empty" in kw["note"]
    assert kw["keys"] == "contentrepository/a/x.txt"
    assert b.objs == before  # not moved, quarantined, marked or deleted


def test_the_text_gate_is_off_with_the_gate_disabled(monkeypatch):
    from lambda_handlers import trigger_handler as th

    monkeypatch.setattr(th, "AV_SCAN_ENABLED", False)
    assert th._av_gate_text(["k.txt"]) == ["k.txt"]


def test_outcome_type_still_merges_the_new_counts():
    agg = AvOutcome()
    agg.merge(AvOutcome(unscanned_keys=["a"]))
    assert agg.unscanned_keys == ["a"]


def test_a_promotion_is_a_plain_copy_with_no_stamp_and_no_metadata_replacement():
    """Owner 2026-12-17: no figure exemption, so no promotion stamp: the copy passes neither
    ``MetadataDirective`` nor ``Metadata`` (S3's default COPY keeps ContentType, ContentDisposition,
    ContentEncoding, CacheControl and user metadata)."""
    key = "unscanned/output/maps/files/a.jpg"
    b = Bucket({key: b"y"})
    assert av._move_key(
        b, "b", key, "output/maps/files/a.jpg", expected_etag=b.etag_of(b"y")
    )
    assert b.copy_extras["output/maps/files/a.jpg"] == {}
    assert not hasattr(av, "promotion_metadata")
