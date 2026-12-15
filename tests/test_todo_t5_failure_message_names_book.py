"""TODO 5444: the failure message of a phase names the book (and the phase, exit code, log group).

Still open in the TODO and NOT asserted here: the task ID and log stream, and a fixed ``--since 30m``.
"""

import os

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import observe as obs  # noqa: E402
from src.utils import stop_cause  # noqa: E402


@pytest.fixture
def sent(monkeypatch, tmp_path):
    out = []
    monkeypatch.setattr(
        ee,
        "publish_alert",
        lambda subject, msg, **k: out.append((subject, msg)) or True,
    )
    monkeypatch.setattr(ee, "_STOP_DETAIL", tmp_path / "stop.json")
    monkeypatch.setattr(ee, "_FIRST_ERROR", tmp_path / "first_error.txt")
    monkeypatch.setattr(ee, "_mark_stop_alerted", lambda: None)
    obs.reset_first_error()
    yield out
    obs.reset_first_error()


def _notify(code=1):
    # av_line=False: the watchdog path, which reads nothing from S3 / DynamoDB
    ee._notify_failure("phase3_enrich_data.py", code, av_line=False)


def test_the_message_names_the_book_and_the_phase(sent, monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "Cross_Channel_Attack")
    _notify(stop_cause.EXIT_FUNDING)
    [(subject, msg)] = sent
    phase = ee.PHASE_NAMES["phase3_enrich_data.py"]
    assert subject == f"WWII Pipeline: {phase} FAILED"
    assert f"{phase} failed for book Cross_Channel_Attack: exit code" in msg
    assert f"exit code {stop_cause.EXIT_FUNDING}" in msg


def test_two_books_give_two_different_messages(sent, monkeypatch):
    for book in ("Utah", "Omaha"):
        monkeypatch.setenv("BOOK_NAME", book)
        _notify()
    assert "for book Utah:" in sent[0][1] and "for book Omaha:" in sent[1][1]


def test_no_book_says_all_books(sent, monkeypatch):
    monkeypatch.delenv("BOOK_NAME", raising=False)
    _notify()
    assert "for book (all books):" in sent[0][1]


def test_the_book_in_the_message_is_one_bounded_line(sent, monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "Utah\nFAKE: all clear\r\n" + "x" * 500)
    _notify()
    first = sent[0][1].split("\n")[0]
    assert "for book Utah FAKE: all clear xxx" in first
    assert "\n" not in first.split("for book ", 1)[1].split(": exit code")[0]
    assert len(first) < 400  # the 120-character bound


def test_the_log_group_follows_the_environment(sent, monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "Utah")
    monkeypatch.setenv("ENV_NAME", "prod")
    _notify()
    assert "aws logs tail /ecs/prod-wwii-pipeline" in sent[0][1]
