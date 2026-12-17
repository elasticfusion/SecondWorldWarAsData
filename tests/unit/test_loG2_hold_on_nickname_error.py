"""loG2: NicknameTableError (and BatchModeCollecting) must hold the step, never become a dropped
record; drain_enrichment_futures re-raises run-stops; the dedup marker only advances for detectors
that succeeded."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.dedup.unit_key import NicknameTableError
from src.extraction import casualties, logistics
from src.extraction._entity_common import drain_enrichment_futures
from src.grok_client import BatchModeCollecting
from src.utils.grok_models import GrokFundsExhausted


def _event(tmp_path):
    f = tmp_path / "event.json"
    f.write_text(
        json.dumps(
            {
                "Book": "b",
                "Chapter": "c",
                "Event": {
                    "EventID": "E1",
                    "Sub-events": [{"Sub-eventID": "S1"}],
                },
            }
        )
    )
    return f


@pytest.mark.parametrize("exc", [NicknameTableError("missing"), BatchModeCollecting])
def test_casualties_build_propagates(tmp_path, monkeypatch, exc):
    monkeypatch.setattr(
        casualties, "_ask_casualties", lambda *a, **k: {"S1": [{"x": 1}]}
    )
    monkeypatch.setattr(casualties, "_build_casualty", MagicMock(side_effect=exc))
    inner = getattr(
        casualties.extract_casualties, "__wrapped__", casualties.extract_casualties
    )
    with pytest.raises(type(exc) if not isinstance(exc, type) else exc):
        inner(_event(tmp_path), tmp_path, MagicMock())


def test_casualties_ordinary_error_still_dropped_and_alerted(tmp_path, monkeypatch):
    monkeypatch.setattr(
        casualties, "_ask_casualties", lambda *a, **k: {"S1": [{"x": 1}]}
    )
    monkeypatch.setattr(
        casualties, "_build_casualty", MagicMock(side_effect=ValueError("bad"))
    )
    seen = []
    monkeypatch.setattr(
        casualties, "observe_error", lambda *a, **k: seen.append((a, k))
    )
    inner = getattr(
        casualties.extract_casualties, "__wrapped__", casualties.extract_casualties
    )
    from src.utils.chunked_extract import ChunksDropped

    with patch("src.extraction.casualty_provenance.report_drop") as report:
        with pytest.raises(ChunksDropped):  # the event is not marked processed
            inner(_event(tmp_path), tmp_path, MagicMock())
    assert report.call_args.args[1] == "code"  # our parser's failure, reported per item
    assert any("items_dropped_event" in a for a, _ in seen)


@pytest.mark.parametrize("exc", [NicknameTableError("missing"), BatchModeCollecting])
def test_logistics_save_propagates(monkeypatch, exc):
    monkeypatch.setattr(logistics, "_build_logistics_data", MagicMock(side_effect=exc))
    ext = SimpleNamespace(
        category="general",
        type="supply_shortage",
        date_start=None,
        description="d",
        original_text="t",
    )
    with pytest.raises(type(exc) if not isinstance(exc, type) else exc):
        logistics._save_extraction(ext, {}, {}, (None,) * 6, MagicMock(), set())


def test_logistics_ordinary_error_returns_false(monkeypatch):
    monkeypatch.setattr(
        logistics, "_build_logistics_data", MagicMock(side_effect=ValueError("x"))
    )
    ext = SimpleNamespace(
        category="general",
        type="supply_shortage",
        date_start=None,
        description="d",
        original_text="t",
    )
    assert (
        logistics._save_extraction(ext, {}, {}, (None,) * 6, MagicMock(), set())
        is False
    )


class _F:
    def __init__(self, stem):
        self.stem = stem


def _drain(fns, workers=1):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fn): _F(f"i{i}") for i, fn in enumerate(fns)}
        return drain_enrichment_futures(futures, len(fns), "widget")


def _raiser(exc):
    def fn():
        raise exc

    return fn


def test_drain_reraises_nickname_error_after_draining():
    ran = []
    with pytest.raises(NicknameTableError):
        _drain([_raiser(NicknameTableError("x")), lambda: ran.append(1) or True])


def test_drain_reraises_grok_run_stop():
    with pytest.raises(GrokFundsExhausted):
        _drain([_raiser(GrokFundsExhausted("no funds")), lambda: True])


def test_drain_ordinary_error_is_best_effort():
    assert _drain([_raiser(ValueError("x")), lambda: True]) == 1


def test_dedup_marker_not_advanced_for_failed_detector(monkeypatch):
    os.environ.setdefault("S3_BUCKET", "test-bucket")
    import ecs_entrypoint as ep

    monkeypatch.delenv("NOTIFICATION_TOPIC_ARN", raising=False)
    monkeypatch.setattr(ep, "_generate_places_coords", lambda: None)
    monkeypatch.setattr(ep, "_auto_merge_exact_duplicates", lambda: None)
    monkeypatch.setattr(ep, "_s3_client", MagicMock)
    marked = []
    monkeypatch.setattr(
        "src.dedup.incremental.set_last_dedup_run", lambda t: marked.append(t)
    )
    monkeypatch.setattr(
        ep.subprocess,
        "run",
        lambda cmd, **k: SimpleNamespace(
            returncode=1 if cmd[2].endswith("places_v2") else 0
        ),
    )
    ep._execute_dedup_scripts()
    assert sorted(marked) == ["equipment", "groups", "people"]


def test_cancelled_futures_after_a_stop_are_not_failed_items():
    from concurrent.futures import Future
    from pathlib import Path
    from unittest import mock

    from src.dedup.unit_key import NicknameTableError
    from src.extraction import _entity_common as ec

    stop, cancelled = Future(), Future()
    stop.set_exception(NicknameTableError("t"))
    cancelled.cancel()
    cancelled.set_running_or_notify_cancel()  # what an executor worker does on dequeue
    futures = {stop: Path("a.json"), cancelled: Path("b.json")}
    with mock.patch.object(ec, "_warn_item_failed") as warn:
        try:
            ec.drain_enrichment_futures(futures, 2, "group")
        except NicknameTableError:
            pass
    warn.assert_not_called()
