"""Wikidata for people (owner 2026-12-15, TODO "Biography provenance, identity and languages"
items 6 and 10).

A person whose English Wikipedia page was accepted has that page's Wikidata item (the page's
``wikibase_item``). From it:

* **Structured facts, no Grok call**: birth / death dates and places, citizenship, military branch
  and rank, political party (P102, with its start / end). They are recorded as their own
  biography source ("Wikidata"), like any other source: never resolved against the others.
* **An identity check** (item 6): a source whose birth or death year disagrees with Wikidata's
  (Albert Speer's Grokipedia page was his son's, born 1934) is flagged on its entry
  (``identity_check``) and logged. Recorded, never filtered (owner: the provenance shows the page).
* **The native-language article** (item 10): for a person whose citizenship is not an
  English-speaking country, the Wikipedia article in the country's language (the item's
  sitelink: Speer -> de.wikipedia "Albert Speer"), extracted the same way as the English one.

Everything fetched goes through the shared Wikimedia client (pacing, back-off, a 403 stops the
run); an outage is TRANSIENT, never "not found". The parsed facts are cached (``wikidata_person``),
not the raw item.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.utils.observe import observe_warn_counted

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
WIKIDATA_PAGE = "https://www.wikidata.org/"
SOURCE = "Wikidata"
NATIVE = "Wikipedia (native language)"
_CACHE = "wikidata_person"
_QID = re.compile(r"^Q[1-9][0-9]{0,11}$")
_LANG = re.compile(r"^[a-z]{2,3}$")

# the properties read, and the biography field each one fills
P_BIRTH, P_DEATH, P_BIRTHPLACE, P_DEATHPLACE = "P569", "P570", "P19", "P20"
P_CITIZEN, P_PARTY, P_BRANCH, P_RANK = "P27", "P102", "P241", "P410"
P_START, P_END = "P580", "P582"
_ITEM_PROPS = (P_BIRTHPLACE, P_DEATHPLACE, P_CITIZEN, P_PARTY, P_BRANCH, P_RANK)
_MAX_LABELS = 50  # one wbgetentities request

# citizenship -> the language of its Wikipedia (the WWII-era states and their successors; every
# id checked against Wikidata's labels 2026-12-16). An English-speaking citizenship needs none.
ENGLISH_COUNTRIES = frozenset(
    {"Q30", "Q145", "Q174193", "Q16", "Q408", "Q664", "Q27", "Q258"}
)
COUNTRY_LANGUAGE = {
    "Q183": "de",  # Germany
    "Q7318": "de",  # Nazi Germany
    "Q41304": "de",  # Weimar Republic
    "Q43287": "de",  # German Empire
    "Q40": "de",  # Austria
    "Q518101": "de",  # First Republic of Austria
    "Q28513": "de",  # Austria-Hungary
    "Q39": "de",  # Switzerland (German Wikipedia: the largest)
    "Q38": "it",  # Italy
    "Q172579": "it",  # Kingdom of Italy
    "Q142": "fr",  # France
    "Q70802": "fr",  # French Third Republic
    "Q69808": "fr",  # Vichy France
    "Q17": "ja",  # Japan
    "Q188712": "ja",  # Empire of Japan
    "Q159": "ru",  # Russia
    "Q15180": "ru",  # Soviet Union
    "Q34266": "ru",  # Russian Empire
    "Q36": "pl",  # Poland
    "Q207272": "pl",  # Second Polish Republic
    "Q55": "nl",  # Netherlands
    "Q29999": "nl",  # Kingdom of the Netherlands
    "Q28": "hu",  # Hungary
    "Q171150": "hu",  # Kingdom of Hungary
    "Q213": "cs",  # Czech Republic
    "Q33946": "cs",  # Czechoslovakia
    "Q214": "sk",  # Slovakia
    "Q218": "ro",  # Romania
    "Q203493": "ro",  # Kingdom of Romania
    "Q219": "bg",  # Bulgaria
    "Q147909": "bg",  # Kingdom of Bulgaria
    "Q36704": "sr",  # Yugoslavia
    "Q191077": "sr",  # Kingdom of Yugoslavia
    "Q224": "hr",  # Croatia
    "Q33": "fi",  # Finland
    "Q20": "no",  # Norway
    "Q35": "da",  # Denmark
    "Q34": "sv",  # Sweden
    "Q41": "el",  # Greece
    "Q148": "zh",  # People's Republic of China
    "Q13426199": "zh",  # Republic of China
    "Q29": "es",  # Spain
    "Q45": "pt",  # Portugal
}


# a Wikipedia language code -> its English name: the ONE vocabulary of a recorded language is the
# name ("German"), as the Phase 0 translation markers and mentions write it
LANGUAGE_NAMES = {
    "en": "English",
    "de": "German",
    "it": "Italian",
    "fr": "French",
    "ja": "Japanese",
    "ru": "Russian",
    "pl": "Polish",
    "nl": "Dutch",
    "hu": "Hungarian",
    "cs": "Czech",
    "sk": "Slovak",
    "ro": "Romanian",
    "bg": "Bulgarian",
    "sr": "Serbian",
    "hr": "Croatian",
    "fi": "Finnish",
    "no": "Norwegian",
    "da": "Danish",
    "sv": "Swedish",
    "el": "Greek",
    "zh": "Chinese",
    "es": "Spanish",
    "pt": "Portuguese",
}


def language_name(code: str) -> str:
    """The English name of a Wikipedia language code (the code itself when not known)."""
    return LANGUAGE_NAMES.get(code, code)


def item_url(qid: str, revision: Optional[int] = None) -> str:
    """The item's page (its permalink when the revision is known)."""
    from src.utils.wikimedia_client import wiki_page_url

    return wiki_page_url(qid, revision, WIKIDATA_PAGE) or f"{WIKIDATA_PAGE}wiki/{qid}"


def valid_qid(qid: Any) -> bool:
    return isinstance(qid, str) and bool(_QID.match(qid))


# ---- fetching ------------------------------------------------------------------------------------


def person_facts(qid: str, subject: str) -> Any:
    """The parsed facts of the item ``qid`` (``parse_item`` + labels), None when the item has none
    or does not exist, or ``search_cache.TRANSIENT`` (an outage: unknown, not a miss). Cached.
    """
    from src.utils.search_cache import TRANSIENT, cache_result, get_cached

    if not valid_qid(qid):
        return None
    cached = get_cached(_CACHE, qid)
    if cached == "NOT_FOUND":
        return None
    if cached:
        try:
            facts = json.loads(cached)
            if isinstance(facts, dict) and facts.get("qid") == qid:
                return facts
        except ValueError:
            pass  # an unreadable entry: fetched again below
    facts = _fetch_facts(qid, subject)
    if facts is TRANSIENT:
        return TRANSIENT
    cache_result(_CACHE, qid, json.dumps(facts, sort_keys=True) if facts else None)
    return facts


def _fetch_facts(qid: str, subject: str) -> Any:
    from src.utils.search_cache import TRANSIENT

    data = _get(
        {"action": "wbgetentities", "ids": qid, "props": "claims|sitelinks|info"},
        subject,
        "entity",
    )
    if data is TRANSIENT or data is None:
        return data
    entity = (data.get("entities") or {}).get(qid)
    if not isinstance(entity, dict) or "missing" in entity:
        return None
    facts = parse_item(qid, entity)
    labels = _labels(_referenced_items(facts), subject)
    if labels is TRANSIENT:
        return TRANSIENT
    facts["labels"] = labels
    return facts


def _get(params: Dict[str, Any], subject: str, summary: str) -> Any:
    from src.utils.wikimedia_client import wikimedia_json_or_transient

    return wikimedia_json_or_transient(
        "wikidata", WIKIDATA_API, params, subject, summary=summary
    )


def _labels(qids: List[str], subject: str) -> Any:
    """{qid: label} for the items the facts point at (one request per 50; an item without an
    English label takes Wikidata's fallback language). An unreadable answer is ``TRANSIENT``: a
    fact without its name is never cached."""
    from src.utils.search_cache import TRANSIENT

    out: Dict[str, str] = {}
    for i in range(0, len(qids), _MAX_LABELS):
        got = _labels_batch(qids[i : i + _MAX_LABELS], subject)
        if got is TRANSIENT:
            return TRANSIENT
        out.update(got)
    return out


def _labels_batch(batch: List[str], subject: str) -> Any:
    from src.utils.search_cache import TRANSIENT

    data = _get(
        {
            "action": "wbgetentities",
            "ids": "|".join(batch),
            "props": "labels",
            "languages": "en",
            "languagefallback": "1",
        },
        subject,
        "labels",
    )
    if data is TRANSIENT or not isinstance(data, dict) or "entities" not in data:
        return TRANSIENT
    out: Dict[str, str] = {}
    for q, ent in (data.get("entities") or {}).items():
        label = clean(((ent or {}).get("labels") or {}).get("en", {}).get("value"), 200)
        if valid_qid(q) and label:
            out[q] = label
    return out


def clean(value: Any, limit: int) -> str:
    """Wikidata / Wikipedia text (user-edited) as one clean line: control and invisible
    characters removed, spacing collapsed, capped."""
    from src.utils.text_utils import collapse_text

    return collapse_text(value, limit) if isinstance(value, str) else ""


# ---- parsing -------------------------------------------------------------------------------------


def _claims(entity: Dict[str, Any], prop: str) -> List[Dict[str, Any]]:
    """The property's statements, the preferred ones only when there are any; deprecated never."""
    raw = ((entity.get("claims") or {}).get(prop)) or []
    claims = [c for c in raw if isinstance(c, dict) and c.get("rank") != "deprecated"]
    preferred = [c for c in claims if c.get("rank") == "preferred"]
    return preferred or claims


def _value(snak: Any) -> Any:
    if not isinstance(snak, dict) or snak.get("snaktype") != "value":
        return None
    return (snak.get("datavalue") or {}).get("value")


def wikidata_date(value: Any) -> Optional[str]:
    """A Wikidata time as ISO text at its own precision: day "1905-03-19", month "1905-03",
    year "1905"; coarser or BCE: None."""
    if not isinstance(value, dict):
        return None
    m = re.match(r"^\+(\d{4})-(\d{2})-(\d{2})T", str(value.get("time") or ""))
    precision = value.get("precision")
    if not m or not isinstance(precision, int) or precision < 9:
        return None
    year, month, day = m.groups()
    if precision >= 11 and day != "00":
        return f"{year}-{month}-{day}"
    if precision >= 10 and month != "00":
        return f"{year}-{month}"
    return year


def _item_id(snak: Any) -> Optional[str]:
    v = _value(snak)
    qid = v.get("id") if isinstance(v, dict) else None
    return qid if valid_qid(qid) else None


def _qualifier_date(claim: Dict[str, Any], prop: str) -> Optional[str]:
    for snak in ((claim.get("qualifiers") or {}).get(prop)) or []:
        d = wikidata_date(_value(snak))
        if d:
            return d
    return None


def _dates(entity: Dict[str, Any], prop: str) -> List[str]:
    """Every distinct date the property states (a disputed date keeps all its values)."""
    out: List[str] = []
    for c in _claims(entity, prop):
        d = wikidata_date(_value(c.get("mainsnak")))
        if d and d not in out:
            out.append(d)
    return out


def _items(entity: Dict[str, Any], prop: str) -> List[Dict[str, Any]]:
    """The items the property points at, each with its start / end when stated."""
    out = []
    for c in _claims(entity, prop)[:20]:
        item = _item_id(c.get("mainsnak"))
        if item:
            entry: Dict[str, Any] = {"id": item}
            for qual, k in ((P_START, "from"), (P_END, "to")):
                d = _qualifier_date(c, qual)
                if d:
                    entry[k] = d
            out.append(entry)
    return out


def parse_item(qid: str, entity: Dict[str, Any]) -> Dict[str, Any]:
    """The facts of one item: dates (``birth_dates`` / ``death_dates``: every stated value, the
    first one as ``birth_date`` / ``death_date``), the items its properties point at, the
    Wikipedia sitelinks ({language: title}) and the revision."""
    facts: Dict[str, Any] = {"qid": qid, "revision": None}
    try:
        facts["revision"] = int(entity.get("lastrevid"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        pass
    for prop, key in ((P_BIRTH, "birth_date"), (P_DEATH, "death_date")):
        dates = _dates(entity, prop)
        if dates:
            facts[key], facts[f"{key}s"] = dates[0], dates
    for prop in _ITEM_PROPS:
        items = _items(entity, prop)
        if items:
            facts[prop] = items
    facts["sitelinks"] = _wikipedia_sitelinks(entity)
    return facts


def _wikipedia_sitelinks(entity: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for site, link in (entity.get("sitelinks") or {}).items():
        lang = str(site)[: -len("wiki")] if str(site).endswith("wiki") else ""
        title = clean(link.get("title") if isinstance(link, dict) else None, 300)
        if _LANG.match(lang) and title:
            out[lang] = title
    return out


def _referenced_items(facts: Dict[str, Any]) -> List[str]:
    seen: List[str] = []
    for prop in _ITEM_PROPS:
        for item in facts.get(prop) or []:
            if item["id"] not in seen:
                seen.append(item["id"])
    return seen


# ---- the facts as a biography answer -------------------------------------------------------------

_STATEMENTS = (
    (P_BIRTHPLACE, "place of birth"),
    (P_DEATHPLACE, "place of death"),
    (P_CITIZEN, "country of citizenship"),
    (P_BRANCH, "military branch"),
    (P_RANK, "military rank"),
    (P_PARTY, "member of political party"),
)


def _named(facts: Dict[str, Any], prop: str) -> List[Tuple[str, Dict[str, Any]]]:
    labels = facts.get("labels") or {}
    return [(labels[i["id"]], i) for i in facts.get(prop) or [] if labels.get(i["id"])]


def _line(label: str, name: str, item: Dict[str, Any]) -> str:
    """One statement as a line of the Wikidata answer's text, "member of political party: Nazi
    Party (1931-03-01 - ?) [Q7320]"."""
    start, end = item.get("from"), item.get("to")
    span = f" ({start or '?'} - {end or '?'})" if start or end else ""
    return f"{label}: {name}{span} [{item['id']}]"


def statement_lines(facts: Dict[str, Any]) -> List[str]:
    """The facts as plain statements: the source text of the Wikidata answer (a recorded
    affiliation cites its line, the same check as a page's sentence)."""
    lines = [
        f"{label}: {d}"
        for key, label in (
            ("birth_dates", "date of birth"),
            ("death_dates", "date of death"),
        )
        for d in facts.get(key) or []
    ]
    for prop, label in _STATEMENTS:
        lines += [_line(label, name, item) for name, item in _named(facts, prop)]
    return lines


def _first(facts: Dict[str, Any], prop: str) -> Optional[str]:
    named = _named(facts, prop)
    return named[0][0] if named else None


def _affiliations(facts: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for prop, kind, role in (
        (P_PARTY, "party", "member"),
        (P_BRANCH, "armed_service", "served in"),
    ):
        label = dict(_STATEMENTS)[prop]
        for name, item in _named(facts, prop):
            aff = {"group": name, "group_kind": kind, "role": role}
            aff.update({k: item[k] for k in ("from", "to") if item.get(k)})
            aff["evidence"] = _line(label, name, item)
            out.append(aff)
    return out


def answer(facts: Dict[str, Any]) -> Dict[str, Any]:
    """The facts in the biography answer's shape (prompts/biography.yaml fields)."""
    out: Dict[str, Any] = {
        "birth_date": facts.get("birth_date"),
        "death_date": facts.get("death_date"),
        "birth_place": _first(facts, P_BIRTHPLACE),
        "death_place": _first(facts, P_DEATHPLACE),
        "nationality": _first(facts, P_CITIZEN),
    }
    branch = _first(facts, P_BRANCH)
    out["ranks"] = [
        {"rank": name, **({"branch": branch} if branch else {})}
        for name, _ in _named(facts, P_RANK)
    ]
    out["group_affiliations"] = _affiliations(facts)
    return {k: v for k, v in out.items() if v}


def native_article(facts: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """(language, title) of the person's native-language Wikipedia article: the language of the
    first non-English-speaking citizenship that has a sitelink - also for a person who later took
    an English-speaking one (Wernher von Braun: Germany, then the US). None without one. A
    non-English citizenship whose language is not known is logged (``COUNTRY_LANGUAGE``).
    """
    sitelinks = facts.get("sitelinks") or {}
    for item in facts.get(P_CITIZEN) or []:
        country = item["id"]
        if country in ENGLISH_COUNTRIES:
            continue
        lang = COUNTRY_LANGUAGE.get(country)
        if lang is None:
            _unknown_country(country, facts)
        elif sitelinks.get(lang):
            return lang, sitelinks[lang]
    return None


def _unknown_country(country: str, facts: Dict[str, Any]) -> None:
    observe_warn_counted(
        "biographies",
        "citizenship_language_unknown",
        key=(country,),
        country=country,
        label=(facts.get("labels") or {}).get(country, "")[:80],
        person_item=facts.get("qid"),
        note="this citizenship has no Wikipedia language in "
        "src/extraction/wikidata_person.COUNTRY_LANGUAGE, so the person's native-language "
        "article was not looked for: add the country's id and language there",
    )


# ---- the identity check ------------------------------------------------------------------------


def _year(v: Any) -> Optional[int]:
    """The year a date starts with ("1905-03-19", "1905"); free text ("19 March 1905") gives
    None, so such a value is not checked (a missed doubt, never a false one)."""
    m = re.match(r"^(\d{4})", str(v or ""))
    return int(m.group(1)) if m else None


IDENTITY_FIELDS = ("birth_date", "death_date")


def _doubts(values: Dict[str, Any], facts: Dict[str, Any]) -> Dict[str, Any]:
    """The fields whose year is more than a year from every year Wikidata states."""
    doubts = {}
    for field in IDENTITY_FIELDS:
        said = _year(values.get(field))
        known = [
            y for y in map(_year, facts.get(f"{field}s") or [facts.get(field)]) if y
        ]
        if said and known and all(abs(said - y) > 1 for y in known):
            # the source's value comes from untrusted page text: cleaned and capped
            says = clean(str(values.get(field)), 80)
            doubts[field] = {"says": says, "wikidata": facts.get(field)}
    return doubts


def identity_check(entries: Iterable[Any], facts: Dict[str, Any], person: str) -> int:
    """Flag every other source entry whose birth or death YEAR disagrees with Wikidata's (more
    than a year apart) - ``identity_check`` on the entry, recorded, never filtered - and log each
    one. The item is the English Wikipedia page's, so a wrong page match is not caught here.
    Returns how many entries were flagged."""
    flagged = 0
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("source") == SOURCE:
            continue
        values = entry.get("values")
        doubts = _doubts(values if isinstance(values, dict) else {}, facts)
        if not doubts:
            entry.pop("identity_check", None)
            continue
        entry["identity_check"] = {
            "against": item_url(facts["qid"], facts.get("revision")),
            "fields": doubts,
        }
        flagged += 1
        observe_warn_counted(
            "biographies",
            "identity_doubt",
            key=(str(entry.get("source")), person[:60]),
            every=1,
            person=person[:60],
            source=entry.get("source"),
            page=str(entry.get("page") or "")[:200],
            fields=",".join(sorted(doubts)),
            note="this source's birth/death year disagrees with Wikidata's: its page may be "
            "another person (recorded, not removed; the entry's identity_check names both). "
            "Open the page and the Wikidata item in the person's output/people/<name>.json "
            "biography_sources; if the page is the wrong person, note it for the data repair",
        )
    return flagged
