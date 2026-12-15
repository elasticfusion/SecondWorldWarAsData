"""run_enrichment_step: a start line, the warnings/errors logged while the step ran, a warning
when nothing was enriched but errors were logged, a non-count result said, and a failed step
logged status=error without a second alert (the run's failure alert names it)."""

from __future__ import annotations

import logging

import phase3_enrich_data as p3
import src.utils.observe as obs


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "observe"]


def test_start_and_end_lines_carry_counts(caplog):
    stats: dict = {}

    def step():
        logging.getLogger("x").warning("one item skipped")
        return 3

    with caplog.at_level(logging.INFO):
        assert p3.run_enrichment_step(stats, "s", step) == 3
    lines = _lines(caplog)
    assert any(
        line.startswith("OBSERV phase3.step_start status=ok name=s") for line in lines
    )
    end = [line for line in lines if line.startswith("OBSERV phase3.step ")][-1]
    assert "status=ok" in end and "enriched=3" in end and "warnings=1" in end
    assert stats["s"] == {"enriched": 3, "status": "ok"}


def test_zero_with_errors_is_a_warning(caplog):
    def step():
        logging.getLogger("x").error("item failed")
        return 0

    with caplog.at_level(logging.INFO):
        p3.run_enrichment_step({}, "s", step)
    end = [line for line in _lines(caplog) if line.startswith("OBSERV phase3.step ")][
        -1
    ]
    assert "status=warn" in end and "errors=1" in end


def test_non_count_result_is_said(caplog):
    with caplog.at_level(logging.INFO):
        assert p3.run_enrichment_step({}, "s", lambda: None) == 0
    end = [line for line in _lines(caplog) if line.startswith("OBSERV phase3.step ")][
        -1
    ]
    assert "status=warn" in end and "result=NoneType" in end


def test_failed_step_is_logged_not_sent(monkeypatch, caplog):
    sent = []
    monkeypatch.setattr(obs, "_escalate_to_slack", lambda *a: sent.append(a) or True)

    def boom():
        raise RuntimeError("bad")

    stats: dict = {}
    with caplog.at_level(logging.INFO):
        assert p3.run_enrichment_step(stats, "s", boom) == 0
    end = [line for line in _lines(caplog) if line.startswith("OBSERV phase3.step ")][
        -1
    ]
    assert "status=error" in end and "name=s" in end
    assert sent == [] and stats["s"]["status"] == "error"


def test_tally_handler_removed():
    root = logging.getLogger()
    before = list(root.handlers)
    p3.run_enrichment_step({}, "s", lambda: 1)
    assert root.handlers == before
