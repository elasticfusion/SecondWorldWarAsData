"""xAI Batch API client for 50% cost reduction on async requests."""

import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

import requests

from src.utils import batch_stats

from src.utils.observe import observe, observe_error

logger = logging.getLogger(__name__)

# the same budget as the live client's retries (grok_client._call_api_retrying)
XAI_TRIES = 5
POLL_TRIES = (
    8  # an in-task poll rides out ~4 min of errors (4+8+16+32+60+60+60 s), as before
)
XAI_RETRY_STATUSES = (429, 500, 502, 503, 504)
XAI_MAX_WAIT_S = 60.0


def _xai_wait(resp: Optional[requests.Response], attempt: int) -> float:
    """Retry-After (seconds form) when xAI gives one, else 4, 8, 16, 32 s; capped at 60 s."""
    raw = resp.headers.get("Retry-After") if resp is not None else None
    try:
        wait = float(raw) if raw is not None else 4.0 * 2**attempt
    except (TypeError, ValueError):
        wait = 4.0 * 2**attempt
    if math.isnan(wait):
        wait = 4.0 * 2**attempt
    return max(0.0, min(wait, XAI_MAX_WAIT_S))


class XaiUnavailable(Exception):
    """xAI did not answer after the retries, for a caller that must not stop its process (the
    batch poller Lambda: ``stop=False``). ``funding`` True for HTTP 402."""

    def __init__(self, detail: str, funding: bool = False):
        super().__init__(detail)
        self.funding = funding


def _give_up(what: str, detail: str, funding: bool, stop: bool) -> None:
    from src.utils import grok_models

    if not stop:
        raise XaiUnavailable(f"batch_api.{what}: {detail}", funding)
    cls = grok_models.GrokFundsExhausted if funding else grok_models.GrokUnreachable
    grok_models.stop_run(cls, f"batch_api.{what}", detail)


def upload_too_large_error(batch_name: str, size: int) -> "BatchSubmissionError":
    """xAI's upload refused a batch file as too large (HTTP 413) and splitting it smaller did not
    get it accepted (``GrokClient`` re-splits first): nothing was created and nothing was spent.
    Alerted with the size and the two settings to change. The configured cap
    is read as set (not through ``batch_limits``, whose own clamp alert would add a second error
    line to this one failure)."""
    configured = os.environ.get("BATCH_MAX_BYTES") or str(DEFAULT_BATCH_MAX_BYTES)
    return _submission_error(
        f"xAI refused batch file {batch_name} ({size:,} bytes) as too large (HTTP 413)",
        "xAI's file upload limit is below this size, although its docs say 200 MB. Nothing was "
        f"created or spent. Lower both below {size:,}: the BATCH_MAX_BYTES environment setting "
        f"(now {configured}) and the XAI_FILE_LIMIT_BYTES constant in src/utils/batch_api.py "
        f"(now {XAI_FILE_LIMIT_BYTES:,}); deploy, then re-trigger the phase for the book",
        what="upload_too_large",
        batch=batch_name,
        bytes=size,
        cap_bytes=configured,
        limit_bytes=XAI_FILE_LIMIT_BYTES,
    )


def _retriable_error(e: Exception, idempotent: bool) -> bool:
    """A transport error worth another try. A request that may have reached xAI (a read
    timeout, a reset after sending) is retried only when repeating it is harmless."""
    if isinstance(e, requests.ConnectTimeout):
        return True  # never sent
    return idempotent


def _answered(
    resp: requests.Response,
    retry_statuses: tuple,
    idempotent: bool,
    last: bool,
    what: str,
    stop: bool,
) -> bool:
    """True when ``resp`` is the answer to return; False to try again. Gives up (stops or
    raises) on no credit, a lasting outage, or a non-idempotent request xAI may have run.
    """
    code = resp.status_code
    if code == 402:
        _give_up(what, "HTTP 402", True, stop)
    if code not in retry_statuses:
        if not idempotent and code >= 500:
            _give_up(what, f"HTTP {code}", False, stop)
        resp.raise_for_status()
        return True
    if last:
        _give_up(what, f"HTTP {code}", False, stop)
    return False


def xai_request(
    method: str,
    path: str,
    api_key: str,
    *,
    what: str,
    timeout: float,
    tries: int = XAI_TRIES,
    idempotent: bool = True,
    stop: bool = True,
    **kwargs: Any,
) -> requests.Response:
    """Every xAI Batch API call (submit, poll, retrieve; the batch poller too) goes through ONE
    outage policy, the live client's (task 1.2f, owner 2026-11-20): a transport error, 429 or
    5xx is tried ``tries`` times, then the run STOPS as ``GrokUnreachable``; HTTP 402 stops it as
    ``GrokFundsExhausted``. Never an ordinary error a caller could count as a failed batch. Other
    answers are returned (4xx raises ``HTTPError``).

    ``idempotent`` False (creating a batch): a request that may have reached xAI is not sent
    again (a second, billed batch); only a 429/503 (not processed) or a connect timeout (never
    sent) is retried. ``stop`` False: raise ``XaiUnavailable`` instead of stopping the process
    (a warm Lambda must not keep a process-wide Grok stop)."""
    from src.utils.xai_host import api_root, require_https  # the one xAI host setting

    url = f"{api_root()}{path}"
    require_https(url, what)
    headers = {"Authorization": f"Bearer {api_key}", **kwargs.pop("headers", {})}
    retry_statuses = XAI_RETRY_STATUSES if idempotent else (429, 503)
    resp: Optional[requests.Response] = None
    for attempt in range(tries):
        last = attempt == tries - 1
        try:
            resp = requests.request(
                method, url, headers=headers, timeout=timeout, **kwargs
            )
        except requests.HTTPError:
            raise
        except requests.RequestException as e:
            resp = None
            if last or not _retriable_error(e, idempotent):
                _give_up(what, type(e).__name__, False, stop)
        else:
            if _answered(resp, retry_statuses, idempotent, last, what, stop):
                return resp
        wait = _xai_wait(resp, attempt)
        observe(
            "batch_api",
            "retry",
            status="ok",
            http_status=getattr(resp, "status_code", "none"),
            what=what,
            attempt=(attempt + 1),
            wait_s=round(wait, 0),
        )
        time.sleep(wait)
    raise AssertionError("unreachable")  # the last try returns or stops the run


# Single source of truth for the Grok completion token ceiling, shared by the batch body here and
# the realtime path in grok_client (was duplicated as a literal in both).
GROK_MAX_TOKENS = 131072

# Grace period for xAI to asynchronously ingest an uploaded JSONL file before we
# treat "submitted N but num_requests=0" as a rejection (file validation is
# usually near-instant; this is a safety margin).
_SUBMIT_GRACE_SECS = 120

# xAI documents a 200 MB batch input file (docs.grok.com/docs/guides/batch-api), but its file
# UPLOAD (``POST /v1/files``) answers 413 "Payload Too Large" well below that, at a limit it does
# not publish: 89,494,794 and 102,453,946 bytes were refused, 76 MB was accepted (2026-12-08).
# The hard limit is therefore the largest size seen ACCEPTED, and the default keeps a wide margin
# under it. A round larger than the cap is SPLIT into several batches run one after another
# (``BatchCollector.split``): the same tokens, never failed. A 413 that still happens is its own
# alert (``batch.submission_error``, ``upload_too_large``), not a bare non-zero exit.
XAI_FILE_LIMIT_BYTES = 76_000_000  # the largest batch file xAI's upload has accepted
DEFAULT_BATCH_MAX_BYTES = 50 * 1000 * 1000
DEFAULT_BATCH_MAX_REQUESTS = 20000


class BatchSubmissionError(RuntimeError):
    """A batch was rejected/cancelled by xAI at submission/validation time
    (e.g. unsupported model, malformed JSONL) — distinct from a batch that ran
    and had per-request errors. Fail fast; do not poll for hours."""


class UploadTooLarge(BatchSubmissionError):
    """xAI's file upload answered 413 for this batch file: no file, no batch, nothing paid, so the
    requests can be split smaller and sent again (``GrokClient._submit_parts``)."""

    def __init__(self, batch_name: str, size: int):
        super().__init__(
            f"xAI refused batch file {batch_name} ({size:,} bytes): HTTP 413"
        )
        self.batch_name, self.size = batch_name, size


def _line_bytes(req: "BatchRequest") -> int:
    """The bytes one request takes in the batch file (its JSONL line and newline)."""
    return len((req.to_jsonl() + "\n").encode("utf-8"))


def halve(part: "BatchCollector") -> "List[BatchCollector]":
    """The part's requests, in order, as two parts of about half the bytes each."""
    reqs = list(part.requests)
    sizes = [_line_bytes(r) for r in reqs]
    half, acc, cut = sum(sizes) / 2, 0, 1
    for i, size in enumerate(sizes[:-1], 1):
        acc += size
        cut = i
        if acc >= half:
            break
    return [_part_of(reqs[:cut]), _part_of(reqs[cut:])]


def _submission_error(msg: str, note: str, **fields: Any) -> "BatchSubmissionError":
    """Emit the stable ``OBSERV batch.submission_error`` line (the CloudWatch metric filter
    matches it) and return the exception for the caller to raise."""
    observe_error("batch", "submission_error", note=f"{msg} - {note}", **fields)
    return BatchSubmissionError(msg)


class BatchPending(Exception):
    """A submitted batch was not answered within the in-task wait: the run hands it to the
    poller (its metrics are saved; nothing is retried live) and stops."""

    def __init__(self, batch_id: str, batch_name: str = ""):
        super().__init__(f"batch {batch_id} still pending after the in-task wait")
        self.batch_id, self.batch_name = batch_id, batch_name


def batch_min_requests(config: Optional[Dict[str, Any]] = None) -> int:
    """The smallest request count worth a batch: ``BATCH_MIN_REQUESTS`` (env), else
    ``batch.min_requests``, else 50. Fewer are answered live (``GrokClient.submit_batch``);
    0 batches everything."""
    raw = os.environ.get("BATCH_MIN_REQUESTS") or (
        ((config or {}).get("batch") or {}).get("min_requests")
    )
    try:
        value = int(raw) if raw not in (None, "") else DEFAULT_BATCH_MIN_REQUESTS
    except (TypeError, ValueError):
        observe(
            "batch",
            "min_requests_invalid",
            status="warn",
            value=raw,
            default=DEFAULT_BATCH_MIN_REQUESTS,
            note="not a whole number: using the default; fix the batch min-requests setting",
        )
        value = DEFAULT_BATCH_MIN_REQUESTS
    return max(value, 0)


def in_task_wait_minutes(config: Optional[Dict[str, Any]] = None) -> float:
    """How long a task waits for one batch round before handing it to the poller:
    ``BATCH_IN_TASK_WAIT_MINUTES`` (env, e.g. shorter for tests), else
    ``batch.in_task_wait_minutes``, else 5 (the task is the expensive part: an unanswered
    round goes to the poller Lambda, which checks every 5 minutes, and a new task resumes the run).
    """
    raw = os.environ.get("BATCH_IN_TASK_WAIT_MINUTES") or (
        ((config or {}).get("batch") or {}).get("in_task_wait_minutes")
    )
    try:
        minutes = float(raw) if raw not in (None, "") else DEFAULT_IN_TASK_WAIT_MINUTES
    except (TypeError, ValueError):
        observe(
            "batch",
            "wait_config_invalid",
            status="warn",
            value=raw,
            default=DEFAULT_IN_TASK_WAIT_MINUTES,
            note="not a number: using the default; fix BATCH_IN_TASK_WAIT_MINUTES / "
            "batch.in_task_wait_minutes",
        )
        minutes = DEFAULT_IN_TASK_WAIT_MINUTES
    if minutes > MAX_IN_TASK_WAIT_MINUTES:
        # the poller adopts an in_task batch after BATCH_IN_TASK_ADOPT_SECONDS (2 h): a longer
        # wait would let it resume the book while this task still waits on it
        observe(
            "batch",
            "wait_clamped",
            status="warn",
            value=minutes,
            max=MAX_IN_TASK_WAIT_MINUTES,
            note="clamped: keep the wait below the poller's adopt age",
        )
        minutes = MAX_IN_TASK_WAIT_MINUTES
    return max(minutes, 1.0)


DEFAULT_IN_TASK_WAIT_MINUTES = 5.0
# Fewer queued requests than this are answered live instead of batched: the batch discount on a
# few requests is cents, while a batch can take up to 24 h to answer (owner rule, 2026-11-16).
DEFAULT_BATCH_MIN_REQUESTS = 50
MAX_IN_TASK_WAIT_MINUTES = 100.0  # < the poller's 2 h in_task adopt age, with margin


_NOT_OK_FINISH = ("length", "content_filter")


@dataclass
class BatchResult:
    """Result for a single request in a batch."""

    request_id: str
    content: str = ""
    finish_reason: str = ""
    error: str = ""
    model: str = ""  # the model that answered (grok_models: must be a configured one)

    @property
    def ok(self) -> bool:
        """True if the request produced usable content and was not truncated or errored.

        Content-first: a completed choice with real content is OK regardless of the exact terminal
        reason. retrieve_results_ordered defaults finish_reason to 'unknown' when the xAI API omits
        it, and providers vary the terminal token ('stop'/'end_turn'/'eos'/...), so gating strictly
        on =='stop' discarded valid content (re-billed via realtime retry + counted as a partial
        failure). Only a genuine truncation ('length') or an error/empty body is NOT ok.
        """
        return (
            bool(self.content)
            and self.finish_reason not in _NOT_OK_FINISH
            and not self.error
        )

    @property
    def truncated(self) -> bool:
        """True if response was truncated by max_tokens."""
        return self.finish_reason == "length"

    @property
    def status(self) -> str:
        """Classify result status (content-first; see ``ok``)."""
        if self.error or not self.content:
            return "error"
        if self.finish_reason == "length":
            return "truncated"
        if self.finish_reason == "content_filter":
            return "error"  # a filtered answer is cut short or refused: never valid
        return "valid"

    @property
    def is_substantive(self) -> bool:
        """True if this result is ``valid`` AND carries real entity content.

        The xAI results API was thought not to echo our ``custom_id`` (it does: results are aligned by id first, ``align_by_request_id``), so results are mapped to our cache
        keys purely by POSITION. A ``valid`` result whose content strips to <= 2 chars (``{}`` /
        ``[]`` / empty) is NOT substantive — it either genuinely held no entities OR is a
        positional-map desync artefact that would silently persist 0 for a whole entity. Callers
        distinguish the two by whether any sibling in the same batch IS substantive (a MIX of
        empty+substantive is the desync signature; an all-empty batch is likely genuine). This is
        the single source of truth for that 'substantive' test (see grok_client._map_ordered_results).
        """
        return self.status == "valid" and len((self.content or "").strip()) > 2


RESULT_MISSING = "no result returned"
RESULT_UNALIGNABLE = "unalignable batch results"


def alignment_degraded(aligned: List["BatchResult"]) -> bool:
    """Whether alignment had to fill in results (missing, or unalignable): the caller must
    force its realtime retry, as it did for a count mismatch before results were aligned.
    """
    return any(br.error in (RESULT_MISSING, RESULT_UNALIGNABLE) for br in aligned)


def desync_possible(submitted: List[Any], ordered: List["BatchResult"]) -> bool:
    """Whether an empty answer may be another request's slot (the empty-slot desync guard): only
    when results are paired by POSITION - the API returned no ids of ours - and some sibling
    carries content. Paired by our request id (``align_by_request_id``), an empty answer IS that
    request's answer ("{}": nothing to extract) - rejecting it re-asked the same request every
    round (a biography, chapter 8 rounds 7-9, 2026-11-13)."""
    by_id = bool(ordered) and all(
        getattr(br, "request_id", None) == our_id
        for (our_id, _), br in zip(submitted, ordered)
    )
    return not by_id and any(getattr(br, "is_substantive", False) for br in ordered)


def strict_alignment(phase: str = "") -> bool:
    """Phase 3 pairs an answer with a request ONLY by the id the batch returned with it (owner
    2026-11-20: provenance guaranteed). ``phase`` is a phase script / PIPELINE_PHASE name; empty
    reads PIPELINE_PHASE."""
    return "phase3" in (phase or os.environ.get("PIPELINE_PHASE", ""))


def has_unechoed_kind(submitted: Iterable[Any]) -> bool:
    """Whether a submitted ``(request_id, cache_type)`` is of a kind that is neither book-,
    request- nor document-bound: its answer carries no echo of the request's identity.
    """
    from src.utils import request_identity

    bound = (
        request_identity.BOOK_BOUND
        | request_identity.REQUEST_BOUND
        | request_identity.DOC_BOUND
    )
    return any(ct not in bound for _, ct in submitted)


def requires_id_alignment(submitted: Iterable[Any], phase: str = "") -> bool:
    """THE rule for pairing answers with requests only by the id the batch returned (never by
    position): a Phase 3 batch, or any batch holding a kind that cannot echo its identity
    (translation, vision, global lookups). Shared by the in-task path (``GrokClient.submit_batch``)
    and the retrieve-only poller route (``ecs_entrypoint._cache_batch_answers``)."""
    return strict_alignment(phase) or has_unechoed_kind(list(submitted))


def align_by_request_id(
    submitted: List[Any],
    ordered: List["BatchResult"],
    *,
    batch_id: str = "",
    strict: bool = False,
) -> List["BatchResult"]:
    """``ordered`` rearranged into ``submitted``'s order by request id (the xAI results API
    returns OUR ``custom_id`` as each result's ``batch_request_id`` - verified 2026-11-11 on three
    batches - but NOT in submission order: 1 of 99 results in place). Run before the positional
    mapping, which then pairs each request with its own answer.

    * every result id is one of ours: aligned; a request with no result gets an error placeholder
      (it is then retried like any failed request, instead of failing the whole batch);
    * no result id is one of ours (server-assigned ids, as the API returned on 2026-10-14): the
      order is left as is - the old positional behaviour - and said so. ``strict`` (Phase 3) refuses
      that: a one-word answer cannot prove which request it answers, so every request gets an
      error placeholder and is asked again, with an alert;
    * some are ours and some not, or an id repeats: nothing can be trusted - every request gets an
      error placeholder (all retried), loudly.
    """
    ours = [our_id for our_id, _ in submitted]
    ids = [getattr(br, "request_id", "") for br in ordered]
    matched = [i for i in ids if i in set(ours)]
    if ordered and not matched:
        return _no_ids_of_ours(ours, ordered, batch_id, strict)
    if len(matched) != len(ids) or len(set(matched)) != len(matched):
        observe_error(
            "batch",
            "align",
            batch=batch_id,
            results=len(ids),
            ours=len(matched),
            distinct=len(set(matched)),
            note="result ids are mixed or repeated - retrying every request rather than guess. "
            "If this repeats, xAI changed the results format: check retrieve_results_ordered",
        )
        return [BatchResult(request_id=i, error=RESULT_UNALIGNABLE) for i in ours]
    return _aligned(ours, ids, ordered, batch_id)


def _no_ids_of_ours(
    ours: list, ordered: List["BatchResult"], batch_id: str, strict: bool
) -> List["BatchResult"]:
    """No result carries one of our request ids. Phase 2 (``strict`` False): by position, as the
    API once returned server ids. Phase 3 (``strict``): refused - an answer is used only when the
    batch proved which request it answers - every request is asked again, with an alert.
    """
    if not strict:
        observe(
            "batch",
            "align",
            status="warn",
            mode="positional",
            batch=batch_id,
            note="no result carries our request id; mapping by position",
        )
        return ordered
    from src.utils.observe import observe_error  # tests patch the source module

    observe_error(
        "batch",
        "align_positional_refused",
        batch=batch_id,
        results=len(ordered),
        note="no result carried one of our request ids: by-position pairing is refused for "
        "Phase 3 (an answer must be proven to belong to its request), so every request is "
        "asked again next round. If this repeats, xAI changed the results format: check "
        "retrieve_results_ordered",
    )
    return [BatchResult(request_id=i, error=RESULT_UNALIGNABLE) for i in ours]


def _aligned(
    ours: list, ids: list, ordered: list, batch_id: str
) -> List["BatchResult"]:
    """``ordered`` in ``ours`` order (all ids known and distinct); a placeholder for a missing one."""
    by_id = {br.request_id: br for br in ordered}
    aligned = [
        by_id.get(i) or BatchResult(request_id=i, error=RESULT_MISSING) for i in ours
    ]
    missing = len(ours) - len(by_id)
    observe(
        "batch",
        "align",
        status="warn" if missing else "ok",
        batch=batch_id,
        results=len(ids),
        reordered=sum(1 for a, b in zip(ours, ids) if a != b),
        missing=missing,
        note=(
            "results are missing for some requests; they are retried, nothing is recorded "
            "as an answer"
            if missing
            else ""
        ),
    )
    return aligned


@dataclass
class RequestDetail:
    """Per-request detail for metrics."""

    request_id: str
    cache_type: str = ""
    status: str = ""  # valid, truncated, empty, error, missing, retry_ok, retry_fail
    finish_reason: str = ""
    content_length: int = 0
    error: str = ""
    prompt_preview: str = ""  # first 200 chars of user prompt


@dataclass
class BatchMetrics:  # pylint: disable=too-many-instance-attributes
    """Metrics collected from a batch run."""

    batch_id: str = ""
    batch_name: str = (
        ""  # carries the round ("-r<n>-"): a resumed run continues the count
    )
    total_requests: int = 0
    api_successes: int = 0
    api_errors: int = 0
    valid: int = 0
    truncated: int = 0
    empty: int = 0
    other_finish: int = 0
    retried: int = 0
    retry_recovered: int = 0
    retry_failed: int = 0
    poll_seconds: float = 0.0
    request_details: List["RequestDetail"] = field(default_factory=list)
    # Ordered [our_cache_key, cache_type] pairs in SUBMISSION ORDER. The xAI results
    # API was thought not to echo custom_id (it does; aligned by id first), so retrieve maps results to these by position.
    submitted_request_ids: List[Any] = field(default_factory=list)
    # provenance of the answers: the models that answered (served, as xAI reported) and when the
    # batch was submitted; ``answer_provenance`` finds the batch of any cached answer from these files
    served_models: Dict[str, int] = field(default_factory=dict)
    submitted_at: int = 0

    def add_detail(self, detail: "RequestDetail") -> None:
        """Append a per-request detail record."""
        self.request_details.append(detail)

    def log_summary(self) -> None:
        """Log aggregate metrics and non-valid request details."""
        logger.info(
            "Batch %s metrics: %d submitted, %d api_ok, %d api_err, "
            "%d valid, %d truncated, %d empty, %d other_finish, "
            "%d retried (%d recovered, %d failed), poll %.0fs",
            self.batch_id,
            self.total_requests,
            self.api_successes,
            self.api_errors,
            self.valid,
            self.truncated,
            self.empty,
            self.other_finish,
            self.retried,
            self.retry_recovered,
            self.retry_failed,
            self.poll_seconds,
        )
        # Log non-valid requests at WARNING for visibility
        for d in self.request_details:
            if d.status != "valid":
                logger.warning(
                    "  %s | %s | %s | %d chars | %s",
                    d.request_id[:16],
                    d.cache_type,
                    d.status,
                    d.content_length,
                    d.prompt_preview[:80],
                )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize metrics to dict for JSON persistence."""
        return asdict(self)


class BatchRequest:
    """A single request to be submitted in a batch."""

    __slots__ = (
        "request_id",
        "messages",
        "model",
        "temperature",
        "cache_type",
        "book",
    )

    def __init__(
        self,
        request_id: str,
        messages: list,
        model: str,
        temperature: float,
        cache_type: str,
        book: str = "",
    ):
        self.book = (
            book  # the book whose cache the answer belongs to (set at queue time)
        )
        self.request_id = request_id
        self.messages = messages
        self.model = model
        self.temperature = temperature
        self.cache_type = cache_type

    def to_jsonl(self) -> str:
        """Convert to JSONL line for xAI Batch API."""
        return json.dumps(
            {
                "custom_id": self.request_id,
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": {
                    "model": self.model,
                    "messages": self.messages,
                    "temperature": self.temperature,
                    "max_tokens": GROK_MAX_TOKENS,
                    "stream": False,
                },
            },
            ensure_ascii=False,
        )


def _same_request(a: "BatchRequest", b: "BatchRequest") -> bool:
    """The same request asked twice (not two requests sharing a key)."""
    return (a.messages, a.model, a.temperature, a.cache_type) == (
        b.messages,
        b.model,
        b.temperature,
        b.cache_type,
    )


class BatchCollector:
    """Collects API requests for batch submission instead of real-time calls."""

    def __init__(self):
        self.requests: List[BatchRequest] = []
        self._seen: Dict[str, BatchRequest] = {}
        self._lock = threading.Lock()
        self.duplicates = (
            0  # identical requests folded into one (expected; counted, not alerted)
        )
        # times this part was cut in two after xAI's upload refused it as too large (HTTP 413):
        # GrokClient._resplit gives up after MAX_UPLOAD_RESPLITS
        self.upload_resplits = 0

    def add(self, req: BatchRequest) -> None:
        """Add request if not already queued (thread-safe).

        request_id IS the cache_key, so a collision drops the second request. An IDENTICAL request
        (same messages, model, temperature) is a true duplicate - the same designation asked for
        twice in a chapter - and is folded in silently (counted). But if two LOGICALLY-DISTINCT
        requests ever resolve to one stable cache_key, the second is lost -> never submitted ->
        never cached -> that unit extracts 0 on retrieve (latent optional-entity-zero): that drop
        is logged loudly.
        """
        with self._lock:
            first = self._seen.get(req.request_id)
            if first is None:
                self.requests.append(req)
                self._seen[req.request_id] = req
            elif _same_request(first, req):
                self.duplicates += 1
            else:
                observe(
                    "batch",
                    "duplicate_request_id_dropped",
                    status="warn",
                    cache_type=getattr(req, "cache_type", "?"),
                    key=str(req.request_id)[:40],
                )

    def discard(self, request_ids: Iterable[str]) -> int:
        """Remove the queued requests with these ids (set aside by the rounds loop). Returns how
        many were removed."""
        gone = set(request_ids)
        with self._lock:
            before = len(self.requests)
            self.requests = [r for r in self.requests if r.request_id not in gone]
            for rid in gone:
                self._seen.pop(rid, None)
            return before - len(self.requests)

    def __len__(self) -> int:
        return len(self.requests)

    def split(self) -> "BatchSplit":
        """Cut the queued requests (in order) into parts that each fit ONE xAI batch: at most
        ``BATCH_MAX_REQUESTS`` requests and ``BATCH_MAX_BYTES`` of JSONL. A request that is over
        the byte cap on its own cannot be sent in any batch: it is returned apart (``oversized``).
        One ``OBSERV batch.split`` line (parts, bytes per part) is emitted whenever the round
        needs more than one part or holds an oversized request.
        """
        max_reqs, max_bytes = batch_limits()
        parts: List[BatchCollector] = []
        part_bytes: List[int] = []
        oversized: List[Tuple["BatchRequest", int]] = []
        cur: List["BatchRequest"] = []
        cur_bytes = 0
        for req in list(self.requests):
            size = _line_bytes(req)
            if size > max_bytes:
                oversized.append((req, size))
                continue
            if cur and (len(cur) >= max_reqs or cur_bytes + size > max_bytes):
                parts.append(_part_of(cur))
                part_bytes.append(cur_bytes)
                cur, cur_bytes = [], 0
            cur.append(req)
            cur_bytes += size
        if cur:
            parts.append(_part_of(cur))
            part_bytes.append(cur_bytes)
        if len(parts) > 1 or oversized:
            _observe_split(len(self.requests), parts, part_bytes, oversized)
        return BatchSplit(parts, part_bytes, oversized)

    def write_jsonl(self, path: Path) -> int:
        """Write all requests to JSONL file. Returns count.

        Fails LOUD on an absolute request-count or byte ceiling (independent of the default-off
        credit gate): ``GrokClient.submit_batch`` splits a round first (``split``), so a part is
        always under both; this is the last guard before a file is sent."""
        max_reqs, max_bytes = batch_limits()
        n = len(self.requests)
        if n > max_reqs:
            raise _submission_error(
                f"Batch size {n} exceeds BATCH_MAX_REQUESTS={max_reqs} — refusing to submit an "
                f"unbounded batch (raise the limit explicitly if this is intended).",
                "split the work or raise BATCH_MAX_REQUESTS deliberately, then rerun",
                reason="max_requests",
                requests=n,
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        total_bytes = 0
        tmp = path.with_name(path.name + ".tmp")  # renamed only when complete
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                for req in self.requests:
                    line = req.to_jsonl() + "\n"
                    total_bytes += len(line.encode("utf-8"))
                    if total_bytes > max_bytes:
                        raise _submission_error(
                            f"Batch JSONL exceeds BATCH_MAX_BYTES={max_bytes} at request "
                            f"~{len(self.requests)} — refusing to submit (raise the limit explicitly).",
                            "split the work or raise BATCH_MAX_BYTES deliberately, then rerun",
                            reason="max_bytes",
                            requests=n,
                        )
                    f.write(line)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        observe(
            "batch",
            "size",
            status="ok",
            requests=n,
            bytes=total_bytes,
            cap_requests=max_reqs,
            cap_bytes=max_bytes,
        )
        return n


def _env_int(name: str, default: int) -> int:
    """A whole-number env setting; a bad value alerts and falls back to the default."""
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(str(raw))
    except ValueError:
        observe(
            "batch",
            "env_invalid",
            status="warn",
            name=name,
            value=str(raw)[:40],
            default=default,
            note=f"{name} is not a whole number: using the default; fix the setting",
        )
        return default


class BatchSplit(NamedTuple):
    """``BatchCollector.split``: the parts (each fits one xAI batch file), the JSONL bytes of each
    part, and the (request, bytes) pairs too big for any batch file."""

    parts: "List[BatchCollector]"
    part_bytes: List[int]
    oversized: "List[Tuple[BatchRequest, int]]"


def _observe_split(
    requests_: int, parts: list, part_bytes: List[int], oversized: list
) -> None:
    """The ONE ``OBSERV batch.split`` line of a round that needs several batches."""
    max_reqs, max_bytes = batch_limits()
    observe(
        "batch",
        "split",
        status="ok",
        requests=requests_,
        parts=len(parts),
        part_bytes=",".join(str(b) for b in part_bytes),
        part_requests=",".join(str(len(p)) for p in parts),
        oversized=len(oversized),
        cap_bytes=max_bytes,
        cap_requests=max_reqs,
        note="the round is over one xAI batch file's limit: sent as several batches, one "
        "after the other; requests over the limit on their own are answered live "
        "(alerted as batch.oversized_request)",
    )


def _part_of(requests_: "List[BatchRequest]") -> "BatchCollector":
    """A collector holding exactly these (already de-duplicated) requests."""
    part = BatchCollector()
    for r in requests_:
        part.add(r)
    return part


def batch_limits() -> Tuple[int, int]:
    """(max requests, max JSONL bytes) of one xAI batch file (``BATCH_MAX_REQUESTS`` /
    ``BATCH_MAX_BYTES``)."""
    requests = _env_int("BATCH_MAX_REQUESTS", DEFAULT_BATCH_MAX_REQUESTS)
    size = _env_int("BATCH_MAX_BYTES", DEFAULT_BATCH_MAX_BYTES)
    if not 0 < size <= XAI_FILE_LIMIT_BYTES or requests <= 0:
        observe_error(
            "batch",
            "bad_limits",
            max_bytes=size,
            max_requests=requests,
            note=f"BATCH_MAX_BYTES must be 1..{XAI_FILE_LIMIT_BYTES:,} (xAI refuses larger files) "
            "and BATCH_MAX_REQUESTS above 0. A value above the limit is lowered to it; zero or "
            "below uses the default. Fix the environment value",
        )
        size = (
            min(max(size, 1), XAI_FILE_LIMIT_BYTES)
            if size > 0
            else DEFAULT_BATCH_MAX_BYTES
        )
        requests = requests if requests > 0 else DEFAULT_BATCH_MAX_REQUESTS
    return requests, size


def _not_created(e: BaseException) -> bool:
    """A create xAI cannot have run: still rate-limited / unavailable, or never sent."""
    text = str(e)
    return any(m in text for m in ("HTTP 429", "HTTP 503", "ConnectTimeout"))


def _alert_create_uncertain(batch_name: str, file_id: Any) -> None:
    """The create may have reached xAI: say so, so nobody pays for the batch twice."""
    from src.utils.observe import observe_error  # tests patch the source module

    observe_error(
        "batch",
        "create_uncertain",
        note=(
            f"Creating batch {batch_name} failed or timed out and may still have been "
            "created at xAI. Before re-running, check https://console.x.ai (Batches) for "
            "that name; if it exists, let it finish and retrieve it instead"
        ),
        batch_name=batch_name[:128],
        file_id=str(file_id)[:64],
    )


# Every batch file is named for what it is, the same on xAI, in the S3 request archive and in
# the logs: ``wwii~<env>~<batch name>~<UTC time>.jsonl``. ``~`` cannot appear in a book slug
# (``[A-Za-z0-9._-]``, src/ingestion/book_slug), so the name always splits back into its parts;
# the batch name already holds the phase, book, round and part (``phase2-<book>-...-r3-1159reqs``).
REQUEST_FILE_PREFIX = "wwii"
REQUEST_ARCHIVE_PREFIX = "grok-requests/"  # S3: the exact requests sent (provenance)
DEFAULT_FILE_EXPIRY_HOURS = (
    168  # xAI deletes an uploaded batch file 7 days after upload
)
_XAI_EXPIRY_HOURS = (1, 720)  # xAI accepts expires_after between 1 hour and 30 days


def request_file_name(batch_name: str, now: Optional[float] = None) -> str:
    """``wwii~<env>~<batch name>~<yyyymmddThhmmssZ>.jsonl`` (any character outside the slug set
    becomes ``-``)."""
    env = re.sub(r"[^A-Za-z0-9._-]", "-", os.environ.get("ENV_NAME") or "local")
    name = re.sub(r"[^A-Za-z0-9._-]", "-", batch_name or "pipeline")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    return f"{REQUEST_FILE_PREFIX}~{env}~{name}~{stamp}.jsonl"


def file_expiry_seconds() -> int:
    """How long xAI keeps an uploaded batch file (``BATCH_FILE_EXPIRY_HOURS``, default 7 days).
    A batch is answered within 24 h and collected soon after; nothing of ours reads the file
    again (the answers are cached, the request is archived on S3). Clamped to xAI's 1 h - 30 d.
    """
    lo, hi = _XAI_EXPIRY_HOURS
    hours = _env_int("BATCH_FILE_EXPIRY_HOURS", DEFAULT_FILE_EXPIRY_HOURS)
    if not lo <= hours <= hi:
        observe_error(
            "batch",
            "bad_file_expiry",
            hours=hours,
            note=f"BATCH_FILE_EXPIRY_HOURS must be {lo}..{hi} (xAI's limits); "
            f"{min(max(hours, lo), hi)} is used. Fix the environment value",
        )
        hours = min(max(hours, lo), hi)
    return hours * 3600


def archive_request_file(name: str, body: bytes) -> str:
    """Keep the exact requests sent on S3 (``grok-requests/<name>``) BEFORE they go to xAI: each
    answer's cache key is its line's ``custom_id``, so every answer traces to the prompt that
    produced it after xAI's copy expires. Returns the S3 key, or "" when it could not be kept
    (alerted: the batch still goes, but its prompts have no kept copy)."""
    from src.utils.aws_clients import s3_and_bucket

    key = REQUEST_ARCHIVE_PREFIX + name
    try:
        s3, bucket = s3_and_bucket()
        if s3 is None:
            return ""  # local run: no bucket
        s3.put_object(
            Bucket=bucket, Key=key, Body=body, ContentType="application/x-ndjson"
        )
        return key
    except Exception as e:  # noqa: BLE001 - the batch is not held for its archive copy
        observe_error(
            "batch",
            "request_archive_failed",
            file=name,
            error=type(e).__name__,
            note="the exact requests of this batch were NOT kept on S3, so its answers cannot "
            f"be traced to their prompts once xAI deletes its copy. Check the task role's "
            f"s3:PutObject on {REQUEST_ARCHIVE_PREFIX}; the batch itself was sent",
        )
        return ""


def submit_batch(api_key: str, jsonl_path: Path, batch_name: str = "pipeline") -> str:
    """Upload JSONL and create batch. Returns batch_id."""

    # Log submission details
    file_size = jsonl_path.stat().st_size
    with open(jsonl_path, encoding="utf-8") as f:
        line_count = sum(1 for _ in f)
    logger.info(
        "Submitting batch: %s (%d requests, %.1f KB)",
        batch_name,
        line_count,
        file_size / 1024,
        extra={
            "extra_fields": {
                "event": "batch_submit",
                "batch_name": batch_name,
                "request_count": line_count,
                "jsonl_size_bytes": file_size,
            }
        },
    )

    # Upload file (read once: a retry sends the same bytes again). Named for what it is, kept on
    # S3 first, and set to expire on xAI (``expires_after`` - requests sends form fields before
    # the file, which xAI requires).
    body = jsonl_path.read_bytes()
    name = request_file_name(batch_name)
    archived = archive_request_file(name, body)
    expiry = file_expiry_seconds()
    try:
        resp = xai_request(
            "POST",
            "/files",
            api_key,
            what="upload",
            timeout=120,
            data={"expires_after": str(expiry)},
            files={"file": (name, body)},
        )
    except requests.HTTPError as e:
        if getattr(e.response, "status_code", None) == 413:
            # not alerted here: the caller splits the part and resubmits (nothing was created)
            raise UploadTooLarge(batch_name, len(body)) from e
        raise
    file_id = resp.json()["id"]
    observe(
        "batch",
        "request_file",
        status="ok",
        file=name,
        file_id=file_id,
        archive=archived or "none",
        expires_hours=expiry // 3600,
        requests=line_count,
    )

    from src.utils import grok_models

    try:
        resp = xai_request(
            "POST",
            "/batches",
            api_key,
            what="create",
            timeout=30,
            idempotent=False,  # never create a second, billed batch
            json={"name": batch_name, "input_file_id": file_id},
        )
        batch_id = resp.json()["batch_id"]
    except (requests.HTTPError, grok_models.GrokFundsExhausted):
        raise  # refused by xAI: nothing was created
    except BaseException as e:
        if not _not_created(e):
            _alert_create_uncertain(batch_name, file_id)
        raise
    logger.info("Created batch %s (%s)", batch_id, batch_name)
    return batch_id


def check_batch_submission_ok(
    batch: dict, batch_id: str, submitted_count: int, total: int, grace_elapsed: bool
) -> None:
    """Raise BatchSubmissionError if xAI cancelled/rejected the batch, or if we
    submitted requests but xAI accepted none (file rejected at validation)."""
    cancel_msg = batch.get("cancel_by_xai_message") or ""
    if batch.get("cancel_time") or cancel_msg:
        msg = (
            f"Batch {batch_id} was cancelled by xAI: {cancel_msg or 'no message'} "
            f"(submitted {submitted_count}, xAI num_requests={total})"
        )
        raise _submission_error(
            msg,
            "check the xAI console for the cancel reason, fix the model/size, resubmit",
            reason="cancelled",
            batch_id=batch_id,
            submitted=submitted_count,
            total=total,
        )
    if submitted_count and total == 0 and grace_elapsed:
        msg = (
            f"Batch {batch_id}: submitted {submitted_count} requests but xAI shows "
            f"num_requests=0 after {_SUBMIT_GRACE_SECS}s — file rejected/not ingested."
        )
        raise _submission_error(
            msg,
            "inspect the JSONL for schema errors (xAI rejected the file), fix, resubmit",
            reason="rejected",
            batch_id=batch_id,
            submitted=submitted_count,
            total=total,
        )


def poll_batch(
    api_key: str,
    batch_id: str,
    interval: int = 30,
    max_hours: float = 24,
    submitted_count: int = 0,
) -> Dict[str, Any]:
    """Poll until batch completes. Returns final batch state (``_timed_out`` when ``max_hours``
    ran out first)."""
    start = time.monotonic()
    last_done = (
        -1
    )  # timing statistics are written only when the completed count changes
    while True:
        # an outage is retried, then stops the run (xai_request); the batch itself lives on at
        # xAI and the poller adopts it (grok_client._submit_poll_retrieve keeps its job)
        batch = get_batch(api_key, batch_id, timeout=30)
        state = batch.get("state", {})
        pending = state.get("num_pending", 0)
        success = state.get("num_success", 0)
        error = state.get("num_error", 0)
        total = state.get("num_requests", 0)

        # Fail fast on xAI cancellation/rejection or an empty accepted batch
        # (raises BatchSubmissionError) instead of polling 0/0 for hours.
        try:
            check_batch_submission_ok(
                batch,
                batch_id,
                submitted_count,
                total,
                grace_elapsed=(time.monotonic() - start) > _SUBMIT_GRACE_SECS,
            )
        except BatchSubmissionError:
            batch_stats.record_outcome(batch_id, "rejected")
            raise
        if success + error != last_done:
            last_done = success + error
            batch_stats.record_progress(
                batch_id, last_done, total, success, error, source="task"
            )

        logger.info(
            "Batch %s: %d/%d complete (%d success, %d error, %d pending)%s",
            batch_id,
            success + error,
            total,
            success,
            error,
            pending,
            (
                f" [submitted: {submitted_count}]"
                if submitted_count and total != submitted_count
                else ""
            ),
        )

        if 0 < total <= success + error:
            batch["_poll_seconds"] = time.monotonic() - start
            return batch

        elapsed_hours = (time.monotonic() - start) / 3600
        if elapsed_hours >= max_hours:
            logger.warning(
                "Batch %s timed out after %.1fh (%d/%d complete)",
                batch_id,
                elapsed_hours,
                success + error,
                total,
            )
            batch["_poll_seconds"] = time.monotonic() - start
            batch["_timed_out"] = True
            # not a failure: the caller hands the batch to the poller (BatchPending)
            batch_stats.record_outcome(batch_id, "handed_off")
            return batch

        time.sleep(interval)


def get_batch(
    api_key: str,
    batch_id: str,
    timeout: float = 30,
    tries: int = POLL_TRIES,
    stop: bool = True,
) -> Dict[str, Any]:
    """The batch's current state (shared outage policy: ``xai_request``)."""
    return xai_request(
        "GET",
        f"/batches/{batch_id}",
        api_key,
        what="poll",
        timeout=timeout,
        tries=tries,
        stop=stop,
    ).json()


def retrieve_results(api_key: str, batch_id: str) -> Dict[str, BatchResult]:
    """Retrieve all batch results. Returns {request_id: BatchResult} (DRY: built from
    ``retrieve_results_ordered``)."""
    results = {r.request_id: r for r in retrieve_results_ordered(api_key, batch_id)}
    for rid, r in results.items():
        if not r.content:
            logger.warning("No content for request %s", rid)
    return results


def _fetch_results_page(
    api_key: str, batch_id: str, params: Dict[str, Any]
) -> Dict[str, Any]:
    """One page of the batch's results from the xAI API."""
    return xai_request(
        "GET",
        f"/batches/{batch_id}/results",
        api_key,
        what="retrieve",
        timeout=60,
        params=params,
    ).json()


def _error_text(batch_result: Dict[str, Any]) -> str:
    """The error of one batch result as text (a non-string error is JSON-encoded)."""
    raw_error = batch_result.get("error") or ""
    return (
        raw_error if isinstance(raw_error, str) else json.dumps(raw_error, default=str)
    )


def _batch_result_from_item(item: Dict[str, Any]) -> "BatchResult":
    """The ``BatchResult`` of one results-page item (an error result when it has no choices)."""
    rid = item.get("batch_request_id", "")
    batch_result = item.get("batch_result") or {}
    error_msg = _error_text(batch_result)
    response = batch_result.get("response") or {}
    completion = response.get("chat_get_completion") or {}
    choices = completion.get("choices") or []
    if choices:
        return BatchResult(
            request_id=rid,
            content=(choices[0].get("message") or {}).get("content") or "",
            finish_reason=choices[0].get("finish_reason", "unknown"),
            error=error_msg,
            model=str(completion.get("model") or ""),
        )
    return BatchResult(request_id=rid, error=error_msg or "no choices returned")


def retrieve_results_ordered(api_key: str, batch_id: str) -> List["BatchResult"]:
    """Retrieve all batch results as a LIST in the API's order (NOT submission order: callers
    must ``align_by_request_id`` first - each item's ``batch_request_id`` is our custom_id,
    verified 2026-11-11; the 2026-10-14 note that the API returned only server ids and kept
    submission order no longer holds). Order is preserved across pagination."""
    ordered: List["BatchResult"] = []
    pagination_token: Optional[str] = None
    seen_tokens: set = set()
    while True:
        params: Dict[str, Any] = {"page_size": 100}
        if pagination_token:
            params["pagination_token"] = pagination_token
        data = _fetch_results_page(api_key, batch_id, params)
        ordered.extend(
            _batch_result_from_item(item) for item in data.get("results", [])
        )
        pagination_token = data.get("pagination_token")
        if not pagination_token:
            break
        if pagination_token in seen_tokens:
            observe_error(
                "batch",
                "pagination_loop",
                batch=batch_id,
                results=len(ordered),
                note="xAI repeated a results pagination token: stopped paging; the missing "
                "requests are retried. If this repeats, check the xAI results API",
            )
            break
        seen_tokens.add(pagination_token)
    logger.info("Retrieved %d ordered results from batch %s", len(ordered), batch_id)
    return ordered


def verify_served_models(results: Iterable["BatchResult"], where: str) -> None:
    """Every batch answer came from a configured model, else the run stops
    (grok_models.GrokModelUnavailable). Shared by both batch-result consumers."""
    from src.utils.grok_models import check_batch_served, configured_models

    allowed = configured_models()
    for r in results:
        check_batch_served(r.model, allowed, where)


# --- Shared positional result mapping (single source of truth) -----------------------------------
# Both batch-result consumers (src/grok_client.py realtime path and ecs_entrypoint.py retrieve-only
# path) map API-ordered results to OUR cache keys PURELY BY POSITION, because the xAI results API
# was thought not to echo our custom_id (it does; aligned by id first). The dangerous failure mode is a SAME-COUNT desync: a valid-but-empty
# slot lands where a substantive response should be, silently persisting 0 for a whole entity while
# its real content sits uncorrelated elsewhere (XChannel-8 2026-10-30: places=0 persisted while a
# valid 119-place response was uncorrelated). This helper is the ONE place that owns both the
# count-mismatch guard and the empty-slot-amid-substantive-siblings desync guard, so a fix cannot
# land in one consumer and silently miss the other.

# Non-whitespace control characters that must be stripped from model output before it is parsed /
# cached. Single source of truth (was duplicated as a literal regex in grok_client + ecs_entrypoint).
import re as _re  # noqa: E402  (kept local to this section's helpers)

# strip_control_chars lives in text_utils (no requests/batch imports for its other callers);
# re-exported here for the importers of ``batch_api.strip_control_chars``.
from src.utils.text_utils import strip_control_chars  # noqa: E402

# One escape at a time, left to right: a valid escape (``\\`` included) is consumed WHOLE, so the
# backslash after an escaped backslash is never mistaken for the start of an escape. A per-backslash
# lookahead could not see that: it turned the valid ``"C:\\dir"`` into the invalid ``"C:\\\dir"``.
_JSON_ESCAPE_RE = _re.compile(r'\\(["\\/bfnrt]|u[0-9a-fA-F]{4})|\\')


def clean_model_text(text: str) -> str:
    """A model answer as it is cached: control characters stripped, invalid escapes repaired. The
    ONE cleaning for live and batch answers (``GrokClient._sanitize_content`` and
    ``_sanitize_completion_content`` both use it)."""
    return fix_json_escapes(strip_control_chars(text))


def fix_json_escapes(text: str, drop: bool = False) -> str:
    """Repair the invalid backslash escapes in model JSON: each invalid one is doubled (kept as a
    literal backslash) or, with ``drop``, removed. Valid JSON comes back unchanged. The ONE escape
    repair for every reader of model answers (live, batch, cache audit)."""

    def _one(m: "_re.Match[str]") -> str:
        if m.group(1):
            return m.group(0)
        return "" if drop else "\\\\"

    return _JSON_ESCAPE_RE.sub(_one, text or "")


@dataclass
class MappedResults:
    """Outcome of positionally mapping batch results to our cache keys.

    Attributes:
        mapped: {cache_type: {our_id: cleaned_content}} for slots safe to persist.
        failed_ids: our_ids whose slot could NOT be trusted (count mismatch, or a desync-empty slot
            amid substantive siblings) — the caller should FORCE a real-time retry for these rather
            than persist an empty/mis-keyed result.
        count_mismatch: True when len(ordered) != len(submitted) (an envelope/pagination fault, not
            a per-request model failure) — callers use this to bypass the systemic-failure guard.
    """

    mapped: Dict[str, Dict[str, str]] = field(default_factory=dict)
    failed_ids: List[Any] = field(default_factory=list)
    count_mismatch: bool = False


def map_results_positionally(
    submitted: List[Any],
    ordered: List["BatchResult"],
    *,
    batch_id: str = "",
    sanitizer=strip_control_chars,
    on_desync=None,
    cache_allowed=None,
) -> MappedResults:
    """Map API-ordered batch ``ordered`` results to our submission-ordered ``submitted``
    ``(our_id, cache_type)`` pairs BY POSITION, with the count-mismatch + empty-slot desync guards.

    Args:
        submitted: submission-ordered ``[(our_request_id, cache_type), ...]``.
        ordered: API-ordered ``BatchResult`` list (from ``retrieve_results_ordered``).
        batch_id: for log correlation.
        sanitizer: applied to content before caching (default: ``strip_control_chars``).
        on_desync: optional ``callable(our_id, cache_type, br)`` invoked for each desync-empty slot
            (e.g. to emit a loud ``observe_error`` and record metrics). Fail-safe: exceptions in the
            callback are swallowed so observability can never break mapping.
        cache_allowed: optional ``callable() -> bool`` global kill-switch; when it returns False the
            content is NOT written into ``mapped`` (the slot is still accounted, just not cached).

    Returns a ``MappedResults``. On count mismatch, ``mapped`` is empty, ALL submitted ids are in
    ``failed_ids``, and ``count_mismatch=True`` (never silently mis-key). On a matched count, a
    valid-but-empty slot that appears amid substantive siblings is treated as a desync artefact:
    it is NOT cached, its id is added to ``failed_ids``, and ``on_desync`` fires. An all-empty batch
    is left as-is (genuine zero, no false retry).
    """
    if not submitted and not ordered:
        return MappedResults()  # an empty batch: nothing to map, nothing to retry
    if len(submitted) != len(ordered):
        observe_error(
            "batch",
            "result_count_mismatch",
            note="results cannot be mapped by position; ALL requests are retried (paid). "
            "Check the xAI results pagination/envelope for batch_id; if it recurs, align by request id",
            batch_id=batch_id,
            expected=len(submitted),
            got=len(ordered),
        )
        return MappedResults(
            mapped={},
            failed_ids=[rid for rid, _ in submitted],
            count_mismatch=True,
        )

    any_substantive = desync_possible(submitted, ordered)
    out: Dict[str, Dict[str, str]] = {}
    failed_ids: List[Any] = []
    for (our_id, cache_type), br in zip(submitted, ordered):
        _classify_slot(
            our_id,
            cache_type,
            br,
            any_substantive=any_substantive,
            on_desync=on_desync,
            out=out,
            failed_ids=failed_ids,
            sanitizer=sanitizer,
            cache_allowed=cache_allowed,
        )
    return MappedResults(mapped=out, failed_ids=failed_ids, count_mismatch=False)


def _classify_slot(
    our_id,
    cache_type,
    br,
    *,
    any_substantive,
    on_desync,
    out,
    failed_ids,
    sanitizer,
    cache_allowed,
) -> None:
    """Classify one positional slot into mapped/failed (helper for map_results_positionally)."""
    ct = cache_type or "default"
    if getattr(br, "status", "error") != "valid" or not getattr(br, "content", ""):
        failed_ids.append(our_id)
        return
    # Desync signature: a valid-but-empty slot while SIBLINGS returned substantive content.
    if any_substantive and not getattr(br, "is_substantive", False):
        if on_desync is not None:
            try:
                on_desync(our_id, ct, br)
            except Exception:  # noqa: BLE001 - observability must never break mapping
                logger.debug("on_desync callback failed (swallowed)", exc_info=True)
        failed_ids.append(our_id)
        return
    if cache_allowed is None or cache_allowed():
        out.setdefault(ct, {})[our_id] = sanitizer(br.content)
