"""O6b-3: converted OBSERV lines keep a valid status and never escalate to Slack by accident."""

import logging

import pytest

from src.utils import observe as obs


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(
        obs, "_escalate_to_slack", lambda *a, **k: calls.append(a) or True
    )
    return calls


def test_a_billed_call_logs_ok_with_the_http_status_not_an_escalation(sent, caplog):
    from src import grok_client

    with caplog.at_level(logging.INFO):
        grok_client._billed_call_said("t", 0.5, 500, released=True)
    assert (
        "OBSERV credit_gate.billed_call status=ok http_status=500 what=t" in caplog.text
    )
    assert sent == []


def test_a_warn_with_a_note_does_not_escalate(sent, caplog):
    obs.observe(
        "convert",
        "text",
        status="warn",
        kind="html",
        note="the raw HTML is converted without cleaning: check the source markup",
    )
    assert "OBSERV convert.text status=warn kind=html" in caplog.text
    assert sent == []


def test_a_drain_summary_with_unscanned_files_warns_not_errors(sent):
    assert obs.observe("av", "drain_summary", status="warn", unscanned=3) == "warn"
    assert sent == []


def test_an_unsafe_slug_is_said_with_an_action(caplog):
    from src.ingestion import book_slug

    with caplog.at_level(logging.WARNING):
        assert (
            book_slug._validated("../x", "contentrepository/../x") == book_slug.UNKNOWN
        )
    assert "OBSERV book.slug_rejected status=warn" in caplog.text
    assert "rename the upload" in caplog.text


def test_the_hand_converted_run_scope_skip_is_a_warning(tmp_path, caplog):
    from src.utils import run_scope

    with caplog.at_level(logging.WARNING):
        assert run_scope.record_scope(tmp_path, "Book", -1) is False
    assert "OBSERV run_scope.record status=warn reason=bad_count" in caplog.text
