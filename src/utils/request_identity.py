"""Identity stamped into every book-bound Grok request and checked on every answer (owner,
2026-11-11).

A book-bound request (events, the per-chapter entity prompts, the optional extractors) carries:

* ``BookID`` - the book's deterministic ULID (``deterministic_ids.book_id``): an answer from another
  book's request is caught;
* ``RequestID`` - a short hash of the request itself (prompt + system prompt + kind, before this
  block is added): an answer to ANOTHER request of the same book is caught too. The BookID alone
  would not have caught 2026-11-11's bug - batch answers stored under each other's keys, all from
  one book.

Grok is asked to echo both as top-level fields of its JSON answer. ``verify`` checks them (on a
live answer and on a cached one alike) and removes them, so callers see the answer unchanged:

* ``ok`` - both match;
* ``mismatch`` - an id differs: the answer belongs to another request - never accepted;
* ``missing`` - not echoed: cannot be proven wrong, but not proven right either;
* ``unverifiable`` - the answer is not a JSON object (an array cannot carry the fields);
* ``unproven`` - a CACHED answer that was accepted earlier without its echo (``mark_unproven``):
  still not proven, read as such, never re-stamped as if it had echoed.

Deterministic, so the cache key of a request is the same run to run.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional, Tuple

# Kinds whose answers belong to one book's chapter (not cross-book enrichment like a person's
# biography or a place's coordinates). Each is asked for a JSON object and read through
# ``GrokClient.extract_json``, which stamps + verifies (a kind read through ``chat_completion``
# would have ``cache_key_for`` name a key its reads never use - so none may be). A bare array that
# comes back anyway is ``unverifiable``: accepted, not proven.
BOOK_BOUND = frozenset(
    {
        "events",
        "dates",
        "places",
        "people",
        "peoplegroups",
        "weather",
        "logistics",
        "casualties",
        "people_groups",
        "equipment_broad",
        "equipment_refine",
        "supplemental",
        "source_section",
        # a post named instead of a person, read against its paragraph (title_identity)
        "title_person",
    }
)
# Phase 3 kinds whose answer is a JSON object about NO single book (a unit, a place, a designation, a
# licence, a search-result verdict, an image verdict): the request's own RequestID is echoed, and
# the BookID too when a book is in scope (``DOC_BOUND`` kinds: the answer is about one document).
# One-word and free-text answers cannot carry an echo: their proof is the id the batch returns
# with each result (``batch_api.align_by_request_id``, strict for Phase 3).
REQUEST_BOUND = frozenset(
    {
        "group_enrichment",
        "place_enrichment",
        "equipment_disambiguation",
        "license_check",
        "openserp_verify",
        "openserp_verify_batch",
        # a found page judged on its own text + summarized (openserp_enrichment, owner 2026-12-11)
        "openserp_page_verdict",
        "people_group_source_recheck",
        "equipment_source_recheck",
        "unit_patch_vision",
        "vision_verification",
        "external_maps_verification",
        "nara_scan_vision",  # a NARA scan page against its citation (src/enrichment/nara_vision)
        "photo_relevance_vision",  # a web photo against its entity (src/enrichment/web_photos)
        # a person's portrait against the person it is filed for. Vision kind, like the two above:
        # the caller must use extract_json_with_image / extract_json_with_image_base64 with
        # cache_type="portrait_check" and ask for a JSON OBJECT (an array cannot echo the id).
        # RequestID only (the client stamps no BookID on a request-bound kind, only on DOC_BOUND).
        "portrait_check",
        # a place's coordinates (src/enrichment/places_grok_geocode.ask_geocode, owner Q7
        # 2026-12-07): read through extract_json; the answer is about a place name, shared across
        # books, so its cache key stays book-free and it carries the RequestID alone.
        "place_geocode",
    }
)
DOC_BOUND = frozenset({"in_doc_map_vision", "map_features_legend", "map_features_tile"})
_MARK = "\n\nANSWER IDENTITY (required):"
_RID = re.compile(r'"RequestID": "([0-9a-f]{16})"')


def is_bound(cache_type: str, book: Optional[str]) -> bool:
    """A request that carries BookID + RequestID: a chapter kind with a book in scope, or a
    document-bound kind (``DOC_BOUND``) with one."""
    return bool(book) and (cache_type in BOOK_BOUND or cache_type in DOC_BOUND)


def is_request_bound(cache_type: str) -> bool:
    """A request that carries its RequestID (and the BookID too when ``is_bound``)."""
    return cache_type in REQUEST_BOUND or cache_type in DOC_BOUND


def request_id(prompt: str, system_prompt: Optional[str], cache_type: str) -> str:
    """The request's own id: a short hash of what is asked (before the identity block)."""
    h = hashlib.sha256(f"{cache_type}\0{system_prompt or ''}\0{prompt}".encode("utf-8"))
    return h.hexdigest()[:16]


def _block(bid: str, rid: str) -> str:
    if not bid:
        return (
            f"{_MARK} your JSON answer must be an object and include, at its top level, "
            f'"RequestID": "{rid}" - copied exactly. It identifies this request; do not use it '
            f"anywhere else in the answer."
        )
    return (
        f"{_MARK} your JSON answer must be an object and include, at its top level, "
        f'"BookID": "{bid}" and "RequestID": "{rid}" - copied exactly. They identify this '
        f"request; do not use them anywhere else in the answer."
    )


def stamp(
    prompt: str,
    system_prompt: Optional[str],
    cache_type: str,
    book: Optional[str],
    basis: Optional[str] = None,
) -> Tuple[str, str, str]:
    """(the prompt with its identity block, BookID, RequestID). ``book`` None/"": a request-only
    kind: the block carries the RequestID alone and the BookID returned is "".

    ``basis`` - a caller's STABLE cache key, when it has one (supplemental): its prompt text
    varies between a batch submit and the retrieve re-run, so the RequestID must come from the
    stable key or the cached answer would never match. Idempotent: a prompt that ENDS with this
    book's well-formed block is returned as is, with the RequestID it carries. Text that merely
    contains the marker (a chapter quoting it) is never taken for a block, nor cut."""
    from src.utils.deterministic_ids import book_id

    bid = book_id(book) if book else ""  # "" = a request-only kind (no book)
    if _MARK in prompt:
        head, tail = prompt.rsplit(_MARK, 1)
        found = _RID.search(tail)
        # a block is only OURS when its id is the one this request hashes to: text that ends with
        # a well-formed block of its own choosing (a scraped page) is not taken for ours
        if (
            found
            and prompt.endswith(_block(bid, found.group(1)))
            and found.group(1) == request_id(basis or head, system_prompt, cache_type)
        ):
            return prompt, bid, found.group(1)
    rid = request_id(basis or prompt, system_prompt, cache_type)
    return prompt + _block(bid, rid), bid, rid


# The field an accepted-but-unechoed answer is cached with: the RequestID it was ASKED with (so a
# cached answer stored under another request's key is still a mismatch), never the echo fields.
UNPROVEN_KEY = "_IdentityUnproven"
# Every identity field an answer can carry (readers strip all of them).
IDENTITY_FIELDS = ("BookID", "RequestID", UNPROVEN_KEY)


def mark_unproven(result: dict, rid: str) -> dict:
    """The answer as it is cached when it was accepted WITHOUT echoing its identity: it records
    which request it answered (``<RequestID>:<seal>``), and that this was not proven. Writing
    ``BookID``/``RequestID`` into it instead would turn the next read into a false ``ok``.

    The seal is a hash of the answer and the RequestID, so a MODEL answer carrying the marker
    (the RequestID is in the prompt; scraped text could ask for it) does not pass for one we
    stored: its seal does not match and it reads ``missing`` (re-asked and said), not ``unproven``.
    """
    body = {k: v for k, v in result.items() if k not in IDENTITY_FIELDS}
    return {**body, UNPROVEN_KEY: f"{rid}:{_seal(body, rid)}"}


def _seal(body: dict, rid: str) -> str:
    text = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(f"{rid}\0{text}".encode("utf-8")).hexdigest()[:16]


def verify(result: Any, bid: str, rid: str) -> Tuple[Any, str]:
    """(the answer without its identity fields, status) - see the module docstring. A field that
    is present and wrong is a ``mismatch``; one that is absent (none, or only one echoed) is
    ``missing``; an answer cached by ``mark_unproven`` for this request is ``unproven``.
    """
    if not isinstance(result, dict):
        return result, "unverifiable"
    got = {k: result.pop(k, None) for k in IDENTITY_FIELDS}
    if _differs(got["BookID"], bid) or _differs(got["RequestID"], rid):
        return result, "mismatch"
    marker = _marker(got[UNPROVEN_KEY], result, rid)
    if marker == "mismatch":
        return result, "mismatch"
    if (bid and got["BookID"] is None) or got["RequestID"] is None:
        return result, ("unproven" if marker == "ours" else "missing")
    return result, "ok"


def _marker(value: Any, body: dict, rid: str) -> str:
    """The unproven marker: ``absent``; ``mismatch`` (stored for another request); ``ours``
    (``mark_unproven`` sealed this answer for this request); ``forged`` (a bad seal)."""
    if value is None:
        return "absent"
    marked_for, _, seal = str(value).partition(":")
    if marked_for != rid:
        return "mismatch"
    return "ours" if seal == _seal(body, rid) else "forged"


def _differs(echoed: Any, expected: str) -> bool:
    """An identity field that is present (and expected) and not the expected value."""
    return bool(expected) and echoed is not None and str(echoed) != expected
