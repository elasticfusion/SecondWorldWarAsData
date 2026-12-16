"""A title is a PERSON: who holds the post a text names (owner 2026-12-16, people_groups review).

"Supreme Commander", "Commander-in-Chief, AEAF", "CMDR. U-BOATS WEST", "Chief of the Imperial
General Staff" were filed as groups. They are people. Authors use "Supreme Commander" for
Eisenhower in an Allied context and Hitler in a German one; "the Third Army Commander" is Patton.
Resolution order, each step recorded with its basis:

(a) ``same_sub_event_role`` - deterministic: a person mentioned in the SAME sub-event whose recorded
    ``position_at_event`` is that title (and whose side fits). Exactly one, else ambiguous.
(b) ``grok_context`` - one Grok request (kind ``title_person``: carries the BookID and its own
    RequestID, an answer that does not echo them is never used) with the sub-event's paragraphs and
    the side: it must name the person AND quote the words that show it; the quote must be in the
    text (checked here, not trusted). Stored with the basis, the quote and the RequestID.
(c) ``unresolved`` - a people record with ``identity`` "unknown_person", the title, the side, the
    command it heads (a GroupID link when that command exists) and the quote. Never dropped.

The title's words stay on the record (``title``; on the named person's mention too), so the
holder's file shows under which title the book mentioned him.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from src.extraction.group_names import title_command_name
from src.extraction.person_match import PersonIndex, PersonRec, fold
from src.utils.clock import utc_today_iso
from src.utils.observe import observe, observe_info, observe_warn

SAME_SUB_EVENT = "same_sub_event_role"
GROK_CONTEXT = "grok_context"
UNRESOLVED = "unresolved"

_AXIS = frozenset({"DEU", "ITA", "JPN", "HUN", "ROU", "BGR", "FIN", "GER"})
_ALLIED = frozenset(
    {
        "USA",
        "GBR",
        "CAN",
        "FRA",
        "POL",
        "SUN",
        "RUS",
        "AUS",
        "NZL",
        "NLD",
        "BEL",
        "IND",
        "CHN",
        "GRC",
        "NOR",
        "DNK",
        "CZE",
        "YUG",
        "ZAF",
        "BRA",
        "LUX",
        "PHL",
    }
)


def side_of(country: Any = None, alliance: Any = None) -> Optional[str]:
    """``allied`` / ``axis`` from the group's alliance membership, else its country, else None."""
    text = " ".join(alliance) if isinstance(alliance, list) else str(alliance or "")
    low = text.lower()
    if "axis" in low:
        return "axis"
    if "allied" in low:
        return "allied"
    code = str(country or "").upper()
    return "axis" if code in _AXIS else "allied" if code in _ALLIED else None


def title_tokens(title: str) -> frozenset:
    """The words of a title that identify the post ("Commander-in-Chief" is one: ``cinc``)."""
    t = fold(title)
    t = re.sub(r"\bc[-\s]*in[-\s]*c\b|\bcommander[-\s]in[-\s]chief\b", " cinc ", t)
    return frozenset(
        w
        for w in re.findall(r"[a-z0-9]+", t)
        if w not in {"the", "of", "a", "an", "in", "at", "for"}
    )


# words that make a position ANOTHER post than the title ("Chief of Staff to the Supreme Allied
# Commander" is not the Supreme Allied Commander)
_OTHER_POST = frozenset(
    {"chief", "staff", "deputy", "assistant", "vice", "acting", "to", "former"}
)


# words of a post that are not the command it is of ("Chief of Staff, Third Army": the command is
# "third army")
_POST_WORDS = frozenset(
    {"chief", "staff", "commanding", "general", "admiral", "officer", "commander", "cinc",
     "supreme", "allied", "deputy", "assistant", "acting", "to", "former", "vice"}
)  # fmt: skip
# posts that exist in every command: the same post of ANOTHER command is another person
_GENERIC_POST = (
    frozenset({"chief", "staff"}),
    frozenset({"commanding", "general"}),
    frozenset({"commanding", "admiral"}),
    frozenset({"commanding", "officer"}),
)


def role_fits(title: str, position: Any) -> bool:
    """The recorded position is the title (all its words, at least two of them, are in it). A
    post every command has (Chief of Staff, Commanding General) must name the same command as the
    title: "Chief of Staff, First Army" is not "Chief of Staff, Third Army"."""
    if not isinstance(position, str):
        return False
    want, have = title_tokens(title), title_tokens(position)
    if not (
        len(want) >= 2 and want <= have and not ((have - want) & (_OTHER_POST - want))
    ):
        return False
    if any(g <= want for g in _GENERIC_POST):
        return want - _POST_WORDS == have - _POST_WORDS
    return True


@dataclass
class Holder:
    """The person a title was resolved to (or the failure to), with how."""

    basis: str
    person: Optional[PersonRec] = None
    quote: Optional[str] = None
    request_id: Optional[str] = None
    candidate_name: Optional[str] = None
    side: Optional[str] = None
    date: Optional[str] = None
    quote_shows: Optional[str] = None  # "title" | "surname_only" | "title_and_surname"

    def identified_by(self, title: str) -> Dict[str, Any]:
        """The ``identified_by`` object of the schema (people 2.38)."""
        out: Dict[str, Any] = {
            "basis": self.basis,
            "quote": self.quote,
            "request_id": self.request_id,
            "candidate_name": self.candidate_name,
            "quote_shows": self.quote_shows,
            "title": title,
            "side": self.side,
            "date": self.date,
            "PersonID": self.person.person_id if self.person else None,
            "resolved_at": utc_today_iso(),
        }
        return {k: v for k, v in out.items() if v is not None}


def by_role(
    title: str, sub_events: Iterable[str], index: PersonIndex, side: Optional[str]
) -> "tuple[Optional[PersonRec], Optional[str], str]":
    """(a): ``(person, quote, why)``. The person mentioned in one of ``sub_events`` whose
    ``position_at_event`` is the title; ``quote`` is the words of that mention. None + the reason
    (``none`` / ``ambiguous``) otherwise."""
    found: Dict[str, "tuple[PersonRec, Optional[str]]"] = {}
    for se in sub_events:
        for rec in index.by_sub_event.get(se, []):
            if side and rec.side != side:
                continue  # a record with no side does not pass a side check
            for m in rec.positions.get(se, []):
                if role_fits(title, m.get("position_at_event")):
                    found.setdefault(rec.person_id, (rec, m.get("original_text")))
    if len(found) == 1:
        rec, quote = next(iter(found.values()))
        return rec, quote, SAME_SUB_EVENT
    return None, None, "ambiguous" if found else "none"


def _grok_prompt(
    title: str, side: Optional[str], seid: str, text: str, meta: Dict[str, str]
) -> str:
    from src.utils.prompt_loader import render_prompt

    return render_prompt(
        "title_person",
        title=title,
        side=side or "not stated",
        sub_event_id=seid,
        text=text,
        book=meta.get("book", ""),
        author=meta.get("author", ""),
    )


def _quote_in(quote: Any, text: str) -> bool:
    from src.utils import quote_match as qm

    return (
        isinstance(quote, str)
        and not qm.too_short(quote)
        and qm.contains(qm.normalize(text), qm.normalize(quote))
    )


_NAME_CAP, _DATE_CAP, _QUOTE_CAP = 120, 60, 600  # untrusted model fields are capped
_SUFFIX_WORDS = frozenset({"jr", "sr", "ii", "iii", "iv"})


def _surname(name: str) -> str:
    """The last alphabetic word of a name that is not a suffix ("Barton Jr." -> "barton")."""
    words = [w for w in re.findall(r"[^\W\d_]+", fold(name)) if w not in _SUFFIX_WORDS]
    return words[-1] if words else ""


def _shows(title: str, person: Dict[str, Any], text: str) -> Optional[str]:
    """What the quote shows, when it is in the text: ``title`` (all the title's words),
    ``surname_only`` (the person's surname as a WORD, 3+ letters), ``title_and_surname``; None
    when it shows neither or is not in the text."""
    quote, name = person.get("quote"), str(person.get("name") or "").strip()
    if not (isinstance(quote, str) and _quote_in(quote, text)):
        return None
    surname = _surname(name)
    has_name = len(surname) >= 3 and surname in set(re.findall(r"[a-z]+", fold(quote)))
    has_title = title_tokens(title) <= title_tokens(quote)
    if has_name and has_title:
        return "title_and_surname"
    return "surname_only" if has_name else "title" if has_title else None


def by_grok(
    grok_client: Any,
    title: str,
    side: Optional[str],
    seid: str,
    text: str,
    meta: Dict[str, str],
    index: PersonIndex,
) -> Optional[Holder]:
    """(b): one ``title_person`` request. A Holder when the answer names a person and quotes words
    that are in ``text`` and show it (they hold the title or the person's surname); None when
    Grok answered no person or its quote is not in the text (a loud, actionable note says which).
    The person is linked when exactly one people record fits; else ``candidate_name`` keeps the
    name given. Raises what the client raises (an answer to another request: never swallowed).
    """
    prompt = _grok_prompt(title, side, seid, text, meta)
    book = meta.get("book") if isinstance(meta, dict) else None
    answer = grok_client.extract_json(
        prompt, temperature=0.0, cache_type="title_person"
    )
    person = answer.get("person") if isinstance(answer, dict) else None
    if not isinstance(person, dict) or not isinstance(person.get("name"), str):
        return None
    if not re.search(r"[^\W\d_]{2,}", person["name"]):
        observe_warn(
            "title_identity",
            "answer_name_not_a_name",
            title=title[:60],
            sub_event_id=seid,
            note="Grok named a holder whose name has no word, so the answer was NOT used; the "
            "title is recorded as an unknown person - re-run Phase 2 people_groups for the book",
        )
        return None
    person = {
        **person,
        "name": person["name"].strip()[:_NAME_CAP],
        "quote": (
            person["quote"][:_QUOTE_CAP]
            if isinstance(person.get("quote"), str)
            else None
        ),
    }
    shows = _shows(title, person, text)
    if not shows:
        observe_warn(
            "title_identity",
            "answer_not_quoted",
            title=title[:60],
            sub_event_id=seid,
            note="Grok named a holder for this title but its quote is not in the paragraph (or "
            "does not show the title or the name), so the answer was NOT used; the title is "
            "recorded as an unknown person - check the paragraph and re-run Phase 2 people_groups",
        )
        return None
    return _holder_from(
        person,
        side,
        index,
        seid,
        grok_client.request_id_for(prompt, None, "title_person", 0.0),
        shows,
        book,
    )


def _holder_from(
    person: Dict[str, Any],
    side: Optional[str],
    index: PersonIndex,
    seid: str,
    rid: Any,
    shows: Optional[str] = None,
    book: Optional[str] = None,
) -> Holder:
    """The Holder an answer makes. The person is linked only when the people record is in the
    sub-event (``resolve``); a quote that shows only the TITLE (not the name) never links a person
    the sub-event does not hold: the name stays as ``candidate_name``."""
    name = str(person["name"]).strip()[:_NAME_CAP]
    words = name.replace(".", " ").split()
    rec = None
    if words:
        rec, _why = index.resolve(
            words[-1], given=words[:-1], sub_events=[seid], book=book
        )
    if rec is not None and shows == "title" and seid not in rec.sub_events:
        rec = None
    date = person.get("date")
    return Holder(
        GROK_CONTEXT,
        rec,
        person.get("quote"),
        rid if isinstance(rid, str) else None,
        None if rec else name,
        person.get("side") if person.get("side") in ("allied", "axis") else side,
        date[:_DATE_CAP] if isinstance(date, str) else None,
        shows,
    )


def resolve_title(
    title: str,
    side: Optional[str],
    sub_events: List[str],
    texts: Dict[str, str],
    index: PersonIndex,
    grok_client: Any = None,
    meta: Optional[Dict[str, str]] = None,
    own_quote: Optional[str] = None,
) -> Holder:
    """(a), then (b) when a ``grok_client`` is given, else (c). ``texts``: sub-event id -> its
    paragraphs. ``own_quote`` is the group mention's quote (kept for (c))."""
    person, quote, why = by_role(title, sub_events, index, side)
    if person:
        return Holder(SAME_SUB_EVENT, person, quote, side=side)
    if grok_client is not None:
        for se in sub_events:
            if se in texts:
                held = by_grok(
                    grok_client, title, side, se, texts[se], meta or {}, index
                )
                if held:
                    return held
    observe_info(
        "title_identity", "unresolved", title=title[:60], side=side or "", why=why
    )
    return Holder(UNRESOLVED, None, own_quote, side=side)


def heads_group_of(
    title: str, group_names: Dict[str, Dict[str, str]]
) -> Optional[Dict[str, Any]]:
    """The command a title heads when it exists: ``group_names`` maps a folded group name or alias
    to ``{"GroupID", "group_name"}`` (only unambiguous names are in it). "Commander-in-Chief,
    AEAF" -> the AEAF group."""
    cmd = title_command_name(title)
    hit = group_names.get(fold(cmd)) if cmd else None
    if not hit:
        return None
    return {
        "GroupID": hit["GroupID"],
        "group_name": hit["group_name"],
        "basis": "title_names_command",
    }


def unknown_person_record(
    person_id: str,
    title: str,
    side: Optional[str],
    holder: Holder,
    heads: Optional[Dict[str, Any]],
    mentions: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """A people record for a title nobody could be named for (c)."""
    rec: Dict[str, Any] = {
        "PersonID": person_id,
        "name": title,
        "identity": "unknown_person",
        "title": title,
        "identified_by": holder.identified_by(title),
        "event_mentions": mentions,
    }
    if side:
        rec["side"] = side
    if heads:
        rec["heads_group"] = heads
    return rec


def title_mention(base: Dict[str, Any], title: str, holder: Holder) -> Dict[str, Any]:
    """A people mention made from a group mention: the title's quote, its words, and how its
    holder was found."""
    m = {k: v for k, v in base.items() if k in _MENTION_KEYS and v is not None}
    m["position_at_event"] = title
    m["title"] = title
    m["identified_by"] = holder.identified_by(title)
    return m


_MENTION_KEYS = frozenset(
    {
        "Event_Name", "EventID", "Sub_event_Name", "Sub_eventID", "book", "author", "series",
        "original_text", "date", "language", "translated", "DateID", "chapter",
    }
)  # fmt: skip


def add_mentions_to_person(path: Path, mentions: List[Dict[str, Any]]) -> bool:
    """Add the title mentions to the named person's file, under its lock (the schema guard writes).
    True when saved (or nothing new)."""
    from src.utils.entity_records import merge_mentions
    from src.utils.file_lock import locked_json

    with locked_json(path) as (rec, save):
        if not isinstance(rec, dict) or not rec.get("PersonID"):
            return False
        have = list(rec.get("event_mentions") or [])
        if not merge_mentions(have, mentions):
            return True
        rec["event_mentions"] = have
        observe("title_identity", "mention_added", status="ok", file=path.name)
        return bool(save(rec))
