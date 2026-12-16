"""Deterministic repair of the stored equipment records (owner 2026-12-16, equipment review; no Grok).

Reading ``output/equipment`` against its requirements found, among 678 records and 2,582 mentions:

* mentions whose quote never names the item (attached from the surrounding text): each is
  FLAGGED (``attribution: "context"``), never removed;
* AMMUNITION kept as an item of its own ("105-mm. high explosive", "88-mm. shells"): ammunition is
  a component of the weapon designed to fire it, so its mentions are marked ``component:
  "ammunition"`` and, when ONE weapon of that caliber and origin exists, merged into it (the
  dedup merge: backup, mentions unioned, references repointed, merge pointer kept);
* a CAPACITY phrase kept as an item ("40-ton tank", from "an LCT designed to carry three 40-ton
  tanks"): when every mention is already a mention of another record (the LCT), merged into it;
* a GENERIC class word ("artillery", "mines") holding the mentions of several nations under one
  record and one country: split by the OPERATOR each mention states ("German artillery",
  "American artillery"); the record has no design origin.

Idempotent; every write goes through the schema guard. The link pass that follows re-derives each
sub-event's equipment list from the records' mentions, so a split or a merge needs no other repair.
"""

from __future__ import annotations

import copy
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.extraction import equipment_naming as naming
from src.utils.observe import observe

logger = logging.getLogger(__name__)

_SKIP = {
    "index.json",
    "duplicate_report.json",
    "not_duplicates.json",
    ".processed_events.json",
}
_COUNTS = (
    "records",
    "attribution_flagged",
    "ammunition_marked",
    "ammunition_merged",
    "ammunition_unplaced",
    "capacity_merged",
    "generic_split",
    "split_records_made",
    "write_failed",
)
# a capacity phrase names what a craft CARRIES ("40-ton tanks"); a "2.5-ton truck" is a real item
_CAPACITY = re.compile(r"^\d[\d.,]{0,6}[- ]ton (?:tanks?|vehicles?)$", re.IGNORECASE)
_STOP = frozenset({"the", "and", "gun", "guns", "mm", "tank", "tanks"})

Record = Tuple[Path, Dict[str, Any]]


def _load(directory: Path) -> Dict[str, Record]:
    """{EquipmentID: (path, record)} of the stored equipment records."""
    from src.utils.entity_records import load_record

    out: Dict[str, Record] = {}
    for f in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        if f.name in _SKIP or f.is_symlink():
            continue  # a symlink could send a write outside the directory
        rec = load_record(f, "equipment_repairs")
        if isinstance(rec, dict) and rec.get("EquipmentID"):
            out[rec["EquipmentID"]] = (f, rec)
    return out


def _write(path: Path, rec: Dict[str, Any], counts: Dict[str, int]) -> bool:
    from src.utils.file_lock import write_json_with_lock

    ok = write_json_with_lock(path, rec, entity="equipment")
    if not ok:
        counts["write_failed"] += 1
    return bool(ok)


def _mentions(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [m for m in rec.get("event_mentions") or [] if isinstance(m, dict)]


# ---- 1. attribution -------------------------------------------------------------------------------


def _name_tokens(rec: Dict[str, Any]) -> set:
    names = [
        rec.get("common_name"),
        rec.get("technical_identifier"),
        rec.get("canonical_name"),
    ]
    names += list(rec.get("alternate_names") or [])
    tokens = set()
    for n in names:
        for t in re.findall(r"[a-z0-9]+", str(n or "").lower()):
            if t in _STOP or naming.owner_word(t):
                continue  # a stop word, or only the owner ("German artillery" -> "artillery")
            if len(t) >= 3 or any(c.isdigit() for c in t):
                tokens.add(t)
    return tokens


def _stem(token: str) -> str:
    """The start of a word that its other forms share: five letters ("howit"), or a short word
    without its plural s ("mines" -> "mine", which "mined" and "minefield" start with).
    """
    return token[:5] if len(token) > 5 else (token.rstrip("s") or token)


def quote_names_item(rec: Dict[str, Any], mention: Dict[str, Any]) -> bool:
    """The mention's quote contains a word of the record's name (a number must be a whole number;
    a word matches when a word of the quote starts with its stem (``_stem``)). A record with no
    usable name word is not judged."""
    quote = str(mention.get("original_text") or "").lower()
    if mention.get("component_name"):
        quote += " " + str(mention["component_name"]).lower()
    tokens = _name_tokens(rec)
    if not tokens or not quote:
        return True
    for t in tokens:
        if t.isdigit():
            if re.search(rf"(?<!\d){t}(?!\d)", quote):
                return True
        elif re.search(rf"(?<![a-z]){re.escape(_stem(t))}", quote):
            return True  # a word starting with the stem: "mine" is not in "determined"
    return False


def flag_attribution(path: Path, rec: Dict[str, Any], counts: Dict[str, int]) -> None:
    changed = 0
    for m in _mentions(rec):
        if not m.get("attribution") and not quote_names_item(rec, m):
            m["attribution"] = "context"
            changed += 1
    if changed and _write(path, rec, counts):
        counts["attribution_flagged"] += changed


# ---- 2. ammunition is a component of its weapon ---------------------------------------------------


def _origin_ok(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    oa, ob = a.get("country_of_origin"), b.get("country_of_origin")
    return not (oa and ob and oa != ob)


def _weapons_for(ammo: Dict[str, Any], records: Dict[str, Record]) -> List[Record]:
    """The records of the weapon this ammunition fits: the same caliber and a compatible class
    (``same_type``), a compatible origin, not ammunition and not a two-item name."""
    name = ammo.get("common_name") or ""
    found = []
    for rid, (path, rec) in records.items():
        other = rec.get("common_name") or ""
        if rid == ammo.get("EquipmentID"):
            continue
        if naming.fits_ammunition(name, other) and _origin_ok(ammo, rec):
            found.append((path, rec))
    return found


def _one_weapon(weapons: List[Record]) -> Optional[Record]:
    """The weapon to take the ammunition: the only one, or - when several records are the SAME
    weapon (spelling duplicates of one caliber, class and origin, awaiting the dedup review) - the
    one with the most mentions. Weapons of different classes (towed / self-propelled) are
    ambiguous: None."""
    if not weapons or not _one_kind(weapons):
        return None
    return max(weapons, key=lambda w: len(_mentions(w[1])))


def _one_kind(weapons: List[Record]) -> bool:
    """One class (towed or self-propelled, one base) and one origin: the 75-mm shells that fit
    the American and the German 75-mm are not ours to place."""
    parsed = {naming.parse(r.get("common_name") or "") for _p, r in weapons}
    classes = {(p.base, p.self_propelled) for p in parsed}
    bases = {b for b, _sp in classes if b}
    origins = {r.get("country_of_origin") for _p, r in weapons}
    return (
        len({sp for _b, sp in classes}) == 1 and len(bases) <= 1 and len(origins) == 1
    )


def _mark_ammunition(
    path: Path, rec: Dict[str, Any], counts: Dict[str, int]
) -> Optional[bool]:
    """Mark every mention as ammunition. True = newly marked, False = already marked, None =
    the write was refused."""
    changed = False
    for m in _mentions(rec):
        if m.get("component") != "ammunition":
            m["component"] = "ammunition"
            m.setdefault("component_name", rec.get("common_name"))
            changed = True
    if not changed:
        return False
    if not _write(path, rec, counts):
        return None
    counts["ammunition_marked"] += len(_mentions(rec))
    return True


def _log_name(rec: Dict[str, Any]) -> str:
    """The record name with control characters made spaces: merge_generic logs it (a newline would
    forge a log line) and keys the index on it (so it is not shortened)."""
    raw = str(rec.get("common_name") or "")
    return "".join(c if c.isprintable() else " " for c in raw)


def _merge(directory: Path, primary: Record, secondary: Record) -> bool:
    """The dedup merge of ``secondary`` into ``primary`` (backup first, references repointed)."""
    from src.dedup.merge import merge_generic

    people = [
        {"filename": primary[0].name, "name": _log_name(primary[1])},
        {"filename": secondary[0].name, "name": _log_name(secondary[1])},
    ]
    return bool(merge_generic(directory, people, 0, id_field="EquipmentID"))


def ammunition_into_weapons(
    directory: Path, records: Dict[str, Record], counts: Dict[str, int]
) -> None:
    for rid, (path, rec) in list(records.items()):
        name = rec.get("common_name") or ""
        if not (naming.is_ammunition(name) and naming.bare_caliber(name)):
            continue
        if naming.is_conjunction(name):
            continue
        marked = _mark_ammunition(path, rec, counts)
        if marked is None:
            continue
        weapons = _weapons_for(rec, records)
        weapon = _one_weapon(weapons)
        if weapon is None:
            counts["ammunition_unplaced"] += 1
            if (
                marked
            ):  # said once, when first marked (a later run finds it already marked)
                _say_unplaced(rec, len(weapons))
            continue
        if _merge(directory, weapon, (path, rec)):
            counts["ammunition_merged"] += 1
            records.pop(rid, None)
            _reload(records, weapon)


def _say_unplaced(rec: Dict[str, Any], weapons: int) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "equipment_repairs",
        "ammunition_unplaced",
        key=("no_weapon" if not weapons else "several_weapons",),
        note="ammunition kept as its own record (its mentions are marked component: ammunition): "
        "no weapon of its caliber exists, or several of different classes or origins fit. "
        "Merge it into the right weapon in the dedup review UI, or leave it if none applies",
        equipment_id=str(rec.get("EquipmentID") or ""),
        name=str(rec.get("common_name") or "")[:60],
        weapons=weapons,
    )


def _reload(records: Dict[str, Record], primary: Record) -> None:
    """After a merge the primary on disk holds the merged mentions: the in-memory copy is stale."""
    from src.utils.entity_records import load_record

    fresh = load_record(primary[0], "equipment_repairs")
    if isinstance(fresh, dict) and fresh.get("EquipmentID"):
        records[fresh["EquipmentID"]] = (primary[0], fresh)


# ---- 3. a capacity phrase is not an item ----------------------------------------------------------


def _carrier(rec: Dict[str, Any], records: Dict[str, Record]) -> Optional[Record]:
    """The other record that already holds EVERY mention of ``rec`` (same sub-event, same quote)."""
    from src.utils.entity_records import mention_identity

    ids = {mention_identity(m) for m in _mentions(rec)}
    if not ids:
        return None
    found: List[Record] = []
    for rid, (path, other) in records.items():
        if rid == rec["EquipmentID"] or _is_class_word_record(other):
            continue  # a generic "tanks" is not the craft that carries them
        have = {mention_identity(m) for m in _mentions(other)}
        if ids <= have and len(have) > len(ids):
            found.append((path, other))
    return (
        found[0] if len(found) == 1 else None
    )  # two plausible carriers: not ours to pick


def capacity_into_carrier(
    directory: Path, records: Dict[str, Record], counts: Dict[str, int]
) -> None:
    for rid, (path, rec) in list(records.items()):
        if not _CAPACITY.match(str(rec.get("common_name") or "")):
            continue
        carrier = _carrier(rec, records)
        if carrier and _merge(directory, carrier, (path, rec)):
            counts["capacity_merged"] += 1
            records.pop(rid, None)
            _reload(records, carrier)


# ---- 4. a generic item is its operator's ----------------------------------------------------------


def _is_class_word_record(rec: Dict[str, Any]) -> bool:
    from src.extraction.equipment import _GENERIC_EQUIPMENT_WORDS
    from src.extraction.equipment_identity import GENERIC, deterministic_scope

    name = rec.get("common_name") or ""
    if any(c.isdigit() for c in name):
        return False
    if any(naming.owner_word(t) for t in re.findall(r"[a-z]+", name.lower())):
        return False  # already its operator's ("German artillery"): never split again
    scope = deterministic_scope(
        name,
        rec.get("category"),
        False,
        _GENERIC_EQUIPMENT_WORDS,
        rec.get("subcategory"),
    )
    return scope == GENERIC


def _by_operator(rec: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for m in _mentions(rec):
        op = str(m.get("operating_country") or "").upper()
        if naming.operator_known(op):
            groups.setdefault(op, []).append(m)
    return groups


def _rename(rec: Dict[str, Any], operator: str) -> None:
    old = rec.get("common_name") or ""
    new = naming.qualify_generic(old, operator)
    rec["common_name"] = new
    if rec.get("technical_identifier") in (None, "", old):
        rec["technical_identifier"] = new
    alternates = rec.setdefault("alternate_names", [])
    if old != new and old not in alternates:
        alternates.append(old)
    rec.pop("country_of_origin", None)  # a class word has no design origin
    rec["identity_scope"] = "generic"


def _new_record(
    base: Dict[str, Any], operator: str, mentions: List[Dict[str, Any]]
) -> Dict[str, Any]:
    from src.utils.ids import new_ulid

    keep = ("category", "subcategory", "presence", "extracted_date")
    rec: Dict[str, Any] = {k: base[k] for k in keep if k in base}
    rec.update(
        EquipmentID=new_ulid(),
        common_name=base.get("common_name"),
        technical_identifier=base.get("technical_identifier"),
        alternate_names=list(base.get("alternate_names") or []),
        event_mentions=mentions,
    )
    _rename(rec, operator)
    return rec


def _record_path(directory: Path, rec: Dict[str, Any]) -> Path:
    from src.extraction.batch_parallel import (
        _contained_entity_path,
        _safe_entity_filename,
    )

    rid = rec["EquipmentID"]
    safe = str(rec["common_name"]).replace(" ", "_").replace("/", "_")[:120]
    name = _safe_entity_filename(f"{safe}_{rid[-8:]}.json", f"equipment_{rid[-12:]}")
    return (
        _contained_entity_path(directory, name)
        or directory / f"equipment_{rid[-12:]}.json"
    )


def _named(records: Dict[str, Record], name: str, skip: str) -> Optional[Record]:
    """The record that already has this exact name (a "British aircraft" made earlier)."""
    for rid, (path, rec) in records.items():
        if rid != skip and rec.get("common_name") == name:
            return path, rec
    return None


def _give(
    directory: Path,
    base: Dict[str, Any],
    records: Dict[str, Record],
    operator: str,
    mentions: List[Dict[str, Any]],
    counts: Dict[str, int],
) -> Optional[Path]:
    """The operator's mentions go to the record already named for it, else to a new one."""
    from src.utils.entity_records import merge_mentions

    name = naming.qualify_generic(base.get("common_name") or "", operator)
    existing = _named(records, name, base["EquipmentID"])
    if existing:
        merge_mentions(existing[1].setdefault("event_mentions", []), mentions)
        return existing[0] if _write(existing[0], existing[1], counts) else None
    rec = _new_record(base, operator, mentions)
    path = _record_path(directory, rec)
    if not _write(path, rec, counts):
        return None
    records[rec["EquipmentID"]] = (path, rec)
    counts["split_records_made"] += 1
    return path


def _without(rec: Dict[str, Any], moved: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A copy of ``rec`` without the ``moved`` mentions."""
    gone = {id(m) for m in moved}
    trimmed = copy.deepcopy(rec)
    trimmed["event_mentions"] = [m for m in _mentions(rec) if id(m) not in gone]
    return trimmed


def _split_one(
    directory: Path,
    records: Dict[str, Record],
    rid: str,
    groups: Dict[str, List[Dict[str, Any]]],
    counts: Dict[str, int],
) -> None:
    path, rec = records[rid]
    keep = max(groups, key=lambda op: len(groups[op]))
    done = [
        _give(directory, rec, records, op, ms, counts)
        for op, ms in sorted(groups.items())
        if op != keep
    ]
    if any(p is None for p in done):
        return  # one write was refused: the others stay as mentions of both (re-run)
    trimmed = _without(rec, [m for op, ms in groups.items() if op != keep for m in ms])
    # written BEFORE anything else reads it from disk (the merge below loads the file): the moved
    # mentions must never come back with it
    if not _write(path, trimmed, counts):
        return  # the moved copies exist; the next run moves nothing twice (merge_mentions)
    records[rid] = (path, trimmed)
    _keep_operator(directory, records, rid, keep, counts)


def _keep_operator(
    directory: Path,
    records: Dict[str, Record],
    rid: str,
    keep: str,
    counts: Dict[str, int],
) -> None:
    path, rec = records[rid]
    target = _named(
        records, naming.qualify_generic(rec.get("common_name") or "", keep), rid
    )
    if target is not None:  # the record for the kept operator exists: merge into it
        if _merge(directory, target, (path, rec)) and records.pop(rid, None):
            counts["generic_split"] += 1
            _reload(records, target)
        return
    renamed = copy.deepcopy(rec)
    _rename(renamed, keep)
    if _write(path, renamed, counts):
        records[rid] = (path, renamed)
        counts["generic_split"] += 1


def split_generic_by_operator(
    directory: Path, records: Dict[str, Record], counts: Dict[str, int]
) -> None:
    for rid, (_path, rec) in list(records.items()):
        groups = _by_operator(rec) if _is_class_word_record(rec) else {}
        if len(groups) >= 2:
            _split_one(directory, records, rid, groups, counts)


# ---- the step -------------------------------------------------------------------------------------


def repair_equipment(out: Path, book: Optional[str] = None) -> Dict[str, int]:
    """Run the repairs on ``out/equipment`` and rebuild its index when a record changed."""
    counts = {k: 0 for k in _COUNTS}
    directory = Path(out) / "equipment"
    records = _load(directory)
    counts["records"] = len(records)
    for path, rec in list(records.values()):
        flag_attribution(path, rec, counts)
    ammunition_into_weapons(directory, records, counts)
    capacity_into_carrier(directory, records, counts)
    split_generic_by_operator(directory, records, counts)
    if any(
        counts[k]
        for k in _COUNTS
        if k not in ("records", "attribution_flagged", "ammunition_unplaced")
    ):
        _rebuild_index(Path(out))
    fields: Dict[str, Any] = dict(counts)
    observe("equipment_repairs", "repaired", status="ok", book=book or "", **fields)
    return counts


def _rebuild_index(out: Path) -> None:
    from src.extraction.equipment import _rebuild_index_alerted

    _rebuild_index_alerted(out)
