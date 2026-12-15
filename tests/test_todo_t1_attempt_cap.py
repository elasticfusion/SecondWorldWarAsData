"""TODO 3357: Phase 3 batch mode is attempt-counted. ``run_submit_only`` (called straight from
``--submit-only``) and the resume path (``_begin_phase3_resume``) go through the REAL
``_claim_enrich_attempt`` and ``pending_queue.claim_attempt`` (moto DynamoDB), so the cap
``queue.phase3_max_attempts`` is enforced, not mocked away."""

import os

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import pending_queue as pq  # noqa: E402

BOOK = "Utah_Beach"
CAP = 2
SCRIPT = "phase3_enrich.py"


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        t = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="dev-wwii-api-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield t


@pytest.fixture(autouse=True)
def task(monkeypatch, table):
    """A Phase 3 task for BOOK with cap CAP; per-task state clean; only the real claim runs."""
    monkeypatch.setenv("BOOK_NAME", BOOK)
    monkeypatch.setenv("ECS_TASK_ID", "task-1")
    monkeypatch.setattr(ee, "_current_phase_script", SCRIPT)
    monkeypatch.setattr(ee, "_attempt_claimed", False)
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr(ee, "_mark_task", lambda **kw: None)
    monkeypatch.setattr(ee, "_attempt_of", {})
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda *a, **k: {"queue": {"phase3_max_attempts": CAP}},
    )
    yield
    ee._sigterm_running.clear()


def _attempts(table):
    row = table.get_item(Key={"cache_key": f"pending#enrich#{BOOK}"}).get("Item")
    return row


class _Reached(Exception):
    pass


def test_cap_comes_from_queue_setting():
    assert pq.max_attempts({"queue": {"phase3_max_attempts": CAP}}) == CAP


def test_run_submit_only_counts_attempt_and_runs_under_the_cap(table, monkeypatch):
    monkeypatch.setattr(
        ee, "_acquire_nat_lease", lambda: (_ for _ in ()).throw(_Reached())
    )
    with pytest.raises(_Reached):  # got past the claim, up to the NAT lease
        ee.run_submit_only(SCRIPT, [])
    assert int(_attempts(table)["attempts"]) == 1
    assert ee._attempt_claimed is True
    assert ee._attempt_of == {"n": 1, "cap": CAP}


def test_run_submit_only_refuses_past_the_cap_and_defers_not_drops(table, monkeypatch):
    for _ in range(CAP):
        assert pq.claim_attempt(table, BOOK, CAP)[1] is True
    removed = []
    monkeypatch.setattr(ee, "_remove_lock", lambda s, *a, **k: removed.append(s))
    monkeypatch.setattr(
        ee, "_acquire_nat_lease", lambda: pytest.fail("ran past the attempt cap")
    )
    monkeypatch.setattr(
        ee, "_prepare_task", lambda s: pytest.fail("ran past the attempt cap")
    )
    monkeypatch.setattr(
        ee, "_run_child", lambda *a, **k: pytest.fail("ran past the attempt cap")
    )
    with pytest.raises(SystemExit) as exc:
        ee.run_submit_only(SCRIPT, [])
    assert exc.value.code == 0
    assert removed == [SCRIPT]
    row = _attempts(table)
    assert int(row["attempts"]) == CAP + 1
    assert row["defer_cause"] == "failure"  # kept and deferred, never dropped


def test_run_submit_only_does_not_count_twice_when_run_phase_claimed(
    table, monkeypatch
):
    monkeypatch.setattr(ee, "_attempt_claimed", True)  # run_phase's claim already made
    monkeypatch.setattr(
        ee, "_acquire_nat_lease", lambda: (_ for _ in ()).throw(_Reached())
    )
    with pytest.raises(_Reached):
        ee.run_submit_only(SCRIPT, [])
    assert _attempts(table) is None


def _resume_stubs(monkeypatch):
    monkeypatch.setattr(ee, "_acquire_nat_lease", lambda: None)
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: None)
    monkeypatch.setattr(ee, "_wait_for_lock", lambda s: True)
    monkeypatch.setattr(ee, "_book_batches_still_out", lambda b: False)
    monkeypatch.setattr(ee, "_preflight_schema_upgrade", lambda: None)
    monkeypatch.setattr(ee, "_preflight_balance_check", lambda s: None)
    monkeypatch.setattr(ee, "_preflight_credit_check", lambda: None)
    monkeypatch.setattr(ee, "_start_openserp_if_needed", lambda s: None)
    removed = []
    monkeypatch.setattr(ee, "_remove_lock", lambda s, *a, **k: removed.append(s))
    return removed


def test_resume_claims_an_attempt_under_the_cap(table, monkeypatch):
    removed = _resume_stubs(monkeypatch)
    assert ee._begin_phase3_resume(SCRIPT) is True
    assert int(_attempts(table)["attempts"]) == 1
    assert ee._attempt_claimed is True
    assert removed == []  # the lock stays with the resumed run


def test_resume_is_refused_past_the_cap_and_gives_the_lock_back(table, monkeypatch):
    for _ in range(CAP):
        assert pq.claim_attempt(table, BOOK, CAP)[1] is True
    removed = _resume_stubs(monkeypatch)
    monkeypatch.setattr(
        ee, "_preflight_credit_check", lambda: pytest.fail("resumed past the cap")
    )
    assert ee._begin_phase3_resume(SCRIPT) is False
    assert removed == [SCRIPT]
    row = _attempts(table)
    assert int(row["attempts"]) == CAP + 1 and row["defer_cause"] == "failure"
    assert ee._attempt_claimed is False


def test_resume_holding_no_lock_claims_no_attempt(table, monkeypatch):
    _resume_stubs(monkeypatch)
    monkeypatch.setattr(ee, "_wait_for_lock", lambda s: False)
    assert ee._begin_phase3_resume(SCRIPT) is False
    assert _attempts(table) is None  # "a task waiting holds no attempt"
