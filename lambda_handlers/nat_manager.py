"""Lambda handler for dynamic networking lifecycle management.

Creates/deletes NAT Gateway, ALB, and VPC endpoints individually.
Each component is validated before creation — safe to call repeatedly.
Invoked by trigger Lambda (action=create) and idle monitor (action=delete).
"""

import logging
import os
import time
import uuid
from src.utils.record_lock import condition_failed
from src.utils.aws_clients import get_aws_region, get_dynamo_table
from src.utils.alert_window import observe_error_daily
from src.utils.observe import observe, observe_error, observe_warn, observe_warn_counted

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ENV_NAME = os.getenv("ENV_NAME", "dev")
PUBLIC_SUBNET = os.getenv("PUBLIC_SUBNET_ID", "")
# NAT placement in AZ order (task 1.2c, owner 2026-11-18: one zonal NAT, failing over to the
# other AZ when its AZ fails). PUBLIC_SUBNET_IDS lists them; PUBLIC_SUBNET_ID alone still works.
PUBLIC_SUBNETS = [
    s.strip()
    for s in (os.getenv("PUBLIC_SUBNET_IDS", "") or PUBLIC_SUBNET).split(",")
    if s.strip()
]
CREATE_FAILURES_ALERT = int(os.getenv("NAT_CREATE_FAILURES_ALERT", "5"))
CREATE_FAILURES_WINDOW_S = 3600
AZ_STATE_KEY = "nat#azstate"  # NOT under nat#lease#: it must not count as NAT demand
BAD_SUBNET_MINUTES = int(os.getenv("NAT_BAD_SUBNET_MINUTES", "60"))
PENDING_STUCK_SECONDS = 300  # a NAT is normally available in 1-2 min
NAT_WAIT_ATTEMPTS = 18  # x 10 s = 3 min, capped by what is left of the Lambda's 300 s
FAILOVER_MIN_INTERVAL_S = 600  # tasks reporting no egress cannot ping-pong the NAT
PRIVATE_SUBNETS = [
    s.strip() for s in os.getenv("PRIVATE_SUBNET_IDS", "").split(",") if s.strip()
]
VPC_ID = os.getenv("VPC_ID", "")
SECURITY_GROUP = os.getenv("SECURITY_GROUP_ID", "")
OPENSERP_SG = os.getenv("OPENSERP_SG_ID", "")
# VpcEndpointSG (network.yaml): the endpoints' own SG, where other stacks' callers (the OpenSERP
# updater build) are admitted; added to every endpoint this Lambda manages
ENDPOINT_SG = os.getenv("ENDPOINT_SG_ID", "")
NAT_TAG = f"{ENV_NAME}-nat"
MANAGED_TAG = f"{ENV_NAME}-wwii-pipeline"

# Interface endpoints so private-subnet compute reaches AWS services WITHOUT NAT.
# ecs/ecs-agent/ecs-telemetry are REQUIRED for GPU Batch instances to register with
# the ECS/Batch control plane without NAT (their absence stalled OCR jobs at
# RUNNABLE — instances booted but couldn't join the cluster). Placed on the same
# 2 GPU-capable subnets the Batch CE + Fargate use (single aligned subnet set).
INTERFACE_ENDPOINTS = [
    "ecr.api",
    "ecr.dkr",
    "logs",
    "secretsmanager",
    "ecs",
    "ecs-agent",
    "ecs-telemetry",
    # Control-plane endpoints for the IN-VPC nat_teardown decider. Created with NAT and
    # deleted with NAT (owner directive: endpoints are part of the NAT spin-up/tear-down
    # cycle, NOT always-on). The decider only needs these WHILE NAT is up (to decide
    # teardown / poll containers); when NAT is down it detects that from the free
    # DynamoDB-gateway-backed queue/lease state and exits before any endpoint call.
    "ec2",
    "lambda",
    "scheduler",
]


def _lease_table():
    """DynamoDB table for lease lookups (patchable in tests — no global boto3 patch)."""
    return get_dynamo_table()


def _ecs_client():
    """ECS client for task lookups (patchable in tests)."""
    import boto3

    region = get_aws_region()
    return boto3.client("ecs", region_name=region)


def _nat_demand_present() -> bool:
    """Cluster-wide NAT demand (M3, §4): live leases OR running pipeline tasks.

    A phase-completion SNS message must NOT tear down NAT while ANOTHER phase/job
    still needs egress (the Phase1->Phase2 churn: Phase 1 'complete' fired teardown
    under a starting Phase 2). Checks live nat#lease# entries (filtering expired
    TTLs) and running non-openserp ECS tasks. Returns True (keep NAT) on any error
    — never tear down on uncertainty.
    """
    now = int(time.time())
    try:
        # 1) live leases
        if _nat_live_lease_present(now):
            return True
        # 2) running pipeline tasks (exclude the openserp support SERVICE).
        if _nat_pipeline_task_present():
            return True
        # 3) OCR Batch jobs in flight — GPU instances need egress to register with
        # ECS + pull the image + S3. Batch jobs aren't ECS tasks and hold no nat
        # lease, so count them explicitly, else NAT is torn down mid-OCR (jobs then
        # stall RUNNABLE forever). Check both the spot and on-demand OCR queues.
        if _ocr_jobs_in_flight():
            logger.info("NAT demand: OCR Batch job(s) in flight — keeping NAT")
            return True
        # 4) PENDING Grok batch jobs — a submitted batch awaiting the poller keeps
        # NAT UP (operator directive). This avoids tearing NAT down and immediately
        # recreating it for the --retrieve-only task, and guarantees the retrieve
        # has egress the moment the batch completes (no cold-start race).
        if _grok_batch_pending():
            logger.info("NAT demand: pending Grok batch job(s) — keeping NAT")
            return True
        return False
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("NAT demand check failed (%s) — assuming demand, keeping NAT", e)
        return True


def _nat_live_lease_present(now: int) -> bool:
    """Demand check 1: any live nat#lease# entry (filtering expired TTLs). Raises on error so
    the caller's fail-safe (keep NAT on uncertainty) applies."""
    from src.utils.ddb_scan import scan_prefix

    for (
        item
    ) in scan_prefix(  # all pages: a lease beyond the first 1 MB page counts (task 1.2)
        _lease_table(),
        "nat#lease#",
        projection="cache_key, #t",
        names={"#t": "ttl"},
    ):
        ttl = item.get("ttl")
        if ttl is None or int(ttl) > now:
            logger.info("NAT demand: live lease present — keeping NAT")
            return True
    return False


def nat_free_groups() -> frozenset:
    """ECS task groups that are NOT NAT demand (shared with nat_teardown): the OpenSERP browser
    service (its searches only matter while a Phase 3 task runs, which counts itself) and the
    OpenSERP SQS workers, which run in the public subnets with their own public IPs since
    2026-12-14 and leave through the internet gateway, never the NAT."""
    return frozenset(
        {
            f"service:{ENV_NAME}-wwii-openserp",
            f"service:{ENV_NAME}-wwii-openserp-worker",
        }
    )


def _nat_pipeline_task_present() -> bool:
    """Demand check 2: any running non-openserp pipeline ECS task. Raises on error so the
    caller's fail-safe (keep NAT on uncertainty) applies."""
    # NOTE: the exclusion inspects each task's GROUP exactly (``nat_free_groups``), NOT the
    # task ARN: the ARN never contains the service name, so an ARN-substring check silently
    # counted the browser service as a pipeline task and pinned NAT up forever. The SQS worker
    # needed NAT while it ran in the private subnets; since 2026-12-14 it has its own public IP.
    ecs = _ecs_client()
    free = nat_free_groups()
    running = ecs.list_tasks(
        cluster=f"{ENV_NAME}-wwii-pipeline", desiredStatus="RUNNING"
    ).get("taskArns", [])
    pipeline = []
    if running:
        described = ecs.describe_tasks(
            cluster=f"{ENV_NAME}-wwii-pipeline", tasks=running
        ).get("tasks", [])
        pipeline = [t for t in described if (t.get("group", "") or "") not in free]
    if pipeline:
        logger.info(
            "NAT demand: %d running pipeline task(s) — keeping NAT", len(pipeline)
        )
        return True
    return False


def _grok_batch_pending() -> bool:
    """True if any Grok batch job still needs NAT: status 'pending' (awaiting the
    poller) OR 'ready' (completed at Grok but the --retrieve-only task has not run
    yet — the completion->retrieve window). Counting 'ready' prevents tearing NAT
    down exactly as the retrieve task is launched. Age-capped: a zombie job older
    than NAT_BATCH_DEMAND_MAX_HOURS no longer pins NAT (cost tail guard). Fails SAFE
    (assume demand) on error."""
    try:
        from src.utils.job_queue import _get_table

        now = int(time.time())
        max_age = int(os.getenv("NAT_BATCH_DEMAND_MAX_HOURS", "8")) * 3600
        from src.utils.ddb_scan import scan_prefix

        for item in scan_prefix(  # all pages (task 1.2)
            _get_table(),
            "batch_job#",
            names={"#s": "status"},
            extra_filter="#s IN (:pending, :ready)",
            values={":pending": "pending", ":ready": "ready"},
        ):
            submitted = int(item.get("submitted_at", now))
            if now - submitted <= max_age:
                return True  # a live (non-zombie) batch needs NAT
        return False
    except Exception as e:  # pragma: no cover - defensive, fail safe
        logger.warning("Grok batch demand check failed (%s) — assuming demand", e)
        return True


def _ocr_jobs_in_flight() -> bool:
    """True if any OCR Batch job is non-terminal on either OCR queue (needs egress).

    Fails SAFE: if a queue check raises anything other than a definitive
    'queue does not exist', we assume demand is present (return True) rather than
    silently reporting no-demand. A swallowed error (e.g. missing batch:ListJobs
    IAM permission) previously made this return False, which tore down NAT under
    a running OCR job — the guard was blind, not permissive."""
    import boto3
    from botocore.exceptions import ClientError

    batch = boto3.client("batch", region_name=get_aws_region())
    from src.utils import gpu_ladder

    for queue in gpu_ladder.all_queues(
        ENV_NAME
    ):  # every Spot rung + the on-demand queue
        for status in ("SUBMITTED", "PENDING", "RUNNABLE", "STARTING", "RUNNING"):
            try:
                if batch.list_jobs(jobQueue=queue, jobStatus=status).get(
                    "jobSummaryList"
                ):
                    return True
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                # A genuinely-absent queue is fine to skip; anything else
                # (AccessDenied, throttling, etc.) means we CANNOT confirm
                # no-demand, so fail safe and assume demand.
                if code in ("ClientException", "JobQueueNotFoundException"):
                    continue
                logger.warning(
                    "OCR demand check error on %s/%s (%s) — assuming demand",
                    queue,
                    status,
                    code,
                )
                return True
            except Exception as e:  # pragma: no cover - defensive, fail safe
                logger.warning("OCR demand check error (%s) — assuming demand", e)
                return True
    return False


def handler(event, _context):
    """Manage dynamic networking lifecycle."""
    import boto3

    # SNS trigger (pipeline completion → demand-aware teardown)
    if "Records" in event:
        return _handle_sns_records(event)

    action = event.get("action", "status")
    region = get_aws_region()
    remaining = getattr(_context, "get_remaining_time_in_millis", None)
    _DEADLINE[0] = time.time() + remaining() / 1000.0 if remaining else 0.0
    ec2 = boto3.client("ec2", region_name=region)

    if action == "create":
        return _create_all(ec2, region)
    if action == "failover":
        # a task found no egress through a NAT reported ready (its AZ may be down)
        return _create_all(ec2, region, failover_from=str(event.get("nat_id", "")))
    if action == "delete":
        return _delete_all(ec2, region, force=_force_allowed(event))
    if action == "verify":
        ready, missing = _verify_ready(ec2, region)
        return {"ready": ready, "missing": missing}
    return _status(ec2)


FORCE_DELETE_ENV = "ALLOW_FORCE_DELETE"


def _force_allowed(event) -> bool:
    """Whether ``action=delete`` may skip the demand check. Only while the FUNCTION's environment
    has ``ALLOW_FORCE_DELETE=1`` (the break-glass in docs/current/RUNBOOK.md): a payload is not
    authenticated and any task role that may invoke this function can send any shape, so nothing
    in the payload (``force``, a scheduled-event look-alike) is an authority. Task roles cannot
    change function configuration, so they cannot set the variable. Without it a ``force`` is
    ignored (said, once per cold start) and the demand check applies. The 4-hourly nat_teardown
    cron decides on demand itself and sends no ``force``."""
    if not event.get("force"):
        return False
    if os.environ.get(FORCE_DELETE_ENV) == "1":
        return True
    observe_warn_counted(
        "nat",
        "force_refused",
        key=("delete",),
        note=f"an action=delete carried force=true while {FORCE_DELETE_ENV}=1 is not set on the "
        "function: force was ignored and the demand check applies. To override it on purpose "
        "use the break-glass steps in docs/current/RUNBOOK.md; otherwise find who invokes "
        "nat-manager with force",
    )
    return False


def _verify_ready(ec2, region):
    """Readiness contract: egress is READY iff the NAT gateway is 'available' AND
    every required interface endpoint is 'available'. Returns (ready, missing[]).
    Compute (GPU OCR) must not be requested until this is True — otherwise an
    instance boots with no path to ECS/ECR and can't register (the OCR stall)."""
    missing = []
    # NAT available?
    nat_id = _find_nat(ec2)
    nat_ok = False
    if nat_id:
        resp = ec2.describe_nat_gateways(NatGatewayIds=[nat_id])
        nat_ok = (
            bool(resp.get("NatGateways"))
            and resp["NatGateways"][0]["State"] == "available"
        )
    if not nat_ok:
        missing.append("nat")
    # NAT 'available' != routable — the default route must also be ACTIVE.
    elif not _route_active(ec2, nat_id):
        missing.append("route")
    # All required interface endpoints available?
    available = {
        e["ServiceName"].split(".")[-1]
        for e in _find_endpoints(ec2)
        if e["State"] == "available"
    }
    for svc in INTERFACE_ENDPOINTS:
        if svc not in available and not _endpoint_available_untagged(ec2, region, svc):
            missing.append(svc)
    return (len(missing) == 0, missing)


def _endpoint_available_untagged(ec2, region, svc):
    """True if an AVAILABLE endpoint exists for this service (untagged included)."""
    service_name = f"com.amazonaws.{region}.{svc}"
    resp = ec2.describe_vpc_endpoints(
        Filters=[
            {"Name": "service-name", "Values": [service_name]},
            {"Name": "vpc-id", "Values": [VPC_ID]},
            {"Name": "vpc-endpoint-state", "Values": ["available"]},
        ]
    )
    return len(resp.get("VpcEndpoints", [])) > 0


def _handle_sns_records(event) -> dict:
    """SNS records (e.g. pipeline-completion) NO LONGER drive teardown.

    Per the NAT lifecycle model: phases/phase-completion events NEVER tear down NAT or
    endpoints — the dedicated `nat_teardown` cron Lambda is the SOLE teardown decider
    (fires every 4h; tears down only when the DynamoDB queue is empty AND no container is
    processing, rechecking every 10 min while work is ongoing). This handler is retained
    only so a stray SNS subscription cannot error; it is now a no-op.
    """
    logger.info(
        "SNS record received — teardown is owned by the nat_teardown cron; no-op"
    )
    return {"action": "none", "reason": "teardown owned by nat_teardown cron Lambda"}


def _status(ec2):
    """Return current state of all components."""
    return {
        "nat": _find_nat(ec2) or "none",
        "endpoints": [e["ServiceName"].split(".")[-1] for e in _find_endpoints(ec2)],
    }


# === CREATE ===


def _await_other_instance(ec2, region) -> dict:
    """Another instance holds the create lock: wait for its NAT, then make sure the default route
    points at it (idempotent) and return VERIFIED readiness - never a blind 'ready'.

    The lock holder can die between creating the NAT and updating the route (a Lambda timeout:
    endpoints took 3 min, then the NAT wait ran past 300s, 2026-11-14). Its NAT is then
    'available' while 0.0.0.0/0 still points at the deleted one (a blackhole), and every caller
    used to be told 'ready' - tasks ran for an hour with no egress."""
    waited = _wait_for_nat(ec2)
    nat_id = _find_nat(ec2)
    if waited and nat_id and not _route_active(ec2, nat_id):
        logger.warning(
            "Default route not active for %s after the other instance: repointing",
            nat_id,
        )
        try:
            _update_route(ec2, nat_id)
        except Exception as e:  # noqa: BLE001 - reported as not ready below
            logger.error("Route repair failed for %s: %s", nat_id, e)
    ready, missing = _verify_ready(ec2, region)
    # no "failover" key: a failover request that waited here was not acted on, and is resent
    return {
        "status": "ready" if ready else "not_ready",
        "missing": missing,
        "nat": nat_id or "",
    }


def _create_all(ec2, region, failover_from: str = ""):
    """Create all networking components. Each is validated before creation. ``failover_from``: a
    NAT that tasks cannot egress through - replaced in another AZ (task 1.2c)."""
    table = _az_table()
    token = _take_create_lock(table)
    if not token:
        logger.info("Another instance running, waiting for completion...")
        return _await_other_instance(ec2, region)

    action = "failover" if failover_from else "create"
    try:
        _retry_pending_eip_releases(ec2, table)
        result = _create_locked(ec2, region, table, failover_from)
        _record_create_outcome(
            table, action, result.get("status") == "ready", result.get("reason", "")
        )
        return result
    except Exception as e:
        _record_create_outcome(table, action, False, type(e).__name__)
        _notify(f"Networking FAILED — {e}")
        logger.error("Create failed: %s", e)
        raise
    finally:
        _release_create_lock(table, token)


def _record_create_outcome(table, action: str, ok: bool, reason: str = "") -> None:
    """Circuit breaker on the create path: ``CREATE_FAILURES_ALERT`` consecutive creates that did
    not end ready within ``CREATE_FAILURES_WINDOW_S`` raise ONE operator alert naming the action
    and the last reason (retries go on: each caller asks again). A ready create resets the count.
    The count lives in ``nat#azstate`` (the row only nat-manager may write). Never raises.
    """
    try:
        failures = _az_state(table).get("create_failures") or {}
        if ok:
            if failures:
                _set_az_state(table, create_failures={})
            return
        now = int(time.time())
        first = int(failures.get("first", 0) or 0)
        if not first or now - first > CREATE_FAILURES_WINDOW_S:
            failures, first = {"count": 0, "alerted": False}, now
        count = int(failures.get("count", 0)) + 1
        alerted = bool(failures.get("alerted"))
        if count >= CREATE_FAILURES_ALERT and not alerted:
            alerted = True
            _alert_create_failing(action, count, now - first, reason)
        _set_az_state(
            table,
            create_failures={"count": count, "first": first, "alerted": alerted},
        )
    except Exception as e:  # noqa: BLE001 - the breaker must not break a create
        logger.warning("create-failure count not recorded: %s", e)


def _alert_create_failing(action: str, count: int, seconds: int, reason: str) -> None:
    observe_error(
        "nat",
        "create_failing",
        action=action,
        failures=count,
        reason=reason or "not ready",
        note=f"action={action} did not end ready {count} times in a row within "
        f"{seconds // 60} min (last: {reason or 'not ready'}); the callers keep retrying. "
        "Check AWS Health for the region, the NAT gateway and Elastic IP limits, and "
        "nat-manager's CloudWatch log",
    )


def _take_create_lock(table) -> str:
    """Take the create lock; its token, or '' when a live holder has it. The row carries
    ``expires_at`` and the condition accepts an expired row: a Lambda that timed out never ran its
    ``finally``, and DynamoDB's TTL deleter can lag by hours, so the lock must lapse on its own
    (``record_lock`` does the same). A row from before ``expires_at`` existed is judged by ``ttl``.
    Raises on a DynamoDB error that is not the condition."""
    now = int(time.time())
    token = uuid.uuid4().hex
    try:
        table.put_item(
            Item={
                "cache_key": LOCK_KEY,
                "response": str(now),
                "owner": token,
                "expires_at": now + LOCK_SECONDS,
                "ttl": now + LOCK_SECONDS + 300,
            },
            ConditionExpression=(
                "attribute_not_exists(cache_key) OR expires_at < :now "
                "OR (attribute_not_exists(expires_at) AND #t < :now)"
            ),
            ExpressionAttributeNames={"#t": "ttl"},
            ExpressionAttributeValues={":now": now},
        )
        return token
    except Exception as e:  # noqa: BLE001 - only a failed condition is expected here
        if not condition_failed(e):
            raise
        return ""


def _release_create_lock(table, token: str) -> None:
    """Drop the create lock if it is still ours (a holder that overran its expiry must not delete
    the lock of the instance that took over)."""
    try:
        table.delete_item(
            Key={"cache_key": LOCK_KEY},
            ConditionExpression="#o = :me",
            ExpressionAttributeNames={"#o": "owner"},
            ExpressionAttributeValues={":me": token},
        )
    except Exception as e:  # noqa: BLE001 - lapses at expires_at
        if not condition_failed(e):
            observe_warn(
                "nat",
                "lock_release_failed",
                error=type(e).__name__,
                note="the create lock lapses by itself within "
                f"{LOCK_SECONDS}s; if creates keep answering not_ready check nat-manager's "
                "dynamodb:DeleteItem",
            )


def _create_locked(ec2, region, table, failover_from: str) -> dict:
    """_create_all's work, under the nat-manager lock."""
    outcome = ""
    try:
        # 1. VPC Endpoints (fastest to create)
        _ensure_endpoints(ec2, region)

        # 2. NAT Gateway (slowest — 1-2 min)
        outcome = _failover_nat(ec2, table, failover_from) if failover_from else ""
        _ensure_nat(ec2, table)
        _announce_nat_once(ec2, table)
        _stamp_lease_floor(table)
        # Return ACCURATE readiness — never blind 'ready'. Compute must not be
        # requested until egress is verified (NAT available + all required
        # endpoints available), else GPU instances boot but can't register.
        ready, missing = _verify_ready(ec2, region)
        result = {
            "status": "ready" if ready else "not_ready",
            "missing": missing,
            "nat": _find_nat(ec2) or "",
        }
    except NatNotReady as e:
        result = _not_ready(e)
    if outcome:
        # also when not ready: the old NAT is gone even if the new one is not up yet
        result["failover"] = outcome
    return result


def _not_ready(e: "NatNotReady") -> dict:
    """The NAT's AZ looks unhealthy (it was replaced or its subnet marked bad): the caller (the
    task's readiness loop) retries, and the next attempt uses the other AZ. No NAT in any AZ is
    an operator alert."""
    observe(
        "nat",
        "not_ready",
        status="warn",
        reason=e,
    )
    if e.alert:
        _notify(f"Networking FAILED — {e}")
    return {"status": "not_ready", "missing": ["nat"], "reason": str(e)}


def _stamp_lease_floor(table) -> None:
    """A NAT lease FLOOR: a gateway-level lease with a 4h TTL so the scheduled teardown won't
    reclaim NAT for at least NAT_LEASE_HOURS even across the brief Phase1->Phase2 gap or the human
    dedup wait before Phase 3 re-requests. Per-task leases still add demand on top; this is only a
    minimum floor. TTL self-expires so a crashed run can't pin NAT forever."""
    try:
        lease_hours = int(os.getenv("NAT_LEASE_HOURS", "4"))
        table.put_item(
            Item={
                "cache_key": "nat#lease#gateway",
                "response": str(int(time.time())),
                "ttl": int(time.time()) + lease_hours * 3600,
            }
        )
        logger.info("Stamped %dh NAT gateway lease floor", lease_hours)
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("Failed to stamp NAT gateway lease: %s", e)


def _delete_all(ec2, region, force=False):
    """Delete all dynamic networking components.

    Refuses teardown while there is live NAT demand (in-flight OCR Batch jobs /
    running pipeline tasks) unless force=True — a direct action=delete previously
    bypassed the demand check and tore down NAT+endpoints under a RUNNING OCR job,
    blackholing its egress so the container could not pull from ECR (CannotPull
    ECRContainerError). The guard now lives here so EVERY delete path honors it,
    not just the SNS-completion path."""
    if not force and _nat_demand_present():
        logger.info("Delete requested but NAT demand present — refusing teardown")
        return {"action": "none", "reason": "nat demand present"}

    nat_deleted = _delete_nat_and_say(ec2, force)  # DOWN said before the endpoint step
    endpoints_deleted, refused = _delete_managed_endpoints(ec2)
    _retry_pending_eip_releases(ec2, _az_table())
    if endpoints_deleted and not nat_deleted:
        _notify("Networking DOWN — VPC endpoints deleted (no NAT was up)")
    elif not nat_deleted and not refused:
        logger.info("Nothing to delete — networking already down")
    if refused:
        return {"status": "delete_failed", "endpoints": refused}
    return {"status": "deleted"}


def _delete_nat_and_say(ec2, force: bool) -> bool:
    """Delete the live NAT and say DOWN at once (an endpoint-delete error after it must not lose
    the notice). True when a NAT was deleted."""
    existing = _find_nat(ec2) or ""
    if not existing:
        return False
    nat = _nat_details(
        ec2, existing
    )  # before it is gone: its IP and how long it was up
    if not _delete_nat_gateway(ec2, existing, wait=True):
        return False
    _say_nat_down(nat, forced=force)
    return True


def _delete_managed_endpoints(ec2) -> tuple[int, list[str]]:
    """Delete the interface endpoints this Lambda manages: (deleted count, ids AWS refused).
    Endpoints already ``deleting`` are not asked again (they would count as deleted on every run).
    A refused delete (``Unsuccessful``) is an operator alert: the endpoint keeps billing.
    """
    ep_ids = [
        e["VpcEndpointId"] for e in _find_endpoints(ec2) if e.get("State") != "deleting"
    ]
    if not ep_ids:
        return 0, []
    resp = ec2.delete_vpc_endpoints(VpcEndpointIds=ep_ids)
    refused = {
        u.get("ResourceId", ""): u.get("Error", {})
        for u in resp.get("Unsuccessful") or []
    }
    if refused:
        observe_error_daily(
            _az_table(),
            "nat",
            "endpoint_delete_failed",
            endpoints=",".join(sorted(refused)),
            codes=",".join(sorted({str(v.get("Code", "")) for v in refused.values()})),
            note="AWS refused to delete these VPC endpoints and they keep billing "
            "(about $0.01/h each per AZ): delete them in the console or re-run action=delete, "
            "then check the error code (dependency, throttling or state)",
        )
    deleted = len([i for i in ep_ids if i not in refused])
    logger.info("Deleted %d endpoints (%d refused)", deleted, len(refused))
    return deleted, sorted(refused)


def _delete_nat_gateway(ec2, nat_id: str = "", wait: bool = False) -> bool:
    """Delete the NAT gateway (``nat_id``, else the tagged one) and release its EIPs. Returns
    True if a NAT was deleted. Order: delete NAT -> (``wait``: wait for ``deleted``) -> release
    EIPs. Only ``action=delete`` waits (up to 120 s): a failover or a replaced NAT must go on to
    create the new one, so its addresses are recorded (``nat#eip#<id>``) and the next invocation
    releases them."""
    nat_id = nat_id or (_find_nat(ec2) or "")
    if not nat_id:
        return False
    # Get EIP allocation before deleting NAT
    nat_info = ec2.describe_nat_gateways(NatGatewayIds=[nat_id])
    eip_alloc_ids = [
        addr["AllocationId"]
        for gw in nat_info.get("NatGateways", [])
        for addr in gw.get("NatGatewayAddresses", [])
        if addr.get("AllocationId")
    ]
    ec2.delete_nat_gateway(NatGatewayId=nat_id)
    logger.info("Deleted NAT: %s", nat_id)
    _release_eips_after_delete(ec2, nat_id, eip_alloc_ids, wait)
    return True


def _wait_nat_deleted(ec2, nat_id: str) -> bool:
    """Wait (within the Lambda's deadline) until the NAT is ``deleted``: only then does AWS free
    its address. True when it is."""
    from botocore.exceptions import WaiterError

    left = _seconds_left() - DEADLINE_MARGIN_S
    attempts = 24 if left == float("inf") else max(1, min(24, int(left // 5)))
    try:
        ec2.get_waiter("nat_gateway_deleted").wait(
            NatGatewayIds=[nat_id], WaiterConfig={"Delay": 5, "MaxAttempts": attempts}
        )
        return True
    except WaiterError:
        return False


def _release_eips_after_delete(
    ec2, nat_id: str, alloc_ids: list[str], wait: bool = True
) -> None:
    """Release the deleted NAT's addresses once the NAT is really gone (``wait``: wait for that;
    otherwise they are recorded for the next invocation, no warning: nothing is wrong). An address
    that cannot be released yet is recorded (``nat#eip#<id>``) and retried by the next create/
    delete invocation, and said: an unreleased address bills $0.005/h for ever."""
    if not alloc_ids:
        return
    table = _az_table()
    gone = _wait_nat_deleted(ec2, nat_id) if wait else False
    for alloc_id in alloc_ids:
        if gone and _release_managed_eip(ec2, alloc_id) != "pending":
            continue  # released, gone, or not ours (said)
        _record_pending_eip(table, alloc_id)
        if wait:
            observe_warn_counted(
                "nat",
                "eip_release_pending",
                key=(alloc_id,),
                nat=nat_id,
                allocation=alloc_id,
                nat_deleted=gone,
                note="the NAT's address is not released yet; the next nat-manager create/delete "
                "retries it. If the warning repeats, release the Elastic IP in the EC2 console",
            )
        else:
            logger.info(
                "NAT %s deleted without waiting: %s released by the next invocation",
                nat_id,
                alloc_id,
            )


def _has_tag(addr: dict, key: str, value: str) -> bool:
    return any(
        t.get("Key") == key and t.get("Value") == value for t in addr.get("Tags") or []
    )


def _release_eip(ec2, alloc_id: str) -> bool:
    """Release one address; True when released (or already gone)."""
    try:
        ec2.release_address(AllocationId=alloc_id)
        logger.info("Released EIP: %s", alloc_id)
        return True
    except Exception as e:  # noqa: BLE001 - recorded and retried by the caller
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
        if code == "InvalidAllocationID.NotFound":
            return True
        logger.warning("Failed to release EIP %s: %s", alloc_id, e)
        return False


def _release_managed_eip(ec2, alloc_id: str) -> str:
    """Release ``alloc_id`` only when it is ours: UNASSOCIATED and tagged ``ManagedBy=<MANAGED_TAG>``
    (the tag ``_create_nat`` puts on every address it allocates). Returns ``released`` (also: it
    is already gone), ``pending`` (still associated, or the release failed: retry later) or
    ``dropped`` (not tagged ours, e.g. a NAT address from before the tag existed: never released
    automatically; said, with what to do)."""
    try:
        found = ec2.describe_addresses(AllocationIds=[alloc_id]).get("Addresses", [])
    except Exception as e:  # noqa: BLE001 - NotFound: gone; anything else: retried
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
        if code == "InvalidAllocationID.NotFound":
            return "released"
        logger.warning("Could not describe EIP %s: %s", alloc_id, e)
        return "pending"
    if not found:
        return "released"
    addr = found[0]
    if addr.get("AssociationId"):
        return "pending"
    if not _has_tag(addr, "ManagedBy", MANAGED_TAG):
        observe_warn_counted(
            "nat",
            "eip_not_ours",
            key=(alloc_id,),
            allocation=alloc_id,
            note=f"Elastic IP {alloc_id} is not tagged ManagedBy={MANAGED_TAG} (a NAT address "
            "from before the tag existed, or not this pipeline's): it was NOT released and "
            "bills $0.005/h while unassociated. If it is a leftover NAT address release it in "
            f"the EC2 console, or tag it ManagedBy={MANAGED_TAG} so nat-manager releases it",
        )
        return "dropped"
    return "released" if _release_eip(ec2, alloc_id) else "pending"


def _record_pending_eip(table, alloc_id: str) -> None:
    try:
        table.put_item(
            Item={
                "cache_key": f"{EIP_PENDING_PREFIX}{alloc_id}",
                "response": alloc_id,
                "ttl": int(time.time()) + EIP_PENDING_TTL_S,
            }
        )
    except Exception as e:  # noqa: BLE001 - said: nothing else will retry this address
        observe_error(
            "nat",
            "eip_pending_not_recorded",
            allocation=alloc_id,
            error=type(e).__name__,
            note="an Elastic IP could not be released and the retry could not be recorded: "
            "release it in the EC2 console (it bills $0.005/h) and check nat-manager's DynamoDB access",
        )


def _alert_stuck_eip(table, item: dict, alloc_id: str) -> None:
    """Say once (a marker on the row) that a pending release is close to its 7-day expiry: after
    that nothing retries it and the address bills $0.005/h for ever."""
    try:
        age = int(time.time()) - (int(item.get("ttl", 0)) - EIP_PENDING_TTL_S)
    except (TypeError, ValueError):
        return
    if age < EIP_STUCK_ALERT_S:
        return
    try:
        table.update_item(
            Key={"cache_key": item["cache_key"]},
            UpdateExpression="SET stuck_alerted = :t",
            ConditionExpression="attribute_not_exists(stuck_alerted)",
            ExpressionAttributeValues={":t": int(time.time())},
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - already alerted (condition) or retried next time
        if not condition_failed(e):
            logger.warning("EIP stuck marker for %s not written: %s", alloc_id, e)
        return
    observe_error(
        "nat",
        "eip_release_stuck",
        allocation=alloc_id,
        days=age // 86400,
        note=f"Elastic IP {alloc_id} could not be released for {age // 86400} days and its "
        "retry record expires within a day: release it in the EC2 console "
        "(it bills $0.005/h) and check why nat-manager could not (ec2:ReleaseAddress, tag)",
    )


def _retry_pending_eip_releases(ec2, table) -> int:
    """Release the addresses an earlier delete could not; how many were released. An address that
    is not ours (untagged) is dropped from the list (said). Never raises."""
    from src.utils.ddb_scan import scan_prefix

    released = 0
    try:
        for item in list(scan_prefix(table, EIP_PENDING_PREFIX)):
            alloc_id = str(item.get("response") or "")
            outcome = _release_managed_eip(ec2, alloc_id) if alloc_id else "dropped"
            if outcome == "pending":
                _alert_stuck_eip(table, item, alloc_id)
                continue
            table.delete_item(Key={"cache_key": item["cache_key"]})
            released += outcome == "released"
    except Exception as e:  # noqa: BLE001 - the next invocation retries
        observe_warn(
            "nat",
            "eip_retry_failed",
            error=type(e).__name__,
            note="pending Elastic IP releases could not be retried; check nat-manager's "
            "dynamodb:Scan and ec2:ReleaseAddress, or release the address in the EC2 console",
        )
    return released


def _find_nat(ec2):
    """Find existing NAT Gateway by tag."""
    resp = ec2.describe_nat_gateways(
        Filter=[
            {"Name": "tag:Name", "Values": [NAT_TAG]},
            {"Name": "state", "Values": ["available", "pending"]},
        ]
    )
    gws = resp.get("NatGateways", [])
    return gws[0]["NatGatewayId"] if gws else None


class NatNotReady(RuntimeError):
    """The NAT is not usable yet: its AZ was marked bad and the next attempt places it in another,
    or (``alert``) it could not be created anywhere - an operator alert."""

    def __init__(self, message: str, alert: bool = False):
        super().__init__(message)
        self.alert = alert


def _nat_info(ec2) -> dict:
    """The tagged NAT that is pending/available ({} if none). A FAILED one (its AZ may be down)
    marks its subnet bad first; AWS keeps failed NATs visible for about an hour."""
    resp = ec2.describe_nat_gateways(
        Filter=[
            {"Name": "tag:Name", "Values": [NAT_TAG]},
            {"Name": "state", "Values": ["available", "pending", "failed"]},
        ]
    )
    live: dict = {}
    for gw in resp.get("NatGateways", []):
        if gw.get("State") == "failed":
            _note_failed_nat(gw)
        elif not live:
            live = {
                "id": gw["NatGatewayId"],
                "state": gw.get("State", ""),
                "subnet": gw.get("SubnetId", ""),
                "created": gw.get("CreateTime"),
            }
    return live


_failed_seen: set = set()


def _note_failed_nat(gw: dict) -> None:
    """Mark a failed NAT's subnet bad ONCE per NAT: AWS shows a failed NAT for about an hour, and
    re-marking on every call (or cold start) would stretch the bad window."""
    if gw["NatGatewayId"] in _failed_seen:
        return
    _failed_seen.add(gw["NatGatewayId"])
    table = _az_table()
    seen = list(_az_state(table).get("failed_nats") or [])
    if gw["NatGatewayId"] in seen:
        return
    _set_az_state(table, failed_nats=(seen + [gw["NatGatewayId"]])[-20:])
    _mark_bad(
        table,
        gw.get("SubnetId", ""),
        f"NAT {gw['NatGatewayId']} failed: "
        f"{gw.get('FailureCode', '')} {gw.get('FailureMessage', '')}".strip(),
    )


def _age_seconds(created) -> float:
    try:
        return time.time() - created.timestamp()
    except AttributeError:
        return 0.0


def _ensure_nat(ec2, table=None):
    """Create NAT if it doesn't exist, wait for available, update route. A NAT stuck pending, or
    one that does not become available in time, is deleted and its subnet marked bad; the next
    attempt places it in another AZ (task 1.2c). Raises NatNotReady then."""
    table = table if table is not None else _az_table()
    nat = _nat_info(ec2)
    if (
        nat
        and nat["state"] == "pending"
        and _age_seconds(nat["created"]) > PENDING_STUCK_SECONDS
    ):
        if not _fail_subnet(ec2, table, nat, "NAT stuck pending"):
            # never create a second NAT while the stuck one may still exist (two would bill)
            raise NatNotReady(f"could not delete the stuck NAT {nat['id']}")
        nat = {}
    if not nat:
        nat = _create_nat_with_failover(ec2, table)

    # Wait for available, within what is left of this Lambda (endpoints may have taken minutes)
    from botocore.exceptions import WaiterError

    attempts = _wait_attempts_left()
    waiter = ec2.get_waiter("nat_gateway_available")
    try:
        waiter.wait(
            NatGatewayIds=[nat["id"]],
            WaiterConfig={"Delay": 10, "MaxAttempts": attempts},
        )
    except WaiterError as e:
        _after_wait_timeout(ec2, table, nat, attempts, e)
    logger.info("NAT available: %s (%s)", nat["id"], nat["subnet"])

    _update_route(ec2, nat["id"])
    _note_subnet_in_use(table, nat["subnet"])
    _release_orphan_eips(ec2)  # a replaced NAT's EIP is free once its deletion finished


def _after_wait_timeout(ec2, table, nat: dict, attempts: int, error: Exception) -> None:
    """The waiter gave up. Available after all: return (use it). Failed, or still pending after
    the full 3 minutes: delete it, mark its subnet bad, raise. Otherwise (the Lambda ran out of
    time, or the state is unknown) keep it - the next call keeps waiting, and replaces it only
    once it has been pending > PENDING_STUCK_SECONDS - and raise."""
    state = _nat_state(ec2, nat["id"])
    if state == "available":
        return
    if state == "failed" or (state == "pending" and attempts >= NAT_WAIT_ATTEMPTS):
        _fail_subnet(ec2, table, nat, "NAT failed or not available in 3 minutes")
        raise NatNotReady(
            f"NAT {nat['id']} not available in {nat['subnet']}"
        ) from error
    raise NatNotReady(
        f"NAT {nat['id']} still pending ({state or 'unknown'})"
    ) from error


_DEADLINE = [0.0]  # this invocation's end (handler), so waits fit in the Lambda's time


def _wait_attempts_left() -> int:
    """NAT waiter attempts (10 s each) that fit before this Lambda's deadline, keeping 40 s for
    the route and readiness checks. Full NAT_WAIT_ATTEMPTS when the deadline is unknown.
    """
    if not _DEADLINE[0]:
        return NAT_WAIT_ATTEMPTS
    return max(1, min(NAT_WAIT_ATTEMPTS, int((_DEADLINE[0] - time.time() - 40) // 10)))


DEADLINE_MARGIN_S = 40  # kept free for the route and readiness checks after any wait
LOCK_KEY = "lock#nat-manager"
LOCK_SECONDS = (
    330  # a create runs inside the 300 s Lambda: a longer-held lock is a dead holder's
)
EIP_PENDING_PREFIX = "nat#eip#"  # an allocation whose release still has to be retried
EIP_PENDING_TTL_S = 7 * 86400
EIP_STUCK_ALERT_S = (
    6 * 86400
)  # a pending release this old is said: the row expires at 7 days


def _seconds_left() -> float:
    """Seconds before this invocation's deadline (infinite when the deadline is unknown)."""
    return (_DEADLINE[0] - time.time()) if _DEADLINE[0] else float("inf")


def _out_of_time() -> bool:
    """True when too little of the Lambda's time is left for another wait."""
    return _seconds_left() < DEADLINE_MARGIN_S


def _sleep_within_deadline(seconds: float) -> bool:
    """Sleep ``seconds`` unless the deadline would leave no margin; False (no sleep) then. Every
    wait loop in this module goes through here, so none outruns the Lambda."""
    if _seconds_left() - seconds < DEADLINE_MARGIN_S:
        return False
    time.sleep(seconds)
    return True


def _nat_state(ec2, nat_id: str) -> str:
    try:
        gws = ec2.describe_nat_gateways(NatGatewayIds=[nat_id]).get("NatGateways", [])
        return gws[0].get("State", "") if gws else "deleted"
    except Exception:  # noqa: BLE001 - unknown: treat as not failed
        return ""


# create_nat_gateway errors that point at the subnet or its AZ (anything else - limits,
# throttling, permissions - is not the AZ's fault and goes to the "Networking FAILED" alert)
AZ_ERROR_CODES = (
    "InsufficientFreeAddressesInSubnet",
    "InvalidSubnetID.NotFound",
    "InvalidSubnet",
    "Unsupported",
    "ServerInternal",
    "InternalError",
    "ServiceUnavailable",
    "Unavailable",
)


def _az_error(e: Exception) -> str:
    """The error code if ``e`` points at the subnet or its AZ, else ''."""
    code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
    return code if code in AZ_ERROR_CODES else ""


def _create_nat_with_failover(ec2, table) -> dict:
    """Create the NAT in the first subnet not marked bad; a create error marks that subnet bad
    and tries the next. The first subnet is the primary AZ; any other is a failover, alerted.
    """
    state = _az_state(table)
    errors = []
    for subnet in _subnet_order(state):
        try:
            nat_id = _create_nat(ec2, subnet)
        except (
            Exception
        ) as e:  # noqa: BLE001 - an AZ error tries the next AZ; others raise
            code = _az_error(e)
            if not code:
                raise
            errors.append(f"{subnet}: {code}")
            _mark_bad(table, subnet, f"create_nat_gateway failed: {code}")
            continue
        if subnet != PUBLIC_SUBNETS[0]:
            _alert_failover(table, subnet, state)
        return {"id": nat_id, "state": "pending", "subnet": subnet, "created": None}
    raise NatNotReady(
        f"NAT could not be created in any subnet ({'; '.join(errors)}); the task retries, "
        "check AWS Health for the region",
        alert=True,
    )


def _failover_nat(ec2, table, nat_id: str) -> str:
    """Tasks have no egress through ``nat_id``: delete it and mark its subnet bad, so _ensure_nat
    creates the replacement in another AZ. Only if it is still the current NAT, and at most once
    per FAILOVER_MIN_INTERVAL_S (several tasks may report the same outage). Returns the outcome:
    "done", or "skipped" (already replaced / recent failover). Raises NatNotReady if the delete
    failed (the claim is released, so the next request can retry)."""
    nat = _nat_info(ec2)
    if not nat or nat["id"] != nat_id:
        observe(
            "nat",
            "failover_skipped",
            status="ok",
            reason="already_replaced",
        )
        return "skipped"
    if not _claim_failover(table):
        observe(
            "nat",
            "failover_skipped",
            status="ok",
            reason="recent_failover",
        )
        return "skipped"
    if not _fail_subnet(ec2, table, nat, "tasks have no internet through it"):
        _set_az_state(table, last_failover=0)
        raise NatNotReady(f"could not delete NAT {nat['id']} for the failover")
    return "done"


def _claim_failover(table) -> bool:
    """Atomically take the failover slot (one per FAILOVER_MIN_INTERVAL_S across instances)."""
    now = int(time.time())
    try:
        table.update_item(
            Key={"cache_key": AZ_STATE_KEY},
            UpdateExpression="SET last_failover = :now",
            ConditionExpression="attribute_not_exists(last_failover) OR last_failover < :cut",
            ExpressionAttributeValues={
                ":now": now,
                ":cut": now - FAILOVER_MIN_INTERVAL_S,
            },
        )
        return True
    except Exception as e:  # noqa: BLE001 - the guard, or DynamoDB down
        if not condition_failed(e):
            observe(
                "nat",
                "failover_claim_failed",
                status="warn",
                err=type(e).__name__,
            )
        return False


def _fail_subnet(ec2, table, nat: dict, reason: str) -> bool:
    """Mark the NAT's subnet bad and delete the NAT. False if the delete failed."""
    _mark_bad(table, nat["subnet"], f"{reason} ({nat['id']})")
    # counted: if AWS later shows this NAT as failed, it does not mark the subnet bad again
    seen = list(_az_state(table).get("failed_nats") or [])
    _set_az_state(table, failed_nats=(seen + [nat["id"]])[-20:])
    try:
        _delete_nat_gateway(ec2, nat["id"])
        return True
    except Exception as e:  # noqa: BLE001 - reported to the caller
        observe(
            "nat",
            "delete_failed",
            status="warn",
            nat=nat["id"],
            err=e,
        )
        return False


# --- AZ state (one item, nat#azstate) ---------------------------------------------------------


def _az_table():
    """The api-cache table (the same one the lease lookups use)."""
    return _lease_table()


def _az_state(table) -> dict:
    try:
        return table.get_item(Key={"cache_key": AZ_STATE_KEY}).get("Item") or {}
    except Exception as e:  # noqa: BLE001 - no state: primary first
        observe(
            "nat",
            "azstate_unreadable",
            status="warn",
            err=type(e).__name__,
        )
        return {}


def _set_az_state(table, **fields) -> None:
    try:
        # read strictly: an unreadable item must not be overwritten with only ``fields``
        current = table.get_item(Key={"cache_key": AZ_STATE_KEY}).get("Item") or {}
        item = {
            **current,
            **fields,
            "cache_key": AZ_STATE_KEY,
            "ttl": int(time.time()) + 7 * 86400,
        }
        table.put_item(Item=item)
    except Exception as e:  # noqa: BLE001 - placement still works, without memory
        observe(
            "nat",
            "azstate_write_failed",
            status="warn",
            err=type(e).__name__,
        )


def _mark_bad(table, subnet: str, reason: str) -> None:
    if not subnet:
        return
    found = _az_state(table).get("bad")
    bad = dict(found) if isinstance(found, dict) else {}
    bad[subnet] = {
        "until": int(time.time()) + BAD_SUBNET_MINUTES * 60,
        "reason": reason[:200],
    }
    _set_az_state(table, bad=bad)
    observe(
        "nat",
        "subnet_marked_bad",
        status="warn",
        subnet=subnet,
        minutes=BAD_SUBNET_MINUTES,
        reason=reason,
    )


def _bad_until(state: dict, subnet: str) -> int:
    """When ``subnet``'s bad mark ends (0 if none or unreadable)."""
    try:
        return int(((state.get("bad") or {}).get(subnet) or {}).get("until", 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def _subnet_order(state: dict) -> list:
    """Subnets not marked bad, in AZ order; then the bad ones, the one marked bad longest ago
    first (if every AZ looks bad, still try)."""
    now = time.time()
    good = [s for s in PUBLIC_SUBNETS if _bad_until(state, s) <= now]
    rest = sorted(
        (s for s in PUBLIC_SUBNETS if s not in good), key=lambda s: _bad_until(state, s)
    )
    return good + rest


def _alert_failover(table, subnet: str, state: dict) -> None:
    primary = PUBLIC_SUBNETS[0]
    reason = ((state.get("bad") or {}).get(primary) or {}).get("reason", "unknown")
    _set_az_state(table, failed_over=True)
    _notify(
        f"NAT failover — the NAT was created in {subnet} because the primary subnet {primary} "
        f"is marked unavailable ({reason}). Egress resumes when it is ready (a few minutes); "
        f"{primary} is tried again after {BAD_SUBNET_MINUTES} minutes. Check AWS Health for "
        "an Availability Zone event; nothing to do if it is an AWS outage"
    )


def _note_subnet_in_use(table, subnet: str) -> None:
    if subnet == (PUBLIC_SUBNETS[0] if PUBLIC_SUBNETS else subnet) and _az_state(
        table
    ).get("failed_over"):
        _set_az_state(table, failed_over=False)
        observe(
            "nat",
            "failback",
            status="ok",
            subnet=subnet,
            note="the NAT is back in the primary subnet",
        )


def _release_orphan_eips(ec2, table=None) -> None:
    """Release the unassociated VPC addresses THIS pipeline allocated (tag ``ManagedBy=
    <MANAGED_TAG>``; each costs money): a replaced NAT's, once its deletion has finished, or one
    left by a failed create. An unassociated address WITHOUT the tag is never released (it may be
    a person's, or another stack's): it is listed once in an operator alert (the list is kept in
    ``nat#azstate``; a new address re-alerts)."""
    try:
        eips = ec2.describe_addresses(Filters=[{"Name": "domain", "Values": ["vpc"]}])
        untagged = []
        for addr in eips.get("Addresses", []):
            if addr.get("AssociationId"):
                continue
            if _has_tag(addr, "ManagedBy", MANAGED_TAG):
                if not _release_eip(ec2, addr["AllocationId"]):
                    # one failure must not abort the sweep or skip the untagged alert
                    observe_warn_counted(
                        "nat",
                        "orphan_eip_release_failed",
                        key=(addr["AllocationId"],),
                        allocation=addr["AllocationId"],
                        note="an unassociated Elastic IP this pipeline allocated was not "
                        "released (it bills $0.005/h): the next create retries it; if it "
                        "repeats check nat-manager's ec2:ReleaseAddress or release it in the "
                        "EC2 console",
                    )
            elif not any(t.get("Key") == "ManagedBy" for t in addr.get("Tags") or []):
                untagged.append(addr["AllocationId"])
        _alert_untagged_eips(table if table is not None else _az_table(), untagged)
    except Exception as e:
        logger.warning("EIP cleanup failed: %s", e)


def _alert_untagged_eips(table, untagged: list) -> None:
    """Say once per address that an unassociated Elastic IP without our tag was left alone."""
    if not untagged:
        return
    stored = list(_az_state(table).get("untagged_eips") or [])  # in first-seen order
    new = sorted(set(untagged) - set(stored))
    if not new:
        return
    _set_az_state(table, untagged_eips=(stored + new)[-50:])  # the newest 50 seen
    observe_error(
        "nat",
        "untagged_eips",
        count=len(new),
        allocations=",".join(new[:10]),
        note=f"unassociated Elastic IP(s) without the ManagedBy={MANAGED_TAG} tag were NOT "
        "released (nat-manager only releases its own): each bills $0.005/h. If they are "
        f"leftover NAT addresses, release them in the EC2 console or tag them ManagedBy="
        f"{MANAGED_TAG} so nat-manager releases them; if they are someone's, ignore this "
        "(it is not repeated for these addresses)",
    )


def _create_nat(ec2, subnet: str = ""):
    """Create NAT Gateway with fresh EIP (new IP each time for reputation isolation). The address
    is tagged ``ManagedBy=<MANAGED_TAG>``: only tagged addresses are ever released here.
    """
    _release_orphan_eips(ec2)  # first (prevents AddressLimitExceeded)

    eip_alloc = ec2.allocate_address(
        Domain="vpc",
        TagSpecifications=[
            {
                "ResourceType": "elastic-ip",
                "Tags": [{"Key": "ManagedBy", "Value": MANAGED_TAG}],
            }
        ],
    )["AllocationId"]

    try:
        resp = ec2.create_nat_gateway(
            SubnetId=subnet or PUBLIC_SUBNETS[0],
            AllocationId=eip_alloc,
            TagSpecifications=[
                {
                    "ResourceType": "natgateway",
                    "Tags": [{"Key": "Name", "Value": NAT_TAG}],
                }
            ],
        )
    except Exception:
        try:  # an unused EIP costs money: release it before the next AZ is tried
            ec2.release_address(AllocationId=eip_alloc)
        except (
            Exception
        ) as e:  # noqa: BLE001 - the next create's orphan cleanup retries it
            logger.warning("Failed to release EIP %s: %s", eip_alloc, e)
        raise
    nat_id = resp["NatGateway"]["NatGatewayId"]
    logger.info("Created NAT: %s in %s", nat_id, subnet or PUBLIC_SUBNETS[0])
    return nat_id


def _update_route(ec2, nat_id):
    """Ensure private route table points to this NAT."""
    rtbs = ec2.describe_route_tables(
        Filters=[{"Name": "tag:Name", "Values": [f"{ENV_NAME}-private-rt"]}]
    )
    for rtb in rtbs.get("RouteTables", []):
        try:
            ec2.create_route(
                RouteTableId=rtb["RouteTableId"],
                DestinationCidrBlock="0.0.0.0/0",
                NatGatewayId=nat_id,
            )
        except Exception:
            ec2.replace_route(
                RouteTableId=rtb["RouteTableId"],
                DestinationCidrBlock="0.0.0.0/0",
                NatGatewayId=nat_id,
            )
        logger.info("Route updated: %s", rtb["RouteTableId"])
    # NAT 'available' != routable: the 0.0.0.0/0 route must also become ACTIVE
    # (there is a short propagation lag). Block here, inside the Lambda, until the
    # route is active so callers that get status=ready can actually egress. This
    # is where the readiness wait belongs — a long-lived Lambda/task, NOT the
    # trigger's 240s launch path (the old fail-closed livelock).
    _wait_route_active(ec2, nat_id)


def _route_active(ec2, nat_id) -> bool:
    """True if the env's private route table has an ACTIVE 0.0.0.0/0 route to nat_id."""
    try:
        rtbs = ec2.describe_route_tables(
            Filters=[{"Name": "tag:Name", "Values": [f"{ENV_NAME}-private-rt"]}]
        ).get("RouteTables", [])
        for rtb in rtbs:
            for r in rtb.get("Routes", []):
                if (
                    r.get("DestinationCidrBlock") == "0.0.0.0/0"
                    and r.get("NatGatewayId") == nat_id
                    and r.get("State") == "active"
                ):
                    return True
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("Route-active check error: %s", e)
    return False


def _wait_route_active(ec2, nat_id, max_seconds: int = 120) -> bool:
    """Poll until the default route to nat_id is ACTIVE (propagation lag after NAT
    becomes available). Returns True when active, False on timeout (caller logs)."""
    for _ in range(max(1, max_seconds // 5)):
        if _route_active(ec2, nat_id):
            logger.info("Default route active -> %s", nat_id)
            return True
        if not _sleep_within_deadline(5):
            logger.warning(
                "Default route to %s not confirmed active: out of Lambda time", nat_id
            )
            return False
    logger.warning("Default route to %s not active after %ds", nat_id, max_seconds)
    return False


def _wait_for_nat(ec2) -> bool:
    """Wait for the NAT to become available (another instance is creating it), within this
    Lambda's deadline. True when it is available. False (said once, with the NAT id and state)
    when it failed or never became available, or time ran out: the caller answers not_ready and
    the task's readiness loop asks again."""
    nat_id = ""
    for _ in range(NAT_WAIT_ATTEMPTS):
        if _out_of_time():
            break
        nat_id = _find_nat(ec2) or ""
        if not nat_id:
            _sleep_within_deadline(10)
            continue
        return _await_available(ec2, nat_id)
    observe_warn_counted(
        "nat",
        "wait_expired",
        key=(nat_id or "none",),
        every=10,
        nat=nat_id or "none",
        note="no NAT became available within this Lambda's time: the caller is answered "
        "not_ready and retries; if it repeats check for a stuck create (lock#nat-manager)",
    )
    return False


def _await_available(ec2, nat_id: str) -> bool:
    """One wait on ``nat_id``: True when available; False (said, counted) when the waiter gave up
    or the state could not be read."""
    from botocore.exceptions import ClientError, WaiterError

    try:
        ec2.get_waiter("nat_gateway_available").wait(
            NatGatewayIds=[nat_id],
            WaiterConfig={"Delay": 10, "MaxAttempts": _wait_attempts_left()},
        )
        return True
    except ClientError as e:  # the API call itself failed (not a Waiter verdict)
        code = e.response.get("Error", {}).get("Code", "")
        observe_warn_counted(
            "nat",
            "wait_error",
            key=(nat_id, code),
            every=10,
            nat=nat_id,
            error=code or type(e).__name__,
            note="the NAT state could not be read while waiting for it (a Waiter treats "
            "that as not available): the caller is answered not_ready and retries; if it "
            "repeats check nat-manager's ec2:DescribeNatGateways and AWS Health",
        )
    except WaiterError as e:
        observe_warn_counted(
            "nat",
            "wait_failed",
            key=(nat_id,),
            every=10,
            nat=nat_id,
            state=_nat_state(ec2, nat_id) or "unknown",
            error=type(e).__name__,
            note="the NAT failed or did not become available: the caller is answered "
            "not_ready and retries; if it repeats check the NAT in the EC2 console / AWS Health",
        )
    return False


# === VPC Endpoints ===


def _find_endpoints(ec2):
    """Find managed VPC endpoints by tag."""
    resp = ec2.describe_vpc_endpoints(
        Filters=[
            {"Name": "tag:ManagedBy", "Values": [MANAGED_TAG]},
            {
                "Name": "vpc-endpoint-state",
                "Values": ["available", "pending", "deleting"],
            },
        ]
    )
    return resp.get("VpcEndpoints", [])


def _ensure_endpoints(ec2, region):
    """Create missing VPC endpoints. Each checked individually.

    Only 'available'/'pending' endpoints count as PRESENT — a 'deleting' endpoint
    is NOT present (the create-after-delete race: treating 'deleting' as present
    skipped recreation, leaving instances with no endpoints -> can't register).
    We wait out any 'deleting' endpoint for a service, then (re)create it."""
    present = {
        e["ServiceName"].split(".")[-1]
        for e in _find_endpoints(ec2)
        if e["State"] in ("available", "pending")
    }
    for svc in INTERFACE_ENDPOINTS:
        if svc in present:
            logger.info("Endpoint %s already present", svc)
            continue
        _wait_out_deleting(ec2, region, svc)
        if _endpoint_present_untagged(ec2, region, svc):
            logger.info("Endpoint %s present (untagged)", svc)
            continue
        _create_endpoint(ec2, region, svc)
    _add_endpoint_sg(ec2)

    _wait_endpoints_available(ec2)


def _wait_endpoints_available(ec2) -> None:
    """Wait (within the Lambda's deadline) until no managed endpoint is pending; said, not raised,
    when time runs out: the caller's readiness check then reports the missing endpoints.
    """
    for _ in range(30):
        pending = [e for e in _find_endpoints(ec2) if e["State"] == "pending"]
        if not pending:
            return
        if not _sleep_within_deadline(10):
            observe_warn_counted(
                "nat",
                "endpoints_pending",
                key=("endpoints",),
                every=10,
                pending=len(pending),
                note="endpoints are still pending at this Lambda's deadline: the caller is "
                "answered not_ready (missing endpoints) and retries; if it repeats check the "
                "VPC endpoints in the console",
            )
            return


def _add_endpoint_sg(ec2) -> int:
    """Add ``ENDPOINT_SG`` to every managed endpoint that lacks it (those created before it was
    passed). Returns how many were changed. A failure is said and the rest go on: only callers
    admitted through that SG (the OpenSERP updater) are affected. Never raises."""
    if not ENDPOINT_SG:
        return 0
    changed = 0
    for e in _find_endpoints(ec2):
        groups = {g.get("GroupId") for g in e.get("Groups", [])}
        if e.get("State") not in ("available", "pending") or ENDPOINT_SG in groups:
            continue
        try:
            ec2.modify_vpc_endpoint(
                VpcEndpointId=e["VpcEndpointId"], AddSecurityGroupIds=[ENDPOINT_SG]
            )
            changed += 1
        except (
            Exception
        ) as err:  # noqa: BLE001 - said; the pipeline's own SGs still work
            observe(
                "nat",
                "endpoint_sg_not_added",
                status="warn",
                endpoint=e.get("VpcEndpointId"),
                error=type(err).__name__,
                note="callers admitted only through VpcEndpointSG (the OpenSERP updater build) "
                "cannot reach this endpoint; check nat-manager's ec2:ModifyVpcEndpoint",
            )
    if changed:
        observe("nat", "endpoint_sg_added", count=changed)
    return changed


def _wait_out_deleting(ec2, region, svc):
    """Block until any 'deleting' endpoint for this service is gone (so a fresh one
    can be created without the racy exists-check false-matching it)."""
    service_name = f"com.amazonaws.{region}.{svc}"
    for _ in range(30):
        resp = ec2.describe_vpc_endpoints(
            Filters=[
                {"Name": "service-name", "Values": [service_name]},
                {"Name": "vpc-id", "Values": [VPC_ID]},
                {"Name": "vpc-endpoint-state", "Values": ["deleting"]},
            ]
        )
        if not resp.get("VpcEndpoints"):
            return
        logger.info("Waiting for %s endpoint to finish deleting...", svc)
        if not _sleep_within_deadline(10):
            raise NatNotReady(
                f"the {svc} endpoint is still deleting at the Lambda's deadline; "
                "the next create continues"
            )


def _endpoint_present_untagged(ec2, region, svc):
    """True if a usable (available/pending) endpoint exists for this service —
    'deleting' does NOT count as present."""
    service_name = f"com.amazonaws.{region}.{svc}"
    resp = ec2.describe_vpc_endpoints(
        Filters=[
            {"Name": "service-name", "Values": [service_name]},
            {"Name": "vpc-id", "Values": [VPC_ID]},
            {"Name": "vpc-endpoint-state", "Values": ["available", "pending"]},
        ]
    )
    return len(resp.get("VpcEndpoints", [])) > 0


def _create_endpoint(ec2, region, svc):
    """Create a single VPC interface endpoint with private DNS.

    Tolerates the AWS 'private-dns-enabled cannot be set because there is already
    a conflicting DNS domain' error: a just-deleted endpoint's private-DNS
    association lingers briefly after the endpoint leaves 'deleting', so a fresh
    create can be rejected. We wait the deleting endpoint out and retry; if a
    usable endpoint appears meanwhile, that's success. (This is distinct from the
    exists-check race — here AWS rejects the create outright on the DNS domain.)"""
    from botocore.exceptions import ClientError

    service_name = f"com.amazonaws.{region}.{svc}"
    for attempt in range(6):
        if _out_of_time():
            raise NatNotReady(
                f"no time left to create the {svc} endpoint (attempt {attempt + 1}); "
                "the next create continues"
            )
        try:
            _issue_endpoint_create(ec2, service_name, svc)
            return
        except ClientError as e:
            if not _is_dns_conflict(e):
                raise
            # A prior endpoint's private-DNS still lingers. If a usable one now
            # exists, we're done; otherwise wait out the deleting one and retry.
            if _endpoint_present_untagged(ec2, region, svc):
                logger.info("Endpoint %s now present (DNS conflict resolved)", svc)
                return
            logger.info(
                "DNS-domain conflict creating %s (attempt %d) — waiting out deleting",
                svc,
                attempt + 1,
            )
            _wait_out_deleting(ec2, region, svc)
            if not _sleep_within_deadline(10):
                raise NatNotReady(
                    f"no time left to retry the {svc} endpoint create; the next create continues"
                ) from e
    # Last resort: if it's present after all retries, success; else raise.
    if _endpoint_present_untagged(ec2, region, svc):
        return
    raise RuntimeError(f"Could not create endpoint {svc} — persistent DNS conflict")


def _is_dns_conflict(e: Exception) -> bool:
    msg = str(e)
    return "conflicting DNS domain" in msg or "private-dns-enabled" in msg


def _issue_endpoint_create(ec2, service_name: str, svc: str) -> None:
    """One create_vpc_endpoint call for ``svc`` (Interface, private DNS, tagged as managed)."""
    ec2.create_vpc_endpoint(
        VpcId=VPC_ID,
        ServiceName=service_name,
        VpcEndpointType="Interface",
        SubnetIds=PRIVATE_SUBNETS,
        SecurityGroupIds=[
            sg for sg in [SECURITY_GROUP, OPENSERP_SG, ENDPOINT_SG] if sg
        ],
        PrivateDnsEnabled=True,
        TagSpecifications=[
            {
                "ResourceType": "vpc-endpoint",
                "Tags": [
                    {"Key": "Name", "Value": f"{ENV_NAME}-{svc}"},
                    {"Key": "ManagedBy", "Value": MANAGED_TAG},
                ],
            }
        ],
    )
    logger.info("Created endpoint: %s", svc)


# === Notifications ===


def _notify(message):
    """Operator notice through the one publisher (``observe.publish_alert``: email + Slack,
    secrets masked, never raises). Subject: the text before " — "."""
    from src.utils.observe import publish_alert

    publish_alert(f"WWII Pipeline: {message.split(' — ')[0]}", message, attempts=3)


NAT_HOURLY_USD = (
    0.045  # us-east-1 NAT gateway hour (plus $0.045/GB processed, not counted)
)


def _demand_reasons() -> str:
    """What is holding the NAT up, for the UP / DOWN notices: live lease ids and running task
    groups (best effort, never raises; the demand decision itself is ``_nat_demand_present``).
    """
    return f"{_lease_reasons()}; {_task_reasons()}"


def _lease_reasons() -> str:
    try:
        from src.utils.ddb_scan import scan_prefix

        now = int(time.time())
        items = scan_prefix(
            _lease_table(),
            "nat#lease#",
            projection="cache_key, #t",
            names={"#t": "ttl"},
        )
        leases = [
            str(i.get("cache_key", ""))[len("nat#lease#") :]
            for i in items
            if i.get("ttl") is None or int(i["ttl"]) > now
        ]
        return "leases: " + _listed(leases)
    except Exception as e:  # noqa: BLE001 - a notice detail, not a decision
        return f"leases: unreadable ({type(e).__name__})"


def _task_reasons() -> str:
    try:
        ecs = _ecs_client()
        cluster = f"{ENV_NAME}-wwii-pipeline"
        arns = ecs.list_tasks(cluster=cluster, desiredStatus="RUNNING").get(
            "taskArns", []
        )
        tasks = (
            ecs.describe_tasks(cluster=cluster, tasks=arns[:100]).get("tasks", [])
            if arns
            else []
        )
        free = nat_free_groups()
        groups = {
            str(t.get("group", "") or "?")
            for t in tasks
            if (t.get("group", "") or "") not in free
        }
        return "tasks: " + _listed(groups)
    except Exception as e:  # noqa: BLE001
        return f"tasks: unreadable ({type(e).__name__})"


def _listed(names, limit: int = 8) -> str:
    """Up to ``limit`` sorted names, then "+N more" so a cut list never reads as complete."""
    names = sorted(names)
    if not names:
        return "none"
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" +{more} more" if more > 0 else "")


def _nat_details(ec2, nat_id: str) -> dict:
    """{id, ip, subnet, created} of one NAT ({"id": nat_id} if it cannot be described)."""
    try:
        gw = ec2.describe_nat_gateways(NatGatewayIds=[nat_id])["NatGateways"][0]
    except Exception:  # noqa: BLE001 - a notice detail
        return {"id": nat_id}
    addrs = gw.get("NatGatewayAddresses") or [{}]
    return {
        "id": nat_id,
        "ip": addrs[0].get("PublicIp", "?"),
        "subnet": gw.get("SubnetId", "?"),
        "created": gw.get("CreateTime"),
    }


def _announce_nat_once(ec2, table) -> None:
    """Say UP for the live NAT unless it was said already (``announced_nat`` on the NAT state
    row): a create that timed out leaves the NAT for a later call to find, and that call must
    still announce it (else a DOWN would arrive for a NAT never seen up). Never raises.
    """
    try:
        nat_id = _find_nat(ec2) or ""
        if not nat_id or _az_state(table).get("announced_nat") == nat_id:
            return
        _say_nat_up(ec2, nat_id)
        _set_az_state(table, announced_nat=nat_id)
    except Exception as e:  # noqa: BLE001 - a notice must never fail the create
        observe("nat", "up_not_announced", status="warn", err=type(e).__name__)


def _say_nat_up(ec2, nat_id: str) -> None:
    """The NAT came up: one notice (owner 2026-12-14: watch the NAT go up and down) naming it,
    its public IP, and what asked for it."""
    nat = _nat_details(ec2, nat_id)
    why = _demand_reasons()
    observe(
        "nat",
        "up",
        nat=nat["id"],
        ip=nat.get("ip"),
        subnet=nat.get("subnet"),
        demand=why,
    )
    _notify(
        f"Networking UP — NAT {nat['id']} ({nat.get('ip', '?')}, {nat.get('subnet', '?')}) and "
        f"the VPC endpoints are ready. Wanted by: {why}. Costs about ${NAT_HOURLY_USD}/h plus "
        "data while up; nat_teardown removes it once nothing holds a lease or runs. If it "
        "should not be up: look for the lease or task above."
    )


def _say_nat_down(nat: dict, forced: bool = False) -> None:
    """The NAT was deleted: one notice with how long it was up and that time's hourly charge."""
    created = nat.get("created")
    hours = None
    if created is not None:
        try:
            import datetime as _dt

            hours = (
                _dt.datetime.now(_dt.timezone.utc) - created
            ).total_seconds() / 3600
        except Exception:  # noqa: BLE001 - a notice detail
            hours = None
    up = (
        f"{hours:.1f} h (~${hours * NAT_HOURLY_USD:.2f} in hourly charges)"
        if hours
        else "?"
    )
    observe(
        "nat", "down", nat=nat.get("id"), ip=nat.get("ip"), hours=round(hours or 0, 2)
    )
    _notify(
        f"Networking DOWN — NAT {nat.get('id', '?')} ({nat.get('ip', '?')}) and the VPC "
        f"endpoints deleted after {up}. "
        + (
            "A FORCED delete (demand was not checked): a running task may have lost egress. "
            if forced
            else "Nothing held a lease or ran. "
        )
        + "The next task that needs egress brings a new NAT up (with a new public IP)."
    )
