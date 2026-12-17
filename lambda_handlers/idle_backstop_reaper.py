"""Idle-infra backstop reaper (data-quality/cost TODO #1).

Defense-in-depth against a future bug in `openserp_manager`/`nat_manager` silently burning NAT +
Fargate for days (the 8-day leak found 2026-10-08). This runs HOURLY and is INDEPENDENT of the
10-minute manager: even if the manager's teardown predicate regresses, this reaper force-tears-down
on a CONFIRMED stall.

Design (per the TODO spec):
- Progress is measured by PROGRESS, not "a task exists": the count of objects under ``output/`` in
  the data bucket (extraction/enrichment grows it). A legitimately long batch that keeps advancing
  moves this number and is NEVER killed.
- Two-strike debounce: a single no-progress hour does nothing. Only TWO CONSECUTIVE hourly
  observations with (a) NAT up, (b) no pipeline lock/lease held, and (c) no output growth trip the
  teardown. The strike counter + last count are stored in DynamoDB (``reaper#state``) across runs.
- On the second strike: force the OpenSERP service to 0 + ask nat-manager to delete, ALERT the
  operator (``observe.publish_alert``) with what was actually done, then reset the strike counter
  only if both calls went through (else the next hourly run tries again).
- Fail-safe: any error exits without tearing down (never destroy on uncertainty), and is alerted:
  a broken reaper must not be invisible.
"""

import logging
import os
from datetime import datetime, timezone
from src.utils.aws_clients import (
    cache_table_name,
    get_aws_region,
    get_dynamo_table,
    get_s3,
    scan_any,
)
from src.utils.alert_window import observe_error_daily
from src.utils.observe import observe_error, publish_alert

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ENV_NAME = os.getenv("ENV_NAME", "dev")
REGION = get_aws_region()
S3_BUCKET = os.environ.get("S3_BUCKET", f"{ENV_NAME}-wwii-data-pipeline")
CACHE_TABLE = cache_table_name()
TOPIC_ARN = os.environ.get(
    "NOTIFICATION_TOPIC_ARN",
    "",
)
_STATE_KEY = "reaper#state"
_STRIKES_TO_REAP = 2  # two consecutive no-progress hours = confirmed stall


def _output_object_count(s3) -> int:
    """Progress signal: number of objects under output/ (paginated count; cheap KeyCount sum)."""
    total = 0
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix="output/"):
        total += page.get("KeyCount", 0)
    return total


def _nat_up(ec2) -> bool:
    resp = ec2.describe_nat_gateways(
        Filters=[
            {"Name": "tag:Name", "Values": [f"{ENV_NAME}-nat"]},
            {"Name": "state", "Values": ["available", "pending"]},
        ]
    )
    return len(resp.get("NatGateways", [])) > 0


def _lock_or_lease_held(table) -> bool:
    """A held pipeline lock or LIVE NAT lease means real work — never reap.

    CRITICAL: do NOT use scan Limit — in DynamoDB, Limit caps items evaluated BEFORE the filter, and
    this shared cache table holds tens of thousands of non-lock rows, so a small Limit would almost
    never see a lock#/nat#lease# row (false 'no lock'). Paginate fully. Leases are TTL-filtered
    (DynamoDB TTL deletion lags by minutes–hours, so a crashed task's expired lease must NOT count
    as live — otherwise the backstop would never reap the exact crash-leak it exists for).
    """
    import time as _time

    now = int(_time.time())
    paginator_kwargs = {
        "ProjectionExpression": "cache_key, #ttl",
        "ExpressionAttributeNames": {"#ttl": "ttl"},
    }
    # Locks (short TTL, deleted on task exit) — any present means work in flight.
    if _any_lock_present(table, paginator_kwargs):
        return True
    # NAT leases — count only NON-expired (ttl missing or in the future).
    if _any_live_lease_present(table, paginator_kwargs, now):
        return True
    return False


def _any_lock_present(table, paginator_kwargs) -> bool:
    """Paginate the full lock# keyspace (NO scan Limit); any lock row means work in flight."""
    return scan_any(
        table,
        FilterExpression="begins_with(cache_key, :p)",
        ExpressionAttributeValues={":p": "lock#"},
        **paginator_kwargs,
    )


def _any_live_lease_present(table, paginator_kwargs, now: int) -> bool:
    """Paginate the full nat#lease# keyspace (NO scan Limit); any NON-expired lease (ttl missing
    or in the future) means work in flight."""
    start_key = None
    while True:
        kw = dict(
            FilterExpression="begins_with(cache_key, :p)",
            ExpressionAttributeValues={":p": "nat#lease#"},
            **paginator_kwargs,
        )
        if start_key:
            kw["ExclusiveStartKey"] = start_key
        resp = table.scan(**kw)
        for item in resp.get("Items", []):
            ttl = item.get("ttl")
            if ttl is None or int(ttl) > now:
                return True
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break
    return False


def _load_state(table):
    item = table.get_item(Key={"cache_key": _STATE_KEY}).get("Item", {})
    return (
        int(item.get("strikes", 0)),
        int(item.get("last_count", -1)),
        str(item.get("updated_at", "")),
    )


def _save_state(table, strikes: int, last_count: int) -> None:
    table.put_item(
        Item={
            "cache_key": _STATE_KEY,
            "strikes": strikes,
            "last_count": last_count,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )


def _alert(message: str) -> None:
    """The cost alert, through the one publisher (secrets masked, bounded timeouts)."""
    if not publish_alert(
        "WWII Pipeline: COST — idle-infra backstop reaper fired",
        message,
        topic_arn=TOPIC_ARN,
        region=REGION,
        attempts=3,
    ):
        logger.error("reaper: alert not sent (see alert.publish_failed): %s", message)


def _force_teardown(ecs, cluster, service) -> dict:
    """Scale OpenSERP to 0 and ask nat-manager to delete (demand-gated: it refuses while work is
    in flight). Returns what actually went through, so the alert never claims more:
    {"openserp_scaled": bool, "nat_delete_requested": bool}."""
    import boto3

    done = {"openserp_scaled": False, "nat_delete_requested": False}
    try:
        ecs.update_service(cluster=cluster, service=service, desiredCount=0)
        logger.warning("reaper: forced OpenSERP service to 0")
        done["openserp_scaled"] = True
    except Exception as e:  # noqa: BLE001 - said in the handler's alert
        logger.error("reaper: scale-to-zero failed: %s", e)
    try:
        resp = boto3.client("lambda", region_name=REGION).invoke(
            FunctionName=f"{ENV_NAME}-wwii-nat-manager",
            InvocationType="Event",
            Payload=b'{"action": "delete"}',
        )
        done["nat_delete_requested"] = resp.get("StatusCode", 202) == 202
        logger.warning("reaper: nat-manager delete invoked")
    except Exception as e:  # noqa: BLE001 - said in the handler's alert
        logger.error("reaper: nat delete invoke failed: %s", e)
    return done


def _reap(table, ecs, strikes: int, count: int) -> dict:
    """The confirmed stall: tear down what can be, say what was done, and reset the strike counter
    only when everything went through (else the next hourly run tries again)."""
    done = _force_teardown(
        ecs, f"{ENV_NAME}-wwii-pipeline", f"{ENV_NAME}-wwii-openserp"
    )
    stall = (
        f"NAT was up with NO pipeline lock/lease and NO output growth across "
        f"{_STRIKES_TO_REAP} consecutive hourly checks (output object count stuck at {count}). "
        "The 10-minute manager should have caught this - investigate why it did not (possible "
        "teardown-predicate regression)."
    )
    if all(done.values()):
        _alert(
            "The idle-infra backstop reaper acted: OpenSERP scaled to 0 and a NAT delete was "
            "requested (nat-manager refuses it while demand is present, so confirm the NAT "
            "is gone within ~5 min). " + stall
        )
        _save_state(table, 0, count)
        logger.warning("reaper: FORCE TEARDOWN fired (confirmed 2h stall)")
        return {"action": "force_teardown", "strikes": strikes, "count": count}
    failed = ", ".join(k for k, ok in done.items() if not ok)
    observe_error_daily(
        table,
        "reaper",
        "teardown_incomplete",
        failed=failed.replace(" ", ""),
        count=count,
        note=f"the reaper could NOT do: {failed}. {stall} Check this Lambda's "
        "ecs:UpdateService and lambda:InvokeFunction (nat-manager); the next hourly run "
        "tries again (strikes kept)",
    )
    _save_state(table, _STRIKES_TO_REAP - 1, count)  # still a stall: retry next hour
    return {"action": "teardown_failed", "failed": failed, "count": count}


def _too_soon_response(table, strikes, last_updated, count):
    """Anti-double-count gate: if a strike is active and < ~50 min elapsed since the last
    observation, record the count (refresh updated_at) WITHOUT advancing the strike and return the
    early 'too soon' response; otherwise return None to let the caller advance the strike.
    Fail-safe: a malformed timestamp is treated as 'too soon' (do NOT advance)."""
    if strikes > 0 and last_updated:
        try:
            age_s = (
                datetime.now(timezone.utc) - datetime.fromisoformat(last_updated)
            ).total_seconds()
        except ValueError:
            age_s = 0  # malformed timestamp -> treat as "too soon", do NOT advance (fail-safe)
        if age_s < 50 * 60:
            _save_state(
                table, strikes, count
            )  # keeps updated_at fresh, strike unchanged
            return {
                "action": "none",
                "reason": "too soon since last strike (anti-double-count)",
                "strikes": strikes,
            }
    return None


def handler(event, _context=None):
    """Hourly backstop. Fail-safe: never tears down on uncertainty/error."""
    try:
        import boto3

        ec2 = boto3.client("ec2", region_name=REGION)
        s3 = get_s3(region=REGION)
        ecs = boto3.client("ecs", region_name=REGION)
        table = get_dynamo_table(CACHE_TABLE, region=REGION)

        # If NAT is already down there is no cost leak to reap — reset + exit.
        if not _nat_up(ec2):
            _save_state(table, 0, -1)
            return {"action": "none", "reason": "nat already down"}

        # Real work in flight (lock/lease) -> reset strikes, never reap. Reset baseline to -1
        # (first post-lock hour is only strike 1) rather than paying for a full S3 count here.
        if _lock_or_lease_held(table):
            _save_state(table, 0, -1)
            return {"action": "none", "reason": "lock/lease held — work in flight"}

        count = _output_object_count(s3)
        strikes, last_count, last_updated = _load_state(table)

        progressed = last_count >= 0 and count != last_count
        if progressed:
            _save_state(table, 0, count)
            return {"action": "none", "reason": "progress observed", "count": count}

        # Time-bound the strike: EventBridge is at-least-once and manual invokes happen, so only let
        # a strike count toward the "2 consecutive HOURS" rule if >= ~50 min elapsed since the last
        # observation. Otherwise record the count but do NOT advance the strike (anti-double-count).
        too_soon = _too_soon_response(table, strikes, last_updated, count)
        if too_soon is not None:
            return too_soon

        strikes += 1
        if strikes < _STRIKES_TO_REAP:
            _save_state(table, strikes, count)
            logger.info(
                "reaper: no-progress strike %d/%d (count=%d, NAT up, no lock)",
                strikes,
                _STRIKES_TO_REAP,
                count,
            )
            return {"action": "none", "reason": "first strike", "strikes": strikes}

        # Second consecutive no-progress hour with NAT up + no lock = confirmed stall.
        return _reap(table, ecs, strikes, count)
    except (
        Exception
    ) as e:  # noqa: BLE001 - a reaper bug must never crash loudly or reap wrongly
        observe_error(
            "reaper",
            "skipped_on_error",
            error=type(e).__name__,
            note="the idle-infra backstop reaper failed and did nothing, so it is NOT guarding "
            "against a forgotten NAT/OpenSERP (Fargate + NAT bill by the hour): read this "
            "Lambda's log for the error and fix it; check the NAT by hand meanwhile",
        )
        return {"action": "none", "reason": f"error: {e}"}
