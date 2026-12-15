"""Shared utilities for chunked extraction with truncation recovery."""

import logging
from typing import Any, Callable, Dict, List, Optional, TypeVar

from src.grok_client import GrokTruncationError, BatchModeCollecting
from src.utils.observe import observe, observe_error, observe_warn_counted

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ChunkResults(Dict[str, T]):
    """The merged results of extract_with_chunk_halving: a plain dict (existing callers are
    unchanged) with ``dropped``, the number of (sub)chunks that were NOT extracted. A caller must not
    mark the event processed for this entity type while ``dropped`` is non-zero."""

    dropped: int = 0


class ChunksDropped(Exception):
    """Some chunks of an entity type were not extracted: the event is not marked processed for it
    (the answered chunks are saved) and the next run retries it."""


def carry_dropped(source: Dict[str, Any], target: Dict[str, Any]) -> Dict[str, Any]:
    """``target`` (e.g. results re-keyed to the real sub-events) with ``source``'s dropped count."""
    out: ChunkResults = ChunkResults(target)
    out.dropped = getattr(source, "dropped", 0)
    return out


def raise_if_dropped(results: Any, entity_type: str, where: str) -> None:
    """Raise ChunksDropped when ``results`` lost chunks (call after the answered ones are saved)."""
    dropped = getattr(results, "dropped", 0)
    if dropped:
        # ONE error per affected event (Slack-deduped per scope.event with a repeat count)
        observe_error(
            "chunk",
            "event_chunks_dropped",
            note=f"{dropped} {entity_type} chunk(s) of {where} were NOT extracted, so the event "
            "is not marked processed for it: check the preceding chunk.skipped/item_dropped "
            "lines for the cause, then re-run Phase 2",
            entity=entity_type,
            dropped=dropped,
            event_file=where,
        )
        raise ChunksDropped(
            f"{dropped} {entity_type} chunk(s) of {where} were not extracted; "
            "the event is not marked processed for it"
        )


def _replace(out: Dict[str, Any], new: Dict[str, Any]) -> None:
    out.update(new)


def extend_lists(out: Dict[str, Any], new: Dict[str, Any]) -> None:
    """Merge for results keyed by sub-event whose values are LISTS: a sub-event split across
    several chunks (long text windows) accumulates every chunk's items instead of the last one
    replacing the others."""
    for key, items in (new or {}).items():
        if isinstance(items, list):
            out.setdefault(key, []).extend(items)  # type: ignore[union-attr]
        else:
            out[key] = items


def ask_all(items: List[Any], ask: Callable[[Any], None]) -> None:
    """``ask`` each item; a queued one (BatchModeCollecting) does not stop the rest - every request
    joins this batch round - and the signal is raised once all were asked."""
    collecting: Optional[BatchModeCollecting] = None
    for item in items:
        try:
            ask(item)
        except BatchModeCollecting as e:
            collecting = collecting or e
    if collecting is not None:
        raise collecting


def _extract_one_chunk_recursive(
    chunk: List[Any],
    extract_fn: Callable[[List[Any]], Dict[str, T]],
    entity_type: str,
    out: "ChunkResults[T]",
    merge: Optional[Callable[[Dict[str, T], Dict[str, T]], None]] = None,
) -> None:
    """Extract one chunk, RECURSIVELY halving on truncation down to a single item.

    A half that STILL truncates splits again (the old code dropped it whole — losing ~half the
    items). Base case: a single item that still truncates is dropped alone (OBSERV), not a half-chunk.
    BatchModeCollecting is NEVER swallowed (the batch-COLLECT signal must propagate so the caller does
    not mark the event processed — the optional-entity-zero bug). Merges into ``out`` in place.
    """
    try:
        (merge or _replace)(out, extract_fn(chunk))
        return
    except BatchModeCollecting:
        raise  # collect pass: propagate, never swallow
    except GrokTruncationError:
        if len(chunk) <= 1:
            # Base case: a single item that still truncates. Drop ONLY this item (not a half-chunk)
            # so the rest of the batch is unaffected — visible, not silent.
            out.dropped += 1
            # per-chunk line is COUNTED (an outage drops many chunks); the one observe_error per
            # affected event is raised by raise_if_dropped
            observe_warn_counted(
                "chunk",
                "item_dropped",
                key=(entity_type, "truncated_at_size_1"),
                note=f"a {entity_type} item is too large to extract even alone and was NOT "
                "extracted; the event is not marked processed for it. Shrink the window size "
                "(or raise the output limit), then re-run Phase 2",
                entity=entity_type,
                size=len(chunk),
                reason="truncated_at_size_1",
            )
            return
        mid = len(chunk) // 2
        observe_warn_counted(
            "chunk",
            "split",
            key=(entity_type,),
            entity=entity_type,
            size=len(chunk),
            left=mid,
            right=len(chunk) - mid,
            note="the answer was truncated: the chunk is halved and asked again; lower "
            "the chunk size if this repeats",
        )
        # Recurse per half so a persistently-truncating half keeps halving (not dropped whole).
        # Both halves are asked even when the first is queued (batch mode), so they share a round.
        ask_all(
            [chunk[:mid], chunk[mid:]],
            lambda half: _extract_one_chunk_recursive(
                half, extract_fn, entity_type, out, merge
            ),
        )
    except Exception as e:  # noqa: BLE001
        # Non-truncation failure on this (sub)chunk: skip it gracefully so one bad chunk can't abort
        # the whole batch (preserves the prior leniency), but make it VISIBLE. NOT recursed (halving
        # only helps truncation) and NOT propagated (except BatchModeCollecting above).
        out.dropped += 1
        observe_warn_counted(
            "chunk",
            "skipped",
            key=(entity_type, type(e).__name__),
            note=f"a {entity_type} chunk failed and was NOT extracted; the event is not marked "
            "processed for it and the next Phase 2 run retries it",
            entity=entity_type,
            size=len(chunk),
            reason=f"{type(e).__name__}: {' '.join(str(e).split())[:200]}",
        )


def extract_with_chunk_halving(
    chunks: List[List[Any]],
    extract_fn: Callable[[List[Any]], Dict[str, T]],
    entity_type: str,
    merge: Optional[Callable[[Dict[str, T], Dict[str, T]], None]] = None,
) -> "ChunkResults[T]":
    """Run extract_fn on each chunk. On truncation, RECURSIVELY halve and retry down to a single
    item (a too-large single item is dropped alone, with OBSERV). The batch-COLLECT signal
    (BatchModeCollecting) always propagates - AFTER every chunk was asked: stopping at the first
    queued chunk queued one chunk per batch round (chapter 8's weather took six rounds, one chunk
    each, 2026-11-13).

    Args:
        chunks: List of chunk lists (each chunk is a list of items to process)
        extract_fn: Function that takes a chunk and returns a dict of results
        entity_type: Name for logging (e.g., "casualties")

    Returns:
        Merged results from all chunks: a dict subclass whose ``dropped`` attribute counts the
        chunks that could not be extracted (see ChunkResults).
    """
    all_results: ChunkResults[T] = ChunkResults()
    ask_all(
        chunks,
        lambda chunk: _extract_one_chunk_recursive(
            chunk, extract_fn, entity_type, all_results, merge
        ),
    )
    # Summary: items submitted vs results recovered, so net loss from truncation-drops / skipped
    # sub-chunks is visible (the per-branch OBSERV lines above explain any shortfall).
    items_in = sum(len(c) for c in chunks)
    observe(
        "chunk",
        "summary",
        status="ok",
        entity=entity_type,
        chunks=len(chunks),
        items_in=items_in,
        results_out=len(all_results),
    )
    return all_results
