"""Group F4: the last hand-built OBSERV lines of the Phase 0 front end and the yield observer go
through src.utils.observe (status first, actionable warn notes, counted per reason)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from src.utils import observe as obs

OBS = "src.utils.observe"


@pytest.fixture(autouse=True)
def _fresh_counts():
    obs.reset_counted_warnings()
    yield
    obs.reset_counted_warnings()


def test_mdcorrect_ok_is_info_and_error_is_a_counted_warn(caplog):
    from src.ingestion.md_correction import _observe_mdcorrect

    with caplog.at_level(logging.INFO, logger=OBS):
        _observe_mdcorrect(True, "ok")
        _observe_mdcorrect(False, "error", reason="boom")
    assert "OBSERV mdcorrect.applied status=ok" in caplog.text
    assert "OBSERV mdcorrect.applied status=warn" in caplog.text
    assert "reason=boom" in caplog.text and "human review" in caplog.text


def test_pdf_converted_is_ok_not_a_warning(caplog):
    from src.ingestion.pdf_pipeline import STATUS_CONVERTED, _observe_convert_pdf

    with caplog.at_level(logging.INFO, logger=OBS):
        _observe_convert_pdf(Path("a.pdf"), 3, 100, STATUS_CONVERTED)
        _observe_convert_pdf(Path("b.pdf"), 0, 0, "error", note="bad")
    assert "OBSERV convert.pdf status=ok file=a.pdf" in caplog.text
    assert "OBSERV convert.pdf status=warn count=1 file=b.pdf" in caplog.text
    assert "detail=bad" in caplog.text


def test_disposition_routed_and_convert_text_and_translation(caplog):
    from src.ingestion.routing_manifest import _observe_disposition_routed
    from src.ingestion.text_converters import _observe_convert_text
    from src.ingestion.translation import _observe_translation

    with caplog.at_level(logging.INFO, logger=OBS):
        _observe_disposition_routed("s", "t", 2)
        _observe_disposition_routed("s2", "none", 0, status="empty")
        _observe_convert_text(Path("x"), "html", 0, "empty")
        _observe_translation("fr", "translated")
        _observe_translation("fr", "error", reason="grok down")
    text = caplog.text
    assert "OBSERV disposition.routed status=ok" in text
    assert "OBSERV disposition.routed status=warn" in text
    assert "OBSERV convert.text status=warn" in text
    assert "OBSERV translation.normalized status=ok" in text
    assert "OBSERV translation.normalized status=warn" in text
    assert "reason=grok" in text


def test_repeated_failures_of_one_kind_are_counted_not_flooded(caplog):
    from src.ingestion.text_converters import _observe_convert_text

    with caplog.at_level(logging.WARNING, logger=OBS):
        for _ in range(5):
            _observe_convert_text(Path("x"), "html", 0, "empty")
    assert caplog.text.count("OBSERV convert.text status=warn") == 1


def test_yield_verdicts(caplog):
    from src.utils.yield_observer import observe_yield

    with caplog.at_level(logging.INFO, logger=OBS):
        assert observe_yield("places", "E1", 6, 6, 7) == "ok"
        assert observe_yield("places", "E2", 6, 0, 0) == "starvation"
        assert observe_yield("equipment", "E3", 6, 6, 0) == "regression"
    text = caplog.text
    assert "OBSERV yield.places status=ok event_id=E1" in text
    assert "OBSERV yield.places status=warn count=1 event_id=E2" in text
    assert "OBSERV yield.equipment status=warn count=1 event_id=E3" in text
    assert "re-run" in text
