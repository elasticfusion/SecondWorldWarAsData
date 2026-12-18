"""Repair what the first map-feature reads left behind (owner 2026-12-16, S3 review of the maps).

Phase 3 step after ``map_features``; deterministic (no Grok), idempotent, safe to run on every run.

OWNER RULE (2026-12-16): EVERY map is linked to its sub-events: its ``references`` carry an EventID
and a Sub_eventID. Whatever cannot be linked is counted and reported (see 1), never skipped silently.

1. PROVENANCE. A Map record's ``references`` say "paragraph 45" but not of which chapter, and its
   EventID / Sub_eventID were null: each reference is found in the book's parsed chapters
   (``map_provenance``), and a features file is stamped with its book and BookID. Counters:
   maps_fully_linked / maps_not_linked, maps_no_references, references_no_text,
   references_unresolved, references_no_event, references_no_sub_event, references_out_of_scope,
   maps_book_unknown. ONE warning gives the totals and where the full per-map list is
   (``output/metrics/map_link_report-<book>.json``, write-only, uploaded by the metrics sync, and
   one ``map_not_linked`` line per map): the log field of one line is bounded.
2. UNITS. A label is military map notation ("XX 4", "Elms 507th Col Millett"); the first reads
   made a new people_group named by the raw label (101 on S3, none with an event mention). Each
   unit_position feature is parsed again (``map_unit_label``). A feature whose group only maps show
   and whose DESIGNATION is an existing group with event mentions is repointed to it, gets its
   ``sub_unit`` / ``commander`` / ``PersonID``, and the map-only group is folded into the real one
   with ``dedup.merge.merge_generic`` (a merge pointer is kept, the map mentions are unioned: no
   map mention is lost). A group is folded only when EVERY unit feature that names it resolves to
   that one group, no feature outside this run's book names it, its record names nothing else (no
   event mention, no movement, no map mention of a feature we did not read, no key beyond the
   whitelist ``FOLDABLE_KEYS``) and the pair is not one a human marked "not duplicates". A label
   that names only a commander ("Col. Millett") has no unit: the feature takes the person and no
   group.
   The fold is REPORT-ONLY unless ``maps.repair_fold_apply`` is true: the plan (old id -> target
   id -> label, with the keys a fold would discard) is logged and no group is merged, deleted or
   released, no person-only feature loses its group. Report-only STILL WRITES: the map references'
   provenance (chapter / EventID / Sub_eventID), each unit feature's ``sub_unit`` / ``commander`` /
   ``PersonID`` (a stored PersonID the resolver no longer returns is cleared), the person records'
   ``map_mentions``, the features' book stamp, and the repoints that follow a merge pointer to a
   group whose file is gone (alias following).
   Crash safety: the features files are written FIRST (the mentions that name the old group are
   repointed next) and the map-only group is deleted LAST, by the merge. A rerun after a crash
   converges: a group no feature names any more whose mentioned features all name one real group is
   folded into it, and a feature naming a group whose file is gone follows its merge pointer.
3. PEOPLE. A commander named on a feature, when ONE person record fits (the rank or the book
   corroborates the surname, and the side fits), gets a ``map_mentions`` entry for that feature, as
   a unit does. When no feature names a map-only group any more because its features are person
   only, its mentions of those features are removed (the person holds them now); the record is
   never deleted here (a delete needs a merge pointer): it is listed separately for review.

The repair is scoped to ``BOOK_NAME`` when one is set: that book's maps (only the references of that
book are resolved), their features files and the groups only they name. Operator alerts that must
not repeat while the set is unchanged are deduplicated across tasks in the shared cache table
(``alert_window.claim``), never in a local file: a task starts with an empty ``output/``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from src.utils.observe import observe, observe_error, observe_warn

SAMPLE = 6  # ids a warning shows: the field of a log line is bounded, the full list is a file
REPORT_DIR = (
    "metrics"  # uploaded by the Phase 3 background sync (write-only: nothing reads it)
)
REPORT_FILE = (
    "map_link_report-{book}.json"  # every map of the book not linked, with why
)
ALERT_WINDOW_S = (
    30 * 86400
)  # the same unchanged set is not warned about again for 30 days
# What a map-only group may hold for it to be folded (its record is then deleted by the merge): its
# ids, names, map mentions, record metadata and the lookup stamps made from its name alone. Any
# other key with a value (a description, a Wikipedia text, a human's edit) leaves it for review.
FOLDABLE_KEYS = frozenset(
    {
        "GroupID",
        "name",
        "group_name",
        "common_name",
        "aliases",
        "map_mentions",
        "_schema_version",
        "_last_updated",
        "wikipedia_checked_at",
        "grokipedia_url",
    }
)
_UNLINKED = (
    "references_no_text",
    "references_unresolved",
    "references_no_event",
    "references_no_sub_event",
    "references_out_of_scope",
)
_ALWAYS_COUNTED = (
    "maps_checked",
    "maps_no_references",
    "references_no_text",
    "references_unresolved",
    "references_no_event",
    "references_no_sub_event",
    "references_out_of_scope",
    "maps_fully_linked",
    "maps_not_linked",
    "maps_book_unknown",
)


_UNSET = object()


@dataclass
class _Group:
    path: Path
    name: str
    has_events: bool
    features: Set[str]  # the MapFeatureIDs its map_mentions name
    movements: bool
    foreign: List[str] = field(default_factory=list)  # keys with data a fold would lose
    discarded: List[str] = field(
        default_factory=list
    )  # whitelisted keys a fold would drop
    blank: bool = False  # no map, event or movement mention at all


@dataclass
class _Decision:
    """What one unit_position feature should say after the repair."""

    fid: str
    old_gid: Optional[str]
    # the real group its designation resolves to (map-only groups only)
    target: Optional[str]
    person_only: bool
    sub_unit: Optional[str]
    commander: Optional[str]
    person_id: Optional[str]
    # a unit_position: the only kind whose resolution votes in the fold
    unit: bool = True


@dataclass
class _Features:
    path: Path
    fc: Dict[str, Any]


@dataclass
class _Pending:
    """What writing ONE features file did: counted only when the write succeeded."""

    counts: Counter = field(default_factory=Counter)
    persons: List[Tuple[str, Dict[str, Any]]] = field(default_factory=list)
    # (the group a feature left, its properties after) and (the group it left, its FeatureID)
    moved: List[Tuple[Any, Dict[str, Any]]] = field(default_factory=list)
    released: List[Tuple[Any, str]] = field(default_factory=list)
    # FeatureID -> the GroupID it ends with
    groups: Dict[str, Optional[str]] = field(default_factory=dict)
    # (the PersonID a feature no longer names, its FeatureID)
    cleared: List[Tuple[str, str]] = field(default_factory=list)


class Updated(NamedTuple):
    """The outcome of ``_update``: whether the record changed, whether it was saved, and what the
    change function returned."""

    changed: bool
    saved: bool
    result: Any

    @property
    def ok(self) -> bool:
        return self.saved or not self.changed


def _update(path: Path, change: Callable[[Dict[str, Any]], Any]) -> Updated:
    """Run ``change`` on the record under its lock; write it (through the schema guard) only when
    it changed."""
    from src.utils.file_lock import locked_json

    with locked_json(path) as (rec, save):
        if not isinstance(rec, dict) or not rec:
            return Updated(False, False, None)
        before = copy.deepcopy(rec)
        result = change(rec)
        if rec == before:
            return Updated(False, False, result)
        return Updated(True, bool(save(rec)), result)


def _is_notation(name: str) -> bool:
    """Whether a unit's NAME is map notation (or a bare number), not a designation a group may
    be made from: "XX 4", "502d", "Col. Millett" need review; "Kampfgruppe Zeder" does not.
    """
    from src.extraction.map_unit_label import creatable, parse_unit_label

    return parse_unit_label(name).designation != name or not creatable(name)


def _symbol(props: Dict[str, Any]) -> Tuple[Any, Any, Any]:
    """(echelon, branch, affiliation) of a unit feature's symbol."""
    return props.get("echelon"), props.get("branch"), props.get("affiliation")


def _reload(f: Path) -> Optional[Dict[str, Any]]:
    from src.utils.entity_records import load_record

    rec = load_record(f, "map_feature_repairs")
    return rec if isinstance(rec, dict) else None


def _records(directory: Path, scope: str):
    """(file, record) of each readable record in ``directory``."""
    from src.utils.entity_records import is_record_file, load_record

    for f in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        rec = load_record(f, scope) if is_record_file(f) else None
        if isinstance(rec, dict):
            yield f, rec


def _foreign_keys(rec: Dict[str, Any]) -> List[str]:
    """The keys of a group record that hold data beyond ``FOLDABLE_KEYS``."""
    return sorted(
        k
        for k, v in rec.items()
        if k not in FOLDABLE_KEYS and v not in (None, "", [], {})
    )


# the foldable keys a merge carries over (ids, the unioned mentions, record metadata)
_CARRIED = frozenset({"GroupID", "map_mentions", "_schema_version", "_last_updated"})


def _discarded_keys(rec: Dict[str, Any]) -> List[str]:
    """The keys with data the merge would NOT carry into the real group (names, aliases, lookup
    stamps): what the operator should see before applying a fold."""
    return sorted(
        k
        for k, v in rec.items()
        if k in FOLDABLE_KEYS - _CARRIED and v not in (None, "", [], {})
    )


def _group_of(f: Path, rec: Dict[str, Any]) -> _Group:
    """What the repair needs to know of a people_groups record."""
    maps = [m for m in rec.get("map_mentions") or [] if isinstance(m, dict)]
    events, moves = bool(rec.get("event_mentions")), bool(rec.get("movements"))
    return _Group(
        f,
        str(rec.get("group_name") or rec.get("name") or ""),
        events,
        {str(m.get("MapFeatureID")) for m in maps},
        moves,
        _foreign_keys(rec),
        _discarded_keys(rec),
        not (maps or events or moves),
    )


def _commander_text(parsed: Any, props: Dict[str, Any]) -> Optional[str]:
    """The commander a feature names: the label's, else its additionalInformation's, else the one
    the first read stored."""
    from src.extraction.map_unit_label import commander_in

    stored = str(props["commander"]) if props.get("commander") else None
    return parsed.person or commander_in(props.get("additionalInformation")) or stored


def _fingerprint(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


def _write_if_changed(path: Path, data: Dict[str, Any]) -> bool:
    """Write ``data`` as JSON unless the file already says it. False (said) when it cannot."""
    from src.utils.file_lock import atomic_write_bytes

    body = json.dumps(data, indent=2, sort_keys=True).encode()
    try:
        if path.is_file() and path.read_bytes() == body:
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, body)
        return True
    except OSError as e:
        observe_warn(
            "map_feature_repairs",
            "report_write_failed",
            note=f"{path.name} could not be written: check the output dir's permissions and "
            "space; the repair itself is not affected",
            error=type(e).__name__,
        )
        return False


class _Repair:
    def __init__(self, out: Path, apply_fold: bool = False, book: str = "") -> None:
        from src.extraction.map_feature_links import Linker
        from src.extraction.map_provenance import BookChapters

        self.out = out
        self.apply_fold = apply_fold
        self.scope = "" if book in ("", "all") else book
        self.counts: Counter = Counter({k: 0 for k in _ALWAYS_COUNTED})
        self.books = BookChapters(out / "content")
        self.linker = Linker(out)
        self._table: Any = _UNSET
        self.unreadable: List[str] = []  # features files that could not be read
        self.unwritten: Set[str] = (
            set()
        )  # the groups named by a features file that was not written
        self.maps: Dict[str, Dict[str, Any]] = {}
        self.scoped: Set[str] = set()  # the MapIDs this run looks at
        self.unlinked: Dict[str, Dict[str, int]] = {}  # MapID -> why it is not linked
        self.groups: Dict[str, _Group] = {}
        self.map_only: Set[str] = set()
        self.index: list = []
        self.names: Dict[str, set] = {}
        self.files: List[_Features] = []
        self.decisions: Dict[Path, Dict[str, _Decision]] = {}
        self.feature_group: Dict[str, Optional[str]] = {}  # every feature's GroupID
        # the features of the maps this run looks at; the groups a feature outside them names
        self.scoped_fids: Set[str] = set()
        self.outside: Set[str] = set()
        self.person_features: List[Tuple[str, Dict[str, Any]]] = []
        self.moved: List[Tuple[Any, Dict[str, Any]]] = []
        self.released: List[Tuple[Any, str]] = []
        self.blocked: Dict[str, Set[str]] = {
            "foreign_data": set(),
            "not_duplicates": set(),
        }
        self.emptied: Set[str] = set()
        self.cleared_persons: List[Tuple[str, str]] = (
            []
        )  # (PersonID a feature left, FeatureID)
        self.failed: List[str] = []  # the groups a merge refused to fold
        self._exclusions: Optional[Tuple[set, set]] = None
        self._exclusions_failed = False

    # --- 1. provenance -------------------------------------------------------------------------

    def provenance(self) -> None:
        from src.extraction.map_provenance import map_book

        for f, rec in _records(self.out / "maps", "map_feature_repairs"):
            book = map_book(rec, self.books.content_dir)
            if self.scope and book != self.scope:
                self.counts["maps_out_of_scope"] += 1
                continue
            self.scoped.add(f.stem)
            self.counts["maps_checked"] += 1
            self.counts["maps_book_unknown"] += not book
            self._link_map(f, rec, bool(book))

    def _link_map(self, f: Path, rec: Dict[str, Any], has_book: bool) -> None:
        from src.extraction.map_provenance import fill_map_record

        self.maps[f.stem] = rec
        if not rec.get("references"):
            self._tally(f.stem, {}, True, has_book)
            return
        up = _update(f, lambda r: fill_map_record(r, self.books, self.scope))
        self.counts["maps_written"] += up.saved
        self.counts["maps_write_failed"] += up.changed and not up.saved
        if up.saved:
            self.maps[f.stem] = _reload(f) or rec
        self._tally(f.stem, up.result or {}, up.ok, has_book)

    def _tally(
        self, map_id: str, got: Dict[str, int], ok: bool, has_book: bool
    ) -> None:
        """Count what one map's references gave; the map is "linked" only when it has references
        and every one of them is found, with its event and sub-event."""
        for key, n in got.items():
            self.counts[key] += n
        reasons = {k: got[k] for k in _UNLINKED if got.get(k)}
        if not got.get("references_total"):
            reasons["maps_no_references"] = 1
            self.counts["maps_no_references"] += 1
        for reason, bad in (("book_unknown", not has_book), ("write_failed", not ok)):
            if bad:
                reasons[reason] = 1
        if reasons:
            self.unlinked[map_id] = reasons
        self.counts["maps_not_linked" if reasons else "maps_fully_linked"] += 1

    # --- 2. the groups -------------------------------------------------------------------------

    def scan_groups(self) -> None:
        from src.extraction.group_resolver import build_group_name_index
        from src.extraction.map_unit_match import load_group_index

        for f, rec in _records(self.out / "people_groups", "map_feature_repairs"):
            if rec.get("GroupID"):
                self._note_group(f, rec)
        # a group with no event mention is never the answer: it is a map's own, or empty
        no_events = frozenset(g for g, i in self.groups.items() if not i.has_events)
        self.index = load_group_index(self.out / "people_groups", no_events)
        self.names = build_group_name_index(self.out / "people_groups", no_events)
        self.counts["map_only_groups"] = len(self.map_only)

    def _note_group(self, f: Path, rec: Dict[str, Any]) -> None:
        info = _group_of(f, rec)
        self.groups[rec["GroupID"]] = info
        if info.features and not info.has_events:
            self.map_only.add(rec["GroupID"])

    def decide(self, props: Dict[str, Any], book: str) -> _Decision:
        """A unit_position feature's label, or the unit a line / movement names
        (``uniqueDesignation``, as the linker reads it), taken apart again."""
        from src.extraction.map_unit_label import parse_unit_label
        from src.extraction.map_unit_match import resolve_parsed

        unit = props.get("feature_kind") == "unit_position"
        ech, branch, aff = _symbol(props) if unit else (None, None, None)
        label = props.get("original_label" if unit else "uniqueDesignation")
        parsed = parse_unit_label(label, ech, branch)
        commander = _commander_text(parsed, props)
        self.linker.book = book
        old = props.get("GroupID")
        target = None
        if old in self.map_only:
            target = resolve_parsed(parsed, aff, ech, self.index, branch, self.names)
        return _Decision(
            props["FeatureID"],
            old,
            target,
            bool(parsed.person and not parsed.designation),
            parsed.sub_unit if unit else None,
            commander if unit else None,
            self.linker.person(commander, aff) if unit else None,
            unit,
        )

    def analyse(self) -> None:
        from src.utils.entity_records import load_record

        for f in sorted((self.out / "map_features").glob("*.json")):
            if f.name == "index.json":
                continue
            fc = load_record(f, "map_feature_repairs")
            if not isinstance(fc, dict):
                self.unreadable.append(f.name)  # load_record said why
                self.counts["features_unreadable"] += 1
                continue
            if not self.scope or str(fc.get("MapID")) in self.scoped:
                self._analyse_file(f, fc)
            else:
                for feat in fc.get("features") or []:
                    props = feat.get("properties") or {}
                    self.feature_group[str(props.get("FeatureID"))] = props.get(
                        "GroupID"
                    )
                    self.outside.add(str(props.get("GroupID")))

    def _analyse_file(self, f: Path, fc: Dict[str, Any]) -> None:
        book = self._book_of(fc)
        found: Dict[str, _Decision] = {}
        for feat in fc.get("features") or []:
            props = feat.get("properties") or {}
            fid = str(props.get("FeatureID"))
            self.feature_group[fid] = props.get("GroupID")
            self.scoped_fids.add(fid)
            if props.get("FeatureID") and self._is_unit(props):
                found[fid] = self.decide(props, book)
        self.files.append(_Features(f, fc))
        self.decisions[f] = found
        self.counts["features_files"] += 1

    def _is_unit(self, props: Dict[str, Any]) -> bool:
        """A unit_position, or any feature whose group only maps show or whose file is gone (its
        merge pointer says where it went)."""
        gid = props.get("GroupID")
        return (
            props.get("feature_kind") == "unit_position"
            or gid in self.map_only
            or bool(gid and gid not in self.groups)
        )

    def _book_of(self, fc: Dict[str, Any]) -> str:
        from src.extraction.map_provenance import map_book

        rec = self.maps.get(str(fc.get("MapID"))) or {}
        return map_book(rec, self.books.content_dir, str(fc.get("book") or ""))

    # --- folding -------------------------------------------------------------------------------

    def fold_plan(self) -> Dict[str, Set[str]]:
        """{real GroupID: the map-only GroupIDs to fold into it}. Only unit_position features vote
        (a line's or movement's designation has no symbol to narrow it). Nothing is planned while a
        features file is unreadable: a group it names would look unnamed."""
        if self.unreadable:
            self._warn_once(
                "unreadable",
                sorted(self.unreadable),
                "fold_skipped_unreadable",
                f"{len(self.unreadable)} map_features files could not be read, so no group "
                "is folded this run (a group they name would look unused); restore them from S3 "
                "or fix the read error on the lines above, then re-run Phase 3",
                count=len(self.unreadable),
                sample=self.unreadable[:SAMPLE],
            )
            return {}
        votes: Dict[str, List[Optional[str]]] = {}
        named: Dict[str, Set[str]] = {}
        for decided in self.decisions.values():
            for d in decided.values():
                if d.old_gid in self.map_only:
                    named.setdefault(d.old_gid, set()).add(d.fid)
                    if d.unit:
                        votes.setdefault(d.old_gid, []).append(d.target)
        plan: Dict[str, Set[str]] = {}
        for gid, targets in votes.items():
            self._consider(plan, gid, targets[0], set(targets), named[gid])
        still_named = {g for g in self.feature_group.values() if g}
        for gid in sorted(self.map_only - still_named):
            self._consider_orphan(plan, gid)
        return plan

    def _consider_orphan(self, plan: Dict[str, Set[str]], gid: str) -> None:
        """A group no feature names (a crash after the features were repointed, before the group
        was deleted): folded into the one real group its mentioned features now name."""
        info = self.groups[gid]
        if not info.features or (self.scope and not info.features <= self.scoped_fids):
            return
        targets = {self.feature_group.get(f) for f in info.features}
        if len(targets) == 1:
            target = next(iter(targets))
            self._consider(plan, gid, target, {target}, set())

    def _consider(
        self,
        plan: Dict[str, Set[str]],
        gid: str,
        target: Optional[str],
        targets: Set[Optional[str]],
        fids: Set[str],
    ) -> None:
        if self._foldable(gid, target, targets, fids) and self._permitted(
            gid, str(target)
        ):
            plan.setdefault(str(target), set()).add(gid)

    def _foldable(
        self,
        gid: str,
        target: Optional[str],
        targets: Set[Optional[str]],
        fids: Set[str],
    ) -> bool:
        """Every unit feature that names the group resolves to ONE real group, none outside this
        run's scope names it, and the group's own record names nothing else: no movement, and each
        map mention is of a feature that names it or already names that real group (a mention of a
        feature we cannot see would be orphaned)."""
        info = self.groups[gid]
        real = self.groups.get(str(target))
        if not (target and target != gid and targets == {target} and real):
            return False
        mentioned = info.features - fids
        seen = all(self.feature_group.get(f) in (gid, target) for f in mentioned)
        alone = gid not in self.outside
        return bool(real.has_events and not info.movements and seen and alone)

    def _permitted(self, gid: str, target: str) -> bool:
        """Whether the merge may delete the group: it holds no data a fold would lose, and no human
        said the two are not duplicates."""
        info = self.groups[gid]
        if info.foreign:
            self.blocked["foreign_data"].add(gid)
            return False
        if self._excluded(info, self.groups[target]):
            self.blocked["not_duplicates"].add(gid)
            return False
        return True

    def _excluded(self, a: _Group, b: _Group) -> bool:
        """A pair a human reviewed as "not duplicates" (by file or by name). Unreadable
        exclusions fail CLOSED: nothing is folded."""
        from src.dedup.exclusions import _normalize_exclusion_name as norm

        files, names = self._load_exclusions()
        if self._exclusions_failed:
            return True
        return tuple(sorted([a.path.name, b.path.name])) in files or (
            tuple(sorted([norm(a.name), norm(b.name)])) in names
        )

    def _load_exclusions(self) -> Tuple[set, set]:
        from src.dedup.exclusions import get_exclusion_store

        if self._exclusions is None:
            try:
                store = get_exclusion_store("groups", self.out / "people_groups")
                self._exclusions = (store.load(), store.load_name_exclusions())
            except Exception as e:  # noqa: BLE001 - fail closed, said below
                self._exclusions, self._exclusions_failed = (set(), set()), True
                observe_error(
                    "map_feature_repairs",
                    "exclusions_unreadable",
                    note="the human 'not duplicates' decisions for groups could not be read, so no "
                    "map-only group is folded this run; fix the exclusion store (DynamoDB access "
                    "or the not_related.json file), then re-run Phase 3",
                    error=type(e).__name__,
                )
        return self._exclusions

    def log_plan(self, plan: Dict[str, Set[str]]) -> None:
        """Report-only: what would be folded, as old id -> target id -> label."""
        pairs = [(g, t) for t, gids in sorted(plan.items()) for g in sorted(gids)]
        for gid, target in pairs:
            observe(
                "map_feature_repairs",
                "fold_plan",
                old=gid,
                target=target,
                label=self.groups[gid].name,
                discards=self.groups[gid].discarded,
            )
        if pairs:
            self._warn_once(
                "fold_plan",
                pairs,
                "fold_plan_not_applied",
                f"{len(pairs)} map-only groups would be folded into the real unit their label "
                "names (each old id -> target id -> label, and the keys the fold discards, is on a fold_plan line above); check "
                "them, then set maps.repair_fold_apply: true in config.yaml to apply",
                count=len(pairs),
            )

    def fold(self, plan: Dict[str, Set[str]]) -> Dict[str, str]:
        """Fold the map-only groups with ``merge_generic`` (the LAST step: it deletes them);
        {folded GroupID: the group it is now}."""
        from src.dedup.merge import merge_generic

        done: Dict[str, str] = {}
        for target, all_gids in sorted(plan.items()):
            gids = [g for g in sorted(all_gids) if self._still_foldable(g)]
            if not gids:
                continue
            folder = self.out / "people_groups"
            members = [self.groups[target]] + [self.groups[g] for g in gids]
            merge_generic(
                folder,
                [{"filename": m.path.name, "name": m.name} for m in members],
                0,
                id_field="GroupID",
            )
            for g in gids:
                if self.groups[g].path.exists():
                    self.counts["groups_fold_failed"] += 1
                    self.failed.append(self.groups[g].name)
                else:
                    done[g] = target
                    self.counts["groups_folded"] += 1
        return done

    def _still_foldable(self, gid: str) -> bool:
        """Checked just before the merge deletes the group: a features file that could not be
        written still names it, and a record edited since the scan may hold data now."""
        if gid in self.unwritten:
            self.counts["groups_fold_skipped_unwritten"] += 1
            return False
        info = self.groups[gid]
        rec = _reload(info.path) if info.path.exists() else None
        if rec is None:
            return False  # already gone (or unreadable: said by load_record)
        if _foreign_keys(rec):
            self.counts["groups_fold_skipped_changed"] += 1
            self.blocked["foreign_data"].add(gid)
            return False
        return True

    # --- features files ------------------------------------------------------------------------

    def write_features(self, repoint: Dict[str, str]) -> None:
        from src.extraction.map_feature_links import stamp_book

        for item in self.files:
            decided = self.decisions[item.path]
            map_rec = self.maps.get(str(item.fc.get("MapID"))) or {}
            pending = _Pending()

            def change(
                fc: Dict[str, Any], decided=decided, map_rec=map_rec, pending=pending
            ) -> None:
                if stamp_book(
                    fc, map_rec, self.books.content_dir, str(fc.get("book") or "")
                ):
                    pending.counts["features_book_stamped"] += 1
                for feat in fc.get("features") or []:
                    props = feat.get("properties") or {}
                    d = decided.get(props.get("FeatureID"))
                    if d:
                        self._apply(props, d, repoint, pending, str(fc.get("MapID")))

            up = _update(item.path, change)
            if not up.ok:  # still names its old groups: none of them may be deleted now
                self.unwritten |= {
                    str(d.old_gid) for d in decided.values() if d.old_gid
                }
            self._settle(up, pending)

    def _settle(self, up: Updated, pending: _Pending) -> None:
        """Count a features file's changes only when it was written (or needed no change)."""
        if not up.ok:
            self.counts["features_write_failed"] += 1
            return
        self.counts["features_written"] += up.saved
        self.counts.update(pending.counts)
        self.person_features += pending.persons
        self.moved += pending.moved
        self.released += pending.released
        self.cleared_persons += pending.cleared
        self.feature_group.update(pending.groups)

    def _current_group(self, gid: Any, repoint: Dict[str, str], pending: _Pending):
        """The group a feature names now: the one its old group folds into, or - its file is gone
        - the one its merge pointer says it became."""
        if gid in repoint:
            pending.counts["features_repointed"] += 1
            return repoint[gid]
        if gid and gid not in self.groups:
            from src.utils.id_aliases import resolve

            now = resolve("people_groups", gid)
            if now and now != gid and now in self.groups:
                pending.counts["features_realiased"] += 1
                return now
        return gid

    def _apply(
        self,
        props: Dict[str, Any],
        d: _Decision,
        repoint: Dict[str, str],
        pending: _Pending,
        map_id: str = "",
    ) -> None:
        gid = props.get("GroupID")
        new = self._current_group(gid, repoint, pending)
        if new != gid:
            props["GroupID"] = new
        elif self._person_only(d, gid):
            props["GroupID"] = None
            pending.counts["features_person_only"] += 1
            pending.released.append((gid, d.fid))
        self._revalidate_person(props, d, pending)
        for key, value, counter in (
            ("sub_unit", d.sub_unit, "features_sub_unit"),
            ("commander", d.commander, "features_commander"),
            ("PersonID", d.person_id, "features_person"),
        ):
            if value and props.get(key) != value:
                props[key] = value
                pending.counts[counter] += 1
        pending.groups[d.fid] = props.get("GroupID")
        if new != gid:
            pending.moved.append((gid, copy.deepcopy(props)))
        if props.get("PersonID"):
            pending.persons.append((map_id, copy.deepcopy(props)))

    @staticmethod
    def _revalidate_person(
        props: Dict[str, Any], d: _Decision, pending: _Pending
    ) -> None:
        """A PersonID the (stricter) resolver no longer returns for a unit feature is cleared, never
        left from a looser read; his person record's mention of the feature is dropped after.
        """
        old = props.get("PersonID")
        if d.unit and old and old != d.person_id:
            if not d.person_id:
                props["PersonID"] = None
            pending.counts["features_person_cleared"] += 1
            pending.cleared.append((str(old), d.fid))

    def _person_only(self, d: _Decision, gid: Any) -> bool:
        """A label that names only a commander we found: it has no group (applied only when the
        fold is: the map-only group named for him keeps nothing else to show)."""
        return bool(
            self.apply_fold and d.person_only and d.person_id and gid in self.map_only
        )

    def _mention_files(self, props: Dict[str, Any]) -> List[Path]:
        """The records that hold a mention of this feature: its places, days and commander."""
        from src.extraction.map_feature_links import _feature_places

        ids: List[Tuple[str, Any]] = [("place", p) for p in _feature_places(props)]
        ids += [("date", d) for d in props.get("DateIDs") or []]
        ids += [("person", props.get("PersonID"))]
        found = []
        for kind, rid in ids:
            if rid:
                self.linker.note_existing(kind, rid)
                f = self.linker.files.get((kind, rid))
                if f:
                    found.append(f)
        return found

    def repoint_mentions(self) -> None:
        """The mentions the feature's places, days and commander hold carry the unit's GroupID:
        those of a feature that moved to another group name that group."""
        wanted: Dict[Path, Dict[str, Tuple[str, str]]] = {}
        for old, props in self.moved:
            for f in self._mention_files(props):
                wanted.setdefault(f, {})[props["FeatureID"]] = (props["GroupID"], old)
        for f, moves in sorted(wanted.items()):
            up = _update(f, partial(_repoint_group, moves=moves))
            if up.ok:
                self.counts["mentions_repointed"] += int(up.result or 0) * up.saved

    # --- 3. people -----------------------------------------------------------------------------

    def person_mentions(self) -> None:
        from src.extraction.map_feature_links import (
            _feature_mentions,
            append_map_mentions,
        )

        wanted: Dict[Path, List[Dict[str, Any]]] = {}

        def add(kind: str, rid: Optional[str], mention: Dict[str, Any]) -> None:
            if kind == "person" and rid:
                self.linker.note_existing("person", rid)
                f = self.linker.files.get(("person", rid))
                if f:
                    wanted.setdefault(f, []).append(mention)

        for map_id, props in self.person_features:
            _feature_mentions(map_id, props, add)
        for f, mentions in sorted(wanted.items()):
            fresh = self._new_mentions(f, mentions)
            if append_map_mentions(f, mentions):
                self.counts["person_mentions_added"] += fresh
            else:
                self.counts["person_mentions_failed"] += 1

    @staticmethod
    def _new_mentions(f: Path, mentions: List[Dict[str, Any]]) -> int:
        from src.utils.entity_records import load_record, map_mention_identity

        rec = load_record(f, "map_feature_repairs") or {}
        have = {map_mention_identity(m) for m in rec.get("map_mentions") or []}
        return len({map_mention_identity(m) for m in mentions} - have)

    def release_cleared_persons(self) -> None:
        """A person's mention of a feature that no longer names him (the stricter resolver no
        longer returns him) is dropped from his record."""
        wanted: Dict[Path, Set[str]] = {}
        for pid, fid in self.cleared_persons:
            self.linker.note_existing("person", pid)
            f = self.linker.files.get(("person", pid))
            if f:
                wanted.setdefault(f, set()).add(fid)
        for f, fids in sorted(wanted.items()):
            up = _update(f, partial(_drop_mentions, fids=fids))
            if up.ok:
                self.counts["person_mentions_released"] += (
                    int(up.result or 0) * up.saved
                )

    def _releasable(self) -> Dict[str, Set[str]]:
        """{map-only GroupID: its person-only FeatureIDs} for the groups no feature names now."""
        still_named = {g for g in self.feature_group.values() if g}
        by_group: Dict[str, Set[str]] = {}
        for gid, fid in self.released:
            if (
                gid not in still_named
                and gid not in self.outside
                and gid in self.groups
            ):
                by_group.setdefault(gid, set()).add(fid)
        return by_group

    def release_person_only(self) -> None:
        """A map-only group no feature names any more, because its features are the commander's
        alone (his person record holds the mentions): drop those mentions from the group. The
        record itself is NEVER deleted here (a delete needs a merge pointer and there is no unit to
        point to): it stays, empty, and is listed for review."""
        if self.counts["person_mentions_failed"]:
            return  # the person does not hold every mention yet: nothing is released
        for gid, fids in sorted(self._releasable().items()):
            up = _update(self.groups[gid].path, partial(_drop_mentions, fids=fids))
            if up.ok:
                self.counts["group_mentions_released"] += int(up.result or 0) * up.saved
                self.emptied.add(gid)

    # --- what is left --------------------------------------------------------------------------

    def _shared_table(self) -> Any:
        """The shared cache table (DynamoDB: every task reads it), None for a local run."""
        if self._table is _UNSET:
            from src.utils.aws_clients import cache_table_or_none

            self._table = cache_table_or_none()
        return self._table

    def _is_new(self, key: str, data: Any) -> bool:
        """Whether this set was not yet warned about for this book: a claim on
        ``map_repair#<book>#<key>#<fingerprint of the set>`` in the shared table, so a fresh task
        (empty ``output/``) does not warn again; a changed set is a new key. With no shared table
        (a local run) every run warns once."""
        table = self._shared_table()
        if table is None:
            return True
        from src.utils import alert_window

        book = self.scope or "all"
        return alert_window.claim(
            table, f"map_repair#{book}#{key}#{_fingerprint(data)}", ALERT_WINDOW_S
        )

    def _warn_once(
        self, key: str, data: Any, event: str, note: str, **fields: Any
    ) -> None:
        """Warn when ``data`` is not what was last warned about for ``key``; the same set is only
        noted (info) on the runs after: nothing new for the operator to do."""
        if not self._is_new(key, data):
            observe("map_feature_repairs", f"{event}_unchanged", **fields)
            return
        observe_warn("map_feature_repairs", event, note=note, **fields)

    def _empty_person_groups(self) -> List[str]:
        """The groups left with no mention at all and a map-notation name: emptied of their
        person-only mentions (now or on an earlier run), still empty and still there."""
        found = {g for g, i in self.groups.items() if i.blank and _is_notation(i.name)}
        return sorted((found | self.emptied) & set(self.groups))

    def report_left(self) -> None:
        blocked = set().union(*self.blocked.values())
        left = [
            g
            for g in sorted(
                self.map_only - self.emptied
            )  # an emptied one is listed apart
            if self.groups[g].path.exists()
            and (_is_notation(self.groups[g].name) or g in blocked)
        ]
        empty = self._empty_person_groups()
        self.counts["map_only_groups_left"] = len(left)
        self.counts["groups_left_foreign_data"] = len(self.blocked["foreign_data"])
        self.counts["groups_left_not_duplicates"] = len(self.blocked["not_duplicates"])
        self.counts["groups_person_only_empty"] = len(empty)
        if left or empty:
            self._warn_once(
                "left",
                [left, empty],
                "map_only_groups_unresolved",
                f"{len(left)} units a map shows match no unit with an event mention (or hold "
                "data, or a human said 'not duplicates'), so they stay separate people_groups "
                f"with map mentions only; {len(empty)} groups named for a commander are now empty "
                "(his person record holds the mentions): review these in the Dedup Review UI "
                "(merge each into its real unit, delete the empty ones, or confirm they are new)",
                count=len(left),
                sample=[self.groups[g].name for g in left[:SAMPLE]],
                foreign_data=len(self.blocked["foreign_data"]),
                not_duplicates=len(self.blocked["not_duplicates"]),
                empty_person_groups=len(empty),
                empty_sample=empty[:SAMPLE],
            )
        self._report_unlinked()
        if self.failed:
            observe_warn(
                "map_feature_repairs",
                "groups_fold_failed",
                note=f"{len(self.failed)} map-only groups were not merged into the real unit "
                "their features now name (the merge refused: see the dedup and schema lines "
                "above); their mentions are kept and the next run retries, so fix that cause",
                count=len(self.failed),
                sample=self.failed[:SAMPLE],
            )

    def _report_path(self) -> Path:
        """``output/metrics/map_link_report-<book>.json`` (``all`` for an unscoped run)."""
        book = re.sub(r"[^A-Za-z0-9_.-]", "_", self.scope or "all")
        return self.out / REPORT_DIR / REPORT_FILE.format(book=book)

    def _report_unlinked(self) -> None:
        """Every map that is not linked to its sub-events, as ONE warning (the totals and where the
        full list is) and a ``map_not_linked`` line per map (the whole list: a log field is bounded).
        """
        report = {
            "maps_checked": self.counts["maps_checked"],
            "maps_fully_linked": self.counts["maps_fully_linked"],
            "maps_not_linked": dict(sorted(self.unlinked.items())),
        }
        _write_if_changed(self._report_path(), report)
        if not self.unlinked:
            return
        for map_id, why in sorted(self.unlinked.items()):
            fields: Dict[str, Any] = dict(why)
            observe("map_feature_repairs", "map_not_linked", map=map_id, **fields)
        self._warn_once(
            "unlinked",
            self.unlinked,
            "maps_not_linked",
            f"{len(self.unlinked)} of {self.counts['maps_checked']} maps are not linked to "
            "their sub-events (every map must be): a map has no references, a reference has no "
            "text, its paragraph is not found exactly once in the book's parsed chapters, or no "
            "event holds it, or no sub-event holds it (none, or more than one: ambiguous). Every "
            f"map id is in output/{REPORT_DIR}/map_link_report-<book>.json and on a "
            "map_not_linked line; check that output/content/<book>/chapter*full-parsed.json and -event.json are "
            "present, or re-run Phase 1 for the book",
            maps_not_linked=len(self.unlinked),
            maps_no_references=self.counts["maps_no_references"],
            references_no_text=self.counts["references_no_text"],
            references_unresolved=self.counts["references_unresolved"],
            references_no_event=self.counts["references_no_event"],
            references_no_sub_event=self.counts["references_no_sub_event"],
            references_out_of_scope=self.counts["references_out_of_scope"],
            maps_book_unknown=self.counts["maps_book_unknown"],
            sample=sorted(self.unlinked)[:SAMPLE],
        )


def _repoint_group(rec: Dict[str, Any], moves: Dict[str, Tuple[str, str]]) -> int:
    """Name the new group in this record's mentions of the features that moved. Returns how many."""
    n = 0
    for m in rec.get("map_mentions") or []:
        move = moves.get(str(m.get("MapFeatureID"))) if isinstance(m, dict) else None
        if move and m.get("GroupID") == move[1]:
            m["GroupID"] = move[0]
            n += 1
    return n


def _drop_mentions(rec: Dict[str, Any], fids: Iterable[str]) -> int:
    """Remove the map mentions of these features from the record. Returns how many."""
    keep = [
        m
        for m in rec.get("map_mentions") or []
        if not (isinstance(m, dict) and str(m.get("MapFeatureID")) in set(fids))
    ]
    n = len(rec.get("map_mentions") or []) - len(keep)
    rec["map_mentions"] = keep
    return n


def repair_map_features(
    out: Path, apply_fold: bool = False, book: Optional[str] = None
) -> Dict[str, int]:
    """Run the repair on an output dir. Returns the counts (the run is a no-op when all the
    "changes" counts are 0: ``features_written``, ``maps_written``, ``groups_folded``,
    ``person_mentions_added``). ``apply_fold`` False (the default, ``maps.repair_fold_apply``):
    the fold plan is logged and no group is merged, deleted or released; the provenance, unit
    ``sub_unit`` / ``commander`` / ``PersonID``, person ``map_mentions`` and alias-following
    repoints are still written (see the module docstring). ``book``: only that book's maps (their
    references of that book), features and groups (None / "all": every book)."""
    out = Path(out)
    r = _Repair(out, apply_fold, book or "")
    try:
        r.provenance()
        r.scan_groups()
        r.analyse()
        plan = r.fold_plan()
        r.counts["fold_plan_size"] = sum(len(g) for g in plan.values())
        repoint = {g: t for t, gids in plan.items() for g in gids} if apply_fold else {}
        if not apply_fold:
            r.log_plan(plan)
        r.write_features(repoint)  # first: the features name the real groups before ...
        r.repoint_mentions()
        r.person_mentions()
        r.release_cleared_persons()
        r.release_person_only()
        if apply_fold:
            r.fold(plan)  # ... the map-only groups are deleted, LAST
    except (
        Exception
    ) as e:  # noqa: BLE001 - said here, then raised for the Phase 3 step to count
        observe_error(
            "map_feature_repairs",
            "failed",
            note="the map repair stopped part-way; it is idempotent and a rerun converges, so fix "
            "the cause (the error type names it) and re-run Phase 3",
            error=type(e).__name__,
            detail=str(e)[:200],
        )
        raise
    r.report_left()
    counts: Dict[str, Any] = dict(r.counts)
    observe("map_feature_repairs", "repaired", **counts)
    return {k: int(v) for k, v in counts.items()}
