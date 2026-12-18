"""``scripts/av_release.py``: an operator releases a quarantined-unscannable file, or a held large
clean file, after scanning it offline. Dry run by default; a verified copy before the quarantine
copy is removed; an audit record under av-scan/released/; no record is ever deleted; the gate lets
exactly the released bytes through.
"""

import json
import os

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from scripts import av_release as rel
from src.ingestion.av_scan import Verdict, scan_and_gate
from tests.test_av_scan_integrity import Bucket, _client_error

KEY = "contentrepository/user-x/book.pdf"
Q = f"quarantine/{KEY}"
WHO, WHY = "arn:aws:iam::123456789012:role/dev-operator", "scanned offline: clean"
NOTE = "ops@example.org"


def _reason(key):
    """The quarantine-reason record the trigger writes (``av_scan._write_quarantine_reason``)."""
    return av.quarantine_reason_marker(key)


def _reason_body(category, etag="", at=0.0, qv=""):
    """``qv``: the ``quarantine_version_id`` the trigger records (the quarantine copy's VersionId)."""
    return json.dumps(
        {"category": category, "etag": etag, "at": at, "quarantine_version_id": qv}
    ).encode()


class VBucket(Bucket):
    """A versioned bucket: every write of a key is a new VersionId (``v<n>``), reported by HEAD."""

    def __init__(self, objs=None, category="av-unscannable"):
        super().__init__(objs)
        self.n = 0
        for k in self.objs:
            self._bump(k)
        # every quarantined key has its reason record, as ``av_scan._quarantine`` writes it
        for k in [k for k in self.objs if k.startswith("quarantine/")]:
            if category:
                # as the trigger writes it: bound to the quarantined object's ETag and VersionId
                self.objs[_reason(k[len("quarantine/") :])] = _reason_body(
                    category, etag=self.etag_of(self.objs[k]), qv=self.versions[k]
                )
                self._bump(_reason(k[len("quarantine/") :]))

    def _bump(self, key):
        self.n += 1
        self.versions[key] = f"v{self.n}"

    def replace(self, key, body):
        """A new object under ``key``; a re-quarantined file gets a fresh reason record."""
        self.objs[key] = body
        self._bump(key)
        reason = _reason(key[len("quarantine/") :])
        if key.startswith("quarantine/") and reason in self.objs:
            category = json.loads(self.objs[reason])["category"]
            self.objs[reason] = _reason_body(
                category, etag=self.etag_of(body), qv=self.versions[key]
            )

    def put_object(self, Bucket, Key, Body=b"", **kw):
        out = super().put_object(Bucket, Key, Body, **kw)
        self._bump(Key)
        return out

    def copy_object(self, Bucket, CopySource, Key, CopySourceIfMatch=None, **extra):
        want = CopySource.get("VersionId")
        if want and want != self.versions.get(CopySource["Key"]):
            raise _client_error("NoSuchVersion", "CopyObject")
        super().copy_object(Bucket, CopySource, Key, CopySourceIfMatch, **extra)
        self._bump(Key)
        return {"VersionId": self.versions[Key]}  # S3 answers the copy's VersionId

    def delete_object(self, Bucket, Key, IfMatch=None):
        super().delete_object(Bucket, Key, IfMatch)
        self.versions.pop(Key, None)


def _vid(b, key):
    return b.versions[key]


class Boom:
    def scan(self, bucket, keys):
        raise AssertionError("the gate must not scan a released object")


class Dead:
    def scan(self, bucket, keys):
        return [av.ScanResult(k, Verdict.ERROR, detail=av.SCAN_BUDGET) for k in keys]


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    seen = []
    monkeypatch.setattr(
        rel, "observe_alert", lambda s, e, **k: seen.append((e, k)) or True
    )
    monkeypatch.setattr(rel, "observe", lambda s, e, **k: seen.append((e, k)))
    monkeypatch.setattr(rel, "observe_error", lambda s, e, **k: seen.append((e, k)))
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    return seen


def _record(b):
    return json.loads(b.objs[av.released_marker(KEY)])


def _apply(b, **kw):
    """Release the quarantined KEY, naming the VersionId the dry run showed."""
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    return rel.release_quarantined(
        b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True, **kw
    )


def test_a_dry_run_writes_and_moves_nothing_and_prints_etag_version_and_size(_quiet):
    b = VBucket({Q: b"doc"})
    out = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    assert out["applied"] is False and out["to"] == KEY
    assert out["etag"] == Bucket.etag_of(b"doc") and out["size"] == 3
    assert out["version_id"] == _vid(b, Q)
    assert set(b.objs) == {Q, _reason(KEY)}
    assert b.deletes == [] and b.copies == [] and _quiet == []


def test_apply_copies_back_verifies_then_removes_only_the_quarantine_copy(_quiet):
    b = VBucket({Q: b"doc"})
    src_version = _vid(b, Q)
    out = _apply(b, who_note=NOTE)
    assert out["applied"] is True and out["released_version_id"] == _vid(b, KEY)
    assert b.objs[KEY] == b"doc" and Q not in b.objs
    assert b.copy_extras[KEY]["IfNoneMatch"] == "*"  # never overwrites
    assert b.copies[0][2] == Bucket.etag_of(b"doc")  # only the inspected object
    assert b.copies[0][3] == src_version  # exactly the inspected VERSION
    assert b.deletes == [(Q, Bucket.etag_of(b"doc"))]  # IfMatch its ETag, nothing else
    rec = _record(b)
    assert rec["who"] == WHO and rec["who_note"] == NOTE and rec["why"] == WHY
    assert rec["at"] > 0 and rec["at_utc"]
    assert (
        rec["version_ids"] == [_vid(b, KEY)]
        and rec["scanned_version_id"] == src_version
    )
    assert Bucket.etag_of(b"doc").strip('"') in rec["etags"]
    assert [
        k for e, k in _quiet if e == "released" and k["who"] == WHO
    ]  # caller ARN alerted


def test_the_record_is_written_before_the_copy_so_a_failed_copy_leaves_a_trace():
    b = VBucket({Q: b"doc"})
    order = []
    real_put, real_copy = b.put_object, b.copy_object
    b.put_object = lambda **k: order.append("record") or real_put(**k)
    b.copy_object = lambda **k: order.append("copy") or real_copy(**k)
    _apply(b)
    assert order[0] == "record" and "copy" in order
    assert order.count("record") == 2  # again once the copy's VersionId is known


def test_a_failed_copy_leaves_the_quarantine_copy_alone():
    b = VBucket({Q: b"doc"})
    b.fail_copy_to = ("contentrepository/",)
    with pytest.raises(rel.ReleaseError):
        _apply(b)
    assert Q in b.objs and KEY not in b.objs and b.deletes == []
    assert _record(b)["version_ids"] == []  # nothing is released by the first record


def test_an_existing_production_object_is_never_overwritten():
    b = VBucket({Q: b"doc", KEY: b"newer upload"})
    with pytest.raises(rel.ReleaseError, match="already exists"):
        rel.release_quarantined(
            b, "b", KEY, who=WHO, why=WHY, version_id="x", apply=True
        )
    assert b.objs[KEY] == b"newer upload" and Q in b.objs


def test_a_production_object_that_appears_during_the_copy_is_not_overwritten():
    b = VBucket({Q: b"doc"})
    b.on_copy = lambda src: b.objs.__setitem__(KEY, b"raced in")
    with pytest.raises(rel.ReleaseError):
        _apply(b)
    assert b.objs[KEY] == b"raced in" and Q in b.objs and b.deletes == []


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "/abs/x.pdf",
        "a/../b.pdf",
        "quarantine/",
        "contentrepository/a\nb.pdf",  # a control character
        "contentrepository/a\x00b.pdf",
        "output/photos/x.png",  # not an upload
        "unscanned/x.pdf",
    ],
)
def test_an_unsafe_key_is_refused(bad):
    with pytest.raises(rel.ReleaseError):
        rel.release_quarantined(
            VBucket(), "b", bad, who=WHO, why=WHY, version_id="v", apply=True
        )
    with pytest.raises(rel.ReleaseError):
        rel.release_held(
            VBucket(), "b", bad, who=WHO, why=WHY, version_id="v", apply=True
        )


def test_a_missing_quarantine_copy_is_refused():
    with pytest.raises(rel.ReleaseError, match="does not exist"):
        rel.release_quarantined(VBucket(), "b", KEY, who=WHO, why=WHY)


def test_the_key_may_be_given_with_its_quarantine_prefix():
    b = VBucket({Q: b"doc"})
    rel.release_quarantined(
        b, "b", Q, who=WHO, why=WHY, version_id=_vid(b, Q), apply=True
    )
    assert KEY in b.objs


def test_apply_without_a_version_id_is_refused_for_both_commands():
    b = VBucket({Q: b"doc", KEY + "2": b"x", av.held_marker(KEY + "2"): b"{}"})
    with pytest.raises(rel.ReleaseError, match="--version-id is required"):
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY, apply=True)
    with pytest.raises(rel.ReleaseError, match="--version-id is required"):
        rel.release_held(b, "b", KEY + "2", who=WHO, why=WHY, apply=True)
    assert KEY not in b.objs and av.released_marker(KEY) not in b.objs


def test_an_object_replaced_between_the_dry_run_and_the_apply_is_refused():
    b = VBucket({Q: b"doc"})
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    b.replace(Q, b"swapped after the offline scan")
    with pytest.raises(rel.ReleaseError, match="replaced since the dry run"):
        rel.release_quarantined(
            b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
        )
    assert (
        KEY not in b.objs and av.released_marker(KEY) not in b.objs and b.deletes == []
    )
    # the same for a held upload
    h = VBucket({KEY: b"big", av.held_marker(KEY): b"{}"})
    dry = rel.release_held(h, "b", KEY, who=WHO, why=WHY)
    h.replace(KEY, b"other bytes")
    with pytest.raises(rel.ReleaseError, match="replaced since the dry run"):
        rel.release_held(
            h, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
        )
    assert av.released_marker(KEY) not in h.objs


def test_an_unversioned_object_cannot_be_released():
    b = Bucket({Q: b"doc"})  # HEAD reports no VersionId
    with pytest.raises(rel.ReleaseError, match="no VersionId"):
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)


def test_apply_without_a_caller_identity_is_refused():
    b = VBucket({Q: b"doc"})
    with pytest.raises(rel.ReleaseError, match="identity"):
        rel.release_quarantined(b, "b", KEY, why=WHY, version_id=_vid(b, Q), apply=True)


def test_the_gate_lets_the_released_version_through_without_a_scan():
    b = VBucket({Q: b"doc"})
    _apply(b)
    out = scan_and_gate(b, "b", [KEY], Boom())
    assert out.clean_keys == [KEY] and out.unscanned_keys == []


def test_a_replaced_upload_is_scanned_again():
    b = VBucket({Q: b"doc"})
    _apply(b)
    b.replace(KEY, b"different bytes")
    out = scan_and_gate(b, "b", [KEY], Dead())
    assert out.clean_keys == [] and av.held_marker(KEY) in b.objs


def test_the_same_bytes_uploaded_again_are_a_new_version_and_are_scanned_again():
    """The release is bound to the VersionId, not just the ETag: an identical re-upload is another
    object (a record needs no expiry)."""
    b = VBucket({Q: b"doc"})
    _apply(b)
    b.replace(KEY, b"doc")  # same ETag, new VersionId
    out = scan_and_gate(b, "b", [KEY], Dead())
    assert out.clean_keys == [] and av.held_marker(KEY) in b.objs


def test_a_second_release_keeps_the_first_in_the_history():
    b = VBucket({KEY: b"doc", av.held_marker(KEY): b"{}"})
    rel.release_held(
        b, "b", KEY, who="first", why="one", version_id=_vid(b, KEY), apply=True
    )
    first = _vid(b, KEY)
    b.replace(KEY, b"new bytes")
    rel.release_held(
        b, "b", KEY, who="second", why="two", version_id=_vid(b, KEY), apply=True
    )
    rec = _record(b)
    assert rec["who"] == "second" and [h["who"] for h in rec["history"]] == ["first"]
    assert (
        len(rec["etags"]) == 2
        and first in rec["version_ids"]
        and len(rec["version_ids"]) == 2
    )
    assert b.deletes == []  # no record deleted


def test_a_release_history_does_not_release_a_later_reupload():
    """The record keeps every released VersionId; an object of none of them is scanned."""
    b = VBucket({KEY: b"doc", av.held_marker(KEY): b"{}"})
    rel.release_held(
        b, "b", KEY, who="first", why="one", version_id=_vid(b, KEY), apply=True
    )
    assert av.operator_released(b, "b", [KEY]) == {KEY}
    b.replace(KEY, b"re-upload")
    assert av.operator_released(b, "b", [KEY]) == set()
    b.replace(KEY, b"doc")  # the released bytes again, but a new version
    assert av.operator_released(b, "b", [KEY]) == set()


def test_releasing_a_held_file_lets_the_next_drain_pass_it_and_settles_its_marker():
    b = VBucket({KEY: b"big clean file"})
    av.hold_for_retry(b, "b", [KEY], av.SCAN_BUDGET)
    dry = rel.release_held(b, "b", KEY, who=WHO, why=WHY)
    assert dry["applied"] is False and av.released_marker(KEY) not in b.objs
    rel.release_held(
        b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
    )
    assert (
        av.held_marker(KEY) in b.objs
    )  # the retry trigger stays until the gate settles it
    out = scan_and_gate(b, "b", [KEY], Boom())  # the drain's retry
    assert out.clean_keys == [KEY]
    assert av.held_marker(KEY) not in b.objs  # settled
    assert av.released_marker(KEY) in b.objs  # the audit record stays


def test_a_key_that_is_not_held_is_refused():
    b = VBucket({KEY: b"doc"})
    with pytest.raises(rel.ReleaseError, match="not held"):
        rel.release_held(b, "b", KEY, who=WHO, why=WHY)


def test_a_failed_listing_of_releases_scans_as_before(monkeypatch):
    b = VBucket({KEY: b"doc", av.held_marker(KEY): b"{}"})
    rel.release_held(b, "b", KEY, who=WHO, why=WHY, version_id=_vid(b, KEY), apply=True)
    assert av.operator_released(b, "b", [KEY]) == {KEY}
    monkeypatch.setattr(
        b, "get_paginator", lambda n: (_ for _ in ()).throw(OSError("denied"))
    )
    assert av.operator_released(b, "b", [KEY]) == set()


@pytest.mark.parametrize(
    "body", [b"not json", b"[1, 2]", b'{"version_ids": 5, "etags": 7}']
)
def test_a_corrupt_release_record_releases_nothing_and_says_how_to_fix_it(
    monkeypatch, body
):
    b = VBucket({KEY: b"doc", av.released_marker(KEY): body})
    warned = []
    monkeypatch.setattr(av, "observe_warn", lambda s, e, **k: warned.append((e, k)))
    assert av.operator_released(b, "b", [KEY]) == set()
    if (
        body != b"[1, 2]"
    ):  # a list is read as "{}": a record that releases nothing, no warning
        assert [e for e, _ in warned] == ["released_record_unreadable"]
        assert (
            "scripts/av_release.py" in warned[0][1]["note"]
            and KEY in warned[0][1]["note"]
        )


def test_a_legacy_record_without_a_version_releases_nothing():
    b = VBucket({KEY: b"doc"})
    legacy = {"etags": [Bucket.etag_of(b"doc").strip('"')], "who": "x"}
    b.objs[av.released_marker(KEY)] = json.dumps(legacy).encode()
    assert av.operator_released(b, "b", [KEY]) == set()


# --- a removal of the quarantine copy that fails after the verified copy -----------------------------


def test_a_failed_removal_says_what_is_left_and_a_rerun_finishes(_quiet):
    b = VBucket({Q: b"doc"})
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    real = b.delete_object
    b.delete_object = lambda **k: (_ for _ in ()).throw(
        _client_error("AccessDenied", "DeleteObject")
    )
    with pytest.raises(rel.ReleaseError) as e:
        rel.release_quarantined(
            b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
        )
    msg = str(e.value)
    assert KEY in msg and _vid(b, KEY) in msg and Q in msg and "NOT removed" in msg
    assert "run the same command again" in msg
    assert [k["key"] for ev, k in _quiet if ev == "release_incomplete"] == [KEY]
    assert Q in b.objs and KEY in b.objs and _record(b)["version_ids"] == [_vid(b, KEY)]
    # the rerun: the production copy is the recorded one, so it only finishes
    b.delete_object = real
    out = rel.release_quarantined(
        b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
    )
    assert out["applied"] is True and Q not in b.objs and b.objs[KEY] == b"doc"
    assert len(b.copies) == 1  # nothing was copied twice
    assert _record(b)["version_ids"] == [_vid(b, KEY)]


def test_the_dry_run_of_a_leftover_says_it_would_only_finish():
    b = VBucket({Q: b"doc"})
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    b.delete_object = lambda **k: (_ for _ in ()).throw(
        _client_error("500", "DeleteObject")
    )
    with pytest.raises(rel.ReleaseError):
        rel.release_quarantined(
            b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
        )
    again = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    assert again["action"].startswith("finish-release") and again["applied"] is False


def test_a_production_object_of_other_bytes_is_not_taken_for_a_leftover():
    b = VBucket({Q: b"doc"})
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    b.delete_object = lambda **k: (_ for _ in ()).throw(
        _client_error("500", "DeleteObject")
    )
    with pytest.raises(rel.ReleaseError):
        rel.release_quarantined(
            b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
        )
    b.replace(KEY, b"someone else's upload")
    b.delete_object = Bucket.delete_object.__get__(b)
    with pytest.raises(rel.ReleaseError, match="already exists"):
        rel.release_quarantined(
            b, "b", KEY, who=WHO, why=WHY, version_id=dry["version_id"], apply=True
        )
    assert Q in b.objs and b.objs[KEY] == b"someone else's upload"


# --- the record write races with a delete (real botocore error shapes) -------------------------------


@pytest.mark.parametrize("code", ["NoSuchKey", "404"])
def test_a_record_deleted_between_the_read_and_the_conditional_put_is_a_lost_race(code):
    """C-D1: S3 answers an ``IfMatch`` put of a vanished object 404/NoSuchKey: re-read, create."""
    b = VBucket({KEY: b"doc", av.held_marker(KEY): b"{}"})
    rel.release_held(
        b, "b", KEY, who="first", why="one", version_id=_vid(b, KEY), apply=True
    )
    marker = av.released_marker(KEY)
    real_put, state = b.put_object, {"raced": False}

    def put(Bucket, Key, Body=b"", **kw):
        if Key == marker and kw.get("IfMatch") and not state["raced"]:
            state["raced"] = True
            b.objs.pop(marker)  # deleted between the read and this put
            raise _client_error(code, "PutObject")
        return real_put(Bucket=Bucket, Key=Key, Body=Body, **kw)

    b.put_object = put
    rel.release_held(
        b, "b", KEY, who="second", why="two", version_id=_vid(b, KEY), apply=True
    )
    assert state["raced"] and json.loads(b.objs[marker])["who"] == "second"


def test_the_cli_is_a_dry_run_unless_applied_and_records_the_callers_arn(capsys):
    b = VBucket({Q: b"doc"})

    class Sts:
        def get_caller_identity(self):
            return {"Arn": WHO}

    argv = ["quarantine", KEY, "--who", NOTE, "--why", WHY]
    assert rel.main(argv, s3=b, bucket="b", sts=Sts()) == 0
    out = capsys.readouterr().out
    assert Q in b.objs and KEY not in b.objs and "dry run" in out and _vid(b, Q) in out
    assert (
        rel.main(argv + ["--apply"], s3=b, bucket="b", sts=Sts()) == 1
    )  # no --version-id
    assert "--version-id is required" in capsys.readouterr().err
    assert (
        rel.main(
            argv + ["--apply", "--version-id", _vid(b, Q)], s3=b, bucket="b", sts=Sts()
        )
        == 0
    )
    assert KEY in b.objs and Q not in b.objs
    rec = _record(b)
    assert (
        rec["who"] == WHO and rec["who_note"] == NOTE
    )  # the ARN, with the typed text beside it


def test_the_cli_needs_why_and_reports_a_refusal(capsys):
    with pytest.raises(SystemExit):
        rel.main(["quarantine", KEY], s3=VBucket(), bucket="b")
    assert rel.main(["quarantine", KEY, "--why", "b"], VBucket(), "b") == 1
    assert "does not exist" in capsys.readouterr().err
