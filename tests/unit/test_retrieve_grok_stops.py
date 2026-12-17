"""code-lambda-ecs M4 / deep-ecs-2 M5: a Grok stop (a BaseException) in the retrieve-only wrapper is
caught, alerted once, parks the batch's job (no paid retrieve every poll) and frees the lock.
"""

import os
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from src.utils import grok_models as gm  # noqa: E402
from src.utils import job_queue, stop_cause  # noqa: E402

BATCH = "batch-xyz"


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        tbl = boto3.resource("dynamodb", region_name="us-east-1").Table("t")
        tbl.put_item(
            Item={
                "cache_key": f"batch_job#{BATCH}",
                "batch_id": BATCH,
                "status": "ready",
                "phase": "phase3",
                "book": "BookA",
            }
        )
        monkeypatch.setattr(job_queue, "_get_table", lambda: tbl)
        yield tbl


@pytest.fixture
def ee(table, monkeypatch):
    import ecs_entrypoint as ee

    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_current_phase_script", "phase3_enrich_data.py")
    monkeypatch.setattr(ee, "_stop_alerted", False)
    monkeypatch.setattr(ee, "_config_or_empty", lambda: {})
    calls = {"alerts": [], "locks": [], "leases": 0}
    monkeypatch.setattr(
        ee,
        "_alert_phase_stopped",
        lambda ev, note, **kw: calls["alerts"].append((ev, note, kw)),
    )
    monkeypatch.setattr(
        ee, "_queue_followup", lambda cause, reason: f"[followup {cause}]"
    )
    monkeypatch.setattr(ee, "_remove_lock", lambda ps: calls["locks"].append(ps))
    monkeypatch.setattr(
        ee,
        "_release_nat_lease",
        lambda: calls.__setitem__("leases", calls["leases"] + 1),
    )
    ee.calls = calls
    return ee


def _status(table):
    return table.get_item(Key={"cache_key": f"batch_job#{BATCH}"})["Item"]["status"]


def _claim(table):
    return table.get_item(Key={"cache_key": f"retrieve#{BATCH}"}).get("Item")


@pytest.mark.parametrize(
    "stop,cause,code",
    [
        (gm.GrokUnreachable("down"), "connectivity", stop_cause.EXIT_CONNECTIVITY),
        (gm.GrokFundsExhausted("402"), "funding", stop_cause.EXIT_FUNDING),
    ],
)
def test_an_outage_or_no_funds_parks_the_batch_and_exits_with_its_code(
    ee, table, stop, cause, code, monkeypatch
):
    monkeypatch.setattr(ee, "_cache_batch_answers", mock.Mock(side_effect=stop))
    with pytest.raises(SystemExit) as exit_:
        ee._answers_cached(BATCH)
    assert exit_.value.code == code
    event, note, kw = ee.calls["alerts"][0]
    assert event == f"grok_{cause}" and kw["batch"] == BATCH
    assert f"[followup {cause}]" in note and "retrieved again after" in note
    assert _status(table) == "ready"  # the answers are still at xAI
    # the poller's claim lapses after the retry interval, not the 6 h run claim
    claim = _claim(table)
    assert claim["parked"] and time_left(claim) < 3600
    assert ee.calls["locks"] == ["phase3_enrich_data.py"] and ee.calls["leases"] == 1


def time_left(claim):
    import time

    return int(claim["ttl"]) - int(time.time())


def test_a_retired_model_marks_the_job_failed_with_the_command_to_resume(
    ee, table, monkeypatch
):
    monkeypatch.setattr(
        ee,
        "_cache_batch_answers",
        mock.Mock(side_effect=gm.GrokModelUnavailable("gone")),
    )
    with pytest.raises(SystemExit) as exit_:
        ee._answers_cached(BATCH)
    assert exit_.value.code == stop_cause.EXIT_CONFIG
    event, note, _ = ee.calls["alerts"][0]
    assert event == "grok_model_unavailable"
    assert _status(table) == "failed"  # the poller never retrieves it again
    assert f"update_job_status('{BATCH}', 'ready')" in note and "config.yaml" in note


def test_a_misconfigured_credit_gate_is_a_config_stop_not_a_funding_wait(ee):
    assert ee._grok_stop_cause(gm.GrokGateMisconfigured("no budget")) == "config"
    assert ee._grok_stop_cause(gm.GrokFundsExhausted("402")) == "funding"
    assert ee._grok_stop_cause(gm.ServiceUnreachable("openserp")) == "connectivity"


def test_a_failure_to_park_is_said_not_swallowed(ee, monkeypatch):
    monkeypatch.setattr(
        job_queue, "park_retrieve", mock.Mock(side_effect=RuntimeError("denied"))
    )
    seen = []
    monkeypatch.setattr(ee, "observe_error", lambda s, e, **kw: seen.append((e, kw)))
    out = ee._park_retrieve_job(BATCH, "funding")
    assert "may retry" in out
    assert seen[0][0] == "retrieve_not_parked" and BATCH in seen[0][1]["note"]


def test_the_dispatch_net_catches_a_stop_from_any_wrapper_call(ee, monkeypatch):
    monkeypatch.setattr(
        ee, "run_retrieve_only", mock.Mock(side_effect=gm.GrokUnreachable("down"))
    )
    with pytest.raises(SystemExit) as exit_:
        ee._dispatch(["x", "--retrieve-only", BATCH, "phase3_enrich_data.py"])
    assert exit_.value.code == stop_cause.EXIT_CONNECTIVITY
    assert ee.calls["alerts"][0][2]["batch"] == BATCH
    assert ee.calls["locks"]


def test_the_dispatch_net_outside_a_retrieve_has_no_batch(ee, monkeypatch):
    monkeypatch.setattr(
        ee, "run_phase", mock.Mock(side_effect=gm.GrokFundsExhausted("x"))
    )
    with pytest.raises(SystemExit):
        ee._dispatch(["x", "phase3_enrich_data.py"])
    assert "batch" not in ee.calls["alerts"][0][2]


def test_the_poller_skips_a_parked_batch_and_relaunches_after_the_claim_lapses(
    table, monkeypatch
):
    """The poller's own claim rule (``_claim_retrieve``): a live parked claim blocks it."""
    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "get_dynamo_table", lambda *a, **k: table)
    job_queue.park_retrieve(BATCH, 3000)
    assert batch_poller._claim_retrieve(BATCH) is False
    job_queue.park_retrieve(BATCH, 60)
    table.update_item(
        Key={"cache_key": f"retrieve#{BATCH}"},
        UpdateExpression="SET #t = :t",
        ExpressionAttributeNames={"#t": "ttl"},
        ExpressionAttributeValues={":t": 1},
    )
    assert batch_poller._claim_retrieve(BATCH) is True


# --- round 1 MINOR: backoff on the parked claim, and a stop before the lock is taken ----------


def _stops(table):
    return int(
        table.get_item(Key={"cache_key": f"batch_job#{BATCH}"})["Item"].get(
            "retrieve_stops", 0
        )
    )


def test_each_stop_of_a_batch_doubles_the_parked_wait_up_to_the_cap(table):
    waits = [job_queue.park_retrieve(BATCH, 3000) for _ in range(8)]
    assert waits[:3] == [3000, 6000, 12000]
    assert waits[-1] == job_queue.RETRIEVE_PARK_CAP_S == 12 * 3600
    assert waits == sorted(waits) and _stops(table) == 8
    claim = _claim(table)
    assert claim["parked"] and claim["stops"] == 8
    assert 12 * 3600 - 5 <= time_left(claim) <= 12 * 3600


def test_the_poller_claim_rewrite_keeps_the_count(table, monkeypatch):
    """The count lives on the job row, which the poller's claim put_item does not touch."""
    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "get_dynamo_table", lambda *a, **k: table)
    job_queue.park_retrieve(BATCH, 60)
    table.update_item(
        Key={"cache_key": f"retrieve#{BATCH}"},
        UpdateExpression="SET #t = :t",
        ExpressionAttributeNames={"#t": "ttl"},
        ExpressionAttributeValues={":t": 1},
    )
    assert batch_poller._claim_retrieve(BATCH) is True  # the claim row is rewritten
    assert job_queue.park_retrieve(BATCH, 60) == 120  # the next stop still doubles


def test_a_batch_without_a_job_row_is_parked_for_the_base_wait(table):
    table.delete_item(Key={"cache_key": f"batch_job#{BATCH}"})
    assert job_queue.park_retrieve(BATCH, 3000) == 3000
    assert table.get_item(Key={"cache_key": f"batch_job#{BATCH}"}).get("Item") is None


def test_one_alert_per_stop_says_the_next_wait(ee, table, monkeypatch):
    monkeypatch.setattr(
        ee, "_cache_batch_answers", mock.Mock(side_effect=gm.GrokUnreachable("down"))
    )
    notes = []
    for _ in range(2):
        with pytest.raises(SystemExit):
            ee._answers_cached(BATCH)
        notes.append(ee.calls["alerts"][-1][1])
        ee._stop_alerted = False
    assert len(ee.calls["alerts"]) == 2  # one alert per backoff step
    assert "about 50 minutes" in notes[0] and "about 100 minutes" in notes[1]
    assert "doubles" in notes[0] and "12 hours" in notes[0]


def test_a_phase3_retrieve_stop_before_the_lock_is_taken_never_deletes_a_lock(
    table, monkeypatch
):
    """_stop_for_grok runs before _wait_for_lock: the lock belongs to another run, and the
    unchanged _remove_lock (not the fixture's stub) must leave it alone."""
    import ecs_entrypoint as ee

    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_current_phase_script", "phase3_enrich_data.py")
    monkeypatch.setattr(
        ee, "_lock_owned", False
    )  # run_retrieve_only sets it for phase3
    monkeypatch.setattr(ee, "_released_locks", set())
    monkeypatch.setattr(ee, "_stop_alerted", False)
    monkeypatch.setattr(ee, "_config_or_empty", lambda: {})
    monkeypatch.setattr(ee, "_alert_phase_stopped", lambda *a, **k: None)
    monkeypatch.setattr(ee, "_queue_followup", lambda *a: "")
    monkeypatch.setattr(ee, "_stop_decides_lock", lambda *a: False)
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: None)
    deleted = []
    monkeypatch.setattr(ee, "_delete_lock", lambda *a, **k: deleted.append(a))
    monkeypatch.setattr(ee, "_claim_release", lambda *a, **k: deleted.append("claim"))
    with pytest.raises(SystemExit) as exit_:
        ee._stop_for_grok(gm.GrokFundsExhausted("402"), BATCH)
    assert exit_.value.code == stop_cause.EXIT_FUNDING
    assert deleted == []  # no lock was touched
    assert _claim(table)["parked"]  # but the batch was parked
