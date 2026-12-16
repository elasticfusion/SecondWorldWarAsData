"""Deterministic date-interval resolution.

The SOURCE is the sole authority for a date. This resolver performs **no disambiguation
and no guessing** — it only mechanically expands the precision the source already stated
into a sortable, always-ISO ``[resolved_earliest, resolved_latest]`` interval. A vague
source yields a WIDE interval (that is the honest answer); it never fabricates precision.
More precision comes only from better source documents, never from this code.

Inputs are the fields the dates extractor already produces:
  - ``date_start``: ISO (``YYYY-MM-DD`` / ``YYYY-MM`` / ``YYYY``) OR an approximate string
    (``early-1944-06``, ``summer-1944``);
  - ``date_end``: optional ISO end of a stated range;
  - ``date_precision``: the stated precision tag.

Returns ``(resolved_earliest, resolved_latest, resolution_method)`` as ISO ``YYYY-MM-DD``
strings (or ``(None, None, "unresolved")`` when the stated value can't be mechanically
bounded — never guessed).

Config-driven: the month-third split and season bounds live in small tables below so they
can be tuned without touching logic. Season bounds are Northern-Hemisphere / European
(this corpus is the ETO).
"""

from __future__ import annotations

import calendar
import re
from typing import Optional, Tuple

from src.utils.observe import observe_warn_counted


class ImpossibleDate(ValueError):
    """A stated date that cannot exist (month 0/13, Feb 30). ``reason`` keys the alert."""

    def __init__(self, reason: str, text: str):
        super().__init__(f"{reason}: {text}")
        self.reason = reason
        self.text = text


# Northern-hemisphere / European meteorological-ish season bounds (month-day start/end).
_SEASON_BOUNDS = {
    "spring": ((3, 1), (5, 31)),
    "summer": ((6, 1), (8, 31)),
    "fall": ((9, 1), (11, 30)),
    "autumn": ((9, 1), (11, 30)),
    "winter": ((12, 1), (2, 28)),  # winter spans year end; handled specially below
}

# Early/mid/late split of a month into thirds (day-of-month ranges).
_MONTH_THIRD = {
    "early": (1, 10),
    "mid": (11, 20),
    "late": (21, None),  # None -> last day of month
}

_APPROX_PREFIXES = (
    "early",
    "mid",
    "late",
    "spring",
    "summer",
    "fall",
    "autumn",
    "winter",
)

_ISO_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_MONTH = re.compile(r"^(\d{4})-(\d{2})$")
_ISO_YEAR = re.compile(r"^(\d{4})$")


def _last_day(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _check_month(month: int, text: str) -> None:
    if not 1 <= month <= 12:
        raise ImpossibleDate("month_out_of_range", text)


def _check_day(year: int, month: int, day: int, text: str) -> None:
    _check_month(month, text)
    if not 1 <= day <= _last_day(year, month):
        raise ImpossibleDate("day_out_of_range", text)


def _iso(year: int, month: int, day: int) -> str:
    return f"{year:04d}-{month:02d}-{day:02d}"


def _resolve_exact(date_start: str) -> Optional[Tuple[str, str]]:
    """Exact ISO forms -> interval. YYYY-MM-DD -> point; YYYY-MM -> whole month; YYYY ->
    whole year. Returns None if not a plain ISO form."""
    m = _ISO_DAY.match(date_start)
    if m:
        _check_day(int(m.group(1)), int(m.group(2)), int(m.group(3)), date_start)
        return date_start, date_start
    m = _ISO_MONTH.match(date_start)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        _check_month(mo, date_start)
        return _iso(y, mo, 1), _iso(y, mo, _last_day(y, mo))
    m = _ISO_YEAR.match(date_start)
    if m:
        y = int(m.group(1))
        return _iso(y, 1, 1), _iso(y, 12, 31)
    return None


def _split_approx(date_start: str) -> Optional[Tuple[str, str]]:
    """Split an approximate string 'prefix-rest' -> (prefix, rest). Tolerates the
    sortable-key order too ('1944-06-early')."""
    for pfx in _APPROX_PREFIXES:
        if date_start.startswith(pfx + "-"):
            return pfx, date_start[len(pfx) + 1 :]
        if date_start.endswith("-" + pfx):
            return pfx, date_start[: -(len(pfx) + 1)]
    return None


def _resolve_month_third(prefix: str, rest: str) -> Optional[Tuple[str, str]]:
    """early/mid/late of a YYYY-MM month -> that third of the month; of a bare YYYY -> that
    third of the YEAR (early = Jan-Apr, mid = May-Aug, late = Sep-Dec)."""
    stated_day = _resolve_exact(rest) if _ISO_DAY.match(rest) else None
    if (
        stated_day
    ):  # "late-1944-06-09": the day is stated, the third only says where in it
        return stated_day
    m = _ISO_MONTH.match(rest)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        _check_month(mo, rest)
        lo, hi = _MONTH_THIRD[prefix]
        hi = hi or _last_day(y, mo)
        return _iso(y, mo, lo), _iso(y, mo, hi)
    ym = _ISO_YEAR.match(rest)
    if ym:
        y = int(ym.group(1))
        year_thirds = {
            "early": ((1, 1), (4, 30)),
            "mid": ((5, 1), (8, 31)),
            "late": ((9, 1), (12, 31)),
        }
        (sm, sd), (em, ed) = year_thirds[prefix]
        return _iso(y, sm, sd), _iso(y, em, ed)
    return None


def _resolve_season(prefix: str, rest: str) -> Optional[Tuple[str, str]]:
    """spring/summer/fall/winter of a YYYY -> that season's bounds (N. hemisphere)."""
    m = _ISO_YEAR.match(rest)
    if not m:
        return None
    y = int(m.group(1))
    (sm, sd), (em, ed) = _SEASON_BOUNDS[prefix]
    if prefix == "winter":
        # Dec of the stated year through end of Feb the following year.
        return _iso(y, 12, 1), _iso(y + 1, 2, _last_day(y + 1, 2))
    return _iso(y, sm, sd), _iso(y, em, ed)


def _resolve_bounds(
    ds: str, date_end: Optional[str]
) -> Tuple[Optional[Tuple[str, str]], str]:
    """Mechanically bound a stated date form. Returns (bounds, method)."""
    bounds: Optional[Tuple[str, str]] = None
    method = "unresolved"

    # A stated range (date_start..date_end), both plain ISO -> span the two.
    if date_end:
        start = _resolve_exact(ds)
        end = _resolve_exact(date_end.strip().lower())
        if start and end:
            bounds, method = (start[0], end[1]), "range"

    if bounds is None:
        exact = _resolve_exact(ds)
        if exact:
            bounds, method = exact, "precision_rule"

    if bounds is None:
        approx = _resolve_approximate(ds)
        if approx:
            bounds, method = approx, "precision_rule"

    return bounds, method


def resolve_date_interval(
    date_start: Optional[str],
    date_end: Optional[str] = None,
    time_start: Optional[str] = None,
    time_end: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], str]:
    """Expand a source-stated date (+ optional time) into a sortable ISO **datetime**
    interval. Never guesses.

    ``date_start`` is self-describing (its form encodes the precision: ``1944-06-06`` /
    ``1944-06`` / ``1944`` / ``early-1944-06`` / ``summer-1944``). Time, when stated, is
    folded into the bounds: a stated ``time_start`` tightens the lower bound (and the upper
    bound when no separate ``time_end``); when no time is stated the day spans
    ``00:00:00``..``23:59:59`` ("sometime that day" — the honest default).

    Returns (resolved_earliest, resolved_latest, resolution_method) as ISO-8601 datetimes
    (``YYYY-MM-DDThh:mm:ssZ``):
      - "precision_rule": derived mechanically from the stated form;
      - "range": a stated start..end range;
      - "unresolved": could not be mechanically bounded (resolved_* are None).
    """
    if not date_start:
        return None, None, "unresolved"
    ds = date_start.strip().lower()

    try:
        bounds, method = _resolve_bounds(ds, date_end)
    except ImpossibleDate as exc:
        observe_warn_counted(
            "dates",
            "impossible_date",
            key=(exc.reason,),
            note="the source states a date that cannot exist; the record is kept with its "
            "original text and no resolved interval. Check the source/OCR for this date",
            reason=exc.reason,
            date=exc.text[:40],
        )
        return None, None, "unresolved"

    if bounds is None:
        return None, None, "unresolved"

    earliest = _apply_time(bounds[0], time_start, is_start=True)
    # the end of a range takes ONLY time_end; time_start belongs to the start of the range
    end_time = time_end or (None if method == "range" else time_start)
    latest = _apply_time(bounds[1], end_time, is_start=False)
    return earliest, latest, method


_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d(:[0-5]\d)?$")


def _apply_time(iso_date: str, time_str: Optional[str], is_start: bool) -> str:
    """Fold a HH:MM(:SS) time into an ISO date -> a NAIVE ISO-8601 datetime (no 'Z').

    No zone suffix is emitted: the time is in the source's stated ``time_source``
    (German/Allied/Zulu/Local) which this resolver does NOT convert, so asserting UTC
    ('Z') would be a false claim. Bounds are therefore comparable WITHIN a consistent
    time_source; cross-source comparison must account for the offset separately. When no
    (or a malformed) time is stated, use day bounds: 00:00:00 lower, 23:59:59 upper."""
    if time_str and _HHMM.match(time_str.strip()):
        ts = time_str.strip()
        if ts.count(":") == 1:
            ts = f"{ts}:00"
        return f"{iso_date}T{ts}"
    return f"{iso_date}T00:00:00" if is_start else f"{iso_date}T23:59:59"


_QUARTER = re.compile(r"^(\d{4})-q([1-4])$")


def _resolve_quarter(ds: str) -> Optional[Tuple[str, str]]:
    """``1943-Q2`` -> the quarter's three months."""
    m = _QUARTER.match(ds)
    if not m:
        return None
    y, first = int(m.group(1)), 3 * (int(m.group(2)) - 1) + 1
    return _iso(y, first, 1), _iso(y, first + 2, _last_day(y, first + 2))


def _resolve_approximate(ds: str) -> Optional[Tuple[str, str]]:
    """Resolve an approximate 'prefix-...' form (month third or season year), a quarter, or None."""
    quarter = _resolve_quarter(ds)
    if quarter:
        return quarter
    split = _split_approx(ds)
    if not split:
        return None
    prefix, rest = split
    if prefix in _MONTH_THIRD:
        return _resolve_month_third(prefix, rest)
    if prefix in _SEASON_BOUNDS:
        return _resolve_season(prefix, rest)
    return None
