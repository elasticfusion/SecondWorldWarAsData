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
        clean_keys=[], quarantined_keys=[], unscanned_keys=["b"], more=False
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
