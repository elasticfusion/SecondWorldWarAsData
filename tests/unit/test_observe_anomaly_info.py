"""observe_anomaly / observe_info (src/utils/observe)."""

from __future__ import annotations

import logging

import pytest

from src.utils import observe as obs


@pytest.fixture(autouse=True)
def _reset():
    obs.reset_alert_state()
    yield
    obs.reset_alert_state()


def test_anomaly_is_an_error_line_with_greppable_token(caplog):
    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        status = obs.observe_anomaly(
            "groups", "zero_enriched", needed=5, enriched=0, note="check Grok"
        )
    assert status == "error"
    text = caplog.text
    assert (
        "OBSERV groups.anomaly status=error kind=zero_enriched needed=5 enriched=0"
        in text
    )
    assert "— check Grok" in text
    assert [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_anomaly_requires_a_note():
    with pytest.raises(TypeError):
        obs.observe_anomaly("groups", "zero_enriched", needed=1)  # type: ignore[call-arg]


def test_anomaly_kind_is_sanitised(caplog):
    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        obs.observe_anomaly("x", "a\nOBSERV fake.event status=ok", note="n")
    assert caplog.text.count("OBSERV ") == 1


def test_anomaly_alerts_once_per_kind(monkeypatch):
    sent = []
    monkeypatch.setattr(obs, "_slack_enabled", lambda: True)
    monkeypatch.setattr(
        obs, "publish_alert", lambda subject, body, **k: sent.append(body) or True
    )
    obs.observe_anomaly("openserp", "finds_failed", note="n", finds_failed=1)
    obs.observe_anomaly("openserp", "pages_not_kept", note="n", pages_not_kept=2)
    obs.observe_anomaly(
        "openserp", "finds_failed", note="n", finds_failed=3
    )  # same kind: held
    assert len(sent) == 2
    assert "kind=finds_failed" in sent[0] and "kind=pages_not_kept" in sent[1]


def test_info_is_status_ok_and_never_escalates(monkeypatch, caplog):
    called = []
    monkeypatch.setattr(obs, "_escalate_to_slack", lambda *a, **k: called.append(a))
    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        status = obs.observe_info("phase", "done", note="all good", n=3)
    assert status == "ok"
    assert "OBSERV phase.done status=ok n=3 — all good" in caplog.text
    assert not called


def test_info_sanitises_values(caplog):
    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        obs.observe_info("phase", "done", who="a\nOBSERV forged.x status=ok")
    assert caplog.text.count("OBSERV ") == 1


def test_controls_and_bidi_overrides_never_reach_the_line():
    from src.utils.observe import _safe, _safe_note

    for out in (
        _safe("a\x1b[31mb\u202ec\x00d\u2066e"),
        _safe_note("a\x1b[31mb\u202ec\x00d"),
    ):
        assert not any(ch in out for ch in "\x1b\u202e\x00\u2066")
