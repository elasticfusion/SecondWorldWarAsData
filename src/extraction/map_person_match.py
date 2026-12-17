"""Match a commander named on a map ("Col Millett") to a person record (owner 2026-12-16).

A map prints the commander beside the unit ("2/507 Lt Col Timmes", "Elms 507th Col Millett"); the
feature's ``additionalInformation`` repeats it ("commander: Col Millett"). The person is linked
only when ONE record fits: a person whose name ends in that surname AND something else agrees (a
surname alone is never enough; owner 2026-12-16 review): the rank, or the book the map is in
mentions the person. A person whose side / nationality is known must also fit the symbol's
affiliation. Among several, the one whose rank agrees, then the one the map's book mentions; none
corroborated, or still several -> None (never guessed; the caller counts it).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set

_RANKS = (
    ("brigadier general", ("brig gen", "brigadier general", "brig. gen.")),
    ("major general", ("maj gen", "major general", "maj. gen.")),
    ("lieutenant colonel", ("lt col", "lieutenant colonel", "lt. col.")),
    ("lieutenant general", ("lt gen", "lieutenant general", "lt. gen.")),
    ("general", ("gen", "general", "gen.")),
    ("colonel", ("col", "colonel", "col.")),
    ("major", ("maj", "major", "maj.")),
    ("captain", ("capt", "captain", "capt.")),
    ("lieutenant", ("lt", "lieutenant", "lt.")),
)
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}

_SIDE_AFFILIATION = {"allied": "friend", "axis": "hostile"}


class _Person(NamedTuple):
    """One person: id, folded rank, the books that mention them, and the symbol affiliation their
    side / nationality implies ("friend" / "hostile" / "unknown")."""

    pid: str
    rank: str
    books: Set[str]
    affiliation: str = "unknown"


PersonIndex = Dict[str, List[_Person]]


def _fold(text: Any) -> str:
    from src.extraction.images import fold_text

    return " ".join(re.sub(r"[^\w\s.]", " ", fold_text(text)).split())


def rank_of(text: Any) -> str:
    """The canonical rank ("lieutenant colonel") of a rank as written ("Lt Col", "Lt. Col.")."""
    folded = _fold(text)
    for canonical, forms in _RANKS:
        if folded in forms:
            return canonical
    return folded.rstrip(".")


def surname_of(name: Any) -> str:
    """The last word of a name, folded, ignoring "Jr." and the like ("George V. Millett")."""
    words = [w.strip(".") for w in _fold(name).split()]
    words = [w for w in words if w and w not in _SUFFIXES]
    return words[-1] if words else ""


def _books(record: Dict[str, Any]) -> Set[str]:
    mentions = record.get("event_mentions")
    found = (
        (m.get("book") for m in mentions if isinstance(m, dict))
        if isinstance(mentions, list)
        else ()
    )
    return {b for b in found if isinstance(b, str) and b}


def _affiliation(record: Dict[str, Any]) -> str:
    """friend / hostile / unknown from the person's side, else nationality (as groups are read)."""
    from src.extraction.map_unit_match import affiliation_of_nationality

    side = _SIDE_AFFILIATION.get(str(record.get("side") or "").lower())
    return side or affiliation_of_nationality(
        record.get("nationality") or record.get("nationality_served")
    )


def load_person_index(people_dir: Path) -> PersonIndex:
    """{folded surname: [(PersonID, canonical rank, books)]} over the people records."""
    from src.utils.entity_records import is_record_file, load_record

    index: PersonIndex = {}
    files = sorted(people_dir.glob("*.json")) if people_dir.is_dir() else []
    for f in files:
        rec = load_record(f, "map_person_match") if is_record_file(f) else None
        if not isinstance(rec, dict) or not rec.get("PersonID"):
            continue
        surname = surname_of(rec.get("name"))
        if surname:
            entry = _Person(
                rec["PersonID"],
                rank_of(rec.get("rank")),
                _books(rec),
                _affiliation(rec),
            )
            index.setdefault(surname, []).append(entry)
    return index


def _narrow(pool: List[_Person], keep: Callable[[_Person], bool]) -> List[_Person]:
    """The candidates ``keep`` accepts when that leaves any, else all (a preference, not a rule)."""
    chosen = [p for p in pool if keep(p)]
    return chosen if len(pool) > 1 and chosen else pool


def _fits_side(person: _Person, affiliation: Optional[str]) -> bool:
    """False only when both the symbol and the person's side are known and differ."""
    known = ("friend", "hostile")
    return not (
        affiliation in known
        and person.affiliation in known
        and person.affiliation != affiliation
    )


def resolve_person(
    text: Optional[str],
    index: PersonIndex,
    book: Optional[str] = None,
    affiliation: Optional[str] = None,
) -> Optional[str]:
    """The PersonID of "Col Millett": the person with that surname whose rank agrees or whom the
    map's book mentions (and whose side fits the symbol's ``affiliation`` when both are known),
    narrowed by rank, then by book. None when none is corroborated or several remain."""
    words = (text or "").replace(".", " ").split()
    if len(words) < 2:
        return None
    rank, surname = rank_of(" ".join(words[:-1])), _fold(words[-1])

    def rank_ok(p: _Person) -> bool:
        return p.rank == rank or (rank == "general" and p.rank.endswith("general"))

    def book_ok(p: _Person) -> bool:
        return bool(book) and book in p.books

    pool = [
        p
        for p in index.get(surname) or []
        if _fits_side(p, affiliation) and (rank_ok(p) or book_ok(p))
    ]
    pool = _narrow(_narrow(pool, rank_ok), book_ok)
    return pool[0].pid if len(pool) == 1 else None
