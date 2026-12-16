"""Find the people record a rank and a surname name (owner 2026-12-16: "a small shared person
matcher"; no Grok, no guessing).

Used where a group's name or a quote names a person without an id: a force named after its
commander ("Colonel Millett's force"), a title whose holder is named in the same sub-event.
A match is returned only when ONE person fits; two that fit are ambiguous and give None, with the
reason, so the caller can say what it could not decide.

NOTE: ``src/extraction/map_person_match.resolve_person`` on branch fix/map-features does the same
job for map labels (rank + surname -> PersonID). When both branches are merged, unify the two on
this module (``PersonIndex.resolve``); they were written apart and differ only in the label's
source.

TODO (after fix/map-features is merged): unify this module with ``map_person_match`` on
``PersonIndex.resolve`` (one matcher, one set of context rules).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.extraction.group_names import _RANK_WORDS

# rank words of one family are interchangeable for a person promoted along the way
_FAMILY = {
    "gen": "general", "general": "general", "brig": "general", "brigadier": "general",
    "lt gen": "general", "maj gen": "general",
    "col": "colonel", "colonel": "colonel", "oberst": "colonel",
    "maj": "major", "major": "major",
    "capt": "captain", "captain": "captain",
    "lt": "lieutenant", "lieutenant": "lieutenant",
    "adm": "admiral", "admiral": "admiral",
    "cmdr": "commander", "commander": "commander", "cdr": "commander",
    "sgt": "sergeant", "sergeant": "sergeant",
    "marshal": "marshal", "fm": "marshal",
}  # fmt: skip
_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})


def fold(text: str) -> str:
    """Lower-case ASCII of a name ("Dönitz" -> "donitz")."""
    return (
        unicodedata.normalize("NFKD", text or "")
        .encode("ascii", "ignore")
        .decode()
        .lower()
    )


def _words(name: str) -> List[str]:
    name = re.sub(r"\([^)]*\)", " ", name or "")
    return [w for w in re.split(r"[\s,]+", fold(name).replace(".", " ")) if w]


def families(text: str) -> Set[str]:
    """The rank families the words of ``text`` name ("Brig. Gen." -> {general})."""
    return {_FAMILY[w] for w in _words(text) if w in _FAMILY}


@dataclass
class PersonRec:
    person_id: str
    name: str
    surname: str
    given: List[str]
    rank_families: Set[str]
    sub_events: Set[str] = field(default_factory=set)
    books: Set[str] = field(default_factory=set)
    positions: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    side: Optional[str] = None
    path: Optional[Path] = None


def _side(rec: Dict[str, Any]) -> Optional[str]:
    """The person's side: the record's own, else derived from its nationality (an ISO code of a
    belligerent; owner 2026-12-16: a title is matched to a holder of the right side)."""
    from src.extraction.title_identity import side_of

    return rec.get("side") or side_of(rec.get("nationality"))


def _mentions_by_sub_event(rec: Dict[str, Any], r: PersonRec) -> None:
    """Fill the person's sub-events and the mentions of each."""
    for m in rec.get("event_mentions") or []:
        se = m.get("Sub_eventID") if isinstance(m, dict) else None
        if isinstance(m, dict) and isinstance(m.get("book"), str):
            r.books.add(m["book"])
        if isinstance(se, str):
            r.sub_events.add(se)
            r.positions.setdefault(se, []).append(m)


def person_rec(rec: Dict[str, Any], path: Optional[Path] = None) -> Optional[PersonRec]:
    """The matcher's view of one people record, or None when it has no id or usable name."""
    pid, name = rec.get("PersonID"), rec.get("name")
    if not (isinstance(pid, str) and isinstance(name, str)):
        return None
    fam = families(name) | families(str(rec.get("rank") or ""))
    words = [
        w
        for w in _words(name)
        if w not in _SUFFIXES and w not in _RANK_WORDS and w not in _FAMILY
    ]
    if not words:
        return None
    r = PersonRec(pid, name, words[-1], words[:-1], fam, side=_side(rec), path=path)
    _mentions_by_sub_event(rec, r)
    return r


class PersonIndex:
    """The people of a book by surname (and by sub-event)."""

    def __init__(self, recs: Iterable[PersonRec] = ()):
        self.by_surname: Dict[str, List[PersonRec]] = {}
        self.by_id: Dict[str, PersonRec] = {}
        self.by_sub_event: Dict[str, List[PersonRec]] = {}
        self.why: Dict[str, int] = {}  # reason -> how many lookups gave no person
        for r in recs:
            self.by_surname.setdefault(r.surname, []).append(r)
            self.by_id[r.person_id] = r
            for se in r.sub_events:
                self.by_sub_event.setdefault(se, []).append(r)

    @classmethod
    def load(cls, people_dir: Path) -> "PersonIndex":
        from src.utils.entity_records import is_record_file, load_record

        recs = []
        for f in sorted(people_dir.glob("*.json")) if people_dir.is_dir() else []:
            if f.is_symlink() or not is_record_file(f):
                continue
            d = load_record(f, "person_match")
            r = person_rec(d, f) if isinstance(d, dict) else None
            if r:
                recs.append(r)
        return cls(recs)

    def resolve(
        self,
        surname: str,
        rank: Optional[str] = None,
        given: Iterable[str] = (),
        sub_events: Iterable[str] = (),
        book: Optional[str] = None,
    ) -> Tuple[Optional[PersonRec], str]:
        """``(person, basis)``: the ONE person this surname fits IN CONTEXT; ``(None, reason)``
        otherwise (every reason is counted in ``why``). A surname alone is never enough: the
        person must be in one of the caller's ``sub_events``, or in the same ``book`` with a rank
        of the caller's rank family. A rank that fits no candidate is a conflict (no fall back to
        all of them); a person with no given name fits a caller's given name only through the
        sub-event."""
        ses, fam = set(sub_events), families(rank or "")
        cands, why = self._in_context(surname, ses, book, fam)
        if not cands:
            return self._none(why)
        basis = ["surname"]
        cands, why = _fit_given(cands, [fold(g) for g in given if g], ses, basis)
        if not cands:
            return self._none(why)
        cands, why = _fit_rank(cands, rank, fam, basis)
        if not cands:
            return self._none(why)
        cands = _prefer_sub_event(cands, ses, basis)
        if len(cands) != 1:
            return self._none("ambiguous")
        basis.append("sub_event" if cands[0].sub_events & ses else "book_rank")
        return cands[0], "+".join(dict.fromkeys(basis))

    def _in_context(
        self, surname: str, ses: Set[str], book: Optional[str], fam: Set[str]
    ) -> Tuple[List[PersonRec], str]:
        """The people of this surname who are in the caller's context (``_in_context``)."""
        cands = list(self.by_surname.get(fold(surname).strip(), []))
        if not cands:
            return [], "no_person"
        return [c for c in cands if _in_context(c, ses, book, fam)], "no_context"

    def _none(self, reason: str) -> Tuple[None, str]:
        self.why[reason] = self.why.get(reason, 0) + 1
        return None, reason


def _in_context(
    c: PersonRec, sub_events: Set[str], book: Optional[str], fam: Set[str]
) -> bool:
    """The person is in a sub-event the caller names, or in the caller's book with a rank of the
    caller's rank family (known on both sides)."""
    if c.sub_events & sub_events:
        return True
    return bool(book and book in c.books and fam and fam & c.rank_families)


def _fit_given(
    cands: List[PersonRec], names: List[str], ses: Set[str], basis: List[str]
) -> Tuple[List[PersonRec], str]:
    """The candidates whose given name agrees with the caller's (none given: all)."""
    if not names:
        return cands, ""
    kept = [c for c in cands if _given_fits(names, c.given, c.sub_events & ses)]
    if any(c.given for c in kept):
        basis.append("given_name")
    return kept, "given_name_conflict"


def _fit_rank(
    cands: List[PersonRec], rank: Optional[str], fam: Set[str], basis: List[str]
) -> Tuple[List[PersonRec], str]:
    """The candidates whose rank family fits; a rank that fits none is a conflict."""
    if not fam:
        return cands, ""
    kept = [c for c in cands if _rank_fits(c, rank)]
    if kept and len(kept) < len(cands):
        basis.append("rank")
    return kept, "rank_conflict"


def _prefer_sub_event(
    cands: List[PersonRec], ses: Set[str], basis: List[str]
) -> List[PersonRec]:
    """Several candidates: those in the caller's sub-events, when any are."""
    if len(cands) < 2 or not ses:
        return cands
    kept = [c for c in cands if c.sub_events & ses]
    if kept and len(kept) < len(cands):
        basis.append("sub_event")
    return kept or cands


def _rank_fits(c: PersonRec, rank: Optional[str]) -> bool:
    fam = families(rank or "")
    return not fam or not c.rank_families or bool(fam & c.rank_families)


def _given_fits(given: List[str], have: List[str], in_sub_event: Any = False) -> bool:
    """The first given name agrees with the person's (equal, or one is the other's initial). A
    person with no given name fits a caller that gives one only through the sub-event.
    """
    if not have:
        return bool(in_sub_event)
    a, b = given[0], have[0]
    return a[0] == b[0] and (len(a) == 1 or len(b) == 1 or a == b)
