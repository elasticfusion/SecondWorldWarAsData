"""Derive civilian group memberships from a person's title/aliases (Phase-3 enrichment).

A civilian title implies (often multiple, concurrent) group memberships:
"Representative John Smith from NJ, a Republican" -> House of Representatives + New
Jersey + Republican Party.

CORRECTNESS GUARD (owner-confirmed, built first): a title/honorific is POINT-IN-TIME.
A later honorific does NOT prove the person held that role in the source's timeframe,
so every title-derived membership is born **date_verified=false, implied_from_title=
true, as_of_source_date=<source date>** and must NOT be asserted as fact until a
DELIBERATE temporal-validation step (``validate_membership_dates``) confirms it. That
step asks Grok "was <person> a member of <group> in <source year>?" and flips
date_verified. Opt-in + fail-safe; never fabricates.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from src.extraction.source_recheck import answer_identity
from src.utils.clock import utc_now_iso

logger = logging.getLogger(__name__)

# Title/honorific -> (group name, group_kind). "" = the group is filled from context
# (governor -> "Government of <State>", secretary -> the department); a row is NEVER written
# with an empty group.
_TITLE_GROUPS = [
    (
        r"\brepresentative\b|\bcongress(?:wo)?man\b|\brep\.\b",
        "House of Representatives",
        "legislature",
    ),
    (r"\bsenator\b|\bsen\.\b", "Senate", "legislature"),
    (r"\bgovernor\b|\bgov\.\b", "", "executive"),
    (r"\bpresident\b", "Executive Office of the President", "executive"),
    (r"\bsecretary of (state|the treasury|war|defense|the navy)\b", "", "executive"),
    (r"\bjustice\b|\bchief justice\b", "Supreme Court", "judiciary"),
]

_DEPARTMENTS = {
    "state": "Department of State",
    "the treasury": "Department of the Treasury",
    "war": "Department of War",
    "defense": "Department of Defense",
    "the navy": "Department of the Navy",
}

# USPS code -> state. Codes are matched ONLY inside "(D-XX)" / "(R-XX)", never as bare words
# (ca/ok/ma/pa collide with ordinary words).
_US_STATE_CODES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}  # fmt: skip
# Longest name first so "West Virginia" wins over "Virginia"; a fixed order, never a set.
_US_STATES = sorted(set(_US_STATE_CODES.values()), key=lambda n: (-len(n), n))
_STATE_ALT = "|".join(re.escape(n) for n in _US_STATES)

_PARTIES = {
    "republican": "Republican Party",
    "democrat": "Democratic Party",
    "democratic": "Democratic Party",
}
_PARTY_BY_LETTER = {"D": "Democratic Party", "R": "Republican Party"}
_PARTY_ALT = "republican|democratic|democrat"

# Explicit forms only, applied to the title/alias text (never the biography prose).
_FROM_STATE_RE = re.compile(rf"\b(?:from|of)\s+({_STATE_ALT})\b", re.IGNORECASE)
_PARTY_CODE_RE = re.compile(r"\(([DR])-([A-Z]{2})\)")
_PARTY_WORD_RE = re.compile(
    rf"\b({_PARTY_ALT})\b(?=\s+(?:of|from)\s+(?:{_STATE_ALT})\b"
    r"|\s+(?:senator|governor|representative|congress(?:wo)?man)\b|\s*\))",
    re.IGNORECASE,
)


def _title_text(person: Dict) -> str:
    """Name + aliases only: the title/alias text. biographical_details is deliberately NOT
    included ("born in Washington", "a democratic government" are not memberships)."""
    bp = person.get("biographical_profile") or {}
    parts = [person.get("name", "") or ""]
    parts += [str(a) for a in (bp.get("aliases") or [])]
    return " ".join(parts)


def _find_state(text: str) -> Optional[tuple]:
    """(state, matched text) from "(D-XX)"/"(R-XX)" or "from/of <State>", the earliest in the
    text; None if no explicit form."""
    found = []
    m = _PARTY_CODE_RE.search(text)
    if m and m.group(2) in _US_STATE_CODES:
        found.append((m.start(), _US_STATE_CODES[m.group(2)], m.group(0)))
    m2 = _FROM_STATE_RE.search(text)
    if m2:
        found.append((m2.start(), m2.group(1).title(), m2.group(0)))
    if not found:
        return None
    _, state, matched = min(found)
    return state, matched


def _find_party(text: str) -> Optional[tuple]:
    """(party group, matched text) from "(D-XX)", or a party word in an explicit form."""
    m = _PARTY_CODE_RE.search(text)
    if m:
        return _PARTY_BY_LETTER[m.group(1)], m.group(0)
    m2 = _PARTY_WORD_RE.search(text)
    if m2:
        return _PARTIES[m2.group(1).lower()], m2.group(1).lower()
    return None


def _source_year(person: Dict) -> Optional[str]:
    for m in person.get("event_mentions", []) or []:
        d = m.get("date") or ""
        mm = re.search(r"(19\d\d)", str(d))
        if mm:
            return mm.group(1)
    return None


def _resolve_group(group: str, kind: str, matched: str, state: Optional[tuple]) -> str:
    """The group for a title whose body comes from context; "" (skip) when it can't be named."""
    if group:
        return group
    low = matched.lower()
    if low.startswith("secretary of "):
        return _DEPARTMENTS.get(low[len("secretary of ") :], "")
    if state:
        return f"Government of {state[0]}"
    return ""


def derive_title_memberships(person: Dict) -> List[Dict[str, Any]]:
    """Parse the person's title/aliases into civilian group memberships, each born
    date-unverified (implied_from_title=true). Returns a list of GroupAffiliation dicts.
    Does NOT assert anything as fact - these must be temporally validated.

    Only the name/aliases are read; state and party need an explicit form ("Senator from West
    Virginia", "(D-WV)", "Democrat of Georgia"). A title whose body can't be named (a governor
    with no state) is skipped with a counted, actionable warning - never written with an
    empty group."""
    text = _title_text(person)
    blob = text.lower()
    as_of = _source_year(person)
    out: List[Dict[str, Any]] = []

    def add(group: str, kind: str, source_title: str):
        if not group or any(a.get("group", "").lower() == group.lower() for a in out):
            return
        out.append(
            {
                "group": group,
                "group_kind": kind,
                "implied_from_title": True,
                "date_verified": False,  # correctness guard: unverified until checked
                "as_of_source_date": as_of,
                "source_title": source_title.strip(),
            }
        )

    state = _find_state(text)
    titled = False
    for pattern, group, kind in _TITLE_GROUPS:
        m = re.search(pattern, blob)
        if not m:
            continue
        titled = True
        name = _resolve_group(group, kind, m.group(0), state)
        if not name:
            _warn_unnamed_title(m.group(0))
        add(name, kind, m.group(0))
    if (
        not titled
    ):  # a state / party with no civilian title is not a title-derived membership
        return out
    if state:
        add(state[0], "state", state[1])
    party = _find_party(text)
    if party:
        add(party[0], "party", party[1])
    return out


def _warn_unnamed_title(title: str) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "title_memberships",
        "unnamed_title_group",
        key=(title,),
        note=f"title '{title}' implies a body that the name/aliases do not identify (no state), "
        "so no membership was written; add an explicit 'of <State>' alias if it matters",
        title=title,
    )


def enrich_title_memberships(person: Dict) -> int:
    """Attach title-derived memberships to biographical_profile.group_affiliations,
    skipping any group already present. Returns the count added. Born date-unverified.
    Fail-safe."""
    try:
        bp = person.setdefault("biographical_profile", {})
        existing = bp.setdefault("group_affiliations", [])
        existing_names = {
            a.get("group", "").lower() for a in existing if isinstance(a, dict)
        }
        added = 0
        for aff in derive_title_memberships(person):
            if aff["group"].lower() not in existing_names:
                existing.append(aff)
                added += 1
        return added
    except Exception as e:  # noqa: BLE001 - enrichment extra, never block the person
        logger.warning("title-membership enrichment skipped: %s", e)
        return 0


def _membership_prompt(name: str, group: str, year: str) -> str:
    return (
        f"Historical fact check. Was {name} a member of {group} in {year}? "
        f"Answer with exactly one word: YES, NO, or UNKNOWN."
    )


def _record_check(
    aff: Dict[str, Any], choice: str, grok_client: Any, prompt: str
) -> None:
    """Stamp the answer onto the affiliation: when, what, and which model/RequestID said it."""
    aff["checked_at"] = utc_now_iso()
    aff["check_answer"] = choice
    for k, v in answer_identity(grok_client, prompt, "default").items():
        aff[f"check_{k}"] = v


def _needs_check(aff: Any) -> bool:
    """A title-implied affiliation that is neither verified nor already answered."""
    return (
        isinstance(aff, dict)
        and not aff.get("date_verified")
        and bool(aff.get("implied_from_title"))
        and not aff.get("checked_at")
    )


def _validate_one_membership(aff: Any, name: str, grok_client: Any) -> int:
    """Validate one affiliation in place; return 1 if newly verified true, else 0.

    EVERY answer (YES, NO, UNKNOWN) is recorded with when/model/RequestID, and an answered NO or
    UNKNOWN is not asked (and paid for) again: the module has no re-ask interval, so an answer
    stands until the affiliation is rebuilt. An error or an unusable reply records nothing
    (deferred: the next run asks again)."""
    if not _needs_check(aff):
        return 0
    year, group = aff.get("as_of_source_date"), aff.get("group")
    if not (name and group and year):
        return 0
    try:
        choice = _ask_membership_choice(grok_client, name, group, year)
    except (
        Exception
    ) as e:  # noqa: BLE001 - leave unchecked on error: asked again next run
        _warn_check_failed(group, e)
        return 0
    if choice is None:
        return 0  # unusable reply (already observed by ask_choice): deferred, not an answer
    _record_check(aff, choice, grok_client, _membership_prompt(name, group, year))
    if choice == "YES":
        aff["date_verified"] = True
        return 1
    aff["date_verified"] = False  # NO/UNKNOWN: keep flagged, not asserted
    return 0


def _warn_check_failed(group: str, error: Exception) -> None:
    from src.utils.observe import observe_warn_counted

    reason = type(error).__name__
    observe_warn_counted(
        "title_memberships",
        "check_failed",
        key=(reason,),
        note=f"the membership date check for '{group}' failed ({reason}); the affiliation "
        "stays unverified and is asked again next run. Check the Grok key, credit and status "
        "if this repeats",
        reason=reason,
        group=group,
    )


def validate_membership_dates(person: Dict, grok_client: Any) -> int:
    """DELIBERATE temporal-validation step: for each date-unverified title membership,
    ask Grok whether the person held that membership in the source timeframe, and flip
    date_verified. Never asserts without confirmation. Returns count validated true.

    Gated by the caller (opt-in). Fail-safe: a Grok error leaves date_verified False.
    """
    bp = person.get("biographical_profile") or {}
    name = person.get("name") or person.get("current_name") or ""
    affs = bp.get("group_affiliations") or []
    verified = 0
    for aff in affs:
        verified += _validate_one_membership(aff, name, grok_client)
    return verified


def _ask_membership_choice(
    grok_client: Any, name: str, group: str, year: str
) -> Optional[str]:
    """Ask Grok the yes/no temporal-membership question. Returns "YES", "NO", "UNKNOWN", or None
    when the reply was none of them (nothing to record)."""
    prompt = _membership_prompt(name, group, year)
    from src.utils.grok_choice import ask_choice, can_reask, evictor

    return ask_choice(
        lambda: grok_client.chat_completion(prompt),
        ("YES", "NO", "UNKNOWN"),
        evictor(grok_client, prompt),
        what="title_membership",
        reask=can_reask(grok_client),
    )
