"""At most one alert per time window across processes (Lambda invocations, tasks), through one
DynamoDB item per alert kind - the shared rule for repeating reminders (DRY: the credit-hold alert,
the held-book reminder).

``claim(table, key, seconds)`` is a conditional put on ``key`` keyed on when the alert was last
sent: it succeeds (True: send now) when there is no marker, the marker is older than the window,
the marker is in the FUTURE, or its time is missing or not a number (a tampered or clock-skewed
marker must not silence the alert). ``release`` gives a claim back when the alert was not sent.
A DynamoDB error other than the condition also returns True: a reminder is better twice than never.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from src.utils.record_lock import condition_failed
from src.utils.observe import observe

logger = logging.getLogger(__name__)


def claim(table: Any, key: str, seconds: int, now: Optional[float] = None) -> bool:
    """True when this caller should send the alert for ``key`` now (see the module docstring)."""
    now = time.time() if now is None else now
    try:
        table.put_item(
            Item={"cache_key": key, "at": int(now), "ttl": int(now + seconds)},
            ConditionExpression=(
                "attribute_not_exists(cache_key) OR attribute_not_exists(#at) OR "
                "NOT attribute_type(#at, :num) OR #at < :cutoff OR #at > :now"
            ),
            ExpressionAttributeNames={"#at": "at"},
            ExpressionAttributeValues={
                ":cutoff": int(now - seconds),
                ":now": int(now),
                ":num": "N",
            },
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - sent in this window already (or DynamoDB down)
        if condition_failed(e):
            return False
        observe(
            "alert_window",
            "marker_failed",
            status="warn",
            key=key,
            err=type(e).__name__,
            note="alerting anyway",
        )
    return True


def release(table: Any, key: str) -> None:
    """The alert claimed for ``key`` was not delivered: drop the marker so the next caller sends
    it. Never raises (a marker left behind only delays the alert by one window)."""
    try:
        table.delete_item(Key={"cache_key": key})
    except Exception as e:  # noqa: BLE001
        observe(
            "alert_window",
            "release_failed",
            status="warn",
            key=key,
            err=type(e).__name__,
            note="the alert waits one window",
        )


DAILY_SECONDS = 24 * 3600
DAILY_PREFIX = "alert#daily#"


def daily_key(scope: str, event: str) -> str:
    """The marker row of a once-a-day alert: ``alert#daily#<scope>.<event>``. A role that sends
    the alert may write ``alert#daily#<scope>.*`` (cloudformation/compute.yaml)."""
    return f"{DAILY_PREFIX}{scope}.{event}"


def observe_error_daily(
    table: Any, scope: str, event: str, *, note: str, **fields: Any
) -> bool:
    """``observe_error`` that reaches the operator at most once a day (across invocations) while
    the fault lasts: a fault that outlives a day is alerted again (the date is in the dedup key).
    The repeats in between are one INFO line each (the alert already says what to do). A claimed
    day whose alert was not delivered (no topic, SNS down) is given back, so the next run tries
    again. True when the alert was delivered now. Never raises."""
    from src.utils.observe import observe_alert

    now = time.time()
    key = daily_key(scope, event)
    try:
        if not claim(table, key, DAILY_SECONDS, now):
            logger.info(
                "%s.%s: fault continues, alerted within the last 24 h (not repeated)",
                scope,
                event,
            )
            return False
        sent = observe_alert(
            scope,
            event,
            note=note,
            dedup_key=f"{scope}.{event}.{int(now // DAILY_SECONDS)}",
            **fields,
        )
        if not sent:
            release(table, key)
        return bool(sent)
    except Exception:  # noqa: BLE001 - an alert must never break the caller
        logger.warning("daily alert %s.%s failed", scope, event, exc_info=True)
        return False
