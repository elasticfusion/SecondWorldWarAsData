"""What becomes of an extracted "group" that is not one (owner 2026-12-16, people_groups review).

``vet_groups`` runs on a people_groups answer BEFORE its records are written (the batch path calls
it from ``batch_parallel``; the one-event path from ``people_groups``):

* a line-break hyphen in the name is closed up ("COM-MANDING" -> "COMMANDING", ``group_names``);
* a "mention" that is only the name plus dot leaders (a chart legend) is not narrative: no group is
  made from it (loud, actionable alert);
* an OPERATION (OVERLORD) is not a group: nothing is created and it is flagged (the operation entity
  is a separate branch, feat/operations; the Grok answer is cached, so re-extraction costs nothing);
* a fortified PLACE ("Colleville strong point") becomes a place (geography_type fortification),
  with the defending unit when its quote names one;
* a TITLE ("Supreme Commander") becomes a person (``title_identity``);
* a force named after its commander is "ephemeral" and linked to that commander's people record;
* a parent the model named is kept only with a quote that is in the sub-event's text.

A record that could not be routed (the place or person write was refused) is KEPT as a group with a
``triage_flags`` entry, never dropped. Every model-sent server field is removed first: the fields
this module sets (``commander``, ``parent_group``, ``triage_flags``...) are never taken from an
answer.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from src.extraction import group_names as gn
from src.extraction import title_identity as ti
from src.extraction.person_match import PersonIndex, fold
from src.utils.clock import utc_today_iso
from src.utils.observe import observe, observe_info, observe_warn, observe_warn_counted

# fields only this module / the repairs set: an answer's own value is never stored
SERVER_KEYS = (
    "commander",
    "parent_group",
    "parent_organization",
    "organization_lifecycle",
    "triage_flags",
    "rejected_pages",
    "related_page",
    "related_pages",
)


def classify_name(name: Any, quotes: Any = None) -> Optional[str]:
    """``operation`` / ``place`` / ``title`` / None: what a name says its record really is.
    ``quotes`` (a quote, or several) give a bare code name its operation context."""
    texts = [quotes] if isinstance(quotes, str) else list(quotes or [])
    if any(gn.is_operation_name(name, q) for q in texts) or (
        not texts and gn.is_operation_name(name)
    ):
        return "operation"
    if gn.is_place_name(name):
        return "place"
    if gn.is_title_name(name):
        return "title"
    return None


def flag(
    kind: str,
    basis: str,
    detail: Optional[str] = None,
    quote: Optional[str] = None,
    **ids: Any,
) -> Dict[str, Any]:
    """One ``triage_flags`` entry (people_groups 2.37)."""
    out = {"kind": kind, "basis": basis, "detected_at": utc_today_iso()}
    if detail:
        out["detail"] = detail
    if quote:
        out["original_text"] = quote
    out.update({k: v for k, v in ids.items() if v})
    return out


@dataclass
class Ctx:
    """What a vetting pass needs: where the book's records are and what the event says."""

    out: Path
    meta: Dict[str, str]
    event_id: str
    event_name: str
    se_by_id: Dict[str, Dict[str, Any]]
    grok_client: Any = None
    vocab: Set[str] = field(default_factory=set)
    counts: Dict[str, int] = field(default_factory=dict)
    _people: Optional[PersonIndex] = None
    _names: Optional[Dict[str, Dict[str, str]]] = None

    def bump(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1

    def people(self) -> PersonIndex:
        if self._people is None:
            self._people = PersonIndex.load(self.out / "people")
        return self._people

    def say_unmatched_people(self) -> None:
        """Tell (informational) why surnames fitted no ONE person in context."""
        if self._people is not None and self._people.why:
            observe_info(
                "groups",
                "person_not_matched",
                event_id=self.event_id,
                note="expected: a commander surname that fits no ONE person in context "
                "(sub-event, or book + rank) is left unlinked; the counts say why",
                **self._people.why,
            )

    def group_names(self) -> Dict[str, Dict[str, str]]:
        if self._names is None:
            self._names = group_name_map(self.out / "people_groups")
        return self._names

    def text(self, seid: str) -> str:
        return sub_event_text(self.se_by_id.get(seid) or {})

    def mention(self, obj: Dict[str, Any], seid: str) -> Dict[str, Any]:
        se = self.se_by_id.get(seid) or {}
        return {
            "Event_Name": self.event_name,
            "EventID": self.event_id,
            "Sub_event_Name": se.get("Sub-event_summary", ""),
            "Sub_eventID": seid,
            "book": self.meta.get("book", ""),
            "author": self.meta.get("author", ""),
            "series": self.meta.get("series", ""),
            "original_text": obj.get("original_text") or "",
            "context": obj.get("context"),
        }


def sub_event_text(se: Dict[str, Any]) -> str:
    """A sub-event's paragraphs (its summary when it has none)."""
    full = se.get("Sub-event_fulltext")
    if isinstance(full, dict):
        return "\n".join(str(v) for v in full.values())
    return str(full or se.get("Sub-event_summary") or "")


def _names_of(d: Dict[str, Any]) -> Set[str]:
    """The folded names and aliases of a group record."""
    names = [d.get("group_name"), d.get("name"), d.get("common_name")]
    names += list(d["aliases"]) if isinstance(d.get("aliases"), list) else []
    return {fold(x) for x in names if isinstance(x, str)}


def load_records(directory: Path, scope: str) -> List["tuple[Path, Dict[str, Any]]"]:
    """``[(path, record)]`` of the readable record files of ``directory`` (a corrupt one is
    alerted by ``load_record``; indexes, reports and links are not records)."""
    from src.utils.entity_records import is_record_file, load_record

    out = []
    for f in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        if f.is_symlink() or not is_record_file(f):
            continue
        d = load_record(f, scope)
        if isinstance(d, dict):
            out.append((f, d))
    return out


def group_name_map(groups_dir: Path) -> Dict[str, Dict[str, str]]:
    """``{folded name or alias: {"GroupID", "group_name"}}`` of the stored groups; a name two
    groups share is left out (never a guess)."""
    out: Dict[str, Dict[str, str]] = {}
    clash: Set[str] = set()
    for _f, d in load_records(groups_dir, "group_triage"):
        if not isinstance(d.get("GroupID"), str):
            continue
        entry = {
            "GroupID": d["GroupID"],
            "group_name": str(d.get("group_name") or d.get("name")),
        }
        for n in _names_of(d):
            if n in out and out[n]["GroupID"] != d["GroupID"]:
                clash.add(n)
            out[n] = entry
    for n in clash:
        out.pop(n, None)
    return out


# ---- the vetting pass ----------------------------------------------------------------------------


def vet_groups(
    response: Dict[str, Any], response_key: str, inner_key: str, ctx: Ctx
) -> None:
    """Vet every group of a batch answer in place (items the rules take out are removed)."""
    for item in response.get(response_key) or []:
        if not isinstance(item, dict) or not isinstance(item.get(inner_key), list):
            continue
        seid = str(item.get("sub_event_id") or "")
        item[inner_key] = [
            o
            for o in item[inner_key]
            if not isinstance(o, dict) or vet_group(o, seid, ctx)
        ]
    ctx.say_unmatched_people()


def _name_of(obj: Dict[str, Any]) -> str:
    return str(obj.get("group_name") or obj.get("name") or "")


def clean_names(obj: Dict[str, Any], vocab: Set[str]) -> bool:
    """Close up line-break hyphens in the group's names. True when a name changed."""
    changed = False
    for key in ("group_name", "name", "common_name"):
        v = obj.get(key)
        if isinstance(v, str):
            new = gn.rejoin_linebreak_hyphens(v, vocab)
            if new != v:
                obj[key] = new
                changed = True
    return changed


def vet_group(obj: Dict[str, Any], seid: str, ctx: Ctx) -> bool:
    """False when the item is not a group (dropped or routed); else it is cleaned and kept."""
    for k in SERVER_KEYS:
        obj.pop(k, None)
    before = _name_of(obj)
    if clean_names(obj, ctx.vocab):
        ctx.bump("hyphen_fixed")
        observe_info(
            "groups", "name_hyphen_fixed", before=before[:80], after=_name_of(obj)[:80]
        )
    name, quote = _name_of(obj), obj.get("original_text")
    if gn.is_chart_residue(quote, name):
        ctx.bump("chart_fragment")
        observe_info(
            "groups", "chart_fragment_dropped",
            note="expected: a unit quoted only as its name plus dot leaders (a chart or table of "
            "symbols) is not a narrative mention, so no group was made; the unit is made from a "
            "narrative mention of it", group=name[:60], sub_event_id=seid, event_id=ctx.event_id,
        )  # fmt: skip
        return False
    kind = classify_name(name, quote)
    if kind and seid in ctx.se_by_id:
        return _not_a_group(kind, obj, seid, ctx)
    if kind is None and gn.place_verdict(name) == "uncertain":
        ctx.bump("place_uncertain")
        obj["triage_flags"] = [flag("place", "place_word_uncertain", name, quote)]
    _commander(obj, seid, ctx)
    _parent(obj, seid, ctx)
    return True


def _not_a_group(kind: str, obj: Dict[str, Any], seid: str, ctx: Ctx) -> bool:
    name = _name_of(obj)
    if kind == "operation":
        ctx.bump("operation")
        saved = record_operation(name, seid, obj, ctx)
        observe_info(
            "groups", "operation_not_a_group",
            note="expected: an operation is not a group, so none was created; its name and quote "
            f"are kept in {OPERATIONS_REVIEW} for feat/operations"
            + ("" if saved else " (the write FAILED: see the operations_review_failed alert)"),
            group=name[:60], sub_event_id=seid, event_id=ctx.event_id,
        )  # fmt: skip
        return False
    routed = (
        route_place(obj, seid, ctx) if kind == "place" else route_title(obj, seid, ctx)
    )
    if routed:
        ctx.bump(kind)
        return False
    ctx.bump(f"{kind}_kept")
    obj["triage_flags"] = [
        flag(kind, f"{kind}_word_not_routed", quote=obj.get("original_text"))
    ]
    observe_warn(
        "groups", f"{kind}_not_routed", group=name[:60], sub_event_id=seid,
        note=f"this {kind} was filed as a group and could not be written as one: it is kept "
        "as a group with a triage flag; see the write alert above, fix it, re-run Phase 2 "
        "people_groups for the book",
    )  # fmt: skip
    return True


# ---- an operation ------------------------------------------------------------------------------------

OPERATIONS_REVIEW = "review/operations.jsonl"
_OPERATIONS_LOCK = threading.Lock()


def record_operation(name: str, seid: str, obj: Dict[str, Any], ctx: Ctx) -> bool:
    """Keep a durable pointer to an operation filed as a group (one line per sub-event and name in
    ``<output>/review/operations.jsonl``: name, quote, ids), so nothing is lost before the
    operation entity (feat/operations) reads it. True when written (or already there).
    """
    path = ctx.out / OPERATIONS_REVIEW
    entry = {
        "name": name[:120],
        "sub_event_id": seid,
        "event_id": ctx.event_id,
        "book": ctx.meta.get("book", ""),
        "original_text": str(obj.get("original_text") or "")[:600],
        "context": str(obj.get("context") or "")[:300] or None,
        "basis": "operation_code_name",
        "detected_at": utc_today_iso(),
    }
    key = (entry["sub_event_id"], fold(name))
    try:
        with _OPERATIONS_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file():
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        old = json.loads(line)
                    except ValueError:
                        continue
                    if (old.get("sub_event_id"), fold(str(old.get("name")))) == key:
                        return True
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except OSError as e:
        observe_warn(
            "groups", "operations_review_failed", group=name[:60], sub_event_id=seid,
            err=f"{type(e).__name__}: {e}"[:120],
            note=f"the operation pointer could not be written to {path}: check the disk / "
            "permissions of the output directory, then re-run Phase 2 people_groups for the book "
            "(the cached answer is reused, so this costs no Grok request)",
        )  # fmt: skip
        return False


# ---- a place ---------------------------------------------------------------------------------------

_UNIT_IN_TEXT = re.compile(
    r"\b((?:\d+(?:st|nd|rd|th|d)|First|Second|Third|Fourth|Fifth|Sixth|Seventh|Eighth|Ninth|"
    r"Tenth|[IVXL]+)\s+(?:[A-Z][\w-]+\s+){0,3}?(?:Regiment|Battalion|Division|Brigade)"
    r"|(?:[A-Z][a-z]+\s+)?(?:Regiment|Battalion)\s+\d+)\b"
)


def defending_units(quote: str, groups_dir: Path) -> List[Dict[str, Any]]:
    """The units a quote names, each with its GroupID when ONE stored group fits: ``[{"GroupID",
    "group_name", "basis", "original_text"}]`` (the GroupID absent when none or several do).
    """
    from src.extraction.group_resolver import (
        build_group_unitkey_index,
        resolve_group_id,
    )

    names = list(dict.fromkeys(m.group(1) for m in _UNIT_IN_TEXT.finditer(quote or "")))
    if not names:
        return []
    index = build_group_unitkey_index(groups_dir)
    out = []
    for n in names:
        gid = resolve_group_id(n, index)
        out.append(
            {"GroupID": gid, "group_name": n, "original_text": quote,
             "basis": "named_in_quote" if gid else "named_in_quote_unlinked"}
        )  # fmt: skip
    return out


def _mark_place(
    rec: Dict[str, Any], origin: Dict[str, Any], units: List[Dict[str, Any]]
) -> Dict[str, Any]:
    if not rec.get("origin"):
        rec["origin"] = origin
    have = list(rec.get("defended_by") or [])
    seen = {(d.get("GroupID"), d.get("group_name")) for d in have}
    have += [u for u in units if (u.get("GroupID"), u.get("group_name")) not in seen]
    if have:
        rec["defended_by"] = have
    return rec


def route_place(obj: Dict[str, Any], seid: str, ctx: Ctx) -> bool:
    """Write the group as a place (fortification) with its mention and defender. False (alerted
    by the writers) when it could not be written."""
    from src.enrichment.enrich_write import update_enriched
    from src.extraction.places import _add_event_mention, _find_or_create_place

    name = _name_of(obj)
    places_dir = ctx.out / "places"
    places_dir.mkdir(parents=True, exist_ok=True)
    m = ctx.mention(obj, seid)
    try:
        pf = _find_or_create_place(
            name, {"geography_type": "fortification"}, places_dir, {}
        )
        _add_event_mention(
            pf, {"role_in_event": obj.get("context"), "original_text": m["original_text"]},
            m["Event_Name"], m["EventID"], m["Sub_event_Name"], seid, m["book"], m["author"], m["series"],
        )  # fmt: skip
        units = defending_units(m["original_text"], ctx.out / "people_groups")
        origin = {"entity": "people_groups", "group_name": name, "basis": "place_word_in_name",
                  "created_at": utc_today_iso()}  # fmt: skip
        ok = bool(
            update_enriched(pf, "places", lambda r: _mark_place(r, origin, units))
        )
    except Exception as e:  # noqa: BLE001 - the group is kept (flagged), never lost
        observe_warn("groups", "place_route_failed", group=name[:60], err=f"{type(e).__name__}: {e}"[:120],
                     note="the place could not be written; the group is kept with a triage flag")  # fmt: skip
        return False
    observe(
        "groups",
        "moved_to_places",
        status="ok",
        group=name[:60],
        sub_event_id=seid,
        defended_by=len(units),
    )
    return ok


# ---- a title ---------------------------------------------------------------------------------------


def route_title(obj: Dict[str, Any], seid: str, ctx: Ctx) -> bool:
    """Make the title a person: the named holder's mention, else an unknown_person record."""
    name = _name_of(obj)
    side = ti.side_of(
        obj.get("country") or obj.get("country_of_origin") or obj.get("nationality"),
        obj.get("alliance_membership"),
    )
    m = ctx.mention(obj, seid)
    holder = ti.resolve_title(
        name, side, [seid], {seid: ctx.text(seid)}, ctx.people(), ctx.grok_client, ctx.meta, m["original_text"]
    )  # fmt: skip
    pm = ti.title_mention(m, name, holder)
    try:
        if holder.person and holder.person.path:
            ok = ti.add_mentions_to_person(holder.person.path, [pm])
        else:
            ok = save_unknown_person(name, side, holder, [pm], ctx)
    except Exception as e:  # noqa: BLE001 - the group is kept (flagged), never lost
        observe_warn("groups", "title_route_failed", group=name[:60], err=f"{type(e).__name__}: {e}"[:120],
                     note="the person could not be written; the group is kept with a triage flag")  # fmt: skip
        return False
    observe(
        "groups",
        "moved_to_people",
        status="ok",
        title=name[:60],
        basis=holder.basis,
        sub_event_id=seid,
    )
    return ok


def save_unknown_person(
    title: str,
    side: Optional[str],
    holder: ti.Holder,
    mentions: List[Dict[str, Any]],
    ctx: Ctx,
) -> bool:
    """The people record of a title nobody was named for (one per title, side, book and command; a
    second sub-event adds its mention)."""
    from src.extraction.people import _name_to_filename, _save_person_file
    from src.utils.file_lock import locked_json
    from src.utils.ids import new_ulid
    from src.utils.text_utils import require_name_key

    people_dir = ctx.out / "people"
    people_dir.mkdir(parents=True, exist_ok=True)
    heads = ti.heads_group_of(title, ctx.group_names())
    # the key is the post in ONE book and the command it heads (the linked group, else the words
    # after the post): two books' unresolved "Chief of Staff" are two people records
    command = (heads or {}).get("GroupID") or gn.title_command_name(title) or ""
    key = require_name_key(
        f"{title} {side or ''} {ctx.meta.get('book', '')} {command}".strip(),
        "people",
        "person",
    )
    if not key:
        return False
    with locked_json(people_dir / "index.json") as (index, save_index):
        have = index.get(key)
        if have and (people_dir / have).exists():
            return ti.add_mentions_to_person(people_dir / have, mentions)
        pid = new_ulid()
        rec = ti.unknown_person_record(pid, title, side, holder, heads, mentions)
        filename = _name_to_filename(f"{title} {side or ''}".strip(), pid)
        if not _save_person_file(people_dir / filename, rec):
            return False
        index[key] = filename
        return bool(save_index(index))


# ---- a force named after its commander; a parent ------------------------------------------------


def _book_of(rec: Dict[str, Any]) -> Optional[str]:
    """The book of the record's first mention that names one."""
    return next(
        (
            m["book"]
            for m in rec.get("event_mentions") or []
            if isinstance(m, dict) and m.get("book")
        ),
        None,
    )


def link_commander(
    rec: Dict[str, Any], seids: List[str], index: PersonIndex
) -> Optional[Dict[str, Any]]:
    """The ``commander`` object for a force named after its commander, from the people records
    (rank + surname, one person only), else None."""
    cf = gn.parse_commander_force(rec.get("group_name") or rec.get("name"))
    if not cf:
        return None
    person, basis = index.resolve(
        cf["surname"], cf["rank"], cf["given"], seids, _book_of(rec)
    )
    if person is None:
        return None
    quote = next(
        (m.get("original_text") for m in rec.get("event_mentions") or [] if isinstance(m, dict) and m.get("original_text")),
        None,
    )  # fmt: skip
    return {
        "PersonID": person.person_id,
        "name": person.name,
        "rank": cf["rank"],
        "basis": basis,
        "original_text": quote,
    }


def _commander(obj: Dict[str, Any], seid: str, ctx: Ctx) -> None:
    cf = gn.parse_commander_force(_name_of(obj))
    if not cf:
        return
    ctx.bump("commander_force")
    found = link_commander(
        {"group_name": _name_of(obj), "event_mentions": [
            {"original_text": obj.get("original_text"), "book": ctx.meta.get("book")}]},
        [seid], ctx.people(),
    )  # fmt: skip
    if found:
        obj["commander"] = found
        obj["organization_lifecycle"] = (
            "ephemeral"  # only once the commander is a person
        )
        ctx.bump("commander_linked")
    else:
        observe_info(
            "groups",
            "commander_not_linked",
            group=_name_of(obj)[:60],
            note="no single people record fits yet; the link pass retries",
        )


def _parent(obj: Dict[str, Any], seid: str, ctx: Ctx) -> None:
    """The parent the model named, kept only with a quote that is in the sub-event's text."""
    parent, quote = obj.pop("parent", None), obj.pop("parent_quote", None)
    if not (isinstance(parent, str) and parent.strip()):
        return
    if not ti._quote_in(quote, ctx.text(seid)):
        observe_warn_counted(
            "groups", "parent_quote_not_in_text", key=(_name_of(obj)[:40],),
            note="the model named a parent unit without quoting words that are in the text, so "
            "it was not stored; the link pass looks for the parent in the sub-event",
            group=_name_of(obj)[:60], sub_event_id=seid,
        )  # fmt: skip
        return
    obj["parent_organization"] = parent.strip()
    obj["parent_group"] = {
        "GroupID": None, "group_name": parent.strip(), "basis": "named_in_text",
        "original_text": quote, "Sub_eventID": seid,
    }  # fmt: skip
    ctx.bump("parent_named")
