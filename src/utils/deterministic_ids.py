"""Deterministic, content-derived identifiers for events (HIGH-1 #1).

An event's identity is a pure function of its STABLE source location (book + chapter + section),
not a fresh random ULID from the LLM each run. Re-extracting the same source unit therefore yields
the SAME ``EventID`` — so dependents (maps/weather/casualties/images/source_section) never dangle
across re-runs, and the LLM-supplied id is derived/validated rather than trusted.

The output is a normal 26-char Crockford-base32 ULID string (schema-compatible: matches
``^[0-9A-HJKMNP-TV-Z]{26}$``) — only its DERIVATION is deterministic (128 bits from a sha256 of the
identity key instead of timestamp+randomness). A version tag in the hash input allows a deliberate,
non-silent re-key in the future.

Single source of truth: all event-producing paths must mint ids through here (never ``ulid.new()``
for an EventID/Sub-eventID), so identity is consistent across the codebase.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Dict, Optional

import ulid
from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

# Bump ONLY for an intentional, corpus-wide re-key (changes every derived id by design).
_SCHEMA = "v1"
# EventID / Sub-eventID derivation (owner Q2, 2026-12-06: one deliberate re-key). v2: the book is
# its exact slug (immutable, like BookID); chapter / section / sub-event names are normalised
# Unicode-aware (NFKC + casefold, every script's letters kept), so a German or Cyrillic title no
# longer collapses to "" and collides; the chapter is its structural key (``chapter_key``), not
# its free-text title. The v1 derivation is kept as ``event_id_v1`` for the id_aliases pointers.
_EVENT_SCHEMA = "v2"


def _normalize(text: Optional[str]) -> str:
    """Lowercase, strip punctuation, collapse whitespace — so trivial reformatting of a title does
    not change identity. ``None``/empty normalize to the empty string."""
    if not text:
        return ""
    cleaned = re.sub(r"[^0-9a-z]+", " ", str(text).lower())
    return " ".join(cleaned.split())


_EMPTY_NORM_DEFAULT_NOTE = (
    "a non-empty {field} normalised to '' (no [0-9a-z] characters), so every such {field} under "
    "the same parent gets the SAME id; give it a Latin/ASCII label (the derivation is unchanged "
    "so stored ids stay stable)"
)
# a book slug is immutable, so "give it a Latin label" is not actionable for books
_EMPTY_NORM_NOTES = {
    "book": (
        "a non-Latin book slug gives an empty normalised part: owner decision (see TODO "
        "ULID/schema owner question on Unicode-aware ids)"
    ),
}


def _normalize_unicode(text: Optional[str]) -> str:
    """NFKC + casefold, every run of non-letters/digits (any script) to one space, trimmed:
    trivial reformatting does not change identity, and "Lüttich" stays distinct from "Luttich".
    """
    import unicodedata

    if not text:
        return ""
    folded = unicodedata.normalize("NFKC", str(text)).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", folded).split())


def chapter_key(parsed: Dict[str, Any]) -> str:
    """The structural key of a parsed chapter: ``chapter<N>`` from its ``chapter_number`` (the
    ``contentrepository/<slug>/chapterN/`` folder Phase 0 writes), stable however the title is
    OCR'd or edited. A chapter without a number falls back to its title (counted alert).
    """
    number = parsed.get("chapter_number")
    if number not in (None, ""):
        return f"chapter{str(number).strip()}"
    observe_warn_counted(
        "ids",
        "chapter_without_number",
        key=("title_fallback",),
        note="a parsed chapter has no chapter_number, so its EventID is derived from its title "
        "(changes if the title is re-OCR'd); set chapter_number in the chapter meta",
        book=str(parsed.get("book") or "")[:60],
        title=str(parsed.get("chapter_title") or "")[:60],
    )
    return str(parsed.get("chapter_title") or "")


def _normalize_checked(text: Optional[str], field: str) -> str:
    """``_normalize`` plus a collision-risk alert: a non-empty input that normalises to "" (e.g. an
    all-non-Latin name, since only [0-9a-z] survive) shares its id with every other such input.
    The derivation is NOT changed (that would re-key stored ids); this only makes it visible.
    """
    norm = _normalize(text)
    if not norm and text and str(text).strip():
        observe_warn_counted(
            "ids",
            "normalize_empty",
            key=(field,),
            note=_EMPTY_NORM_NOTES.get(field, _EMPTY_NORM_DEFAULT_NOTE).format(
                field=field
            ),
            field=field,
            sample=str(text)[:40],
        )
    return norm


def _ulid_from_key(key: str) -> str:
    """Mint a deterministic, schema-valid ULID string from an identity key (first 128 bits of its
    sha256 digest)."""
    digest = hashlib.sha256(key.encode("utf-8")).digest()[:16]
    return str(ulid.from_bytes(digest))


def bibliography_id(group_hash: str) -> str:
    """Deterministic ``BibliographyID`` of a cited work, from the 16-hex grouping hash that also
    names its file (``bibliography._bib_hash``: ``bib_<hash>.json``). One citation therefore has
    one id in every task and every round, so the shared-record upload never sees two ids for one
    file (``record_lock.key_collision``). The ``v1`` is part of the stored identity."""
    return _ulid_from_key(f"bibliography|v1|{group_hash}")


def equipment_stub_id(name: Optional[str]) -> Optional[str]:
    """Deterministic EquipmentID of a related-equipment stub, from the normalised name; ``None``
    when the name has no letters or digits (the caller mints a random id). The ``v1`` here is part
    of the stored identity of existing stubs and is independent of ``_SCHEMA``."""
    norm = _normalize_checked(name, "equipment_name")
    return _ulid_from_key(f"equipment-stub|v1|{norm}") if norm else None


def event_id(book: Optional[str], chapter: Optional[str], section: str = "full") -> str:
    """Deterministic ``EventID`` for one source section (v2).

    One Event per source section (chunk-split chapters are merged into a single Event upstream, so
    ``section`` defaults to ``"full"``). Derived from the book's exact slug + the chapter's key
    (``chapter_key``) + ``section`` only. JSON-joined, so no part can make two identities collide.
    """
    import json

    if not book:
        observe_warn_counted(
            "ids",
            "event_without_book",
            key=("event",),
            note="an EventID was derived with no book slug, so it can collide with another "
            "book's chapter of the same key; find the caller (the event / notes / windows pass) "
            "and give it the chapter's book",
            chapter=str(chapter or "")[:60],
        )
    return _ulid_from_key(
        json.dumps(
            [
                "event",
                _EVENT_SCHEMA,
                str(book or ""),
                _normalize_unicode(chapter),
                _normalize_unicode(section or "full"),
            ]
        )
    )


def event_id_v1(
    book: Optional[str], chapter: Optional[str], section: str = "full"
) -> str:
    """The v1 ``EventID`` (book + chapter TITLE, ASCII-normalised): only to point old ids at the
    new ones (scripts/rekey_event_ids.py). Never mint a new id with it."""
    key = "|".join(
        [
            "event",
            _SCHEMA,
            _normalize_checked(book, "book"),
            _normalize_checked(chapter, "chapter"),
            _normalize_checked(section, "section"),
        ]
    )
    return _ulid_from_key(key)


def sub_event_id(
    parent_event_id: str,
    *,
    para_start: Optional[int] = None,
    para_end: Optional[int] = None,
    name: Optional[str] = None,
) -> str:
    """Deterministic ``Sub-eventID``, stable WITHIN its parent event.

    Preferred key is the sub-event's paragraph range (objective, stable across runs); falls back to
    a normalized ``name`` only when no range is available (less stable — the model can reword). At
    least one of (para_start/para_end) or ``name`` must be provided."""
    import json

    if para_start is not None or para_end is not None:
        locator = f"p{para_start}-{para_end}"
    elif name:
        locator = f"n:{_normalize_unicode(name)}"
    else:
        raise ValueError("sub_event_id requires a paragraph range or a name")
    return _ulid_from_key(
        json.dumps(["subevent", _EVENT_SCHEMA, str(parent_event_id), locator])
    )


def footnote_id(
    book: Optional[str],
    chapter: Optional[str],
    number: object,
    ref_type: str = "footnote",
) -> str:
    """Deterministic id of ONE footnote/endnote of a chapter: the ``Sub-eventID`` of its notes-event
    sub-event and (the same ULID) the ``NarrativeNoteID`` of its pointer record, so a bibliography
    mention, the note and its pointer name one footnote by one id in every run.

    Derived from the book's exact slug + the PARSED FILE's stem (``chapter`` = ``chapter4c01``,
    ``chapter4a``: the value a bibliography mention names as its ``chapter``; never ``chapter_key``,
    which is ``chapter4`` for every chunk / section file of the chapter, whose notes restart or
    repeat) + the note's ``ref_type`` ("footnote" / "endnote") and number key (as printed: "26",
    never a sub-note letter; ``"26#2"`` for the second note numbered 26 in one file, ``"#1"`` for a
    note with no number). JSON-joined, so no part can make two identities collide."""
    import json

    return _ulid_from_key(
        json.dumps(
            [
                "footnote",
                _EVENT_SCHEMA,
                str(book or ""),
                _normalize_unicode(chapter),
                str(ref_type or "footnote").strip().lower(),
                str(number if number is not None else "").strip(),
            ]
        )
    )


def _normalize_ulid(value: Optional[str]) -> str:
    """Normalize a (possibly LLM-mangled) ULID for cosmetic near-match: lowercase + drop any
    non-alphanumeric chars. Recovers only COSMETIC noise (case, stray dashes/spaces/quotes).
    """
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def verify_embedded_ulid(known_id: str, echoed_id: Optional[str]) -> tuple[str, str]:
    """Inbound→outbound integrity check for an id we EMBEDDED in a prompt (HIGH#7b).

    The LLM is given a known reference id (e.g. a Sub-eventID) and asked to echo it back. Because we
    ALREADY KNOW the correct value, we never guess/randomize on mismatch — we snap back to
    ``known_id``. Returns ``(trusted_id, outcome)`` where trusted_id is ALWAYS ``known_id`` and
    outcome is one of:

    - ``"exact"``        — echo matched byte-for-byte (Grok honored it).
    - ``"restored_cosmetic"`` — echo differed only by case/punctuation noise; restored.
    - ``"restored_mismatch"``  — echo was absent or substantively different; restored.

    The outcome is for OBSERVABILITY (measures Grok's honor rate); the trusted id is authoritative
    either way. Callers should count non-``exact`` outcomes as a quality signal.
    """
    if echoed_id == known_id:
        return known_id, "exact"
    if echoed_id and _normalize_ulid(echoed_id) == _normalize_ulid(known_id):
        return known_id, "restored_cosmetic"
    return known_id, "restored_mismatch"


def observe_embedded_ulid(known_id: str, echoed_id: Optional[str], entity: str) -> str:
    """verify_embedded_ulid + OBSERVABILITY. Emits ``OBSERV xref.embedded_ulid entity=<entity>
    outcome=<...>`` so Grok's HONOR rate for embedded reference ids is visible; a non-exact outcome
    (the LLM altered an id we told it to echo) is logged at INFO as a quality signal. Returns the
    trusted id (always ``known_id``). Fail-safe: never raises into the extractor."""
    try:
        trusted, outcome = verify_embedded_ulid(known_id, echoed_id)
        if outcome == "exact":
            logger.debug("xref.embedded_ulid entity=%s outcome=exact", entity)
        else:
            observe(
                "xref",
                "embedded_ulid",
                status="ok",
                entity=entity,
                outcome=outcome,
                echoed=(echoed_id or "")[:40],
                known=known_id,
            )
        return trusted
    except Exception:  # noqa: BLE001 - observability must never break extraction
        return known_id


def reconcile_echoed_keys(known_ids, keyed: dict, entity: str) -> dict:
    """Re-key a dict whose keys are LLM-ECHOED ids onto the KNOWN ids (HIGH#7b, batch shape).

    A batch response keyed by an echoed Sub-eventID would otherwise miss a ``keyed.get(real_id)``
    lookup if the model mangled the key — silently dropping that unit's data (#448 class). For each
    known id, take its value by EXACT key, else by a UNIQUE cosmetic-normalized match (case/
    punctuation only — never a fuzzy guess; ambiguous matches are skipped). Emits OBSERV
    ``xref.embedded_ulid entity=<entity>`` with exact/recovered counts. Fail-safe: returns ``keyed``
    unchanged on any error or when nothing reconciles.
    """
    try:
        known = [k for k in known_ids if k]
        if not known or not isinstance(keyed, dict):
            return keyed
        reconciled, exact, recovered = _reconcile_known_against_keyed(known, keyed)
        # response keys no known id consumed (a known id missing from the response is normal:
        # the model may omit units with nothing to report, so it is never alerted)
        unmatched = max(len(keyed) - exact - recovered, 0)
        if unmatched:
            observe_warn_counted(
                "xref",
                "echoed_keys_unmatched",
                key=(entity,),
                note=(
                    "the model returned keys that match no known id (or match ambiguously); that "
                    "data is dropped. Check the prompt/response for this entity and re-run"
                ),
                entity=entity,
                unmatched=unmatched,
                response_keys=len(keyed),
                known=len(known),
            )
        if recovered:
            observe(
                "xref",
                "embedded_ulid",
                status="ok",
                entity=entity,
                exact=exact,
                recovered=recovered,
                known=len(known),
            )
        return reconciled or keyed
    except (
        Exception
    ) as exc:  # noqa: BLE001 - reconciliation must never break extraction
        observe_warn_counted(
            "xref",
            "echoed_keys_error",
            key=(entity, type(exc).__name__),
            note="reconcile_echoed_keys failed and returned the keys unchanged; fix the cause "
            "(see error) or this entity loses data for echoed-key mismatches",
            entity=entity,
            error=str(exc)[:200],
        )
        return keyed


def _reconcile_known_against_keyed(known: list, keyed: dict):
    """Core re-key: for each known id take its value by EXACT key, else by a UNIQUE cosmetic-
    normalized match (ambiguous matches skipped). Returns (reconciled, exact, recovered).
    Identity-critical — preserves the match rules EXACTLY."""
    norm_index: dict = {}
    for k in keyed:
        norm_index.setdefault(_normalize_ulid(k), []).append(k)
    reconciled: dict = {}
    exact = recovered = 0
    for real in known:
        if real in keyed:
            reconciled[real] = keyed[real]
            exact += 1
            continue
        cand = norm_index.get(_normalize_ulid(real), [])
        if len(cand) == 1:
            reconciled[real] = keyed[cand[0]]
            recovered += 1
    return reconciled, exact, recovered


def book_id(book: Optional[str]) -> str:
    """Deterministic ``BookID`` (ULID) for a book, from its slug.

    Stable for the book's lifetime because the slug is IMMUTABLE (owner rule, 2026-11-11): once
    assigned at intake a slug is never renamed - a colliding new upload gets a different, unique
    title instead (src/ingestion/title_uniqueness). Changing that rule would re-key every BookID.
    The slug is used as given (not normalised): it is already a safe, exact identifier.
    """
    return _ulid_from_key("|".join(["book", _SCHEMA, str(book or "")]))


def fetch_event_id(*parts: object) -> str:
    """Deterministic ``fetch_event_id`` for an event that must be recorded ONCE however often a
    run repeats (e.g. one link of one source section queued for review, task 1.2f)."""
    import json

    # JSON, not "|".join: a part containing "|" cannot make two identities collide
    return _ulid_from_key(json.dumps(["fetchevent", _SCHEMA, *(str(p) for p in parts)]))


def map_feature_id(map_id: str, kind: str, label: object) -> str:
    """Deterministic ``MapFeatureID`` / ``FeatureID`` (ULID) of one feature of one map: the same
    map read again names the same feature the same way (D23)."""
    import json

    return _ulid_from_key(
        json.dumps(
            [
                "mapfeature",
                _SCHEMA,
                str(map_id),
                str(kind),
                # case-folded as given, not _normalize: it drops non-ASCII letters, so
                # "Lüttich" and "Luttich" (or any Cyrillic name and "") would be one feature
                str(label or "").casefold(),
            ]
        )
    )


def weather_id(weather_key: str) -> str:
    """Deterministic ``WeatherID`` (ULID) of one weather record, from the extractor's dedup key
    (date + canonical PlaceID or normalised place name + observation kind, + EventID when undated).
    The same key names the same record on every run, so a re-run after a crash (record written, index
    not) finds the file it made instead of creating a duplicate with a new random id. Records
    created before this keep their ids: they are found through the index first."""
    import json

    return _ulid_from_key(json.dumps(["weather", _SCHEMA, str(weather_key)]))


def chapter_image_id(book: str, event_id: Optional[str], url: str) -> str:
    """Deterministic ``ImageID`` (ULID) of one image printed in one chapter: the same image (its
    URL - for a book's own figure, its ``_figures/files/`` key) in the same chapter (its EventID)
    is the same record on every run, so a Phase 2 re-run updates it instead of adding a copy
    (2026-12-09: every re-run duplicated the book's 92 figures under new random ids)."""
    import json

    return _ulid_from_key(
        json.dumps(
            ["chapterimage", _SCHEMA, str(book or ""), str(event_id or ""), str(url)]
        )
    )


def image_id(source_section_id: Optional[str], url: str) -> str:
    """Deterministic ``ImageID`` (ULID) of one image of one source section: the same image URL for
    the same section is the same image on every run, so a re-run reuses the record instead of
    duplicating it."""
    import json

    return _ulid_from_key(
        json.dumps(["sectionimage", _SCHEMA, str(source_section_id or ""), str(url)])
    )
