"""observe escalation: a failed publish is retried soon, repeats are counted into the next alert,
a book's failure is its own alert, and escalate=False logs without sending."""

from __future__ import annotations

import pytest

import src.utils.observe as obs


@pytest.fixture(autouse=True)
def _slack(monkeypatch):
    monkeypatch.setattr(obs, "_slack_last_sent", {})
    monkeypatch.setattr(obs, "_slack_suppressed", {})
    monkeypatch.setattr(obs, "_window", {"start": 0.0, "sent": 0, "held": 0})
    monkeypatch.setattr(obs, "_publish_down_until", [0.0])
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:1:notify")
    monkeypatch.setenv("OBSERVE_SLACK", "1")


def _publisher(monkeypatch, results):
    sent = []

    def fake(subject, message, *a, **k):
        sent.append(message)
        return results.pop(0) if results else True

    monkeypatch.setattr(obs, "publish_alert", fake)
    return sent


def _at(monkeypatch, t):
    monkeypatch.setattr(obs.time, "time", lambda: t)


def test_failed_publish_retries_after_short_backoff(monkeypatch):
    sent = _publisher(monkeypatch, [False, True])
    _at(monkeypatch, 1000.0)
    obs.observe_error("x", "y")
    _at(monkeypatch, 1000.0 + obs._RETRY_AFTER_FAILED_PUBLISH_S - 1)
    obs.observe_error("x", "y")  # still backing off
    assert len(sent) == 1
    _at(monkeypatch, 1000.0 + obs._RETRY_AFTER_FAILED_PUBLISH_S)
    obs.observe_error("x", "y")  # retried well inside the 300 s window
    assert len(sent) == 2


def test_successful_publish_suppresses_for_window_and_counts_repeats(monkeypatch):
    sent = _publisher(monkeypatch, [])
    _at(monkeypatch, 1000.0)
    obs.observe_error("x", "y")
    for _ in range(3):
        obs.observe_error("x", "y")
    assert len(sent) == 1
    _at(monkeypatch, 1000.0 + obs._SLACK_DEDUP_WINDOW_S)
    obs.observe_error("x", "y")
    assert len(sent) == 2 and "+3 more like this" in sent[1]


def test_repeat_count_survives_a_failed_publish(monkeypatch):
    sent = _publisher(monkeypatch, [True, False, True])
    _at(monkeypatch, 1000.0)
    obs.observe_error("x", "y")
    obs.observe_error("x", "y")  # suppressed: 1 repeat
    _at(monkeypatch, 1000.0 + obs._SLACK_DEDUP_WINDOW_S)
    obs.observe_error("x", "y")  # publish fails: it and the repeat it carried are kept
    _at(
        monkeypatch,
        1000.0 + obs._SLACK_DEDUP_WINDOW_S + obs._RETRY_AFTER_FAILED_PUBLISH_S,
    )
    obs.observe_error("x", "y")
    assert "+2 more like this" in sent[-1]


def test_two_books_are_two_alerts(monkeypatch):
    sent = _publisher(monkeypatch, [])
    _at(monkeypatch, 1000.0)
    obs.observe_error("x", "y", book="A")
    obs.observe_error("x", "y", book="B")
    obs.observe_error("x", "y", book="A")
    assert len(sent) == 2


def test_escalate_false_logs_but_does_not_send(monkeypatch, caplog):
    sent = _publisher(monkeypatch, [])
    with caplog.at_level("ERROR", logger="observe"):
        assert obs.observe_error("x", "y", escalate=False) == "error"
    assert sent == [] and "OBSERV x.y status=error" in caplog.text


def test_per_occurrence_alert_retries_at_once(monkeypatch):
    sent = _publisher(monkeypatch, [False, True])
    _at(monkeypatch, 1000.0)
    assert obs.observe_alert("x", "y", dedup_key="t1") is False
    assert obs.observe_alert("x", "y", dedup_key="t1") is True
    assert len(sent) == 2


def test_flood_cap_holds_back_and_reports(monkeypatch):
    sent = _publisher(monkeypatch, [])
    monkeypatch.setattr(obs, "_MAX_ALERTS_PER_WINDOW", 2)
    monkeypatch.setattr(obs, "_window", {"start": 0.0, "sent": 0, "held": 0})
    _at(monkeypatch, 1000.0)
    for book in ("a", "b", "c", "d"):
        obs.observe_error("x", "y", book=book)
    assert len(sent) == 2
    _at(monkeypatch, 1000.0 + obs._SLACK_DEDUP_WINDOW_S)
    obs.observe_error("x", "z")
    assert len(sent) == 3 and "+2 other alert(s) held back" in sent[2]


def test_circuit_breaker_skips_other_keys_right_after_a_failure(monkeypatch):
    sent = _publisher(monkeypatch, [False])
    _at(monkeypatch, 1000.0)
    obs.observe_error("x", "y")
    obs.observe_error("x", "other")  # SNS just failed: not tried
    assert len(sent) == 1
    assert (
        obs.observe_alert("x", "stop", dedup_key="t") is True
    )  # per-occurrence: tried
    _at(monkeypatch, 1000.0 + obs._RETRY_AFTER_FAILED_PUBLISH_S)
    obs.observe_error("x", "other")
    assert len(sent) == 3 and "+1 more like this" in sent[2]


def test_subject_is_sanitised(monkeypatch):
    subjects = []
    monkeypatch.setattr(
        obs, "publish_alert", lambda subj, msg, *a, **k: subjects.append(subj) or True
    )
    _at(monkeypatch, 1000.0)
    obs.observe_error("sc\nope", "ev\rent")
    assert "\n" not in subjects[0] and "\r" not in subjects[0]


def test_url_for_alert_drops_query_and_fragment():
    assert (
        obs.url_for_alert("https://h.example/p/a?q=secret&id=1#x")
        == "https://h.example/p/a"
    )
    assert obs.url_for_alert("no-scheme/path") == "no-scheme/path"
    assert (
        obs.url_for_alert("https://u:pw@h.example:8443/p") == "https://h.example:8443/p"
    )


def test_cap_never_holds_a_per_occurrence_alert(monkeypatch):
    sent = _publisher(monkeypatch, [])
    monkeypatch.setattr(obs, "_MAX_ALERTS_PER_WINDOW", 1)
    _at(monkeypatch, 1000.0)
    obs.observe_error("x", "a")
    obs.observe_error("x", "b")  # held by the cap
    assert obs.observe_alert("x", "stop", dedup_key="t1") is True
    assert len(sent) == 2


def test_an_undelivered_alert_does_not_use_up_the_cap(monkeypatch):
    sent = _publisher(monkeypatch, [False, True])
    monkeypatch.setattr(obs, "_MAX_ALERTS_PER_WINDOW", 1)
    _at(monkeypatch, 1000.0)
    obs.observe_error("x", "a")  # fails
    _at(monkeypatch, 1000.0 + obs._RETRY_AFTER_FAILED_PUBLISH_S)
    obs.observe_error("x", "b")
    assert len(sent) == 2
