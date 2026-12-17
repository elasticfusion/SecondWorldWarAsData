"""Casualty provenance and drop accounting.

* Every casualty item that is dropped goes through :func:`drop_casualty` (one ``report_drop`` line:
  reason class, field, sub-event, quote) and is counted on the event's :class:`DropLedger`; the
  extractor raises when the ledger is not empty, so the event is not marked processed and the next
  run retries it (``phase2_extract._on_chunks_dropped`` caps the retries and alerts).
* Every kept casualty records the paragraph(s) that hold its quote and how the quote matched
  (:func:`locate_quote`): ``exact`` / ``near`` / ``unlocated`` (``source.quote_status``).
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from src.extraction.windows import REPAIRED
from src.utils.drop_report import CODE, MODEL_OUTPUT, PROMPT_CONTRACT, report_drop
from src.utils.observe import error_site, observe_warn_counted
from src.utils.paragraph_numbers import paragraph_number
from src.utils.quote_match import EXACT, NEAR, fragments, locate, normalize

ENTITY = "casualties"
EXACT_STATUS, NEAR_STATUS, UNLOCATED = EXACT, NEAR, "unlocated"
# a transient key on an answer item (the item schema allows "^_" keys): where its quote was found
LOCATION_KEY = "_quote_location"
# the statuses a location may carry, and the bounds ``take_location`` enforces
STATUSES = frozenset({EXACT, NEAR, UNLOCATED})
MAX_LOCATION_PARAGRAPHS = 50
# a quote part longer than this is not matched (matching cost grows with it): it is "unlocated"
MAX_QUOTE_WORDS = 300
# the top-level fields prompts/casualties.yaml tells the model to leave null when the text does not
# say ("leave both [nationality and side] null/unknown", "PersonID/PlaceID ... or null"): a null
# there that the validator rejects is the prompt's gap (prompt_contract); a null anywhere else is
# the model breaking the prompt (model_output). tests/test_casualty_drops_provenance.py pins them
# to the prompt text.
PROMPT_ALLOWS_NULL = frozenset({"side", "nationality", "PersonID", "PlaceID"})


class UnquotedCasualty(ValueError):
    """A casualty without a non-blank original_text: never written (owner rule 2026-12-16)."""


@dataclass
class DropLedger:
    """The casualty items dropped while extracting ONE event."""

    event_id: Optional[str] = None
    dropped: int = 0
    by_reason: Dict[str, int] = field(default_factory=dict)
    # drops whose cached answer would be re-served unchanged (the model's, or the prompt's): the
    # answer must be evicted for the retry to be a new ask
    evictable: int = 0
    # Grok cache key of each chunk asked, by the Sub-eventIDs it held, and the keys whose answer
    # produced an evictable drop
    chunk_keys: Dict[str, str] = field(default_factory=dict)
    bad_keys: Set[str] = field(default_factory=set)
    book: Optional[str] = None  # the book scope of the cache entries


_LEDGER: ContextVar[Optional[DropLedger]] = ContextVar("casualty_drops", default=None)
_EVICTABLE = (MODEL_OUTPUT, PROMPT_CONTRACT)


@contextlib.contextmanager
def drop_ledger(event_id: Optional[str]) -> Iterator[DropLedger]:
    """Collect the drops of one event's extraction (this thread/context)."""
    ledger = DropLedger(event_id=event_id)
    token = _LEDGER.set(ledger)
    try:
        yield ledger
    finally:
        _LEDGER.reset(token)


def drop_casualty(
    reason_class: str,
    field_name: str,
    message: str,
    *,
    sub_event_id: Optional[str] = None,
    item: Any = None,
) -> None:
    """Report (``report_drop``) and count one dropped casualty item, or a whole answer that held
    none usable (``item`` None)."""
    ledger = _LEDGER.get()
    quote = item.get("original_text") if isinstance(item, dict) else None
    report_drop(
        ENTITY,
        reason_class,
        field_name,
        message,
        sub_event_id=sub_event_id,
        event_id=ledger.event_id if ledger else None,
        quote=quote if isinstance(quote, str) else None,
        item=item,
    )
    if ledger is None:
        observe_warn_counted(
            ENTITY,
            "drop_without_ledger",
            key=(reason_class,),
            reason_class=reason_class,
            note="a casualty item was dropped outside an event extraction, so no event is "
            "kept unprocessed for it; call it only inside casualty_provenance.drop_ledger",
        )
        return
    ledger.dropped += 1
    ledger.by_reason[reason_class] = ledger.by_reason.get(reason_class, 0) + 1
    if reason_class in _EVICTABLE:
        ledger.evictable += 1


@contextlib.contextmanager
def chunk_asked(cache_key: str, sub_event_ids: List[str]) -> Iterator[None]:
    """Record the Grok cache key of one chunk asked for (under its Sub-eventIDs); when the block
    drops an evictable item the key is marked bad (``evict_dropped_answers`` evicts it).
    """
    ledger = _LEDGER.get()
    if ledger is None:
        yield
        return
    before = ledger.evictable
    for seid in sub_event_ids:
        ledger.chunk_keys[str(seid)] = cache_key
    try:
        yield
    finally:
        if ledger.evictable > before:
            ledger.bad_keys.add(cache_key)


def mark_window_bad(window_id: Any) -> None:
    """The answer cached for the chunk of ``window_id`` held an item the text does not support.

    One bad item marks the whole chunk's answer: the retry re-asks the whole chunk, including its
    good items (the cache holds one answer per chunk, not per item).
    """
    ledger = _LEDGER.get()
    key = ledger.chunk_keys.get(str(window_id)) if ledger else None
    if ledger is not None and key:
        ledger.bad_keys.add(key)


def evict_dropped_answers(grok_client: Any, ledger: DropLedger) -> int:
    """Remove from Grok's cache the answers that produced an evictable drop (the model's or the
    prompt's fault): a cached answer is re-served unchanged, so without this every retry re-reads
    the same bad answer. Returns how many were removed; one counted warning says how many.
    """
    if not ledger.bad_keys:
        return 0
    from src.grok_client import book_scope

    removed = 0
    try:
        with book_scope(ledger.book):
            cache = grok_client._get_cache("casualties")
            for key in sorted(ledger.bad_keys):
                removed += cache.pop(key, None) is not None
    except (
        Exception
    ) as e:  # noqa: BLE001 - alerted: the retry would re-read the bad answer
        observe_warn_counted(
            ENTITY,
            "evict_failed",
            key=(type(e).__name__,),
            event_id=ledger.event_id or "",
            err=error_site(e),
            note="the cached answers of dropped items could not be evicted, so the retry may "
            "re-read the same answer: clear them with GrokClient.clear_cache_entry or fix the cache",
        )
        return removed
    observe_warn_counted(
        ENTITY,
        "answers_evicted",
        key=(ledger.event_id or "",),
        event_id=ledger.event_id or "",
        evicted=removed,
        asked_bad=len(ledger.bad_keys),
        note="cached Grok answers that produced dropped items were evicted so the next run asks "
        "again (no action needed unless the same event is held for review repeatedly)",
    )
    return removed


def classify_validation_error(error: Any) -> Tuple[str, str]:
    """(reason class, field) of a jsonschema ``ValidationError`` on a casualty item.

    * ``type`` of a null in a field the prompt allows to be null (``PROMPT_ALLOWS_NULL``) but the
      validator wants a value -> ``prompt_contract``;
    * a missing required field, a null anywhere else, a value outside an enum, any other wrong
      type, a quote over its length cap -> ``model_output``;
    * anything else (e.g. a key left after the unmodeled-key strip) -> ``code``.
    """
    path = [str(p) for p in getattr(error, "absolute_path", [])]
    name = ".".join(path)
    validator = getattr(error, "validator", "")
    if validator == "required":
        # "'description' is a required property"
        parts = str(getattr(error, "message", "")).split("'")
        name = ".".join(path + [parts[1]]) if len(parts) > 1 else name
        return MODEL_OUTPUT, name or "required"
    name = name or str(validator)
    if (
        validator == "type"
        and getattr(error, "instance", 0) is None
        and name in PROMPT_ALLOWS_NULL
    ):
        return PROMPT_CONTRACT, name
    if validator in ("type", "enum", "pattern", "format", "maxLength"):
        return MODEL_OUTPUT, name
    return CODE, name


def quote_too_long(quote: Any) -> bool:
    """True when a part of ``quote`` has more than ``MAX_QUOTE_WORDS`` words (not matched)."""
    return isinstance(quote, str) and any(
        len(p.split()) > MAX_QUOTE_WORDS for p in fragments(quote)
    )


def locate_quote(quote: Any, fulltext: Any) -> Tuple[List[int], str]:
    """(the paragraph numbers of ``fulltext`` (``{"Paragraph_<n>": text}``) that hold ``quote``,
    ``exact`` | ``near`` | ``unlocated``). ``quote_match.locate`` - the one matcher. A quote with
    a part over ``MAX_QUOTE_WORDS`` words is not matched (``unlocated``)."""
    if quote_too_long(quote):
        return [], UNLOCATED
    raw = {
        n: str(t or "")
        for k, t in (fulltext or {}).items()
        if (n := paragraph_number(k)) is not None
    }
    index = [(n, normalize(t)) for n, t in sorted(raw.items())]
    nums, how = locate(quote, index, list(raw)) if raw else ([], "")
    return (nums, how) if how else ([], UNLOCATED)


class QuoteLocation(dict):
    """A quote's location as the CODE stamped it. The model's JSON cannot hold one (it parses to
    plain dicts), so a ``_quote_location`` the model forged is never believed (``take_location``).
    """


def has_quote(quote: Any) -> bool:
    """True when ``quote`` is a string with at least one word in it ("", "...", "!!" are not)."""
    return isinstance(quote, str) and bool(fragments(quote))


def stamp_location(item: Any, nums: List[int], status: str) -> None:
    """Remember on an answer item where its quote was found (read by ``take_location``)."""
    if isinstance(item, dict):
        item[LOCATION_KEY] = QuoteLocation(
            paragraph_numbers=list(nums), quote_status=status
        )


def settled_location(how: str, nums: List[int]) -> Tuple[List[int], str]:
    """(paragraphs, status) of a window item ``windows.settle`` settled ``how``: its own verbatim
    quote is ``exact``, the source's passage in its place ``near``; a quote that is the first
    sentence naming the item (``named``) or none (``unquoted``) is no quote of the statement:
    ``unlocated``, citing no paragraph."""
    if how == EXACT:
        return list(nums), EXACT
    if how == REPAIRED:
        return list(nums), NEAR
    return [], UNLOCATED


def _valid_location(loc: Any) -> bool:
    nums = loc.get("paragraph_numbers") if isinstance(loc, QuoteLocation) else None
    return (
        isinstance(nums, list)
        and len(nums) <= MAX_LOCATION_PARAGRAPHS
        and all(type(n) is int and n > 0 for n in nums)
        and loc.get("quote_status") in STATUSES
    )


def take_location(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The location the code stamped on an item (removed from it), or None: a value that is not a
    well-formed ``QuoteLocation`` (a model's forgery) is discarded."""
    loc = item.pop(LOCATION_KEY, None)
    return dict(loc) if _valid_location(loc) else None


def warn_unlocated(sub_event_id: Optional[str], item: Dict[str, Any], why: str) -> None:
    """A kept casualty whose quote is in none of its paragraphs: likely a hallucinated quote."""
    observe_warn_counted(
        ENTITY,
        "quote_unlocated",
        key=(why,),
        sub_event_id=sub_event_id or "",
        quote=str(item.get("original_text") or "")[:80],
        why=why,
        note="the quote was not found in the paragraphs of its sub-event (likely a quote the "
        "model made up, or text the parsed paragraphs lack); the casualty is stored with "
        "quote_status unlocated - check it against the source before citing it",
    )
