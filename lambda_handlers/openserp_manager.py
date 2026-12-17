"""Lambda handler for idle monitoring and cost-saving teardown.

Triggered by EventBridge rule every 10 minutes.
Checks for running ECS tasks - if none for 30 minutes, scales the OpenSERP service to 0. It does
NOT touch NAT or endpoints: the nat_teardown cron Lambda owns that.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from src.utils.aws_clients import get_aws_region, get_dynamo_table, scan_any
from src.utils.alert_window import observe_error_daily
from src.utils.observe import observe_warn_counted

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ENV_NAME = os.getenv("ENV_NAME", "dev")
IDLE_MINUTES = int(os.getenv("IDLE_MINUTES", "30"))


def _task_arns(ecs, cluster, **filters):
    """Every RUNNING task ARN in ``cluster`` matching ``filters`` (all pages: list_tasks returns
    at most 100 per call)."""
    arns = []
    for page in ecs.get_paginator("list_tasks").paginate(
        cluster=cluster, desiredStatus="RUNNING", **filters
    ):
        arns.extend(page.get("taskArns", []))
    return arns


def _running_tasks(ecs, cluster, service):
    """(pipeline task ARNs, every running task ARN). OpenSERP's own tasks are named by asking for
    the service's tasks: a task ARN never contains the service name, so matching "openserp" in
    the ARN (the old check) counted OpenSERP as pipeline work and it never tore itself down.
    """
    every = _task_arns(ecs, cluster)
    own = set(_task_arns(ecs, cluster, serviceName=service))
    return [t for t in every if t not in own], every


def _force_teardown_if_nat_too_old(ecs, cluster, service, region):
    """Guardrail: if NAT has been up >2h with NO pipeline tasks, force teardown (unless a lock is
    held, meaning a task is likely starting). Returns the action dict, or None to continue the
    normal idle-check path. Preserves every route + log line exactly."""
    if not _nat_too_old(max_hours=2):
        return None
    pipeline_tasks, _ = _running_tasks(ecs, cluster, service)
    # Only openserp or nothing — no pipeline work happening
    if not pipeline_tasks:
        # Double-check: is a lock held? (task may be starting or between PROVISIONING/RUNNING)
        if _any_lock_held():
            logger.info(
                "NAT >2h but lock held — task likely starting, skipping teardown"
            )
            return {"action": "none", "reason": "lock held"}
        logger.warning("NAT has been up >2h with no pipeline tasks — force teardown")
        scaled = _teardown(ecs, cluster, service, region)
        return {
            "action": "force_teardown" if scaled else "teardown_failed",
            "reason": "NAT age exceeded 2h",
        }
    return None


def _handle_service_at_zero(ecs, cluster, service, region):
    """Service already at desiredCount 0: skip if NAT just created (task may be starting) or if
    networking is already down, else teardown + cleanup. Returns the action dict. Preserves
    every route + log line exactly."""
    # Check if NAT was recently created (task may be starting)
    if _nat_recently_created():
        logger.info("NAT created recently — task may be starting, skipping teardown")
        return {"action": "none", "reason": "nat recently created"}
    if _networking_already_down():
        return {"action": "none", "reason": "already down"}
    if not _teardown(ecs, cluster, service, region):
        return {"action": "teardown_failed", "reason": "scale-down failed"}
    logger.info("Idle: no tasks, service at 0 — OpenSERP scaled to 0")
    return {"action": "cleanup", "reason": "already idle, cleaned resources"}


def handler(event, _context):
    """Check cluster activity and tear down if idle."""
    import boto3

    region = get_aws_region()
    cluster = f"{ENV_NAME}-wwii-pipeline"
    service = f"{ENV_NAME}-wwii-openserp"

    ecs = boto3.client("ecs", region_name=region)

    # Guardrail: force teardown if NAT has been up >2h with no pipeline tasks
    forced = _force_teardown_if_nat_too_old(ecs, cluster, service, region)
    if forced is not None:
        return forced

    # Check for running PIPELINE tasks in the cluster. CRITICAL: exclude OpenSERP's OWN service
    # tasks — otherwise an idle openserp task counts as "active work" and the service perpetually
    # blocks its own teardown (the 8-day NAT/Fargate cost leak found 2026-10-08). Only a real
    # pipeline/phase task should keep networking up.
    pipeline_arns, all_arns = _running_tasks(ecs, cluster, service)
    task_count = len(pipeline_arns)

    if task_count > 0:
        logger.info(
            "Active: %d pipeline task(s) (%d total incl. openserp) — skipping teardown",
            task_count,
            len(all_arns),
        )
        return {"action": "none", "tasks": task_count}

    # Check if OpenSERP service is already at 0
    resp = ecs.describe_services(cluster=cluster, services=[service])
    services = resp.get("services", [])
    if not services or services[0].get("desiredCount", 0) == 0:
        return _handle_service_at_zero(ecs, cluster, service, region)

    # Service is up but no tasks — check if it's been idle long enough
    # Use the last task stop time as the idle marker
    stopped = ecs.list_tasks(cluster=cluster, desiredStatus="STOPPED")
    last_active = _get_last_task_time(ecs, cluster, stopped.get("taskArns", []))

    now = datetime.now(timezone.utc)
    idle_since = now - timedelta(minutes=IDLE_MINUTES)

    if last_active and last_active > idle_since:
        minutes_ago = int((now - last_active).total_seconds() / 60)
        logger.info(
            "Last task stopped %d min ago — waiting for %d min threshold",
            minutes_ago,
            IDLE_MINUTES,
        )
        return {"action": "none", "last_active_min_ago": minutes_ago}

    # A held lock or NAT lease means a pipeline task is starting (it scales OpenSERP up before its
    # RunTask shows as running): same guard as the 2-hour path, so OpenSERP is not cut under it
    if _any_lock_held():
        logger.info(
            "Idle check: a lock or NAT lease is held - task likely starting, no teardown"
        )
        return {"action": "none", "reason": "lock held"}

    # Idle long enough — tear down
    logger.info("Idle for %d+ minutes — tearing down", IDLE_MINUTES)
    if not _teardown(ecs, cluster, service, region):
        return {"action": "teardown_failed", "reason": "scale-down failed"}
    return {"action": "teardown", "reason": f"idle {IDLE_MINUTES}+ min"}


def _get_last_task_time(ecs, cluster, task_arns):
    """Get the most recent task stop time."""
    if not task_arns:
        return None
    # Check last 5 stopped tasks
    resp = ecs.describe_tasks(cluster=cluster, tasks=task_arns[:5])
    latest = None
    for task in resp.get("tasks", []):
        stopped = task.get("stoppedAt")
        if stopped and (latest is None or stopped > latest):
            latest = stopped
    return latest


def _any_lock_held() -> bool:
    """Check if any pipeline lock OR live NAT lease exists in DynamoDB.

    Under concurrency (M3, §4), a running task's demand is represented by a
    per-task lease (`nat#lease#...`) as well as its phase lock; either means the
    network is still needed, so the idle monitor must not tear down.
    """

    try:
        table = get_dynamo_table()
        return any(
            scan_any(
                table,
                FilterExpression="begins_with(cache_key, :prefix)",
                ExpressionAttributeValues={":prefix": prefix},
                ProjectionExpression="cache_key",
            )
            for prefix in ("lock#", "nat#lease#")
        )
    except Exception as e:  # noqa: BLE001 - fail safe (no teardown), said
        _said(
            "lock_check_failed",
            e,
            "no OpenSERP scale-down while the lock/lease table is "
            "unreadable; check this Lambda's dynamodb:Scan on the cache table",
        )
        return True  # Assume locked on error — don't tear down


def _nat_recently_created(minutes=5):
    """Check if NAT was created within the last N minutes."""
    import boto3

    ec2 = boto3.client("ec2", region_name=get_aws_region())
    try:
        resp = ec2.describe_nat_gateways(
            Filters=[
                {"Name": "tag:Name", "Values": [f"{ENV_NAME}-nat"]},
                {"Name": "state", "Values": ["available", "pending"]},
            ]
        )
        for gw in resp.get("NatGateways", []):
            create_time = gw.get("CreateTime")
            if create_time:
                age = (datetime.now(timezone.utc) - create_time).total_seconds()
                if age < minutes * 60:
                    return True
    except Exception as e:  # noqa: BLE001 - said; treated as "not recent"
        _said(
            "nat_age_check_failed",
            e,
            "cannot read the NAT's age, so a NAT created moments "
            "ago may not be recognised: check this Lambda's ec2:DescribeNatGateways",
        )
    return False


def _nat_too_old(max_hours=2):
    """Return True if NAT has been available for longer than max_hours."""
    import boto3

    ec2 = boto3.client("ec2", region_name=get_aws_region())
    try:
        resp = ec2.describe_nat_gateways(
            Filters=[
                {"Name": "tag:Name", "Values": [f"{ENV_NAME}-nat"]},
                {"Name": "state", "Values": ["available"]},
            ]
        )
        for gw in resp.get("NatGateways", []):
            create_time = gw.get("CreateTime")
            if create_time:
                age = (datetime.now(timezone.utc) - create_time).total_seconds()
                if age > max_hours * 3600:
                    return True
    except Exception as e:  # noqa: BLE001 - said; the 2 h backstop is then off
        _said(
            "nat_too_old_check_failed",
            e,
            "the 2 h NAT-age guardrail cannot run: check this "
            "Lambda's ec2:DescribeNatGateways (a forgotten NAT keeps billing)",
        )
    return False


def _networking_already_down():
    """Return True if no NAT gateway exists."""
    import boto3

    ec2 = boto3.client("ec2", region_name=get_aws_region())
    try:
        resp = ec2.describe_nat_gateways(
            Filters=[
                {"Name": "tag:Name", "Values": [f"{ENV_NAME}-nat"]},
                {"Name": "state", "Values": ["available", "pending"]},
            ]
        )
        return len(resp.get("NatGateways", [])) == 0
    except (
        Exception
    ) as e:  # noqa: BLE001 - said; "cannot tell" is treated as down (no action)
        _said(
            "nat_state_unreadable",
            e,
            "cannot tell whether the NAT is up, so no cleanup "
            "was done: check this Lambda's ec2:DescribeNatGateways",
        )
        return True


def _said(event: str, e: Exception, note: str) -> None:
    """A swallowed error of this cron Lambda, counted (first, then every 6th = hourly)."""
    observe_warn_counted(
        "openserp_manager",
        event,
        key=(type(e).__name__,),
        every=6,
        error=type(e).__name__,
        note=note,
    )


def _teardown(ecs, cluster, service, region):
    """Scale the OpenSERP support service to 0; True when it was. Does NOT touch NAT/endpoints.

    NAT/endpoint teardown is owned EXCLUSIVELY by the nat_teardown cron Lambda (the sole
    decider, demand-gated via nat_manager._nat_demand_present). This manager used to also
    invoke nat_manager action=delete, which made it a SECOND, demand-UNAWARE decider that
    could tear NAT down under a running OCR/Grok batch — removed to honor the single-owner
    model."""
    try:
        ecs.update_service(cluster=cluster, service=service, desiredCount=0)
        logger.info(
            "Scaled OpenSERP service to 0 (NAT teardown owned by nat_teardown cron)"
        )
        return True
    except Exception as e:  # noqa: BLE001 - said: OpenSERP keeps billing
        observe_error_daily(
            get_dynamo_table(),
            "openserp_manager",
            "scale_down_failed",
            service=service,
            error=type(e).__name__,
            note="the idle OpenSERP service was NOT scaled to 0 and keeps billing (Fargate): "
            "check this Lambda's ecs:UpdateService on the service, or run "
            f"`aws ecs update-service --cluster {cluster} --service {service} --desired-count 0`",
        )
        return False
