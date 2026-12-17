"""The key each entity extractor files a name under in its ``index.json`` (ONE rule per entity).

Extractors key their index differently, and a merge or a cleanup that uses another form either
fails to resolve the merged-away name (the duplicate is re-created) or judges a live key stale:

* people, people_groups: ``text_utils.normalize_name`` (folds accents, strips ``. , '``);
* places: the lower-cased name (``places._find_or_create_place``);
* equipment: the name as written (``equipment._create_new_equipment``).

``key_forms`` is every form a key or a name can be compared under (an index written by an older
version may hold any of them).
"""

from typing import Any, Set

from src.utils.text_utils import normalize_name


def index_key(entity: str, name: Any) -> str:
    """The key ``entity``'s extractor uses for ``name`` ("" when the name has no usable key)."""
    text = str(name or "").strip()
    if not text:
        return ""
    if entity in ("people", "people_groups"):
        return normalize_name(text)
    if entity == "places":
        return text.lower()
    return text


def key_forms(name: Any) -> Set[str]:
    """Every comparable form of a name or key: ``normalize_name``, the lower-cased
    underscore-tolerant form and the plain lower-case form (empty forms dropped)."""
    text = str(name or "").strip()
    if not text:
        return set()
    forms = {
        normalize_name(text),
        text.lower().replace("_", " ").strip(),
        text.lower(),
    }
    return {f for f in forms if f}
