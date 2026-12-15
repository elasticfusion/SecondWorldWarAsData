"""A round over one xAI batch file's limit is SPLIT into several batches, never failed.

2026-12-08: a Phase 2 round of 1,592 requests (209,933,901 bytes of JSONL, portrait images as
base64) was cancelled by xAI ("File exceeds maximum size of 200 MB") and the run failed. The cap
was 512 MiB. Now ``BatchCollector.split`` cuts the round into parts under the cap and
``GrokClient.submit_batch`` runs each part as a complete batch of its own, one after the other.
"""

import json
import logging
from unittest import mock

import pytest

from src.utils import batch_api as ba
from src.utils.batch_api import (
    DEFAULT_BATCH_MAX_BYTES,
    XAI_FILE_LIMIT_BYTES,
    BatchCollector,
    BatchRequest,
    BatchResult,
)


def _req(i: int, size: int = 100, kind: str = "equipment_broad") -> BatchRequest:
    return BatchRequest(
        request_id=f"req-{i:04d}",
        messages=[{"role": "user", "content": "x" * size}],
        model="grok-test",
        temperature=0.1,
        cache_type=kind,
    )


def _collector(n: int, size: int = 100) -> BatchCollector:
    c = BatchCollector()
    for i in range(n):
        c.add(_req(i, size))
    return c


def _line_bytes(req: BatchRequest) -> int:
    return len((req.to_jsonl() + "\n").encode("utf-8"))


# --- the cap ----------------------------------------------------------------------------------


def test_default_cap_is_under_the_largest_upload_xai_accepted():
    assert DEFAULT_BATCH_MAX_BYTES == 50 * 1000 * 1000
    assert (
        DEFAULT_BATCH_MAX_BYTES < XAI_FILE_LIMIT_BYTES == 76_000_000
    )  # 76 MB was accepted
    for refused in (
        89_494_794,
        102_453_946,
        209_933_901,
    ):  # xAI answered 413 / refused these
        assert (
            refused > XAI_FILE_LIMIT_BYTES
        )  # an env override cannot reach them either


def test_env_override_above_the_upload_limit_is_clamped(monkeypatch, caplog):
    monkeypatch.setenv("BATCH_MAX_BYTES", "80000000")
    with caplog.at_level(logging.ERROR):
        _, size = ba.batch_limits()
    assert size == XAI_FILE_LIMIT_BYTES
    assert "batch.bad_limits" in caplog.text


def test_a_round_under_the_cap_is_one_part_and_logs_no_split(caplog, monkeypatch):
    monkeypatch.delenv("BATCH_MAX_BYTES", raising=False)
    with caplog.at_level(logging.INFO, logger="observe"):
        split = _collector(5).split()
    assert len(split.parts) == 1 and len(split.parts[0]) == 5
    assert not split.oversized
    assert "batch.split" not in caplog.text


# --- split ------------------------------------------------------------------------------------


def test_a_round_over_the_cap_is_split_and_no_part_is_over_it(
    tmp_path, monkeypatch, caplog
):
    c = _collector(40, size=500)
    cap = _line_bytes(c.requests[0]) * 7 + 10  # 7 requests per part
    monkeypatch.setenv("BATCH_MAX_BYTES", str(cap))
    with caplog.at_level(logging.INFO, logger="observe"):
        split = c.split()
    assert len(split.parts) == 6  # 7 * 5 + 5
    ids = [r.request_id for p in split.parts for r in p.requests]
    assert ids == [r.request_id for r in c.requests]  # every request once, in order
    for i, part in enumerate(split.parts):
        written = tmp_path / f"p{i}.jsonl"
        part.write_jsonl(written)  # the last guard passes
        assert written.stat().st_size <= cap
        assert written.stat().st_size == split.part_bytes[i]
    lines = [r.message for r in caplog.records if "OBSERV batch.split" in r.message]
    assert len(lines) == 1  # ONE line per split
    assert "parts=6" in lines[0] and "requests=40" in lines[0]
    assert ",".join(str(b) for b in split.part_bytes) in lines[0]


def test_a_round_over_the_request_cap_is_split_not_failed(monkeypatch):
    monkeypatch.setenv("BATCH_MAX_REQUESTS", "10")
    split = _collector(25).split()
    assert [len(p) for p in split.parts] == [10, 10, 5]


def test_a_single_request_over_the_cap_is_set_apart(monkeypatch):
    c = BatchCollector()
    c.add(_req(0))
    c.add(_req(1, size=5000))  # alone over the cap
    c.add(_req(2))
    monkeypatch.setenv("BATCH_MAX_BYTES", "2000")
    split = c.split()
    assert [r.request_id for r in split.oversized[0][:1]] == ["req-0001"]
    assert split.oversized[0][1] > 2000
    assert [r.request_id for p in split.parts for r in p.requests] == [
        "req-0000",
        "req-0002",
    ]


# --- GrokClient.submit_batch ------------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    import src.grok_client as gc
    from src.utils.cache_backend import DiskCacheBackend

    monkeypatch.setenv("GROK_API_KEY", "test-not-a-key")
    monkeypatch.delenv("GROK_CACHE_DISABLED", raising=False)
    monkeypatch.setenv("BATCH_STATS", "0")
    c = gc.GrokClient(DiskCacheBackend(tmp_path / "c"), batch_mode=True)
    c.cache_dir = tmp_path / "c"
    c._config = {}
    return c


class FakeXai:
    """Stands in for the xAI calls: a batch per uploaded file, answered from that file."""

    def __init__(self, timed_out_batches=()):
        self.files = {}  # batch_id -> (name, [custom_ids], bytes)
        self.timed_out = set(timed_out_batches)
        self.saved = []

    def submit(self, api_key, jsonl_path, batch_name="pipeline"):
        body = jsonl_path.read_bytes()
        ids = [json.loads(line)["custom_id"] for line in body.decode().splitlines()]
        batch_id = f"batch_{len(self.files) + 1}"
        self.files[batch_id] = (batch_name, ids, len(body))
        return batch_id

    def poll(self, api_key, batch_id, **kw):
        if batch_id in self.timed_out:
            return {"_timed_out": True, "state": {}}
        return {"state": {}}

    def retrieve(self, api_key, batch_id):
        # answered newest-first: the answers must still land under their own keys
        ids = self.files[batch_id][1]
        return [
            BatchResult(
                request_id=i, content=json.dumps({"id": i}), finish_reason="stop"
            )
            for i in reversed(ids)
        ]

    def patches(self):
        return (
            mock.patch("src.utils.batch_api.submit_batch", side_effect=self.submit),
            mock.patch("src.utils.batch_api.poll_batch", side_effect=self.poll),
            mock.patch(
                "src.utils.batch_api.retrieve_results_ordered",
                side_effect=self.retrieve,
            ),
            mock.patch("src.grok_client._save_metrics", side_effect=self.saved.append),
            mock.patch("src.utils.credit_gate.reserve", return_value=True),
            mock.patch("src.utils.credit_gate.release"),
            mock.patch("src.utils.job_queue.record_in_task"),
            mock.patch("src.utils.job_queue.mark_retrieved_in_task"),
            mock.patch("src.utils.batch_api.batch_min_requests", return_value=1),
        )


def _run(client, fake, collector, **kw):
    client._batch_collector = collector
    p = fake.patches()
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        p[4] as reserve,
        p[5],
        p[6],
        p[7],
        p[8],
    ):
        try:
            return (
                client.submit_batch(batch_name="phase2-book-3files-r2-30reqs", **kw),
                reserve,
            )
        except Exception as e:  # noqa: BLE001 - returned for the hand-off test
            return e, reserve


def test_a_split_round_submits_every_part_and_caches_each_answer_under_its_own_key(
    client, monkeypatch
):
    c = _collector(30, size=400)
    monkeypatch.setenv("BATCH_MAX_BYTES", str(_line_bytes(c.requests[0]) * 12 + 5))
    fake = FakeXai()
    batch_id, reserve = _run(client, fake, c)

    assert batch_id == "batch_3"  # 12 + 12 + 6: three batches
    assert len(fake.files) == 3
    cap = _line_bytes(c.requests[0]) * 12 + 5
    assert all(
        size <= cap for _n, _i, size in fake.files.values()
    )  # never over the cap
    names = [n for n, _i, _s in fake.files.values()]
    assert names == [
        "phase2-book-3files-r2-30reqs-p1of3",
        "phase2-book-3files-r2-30reqs-p2of3",
        "phase2-book-3files-r2-30reqs-p3of3",
    ]
    sent = [i for _n, ids, _s in fake.files.values() for i in ids]
    assert sorted(sent) == sorted(r.request_id for r in c.requests)
    cache = client._get_cache("equipment_broad")
    for r in c.requests:
        assert json.loads(cache[r.request_id]) == {"id": r.request_id}
    # one credit reservation per part, each metrics record names only its own part's requests
    assert reserve.call_count == 3
    saved = {m.batch_id: m for m in fake.saved if m.submitted_request_ids}
    for batch_id_, (_n, ids, _s) in fake.files.items():
        assert [rid for rid, _ in saved[batch_id_].submitted_request_ids] == ids
    assert client._batch_collector is None and client.batch_mode is False


def test_a_round_that_fits_is_one_batch_with_its_own_name(client, monkeypatch):
    monkeypatch.delenv("BATCH_MAX_BYTES", raising=False)
    fake = FakeXai()
    batch_id, _ = _run(client, fake, _collector(5))
    assert batch_id == "batch_1"
    assert [n for n, _i, _s in fake.files.values()] == ["phase2-book-3files-r2-30reqs"]


def test_a_part_not_answered_in_the_wait_hands_off_only_that_batch(
    client, monkeypatch, caplog
):
    from src.utils.batch_api import BatchPending

    c = _collector(30, size=400)
    monkeypatch.setenv("BATCH_MAX_BYTES", str(_line_bytes(c.requests[0]) * 12 + 5))
    fake = FakeXai(timed_out_batches={"batch_2"})
    with caplog.at_level(logging.INFO, logger="observe"):
        err, reserve = _run(client, fake, c, max_wait_minutes=60)

    assert isinstance(err, BatchPending) and err.batch_id == "batch_2"
    assert err.batch_name.endswith("-r2-30reqs-p2of3")  # the round is still readable
    assert len(fake.files) == 2  # part 3 was never submitted (nor reserved)
    assert reserve.call_count == 2
    handed = [m for m in fake.saved if m.batch_id == "batch_2"]
    assert [rid for rid, _ in handed[-1].submitted_request_ids] == fake.files[
        "batch_2"
    ][1]
    cache = client._get_cache("equipment_broad")
    assert fake.files["batch_1"][1][0] in cache  # part 1 stays answered
    assert fake.files["batch_2"][1][0] not in cache
    assert "OBSERV batch.split_deferred" in caplog.text
    assert "deferred_requests=6" in caplog.text


def test_a_later_part_waits_only_for_what_is_left_of_the_wait(client, monkeypatch):
    c = _collector(30, size=400)
    monkeypatch.setenv("BATCH_MAX_BYTES", str(_line_bytes(c.requests[0]) * 12 + 5))
    fake = FakeXai()
    waits = []
    real_poll = fake.poll

    def poll(api_key, batch_id, **kw):
        waits.append(kw["max_hours"])
        return real_poll(api_key, batch_id, **kw)

    fake.poll = poll
    _run(client, fake, c, max_wait_minutes=60)
    assert len(waits) == 3 and all(0 <= w <= 1.0 for w in waits)
    assert waits[0] == pytest.approx(1.0, abs=1e-3) and waits[2] <= waits[0]


def test_a_request_over_the_cap_by_itself_is_set_aside_and_alerted(
    client, monkeypatch, caplog
):
    c = BatchCollector()
    c.add(_req(0))
    c.add(_req(1, size=9000))
    c.add(_req(2))
    monkeypatch.setenv("BATCH_MAX_BYTES", "3000")
    fake = FakeXai()

    def never(*_a, **_k):
        pytest.fail(
            "an oversized request is never asked live (it would be paid and fail)"
        )

    with (
        mock.patch.object(type(client), "_answer_live", side_effect=never),
        caplog.at_level(logging.INFO, logger="observe"),
    ):
        batch_id, _ = _run(client, fake, c)

    assert [i for _n, ids, _s in fake.files.values() for i in ids] == [
        "req-0000",
        "req-0002",
    ]
    assert batch_id == "batch_1"
    assert "OBSERV batch.oversized_request status=error" in caplog.text
    assert "req-0001" in client._oversized_ids


def test_a_set_aside_request_is_never_queued_again(client):
    from src.grok_client import GrokAPIError

    client._oversized_ids.add("k1")
    client.batch_mode = True
    client._batch_collector = BatchCollector()
    with pytest.raises(GrokAPIError, match="set aside"):
        client._queue_messages([], ("p", None), 0.1, "default", "k1", "m")
    assert len(client._batch_collector) == 0


def test_a_round_of_only_oversized_requests_loops_nowhere(client, monkeypatch):
    c = BatchCollector()
    c.add(_req(0, size=9000))
    monkeypatch.setenv("BATCH_MAX_BYTES", "3000")
    fake = FakeXai()
    batch_id, _ = _run(client, fake, c)
    assert batch_id.startswith("set-aside-1reqs-")
    assert not fake.files
    assert client._batch_collector is None and client.batch_mode is False


@pytest.mark.parametrize("value", ["0", "-5", "250000000"])
def test_a_limit_outside_the_xai_file_limit_is_refused(monkeypatch, value):
    from src.utils import batch_api as ba

    monkeypatch.setenv("BATCH_MAX_BYTES", value)
    _reqs, size = ba.batch_limits()
    assert 0 < size <= ba.XAI_FILE_LIMIT_BYTES


def test_part_names_keep_the_round_tail_within_128_characters():
    from src.grok_client import _part_batch_name

    long = "phase3-" + "b" * 200
    name = _part_batch_name((long[: 128 - 14] + "-r3-1592reqs"), 2, 11)
    assert len(name) <= 128
    assert name.endswith("-r3-1592reqs-p2of11")
    assert _part_batch_name("plain", 1, 2) == "plain-p1of2"


def _refuse_413(monkeypatch):
    import requests

    resp = requests.Response()
    resp.status_code = 413
    err = requests.HTTPError("413 Client Error: Payload Too Large", response=resp)
    monkeypatch.setattr(ba, "xai_request", lambda *a, **k: (_ for _ in ()).throw(err))


def test_an_upload_refused_as_too_large_raises_upload_too_large_quietly(
    tmp_path, monkeypatch, caplog
):
    """A 413 is not alerted where it happens: nothing was created, and the client splits the
    part and sends it again. Only giving up is an alert (below)."""
    path = tmp_path / "batch_requests.jsonl"
    path.write_text('{"x": 1}\n')
    _refuse_413(monkeypatch)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(ba.UploadTooLarge) as exc:
            ba.submit_batch("key", path, "phase2-test-r2")
    assert isinstance(exc.value, ba.BatchSubmissionError)
    assert exc.value.size == path.stat().st_size
    assert "batch.submission_error" not in caplog.text


def test_giving_up_on_a_too_large_upload_is_one_actionable_alert(monkeypatch, caplog):
    monkeypatch.delenv("BATCH_MAX_BYTES", raising=False)
    with caplog.at_level(logging.ERROR):
        err = ba.upload_too_large_error("phase2-test-r2", 89_494_794)
    assert isinstance(err, ba.BatchSubmissionError)
    assert "batch.submission_error" in caplog.text and "upload_too_large" in caplog.text
    assert "bytes=89494794" in caplog.text and "BATCH_MAX_BYTES" in caplog.text
    assert f"cap_bytes={DEFAULT_BATCH_MAX_BYTES}" in caplog.text
    assert f"limit_bytes={XAI_FILE_LIMIT_BYTES}" in caplog.text
    assert caplog.text.count("OBSERV batch.") == 1


def test_giving_up_with_an_over_limit_env_cap_is_still_one_alert(monkeypatch, caplog):
    monkeypatch.setenv(
        "BATCH_MAX_BYTES", "80000000"
    )  # above the limit: batch_limits would clamp
    with caplog.at_level(logging.ERROR):
        ba.upload_too_large_error("phase2-test-r2", 1000)
    assert caplog.text.count("OBSERV batch.") == 1
    assert "cap_bytes=80000000" in caplog.text


def test_another_upload_error_is_not_reported_as_too_large(tmp_path, monkeypatch):
    import requests

    path = tmp_path / "batch_requests.jsonl"
    path.write_text('{"x": 1}\n')
    resp = requests.Response()
    resp.status_code = 400
    err = requests.HTTPError("400 Client Error", response=resp)
    monkeypatch.setattr(ba, "xai_request", lambda *a, **k: (_ for _ in ()).throw(err))
    with pytest.raises(requests.HTTPError) as exc:
        ba.submit_batch("key", path, "phase2-test-r2")
    assert not isinstance(exc.value, ba.UploadTooLarge)


def test_halve_keeps_order_and_every_request():
    c = _collector(7, size=300)
    a, b = ba.halve(c)
    assert [r.request_id for r in a.requests + b.requests] == [
        r.request_id for r in c.requests
    ]
    assert a.requests and b.requests


# --- 413 self-healing through GrokClient.submit_batch (2026-12-09) ---------------------------


class RefusingXai(FakeXai):
    """xAI whose upload answers 413 above ``limit`` bytes (its real, unpublished limit)."""

    def __init__(self, limit):
        super().__init__()
        self.limit, self.refused = limit, []

    def submit(self, api_key, jsonl_path, batch_name="pipeline"):
        size = jsonl_path.stat().st_size
        if size > self.limit:
            self.refused.append(size)
            raise ba.UploadTooLarge(batch_name, size)
        return super().submit(api_key, jsonl_path, batch_name)


def test_a_round_refused_as_too_large_is_cut_and_every_request_answered(
    client, monkeypatch, caplog
):
    monkeypatch.delenv(
        "BATCH_MAX_BYTES", raising=False
    )  # the cap thinks it fits in one
    c = _collector(16, size=400)
    one = _line_bytes(c.requests[0])
    fake = RefusingXai(limit=one * 5)  # xAI takes 5 requests' worth, the cap thought 16
    with caplog.at_level(logging.WARNING):
        result, _ = _run(client, fake, c)
    assert not isinstance(result, Exception), result
    assert fake.refused  # it was refused first
    sent = [i for _n, ids, _s in fake.files.values() for i in ids]
    assert sorted(sent) == sorted(
        r.request_id for r in c.requests
    )  # each sent once, all
    assert all(size <= fake.limit for _n, _i, size in fake.files.values())
    cache = client._get_cache("equipment_broad")
    for r in c.requests:
        assert json.loads(cache[r.request_id]) == {"id": r.request_id}
    assert "batch.upload_resplit" in caplog.text
    assert "batch.submission_error" not in caplog.text  # healed: no error alert


def test_a_part_of_a_split_round_refused_as_too_large_is_cut_too(client, monkeypatch):
    c = _collector(24, size=400)
    one = _line_bytes(c.requests[0])
    monkeypatch.setenv("BATCH_MAX_BYTES", str(one * 12 + 5))  # two parts of 12
    fake = RefusingXai(limit=one * 7)
    result, _ = _run(client, fake, c)
    assert not isinstance(result, Exception), result
    sent = [i for _n, ids, _s in fake.files.values() for i in ids]
    assert sorted(sent) == sorted(r.request_id for r in c.requests)


def test_a_single_request_refused_as_too_large_gives_up_with_the_alert(
    client, monkeypatch, caplog
):
    monkeypatch.delenv("BATCH_MAX_BYTES", raising=False)
    fake = RefusingXai(limit=10)  # refuses everything
    with caplog.at_level(logging.ERROR):
        result, _ = _run(client, fake, _collector(3, size=400))
    assert isinstance(result, ba.BatchSubmissionError)
    assert not isinstance(result, ba.UploadTooLarge)
    assert "upload_too_large" in caplog.text
    assert not fake.files  # nothing was ever created


def test_cuts_are_bounded(client, monkeypatch):
    import src.grok_client as gc

    monkeypatch.delenv("BATCH_MAX_BYTES", raising=False)
    monkeypatch.setattr(gc, "MAX_UPLOAD_RESPLITS", 1)
    c = _collector(16, size=400)
    fake = RefusingXai(limit=_line_bytes(c.requests[0]) * 2)  # needs 3 cuts
    result, _ = _run(client, fake, c)
    assert isinstance(result, ba.BatchSubmissionError)
    assert len(fake.refused) <= 3  # the round, then each half once: no loop


# --- request files: named, archived on S3, set to expire on xAI (owner 2026-12-09) -----------


def test_request_file_name_is_env_batch_and_time_and_splits_back(monkeypatch):
    monkeypatch.setenv("ENV_NAME", "dev")
    name = ba.request_file_name("phase2-USA-E-XChannel-21files-r3-1159reqs", now=0)
    assert (
        name
        == "wwii~dev~phase2-USA-E-XChannel-21files-r3-1159reqs~19700101T000000Z.jsonl"
    )
    assert name[: -len(".jsonl")].split("~")[1:3] == [
        "dev",
        "phase2-USA-E-XChannel-21files-r3-1159reqs",
    ]


def test_a_slug_with_dots_and_odd_characters_still_splits(monkeypatch):
    monkeypatch.setenv("ENV_NAME", "prod")
    name = ba.request_file_name("phase3-Vol.2_Book-r1-5reqs~x/y", now=0)
    assert name.count("~") == 3 and "/" not in name


def test_file_expiry_defaults_to_seven_days_and_is_clamped(monkeypatch, caplog):
    monkeypatch.delenv("BATCH_FILE_EXPIRY_HOURS", raising=False)
    assert ba.file_expiry_seconds() == 7 * 24 * 3600
    monkeypatch.setenv("BATCH_FILE_EXPIRY_HOURS", "5000")
    with caplog.at_level(logging.ERROR):
        assert ba.file_expiry_seconds() == 720 * 3600
    assert "batch.bad_file_expiry" in caplog.text


class _S3:
    def __init__(self, error=None):
        self.puts, self.error = [], error

    def put_object(self, **kw):
        if self.error:
            raise self.error
        self.puts.append(kw)


def test_the_upload_is_archived_first_named_and_set_to_expire(
    tmp_path, monkeypatch, caplog
):
    import requests as rq

    monkeypatch.setenv("ENV_NAME", "dev")
    monkeypatch.delenv("BATCH_FILE_EXPIRY_HOURS", raising=False)
    s3 = _S3()
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (s3, "bkt"))
    path = tmp_path / "batch_requests.jsonl"
    path.write_text('{"custom_id": "k1"}\n')
    calls = []

    def fake(method, url_path, api_key, **kw):
        calls.append((url_path, kw))
        resp = rq.Response()
        resp.status_code = 200
        resp._content = (
            b'{"id": "file_1"}' if url_path == "/files" else b'{"batch_id": "batch_1"}'
        )
        return resp

    monkeypatch.setattr(ba, "xai_request", fake)
    with caplog.at_level(logging.INFO):
        assert ba.submit_batch("key", path, "phase2-b-r1-1reqs") == "batch_1"
    (put,) = s3.puts
    assert put["Bucket"] == "bkt" and put["Key"].startswith(
        "grok-requests/wwii~dev~phase2-b-r1-1reqs~"
    )
    assert put["Body"] == path.read_bytes()
    upload = calls[0][1]
    assert upload["data"] == {"expires_after": str(7 * 24 * 3600)}
    sent_name = upload["files"]["file"][0]
    assert put["Key"] == "grok-requests/" + sent_name  # one name everywhere
    assert "batch.request_file" in caplog.text and "file_id=file_1" in caplog.text


def test_expires_after_is_sent_before_the_file(tmp_path):
    """xAI rejects (400) an expires_after field that comes after the file in the form body."""
    import requests as rq

    req = rq.Request(
        "POST",
        "https://example.invalid/v1/files",
        data={"expires_after": "604800"},
        files={"file": ("f.jsonl", b"{}\n")},
    ).prepare()
    body = req.body
    assert body.index(b'name="expires_after"') < body.index(b'name="file"')


def test_a_failed_archive_is_alerted_and_the_batch_still_goes(monkeypatch, caplog):
    monkeypatch.setattr(
        "src.utils.aws_clients.s3_and_bucket",
        lambda: (_S3(error=RuntimeError("denied")), "bkt"),
    )
    with caplog.at_level(logging.ERROR):
        assert ba.archive_request_file("wwii~dev~x~t.jsonl", b"x") == ""
    assert (
        "batch.request_archive_failed" in caplog.text and "s3:PutObject" in caplog.text
    )


def test_no_bucket_is_a_local_run_not_an_alert(monkeypatch, caplog):
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    with caplog.at_level(logging.ERROR):
        assert ba.archive_request_file("n", b"x") == ""
    assert "request_archive_failed" not in caplog.text
