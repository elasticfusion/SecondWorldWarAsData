"""Deterministic repair of the stored people_groups / people records (owner 2026-12-16,
people_groups review; no Grok). The producers are fixed first (``group_triage`` at extraction, the
prompts); these passes bring records already stored in line where that is cheap and safe, and
FLAG the rest for the Grok re-run. Idempotent; every write goes through the schema guard
(``persist_delta``); one bad record is alerted and skipped.

Groups:

* names: a line-break hyphen closed up ("COM-MANDING" -> "COMMANDING"), in the name, common name
  and aliases, and in the index (the FILE is not renamed);
* flags (``triage_flags``, never a deletion): a record that is only chart residue, an operation, a
  fortified place, a title. A title is resolved when ONE person of its own sub-event holds that
  post (``title_identity.by_role``): the person's mention gains the title and its basis;
* a force named after its commander: ``organization_lifecycle`` "ephemeral" and the ``commander``
  (rank + surname, one people record only, ``person_match``);
* a company / battery / platoon without a parent: the ONE battalion or regiment of the right side
  its sub-event names (``parent_group`` with the basis and the words);
* wrong pages: a ``grokipedia_url`` / ``wikipedia_url`` whose title is none of the group's names
  (``group_page_match``) is cleared and recorded in ``rejected_pages``; its images and the
  ``wikipedia_checked_at`` stamp go too, so the next Phase 3 looks again.

People: ``full_name`` from the page title of a recorded source (``biography_sources``), and the
command an unknown-person title heads.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.extraction import group_names as gn
from src.extraction import group_triage as gt
from src.extraction import title_identity as ti
from src.extraction.person_match import PersonIndex
from src.utils.observe import observe, observe_info, observe_warn

_COUNTS = (
    "records",
    "names_fixed",
    "chart_fragment_flagged",
    "operation_flagged",
    "place_flagged",
    "place_uncertain",
    "title_flagged",
    "title_resolved",
    "commander_forces",
    "commander_linked",
    "parent_linked",
    "parent_conflict",
    "pages_cleared",
    "pages_related",
    "full_names_set",
    "full_name_candidates",
    "heads_group_linked",
    "record_failed",
    "write_failed",
)
_SAMPLE = 8
_SMALL = {"company", "battery", "platoon", "squad", "troop", "detachment"}
_PARENT = {"battalion", "regiment"}
_SMALL_NAME = re.compile(
    r"^(?:\w+\s+)?(company|battery|troop|platoon)\s+[A-Z0-9]{1,3}\b", re.I
)


class Report:
    """Counts and a few examples of each, for the log and the dry run."""

    def __init__(self) -> None:
        self.counts: Dict[str, int] = {k: 0 for k in _COUNTS}
        self.examples: Dict[str, List[Any]] = {}

    def add(self, key: str, example: Any = None) -> None:
        self.counts[key] += 1
        if example is not None:
            self.examples.setdefault(key, []).append(example)


# ---- helpers -------------------------------------------------------------------------------------


def _hierarchy(rec: Dict[str, Any]) -> str:
    h = rec.get("military_hierarchy")
    if isinstance(h, str):
        return h.lower()
    if isinstance(h, list):
        return " ".join(str(x).lower() for x in h)
    if isinstance(h, dict):
        return " ".join(str(v).lower() for v in h.values())
    return ""


def _name(rec: Dict[str, Any]) -> str:
    return str(rec.get("group_name") or rec.get("name") or "")


def _sub_events(rec: Dict[str, Any]) -> List[str]:
    return sorted(
        {
            m["Sub_eventID"]
            for m in rec.get("event_mentions") or []
            if isinstance(m, dict) and isinstance(m.get("Sub_eventID"), str)
        }
    )


def _has_flag(rec: Dict[str, Any], kind: str) -> bool:
    return any(
        isinstance(f, dict) and f.get("kind") == kind
        for f in rec.get("triage_flags") or []
    )


def _add_flag(rec: Dict[str, Any], f: Dict[str, Any]) -> None:
    rec["triage_flags"] = [*(rec.get("triage_flags") or []), f]


_load = gt.load_records


def sub_event_texts(out: Path, book: Optional[str]) -> Dict[str, str]:
    """``{Sub-eventID: its paragraphs}`` of the local event files."""
    from src.extraction.sub_event_links import _event_files
    from src.utils.entity_records import load_record

    texts: Dict[str, str] = {}
    for ef in _event_files(Path(out), book):
        data = load_record(ef, "group_repairs")
        event = data.get("Event") if isinstance(data, dict) else None
        for se in (event or {}).get("Sub-events") or []:
            if isinstance(se, dict) and se.get("Sub-eventID"):
                texts[str(se["Sub-eventID"])] = gt.sub_event_text(se)
    return texts


# ---- the passes on one group ---------------------------------------------------------------------


def fix_names(rec: Dict[str, Any], vocab: Set[str], rep: Report) -> Optional[str]:
    """Close up line-break hyphens in the record's names; the old name when one changed."""
    old = _name(rec)
    changed = gt.clean_names(rec, vocab)
    aliases = rec.get("aliases")
    if isinstance(aliases, list):
        new = [
            gn.rejoin_linebreak_hyphens(a, vocab) if isinstance(a, str) else a
            for a in aliases
        ]
        if new != aliases:
            rec["aliases"] = list(dict.fromkeys(new))
            changed = True
    if not changed:
        return None
    rep.add("names_fixed", f"{old} -> {_name(rec)}")
    return old


def _mentions(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [m for m in rec.get("event_mentions") or [] if isinstance(m, dict)]


def _flag_chart_fragment(rec: Dict[str, Any], rep: Report) -> None:
    name, mentions = _name(rec), _mentions(rec)
    residue = [m for m in mentions if gn.is_chart_residue(m.get("original_text"), name)]
    if not residue or len(residue) != len(mentions) or _has_flag(rec, "chart_fragment"):
        return  # one narrative mention makes the unit real: flagged only when ALL are residue
    detail = f"{len(residue)} of {len(mentions)} mentions"
    quote = residue[0].get("original_text")
    _add_flag(rec, gt.flag("chart_fragment", "name_plus_dot_leaders", detail, quote))
    rep.add("chart_fragment_flagged", f"{name} ({len(residue)}/{len(mentions)})")


def _flag_title(rec: Dict[str, Any], ctx: "RepairCtx", rep: Report, quote: Any) -> None:
    name = _name(rec)
    holder = _stored_title_holder(rec, ctx)
    ids = {"PersonID": holder.person.person_id} if holder.person else {}
    _add_flag(rec, gt.flag("title", holder.basis, name, quote, **ids))
    rep.add("title_flagged", name)
    if holder.person:
        rep.add("title_resolved", f"{name} -> {holder.person.name}")


def _recheck_title(
    rec: Dict[str, Any], ctx: "RepairCtx", rep: Report, quote: Any
) -> None:
    """A title flagged ``unresolved`` is looked at again (a person recorded since may hold the
    post); the flag is replaced by the resolved one. A resolved flag is left."""
    flags = rec.get("triage_flags") or []
    old = next(
        (f for f in flags if isinstance(f, dict) and f.get("kind") == "title"), None
    )
    if not old or old.get("basis") != ti.UNRESOLVED:
        return
    holder = _stored_title_holder(rec, ctx)
    if not holder.person:
        return
    new = gt.flag(
        "title", holder.basis, _name(rec), quote, PersonID=holder.person.person_id
    )
    rec["triage_flags"] = [new if f is old else f for f in flags]
    rep.add("title_resolved", f"{_name(rec)} -> {holder.person.name} (re-checked)")


def flag_not_a_group(rec: Dict[str, Any], ctx: "RepairCtx", rep: Report) -> None:
    """The chart-residue / operation / place / title flags (never a deletion)."""
    _flag_chart_fragment(rec, rep)
    name = _name(rec)
    quotes = [m["original_text"] for m in _mentions(rec) if m.get("original_text")]
    kind = gt.classify_name(name, quotes)
    quote = quotes[0] if quotes else None
    if kind is None:
        _flag_uncertain_place(rec, rep, quote)
    elif kind == "title" and _has_flag(rec, "title"):
        _recheck_title(
            rec, ctx, rep, quote
        )  # an unresolved flag does not stop a new look
    elif _has_flag(rec, kind):
        return
    elif kind == "title":
        _flag_title(rec, ctx, rep, quote)
    else:
        _add_flag(rec, gt.flag(kind, f"{kind}_word_in_name", name, quote))
        rep.add(f"{kind}_flagged", name)


def _flag_uncertain_place(rec: Dict[str, Any], rep: Report, quote: Any) -> None:
    """A place word with other words that are neither unit nor proper noun: the group is kept and
    flagged for a look (never dropped on a doubt)."""
    name = _name(rec)
    if gn.place_verdict(name) == "uncertain" and not _has_flag(rec, "place"):
        _add_flag(rec, gt.flag("place", "place_word_uncertain", name, quote))
        rep.add("place_uncertain", name)


def _stored_title_holder(rec: Dict[str, Any], ctx: "RepairCtx") -> ti.Holder:
    """(a) only (no Grok here): the person of the title's own sub-event who holds that post; the
    person's mention gains the title and its basis."""
    name = _name(rec)
    side = ti.side_of(
        rec.get("country_of_origin") or rec.get("nationality"),
        rec.get("alliance_membership"),
    )
    holder = ti.resolve_title(name, side, _sub_events(rec), {}, ctx.people)
    if holder.person and holder.person.path:
        mentions = [
            ti.title_mention(m, name, holder)
            for m in rec.get("event_mentions") or []
            if isinstance(m, dict) and m.get("Sub_eventID") in holder.person.sub_events
        ]
        if mentions and not ti.add_mentions_to_person(holder.person.path, mentions):
            ctx.write_failed += 1
    return holder


def link_commander_force(rec: Dict[str, Any], ctx: "RepairCtx", rep: Report) -> None:
    """A force named after its commander: ephemeral, with the commander's PersonID."""
    cf = gn.parse_commander_force(_name(rec))
    if not cf:
        return
    if not rec.get("commander"):
        found = gt.link_commander(rec, _sub_events(rec), ctx.people)
        if not found:
            return  # no person resolved: not marked ephemeral on the name alone
        rec["commander"] = found
        rep.add(
            "commander_linked", f"{_name(rec)} -> {found['name']} ({found['basis']})"
        )
    if rec.get("organization_lifecycle") != "ephemeral":
        rec["organization_lifecycle"] = "ephemeral"
        rep.add("commander_forces", _name(rec))


def _is_small(rec: Dict[str, Any]) -> bool:
    return bool(_SMALL & set(_hierarchy(rec).split())) or bool(
        _SMALL_NAME.match(_name(rec))
    )


def _is_parent_level(rec: Dict[str, Any]) -> bool:
    return bool(_PARENT & set(_hierarchy(rec).replace("_", " ").split())) or bool(
        re.search(r"\b(battalion|regiment)\b", _name(rec), re.I)
    )


def _side(rec: Dict[str, Any]) -> Optional[str]:
    return ti.side_of(
        rec.get("country_of_origin") or rec.get("nationality"),
        rec.get("alliance_membership"),
    )


def _parent_picks(
    rec: Dict[str, Any], ctx: "RepairCtx"
) -> Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]]:
    """``{parent GroupID: (parent, the child's mention)}`` over the child's sub-events that name
    exactly one battalion / regiment of the child's side."""
    side = _side(rec)
    picks: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for m in _mentions(rec):
        cands = {
            p["GroupID"]: p
            for p in ctx.parents_by_se.get(str(m.get("Sub_eventID")), [])
            if p["GroupID"] != rec.get("GroupID")
            and (not side or not p["side"] or p["side"] == side)
        }
        if len(cands) == 1:
            only = next(iter(cands.values()))
            picks.setdefault(only["GroupID"], (only, m))
    return picks


def link_parent(rec: Dict[str, Any], ctx: "RepairCtx", rep: Report) -> None:
    """A company-level group with no parent: the ONE battalion / regiment of the right side that
    its sub-event names. Sub-events that name none or several say nothing; two sub-events that
    name different ones (one record standing for several companies) are a conflict, alerted.
    """
    if rec.get("parent_group") or rec.get("parent_organization") or not _is_small(rec):
        return
    picks = _parent_picks(rec, ctx)
    if len(picks) > 1:
        rep.add("parent_conflict", _name(rec))
    if len(picks) != 1:
        return
    parent, m = next(iter(picks.values()))
    rec["parent_organization"] = parent["name"]
    rec["parent_group"] = {
        "GroupID": parent["GroupID"],
        "group_name": parent["name"],
        "basis": "only_battalion_or_regiment_of_sub_event",
        "original_text": m.get("original_text"),
        "Sub_eventID": m.get("Sub_eventID"),
    }
    rep.add("parent_linked", f"{_name(rec)} -> {parent['name']}")


def _drop_wikipedia_extras(rec: Dict[str, Any], url: str) -> None:
    """What came from the cleared Wikipedia page: its extract and its images."""
    rec.pop("wikipedia_extract", None)
    rec.pop("wikipedia_redirected_from", None)
    images = rec.get("images") or []
    kept = [
        i
        for i in images
        if not (isinstance(i, dict) and i.get("source_page_url") == url)
    ]
    if len(kept) != len(images):
        rec["images"] = kept or None


def _clear_page(rec: Dict[str, Any], key: str, source: str, rep: Report) -> bool:
    """Clear one page url of the record when it is not the group's; True when cleared."""
    from src.enrichment import group_page_match as gpm

    url = rec.get(key)
    if not isinstance(url, str) or not url:
        return False
    extract = rec.get("wikipedia_extract") if source == "wikipedia" else None
    redirects = rec.get("wikipedia_redirected_from") if source == "wikipedia" else None
    ok, reason = gpm.check_page(rec, url, extract, redirects)
    if ok:
        return False
    gpm.reject_page(rec, url, source, reason)
    rec.pop(key, None)
    if source == "wikipedia":
        _drop_wikipedia_extras(rec, url)
    rep.add(
        "pages_related" if reason.startswith("related_") else "pages_cleared",
        f"{_name(rec)}: {source} {url} ({reason})",
    )
    return True


def clear_wrong_pages(rec: Dict[str, Any], rep: Report) -> None:
    """Clear a Grokipedia / Wikipedia page whose title is none of the group's names (and what came
    from it); record it in ``rejected_pages``; clear ``wikipedia_checked_at`` so Phase 3 asks again.
    """
    cleared = [
        _clear_page(rec, "grokipedia_url", "grokipedia", rep),
        _clear_page(rec, "wikipedia_url", "wikipedia", rep),
    ]
    if any(cleared):
        rec.pop("wikipedia_checked_at", None)


def _parent_level_index(groups) -> Dict[str, List[Dict[str, Any]]]:
    """``{Sub-eventID: [the battalions / regiments it mentions]}``."""
    by_se: Dict[str, List[Dict[str, Any]]] = {}
    for _f, g in groups:
        if (
            isinstance(g.get("GroupID"), str)
            and _is_parent_level(g)
            and not _is_small(g)
        ):
            entry = {"GroupID": g["GroupID"], "name": _name(g), "side": _side(g)}
            for se in _sub_events(g):
                by_se.setdefault(se, []).append(entry)
    return by_se


def _corpus_vocab(groups, texts: Dict[str, str]) -> Set[str]:
    quotes = [
        str(m.get("original_text") or "") for _f, g in groups for m in _mentions(g)
    ]
    return gn.text_vocab(
        " ".join(texts.values()),
        " ".join(_name(g) for _f, g in groups),
        " ".join(quotes),
    )


class RepairCtx:
    """The corpus the passes read."""

    def __init__(
        self, out: Path, book: Optional[str], groups: List[Tuple[Path, Dict[str, Any]]]
    ):
        self.out = out
        self.people = PersonIndex.load(out / "people")
        self.write_failed = 0
        self.vocab = _corpus_vocab(groups, sub_event_texts(out, book))
        self.parents_by_se = _parent_level_index(groups)


def _repair_group(
    path: Path, rec: Dict[str, Any], ctx: RepairCtx, rep: Report
) -> Optional[str]:
    """The passes on one record; the old name when it was renamed (for the index)."""
    before = copy.deepcopy(rec)
    old = fix_names(rec, ctx.vocab, rep)
    flag_not_a_group(rec, ctx, rep)
    link_commander_force(rec, ctx, rep)
    link_parent(rec, ctx, rep)
    clear_wrong_pages(rec, rep)
    if rec != before:
        from src.utils.record_delta import persist_delta

        if not persist_delta(
            path, before, rec, "group_repairs", entity="people_groups"
        ):
            rep.add("write_failed", path.name)
            return None
    return old


def _reindex(groups_dir: Path, renamed: Dict[str, Tuple[str, str]]) -> None:
    """Re-key the index entries of renamed groups: ``{filename: (old name, new name)}``."""
    from src.utils.file_lock import locked_json
    from src.utils.text_utils import normalize_name

    index_file = groups_dir / "index.json"
    if not renamed or not index_file.is_file():
        return
    with locked_json(index_file) as (index, save):
        changed = False
        for filename, (old, new) in renamed.items():
            ok, nk = normalize_name(old), normalize_name(new)
            if index.get(ok) == filename and ok != nk and nk not in index:
                index.pop(ok)
                index[nk] = filename
                changed = True
        if changed:
            save(index)


def repair_groups(out: Path, book: Optional[str] = None) -> Report:
    """Run the group passes over ``out/people_groups``."""
    out = Path(out)
    rep = Report()
    groups_dir = out / "people_groups"
    groups = _load(groups_dir, "group_repairs")
    rep.counts["records"] = len(groups)
    if not groups:
        return rep
    ctx = RepairCtx(out, book, groups)
    renamed: Dict[str, Tuple[str, str]] = {}
    for path, rec in groups:
        try:
            old = _repair_group(path, rec, ctx, rep)
        except Exception as e:  # noqa: BLE001 - one bad record must not stop the others
            rep.add("record_failed", f"{path.name}:{type(e).__name__}")
            continue
        if old:
            renamed[path.name] = (old, _name(rec))
    rep.counts["write_failed"] += ctx.write_failed
    _reindex(groups_dir, renamed)
    if ctx.people.why:
        observe_info(
            "group_repairs",
            "person_not_matched",
            note="expected: a commander surname that fits no ONE person in context (sub-event, or "
            "book + rank) is left unlinked; the counts say why",
            **ctx.people.why,
        )
    return rep


# ---- people ----------------------------------------------------------------------------------------


def _repair_person(
    rec: Dict[str, Any], before: Dict[str, Any], names: Dict[str, Any], rep: Report
) -> None:
    """The passes on one people record: the full name (or its candidate), the command a title
    heads."""
    from src.extraction import biography_sources as bs

    if bs.apply_full_name(rec):
        if rec.get("full_name") and not before.get("full_name"):
            rep.add("full_names_set", f"{before.get('name')} -> {rec.get('full_name')}")
        else:
            cand = (rec.get("full_name_candidate") or {}).get("full_name")
            rep.add("full_name_candidates", f"{before.get('name')} ? {cand}")
    if rec.get("identity") == "unknown_person" and not rec.get("heads_group"):
        heads = ti.heads_group_of(str(rec.get("title") or ""), names)
        if heads:
            rec["heads_group"] = heads
            rep.add(
                "heads_group_linked", f"{rec.get('title')} -> {heads['group_name']}"
            )


def repair_people(out: Path) -> Report:
    """``full_name`` from the recorded sources' page titles (a single-source name for a book name
    without a given name is only ``full_name_candidate``); the command an unknown-person title
    heads. ``name`` and the file name are never changed."""
    from src.utils.record_delta import persist_delta

    out = Path(out)
    rep = Report()
    names = gt.group_name_map(out / "people_groups")
    for path, rec in _load(out / "people", "people_repairs"):
        rep.counts["records"] += 1
        before = copy.deepcopy(rec)
        try:
            _repair_person(rec, before, names, rep)
            if rec != before and not persist_delta(
                path, before, rec, "people_repairs", entity="people"
            ):
                rep.add("write_failed", path.name)
        except Exception as e:  # noqa: BLE001 - one bad record must not stop the others
            rep.add("record_failed", f"{path.name}:{type(e).__name__}")
    return rep


_ALERTS = {
    "parent_conflict": "company-level groups whose sub-events name different battalions: one "
    "record stands for several companies; split them in the Dedup Review UI or re-run Phase 2 "
    "people_groups (the prompt asks for the parent chain)",
    "record_failed": "records the repair could not handle (malformed fields): fix them (see the "
    "sample) and re-run Phase 3",
    "write_failed": "records were not written (see the write_json update_refused lines): fix the "
    "cause and re-run Phase 3",
    "operation_flagged": "expected: operations filed as groups stay flagged (triage_flags, with "
    "the quote) until the operation entity exists (feat/operations); nothing to do now",
    "place_flagged": "fortified places filed as groups: re-run Phase 2 people_groups so they are "
    "filed as places with their defending unit",
    "title_flagged": "titles filed as groups (a title is a person): re-run Phase 2 people_groups "
    "so each becomes its holder's mention or an unknown person",
}


_INFO_KEYS = frozenset(
    {"operation_flagged"}
)  # expected, informational: never a warning


def report(rep: Report, scope: str, book: Optional[str]) -> None:
    """The OBSERV summary and one actionable warning per kind left for a re-run."""
    fields: Dict[str, Any] = dict(rep.counts)
    observe(scope, "repaired", status="ok", book=book or "", **fields)
    for key, note in _ALERTS.items():
        if rep.counts.get(key):
            sample = " | ".join(str(x) for x in rep.examples.get(key, [])[:_SAMPLE])
            say = observe_info if key in _INFO_KEYS else observe_warn
            say(scope, key, count=rep.counts[key], sample=sample[:300], note=note)


def repair_all(out: Path, book: Optional[str] = None) -> Dict[str, int]:
    """The people_groups and people passes (the link-pass step). Returns the merged counts."""
    g = repair_groups(out, book)
    report(g, "group_repairs", book)
    p = repair_people(out)
    report(p, "people_repairs", book)
    return {**g.counts, **{k: v for k, v in p.counts.items() if k != "records"}}
