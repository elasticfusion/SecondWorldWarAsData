"""The test suite runs in parallel (pytest-xdist) in scripts/gate.sh (and so the deploy's QA run)
and in CI, always with a FIXED worker count: ``-n auto`` starts one worker per CPU and 24 workers
ran the developer machine out of memory. Parallel runs change which test runs before which, so a
test must not depend on process-global state an earlier test left behind.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
GATE = (ROOT / "scripts" / "gate.sh").read_text()
CI = (ROOT / ".github" / "workflows" / "tests.yml").read_text()


def test_the_gate_runs_a_fixed_number_of_workers():
    assert 'workers="${GATE_TEST_WORKERS:-8}"' in GATE
    assert 'xdist_args="-n $workers"' in GATE
    assert (
        "$xdist_args" in GATE[GATE.index("python -m pytest tests/") :].splitlines()[0]
    )


def test_ci_runs_a_fixed_number_of_workers():
    run = next(line for line in CI.splitlines() if "python -m pytest tests/" in line)
    assert re.search(r"-n [0-9]+\b", run)


@pytest.mark.parametrize("text", [GATE, CI], ids=["gate", "ci"])
def test_no_run_uses_auto_workers(text):
    commands = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert not re.search(r"-n\s*auto|--numprocesses[= ]auto", "\n".join(commands))


def test_xdist_is_a_test_requirement():
    reqs = (ROOT / "requirements-test.txt").read_text()
    assert re.search(r"^pytest-xdist>=", reqs, re.M)


def _env(**extra):
    """This interpreter's python first on PATH (the gate runs in the activated venv)."""
    env = {k: v for k, v in os.environ.items() if k != "GATE_TEST_WORKERS"}
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    return {**env, **extra}


def _workers_block() -> str:
    """The gate's worker-count lines, run on their own."""
    start = GATE.index('workers="${GATE_TEST_WORKERS:-8}"')
    end = GATE.index('echo "  pytest workers: $workers"')
    return GATE[start:end] + 'echo "workers=$workers args=$xdist_args"\n'


@pytest.mark.parametrize(
    "value, args",
    [("", "-n 8"), ("4", "-n 4"), ("0", "")],
    ids=["default", "4", "serial"],
)
def test_the_worker_count_becomes_the_xdist_args(value, args):
    env = _env(GATE_TEST_WORKERS=value) if value else _env()
    out = subprocess.run(
        ["bash", "-c", _workers_block()],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip().endswith(f"args={args}")


@pytest.mark.parametrize("value", ["auto", "-1", "8x"])
def test_a_bad_worker_count_stops_the_gate_and_says_how_to_fix_it(value):
    out = subprocess.run(
        ["bash", "-c", _workers_block()],
        env=_env(GATE_TEST_WORKERS=value),
        capture_output=True,
        text=True,
    )
    assert out.returncode == 1
    assert "not a whole number; set e.g. 8" in out.stdout


def test_a_task_lock_state_left_set_does_not_reach_the_next_test():
    """tests/conftest._fresh_entrypoint_lock_state: every test starts as a fresh task."""
    for state in (
        ee._sigterm_running,
        ee._sync_still_running,
    ):
        assert not state.is_set()
    assert not ee._lock_lost_alerted
    assert not ee._released_locks
    assert not ee._lock_token
    assert ee._lock_owned is True
    # leave all of it set: the fixture's teardown (and the next test's setup) clears it
    ee._sigterm_running.set()
    ee._sync_still_running.set()
    ee._lock_lost_alerted.add("lock#phase3#x")
    ee._released_locks.add("lock#phase3#x")
    ee._lock_token["lock#phase3#x"] = "1"
    ee._lock_owned = False


def test_and_the_next_test_starts_clean():
    test_a_task_lock_state_left_set_does_not_reach_the_next_test()
    ee._sigterm_running.clear()
    ee._sync_still_running.clear()
    ee._lock_lost_alerted.clear()
    ee._released_locks.clear()
    ee._lock_token.clear()
    ee._lock_owned = True


class _Config:
    def __init__(self, log_file):
        self.option = type("Opt", (), {"log_file": log_file})()

    def getoption(self, name, default=None):
        return getattr(self.option, name, default)

    def getini(self, name):
        return "logs/test.log"


def _conftest():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_tests_conftest", ROOT / "tests" / "conftest.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_each_xdist_worker_writes_its_own_log_file(monkeypatch):
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    config = _Config("logs/test.log")
    _conftest().pytest_configure(config)
    assert config.option.log_file == "logs/test-gw3.log"


def test_a_serial_run_keeps_the_one_log_file(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    config = _Config("logs/test.log")
    _conftest().pytest_configure(config)
    assert config.option.log_file == "logs/test.log"


def test_the_ci_test_workflow_has_a_read_only_token():
    import yaml

    workflow = yaml.safe_load(CI)
    assert workflow["permissions"] == {"contents": "read"}
