"""D37-5 (owner 2026-11-29): a book whose sources were down is run again later, with no limit.

When NARA, archive.org, Gutenberg (Gutendex) or OpenSERP does not answer, the citations it was for are not
recorded as "not found" (``service_outage``): they are searched again on the book's next run. That
next run is now scheduled: the finished Phase 3 run's book is deferred ``source_outage``
(``pending_queue``) instead of leaving the queue, and the reconcile runs it again after
``queue.source_outage_retry_hours`` (24 h). A run costs little: cached answers are free and only
the citations still not found are searched. There is no retry limit (Gutenberg was down for a
week in November 2026 and expected back).

A source is DOWN for a run when it was still failing when the run ended (``DOWN_STREAK`` failures
in a row, or it never answered; ``service_outage.this_run``); a query that failed once among
answers is not an outage, and NARA without its API key is configuration, not an outage (the
wrapper alerts that the key did not load). Each source's outage is one row,
``source_outage#<service>`` (``since``: the first run that saw it down, ``last_seen``). A run that
ended with the source answering removes it. A source down
for ``ALERT_AFTER_S`` (3 days) alerts once a day (phase2-complete topic: email + Slack).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# service_outage names of the sources a citation is searched in
SOURCES = {
    "nara": "NARA",
    "archive_org": "archive.org",
    "gutendex": "Gutenberg",
    "openserp": "OpenSERP",
}
# how to stop searching a source that is gone for good (the alert says it); NARA has none
_SWITCH = {
    "archive_org": "set supplemental_material.search_archive_org: false in config",
    "gutendex": "set supplemental_material.search_gutenberg: false in config",
    "openserp": "set supplemental_material.use_openserp: false in config",
}
PREFIX = "source_outage#"
ALERT_AFTER_S = 3 * 86400
_ROW_TTL_S = 60 * 86400


def down_sources(run: Dict[str, List[str]]) -> List[str]:
    """The sources still failing when the run ended (``service_outage.this_run()``): a query
    that failed once among answers is not an outage (its citation is searched on a later run).
    """
    return [s for s in run.get("down") or [] if s in SOURCES]


def record(
    table: Any, run: Dict[str, List[str]], now: Optional[float] = None
) -> Dict[str, float]:
    """Note this run's view of each source; returns ``{service: down since}`` for those down."""
    now = time.time() if now is None else now
    down = set(down_sources(run))
    since: Dict[str, float] = {}
    for service in SOURCES:
        key = {"cache_key": PREFIX + service}
        if service in down:
            since[service] = _note_down(table, key, now)
        elif service in (run.get("answered") or []):
            _clear(table, key)  # the run ended with it answering: back
    return since


def _note_down(table: Any, key: Dict[str, str], now: float) -> float:
    """Record the source down now; returns since when. An outage last seen more than two retry
    intervals ago is an old one (the source came back while no run asked it): it starts again.
    """
    from src.utils.pending_queue import source_outage_retry_hours

    old = now - 2 * source_outage_retry_hours() * 3600
    row = table.get_item(Key=key).get("Item") or {}
    start = float(row.get("since") or now)
    if float(row.get("last_seen") or 0) < old:
        start = now
    table.put_item(
        Item={
            **key,
            "since": int(start),
            "last_seen": int(now),
            "ttl": int(now + _ROW_TTL_S),
        }
    )
    return start


def _clear(table: Any, key: Dict[str, str]) -> None:
    from src.utils.record_lock import condition_failed

    try:
        table.delete_item(Key=key, ConditionExpression="attribute_exists(cache_key)")
    except Exception as e:  # noqa: BLE001 - only "already gone" is expected
        if not condition_failed(e):
            raise


def alert_long_outages(
    table: Any, since: Dict[str, float], book: str, now: float
) -> int:
    """Once a day per source down for ``ALERT_AFTER_S``: alert. Returns the alerts sent."""
    from src.utils import alert_window
    from src.utils.observe import publish_alert

    sent = 0
    for service, start in sorted(since.items()):
        days = (now - start) / 86400
        if now - start < ALERT_AFTER_S:
            continue
        if not alert_window.claim(
            table, f"source_outage_alerted#{service}", 86400, now
        ):
            continue
        name = SOURCES[service]
        sent += publish_alert(
            f"WWII Pipeline: {name} down for {int(days)} days",
            f"{name} has not answered the pipeline's searches for {days:.1f} days (since "
            f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(start))}). Books whose citations "
            f"it was searched for are run again every {_retry_hours()} h until it answers (last: "
            f"{book}); nothing is recorded as not found meanwhile. Check {_check(service)}"
            + (
                f"; if it is gone for good, {_SWITCH[service]}"
                if service in _SWITCH
                else ""
            )
            + ".",
        )
    return sent


def _check(service: str) -> str:
    from src.utils.service_outage import what_to_check  # one wording for what to check

    return what_to_check(service)


def _retry_hours() -> str:
    from src.utils.pending_queue import source_outage_retry_hours

    return f"{source_outage_retry_hours():g}"
