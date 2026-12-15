"""Awards from a book's award lists (owner 2026-12-15, TODO "Biography provenance, identity and
languages" item 12a: Capt. Robert D. Rae and Lt. Col. William L. Turner are in the volume's
Appendix I, the Distinguished Service Cross recipients, yet their records had no award).

A list line ("Rae, Capt. Robert D.", "Turner, Lt. Col. William L. (P)") never says the award
itself: the list's HEADING does. Deterministic, no Grok call: a person's mention whose sub-event
heading (the event's, when the sub-event has none) is an award list ("Recipients of the ...",
"list of soldiers awarded the ...") naming ONE award, AND whose quoted line is a list entry for
this person ("Surname, Rank Given": only capitalised words after the comma, the surname in the
person's name or aliases) gives that person the award, citing the list (``listed_in``: EventID, Sub_eventID, book, heading, line); "(P)" marks it
posthumous. A narrative passage ("X was awarded the Silver Star") never gives an award to everyone
the passage names: its heading is not a list. Headings are read in English (a German "Empfänger
des Ritterkreuzes" list is not recognised yet).

Applied as Phase 2 saves a person (``people``), and over every person by the Phase 3
``award_lists`` step (records made before this), which then looks up the citation (Hall of
Valor ...) for each person it gave an award.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.utils.observe import observe, observe_warn_counted

# a heading is an award list: "Recipients of the ...", or a "list" / "roll" of people "awarded"
_RECIPIENTS = re.compile(r"\brecipients?\s+of\s+", re.IGNORECASE)
_LIST_AWARDED = re.compile(r"\b(?:list|roll)\s+of\b.*?\bawarded\s+", re.IGNORECASE)
# where an award's name ends (case-insensitive words, punctuation)
_STOP = re.compile(
    r"\s+(?:with|and|or|for|in|during|from|to|by|including)\s+|\s*[&/]\s*|[,;:()]"
    r"|(?<!\bSt)\.",  # "St." does not end a name ("Order of St. Michael")
    re.I,
)
_DECORATION = re.compile(
    r"\b(?:Cross|Medal|Star|Order|Badge|Clasp|Ribbon|Honou?r|Merit|Heart|Guerre)\b"
)
_MAX_AWARD_CHARS = 80
_MAX_HEADING_CHARS = 300
# a list entry: "Surname, Rank Given ..." - the surname (letters, particles, "St.") before the
# comma, then only capitalised words (rank, names, initials) and "(P)"
_ENTRY = re.compile(r"^\s*(?P<surname>[^\W\d_][\w'’.\- ]{0,40}?),\s+(?P<rest>.+)$")
_PARTICLES = frozenset(
    {"de", "del", "della", "der", "di", "du", "la", "le", "van", "von", "y"}
)
_POSTHUMOUS = re.compile(r"\(\s*P\s*\)\s*\.?\s*$")
_MAX_ENTRY_CHARS = 120


def _after_lead(heading: str) -> Optional[str]:
    for lead in (_RECIPIENTS, _LIST_AWARDED):
        m = lead.search(heading)
        if m:
            return heading[m.end() :]
    return None


def _award_span(rest: str) -> "tuple[str, str]":
    """(the award's name, what follows it): up to the first stop that comes after a decoration
    word ("Navy and Marine Corps Medal" is one name; "Distinguished Service Cross for ..." ends
    at "for")."""
    for m in _STOP.finditer(rest):
        if _DECORATION.search(rest[: m.start()]):
            return rest[: m.start()], rest[m.end() :]
    return rest, ""


_OF_NAME = re.compile(r"^\s+of\s+(?:the\s+)?[A-Z][^\W\d_]+(?:\s+[A-Z][^\W\d_]+)?\s*$")


def _trim(name: str) -> Optional[str]:
    """The award's name ending at its last decoration word ("... Cross at Omaha Beach" ->
    "... Cross"), unless what follows is "of [the] Name" ("Order of the Bath"); None when the
    name is too long to be one (cut mid-word otherwise)."""
    last = None
    for m in _DECORATION.finditer(name):
        last = m
    if last is None:
        return None
    tail = name[last.end() :]
    if _OF_NAME.match(tail):
        out = name
    elif re.match(r"\s+of\b", tail) and not re.search(r"\d", tail):
        # a longer "... of ..." name ("Order of the Red Banner of Labour"): not cut. A numbered
        # unit after it ("... of the 1st Division") is not part of the name: cut below
        return None
    else:
        out = name[: last.end()]
    out = out.strip()
    return out if len(out) <= _MAX_AWARD_CHARS else None


def _award_in(heading: str) -> Optional[str]:
    """The ONE award a list heading names (its whole name: "Knight's Cross of the Iron Cross",
    "Order of the Bath"), or None: not a list heading, no decoration named, or more than one
    award named (said: a list of one award is the only one that can be read)."""
    rest = _after_lead((heading or "")[:_MAX_HEADING_CHARS])
    if rest is None:
        return None
    name, tail = _award_span(rest)
    award = _trim(re.sub(r"^the\s+", "", name.strip(), flags=re.IGNORECASE))
    if not award or not award[0].isupper():
        return None
    if _DECORATION.search(
        tail
    ):  # "... & Bronze Star", "..., Bronze Star and ...", "or ..."
        observe_warn_counted(
            "award_lists",
            "two_awards_in_heading",
            key=(heading[:80],),
            heading=heading[:120],
            note="an award list's heading names more than one award, so no award was given "
            "from it; give its people their awards by hand, or split the list's sub-events",
        )
        return None
    return award


def _prose(rest: str) -> bool:
    """What follows the comma is prose, not a rank and names ("however, ordered")."""
    words = _POSTHUMOUS.sub("", rest).split()
    if not words or len(words) > 8:
        return True
    return any(
        not (w[0].isupper() or w[0].isdigit() or w.lower() in _PARTICLES) for w in words
    )


def _words(text: str) -> List[str]:
    return re.findall(r"[^\W\d_][\w'’\-]*", text.casefold())


def _holds(words: List[str], want: List[str]) -> bool:
    n = len(want)
    return bool(want) and any(
        words[k : k + n] == want for k in range(len(words) - n + 1)
    )


# rank words and their abbreviations (an entry's rank is not part of the name)
_RANKS = frozenset(
    """pvt pfc pv2 cpl sgt ssgt s/sgt tsgt t/sgt msgt m/sgt 1st 2d 2nd 3d lt lieut lieutenant
    capt captain maj major col colonel brig gen general adm admiral cdr comdr cmdr ens rear vice
    wo cwo flight officer sp tec t/3 t/4 t/5 private corporal sergeant hptm oblt fw uffz ltc
    sp4 sp5 mr dr rev""".split()
)


def _first_given_initial(rest: str) -> Optional[str]:
    """The initial of the first word after the rank in an entry ("Capt. Robert D." -> "r")."""
    for raw in rest.split():
        w = raw.strip(".,").casefold()
        if not w or w in _RANKS or not w[0].isalpha():
            continue
        return w[0]
    return None


def _one_name_matches(name: Any, want: List[str], initial: Optional[str]) -> bool:
    words = _words(name) if isinstance(name, str) else []
    if not _holds(words, want):
        return False
    given = [w for w in words if w not in want and w.strip(".") not in _RANKS]
    # a surname-only record ("Arnold") has no first name to check: its own mention's line is
    # matched on the surname alone (the award cites that line)
    return not given or (initial is not None and given[0][0] == initial)


def _named(person: Dict[str, Any], surname: str, rest: str) -> bool:
    """The entry is this person's: its surname is whole words of the person's name or an alias,
    and when that name has a first name, the entry's first name (after its rank) has the same
    initial ("Ray" is not "Murray"; "Rae, Capt. Robert D." is not Charles Rae)."""
    bio = person.get("biographical_profile")
    bio = bio if isinstance(bio, dict) else {}
    want = _words(surname)
    initial = _first_given_initial(rest)
    names = [
        person.get("name"),
        *(person.get("aliases") or []),
        *(bio.get("aliases") or []),
    ]
    return any(_one_name_matches(n, want, initial) for n in names)


def _is_entry(line: str, person: Dict[str, Any]) -> bool:
    """``line`` is a list entry for this person: "Surname, Rank Given" (no prose word after the
    comma), and the surname and first initial are the person's (``_named``)."""
    m = _ENTRY.match(line)
    if not m or _prose(m.group("rest")):
        return False
    return _named(person, m.group("surname"), m.group("rest"))


def _listing(
    mention: Dict[str, Any], award: str, heading: str, line: str
) -> Dict[str, Any]:
    listed = {
        k: mention.get(k) for k in ("EventID", "Sub_eventID", "book") if mention.get(k)
    }
    listed.update(heading=heading[:300], line=line)
    entry: Dict[str, Any] = {"award": award, "listed_in": listed}
    if _POSTHUMOUS.search(line):
        entry["posthumous"] = True
    return entry


def listed_award(
    mention: Dict[str, Any], person: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """The award a mention's list gives the person, with where it is listed, or None. The
    sub-event's heading is read; the event's only when the sub-event has none."""
    from src.utils.entity_records import canonical_event_mention

    if not isinstance(mention, dict):
        return None
    mention = canonical_event_mention(
        mention
    )  # an older record may spell Sub-event_Name
    line = str(mention.get("original_text") or "").strip()
    if not line or len(line) > _MAX_ENTRY_CHARS or not _is_entry(line, person or {}):
        return None
    heading = str(mention.get("Sub_event_Name") or mention.get("Event_Name") or "")
    award = _award_in(heading)
    return _listing(mention, award, heading, line) if award else None


def _norm(award: Any) -> str:
    """An award name as matched: dots, a parenthetical ("(DSC)") and case ignored."""
    text = re.sub(r"\([^)]*\)", " ", str(award or "")).replace(".", " ")
    return " ".join(text.split()).casefold()


def _complete(have: Dict[str, Any], found: Dict[str, Any]) -> int:
    """An award recorded before gains the list (and "(P)"): 1 when it changed."""
    changed = 0
    if not have.get("listed_in"):
        have["listed_in"] = found["listed_in"]
        changed = 1
    if found.get("posthumous") and not have.get("posthumous"):
        have["posthumous"] = True
        changed = 1
    return changed


def _awards_of(person: Dict[str, Any]) -> list:
    bio = person.get("biographical_profile")
    awards = bio.get("military_awards") if isinstance(bio, dict) else None
    return awards if isinstance(awards, list) else []


def _uncited_listed(person: Dict[str, Any]) -> bool:
    """A list award without its citation that was never looked up (an award that was tried
    keeps its sourcing_attempts log, which says why: no lookup again every run)."""
    awards = _awards_of(person)
    return any(
        isinstance(a, dict)
        and a.get("listed_in")
        and not a.get("citation_text")
        and not a.get("sourcing_attempts")
        for a in awards
    ) and _sourceable(person)


def _sourceable(person: Dict[str, Any]) -> bool:
    """The citation sources can be asked for this person (an indicated nationality): one they
    cannot is not looked up every run for nothing."""
    from src.enrichment.award_sources import should_source_awards

    return bool(should_source_awards(person))


def add_list_awards(person: Dict[str, Any]) -> int:
    """Give the person every award their list mentions name (an award already recorded under
    the same name gains its ``listed_in`` and ``posthumous``). Returns the awards added or
    completed."""
    bio = person.get("biographical_profile")
    if not isinstance(bio, dict):
        bio = {}
    awards: List[Any] = list(bio.get("military_awards") or [])
    by_name = {_norm(a.get("award")): a for a in awards if isinstance(a, dict)}
    changed = 0
    for mention in person.get("event_mentions") or []:
        found = listed_award(mention, person)
        if not found:
            continue
        have = by_name.get(_norm(found["award"]))
        if have is None:
            awards.append(found)
            by_name[_norm(found["award"])] = found
            changed += 1
        else:
            changed += _complete(have, found)
    if changed:
        bio["military_awards"] = awards
        person["biographical_profile"] = bio
    return changed


def run(output_dir: Path, cite: Any = None) -> int:
    """The Phase 3 ``award_lists`` step: every person record gets its list awards (each change
    written as a delta under the record lock); ``cite(person)`` (the award-citation lookup) runs
    for each person with a listed award not yet looked up. One bad record is said and skipped.
    Returns the people changed."""
    people_dir = Path(output_dir) / "people"
    if not people_dir.is_dir():
        return 0
    from src.utils.entity_records import is_record_file

    tally = {"changed": 0, "failed": 0, "awards": 0, "cited": 0}
    for f in sorted(p for p in people_dir.glob("*.json") if is_record_file(p)):
        try:
            _tally(tally, _one_record(f, cite))
        except Exception as e:  # noqa: BLE001 - one bad record must not stop the step
            observe_warn_counted(
                "award_lists",
                "record_failed",
                key=(type(e).__name__,),
                file=f.name,
                err=type(e).__name__,
                note="a person record could not be checked for list awards (skipped this run, "
                "tried again next run); fix the record named here",
            )
    _report(tally["changed"], tally["failed"], tally["awards"], tally["cited"])
    return tally["changed"]


def _tally(tally: Dict[str, int], outcome: Any) -> None:
    if outcome is None:
        return
    saved, added, looked_up = outcome
    tally["cited"] += looked_up
    if saved:
        tally["changed"] += 1
        tally["awards"] += added
    elif saved is False:
        tally["failed"] += 1


def _one_record(f: Path, cite: Any):
    """(saved: True / False refused / None unchanged, awards added, citation lookups) for one
    record, or None when it is not readable."""
    import copy

    from src.utils.entity_records import load_record
    from src.utils.record_delta import persist_delta

    person = load_record(f, "award_lists")  # corrupt: alerted once
    if not isinstance(person, dict):
        return None
    base = copy.deepcopy(person)
    added = add_list_awards(person)
    looked_up = 0
    if cite is not None and _uncited_listed(person):
        cite(person)  # fail-safe (its own alerts); skips awards already cited
        looked_up = 1
    if person == base:
        return None, added, looked_up
    return (
        bool(persist_delta(f, base, person, "people", entity="people")),
        added,
        looked_up,
    )


def _report(changed: int, failed: int, awards: int, cited: int) -> None:
    if failed:
        observe_warn_counted(
            "award_lists",
            "not_saved",
            key=("not_saved",),
            failed=failed,
            note="people given an award from the book's award list were not saved (the write "
            "guard refused; see its alert); they are given it again next run",
        )
    observe(
        "award_lists",
        "done",
        status="ok",
        people=changed,
        awards=awards,
        citation_lookups=cited,
        failed=failed,
    )
