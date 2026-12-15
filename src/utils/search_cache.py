"""Cache for external search results (Wikipedia, Grokipedia, OpenSERP, Archive.org, LOC).

Stores both positive and negative results in DynamoDB (AWS) or local diskcache (local).
Prevents redundant HTTP calls across runs. TTL-based expiry for re-checking.
"""

import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from src.utils.clock import utc_today_iso

logger = logging.getLogger(__name__)

# Default TTL: 30 days for positive, 7 days for negative
POSITIVE_TTL_DAYS = 30
NEGATIVE_TTL_DAYS = 7

# Sentinel a fetcher returns to signal "transient failure, do NOT negative-cache" (distinct from a
# genuine miss, which IS negative-cached). See cache_result().
TRANSIENT = object()

_backend: dict = {}  # the one backend of this process, built once under the lock
_backend_lock = threading.Lock()


def _get_backend():
    """Get or create the cache backend (DynamoDB when ``aws.enabled``, else a local dir)."""
    with _backend_lock:
        if "b" not in _backend:
            from src.utils.config import load_config

            cfg = load_config()
            from src.utils.aws_clients import (
                aws_mode,
                cache_table_name,
                get_aws_region,
            )

            if aws_mode(cfg):
                _backend["b"] = _DynamoBackend(
                    table_name=cache_table_name(cfg), region=get_aws_region(cfg)
                )
            else:
                _backend["b"] = _LocalBackend(Path("cache/search_cache"))
        return _backend["b"]


def _reraise_stop(error: BaseException) -> None:
    """Re-raise a run STOP (``grok_models.GrokUnreachable`` and its ``ServiceUnreachable``: e.g.
    ``service_outage`` stopping the run after a DynamoDB outage). A broad ``except`` here must
    never swallow it, or the "a lasting outage defers the book" rule is defeated."""
    from src.utils.grok_models import GrokUnreachable

    if isinstance(error, GrokUnreachable):
        raise error


def _not_kept(what: str, source: str, error: str, note: str) -> None:
    """One counted warning per (what, source) when the cache could not keep something."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "search_cache", what, key=(source,), source=source, error=error, note=note
    )


def _make_key(source: str, query: str) -> str:
    """Create cache key from source and query. The FULL digest (security verdicts such as
    ``link_allowed_v1`` are keyed on attacker-chosen URLs: a 64-bit prefix is birthday-searchable)
    over a length-prefixed source, so ``("a:b", "c")`` and ``("a", "b:c")`` never collide.
    """
    h = hashlib.sha256(f"{len(source)}:{source}\0{query}".encode()).hexdigest()
    return f"search#{source}#{h}"


def _legacy_key(source: str, query: str) -> str:
    """The key entries were stored under before 2026-12-07 (64-bit prefix). Read only, so stored
    verdicts (OpenSERP answers, Nominatim, operator ``link_allowed_v1`` overrides) are not lost
    and paid for again; they expire under their own TTL. Never written."""
    h = hashlib.sha256(f"{source}:{query}".encode()).hexdigest()[:16]
    return f"search#{source}#{h}"


def get_cached(source: str, query: str) -> Optional[str]:
    """Get cached search result. Returns content string, "NOT_FOUND" for negative cache, or None if not cached."""
    backend = _get_backend()
    found = backend.get(_make_key(source, query))
    return found if found is not None else backend.get(_legacy_key(source, query))


def cache_result(
    source: str,
    query: str,
    result,
    negative_days: Optional[float] = None,
    positive_days: Optional[float] = None,
) -> None:  # result: str | None | TRANSIENT
    """Cache a search result.

    - a truthy string -> positive cache (POSITIVE_TTL_DAYS)
    - None / "" -> NEGATIVE cache ("NOT_FOUND", NEGATIVE_TTL_DAYS) — a genuine miss
    - ``TRANSIENT`` -> DO NOT CACHE. A transient failure (timeout / 5xx / 429 / network
      exception) must NOT be negative-cached, else a one-off outage suppresses a genuinely-available
      resource for NEGATIVE_TTL_DAYS. Callers pass TRANSIENT when the fetch errored vs. truly missed.
    """
    if result is TRANSIENT:
        return  # never persist a transient failure as a negative
    backend = _get_backend()
    key = _make_key(source, query)
    if result:
        days = POSITIVE_TTL_DAYS if positive_days is None else positive_days
        backend.put(key, result, ttl_days=days)
    else:
        backend.put(
            key,
            "NOT_FOUND",
            ttl_days=NEGATIVE_TTL_DAYS if negative_days is None else negative_days,
        )


ANSWER_TTL_DAYS = (
    90  # the re-search window for a source's answer, empty or not (config)
)


MAX_ANSWER_CHARS = 300_000  # under DynamoDB's 400 KB item limit
SCRAPED_TTL_DAYS = 14  # an empty answer from a scraped search engine (OpenSERP)
METADATA_TTL_DAYS = 7  # a record that may still be gaining files (archive.org metadata)


def _window(key: str, default: float, config: Optional[dict]) -> float:
    try:
        if config is None:
            from src.utils.config import load_config

            config = load_config()
        days = float(
            ((config or {}).get("supplemental_material") or {}).get(key, default)
        )
        return days if days > 0 else default
    except Exception:  # noqa: BLE001 - the default window
        return default


def answer_ttl_days(config: Optional[dict] = None) -> float:
    """``supplemental_material.search_cache_days`` (default 90): how long a source's answer -
    INCLUDING an empty one - is reused before that source is asked again (owner 2026-11-20:
    record empty answers so archive.org and Gutenberg are not asked the same thing every run).
    """
    return _window("search_cache_days", ANSWER_TTL_DAYS, config)


def scraped_ttl_days(config: Optional[dict] = None) -> float:
    """``supplemental_material.openserp_cache_days`` (default 14): the shorter window for an
    answer from a scraped search engine - a rate-limited or captcha'd engine can return 200 with
    nothing, which must not hide a book for 90 days."""
    return _window("openserp_cache_days", SCRAPED_TTL_DAYS, config)


def bump_counter(
    namespace: str, ident: str, ttl_days: float, once_per_day: bool = False
) -> int:
    """Count one more occurrence of ``ident`` in the shared cache (it survives tasks and runs;
    the record schemas have no room for it). ``once_per_day``: at most one count per UTC day (a
    redelivered message or a retry loop is not "another run"). Returns the count, or 0 if it
    cannot be kept (callers then behave as before)."""

    try:
        return _get_backend().bump(
            _make_key(f"counter#{namespace}", ident),
            ttl_days,
            once_per_day,
            utc_today_iso(),
        )
    except Exception as e:  # noqa: BLE001 - not counted
        _reraise_stop(e)
        _not_kept(
            "counter_failed",
            namespace,
            type(e).__name__,
            "A run counter could not be kept, so this run is not counted (the caller goes on "
            "as if it were the first). Check the cache table / local cache dir",
        )
        return 0


def cached_answer(
    source: str,
    query: str,
    fetch: Callable[[], Any],
    ttl_days: Optional[float] = None,
) -> Any:
    """``fetch()``'s answer to ``query`` at ``source``, asked at most once per window (see
    ``answer_ttl_days``) across runs and tasks - an EMPTY answer (no candidates, not found) is
    recorded too, so the source is not asked the same thing again. An answer given while a
    service was down (``service_outage`` saw a failure during ``fetch``) is NOT recorded: it is
    asked again next run. The answer must be JSON-serializable (tuples come back as lists).

    Contract for ``fetch``: an empty answer is recorded as "the source has nothing", so a fetcher
    that hit an error must NOT return empty quietly. It reports the failure with
    ``service_outage.failed`` / ``dynamodb_failed`` (the answer is then not recorded) or returns
    ``TRANSIENT`` (the caller gets ``None``; nothing is recorded).
    """
    from src.utils import service_outage

    key = _make_key(f"answer#{source}", query)
    held = _read_answer(source, query)
    if held is not _MISS:
        return held  # a recorded empty answer (None) is a hit too
    with service_outage.watch() as outages:
        answer = fetch()
    if answer is TRANSIENT:
        return None  # the fetcher says it errored: not an answer, asked again next run
    if outages:
        return answer  # an outage is never recorded as an answer
    try:
        body = json.dumps(answer)
        if len(body) > MAX_ANSWER_CHARS:
            # too big to keep (never cut: half a JSON is no answer)
            _not_kept(
                "answer_too_big",
                source,
                f"{len(body)}_chars",
                f"An answer over {MAX_ANSWER_CHARS} characters is not cached, so this source "
                "is asked again every run. Make the caller keep only what it needs",
            )
            return answer
        _get_backend().put(
            key,
            body,
            ttl_days=answer_ttl_days() if ttl_days is None else ttl_days,
        )
    except Exception as e:  # noqa: BLE001 - not recorded: asked again next time
        _reraise_stop(e)
        _not_kept(
            "answer_not_recorded",
            source,
            type(e).__name__,
            "An answer could not be cached, so this source is asked again next run. A "
            "TypeError means the caller returned something that is not JSON; otherwise check "
            "the cache table",
        )
    return answer


_MISS = object()  # no recorded answer (a recorded empty one may be None)


def _read_answer(source: str, query: str) -> Any:
    """The recorded answer (parsed, None included), or ``_MISS`` when there is none or it cannot
    be read (said). Nothing is asked."""
    try:
        raw = _get_backend().get(_make_key(f"answer#{source}", query))
        return _MISS if raw is None else json.loads(raw)
    except (
        Exception
    ) as e:  # noqa: BLE001 - unknown or not ours: the caller asks the source
        _reraise_stop(e)
        _not_kept(
            "answer_unreadable",
            source,
            type(e).__name__,
            "A cached answer could not be read, so the source is asked again (paid for a paid "
            "source). Check the cache table; delete the entry if it is not JSON",
        )
        return _MISS


def peek_answer(source: str, query: str) -> Any:
    """The cached answer to ``query`` at ``source`` (parsed), or None when there is none or it
    cannot be read (said). Nothing is asked."""
    held = _read_answer(source, query)
    return None if held is _MISS else held


def has_answer(source: str, query: str) -> bool:
    """Whether ``cached_answer`` holds an answer to ``query`` at ``source`` now (nothing is asked)."""
    try:
        return _get_backend().get(_make_key(f"answer#{source}", query)) is not None
    except Exception as e:  # noqa: BLE001 - unknown: treated as not held
        _reraise_stop(e)
        return False


class _DynamoBackend:
    def __init__(self, table_name: str, region: Optional[str] = None):
        from src.utils.aws_clients import get_dynamo_table

        self._table = get_dynamo_table(table_name, region=region)

    def get(self, key: str) -> Optional[str]:
        from src.utils import service_outage

        try:
            resp = self._table.get_item(Key={"cache_key": key})
            service_outage.ok("dynamodb")
            item = resp.get("Item")
            if not item:
                return None
            # Check TTL
            ttl = item.get("ttl", 0)
            if ttl and int(time.time()) > ttl:
                return None  # Expired
            return item.get("response", "")
        except (
            Exception
        ) as e:  # noqa: BLE001 - a miss: search again (and count the outage)
            service_outage.dynamodb_failed("search_cache_get", e)
            return None

    def put(self, key: str, value: str, ttl_days: float = 30) -> None:
        from src.utils import service_outage

        try:
            self._table.put_item(
                Item={
                    "cache_key": key,
                    "response": value,
                    "ttl": int(time.time() + ttl_days * 86400),
                }
            )
            service_outage.ok("dynamodb")
        except Exception as e:  # noqa: BLE001 - not cached: searched again next time
            service_outage.dynamodb_failed("search_cache_put", e)

    def _update(self, key: str, expr: str, cond: str, values: dict) -> Optional[int]:
        """One conditional ``update_item``: the new count, or None when the condition failed."""
        from src.utils.record_lock import condition_failed

        try:
            resp = self._table.update_item(
                Key={"cache_key": key},
                UpdateExpression=expr,
                ConditionExpression=cond,
                ExpressionAttributeNames={"#c": "count", "#d": "last_day", "#t": "ttl"},
                ExpressionAttributeValues=values,
                ReturnValues="UPDATED_NEW",
            )
        except Exception as e:  # noqa: BLE001
            if condition_failed(e):
                return None
            raise
        return int(resp["Attributes"]["count"])

    @staticmethod
    def _legacy_count(item: dict) -> tuple:
        """(count, day) of a counter written before the numeric attributes (``response`` =
        ``"<n>|<day>"``), else (0, "")."""
        count_s, _, day = str(item.get("response") or "").partition("|")
        try:
            return int(count_s), day
        except ValueError:
            return 0, ""

    def bump(self, key: str, ttl_days: float, once_per_day: bool, today: str) -> int:
        """Atomic counter in the numeric ``count`` + ``last_day`` attributes of the key's item.
        The common path is ONE conditional ``update_item ADD`` (live item, and for
        ``once_per_day`` not yet counted today: concurrent tasks never lose a count). When the
        condition fails the item is read once and either (a) it was already counted today and the
        stored count is returned, or (b) it is absent, expired, or a legacy ``"<n>|<day>"``
        counter, and a second conditional ``SET count = seed + 1`` starts it (seeded from the
        legacy count, so an old counter does not restart at 0). A DynamoDB failure is counted as
        an outage and raised (the caller reports it)."""
        from src.utils import service_outage

        now = int(time.time())
        values = {
            ":one": 1,
            ":today": today,
            ":ttl": int(now + ttl_days * 86400),
            ":now": now,
        }
        add_cond = "attribute_exists(#c) AND #t >= :now"
        if once_per_day:
            add_cond += " AND (attribute_not_exists(#d) OR #d <> :today)"
        try:
            count: Optional[int] = None
            for _ in range(
                3
            ):  # a lost race re-reads; contention beyond that is not expected
                count = self._update(
                    key, "ADD #c :one SET #d = :today, #t = :ttl", add_cond, values
                )
                if count is None:
                    count = self._start_or_current(
                        key, values, once_per_day, today, now
                    )
                if count is not None:
                    break
            if count is None:
                raise RuntimeError("search_cache counter update lost three races")
            service_outage.ok("dynamodb")
            return count
        except Exception as e:  # noqa: BLE001
            service_outage.dynamodb_failed("search_cache_bump", e)
            raise

    def _start_or_current(
        self, key: str, values: dict, once_per_day: bool, today: str, now: int
    ) -> Optional[int]:
        """The ADD condition failed: return the stored count (already counted today), start the
        counter (absent / expired / legacy, seeded), or None when another task changed the item
        meanwhile (the caller retries the ADD)."""
        item = self._table.get_item(Key={"cache_key": key}).get("Item") or {}
        live = int(item.get("ttl", 0) or 0) >= now
        seed, day = (0, "")
        if live and "count" in item:
            if not (once_per_day and item.get("last_day") == today):
                return None
            return int(item["count"])
        if live:
            seed, day = self._legacy_count(item)
            if once_per_day and day == today:
                return seed
        return self._update(
            key,
            "SET #c = :seed + :one, #d = :today, #t = :ttl",
            "attribute_not_exists(#c) OR #t < :now",
            {**values, ":seed": seed},
        )


_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_#.-]")


class _LocalBackend:
    """Local runs: one JSON file per key under ``cache_dir``."""

    def __init__(self, cache_dir: Path):
        self._dir = cache_dir
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        # the key carries the caller's source name: a "/" or ".." in it must not leave the dir.
        # A safe key keeps its name (existing local caches stay valid); a sanitized one gets a
        # hash of the raw key, so "a/b" and "a_b" never share a file
        safe = _UNSAFE_NAME.sub("_", key)
        if safe != key:
            safe += "-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        return self._dir / f"{safe}.json"

    def get(self, key: str) -> Optional[str]:
        f = self._path(key)
        if not f.exists():
            return None
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as e:
            _not_kept(
                "local_entry_unreadable",
                "local",
                type(e).__name__,
                f"A local cache file ({f.name}) is not readable JSON, so it counts as a miss "
                "(asked again). Delete it",
            )
            return None
        ttl = data.get("ttl", 0) if isinstance(data, dict) else None
        if not isinstance(ttl, (int, float)):
            return None  # not an entry this backend wrote: a miss
        if ttl and int(time.time()) > ttl:
            f.unlink(missing_ok=True)
            return None
        return data.get("response", "")

    def put(self, key: str, value: str, ttl_days: float = 30) -> None:
        import os
        import tempfile

        body = json.dumps(
            {"response": value, "ttl": int(time.time() + ttl_days * 86400)}
        )
        fd, tmp = tempfile.mkstemp(
            dir=self._dir, suffix=".tmp"
        )  # never a half-written entry
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, self._path(key))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def bump(self, key: str, ttl_days: float, once_per_day: bool, today: str) -> int:
        """Counter ``"<count>|<day>"`` read-modify-written under the entry's file lock (threads
        and processes), see ``_DynamoBackend.bump``."""
        from src.utils.file_lock import _exclusive

        with _exclusive(self._path(key)):
            count, last = 0, ""
            try:
                count_s, _, last = str(self.get(key) or "0|").partition("|")
                count = int(count_s)
            except ValueError:
                count, last = 0, ""
            if once_per_day and last == today:
                return count
            count += 1
            self.put(key, f"{count}|{today}", ttl_days=ttl_days)
            return count
