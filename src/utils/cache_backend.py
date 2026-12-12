"""Cache backend abstraction for diskcache and DynamoDB."""

import logging
import math
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


# DynamoDB's number range (outside it boto3 refuses the item, as it refuses a float)
_DYNAMO_MAX = 1e126
_DYNAMO_MIN = 1e-130


def _storable(value: float) -> bool:
    return math.isfinite(value) and (
        value == 0 or _DYNAMO_MIN <= abs(value) < _DYNAMO_MAX
    )


def _to_dynamo(value: Any) -> Any:
    """``value`` as DynamoDB stores it: every float (at any depth) as a ``Decimal``. boto3 refuses
    Python floats ("Float types are not supported"), so a cached Grok answer with a number in it -
    every map / image vision answer (confidence, coordinates) - was never stored, and was paid
    for again every run (2026-12-12). A number DynamoDB cannot hold (NaN, infinity, outside
    1e-130..1e126) is stored as null and said. Tuples become lists."""
    if isinstance(value, float):
        if _storable(value):
            return Decimal(str(value))
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "cache",
            "unstorable_number",
            key=(str(value)[:30],),
            note="a cached answer held a number DynamoDB cannot store (NaN, infinity or out of "
            "range); it was stored as null. Check the prompt / parser of the kind that answered",
            value=str(value)[:30],
        )
        return None
    if isinstance(value, dict):
        return {k: _to_dynamo(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_dynamo(v) for v in value]
    return value


def _from_dynamo(value: Any) -> Any:
    """``value`` with each ``Decimal`` DynamoDB returns as a Python number: an ``int`` when it has
    no fraction digits (``Decimal("3")``, ``Decimal("1E+2")``), else a ``float``. DynamoDB keeps no
    int/float distinction, so a float with no fraction (1.0) may read back as the int 1 (equal in
    value; JSON makes the same choice)."""
    if isinstance(value, Decimal):
        exponent = value.as_tuple().exponent  # "n" / "N" / "F": a NaN or infinity
        return (
            int(value) if isinstance(exponent, int) and exponent >= 0 else float(value)
        )
    if isinstance(value, dict):
        return {k: _from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_dynamo(v) for v in value]
    return value


@runtime_checkable
class CacheBackend(Protocol):
    """Protocol for API response caching.

    Supports dict-style access: backend[key], backend[key] = value, key in backend.
    Also supports sub-caches via get_sub_cache(name) for per-type/per-book routing.
    """

    def __getitem__(self, key: str) -> str: ...
    def __setitem__(self, key: str, value: str) -> None: ...
    def __contains__(self, key: str) -> bool: ...
    def pop(self, key: str, default: Any = None) -> Any: ...
    def clear(self) -> None: ...
    def get_sub_cache(self, name: str) -> "CacheBackend": ...


class DiskCacheBackend:
    """diskcache-backed cache (current default). Wraps diskcache.Cache with the CacheBackend interface."""

    def __init__(self, cache_dir: Path):
        try:
            from diskcache import Cache  # type: ignore[import-untyped]
        except (
            ImportError
        ) as e:  # the Lambda package has no diskcache (owner 2026-11-26)
            raise RuntimeError(
                "diskcache is not installed: in AWS the cache is DynamoDB - set CACHE_TABLE "
                "(src/utils/backends.create_cache_backend)"
            ) from e

        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._cache = Cache(str(self.cache_dir))

    def __getitem__(self, key: str) -> str:
        return self._cache[key]

    def __setitem__(self, key: str, value: str) -> None:
        self._cache[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self._cache

    def pop(self, key: str, default: Any = None) -> Any:
        return self._cache.pop(key, default)

    def clear(self) -> None:
        self._cache.clear()

    def get_sub_cache(self, name: str) -> "DiskCacheBackend":
        return DiskCacheBackend(self.cache_dir / name)


class DynamoCacheBackend:
    """DynamoDB-backed cache for serverless deployments."""

    def __init__(
        self,
        table_name: str,
        prefix: str = "",
        region: Optional[str] = None,
        ttl_days: int = 90,
    ):
        from src.utils.aws_clients import get_dynamo_table

        self.table_name = table_name
        self.prefix = prefix
        self.ttl_days = ttl_days
        # region None: the one region rule (config.get_aws_region)
        self._table = get_dynamo_table(table_name, region=region)
        self._local: dict = {}  # Preloaded cache entries
        self._preloaded = False

    def preload(self) -> int:
        """Scan all entries with this prefix into memory. Returns count loaded. Refilled IN PLACE:
        sub-caches share this dict (``get_sub_cache``), so a new dict would leave them stale.
        """
        self._local.clear()
        kwargs: dict = {
            "ProjectionExpression": "cache_key, #r",
            "ExpressionAttributeNames": {"#r": "response"},
        }
        if self.prefix:
            # "#" boundary, as clear(): prefix "a" must not load the sibling prefix "ab"
            kwargs["FilterExpression"] = "begins_with(cache_key, :prefix)"
            kwargs["ExpressionAttributeValues"] = {":prefix": self._pk("")}
        while True:
            resp = self._table.scan(**kwargs)
            for item in resp.get("Items", []):
                pk = item.get("cache_key", "")
                self._local[pk] = _from_dynamo(item.get("response", ""))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        self._preloaded = True
        return len(self._local)

    def _pk(self, key: str) -> str:
        return f"{self.prefix}#{key}" if self.prefix else key

    def __getitem__(self, key: str) -> str:
        pk = self._pk(key)
        if self._preloaded and pk in self._local:
            return self._local[pk]
        resp = self._table.get_item(Key={"cache_key": pk})
        item = resp.get("Item")
        if not item:
            raise KeyError(key)
        value = _from_dynamo(item["response"])
        self._local[pk] = value  # Cache for future reads
        return value

    def __setitem__(self, key: str, value: Any) -> None:
        pk = self._pk(key)
        stored = _to_dynamo(value)
        self._table.put_item(
            Item={
                "cache_key": pk,
                "response": stored,
                "created_at": int(time.time()),
                "ttl": int(time.time()) + (self.ttl_days * 86400),
            }
        )
        # what any process reads back (never the caller's own object): one shape everywhere
        self._local[pk] = _from_dynamo(stored)

    def __contains__(self, key: str) -> bool:
        pk = self._pk(key)
        # The preloaded snapshot is a WARM cache of entries that existed at init — it is
        # NOT authoritative for ABSENCE. Entries written AFTER preload (e.g. a separate
        # process's batch result populate, as in supplemental submit→retrieve) live in
        # Dynamo but not in this process's _local. A hit in _local short-circuits; a miss
        # MUST fall through to Dynamo (not return False), else a cross-process populate is
        # invisible and the cache "misses" despite the entry existing.
        if self._preloaded and pk in self._local:
            return True
        # Fetch full item so __getitem__ won't need a second read. NOTE: a miss is
        # deliberately NOT negative-memoized — a negative cache would re-introduce the
        # false-absence bug for entries written by another process after preload. The
        # call pattern is one membership check per key, so the extra get_item on a miss
        # is acceptable; revisit with a short-TTL negative cache only if a repeated-miss
        # hot loop is ever profiled.
        resp = self._table.get_item(Key={"cache_key": pk})
        item = resp.get("Item")
        if item and "response" in item:
            self._local[pk] = _from_dynamo(item["response"])
            return True
        return False

    def pop(self, key: str, default: Any = None) -> Any:
        """Remove ``key`` from DynamoDB AND this process's preloaded copy: an evicted answer (a
        mismatch, a truncation, a poisoned entry) that stayed in ``_local`` was served again by
        the next read, so "evict and re-ask" re-used the bad answer."""
        try:
            value = self[key]
        except KeyError:
            return default
        self._table.delete_item(Key={"cache_key": self._pk(key)})
        self._local.pop(self._pk(key), None)
        return value

    def clear(self) -> None:
        """Delete all items with this prefix. Use with caution."""
        scan_kwargs: dict = {}  # type: ignore[type-arg]
        if self.prefix:
            # "#" boundary: prefix "a" must not delete the sibling prefix "ab" (keys are
            # f"{prefix}#{key}", see _pk)
            scan_kwargs["FilterExpression"] = "begins_with(cache_key, :prefix)"
            scan_kwargs["ExpressionAttributeValues"] = {":prefix": self._pk("")}
        with self._table.batch_writer() as batch:
            while True:
                resp = self._table.scan(**scan_kwargs)
                for item in resp.get("Items", []):
                    batch.delete_item(Key={"cache_key": item["cache_key"]})
                if "LastEvaluatedKey" not in resp:
                    break
                scan_kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        prefix = self._pk("")  # "<prefix>#": the same boundary as the scan above
        for pk in [k for k in self._local if not self.prefix or k.startswith(prefix)]:
            del self._local[pk]

    def get_sub_cache(self, name: str) -> "DynamoCacheBackend":
        new_prefix = f"{self.prefix}/{name}" if self.prefix else name
        backend = DynamoCacheBackend.__new__(DynamoCacheBackend)
        backend.table_name = self.table_name
        backend.prefix = new_prefix
        backend.ttl_days = self.ttl_days
        backend._table = self._table
        backend._local = self._local  # Share parent's preloaded data
        backend._preloaded = self._preloaded
        return backend
