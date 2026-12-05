"""Lambda: autoscale the OpenSERP SQS worker service on queue depth (SQS scaling, step 5).

EventBridge-scheduled (every few minutes). Reads the OpenSERP work queue depth and sets the
worker service desiredCount to drain it:

    backlog = visible + in-flight messages
    desired = 0 if backlog == 0
              else clamp(ceil(backlog / MESSAGES_PER_WORKER), 1, MAX_POOL)

Scale-to-zero is native (empty queue -> 0). On scale-UP from zero, NAT is ensured first (the
worker needs ECR/S3/Grok/search egress; the nat-manager demand check now counts the worker, so
NAT stays up while draining — see nat_manager._nat_demand_present). The worker itself idle-exits
after an empty-poll streak, so this controller mostly ADDS capacity under load and lets workers
drain + self-exit; it only forces desired=0 when the queue is confirmed empty, to release the
service cleanly.

D22: the same tick watches each book's fill (``src/utils/openserp_drain``). When the queue
(visible + in flight + delayed) has been empty for ``CONFIRM_SECONDS`` the fill is claimed drained
(a conditional update: once) and the trigger is asked to launch the next queued Phase 3 book
(``enrich-next``); that run reads the workers' answers from the search cache and Grok judges them
in batched rounds. A fill whose queue made no progress for ``openserp_drain.STALE_SECONDS`` alerts
once a day (phase2-complete topic).
"""

import logging
import math
import os
from src.utils.aws_clients import get_aws_region
from src.utils.observe import observe

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ENV_NAME = os.getenv("ENV_NAME", "dev")
MAX_POOL = max(1, int(os.getenv("WORKER_MAX_POOL", "4")))
MESSAGES_PER_WORKER = max(1, int(os.getenv("MESSAGES_PER_WORKER", "25")))


def _queue_url(sqs) -> str:
    return sqs.get_queue_url(QueueName=f"{ENV_NAME}-wwii-openserp-work")["QueueUrl"]


def _queue_depth(sqs, queue_url: str) -> "tuple[int, int]":
    """(backlog, drain backlog). backlog = visible + in flight: what the workers can take now
    (scaling). The drain backlog adds the delayed messages (a deferred search waits up to 15 min
    to reappear): a book's fill is drained only when all three are 0."""
    attrs = sqs.get_queue_attributes(
        QueueUrl=queue_url,
        AttributeNames=[
            "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible",
            "ApproximateNumberOfMessagesDelayed",
        ],
    )["Attributes"]
    backlog = int(attrs.get("ApproximateNumberOfMessages", 0)) + int(
        attrs.get("ApproximateNumberOfMessagesNotVisible", 0)
    )
    return backlog, backlog + int(attrs.get("ApproximateNumberOfMessagesDelayed", 0))


def _desired_for(backlog: int) -> int:
    if backlog <= 0:
        return 0
    return max(1, min(MAX_POOL, math.ceil(backlog / MESSAGES_PER_WORKER)))


def _ensure_nat_ready(timeout_s: int = 45) -> bool:
    """Bring NAT up and CONFIRM it is ready before workers are scaled up from zero.

    Returns True once nat-manager reports ready (NAT + required endpoints available), else
    False. We invoke SYNCHRONOUSLY (RequestResponse) and poll action=verify, because an async
    nudge + immediate scale raced ECS task placement ahead of NAT availability -> ECR pull
    i/o timeout (the step-4 bug). If NAT isn't ready within the budget we DON'T scale this
    cycle; the next scheduled tick retries (the backlog is still there)."""
    import json
    import time

    import boto3

    region = get_aws_region()
    lam = boto3.client("lambda", region_name=region)
    fn = f"{ENV_NAME}-wwii-nat-manager"
    try:
        resp = lam.invoke(
            FunctionName=fn,
            InvocationType="RequestResponse",
            Payload=b'{"action": "create"}',
        )
        body = json.loads(resp["Payload"].read() or b"{}")
        if body.get("status") == "ready":
            return True
    except Exception as e:  # noqa: BLE001
        logger.warning("NAT create invoke failed: %s", e)
        return False
    # create returned not_ready (endpoints/NAT still coming up): poll verify briefly.
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(10)
        try:
            v = lam.invoke(
                FunctionName=fn,
                InvocationType="RequestResponse",
                Payload=b'{"action": "verify"}',
            )
            if json.loads(v["Payload"].read() or b"{}").get("ready"):
                return True
        except Exception as e:  # noqa: BLE001
            logger.warning("NAT verify invoke failed: %s", e)
            return False
    logger.warning(
        "NAT not ready within %ds — deferring scale-up to next tick", timeout_s
    )
    return False


def _launch_phase3(book: str) -> None:
    """Ask the trigger to launch the drained book (``openserp-drained``: its locks, credit gate
    and queue decide; a book it cannot launch now stays queued for the reconcile)."""
    import json

    import boto3

    boto3.client("lambda", region_name=get_aws_region()).invoke(
        FunctionName=f"{ENV_NAME}-wwii-trigger",
        InvocationType="Event",
        Payload=json.dumps({"source": "openserp-drained", "book": book}).encode(),
    )
    observe(
        "openserp_drain",
        "drained",
        status="ok",
        book=book,
        note="the trigger was asked to launch it",
    )


def _alert_stale(
    table, row: dict, drain_backlog: int, workers: int, now: float
) -> bool:
    """Once a day per book: the workers made no progress on its fill. True when sent."""
    from src.utils import alert_window, openserp_drain
    from src.utils.observe import publish_alert

    book = openserp_drain.book_of(row)
    if not alert_window.claim(table, f"openserp_drain_alerted#{book}", 86400, now):
        return False
    last = max(float(row.get(k) or 0) for k in ("updated_at", "progress_at"))
    hours = int((now - (last or now)) // 3600)
    return publish_alert(
        f"WWII Pipeline: OpenSERP workers stuck on {book}"[:100],
        f"The OpenSERP workers made no progress on the searches for Phase 3 of '{book}' for "
        f"{hours} h ({row.get('msg_count', '?')} entities sent; {drain_backlog} messages still "
        f"queued, {workers} workers wanted). Phase 3 of this book is no longer held: its next "
        "launch sends the searches itself (slower). Check the worker service "
        f"{ENV_NAME}-wwii-openserp-worker (running tasks, log group "
        f"/ecs/{ENV_NAME}-wwii-openserp-worker) and the DLQ {ENV_NAME}-wwii-openserp-work-dlq.",
    )


MAX_ALERTS_PER_TICK = 3


def _watch_one(table, row: dict, backlog: int, workers: int, may_alert: bool) -> str:
    """'launched' | 'alerted' | '' for one draining row."""
    import time

    from src.ingestion.book_slug import is_safe_slug
    from src.utils import openserp_drain

    now = time.time()
    book = openserp_drain.book_of(row)
    if not is_safe_slug(book):  # not a name Phase 3 writes: never launched or alerted
        openserp_drain.forget(table, book)
        return ""
    if openserp_drain.note_backlog(table, row, backlog, now):
        _launch_phase3(book)
        return "launched"
    if (
        may_alert
        and openserp_drain.stale_drain(row, now)
        and _alert_stale(table, row, backlog, workers, now)
    ):
        return "alerted"
    return ""


def _watch_fills(drain_backlog: int, workers: int) -> None:
    """D22: for each book whose fill is draining, record what the queue looks like; once it has
    been empty for openserp_drain.CONFIRM_SECONDS, claim it drained (once) and launch Phase 3.
    A fill without progress for openserp_drain.STALE_SECONDS alerts once a day (at most
    MAX_ALERTS_PER_TICK books a tick). Never raises: scaling goes on."""
    from src.utils import openserp_drain
    from src.utils.aws_clients import get_dynamo_table
    from src.utils.observe import observe_error

    alerts = 0
    try:
        table = get_dynamo_table()
        rows = list(openserp_drain.draining_rows(table))
    except Exception as e:  # noqa: BLE001 - the next tick looks again
        observe_error(
            "openserp_drain",
            "watch_failed",
            err=type(e).__name__,
            note="a drained book is not launched by the autoscaler until this works (the hourly "
            "reconcile still launches it); check the autoscaler role's DynamoDB access to the "
            "api-cache table",
        )
        return
    for row in rows:
        try:
            outcome = _watch_one(
                table, row, drain_backlog, workers, alerts < MAX_ALERTS_PER_TICK
            )
        except (
            Exception
        ) as e:  # noqa: BLE001 - one book's failure does not stop the rest
            observe_error(
                "openserp_drain",
                "watch_book_failed",
                book=openserp_drain.book_of(row)[:80],
                err=type(e).__name__,
                note="this book's fill is looked at again next tick (if it was already claimed "
                "drained, the hourly reconcile launches it); if it repeats, check the autoscaler "
                "role's DynamoDB access and lambda:InvokeFunction on the trigger",
            )
            continue
        alerts += outcome == "alerted"


def handler(event, _context):
    """Scale the worker service to match the current queue backlog."""
    import boto3

    region = get_aws_region()
    sqs = boto3.client("sqs", region_name=region)
    ecs = boto3.client("ecs", region_name=region)
    cluster = f"{ENV_NAME}-wwii-pipeline"
    service = f"{ENV_NAME}-wwii-openserp-worker"

    try:
        queue_url = _queue_url(sqs)
    except Exception as e:  # noqa: BLE001
        logger.warning("work queue not found (%s) — nothing to scale", e)
        return {"action": "none", "reason": "no queue"}

    try:
        backlog, drain_backlog = _queue_depth(sqs, queue_url)
        svc = ecs.describe_services(cluster=cluster, services=[service]).get(
            "services", []
        )
        current = svc[0].get("desiredCount", 0) if svc else 0
    except Exception as e:  # noqa: BLE001 - transient SQS/ECS error; next tick retries
        logger.error("autoscaler read failed: %s", e)
        return {"action": "error", "reason": str(e)}

    _watch_fills(drain_backlog, current)
    desired = _desired_for(backlog)

    if desired == current:
        logger.info("backlog=%d desired=%d (unchanged)", backlog, desired)
        return {"action": "none", "backlog": backlog, "desired": desired}

    # Scaling UP from zero: NAT must be CONFIRMED ready before the first task is placed,
    # else ECS schedules the task ahead of NAT and the ECR pull times out. If NAT isn't
    # ready yet, defer scaling to the next tick (backlog persists).
    if desired > current and current == 0:
        if not _ensure_nat_ready():
            return {"action": "deferred", "reason": "nat not ready", "backlog": backlog}

    try:
        ecs.update_service(cluster=cluster, service=service, desiredCount=desired)
    except Exception as e:  # noqa: BLE001
        logger.error("autoscaler update_service failed: %s", e)
        return {"action": "error", "reason": str(e)}
    logger.info("backlog=%d scaled worker %d -> %d", backlog, current, desired)
    return {"action": "scaled", "backlog": backlog, "from": current, "to": desired}
