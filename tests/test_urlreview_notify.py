"""Phase-3 URL-review notice: only for a run that did NOT complete (a completed run folds the
count into its completion notice), only when pending>0, fail-safe."""

import os

os.environ.setdefault("S3_BUCKET", "test-bucket")
import ecs_entrypoint as E


def test_no_topic_no_publish(monkeypatch):
    monkeypatch.delenv("NOTIFICATION_TOPIC_ARN", raising=False)
    # must simply return without error
    E._notify_url_review_pending()


def test_zero_pending_no_publish(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    monkeypatch.setattr("src.enrichment.fetch_review.list_pending", lambda: [])
    published = {}
    monkeypatch.setattr(E, "publish_alert", _fake_publish(published))
    E._notify_url_review_pending()
    assert "msg" not in published  # nothing published when zero pending


def test_pending_publishes_with_link(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    monkeypatch.setenv("URL_REVIEW_URL", "https://api/app/urlreview")
    monkeypatch.setattr(
        "src.enrichment.fetch_review.list_pending",
        lambda: [{"fetch_event_id": "e1"}, {"fetch_event_id": "e2"}],
    )
    published = {}
    monkeypatch.setattr(E, "publish_alert", _fake_publish(published))
    E._notify_url_review_pending()
    assert published["subject"] == "WWII Pipeline: 2 URL finds await review (B)"
    assert "https://api/app/urlreview" in published["msg"]
    assert "did NOT complete" in published["msg"]
    assert "Phase 3 complete" not in published["msg"]  # the old, false title


def test_a_completed_run_sends_no_second_message(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    monkeypatch.setattr(
        "src.enrichment.fetch_review.list_pending", lambda: [{"fetch_event_id": "e1"}]
    )
    published = {}
    monkeypatch.setattr(E, "publish_alert", _fake_publish(published))
    E._notify_url_review_pending(E._OUTCOME_COMPLETE)
    assert (
        "msg" not in published
    )  # the completion notice carries the count and the link


def test_failsafe_on_error(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    monkeypatch.setattr(
        "src.enrichment.fetch_review.list_pending",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    # must not raise
    E._notify_url_review_pending()


def _fake_publish(published):
    """The one publisher (observe.publish_alert), recorded."""

    def publish(subject, message, topic_arn="", attempts=1):
        published["subject"], published["msg"], published["topic"] = (
            subject,
            message,
            topic_arn,
        )
        return True

    return publish
