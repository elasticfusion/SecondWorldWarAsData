"""Start the daily OpenSERP updater build with egress up (owner 2026-12-13, option A).

The updater (CodeBuild, cloudformation/openserp_updater.yaml) runs in the pipeline VPC so its probe
leaves through the pipeline's NAT, but the NAT and its interface endpoints exist only while there
is demand (nat_teardown, every 4 h). The schedule therefore runs THIS function (outside the VPC,
so it reaches Lambda / CodeBuild / DynamoDB without the NAT), which:

1. writes the updater's NAT lease (``nat#lease#openserp-updater``, TTL ``LEASE_TTL_S``: longer
   than the build's timeout, so a crashed build cannot hold the NAT up for long);
2. brings the NAT up and waits until it is ready (``nat_lease.ensure_nat_ready``);
3. starts the build. The build releases the lease when it ends (update.py).

A NAT that does not come up, or a build that does not start, releases the lease and alerts
(Slack + email). Never raises.
"""

import logging
import os

from src.utils import nat_lease
from src.utils.observe import observe, publish_alert

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

LEASE_ID = (
    "openserp-updater"  # nat#lease#openserp-updater (update.py deletes the same key)
)
LEASE_TTL_S = int(
    os.getenv("UPDATER_LEASE_TTL_SECONDS", "7200")
)  # 120 min > the build's queue (15) + run (90) timeouts
NAT_READY_TIMEOUT_S = int(os.getenv("NAT_READY_TIMEOUT_SECONDS", "240"))
RESERVE_S = 30  # kept back for the alert / build start after the NAT wait


def handler(event, context):
    project = os.environ["UPDATER_PROJECT"]
    env = os.getenv("ENV_NAME", "dev")
    if not nat_lease.acquire_lease(ttl_seconds=LEASE_TTL_S, task_id=LEASE_ID):
        return _fail(
            "could not write the updater's NAT lease",
            "check the launcher role's dynamodb:PutItem on the cache table (CloudFormation); "
            "without the lease the NAT may be torn down under the build",
        )
    read_s = _create_read_s(context)
    if not read_s or not nat_lease.ensure_nat_ready(
        _ready_budget_s(context, read_s), env_name=env, read_timeout_s=read_s
    ):
        nat_lease.release_lease(task_id=LEASE_ID)
        return _fail(
            (
                f"the NAT was not ready within {NAT_READY_TIMEOUT_S} s"
                if read_s
                else "too little Lambda time was left to ask for the NAT"
            ),
            f"check the {env}-wwii-nat-manager Lambda's log; today's OpenSERP update is skipped "
            "(dev keeps its current image) and tomorrow's run tries again",
        )
    try:
        import boto3

        kwargs = {"projectName": project}
        if isinstance(event, dict) and event.get("id"):
            # EventBridge delivers at least once: a duplicate must not start a second build
            kwargs["idempotencyToken"] = str(event["id"])[:64]
        build = boto3.client("codebuild").start_build(**kwargs)["build"]
    except Exception as e:  # noqa: BLE001 - said, lease released
        nat_lease.release_lease(task_id=LEASE_ID)
        return _fail(
            f"the build did not start ({type(e).__name__}: {str(e)[:160]})",
            "check the launcher role's codebuild:StartBuild on the updater project",
        )
    observe("openserp_updater", "launched", build=build["id"], lease_ttl_s=LEASE_TTL_S)
    return {"status": "started", "build": build["id"]}


def _remaining_s(context):
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    return remaining() / 1000.0 if remaining else None


def _create_read_s(context) -> int:
    """How long the synchronous NAT create may block: nat-manager's own timeout, cut (by
    ``nat_lease.read_timeout_for``) so the create, the full readiness wait and ``RESERVE_S`` fit
    this Lambda's remaining time (the function's Timeout is 900 s, so a scheduled run gets the
    full ``NAT_MANAGER_READ_TIMEOUT_S``). 0 when too little time is left to invoke at all.
    """
    return nat_lease.read_timeout_for(
        _remaining_s(context), RESERVE_S + NAT_READY_TIMEOUT_S
    )


def _ready_budget_s(context, read_s: int) -> int:
    """How long the NAT may take after its create (which may use ``read_s``):
    ``NAT_READY_TIMEOUT_S``, cut so the create, the wait and ``RESERVE_S`` for the alert or the
    build start fit the Lambda's remaining time (a timeout there would end the run silently).
    """
    remaining = _remaining_s(context)
    if remaining is None:
        return NAT_READY_TIMEOUT_S
    return max(0, min(NAT_READY_TIMEOUT_S, int(remaining - read_s - RESERVE_S)))


def _fail(what: str, action: str) -> dict:
    observe("openserp_updater", "launch_failed", status="warn", what=what[:160])
    publish_alert(
        "WWII Pipeline: OpenSERP updater did not start",
        f"{what}.\nAction: {action}.",
        attempts=3,
    )
    return {"status": "failed", "reason": what}
