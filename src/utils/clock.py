"""UTC clock: the one place that formats "now" for stored timestamps.

Every stored timestamp is timezone-aware UTC. ``datetime.utcnow()`` (deprecated, naive) and
``date.today()`` (host-local date) must not be used for stored values: local runs and ECS runs
would stamp different days.

Wire formats (existing fields keep their suffix; stored values are never rewritten):
  - ``utc_now_iso()``   -> ``2026-01-02T03:04:05.678901+00:00``
  - ``utc_now_iso_z()`` -> ``2026-01-02T03:04:05.678901Z`` (fields that always carried ``Z``)
  - ``utc_today_iso()`` -> ``2026-01-02`` (date-only fields, e.g. ``wikipedia_checked_at``)
"""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    """The current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """The current UTC time, ISO-8601 with a ``+00:00`` offset."""
    return utc_now().isoformat()


def utc_iso_from_epoch(seconds: float) -> str:
    """An epoch timestamp (seconds) as ISO-8601 UTC with a ``+00:00`` offset."""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def utc_now_iso_z() -> str:
    """The current UTC time, ISO-8601 with a ``Z`` suffix (for fields whose readers expect ``Z``)."""
    return utc_now_iso().replace("+00:00", "Z")


def utc_today_iso() -> str:
    """Today's UTC date as ``YYYY-MM-DD``."""
    return utc_now().date().isoformat()
