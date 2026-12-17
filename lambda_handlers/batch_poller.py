"""Lambda handler: poll Grok batch API for pending jobs.

Triggered by EventBridge schedule (every 15-30 min).
Checks all pending batch jobs, updates status, and triggers
ECS retrieve task when a batch completes.
"""

import logging
import os
import time

from typing import Any

import boto3

from src.utils.record_lock import condition_failed
from src.utils.aws_clients import cache_table_name, get_aws_region, get_dynamo_table
from src.utils import job_queue, nat_lease
from src.utils.observe import (
    observe,
    observe_error,
    observe_warn_counted,
    publish_alert,
)

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ENV_NAME = os.getenv("ENV_NAME", "dev")
REGION = get_aws_region()
CLUSTER = os.getenv("ECS_CLUSTER", f"{ENV_NAME}-wwii-pipeline")
CACHE_TABLE = cache_table_name()
NOTIFICATION_TOPIC_ARN = os.getenv("NOTIFICATION_TOPIC_ARN", "")
# A completed batch with an error fraction >= this % triggers an operator alert (the batch still
# proceeds on its successful fraction, but the lost fraction must not vanish silently).
_PARTIAL_FAILURE_ALERT_PCT = float(os.getenv("BATCH_PARTIAL_FAILURE_ALERT_PCT", "10"))
# An "in_task" job is a batch a running task waits for (up to batch.in_task_wait_minutes, 5).
# Older than this, the task died during its wait (spot reclaim): adopt the batch as pending.
# Must stay above the in-task wait.
_IN_TASK_ADOPT_S = int(os.getenv("BATCH_IN_TASK_ADOPT_SECONDS", str(2 * 3600)))


_DEADLINE = [0.0]  # this invocation's end, so the NAT wait fits in the Lambda's time
_DEADLINE_MARGIN_S = (
    60  # kept for run_task, the claim and the notice after the NAT wait
)


def _nat_read_timeout_s() -> int:
    """The read timeout for a synchronous nat-manager create: below what is left of this Lambda
    (a create can run 300 s; the default 310 s timeout inside a 300 s Lambda was killed by the
    runtime first), keeping ``_DEADLINE_MARGIN_S`` for run_task, the claim and the notice.
    0: not enough time is left to invoke at all (the caller reports not_ready).
    """
    left = _DEADLINE[0] - time.time() if _DEADLINE[0] else None
    return nat_lease.read_timeout_for(left, _DEADLINE_MARGIN_S)


def handler(event, _context):
    """Poll pending batch jobs OR trigger a new submit-only ECS task.

    EventBridge schedule → polls pending jobs.
    Direct invoke with {"action": "submit", "phase": "phase3", "book": "..."} → launches submit task.
    """
    action = event.get("action", "poll")
    remaining = getattr(_context, "get_remaining_time_in_millis", None)
    _DEADLINE[0] = time.time() + remaining() / 1000.0 if remaining else 0.0

    if action == "submit":
        return _handle_submit(event)

    # Default: poll pending jobs
    api_key = _get_api_key()
    if not api_key:
        logger.error("No GROK_API_KEY available")
        return {"error": "no api key"}

    jobs = _get_pending_jobs()
    if not jobs:
        logger.info("No pending batch jobs")
        return {"checked": 0}

    logger.info("Checking %d pending batch job(s)", len(jobs))
    results = {"checked": len(jobs), "complete": 0, "pending": 0, "failed": 0}

    for job in jobs:
        if results.get("xai_unavailable"):
            results["pending"] += 1  # xAI is away: the rest wait for the next poll
            continue
        _poll_one_job(job, api_key, results)

    logger.info("Results: %s", results)
    return results


def _poll_one_job(job: dict, api_key: str, results: dict) -> None:
    """Poll one pending batch job and update ``results`` in place. Preserves the ready/complete/
    failed/pending dispatch + the _mark_ready claim semantics exactly."""
    # "ready" jobs already confirmed complete — just retry retrieve
    if job.get("status") == "ready":
        if _trigger_retrieve(job):
            results["complete"] += 1
        else:
            results["pending"] += 1
        return
    status = _check_batch_status(
        api_key, job["batch_id"], int(job.get("submitted_at", 0))
    )
    if status == "complete":
        if _mark_ready(job["batch_id"]):
            if _trigger_retrieve(job):
                results["complete"] += 1
            else:
                results["pending"] += 1  # retrieve failed, will retry next poll
        else:
            results["pending"] += 1  # another invocation handling it
    elif status == "unavailable":
        results["pending"] += 1
        results["xai_unavailable"] = True
    elif status == "failed":
        _mark_failed(job["batch_id"])
        _notify(f"Batch {job['batch_id']} FAILED ({job.get('book', '?')})")
        results["failed"] += 1
    else:
        results["pending"] += 1
        # Notify if batch has been pending >4h
        _check_stalled(job, api_key)


def _handle_submit(event: dict) -> dict:
    """Create networking and launch ECS submit-only task."""
    phase = event.get("phase", "phase3")
    book = event.get("book", "unknown")
    phase_script = "phase2_extract.py" if phase == "phase2" else "phase3_enrich_data.py"
    held = _credit_hold_reply(phase, book)
    if held:
        return held

    # Create networking first
    read_timeout = _nat_read_timeout_s()
    if not read_timeout:
        observe_error(
            "batch",
            "submit_nat_no_time",
            phase=phase,
            book=book,
            note="too little of this Lambda's time is left to ask nat-manager for the NAT, so "
            "no submit task was started: re-invoke the submit",
        )
        return {"error": "networking not ready: no time left", "status": "not_ready"}
    try:
        answer = nat_lease.invoke_nat_manager(
            {"action": "create"},
            env_name=ENV_NAME,
            read_timeout_s=read_timeout,
        )
    except Exception as e:  # noqa: BLE001 - said below, the submit is not started
        observe_error(
            "batch",
            "submit_nat_invoke_failed",
            phase=phase,
            book=book,
            error=type(e).__name__,
            note="the nat-manager create invoke failed, so no submit task was started: "
            "check the nat-manager Lambda log, then re-invoke the submit",
        )
        return {"error": f"networking failed: {e}"}
    if answer is None:  # FunctionError (said by the helper)
        observe_error(
            "batch",
            "submit_nat_create_failed",
            phase=phase,
            book=book,
            note="the nat-manager create failed (FunctionError), so no submit task was "
            "started: read the nat-manager Lambda log, then re-invoke the submit",
        )
        return {"error": "networking failed: nat-manager returned a FunctionError"}
    logger.info("Networking create answered %s for submit task", answer.get("status"))

    # Launch ECS task with --submit-only
    ecs = boto3.client("ecs", region_name=REGION)
    task_def = (
        f"{ENV_NAME}-wwii-phase2-extract"
        if phase == "phase2"
        else f"{ENV_NAME}-wwii-phase3-enrich"
    )

    try:
        resp = ecs.run_task(
            cluster=CLUSTER,
            taskDefinition=task_def,
            count=1,
            capacityProviderStrategy=[
                {"capacityProvider": "FARGATE_SPOT", "weight": 4, "base": 0},
                {"capacityProvider": "FARGATE", "weight": 1, "base": 0},
            ],
            networkConfiguration=_get_network_config(),
            overrides={
                "containerOverrides": [
                    {
                        "name": "pipeline",
                        "command": [
                            "--submit-only",
                            phase_script,
                        ],
                        "environment": [
                            {"name": "BOOK_NAME", "value": book},
                        ],
                    }
                ]
            },
        )
        if not resp.get("tasks") or resp.get("failures"):
            # ECS placement failure (FARGATE_SPOT capacity/quota) — run_task does not raise.
            observe_error(
                "batch",
                "submit_task_not_placed",
                phase=phase,
                book=book,
                failures=str(resp.get("failures"))[:200],
                note="ECS placed no submit task (Fargate Spot capacity or quota), so the "
                "batch was NOT submitted: re-invoke the submit later, or check the ECS "
                "service quotas",
            )
            return {"error": f"run_task placed no task: {resp.get('failures')}"}
        task_arn = resp["tasks"][0]["taskArn"]
        logger.info("Started submit task %s (%s/%s)", task_arn, phase, book)
        return {"task_arn": task_arn, "phase": phase, "book": book}
    except Exception as e:  # noqa: BLE001 - said, returned to the invoker
        observe_error(
            "batch",
            "submit_task_start_failed",
            phase=phase,
            book=book,
            error=type(e).__name__,
            note="the submit task could not be started, so the batch was NOT submitted: check "
            "the poller role's ecs:RunTask / iam:PassRole and the network config, then "
            "re-invoke the submit",
        )
        return {"error": str(e)}


def _credit_hold_reply(phase: str, book: str) -> dict:
    """Task 1.1e: a submit task spends Grok credit, so under the floor it is not started (it
    would only stop at its preflight). This is a direct operator invoke with no queue, so the
    reply says so and what to do; the alert goes out too. {} = go ahead (also when the balance
    cannot be read, or the gate itself fails: the task's preflight decides)."""
    try:
        from src.utils import credit_hold
        from src.utils.aws_clients import get_dynamo_table
        from src.utils.config import load_config

        table = get_dynamo_table(region=REGION)
        allowed, usd, floor = credit_hold.launch_allowed(
            table, credit_hold.lambda_client(), load_config() or {}
        )
        if allowed or usd is None:
            return {}
        credit_hold.alert_held(table, usd, floor, f"batch submit {phase} {book}")
    except Exception as e:  # noqa: BLE001 - the gate only saves cost
        observe(
            "credit",
            "submit_gate_failed",
            status="warn",
            err=type(e).__name__,
            note="starting the submit task; its preflight decides",
        )
        return {}
    observe(
        "credit",
        "submit_held",
        status="ok",
        phase=phase,
        book=book,
        usd=round(usd, 2),
    )
    return {
        "status": "held",
        "phase": phase,
        "book": book,
        "balance_usd": round(usd, 2),
        "floor_usd": floor,
        "message": "xAI credit is under the floor: no submit task was started. Top up at "
        "https://console.x.ai, then invoke this submit again",
    }


def _get_api_key() -> str:
    """Get Grok API key from Secrets Manager."""
    secret_id = os.getenv("SECRETS_ID", "")
    if not secret_id:
        return os.getenv("GROK_API_KEY", "")
    sm = boto3.client("secretsmanager", region_name=REGION)
    return sm.get_secret_value(SecretId=secret_id)["SecretString"]


def _get_pending_jobs() -> list:
    """Scan DynamoDB for pending or ready batch jobs, and adopt orphaned in-task ones."""
    table = get_dynamo_table(CACHE_TABLE, region=REGION)
    items = []
    kwargs = {
        "FilterExpression": (
            "begins_with(cache_key, :prefix) AND #s IN (:pending, :ready, :in_task)"
        ),
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": {
            ":prefix": "batch_job#",
            ":pending": "pending",
            ":ready": "ready",
            ":in_task": "in_task",
        },
    }
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return [job for job in items if _pollable(job, table)]


def _pollable(job: dict, table: Any) -> bool:
    """pending / ready jobs are polled. An in_task job is left to the task waiting for it -
    unless it is older than _IN_TASK_ADOPT_S (that task died during its wait): then it is adopted
    as pending (alerted) so its answers are retrieved, not paid for and lost."""
    import time

    if job.get("status") != "in_task":
        return True
    age = int(time.time()) - int(job.get("submitted_at", 0) or 0)
    if age < _IN_TASK_ADOPT_S:
        return False
    try:
        table.update_item(
            Key={"cache_key": job["cache_key"]},
            UpdateExpression="SET #s = :pending",
            ConditionExpression="#s = :in_task",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":pending": "pending", ":in_task": "in_task"},
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - conditional miss: the task settled it meanwhile
        logger.info("in_task job %s not adopted: %s", job.get("batch_id"), e)
        return False
    observe_error(
        "batch",
        "in_task_adopted",
        batch=job.get("batch_id", ""),
        book=job.get("book", ""),
        age_min=age // 60,
        note="the task waiting for this batch ended without settling it (e.g. spot reclaim): "
        "the poller retrieves it and resumes the book",
    )
    job["status"] = "pending"
    return True


POLL_TRIES = 2


def _note_xai_unavailable(batch_id: str, stop: Exception) -> None:
    """xAI did not answer the poll (an outage or no credit): the batch is NOT failed. Logged per
    batch; the operator alert comes once per hour from the counted warning."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "batch",
        "xai_unavailable",
        key=("funding" if getattr(stop, "funding", False) else "outage",),
        every=4,
        note=(
            "xAI did not answer the batch status check (outage or no credit): the batch is "
            "kept pending and polled again. Check status.x.ai and the xAI credit balance"
        ),
        batch_id=batch_id,
        reason=str(stop)[:80],
    )


def _cancelled_or_never_ingested(
    batch: dict, batch_id: str, submitted_at: int, total: int
) -> bool:
    """xAI cancelled the batch, or it holds no request well after submission (its file was
    rejected at validation): the ONE rule the in-task path uses
    (``batch_api.check_batch_submission_ok``). Logged with xAI's reason."""
    from src.utils import batch_api

    grace = bool(submitted_at) and time.time() - int(submitted_at) > 3600
    try:
        # "submitted" is unknown here: 1 = something was sent (a job row exists for it)
        batch_api.check_batch_submission_ok(batch, batch_id, 1, total, grace)
    except batch_api.BatchSubmissionError as e:
        logger.warning("Batch %s will never be answered: %s", batch_id[:12], e)
        return True
    return False


def _check_batch_status(api_key: str, batch_id: str, submitted_at: int = 0) -> str:
    """Check batch status via Grok API. Returns 'complete', 'pending', or 'failed'."""

    from src.utils import batch_api

    try:
        try:
            # the shared xAI outage policy (task 1.2f); 2 tries: this Lambda polls again soon.
            # stop=False: no process-wide Grok stop in a warm Lambda
            batch = batch_api.get_batch(
                api_key, batch_id, timeout=15, tries=POLL_TRIES, stop=False
            )
        except batch_api.XaiUnavailable as away:
            _note_xai_unavailable(batch_id, away)
            return "unavailable"  # the batch lives on at xAI: polled again next time
        state = batch.get("state", {})
        total = state.get("num_requests", 0)
        success = state.get("num_success", 0)
        error = state.get("num_error", 0)
        if _cancelled_or_never_ingested(batch, batch_id, submitted_at, total):
            return "failed"  # nothing will ever be answered: never "still waiting"

        logger.info(
            "Batch %s: %d/%d (%d ok, %d err)",
            batch_id[:12],
            success + error,
            total,
            success,
            error,
        )
        # timing statistics: a batch that outlives its task is still timed (written on change)
        try:  # never changes the batch's status: a failure here is only a lost statistic
            from src.utils import batch_stats

            batch_stats.record_progress(
                batch_id,
                success + error,
                total,
                success,
                error,
                source="poller",
                submitted_at=int(submitted_at) if submitted_at else None,
            )
        except Exception as stats_err:  # noqa: BLE001
            observe(
                "batch_stats",
                "write_failed",
                status="warn",
                op="poller",
                err=type(stats_err).__name__,
            )

        if total > 0 and success + error >= total:
            return _classify_complete_batch(batch_id, success, error, total)

        stuck = _force_complete_if_stuck(batch_id, submitted_at, success, error, total)
        if stuck:
            return stuck
        return "pending"
    except Exception as e:
        # #12: a status-check error returns the 'pending' SKIP sentinel so we don't
        # mark a batch failed on a transient fault — but that made a genuinely broken
        # status check INDISTINGUISHABLE from a still-running batch (it silently re-polls
        # forever). Emit a canonical, greppable, Slack-escalating anomaly at the point of
        # loss so a persistent status-check failure is visible, not swallowed as "running".
        observe_error(
            "batch",
            "status_check_error",
            note="Grok batch status check failed — treating as pending (may mask a stuck batch)",
            batch_id=batch_id,
            reason=type(e).__name__,
        )
        logger.error("Failed to check batch %s: %s", batch_id, e)
        return "pending"  # don't mark failed on transient errors


def _classify_complete_batch(
    batch_id: str, success: int, error: int, total: int
) -> str:
    """All requests accounted for (success+error>=total): 'failed' if all errored, else 'complete'
    (+ OBSERV & an operator alert when the error FRACTION is non-trivial, so a partial failure is
    visible instead of vanishing)."""
    if error >= total:
        return "failed"
    if error > 0:
        err_pct = 100.0 * error / total
        observe(
            "batch",
            "partial_failure",
            status="warn",
            batch=batch_id[:12],
            error=error,
            total=total,
            error_pct=round(err_pct),
        )
        if err_pct >= _PARTIAL_FAILURE_ALERT_PCT:
            _alert_partial_batch_failure(batch_id, success, error, total)
    return "complete"


def _force_complete_if_stuck(
    batch_id: str, submitted_at: int, success: int, error: int, total: int
):
    """If a batch is >24h old with some successes but NOT fully done, force it 'complete' so the
    pipeline proceeds — with a LOUD alert, because the ecs retrieve mapper count-mismatches the
    partial result set and discards it (falling back to a full LIVE re-extract), so the missing
    fraction + wasted batch work must not be silent. Returns 'complete' or None."""
    import time

    if not (submitted_at and success > 0):
        return None
    age_hours = (time.time() - submitted_at) / 3600
    if age_hours <= 24:
        return None
    missing = max(total - (success + error), 0)
    observe(
        "batch",
        "force_complete_stuck",
        status="warn",
        batch=batch_id[:12],
        age_h=round(age_hours),
        got=success + error,
        total=total,
        missing=missing,
        note="the batch is force-completed; the missing results are re-requested",
    )
    if missing > 0:
        _notify(
            f"⚠️ Batch {batch_id[:12]} force-completed after {age_hours:.0f}h STUCK: "
            f"{success + error}/{total} done, {missing} MISSING. The retrieve will fall "
            f"back to a live re-extract for this book (paid batch work partially wasted) "
            f"— investigate the stuck batch."
        )
    return "complete"


def _mark_ready(batch_id: str) -> bool:
    """Atomically update job status to ready. Returns True if this invocation claimed it."""
    import time

    table = get_dynamo_table(CACHE_TABLE, region=REGION)
    try:
        table.update_item(
            Key={"cache_key": f"batch_job#{batch_id}"},
            UpdateExpression="SET #s = :new_status, completed_at = :ts",
            ConditionExpression="#s = :expected",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":new_status": "ready",
                ":expected": "pending",
                ":ts": int(time.time()),
            },
        )
        return True
    except Exception as e:  # noqa: BLE001 - only the lost-claim case is expected
        if not condition_failed(e):
            raise
        logger.info("Job %s already claimed by another invocation", batch_id)
        return False


def _mark_failed(batch_id: str) -> None:
    """Update job status to failed."""
    import time

    table = get_dynamo_table(CACHE_TABLE, region=REGION)
    table.update_item(
        Key={"cache_key": f"batch_job#{batch_id}"},
        UpdateExpression="SET #s = :status, completed_at = :ts",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":status": "failed", ":ts": int(time.time())},
    )


# A claim covers the launch (one Lambda run, <= 300 s) until the task is started, then the
# retrieve's run. A Lambda that dies mid-launch (timeout) left a 6 h claim that blocked the
# batch's retrieve for 6 h (2026-11-11): the claim is short until the launch, and an EXPIRED
# claim is taken over (DynamoDB's TTL deletion can lag by up to two days).
_LAUNCH_CLAIM_S = 900
_RUN_CLAIM_S = 21600  # 6 h > max retrieve runtime


def _claim_retrieve(batch_id: str) -> bool:
    """Atomically claim the retrieve for THIS batch (per-batch, not per-phase).

    Returns True if this invocation won the claim (should launch), False if
    another invocation already owns this batch's retrieve (skip — do NOT count as
    complete). Short until the task is launched (``_hold_retrieve``), and an expired claim is
    re-claimed, so a crashed launch is retried on a later poll. This replaces
    the old per-phase 'is any retrieve task RUNNING?' guard, which serialized ALL
    books' retrievals behind one task and falsely reported success (§3.4)."""
    import time as _t

    table = get_dynamo_table(CACHE_TABLE, region=REGION)
    now = int(_t.time())
    try:
        table.put_item(
            Item={
                "cache_key": job_queue.retrieve_claim_key(batch_id),
                "ttl": now + _LAUNCH_CLAIM_S,
                "claimed_at": now,
            },
            ConditionExpression="attribute_not_exists(cache_key) OR #ttl < :now",
            ExpressionAttributeNames={"#ttl": "ttl"},
            ExpressionAttributeValues={":now": now},
        )
        return True
    except Exception as e:  # noqa: BLE001 - only the held-claim case is expected
        if not condition_failed(e):
            raise
        return False


def _hold_retrieve(batch_id: str, attempts: int = 3) -> bool:
    """The retrieve task started: keep the claim for its run. If it cannot be extended the
    15-min launch claim lapses while the task runs and a later poll could start a second
    retrieve of the batch - said loudly."""
    import time as _t

    last = "unknown"
    for attempt in range(attempts):
        try:
            get_dynamo_table(CACHE_TABLE, region=REGION).update_item(
                Key={"cache_key": job_queue.retrieve_claim_key(batch_id)},
                UpdateExpression="SET #ttl = :ttl",
                ExpressionAttributeNames={"#ttl": "ttl"},
                ExpressionAttributeValues={":ttl": int(_t.time()) + _RUN_CLAIM_S},
            )
            return True
        except Exception as e:  # noqa: BLE001
            last = type(e).__name__
            if attempt < attempts - 1:
                _t.sleep(1)
    observe_error(
        "batch",
        "retrieve_claim_not_held",
        note=(
            "the retrieve task started but its claim could not be extended: after 15 min a later "
            "poll may start a SECOND retrieve of this batch (extend retrieve#<batch> by hand)"
        ),
        batch_id=batch_id,
        reason=last,
    )
    return False


def _release_retrieve(batch_id: str) -> None:
    """Release a per-batch retrieve claim (on launch failure, so it retries)."""
    try:
        get_dynamo_table(CACHE_TABLE, region=REGION).delete_item(
            Key={"cache_key": job_queue.retrieve_claim_key(batch_id)}
        )
    except Exception as e:
        logger.warning("Failed to release retrieve claim %s: %s", batch_id, e)


def _retrieve_env(job: dict) -> list:
    """The retrieve task's environment: the book, and the submitting run's chapter scope (a
    resumed Phase 2 run stays on the chapters it was started for)."""
    env = [{"name": "BOOK_NAME", "value": job.get("book", "unknown")}]
    if job.get("chapters"):
        env.append({"name": "PHASE2_CHAPTERS", "value": job["chapters"]})
    return env


def _create_nat_for_retrieve(batch_id: str) -> bool:
    """Ask nat-manager (synchronously) for the NAT a retrieve task needs. True when it answered
    ``ready``; False when it did not, or no time is left to ask (not_ready): the caller then
    waits for the NAT itself."""
    read_timeout = _nat_read_timeout_s()
    try:
        if not read_timeout:
            raise TimeoutError("no time left for the nat-manager create")
        answer = nat_lease.invoke_nat_manager(
            {"action": "create"},
            env_name=ENV_NAME,
            read_timeout_s=read_timeout,
        )
        return (answer or {}).get("status") == "ready"
    except Exception as e:  # noqa: BLE001 - the NAT wait still runs
        observe_warn_counted(
            "batch",
            "retrieve_nat_invoke_failed",
            key=(batch_id,),
            batch=batch_id,
            error=type(e).__name__,
            note="the nat-manager create invoke failed; the poller waits for the NAT instead. "
            "If retrieve tasks then fail to start, check the nat-manager Lambda log",
        )
        return False


def _trigger_retrieve(job: dict) -> bool:
    """Start ECS task in retrieve-only mode for the completed batch. Returns True
    only if THIS invocation actually launched (or a launch is genuinely owned)."""
    batch_id = job["batch_id"]
    phase = job.get("phase", "phase3")
    phase_script = "phase2_extract.py" if phase == "phase2" else "phase3_enrich_data.py"

    # Per-batch claim (§3.4): concurrent retrieves for DIFFERENT batches are allowed
    # (bounded elsewhere by the pool cap); a duplicate poll for the SAME batch is
    # denied. Do NOT return True for a batch we didn't retrieve.
    if not _claim_retrieve(batch_id):
        logger.info("Retrieve already claimed for batch %s, skipping", batch_id)
        return False  # not retrieved by us — caller counts as pending, retries

    task_def = (
        f"{ENV_NAME}-wwii-phase2-extract"
        if phase == "phase2"
        else f"{ENV_NAME}-wwii-phase3-enrich"
    )

    # First, ensure networking is up
    nat_ready = _create_nat_for_retrieve(batch_id)

    # Wait for NAT only if the manager did not already report it ready (it blocks until the NAT
    # and its route are up, ~3 min from cold: waiting again overran the 300 s Lambda, 2026-11-11)
    if not nat_ready:
        _wait_for_nat()

    # Launch ECS task with --retrieve-only
    ecs = boto3.client("ecs", region_name=REGION)

    try:
        resp = ecs.run_task(
            cluster=CLUSTER,
            taskDefinition=task_def,
            count=1,
            capacityProviderStrategy=[
                {"capacityProvider": "FARGATE_SPOT", "weight": 4, "base": 0},
                {"capacityProvider": "FARGATE", "weight": 1, "base": 0},
            ],
            networkConfiguration=_get_network_config(),
            overrides={
                "containerOverrides": [
                    {
                        "name": "pipeline",
                        "command": [
                            "--retrieve-only",
                            batch_id,
                            phase_script,
                        ],
                        "environment": _retrieve_env(job),
                    }
                ]
            },
        )
        if not resp.get("tasks") or resp.get("failures"):
            # ECS placement failure (FARGATE_SPOT capacity) — run_task does not raise. Release the
            # claim so a later poll re-claims + retries, and return False so the batch is NOT
            # counted retrieved/complete with nothing actually running (§1.0d H1/H2).
            logger.error(
                "Retrieve task placed no task for %s (failures=%s) — releasing claim",
                batch_id,
                resp.get("failures"),
            )
            _release_retrieve(batch_id)
            _notify(
                f"Batch {batch_id} complete but retrieve task FAILED to place "
                f"(capacity); will retry next poll."
            )
            return False
        task_arn = resp["tasks"][0]["taskArn"]
        logger.info("Started retrieve task %s for batch %s", task_arn, batch_id)
        _hold_retrieve(
            batch_id
        )  # launched: hold the claim for the retrieve's whole run
        _notify(
            f"Batch {batch_id} complete ({job.get('book', '?')}, "
            f"{job.get('request_count', '?')} reqs). Retrieve task started."
        )
        return True
    except Exception as e:
        logger.error("Failed to start retrieve task for %s: %s", batch_id, e)
        _release_retrieve(batch_id)  # let a later poll retry this batch
        _notify(f"Batch {batch_id} complete but FAILED to start retrieve: {e}")
        return False


def _wait_for_nat(max_seconds: int = None) -> None:
    """Poll until NAT gateway is available."""
    if max_seconds is None:
        max_seconds = int(os.environ.get("NAT_WAIT_SECONDS", "180"))
    if _DEADLINE[0]:  # never wait past the Lambda's own deadline
        max_seconds = min(
            max_seconds, int(_DEADLINE[0] - time.time() - _DEADLINE_MARGIN_S)
        )
    ec2 = boto3.client("ec2", region_name=REGION)

    for _ in range(max(0, max_seconds) // 10):
        try:
            resp = ec2.describe_nat_gateways(
                Filters=[
                    # the nat-manager's own tag (it was 'Project=wwii-pipeline', which no NAT
                    # carries: every wait ran its full 180 s)
                    {"Name": "tag:Name", "Values": [f"{ENV_NAME}-nat"]},
                    {"Name": "state", "Values": ["available", "pending"]},
                ]
            )
            gateways = resp.get("NatGateways", [])
            if any(g["State"] == "available" for g in gateways):
                logger.info("Networking ready for retrieve task")
                return
        except Exception as e:  # noqa: BLE001 - counted; the wait goes on
            observe_warn_counted(
                "batch",
                "nat_check_failed",
                key=(type(e).__name__,),
                error=type(e).__name__,
                note="the poller cannot read the NAT state (ec2:DescribeNatGateways); "
                "the retrieve task is launched without waiting. Check the poller role",
            )
        time.sleep(10)
    logger.warning("NAT not available after %ds — launching task anyway", max_seconds)


def _get_network_config() -> dict:
    """Build Fargate network configuration from environment."""
    subnets = [
        s.strip() for s in os.getenv("PRIVATE_SUBNET_IDS", "").split(",") if s.strip()
    ]
    sg = os.getenv("SECURITY_GROUP_ID", "")
    return {
        "awsvpcConfiguration": {
            "subnets": subnets,
            "securityGroups": [sg] if sg else [],
            "assignPublicIp": "DISABLED",
        }
    }


def _check_stalled(job: dict, api_key: str) -> None:
    """Send notification if batch has been pending >4h with progress info."""
    import time

    submitted_at = int(job.get("submitted_at", 0))
    if not submitted_at:
        return
    age_hours = (time.time() - submitted_at) / 3600
    if age_hours < 4:
        return
    # Rate-limit to once per whole elapsed-hour, robust to the poll cadence (the old
    # `int(age_hours)==int(age_hours-5/60)` assumed a 5-min poll; the real schedule is 15-30 min, so
    # the hour boundary often fell BETWEEN polls and the alert was silently skipped). Track the last
    # notified whole-hour on the job item and only notify when the current hour is newer.
    cur_hour = int(age_hours)
    last_hour = int(job.get("last_stall_notify_hour", 0))
    if cur_hour <= last_hour:
        return  # already notified for this (or a later) elapsed-hour

    # Get current progress from API
    total = int(job.get("request_count", 0))
    completed = 0
    from src.utils import batch_api

    try:
        state = batch_api.get_batch(
            api_key, job["batch_id"], timeout=10, tries=1, stop=False
        ).get("state", {})
        completed = state.get("num_success", 0) + state.get("num_error", 0)
    except Exception as e:  # noqa: BLE001 - progress is optional here
        logger.info("stall notice without progress: %s", type(e).__name__)

    _notify(
        f"⏳ Batch still waiting ({age_hours:.1f}h elapsed)\n"
        f"Batch: {job['batch_id']}\n"
        f"Book: {job.get('book', '?')}\n"
        f"Progress: {completed} of {total} requests completed\n"
        f"Remaining: {total - completed}"
    )
    # Record the notified hour so a different poll cadence can't re-alert within the same hour.
    try:
        get_dynamo_table(CACHE_TABLE, region=REGION).update_item(
            Key={"cache_key": f"batch_job#{job['batch_id']}"},
            UpdateExpression="SET last_stall_notify_hour = :h",
            ExpressionAttributeValues={":h": cur_hour},
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - best-effort; a missed persist only risks a dup alert
        logger.debug("could not persist last_stall_notify_hour: %s", e)


def _alert_partial_batch_failure(
    batch_id: str, success: int, error: int, total: int
) -> None:
    """Operator alert for a batch that completed with a significant error FRACTION. The batch still
    proceeds on its successful fraction; this makes the dropped fraction visible (publishes to the
    phase2-complete SNS topic, which fans out to Slack + email)."""
    _notify(
        f"Batch {batch_id[:12]} completed with PARTIAL FAILURE: "
        f"{error}/{total} requests errored ({100.0 * error / total:.0f}%), "
        f"{success} succeeded. The pipeline proceeds on the successful fraction — "
        f"investigate the errored fraction (it will NOT be auto-retried)."
    )


def _notify(message: str) -> None:
    """Send the batch status notice through the one publisher (``observe.publish_alert``: secrets
    masked, short timeouts, a failure is logged and never raised)."""
    publish_alert(
        "WWII Pipeline: Batch Status",
        message,
        topic_arn=NOTIFICATION_TOPIC_ARN,
        region=REGION,
        attempts=3,  # a Lambda with time to spare: one SNS blip must not drop the notice
    )
