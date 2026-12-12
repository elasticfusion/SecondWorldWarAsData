"""Three-way merge of one shared entity record (D27).

Two tasks that run at once each start from the same stored record (the ``base``) and each change
it. ``merge3(base, stored, ours)`` keeps both changes: ``base`` is the copy this task last
downloaded or uploaded, ``stored`` is what is in S3 now (it holds the other task's change), ``ours``
is this task's file. Per field:
  * only one side changed it: that side's value (so a stale copy never reverts the other task);
  * both changed an object or a list: merged inside (objects key by key; lists of objects by the
    object's own id, else by its content; mentions by ``entity_records.mention_identity``; lists of
    strings as sets);
  * both changed one value differently: this task's (counted as a conflict, and reported);
  * one side removed it and the other did not change it: removed; if the other changed it: kept.
``_last_updated`` is the later of the two.
"""

import json
from typing import Any, Callable, Dict, List, Optional, Tuple

_NO = object()  # "the base has no such key"
_DROP = object()  # "this key is removed"


class Stats:
    """What the merge had to decide: ``conflicts`` are values both tasks changed differently."""

    def __init__(self) -> None:
        self.conflicts: List[str] = []

    def conflict(self, path: str) -> None:
        self.conflicts.append(path)


def _empty(v: Any) -> bool:
    return v is None or (isinstance(v, (str, list, dict)) and not v)


def _content(item: Any) -> str:
    return json.dumps(item, sort_keys=True, default=str)


# ids that name an event or a place in the source, not the item itself: items that share one are
# different items (several statements of one event)
_NOT_AN_ITEM_ID = frozenset(
    ("EventID", "Sub-eventID", "SourceSectionID", "ChapterID", "BookID")
)


def _unique_ids(key: str, lists: List[List[Dict[str, Any]]]) -> bool:
    """``key`` is a non-empty string in every item and unique within each list."""
    return all(
        all(isinstance(i[key], str) and i[key] for i in lst)
        and len({i[key] for i in lst}) == len(lst)
        for lst in lists
    )


def _id_key(lists: List[List[Dict[str, Any]]]) -> Optional[str]:
    """An ``...ID`` field present, non-empty and unique in every item of every list, or None."""
    items = [i for lst in lists for i in lst]
    if not items:
        return None
    keys = set.intersection(
        *(
            {k for k in i if k.endswith("ID") and k not in _NOT_AN_ITEM_ID}
            for i in items
        )
    )
    return next((k for k in sorted(keys) if _unique_ids(k, lists)), None)


def _by_key(key: str) -> Callable[[Any], Any]:
    return lambda item: item[key]


def _identity_fn(
    path: str, lists: List[List[Dict[str, Any]]]
) -> Optional[Callable[[Any], Any]]:
    """How two items of these lists are the same item (None: they cannot be told apart)."""
    fn: Callable[[Any], Any]
    last = path.rsplit("/", 1)[-1]
    if last == "event_mentions":
        from src.utils.entity_records import mention_identity

        fn = mention_identity
    elif (
        last == "mentions"
    ):  # a bibliography record's citations: one item per note cited
        from src.utils.entity_records import note_identity

        fn = note_identity
    else:
        key = _id_key(lists)
        fn = _by_key(key) if key else _content
    if _distinct(fn, lists):
        return fn
    # two items alike: not an identity; the content is one only if it is unique too
    return _content if fn is not _content and _distinct(_content, lists) else None


def _distinct(fn: Callable[[Any], Any], lists: List[List[Dict[str, Any]]]) -> bool:
    return all(len({fn(i) for i in lst}) == len(lst) for lst in lists)


def _merge_stored_items(bm, sm, om, path: str, st: "Stats") -> List[Any]:
    """The stored items, each merged with ours, or dropped when we removed it unchanged."""
    out: List[Any] = []
    for ident, s_item in sm.items():
        if ident in om:
            out.append(merge3(bm.get(ident, _NO), s_item, om[ident], f"{path}[]", st))
        elif ident not in bm or s_item != bm[ident]:
            out.append(s_item)  # ours never had it, or the other task changed it
    return out


def _added_items(bm, sm, om) -> List[Any]:
    """Our items that are not stored: new ones, or ones we changed that the other task removed."""
    return [o for i, o in om.items() if i not in sm and not (i in bm and o == bm[i])]


def _keep_all(stored: List[Any], ours: List[Any]) -> List[Any]:
    """Every stored item plus ours that are not stored, counting repeats: two identical items
    in ours stay two."""
    out = list(stored)
    have: Dict[str, int] = {}
    for i in stored:
        have[_content(i)] = have.get(_content(i), 0) + 1
    for i in ours:
        c = _content(i)
        if have.get(c, 0) > 0:
            have[c] -= 1  # matched by a stored item
        else:
            out.append(i)
    return out


def _version_key(v: Any) -> Optional[Tuple[int, ...]]:
    """``2.10`` -> (2, 10): compared by number, not by text. None when it is not a version."""
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return None
    try:
        return tuple(int(p) for p in str(v).strip().split("."))
    except ValueError:
        return None


def _merge_objects(
    base: Any, stored: List[Any], ours: List[Any], path: str, st: "Stats"
):
    b = base if isinstance(base, list) else []
    fn = _identity_fn(path, [b, stored, ours])
    if fn is None:  # items that cannot be told apart: keep every one of them
        return _keep_all(stored, ours)
    bm, om, sm = ({fn(i): i for i in lst} for lst in (b, ours, stored))
    return _merge_stored_items(bm, sm, om, path, st) + _added_items(bm, sm, om)


def _merge_strings(base: Any, stored: List[str], ours: List[str]) -> List[str]:
    b = base if isinstance(base, list) else []
    ours_set, base_set = set(ours), set(b)
    removed = base_set - ours_set
    out = [x for x in stored if x not in removed]
    seen = set(out)
    for x in ours:
        if x not in base_set and x not in seen:
            out.append(x)
            seen.add(x)
    return out


def _all_are(kind: type, *lists: Any) -> bool:
    """Every item of every list that is a list is a ``kind`` (a base that is not a list: no
    items)."""
    return all(
        isinstance(i, kind) for lst in lists if isinstance(lst, list) for i in lst
    )


def _merge_lists(base: Any, stored: List[Any], ours: List[Any], path: str, st: "Stats"):
    if _all_are(dict, base, stored, ours):
        return _merge_objects(base, stored, ours, path, st)
    if _all_are(str, base, stored, ours):
        return _merge_strings(base, stored, ours)
    st.conflict(path)  # mixed or positional values (a coordinate pair): not told apart
    return ours


def _merge_key(
    k: str,
    b: Dict[str, Any],
    stored: Dict[str, Any],
    ours: Dict[str, Any],
    path: str,
    st: "Stats",
) -> Any:
    """The merged value of one key, or ``_DROP`` when it is removed."""
    if k not in ours:  # we removed it, or never had it
        return _DROP if k in b and stored[k] == b[k] else stored[k]
    if k not in stored:  # the other task removed it, or we added it
        return _DROP if k in b and ours[k] == b[k] else ours[k]
    return merge3(b.get(k, _NO), stored[k], ours[k], f"{path}/{k}", st)


def _merge_dicts(
    base: Any, stored: Dict[str, Any], ours: Dict[str, Any], path: str, st: "Stats"
):
    b = base if isinstance(base, dict) else {}
    out: Dict[str, Any] = {}
    for k in [*stored, *(k for k in ours if k not in stored)]:
        value = _merge_key(k, b, stored, ours, path, st)
        if value is not _DROP:
            out[k] = value
    return out


def _newer_version(path: str, stored: Any, ours: Any) -> Any:
    """The greater ``_schema_version`` (never downgrade the stored one), else ``_NO``."""
    if not path.endswith("/_schema_version"):
        return _NO
    sk, ok = _version_key(stored), _version_key(ours)
    if sk is None or ok is None:
        return _NO
    return stored if sk > ok else ours


def _merge_value(base: Any, stored: Any, ours: Any, path: str, st: "Stats") -> Any:
    """Both sides changed a value that is not an object or a list."""
    if (
        path.endswith("/_last_updated")
        and isinstance(stored, str)
        and isinstance(ours, str)
    ):
        return max(stored, ours)
    newer = _newer_version(path, stored, ours)
    if newer is not _NO:
        return newer
    if base is _NO and (_empty(stored) or _empty(ours)):
        return (
            stored if _empty(ours) else ours
        )  # no common ancestor: keep what is filled in
    st.conflict(path or "/")
    return ours


def _both_changed(base: Any, stored: Any, ours: Any, path: str, st: "Stats") -> Any:
    """Both sides changed this value, differently."""
    if isinstance(stored, dict) and isinstance(ours, dict):
        return _merge_dicts(base, stored, ours, path, st)
    if isinstance(stored, list) and isinstance(ours, list):
        return _merge_lists(base, stored, ours, path, st)
    return _merge_value(base, stored, ours, path, st)


def merge3(
    base: Any, stored: Any, ours: Any, path: str = "", st: Optional["Stats"] = None
) -> Any:
    """The merged value (see the module doc). None of the inputs is changed."""
    if path.endswith("/_schema_version") and stored != ours:
        newer = _newer_version(
            path, stored, ours
        )  # never downgrade, whoever changed it
        if newer is not _NO:
            return newer
    if ours == base:
        return stored
    if stored == base or ours == stored:
        return ours
    return _both_changed(base, stored, ours, path, st or Stats())


def merge_records(
    base: Optional[Dict[str, Any]], stored: Dict[str, Any], ours: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[str]]:
    """(merged record, the paths both tasks changed differently)."""
    st = Stats()
    merged = merge3(base if isinstance(base, dict) else {}, stored, ours, "", st)
    # the whole-record shortcuts (only ours changed) skip the per-key rule: never downgrade
    if isinstance(merged, dict) and "_schema_version" in stored | ours:
        newer = _newer_version(
            "/_schema_version",
            stored.get("_schema_version"),
            ours.get("_schema_version"),
        )
        if newer is not _NO:
            merged["_schema_version"] = newer
    return merged, st.conflicts
