"""The ONE reader of an HTTP ``Retry-After`` header (RFC 9110: whole seconds or an HTTP date)."""

from __future__ import annotations

import datetime as _dt
import email.utils
from typing import Any, Optional


def _raw_value(headers: Any) -> str:
    """The header's text from a mapping (any key case), "" when absent."""
    if not headers:
        return ""
    value = headers.get("Retry-After") or headers.get("retry-after") or ""
    return str(value).strip()


def retry_after_seconds(headers: Any, default: Optional[int] = None) -> Optional[int]:
    """Seconds to wait from ``headers`` (a mapping): a whole number, or the time left until an
    HTTP date (never negative); ``default`` when the header is absent or unreadable."""
    value = _raw_value(headers)
    if value.isascii() and value.isdigit():
        # bounded: a huge number is not a wait anyone meant (and int() on it is slow)
        return int(value) if len(value) < 10 else default
    if not value:
        return default
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return default
    if when.tzinfo is None:  # "-0000" parses naive: it means UTC (RFC 5322)
        when = when.replace(tzinfo=_dt.timezone.utc)
    now = _dt.datetime.now(_dt.timezone.utc)
    return max(0, int((when - now).total_seconds()))
