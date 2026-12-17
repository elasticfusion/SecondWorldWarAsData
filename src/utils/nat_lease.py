"""Job-aware NAT leases (M3 of CONCURRENCY_AND_NAT_SPEC §4).

Replaces the timing-heuristic NAT teardown (task-count + lock-scan + age windows,
which races a PROVISIONING task) with an explicit, cluster-wide **demand** signal:

    NAT is UP iff any job needs egress OR queued work will need it imminently.

Each network-needing task writes a **lease** (`nat#lease#{task_id}`) with a short
TTL and heartbeats it while alive; it deletes the lease on exit (normal + SIGTERM).
Demand = count of live (non-expired) leases. A crashed/spot-killed task cannot leak
demand forever — its lease expires by TTL. `nat_manager`/`openserp_manager` compute
demand from **live leases + running ECS tasks + pending queues** (ground truth), so
a missed decrement self-heals.

This module is import-safe with no side effects and defaults to the SAFE choice on
any error: "demand present" (never tear NAT down on uncertainty).
"""

from __future__ import annotations

import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Lease key namespace. Demand = count of keys with this prefix that are live.
LEASE_PREFIX = "nat#lease#"

# Default lease TTL (seconds). Must exceed the heartbeat interval by a comfortable
# margin so a slow heartbeat doesn't let the lease expire under a live task.
DEFAULT_LEASE_TTL = int(os.getenv("NAT_LEASE_TTL_SECONDS", "900"))  # 15 min


def _table(region: Optional[str] = None):
    from src.utils.aws_clients import get_dynamo_table

    return get_dynamo_table(region=region)


def _task_id() -> str:
    """Stable identifier for this unit of work's lease.

    Prefers the ECS task id (set from container metadata at entrypoint import);
    falls back to hostname+pid for local runs so leases are still unique.
    """
    tid = os.getenv("ECS_TASK_ID", "")
    if tid:
        return tid
    import socket

    return f"{socket.gethostname()}-{os.getpid()}"


def acquire_lease(
    ttl_seconds: int = DEFAULT_LEASE_TTL,
    task_id: Optional[str] = None,
    event: str = "lease_acquire_failed",
) -> bool:
    """Register this task's NAT demand. Idempotent (re-put refreshes the lease).

    Returns True on success. On error, returns False but never raises — lease
    acquisition must not block the pipeline (demand is also cross-checked against
    running tasks, so a missed lease is recoverable).
    """
    tid = task_id or _task_id()
    try:
        _table().put_item(
            Item={
                "cache_key": f"{LEASE_PREFIX}{tid}",
                "response": str(int(time.time())),
                "ttl": int(time.time()) + ttl_seconds,
            }
        )
        logger.info("Acquired NAT lease: %s%s", LEASE_PREFIX, tid)
        return True
    except Exception as e:  # noqa: BLE001 - said (counted); the pipeline is not blocked
        from src.utils.observe import observe_warn_counted

        # One line per failure, uncounted: the CloudWatch metric filter NatLeaseFailures
        # (cloudformation/events.yaml) counts this exact text; the counted warning below is
        # throttled (1st and every 10th) and would starve the alarm (threshold 5 in 5 min).
        logger.warning("Failed to acquire NAT lease: %s (%s)", tid, type(e).__name__)
        observe_warn_counted(
            "nat",
            event,
            key=(tid, type(e).__name__),
            every=10,
            task=tid,
            error=type(e).__name__,
            note="this task's NAT demand is not registered, so the NAT may be torn down under "
            "the live task (running-task checks are the only safeguard): check the task "
            "role's dynamodb:PutItem on nat#lease#*",
        )
        return False


def heartbeat_lease(
    ttl_seconds: int = DEFAULT_LEASE_TTL, task_id: Optional[str] = None
) -> None:
    """Extend this task's lease TTL. Called periodically alongside the S3 sync loop."""
    acquire_lease(
        ttl_seconds=ttl_seconds, task_id=task_id, event="lease_heartbeat_failed"
    )


def release_lease(task_id: Optional[str] = None) -> None:
    """Drop this task's NAT demand (normal exit, SIGTERM, or human-gate park)."""
    tid = task_id or _task_id()
    try:
        _table().delete_item(Key={"cache_key": f"{LEASE_PREFIX}{tid}"})
        logger.info("Released NAT lease: %s%s", LEASE_PREFIX, tid)
    except Exception as e:  # noqa: BLE001 - the lease lapses by TTL
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "nat",
            "lease_release_failed",
            key=(tid, type(e).__name__),
            task=tid,
            error=type(e).__name__,
            note="the NAT lease was not released and keeps the NAT up until it lapses "
            f"({DEFAULT_LEASE_TTL // 60} min): check the task role's dynamodb:DeleteItem on nat#lease#*",
        )


def live_lease_count(region: Optional[str] = None) -> int:
    """Count non-expired NAT leases (cluster-wide demand from leases).

    DynamoDB TTL deletion is eventually consistent (can lag minutes), so filter
    expired leases in-code by their `ttl` rather than trusting deletion latency.
    """
    now = int(time.time())
    count = 0
    try:
        table = _table(region)
        kwargs = {
            "FilterExpression": "begins_with(cache_key, :p)",
            "ExpressionAttributeValues": {":p": LEASE_PREFIX},
            "ProjectionExpression": "cache_key, #t",
            "ExpressionAttributeNames": {"#t": "ttl"},
        }
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get("Items", []):
                ttl = item.get("ttl")
                if ttl is None or int(ttl) > now:
                    count += 1
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            kwargs["ExclusiveStartKey"] = lek
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("Lease count failed: %s — assuming demand present", e)
        return 1  # SAFE: assume demand so NAT is not torn down on error
    return count


def has_nat_demand(
    running_task_count: int = 0,
    pending_queue_depth: int = 0,
    region: Optional[str] = None,
) -> bool:
    """Cluster-wide NAT demand (the §4 invariant, ground-truth cross-checked).

    Demand exists if ANY of: live leases > 0, running (non-openserp) tasks > 0,
    or queued work implies imminent demand. Callers pass the ECS/queue ground
    truth so a dropped lease self-heals.
    """
    if running_task_count > 0 or pending_queue_depth > 0:
        return True
    return live_lease_count(region) > 0


# nat-manager's Lambda Timeout is 300 s (cloudformation/compute.yaml): a client that gives up sooner
# (boto3's default read timeout is 60 s, and botocore RETRIES a read timeout) re-invokes a create
# that is still running. The read timeout must exceed the callee's timeout.
NAT_MANAGER_READ_TIMEOUT_S = 310


MIN_READ_TIMEOUT_S = 30


def read_timeout_for(remaining_s: Optional[float], margin_s: int) -> int:
    """The read timeout for a synchronous nat-manager invoke made from a Lambda with
    ``remaining_s`` seconds left (None: unknown, a local run): nat-manager's own timeout, but
    never past the CALLER's deadline less ``margin_s`` (kept for the caller to report and finish).
    The ``MIN_READ_TIMEOUT_S`` floor applies only when that much fits: when less is left this
    returns 0 and the caller must NOT invoke (it reports not_ready; the next run retries).
    The one place that derives it (the poller and the teardown decider).
    """
    if remaining_s is None:
        return NAT_MANAGER_READ_TIMEOUT_S
    fits = int(remaining_s) - margin_s
    if fits < MIN_READ_TIMEOUT_S:
        return 0
    return min(NAT_MANAGER_READ_TIMEOUT_S, fits)


def nat_manager_client(read_timeout_s: int = NAT_MANAGER_READ_TIMEOUT_S):
    """A Lambda client for SYNCHRONOUS nat-manager invokes: a read timeout above the callee's,
    no botocore retries (one create/delete at a time; a retried invoke re-ran a create that was
    still working). The one place that builds it."""
    import boto3
    from botocore.config import Config

    from src.utils.aws_clients import get_aws_region

    return boto3.client(
        "lambda",
        region_name=get_aws_region(),
        config=Config(
            read_timeout=read_timeout_s,
            connect_timeout=10,
            retries={"max_attempts": 1},
        ),
    )


def _nat_manager_name(env_name: Optional[str] = None) -> str:
    return f"{env_name or os.getenv('ENV_NAME', 'dev')}-wwii-nat-manager"


def _error_type(text: str) -> str:
    """The ``errorType`` of a Lambda FunctionError payload ('unknown' when it has none): never the
    message or the stack trace, which can carry values."""
    import json

    try:
        found = json.loads(text).get("errorType")
    except (ValueError, AttributeError):
        return "unknown"
    return str(found)[:80] if found else "unknown"


def invoke_nat_manager(
    request: dict,
    *,
    env_name: Optional[str] = None,
    read_timeout_s: int = NAT_MANAGER_READ_TIMEOUT_S,
    client=None,
) -> Optional[dict]:
    """Invoke the nat-manager Lambda SYNCHRONOUSLY with ``request`` (e.g. {"action": "create"}).
    Returns its answer ({} when the payload is not a JSON object), or None when the Lambda itself
    failed (``FunctionError``: said, with the action). Raises on an invoke error (timeout,
    throttle, permissions): the caller decides. The one sync-invoke path for the poller, the
    teardown decider and the task entrypoint."""
    import json

    from src.utils.observe import observe_warn_counted

    lam = client or nat_manager_client(read_timeout_s)
    resp = lam.invoke(
        FunctionName=_nat_manager_name(env_name),
        InvocationType="RequestResponse",
        Payload=json.dumps(request).encode(),
    )
    body = resp["Payload"].read() if resp.get("Payload") else b""
    text = body.decode("utf-8", "replace")
    if resp.get("FunctionError"):
        observe_warn_counted(
            "nat",
            "manager_function_error",
            key=(str(request.get("action", "")),),
            action=str(request.get("action", "")),
            error=_error_type(text),
            note="the nat-manager Lambda failed (FunctionError): read its CloudWatch logs; "
            "the caller treats the NAT as not ready and retries",
        )
        return None
    try:
        payload = json.loads(text or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def ensure_nat_ready(
    timeout_s: int = 45,
    env_name: Optional[str] = None,
    read_timeout_s: int = 60,
) -> bool:
    """Bring the NAT up and CONFIRM it is ready (NAT + required interface endpoints available).

    Invokes ``<env>-wwii-nat-manager`` SYNCHRONOUSLY (action=create), then polls action=verify for
    up to ``timeout_s``: an async nudge raced callers ahead of NAT availability (ECR pull i/o
    timeouts). False when not ready in time or an invoke failed; the caller retries or alerts.
    Call from OUTSIDE the VPC, or while egress exists: the Lambda API endpoint is part of the NAT
    cycle. Never raises."""
    # ``read_timeout_s``: how long the synchronous create may block (nat-manager runs up to 300 s;
    # a caller with less time left passes less). Never retried: one create at a time.
    lam = nat_manager_client(read_timeout_s)

    def call(action: str) -> dict:
        return (
            invoke_nat_manager({"action": action}, env_name=env_name, client=lam) or {}
        )

    try:
        if call("create").get("status") == "ready":
            return True
    except Exception as e:  # noqa: BLE001
        logger.warning("NAT create invoke failed: %s", e)
        return False
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(10)
        try:
            if call("verify").get("ready"):
                return True
        except Exception as e:  # noqa: BLE001
            logger.warning("NAT verify invoke failed: %s", e)
            return False
    logger.warning("NAT not ready within %ds", timeout_s)
    return False
