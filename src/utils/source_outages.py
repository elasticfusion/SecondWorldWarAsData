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

Per-source limit (owner 2026-12-04): a source down continuously for its ``STOP_AFTER_DAYS`` (OpenSERP:
30; config ``queue.source_outage_stop_days: {<service>: <days>}``, 0 = never stop) no longer holds
books: they finish without it, and ONE alert says so (``stopped_sources``). The row keeps being
noted; the first run that sees the source answering clears it (and so the limit starts afresh).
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
# days down after which a source stops holding books (absent: never); config overrides
STOP_AFTER_DAYS: Dict[str, float] = {"openserp": 30}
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
    values = {":l": int(now), ":ttl": int(now + _ROW_TTL_S), ":s": int(now)}
    if float(row.get("last_seen") or 0) < old:
        # a new outage: since starts again and the old outage's one alert is forgotten
        expression = "SET since = :s, last_seen = :l, #ttl = :ttl REMOVE stop_alerted"
        start = now
    else:
        # the same outage: touch only the fields this run owns. stop_alerted is never written
        # here (a put would overwrite one a concurrent run just set: a second or lost alert)
        expression = "SET since = if_not_exists(since, :s), last_seen = :l, #ttl = :ttl"
        start = float(row.get("since") or now)
    table.update_item(
        Key=key,
        UpdateExpression=expression,
        ExpressionAttributeNames={"#ttl": "ttl"},
        ExpressionAttributeValues=values,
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
    stopped = stopped_sources(since, now)
    for service, start in sorted(since.items()):
        days = (now - start) / 86400
        if now - start < ALERT_AFTER_S or service in stopped:
            continue  # a stopped source has its own one alert (hold_sources)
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


def stop_after_days(service: str, config: Optional[dict] = None) -> float:
    """Days a source may stay down before it stops holding books (0: never). Config
    ``queue.source_outage_stop_days.<service>`` overrides ``STOP_AFTER_DAYS``."""
    if config is None:
        try:
            from src.utils.config import load_config

            config = load_config()
        except Exception:  # noqa: BLE001 - the defaults
            config = {}
    setting = ((config or {}).get("queue") or {}).get("source_outage_stop_days")
    setting = setting if isinstance(setting, dict) else {}
    try:
        days = float(setting.get(service, STOP_AFTER_DAYS.get(service, 0)))
    except (TypeError, ValueError):
        days = float(STOP_AFTER_DAYS.get(service, 0))
    return max(days, 0.0)


def stopped_sources(
    since: Dict[str, float], now: float, config: Optional[dict] = None
) -> List[str]:
    """The sources down (``since``) for at least their stop limit: they no longer hold books."""
    out = []
    for service, start in since.items():
        limit = stop_after_days(service, config)
        if limit and now - start >= limit * 86400:
            out.append(service)
    return sorted(out)


def hold_sources(
    table: Any,
    since: Dict[str, float],
    book: str,
    now: float,
    config: Optional[dict] = None,
) -> List[str]:
    """The down sources that still hold ``book`` (all but the stopped ones). Each source's stop
    sends ONE alert per outage (``stop_alerted`` on its row, cleared with the row)."""
    stopped = stopped_sources(since, now, config)
    for service in stopped:
        _alert_stopped(table, service, since[service], book, now, config)
    return sorted(s for s in since if s not in stopped)


def _alert_stopped(
    table: Any,
    service: str,
    start: float,
    book: str,
    now: float,
    config: Optional[dict],
) -> bool:
    from src.utils.observe import publish_alert
    from src.utils.record_lock import condition_failed

    key = {"cache_key": PREFIX + service}
    try:
        table.update_item(
            Key=key,
            UpdateExpression="SET stop_alerted = :t",
            ConditionExpression="attribute_exists(cache_key) AND attribute_not_exists(stop_alerted)",
            ExpressionAttributeValues={":t": int(now)},
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - only "already alerted / row gone" is expected
        if condition_failed(e):
            return False
        raise
    name, days = SOURCES[service], stop_after_days(service, config)
    sent = publish_alert(
        f"WWII Pipeline: {name} down {days:g} days, books no longer held for it",
        f"{name} has not answered since "
        f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(start))} ({days:g} days). Books are "
        f"no longer deferred for it: they finish without {name} (last: {book}), and the "
        f"citations it was for stay unresolved. To resume: fix {name} (check "
        f"{_check(service)}); the next run that sees it answering clears the outage and books "
        "are held for it again. This alert is sent once per outage.",
        attempts=3,
    )
    if not sent:  # not delivered: the next run alerts again
        table.update_item(Key=key, UpdateExpression="REMOVE stop_alerted")
    return bool(sent)


def _check(service: str) -> str:
    from src.utils.service_outage import what_to_check  # one wording for what to check

    return what_to_check(service)


def _retry_hours() -> str:
    from src.utils.pending_queue import source_outage_retry_hours

    return f"{source_outage_retry_hours():g}"
