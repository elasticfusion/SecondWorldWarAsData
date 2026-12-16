"""How a person's external biography sources are recorded and when each is asked again
(owner 2026-12-15, TODO "Biography provenance, identity and languages" items 1 and 2).

* **Every source's data is recorded; nothing is resolved** (owner: "We should capture all data in
  Grokipedia and Wikipedia. If there are disagreements, we leave that to the user ... DO NOT RESOLVE
  CONFLICTS, simply record the data"). Each source that answers has ONE ``biography_sources`` entry
  holding its whole answer (``values``), every field it gave (``fields_sourced``), the top-level
  fields it was the first to set (``fields_set``) and, per field, the source whose first-recorded
  top-level value it disagrees with (``differs_from``). Top-level ``biographical_profile`` fields
  keep the first value recorded and are never overwritten; list fields are the union.
* **Each source is asked on its own** (``biography_lookups``): a source that answered is not asked
  again; a source that found nothing is asked again after ``enrichment.re_search_after_days``
  (``enrichment_gate.should_re_search``, the one staleness rule); one that failed is asked next run.
  A record from before per-source lookups counts a source listed in ``biography_sources`` as
  answered and judges a miss by the record's ``last_enrichment_search``.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Optional

# Wikidata and the native-language article come from the English Wikipedia page's item, so they
# are asked after it (src/extraction/biography_wikidata.py)
SOURCES = ("Grokipedia", "Wikipedia", "Wikidata", "Wikipedia (native language)")
FOUND, NOT_FOUND, FAILED = "found", "not_found", "failed"
# the biography fields an answer may record (prompts/biography.yaml); anything else in Grok's JSON
# (it comes from untrusted page text) is not kept. references / source_urls are followed or queued,
# never stored.
VALUE_FIELDS = frozenset(
    {
        "birth_date",
        "birth_place",
        "death_date",
        "death_place",
        "nationality",
        "role_type",
        "ranks",
        "units_served",
        "education",
        "military_awards",
        "family",
        "group_affiliations",
        "aliases",
        "biographical_details",
    }
)
# the source a top-level value is credited to when no recorded source set it (the book's own text,
# Phase 2, or a record from before fields_set)
RECORD = "record"


def _has_value(v: Any) -> bool:
    return v not in (None, "", [], {})


def _norm(v: Any) -> Any:
    """A value as compared for ``differs_from``: case, spacing and a trailing full stop ignored."""
    if isinstance(v, str):
        return " ".join(v.replace(".", " ").split()).casefold()
    return v


def _same(a: Any, b: Any) -> bool:
    """Two values that say the same thing: equal once normalised, or one date is the other's prefix
    ("1905" and "1905-03-19")."""
    na, nb = _norm(a), _norm(b)
    if na == nb:
        return True
    return (
        isinstance(na, str)
        and isinstance(nb, str)
        and (na.startswith(nb) or nb.startswith(na))
        and min(len(na), len(nb)) >= 4
        and na[:4].isdigit()
    )


# ---- per-source lookups ------------------------------------------------------------------------


def lookups(bio_profile: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    got = bio_profile.get("biography_lookups")
    return got if isinstance(got, dict) else {}


def record_lookup(
    bio_profile: Dict[str, Any],
    source: str,
    result: str,
    page: Optional[str],
    today: str,
) -> None:
    """Note that ``source`` was asked ``today`` and what came back."""
    entry: Dict[str, Any] = {"asked_at": today, "result": result}
    if page:
        entry["page"] = page
    bio_profile.setdefault("biography_lookups", {})[source] = entry


def _listed(bio_profile: Dict[str, Any], source: str) -> bool:
    return any(
        isinstance(s, dict) and s.get("source") == source
        for s in bio_profile.get("biography_sources") or []
    )


def _recorded_whole(bio_profile: Dict[str, Any], source: str) -> bool:
    """The source has an entry that holds its whole answer (``values``: recorded since people
    2.34). An entry without one was made by the first extraction prompt, which asked for no
    ranks / units / schools of other countries and no group affiliations (the Cunningham case):
    that source is asked once more, and the new entry replaces it."""
    return any(
        isinstance(s, dict) and s.get("source") == source and "values" in s
        for s in bio_profile.get("biography_sources") or []
    )


def _due(source: str, person: Dict[str, Any], bio_profile: Dict[str, Any]) -> bool:
    from src.enrichment.enrichment_gate import should_re_search

    if source == "Wikipedia (native language)":
        from src.extraction.biography_wikidata import native_enabled

        if not native_enabled():
            return False  # switched off: not asked, nothing recorded
    lk = lookups(bio_profile).get(source)
    if lk is None:  # never asked under per-source lookups
        if _listed(bio_profile, source):
            # it answered before (a record from before lookups): not asked again, unless its
            # entry predates the recorded whole answer (the extraction was incomplete)
            return not _recorded_whole(bio_profile, source)
        if person.get("enrichment_status") == "not_found":
            return should_re_search(person)  # both missed at last_enrichment_search
        return (
            True  # never asked, or the other source answered (it was never asked again)
        )
    if lk.get("result") == FOUND:
        return False
    if lk.get("result") == NOT_FOUND:
        return should_re_search({"last_enrichment_search": lk.get("asked_at")})
    return True  # failed: asked next run


def sources_to_ask(person: Dict[str, Any]) -> List[str]:
    """The sources this person is asked of now (``SOURCES`` order)."""
    bio = person.get("biographical_profile") or {}
    return [s for s in SOURCES if _due(s, person, bio)]


def status_after(bio_profile: Dict[str, Any]) -> str:
    """``enriched`` once any source has answered with data (an entry, or a lookup found), else
    ``not_found``."""
    found = any(lk.get("result") == FOUND for lk in lookups(bio_profile).values())
    return "enriched" if found or bio_profile.get("biography_sources") else "not_found"


def stamp_status(
    person: Dict[str, Any], bio_profile: Dict[str, Any], added: bool, flagged: bool
) -> "tuple[str, bool, bool]":
    """Set the person's ``enrichment_status`` (and ``last_enrichment_search``) after a pass.
    ``enriched`` once a source answered (never downgraded); ``not_found`` only when no source
    failed this pass (``flagged``: an outage seen by another step) - an outage leaves the person
    unstamped. Returns (status, stamped, a source was asked today)."""
    from src.utils.clock import utc_today_iso

    today = utc_today_iso()
    asked = [lk for lk in lookups(bio_profile).values() if lk.get("asked_at") == today]
    status = "enriched" if added else status_after(bio_profile)
    if person.get("enrichment_status") == "enriched":
        status = (
            "enriched"  # never downgraded (Phase 2 / book data, or an earlier source)
        )
    failed_now = flagged or any(lk.get("result") == FAILED for lk in asked)
    stamped = status == "enriched" or not failed_now
    if stamped:
        person["enrichment_status"] = status
        if asked:
            person["last_enrichment_search"] = today
    return status, stamped, bool(asked)


# ---- recording a source's answer ---------------------------------------------------------------


def _first_setter(bio_profile: Dict[str, Any], field: str) -> str:
    """The source credited with the current top-level value of ``field``."""
    for s in bio_profile.get("biography_sources") or []:
        if not isinstance(s, dict):
            continue
        # an entry with fields_set (even empty) says exactly what it set; an older one only lists
        # what it gave
        named = s["fields_set"] if "fields_set" in s else s.get("fields_sourced")
        if field in (named or []):
            return str(s.get("source") or RECORD)
    return RECORD


def _differences(
    before: Dict[str, Any],
    values: Dict[str, Any],
    simple_fields: Iterable[str],
    source: str = "",
) -> Dict[str, str]:
    """Per single-value field: the source whose first-recorded value ``values`` disagrees with."""
    out: Dict[str, str] = {}
    for field in simple_fields:
        have, said = before.get(field), values.get(field)
        if _has_value(have) and _has_value(said) and not _same(have, said):
            setter = _first_setter(before, field)
            if setter != source:  # a source asked again does not differ from itself
                out[field] = setter
    spouse, said_spouse = _spouse(before), _spouse(values)
    if (
        _has_value(spouse)
        and _has_value(said_spouse)
        and not _same(spouse, said_spouse)
    ):
        setter = _first_setter(before, "family")
        if setter != source:
            out["family.spouse"] = setter
    return out


def _spouse(profile: Dict[str, Any]) -> Any:
    family = profile.get("family")
    return family.get("spouse") if isinstance(family, dict) else None


def source_entry(
    before: Dict[str, Any],
    after: Dict[str, Any],
    source: str,
    prov: Dict[str, Any],
    values: Dict[str, Any],
    simple_fields: Iterable[str],
) -> Dict[str, Any]:
    """The ``biography_sources`` entry for one source's answer (``before`` / ``after``: the
    profile around the merge of ``values``)."""
    entry: Dict[str, Any] = {
        "source": source,
        "page": prov.get("page"),
        "confidence": prov.get("confidence"),
        "confidence_basis": prov.get("confidence_basis"),
        "fields_sourced": sorted(values),
        "fields_set": sorted(k for k in values if after.get(k) != before.get(k)),
        "values": copy.deepcopy(values),
    }
    diffs = _differences(before, values, simple_fields, source)
    if diffs:
        entry["differs_from"] = diffs
    for key in ("page_title", "retrieved_at", "language", "original_excerpt"):
        if prov.get(key):
            entry[key] = prov[key]
    if prov.get("translated"):
        entry["translated"] = True  # the values are an English rendering of the page
    return entry


def put_entry(bio_profile: Dict[str, Any], entry: Dict[str, Any]) -> None:
    """Add the entry, replacing an earlier one from the same source and page (asked again). An
    answered source is not asked again today (``sources_to_ask``); if one ever is, its new
    ``fields_set`` is measured against a profile that already holds its values."""
    sources: List[Any] = list(bio_profile.get("biography_sources") or [])
    same = [i for i, s in enumerate(sources) if _same_page(s, entry)]
    # the fields the replaced entry was the first to set stay credited to it (an older entry
    # lists them as fields_sourced, which counts as set: its semantic before fields_set existed):
    # the new one is measured against a profile that already holds them
    carried = {f for i in same for f in _set_by(sources[i])}
    entry["fields_set"] = sorted({*(entry.get("fields_set") or []), *carried})
    if same:  # in the replaced entry's place: the order is who set a field first
        sources[same[0]] = entry
        sources = [s for i, s in enumerate(sources) if i not in same[1:]]
    else:
        sources.append(entry)
    bio_profile["biography_sources"] = sources


def _same_page(existing: Any, entry: Dict[str, Any]) -> bool:
    return (
        isinstance(existing, dict)
        and existing.get("source") == entry["source"]
        and existing.get("page") == entry.get("page")
    )


def _set_by(entry: Dict[str, Any]) -> List[str]:
    named = (
        entry["fields_set"] if "fields_set" in entry else entry.get("fields_sourced")
    )
    return [f for f in named or [] if isinstance(f, str)]


def answer_values(enrichment: Dict[str, Any]) -> Dict[str, Any]:
    """The biography values of an extraction: only the prompt's fields (private keys and
    follow-up lists left out), each bounded (``_bounded``)."""
    return {
        k: _bounded(v)
        for k, v in enrichment.items()
        if k in VALUE_FIELDS and _has_value(v)
    }


_MAX_TEXT, _MAX_ITEMS, _MAX_DEPTH = 2000, 50, 4


def _bounded(v: Any, depth: int = 0) -> Any:
    """An untrusted answer value with its strings, lists and nesting capped."""
    if isinstance(v, str):
        return v[:_MAX_TEXT]
    if depth >= _MAX_DEPTH:
        return None
    if isinstance(v, list):
        return [_bounded(x, depth + 1) for x in v[:_MAX_ITEMS]]
    if isinstance(v, dict):
        return {
            str(k)[:80]: _bounded(x, depth + 1) for k, x in list(v.items())[:_MAX_ITEMS]
        }
    if v is None or isinstance(v, (int, float, bool)):
        return v
    return str(v)[:_MAX_TEXT]


# a stated affiliation's fields as stored: strings (Grok may answer a year as a number), capped
_AFF_TEXT = {
    "group": 120,
    "native_name": 120,
    "group_kind": 40,
    "role": 120,
    "from": 40,
    "to": 40,
    "evidence": 500,
}
MAX_AFFILIATIONS = 20  # per answer: one page cannot mint more groups than this
_MAX_ABBREVIATIONS = 10


def _as_text(v: Any, limit: int) -> str:
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return ""
    return " ".join(str(v).split())[:limit]


def _abbreviations(v: Any) -> List[str]:
    items = v if isinstance(v, list) else []
    out = [_as_text(x, 120) for x in items[: _MAX_ABBREVIATIONS * 2]]
    return [x for x in out if len(x) >= 3][:_MAX_ABBREVIATIONS]


def _says(norm_text: str, name: str) -> bool:
    """``name`` (normalised) is whole words of the normalised text."""
    from src.utils import quote_match as qm

    return qm.contains(norm_text, qm.normalize(name))


def _names_in(norm_text: str, names: Iterable[Any]) -> List[str]:
    """The names (at least 3 characters) that are whole words of the normalised text."""
    return [
        n for n in names if isinstance(n, str) and len(n) >= 3 and _says(norm_text, n)
    ]


def _sentence(item: Dict[str, Any], norm_text: str) -> str:
    """The affiliation's normalised sentence when it is in the text, else ""."""
    from src.utils import quote_match as qm

    evidence = item["evidence"]
    if not (item["group"] and evidence) or qm.too_short(evidence):
        return ""
    norm_evidence = qm.normalize(evidence)
    return norm_evidence if qm.contains(norm_text, norm_evidence) else ""


def _named_by_source(
    item: Dict[str, Any], abbreviations: List[str], norm_text: str, norm_evidence: str
) -> Dict[str, Any]:
    """The affiliation's names as the source uses them. At least one of them must be in the
    sentence; the group and native names stand when the page uses them (else the group takes the
    sentence's name and the native name is dropped); only names in the sentence itself become
    abbreviations (the created group's aliases), so a page's other words never do."""
    in_sentence = _names_in(
        norm_evidence, [item["group"], item["native_name"], *abbreviations]
    )
    if not in_sentence:
        return {}
    out: Dict[str, Any] = {k: v for k, v in item.items() if v}
    if not _names_in(norm_text, [item["group"]]):
        out["group"] = in_sentence[0]
    if not _names_in(norm_text, [item["native_name"]]):
        out.pop("native_name", None)
    others = (out["group"], out.get("native_name"))
    rest = [n for n in in_sentence if n not in others]
    if rest:
        out["abbreviations"] = rest
    return out


def _clean_affiliation(
    aff: Any, source: str, page: Optional[str], norm_text: str
) -> Optional[Dict[str, Any]]:
    """One stated affiliation, kept only when its sentence is in the text AND names the group
    (by one of its names): a page cannot pair a real sentence with an arbitrary group.
    """
    if not isinstance(aff, dict):
        return None
    item: Dict[str, Any] = {k: _as_text(aff.get(k), n) for k, n in _AFF_TEXT.items()}
    norm_evidence = _sentence(item, norm_text)
    if not norm_evidence:
        return None
    abbreviations = _abbreviations(aff.get("abbreviations"))
    out = _named_by_source(item, abbreviations, norm_text, norm_evidence)
    if not out:
        return None
    out["source"] = source
    out["implied_from_title"] = False
    if page:
        out["source_page"] = page
    return out


def cite_affiliations(
    values: Dict[str, Any], source: str, page: Optional[str], source_text: str
) -> "tuple[list, int]":
    """The stated affiliations of one answer, each citing its source and page, and how many
    were dropped: one without a group name, without a sentence, or whose sentence is not in the
    text the source gave (``source_text``) is not recorded; at most ``MAX_AFFILIATIONS``.
    """
    from src.utils import quote_match as qm

    raw = values.get("group_affiliations")
    raw = raw if isinstance(raw, list) else []
    norm_text = qm.normalize(source_text)  # once per answer
    kept = [
        a
        for a in (_clean_affiliation(x, source, page, norm_text) for x in raw)
        if a is not None
    ][:MAX_AFFILIATIONS]
    return kept, len(raw) - len(kept)
