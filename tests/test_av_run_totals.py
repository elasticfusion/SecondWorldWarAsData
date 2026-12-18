"""Anti-virus notices are a total at the end of a run (owner 2026-12-11).

In two hours of one Phase 3 run, Slack got 24 AV notices - "scan started", av.quarantine_move_failed
and av.phase_drain_unscanned, every 15-minute drain. Now the drain logs its details and counts
what happens once per file (promoted, infected) in ``av#totals``; the phase notice carries one line
with that difference and what still waits in unscanned/. Still alerted at once: an infected file,
the upload gate's scanner outage / failed quarantine, and files stuck past AV_STUCK_ALERT_HOURS
(once a day, whatever the drain did).
"""

import datetime as dt
from types import SimpleNamespace
from unittest import mock

import pytest

from src.utils import av_totals


class _Table:
    def __init__(self, item=None):
        self.items = {av_totals.KEY: dict(item or {})}
        self.fail_reads = False

    def update_item(
        self, Key, ExpressionAttributeNames, ExpressionAttributeValues, **k
    ):
        assert k["UpdateExpression"].startswith("ADD ")
        it = self.items.setdefault(Key["cache_key"], {})
        for ph, name in ExpressionAttributeNames.items():
            it[name] = it.get(name, 0) + ExpressionAttributeValues[":v" + ph[2:]]

    def put_item(self, Item):
        self.items[Item["cache_key"]] = dict(Item)

    def get_item(self, Key, **k):
        if self.fail_reads:
            raise RuntimeError("denied")
        return {
            "Item": {
                "cache_key": Key["cache_key"],
                **self.items.get(Key["cache_key"], {}),
            }
        }


class _S3:
    def __init__(self, ages_h, extra=(), markers=()):
        now = dt.datetime.now(dt.timezone.utc)
        self.contents = [
            {
                "Key": f"unscanned/find-pages/pages/{i}.html",
                "ETag": f'"e{i}"',
                "LastModified": now - dt.timedelta(hours=h),
            }
            for i, h in enumerate(ages_h)
        ] + [{"Key": k, "LastModified": now - dt.timedelta(hours=99)} for k in extra]
        # oversize markers, given as (key, etag)
        self.markers = [
            {"Key": f"av-scan/oversize/{k}.{e}.json", "LastModified": now}
            for k, e in markers
        ]

    def get_paginator(self, name):
        def paginate(Bucket, Prefix):
            both = self.contents + self.markers
            return [{"Contents": [o for o in both if o["Key"].startswith(Prefix)]}]

        return SimpleNamespace(paginate=paginate)


# --- the counters ------------------------------------------------------------------------------


def test_only_once_per_file_counts_are_added():
    t = _Table()
    av_totals.add(t, {"promoted": 4, "infected": 0, "promote_failed": 16})
    av_totals.add(t, {"promoted": 2, "infected": 1})
    assert av_totals.read(t) == {"promoted": 6, "infected": 1}


def test_an_unreadable_total_is_none_not_zero(caplog):
    t = _Table()
    t.fail_reads = True
    assert av_totals.read(t) is None
    assert "av.totals_read_failed status=warn" in caplog.text


def test_the_last_drain_errors_replace_the_previous_ones():
    t = _Table()
    av_totals.set_last_errors(t, {"403": 16})
    av_totals.set_last_errors(t, {"AccessDenied": 2})
    assert av_totals.last_errors(t) == {"AccessDenied": 2}


def test_waiting_counts_staged_files_by_the_drains_own_rule():
    s3 = _S3([1.0, 7.5], extra=("unscanned/.scan-lock", "unscanned/output/.keep"))
    w = av_totals.waiting(s3, "b")
    assert w.files == 2 and 7.4 < w.oldest_hours < 7.6 and not w.capped


def test_a_flooded_zone_is_counted_up_to_the_cap(monkeypatch):
    monkeypatch.setattr(av_totals, "MAX_LISTED", 3)
    assert av_totals.waiting(_S3([1, 2, 3, 4, 5]), "b") == (
        3,
        pytest.approx(3, abs=0.1),
        True,
        0,
    )


# --- the run line ------------------------------------------------------------------------------


def test_the_run_line_names_what_happened_and_what_waits():
    line = av_totals.run_line(
        {"promoted": 90},
        {"promoted": 156, "infected": 0},
        av_totals.Waiting(16, 7.2),
        {"403": 16},
    )
    assert line.line.startswith(
        "AV since this phase started (all books): 66 promoted, 0 infected; "
        "16 file(s) wait in unscanned/, the oldest 7.2 h; the last drain's move errors: 403 x16"
    )
    assert line.action and not line.empty and "trigger role" in line.line


def test_a_run_with_nothing_has_an_empty_line():
    line = av_totals.run_line(
        {"promoted": 5}, {"promoted": 5}, av_totals.Waiting(0, 0.0), {}
    )
    assert line.empty and not line.action


def test_unreadable_totals_never_give_negative_or_cumulative_counts():
    for before, after in (({"promoted": 100}, None), (None, {"promoted": 100})):
        line = av_totals.run_line(before, after, av_totals.Waiting(0, 0.0), {})
        assert line.line.startswith("AV totals unavailable") and "100" not in line.line
        assert not line.empty  # the notice says so
    shrunk = av_totals.run_line(
        {"promoted": 9}, {"promoted": 2}, av_totals.Waiting(0, 0.0), {}
    )
    assert "0 promoted" in shrunk.line


# --- the stuck-files backstop -----------------------------------------------------------------


def test_files_stuck_past_the_limit_alert_once_a_day(monkeypatch):
    monkeypatch.setenv("AV_STUCK_ALERT_HOURS", "6")
    claims = iter([True, False])
    monkeypatch.setattr("src.utils.alert_window.claim", lambda *a, **k: next(claims))
    sent = []
    monkeypatch.setattr(
        av_totals, "observe_alert", lambda s, e, **k: sent.append((e, k)) or True
    )
    s3 = _S3([7.0])
    assert av_totals.alert_if_stuck(None, s3, "b") is True
    assert av_totals.alert_if_stuck(None, s3, "b") is False  # already alerted today
    [(event, fields)] = sent
    assert (
        event == "files_stuck"
        and fields["files"] == 1
        and "once a day" in fields["note"]
    )


def test_a_held_oversize_file_is_counted_apart_and_never_stuck(monkeypatch):
    monkeypatch.setenv("AV_STUCK_ALERT_HOURS", "6")
    s3 = _S3([50.0, 1.0], markers=[("unscanned/find-pages/pages/0.html", "e0")])
    w = av_totals.waiting(s3, "b")
    assert (w.files, w.held) == (1, 1) and w.oldest_hours < 2  # the old one is held
    assert not av_totals.is_stuck(w)
    claims, sent = [], []
    monkeypatch.setattr(
        "src.utils.alert_window.claim", lambda *a, **k: claims.append(1) or True
    )
    monkeypatch.setattr(
        av_totals, "observe_alert", lambda s, e, **k: sent.append(e) or True
    )
    assert av_totals.alert_if_stuck(None, s3, "b") is False
    assert sent == [] and claims == []  # no repeated alert for a file already alerted


def test_a_marker_for_other_bytes_does_not_hold_the_file(monkeypatch):
    s3 = _S3([50.0], markers=[("unscanned/find-pages/pages/0.html", "old-etag")])
    w = av_totals.waiting(s3, "b")
    assert (w.files, w.held) == (1, 0) and av_totals.is_stuck(w)


def test_the_run_line_names_held_files_without_asking_for_action():
    line = av_totals.run_line(
        {"promoted": 1}, {"promoted": 1}, av_totals.Waiting(0, 0.0, False, 2), {}
    )
    assert "2 file(s) held in unscanned/" in line.line
    assert not line.action and not line.empty


def test_an_undelivered_stuck_alert_gives_its_day_back(monkeypatch):
    monkeypatch.setattr("src.utils.alert_window.claim", lambda *a, **k: True)
    released = []
    monkeypatch.setattr(
        "src.utils.alert_window.release", lambda t, k: released.append(k)
    )
    monkeypatch.setattr(av_totals, "observe_alert", lambda *a, **k: False)
    assert av_totals.alert_if_stuck(None, _S3([9.0]), "b") is False
    assert released == [av_totals.STUCK_ALERT_KEY]


def test_a_file_staged_minutes_ago_is_counted_but_asks_nothing_of_anyone():
    """Normal in-flight work is no warning (no benign alerts)."""
    line = av_totals.run_line(
        {"promoted": 1}, {"promoted": 1}, av_totals.Waiting(1, 0.1), {}
    )
    assert "1 file(s) wait in unscanned/" in line.line and not line.action


@pytest.mark.parametrize(
    "w", [av_totals.Waiting(-1, 0.0), av_totals.Waiting(5000, 0.5, True)]
)
def test_a_blind_or_flooded_zone_alerts_whatever_the_age(monkeypatch, w):
    monkeypatch.setattr(av_totals, "waiting", lambda *a: w)
    monkeypatch.setattr("src.utils.alert_window.claim", lambda *a, **k: True)
    sent = []
    monkeypatch.setattr(
        av_totals, "observe_alert", lambda s, e, **k: sent.append(k["note"]) or True
    )
    assert av_totals.alert_if_stuck(None, None, "b") is True
    assert ("could not be listed" in sent[0]) is (w.files < 0)
    assert ("at least 5000" in sent[0]) is w.capped


def test_an_unreadable_error_record_is_said(caplog):
    t = _Table()
    t.fail_reads = True
    assert av_totals.last_errors(t) == {}
    assert "av.last_errors_read_failed status=warn" in caplog.text


def test_files_younger_than_the_limit_do_not_alert(monkeypatch):
    monkeypatch.setattr(
        av_totals, "observe_alert", mock.Mock(side_effect=AssertionError)
    )
    assert av_totals.alert_if_stuck(None, _S3([2.0]), "b") is False


@pytest.mark.parametrize("raw", ["0", "-1", "x", "inf", "1e999", "200", "nan"])
def test_a_bad_stuck_limit_falls_back_to_six_hours(monkeypatch, raw):
    monkeypatch.setenv("AV_STUCK_ALERT_HOURS", raw)
    assert av_totals.stuck_alert_hours() == 6.0


# --- the AV code: who alerts at once ----------------------------------------------------------


def _failed_move(**kw):
    from botocore.exceptions import ClientError

    from src.ingestion import av_scan

    s3 = mock.Mock()
    s3.head_object.side_effect = ClientError({"Error": {"Code": "403"}}, "HeadObject")
    sent, errors = [], {}
    with mock.patch(
        "src.utils.observe.observe_error", lambda s, e, **k: sent.append(k)
    ):
        ok = av_scan._move_object(
            s3,
            "b",
            "unscanned/x",
            "find-pages/x",
            sleep=lambda s: None,
            errors=errors,
            **kw,
        )
    assert ok is None
    return sent[0], errors


def test_a_failed_promotion_is_logged_not_alerted_and_its_code_kept():
    fields, errors = _failed_move()
    assert fields["escalate"] is False and errors == {"403": 1}


def test_a_caller_that_asks_for_an_alert_gets_one():
    fields, _ = _failed_move(alert=True)
    assert fields["escalate"] is True


def test_the_gate_quarantine_and_the_infected_move_ask_for_the_alert():
    """The decision is explicit at the caller, never read from the reason text (review)."""
    from src.ingestion import av_scan

    seen = []
    with mock.patch.object(
        av_scan, "_move_object", lambda *a, **k: seen.append(k.get("alert")) or None
    ):
        av_scan._quarantine(
            mock.Mock(),
            "b",
            "contentrepository/x.pdf",
            reason="av-unscannable",
            region="r",
        )
        with mock.patch.object(av_scan, "_ensure_prefix", return_value=True):
            av_scan._move_infected(
                mock.Mock(), "b", "unscanned/x", "quarantine/x", "Eicar"
            )
    assert seen == [True, True]


def test_the_gate_scanner_outage_alerts_the_drains_does_not():
    from src.ingestion import av_scan

    boom = mock.Mock(scan=mock.Mock(side_effect=RuntimeError("clamav down")))
    for alert in (True, False):
        with mock.patch("src.utils.observe.observe_error") as err:
            av_scan._scan_binaries_failclosed(boom, "b", ["k"], alert=alert)
        assert err.call_args.kwargs["escalate"] is alert


def test_an_outcome_counts_only_what_happens_once_per_file():
    from src.ingestion.av_scan import AvOutcome

    out = AvOutcome(
        clean_keys=["a"],
        quarantined_keys=["v"],
        unscanned_keys=["b", "c"],
        promote_failed_keys=["b"],
    )
    assert out.totals() == {"promoted": 1, "infected": 1}


def test_an_infected_file_whose_move_keeps_failing_is_counted_once(monkeypatch):
    """Two drains fail to move the same infected upload, the third moves it: one infected."""
    from src.ingestion import av_scan

    moves = iter([None, None, "quarantine-v1"])
    monkeypatch.setattr(av_scan, "_move_infected", lambda *a, **k: next(moves))
    monkeypatch.setattr(av_scan, "_submitter_identity", lambda *a: "")
    monkeypatch.setattr(av_scan, "freeze_submitter", lambda *a, **k: None)
    monkeypatch.setattr(av_scan, "reject_to_review", lambda *a, **k: None)
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    t = _Table()
    r = av_scan.ScanResult(
        key="unscanned/uploads/x.pdf", verdict=av_scan.Verdict.INFECTED
    )
    for _ in range(3):
        out = av_scan.AvOutcome()
        av_scan._infected(r, out, mock.Mock(), "b", "r", "uploads/x.pdf")
        av_totals.add(t, out.totals())
    assert av_totals.read(t) == {"infected": 1}


def test_a_failed_infected_delete_is_not_counted_until_it_succeeds(monkeypatch):
    from src.ingestion import av_scan

    monkeypatch.setattr(av_scan, "_mark_infected", lambda *a: True)
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    monkeypatch.setattr(av_scan, "_alert_infected", lambda *a, **k: None)
    s3 = mock.Mock()
    s3.delete_object.side_effect = [RuntimeError("denied"), None]
    r = av_scan.ScanResult(
        key="unscanned/find-pages/x.pdf", verdict=av_scan.Verdict.INFECTED
    )
    counts = []
    for _ in range(2):
        out = av_scan.AvOutcome()
        av_scan._delete_infected(r, out, s3, "b", "find-pages/x.pdf")
        counts.append(out.totals()["infected"])
    assert counts == [0, 1]


@pytest.mark.parametrize("moved, counted", [(False, 0), (True, 1)])
def test_the_gate_counts_an_infected_upload_only_once_it_is_quarantined(
    monkeypatch, moved, counted
):
    """A failed gate quarantine leaves the file at its key; a retried batch scans it again."""
    from src.ingestion import av_scan

    monkeypatch.setattr(av_scan, "_quarantine", lambda *a, **k: moved)
    monkeypatch.setattr(av_scan, "_submitter_identity", lambda *a: "")
    monkeypatch.setattr(av_scan, "freeze_submitter", lambda *a, **k: None)
    r = av_scan.ScanResult(
        key="contentrepository/x.pdf", verdict=av_scan.Verdict.INFECTED
    )
    out = av_scan.AvOutcome()
    av_scan._quarantine_and_freeze(r, out, mock.Mock(), "b", "r")
    assert out.totals()["infected"] == counted and not out.all_clear


def test_merging_chunks_sums_every_list_and_error_code():
    from src.ingestion.av_scan import AvOutcome

    agg = AvOutcome(move_errors={"403": 1})
    agg.merge(
        AvOutcome(
            clean_keys=["a"],
            quarantined_keys=["v", "w"],
            infected_retry_keys=["w"],
            unscanned_keys=["b"],
            promote_failed_keys=["b"],
            move_errors={"403": 2, "SlowDown": 1},
        )
    )
    assert agg.totals() == {"promoted": 1, "infected": 1}
    assert agg.move_errors == {"403": 3, "SlowDown": 1} and agg.promote_failed_keys == [
        "b"
    ]


# --- the trigger Lambda -------------------------------------------------------------------------


@pytest.fixture
def th(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    from lambda_handlers import trigger_handler

    return trigger_handler


def test_the_drain_counts_records_its_errors_and_does_not_alert(th):
    from src.ingestion.av_scan import AvOutcome

    out = AvOutcome(
        unscanned_keys=["b"], promote_failed_keys=["b"], move_errors={"403": 1}
    )
    added, recorded, checked = [], [], []
    with (
        mock.patch("src.ingestion.av_scan.drain_unscanned", return_value=out),
        mock.patch.object(th, "_make_av_scanner"),
        mock.patch.object(th, "observe"),
        mock.patch.object(th, "observe_error") as err,
        mock.patch.object(av_totals, "add", lambda t, c: added.append(c)),
        mock.patch.object(
            av_totals, "set_last_errors", lambda t, e: recorded.append(e)
        ),
        mock.patch.object(av_totals, "alert_if_stuck", lambda *a: checked.append(1)),
    ):
        th._run_av_drain(None)
    assert added == [out.totals()] and recorded == [{"403": 1}] and checked == [1]
    assert all(c.kwargs.get("escalate") is False for c in err.call_args_list)


def test_a_drain_that_fails_still_runs_the_stuck_check(th):
    checked = []
    with (
        mock.patch(
            "src.ingestion.av_scan.drain_unscanned", side_effect=RuntimeError("ecs")
        ),
        mock.patch.object(th, "_make_av_scanner"),
        mock.patch.object(th, "observe"),
        mock.patch.object(av_totals, "alert_if_stuck", lambda *a: checked.append(1)),
    ):
        assert th._run_av_drain(None)["ok"] is False
    assert checked == [1]


def test_the_upload_gate_adds_only_its_infected_files(th):
    """The gate moves nothing it clears, its clean list holds the batch's text files and a
    retried batch is scanned again: only infected files (moved, never seen twice) are counted.
    """
    from src.ingestion.av_scan import AvOutcome

    outcome = AvOutcome(clean_keys=["a", "notes.txt"], quarantined_keys=["v"])
    added = []
    with (
        mock.patch("src.ingestion.av_scan.scan_and_gate", return_value=outcome),
        mock.patch.object(th, "observe_error"),
        mock.patch.object(av_totals, "add", lambda t, c: added.append(c)),
    ):
        th._av_scan_and_filter(["a"], [], [], ["a", "v"])
    assert added == [{"infected": 1}]


@pytest.mark.parametrize("where, alerted", [("gate", True), ("phase_drain", False)])
def test_the_gates_leftovers_alert_the_drains_do_not(th, where, alerted):
    """The gate's held files sit at their own key, outside unscanned/, and leave the batch:
    the stuck backstop never sees them, so the gate alerts (review 2026-12-11)."""
    from src.ingestion.av_scan import AvOutcome

    out = AvOutcome(unscanned_keys=["b", "c"], promote_failed_keys=["b"])
    with mock.patch.object(th, "observe_error") as err:
        th._say_drain_left(out, where=where)
    assert [c.kwargs["escalate"] for c in err.call_args_list] == [alerted, alerted]


def test_a_failed_drain_clears_the_last_move_errors(th):
    recorded = []
    with (
        mock.patch(
            "src.ingestion.av_scan.drain_unscanned", side_effect=RuntimeError("x")
        ),
        mock.patch.object(th, "_make_av_scanner"),
        mock.patch.object(th, "observe"),
        mock.patch.object(
            av_totals, "set_last_errors", lambda t, e: recorded.append(e)
        ),
        mock.patch.object(av_totals, "alert_if_stuck"),
    ):
        th._run_av_drain(None)
    assert recorded == [{}]


@pytest.mark.parametrize(
    "family, notified", [("av-scan", False), ("dev-wwii-phase3-enrich", True)]
)
def test_an_av_scan_launch_sends_no_started_notice(th, family, notified):
    sent = []
    with (
        mock.patch.object(th, "_override_container", return_value="scan"),
        mock.patch.object(th, "_build_env_overrides", return_value=[]),
        mock.patch.object(th, "_launch_plan"),
        mock.patch.object(th, "_run_with_capacity_fallback"),
        mock.patch.object(th, "_notify_launch", lambda *a: sent.append(a)),
        mock.patch.object(th, "observe"),
    ):
        th._launch_ecs_task("td", "av-scan", "", {}, "lock#x", family)
    assert bool(sent) is notified


# --- the ECS wrapper's one AV line --------------------------------------------------------------


@pytest.fixture
def ee(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    import ecs_entrypoint

    return ecs_entrypoint


def _wire(ee, monkeypatch, table, s3):
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)


def test_the_phase_notice_carries_the_av_line(ee, monkeypatch):
    t = _Table({"promoted": 10})
    _wire(ee, monkeypatch, t, _S3([]))
    ee._av_snapshot()
    av_totals.add(t, {"promoted": 2, "infected": 1})
    assert ee._av_section().startswith(
        "\n\nAV since this phase started (all books): 2 promoted, 1 infected"
    )


def test_a_phase_with_no_av_work_adds_nothing(ee, monkeypatch):
    _wire(ee, monkeypatch, _Table({"promoted": 10}), _S3([]))
    ee._av_snapshot()
    assert ee._av_section() == ""


def test_waiting_files_are_named_even_with_no_new_work(ee, monkeypatch):
    _wire(ee, monkeypatch, _Table({"promoted": 10}), _S3([8.0]))
    ee._av_snapshot()
    assert "1 file(s) wait in unscanned/" in ee._av_section()


def test_an_unreadable_table_says_unavailable_and_never_stops_the_notice(
    ee, monkeypatch
):
    t = _Table()
    t.fail_reads = True
    _wire(ee, monkeypatch, t, _S3([]))
    ee._av_snapshot()
    assert "AV totals unavailable" in ee._av_section()
    monkeypatch.setattr(
        ee, "_cache_table", mock.Mock(side_effect=RuntimeError("no table"))
    )
    ee._av_snapshot()  # said, never raises
    assert ee._av_section() == ""


def test_the_failure_notice_carries_the_line_but_not_from_the_watchdog(ee, monkeypatch):
    sent = []
    monkeypatch.setattr(
        ee, "publish_alert", lambda subject, body, **k: sent.append(body) or True
    )
    monkeypatch.setattr(ee, "_mark_stop_alerted", lambda: None)
    monkeypatch.setattr(ee, "_av_section", lambda: "\n\nAV LINE")
    ee._notify_failure("phase3_enrich_data.py", 1)
    ee._notify_failure("phase3_enrich_data.py", -1, av_line=False)
    assert sent[0].endswith("AV LINE") and "AV LINE" not in sent[1]
