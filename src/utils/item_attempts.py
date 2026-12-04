"""Bounded retries for items that are "deferred, never dropped" but keep failing run after run.

A page Grok always refuses to translate, a sub-event too big to extract even alone, a map host that
is gone, a summarize that always errors: each would cost a Grok / web call on every run forever.
This is the ONE mechanism that stops that. After ``item_attempts.max_failed_runs`` (default 3)
FAILED RUNS an item is HELD: a needs-review record is written, ONE actionable alert is sent, and
the caller stops asking (``is_held``) until a person releases it (``release``) or the hold expires
by itself after ``item_attempts.hold_days`` (default 30): the item is then asked again with a
fresh count, so a person is not the only way out.

"A run" is the ``ITEM_ATTEMPTS_RUN_ID`` environment value (ecs_entrypoint sets a fresh one for every
phase run, inherited by the phase process); without it, one process is one run. The run id is
stored in the record (``last_run``), so the once-per-run rule holds across processes and tasks that
share a run id, and a long-lived worker counts again when its run id changes.

Cost: each item's record is read once per run (in-process cache), and ``record_success`` writes
nothing for an item that has no failure on record.

Accepted imprecision: the shared row is read-modify-write (the cache backend has no atomic
increment), so two tasks failing the same item at the same instant can lose one count. That only
delays a hold by one run; building a conditional-write layer for it is not worth the cost.

* ``record_failure(kind, key, reason, details=None) -> count``  a failed run counts ONCE per run
  per item (the retries inside one run do not add up). ``details`` (book / event / entity ...) is
  stored in the record and the needs-review marker so a report can find the item. Never raises: a
  storage error is a counted warning (the caller's own exception must survive).
* ``record_success(kind, key)``                   clears the count.
* ``is_held(kind, key) -> bool``                  True once the item reached the limit.
* ``release(kind, key)``                          the operator's release (also the CLI below).

A transient OUTAGE of a whole service (``service_outage``) is NOT an item failure: callers must not
record it. The state is durable across runs and tasks: it lives in the shared cache table
(``search_cache._get_backend``: DynamoDB in AWS, a local dir otherwise) under
``attempts#<kind>#<sha of key>``.

Release from a shell::

    python -m src.utils.item_attempts release <kind> <key>
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
from typing import Optional

import os
import re
import uuid
from datetime import datetime, timedelta, timezone

from src.utils.clock import utc_now_iso
from src.utils.observe import observe_error, observe_warn_counted
from src.utils.url_hygiene import redact_url, scrub

logger = logging.getLogger(__name__)

DEFAULT_MAX_FAILED_RUNS = 3
DEFAULT_HOLD_DAYS = 30
RECORD_TTL_DAYS = 365  # a record that is only counting failures expires after a year
RUN_ID_ENV = "ITEM_ATTEMPTS_RUN_ID"
MARKER_PREFIX = "needs-review/held-items/"
_KEY_MAX = 300  # the stored key text (the identity is the hash)
_REASON_MAX = 500
_DETAIL_MAX = 200

_PROCESS_RUN = uuid.uuid4().hex
_cache: dict = {}  # (kind, key) -> record read / written in this run
_cache_run: list = [""]  # the run id the cache belongs to
_counted_this_run: set = set()  # (kind, key) already counted in this run
_lock = threading.Lock()


def new_run_id() -> str:
    """A fresh run id (ecs_entrypoint exports it as ``ITEM_ATTEMPTS_RUN_ID`` per phase run)."""
    return uuid.uuid4().hex


def run_id_for(phase: str, book: str) -> str:
    """The run id of one book's phase work on one UTC day. A submit task and the retrieve rounds
    that follow it are ONE run (they share the id), so an item failing in each round counts once;
    "failed runs" then means failed days, the conservative reading."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"{phase}:{book or '-'}:{day}"


_URL_IN_TEXT = re.compile(r"https?://\S+")


def _safe_text(text: object, cap: int) -> str:
    """Untrusted text (an exception message, page or Grok text) for the shared record, the S3
    marker and the alert: control characters scrubbed, credential params in any URL redacted.
    """
    return _URL_IN_TEXT.sub(lambda m: redact_url(m.group(0)), scrub(str(text)))[:cap]


def _run_id() -> str:
    return os.environ.get(RUN_ID_ENV) or _PROCESS_RUN


def _sync_run() -> None:
    """Drop the in-process state when the run id changed (a long-lived worker's next run)."""
    run = _run_id()
    with _lock:
        if _cache_run[0] != run:
            _cache.clear()
            _counted_this_run.clear()
            _cache_run[0] = run


def max_failed_runs(config: Optional[dict] = None) -> int:
    """The limit, ``item_attempts.max_failed_runs`` in config (default 3; a bad value: default)."""
    try:
        if config is None:
            from src.utils.config import load_config

            config = load_config()
        raw = ((config or {}).get("item_attempts") or {}).get("max_failed_runs")
        if raw is None:
            return DEFAULT_MAX_FAILED_RUNS
        value = int(raw)
        return value if value > 0 else DEFAULT_MAX_FAILED_RUNS
    except (TypeError, ValueError, OSError, AttributeError):
        return DEFAULT_MAX_FAILED_RUNS


def hold_days(config: Optional[dict] = None) -> float:
    """How long a hold lasts, ``item_attempts.hold_days`` in config (default 30; bad: default)."""
    try:
        if config is None:
            from src.utils.config import load_config

            config = load_config()
        raw = ((config or {}).get("item_attempts") or {}).get("hold_days")
        if raw is None:
            return DEFAULT_HOLD_DAYS
        value = float(raw)
        return value if value > 0 else DEFAULT_HOLD_DAYS
    except (TypeError, ValueError, OSError, AttributeError):
        return DEFAULT_HOLD_DAYS


def _digest(key: str) -> str:
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:16]


def cache_key(kind: str, key: str) -> str:
    """The shared-table key of one item: ``attempts#<kind>#<sha of key>``."""
    return f"attempts#{kind}#{_digest(key)}"


def _read_backend(kind: str, key: str) -> dict:
    from src.utils.search_cache import _get_backend

    raw = _get_backend().get(cache_key(kind, key))
    if not raw:
        return {}
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError):
        observe_warn_counted(
            "item_attempts",
            "record_unreadable",
            key=(kind,),
            kind=kind,
            note="An attempts record is not valid JSON, so the item counts as never failed (asked "
            "again). Delete the attempts# entry for it in the cache table",
        )
        return {}
    return rec if isinstance(rec, dict) else {}


def _read(kind: str, key: str) -> dict:
    """The item's record, or {} (never stored / expired / unreadable). Read from the shared table
    ONCE per run, then served from the in-process cache."""
    _sync_run()
    slot = (kind, key)
    with _lock:
        if slot in _cache:
            return _cache[slot]
    rec = _read_backend(kind, key)
    with _lock:
        _cache[slot] = rec
    return rec


def _write(kind: str, key: str, rec: dict) -> None:
    from src.utils.search_cache import _get_backend

    ttl = hold_days() if rec.get("held") else RECORD_TTL_DAYS
    _get_backend().put(
        cache_key(kind, key), json.dumps(rec, sort_keys=True), ttl_days=ttl
    )
    _sync_run()
    with _lock:
        _cache[(kind, key)] = rec


def _count(rec: dict) -> int:
    try:
        return max(0, int(rec.get("count", 0)))
    except (TypeError, ValueError):
        return 0


def _hold_expired(rec: dict) -> bool:
    """True when a held record is older than ``hold_days`` (or has no readable ``last_at``)."""
    try:
        held_at = datetime.fromisoformat(
            str(rec.get("held_at") or rec.get("last_at")).replace("Z", "+00:00")
        )
    except ValueError:
        return True
    if held_at.tzinfo is None:
        held_at = held_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - held_at > timedelta(days=hold_days())


def is_held(kind: str, key: str) -> bool:
    """True when the item failed ``max_failed_runs`` runs and neither a person released it nor
    ``hold_days`` passed. An expired hold is released here (count 0, marker removed). Never raises:
    a storage error is a counted warning and the item is treated as not held (it is asked).
    """
    try:
        return _is_held(kind, key)
    except Exception as e:  # noqa: BLE001 - bookkeeping must not fail the item
        _storage_warning("is_held", kind, e)
        return False


def _is_held(kind: str, key: str) -> bool:
    rec = _read(kind, key)
    if not rec.get("held"):
        return False
    if not _hold_expired(rec):
        return True
    logger.info("item_attempts: hold of %s expired after %s days", kind, hold_days())
    release(kind, key)
    return False


def record_success(kind: str, key: str) -> None:
    """The item worked: its failure count restarts (a held item is only freed by ``release`` or
    expiry). Free when the item never failed: the record read is cached and nothing is written.
    """
    try:
        rec = _read(kind, key)
        if _count(rec) and not rec.get("held"):
            _write(kind, key, {**rec, "count": 0, "last_at": utc_now_iso()})
    except Exception as e:  # noqa: BLE001 - a bookkeeping error must not fail the item
        _storage_warning("record_success", kind, e)


def _storage_warning(op: str, kind: str, error: BaseException) -> None:
    observe_warn_counted(
        "item_attempts",
        "storage_error",
        key=(op, kind, type(error).__name__),
        kind=kind,
        op=op,
        error=scrub(error)[:_DETAIL_MAX],
        note="The attempts record could not be read or written, so this failure was not counted "
        "(the item is asked again next run). Check the cache table / local cache dir access",
    )


def _clean_details(details: Optional[dict]) -> dict:
    return {
        scrub(k)[:50]: _safe_text(v, _DETAIL_MAX) for k, v in (details or {}).items()
    }


def _first_this_run(kind: str, key: str) -> bool:
    _sync_run()
    with _lock:
        if (kind, key) in _counted_this_run:
            return False
        _counted_this_run.add((kind, key))
        return True


def record_failure(
    kind: str, key: str, reason: str, details: Optional[dict] = None
) -> int:
    """Count one FAILED RUN of the item (once per run, however often it retried) and return the
    count. At the limit the item is held: needs-review record + one alert. Never raises: a storage
    error is a counted warning and returns 0, so the caller's own exception is not replaced.
    """
    try:
        return _record_failure(kind, key, reason, details)
    except Exception as e:  # noqa: BLE001 - see docstring
        _storage_warning("record_failure", kind, e)
        return 0


def _record_failure(kind: str, key: str, reason: str, details: Optional[dict]) -> int:
    if is_held(kind, key):
        return _count(_read(kind, key))
    rec = _read(kind, key)
    count = _count(rec)
    if not _first_this_run(kind, key) or rec.get("last_run") == _run_id():
        return count
    now = utc_now_iso()
    count += 1
    rec = {
        "kind": kind,
        "key": _safe_text(key, _KEY_MAX),
        "reason": _safe_text(reason, _REASON_MAX),
        "details": _clean_details(details) or rec.get("details") or {},
        "count": count,
        "first_at": rec.get("first_at") or now,
        "last_at": now,
        "last_run": _run_id(),
        "held": False,
    }
    limit = max_failed_runs()
    if count >= limit:
        rec["held"] = True
        rec["held_at"] = now
    _write(kind, key, rec)
    if rec["held"]:
        _hold(kind, key, rec, limit)
    return count


def _marker_key(kind: str, key: str) -> str:
    return f"{MARKER_PREFIX}{kind}-{_digest(key)}.json"


def _hold(kind: str, key: str, rec: dict, limit: int) -> None:
    """The needs-review record (S3 marker, when a bucket is configured) and the ONE alert."""
    _write_marker(kind, key, rec)
    observe_error(
        "item_attempts",
        "held_for_review",
        note=f"{kind} item failed {rec['count']} runs (limit {limit}) and is NOT asked again for "
        f"{hold_days():g} days. Fix the cause (last reason: {rec['reason'][:200]}), then release "
        f"it: python -m src.utils.item_attempts release {kind} <key>, "
        f"or remove the cache-table row {cache_key(kind, key)}. "
        f"Details: {_marker_key(kind, key)}",
        kind=kind,
        item=scrub(key)[:_KEY_MAX],
        failed_runs=rec["count"],
    )


def _write_marker(kind: str, key: str, rec: dict) -> None:
    """The shared-storage trail: kind, key, details (book / event / entity), reason, counts."""
    try:
        from src.utils.aws_clients import s3_and_bucket

        s3, bucket = s3_and_bucket()
        if s3 is None:
            return  # a local run: the alert and the held record are the review trail
        body = {**rec, "disposition": "needs-review-held-item"}
        s3.put_object(
            Bucket=bucket,
            Key=_marker_key(kind, key),
            Body=json.dumps(body).encode("utf-8"),
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - the hold itself is already stored; say how to see it
        observe_warn_counted(
            "item_attempts",
            "marker_not_written",
            key=(kind, type(e).__name__),
            kind=kind,
            error=scrub(e)[:_DETAIL_MAX],
            note="The needs-review marker of a held item could not be written to S3 (the item "
            "IS held and alerted). Check S3 permissions for needs-review/held-items/",
        )


def release(kind: str, key: str) -> None:
    """The operator releases the item: count 0, not held, asked again on the next run."""
    _sync_run()
    with _lock:
        _counted_this_run.discard((kind, key))
        _cache.pop((kind, key), None)
    rec = _read_backend(kind, key)
    _write(
        kind,
        key,
        {
            **rec,
            "kind": kind,
            "key": scrub(key)[:_KEY_MAX],
            "count": 0,
            "held": False,
            "last_run": "",
        },
    )
    try:
        from src.utils.aws_clients import s3_and_bucket

        s3, bucket = s3_and_bucket()
        if s3 is not None:
            s3.delete_object(Bucket=bucket, Key=_marker_key(kind, key))
    except (
        Exception
    ) as e:  # noqa: BLE001 - the release itself worked; the stale marker is harmless
        logger.warning("item_attempts: marker of %s not removed: %s", kind, e)


def reset_run_state() -> None:
    """Forget this run's cache and counted items (tests / a new run in the same process)."""
    with _lock:
        _counted_this_run.clear()
        _cache.clear()
        _cache_run[0] = _run_id()


def _main(argv: list) -> int:
    if len(argv) != 3 or argv[0] != "release":
        print("usage: python -m src.utils.item_attempts release <kind> <key>")
        return 2
    release(argv[1], argv[2])
    print(f"released {argv[1]} {argv[2]}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main(sys.argv[1:]))
