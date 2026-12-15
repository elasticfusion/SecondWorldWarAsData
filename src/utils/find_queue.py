"""The ONE way a Phase 3 step queues a URL it found for human review (Group 3, owner 2026-11-17).

Rule (owner): a URL a step finds (an OpenSERP page, a link in a parsed document, an Archive.org or
Gutenberg copy, a NARA record, an LLM-suggested URL) is shown to a human only after Grok has judged
it relevant; a human approves it; approval submits it to Phase 0 (``fetch_review.submit_affirmed_batch``).
A find is held in the queue ONLY: no entity record is written until it is approved.

``enqueue_find`` is the judge-then-enqueue step every finder calls:

* it refuses a find without a positive Grok verdict (``RELEVANT``): no link is ever shown to a human
  unjudged;
* it records the find once per (provider, origin, URL): a later run does not queue it again, and a
  find a human rejected or already submitted never comes back (the event, with its review status,
  is the durable record: ``fetch_provenance.record_fetch_event(once_key=...)``);
* it carries the origin (entity type and ULID, or the source document) and the query, so the source
  an approved find becomes can be linked back to what asked for it.

Search calls are NOT finds: ``fetch_provenance.recorded_fetch`` records them as provenance only.
"""

from __future__ import annotations

import atexit
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from src.utils import fetch_provenance as fp
from src.utils.observe import observe, observe_error, url_for_alert
from src.utils.url_hygiene import scrub

logger = logging.getLogger(__name__)

RELEVANT = "relevant"  # Grok said YES: the only verdict that reaches a human

ENQUEUED = "enqueued"
ALREADY_QUEUED = "already_queued"
REFUSED = "refused"
FAILED = "failed"  # the event could not be stored (after retries)

_WRITE_ATTEMPTS = 3
_RETRY_BASE_S = 0.5
_BREAKER_AFTER = 3  # finds that failed in a row before retries stop (one try per find)
_consecutive_failures = 0
_breaker_lock = threading.Lock()


@dataclass(frozen=True)
class Origin:
    """What asked for the find: an entity (``entity_type`` + its ULID) or a source document."""

    entity_type: str = (
        ""  # person | people_group | place | source_section | bibliography | book
    )
    entity_id: str = (
        ""  # PersonID / PeopleGroupID / PlaceID / SourceSectionID / BibliographyID
    )
    book: str = ""  # the source document's slug, for a link found in a document
    source_url: str = ""  # the document's own URL
    query: str = ""  # the search that found it

    @property
    def key(self) -> str:
        """The part of the find's identity that says WHO asked: the entity ULID, else the document
        (and the section/URL it was found in)."""
        return self.entity_id or f"{self.book}|{self.source_url}"


# The ULID field and the name field of each kind of entity that asks for finds. The people_groups
# schema calls its id ``GroupID``; some code writes ``PeopleGroupID``: both are read.
_ENTITY_ID_FIELDS = {
    "person": ("PersonID",),
    "people_group": ("GroupID", "PeopleGroupID"),
    "place": ("PlaceID",),
    "source_section": ("SourceSectionID",),
    "bibliography": ("BibliographyID",),
}
_ENTITY_NAME_FIELDS = {
    "person": "name",
    "people_group": "group_name",
    "place": "current_name",
    "source_section": "name",
    "bibliography": "title",
}


def has_entity_id(entity_type: str, data: Dict[str, Any]) -> bool:
    """Whether the record carries its ULID (``entity_origin`` without the error it logs)."""
    return any(data.get(f) for f in _ENTITY_ID_FIELDS.get(entity_type, ()))


def entity_origin(
    entity_type: str, data: Dict[str, Any], query: str = ""
) -> Optional[Origin]:
    """The Origin of a find asked for by this entity record: its ULID. A record with no ULID has
    no origin (None): an approved find could not be linked back to it, and a name is not an
    identity, so its finds are NOT queued. Logged as an error naming the record."""
    entity_id = next(
        (str(data[f]) for f in _ENTITY_ID_FIELDS[entity_type] if data.get(f)), ""
    )
    if entity_id:
        return Origin(entity_type=entity_type, entity_id=entity_id, query=query)
    name = data.get(_ENTITY_NAME_FIELDS[entity_type]) or ""
    if entity_type == "source_section":
        name = (data.get("operation") or {}).get("name") or name
    observe_error(
        "find_queue",
        "entity_without_id",
        entity=entity_type,
        name=_text(name, 60),
        note="the record has no ULID, so it is not searched and its finds are not queued (they "
        "could not be linked back to it). The central write guard mints a missing primary key: "
        "find the writer that bypassed it (scripts/check_raw_writes.sh) and give the record a ULID",
    )
    return None


def _text(value: Any, limit: int) -> str:
    """Untrusted text for a stored field: no control characters, no ``->`` (the review reads the
    acquisition URL after the first ``->`` of a summary), capped."""
    return scrub(value or "").replace("->", "- >")[:limit]


def is_queueable(url: str) -> bool:
    """Whether ``enqueue_find`` could ever take this URL (a clean, SSRF-safe http(s) URL that is a
    page, not a search engine's redirect: ``search_redirect`` resolves those before this).
    """
    from src.utils.search_redirect import is_wrapper
    from src.utils.url_hygiene import clean_url

    return bool(clean_url(url)) and not is_wrapper(url)


def clean_for_log(value: Any, limit: int = 120) -> str:
    """Untrusted text made safe for a log line or an exception message."""
    return _text(value, limit)


class FindNotStored(Exception):
    """A confirmed find could not be written to the review queue (after retries). NOT a search
    result: the caller leaves its entity unsearched (not marked, not written), so the next run asks
    again; a find already queued costs nothing then."""


def queued_state(
    provider: str, url: str, origin: "Origin", legacy_key: Optional[tuple] = None
) -> str:
    """``fp.RECORDED`` when this find is already stored (any review status), ``fp.NOT_RECORDED``
    when it is not, ``fp.UNKNOWN`` when the store could not be read and nothing else says it is
    recorded. UNKNOWN is not an answer: the caller skips the find (no Grok request is spent on
    what may be queued already) but must NOT treat the entity as searched: the find is retried
    next run. ``legacy_key``: the once_key an older release used for the same find."""
    from src.utils.url_hygiene import clean_url

    clean = clean_url(url) or ""
    states = []
    if clean:
        states.append(fp.event_state(provider, (origin.key, clean)))
    if legacy_key:
        states.append(fp.event_state(provider, legacy_key))
    if fp.RECORDED in states:
        return fp.RECORDED
    if fp.UNKNOWN in states:
        _arm_exit_report()
        return fp.UNKNOWN
    return fp.NOT_RECORDED


def already_queued(
    provider: str, url: str, origin: "Origin", legacy_key: Optional[tuple] = None
) -> bool:
    """Whether to skip this find: it is recorded, OR the store cannot be read (UNKNOWN: skipped now,
    retried next run, so Grok is not paid again). Use ``queued_state`` where the difference
    matters, i.e. before an entity is marked as searched."""
    return queued_state(provider, url, origin, legacy_key) != fp.NOT_RECORDED


class FindStateUnknown(FindNotStored):
    """Whether a find is already queued could not be read (the store is unreadable). The caller
    leaves its entity unsearched (no done flag), so the next run asks again."""


_unknown_reported = 0
_unknown_lock = threading.Lock()
_exit_report_armed = False


def _arm_exit_report() -> None:
    """On the first UNKNOWN of a process, make sure the end-of-run alert is raised even by a phase
    that never calls :func:`report_unknown_skips` itself (link_assets, map finds, biographies):
    it runs at interpreter exit and reports only skips not reported yet, so no double alert.
    """
    global _exit_report_armed
    with _unknown_lock:
        if _exit_report_armed:
            return
        _exit_report_armed = True
    atexit.register(report_unknown_skips)


def unknown_skips() -> int:
    """How many find checks found the store unreadable in this run (the counted warnings of
    ``fetch_provenance.event_state``)."""
    from src.utils.observe import counted_warning_totals

    return sum(
        counted_warning_totals("fetch_provenance", "event_state_unknown").values()
    )


def report_unknown_skips() -> int:
    """End of run: one observe_error when finds were skipped as UNKNOWN since the last report (the
    first/25th-hit warnings of a long outage are easy to miss). Returns the new skips.
    """
    global _unknown_reported
    total = unknown_skips()
    with _unknown_lock:
        new, _unknown_reported = total - _unknown_reported, total
    if new > 0:
        observe_error(
            "find_queue",
            "unknown_skips",
            skipped=new,
            note="finds were skipped because the review queue could not be read; their entities "
            "were NOT marked searched and are retried next run. Check access to the DynamoDB "
            "api-cache table (CACHE_TABLE, IAM GetItem, throttling)",
        )
    return max(new, 0)


def _refusal(provider: str, verdict: str, url: str) -> Optional[str]:
    """The cleaned URL when this find may be queued, else None (said when it is a code error)."""
    if provider not in fp.FIND_PROVIDERS:
        observe_error(
            "find_queue",
            "bad_provider",
            provider=provider[:40],
            note="not a find provider: add it to fetch_provenance.FIND_PROVIDERS",
        )
        return None
    if verdict != RELEVANT:
        return None  # nobody is shown a link Grok has not called relevant
    from src.utils import link_safety
    from src.utils.url_hygiene import clean_url

    clean = clean_url(url) or None
    if clean and _is_redirect(provider, url):
        return None  # a Google redirect is never shown to a person (its target is)
    if clean and link_safety.is_flagged(clean, seen_in=f"find ({provider})"):
        return None  # nobody is shown a possibly malicious link (alerted when flagged)
    return clean


def _is_redirect(provider: str, url: str) -> bool:
    """Whether ``url`` is a Google redirect: one that reached the queue means its reader skipped
    ``search_redirect`` (a code gap, said)."""
    from src.utils.observe import observe_warn_counted
    from src.utils.search_redirect import is_wrapper

    if not is_wrapper(url):
        return False
    observe_warn_counted(
        "find_queue",
        "wrapper_refused",
        key=(provider[:40],),
        note="a Google redirect (google.com/goto) reached the review queue and was refused: "
        "the code that read this search result does not resolve redirects. Route its "
        "results through search_redirect.unwrap_results",
        provider=provider[:40],
    )
    return True


def _clean_value(v: Any, depth: int = 0) -> Any:
    """Untrusted text cleaned wherever it sits: strings, and the keys and values of dicts and lists
    (to a shallow depth; anything deeper is reduced to its type name)."""
    if isinstance(v, str):
        return _text(v, 500)
    if depth >= 3:
        return type(v).__name__
    if isinstance(v, dict):
        return {
            _text(k, 100): _clean_value(x, depth + 1) for k, x in list(v.items())[:50]
        }
    if isinstance(v, (list, tuple)):
        return [_clean_value(x, depth + 1) for x in v[:50]]
    return v


def _event_params(
    verdict: str, origin: Origin, params: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    return {
        # every text value is untrusted (link text, titles): same cleanup as the summary
        **{_text(k, 100): _clean_value(v) for k, v in (params or {}).items()},
        "relevancy": verdict,
        "origin_entity_type": origin.entity_type or None,
        "origin_entity_id": origin.entity_id or None,
        "source_doc": _text(origin.book, 200) or None,
        "source_url": _text(origin.source_url, 500) or None,
        "query": _text(origin.query, 200) or None,
    }


def _note_outcome(failed: bool) -> None:
    """Count finds that failed in a row (a stored or already-recorded find resets the count)."""
    global _consecutive_failures
    with _breaker_lock:
        _consecutive_failures = _consecutive_failures + 1 if failed else 0


def _record_with_retry(
    provider: str, clean: str, event_args: Dict[str, Any], key: tuple
) -> Tuple[str, int]:
    """Write the find's event, retrying a failed write. Returns ENQUEUED, ALREADY_QUEUED (the event
    exists: written by an earlier run) or FAILED (still not stored after the retries), and the number
    of tries made (one while the breaker is open).
    """
    # during an outage stop retrying after a few finds fail in a row: one try each, no stall
    attempts = _WRITE_ATTEMPTS if _consecutive_failures < _BREAKER_AFTER else 1
    for attempt in range(1, attempts + 1):
        if fp.record_fetch_event(once_key=key, **event_args):
            _note_outcome(False)
            return ENQUEUED, attempt
        if fp.event_recorded(provider, key):
            _note_outcome(False)
            return ALREADY_QUEUED, attempt  # the event exists: an earlier run queued it
        if attempt < attempts:
            time.sleep(_RETRY_BASE_S * attempt)
    _note_outcome(True)
    return FAILED, attempts


def enqueue_find(
    *,
    provider: str,
    url: str,
    verdict: str,
    origin: Origin,
    summary: str,
    params: Optional[Dict[str, Any]] = None,
    legacy_key: Optional[tuple] = None,
    revision: str = "",
) -> str:
    """Queue one found URL for human review. Returns ``ENQUEUED``, ``ALREADY_QUEUED`` (an earlier
    run queued it: pending, approved, rejected or submitted), ``REFUSED`` (no positive Grok verdict,
    an unsafe URL, or a provider that is not a find provider) or ``FAILED`` (the event could not be
    stored after retries: nothing is recorded, so the next run queues it again). Never raises.
    ``revision``: a later version of a find already queued for this entity (``find_recheck``: the
    changed page's checksum) - its own item, queued once per revision.
    """
    clean = _refusal(provider, verdict, url)
    if clean is None:
        return REFUSED
    try:
        if legacy_key and fp.event_recorded(provider, legacy_key):
            return ALREADY_QUEUED
        status, tries = _record_with_retry(
            provider,
            clean,
            dict(
                provider=provider,
                endpoint=clean,
                kind=fp.TEXTUAL,
                outcome=fp.HIT,
                request_params=_event_params(verdict, origin, params),
                result_summary=_text(summary, 300),
            ),
            (origin.key, clean, revision) if revision else (origin.key, clean),
        )
    except Exception as e:  # noqa: BLE001 - queueing must never crash a step
        _note_outcome(True)  # an unexpected error counts toward the breaker too
        observe_error(
            "find_queue",
            "error",
            provider=provider,
            err=type(e).__name__,
            note="the find was not queued; it is tried again next run. Check the task role's "
            "access to the api-cache table",
        )
        return FAILED
    if status == FAILED:
        observe_error(
            "find_queue",
            "write_failed",
            provider=provider,
            url=_text(url_for_alert(clean), 120),
            tries=tries,
            note=f"the review item could not be stored after {tries} try(ies); it is tried again next run. Check the "
            "task role's DynamoDB access to the api-cache table and its throttling",
        )
    elif status == ENQUEUED:
        observe(
            "find_queue",
            "enqueued",
            status="ok",
            provider=provider,
            origin=_text(origin.key, 60),
            url=_text(clean, 120),
        )
    return status
