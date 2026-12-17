"""NAT/endpoint TEARDOWN decider — the SOLE owner of networking teardown.

Lifecycle model (owner directive 2026-10-15):
  * Phases 1/2/3 NEVER tear down NAT/endpoints — they may only REQUEST start via the
    nat_manager Lambda (action=create).
  * nat_manager owns bring-up (action=create) + the actual delete primitive
    (action=delete), but DELETE is invoked ONLY from here.
  * THIS Lambda is the only teardown decider. It fires on a 4-HOUR cron. On each run:
      - If the DynamoDB queue has work being processed OR waiting to be processed, OR any
        container is running an ongoing process  ->  do NOTHING.
      - If a container is on with ongoing work, re-check every 10 MINUTES (a one-shot
        self-rescheduled EventBridge Scheduler invoke) until idle — don't wait for the
        next 4h tick.
      - Only when the queue is empty AND no container is processing  ->  tear down NAT +
        endpoints (nat_manager action=delete).

Demand = `nat_manager._nat_demand_present()` (single source of truth): live nat#lease#
entries, running non-openserp ECS pipeline tasks, in-flight OCR Batch jobs, and
pending/ready Grok batch_job# rows. Fail-safe: on ANY uncertainty, keep NAT (never tear
down on error).
"""

import logging
import os
from src.utils.aws_clients import get_aws_region, get_dynamo_table
from src.utils.observe import observe_error, observe_warn

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ENV_NAME = os.getenv("ENV_NAME", "dev")
REGION = get_aws_region()
RECHECK_MINUTES = int(os.getenv("NAT_TEARDOWN_RECHECK_MINUTES", "10"))
_RECHECK_SCHEDULE = f"{ENV_NAME}-wwii-nat-teardown-recheck"
TEARDOWN_MARGIN_S = 20  # kept free to report after the delete answers
# A failed teardown attempt leaves this row (NOT under nat#lease#: it is never NAT demand), so the
# next run's cheap DynamoDB gate falls through to the EC2 NAT check instead of reading "nothing
# to do" and leaving an idle NAT up until someone notices. It lapses on its own (ttl) so a NAT
# that did go away cannot keep the Lambda probing forever.
FAILED_MARKER_KEY = "nat#teardown#failed"
FAILED_MARKER_TTL_S = int(os.getenv("NAT_TEARDOWN_FAILED_TTL_S", "3600"))


def _nat_present(ec2) -> bool:
    """True if a NAT gateway exists (available/pending) — nothing to tear down if not."""
    resp = ec2.describe_nat_gateways(
        Filters=[
            {"Name": "tag:Name", "Values": [f"{ENV_NAME}-nat"]},
            {"Name": "state", "Values": ["available", "pending"]},
        ]
    )
    return bool(resp.get("NatGateways", []))


STATUS_PORT = int(os.getenv("STATUS_PORT", "8077"))
STATUS_HTTP_TIMEOUT = int(os.getenv("STATUS_HTTP_TIMEOUT", "3"))


def _is_private_ipv4(ip: str) -> bool:
    """True only for RFC1918 private IPv4 (task ENIs live in the VPC CIDR). Guards the
    /status poll so we never urlopen a public/unexpected address."""
    import ipaddress

    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def _running_pipeline_task_ips() -> list:
    """Private IPs of RUNNING pipeline tasks, without the NAT-free groups (``nat_manager.
    nat_free_groups``: the OpenSERP browser service and the SQS workers, which run no
    entrypoint/status API: unreachable would read as busy and pin the NAT up). Returns
    [(task_id, ip)]."""
    import boto3

    from lambda_handlers.nat_manager import nat_free_groups

    ecs = boto3.client("ecs", region_name=REGION)
    cluster = f"{ENV_NAME}-wwii-pipeline"
    free = nat_free_groups()
    arns = ecs.list_tasks(cluster=cluster, desiredStatus="RUNNING").get("taskArns", [])
    if not arns:
        return []
    out = []
    for t in ecs.describe_tasks(cluster=cluster, tasks=arns).get("tasks", []):
        if (t.get("group", "") or "") in free:
            continue
        task_id = (t.get("taskArn", "") or "").split("/")[-1]
        ip = ""
        for att in t.get("attachments", []):
            for d in att.get("details", []):
                if d.get("name") == "privateIPv4Address":
                    ip = d.get("value", "")
        if ip:
            out.append((task_id, ip))
    return out


def _containers_busy() -> bool:
    """Poll each RUNNING pipeline container's /status HTTP API (option 3 — a REAL
    on-container 'ongoing task?' endpoint). Returns True (keep NAT) if ANY container
    reports busy OR is UNREACHABLE (fail-safe: an unreachable container might be mid-work
    with a wedged status thread — never tear down on uncertainty). False only when every
    running pipeline container answered and all reported idle. No running tasks -> False
    (the DynamoDB demand check still covers queue work with no container, e.g. a pending
    Grok batch)."""
    import json as _json
    import urllib.request

    try:
        tasks = _running_pipeline_task_ips()
    except Exception as e:  # noqa: BLE001 - fail safe
        logger.warning(
            "container status: task discovery failed (%s) — assuming busy", e
        )
        return True
    for task_id, ip in tasks:
        if not _is_private_ipv4(ip):
            logger.warning(
                "container status: %s has non-private IP %s — assuming busy",
                task_id,
                ip,
            )
            return True
        # URL is our own fixed http:// to a validated RFC1918 task IP — not
        # attacker-controlled and not a user-supplied scheme (bandit B310 N/A here).
        url = f"http://{ip}:{STATUS_PORT}/status"
        try:
            with urllib.request.urlopen(
                url, timeout=STATUS_HTTP_TIMEOUT
            ) as r:  # nosec B310
                data = _json.loads(r.read().decode("utf-8"))
            if data.get("busy"):
                logger.info(
                    "container status: %s busy (idle_seconds=%s) — keeping NAT",
                    task_id,
                    data.get("idle_seconds"),
                )
                return True
            logger.info("container status: %s idle", task_id)
        except Exception as e:  # noqa: BLE001 - unreachable == uncertain == keep NAT
            logger.warning(
                "container status: %s (%s) unreachable (%s) — assuming busy",
                task_id,
                ip,
                e,
            )
            return True
    return False


def _schedule_recheck(account_id: str) -> None:
    """Self-schedule a ONE-SHOT recheck in RECHECK_MINUTES via EventBridge Scheduler, so
    while a container is still processing we poll at 10-min cadence (not the 4h cron) and
    tear down promptly once idle. ActionAfterCompletion=DELETE cleans the one-shot up.
    ``account_id`` comes from the Lambda context ARN (no STS call -> no sts VPC endpoint).
    """
    import datetime

    import boto3

    account = account_id
    fn_arn = f"arn:aws:lambda:{REGION}:{account}:function:{ENV_NAME}-wwii-nat-teardown"
    role_arn = os.environ.get(
        "SCHEDULER_ROLE_ARN",
        f"arn:aws:iam::{account}:role/{ENV_NAME}-wwii-scheduler-role",
    )
    run_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        minutes=RECHECK_MINUTES
    )
    scheduler = boto3.client("scheduler", region_name=REGION)
    kwargs = dict(
        Name=_RECHECK_SCHEDULE,
        ScheduleExpression=f"at({run_at.strftime('%Y-%m-%dT%H:%M:%S')})",
        ScheduleExpressionTimezone="UTC",
        FlexibleTimeWindow={"Mode": "OFF"},
        Target={
            "Arn": fn_arn,
            "RoleArn": role_arn,
            "Input": '{"source": "recheck"}',
        },
        ActionAfterCompletion="DELETE",
    )
    try:
        scheduler.create_schedule(**kwargs)
        logger.info("Scheduled NAT-teardown recheck in %d min", RECHECK_MINUTES)
    except scheduler.exceptions.ConflictException:
        # A one-shot with this name already exists — most often the just-FIRED recheck
        # still mid-cleanup (ActionAfterCompletion=DELETE ordering vs this re-invocation
        # is not guaranteed). UPDATE it to the new run time so the 10-min chain re-arms
        # DETERMINISTICALLY (leaving it would break the chain → next eval only at the 4h
        # cron). If it vanished between create and update, create once more.
        try:
            scheduler.update_schedule(**kwargs)
            logger.info("Re-armed NAT-teardown recheck (+%d min)", RECHECK_MINUTES)
        except scheduler.exceptions.ResourceNotFoundException:
            try:
                scheduler.create_schedule(**kwargs)
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to re-create NAT-teardown recheck: %s", e)
    except (
        Exception
    ) as e:  # noqa: BLE001 - scheduling failure must not crash the decider
        logger.warning("Failed to schedule NAT-teardown recheck: %s", e)


def _record_failed_attempt(reason: str) -> None:
    """Leave the failed-attempt row (see ``FAILED_MARKER_KEY``). Never raises: the recheck below
    is the other half of the recovery."""
    import time as _t

    try:
        get_dynamo_table(region=REGION).put_item(
            Item={
                "cache_key": FAILED_MARKER_KEY,
                "reason": reason,
                "ttl": int(_t.time()) + FAILED_MARKER_TTL_S,
            }
        )
    except Exception as e:  # noqa: BLE001
        observe_warn(
            "nat_teardown",
            "failed_marker_not_written",
            reason=reason,
            error=type(e).__name__,
            note="could not record the failed teardown attempt, so the DynamoDB gate may read "
            "'nothing to do' next run; the 10-minute recheck still re-evaluates the NAT. If it "
            "repeats, check the nat-teardown role's dynamodb:PutItem on the cache table",
        )


def _clear_failed_marker() -> None:
    """Remove the failed-attempt row once the NAT is down or its delete was accepted."""
    try:
        get_dynamo_table(region=REGION).delete_item(
            Key={"cache_key": FAILED_MARKER_KEY}
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("could not clear the failed-teardown marker (it lapses): %s", e)


def _failed_attempt(reason: str, account_id: str) -> None:
    """A teardown attempt that did not finish: record it and re-arm the 10-minute recheck, so an
    idle NAT is retried in minutes, not at the next 4-hour cron."""
    _record_failed_attempt(reason)
    _schedule_recheck(account_id)


def _teardown(context=None, account_id: str = "") -> dict:
    """Invoke nat_manager action=delete (the only place delete is invoked), once: the client never
    retries (a retried delete re-ran a teardown that was still working). A FunctionError is an
    operator alert; a read timeout means the delete was started but its answer was not read (the
    delete removes the very endpoint this Lambda reaches the API through): the next cron run sees
    the state."""
    from src.utils.nat_lease import invoke_nat_manager, read_timeout_for

    remaining = getattr(context, "get_remaining_time_in_millis", None)
    read_timeout = read_timeout_for(
        remaining() / 1000 if remaining else None, TEARDOWN_MARGIN_S
    )
    if not read_timeout:
        observe_warn(
            "nat_teardown",
            "delete_no_time",
            note="too little of this run's time is left to invoke the nat-manager delete, so it "
            "was skipped (not_ready); the next teardown run re-checks the NAT",
        )
        _failed_attempt("delete_no_time", account_id)
        return {"action": "delete", "nat_manager_status": "not_ready"}
    try:
        answer = invoke_nat_manager(
            {"action": "delete"},
            env_name=ENV_NAME,
            read_timeout_s=read_timeout,
        )
    except Exception as e:  # noqa: BLE001 - reported below
        observe_warn(
            "nat_teardown",
            "delete_unconfirmed",
            error=type(e).__name__,
            note="the nat-manager delete was invoked but its answer was not read; the next "
            "teardown run re-checks the NAT. If the NAT is still up after the next run, "
            "read the nat-manager Lambda log",
        )
        _failed_attempt("delete_unconfirmed", account_id)
        return {"action": "delete", "nat_manager_status": None}
    if answer is None:
        observe_error(
            "nat_teardown",
            "delete_failed",
            note="nat-manager returned a FunctionError on delete: the NAT and endpoints are "
            "still billing; read the nat-manager Lambda log and re-invoke action=delete",
        )
        _failed_attempt("function_error", account_id)
        return {"action": "delete", "nat_manager_status": "function_error"}
    if answer.get("status") == "delete_failed":
        observe_error(
            "nat_teardown",
            "delete_incomplete",
            endpoints=",".join(answer.get("endpoints", [])),
            note="nat-manager could not delete every VPC endpoint (see its alert): "
            "delete them in the console",
        )
        _failed_attempt("delete_incomplete", account_id)
        return {"action": "delete", "nat_manager_status": answer.get("status")}
    _clear_failed_marker()
    logger.info("NAT-teardown: queue empty + no container — invoked nat_manager delete")
    return {"action": "delete", "nat_manager_status": answer.get("status")}


def _ddb_networking_signal() -> bool:
    """Cheap NAT-state probe over the FREE DynamoDB gateway endpoint (always reachable, no
    interface endpoint / NAT needed). Returns True if ANY of these suggest NAT is (or
    should be) UP: a live nat#lease#, a pending/ready batch_job#, a pipeline lock#, or a live
    failed-teardown marker (an earlier delete did not finish, so an idle NAT may still be up).

    This is the gate that lets the decider run endpoint-free when NAT is down: the control-
    plane interface endpoints (ec2/ecs/lambda/scheduler) are created WITH NAT and deleted
    WITH NAT (owner directive), so when NAT is down those calls would time out. If this DDB
    signal is False (nothing up), we exit 'nothing to do' WITHOUT any endpoint-dependent
    call. Fail-safe: on error return True (proceed to the authoritative EC2 check)."""
    import time as _t

    now = int(_t.time())
    try:
        from src.utils.ddb_scan import scan_prefix  # Lambda zip carries src/; fail safe

        tbl = get_dynamo_table(region=REGION)
        for (
            item
        ) in scan_prefix(  # all pages (task 1.2), ONE scan for the three prefixes
            tbl,
            ("nat#lease#", "batch_job#", "lock#", FAILED_MARKER_KEY),
            projection="cache_key, #t, #s",
            names={"#t": "ttl", "#s": "status"},
        ):
            key = str(item.get("cache_key", ""))
            if key.startswith("nat#lease#"):
                ttl = item.get("ttl")
                if ttl is None or int(ttl) > now:
                    return True
            elif key == FAILED_MARKER_KEY:
                if int(item.get("ttl", 0)) > now:
                    return True  # a teardown failed: check the NAT itself
            elif key.startswith("batch_job#"):
                if item.get("status") in ("pending", "ready"):
                    return True
            else:  # lock#
                return True
        return False
    except Exception as e:  # noqa: BLE001 - fail safe: proceed to the EC2 check
        logger.warning("DDB networking signal failed (%s) — proceeding to EC2 check", e)
        return True


def handler(event, _context=None):
    """4h cron (and 10-min self-recheck) teardown decider. Fail-safe: never tears down on
    uncertainty/error."""
    try:
        import boto3

        from lambda_handlers.nat_manager import _nat_demand_present

        # Account id from the Lambda context ARN (arn:aws:lambda:region:ACCOUNT:function:..)
        # — avoids an STS call (so no sts VPC endpoint needed); env fallback for local tests.
        account_id = ""
        try:
            account_id = (getattr(_context, "invoked_function_arn", "") or "").split(
                ":"
            )[4]
        except (IndexError, AttributeError):
            account_id = ""
        account_id = account_id or os.getenv("AWS_ACCOUNT_ID", "")

        # Cheap FREE-endpoint pre-gate: if DynamoDB shows no leases/batches/locks, NAT is
        # down/idle and its dynamic control-plane endpoints are gone — exit WITHOUT an EC2
        # call (which would otherwise time out ~90s with the endpoints torn down).
        if not _ddb_networking_signal():
            logger.info(
                "NAT-teardown: DDB shows no networking demand/lease — nothing to do"
            )
            return {"action": "none", "reason": "no networking signal (ddb)"}

        ec2 = boto3.client("ec2", region_name=REGION)
        if not _nat_present(ec2):
            logger.info("NAT-teardown: no NAT present — nothing to do")
            _clear_failed_marker()
            return {"action": "none", "reason": "nat already down"}

        if _nat_demand_present():
            # Queue has work (processing/waiting) OR a container is running an ongoing
            # process -> do NOT tear down; recheck in 10 min rather than wait 4h.
            logger.info(
                "NAT-teardown: demand present (queue work / running container) — "
                "rechecking in %d min",
                RECHECK_MINUTES,
            )
            _schedule_recheck(account_id)
            return {"action": "recheck", "reason": "nat demand present"}

        # Authoritative on-container check (option 3): poll each running pipeline
        # container's /status HTTP API. A busy/unreachable container keeps NAT up.
        if _containers_busy():
            logger.info(
                "NAT-teardown: a container reports an ongoing task — rechecking in %d min",
                RECHECK_MINUTES,
            )
            _schedule_recheck(account_id)
            return {"action": "recheck", "reason": "container busy (status API)"}

        # Queue empty AND no container processing -> tear down.
        return _teardown(_context, account_id)
    except (
        Exception
    ) as e:  # noqa: BLE001 - a decider bug must never crash or wrongly reap
        logger.error("NAT-teardown: skipped on error (no teardown): %s", e)
        return {"action": "none", "reason": f"error: {e}"}
