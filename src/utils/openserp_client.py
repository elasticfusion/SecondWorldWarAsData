"""OpenSERP ECS task management — start, stop, health check, and the live address.

The ECS service replaces its task when the task fails its health checks; the new task has a new
private IP. A phase that keeps the address it was given at the start then sees every search fail
(2026-12-11: the task was replaced at 05:27 mid-run; 567 citations counted "backend down" and the
phase stopped at 12:05 on the old address). ``rediscover`` finds the new address and
``current_url`` hands it to every later request.
"""

import logging
import os
import threading
import time
from typing import Dict

import requests

from src.utils.config import get_aws_region
from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

# given address -> the address this process found after that task was replaced. Keyed on the
# address it replaces, so another address (a later start, the local sidecar) is never redirected;
# cleared whenever OpenSERP is started or stopped (get_openserp_url / stop_openserp).
_live: Dict[str, str] = {}
_live_lock = threading.Lock()


def current_url(url: str) -> str:
    """The OpenSERP address to send a request to: ``url``, or the one ``rediscover`` found when
    the task at ``url`` was replaced."""
    return _live.get(url, url)


def forget_rediscovered() -> None:
    """OpenSERP was started or stopped: an address found earlier no longer applies."""
    with _live_lock:
        _live.clear()


def rediscover(url: str) -> str:
    """After OpenSERP failed at ``url``: the address of the service's RUNNING task when it is a
    different one and answers ``/health`` - remembered for this process, so every later
    ``current_url`` returns it - else "". Only on ECS (``ECS_CONTAINER_METADATA_URI_V4``); the
    cluster and service are ``<ENV_NAME>-wwii-pipeline`` / ``<ENV_NAME>-wwii-openserp``, as the
    ECS wrapper starts them. Never raises."""
    if not os.environ.get("ECS_CONTAINER_METADATA_URI_V4"):
        return ""
    env = os.environ.get("ENV_NAME", "dev")
    try:
        ecs = _get_ecs_client(os.environ.get("AWS_REGION") or "us-east-1")
        new = _get_task_url(f"{env}-wwii-pipeline", f"{env}-wwii-openserp", ecs)
    except Exception as e:  # noqa: BLE001 - said; the caller then stops as before
        observe_warn_counted(
            "openserp",
            "rediscover_failed",
            key=(type(e).__name__,),
            note="looking up OpenSERP's current task failed, so the run cannot follow a "
            "replaced task; check the task role's ecs:ListTasks/ecs:DescribeTasks",
            error=type(e).__name__,
        )
        return ""
    if not new:
        return ""
    from src.utils.fetch_provenance import internal_endpoint_ok

    if not internal_endpoint_ok(new):
        observe_warn_counted(
            "openserp",
            "rediscover_refused",
            key=(new,),  # each address said once (a different one is new)
            note="ECS gave OpenSERP's task an address that is not a private VPC address, so it "
            "was not used; check the OpenSERP service's network configuration",
            address=new,
        )
        return ""
    with (
        _live_lock
    ):  # one thread switches; another that lost the race sees the same address
        old = _live.get(url, url)
        if new == old:
            return ""
    if not _health_check(new):
        return ""
    with _live_lock:
        if _live.get(url, url) == new:
            return ""
        _live[url] = new
    observe(
        "openserp",
        "address_changed",
        status="ok",
        old=old,
        new=new,
        note="the OpenSERP task was replaced during the run; later searches use its new address",
    )
    return new


def _get_ecs_client(region: str):
    """Get boto3 ECS client."""
    import boto3

    return boto3.client("ecs", region_name=region)


def get_openserp_url(config: dict) -> str:
    """Get the OpenSERP URL — local or ECS-based.

    If aws.enabled is false, returns localhost URL.
    If aws.enabled is true, ensures ECS task is running and returns ALB URL.
    """
    forget_rediscovered()
    aws = config.get("aws", {})
    if not aws.get("enabled"):
        return config.get("external_maps", {}).get(
            "openserp_url", "http://localhost:7001"
        )

    openserp_cfg = aws.get("openserp", {})
    cluster = openserp_cfg["cluster"]
    service = openserp_cfg["service"]
    region = get_aws_region(config)
    timeout = openserp_cfg.get("startup_timeout", 120)

    ecs = _get_ecs_client(region)

    # Check if service has running tasks
    resp = ecs.describe_services(cluster=cluster, services=[service])
    svc = resp["services"][0]
    running = svc.get("runningCount", 0)

    if running == 0:
        logger.info("OpenSERP not running — starting ECS task")
        ecs.update_service(cluster=cluster, service=service, desiredCount=1)
        _wait_for_healthy(cluster, service, ecs, timeout)

    # Return the ALB URL from service's load balancer config
    lbs = svc.get("loadBalancers", [])
    if lbs:
        # ALB DNS is not in ECS response — read from SSM or config
        alb_dns = openserp_cfg.get("alb_dns", "")
        if alb_dns:
            return f"http://{alb_dns}:7001"

    # Fallback: get task IP directly
    return _get_task_url(cluster, service, ecs)


def _wait_for_healthy(cluster: str, service: str, ecs, timeout: int) -> None:
    """Wait for ECS service to have a running, healthy task."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = ecs.describe_services(cluster=cluster, services=[service])
        svc = resp["services"][0]
        if svc.get("runningCount", 0) > 0:
            # Check health
            url = _get_task_url(cluster, service, ecs)
            if url and _health_check(url):
                logger.info("OpenSERP healthy at %s", url)
                return
        time.sleep(10)
    raise TimeoutError(f"OpenSERP did not become healthy within {timeout}s")


def _get_task_url(cluster: str, service: str, ecs) -> str:
    """Get the private IP of the running ECS task."""
    tasks = ecs.list_tasks(
        cluster=cluster, serviceName=service, desiredStatus="RUNNING"
    )
    task_arns = tasks.get("taskArns", [])
    if not task_arns:
        return ""
    details = ecs.describe_tasks(cluster=cluster, tasks=[task_arns[0]])
    for attachment in details["tasks"][0].get("attachments", []):
        for kv in attachment.get("details", []):
            if kv.get("name") == "privateIPv4Address":
                return f"http://{kv['value']}:7001"
    return ""


def _health_check(url: str) -> bool:
    """Check if OpenSERP is responding."""
    try:
        resp = requests.get(f"{url}/health", timeout=5)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def stop_openserp(config: dict) -> None:
    """Scale OpenSERP ECS service to 0 (and forget any address found earlier, after the scale)."""
    try:
        _scale_to_zero(config)
    finally:
        forget_rediscovered()


def _scale_to_zero(config: dict) -> None:
    aws = config.get("aws", {})
    if not aws.get("enabled"):
        return
    openserp_cfg = aws.get("openserp", {})
    ecs = _get_ecs_client(get_aws_region(config))
    ecs.update_service(
        cluster=openserp_cfg["cluster"],
        service=openserp_cfg["service"],
        desiredCount=0,
    )
    logger.info("OpenSERP scaled to 0")
