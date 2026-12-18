"""Anti-virus totals for the end-of-run summary (owner 2026-12-11).

Owner: "Anti-virus notifications should be eliminated or reduced to a total number at the end of a
run." The unscanned/ drain (every 15 minutes) logs its details and does not alert. What a run's
phase notice says, in ONE line:

* what happens once per file - promoted (cleared) and infected - counted cluster-wide in
  DynamoDB ``av#totals`` (ADD) by every AV pass, reported as the difference since the phase
  started. The counter is cluster-wide: the line says "all books";
* what is still waiting in ``unscanned/`` (a stuck file is rescanned every drain, so it is read
  from the zone when the run ends, never summed per pass), with the S3 error codes of the last
  drain's failed moves (``av#last_move_errors``, overwritten by each drain).

An oversize file the operator was already alerted to (``av.file_too_large_to_scan``) is held by
the drain and counted apart (``Waiting.held``): it is not "stuck" and never re-alerts the backstop.

Still alerted at once: an INFECTED file, the upload gate's scanner outage and failed quarantine
(its files sit outside unscanned/), and the backstop - files waiting in unscanned/ longer than
``AV_STUCK_ALERT_HOURS``, once a day (a drain with no phase running must not hide a lasting fault).
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, NamedTuple, Optional

from src.utils.observe import observe, observe_alert, observe_warn_counted

KEY = "av#totals"
LAST_ERRORS_KEY = "av#last_move_errors"
STUCK_ALERT_KEY = "av#stuck_alerted"
HELD_REMIND_KEY = "av#held_reminded"
HELD_REMIND_SECONDS = 7 * 24 * 3600
MAX_REMINDED = 20  # held files named in the weekly reminder (the rest is counted)
FIELDS = ("promoted", "infected")
UNSCANNED_PREFIX = "unscanned/"
MAX_LISTED = 5000  # unscanned/ objects counted; more is reported as "at least"
_MAX_HOURS = 168.0


class Waiting(NamedTuple):
    """What waits in unscanned/: the count (-1 unknown), the oldest's age, whether the count hit
    MAX_LISTED (an "at least"). ``held`` counts the oversize files the drain skips (already
    alerted once, their bytes unchanged): they are NOT in ``files`` and never make a file stuck.
    """

    files: int
    oldest_hours: float
    capped: bool = False
    held: int = 0


class RunLine(NamedTuple):
    line: str
    action: bool  # something needs a person
    empty: bool  # nothing happened and nothing waits: the notice needs no AV line


def stuck_alert_hours() -> float:
    """``AV_STUCK_ALERT_HOURS`` (default 6, at most 168): how long a file may wait in unscanned/
    before the once-a-day alert. Anything else -> the default (said)."""
    raw = os.environ.get("AV_STUCK_ALERT_HOURS", "6")
    try:
        value = float(raw)
        if 0 < value <= _MAX_HOURS:
            return value
    except ValueError:
        pass
    observe_warn_counted(
        "av",
        "stuck_hours_invalid",
        key=("env",),
        note=f"AV_STUCK_ALERT_HOURS must be a number above 0 and at most {_MAX_HOURS:g}; using "
        "6. Fix the trigger Lambda's environment",
        value=str(raw)[:20],
    )
    return 6.0


def add(table: Any, counts: Dict[str, int]) -> None:
    """Add one AV pass's once-per-file counts (``FIELDS``). Atomic (DynamoDB ADD). Never raises."""
    values = {f: int(counts.get(f) or 0) for f in FIELDS}
    values = {k: v for k, v in values.items() if v > 0}
    if not values:
        return
    names = {f"#f{i}": k for i, k in enumerate(values)}
    vals = {f":v{i}": v for i, v in enumerate(values.values())}
    try:
        table.update_item(
            Key={"cache_key": KEY},
            UpdateExpression="ADD "
            + ", ".join(f"#f{i} :v{i}" for i in range(len(values))),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=vals,
        )
    except Exception as e:  # noqa: BLE001 - said; the AV pass itself is unaffected
        observe_warn_counted(
            "av",
            "totals_add_failed",
            key=(type(e).__name__,),
            note="the AV counts of this pass were not added, so the run's AV line is short by "
            f"them. Check the role's dynamodb:UpdateItem on {KEY}",
            err=type(e).__name__,
        )


def read(table: Any) -> Optional[Dict[str, int]]:
    """The totals now ({} when none yet), or None when they cannot be read (said)."""
    try:
        item = (
            table.get_item(Key={"cache_key": KEY}, ConsistentRead=True).get("Item")
            or {}
        )
    except Exception as e:  # noqa: BLE001 - said; the line says unavailable
        observe_warn_counted(
            "av",
            "totals_read_failed",
            key=(type(e).__name__,),
            note="the AV totals could not be read; the run's AV line says they are "
            f"unavailable. Check the role's dynamodb:GetItem on {KEY}",
            err=type(e).__name__,
        )
        return None
    return {k: int(item[k]) for k in FIELDS if _is_number(item.get(k))}


def set_last_errors(table: Any, errors: Dict[str, int]) -> None:
    """Record the S3 error codes of this drain's failed moves (replacing the last drain's: what is
    true NOW). Never raises."""
    clean = {_safe(c): int(n) for c, n in (errors or {}).items() if n}
    try:
        table.put_item(
            Item={"cache_key": LAST_ERRORS_KEY, "errors": clean, "at": int(time.time())}
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - said; only the line's error codes are missing
        observe_warn_counted(
            "av",
            "last_errors_write_failed",
            key=(type(e).__name__,),
            note="the drain's move-error codes were not recorded, so the run's AV line cannot "
            f"name them. Check the role's dynamodb:PutItem on {LAST_ERRORS_KEY}",
            err=type(e).__name__,
        )


def last_errors(table: Any) -> Dict[str, int]:
    """The last drain's move-error codes ({} when none or unreadable)."""
    try:
        item = table.get_item(Key={"cache_key": LAST_ERRORS_KEY}).get("Item") or {}
    except (
        Exception
    ) as e:  # noqa: BLE001 - said; only the line's error codes are missing
        observe_warn_counted(
            "av",
            "last_errors_read_failed",
            key=(type(e).__name__,),
            note="the last drain's move-error codes could not be read, so the run's AV line "
            f"cannot name them. Check the role's dynamodb:GetItem on {LAST_ERRORS_KEY}",
            err=type(e).__name__,
        )
        return {}
    errors = item.get("errors") or {}
    return {_safe(c): int(n) for c, n in errors.items() if _is_number(n)}


def _list_staged(s3_client: Any, bucket: str) -> "tuple[Dict[str, tuple], bool]":
    """(key -> (ETag, last modified) of the staged files, whether MAX_LISTED was hit). Raises."""
    from src.ingestion.av_scan import is_staged_key

    staged: Dict[str, tuple] = {}
    for page in s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=UNSCANNED_PREFIX
    ):
        for obj in page.get("Contents", []) or []:
            if is_staged_key(obj["Key"]):
                staged[obj["Key"]] = (
                    obj.get("ETag", ""),
                    obj["LastModified"].timestamp(),
                )
                if len(staged) >= MAX_LISTED:
                    return staged, True
    return staged, False


def waiting(s3_client: Any, bucket: str, now: Optional[float] = None) -> Waiting:
    """What waits in unscanned/ (the drain's own rule for which keys are staged files), at most
    MAX_LISTED counted (at most 5 LIST requests per call; when capped, the age is the oldest of
    the keys listed, not necessarily of all). Waiting(-1, 0) when it cannot be listed (said).
    Oversize files already alerted (marker for their current ETag) are ``held``, not waiting.
    """
    from src.ingestion.av_scan import split_held_oversize

    now = time.time() if now is None else now
    try:
        staged, capped = _list_staged(s3_client, bucket)
    except Exception as e:  # noqa: BLE001 - said; the line says unknown
        observe_warn_counted(
            "av",
            "waiting_list_failed",
            key=(type(e).__name__,),
            note="unscanned/ could not be listed, so how many files wait for a scan is "
            "unknown. Check the role's s3:ListBucket",
            err=type(e).__name__,
        )
        return Waiting(-1, 0.0)
    to_scan, held = split_held_oversize(
        s3_client, bucket, {k: etag for k, (etag, _) in staged.items()}
    )
    oldest = min((staged[k][1] for k in to_scan), default=now)
    return Waiting(
        len(to_scan), (now - oldest) / 3600.0 if to_scan else 0.0, capped, len(held)
    )


def _counts_part(
    before: Optional[Dict[str, int]], after: Optional[Dict[str, int]]
) -> "tuple[str, int, int]":
    """(the counts part of the line, promoted, infected) - never negative, never cumulative."""
    if before is None or after is None:
        return "AV totals unavailable", 0, 0
    promoted = max(0, after.get("promoted", 0) - before.get("promoted", 0))
    infected = max(0, after.get("infected", 0) - before.get("infected", 0))
    return (
        f"AV since this phase started (all books): {promoted} promoted, {infected} infected",
        promoted,
        infected,
    )


def _waiting_parts(now_waiting: Waiting, errors: Dict[str, int]) -> list:
    """The waiting part(s) of the line ([] when nothing waits)."""
    count, age, capped, held = now_waiting
    if count < 0:
        return ["files waiting for a scan: unknown (unscanned/ could not be listed)"]
    parts = []
    if held:
        parts.append(
            f"{held} file(s) held in unscanned/ (too large to scan, alerted once; see that alert)"
        )
    if not count:
        return parts
    more = "at least " if capped else ""
    seen = " seen" if capped else ""
    parts.append(
        f"{more}{count} file(s) wait in unscanned/, the oldest{seen} {age:.1f} h"
    )
    if errors:
        parts.append(
            "the last drain's move errors: "
            + ", ".join(f"{c} x{n}" for c, n in sorted(errors.items()))
        )
    return parts


def run_line(
    before: Optional[Dict[str, int]],
    after: Optional[Dict[str, int]],
    now_waiting: Waiting,
    errors: Dict[str, int],
) -> RunLine:
    """The AV line of a phase notice. ``before``: the totals when the phase started (None: not
    taken or unreadable -> no counts, never cumulative ones); ``after``: now (None: unreadable).
    """
    counts, promoted, infected = _counts_part(before, after)
    parts = [counts] + _waiting_parts(now_waiting, errors)
    action = infected > 0 or is_stuck(now_waiting)
    line = "; ".join(parts)
    if action:
        line += (
            ". Check the av.* log lines of the trigger Lambda: an S3 error code points at the "
            "trigger role's permissions on the destination, no verdict at the ClamAV task"
        )
    known = before is not None and after is not None
    empty = known and not (
        promoted or infected or now_waiting.files or now_waiting.held
    )
    return RunLine(line, action, empty)


def is_stuck(w: Waiting) -> bool:
    """Whether what waits in unscanned/ needs a person: a file older than ``stuck_alert_hours``,
    a count that hit MAX_LISTED (the oldest of the rest is unseen; that many waiting is a fault
    anyway) or a listing that failed. A file staged minutes ago is the drain's normal work.
    """
    return w.files < 0 or (
        w.files > 0 and (w.capped or w.oldest_hours >= stuck_alert_hours())
    )


def _stuck_note(w: Waiting, limit: float) -> str:
    if w.files < 0:
        return (
            "unscanned/ could not be listed, so whether files are stuck there unscanned is "
            "unknown. Check the trigger role's s3:ListBucket on the bucket. Repeats once a day "
            "while it lasts"
        )
    more = "at least " if w.capped else ""
    return (
        f"{more}{w.files} file(s) wait in unscanned/ (the oldest seen {w.oldest_hours:.1f} h, the "
        f"limit {limit:g} h): every 15-minute drain rescans them and none is promoted. Check the "
        "av.quarantine_move_failed / av.promote_failed / av.drain_no_verdict / "
        "av.phase_drain_failed log lines of the trigger Lambda (an S3 error code points at the "
        "role, no verdict at the ClamAV task). Repeats once a day while it lasts"
    )


def alert_if_stuck(
    table: Any, s3_client: Any, bucket: str, now: Optional[float] = None
) -> bool:
    """The backstop: ONE alert a day while a file has waited in unscanned/ longer than
    ``stuck_alert_hours`` (or while unscanned/ cannot be listed: the backstop is blind then, see
    ``is_stuck``). An alert that was not delivered gives its day back. Returns whether it
    alerted. Never raises."""
    from src.utils import alert_window

    try:
        w = waiting(s3_client, bucket, now)
        if not is_stuck(w):
            return False
        if not alert_window.claim(table, STUCK_ALERT_KEY, 24 * 3600, now):
            observe(
                "av",
                "stuck",
                status="warn",
                files=w.files,
                oldest_h=round(w.oldest_hours, 1),
            )
            return False
        sent = observe_alert(
            "av",
            "files_stuck",
            note=_stuck_note(w, stuck_alert_hours()),
            files=w.files,
            oldest_hours=f"{w.oldest_hours:.1f}",
        )
        if not sent:
            alert_window.release(table, STUCK_ALERT_KEY)
        return bool(sent)
    except Exception as e:  # noqa: BLE001 - the backstop must never break a drain
        observe_warn_counted(
            "av",
            "stuck_check_failed",
            key=(type(e).__name__,),
            note="the stuck-files check failed, so a lasting AV fault may go unalerted; check "
            "the trigger Lambda's DynamoDB / S3 access",
            err=type(e).__name__,
        )
        return False


def held_keys(s3_client: Any, bucket: str) -> "list[str]":
    """The files the drain holds in unscanned/ because ClamAV cannot scan them completely and the
    operator was already alerted (an oversize marker for their current ETag), sorted. Raises.
    """
    from src.ingestion.av_scan import split_held_oversize

    staged, _ = _list_staged(s3_client, bucket)
    _, held = split_held_oversize(
        s3_client, bucket, {k: etag for k, (etag, _) in staged.items()}
    )
    return sorted(held)


def remind_held(
    table: Any, s3_client: Any, bucket: str, now: Optional[float] = None
) -> bool:
    """ONE reminder a week while files are held in unscanned/ as unscannable (the one-time alert
    said so when each was found; without this they would sit in silence for ever). Lists up to
    ``MAX_REMINDED`` keys with what to do. A reminder that was not delivered gives its week back.
    Returns whether it alerted. Never raises."""
    from src.utils import alert_window

    try:
        held = held_keys(s3_client, bucket)
        if not held:
            return False
        if not alert_window.claim(table, HELD_REMIND_KEY, HELD_REMIND_SECONDS, now):
            return False
        shown = held[:MAX_REMINDED]
        more = f" (and {len(held) - len(shown)} more)" if len(held) > len(shown) else ""
        sent = observe_alert(
            "av",
            "held_unscannable_reminder",
            note=f"{len(held)} file(s) have sat in unscanned/ unscanned because ClamAV cannot "
            "scan them completely (too large, encrypted or broken); each was alerted once when "
            f"found. Held{more}: "
            + ", ".join(shown)
            + ". Decide for each: delete it from "
            "unscanned/, scan it offline and place it by hand, or raise the ClamAV limits and "
            "delete its av-scan/oversize/ marker so the next drain rescans it. Repeats once a "
            "week while any is held",
            files=len(held),
        )
        if not sent:
            alert_window.release(table, HELD_REMIND_KEY)
        return bool(sent)
    except Exception as e:  # noqa: BLE001 - the reminder must never break a drain
        observe_warn_counted(
            "av",
            "held_reminder_failed",
            key=(type(e).__name__,),
            note="the weekly held-files reminder failed, so held unscannable files may sit "
            "unmentioned; check the trigger Lambda's DynamoDB / S3 access",
            err=type(e).__name__,
        )
        return False


def _safe(code: Any) -> str:
    return (
        "".join(c if (c.isascii() and c.isalnum()) else "_" for c in str(code))[:40]
        or "unknown"
    )


def _is_number(v: Any) -> bool:
    try:
        int(v)
        return True
    except (TypeError, ValueError):
        return False
