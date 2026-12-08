"""O5: batch submission/count-mismatch and openserp_worker failures alert via observe."""

import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import openserp_worker as w
import src.utils.batch_api as ba


@pytest.fixture
def calls(monkeypatch):
    rec = []
    for mod in (ba, w):
        monkeypatch.setattr(
            mod,
            "observe_error",
            lambda *a, **k: rec.append(("error", a, k)),
            raising=False,
        )
    monkeypatch.setattr(
        w, "observe_warn_counted", lambda *a, **k: rec.append(("warn", a, k))
    )
    monkeypatch.setattr(w, "observe", lambda *a, **k: rec.append(("obs", a, k)))
    return rec


def test_count_mismatch_alerts_with_counts(calls):
    r = ba.map_results_positionally([("a", "t"), ("b", "t")], [], batch_id="B1")
    assert r.count_mismatch and r.failed_ids == ["a", "b"]
    kind, a, k = calls[0]
    assert a == ("batch", "result_count_mismatch")
    assert (k["expected"], k["got"], k["batch_id"]) == (2, 0, "B1")
    assert k["note"]


def test_cancelled_batch_emits_submission_error(calls):
    with pytest.raises(ba.BatchSubmissionError):
        ba.check_batch_submission_ok({"cancel_by_xai_message": "bad"}, "B2", 3, 0, True)
    assert calls[0][1] == ("batch", "submission_error")
    assert calls[0][2]["batch_id"] == "B2"


def test_size_ceiling_emits_submission_error(calls, monkeypatch, tmp_path):
    # 0 is refused as a limit (bad_limits): use 1 with two requests to hit the ceiling
    monkeypatch.setenv("BATCH_MAX_REQUESTS", "1")
    c = ba.BatchCollector()
    c.requests = [MagicMock(), MagicMock()]
    with pytest.raises(ba.BatchSubmissionError):
        c.write_jsonl(tmp_path / "x.jsonl")
    assert calls[0][1] == ("batch", "submission_error")


def test_metric_filter_matches_stable_line():
    text = Path("cloudformation/events.yaml").read_text()
    m = re.search(
        r"BatchSubmissionErrorMetricFilter:.*?FilterPattern: '(.*?)'\n", text, re.S
    )
    assert m and m.group(1) == '"OBSERV batch.submission_error"'


def test_misconfigured_alerts_and_exits_2(calls, monkeypatch):
    monkeypatch.delenv("OPENSERP_WORK_QUEUE_URL", raising=False)
    monkeypatch.setattr(w, "_install_sigterm", lambda: None)
    assert w.main() == 2
    assert calls[0][1] == ("openserp_worker", "misconfigured")
    assert calls[0][2]["note"]


def test_outage_alerts(calls, monkeypatch):
    import src.enrichment.openserp_enrichment as oe
    from src.utils.grok_models import ServiceUnreachable

    monkeypatch.setattr(w, "parse_searches", lambda b: [("q", False, 0, 1)])
    monkeypatch.setattr(
        oe, "prefetch_search", MagicMock(side_effect=ServiceUnreachable("x"))
    )
    monkeypatch.setattr(oe, "reset_circuit", lambda: None)
    monkeypatch.setattr(w._shutdown, "wait", lambda s: False)
    assert w.process_message({"entity_type": "person"}, "http://x") == "defer"
    assert calls[0][1] == ("openserp_worker", "openserp_down")


def test_cycle_summary_and_bad_body(calls, monkeypatch):
    w._shutdown.clear()
    sqs = MagicMock()
    sqs.receive_message.side_effect = [
        {"Messages": [{"ReceiptHandle": "r", "Body": "not json"}]},
        {},
    ]
    assert w.run_worker(sqs, "q", "http://x", idle_exit_polls=1) == 0
    assert any(c[0] == "warn" and c[1][1] == "undecodable_body" for c in calls)
    summ = [c for c in calls if c[0] == "obs"]
    assert len(summ) == 1 and summ[0][2]["status"] == "warn"
    assert summ[0][2]["bad_envelope"] == 1


def test_cycle_summary_ok(calls):
    w._shutdown.clear()
    sqs = MagicMock()
    sqs.receive_message.return_value = {}
    w.run_worker(sqs, "q", "http://x", idle_exit_polls=1)
    assert calls[-1][2]["status"] == "ok"
