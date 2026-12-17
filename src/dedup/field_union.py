"""Carry a merged-away record's fields into its survivor (code-dedup-schemas MAJOR 2).

A merge deletes the loser's file, so anything the survivor does not take over survives only in the
backup. ``union_fields`` takes over everything that is not already handled by the mention / image /
alias unions of ``merge.py``:

* a field the survivor lacks (None, "", [], {}) is FILLED from the loser (never the reverse: the
  survivor's own value is never overwritten);
* two lists are UNIONED by item identity (URLs by ``page_identity.page_key``, images by checksum or
  URL, members / constituent units / names by their text or id, other items by content), result
  lists (``web_results``, ...) by ``result_dedup.dedup_entity`` (same URL = one entry, fields
  filled);
* two dicts are unioned key by key, the same rules;
* two different scalars keep the survivor's; the field is reported as a CONFLICT (returned, and
  said by the caller) because the loser's value then lives only in ``dedup/backups/``: the record
  schemas are closed, so there is no field to hold it;
* a SOURCE BLOCK (``wikipedia_*``, ``grokipedia_*``, ``description`` + ``description_source_url``,
  ``identity_source``, ``lineage_source``) moves whole and only onto a survivor that holds none of
  that block's fields (a survivor with only a ``*_checked_at`` stamp has none); a survivor that has
  the block keeps it whole and a different loser block is reported as a conflict. A statement is
  never paired with another source's url, extract or licence;
* a place's geocode (coordinates and every ``geocode_*`` provenance field) is such a block too: it
  moves only when the loser has coordinates and the survivor has none, and the survivor's whole
  stale geocode block is cleared first.

Pure: no I/O. The caller says the conflicts (``observe``) and writes the record.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Optional

from src.dedup.ref_rebase import ENTITY_DIR_PK
from src.utils.page_identity import page_key
from src.utils.result_dedup import DEDUP_FIELDS, dedup_entity, entry_key

# Fields the merge unions elsewhere (merge._absorb) or that identify / stamp the record itself.
HANDLED = frozenset(
    {
        "event_mentions",
        "map_mentions",
        "images",
        "aliases",
        "biographical_profile",
        "_schema_version",
        "_last_updated",
        "PeopleGroupID",
    }
)
# A record's own names: the loser's name is already kept as an alias, so a different name is not a
# conflict (an empty one is still filled).
NAME_FIELDS = frozenset(
    {
        "name",
        "group_name",
        "current_name",
        "common_name",
        "canonical_name",
        "place_name",
    }
)
# The geocode block of a place: moved together, only onto a survivor without coordinates.
GEOCODE_FIELDS = frozenset(
    {
        "latitude",
        "longitude",
        "coordinates",
        "bounding_box",
        "geo",
        "geo_review",
        "elevation_m",
        "geocoded_at",
        "geocode_attribution",
        "geocode_context",
        "geocode_license",
        "geocode_model",
        "geocode_osm_id",
        "geocode_osm_type",
        "geocode_query",
        "geocode_request_id",
        "geocode_source",
    }
)
# Source blocks other than the wikipedia_* / grokipedia_* prefixes: field -> block.
_BLOCK_OF = {
    "description": "description",
    "description_source_url": "description",
    "identity_source": "identity_source",
    "lineage_source": "lineage_source",
}
# The text field that carries a block's substance: a block whose text is empty is an empty block
# (its url / licence fields describe nothing), so a loser's real text may take its place.
_MAIN_TEXT = {
    "description": ("description",),
    "wikipedia": ("wikipedia_extract",),
    "grokipedia": ("grokipedia_article_text", "grokipedia_text"),
}
_ENRICHED = "enriched"
_URL_KEYS = ("sha256", "url", "contentUrl", "href", "source_url")
_LATLON_DIGITS = 4  # ~11 m: two geocodes of one place closer than this agree


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _bookkeeping(key: str) -> bool:
    """Run-state fields (when a search ran, how many mentions were counted): the survivor's value
    stands and a difference is not a provenance conflict."""
    return (
        key.endswith(("_at", "_hash", "_count"))
        or key.startswith(("openserp_", "summary_", "enrichment_"))
        or key == "last_enrichment_search"
    )


def _text_identity(text: str) -> str:
    text = text.strip()
    if text.lower().startswith(("http://", "https://")):
        return page_key(text) or text
    return text.casefold()


def _url_identity(item: Dict[str, Any]) -> Any:
    for key in _URL_KEYS:
        val = item.get(key)
        if isinstance(val, str) and val:
            return (key == "sha256", _text_identity(val))
    return None


def _scalar_payload(item: Dict[str, Any], id_key: str) -> tuple:
    """The non-empty scalar fields of an id item other than its id and relationship."""
    return tuple(
        sorted(
            (k, repr(v))
            for k, v in item.items()
            if k not in (id_key, "relationship", "role")
            and not _empty(v)
            and not isinstance(v, (dict, list))
        )
    )


def _id_identity(item: Dict[str, Any]) -> Any:
    """An item that names one entity by id and carries no statement of its own (no
    ``original_text``): that id, with its relationship and every other non-empty scalar field (a
    ``{propertyID, value}`` pair is two items when the values differ). None when the item is not
    of that kind."""
    ids = [k for k, v in item.items() if k.endswith("ID") and v and k != "EventID"]
    if not ids or "original_text" in item:
        return None
    key = sorted(ids)[0]
    return (
        key,
        str(item[key]),
        str(item.get("relationship") or item.get("role") or ""),
        _scalar_payload(item, key),
    )


def _dict_identity(item: Dict[str, Any]) -> Any:
    found = _url_identity(item) or _id_identity(item)
    if found:
        return found
    return ("content", repr(sorted((k, repr(v)) for k, v in item.items())))


def item_identity(item: Any) -> Any:
    """What makes two list items one item."""
    if isinstance(item, str):
        return _text_identity(item)
    if isinstance(item, dict):
        return _dict_identity(item)
    return ("value", repr(item))


def _union_lists(have: list, more: list) -> list:
    seen = {item_identity(i) for i in have}
    for item in more:
        ident = item_identity(item)
        if ident not in seen:
            seen.add(ident)
            have.append(copy.deepcopy(item))
    return have


def _same_scalar(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.strip().casefold() == b.strip().casefold()
    return bool(a == b)


def _union_dicts(have: dict, more: dict, path: str, conflicts: List[str]) -> dict:
    for key, val in more.items():
        if key in have:
            have[key] = _union_value(have[key], val, f"{path}.{key}", conflicts)
        elif not _empty(val):
            have[key] = copy.deepcopy(val)
    return have


def _union_value(have: Any, more: Any, path: str, conflicts: List[str]) -> Any:
    """``have`` with ``more`` folded in (``have`` mutated in place where it is a list or dict)."""
    if _empty(more):
        return have
    if _empty(have):
        return copy.deepcopy(more)
    if isinstance(have, dict) and isinstance(more, dict):
        return _union_dicts(have, more, path, conflicts)
    if isinstance(have, list) and isinstance(more, list):
        return _union_lists(have, more)
    if not _same_scalar(have, more) and not _bookkeeping(path.rsplit(".", 1)[-1]):
        conflicts.append(path)
    return have


def _has_coordinates(record: Dict[str, Any]) -> bool:
    from src.utils.semantic_flags import (
        place_latlon,
    )  # imported on use: it reads the config

    lat, lon = place_latlon(record)
    return lat is not None and lon is not None


def _coordinates_differ(primary: Dict[str, Any], secondary: Dict[str, Any]) -> bool:
    """Both records have coordinates and they are not the same place (to ~11 m)."""
    from src.utils.semantic_flags import place_latlon

    lat, lon = place_latlon(primary)
    other_lat, other_lon = place_latlon(secondary)
    if lat is None or lon is None or other_lat is None or other_lon is None:
        return False
    return round(lat, _LATLON_DIGITS) != round(other_lat, _LATLON_DIGITS) or round(
        lon, _LATLON_DIGITS
    ) != round(other_lon, _LATLON_DIGITS)


def _union_geocode(
    primary: Dict[str, Any], secondary: Dict[str, Any], conflicts: List[str]
) -> None:
    """The loser's geocode block (it has coordinates) onto a survivor that has none, after the
    survivor's whole stale geocode block is cleared; a survivor that has coordinates keeps its own
    block whole (a different location is reported as a conflict)."""
    if not _has_coordinates(secondary):
        return
    if not _has_coordinates(primary):
        for key in GEOCODE_FIELDS:
            primary.pop(key, None)
        for key in GEOCODE_FIELDS:
            if not _empty(secondary.get(key)):
                primary[key] = copy.deepcopy(secondary[key])
    elif _coordinates_differ(primary, secondary):
        conflicts.append("coordinates")


def _block_name(key: str) -> Optional[str]:
    """The source block a field belongs to (None: an ordinary field)."""
    if key.startswith("wikipedia_"):
        return "wikipedia"
    if key.startswith("grokipedia_"):
        return "grokipedia"
    return _BLOCK_OF.get(key)


def _loser_blocks(secondary: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """{block: {field: value}} of the loser's non-empty block fields."""
    loser: Dict[str, Dict[str, Any]] = {}
    for key, val in secondary.items():
        block = _block_name(key)
        if block and not _empty(val):
            loser.setdefault(block, {})[key] = val
    return loser


def _block_differs(primary: Dict[str, Any], fields: Dict[str, Any]) -> bool:
    return any(
        not _same_scalar(primary.get(k), v)
        for k, v in fields.items()
        if not _bookkeeping(k)
    )


def _only_stamps(keys: Iterable[str]) -> bool:
    return all(_bookkeeping(k) for k in keys)


def _textless(block: str, record: Dict[str, Any]) -> bool:
    """The block has a main text field and ``record`` holds no text in it."""
    fields = _MAIN_TEXT.get(block)
    return bool(fields) and all(_empty(record.get(k)) for k in fields or ())


def _union_one_block(
    primary: Dict[str, Any],
    block: str,
    fields: Dict[str, Any],
    conflicts: List[str],
) -> None:
    have = [k for k, v in primary.items() if _block_name(k) == block and not _empty(v)]
    takes_over = _only_stamps(have) or (
        _textless(block, primary) and not _textless(block, fields)
    )
    if takes_over:
        for (
            key
        ) in have:  # only stamps or no text: the loser's answer replaces them whole
            primary.pop(key)
        primary.update(copy.deepcopy(fields))
    elif _block_differs(primary, fields):
        conflicts.append(block)


def _union_blocks(
    primary: Dict[str, Any], secondary: Dict[str, Any], conflicts: List[str]
) -> None:
    """Move each source block of the loser whole onto a survivor that holds none of it; a survivor
    that holds it keeps it whole and a different loser block is a conflict (see the module doc).
    A loser block that is only stamps carries nothing over."""
    for block, fields in _loser_blocks(secondary).items():
        if not _only_stamps(fields):
            _union_one_block(primary, block, fields, conflicts)


def _take_enriched(primary: Dict[str, Any], secondary: Dict[str, Any]) -> None:
    """A loser that was enriched brought its sources with it: the survivor is then enriched."""
    if secondary.get("enrichment_status") == _ENRICHED:
        primary["enrichment_status"] = _ENRICHED


def _skipped(key: str, entity: str) -> bool:
    return (
        key in HANDLED
        or key in GEOCODE_FIELDS
        or _block_name(key) is not None
        or key == ENTITY_DIR_PK.get(entity)
        or key == "enrichment_status"
    )


_STAMPS = ("history", "checked_at")


def _content(entry: Any) -> Any:
    """An entry without its observation stamps."""
    if isinstance(entry, dict):
        return {k: v for k, v in entry.items() if k not in _STAMPS}
    return entry


def _stamped(
    idents: Dict[str, str], fields: List[str], *records: Dict[str, Any]
) -> Dict[tuple, Any]:
    """{(field, identity): entry copy} of the entries of ``records`` (the first record wins)."""
    seen: Dict[tuple, Any] = {}
    for record in records:
        for name in fields:
            for entry in record.get(name) or []:
                key = (name, entry_key(entry, idents[name]))
                seen.setdefault(key, copy.deepcopy(entry))
    return seen


def _restore_stamps(
    primary: Dict[str, Any],
    idents: Dict[str, str],
    fields: List[str],
    before: Dict[tuple, Any],
) -> None:
    """Give back the ``history`` / ``checked_at`` of every entry whose content ``dedup_entity``
    left unchanged: re-stamping it would claim an observation that did not happen."""
    for name in fields:
        for entry in primary.get(name) or []:
            if not isinstance(entry, dict):
                continue
            was = before.get((name, entry_key(entry, idents[name])))
            if not isinstance(was, dict) or _content(was) != _content(entry):
                continue
            for stamp in _STAMPS:
                if stamp in was:
                    entry[stamp] = was[stamp]
                else:
                    entry.pop(stamp, None)


def _union_results(
    primary: Dict[str, Any], secondary: Dict[str, Any], entity: str
) -> List[str]:
    """Append the loser's URL-identity result lists (``web_results``, ...) and let
    ``result_dedup`` collapse the same URL into one entry. Entries that come out unchanged keep
    their own ``history`` / ``checked_at``. Returns the fields handled.
    """
    idents = DEDUP_FIELDS.get(entity, {})
    fields = [f for f in idents if f not in HANDLED]
    done = []
    before = _stamped(idents, fields, primary, secondary)
    for name in fields:
        more = secondary.get(name)
        if isinstance(more, list) and more:
            have = primary.get(name)
            primary[name] = (
                list(have) if isinstance(have, list) else []
            ) + copy.deepcopy(more)
            done.append(name)
    if done:
        dedup_entity(primary, entity)
        _restore_stamps(primary, idents, done, before)
    return done


def union_fields(
    primary: Dict[str, Any],
    secondary: Dict[str, Any],
    entity: str,
    skip: Iterable[str] = (),
) -> List[str]:
    """Fold ``secondary``'s fields into ``primary`` (in place). ``entity`` is the entity dir name
    (``places``, ``people_groups``, ...); ``skip``: more fields the caller handled. Returns the
    CONFLICT paths (fields where both records held different values; the survivor's was kept).
    """
    conflicts: List[str] = []
    skipped = set(skip)
    if entity == "places":
        _union_geocode(primary, secondary, conflicts)
    _union_blocks(primary, secondary, conflicts)
    handled_results = set(_union_results(primary, secondary, entity))
    for key, val in secondary.items():
        if _skipped(key, entity) or key in skipped or key in handled_results:
            continue
        if key in NAME_FIELDS:
            if _empty(primary.get(key)):
                primary[key] = copy.deepcopy(val)
            continue
        out = _union_value(primary.get(key), val, key, conflicts)
        if key in primary or not _empty(out):
            primary[key] = out
    _take_enriched(primary, secondary)
    return conflicts


def conflict_note(entity: str, loser_file: str, conflicts: List[str]) -> Optional[str]:
    """Where the loser's differing values are kept (for the observe line), None without any."""
    if not conflicts:
        return None
    return (
        f"the survivor's values were kept for {', '.join(conflicts[:8])}; the merged-away "
        f"record's values are in dedup/backups/{entity}/{loser_file} (review them there if "
        "the survivor looks wrong)"
    )
