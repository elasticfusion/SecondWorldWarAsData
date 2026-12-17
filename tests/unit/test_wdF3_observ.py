"""Group F3: OBSERV lines go through src.utils.observe; empty batch, content-hash claim failure and
casualty build-failure traceback are observable."""

from __future__ import annotations

import logging

from src.utils import observe as obs


def _reset():
    obs.reset_counted_warnings()


def test_empty_batch_is_not_a_count_mismatch(caplog):
    from src.utils.batch_api import map_results_positionally

    with caplog.at_level(logging.WARNING):
        res = map_results_positionally([], [], batch_id="b")
    assert res.count_mismatch is False and res.failed_ids == [] and res.mapped == {}
    assert "result_count_mismatch" not in caplog.text


def test_results_without_requests_is_still_a_mismatch(caplog):
    from src.utils.batch_api import BatchResult, map_results_positionally

    with caplog.at_level(logging.WARNING):
        res = map_results_positionally([], [BatchResult(request_id="x")], batch_id="b")
    assert res.count_mismatch is True
    assert "result_count_mismatch" in caplog.text


def test_align_emits_status_first_through_observe(caplog):
    from src.utils.batch_api import BatchResult, _aligned

    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        _aligned(["a", "b"], ["a"], [BatchResult(request_id="a")], "bid")
    assert "OBSERV batch.align status=warn batch=bid results=1" in caplog.text
    assert "missing=1" in caplog.text


def test_av_summary_is_warn_not_anomaly_when_quarantined(caplog):
    from src.ingestion import av_scan

    out = av_scan.AvOutcome(quarantined_keys=["q"], unscanned_keys=[])
    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        av_scan._emit_av_summary(out)
    assert "OBSERV av.summary status=warn" in caplog.text
    assert "status=anomaly" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        av_scan._emit_av_summary(av_scan.AvOutcome())
    assert "OBSERV av.summary status=ok" in caplog.text


def test_disposition_routed_status_values(caplog):
    from src.ingestion.disposition_classifier import _observe_classified

    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        _observe_classified("a.pdf", 3, True, 1, 0)
        _observe_classified("b.pdf", 3, True, 0, 0)
    assert "OBSERV disposition.routed status=warn source=a.pdf" in caplog.text
    assert "OBSERV disposition.routed status=ok source=b.pdf" in caplog.text


def test_prestage_summary_warns_on_skipped(caplog):
    from src.ingestion import prestage

    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        prestage._observe_prestage_summary({"phase1": 2, "skip": 1})
    assert "OBSERV prestage.summary status=warn" in caplog.text
    assert "status=anomaly" not in caplog.text


def test_content_hash_claim_failure_is_alerted_and_fails_open(monkeypatch, caplog):
    from src.enrichment import fetch_review as fr

    _reset()

    class Table:
        def put_item(self, **kw):
            raise RuntimeError("throttled")

    monkeypatch.setattr(fr, "_resolve_table", lambda fp: Table())
    with caplog.at_level(logging.WARNING, logger="src.utils.observe"):
        assert fr._claim_content_hash("sha", "src") == fr.CLAIM_ERROR
    assert "OBSERV content_hash.claim_failed status=warn" in caplog.text
    assert "dedup skipped" in caplog.text


def test_casualty_build_failure_names_its_site_at_warning_without_a_traceback(caplog):
    from src.extraction.casualties import _observe_build_failed

    _reset()
    try:
        raise ValueError("boom")
    except ValueError as e:
        with caplog.at_level(logging.WARNING):
            _observe_build_failed("chapter3", "SE1", {"type": "KIA"}, e)
    rec = [r for r in caplog.records if "casualty build failed" in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING and not rec[0].exc_info
    assert (
        "boom" in rec[0].getMessage() and "test_wdF3_observ.py" in rec[0].getMessage()
    )
    assert "chapter=chapter3" in rec[0].getMessage() and "SE1" in rec[0].getMessage()
