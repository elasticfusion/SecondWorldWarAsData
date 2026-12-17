"""Grok API client with retry logic and caching."""

import contextlib
import contextvars
import json
import logging
import os
import re
import threading
import time as _time
from collections import Counter
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    NamedTuple,
    NoReturn,
    Optional,
    Tuple,
)

if TYPE_CHECKING:
    from src.utils.cache_backend import CacheBackend

import requests
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.utils import grok_models, request_identity
from src.utils.http_pool import get_session
from src.utils.observe import observe, observe_error, observe_warn, observe_warn_counted

# Context variable for per-book cache routing (thread/async safe)
current_book: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "current_book", default=None
)

load_dotenv()
logger = logging.getLogger(__name__)


class _Ask(NamedTuple):
    """One extract_json request as asked (its prompt already stamped)."""

    prompt: str
    system_prompt: Optional[str]
    temperature: float
    use_cache: bool
    cache_type: str
    cache_key: Optional[str]

    @property
    def args(self) -> Tuple[str, Optional[str], float, bool, str]:
        return (
            self.prompt,
            self.system_prompt,
            self.temperature,
            self.use_cache,
            self.cache_type,
        )


_WORKING_FOLDERS = frozenset({"_system"})


def _in_working_folder(chapter_file: Any) -> bool:
    """A file in an internal working folder (``_system``) - never a book's
    own folder. Named explicitly: a slug may itself start with ``_``."""
    try:
        return Path(chapter_file).parent.name in _WORKING_FOLDERS
    except TypeError:
        return False


def for_chapter_book(fn):
    """Run an extractor for a chapter file (its first argument, or ``event_file=``) with
    ``current_book`` = THAT file's book (``book_slug.chapter_file_book``) - named by the file being
    processed, not inherited from whatever the caller (or a worker thread) left in the context.
    """
    import functools

    @functools.wraps(fn)
    def run(*args, **kwargs):
        from src.ingestion.book_slug import chapter_file_book

        chapter_file = kwargs.get("event_file", args[0] if args else None)
        if _in_working_folder(chapter_file):
            # a caller's scratch copy (e.g. <root>/_system/): the CALLER's book
            return fn(*args, **kwargs)
        # set even when None: a file in no book's folder must not inherit another book
        token = current_book.set(chapter_file_book(chapter_file))
        try:
            return fn(*args, **kwargs)
        finally:
            current_book.reset(token)

    return run


# The first message of the chapter-entity requests (batch_parallel._build_source_block) starts with
# this: shared by a chapter's dates/places/groups/people requests, so it is the cacheable prefix.
SOURCE_TEXT_INTRO = "SOURCE TEXT."


def _cache_routing_header(messages: list) -> Dict[str, str]:
    """``x-grok-conv-id`` from a chapter-source first message (``SOURCE_TEXT_INTRO``): the
    requests sharing it reach the same xAI server, where it is cached (xAI recommends the header;
    without it a cache hit is left to chance). {} for any other request - a constant system prompt
    shared by thousands of lookups must not pin them all to one server."""
    import hashlib

    first = messages[0] if messages else {}
    if (
        not isinstance(first, dict)
        or first.get("role") != "system"
        or not str(first.get("content", "")).startswith(SOURCE_TEXT_INTRO)
    ):
        return {}
    digest = hashlib.sha256(str(first.get("content", "")).encode("utf-8")).hexdigest()
    return {"x-grok-conv-id": f"src-{digest[:32]}"}


_CACHE_MISS: Any = object()  # "not cached" (a cached value can be any object)

# unproven answers of one kind after which the warning escalates to an error (1539)
IDENTITY_UNPROVEN_ERROR_AT = 100

# most live (full-price) retries one results-envelope problem may cause (1217)
FORCED_RETRY_CAP = 100


@contextlib.contextmanager
def book_scope(book: Optional[str]):
    """Run the block with ``current_book`` = ``book`` (no change when ``book`` is empty). The
    explicit book of a call wins over an inherited (or, in a worker thread, lost) context.
    """
    if not book:
        yield
        return
    token = current_book.set(book)
    try:
        yield
    finally:
        current_book.reset(token)


def _cache_globally_disabled() -> bool:
    """Global Grok-cache kill-switch. When GROK_CACHE_DISABLED is truthy, ALL cache reads AND
    writes are suppressed pipeline-wide (every request hits the API fresh; nothing stale is
    served and nothing new is written). Reversible config, not code removal — default OFF
    preserves existing caching behavior. Mirrors the bio_enrichment_parallel kill-switch pattern.
    """
    return os.environ.get("GROK_CACHE_DISABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


class GrokAPIError(Exception):
    """Grok API error."""


class GrokTruncationError(GrokAPIError):
    """Response was truncated (hit max_tokens or context limit)."""


class GrokParseError(GrokAPIError):
    """The answer is not JSON and could not be repaired (prose, junk): a real answer that holds no
    data - not a transport failure to retry, and not a truncation to split for."""


class GrokNoJsonError(GrokParseError):
    """The answer holds no JSON at all (prose: "there are no casualties here"). Asking again
    pays for the same prose; a malformed JSON answer (GrokParseError) may parse when re-asked.
    """


def _starts_as_json(response: str) -> bool:
    return response.lstrip()[:1] in ("{", "[")


_FENCE = re.compile(r"```(?:json|JSON)?[ \t]*\n?(.*?)(?:```|\Z)", re.DOTALL)


def json_payload(text: str) -> str:
    """The JSON part of a model answer - the ONE rule for every reader (parse, the short / poisoned
    answer guards). Grok often wraps valid JSON: in a code fence, or behind prose
    ("**JSON Response:**", "**Answer:**"), which read as unparseable or "poisoned" and were evicted
    and re-asked (chapter 8 window test: 185 equipment answers lost, 299 re-asks).

    Order: the text as is when it parses (or starts as JSON - a cut-short answer stays whole for
    the truncation handling); else the first fenced block; else the first JSON value in the text
    (an object before a non-empty list); else everything from the first ``{``; else the text.
    """
    s = (text or "").strip()
    if not s:
        return s
    s = _strip_leading_zeros(s)
    if _parses(s) or _starts_as_json(s):
        return s  # valid, or cut short (the truncation handling needs it whole)
    fenced = _FENCE.search(s)
    if fenced:
        return fenced.group(1).strip()  # an empty block is an empty answer
    found = _first_json_value(s)
    if found is not None:
        return found
    # cut short behind prose: from its first "{" (never a "[": prose cites "[see note 1]")
    brace = s.find("{")
    return s[brace:] if brace >= 0 else s


def _parses(s: str) -> bool:
    try:
        json.loads(s)
        return True
    except (json.JSONDecodeError, ValueError):
        return False


def _cut_short(response: str, error: Exception) -> bool:
    """Whether a parse error is a TRUNCATION: the text ran out (the error is at its end) or a
    string was never closed - not malformed JSON in its middle."""
    msg = str(error)
    if "Unterminated string" in msg:
        return True
    pos = getattr(error, "pos", None)
    if "Expecting" not in msg or not isinstance(pos, int):
        return False
    return pos >= len(response.rstrip()) - 2


# an integer written with leading zeros where a JSON value starts ([052], : 007): invalid JSON
_ZERO_PADDED = re.compile(r"(?<=[\[,:])(\s*-?)0+(?=\d)")


def _strip_leading_zeros(s: str) -> str:
    """``s`` with zero-padded integers OUTSIDE strings written plainly (``[052]`` -> ``[52]``).
    The prompts show paragraphs as "Paragraph_052", and Grok echoes that padding into
    ``paragraph_numbers`` - invalid JSON ("Expecting ',' delimiter") read as a truncation, evicted
    and re-asked every batch round (chapter 8: two equipment windows, rounds 1-4, 2026-11-14).
    Quoted text is never touched."""
    if not re.search(r"[\[,:]\s*-?0\d", s):
        return s  # the common case: nothing padded (a padded digit in a string only costs a scan)
    out, pos, in_string, escaped = [], 0, False, False
    for i, ch in enumerate(s):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
                out.append(s[pos : i + 1])
                pos = i + 1
        elif ch == '"':
            out.append(_ZERO_PADDED.sub(r"\1", s[pos:i]))
            pos, in_string = i, True
    out.append(s[pos:] if in_string else _ZERO_PADDED.sub(r"\1", s[pos:]))
    return "".join(out)


def _first_json_value(s: str) -> Optional[str]:
    """The JSON value starting at the first ``{`` when it decodes completely, else a non-empty
    list that holds that ``{`` (or there is none) - as text. Any other ``[`` is not the answer: a
    list inside an outer value cut short, or a citation ("See [1]."), and taking it would read a
    truncated answer as complete."""
    decoder = json.JSONDecoder()
    brace, bracket = s.find("{"), s.find("[")
    # a "[" before the first "{" goes first (it may be the list holding it); then the "{"
    order = [bracket, brace] if 0 <= bracket < brace or brace < 0 else [brace]
    for i in (i for i in order if i >= 0):
        try:
            value, end = decoder.raw_decode(s, i)
        except (json.JSONDecodeError, ValueError):
            continue
        if _is_the_answer(value, i, end, brace):
            return s[i:end]
    return None


def _is_the_answer(value: Any, start: int, end: int, brace: int) -> bool:
    """An object; or a non-empty list that holds the text's first "{" (or there is none)."""
    if isinstance(value, dict):
        return True
    return (
        isinstance(value, list) and bool(value) and (brace < 0 or start < brace < end)
    )


def _parse_error(message: str, response: str) -> GrokParseError:
    cls = GrokParseError if _starts_as_json(response) else GrokNoJsonError
    return cls(message)


class GrokIdentityError(GrokAPIError):
    """The answer belongs to another request (src/utils/request_identity): never usable, and never
    to be read as an empty answer."""


def _effective_calls_per_minute(config: Dict[str, Any]) -> int:
    """Per-task Grok call budget, made cluster-wide-safe under concurrency (§5.2).

    Grok's rate limit is **account-wide**. With N task processes each running an
    independent per-process limiter, N × calls_per_minute would blow past the
    vendor cap. Since the vendor limit is a config input (no API to query it), the
    safe cluster-wide budget is the configured rate DIVIDED across the pool:

        per_task = calls_per_minute // effective_pool_size

    where effective_pool_size is the multi-doc pool ceiling when concurrency is on,
    else 1. At pool=1 (or multi_doc off) this returns the configured value
    unchanged — byte-identical to today's serial behavior (§15 migration).
    """
    base = int(config.get("api", {}).get("calls_per_minute", 30))
    multi = config.get("concurrency", {}).get("multi_doc", {})
    if not multi.get("enabled", False):
        return base
    # Divide by the pool ceiling (pool_max) — the worst case of concurrent tasks.
    # An env override lets the dispatcher inject the *current* adaptive pool size.
    pool = int(os.getenv("GROK_RATE_POOL_SIZE", "0")) or int(multi.get("pool_max", 1))
    pool = max(pool, 1)
    per_task = base // pool
    return max(per_task, 1)  # never drop below 1/min


class _RateLimiter:
    """Thread-safe token-bucket rate limiter.

    Enforces a minimum interval between API calls and backs off
    when 429 responses are received.
    """

    def __init__(self, calls_per_minute: int = 30):
        self._lock = threading.Lock()
        self._min_interval = 60.0 / max(calls_per_minute, 1)
        self._last_call = 0.0
        self._backoff_until = 0.0

    def wait(self) -> None:
        """Block until the next call is allowed."""
        with self._lock:
            now = _time.monotonic()
            earliest = max(self._last_call + self._min_interval, self._backoff_until)
            delay = earliest - now
            # Claim the slot before releasing lock
            self._last_call = max(now, earliest)
        if delay > 0:
            logger.debug("Rate limiter: waiting %.1fs", delay)
            _time.sleep(delay)

    def backoff(self, seconds: float) -> None:
        """Set a backoff period after a 429 response."""
        with self._lock:
            self._backoff_until = _time.monotonic() + seconds
            logger.info("Rate limiter: backing off %.0fs after 429", seconds)


def _retry_after_seconds(headers: Any, default: int = 60) -> int:
    """A 429's Retry-After in seconds: a number or an HTTP date (RFC 9110); ``default`` when it
    is absent or unreadable (an HTTP date made ``int()`` raise and lose the 429 handling).
    """
    import email.utils

    value = str((headers or {}).get("Retry-After") or "").strip()
    if value.isdigit():
        return int(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return default
    import datetime as _dt

    if when.tzinfo is None:  # "-0000" parses naive: it means UTC (RFC 5322)
        when = when.replace(tzinfo=_dt.timezone.utc)
    now = _dt.datetime.now(_dt.timezone.utc)
    return max(0, int((when - now).total_seconds()))


def _parse_cached_json(raw: Any) -> Any:
    """A cached answer as JSON (a dict as stored, or the JSON in its text), None if it is none."""
    if isinstance(raw, dict):
        return dict(raw)
    try:
        return json.loads(json_payload(str(raw)))
    except (TypeError, ValueError):
        return None


def _identity_fields(bid: str, rid: str) -> Dict[str, str]:
    """The identity fields an answer carries: BookID (when the request has a book) + RequestID."""
    return {"BookID": bid, "RequestID": rid} if bid else {"RequestID": rid}


# A vision message's image counts as this many characters (~1500 tokens) in the credit estimate; its
# base64 data URL (megabytes) is not text and is never counted or logged as such.
_IMAGE_CHARS = 6000


def _message_text(message: Dict[str, Any]) -> str:
    """The text of a chat message: a string, or the text parts of a vision message."""
    content = message.get("content", "")
    if isinstance(content, list):
        return " ".join(
            str(p.get("text", "")) for p in content if p.get("type") == "text"
        )
    return str(content)


def _message_images(message: Dict[str, Any]) -> int:
    content = message.get("content", "")
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if p.get("type") == "image_url")


class BatchModeCollecting(Exception):
    """Raised in batch mode when a request is queued instead of sent."""


# How many times a part refused by xAI's upload as too large (HTTP 413) is cut in two before the
# run gives up: 4 cuts = a sixteenth of the file, far below any size xAI has accepted.
MAX_UPLOAD_RESPLITS = 4


def _part_batch_name(name: str, part: int, parts: int) -> str:
    """The name of part ``part`` of ``parts`` of a split round: a ``-p<k>of<n>`` suffix after the
    caller's ``-r<round>-<k>reqs`` tail (kept whole: a resumed task reads the round from it), the
    whole name within xAI's 128 characters."""
    suffix = f"-p{part}of{parts}"
    m = re.search(r"-r\d+-\d+reqs$", name)
    head, tail = (name[: m.start()], name[m.start() :]) if m else (name, "")
    return head[: 128 - len(tail) - len(suffix)] + tail + suffix


def _save_metrics(metrics: Any) -> None:
    """Persist batch metrics to local JSON and optionally DynamoDB."""
    import time as _t

    # Save locally
    metrics_dir = Path("output/metrics")
    metrics_dir.mkdir(parents=True, exist_ok=True)
    filename = f"batch_{metrics.batch_id}_{int(_t.time())}.json"
    with open(metrics_dir / filename, "w", encoding="utf-8") as f:
        json.dump(metrics.to_dict(), f, indent=2, default=str)
    logger.info("Saved metrics to %s", metrics_dir / filename)

    # Save to DynamoDB if available
    try:
        from src.utils.config import load_config

        cfg = load_config()
        from src.utils.aws_clients import cache_table_or_none

        table = cache_table_or_none(cfg)  # the one AWS-mode rule, name and region
        if table is not None:
            table.put_item(
                Item={
                    "cache_key": f"metrics#{metrics.batch_id}",
                    "response": json.dumps(metrics.to_dict(), default=str),
                    "created_at": int(_t.time()),
                    "ttl": int(_t.time()) + 90 * 86400,
                }
            )
            logger.info("Saved metrics to DynamoDB: metrics#%s", metrics.batch_id)
    except (
        Exception
    ) as e:  # noqa: BLE001 - metrics are kept on disk too; never fail a batch
        observe_warn(
            "batch",
            "metrics_not_saved",
            batch=metrics.batch_id,
            error=type(e).__name__,
            note="The batch's metrics are on local disk only (output/metrics); the poller and "
            "batch reports will not see them. Check DynamoDB access to the cache table",
        )


class GrokClient:
    """Client for Grok API with caching and retry logic."""

    def _preload_cache(self) -> None:
        """Load every cache entry in one scan (an ECS task; a backend without ``preload`` is
        read item by item). A failed preload costs DynamoDB reads, never a Grok call: said.
        """
        preload = getattr(self._cache_backend, "preload", None)
        if preload is None:
            return
        try:
            n = preload()
        except Exception as e:  # noqa: BLE001 - read item by item instead
            observe_warn(
                "grok",
                "cache_preload_failed",
                error=type(e).__name__,
                note="The Grok cache was not preloaded, so each answer is read from DynamoDB "
                "one by one (slower, no extra Grok spend). Check DynamoDB access to the cache "
                "table",
            )
            return
        if n:
            logger.info("Preloaded %d cache entries", n)

    def __init__(
        self,
        cache_dir: "Path | CacheBackend",
        api_key: Optional[str] = None,
        batch_mode: bool = False,
    ):
        """Initialize Grok client.

        Args:
            cache_dir: Path for DiskCacheBackend (backwards-compatible) or a CacheBackend instance.
            api_key: Grok API key (falls back to GROK_API_KEY env var).
            batch_mode: If True, collect requests for xAI Batch API.
        """
        from src.utils.cache_backend import CacheBackend as _CB

        self.cache_dir: Optional[Path] = None
        self._cache_backend: _CB

        if isinstance(cache_dir, Path):
            # One cache rule (src/utils/backends.create_cache_backend): DynamoDB in AWS (aws.enabled,
            # or CACHE_TABLE in a Lambda), disk locally. cache_dir is kept for batch JSONL writes.
            from src.utils.backends import create_cache_backend
            from src.utils.config import load_config

            cfg = load_config()
            self.cache_dir = cache_dir
            self._cache_backend = create_cache_backend(cfg, cache_dir)
            if cfg.get("aws", {}).get("enabled"):
                # an ECS task: preload all cache entries (one scan vs 1600+ gets); a Lambda reads
                # item by item (a whole-table scan would not fit its budget)
                self._preload_cache()
        else:
            self._cache_backend = cache_dir  # type: ignore[assignment]
        self.api_key: str = api_key or os.getenv("GROK_API_KEY") or ""
        if not self.api_key:
            raise ValueError("GROK_API_KEY not found in environment")

        # Load config
        from src.utils.config import load_config

        config = load_config()
        self._config = config
        self.base_url = chat_url(config)
        require_https(self.base_url, "chat calls")  # the key goes in the header
        self.model = grok_models.default_model(config)
        self._model_map = (
            config.get("api", {}).get("grok", {}).get("model_map", {}) or {}
        )
        self.caches: Dict[str, Any] = {}  # Cache per extraction type
        # Guards shared cache STATE (self.caches sub-cache creation + the _cache_hits/_cache_misses
        # counters) against the asyncio + ThreadPoolExecutor concurrency in batch_parallel: a
        # sub-cache could be created twice (last writer wins -> a dropped backend) and counter
        # increments could be lost. Scoped to the fast state mutations only — NOT the API call.
        self._cache_lock = threading.Lock()
        # (cache_type, cache_key) -> Event: one live request per key at a time (single_flight)
        self._in_flight: Dict[Tuple[str, str], threading.Event] = {}
        self._flight_shared = (
            0  # waiters answered by another thread's identical request
        )
        self._flight_retried = (
            0  # waiters that asked themselves (the first request failed)
        )
        self.timeout = 600.0  # 10 minutes for large chapters
        self.debug_msg_chars = config.get("logging", {}).get(
            "debug_message_preview_chars", 500
        )
        self.debug_resp_chars = config.get("logging", {}).get(
            "debug_response_preview_chars", 500
        )

        # API cache types for entity extraction
        self.CACHE_TYPES = [
            "events",
            "dates",
            "places",
            "people",
            "peoplegroups",
            "weather",
            "supplemental",
        ]

        # Book-specific cache types (prompt includes chapter text)
        self.BOOK_CACHE_TYPES = {
            "events",
            "weather",
            "equipment",
            "logistics",
            "casualties",
            "supplemental",
            "supplemental_search",
            "supplemental_advanced",
            "equipment_enrichment_pin",
        }

        # Rate limiter — shared across all threads. Under multi-doc concurrency
        # the per-task budget is the account-wide rate divided across the pool
        # (§5.2), so N parallel tasks collectively stay under Grok's cap.
        calls_per_minute = _effective_calls_per_minute(config)
        self._rate_limiter = _RateLimiter(calls_per_minute)

        # Cache keys a batch-mode identity mismatch already evicted + re-queued (a second one raises)
        self._identity_reasked: set = set()
        # Cache keys of schema-invalid structured answers already evicted for ONE re-ask, and
        # those already alerted on (a deterministically wrong prompt/schema must not pay every round)
        self._structured_reasked: set = set()
        self._structured_alerted: set = set()

        # Cache stats
        self._cache_hits = 0
        self._cache_misses = 0

        # JSON quality stats
        self._json_clean = 0  # parsed without any repair
        self._json_markdown_stripped = 0  # had ```json wrapper
        self._json_repaired = 0  # needed escape/backslash repair
        self._json_truncated = 0  # response was truncated
        self._json_failed = 0  # all repair attempts failed

        # Batch mode — collect requests instead of sending them
        self.batch_mode = batch_mode
        self._batch_collector = None
        # requests over the xAI batch file limit by themselves: never queued again this process
        # (set aside, alerted), so a round of only such requests cannot loop or pay live
        self._oversized_ids: set = set()
        # requests in a batch this process submitted and did not wait for (``fire_batch``): their
        # answers come back through the poller, so they are never queued (paid) a second time
        self._awaiting_ids: set = set()
        self._awaiting_asked = 0
        self._batch_meta: Dict[str, str] = {}
        if batch_mode:
            from src.utils.batch_api import BatchCollector

            self._batch_collector = BatchCollector()

    _stats_lock = (
        threading.Lock()
    )  # class-wide: counters are touched for an instant only

    def _bump(self, counter: str) -> None:
        """Count one event on a stats counter (workers run concurrently: ``+=`` alone loses
        increments)."""
        with GrokClient._stats_lock:
            setattr(self, counter, getattr(self, counter) + 1)

    def _get_cache(self, cache_type: str = "default") -> "CacheBackend":
        """Get or create cache for specific type.

        Book-specific types route to books/{book_name}/{cache_type}/
        when current_book context var is set. Global types always use {cache_type}/.
        """
        book_name = current_book.get()
        if book_name and cache_type in self.BOOK_CACHE_TYPES:
            cache_key = f"books/{book_name}/{cache_type}"
        else:
            cache_key = cache_type

        if cache_key not in self.caches:
            # Lock the create-if-absent so concurrent workers don't each build a sub-cache and
            # clobber one another (last writer wins -> a live backend silently dropped).
            with self._cache_lock:
                if cache_key not in self.caches:
                    self.caches[cache_key] = self._cache_backend.get_sub_cache(
                        cache_key
                    )
        return self.caches[cache_key]

    def _get_model(self, cache_type: str = "default") -> str:
        """Get model for a given task type. Falls back to default model."""
        return self._model_map.get(cache_type, self.model)

    def log_cache_stats(self) -> None:
        """Log cache hit/miss summary at INFO level."""
        total = self._cache_hits + self._cache_misses
        if total == 0:
            return
        rate = self._cache_hits / total * 100
        logger.info(
            "Cache stats: %d hits, %d misses, %.1f%% hit rate",
            self._cache_hits,
            self._cache_misses,
            rate,
        )
        # identical concurrent requests answered by one call (single_flight); a waiter whose
        # first request failed asked itself (asked_itself) - both are counted, never alerted
        observe(
            "grok",
            "single_flight",
            status="ok",
            shared=getattr(self, "_flight_shared", 0),
            asked_itself=getattr(self, "_flight_retried", 0),
        )
        json_total = (
            self._json_clean
            + self._json_markdown_stripped
            + self._json_repaired
            + self._json_truncated
            + self._json_failed
        )
        if json_total > 0:
            logger.info(
                "JSON quality: %d clean (%.0f%%), %d markdown-stripped, "
                "%d repaired, %d truncated, %d failed",
                self._json_clean,
                self._json_clean / json_total * 100,
                self._json_markdown_stripped,
                self._json_repaired,
                self._json_truncated,
                self._json_failed,
            )

    def _make_cache_key(
        self, prompt: str, temperature: float, model: str = "", system_prompt: str = ""
    ) -> str:
        """Create cache key from prompt, system prompt, and parameters."""
        import hashlib

        content = f"{system_prompt}:{prompt}:{temperature}:{model or self.model}"
        return hashlib.sha256(content.encode()).hexdigest()

    def _observe_cache_key(
        self,
        event: str,
        cache_type: str,
        cache_key: str,
        model: str,
        temperature: float,
        system_prompt: str,
        prompt: str,
    ) -> None:
        """OBSERV traceability: log the cache key + a fingerprint of EACH key input, so a
        submit-time key (`event=submit`) and a re-run lookup key (`event=lookup`) for the
        same logical request can be diffed to pinpoint which input diverged (prompt / model
        / system_prompt / temperature). Logs lengths + short sha of each input, never the
        content. Fail-safe (never raises)."""
        try:
            import hashlib as _h

            def _fp(s: str) -> str:
                return f"{len(s)}:{_h.sha256(s.encode()).hexdigest()[:8]}"

            observe(
                "cachekey",
                event,
                status="ok",
                type=cache_type,
                key=cache_key[:16],
                model=model or self.model,
                temp=temperature,
                sys=_fp(system_prompt),
                prompt=_fp(prompt),
            )
        except Exception:  # noqa: BLE001 - traceability must never break a call
            logger.debug("cache-key trace line failed", exc_info=True)

    def cache_key_for(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        cache_type: str = "default",
        temperature: float = 0.1,
        book: Optional[str] = None,
    ) -> str:
        """The key ``extract_json``/``chat_completion`` store this request's answer under: prompt
        (with its identity block, for a book-bound kind), system prompt, temperature and the cache
        type's model. The one way to name an entry to evict or replace."""
        if cache_type in request_identity.REQUEST_BOUND:
            # a request-only kind keeps the key of the UNSTAMPED request (see extract_json), so
            # answers cached before it carried an identity are still hits
            return self._make_cache_key(
                prompt, temperature, self._get_model(cache_type), system_prompt or ""
            )
        prompt = self._identity(prompt, system_prompt, cache_type, book)[0]
        return self._make_cache_key(
            prompt, temperature, self._get_model(cache_type), system_prompt or ""
        )

    @staticmethod
    def _identity(
        prompt: str,
        system_prompt: Optional[str],
        cache_type: str,
        book: Optional[str],
        basis: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        """(the prompt as asked, BookID, RequestID) - the prompt is stamped for a book-bound kind
        (``request_identity``; a request-only kind carries just its RequestID, BookID ""); otherwise
        returned unchanged with empty ids."""
        book = book or current_book.get()
        if book and request_identity.is_bound(cache_type, book):
            return request_identity.stamp(
                prompt, system_prompt, cache_type, book, basis
            )
        if request_identity.is_request_bound(
            cache_type
        ):  # no single book: RequestID only
            return request_identity.stamp(
                prompt, system_prompt, cache_type, None, basis
            )
        return prompt, "", ""

    def _stored_identity(
        self,
        prompt: str,
        system_prompt: Optional[str],
        cache_type: str,
        temperature: float,
        cache_key: Optional[str],
    ) -> Tuple[str, str, str]:
        """(cache key, BookID, RequestID) ``extract_json`` uses for this request (in the current
        book scope). The ONE derivation for the readers/writers of a stored answer."""
        if cache_key is None and cache_type in request_identity.REQUEST_BOUND:
            # the key (and so the RequestID) extract_json gives a request-only kind
            cache_key = self.cache_key_for(
                prompt, system_prompt, cache_type, temperature
            )
        _, bid, rid = self._identity(prompt, system_prompt, cache_type, None, cache_key)
        key = cache_key or self.cache_key_for(
            prompt, system_prompt, cache_type, temperature
        )
        return key, bid, rid

    def answer_was_proven(
        self,
        prompt: str,
        system_prompt: Optional[str],
        cache_type: str,
        temperature: float = 0.1,
        book: Optional[str] = None,
    ) -> bool:
        """Whether the cached answer to this request ECHOED its own identity (``ok``), as opposed
        to one accepted without proof or none cached. Read only; nothing is asked."""
        with book_scope(book):
            key, bid, rid = self._stored_identity(
                prompt, system_prompt, cache_type, temperature, None
            )
            try:
                raw = self._get_cache(cache_type)[key]
            except KeyError:
                return False
        body = _parse_cached_json(raw)
        return bool(rid) and request_identity.verify(body, bid, rid)[1] == "ok"

    def store_json_answer(
        self,
        prompt: str,
        system_prompt: Optional[str],
        cache_type: str,
        answer: Dict[str, Any],
        temperature: float = 0.1,
        book: Optional[str] = None,
        cache_key: Optional[str] = None,
        proven: bool = False,
    ) -> None:
        """Cache ``answer`` as THE answer to ``prompt`` (under ``cache_key`` when the request has a
        stable key override) (e.g. an answer obtained by a re-ask, kept for the original
        request), with the original request's identity: STAMPED only when ``proven`` (the re-ask's
        own answer echoed its identity: ``answer_was_proven``), else MARKED unproven
        (``_restamp``). Respects the cache kill-switch."""
        if _cache_globally_disabled():
            return
        with book_scope(book):
            key, bid, rid = self._stored_identity(
                prompt, system_prompt, cache_type, temperature, cache_key
            )
            body: Any = answer
            if rid and isinstance(answer, dict):
                body = self._restamp(answer, bid, rid, proven)
            self._get_cache(cache_type)[key] = json.dumps(body, ensure_ascii=False)

    @staticmethod
    def _restamp(
        answer: Dict[str, Any], bid: str, rid: str, proven: bool
    ) -> Dict[str, Any]:
        """``answer`` re-keyed to the request ``rid``: stamped with its identity when the answer
        was ``proven`` for the request it was asked as (the re-ask is the original plus
        feedback, so the proof carries over), else MARKED unproven - never stamped as if it had
        echoed. Any identity fields it carries are dropped first (they name another request).
        """
        body = {
            k: v for k, v in answer.items() if k not in request_identity.IDENTITY_FIELDS
        }
        if proven:
            return {**body, **_identity_fields(bid, rid)}
        return request_identity.mark_unproven(body, rid)

    def evict_completion(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        cache_type: str = "default",
        temperature: float = 0.1,
    ) -> bool:
        """Drop the cached ``chat_completion`` answer to exactly this request (same key as
        ``chat_completion`` computes: the prompt as given, no identity block), so the next ask
        is live. For a caller whose cached reply could not be parsed (task 1.2f: an unusable
        answer is never kept as THE answer). Returns True if one was removed."""
        key = self._make_cache_key(
            prompt, temperature, self._get_model(cache_type), system_prompt or ""
        )
        return self._get_cache(cache_type).pop(key, None) is not None

    def clear_cache_entry(
        self,
        prompt: str,
        cache_type: str = "default",
        temperature: float = 0.1,
        system_prompt: Optional[str] = None,
        book: Optional[str] = None,
    ) -> bool:
        """Remove a single cache entry by prompt (and the system prompt it was asked with).
        Returns True if removed."""
        with book_scope(book):
            cache = self._get_cache(cache_type)
            key = self.cache_key_for(prompt, system_prompt, cache_type, temperature)
            return cache.pop(key, None) is not None

    def _estimate_batch_cost(self) -> float:
        """Estimate USD cost of the collected batch for the credit gate (§9.1).

        Input tokens are estimated from message content length (~4 chars/token,
        the spec's content_length proxy where exact usage isn't yet known), plus
        a conservative output allowance per request. Cost resolves PER REQUEST via
        the same per-kind model routing (_get_model), so mixed-model batches price
        correctly. Batch discount is applied by the price table.
        """
        if not self._batch_collector:
            return 0.0
        total = sum(
            self._estimate_request_cost(
                req.messages or [],
                self._get_model(getattr(req, "cache_type", "default")),
                is_batch=True,
            )
            for req in self._batch_collector.requests
        )
        return round(total, 6)

    def _estimate_request_cost(
        self, messages: list, model: str, is_batch: bool
    ) -> float:
        """One request's estimated USD cost (``estimate_chat_usd``, the ONE estimate)."""
        return estimate_chat_usd(messages, model, self._config, is_batch=is_batch)

    def _release_live(self, reserved: float) -> None:
        """Give back a live call's reservation (``_reserve_live``) when it was not billed."""
        release_reservation(reserved, getattr(self, "_config", None))

    def _reserve_live(self, messages: list, model: str) -> float:
        """The credit gate for a LIVE call (the batch gate is in ``submit_batch``): reserve the
        call's estimated cost against the same cluster-wide budget before it is made. Over budget
        (or a budget that cannot be confirmed) stops the run as out of funds
        (``GrokFundsExhausted``: the book is held and resumes after a top-up), like an xAI 402.
        No-op (no AWS call) unless the operator enabled ``cost.credit_gating``. Returns the amount
        reserved (0.0 when not gating), for the caller to release if the call is not billed.
        """
        return reserve_or_stop(
            lambda config: estimate_chat_usd(
                messages, model or self.model, config, is_batch=False
            ),
            getattr(self, "_config", None),
            "a live call",
        )

    @staticmethod
    def _new_batch_metrics(
        batch_id: str,
        batch_name: str,
        count: int,
        batch_state: Dict[str, Any],
        submitted: "list[Tuple[str, str]]",
        ordered: "list[Any]",
    ) -> Any:
        """The ``BatchMetrics`` of a submitted batch: what was submitted, which models served the
        answers, and the API's own success/error counts."""
        from src.utils.batch_api import BatchMetrics

        served = Counter(br.model for br in ordered if getattr(br, "model", ""))
        metrics = BatchMetrics(
            batch_id=batch_id,
            batch_name=batch_name,
            total_requests=count,
            poll_seconds=batch_state.get("_poll_seconds", 0.0),
        )
        metrics.submitted_request_ids = [[rid, ct] for rid, ct in submitted]
        metrics.served_models = dict(served)
        metrics.submitted_at = int(_time.time())
        state = batch_state.get("state", {})
        metrics.api_successes = state.get("num_success", 0)
        metrics.api_errors = state.get("num_error", 0)
        return metrics

    def submit_batch(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        self, batch_name: str = "pipeline", max_wait_minutes: Optional[float] = None
    ) -> Optional[str]:
        """Submit collected batch requests to xAI Batch API.

        Validates each result (finish_reason, JSON parse) before caching.
        Failed/truncated requests are retried via real-time API if under
        the failure threshold (20%). Returns batch_id, or None if nothing to submit.

        ``max_wait_minutes`` - how long to wait for the answers (default: 24 h). If they are not
        all in by then, the batch is HANDED OFF: its metrics (with the submitted request ids) are
        saved for the poller's retrieve and ``BatchPending`` is raised - nothing is retried live.
        """
        unbatched, answer = self._answer_without_batch(batch_name)
        if unbatched:
            return answer
        split = self._collector().split()
        self._set_aside_oversized(split.oversized, batch_name)
        if not split.parts:  # every request was over the file limit by itself
            self._batch_collector = None
            self.batch_mode = False
            return f"set-aside-{len(split.oversized)}reqs-{int(_time.time())}"
        if len(split.parts) == 1 and not split.oversized:
            from src.utils.batch_api import UploadTooLarge

            part = split.parts[0]
            try:
                return self._submit_one_batch(batch_name, max_wait_minutes)
            except UploadTooLarge as e:
                halves = self._resplit(part, e, 0)
            return self._submit_parts(halves, batch_name, max_wait_minutes)
        return self._submit_parts(split.parts, batch_name, max_wait_minutes)

    def _resplit(self, part: Any, err: Any, done: int) -> list:
        """xAI's upload refused ``part``'s file as too large (HTTP 413: nothing created, nothing
        paid): its requests are cut in two and sent again - xAI's real upload limit is not
        published, so a guess that is too high costs a retry, not the run. Gives up (the alert
        ``batch.submission_error`` what=upload_too_large) after ``MAX_UPLOAD_RESPLITS`` cuts or
        when a single request is refused."""
        from src.utils.batch_api import halve, upload_too_large_error

        if len(part.requests) < 2 or done >= MAX_UPLOAD_RESPLITS:
            raise upload_too_large_error(err.batch_name, err.size) from err
        observe_warn(
            "batch",
            "upload_resplit",
            batch=err.batch_name,
            bytes=err.size,
            requests=len(part.requests),
            cuts=done + 1,
            note=f"xAI's upload refused a {err.size:,}-byte batch file (HTTP 413, nothing paid); it "
            "was cut in two and sent again. Lower BATCH_MAX_BYTES and XAI_FILE_LIMIT_BYTES "
            f"(src/utils/batch_api.py) below {err.size:,} so later rounds are not refused first",
        )
        halves = halve(part)
        for h in halves:
            h.upload_resplits = done + 1
        return halves

    def forget_awaiting(self) -> None:
        """Every fired batch was settled (answered, or failed): a request still not in the cache
        may be asked again (a failed batch's answers never came; the round count and
        ``batch.max_request_attempts`` bound the repeats)."""
        self._awaiting_ids.clear()

    def fire_batch(
        self, batch_name: str, on_fired: Optional[Callable[..., None]] = None
    ) -> list:
        """Submit everything collected WITHOUT waiting for the answers, then go on collecting
        (owner 2026-12-14: as requests accumulate, more batches go out while earlier ones are
        still being answered). Each batch (each part of one over the file limit) is handed to the
        poller as soon as it is created - its metrics and job row name its requests - and its
        request ids are remembered (``_awaiting_ids``), so this process never queues them again.
        Fewer than ``batch.min_requests`` are answered live (as ``submit_batch``). Returns the
        ids of the batches handed off (an answer already in when it was checked is cached
        here and not among them). ``on_fired(batch_id, batch_name)`` is called as EACH is handed off, before
        the next part is submitted: a later part failing (an outage, the credit gate) never
        leaves an earlier, paid one unrecorded."""
        from src.utils.batch_api import BatchCollector

        handed: list = []
        unbatched, _answer = self._answer_without_batch(batch_name)
        if not unbatched:
            split = self._collector().split()
            self._set_aside_oversized(split.oversized, batch_name)

            def keep_going(stop: Any, part: Any) -> None:
                handed.append(stop.batch_id)
                self._awaiting_ids.update(r.request_id for r in part.requests)
                if on_fired is not None:
                    on_fired(stop.batch_id, stop.batch_name)

            if split.parts:
                self._submit_parts(split.parts, batch_name, 0.0, on_pending=keep_going)
        self._batch_collector = BatchCollector()
        self.batch_mode = True
        return handed

    def _submit_parts(
        self,
        parts: list,
        batch_name: str,
        max_wait_minutes: Optional[float],
        on_pending: Optional[Callable[[Any, Any], None]] = None,
    ) -> str:
        """A round over one xAI batch file's limit: its parts are submitted, polled and answered
        ONE AFTER THE OTHER, each a complete batch of its own (own batch id, credit reservation,
        metrics, in-task job and cache keys), so at most one batch is ever in flight and the
        hand-off to the poller (``BatchPending``) names exactly that one. When part k is handed
        off, the later parts were never submitted: they are dropped from the queue and the resumed
        run asks them again as new requests (never counted as an answered round).
        ``on_pending(stop, part)`` (``fire_batch``): a handed-off part is recorded and the next
        part is submitted too. Returns the last part's batch id."""
        from src.utils.batch_api import BatchPending, UploadTooLarge

        started = _time.monotonic()
        batch_id = ""
        parts = list(parts)
        i = 0
        while i < len(parts):
            part = parts[i]
            i += 1
            self._batch_collector = part
            wait = (
                None
                if max_wait_minutes is None
                else max(0.0, max_wait_minutes - (_time.monotonic() - started) / 60)
            )
            try:
                batch_id = self._submit_one_batch(
                    _part_batch_name(batch_name, i, len(parts)), wait
                )
            except UploadTooLarge as e:
                parts[i - 1 : i] = self._resplit(part, e, part.upload_resplits)
                i -= 1  # send the first half next
                continue
            except BatchPending as stop:
                if on_pending is not None:
                    on_pending(stop, part)
                    continue
                later = sum(len(p) for p in parts[i:])
                if later:
                    observe(
                        "batch",
                        "split_deferred",
                        status="ok",
                        batch=batch_name,
                        part=i,
                        parts=len(parts),
                        deferred_requests=later,
                        note="part not answered in the wait: handed to the poller; the later "
                        "parts were not submitted and are asked again by the resumed run",
                    )
                raise
        return batch_id

    def _set_aside_oversized(self, oversized: list, batch_name: str) -> None:
        """Requests over the batch file limit BY THEMSELVES cannot go in any batch, and no model
        takes a prompt that size live either (a live ask would be paid and fail, or hold the book
        on the credit gate): they are SET ASIDE - not asked, never queued again this process (the
        entity is retried on a later run) - and one alert names them."""
        if not oversized:
            return
        self._oversized_ids.update(req.request_id for req, _size in oversized)
        biggest = max(oversized, key=lambda rs: rs[1])
        observe_error(
            "batch",
            "oversized_request",
            batch=batch_name,
            requests=len(oversized),
            largest_bytes=biggest[1],
            cache_type=biggest[0].cache_type,
            example=biggest[0].request_id[:40],
            note="a single request is over the xAI batch file limit (BATCH_MAX_BYTES), so it was "
            "NOT asked (set aside for this run, nothing paid). Find what makes this prompt that "
            "large (an image or a whole-document prompt) and shrink it, then re-run the phase",
        )

    def _submit_one_batch(
        self, batch_name: str, max_wait_minutes: Optional[float] = None
    ) -> str:
        """Submit the collector's requests as ONE batch (the collector fits one file), poll,
        retrieve, cache every answer under its own key and retry the failures. Returns the id.
        """
        # Write JSONL
        jsonl_path, count = self._write_batch_jsonl()

        # Index requests by id for retry lookup
        # non-empty: _answer_without_batch returned otherwise
        collector = self._collector()
        requests_by_id = {r.request_id: r for r in collector.requests}
        self._batch_meta = {r.request_id: r.cache_type for r in collector.requests}

        # M4.2/M4.4: credit-aware submission gate (§9.0). Estimate this batch's
        # cost and atomically reserve it against the cluster-wide budget BEFORE
        # submitting. If it would overspend, HOLD the work (raise) rather than
        # submit requests that would silently fail unprocessed. No-op unless the
        # operator enabled cost.credit_gating with a budget.
        est_cost = self._estimate_batch_cost()
        from src.utils import credit_gate

        grok_models.ensure_running()  # a stopped run (incl. the in-run funds floor) submits nothing
        if not credit_gate.reserve(est_cost, config=self._config):
            # the same run stop as a held live call (never a plain error the phase would count
            # as a failure and retry): over budget defers the book, no budget holds it
            grok_models.stop_run(
                credit_gate.held_stop_class(self._config),
                "credit_gate",
                f"the credit gate held a batch of {count} requests (est ${est_cost:.4f}): over "
                "cost.budget_usd, no or an unreadable budget, or the spend counter unreachable "
                "- see the credit_gate alert for which",
            )

        # Submit + poll + retrieve under ONE try: a failure in ANY post-reserve step must release
        # the reservation, else the budget is permanently consumed by a batch that didn't complete
        # (the old code released only on submit failure, leaking on poll/retrieve failure).
        batch_id, batch_state, ordered = self._submit_poll_retrieve(
            jsonl_path, batch_name, count, est_cost, max_wait_minutes
        )
        submitted = [(r.request_id, r.cache_type) for r in collector.requests]
        # each answer to its own request (the API returns them out of order: batch_api)
        from src.utils.batch_api import (
            align_by_request_id,
            alignment_degraded,
            requires_id_alignment,
        )

        # a kind whose answer cannot echo an id of its own (translation, language_detect, vision,
        # global lookups) is proven only by the id the batch returns with it: positional pairing
        # is refused for any batch holding one, as for Phase 3
        strict = requires_id_alignment(submitted)
        ordered = align_by_request_id(
            submitted, ordered, batch_id=batch_id, strict=strict
        )
        metrics = self._new_batch_metrics(
            batch_id, batch_name, count, batch_state, submitted, ordered
        )

        failed_ids, count_mismatch = self._map_ordered_results(
            submitted, ordered, metrics, requests_by_id, batch_id
        )
        # results the API did not return (or that could not be aligned) are an envelope problem,
        # like a count mismatch: force the realtime retry past the 20%-systemic guard
        count_mismatch = count_mismatch or alignment_degraded(ordered)

        # Retry failed requests via real-time API. A count mismatch forces retry past the
        # 20%-systemic guard (it's an envelope problem, not per-request model failure).
        self._retry_unless_unproven(
            strict, ordered, failed_ids, requests_by_id, metrics, count, count_mismatch
        )

        metrics.log_summary()
        _save_metrics(metrics)
        from src.utils.job_queue import mark_retrieved_in_task

        mark_retrieved_in_task(
            batch_id
        )  # answered in this task: nothing for the poller

        # Clean up
        jsonl_path.unlink(missing_ok=True)
        self._batch_collector = None
        self.batch_mode = False

        return batch_id

    def _retrieve_complete(self, batch_id: str, count: int) -> list:
        """The batch's results; a short list is fetched ONCE more first (a paging hiccup costs
        nothing to repeat, a live retry of every request is paid)."""
        from src.utils.batch_api import retrieve_results_ordered

        ordered = retrieve_results_ordered(self.api_key, batch_id)
        if len(ordered) != count:
            observe_warn(
                "batch",
                "results_refetch",
                batch=batch_id,
                results=len(ordered),
                submitted=count,
                note="fewer/more results than submitted: fetching them once more (free) "
                "before any request is retried live (paid)",
            )
            ordered = retrieve_results_ordered(self.api_key, batch_id)
        return ordered

    def _retry_unless_unproven(
        self, strict, ordered, failed_ids, requests_by_id, metrics, count, force
    ) -> None:
        """Retry the failed requests live - except in Phase 3 when answers could not be proven to
        belong to their requests: those are neither used nor answered live (every Grok submission
        is batched), the next round asks again."""
        from src.utils.batch_api import RESULT_UNALIGNABLE

        if strict and any(br.error == RESULT_UNALIGNABLE for br in ordered):
            observe_error(
                "batch",
                "unproven",
                batch=getattr(metrics, "batch_id", ""),
                requests=len(failed_ids),
                note="Answers could not be matched to their requests, so none was used or "
                "retried live; the next round asks again (paid again). If this repeats, check "
                "the batch's result ids (batch_api.align_by_request_id)",
            )
        elif failed_ids:
            self._retry_failed_batch(
                failed_ids, requests_by_id, metrics, count, force=force
            )

    def _submitted_ids(self) -> list:
        return [
            [r.request_id, r.cache_type]
            for r in getattr(self._batch_collector, "requests", None) or []
        ]

    def _record_in_flight(self, batch_id: str, batch_name: str, count: int) -> None:
        """Metrics with the submitted request ids + an ``in_task`` job, as soon as the batch is
        submitted. Best-effort: never a batch failure (it is already submitted)."""
        from src.utils.batch_api import BatchMetrics
        from src.utils.job_queue import record_in_task

        try:
            metrics = BatchMetrics(
                batch_id=batch_id, batch_name=batch_name, total_requests=count
            )
            metrics.submitted_request_ids = self._submitted_ids()
            _save_metrics(metrics)
        except (
            Exception
        ) as e:  # noqa: BLE001 - the in-task record below still names the batch
            observe_warn(
                "batch",
                "in_flight_metrics_failed",
                batch=batch_id,
                error=type(e).__name__,
                note="The submitted batch's metrics were not saved; if this task dies, the "
                "poller finds the batch through its in-task job row only. Check the disk and "
                "DynamoDB access",
            )
        record_in_task(batch_id, batch_name, count)

    def _hand_off(
        self,
        batch_id: str,
        batch_name: str,
        count: int,
        jsonl_path: Any,
    ) -> NoReturn:
        """The batch was not answered within the wait: save its metrics with the submitted
        request ids (the poller's retrieve maps the answers back by them), leave batch mode and
        raise ``BatchPending``. Nothing is retried live."""
        from src.utils.batch_api import BatchMetrics, BatchPending

        metrics = BatchMetrics(
            batch_id=batch_id, batch_name=batch_name, total_requests=count
        )
        metrics.submitted_request_ids = self._submitted_ids()
        _save_metrics(metrics)
        observe_warn(
            "batch",
            "handed_off",
            batch=batch_id,
            requests=count,
            note="not answered within the in-task wait: the poller retrieves it and resumes the run",
        )
        jsonl_path.unlink(missing_ok=True)
        self._batch_collector = None
        self.batch_mode = False
        raise BatchPending(batch_id, batch_name)

    def _collector(self) -> Any:
        """The batch collector of this batch-mode client (an error outside batch mode)."""
        if self._batch_collector is None:
            raise GrokAPIError("no batch is being collected (not in batch mode)")
        return self._batch_collector

    def _write_batch_jsonl(self) -> tuple[Any, int]:
        """Write collected batch requests to JSONL and log the type breakdown."""
        if not self.cache_dir:
            raise GrokAPIError("cache_dir required for batch mode")
        jsonl_path = self.cache_dir / "batch_requests.jsonl"
        collector = self._collector()
        count = collector.write_jsonl(jsonl_path)
        type_counts = Counter(r.cache_type for r in collector.requests)
        logger.info(
            "Wrote %d requests to %s — breakdown: %s (identical requests folded: %d)",
            count,
            jsonl_path,
            dict(type_counts),
            getattr(self._batch_collector, "duplicates", 0),
            extra={
                "extra_fields": {
                    "event": "batch_breakdown",
                    "type_counts": dict(type_counts),
                }
            },
        )
        return jsonl_path, count

    def _submit_poll_retrieve(
        self,
        jsonl_path: Any,
        batch_name: str,
        count: int,
        est_cost: float,
        max_wait_minutes: Optional[float] = None,
    ) -> tuple[str, Dict[str, Any], list]:
        """Submit, poll, and retrieve a batch; release the credit reservation on any failure.
        Not answered within ``max_wait_minutes`` -> handed off (``_hand_off`` raises
        ``BatchPending``; the reservation stays: the batch is still being answered and billed).
        """
        from src.utils import credit_gate
        from src.utils.batch_api import BatchPending, poll_batch, submit_batch

        submitted_id = ""
        try:
            batch_id = submitted_id = submit_batch(self.api_key, jsonl_path, batch_name)
            self._record_batch_submitted(batch_id, batch_name, count)
            # recorded NOW, not at hand-off: a task killed during its wait (spot reclaim) must
            # leave enough for the poller to retrieve the batch (metrics + an in_task job)
            self._record_in_flight(batch_id, batch_name, count)
            logger.info("Waiting for batch to complete (may take minutes to hours)...")
            batch_state = poll_batch(
                self.api_key,
                batch_id,
                submitted_count=count,
                max_hours=24.0 if max_wait_minutes is None else max_wait_minutes / 60,
            )
            if batch_state.get("_timed_out"):
                self._hand_off(batch_id, batch_name, count, jsonl_path)

            # Retrieve results as an ORDERED list. The xAI results API was thought not to echo our submitted (it does; aligned by id first:)
            # custom_id (only a server-assigned batch_request_id), so results MUST be mapped to our
            # cache keys by POSITION (submission order), NOT by id — mirrors the AWS retrieve-only
            # path (ecs_entrypoint._map_batch_results_by_index / retrieve_results_ordered).
            from src.utils.batch_api import verify_served_models

            ordered = self._retrieve_complete(batch_id, count)
            verify_served_models(ordered, "batch_retrieve")
        except BatchPending:
            raise
        except (grok_models.GrokUnreachable, grok_models.GrokFundsExhausted):
            if submitted_id:
                # xAI outage AFTER the submit (task 1.2f): the batch lives on at xAI and is
                # billed. Hand it to the poller like an unanswered batch (BatchPending: the
                # reservation stays, the poller retrieves it and resumes the book) - a re-run
                # would pay for the same requests again
                observe_error(
                    "batch",
                    "outage_after_submit",
                    batch=submitted_id,
                    note="Grok became unreachable after the batch was submitted (it is billed): "
                    "it was handed to the batch poller, which retrieves it and resumes the book. "
                    "Nothing is resubmitted; check status.x.ai if the poller cannot retrieve it",
                )
                self._hand_off(submitted_id, batch_name, count, jsonl_path)
            credit_gate.release(est_cost, config=self._config)
            raise
        except (Exception, grok_models.GrokModelUnavailable) as _batch_exc:
            from src.utils.batch_api import BatchSubmissionError

            if submitted_id and not isinstance(
                _batch_exc, (BatchSubmissionError, grok_models.GrokModelUnavailable)
            ):
                # failed AFTER xAI accepted the batch (a poll / retrieve / mapping error): it is
                # billed, so its reservation stays and the poller retrieves it (TODO G2: the
                # reservation used to go back to the budget for a batch still being paid for).
                # Not for a deliberate stop (GrokModelUnavailable: the wrong model answered, its
                # answers are not used) or a batch xAI refused (BatchSubmissionError: not billed):
                # those are released and the job marked failed below
                observe_error(
                    "batch",
                    "failed_after_submit",
                    batch=submitted_id,
                    error=type(_batch_exc).__name__,
                    note="the batch was submitted (billed), then this task failed before "
                    "reading its answers: handed to the batch poller, which retrieves it and "
                    "resumes the book; nothing is resubmitted. The error's own log line says why",
                )
                self._hand_off(submitted_id, batch_name, count, jsonl_path)
            credit_gate.release(est_cost, config=self._config)
            observe_warn(
                "credit",
                "released",
                reason="batch_failed",
                est_cost=f"{est_cost:.4f}",
                error=type(_batch_exc).__name__,
                note="The batch failed before it was answered, so its reservation went back "
                "to the budget; the failure itself is reported where it is raised",
            )
            if isinstance(
                _batch_exc, (grok_models.GrokModelUnavailable, BatchSubmissionError)
            ):
                # a deliberate stop, or a batch xAI cancelled / never ingested: the in_task job
                # must not be adopted, polled and reported "still waiting" for ever
                from src.utils.job_queue import mark_in_task

                mark_in_task(submitted_id, "failed")
            raise
        return batch_id, batch_state, ordered

    def _record_batch_submitted(
        self, batch_id: str, batch_name: str, count: int
    ) -> None:
        """Timing statistics (src/utils/batch_stats): the batch, its size and request kinds."""
        try:
            from src.utils import batch_stats

            collected = getattr(self._batch_collector, "requests", None) or []
            batch_stats.record_submitted(
                batch_id,
                requests=count,
                by_type=dict(Counter(getattr(r, "cache_type", "?") for r in collected)),
                name=batch_name,
                model=str(getattr(self, "model", "") or ""),
                phase=os.getenv("PIPELINE_PHASE", ""),
            )
        except (
            Exception
        ) as e:  # noqa: BLE001 - never a batch failure: it is already submitted
            observe_warn(
                "batch_stats",
                "write_failed",
                op="submitted",
                batch=batch_id,
                error=type(e).__name__,
                note="The batch timing statistics miss this batch (the batch itself is fine). "
                "Check DynamoDB access to the cache table",
            )

    @staticmethod
    def _batch_prompt_preview(rid: str, requests_by_id: dict) -> str:
        """Extract first 200 chars of user prompt for a batch request."""
        req = requests_by_id.get(rid)
        if not req:
            return ""
        for msg in reversed(req.messages):
            if msg.get("role") == "user":
                return _message_text(msg)[:200]
        return ""

    def _sanitize_content(self, content: str) -> str:
        """Remove control chars and fix invalid JSON escapes. The control-char strip delegates to
        the shared ``src.utils.batch_api.strip_control_chars`` (single source of truth, also used by
        the retrieve-only mapper) so the two batch paths sanitize identically."""
        return self._sanitize_completion_content(content)

    def _map_ordered_results(
        self, submitted, ordered, metrics, requests_by_id, batch_id
    ) -> tuple:
        """Map API-ordered batch results POSITIONALLY to OUR submitted (request_id, cache_type),
        caching valid content and recording per-request detail. Returns ``(failed_ids,
        count_mismatch)``. On a count mismatch we CANNOT safely index-map (never silently mis-key)
        so ALL are marked failed — but ``count_mismatch=True`` signals the caller to FORCE a
        real-time retry (bypassing the 20%-systemic guard): a count mismatch is an envelope/
        pagination problem, NOT the per-request model failure the guard is meant to suppress.

        Even when counts MATCH, a positional slot can map to an empty/too-short result while that
        entity's real response sits elsewhere (XChannel-8 2026-10-30: places=0 persisted while a
        valid 119-place response was uncorrelated). We detect that desync signature — an empty slot
        in a batch where SIBLINGS returned substantive content — add the entity to failed_ids to
        force a real-time retry, and emit a LOUD observe_error('batch','result_unmapped') instead
        of silently persisting 0. An ALL-empty batch is left as-is (genuine, no false retry).

        CANONICAL ALGORITHM: the count-mismatch + empty-slot desync guards here are the SAME
        contract as ``src.utils.batch_api.map_results_positionally`` (which the retrieve-only
        ecs_entrypoint path uses). This copy keeps the inline loop only because it also threads
        rich per-request metrics (valid/empty counters + RequestDetail) that the realtime path
        needs; the two must stay behaviourally in sync.
        """
        from src.utils.batch_api import RequestDetail

        if len(ordered) != len(submitted):
            observe_warn(
                "batch",
                "count_mismatch",
                batch=batch_id,
                results=len(ordered),
                submitted=len(submitted),
                note="The batch returned a different number of results than were submitted, "
                "so none can be mapped and ALL are retried live (paid again). Check the batch's "
                "results at xAI if this repeats",
            )
            metrics.empty += len(submitted)
            return [rid for rid, _ in submitted], True

        # Positional-map desync guard: the xAI results API was thought not to echo our custom_id (it does; aligned by id first), so a
        # misaligned/empty slot can silently persist 0 for a whole entity while a VALID response
        # for it sits elsewhere in the batch (XChannel-8 2026-10-30). We can't re-correlate by id,
        # but we CAN detect the signature — an empty/too-short result in a batch where SIBLINGS
        # returned substantive content — and force a real-time retry for just that entity instead
        # of trusting the empty positional map. An ALL-empty batch is left as-is (genuine).
        from src.utils.batch_api import desync_possible

        desync = desync_possible(submitted, ordered)

        failed_ids: list = []
        for (our_id, cache_type), br in zip(submitted, ordered):
            ct = cache_type or "default"
            if br.status == "valid":
                if desync and not self._is_substantive(br):
                    self._record_desync_drop(our_id, ct, br, metrics, RequestDetail)
                    failed_ids.append(our_id)
                    continue
                metrics.valid += 1
                # Respect the global kill-switch on the batch path too: with GROK_CACHE_DISABLED
                # set, a batch result must NOT repopulate the cache (metrics/detail accounting is
                # unaffected — only the persisted write is suppressed).
                if not _cache_globally_disabled():
                    self._store_answer(
                        ct,
                        our_id,
                        self._sanitize_content(br.content),
                        getattr(requests_by_id.get(our_id), "book", ""),
                    )
                metrics.add_detail(
                    RequestDetail(
                        request_id=our_id,
                        cache_type=ct,
                        status="valid",
                        finish_reason=br.finish_reason,
                        content_length=len(br.content),
                    )
                )
            else:
                self._record_failed_result(
                    our_id, ct, br, metrics, requests_by_id, RequestDetail
                )
                failed_ids.append(our_id)
        return failed_ids, False

    @staticmethod
    def _is_substantive(br) -> bool:
        """True if a batch result carries real entity content — delegates to the single source of
        truth ``BatchResult.is_substantive`` (``valid`` and content strips to > 2 chars). A
        ``valid`` but empty/too-short slot either genuinely held no entities OR is a positional-map
        desync artefact; the caller distinguishes the two by whether any sibling IS substantive.
        """
        return bool(getattr(br, "is_substantive", False))

    def _record_desync_drop(self, our_id, ct, br, metrics, RequestDetail) -> None:
        """Account a positional-map desync drop: a ``valid`` but empty/too-short slot in a batch
        where siblings succeeded. Count it, emit a LOUD canonical observe_error so the silent
        whole-entity data loss is a greppable anomaly, and record the RequestDetail. The caller
        adds ``our_id`` to failed_ids to FORCE a real-time retry for this entity."""
        metrics.empty += 1
        observe_error(
            "batch",
            "result_unmapped",
            request_id=our_id,
            cache_type=ct,
            note=(
                "positional map produced empty result for this entity while siblings "
                "succeeded — forcing real-time retry"
            ),
        )
        metrics.add_detail(
            RequestDetail(
                request_id=our_id,
                cache_type=ct,
                status="empty",
                finish_reason=br.finish_reason,
                content_length=len(br.content or ""),
            )
        )

    def _record_failed_result(
        self, our_id, ct, br, metrics, requests_by_id, RequestDetail
    ) -> None:
        """Account one non-valid batch result: bump the status counter, emit the per-failure
        WARNING (with structured diagnostic fields), and record the RequestDetail."""
        counter = {
            "truncated": "truncated",
            "error": "empty",
            "other_finish": "other_finish",
        }.get(br.status, "empty")
        setattr(metrics, counter, getattr(metrics, counter) + 1)
        prompt_preview = self._batch_prompt_preview(our_id, requests_by_id)
        logger.warning(
            "Batch result failed: %s [%s] %s (%d chars)",
            our_id,
            ct,
            br.status,
            len(br.content),
            extra={
                "extra_fields": {
                    "event": "batch_result_failed",
                    "request_id": our_id,
                    "cache_type": ct,
                    "status": br.status,
                    "finish_reason": br.finish_reason,
                    "content_length": len(br.content),
                    "content_tail": br.content[-200:] if br.content else "",
                    "error": br.error[:500] if br.error else "",
                    "prompt_preview": prompt_preview,
                }
            },
        )
        metrics.add_detail(
            RequestDetail(
                request_id=our_id,
                cache_type=ct,
                status=br.status,
                finish_reason=br.finish_reason,
                content_length=len(br.content),
                error=br.error if br.status == "error" else "",
                prompt_preview=prompt_preview,
            )
        )

    def _retry_failed_batch(
        self,
        failed_ids: list,
        requests_by_id: dict,
        metrics,
        count: int,
        force: bool = False,
    ) -> None:
        """Retry failed batch requests via real-time API. ``force`` bypasses the 20%-systemic
        guard — used for a result COUNT MISMATCH, where all requests are 'failed' only because we
        can't positionally map, not because the model systemically failed (so suppressing retry
        would needlessly zero the whole batch)."""
        failure_pct = len(failed_ids) / count * 100
        if force and len(failed_ids) > FORCED_RETRY_CAP:
            observe_error(
                "batch",
                "forced_retry_capped",
                batch=getattr(metrics, "batch_id", ""),
                requests=len(failed_ids),
                retried_live=FORCED_RETRY_CAP,
                left_for_next_round=len(failed_ids) - FORCED_RETRY_CAP,
                note="the batch's results did not match what was submitted: only the first "
                f"{FORCED_RETRY_CAP} requests are re-asked live (each paid at the full, not the "
                "batch, price); the rest stay unanswered and the next round asks again. Check "
                "the batch's results at xAI and batch_api.retrieve_results_ordered if this repeats",
            )
            failed_ids = failed_ids[:FORCED_RETRY_CAP]
        metrics.retried = len(failed_ids)

        if failure_pct > 20 and not force:
            observe_error(
                "batch",
                "systemic_failure",
                failed=len(failed_ids),
                requests=count,
                pct=f"{failure_pct:.0f}",
                note="Over 20% of the batch failed, so nothing was retried live (a systemic "
                "fault would pay for every retry). Read the batch_result_failed lines for the "
                "cause, fix it, then re-run the phase",
            )
            metrics.retry_failed = len(failed_ids)
            return

        logger.info(
            "Retrying %d failed batch requests via real-time API (%.0f%%%s)",
            len(failed_ids),
            failure_pct,
            ", forced: count mismatch" if force else "",
        )
        self.batch_mode = False
        for rid in failed_ids:
            req = requests_by_id.get(rid)
            if not req:
                metrics.retry_failed += 1
                continue
            try:
                content = self._answer_live(req, rid)
                metrics.retry_recovered += 1
                self._update_detail(metrics, rid, "retry_ok", len(content))
                logger.info("✓ Retry succeeded for %s", rid)
            except Exception as e:  # pylint: disable=broad-exception-caught
                metrics.retry_failed += 1
                self._update_detail(metrics, rid, "retry_fail", error=str(e)[:200])
                observe_warn_counted(
                    "batch",
                    "retry_failed",
                    key=(str(getattr(requests_by_id.get(rid), "cache_type", "?")),),
                    request=rid,
                    error=type(e).__name__,
                    note="A failed batch request was retried live and failed again; it stays "
                    "unanswered and the next run asks again. Check the error if it repeats",
                )

    def _answer_without_batch(self, batch_name: str) -> tuple:
        """(True, answer) when no batch is submitted: nothing queued (None) or fewer requests than
        ``batch.min_requests`` (answered live: ``_answer_small_batch_live``); else (False, None).
        """
        if not self._batch_collector or len(self._batch_collector) == 0:
            logger.info("No batch requests to submit (all cached)")
            return True, None
        from src.utils.batch_api import batch_min_requests

        if len(self._batch_collector) < batch_min_requests(self._config):
            return True, self._answer_small_batch_live(batch_name)
        return False, None

    def _answer_live(self, req: Any, rid: str) -> str:
        """Answer one collected batch request ``rid`` with a real-time call (its own model) and
        cache the answer under its id - where the re-run reads it, exactly as a batch answer.
        """
        result = self._call_api(
            req.messages, req.temperature, model=getattr(req, "model", "") or ""
        )
        content = self._sanitize_content(result["choices"][0]["message"]["content"])
        cache_type = (
            getattr(req, "cache_type", None) or self._batch_meta.get(rid) or "default"
        )
        # Respect the global kill-switch here too (this path has no use_cache param):
        # with GROK_CACHE_DISABLED set, a live answer must NOT repopulate the cache.
        if not _cache_globally_disabled():
            self._store_answer(cache_type, rid, content, getattr(req, "book", ""))
        return content

    def _store_answer(self, cache_type: str, key: str, content: str, book: str) -> None:
        """Cache a batch/live-retry answer in the cache of the book that ASKED (recorded on the
        request at queue time): the submit/retrieve may run outside that book's scope, and the
        re-run reads ``books/<book>/<kind>`` - an answer cached elsewhere is a paid miss.
        """
        with book_scope(book or None):
            self._get_cache(cache_type)[key] = content

    def _answer_small_batch_live(self, batch_name: str) -> str:
        """Fewer requests than ``batch.min_requests``: answer them live now instead of waiting up
        to 24 h for a batch (the discount on a few requests is cents). Returns a ``live-`` id so
        the caller re-runs against the cache as after a batch. A request that fails stays
        unanswered: the re-run queues it again (Phase 2's round cap bounds the repeats).
        """
        from src.utils.batch_api import batch_min_requests

        queued = list(self._collector().requests)
        self._batch_collector = None
        self.batch_mode = False
        failed = []
        for req in queued:
            try:
                self._answer_live(req, req.request_id)
            except Exception as e:  # pylint: disable=broad-exception-caught
                failed.append(req.request_id)
                # the detail for the one batch-level live_answer_failed alert below
                logger.warning("Live answer failed for %s: %s", req.request_id, e)
        observe(
            "batch",
            "answered_live",
            status="ok",
            batch=batch_name,
            requests=len(queued),
            failed=len(failed),
            min_requests=batch_min_requests(self._config),
        )
        if failed:
            observe_warn(
                "batch",
                "live_answer_failed",
                batch=batch_name,
                failed=len(failed),
                requests=len(queued),
                example=failed[0],
                note="these requests got no answer; the re-run queues them again - if they "
                "keep failing, check the Grok API errors logged above for these request ids",
            )
        return f"live-{len(queued)}reqs-{int(_time.time())}"

    @staticmethod
    def _update_detail(
        metrics, rid: str, status: str, content_length: int = 0, error: str = ""
    ) -> None:
        """Update an existing RequestDetail record after retry."""
        for d in metrics.request_details:
            if d.request_id == rid:
                d.status = status
                if content_length:
                    d.content_length = content_length
                if error:
                    d.error = error
                break

    def _validate_prompt(
        self, prompt: str, system_prompt: Optional[str] = None
    ) -> None:
        """Validate prompt before sending to API (the size cap counts the system message too: the
        chapter-entity requests carry the chapter text there)."""
        if not prompt or not prompt.strip():
            raise ValueError("Empty prompt — nothing to send to API")
        size = len(prompt) + len(system_prompt or "")
        if size > 500_000:
            raise ValueError(f"Prompt too large: {size} chars (~{size//4} tokens)")
        # Detect unfilled template placeholders (e.g., {book}, {author})
        unfilled = re.findall(r"\{([a-z_]+)\}", prompt)
        if unfilled:
            raise ValueError(
                f"Prompt has unfilled placeholders: {unfilled[:5]}. "
                f"Check that all template variables are provided."
            )
        # Detect prompts with empty data sections
        if re.search(
            r"(?:Text|Sub-events|Event data):\s*\n\s*\n\s*(?:Return|$)", prompt
        ):
            raise ValueError(
                "Prompt has empty data section — no text content to extract from"
            )

    def _validate_input_size(self, messages: list) -> None:
        """Validate input size and warn if approaching context limit."""
        total_chars = sum(len(str(msg.get("content", ""))) for msg in messages)
        estimated_tokens = total_chars // 4

        if estimated_tokens > 100000:
            logger.warning(
                f"Large input: ~{estimated_tokens:,} tokens ({total_chars:,} chars). "
                f"May hit context limit."
            )

    def _log_api_request(self, messages: list, temperature: float) -> None:
        """Log API request details at DEBUG level."""
        logger.debug(f"API Request: POST {self.base_url}")
        logger.debug(f"Model: {self.model}, Temperature: {temperature}")
        logger.debug(f"Messages: {len(messages)} message(s)")

        for i, msg in enumerate(messages):
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            logger.debug(f"  Message {i+1} [{role}] ({len(content)} chars):")
            preview = content[: self.debug_msg_chars]
            if len(content) > self.debug_msg_chars:
                preview += "..."
            logger.debug(f"    {preview}")

    def _log_api_response(self, result: Dict[str, Any]) -> None:
        """Log API response details."""
        logger.debug(f"Full API response keys: {result.keys()}")

        # Log token usage
        self._log_token_usage(result)

        # Log response content (``content`` stays "" when the response has no choices).
        content = ""
        if "choices" in result and len(result["choices"]) > 0:
            # ``or ""``: a refusal / tool-call response carries content=null, not a missing key
            content = result["choices"][0].get("message", {}).get("content") or ""
            finish_reason = result["choices"][0].get("finish_reason", "unknown")
            logger.info(
                f"Response: {len(content)} chars, finish_reason: {finish_reason}"
            )
            self._log_response_warnings(content, finish_reason)

        # Log preview
        preview = content[: self.debug_resp_chars]
        if len(content) > self.debug_resp_chars:
            preview += "..."
        logger.debug(f"  {preview}")

    def _log_token_usage(self, result: Dict[str, Any]) -> None:
        """Log prompt/completion/total token counts from a response, and how many prompt tokens
        xAI served from its prompt cache (``usage.prompt_tokens_details.cached_tokens``: billed
        at the cached rate - the measure of the shared-first-message saving)."""
        usage = result.get("usage", {})
        if usage:
            cached = (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens", 0
            ) or 0
            logger.info(
                "API tokens: %d prompt (%d cached), %d completion, %d total",
                usage.get("prompt_tokens", 0),
                cached,
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
                extra={
                    "extra_fields": {
                        "event": "api_usage",
                        "prompt_tokens": usage.get("prompt_tokens", 0),
                        "cached_prompt_tokens": cached,
                        "completion_tokens": usage.get("completion_tokens", 0),
                        "total_tokens": usage.get("total_tokens", 0),
                        "model": result.get("model") or self.model,
                    }
                },
            )

    @staticmethod
    def _log_response_warnings(content: str, finish_reason: str) -> None:
        """Warn on truncation, unexpected finish_reason, or suspiciously short JSON."""
        if finish_reason == "length":
            logger.error("API response truncated due to max_tokens limit!")
        elif finish_reason != "stop":
            logger.warning(f"Unexpected finish_reason: {finish_reason}")

        # a one-word verdict (a verify prompt asks for YES / NO) is the expected answer, not a
        # suspiciously short one (2,776 benign warnings in one night, 2026-12-11)
        verdict = content.strip().rstrip(".").upper() in ("YES", "NO")
        if len(content) < 200 and not verdict and not _parses(json_payload(content)):
            logger.warning(f"API returned very short response: {len(content)} chars")
            logger.warning(f"Content: {content}")

    def _handle_api_errors(self, response, model: str = "") -> None:
        """Handle API error responses (a model that does not exist stops the run:
        grok_models)."""
        if response.status_code == 429:
            self._rate_limiter.backoff(_retry_after_seconds(response.headers))
            response.raise_for_status()

        if response.status_code >= 500:
            response.raise_for_status()

        # 402 only: mid-run, a 403 whose text happens to say "credit" must not stop the whole
        # run (the preflight still treats a 403-credit as no funds, before any spend)
        if response.status_code == 402:
            grok_models.stop_run(
                grok_models.GrokFundsExhausted,
                "grok_client",
                f"HTTP {response.status_code}: no API credits",
            )
        if response.status_code != 200:
            if grok_models.is_model_missing(response.status_code, response.text):
                grok_models.model_unavailable(
                    model or self.model,
                    "grok_client",
                    detail=f"HTTP {response.status_code}",
                )
            raise GrokAPIError(f"API error {response.status_code}: {response.text}")

    def _post_with_deadline(self, session, headers, payload):
        """POST with a hard wall-clock deadline to prevent indefinite hangs. A missed deadline is
        a ``requests.Timeout`` (task 1.2f): the shared retries apply, then the run stops as a
        Grok outage (``GrokUnreachable``, deferred connectivity) - a hung connection is never
        handed to a caller as an ordinary error it might count as "no answer"."""
        import concurrent.futures

        def _do_post():
            return session.post(
                self.base_url, headers=headers, json=payload, timeout=(10, self.timeout)
            )

        # not a `with` block: its exit WAITS for the hung thread, which made the deadline moot
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = pool.submit(_do_post)
        try:
            return future.result(timeout=self.timeout)
        except concurrent.futures.TimeoutError as err:
            future.cancel()
            observe(
                "grok",
                "deadline_exceeded",
                status="warn",
                seconds=self.timeout,
                note=(
                    "retried; repeated misses stop the run as a Grok outage (check "
                    "status.x.ai and the network)"
                ),
            )
            raise requests.Timeout(
                f"API call exceeded {self.timeout}s wall-clock deadline"
            ) from err
        finally:
            pool.shutdown(wait=False)

    def _call_api(
        self, messages: list, temperature: float = 0.1, model: str = ""
    ) -> Dict[str, Any]:
        """Make an API call; the shared retries (5 tries, exponential backoff) are in
        ``_call_api_retrying``. When they are used up on a network error, a timeout, an xAI 5xx
        or 429, the run STOPS (``grok_models.GrokUnreachable``, D8): an outage is never handed
        to a caller as an error it might count as "no answer" (owner rule 3, 2026-11-18).
        """
        try:
            return self._call_api_retrying(messages, temperature, model)
        except (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.RetryError,
        ) as e:
            grok_models.stop_run(
                grok_models.GrokUnreachable, "grok_client", type(e).__name__
            )
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else 0
            if status >= 500 or status == 429:
                grok_models.stop_run(
                    grok_models.GrokUnreachable, "grok_client", f"HTTP {status}"
                )
            raise
        raise AssertionError("unreachable")  # stop_run always raises

    @retry(
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=2, min=4, max=60),
        retry=retry_if_exception_type(
            (requests.HTTPError, requests.ConnectionError, requests.Timeout)
        ),
        reraise=True,
    )
    def _call_api_retrying(
        self, messages: list, temperature: float = 0.1, model: str = ""
    ) -> Dict[str, Any]:
        """Make API call with retry logic."""
        grok_models.ensure_running()  # a model already found gone: no more calls (grok_models)
        self._rate_limiter.wait()
        self._validate_input_size(messages)
        self._log_api_request(messages, temperature)

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **_cache_routing_header(messages),
        }

        from src.utils.batch_api import GROK_MAX_TOKENS

        requested = model or self.model
        payload = {
            "model": requested,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": GROK_MAX_TOKENS,
            "stream": False,
        }

        # the credit gate, per ATTEMPT (each retry is a separate, possibly billed, POST)
        reserved = self._reserve_live(messages, requested)
        session = get_session()
        try:
            response = self._post_with_deadline(session, headers, payload)
        except requests.RequestException as e:
            # never sent (``never_sent``): nothing was billed. Anything else - a read timeout, a
            # connection dropped after the request went out - keeps its reservation: it may
            # have been answered and billed (over, never under)
            if never_sent(e):
                self._release_live(reserved)
            raise
        logger.debug(f"API Response: {response.status_code}")
        if response.status_code != 200:
            self._release_live(reserved)  # an error response is not a billed answer

        self._handle_api_errors(response, requested)
        result = response.json()

        # Validate response structure
        if "choices" not in result or not result["choices"]:
            raise GrokAPIError(f"Invalid API response structure: {result}")

        content = result["choices"][0]["message"]["content"]

        # Reject truly empty responses, but allow valid short JSON ([], {})
        if not content or not content.strip():
            raise GrokAPIError("API returned empty response")

        self._log_api_response(result)
        # a retired model is answered by another one: stop, never extract with it (grok_models)
        grok_models.check_served(requested, result, "grok_client")

        return result

    def chat_completion(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        use_cache: bool = True,
        cache_type: str = "default",
        cache_key: Optional[str] = None,
    ) -> str:
        """
        Get chat completion from Grok API.

        Args:
            prompt: User prompt
            system_prompt: Optional system prompt
            temperature: Sampling temperature (0-1)
            use_cache: Whether to use cache
            cache_type: Cache type (events, dates, places, people, etc.)
            cache_key: Optional STABLE cache key override. When provided, the cache
                identity is this value instead of a hash of the prompt — use it when
                the prompt text contains non-deterministic context (e.g. regenerated
                fulltext/ids) but the request's logical identity is stable, so a batch
                submit and a later retrieve re-run resolve to the SAME cache entry.

        Returns:
            Response text from API
        """
        use_cache = use_cache and not _cache_globally_disabled()
        # Validate inputs before sending
        self._validate_prompt(prompt, system_prompt)

        # Get cache for this type
        cache = self._get_cache(cache_type)

        # Check cache
        model_used = self._get_model(cache_type)
        # Stable key override (decouples cache identity from volatile prompt text, e.g.
        # supplemental, whose prompt embeds regenerated fulltext/ids that differ between a
        # batch submit and the later retrieve re-run); otherwise hash the prompt.
        cache_key = cache_key or self._make_cache_key(
            prompt, temperature, model_used, system_prompt or ""
        )

        # OBSERV cachekey (traceability): log the key + a fingerprint of its INPUTS so a
        # submit-time key and a re-run lookup key for the SAME logical request can be
        # compared to pinpoint any divergence (prompt / model / system_prompt / temp).
        # Lightweight: logs lengths + short sha of each input, not the content itself.
        if use_cache:
            self._observe_cache_key(
                "lookup",
                cache_type,
                cache_key,
                model_used,
                temperature,
                system_prompt or "",
                prompt,
            )

        if use_cache and cache_key in cache:
            return self._handle_cache_hit(cache, cache_key, cache_type)

        def ask() -> str:
            return self._ask_and_cache(
                prompt, system_prompt, temperature, use_cache, cache_type, cache_key
            )

        if use_cache and not self.batch_mode:
            return self._single_flight(cache, cache_type, cache_key, ask)
        return ask()

    def _single_flight(
        self, cache: Any, cache_type: str, cache_key: str, ask: Callable[[], Any]
    ) -> Any:
        """One live request per cache key at a time: identical requests made concurrently
        (equipment prepares a chapter's items in parallel: "Sherman" twice) wait for the first
        one's answer instead of each paying for it. If the first fails (or outlasts the wait),
        a waiter asks itself. Batch mode needs none: the collector keeps one request per key.
        """
        flight = (cache_type, cache_key)
        done = threading.Event()
        with self._cache_lock:
            waiting_on = self._in_flight.get(flight)
            if waiting_on is None:
                self._in_flight[flight] = done
        if waiting_on is not None:
            waiting_on.wait(timeout=self.timeout * 2)
            if cache_key in cache:
                with self._cache_lock:
                    self._flight_shared += 1
                return self._handle_cache_hit(cache, cache_key, cache_type)
            with self._cache_lock:
                self._flight_retried += 1
            return ask()
        try:
            if cache_key in cache:  # answered between the miss and the claim
                return self._handle_cache_hit(cache, cache_key, cache_type)
            return ask()
        finally:
            with self._cache_lock:
                self._in_flight.pop(flight, None)
            done.set()

    def _ask_and_cache(
        self,
        prompt: str,
        system_prompt: Optional[str],
        temperature: float,
        use_cache: bool,
        cache_type: str,
        cache_key: str,
    ) -> str:
        """A cache miss: queue it (batch mode) or call the API, then cache the answer."""
        cache = self._get_cache(cache_type)
        model_used = self._get_model(cache_type)
        with self._cache_lock:
            self._cache_misses += 1

        # Batch mode: queue request instead of calling API
        if self.batch_mode:
            self._queue_batch_request(
                prompt, system_prompt, temperature, cache_type, cache_key, model_used
            )

        # Log API call
        self._log_api_call(cache_type, cache_key, temperature, prompt)

        # Call API
        messages = self._build_messages(prompt, system_prompt)
        response = self._call_api(messages, temperature, model_used)

        # Extract content
        content = response["choices"][0]["message"]["content"]

        # Sanitize control characters and invalid escapes BEFORE caching
        content = self._sanitize_completion_content(content)

        # Cache result
        if use_cache:
            cache[cache_key] = content

        return content

    def chat_completion_with_finish(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        use_cache: bool = True,
        cache_type: str = "default",
        accept: Optional[Callable[[str], bool]] = None,
    ) -> Tuple[str, Optional[str]]:
        """Like :meth:`chat_completion`, but also returns the API's ``finish_reason`` and caches
        ONLY an answer that was not cut off (``finish_reason != "length"``) and that ``accept``
        (when given) approves, so a truncated or rejected answer is never persisted.

        Returns ``(content, finish_reason)``; ``finish_reason`` is ``"cached"`` for a cache hit
        and ``None`` in batch mode (the batch path queues / retrieves exactly as
        ``chat_completion`` does, and does not expose it).
        """
        if self.batch_mode:
            return (
                self.chat_completion(
                    prompt, system_prompt, temperature, use_cache, cache_type
                ),
                None,
            )
        use_cache = use_cache and not _cache_globally_disabled()
        self._validate_prompt(prompt, system_prompt)
        cache = self._get_cache(cache_type)
        model_used = self._get_model(cache_type)
        cache_key = self._make_cache_key(
            prompt, temperature, model_used, system_prompt or ""
        )
        if use_cache and cache_key in cache:
            return self._handle_cache_hit(cache, cache_key, cache_type), "cached"
        with self._cache_lock:
            self._cache_misses += 1
        self._log_api_call(cache_type, cache_key, temperature, prompt)
        response = self._call_api(
            self._build_messages(prompt, system_prompt), temperature, model_used
        )
        choice = response["choices"][0]
        content = self._sanitize_completion_content(choice["message"]["content"])
        finish = choice.get("finish_reason")
        if use_cache and finish != "length" and (accept is None or accept(content)):
            cache[cache_key] = content
        return content, finish

    def discard_cached_completion(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        cache_type: str = "default",
    ) -> bool:
        """Remove the cached answer of this exact request (a caller found it unusable, so a
        later run must ask again). True when an entry was removed."""
        cache = self._get_cache(cache_type)
        key = self._make_cache_key(
            prompt, temperature, self._get_model(cache_type), system_prompt or ""
        )
        return cache.pop(key, None) is not None

    @staticmethod
    def _build_messages(prompt: str, system_prompt: Optional[str]) -> list:
        """Build the chat messages array (optional system prompt + user prompt)."""
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        return messages

    @staticmethod
    def _log_api_call(
        cache_type: str, cache_key: str, temperature: float, prompt: str
    ) -> None:
        """Log the outbound API call (debug line + optional trace of the prompt)."""
        logger.debug(
            "[API] CALL | type=%s key=%s temp=%.1f",
            cache_type,
            cache_key[:16],
            temperature,
        )
        trace = getattr(logger, "trace", None)  # src/utils/logger adds it when imported
        if trace is not None:
            trace("[API] Prompt (%s): %s", cache_type, prompt[:500])

    def _handle_cache_hit(self, cache: Any, cache_key: str, cache_type: str) -> str:
        """Return a cached completion, updating hit counters/logging."""
        logger.debug("[API] CACHE HIT | type=%s key=%s", cache_type, cache_key[:16])
        with self._cache_lock:
            self._cache_hits += 1
            hits = self._cache_hits
        if hits % 100 == 0:
            logger.info(
                "Cache: %d hits so far (%d misses)",
                self._cache_hits,
                self._cache_misses,
            )
        return cache[cache_key]

    def _queue_batch_request(
        self,
        prompt: str,
        system_prompt: Optional[str],
        temperature: float,
        cache_type: str,
        cache_key: str,
        model_used: str,
    ) -> None:
        """Queue a request for batch submission. Always raises BatchModeCollecting."""
        self._queue_messages(
            self._build_messages(prompt, system_prompt),
            (prompt, system_prompt),
            temperature,
            cache_type,
            cache_key,
            model_used,
        )

    def _queue_messages(
        self,
        messages: list,
        asked: Tuple[str, Optional[str]],
        temperature: float,
        cache_type: str,
        cache_key: str,
        model_used: str,
    ) -> NoReturn:
        """Queue ready-made chat ``messages`` (text or vision) under ``cache_key``; ``asked`` is
        (prompt, system prompt) for the cache-key log. Always raises BatchModeCollecting.
        """
        from src.utils.batch_api import BatchRequest

        prompt, system_prompt = asked
        if cache_key in self._oversized_ids:
            raise GrokAPIError(
                "set aside: this request is over the batch file limit by itself "
                "(batch.oversized_request alerted); shrink the prompt or image"
            )
        if cache_key in self._awaiting_ids:
            # already in a submitted batch whose answer is not back yet: the record waits for it
            # (left unstamped, as a queued one) - asking again would pay for it twice. Expected,
            # so an ok-level count, not a warning
            self._awaiting_asked += 1
            if self._awaiting_asked == 1 or self._awaiting_asked % 100 == 0:
                observe(
                    "batch",
                    "awaiting_answer",
                    status="ok",
                    cache_type=cache_type,
                    n=self._awaiting_asked,
                )
            raise BatchModeCollecting(cache_key)
        self._observe_cache_key(
            "submit",
            cache_type,
            cache_key,
            model_used,
            temperature,
            system_prompt or "",
            prompt,
        )
        self._collector().add(
            BatchRequest(
                request_id=cache_key,
                messages=messages,
                model=model_used,
                temperature=temperature,
                cache_type=cache_type,
                book=current_book.get()
                or "",  # where the answer is cached, at ANY later time
            )
        )
        raise BatchModeCollecting(cache_key)

    @staticmethod
    def _sanitize_completion_content(content: str) -> str:
        """Strip control chars + fix invalid escapes before caching (the shared repairs)."""
        from src.utils.batch_api import clean_model_text

        return clean_model_text(content)

    def _detect_image_type(self, image_base64: str) -> str:
        """Detect image MIME type from base64 header."""
        if image_base64.startswith("/9j/"):
            return "image/jpeg"
        elif image_base64.startswith("iVBORw"):
            return "image/png"
        elif image_base64.startswith("R0lGOD"):
            return "image/gif"
        return "image/jpeg"  # default

    def _build_vision_messages(
        self, prompt: str, image_data_url: str, system_prompt: Optional[str] = None
    ) -> list:
        """Build messages for vision API call."""
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        messages.append(
            {
                "role": "user",
                "content": [  # type: ignore[dict-item]
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_data_url}},
                ],
            }
        )
        return messages

    def extract_json_with_image_base64(
        self,
        prompt: str,
        image_base64: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        use_cache: bool = True,
        cache_type: str = "default",
    ) -> Dict[str, Any]:
        """
        Get JSON response from Grok API with base64 image input (vision).

        In batch mode a cache miss is queued (``BatchModeCollecting``): the answer comes back as
        text through the batch and is parsed when it is read from the cache.

        Args:
            prompt: User prompt
            image_base64: Base64-encoded image data
            system_prompt: Optional system prompt
            temperature: Sampling temperature
            use_cache: Whether to use cache
            cache_type: Cache type

        Returns:
            Parsed JSON response
        """
        return self._vision_json(
            prompt,
            self._base64_key_basis(prompt, image_base64),
            lambda: f"data:{self._detect_image_type(image_base64)};base64,{image_base64}",
            system_prompt,
            temperature,
            use_cache,
            cache_type,
        )

    def extract_json_with_image(
        self,
        prompt: str,
        image_url: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        use_cache: bool = True,
        cache_type: str = "default",
        image_timeout: int = 30,
    ) -> Dict[str, Any]:
        """
        Get JSON response from Grok API with image input (vision).

        In batch mode a cache miss is queued (``BatchModeCollecting``), see
        ``extract_json_with_image_base64``.

        Args:
            prompt: User prompt
            image_url: URL of image to analyze (will be downloaded and sent as base64)
            system_prompt: Optional system prompt
            temperature: Sampling temperature
            use_cache: Whether to use cache
            cache_type: Cache type
            image_timeout: seconds to wait for the image download

        Returns:
            Parsed JSON response
        """
        return self._vision_json(
            prompt,
            f"{prompt}:{image_url}",
            lambda: self._fetch_image_as_data_url(image_url, image_timeout),
            system_prompt,
            temperature,
            use_cache,
            cache_type,
        )

    def _vision_json(
        self,
        prompt: str,
        key_basis: str,
        image_data_url: Callable[[], str],
        system_prompt: Optional[str],
        temperature: float,
        use_cache: bool,
        cache_type: str,
    ) -> Dict[str, Any]:
        """The one vision path: cache, else queue (batch mode) or ask live, then parse and cache.

        A live answer is cached as the parsed object; a BATCH answer is cached by the batch as text
        under the same key (``request_id`` = key), so a cached string is parsed here, on read. An
        unparseable batch answer is evicted (the next pass asks again) and raises like a live one.

        A kind in ``request_identity.REQUEST_BOUND`` / ``DOC_BOUND`` is asked with its RequestID
        (and BookID, with a book in scope) and the answer must echo it - live or cached - or it is
        never used (``_vision_proof``). The RequestID comes from ``key_basis`` (prompt + image),
        the same stable value the cache key uses.
        """
        use_cache = use_cache and not _cache_globally_disabled()
        cache = self._get_cache(cache_type)
        model = self._get_model(cache_type)
        key_basis = self._vision_key_basis(key_basis, cache_type)
        # the system prompt is NOT in this key: it is constant per kind, and adding it would make
        # every stored caption miss once (paid again). Kept as the stored answers were keyed.
        cache_key = self._make_cache_key(key_basis, temperature, model)
        asked, bid, rid = self._identity(
            prompt, system_prompt, cache_type, None, key_basis
        )
        if use_cache:
            cached = self._cache_lookup(cache, cache_key)  # ONE read: no check-then-get
            if cached is not _CACHE_MISS:
                logger.info("Cache hit for image analysis")
                cached = self._vision_read(
                    cache, cache_key, cache_type, asked, temperature, cached
                )
                return self._vision_proof(
                    cached, (bid, rid), cache, cache_key, cache_type, use_cache
                )

        messages = self._build_vision_messages(asked, image_data_url(), system_prompt)
        if self.batch_mode:
            self._queue_messages(
                messages,
                (prompt, system_prompt),
                temperature,
                cache_type,
                cache_key,
                model,
            )

        def ask() -> Any:
            response = self._call_api(messages, temperature, model)
            content = self._sanitize_json_response(
                self._strip_markdown_wrapper(
                    response["choices"][0]["message"]["content"]
                )
            )
            answer = self._parse_image_json(content, cache_type, asked, temperature)
            if use_cache and not isinstance(
                answer, str
            ):  # a cached str is read as batch text
                cache[cache_key] = answer
            return answer

        # identical concurrent vision requests are paid once (as text requests are)
        result = (
            self._single_flight(cache, cache_type, cache_key, ask)
            if use_cache
            else ask()
        )
        return self._vision_proof(
            result, (bid, rid), cache, cache_key, cache_type, use_cache
        )

    @staticmethod
    def _cache_lookup(cache: Any, key: str) -> Any:
        """``cache[key]`` or ``_CACHE_MISS``: one read, so an entry evicted between a membership
        test and the read cannot raise."""
        try:
            return cache[key]
        except KeyError:
            return _CACHE_MISS

    @staticmethod
    def _vision_key_basis(key_basis: str, cache_type: str) -> str:
        """The key basis (cache key and RequestID) of a vision request in the current book scope."""
        book = current_book.get()
        if book and cache_type in request_identity.DOC_BOUND:
            # the answer is stamped with THIS document's BookID, so it is cached per document: one
            # shared entry would be read by another document and refused as another's answer
            return f"{key_basis}|book:{book}"
        return key_basis

    @staticmethod
    def _base64_key_basis(prompt: str, image_base64: str) -> str:
        """What a base64 vision request is keyed on: the prompt and a short hash of the image."""
        import hashlib

        return f"{prompt}:img_{hashlib.sha256(image_base64.encode()).hexdigest()[:16]}"

    def request_id_for(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        cache_type: str = "default",
        temperature: float = 0.1,
    ) -> Optional[str]:
        """The RequestID ``extract_json(prompt, system_prompt, cache_type=...)`` asks with and
        checks its answer against (a request-bound kind: derived from its cache key), or None for
        a kind that carries none (nothing echoes an id then, so none may be recorded).
        """
        _, _, rid = self._stored_identity(
            prompt, system_prompt, cache_type, temperature, None
        )
        return rid or None

    def vision_base64_request_id(
        self,
        prompt: str,
        image_base64: str,
        cache_type: str,
        system_prompt: Optional[str] = None,
    ) -> Optional[str]:
        """The RequestID ``extract_json_with_image_base64(prompt, image_base64, cache_type=...)``
        asks with (see ``vision_request_id`` for the URL variant): for provenance."""
        basis = self._vision_key_basis(
            self._base64_key_basis(prompt, image_base64), cache_type
        )
        _, _, rid = self._identity(prompt, system_prompt, cache_type, None, basis)
        return rid or None

    def vision_request_id(
        self,
        prompt: str,
        image_url: str,
        cache_type: str,
        system_prompt: Optional[str] = None,
    ) -> Optional[str]:
        """The RequestID ``extract_json_with_image(prompt, image_url, cache_type=...)`` asks with
        and checks its answer against (``_vision_proof``), or None for a kind that carries none.
        The answer comes back WITHOUT the echoed id (``request_identity.verify`` removes it), so a
        caller recording provenance asks here. Deterministic: the same request, same id, in the
        same book scope as the call. Only for ``extract_json_with_image`` (URL): the base64 variant
        keys its request differently, so its id is not this one."""
        basis = self._vision_key_basis(f"{prompt}:{image_url}", cache_type)
        _, _, rid = self._identity(prompt, system_prompt, cache_type, None, basis)
        return rid or None

    def _vision_proof(
        self,
        result: Any,
        ids: Tuple[str, str],
        cache: Any,
        cache_key: str,
        cache_type: str,
        use_cache: bool = True,
    ) -> Any:
        """The answer without its identity fields, once it is proven to be THIS request's.

        * ``mismatch`` (it belongs to another request): evicted, never used (GrokIdentityError);
        * ``missing`` (not echoed): accepted, said so once, and cached MARKED unproven
          (``request_identity.mark_unproven``) so a re-read is ``unproven`` - not re-alerted, and
          never mistaken for an answer that echoed;
        * ``unverifiable`` (not an object) / ``unproven``: accepted.
        A kind with no identity (ids empty) is returned as read."""
        bid, rid = ids
        if not rid or not isinstance(result, dict):
            return result
        shown, status = request_identity.verify(dict(result), bid, rid)
        if status in ("ok", "unproven"):
            return shown
        self._observe_identity(status, cache_type, rid, retried=True)
        if status == "mismatch":
            cache.pop(cache_key, None)  # never read again: the next pass asks afresh
            raise GrokIdentityError(
                f"Answer identity mismatch for a {cache_type} vision request "
                f"(RequestID {rid}): the answer belongs to another request"
            )
        if use_cache and not _cache_globally_disabled():  # status == "missing"
            cache[cache_key] = request_identity.mark_unproven(shown, rid)
        return shown

    def _vision_read(
        self,
        cache: Any,
        cache_key: str,
        cache_type: str,
        prompt: str,
        temperature: float,
        value: Any,
    ) -> Any:
        """A cached vision answer ``value``: the parsed object (a live answer), or text (a batch
        answer), parsed now."""
        if not isinstance(value, str):
            return value
        content = self._sanitize_json_response(self._strip_markdown_wrapper(value))
        try:
            return self._parse_image_json(content, cache_type, prompt, temperature)
        except GrokAPIError:
            cache.pop(cache_key, None)  # never read again; the next pass asks again
            raise

    def _fetch_image_as_data_url(
        self, image_url: str, timeout: Optional[float] = None
    ) -> str:
        """SSRF-safe download of an image (``timeout`` seconds, default the image fetcher's),
        returned as a base64 data URL."""
        import base64

        # SSRF-safe fetch: image_url is UNTRUSTED (built from scraped page HTML / LLM / search
        # results), so it MUST NOT be a raw session.get. Route through images.fetch_image_bytes:
        # clean_url (http(s) + reject loopback/private/link-local/cloud-metadata hosts) +
        # resolved_host_is_safe (DNS-rebinding) + allow_redirects=False (a redirect could bounce a
        # clean host to 169.254.169.254) + byte cap + image content-type/magic-byte validation.
        from src.extraction.images import fetch_image_bytes_with_reason

        img_bytes, ext, reason = fetch_image_bytes_with_reason(image_url, timeout)
        if not img_bytes:
            # Specific reason (ssrf_blocked / not_an_image / fetch_error / too_large / bad_status)
            # instead of the old conflated 'ssrf_or_invalid' — so a real SSRF block is
            # distinguishable from a benign not-an-image page URL (the common OpenSERP case).
            observe(
                "vision",
                "image_blocked",
                status="warn",
                reason=reason,
                url=str(image_url)[:120],
            )
            raise GrokAPIError(
                f"Image fetch blocked or not a valid image (reason={reason}): {image_url}"
            )
        content_type = {
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "tif": "image/tiff",
            "tiff": "image/tiff",
            "png": "image/png",
            "gif": "image/gif",
        }.get((ext or "jpeg").lstrip(".").lower(), "image/jpeg")
        img_base64 = base64.b64encode(img_bytes).decode("utf-8")
        image_data_url = f"data:{content_type};base64,{img_base64}"
        logger.debug(
            "Downloaded image: %d bytes, type: %s", len(img_bytes), content_type
        )
        return image_data_url

    def _parse_image_json(
        self, content: str, cache_type: str, prompt: str, temperature: float
    ) -> Any:
        """Parse a sanitized vision JSON response, logging a cache-clear hint on error."""
        try:
            result = json.loads(content)
        except json.JSONDecodeError as e:
            clear_cmd = self._make_cache_clear_command(cache_type, prompt, temperature)
            logger.error(f"💡 Clear cache: {clear_cmd}")
            raise GrokAPIError(
                f"Failed to parse JSON response: {e}\nContent: {content[:500]}"
            ) from e
        return result

    def _strip_markdown_wrapper(self, response: str) -> str:
        """The JSON in a model answer (``json_payload``): a fenced block anywhere, or the first
        JSON value in prose ("**JSON Response:** {...}")."""
        return json_payload(response)

    _VALID_ESCAPES = frozenset('"\\/bfnrt')
    _CTRL_ESCAPE = {"\t": "\\t", "\n": "\\n", "\r": "\\r"}

    def _sanitize_json_response(self, response: str) -> str:
        """Sanitize JSON response by removing control chars and fixing invalid escapes."""
        from src.utils.batch_api import strip_control_chars

        # Remove non-whitespace control characters — shared single source of truth
        response = strip_control_chars(response)

        result = []
        i = 0
        in_string = False
        n = len(response)
        while i < n:
            ch = response[i]
            if not in_string:
                if ch == '"':
                    in_string = True
                result.append(ch)
                i += 1
            else:
                i, in_string = self._sanitize_string_char(
                    response, i, n, result, in_string
                )
        return "".join(result)

    def _sanitize_string_char(
        self, response: str, i: int, n: int, result: list, in_string: bool
    ) -> tuple:
        """Process one character inside a JSON string. Returns (new_i, in_string)."""
        ch = response[i]
        if ch == '"':
            result.append(ch)
            return i + 1, False
        if ch == "\\" and i + 1 < n:
            return self._sanitize_escape(response, i, n, result)
        if ch in self._CTRL_ESCAPE:
            result.append(self._CTRL_ESCAPE[ch])
        else:
            result.append(ch)
        return i + 1, in_string

    @staticmethod
    def _sanitize_escape(response: str, i: int, n: int, result: list) -> tuple:
        """Handle an escape sequence inside a JSON string. Returns (new_i, True)."""
        nxt = response[i + 1]
        if nxt in GrokClient._VALID_ESCAPES:
            result.append(response[i : i + 2])
            return i + 2, True
        if (
            nxt == "u"
            and i + 5 < n
            and all(c in "0123456789abcdefABCDEF" for c in response[i + 2 : i + 6])
        ):
            result.append(response[i : i + 6])
            return i + 6, True
        # Invalid escape: keep it as a literal backslash (escaped), the same policy as the shared
        # batch_api.fix_json_escapes - it used to DROP the backslash here ("C:\dir" -> "C:dir")
        # while the other readers kept it, so one answer read two ways
        result.append("\\\\")
        return i + 1, True

    def _make_cache_clear_command(
        self, cache_type: str, prompt: str, temperature: float
    ) -> str:
        """Generate cache clearing command for specific entry."""
        cache = self._get_cache(cache_type)
        cache_key = self._make_cache_key(
            prompt, temperature, self._get_model(cache_type)
        )
        cache_dir = getattr(cache, "directory", "unknown")
        return (
            f'python3 -c "from diskcache import Cache; '
            f"c=Cache('{cache_dir}'); "
            f"c.pop('{cache_key}', None); "
            f"print('Cache entry cleared')\""
        )

    def _handle_short_response_error(
        self,
        response: str,
        error_msg: str,
        cache_type: str,
        prompt: str,
        temperature: float,
        cache_key: Optional[str] = None,
    ) -> None:
        """Handle short/invalid response errors with auto-clear. ``cache_key`` is the key the
        answer was stored under (stable override or system-prompt-inclusive hash): without it
        the 3-argument recompute names another entry and the bad answer stays cached."""
        logger.error(
            "API returned short/invalid response (%d chars) — cache cleared, will retry",
            len(response),
        )
        logger.debug("Response: %s", response)

        # Auto-clear corrupted cache entry
        cache = self._get_cache(cache_type)
        cache_key = cache_key or self._make_cache_key(
            prompt, temperature, self._get_model(cache_type)
        )
        cache.pop(cache_key, None)

        raise _parse_error(
            f"API returned invalid response: {error_msg}. Response: {response[:200]}",
            response,
        )

    def _handle_truncation_error(
        self,
        response: str,
        error_msg: str,
        cache_type: str,
        prompt: str,
        temperature: float,
        cache_key: Optional[str] = None,
        system_prompt: Optional[str] = None,
    ) -> None:
        """Handle truncated response errors with auto-clear."""
        response_len = len(response)
        # ALWAYS evict the poisoned cache entry before raising — chat_completion caches `response`
        # BEFORE extract_json parses it, so a cached truncated response would cache-HIT on a re-run
        # (same stable cache_key) and re-truncate forever. The >100K case needs eviction MORE, not
        # less: previously cache.pop lived only in the <100K else-branch, so a large truncated
        # response was never evicted and its event could never be re-extracted.
        cache = self._get_cache(cache_type)
        cache_key = cache_key or self._make_cache_key(
            prompt, temperature, self._get_model(cache_type), system_prompt or ""
        )
        evicted = cache.pop(cache_key, None) is not None
        if response_len > 100000:
            logger.error(
                "Response truncated at %d chars — likely hit max_tokens limit (manual split needed); "
                "poisoned cache entry evicted=%s",
                response_len,
                evicted,
            )
        else:
            logger.error(
                "Response truncated at %d chars — transient API error, cache cleared (%s), will retry",
                response_len,
                evicted,
            )
        observe(
            "grok",
            "truncation_cache_evicted",
            status="ok",
            len=response_len,
            evicted=evicted,
        )

        logger.debug("JSON error: %s", error_msg)
        logger.debug("Last 200 chars: ...%s", response[-200:])
        raise GrokTruncationError(
            f"API response truncated at {response_len} chars. "
            f"{'Likely transient API error - retry may succeed.' if response_len < 100000 else 'Consider splitting chapter.'}"
        )

    def _decode_all_objects(self, response: str) -> "Tuple[list, bool]":
        """Decode every concatenated top-level JSON value in `response` (via raw_decode).

        RESILIENT: if a later chunk is malformed/truncated (the realistic model failure — a valid
        object #1 followed by a cut-off object #2), KEEP the objects decoded so far rather than
        losing everything. Returns (objects, had_trailing_garbage).
        """
        decoder = json.JSONDecoder()
        idx, n, objects = 0, len(response), []
        truncated = False
        while idx < n:
            while idx < n and response[idx] in " \t\r\n":
                idx += 1
            if idx >= n:
                break
            try:
                obj, end = decoder.raw_decode(response, idx)
            except ValueError:
                # a malformed/truncated tail — stop here, keep what we have, flag the loss
                truncated = True
                break
            objects.append(obj)
            idx = end
        return objects, truncated

    @staticmethod
    def _concat_lost(what: str, reason: str, response: str, **fields: Any) -> None:
        """A concatenated Grok answer that could not be recovered was dropped: say so loudly."""
        observe_error(
            "grok",
            "concat_json_unrecoverable",
            note=f"a concatenated Grok answer {what} and was dropped; the caller's own alert "
            "names the event. Re-run the phase for the book (the answer is asked again)",
            reason=reason,
            length=len(response),
            book=current_book.get() or "",
            **fields,
        )

    def _merge_concatenated_json(self, response: str) -> Optional[Dict[str, Any]]:
        """Parse a response containing MULTIPLE concatenated top-level JSON objects and merge them
        into one dict. For each key, list values are concatenated (the common case: one
        {"people":[...]} per sub-event) and non-list values keep the first seen.

        RESILIENT to a malformed/truncated tail: as long as AT LEAST ONE object decoded AND there
        was extra data (either a 2nd object or a trailing-garbage flag), merge what decoded. This
        recovers a valid object #1 even when object #2 is cut off (the groups=0 data-loss, 2026-10-29)
        instead of discarding everything. Returns None only when nothing usable decoded.
        """
        try:
            objects, truncated = self._decode_all_objects(response)
        except (
            Exception
        ) as merge_exc:  # noqa: BLE001 - repair must never raise; caller falls through
            self._concat_lost(
                "could not be decoded", type(merge_exc).__name__, response
            )
            return None
        # Only engage on genuine concatenation: >=2 objects, OR 1 object + trailing garbage
        # (a single clean object is the normal path and must fall through to the caller).
        if not objects or (len(objects) < 2 and not truncated):
            # PATTERN-8: `not objects AND truncated` means the response HAD extra/trailing data
            # (so it was meant to be concatenated JSON) yet NOTHING decoded — a total loss, not
            # a normal single-object fall-through. Make that loud. The recoverable-partial path
            # already warns via grok.concat_json_truncated (do NOT duplicate).
            if truncated:
                self._concat_lost(
                    "could not be recovered", "no_objects_decoded", response
                )
            return None
        if truncated:
            observe_warn(
                "grok",
                "concat_json_truncated",
                recovered_objects=len(objects),
                note="a later concatenated object was malformed/truncated; recovered the "
                "valid earlier ones instead of dropping all",
            )
        merged = self._merge_object_list(objects)
        if not merged:
            # Objects decoded but merged to nothing usable — a total concat-JSON loss. Loud.
            self._concat_lost(
                "merged to nothing", "merged_empty", response, objects=len(objects)
            )
            return None
        return merged

    def _merge_object_list(self, objects: list) -> Dict[str, Any]:
        """Merge a list of dict objects: list-valued keys concatenated, scalars keep-first."""
        merged: Dict[str, Any] = {}
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            for k, v in obj.items():
                if isinstance(v, list) and isinstance(merged.setdefault(k, []), list):
                    merged[k].extend(v)
                elif k not in merged:
                    merged[k] = v
                elif merged[k] != v:
                    # the later answer is dropped (keep-first): say so, it is lost data
                    observe_warn_counted(
                        "grok",
                        "merge_scalar_conflict",
                        key=(k,),
                        field=k,
                        note="concatenated JSON objects disagree on a scalar field; the first "
                        "value was kept, the later one dropped. Check the Grok answer if it repeats",
                    )
        return merged

    def _try_repair_json(
        self, response: str, error_msg: str
    ) -> Optional[Dict[str, Any]]:
        """Attempt to repair malformed JSON response."""
        # Fix 0: concatenated top-level objects (Grok sometimes emits one {...} PER sub-event
        # instead of a single doc -> json.loads raises "Extra data"). Decode every object and MERGE
        # list-valued keys (e.g. {"people":[..]}{"people":[..]} -> {"people":[.. ..]}). This was a
        # silent data-loss site: the people batch zeroed 82->0 on exactly this (XChannel-8).
        if "Extra data" in error_msg:
            merged = self._merge_concatenated_json(response)
            if merged is not None:
                logger.info("✓ JSON repaired (merged concatenated top-level objects)")
                return merged

        if "Invalid" not in error_msg or "escape" not in error_msg:
            return None

        logger.debug("Attempting to fix invalid escape sequences...")

        from src.utils.batch_api import fix_json_escapes

        # Fix 1: Double-escape invalid backslashes
        repaired = fix_json_escapes(response)
        try:
            result = json.loads(repaired)
            logger.info("✓ JSON repaired (double-escaped invalid backslashes)")
            return result
        except json.JSONDecodeError:
            pass

        # Fix 2: Remove invalid backslashes entirely
        try:
            ultra_clean = fix_json_escapes(response, drop=True)
            result = json.loads(ultra_clean)
            logger.info("✓ JSON repaired (removed invalid backslashes)")
            return result
        except json.JSONDecodeError:
            pass

        # Fix 3: Remove escaped brackets
        try:
            cleaned = response.replace(r"\[", "[").replace(r"\]", "]")
            result = json.loads(cleaned)
            logger.info("✓ JSON repaired (removed escaped brackets)")
            return result
        except json.JSONDecodeError:
            pass

        return None

    def _evict_and_retry_json(
        self,
        prompt: str,
        system_prompt: Optional[str],
        temperature: float,
        cache_type: str,
        cache_key: Optional[str],
    ) -> Dict[str, Any]:
        """Evict the (poisoned/short) cached entry and re-run extract_json fresh (use_cache=False,
        _retried=True so it can't recurse again). Shared by the poisoned-cache + short-response
        guards."""
        cache = self._get_cache(cache_type)
        evict_key = cache_key or self.cache_key_for(
            prompt, system_prompt, cache_type, temperature
        )
        cache.pop(evict_key, None)
        return self._extract_json(
            prompt,
            system_prompt,
            temperature,
            False,
            cache_type,
            _retried=True,
            cache_key=cache_key,
        )

    def extract_json(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        use_cache: bool = True,
        cache_type: str = "default",
        cache_key: Optional[str] = None,
        book: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get a JSON answer from Grok - for a book-bound kind, one PROVEN to answer this request.

        ``book`` - the request's book (else the ``current_book`` context). It scopes the cache
        (``books/<book>/<kind>``) and, for a ``request_identity.BOOK_BOUND`` kind, the prompt is
        stamped with the BookID + RequestID and the answer must echo both (live or cached):

        * ``mismatch`` (the answer belongs to another request) - evicted and asked once more; a
          second mismatch raises ``GrokAPIError``: such an answer is never used;
        * ``missing`` (not echoed) - asked once more; then accepted with a warning;
        * ``unverifiable`` (not a JSON object) - accepted with a warning.

        Other arguments: see ``_extract_json``.
        """
        with book_scope(book):
            if cache_key is None and cache_type in request_identity.REQUEST_BOUND:
                # A request-only kind (Phase 3, task 1.7) is cached under the key of the request
                # AS IT WAS before it carried an identity: its prompt now ends in the identity
                # block, which would change the key and make every answer cached so far (the
                # equipment disambiguations and source re-checks of Phase 2 among them) a paid
                # miss. The RequestID is derived from this key, so it stays stable.
                cache_key = self._make_cache_key(
                    prompt,
                    temperature,
                    self._get_model(cache_type),
                    system_prompt or "",
                )
            asked, bid, rid = self._identity(
                prompt, system_prompt, cache_type, None, cache_key
            )
            ask = _Ask(
                asked, system_prompt, temperature, use_cache, cache_type, cache_key
            )
            result = self._extract_json(*ask.args, cache_key=cache_key)
            if not rid:
                return result
            result, status = request_identity.verify(result, bid, rid)
            if status in ("mismatch", "missing") and self._reask_on(
                status, ask, rid, bool(bid)
            ):
                result = self._extract_json(*ask.args, cache_key=cache_key)
                result, status = request_identity.verify(result, bid, rid)
            return self._settle_identity(result, status, ask, (bid, rid))

    def _ask_key(self, ask: "_Ask") -> str:
        return ask.cache_key or self.cache_key_for(
            ask.prompt, ask.system_prompt, ask.cache_type, ask.temperature
        )

    def _reask_on(
        self, status: str, ask: "_Ask", rid: str, ids_have_book: bool = True
    ) -> bool:
        """Evict an unproven answer to ask again - once (True) - or not (False).

        In BATCH mode an evicted answer is re-queued (the re-ask raises BatchModeCollecting) and a
        paid answer is lost, so: a ``missing`` echo is not re-asked there (accepted, below), and a
        ``mismatch`` is re-asked once per key across cycles - a second one raises."""
        key = self._ask_key(ask)
        if status == "missing" and not ids_have_book:
            # a request-only kind (Phase 3): an answer that did not echo is accepted at once -
            # asking again would double the spend of a kind the model may never echo
            return False
        if self.batch_mode:
            if status == "missing":
                return False
            with self._cache_lock:
                if key in self._identity_reasked:
                    return False
                self._identity_reasked.add(key)
        self._observe_identity(status, ask.cache_type, rid, retried=False)
        self._get_cache(ask.cache_type).pop(key, None)
        return True

    def _settle_identity(
        self, result: Any, status: str, ask: "_Ask", ids: Tuple[str, str]
    ) -> Any:
        """The final verdict: raise on a mismatch; accept anything else. An accepted answer that
        did not echo its identity is cached MARKED unproven (``request_identity.mark_unproven``),
        so a re-run reads it as ``unproven`` without re-asking (and paying) - never stamped with
        the echo fields, which would make it read as proven."""
        rid = ids[1]
        if status == "ok":
            with self._cache_lock:
                self._identity_reasked.discard(self._ask_key(ask))
            return result
        if status in ("unverifiable", "unproven"):
            # a non-object answer, or one accepted unproven before (alerted then): not an alert
            # per read
            logger.debug("identity %s: %s request %s", status, ask.cache_type, rid)
            return result
        self._observe_identity(status, ask.cache_type, rid, retried=True)
        if status == "mismatch":
            # never leave the wrong answer cached: the next read asks afresh
            self._get_cache(ask.cache_type).pop(self._ask_key(ask), None)
            raise GrokIdentityError(
                f"Answer identity mismatch for a {ask.cache_type} request (RequestID {rid}): "
                "the answer belongs to another request"
            )
        if ask.use_cache and not _cache_globally_disabled():  # status == "missing"
            body = request_identity.mark_unproven(result, rid)
            self._get_cache(ask.cache_type)[self._ask_key(ask)] = json.dumps(
                body, ensure_ascii=False
            )
        return result

    def _observe_identity(
        self, status: str, cache_type: str, rid: str, retried: bool
    ) -> None:
        """OBSERV grok.identity_<status>: an answer not proven to be this request's. A mismatch
        that is final is an error each time. The rest are counted per (status, kind, action) on
        this client: the first and every 25th warn, and every ``IDENTITY_UNPROVEN_ERROR_AT``-th
        escalates to an error (the model is not echoing: the defence is off for that kind).
        """
        action = (
            "raise"
            if status == "mismatch" and retried
            else ("accept" if retried else "re-ask")
        )
        if action == "raise":
            observe_error(
                "grok",
                f"identity_{status}",
                cache_type=cache_type,
                request_id=rid,
                action=action,
            )
            return
        with GrokClient._stats_lock:
            counts = self.__dict__.setdefault("_identity_counts", {})
            n = counts[(status, cache_type, action)] = (
                counts.get((status, cache_type, action), 0) + 1
            )
        if n == 1 or n % 25 == 0:
            observe_warn(
                "grok",
                f"identity_{status}",
                cache_type=cache_type,
                request_id=rid,
                action=action,
                count=n,
                note="An answer did not prove it belongs to its request (see status/action); "
                "counted per kind - check the kind's prompt if it repeats",
            )
        if n % IDENTITY_UNPROVEN_ERROR_AT == 0:
            observe_error(
                "grok",
                f"identity_{status}_repeated",
                cache_type=cache_type,
                count=n,
                note=f"{n} answers of this kind were not proven to belong to their requests: "
                "the injection/mis-mapping defence is effectively off for it. Check that the "
                "model echoes the identity block (prompt) and the batch result ids",
            )

    def _extract_json(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        use_cache: bool = True,
        cache_type: str = "default",
        _retried: bool = False,
        cache_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Get JSON response from Grok API (the prompt as asked; no identity check).

        Args:
            prompt: User prompt
            system_prompt: Optional system prompt
            temperature: Sampling temperature
            use_cache: Whether to use cache
            cache_type: Cache type (events, dates, places, people, etc.)
            cache_key: Optional STABLE cache key override (see chat_completion) — used
                when the prompt carries non-deterministic context but the request's
                logical identity is stable (e.g. supplemental across submit/retrieve).

        Returns:
            Parsed JSON response
        """
        use_cache = use_cache and not _cache_globally_disabled()
        response = self.chat_completion(
            prompt, system_prompt, temperature, use_cache, cache_type, cache_key
        )

        # Poisoned-cache / short-response guard: evict + retry once on a non-JSON or too-short body.
        if self._should_evict_and_retry(response, use_cache, _retried):
            return self._evict_and_retry_json(
                prompt, system_prompt, temperature, cache_type, cache_key
            )

        # Clean and sanitize response
        payload = self._strip_markdown_wrapper(response)
        had_markdown = payload != response.strip()
        if had_markdown:
            self._bump("_json_markdown_stripped")
        response = self._sanitize_json_response(payload)

        # Try to parse
        try:
            result = json.loads(response)
            if not had_markdown:
                self._bump("_json_clean")
            return result
        except json.JSONDecodeError as e:
            return self._handle_json_decode_error(
                response,
                e,
                cache_type,
                prompt,
                temperature,
                _retried,
                cache_key=cache_key,
                system_prompt=system_prompt,
            )

    def _should_evict_and_retry(
        self, response: str, use_cache: bool, _retried: bool
    ) -> bool:
        """True if ``response`` looks poisoned (non-JSON) or suspiciously short (invalid JSON) and a
        retry hasn't already been attempted — the caller then evicts + re-fetches once. Extracted
        from extract_json to keep it below the C gate."""
        if _retried:
            return False
        payload = json_payload(response)
        if use_cache and response.strip() and not _starts_as_json(payload):
            # no JSON anywhere in it (prose wrapping JSON is fine: json_payload finds it)
            logger.warning(
                "Poisoned cache entry detected (%d chars, starts with '%s'), clearing",
                len(response),
                response.strip()[:20],
            )
            return True
        if len(payload) < 500 and not _parses(payload):
            logger.warning(
                "Short response (%d chars), clearing cache and retrying",
                len(response),
            )
            return True
        return False

    def _handle_json_decode_error(
        self,
        response,
        e,
        cache_type,
        prompt,
        temperature,
        _retried,
        cache_key=None,
        system_prompt=None,
    ) -> Dict[str, Any]:
        """Handle a JSON parse failure: account short/truncated responses (auto-clearing cache),
        attempt a repair, and if nothing works clear the entry + raise GrokAPIError. ``cache_key`` /
        ``system_prompt`` are threaded so eviction targets the SAME key chat_completion stored (the
        stable-key override, or the system_prompt-inclusive hash) — not a plain 3-arg recompute.
        """
        error_msg = str(e)
        # Resolve the SAME cache key chat_completion stored (stable override, else system_prompt-
        # inclusive hash) so every eviction below targets the right entry.
        resolved_key = cache_key or self._make_cache_key(
            prompt, temperature, self._get_model(cache_type), system_prompt or ""
        )

        # Handle short responses (auto-clear cache)
        if len(response) < 500 and not _retried:
            self._handle_short_response_error(
                response, error_msg, cache_type, prompt, temperature, resolved_key
            )

        # Handle truncated responses (auto-clear cache)
        # a truncation cuts JSON short, so it STARTS as JSON: a body that does not (prose, even
        # prose quoting "[1]") is a parse failure - the chunk halver would split and re-ask it down
        # to single items. And it fails at its END: an error mid-document ("[052]", a missing
        # comma) is malformed JSON - re-asking returns the same answer, so it was evicted and
        # re-asked every batch round (chapter 8, 2026-11-14); it goes to the repair below.
        if _starts_as_json(response) and _cut_short(response, e):
            self._bump("_json_truncated")
            self._handle_truncation_error(
                response, error_msg, cache_type, prompt, temperature, resolved_key
            )

        # Try to repair JSON
        repaired = self._try_repair_json(response, error_msg)
        if repaired is not None:
            self._bump("_json_repaired")
            return repaired

        # All repair attempts failed — auto-clear so retry gets fresh response. Evict the RESOLVED
        # key (stable-override/system_prompt-inclusive) in addition to the legacy 2-arg clear.
        self._bump("_json_failed")
        self._get_cache(cache_type).pop(resolved_key, None)
        self.clear_cache_entry(prompt, cache_type, temperature)
        # PATTERN-8: a total JSON parse-loss at the point of loss must be a LOUD canonical OBSERV
        # (not just the generic GrokAPIError) so the drop is greppable/alertable. Fail-safe.
        observe_error(
            "grok",
            "json_failed",
            note="Grok's answer was not valid JSON even after repair and was evicted from the "
            "cache; the caller's own alert names the event. Re-run the phase for the book, and "
            "check the Grok model if it repeats",
            reason=type(e).__name__,
            length=len(response),
            cache_type=cache_type,
            book=current_book.get() or "",
        )
        raise _parse_error(
            f"Failed to parse JSON response: {e}\n"
            f"Response length: {len(response)} chars\n"
            f"First 500 chars: {response[:500]}\n"
            f"Last 500 chars: {response[-500:]}",
            response,
        ) from e

    def _evict_invalid_structured(
        self, prompt, system_prompt, cache_type, cache, cache_key, schema, error
    ) -> None:
        """An answer (paid for) that does not fit ``schema``. The FIRST time per cache key per
        process both cache entries it may sit under are evicted, so the next pass asks once more
        (a one-off malformed answer). The second time the answer is KEPT in the cache as evidence
        (a re-read costs nothing, a re-ask is paid again) and stays out of the record because the
        caller raises; ONE actionable ``structured_invalid`` error names the kind and schema.
        """
        with self._cache_lock:
            first = cache_key not in self._structured_reasked
            self._structured_reasked.add(cache_key)
            alert = not first and cache_key not in self._structured_alerted
            if alert:
                self._structured_alerted.add(cache_key)
        if first:
            cache.pop(cache_key, None)
            cache.pop(self.cache_key_for(prompt, system_prompt, cache_type, 0.1), None)
            logger.warning(
                "Structured answer for %s (%s) does not fit the schema (%d errors); evicted, "
                "asking once more",
                schema.__name__,
                cache_type,
                error.error_count(),
            )
            return
        if alert:
            observe_error(
                "grok",
                "structured_invalid",
                cache_type=cache_type,
                schema=schema.__name__,
                errors=error.error_count(),
                note=f"{cache_type}: Grok's answer fits {schema.__name__} neither first time nor on "
                "its one re-ask; the answer is kept cached as evidence, NOT used, and not asked "
                "again this process. The prompt or the schema is wrong: fix it, then clear that "
                "cache entry",
            )

    def extract_structured(
        self,
        prompt: str,
        schema: type[BaseModel],
        system_prompt: Optional[str] = None,
        use_cache: bool = True,
        cache_type: str = "default",
    ) -> BaseModel:
        """
        Get structured output from Grok API.

        Falls back to JSON parsing with schema validation since xAI SDK
        structured outputs may not be fully reliable yet.

        Args:
            prompt: User prompt
            schema: Pydantic model class defining the output structure
            system_prompt: Optional system prompt
            use_cache: Whether to use cache
            cache_type: Cache type (events, dates, places, people, etc.)

        Returns:
            Pydantic model instance matching the schema
        """
        use_cache = use_cache and not _cache_globally_disabled()
        # Get cache for this type
        cache = self._get_cache(cache_type)

        # Check cache
        # the system prompt is NOT in this key (constant per kind; adding it would make every
        # stored people/places answer miss once, paid again)
        cache_key = self._make_cache_key(
            f"{prompt}:{schema.__name__}", 0.1, self._get_model(cache_type)
        )

        if use_cache and cache_key in cache:
            logger.info("Cache hit for %s", schema.__name__)
            cached_data = cache[cache_key]
            if isinstance(cached_data, str):
                cached_data = json.loads(cached_data)
            return schema.model_validate(cached_data)

        logger.info("Calling Grok API for %s", schema.__name__)

        # Use regular JSON extraction with higher token limit
        json_response = self.extract_json(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=0.1,
            # live: this method caches the PARSED answer (below). Batch mode: the request is
            # queued under extract_json's own key and the batch writes its answer there, so that
            # key must be read (and the request answered once) - use_cache=False never consumed
            # the paid answer and re-queued the request every round
            use_cache=use_cache and self.batch_mode,
            cache_type=cache_type,
        )

        # Validate and parse with Pydantic
        try:
            parsed = schema.model_validate(json_response)
        except ValidationError as e:
            self._evict_invalid_structured(
                prompt, system_prompt, cache_type, cache, cache_key, schema, e
            )
            raise

        # Cache the result (respect use_cache so GROK_CACHE_DISABLED suppresses writes too —
        # the read above is already gated; an unconditional write here would repopulate a cache
        # we were explicitly told not to trust).
        if use_cache:
            cache[cache_key] = json.dumps(parsed.model_dump())

        return parsed


# --- The credit gate for EVERY billed xAI call (owner 2026-12-03) --------------------------------
# GrokClient's live calls (``_reserve_live``) and batches (``submit_batch``) and the billed calls
# made without a GrokClient (the start-up model probes, speech-to-text, the trigger Lambda's
# sameness question: ``one_shot_chat`` / ``billed_post``) reserve here, so cost.credit_gating
# holds all Grok spend. tests/unit/test_billed_xai_calls.py fails on a billed endpoint called
# from anywhere else.

# The one xAI host setting lives in a light module (no pydantic/tenacity) so the batch poller
# Lambda can build a URL without importing this one; re-exported here for every caller.
from src.utils.xai_host import (  # noqa: E402
    DEFAULT_CHAT_URL,  # noqa: F401 - re-exported
    api_root,  # noqa: F401 - re-exported
    chat_url,
    require_https,
)


def never_sent(error: BaseException) -> bool:
    """The request certainly never reached xAI, so nothing can have been billed: a connect
    timeout, a refused connection or failed DNS, a TLS/proxy failure, or a request that could not
    be built. Any other failure may have been answered (and billed) after it was sent.
    """
    if isinstance(
        error,
        (
            requests.ConnectTimeout,
            requests.exceptions.SSLError,
            requests.exceptions.ProxyError,
            requests.exceptions.InvalidURL,
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
            requests.exceptions.InvalidHeader,
        ),
    ):
        return True
    if isinstance(error, requests.ConnectionError):
        from urllib3.exceptions import NewConnectionError  # NameResolutionError is one

        reason = getattr(error.args[0], "reason", None) if error.args else None
        return isinstance(reason, NewConnectionError)
    return False


def _gate_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The config the gate reads; loaded when the caller has none (a config that cannot be read
    raises, so nothing billed is sent unchecked)."""
    if config is not None:
        return config
    from src.utils.config import load_config

    try:
        return load_config()
    except Exception as e:
        observe_error(
            "credit_gate",
            "config_unreadable",
            error=type(e).__name__,
            note="a billed Grok call was not sent: config.yaml (cost.credit_gating, the budget) "
            "could not be read, so the credit gate cannot check it. Fix config.yaml in the "
            "image / Lambda package, then re-run the step",
        )
        raise


def estimate_chat_usd(
    messages: list,
    model: str,
    config: Optional[Dict[str, Any]],
    *,
    is_batch: bool = False,
    output_tokens: Optional[int] = None,
) -> float:
    """One chat request's estimated USD cost (the ONE estimate for every gate): input tokens ~
    characters / 4 (an image counts ``_IMAGE_CHARS``), plus the output allowance - the request's
    own ``max_tokens`` when it sets one, else ``GROK_EST_OUTPUT_TOKENS`` (default 2000;
    extractions are structured JSON, typically well under it)."""
    from src.utils import credit_gate

    if output_tokens is None:
        output_tokens = int(os.getenv("GROK_EST_OUTPUT_TOKENS", "2000"))
    chars = sum(
        len(_message_text(m)) + _IMAGE_CHARS * _message_images(m) for m in messages
    )
    return credit_gate.estimate_cost_usd(
        max(chars // 4, 1),
        output_tokens,
        model=model,
        is_batch=is_batch,
        config=config,
    )


def reserve_or_stop(
    estimate: Callable[[Optional[Dict[str, Any]]], float],
    config: Optional[Dict[str, Any]],
    what: str,
) -> float:
    """Reserve a billed call's estimated cost against the cluster-wide budget before it is made.
    Over budget (or a budget that cannot be confirmed) stops the run as out of funds
    (``credit_gate.held_stop_class``: the book is held and resumes after a top-up), like an xAI
    402. No-op (no AWS call, no estimate) unless ``cost.credit_gating`` is on. Returns the amount
    reserved (0.0 when not gating), for ``release_reservation`` if the call is not billed.
    """
    from src.utils import credit_gate

    if not credit_gate.gating_configured(config):
        return 0.0
    est = estimate(config)
    if not credit_gate.reserve(est, config=config):
        grok_models.stop_run(
            credit_gate.held_stop_class(config),
            "credit_gate",
            f"the credit gate held {what} (est ${est:.4f}): over cost.budget_usd, no or an "
            "unreadable budget, or the spend counter unreachable - see the credit_gate alert "
            "for which",
        )
    return est


def release_reservation(reserved: float, config: Optional[Dict[str, Any]]) -> None:
    """Give back a reservation whose call was not billed (not connected, or an error answer)."""
    if reserved:
        from src.utils import credit_gate

        credit_gate.release(reserved, config=config)


def billed_post(
    url: str,
    *,
    api_key: str,
    estimate: Callable[[Optional[Dict[str, Any]]], float],
    what: str,
    config: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
    **body: Any,
) -> requests.Response:
    """ONE billed xAI POST made without a GrokClient, through the credit gate: reserved before it
    is sent, given back when it never connected or xAI answered with an error (an error answer is
    not billed); a read timeout keeps the reservation (it may have been answered and billed).
    ``body``: ``json=`` or ``data=``/``files=`` for ``requests.post``. Returns the response for the
    caller to read (status checks are the caller's)."""
    require_https(url, what)
    grok_models.ensure_running()  # a stopped run makes no more billed calls
    config = _gate_config(config)
    reserved = reserve_or_stop(estimate, config, what)
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            **body,
        )
    except Exception as e:
        # released only when the request certainly never left; a read timeout or a connection
        # dropped after a (large) upload may have been answered and billed: kept (over, never
        # under)
        unsent = never_sent(e)
        if unsent:
            release_reservation(reserved, config)
        _billed_call_said(
            what, reserved, type(e).__name__, released=unsent and bool(reserved)
        )
        raise
    released = resp.status_code >= 400  # an error answer is not billed
    if released:
        release_reservation(reserved, config)
    _billed_call_said(
        what, reserved, resp.status_code, released=released and bool(reserved)
    )
    return resp


def _billed_call_said(what: str, est: float, status: Any, released: bool) -> None:
    """One OBSERV line per billed call made outside GrokClient, so its spend is traceable."""
    observe(
        "credit_gate",
        "billed_call",
        status="ok",
        http_status=status,
        what=str(what)[:80],
        est_usd=round(est, 6),
        released=released,
    )


def one_shot_chat(
    api_key: str,
    model: str,
    messages: list,
    *,
    max_tokens: int,
    what: str,
    config: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
    temperature: Optional[float] = None,
) -> requests.Response:
    """One uncached chat request outside GrokClient (a probe, a classification), gated like every
    billed call; estimated with its own ``max_tokens`` as the output allowance."""
    config = _gate_config(config)
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    return billed_post(
        chat_url(config),
        api_key=api_key,
        estimate=lambda c: estimate_chat_usd(
            messages, model, c, output_tokens=max_tokens
        ),
        what=what,
        config=config,
        timeout=timeout,
        json=payload,
    )
