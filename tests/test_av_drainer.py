"""Model-A drainer: drain the unscanned/ queue in bounded SEQUENTIAL chunks, single-drainer (S3
lock), keys-after-snapshot wait for next cycle. Owner contract 2026-11-02."""

import time
import pytest
from botocore.exceptions import ClientError

import src.ingestion.av_scan as av
from src.ingestion.av_scan import drain_unscanned, ScanResult, Verdict


class _Dt:
    def __init__(self, ts):
        self.ts = ts

    def timestamp(self):
        return self.ts


class FakeS3:
    def __init__(self, n_clean=7, lock_ts=None):
        self.objs = {}
        for i in range(n_clean):
            self.objs[f"unscanned/output/maps/files/m{i}.jpg"] = b"x"
        self.objs["unscanned/output/maps/files/virus.jpg"] = b"x"
        self.objs["unscanned/.keep"] = b""
        self.lock_ts = lock_ts
        if lock_ts is not None:
            self.objs["unscanned/.scan-lock"] = b"old"

    @staticmethod
    def _etag(body):
        return '"%x"' % hash(body)

    def _lock_ts(self, key):
        return _Dt(self.lock_ts if self.lock_ts is not None else time.time())

    def get_object(self, **k):
        return {
            "ETag": self._etag(self.objs[k["Key"]]),
            "LastModified": self._lock_ts(k["Key"]),
        }

    def head_bucket(self, **k):
        pass

    def put_object(self, **k):
        cur = self.objs.get(k["Key"])
        if (k.get("IfNoneMatch") == "*" and cur is not None) or (
            "IfMatch" in k and k["IfMatch"] != self._etag(cur)
        ):
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objs[k["Key"]] = k.get("Body", b"")
        if k["Key"].endswith(".scan-lock"):
            self.lock_ts = None  # a rewritten lock is fresh
        return {"ETag": self._etag(self.objs[k["Key"]])}

    def copy_object(self, **k):
        self.objs[k["Key"]] = self.objs[k["CopySource"]["Key"]]

    def delete_object(self, **k):
        self.objs.pop(k["Key"], None)

    def head_object(self, **k):
        if k["Key"] in self.objs:
            return {
                "ContentLength": len(self.objs[k["Key"]]),
                "ETag": self._etag(self.objs[k["Key"]]),
            }
        raise RuntimeError("no key")

    def get_paginator(self, name):
        objs = self.objs

        class P:
            def paginate(self, Bucket, Prefix):
                yield {
                    "Contents": [{"Key": k} for k in list(objs) if k.startswith(Prefix)]
                }

        return P()


class Sc:
    def scan(self, b, keys):
        return [
            ScanResult(
                k,
                Verdict.INFECTED if "virus" in k else Verdict.CLEAN,
                signature="X" if "virus" in k else "",
                etag=FakeS3._etag(b"x"),  # what every object of the fake has
            )
            for k in keys
        ]


@pytest.fixture(autouse=True)
def _noop_alert(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "m")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)


def test_full_drain_chunked():
    s3 = FakeS3()
    out = drain_unscanned(s3, "b", Sc(), chunk_size=3)  # 8 files -> 3 chunks
    assert len(out.clean_keys) == 7 and len(out.quarantined_keys) == 1
    assert "output/maps/files/m0.jpg" in s3.objs  # promoted
    # a pipeline-fetched infected file is deleted (owner 2026-11-23), its marker left
    assert "unscanned/output/maps/files/virus.jpg" not in s3.objs
    assert "quarantine/output/maps/files/virus.jpg" not in s3.objs
    assert "av-scan/infected/output/maps/files/virus.jpg.json" in s3.objs
    assert "unscanned/.keep" in s3.objs  # excluded, not dispositioned
    assert "unscanned/.scan-lock" not in s3.objs  # lock released


def test_fresh_lock_skips():
    s3 = FakeS3(lock_ts=time.time())
    out = drain_unscanned(s3, "b", Sc())
    assert out.clean_keys == [] and "output/maps/files/m0.jpg" not in s3.objs


def test_stale_lock_reclaimed():
    s3 = FakeS3(lock_ts=time.time() - 3600)  # > TTL
    out = drain_unscanned(s3, "b", Sc(), chunk_size=10)
    assert len(out.clean_keys) == 7


def test_empty_queue():
    s3 = FakeS3(n_clean=0)
    s3.objs = {"unscanned/.keep": b""}  # only the marker
    out = drain_unscanned(s3, "b", Sc())
    assert out.clean_keys == [] and out.quarantined_keys == []


def test_chunk_size_zero_clamps_not_silent():
    # a mis-wired chunk_size<1 must NOT silently skip everything (prior half-applied guard bug):
    # step clamps to 1, all files still dispositioned.
    for cs in (0, -3):
        s3 = FakeS3()
        out = drain_unscanned(s3, "b", Sc(), chunk_size=cs)
        assert len(out.clean_keys) == 7 and len(out.quarantined_keys) == 1
