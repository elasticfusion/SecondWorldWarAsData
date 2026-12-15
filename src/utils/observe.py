"""The generic observability "out" — a single fail-safe sink every anomaly/failure routes through.

WHY THIS EXISTS
---------------
The 2026-10-29 XChannel-8 incident (groups=0 fail_stop) exposed PATTERN-8: a failure path that
returns an empty/None/skip sentinel WITHOUT a canonical, greppable anomaly at the point of loss, so
the data-loss was (a) indistinguishable from a legitimate zero and (b) only caught by the end-of-phase
yield gate 2.5h later. The codebase already had an `OBSERV <scope>.<event>` *convention* and ~15
hand-rolled `_observe_*` helpers, but NO single primitive — so shape drifted and the pattern re-seeded.

This module is the missing primitive. Two design requirements (from the owner):
  1. It must NOT stop progress — `observe()` is a SINK, not a gate. It never raises into the caller;
     an observability failure can never break a phase. (A separate end-of-phase gate may still CHOOSE
     to fail_stop on aggregate anomalies — that is orthogonal.)
  2. It must be QUERYABLE — every call emits one stable, greppable line with a fixed grammar:

        OBSERV <scope>.<event> status=<ok|warn|error> [key=value ...]

     Plain-text `%(message)s` logs (this repo's format) become queryable via:
       - grep/ripgrep:            rg 'OBSERV [A-Za-z_]+[.][A-Za-z_]+ status=error'
       - CloudWatch Logs Insights: filter @message like /OBSERV .* status=error/
                                    | parse @message "OBSERV * status=*" as scope, status
                                    | stats count() by scope, status

GRAMMAR (stable — do not reorder the leading tokens)
----------------------------------------------------
  OBSERV <scope>.<event> status=<status> [produced=N] [reason=<token>] [k=v ...] [— human note]

  scope   : the subsystem/entity (e.g. "groups", "grok", "yield", "dedup", "phase2").
  event   : the specific thing observed (e.g. "batch_error", "json_failed", "extract").
  status  : "ok" (healthy), "warn" (degraded/recoverable), "error" (data-affecting failure).
  produced: for extraction paths, how many entities actually came out (so a FAILURE zero is
            distinguishable from a LEGITIMATE zero — the core PATTERN-8 defense).

USAGE
-----
    from src.utils.observe import observe, observe_error

    # a dropped extraction batch (the batch_parallel.py:715 class):
    observe_error("groups", "batch_error", reason=type(e).__name__, produced=0, event_id=event_id)

    # a healthy rollup:
    observe("groups", "extract", status="ok", produced=74, event_id=event_id)

    # a degraded fallback that still made progress:
    observe("places", "enrich_error", status="warn", reason="wiki_timeout", name=place_name)

The emission is wrapped so it can NEVER raise into the phase (fail-safe). If logging itself fails,
observe() falls back to best-effort stderr and finally swallows — because an observer that breaks the
pipeline is worse than a missed log line.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from src.utils.text_controls import INVISIBLE, LINE_CONTROLS, mask_secrets

logger = logging.getLogger("observe")

# The three canonical statuses, mapped to log levels. "error" is a data-affecting failure (loud,
# alertable); "warn" is a degraded-but-recovered path; "ok" is a healthy rollup (INFO).
_STATUS_LEVEL = {
    "ok": logging.INFO,
    "warn": logging.WARNING,
    "error": logging.ERROR,
}

# ---- Slack escalation ---------------------------------------------------------------------------
# status=error anomalies ALSO go to Slack, via the pipeline's existing notify chain:
#     observe(status=error) -> SNS NOTIFICATION_TOPIC_ARN -> slack_formatter Lambda -> Slack
# This is OPT-IN and fail-safe: if NOTIFICATION_TOPIC_ARN is unset (local/test/CI), nothing is sent
# and observe() is log-only. A publish failure is swallowed (Slack can never stop the pipeline).
#
# Rate-limit: Slack is for OPERATOR ATTENTION, not a firehose. The same (scope.event) key is
# escalated at most once per _SLACK_DEDUP_WINDOW_S so a tight failure loop (e.g. every sub-event in
# a book dropping) produces ONE Slack ping, not thousands. The full detail still lands in the logs
# (the queryable "out"); Slack is the attention signal. Set OBSERVE_SLACK=0 to disable entirely.
_SLACK_DEDUP_WINDOW_S = float(os.getenv("OBSERVE_SLACK_DEDUP_S", "300"))
_slack_last_sent: dict[str, float] = {}


def _slack_enabled() -> bool:
    return os.getenv("OBSERVE_SLACK", "1") not in ("0", "false", "False") and bool(
        os.environ.get("NOTIFICATION_TOPIC_ARN")
    )


# After a publish that FAILED, the same key may try again this soon (not the whole window): the
# alert reached nobody, so suppressing it for 300 s loses it, while retrying on every call during
# an SNS outage would make each observe_error wait on a publish.
_RETRY_AFTER_FAILED_PUBLISH_S = 30.0
# Repeats suppressed per key since its last delivered alert: the next alert carries the count, so
# the operator sees "this happened N more times", not one occurrence.
_slack_suppressed: dict[str, int] = {}


# A process sends at most this many alerts per dedup window, whatever their keys (a book= field
# makes keys per book, and book names come from uploads): the rest are counted and the next alert
# after the window says how many were held back.
_MAX_ALERTS_PER_WINDOW = int(os.getenv("OBSERVE_SLACK_MAX_PER_WINDOW", "30"))
_window = {"start": 0.0, "sent": 0, "held": 0}
# After a failed publish no other observe_error alert is tried for this long (SNS is down or
# denied): each attempt can block for seconds.
_publish_down_until = [0.0]
# RLock: the SIGTERM handler runs on the main thread and calls observe_error; a plain Lock
# held by the interrupted code would deadlock it.
_slack_lock = threading.RLock()


def reset_alert_state() -> None:
    """Forget the alert rate-limit, cap and publish-failure state (tests / a new run)."""
    with _slack_lock:
        _slack_last_sent.clear()
        _slack_suppressed.clear()
        _window.update(start=0.0, sent=0, held=0)
        _publish_down_until[0] = 0.0


def _should_escalate(key: str, now: float, per_occurrence: bool = False) -> bool:
    """True at most once per dedup window per key, and at most ``_MAX_ALERTS_PER_WINDOW`` per
    window in all (a per-occurrence alert, e.g. a task's stop, is never held by that cap: its
    caller acts on the answer). A suppressed call is counted. Fail-safe, O(1). Caller holds
    ``_slack_lock``."""
    last = _slack_last_sent.get(key, 0.0)
    if now - last < _SLACK_DEDUP_WINDOW_S:
        _slack_suppressed[key] = _slack_suppressed.get(key, 0) + 1
        return False
    if now - _window["start"] >= _SLACK_DEDUP_WINDOW_S:
        _window["start"], _window["sent"] = now, 0
    if not per_occurrence:
        if _window["sent"] >= _MAX_ALERTS_PER_WINDOW:
            _window["held"] += 1
            return False
        _window["sent"] += 1
    _slack_last_sent[key] = now
    return True


def _publish_failed(key: str, now: float, per_occurrence: bool) -> None:
    """The alert for ``key`` was not delivered: let a per-occurrence alert retry at once, any other
    key after ``_RETRY_AFTER_FAILED_PUBLISH_S``. Caller holds ``_slack_lock``."""
    _publish_down_until[0] = now + _RETRY_AFTER_FAILED_PUBLISH_S
    if per_occurrence:
        _slack_last_sent.pop(key, None)
    else:
        _slack_last_sent[key] = (
            now - _SLACK_DEDUP_WINDOW_S + _RETRY_AFTER_FAILED_PUBLISH_S
        )


def _held_back_suffix(key: str) -> tuple:
    """(text to append to the alert, repeats of ``key``, alerts held by the cap) and reset both
    counts. Caller holds ``_slack_lock``."""
    repeats = _slack_suppressed.pop(key, 0)
    held, _window["held"] = _window["held"], 0
    text = ""
    if repeats:
        text += f" (+{repeats} more like this since the last alert; see the log)"
    if held:
        text += (
            f" (+{held} other alert(s) held back by the per-process cap of "
            f"{_MAX_ALERTS_PER_WINDOW} per {int(_SLACK_DEDUP_WINDOW_S)} s; search the log for "
            "status=error)"
        )
    return text, repeats, held


def _sns_client(region: str, attempts: int):
    """An SNS client with short timeouts: an alert must never hold up the pipeline (e.g. a
    spot-termination handler with a 30 s window)."""
    import boto3  # lazy: keep boto3 out of the hot path / local imports
    from botocore.config import Config

    quick = Config(
        connect_timeout=3,
        read_timeout=5,
        retries={"max_attempts": max(1, int(attempts))},
    )
    return boto3.client("sns", region_name=region, config=quick)


def publish_alert(
    subject: str,
    message: str,
    topic_arn: str = "",
    region: str = "",
    attempts: int = 1,
) -> bool:
    """Publish an operator alert to the notify topic (``NOTIFICATION_TOPIC_ARN``, the
    ``{env}-wwii-phase2-complete`` topic: email + Slack via the formatter). The ONE publisher for
    pipeline alerts. True when published. Best-effort: no topic -> False; never raises. Put counts
    and ids in ``message``, never record values. ``attempts``: 1 (the default) on paths with a
    deadline (the SIGTERM window); a notice with time to spare passes 3, so one SNS blip does not
    drop it."""
    topic = topic_arn or os.environ.get("NOTIFICATION_TOPIC_ARN", "")
    if not topic:
        logger.debug("No NOTIFICATION_TOPIC_ARN - alert not sent: %s", subject)
        return False
    try:
        from src.utils.config import get_aws_region

        region = region or get_aws_region()
        # the ONE choke point: direct callers bypass observe's own masking
        _sns_client(region, attempts).publish(
            TopicArn=topic,
            Subject=mask_secrets(" ".join(_one_line(subject)))[:100],
            Message=mask_secrets(
                INVISIBLE.sub("", message)
            ),  # keep newlines: multi-line body
        )
        return True
    except Exception as e:  # noqa: BLE001 - alerting must NEVER stop the pipeline
        logger.warning(
            "OBSERV alert.publish_failed subject=%r err=%s status=warn - this alert reached "
            "nobody (its text is in this log). Check sns:Publish on the task role and "
            "NOTIFICATION_TOPIC_ARN",
            subject[:100],
            type(e).__name__,
        )
        return False


def _escalate_to_slack(
    scope: str, event: str, line: str, dedup_key: str = "", per_occurrence: bool = False
) -> bool:
    """Publish a status=error OBSERV line to the notify SNS topic (-> formatter -> Slack).

    Fail-safe and best-effort: unset topic => no-op; any boto3/publish error is swallowed. Never
    raises. Rate-limited per (scope.event) so a failure loop pings Slack once, not thousands of times.
    ``dedup_key`` narrows the rate limit (e.g. a task id: every task's stop is its own alert; a
    ``book=`` field adds the book, so two books' failures are two alerts). A publish that failed
    is retried by the next call after ``_RETRY_AFTER_FAILED_PUBLISH_S`` (at once for a
    per-occurrence alert). Returns True only when the alert was published now (suppressed is not
    delivered).
    """
    try:
        if not _slack_enabled():
            return False
        key = f"{scope}.{event}" + (f".{dedup_key}" if dedup_key else "")
        now = time.time()
        with _slack_lock:
            if now < _publish_down_until[0] and not per_occurrence:
                # SNS failed moments ago: do not block on it again for another key (counted, so
                # the next delivered alert says so). A per-occurrence alert is still tried: its
                # caller acts on the answer and stops after one failure (the stop sweep).
                _slack_suppressed[key] = _slack_suppressed.get(key, 0) + 1
                return False
            if not _should_escalate(key, now, per_occurrence):
                return False
            suffix, repeats, held = _held_back_suffix(key)
        sent = publish_alert(
            f"WWII Pipeline: OBSERV error — {_safe(scope, 40)}.{_safe(event, 40)}",
            mask_secrets(line + suffix),  # nothing credential-like leaves the platform
        )
        if not sent:
            with _slack_lock:
                _publish_failed(key, now, per_occurrence)
                if not per_occurrence:  # an undelivered alert does not use up the cap
                    _window["sent"] = max(0, _window["sent"] - 1)
                # this occurrence and the repeats it carried still reached nobody
                _slack_suppressed[key] = _slack_suppressed.get(key, 0) + repeats + 1
                _window["held"] += held
        return sent
    except Exception:  # noqa: BLE001 - Slack escalation must NEVER stop the pipeline
        logger.debug("observe slack-escalation failed (swallowed)", exc_info=True)
        return False


# Controls become a space, invisible/bidi/zero-width/tag characters are deleted (text_controls),
# BEFORE the whitespace collapse: none can reorder, hide or smuggle text into Slack/email.


def _one_line(value: Any) -> list:
    """``value``'s words with every control, bidi override and line separator removed."""
    return INVISIBLE.sub("", LINE_CONTROLS.sub(" ", str(value))).split()


def _safe(value: Any, limit: int = 200) -> str:
    """Coerce a value to a single greppable, injection-safe token.

    Collapses ALL whitespace — including newlines, carriage returns, tabs, form/vertical feeds AND
    the Unicode line separators U+2028/U+2029/U+0085 (which some log viewers/CloudWatch treat as
    line breaks) — to '_', and bounds the length. This prevents a caller-influenced value from
    FORGING a second `OBSERV ... status=ok` line that would mask a real failure (log-integrity; the
    exact PATTERN-8 masking the sink exists to prevent). Applied to scope, event, note, and every
    field value — nothing caller-controlled reaches the line un-sanitized.
    """
    # masked BEFORE it is cut: a secret cut at the limit would no longer match and stay half-visible
    # (with its spaces: a token shape needs a word boundary, which "_" would hide)
    token = mask_secrets(" ".join(_one_line(value))).replace(" ", "_")
    if len(token) > limit:
        token = token[: limit - 3] + "..."
    return token


NOTE_LIMIT = (
    500  # room for a pasteable command (e.g. the OCR re-drive, ~250 characters)
)


def _safe_note(value: Any, limit: int = NOTE_LIMIT) -> str:
    """The note: like ``_safe`` (one line - no newline or Unicode line separator can forge a
    second OBSERV line - and bounded), but word spaces are KEPT as single spaces, so a command
    or an S3 key in it can be pasted as written (task 1.2f: ``_`` for every space broke them).
    The note is the line's last part, so spaces cannot break the key=value grammar."""
    token = " ".join(_one_line(value))
    # caller text cannot pose as another OBSERV record to a viewer that greps for "OBSERV x.y"
    token = mask_secrets(
        token.replace("OBSERV ", "OBSERV_")
    )  # masked before it is cut (see _safe)
    if len(token) > limit:
        token = token[: limit - 3] + "..."
    return token


def url_for_alert(url: Any) -> str:
    """A URL for an alert field: scheme, host, port and path only. Its query, fragment and any
    credentials can carry search text, ids or secrets and stay out of the email/Slack copy.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(url))
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "(unparseable url)"
    # hostname, not netloc: a user:password@ prefix never reaches the alert
    return f"{parts.scheme}://{host}{port}{parts.path}" if host else parts.path


def _format_kv(fields: dict[str, Any]) -> str:
    """Render extra fields as ` key=value` tokens, each value sanitized to a single grep-safe token
    (no internal whitespace, bounded length) via `_safe` so the grammar stays parseable and a field
    value cannot inject a newline / forge a second OBSERV line."""
    parts = []
    for key, value in fields.items():
        if value is None:
            continue
        parts.append(f"{_safe(key, 80)}={_safe(value)}")
    return (" " + " ".join(parts)) if parts else ""


def observe_alert(
    scope: str, event: str, *, note: str = "", dedup_key: str = "", **fields: Any
) -> bool:
    """observe_error for ONE occurrence that must reach the operator: rate-limited only per
    ``dedup_key`` (e.g. a task id), so two tasks' stops are two alerts, and returning whether the
    alert was PUBLISHED. For a task recording that its own stop was reported
    (src/utils/task_marker) and for the trigger's per-stop alerts. Never raises."""
    delivered: list = []
    observe(
        scope,
        event,
        status="error",
        note=note,
        _delivered=delivered,
        _dedup_key=dedup_key or "-",
        **fields,
    )
    return bool(delivered and delivered[0])


def observe(
    scope: str,
    event: str,
    *,
    status: str = "ok",
    note: str = "",
    escalate: bool = True,
    _delivered: Optional[list] = None,
    _dedup_key: str = "",
    **fields: Any,
) -> str:
    """The generic observability sink. Emit one stable `OBSERV <scope>.<event> status=...` line.

    This is the single "out" every anomaly/failure/degraded-fallback/rollup should route through.
    It NEVER raises (fail-safe): an observability failure must not stop pipeline progress. It is NOT
    a gate — it only records; callers continue regardless of what they pass here.

    SECURITY: scope, event, note, and all field keys/values are sanitized (`_safe`) so caller- or
    model-derived text cannot inject a newline and forge a second OBSERV line (log integrity). Do
    NOT put secrets or PII in `fields`/`note`: on `status=error` the full line is forwarded
    off-platform to Slack via the SNS escalation. Reference entities by id/name only.

    Args:
        scope:  subsystem/entity (e.g. "groups", "grok", "dedup", "phase2").
        event:  the specific observation (e.g. "batch_error", "json_failed", "extract").
        status: "ok" | "warn" | "error" (anything else is coerced to "error" — fail loud).
        escalate: False only when ANOTHER alert already reports this failure to the operator
                  (e.g. a step error that the run's failure alert names): the line stays
                  status=error in the log but is not sent a second time.
        note:   optional human-readable trailing clause (appended after " — "). Sanitized.
        **fields: extra key=value context (e.g. produced=0, reason="Extra_data", event_id=...).
                  `None`-valued fields are omitted. Put `produced=` on extraction paths so a
                  failure-zero is distinguishable from a legitimate zero (the PATTERN-8 defense).
                  Must NOT contain secrets/PII (forwarded to Slack on error).

    Returns:
        The canonical status actually emitted ("ok" | "warn" | "error") — handy for assertions/tests.
        Returns "error" if the sink itself failed internally (best-effort), never raises.
    """
    try:
        canon = status if status in _STATUS_LEVEL else "error"
        level = _STATUS_LEVEL[canon]
        line = f"OBSERV {_safe(scope, 80)}.{_safe(event, 80)} status={canon}{_format_kv(fields)}"
        if note:
            line += f" — {_safe_note(note)}"
        line = mask_secrets(line)  # exception text can embed a presigned URL / token
        logger.log(level, line)
        if canon == "error":
            _note_first_error(scope, event, note, fields)
        if canon == "error" and escalate:
            # fail-safe; no-op unless configured. A book's failure is its own alert.
            dedup = _dedup_key or _auto_dedup_key(event, fields)
            sent = _escalate_to_slack(scope, event, line, dedup, bool(_dedup_key))
            if _delivered is not None:
                _delivered.append(sent)
        return canon
    except Exception:  # noqa: BLE001 - the sink must NEVER raise into the phase
        # best-effort: don't lose a data-affecting signal just because logging broke
        try:
            sys.stderr.write(
                f"OBSERV {_safe(scope, 80)}.{_safe(event, 80)} status=error "
                "(observe-sink-failed)\n"
            )
        except Exception:  # noqa: BLE001
            pass
        return "error"


# The first status=error line of this process, kept for the run's failure alert (the cause behind
# an exit code). One small tuple, set once: no cost per line.
_first_error: list = []

# Where the phase process leaves its first error for the ECS wrapper, which sees only an exit code:
# set by the wrapper for each phase process (ecs_entrypoint._run_child), which clears it first
FIRST_ERROR_ENV = "FIRST_ERROR_PATH"
FIRST_ERROR_LIMIT = 200


# notes that say nothing about the cause: the error's own err= / error= field is kept instead
_GENERIC_NOTES = frozenset({"error", "failed", "failure", "unknown", "see logs"})
_GENERIC_OR_EMPTY = _GENERIC_NOTES | {""}


def _first_error_detail(note: str, fields: dict) -> str:
    """The text kept for the first error: its note, or - when the note is empty or generic - the
    ``err=`` / ``error=`` field (``err=TypeError``), else the note as given."""
    if str(note).strip().strip(".").lower() not in _GENERIC_OR_EMPTY:
        return _safe_note(note, FIRST_ERROR_LIMIT)
    for key in ("err", "error"):
        if fields.get(key):
            return f"{key}={_safe(fields[key], 80)}"
    return _safe_note(note, FIRST_ERROR_LIMIT)


def _note_first_error(
    scope: str, event: str, note: str, fields: Optional[dict] = None
) -> None:
    """Keep this process's first error, and (once) write it to ``FIRST_ERROR_PATH`` for the
    wrapper. Sanitized and masked as the log line is: each part is masked BEFORE it is cut, so a
    secret is never left half-visible at the limit. Never raises."""
    if _first_error:
        return
    try:
        text = mask_secrets(
            f"{_safe(scope, 40)}.{_safe(event, 40)}: "
            f"{_first_error_detail(note, fields or {})}"
        )[:FIRST_ERROR_LIMIT]
        _first_error.append(text)
        path = os.environ.get(FIRST_ERROR_ENV)
        if path:
            with open(path, "x", encoding="utf-8") as f:  # first writer wins
                f.write(text)
    except Exception:  # noqa: BLE001 - a log line must never fail on its sidecar
        logger.debug("first error not written", exc_info=True)


def first_error() -> str:
    """'scope.event: note' of the first status=error line this process logged, or ''."""
    return _first_error[0] if _first_error else ""


def read_first_error(path: Any) -> str:
    """The first error a phase process left at ``path`` (its ``FIRST_ERROR_PATH``), or ''."""
    try:
        return " ".join(Path(path).read_text(encoding="utf-8").split())[
            :FIRST_ERROR_LIMIT
        ]
    except OSError:
        return ""


def reset_first_error() -> None:
    """Forget it (tests / a new run)."""
    _first_error.clear()


def _auto_dedup_key(event: str, fields: dict) -> str:
    """The escalation dedup key when the caller gave none: per book (a book's failure is its own
    alert) and, for an anomaly, per kind (two kinds of one scope are two problems)."""
    book = fields.get("book")
    dedup = f"book={_safe(book, 80)}" if book else ""
    kind = fields.get("kind")
    if event == "anomaly" and kind:
        dedup += (",kind=" if dedup else "kind=") + _safe(kind, 80)
    return dedup


def observe_error(
    scope: str, event: str, *, note: str = "", escalate: bool = True, **fields: Any
) -> str:
    """Convenience: a data-affecting FAILURE at the point of loss (status=error). Never raises.

    Use this in `except` handlers and parse/validation-failed branches that return an empty/None
    sentinel — so the drop is a loud, greppable anomaly instead of a silent zero (PATTERN-8).
    """
    return observe(scope, event, status="error", note=note, escalate=escalate, **fields)


def observe_anomaly(scope: str, kind: str, *, note: str, **counts: Any) -> str:
    """A data-affecting ANOMALY (0-of-N enriched, dropped sub-events, mass starvation): status=error,
    escalated. Emits ``OBSERV <scope>.anomaly status=error kind=<kind> <counts> — <note>``: the
    ``<scope>.anomaly`` token is the same greppable one the hand-built lines used. ``note`` is
    REQUIRED and must say what to do. Call it once per run/phase (a rollup), never per item: use
    observe_warn_counted for per-item signals. Never raises."""
    return observe_error(scope, "anomaly", note=note, kind=kind, **counts)


def observe_info(scope: str, event: str, *, note: str = "", **fields: Any) -> str:
    """Convenience: a routine, sanitised record (status=ok). Never raises."""
    return observe(scope, event, status="ok", note=note, **fields)


def error_site(e: BaseException) -> str:
    """Where ``e`` was raised and what it said - ``file.py:line func: message`` (bounded): a counted
    warning that names only the exception's type cannot be traced (2026-12-11: map vision answered,
    then ``TypeError`` with no clue where). Never raises."""
    try:
        tb = e.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        if tb is None:
            return str(e)[:120]
        code = tb.tb_frame.f_code
        place = f"{os.path.basename(code.co_filename)}:{tb.tb_lineno} {code.co_name}"
        return f"{place}: {str(e)[:120]}"[:200]
    except Exception:  # noqa: BLE001 - diagnostics must never fail the caller
        return type(e).__name__


def observe_warn(scope: str, event: str, *, note: str = "", **fields: Any) -> str:
    """Convenience: a degraded-but-recovered path (status=warn). Never raises."""
    return observe(scope, event, status="warn", note=note, **fields)


# --- Counted warnings: actionable, not noisy ------------------------------------------------------
# A condition that repeats per item (one bad paragraph list, one rate-limited lookup) must not emit
# one alert per occurrence: the 40th identical line carries no new information and buries the real
# ones. observe_warn_counted() warns on the FIRST occurrence of a key and every `every`-th after,
# with the running count, and logs the rest at DEBUG. Pair every call with an actionable `note`.
_counts: dict = {}
_COUNTS_MAX = (
    10_000  # distinct keys held; beyond it everything counts in one overflow bucket
)
_KEY_PART_MAX = 60  # untrusted key parts are truncated to this
_OVERFLOW_KEY = ("__overflow__",)
_counts_lock = threading.RLock()  # re-entrant: see _slack_lock


def observe_warn_counted(
    scope: str,
    event: str,
    *,
    key: tuple,
    note: str,
    every: int = 25,
    **fields: Any,
) -> int:
    """Count ``key``; emit observe_warn on count 1 and every ``every``-th. Returns the new count.
    ``note`` is REQUIRED: it must say what to do. ``count`` is reserved for the running count: a
    caller's own ``count=`` is renamed ``n=``. Never raises."""
    try:
        if (
            "count" in fields
        ):  # would collide with the running count and drop the warning
            fields["n"] = fields.pop("count")
        full = (scope, event) + tuple(str(k)[:_KEY_PART_MAX] for k in key)
        with _counts_lock:
            if full not in _counts and len(_counts) >= _COUNTS_MAX:
                full = (scope, event) + _OVERFLOW_KEY
            n = _counts.get(full, 0) + 1
            _counts[full] = n
        if n == 1 or n % every == 0:
            observe_warn(scope, event, note=note, count=n, **fields)
        else:
            logger.debug(
                "%s.%s key=%s count=%d (suppressed repeat)", scope, event, key, n
            )
        return n
    except Exception:  # noqa: BLE001 - the sink must never raise into the phase
        return 0


def observe_warn_every(
    scope: str, event: str, *, key: tuple, note: str, **fields: Any
) -> int:
    """observe_warn_counted that logs EVERY occurrence (each is also counted for the run summary)."""
    return observe_warn_counted(scope, event, key=key, note=note, every=1, **fields)


def bound_book_name(name: Optional[str], empty: str = "(all books)") -> str:
    """A book slug for a notice: masked, one line, at most 120 characters (the slug is validated
    at intake; a notice does not trust it)."""
    return mask_secrets(" ".join((name or empty).split()))[:120]


def reset_counted_warnings() -> None:
    """Forget all counted-warning state (tests / a new run)."""
    with _counts_lock:
        _counts.clear()


def counted_warning_totals(scope: str, event: str) -> dict:
    """{key-tuple: count} for one (scope, event): feeds end-of-phase rollups."""
    with _counts_lock:
        return {k[2:]: v for k, v in _counts.items() if k[0] == scope and k[1] == event}
