"""Owner 2026-12-10: the xAI balance floor holds for the WHOLE run, not only when a phase starts.

The ECS wrapper (the only process holding the billing key) reads the balance during the run; at or
under ``credit_warn_usd`` it warns, and under ``credit_floor_usd`` it writes the funds-stop file
named in the phase's environment (``grok_models.FUNDS_STOP_ENV``). Every later Grok call of the
phase then stops as out of funds (``GrokFundsExhausted``: exit 80, the book deferred ``funding``,
resumed after a top-up). The cumulative ``cost.budget_usd`` gate is off in the deployed config.
"""

import os
from pathlib import Path
from unittest import mock

import pytest
import yaml

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("GROK_API_KEY", "test-key")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import grok_balance as gb  # noqa: E402
from src.utils import grok_models  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _monitor(floor_reached, alerts=None, read=lambda: 99.0):
    return gb.LowBalanceMonitor(
        60.0,
        15,
        (alerts if alerts is not None else []).append,
        lambda r: None,
        read=read,
        floor_usd=50.0,
        floor_reached=floor_reached,
    )


def test_under_the_floor_the_monitor_stops_the_work_once_and_does_not_warn():
    stops, alerts = [], []
    values = iter([49.9, 40.0])
    m = _monitor(stops.append, alerts, read=lambda: next(values))
    m.check()
    m.check()
    assert stops == [49.9] and alerts == []


def test_between_the_floor_and_the_warning_it_warns_and_does_not_stop():
    stops, alerts = [], []
    values = iter([60.0, 50.0, 61.0])
    m = _monitor(stops.append, alerts, read=lambda: next(values))
    m.check(), m.check(), m.check()
    assert alerts == [60.0, 50.0] and stops == []  # the floor itself still runs


def test_a_failed_stop_is_alerted_and_never_raises_into_the_run(monkeypatch):
    sent = []
    monkeypatch.setattr(gb, "observe_error", lambda s, e, **k: sent.append((e, k)))

    def boom(usd):
        raise OSError("disk full")

    assert _monitor(boom, read=lambda: 10.0).check() == 10.0
    [(event, fields)] = sent
    assert (
        event == "floor_stop_failed" and "stop the ECS task by hand" in fields["note"]
    )


def test_no_stop_after_the_phase_ended():
    stops = []
    m = _monitor(stops.append, read=lambda: 1.0)
    m.stop()
    m.check()
    assert stops == []


# --- the phase side ---------------------------------------------------------------------------


def test_no_stop_file_means_calls_go_on(monkeypatch, tmp_path):
    monkeypatch.setenv(grok_models.FUNDS_STOP_ENV, str(tmp_path / "absent"))
    grok_models.ensure_running()
    monkeypatch.delenv(grok_models.FUNDS_STOP_ENV)
    grok_models.ensure_running()


@pytest.mark.parametrize(
    "content, said",
    [
        ("the xAI balance $49.00 is under the $50.00 floor", "$49.00"),
        ("", "under the floor"),  # an empty file still stops
    ],
)
def test_a_stop_file_stops_every_later_call_as_out_of_funds(
    monkeypatch, tmp_path, content, said
):
    stop = tmp_path / "stop"
    stop.write_text(content)
    monkeypatch.setenv(grok_models.FUNDS_STOP_ENV, str(stop))
    with pytest.raises(grok_models.GrokFundsExhausted, match="credit_floor") as e:
        grok_models.ensure_running()
    assert said in str(e.value)
    with pytest.raises(grok_models.GrokFundsExhausted):  # and the next one
        grok_models.ensure_running()


def test_an_unreadable_stop_file_still_stops(monkeypatch, tmp_path):
    monkeypatch.setenv(
        grok_models.FUNDS_STOP_ENV, str(tmp_path)
    )  # a directory: unreadable
    with pytest.raises(grok_models.GrokFundsExhausted, match="unreadable"):
        grok_models.ensure_running()


def test_a_batch_is_not_submitted_once_the_floor_stopped_the_run(monkeypatch, tmp_path):
    from src.grok_client import GrokClient

    stop = tmp_path / "stop"
    stop.write_text("under the floor")
    monkeypatch.setenv(grok_models.FUNDS_STOP_ENV, str(stop))
    monkeypatch.delenv("CACHE_TABLE", raising=False)
    c = GrokClient(cache_dir=tmp_path / "cache", batch_mode=True)
    c._config = {}
    from tests.test_batch_credit_wiring import _fake_request
    from src.utils.batch_api import BatchSplit

    collector = mock.MagicMock()
    collector.requests = [_fake_request("z" * 100, "events")]
    collector.__len__ = lambda self: 1
    collector.write_jsonl = mock.MagicMock(return_value=1)
    collector.split = lambda: BatchSplit([collector], [100], [])  # one part: no split
    c._batch_collector = collector
    with mock.patch("src.utils.credit_gate.reserve") as reserve:
        with mock.patch("src.utils.batch_api.submit_batch") as low_submit:
            with pytest.raises(grok_models.GrokFundsExhausted):
                c.submit_batch(batch_name="test")
    reserve.assert_not_called()
    low_submit.assert_not_called()


# --- the ECS wrapper --------------------------------------------------------------------------


def test_the_wrapper_writes_the_stop_file_under_the_floor(monkeypatch, tmp_path):
    monkeypatch.setattr(ee, "_config_or_empty", lambda: {})
    monkeypatch.setattr(gb.LowBalanceMonitor, "start", lambda self: None)
    said = []
    monkeypatch.setattr(ee, "observe", lambda s, e, **k: said.append((e, k)))
    stop = tmp_path / "stop"
    m = ee._start_balance_monitor("phase3_enrich_data.py", stop)
    m._read = lambda: 49.5
    m.check()
    assert "$49.50" in stop.read_text() and "$50.00 floor" in stop.read_text()
    assert "floor_reached" in [e for e, _ in said]
    monkeypatch.setenv(grok_models.FUNDS_STOP_ENV, str(stop))
    with pytest.raises(grok_models.GrokFundsExhausted):
        grok_models.ensure_running()  # what the phase does on its next Grok call


def test_run_phase_names_the_stop_file_in_the_phase_environment(monkeypatch):
    from tests.test_phase3_lock_release import _stub_run_phase_to_failure

    _stub_run_phase_to_failure(monkeypatch, [])
    seen = {}

    def child(cmd, env):
        seen.update(env)
        return mock.Mock(returncode=1)

    monkeypatch.setattr(ee, "_run_child", child)
    given = []
    monkeypatch.setattr(
        ee, "_start_balance_monitor", lambda s, f=None: given.append(f) or None
    )
    with pytest.raises(SystemExit):
        ee.run_phase("phase3_enrich_data.py", [])
    assert seen[grok_models.FUNDS_STOP_ENV] == str(given[0])
    assert grok_models.FUNDS_STOP_ENV not in os.environ  # the phase's env only


def test_the_example_config_has_the_owners_funding_settings():
    cfg = yaml.safe_load((ROOT / "config.yaml.example").read_text())
    assert gb.thresholds(cfg) == (50.0, 60.0, 15)
    assert cfg["cost"]["credit_gating"] is False


def test_the_floor_is_checked_on_the_call_that_ends_a_transient_stop(
    monkeypatch, tmp_path
):
    """An outage stop that expires must not let one call out unchecked (review 2026-12-10)."""
    with pytest.raises(grok_models.GrokUnreachable):
        grok_models.stop_run(grok_models.GrokUnreachable, "test", "network down")
    stop = tmp_path / "stop"
    stop.write_text("under the floor")
    monkeypatch.setenv(grok_models.FUNDS_STOP_ENV, str(stop))
    grok_models._stopped["transient"]["until"] = 0  # the outage stop has expired
    with pytest.raises(grok_models.GrokFundsExhausted, match="credit_floor"):
        grok_models.ensure_running()


def test_the_stop_text_is_logged_as_one_line(monkeypatch, tmp_path):
    stop = tmp_path / "stop"
    stop.write_text("under the floor\nFAKE LOG LINE\x1b[31m")
    monkeypatch.setenv(grok_models.FUNDS_STOP_ENV, str(stop))
    with pytest.raises(grok_models.GrokFundsExhausted) as e:
        grok_models.ensure_running()
    assert "\n" not in str(e.value)


def test_each_phase_run_gets_its_own_stop_file():
    assert ee._funds_stop_file() != ee._funds_stop_file()
