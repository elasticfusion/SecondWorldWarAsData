"""People RECALL-GAP review (PR-B, 2026-10-28 audit).

The yield observer (``observe_yield``) catches the *mass* starvation case (0 people from an event
whose sub-events had text). This module catches the *targeted* miss: a deterministic, rank-anchored
name clearly present in the source (``General Patton``, ``Lt. Col. Jones``, even an ambiguous
``Private Smith``) that the LLM extraction did NOT resolve to a person entity.

Policy (owner): ambiguous names MUST be surfaced for human follow-up, NEVER silently dropped — but a
recall-gap is a data-quality SIGNAL, not a fatal error, so detection + review-write are strictly
FAIL-SAFE: any error here is swallowed to a DEBUG line and the run proceeds.

It REUSES the existing needs-review off-ramp pattern (cf. ``src/ingestion/review_reject.py`` and
``supplemental._append_to_review_queue``): recall-gap items are appended to a local
``people/review_queue.json`` with ``category='recall-gap'`` for operator triage.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.utils.text_utils import normalize_name
from src.utils.observe import observe, observe_error

logger = logging.getLogger(__name__)

# Deterministic, high-precision military-rank vocabulary (abbreviations + full forms). A
# rank immediately followed by a Capitalized token is an unambiguous person mention in WWII prose.
_RANKS = [
    "General",
    "Gen",
    "Lieutenant General",
    "Lt Gen",
    "Major General",
    "Maj Gen",
    "Brigadier General",
    "Brig Gen",
    "Brigadier",
    "Colonel",
    "Col",
    "Lieutenant Colonel",
    "Lt Col",
    "Major",
    "Maj",
    "Captain",
    "Capt",
    "Lieutenant",
    "Lt",
    "Sergeant",
    "Sgt",
    "Corporal",
    "Cpl",
    "Private",
    "Pvt",
    "Admiral",
    "Adm",
    "Vice Admiral",
    "Rear Admiral",
    "Commodore",
    "Commander",
    "Cdr",
    "Field Marshal",
    "Marshal",
    "Air Marshal",
    "Air Chief Marshal",
    "Wing Commander",
    "Squadron Leader",
    "Group Captain",
]


# Rank alternation, longest-first so "Lieutenant Colonel" wins over "Lieutenant". Each inter-word
# space tolerates an abbreviation period ("Lt. Col."); a trailing period on the rank is optional too.
def _gap_check_failed(kind: str, exc: Exception) -> None:
    """The recall-gap check failed and is OFF for that call (and, for a systematic error, the whole
    run): one counted warning per step kind and error type."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "recall_gap",
        "check_failed",
        key=(kind, type(exc).__name__),
        step=kind,
        reason=type(exc).__name__,
        note="the people recall-gap check did not run, so missed people go unflagged; this is a "
        "code defect in src/extraction/recall_gap.py, fix it and re-run Phase 2 for the book",
    )


def _rank_pattern(rank: str) -> str:
    words = rank.split()
    return r"\.?\s+".join(re.escape(w) for w in words)


_RANK_ALT = "|".join(_rank_pattern(r) for r in sorted(_RANKS, key=len, reverse=True))
# rank (optional trailing '.') + 1-3 Capitalized name tokens (handles "von", "de", hyphens).
_MENTION_RE = re.compile(
    r"\b(?:" + _RANK_ALT + r")\.?\s+"
    r"((?:(?:von|de|van|der|del|di)\s+)?"
    r"[A-Z][A-Za-z'\-]+(?:\s+(?:von|de|van|der|del|di\s+)?[A-Z][A-Za-z'\-]+){0,2})"
)


# Capitalized common words that follow a rank word WITHOUT naming a person ("Major Offensive",
# "General Staff", "Commander Force"): such a phrase is never a recall gap.
_NON_NAME_WORDS = frozenset(
    {
        "offensive", "operation", "operations", "force", "forces", "staff", "headquarters",
        "command", "road", "battle", "attack", "assault", "campaign", "advance", "effort",
        "objective", "push", "strike", "air", "army", "navy", "division", "corps", "regiment",
        "battalion", "company", "group", "unit", "street", "plan", "mobilization", "order",
        "orders", "reserve", "reserves", "engagement", "action", "mission", "retreat",
    }
)  # fmt: skip


def _is_person_phrase(name_part: str) -> bool:
    """False when the text after the rank starts with a common non-name word."""
    first = name_part.split()[0].lower() if name_part.split() else ""
    return first not in _NON_NAME_WORDS


def find_rank_anchored_mentions(text: str) -> List[str]:
    """Deterministically extract rank-anchored name mentions (full phrase incl. rank). Fail-safe."""
    try:
        if not text:
            return []
        seen: Dict[str, str] = {}
        for m in _MENTION_RE.finditer(text):
            if not _is_person_phrase(m.group(1)):
                continue
            phrase = m.group(0).strip()
            key = normalize_name(phrase)
            if key and key not in seen:
                seen[key] = phrase
        return list(seen.values())
    except Exception as e:  # noqa: BLE001 - detection must never break extraction
        _gap_check_failed("find_mentions", e)
        return []


def _extracted_name_keys(extracted_people: List[dict]) -> set:
    """Normalized name keys (name + aliases) of the people the LLM actually extracted. Fail-safe."""
    keys: set = set()
    try:
        for person in extracted_people or []:
            keys.update(_person_name_keys(person))
    except Exception as e:  # noqa: BLE001
        _gap_check_failed("name_keys", e)
    return keys


def _norm_str_values(values) -> set:
    """Normalized keys for a list of candidate name strings (ignores non-strings/blanks)."""
    out: set = set()
    for v in values or []:
        if isinstance(v, str) and v.strip():
            key = _name_key(v)
            if key:
                out.add(key)
    return out


_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}


def _name_key(raw: str) -> str:
    """Normalized key in "Given Surname" order without generational suffixes.

    "Patton, George S." -> "george s patton"; "George Patton Jr" -> "george patton".
    """
    text = raw.strip()
    if "," in text:
        head, _, tail = text.partition(",")
        tail_toks = [t for t in normalize_name(tail).split() if t not in _NAME_SUFFIXES]
        # "Smith, Jr" is a suffix, not a given name: keep the original order then
        if tail_toks and head.strip():
            text = f"{' '.join(tail_toks)} {head}"
        else:
            text = head
    toks = [t for t in normalize_name(text).split() if t not in _NAME_SUFFIXES]
    return " ".join(toks)


def _person_name_keys(person) -> set:
    """Normalized name + alias keys for a single extracted person dict. Fail-safe -> set()."""
    if not isinstance(person, dict):
        return set()
    names = [person.get(f) for f in ("name", "Name", "full_name", "Full_Name")]
    aliases = person.get("aliases") or person.get("Aliases") or []
    alias_list = aliases if isinstance(aliases, list) else []
    return _norm_str_values(names) | _norm_str_values(alias_list)


def _mention_tokens(mention: str) -> List[str]:
    """Name tokens of a mention without rank words or generational suffixes."""
    tokens = [t for t in normalize_name(mention).split() if t not in _RANK_TOKENS]
    return [t for t in tokens if t not in _NAME_SUFFIXES] or tokens


def _mention_resolved(mention: str, extracted_keys: set) -> bool:
    """True if a rank-anchored mention maps to an extracted person.

    Matches on the SURNAME (last capitalized token), so "General Patton" resolves to an extracted
    "George Patton". Extracted names may be "Surname, Given", carry a suffix (Jr/III) or a multi-word
    surname. The surname is the last token of the key or precedes a connector ("Montgomery of
    Alamein"). When the mention carries more given names ("George Patton") each of them must agree with that key (full token or initial), so "General John Smith" is not resolved
    by an extracted "Walter Smith".
    """
    tokens = _mention_tokens(mention)
    if not tokens:
        return False
    surname, given = tokens[-1], tokens[:-1]
    # the other tokens must still agree with the mention's given names, so "John Smith" never
    # resolves to "Walter Smith"
    return any(
        _given_agree(given, etoks[:i] + etoks[i + 1 :])
        for etoks in (k.split() for k in extracted_keys)
        for i in _surname_positions(etoks, surname)
    )


_SURNAME_CONNECTORS = {
    "of",
    "de",
    "del",
    "della",
    "di",
    "da",
    "van",
    "von",
    "der",
    "la",
    "le",
}


def _surname_positions(etoks: List[str], surname: str) -> List[int]:
    """Indexes where ``surname`` is the surname of an extracted key: its LAST token, or a token
    followed by a connector ("Montgomery of Alamein"). A first/middle word ("Patton Hall") is not.
    """
    return [
        i
        for i, tok in enumerate(etoks)
        if tok == surname
        and (i == len(etoks) - 1 or etoks[i + 1] in _SURNAME_CONNECTORS)
    ]


def _name_part_agrees(a: str, b: str) -> bool:
    """Two name tokens agree when equal, or when one is a single-letter initial of the other."""
    a, b = a.rstrip("."), b.rstrip(".")
    if a == b:
        return True
    return (len(a) == 1 and b[:1] == a) or (len(b) == 1 and a[:1] == b)


def _given_agree(given: List[str], egiven: List[str]) -> bool:
    """Each given name in the mention appears in the extracted name (full token or initial). A
    mention with no given name, or an extracted name with none, agrees (surname-only evidence).
    """
    if not given or not egiven:
        return True
    return all(any(_name_part_agrees(g, e) for e in egiven) for g in given)


_RANK_TOKENS = {normalize_name(r) for r in _RANKS}
_RANK_TOKENS = {t for part in _RANK_TOKENS for t in part.split()}


def detect_recall_gaps(text: str, extracted_people: List[dict]) -> List[str]:
    """Return rank-anchored mentions present in ``text`` but NOT resolved to an extracted person.

    Fail-safe: any error returns [] (never raises into extraction).
    """
    try:
        mentions = find_rank_anchored_mentions(text)
        if not mentions:
            return []
        extracted_keys = _extracted_name_keys(extracted_people)
        return [m for m in mentions if not _mention_resolved(m, extracted_keys)]
    except Exception as e:  # noqa: BLE001
        _gap_check_failed("detect", e)
        return []


def _append_recall_gap_items(people_dir: Path, items: List[Dict[str, Any]]) -> None:
    """Append recall-gap items to people/review_queue.json.

    This mirrors the EXISTING supplemental review-queue writer (``supplemental._append_to_review_
    queue``, already in the raw-write baseline): review_queue.json is a NON-record human-review sink
    (a list of review items, NOT an entity record), so it does not go through the entity write guard.
    """
    if not items:
        return
    queue_file = people_dir / "review_queue.json"
    # Locked read-modify-write: review_queue.json is a shared human-review sink appended to by
    # concurrent workers (bio_enrich_parallel / per-book tasks). An unlocked read+extend+write
    # lost-update would SILENTLY drop rank-anchored names this function promises to never drop.
    from src.utils.file_lock import locked_json

    with locked_json(queue_file) as (data, save):
        if data and not isinstance(data, list):
            # never replace a non-list file with a fresh list: that would destroy its content
            observe_error(
                "recall_gap",
                "review_queue_not_list",
                file=str(queue_file.name),
                kind=type(data).__name__,
                dropped=len(items),
                note="people/review_queue.json is not a JSON list so the recall-gap items were "
                "NOT written; repair the file (it must be a list) and re-run Phase 2 for the book",
            )
            return
        existing = data if isinstance(data, list) else []
        seen = {_item_key(i) for i in existing if isinstance(i, dict)}
        fresh = []
        for item in items:
            key = _item_key(item)
            if key not in seen:
                seen.add(key)
                fresh.append(item)
        if fresh:  # a re-run must not grow the queue with the same gaps
            existing.extend(fresh)
            save(existing)


def _item_key(item: Dict[str, Any]) -> tuple:
    """Identity of a recall-gap item: the same mention in the same sub-event is one gap."""
    if not item.get(
        "mention"
    ):  # not a recall-gap item: identical only if wholly identical
        return ("item", json.dumps(item, sort_keys=True, default=str))
    return (
        item.get("category"),
        item.get("event_id"),
        item.get("sub_event_id"),
        normalize_name(str(item.get("mention", ""))),
    )


def record_people_recall_gaps(
    people_dir: Path,
    event_id: str,
    sub_event_id: str,
    text: str,
    extracted_people: List[dict],
) -> int:
    """Detect unresolved rank-anchored mentions and write recall-gap review items.

    REUSES the needs-review pattern: writes ``category='recall-gap'`` items to
    ``people/review_queue.json`` so ambiguous names (e.g. "Private Smith") are surfaced for human
    follow-up and NEVER silently dropped. Returns the number of gaps recorded. FAIL-SAFE: never
    raises — a detection/write error is logged at DEBUG and the extraction run proceeds.
    """
    try:
        gaps = detect_recall_gaps(text, extracted_people)
        if not gaps:
            return 0
        items = [
            {
                "category": "recall-gap",
                "disposition": "needs-review-recall-gap",
                "mention": g,
                "event_id": event_id or "?",
                "sub_event_id": sub_event_id or "?",
                "reason": (
                    "deterministic rank-anchored name mention present in source but NOT "
                    "resolved to an extracted person entity"
                ),
            }
            for g in gaps
        ]
        _append_recall_gap_items(Path(people_dir), items)
        observe(
            "people",
            "recall_gap",
            status="warn",
            event_=(event_id or "?"),
            sub_event=(sub_event_id or "?"),
            gaps=len(gaps),
            mentions=gaps,
            note=(
                "rank-anchored name(s) in source not extracted; queued for human "
                "review"
            ),
        )
        return len(gaps)
    except Exception as e:  # noqa: BLE001 - recall-gap review must never fail the run
        _gap_check_failed("record", e)
        return 0


def _text_from_sub_event(sub_event: Optional[dict]) -> str:
    """Join a sub-event's Sub-event_fulltext into a single string. Fail-safe -> ''."""
    try:
        if not isinstance(sub_event, dict):
            return ""
        fulltext = sub_event.get("Sub-event_fulltext") or {}
        if isinstance(fulltext, dict):
            return "\n".join(str(v) for v in fulltext.values())
        if isinstance(fulltext, str):
            return fulltext
        return ""
    except Exception as e:  # noqa: BLE001
        _gap_check_failed("sub_event_text", e)
        return ""
