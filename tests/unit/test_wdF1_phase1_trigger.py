"""Group F1: phase1 chapter traceback names book+chapter; trigger AV paths report unscanned."""

import logging
from types import SimpleNamespace
from unittest import mock

import phase1_parse


def test_chapter_traceback_line_names_book_and_chapter(caplog):
    group = SimpleNamespace(chapter_number=7)
    with caplog.at_level(logging.ERROR):
        try:
            raise ValueError("x")
        except ValueError as e:
            phase1_parse._chapter_error(logging.getLogger("p1"), "Some_Book", group, e)
    rec = [r for r in caplog.records if "traceback" in r.getMessage()][0]
    assert "book=Some_Book" in rec.getMessage() and "chapter=7" in rec.getMessage()
    assert rec.exc_info and rec.levelno == logging.ERROR


def test_av_gate_reports_unscanned_keys():
    from lambda_handlers import trigger_handler as th

    outcome = SimpleNamespace(
        clean_keys=["a"], quarantined_keys=[], unscanned_keys=["b", "c"]
    )
    with (
        mock.patch("src.ingestion.av_scan.scan_and_gate", return_value=outcome),
        mock.patch.object(th, "observe_error") as err,
    ):
        out = th._av_scan_and_filter(["a", "b"], ["c"], [], ["a", "b", "c"])
    assert out[0] == ["a"] and out[1] == []
    assert err.call_args.args[:2] == ("av", "gate_unscanned")
    assert err.call_args.kwargs["count"] == 2 and err.call_args.kwargs["note"]


def test_drain_reports_unscanned_keys():
    from lambda_handlers import trigger_handler as th

    out = SimpleNamespace(
        clean_keys=[],
        quarantined_keys=[],
        unscanned_keys=["b"],
        promote_failed_keys=[],
        more=False,
    )
    with (
        mock.patch("src.ingestion.av_scan.drain_unscanned", return_value=out),
        mock.patch.object(th, "_make_av_scanner"),
        mock.patch.object(th, "observe") as ob,
        mock.patch.object(th, "observe_error") as err,
    ):
        res = th._run_av_drain(None)
    assert res["ok"]
    assert ob.call_args.kwargs["unscanned"] == 1
    assert err.call_args.args[:2] == ("av", "phase_drain_unscanned")


def test_drain_says_a_failed_promotion_apart_from_no_verdict():
    """2026-12-11: 16 scanner-clean find pages whose promotion failed (the role could not read
    the copy back) were reported as "the scanner gave no verdict" - pointing at ClamAV.
    """
    from lambda_handlers import trigger_handler as th

    out = SimpleNamespace(
        clean_keys=[],
        quarantined_keys=[],
        unscanned_keys=["a", "b", "c"],
        promote_failed_keys=["a", "b"],
        more=False,
    )
    with (
        mock.patch("src.ingestion.av_scan.drain_unscanned", return_value=out),
        mock.patch.object(th, "_make_av_scanner"),
        mock.patch.object(th, "observe"),
        mock.patch.object(th, "observe_error") as err,
    ):
        th._run_av_drain(None)
    said = {c.args[1]: c.kwargs["count"] for c in err.call_args_list}
    assert said == {"phase_drain_promote_failed": 2, "phase_drain_unscanned": 1}


def test_the_upload_gate_says_a_failed_promotion_apart_too():
    from lambda_handlers import trigger_handler as th

    outcome = SimpleNamespace(
        clean_keys=["a"],
        quarantined_keys=[],
        unscanned_keys=["b", "c"],
        promote_failed_keys=["b"],
    )
    with (
        mock.patch("src.ingestion.av_scan.scan_and_gate", return_value=outcome),
        mock.patch.object(th, "observe_error") as err,
    ):
        th._av_scan_and_filter(["a", "b"], ["c"], [], ["a", "b", "c"])
    said = {c.args[1]: c.kwargs["count"] for c in err.call_args_list}
    assert said == {"gate_promote_failed": 1, "gate_unscanned": 1}
