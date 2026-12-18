"""AV review round 3 (fix/av-scan): the scanner's ONE shared deadline (dead chunks cannot add their
waits up), the parallel cap with waves, a held upload that no reader downloads or parses, and the
held-marker clean-ups of ``take_held``.
"""

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from src.ingestion.av_scan import EcsClamavScanner, Verdict, scan_and_gate
from tests.test_av_scan_integrity import Bucket, _client_error

UPLOAD = "contentrepository/user-x/book.pdf"
OK_TEXT = "contentrepository/user-x/ok.md"
KEYS = [f"contentrepository/user-x/f{i}.pdf" for i in range(6)]


class FakeTime:
    """Replaces ``av_scan._time``: ``sleep`` advances a clock, nothing really waits."""

    def __init__(self):
        self.now = 1000.0

    def time(self):
        return 1_700_000_000.0 + self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeTime()
    monkeypatch.setattr(av, "_time", fake)
    return fake


@pytest.fixture
def alerts(monkeypatch):
    class Seen(list):
        deliver = True  # whether ``observe_alert`` reports the alert as delivered

    seen = Seen()

    def err(scope, event, **k):
        seen.append(("error", event, k))
        k.get("_delivered", []).append(True)

    def alert(scope, event, **k):
        seen.append(("error", event, k))
        return seen.deliver

    monkeypatch.setattr(av, "observe_alert", alert)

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
    av._MOVE_ALERTS.reset()
    return seen


def _events(alerts, event):
    return [a for a in alerts if a[1] == event]


class ResultsS3:
    """An S3 where only the result keys in ``ready`` exist (a dead scan task writes nothing)."""

    def __init__(self, clock):
        self.ready = {}
        self.clock = clock
        self.reads = 0

    def get_object(self, Bucket, Key):
        if not Key.startswith("av-scan/results/"):  # the heartbeat read is not a poll
            raise _client_error("NoSuchKey", "GetObject")
        self.reads += 1
        if Key not in self.ready:
            raise _client_error("NoSuchKey", "GetObject")
        body = json.dumps(self.ready[Key]).encode()
        return {"Body": SimpleNamespace(read=lambda: body)}


def _one_key_chunks(monkeypatch, keys=KEYS):
    monkeypatch.setattr(av, "chunk_keys", lambda ks: [[k] for k in ks])


def _fresh_db(clock):
    return {"built_at": clock.time() - 3600, "version": 1}


def _task(s3, clock, alive=(), launches=None):
    """A run_task: the chunks whose key is in ``alive`` get a clean result, the others stay dead."""

    def run_task(task_def, group, extra_env=None):
        env = {e["name"]: e["value"] for e in extra_env}
        keys = json.loads(env["AV_KEYS"])
        if launches is not None:
            launches.append((s3.reads, keys))
        if all(k in alive for k in keys):
            s3.ready[env["AV_RESULT_KEY"]] = {
                "db": _fresh_db(clock),
                "results": {
                    k: {"verdict": "clean", "etag": '"e"', "version_id": ""}
                    for k in keys
                },
            }

    return run_task


# --- 1. ONE shared deadline --------------------------------------------------------------------


def test_two_dead_chunks_end_inside_one_window_as_held_errors(
    clock, alerts, monkeypatch
):
    _one_key_chunks(monkeypatch, KEYS[:2])
    s3 = ResultsS3(clock)
    start = clock.now
    res = EcsClamavScanner(_task(s3, clock), s3, "td").scan("b", KEYS[:2])
    assert clock.now - start <= av._AV_POLL_WINDOW_S  # was 2 x 600 s: a Lambda timeout
    assert [(r.key, r.verdict, r.detail) for r in res] == [
        (k, Verdict.ERROR, av.SCAN_DEADLINE) for k in KEYS[:2]
    ]
    assert av.SCAN_DEADLINE in av._HOLD_DETAILS
    ((_, _, kw),) = _events(alerts, av.SCAN_DEADLINE)
    assert kw["late"] == 2 and kw["no_time"] == 0


def test_the_scan_never_outlasts_the_callers_own_deadline(clock, alerts, monkeypatch):
    _one_key_chunks(monkeypatch, KEYS[:3])
    s3 = ResultsS3(clock)
    start = clock.now
    caller_end = (
        start + 400
    )  # a Lambda with 400 s left: a wave fits, its poll is cut short
    scanner = EcsClamavScanner(_task(s3, clock), s3, "td", deadline=caller_end)
    res = scanner.scan("b", KEYS[:3])
    assert clock.now <= caller_end - av._AV_CALLER_MARGIN_S + av._AV_POLL_DELAY_S
    # the caller's end cut the poll: no time, never the file's fault
    assert all(r.detail == av.SCAN_NO_TIME for r in res) and len(res) == 3
    assert av.SCAN_NO_TIME in av._HOLD_DETAILS


def test_a_finished_chunk_behind_a_dead_one_is_still_read(clock, alerts, monkeypatch):
    _one_key_chunks(monkeypatch, KEYS[:2])
    s3 = ResultsS3(clock)
    res = EcsClamavScanner(_task(s3, clock, alive={KEYS[1]}), s3, "td").scan(
        "b", KEYS[:2]
    )
    by = {r.key: r for r in res}
    assert by[KEYS[0]].detail == av.SCAN_DEADLINE
    assert by[KEYS[1]].verdict is Verdict.CLEAN  # read once after the deadline


def test_each_poll_gets_attempts_from_the_time_left(clock, monkeypatch):
    _one_key_chunks(monkeypatch, KEYS[:2])
    seen = []

    def poll(s3_client, bucket, key, *, attempts, delay, deadline=None):
        seen.append((attempts, delay))
        clock.now += attempts * delay
        raise TimeoutError("dead")

    monkeypatch.setattr(av, "_poll_av_result", poll)
    EcsClamavScanner(lambda *a, **k: None, object(), "td").scan("b", KEYS[:2])
    assert seen[0] == (40, 15)  # the old per-chunk window for the first
    assert seen[1] == (1, 15)  # nothing left: still one read


def test_a_launch_failure_stays_a_plain_fail_closed_error(clock, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("ecs down")

    res = EcsClamavScanner(boom, ResultsS3(clock), "td").scan("b", ["k1"])
    assert res[0].verdict is Verdict.ERROR and res[0].detail != av.SCAN_DEADLINE


def test_dead_scan_tasks_hold_the_uploads_at_the_gate_not_quarantine(
    clock, alerts, monkeypatch
):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)
    _one_key_chunks(monkeypatch, KEYS[:2])
    b = Bucket({k: b"doc" for k in KEYS[:2]})
    s3 = ResultsS3(clock)
    scanner = EcsClamavScanner(_task(s3, clock), s3, "td")
    out = scan_and_gate(b, "b", KEYS[:2], scanner)
    assert out.clean_keys == [] and sorted(out.unscanned_keys) == KEYS[:2]
    assert out.quarantined_keys == []
    for k in KEYS[:2]:
        assert k in b.objs and av.held_marker(k) in b.objs  # kept, retried by the drain
        assert json.loads(b.objs[av.held_marker(k)])["reason"] == av.SCAN_DEADLINE


# --- 2. the parallel cap, in waves -------------------------------------------------------------


def test_at_most_max_parallel_chunks_are_launched_before_the_first_poll(
    clock, alerts, monkeypatch
):
    _one_key_chunks(monkeypatch)
    s3 = ResultsS3(clock)
    launches: list = []
    task = _task(s3, clock, alive=set(KEYS), launches=launches)
    res = EcsClamavScanner(task, s3, "td", max_parallel=4).scan("b", KEYS)
    assert all(r.verdict is Verdict.CLEAN for r in res) and len(res) == 6
    assert [reads for reads, _ in launches[:4]] == [0, 0, 0, 0]  # wave 1: no poll yet
    assert launches[4][0] == 4 and launches[5][0] == 4  # wave 2 after wave 1's polls
    assert [k for _, ks in launches for k in ks] == KEYS  # nothing dropped, order kept


def test_the_default_cap_is_four_and_bad_values_mean_the_default():
    assert av.AV_MAX_PARALLEL_SCANS == 4
    for bad in (None, 0, -1, "3", 2.5, True):
        assert av._parallel_limit(bad) == 4
    assert av._parallel_limit(2) == 2


def test_chunks_without_time_for_another_wave_are_held_not_dropped(
    clock, alerts, monkeypatch
):
    _one_key_chunks(monkeypatch)
    s3 = ResultsS3(clock)
    launches: list = []
    caller_end = (
        clock.now + 200 + av._AV_CALLER_MARGIN_S
    )  # wave 1 (dead) uses all 200 s
    scanner = EcsClamavScanner(
        _task(s3, clock, launches=launches),
        s3,
        "td",
        max_parallel=4,
        deadline=caller_end,
    )
    res = scanner.scan("b", KEYS)
    assert [k for _, ks in launches for k in ks] == KEYS[:4]  # the rest never launched
    assert [r.key for r in res] == KEYS  # one result per key, in order
    assert all(r.verdict is Verdict.ERROR and r.detail == av.SCAN_NO_TIME for r in res)
    ((_, _, kw),) = _events(alerts, av.SCAN_DEADLINE)
    assert kw["no_time"] == 6 and kw["late"] == 0


def test_no_wave_is_launched_when_the_deadline_has_passed(clock, alerts, monkeypatch):
    _one_key_chunks(monkeypatch, KEYS[:2])
    s3 = ResultsS3(clock)
    launches: list = []
    task = _task(s3, clock, alive=set(KEYS), launches=launches)
    caller_end = clock.now + av._AV_CALLER_MARGIN_S - 5  # the cap is already 5 s past
    res = EcsClamavScanner(task, s3, "td", deadline=caller_end).scan("b", KEYS[:2])
    assert launches == []  # nothing sent to a task
    assert [(r.key, r.verdict, r.detail) for r in res] == [
        (k, Verdict.ERROR, av.SCAN_NO_TIME) for k in KEYS[:2]
    ]
    ((_, _, kw),) = _events(alerts, av.SCAN_DEADLINE)
    assert kw["no_time"] == 2 and kw["late"] == 0


def test_the_first_wave_needs_the_minimum_wave_time_not_one_poll_cycle(
    clock, monkeypatch
):
    _one_key_chunks(monkeypatch, KEYS[:2])
    s3 = ResultsS3(clock)
    launches: list = []
    task = _task(s3, clock, alive=set(KEYS), launches=launches)
    enough = clock.now + av._AV_CALLER_MARGIN_S + av._AV_MIN_WAVE_S
    EcsClamavScanner(task, s3, "td", deadline=enough).scan("b", KEYS[:2])
    assert len(launches) == 2
    launches.clear()
    short = clock.now + av._AV_CALLER_MARGIN_S + av._AV_MIN_WAVE_S - 1
    res = EcsClamavScanner(task, s3, "td", deadline=short).scan("b", KEYS[:2])
    assert launches == [] and {r.detail for r in res} == {av.SCAN_NO_TIME}


def test_the_minimum_wave_is_180_s_a_task_start_plus_one_scan():
    assert av._AV_MIN_WAVE_S == 180


def test_the_margin_is_ninety_seconds():
    assert av._AV_CALLER_MARGIN_S == 90


def test_a_slow_get_object_cannot_carry_the_poll_past_its_deadline(clock):
    reads = []

    class Slow:
        def get_object(self, **kw):
            reads.append(clock.now)
            clock.now += 40  # each read takes 40 s
            raise RuntimeError("not ready")

    with pytest.raises(TimeoutError):
        av._poll_av_result(
            Slow(), "b", "k", attempts=40, delay=15, deadline=clock.now + 60
        )
    # no read starts past the deadline (40 attempts of 40 s would have run for 26 minutes)
    assert len(reads) == 2 and all(t < 1060 for t in reads) and clock.now <= 1100


def test_the_first_poll_read_happens_even_past_the_deadline(clock):
    reads = []

    class Ready:
        def get_object(self, **kw):
            reads.append(1)
            import io

            return {"Body": io.BytesIO(b'{"results": {}}')}

    out = av._poll_av_result(Ready(), "b", "k", deadline=clock.now - 1)
    assert out == {"results": {}} and reads == [1]


def test_the_trigger_wires_the_config_cap_and_the_lambda_deadline(monkeypatch):
    from lambda_handlers import trigger_handler as th

    monkeypatch.setattr(
        th, "_trigger_config", lambda: {"av": {"max_parallel_scans": 2}}
    )
    ctx = SimpleNamespace(get_remaining_time_in_millis=lambda: 900_000)
    before = time.monotonic()
    deadline = th._lambda_deadline(ctx)
    scanner = th._make_av_scanner(deadline)
    assert scanner._max_parallel == 2
    assert before + 899 <= scanner._deadline <= time.monotonic() + 900
    monkeypatch.setattr(th, "_trigger_config", lambda: {})
    assert th._make_av_scanner(deadline)._max_parallel == av.AV_MAX_PARALLEL_SCANS
    assert th._lambda_deadline(None) is None
    assert th._make_av_scanner()._deadline is None
    assert not hasattr(th, "_LAMBDA_DEADLINE")  # an argument, not a module global


def test_the_drain_and_the_gate_receive_the_lambda_deadline(monkeypatch):
    from lambda_handlers import trigger_handler as th

    ctx = SimpleNamespace(get_remaining_time_in_millis=lambda: 900_000)
    # the drain builds its scanner with the invocation's deadline
    built = []
    monkeypatch.setattr(th, "_make_av_scanner", lambda d=None: built.append(d))
    monkeypatch.setattr("src.ingestion.av_scan.drain_unscanned", lambda *a, **k: None)
    monkeypatch.setattr(th, "_after_av_drain", lambda out: {})
    monkeypatch.setattr(th, "_retry_held_uploads", lambda *a: None)
    monkeypatch.setattr("src.utils.av_totals.alert_if_stuck", lambda *a: None)
    monkeypatch.setattr("src.utils.av_totals.remind_held", lambda *a: None)
    th._run_av_drain(ctx)
    # the drain's scans stop _AV_HELD_RESERVE_S before the Lambda's end (time for the held retry)
    assert built[0] is not None
    assert time.monotonic() + 590 < built[0] < time.monotonic() + 601
    # the SQS/gate path gets it from the handler, down to the scanner
    seen = []
    monkeypatch.setattr(
        th,
        "_handle_records",
        lambda event, context=None, deadline=None: seen.append(deadline),
    )
    th.handler({"Records": []}, ctx)
    assert seen and seen[0] is not None and seen[0] > time.monotonic() + 800


# --- 3. a held upload is not read ----------------------------------------------------------------


def _held_world():
    b = Bucket({UPLOAD: b"doc", OK_TEXT: b"# ok\n"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    assert av.held_marker(UPLOAD) in b.objs
    return b


def test_refuse_blocked_refuses_a_held_upload(alerts):
    b = _held_world()
    assert av.refuse_blocked(b, "b", [UPLOAD, OK_TEXT]) == [OK_TEXT]
    ((_, _, kw),) = _events(alerts, "upload_refused")
    assert kw["key"] == UPLOAD and "held" in kw["note"]


def test_a_replaced_held_upload_is_not_refused(alerts):
    b = _held_world()
    b.objs[UPLOAD] = b"new bytes"  # new ETag: its own upload event scans it
    assert av.refuse_blocked(b, "b", [UPLOAD]) == [UPLOAD]


def test_the_gates_own_retry_of_held_uploads_passes_them(alerts):
    b = _held_world()
    assert av.refuse_blocked(b, "b", [UPLOAD], refuse_held=False) == [UPLOAD]


def test_one_listing_per_prefix_not_per_key(alerts):
    b = _held_world()
    for i in range(5):
        b.objs[f"contentrepository/user-x/f{i}.md"] = b"x"
    keys = [k for k in b.objs if k.startswith("contentrepository/")]
    listings = []
    real = b.get_paginator

    def paginator(name):
        inner = real(name)

        class P:
            def paginate(self, Bucket, Prefix):
                listings.append(Prefix)
                return inner.paginate(Bucket=Bucket, Prefix=Prefix)

        return P()

    b.get_paginator = paginator
    assert UPLOAD not in av.refuse_blocked(b, "b", keys)
    assert sorted(listings) == [av.BLOCKED_MARKERS, av.HELD_MARKERS]


def test_a_blocked_upload_is_still_refused_and_not_read_twice(alerts):
    b = _held_world()
    av._block_in_place(b, "b", UPLOAD, "av")
    blocked, held = av.refused_keys(b, "b", {UPLOAD: ""})
    assert blocked == {UPLOAD} and held == set()


def test_an_unlistable_held_prefix_fails_closed(alerts):
    b = _held_world()
    real = b.get_paginator

    def paginator(name):
        class P:
            def paginate(self, Bucket, Prefix):
                if Prefix == av.HELD_MARKERS:
                    raise _client_error("AccessDenied", "ListObjectsV2")
                return real(name).paginate(Bucket=Bucket, Prefix=Prefix)

        return P()

    b.get_paginator = paginator
    with pytest.raises(av.BlockedCheckFailed):
        av.refuse_blocked(b, "b", [UPLOAD])
    ((_, _, kw),) = _events(alerts, "blocked_check_failed")
    assert "held" in kw["note"]


def test_phase1_does_not_download_a_held_upload(tmp_path, alerts):
    from lambda_handlers import phase1_handler as ph

    b = _held_world()

    class Storage:
        s3, bucket = b, "b"

        def list_files(self, prefix, pattern):
            return [k for k in b.objs if k.startswith("contentrepository/")]

        def read_bytes(self, path):
            assert path != UPLOAD, "a held, unscanned object was read"
            return b.objs[path]

    ph._download_book(Storage(), "user-x", tmp_path)
    assert (tmp_path / OK_TEXT).exists() and not (tmp_path / UPLOAD).exists()


def _ecs(monkeypatch, b):
    import ecs_entrypoint as ecs

    class Client:
        downloaded: list = []

        def get_paginator(self, name):
            return b.get_paginator(name)

        def download_file(self, bucket, key, dest):
            self.downloaded.append(key)
            Path(dest).write_bytes(b.objs[key])

        def head_object(self, **kw):
            return b.head_object(**kw)

        def get_object(self, **kw):
            return b.get_object(**kw)

    client = Client()
    client.downloaded = []
    monkeypatch.setattr(ecs, "_s3_client", lambda: client)
    monkeypatch.setattr(ecs, "BUCKET", "b")
    return ecs, client


def test_the_phase_task_never_downloads_a_held_upload(monkeypatch, tmp_path, alerts):
    b = _held_world()
    ecs, client = _ecs(monkeypatch, b)
    n = ecs.s3_sync_down("contentrepository/user-x/", tmp_path)
    assert client.downloaded == [OK_TEXT] and n == 1


def test_the_upload_guard_lists_each_marker_prefix_once_per_guard(monkeypatch, alerts):
    import ecs_entrypoint as ecs

    b = _held_world()
    monkeypatch.setattr(ecs, "BUCKET", "b")
    listings = []
    real = b.get_paginator

    def paginator(name):
        inner = real(name)

        class P:
            def paginate(self, Bucket, Prefix):
                listings.append(Prefix)
                return inner.paginate(Bucket=Bucket, Prefix=Prefix)

        return P()

    b.get_paginator = paginator
    guard = ecs._UploadGuard(b, "contentrepository/user-x/")
    page = [{"Key": UPLOAD, "ETag": b.etag_of(b"doc")}, {"Key": OK_TEXT, "ETag": "x"}]
    assert guard.refused(page) == {UPLOAD}
    assert guard.refused(page) == {UPLOAD}
    assert sorted(listings) == [av.BLOCKED_MARKERS, av.HELD_MARKERS]


def test_the_phase_task_stops_when_it_cannot_list_the_held_markers(
    monkeypatch, tmp_path, alerts
):
    b = _held_world()
    ecs, client = _ecs(monkeypatch, b)
    real = b.get_paginator

    def paginator(name):
        class P:
            def paginate(self, Bucket, Prefix):
                if Prefix == av.HELD_MARKERS:
                    raise _client_error("AccessDenied", "ListObjectsV2")
                return real(name).paginate(Bucket=Bucket, Prefix=Prefix)

        return P()

    b.get_paginator = paginator
    with pytest.raises(av.BlockedCheckFailed):
        ecs.s3_sync_down("contentrepository/user-x/", tmp_path)
    assert client.downloaded == []


def test_the_trigger_refuses_held_uploads_except_for_its_own_retry(monkeypatch, alerts):
    from lambda_handlers import trigger_handler as th

    b = _held_world()
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    assert th._av_refuse_blocked([UPLOAD, OK_TEXT]) == [OK_TEXT]
    assert th._av_refuse_blocked([UPLOAD], refuse_held=False) == [UPLOAD]


def test_the_held_retry_reaches_the_gate_and_a_normal_event_does_not(
    monkeypatch, alerts
):
    from lambda_handlers import trigger_handler as th

    b = _held_world()
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    gated = []
    monkeypatch.setattr(
        th,
        "_gate_and_route_media",
        lambda content, figures, deadline=None: gated.append(list(content)) or [],
    )
    th._handle_content_topic([UPLOAD])  # a re-delivered upload event of the held object
    assert gated == []
    th._retry_held_uploads(time.monotonic() + 100)  # the drain's retry
    assert gated == [[UPLOAD]]


# --- 4. take_held: marker of a gone object, foreign markers ------------------------------------


def test_an_unreadable_marker_of_a_deleted_object_is_removed(alerts):
    b = Bucket({})
    b.objs[av.held_marker(UPLOAD)] = b"{not json"
    assert av.take_held(b, "b") == []
    assert av.held_marker(UPLOAD) not in b.objs


def test_an_unreadable_marker_of_a_present_object_still_retries_it(alerts):
    b = Bucket({UPLOAD: b"doc"})
    b.objs[av.held_marker(UPLOAD)] = b"{not json"
    assert av.take_held(b, "b") == [UPLOAD]
    assert av.held_marker(UPLOAD) in b.objs


def test_a_marker_not_under_contentrepository_is_ignored_with_a_counted_warning(alerts):
    b = Bucket({"output/x/a.pdf": b"doc", UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", ["output/x/a.pdf", UPLOAD], av.DB_STALE)
    assert av.take_held(b, "b") == [UPLOAD]
    ((_, _, kw),) = _events(alerts, "held_marker_foreign")
    assert kw["marker"] == av.held_marker("output/x/a.pdf")
    # a control marker, not a record: alerted once, then deleted
    assert av.held_marker("output/x/a.pdf") not in b.objs
    assert "deleted" in kw["note"]
    assert av.take_held(b, "b") == [UPLOAD]
    assert len(_events(alerts, "held_marker_foreign")) == 1  # once: the marker is gone
