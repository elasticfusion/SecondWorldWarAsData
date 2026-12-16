"""Does a Wikipedia / Grokipedia page belong to a group? (owner 2026-12-16, people_groups review)

The first Grokipedia search hit was taken for a group: SHAEF got a fish (sladenia_shaefersi), OKW
a Canadian wine region, OKH an Android library, COSSAC the Cossacks; "Coast Artillery" got the
generic Wikipedia topic "Coastal artillery". The rule, deterministic and without Grok:

* the page TITLE must match one of the group's names: its name, common name, aliases or the
  enrichment's full name (the "expansions"). Words that only qualify (a nation, "the") may differ;
  any other extra or missing word is a different page ("Malta Coast Artillery");
* an ACRONYM (SHAEF, OKW, AEAF) matches only a page that is one of its expansions. A Wikipedia
  page also qualifies when the acronym is one of the words of its own opening text ("... Wehrmacht
  (OKW) ..."): the page names the expansion itself. Grokipedia has no opening text here, so an
  acronym-only group gets no Grokipedia page until its full name is known;
* a country in the title's parenthesis ("XV Corps (India)") must be a country the group fits.

* a short name matches a title that only ADDS echelon / kind / nation words when the number
  agrees ("82d Airborne" = "82nd Airborne Division", "SS Panzer Division Das Reich" = "2nd SS
  Panzer Division Das Reich");
* a Wikipedia page the group's own exact name REDIRECTS to is accepted when the unit is numbered or
  its name is in the page's opening text, and the page places the unit in WWII;
* the page of the unit's PARENT or LINEAGE ("Company A, 116th Infantry" -> "116th Infantry
  Regiment"; "70th Tank Battalion" -> "70th Armor Regiment") is kept as ``related_page``, never as
  the unit's own page.

A page that fails is recorded on the group (``rejected_pages``, with the ``RULES_VERSION`` that
judged it: an entry from an older rules version is judged again, so it is never permanent).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from src.utils.clock import utc_today_iso

#: the version of the matching rules below; a rejected page records it, and one rejected by older
#: rules is checked again. Bump it whenever the rules change.
RULES_VERSION = 2

# words that only qualify a unit's name: the page may have them or not
_QUALIFIERS = frozenset(
    "the of de la united states us u s american america german germany british britain "
    "canadian canada french france soviet russian polish poland italian italy japanese japan "
    "imperial royal ww2 wwii world war ii".split()
)
# nationality code -> the country words a "(Country)" qualifier may use for it
_COUNTRY_WORDS = {
    "USA": {"united", "states", "american", "us", "u"},
    "GBR": {"united", "kingdom", "british", "britain", "uk"},
    "CAN": {"canada", "canadian"},
    "FRA": {"france", "french"},
    "DEU": {"germany", "german", "nazi"},
    "ITA": {"italy", "italian"},
    "JPN": {"japan", "japanese", "imperial"},
    "SUN": {"soviet", "union", "russian", "russia", "ussr"},
    "POL": {"poland", "polish"},
    "AUS": {"australia", "australian"},
    "NZL": {"zealand", "new"},
    "IND": {"india", "indian", "british"},
}
# countries a page title's parenthesis may name besides the ones above ("V Corps (Pakistan)")
_OTHER_COUNTRIES = frozenset(
    "bangladesh pakistan sweden norway finland denmark netherlands belgium spain portugal china "
    "brazil israel turkey greece romania hungary bulgaria yugoslavia czechoslovakia austria "
    "switzerland ireland korea mexico argentina egypt iran iraq syria lebanon ukraine "
    "confederate".split()
)
_ALL_COUNTRY_WORDS = (
    set().union(*_COUNTRY_WORDS.values()) - {"u", "us", "new", "union"}
) | _OTHER_COUNTRIES
_ACRONYM = re.compile(r"^[A-Z0-9][A-Z0-9&./\-]{1,9}$")


_TRANSLIT = str.maketrans(
    {"ü": "ue", "ö": "oe", "ä": "ae", "ß": "ss", "Ü": "Ue", "Ö": "Oe", "Ä": "Ae"}
)
_SPELLING = {
    "centre": "center",
    "defence": "defense",
    "armour": "armor",
    "armoured": "armored",
}
_ORDINALS = {
    w: str(i)
    for i, w in enumerate(
        "first second third fourth fifth sixth seventh eighth ninth tenth".split(), 1
    )
}
# a unit's number is a digit run ("506th", "7.") or a strict Roman numeral ("XLVII", "xxxxvii")
_ROMAN = re.compile(r"^(?:c{0,3})(?:x[cl]|l?x{0,4})(?:i[xv]|v?i{0,4})$")
# words a page title adds to or leaves out of a NUMBERED unit's name without changing the unit:
# its kind and nation (the number and the echelon word identify it)
_KIND_WORDS = frozenset(
    "infantry panzer armored armor tank parachute airborne static volksgrenadier grenadier "
    "mechanized motorized cavalry artillery field engineer combat ss heavy light reserve "
    "wehrmacht heer luftwaffe kriegsmarine".split()
)
_ECHELONS = frozenset(
    "division regiment battalion brigade corps army group command fleet flotilla squadron wing "
    "company battery platoon troop detachment squad".split()
)
_SMALL_ECHELONS = frozenset("company battery platoon troop detachment squad".split())
_PARENT_ECHELONS = frozenset("battalion regiment".split())
# kind words that name one arm: a page for "Tank" and one for "Armor" are the same lineage
_KIND_CANON = {"tank": "armor", "armored": "armor", "armoured": "armor"}


def _fold(text: str) -> str:
    return (
        unicodedata.normalize("NFKD", (text or "").translate(_TRANSLIT))
        .encode("ascii", "ignore")
        .decode()
    ).lower()


def _tokens(text: str) -> Set[str]:
    text = re.sub(r"\([^)]*\)", " ", text.replace("_", " "))
    words = re.findall(r"[a-z0-9]+", _fold(text))
    return {_SPELLING.get(w) or w for w in words}


def _designators(tokens: Set[str]) -> Set[int]:
    """The numbers of a unit's tokens: digit runs, ordinal words, Roman numerals."""
    out: Set[int] = set()
    for t in tokens:
        if t in _ORDINALS:
            out.add(int(_ORDINALS[t]))
        elif re.search(r"\d", t):
            out.update(int(d) for d in re.findall(r"\d+", t))
        elif _ROMAN.match(t):
            out.add(_roman(t))
    return out


def _roman(t: str) -> int:
    vals = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
    total = 0
    for a, b in zip(t, t[1:] + " "):
        total += -vals[a] if b in vals and vals[a] < vals[b] else vals[a]
    return total


def _is_designator(t: str) -> bool:
    return bool(re.search(r"\d", t)) or t in _ORDINALS or bool(_ROMAN.match(t))


def is_acronym(name: str) -> bool:
    """SHAEF, OKW, AEAF, "OB WEST" is not (two words): one upper-case word of 2-10 characters."""
    return bool(_ACRONYM.match((name or "").strip())) and any(c.isalpha() for c in name)


def _forms(n: str) -> List[str]:
    """A name as given, without its bracketed part, and each bracketed abbreviation."""
    plain = " ".join(re.sub(r"\([^)]*\)", " ", n).split())
    abbrs = re.findall(r"\(([A-Z0-9][A-Za-z0-9&./\-]{1,9})\)", n)
    return [" ".join(n.split()), plain, *abbrs]


def group_names(group: Dict[str, Any]) -> List[str]:
    """Every name the group goes by: name, group_name, common_name, aliases, the enrichment's
    full name (a name with a parenthesised abbreviation also gives the name without it).
    """
    ed = group.get("enrichment_data")
    raw: List[Any] = [
        group.get("group_name"),
        group.get("name"),
        group.get("common_name"),
        ed.get("full_name") if isinstance(ed, dict) else None,
    ]
    aliases = group.get("aliases")
    raw += list(aliases) if isinstance(aliases, list) else []
    out: List[str] = []
    for n in raw:
        if isinstance(n, str) and n.strip():
            out += [f for f in _forms(n) if f and f not in out]
    return out


def _signature(tokens: Set[str]) -> str:
    """The letters of the tokens, sorted: "south west" and "southwest" (and "counter
    intelligence" / "counterintelligence") are one name."""
    return "".join(sorted("".join(tokens)))


def _title_matches(title: str, name: str) -> bool:
    want, got = _tokens(name), _tokens(title)
    if not want or not got:
        return False
    if (
        (want - got) <= _QUALIFIERS
        and (got - want) <= _QUALIFIERS
        and bool(want & got - _QUALIFIERS)
    ):
        return True
    if _signature(want - _QUALIFIERS) == _signature(got - _QUALIFIERS):
        return True
    return _same_numbered_unit(want, got) or _adds_only_words(want, got)


def _same_numbered_unit(want: Set[str], got: Set[str]) -> bool:
    """The same NUMBER and echelon, the other words only kind / nation words ("506th Parachute
    Infantry Regiment" = "506th Infantry Regiment"; "914th Regiment" = "914th Grenadier Regiment
    Wehrmacht"; "XLVII" = "XXXXVII"). A name WITHOUT an echelon word also matches a title that
    adds one ("101st Airborne" = "101st Airborne Division"). Another echelon, or any other extra
    word ("175th Ohio Infantry Regiment"), is another unit."""
    nums = _designators(want)
    if not nums or nums != _designators(got):
        return False
    w = {t for t in want if not _is_designator(t)} - _QUALIFIERS
    g = {t for t in got if not _is_designator(t)} - _QUALIFIERS
    if w & _ECHELONS and w & _ECHELONS != g & _ECHELONS:
        return False
    extra = _KIND_WORDS | _QUALIFIERS | (set() if w & _ECHELONS else _ECHELONS)
    return (w ^ g) <= extra


def _adds_only_words(want: Set[str], got: Set[str]) -> bool:
    """A name with no number matches a title that only ADDS echelon / kind / nation words
    ("Panzer Lehr" = "Panzer Lehr Division"), or also a leading number ("SS Panzer Division Das
    Reich" = "2nd SS Panzer Division Das Reich"). The name needs a word of its own that is none of
    those ("Lehr"), and the number-adding form needs a unit word in the name."""
    if _designators(want) or not want <= got:
        return False
    plain = {t for t in want if not _is_designator(t)} - _QUALIFIERS
    if not plain - _KIND_WORDS - _ECHELONS:
        return False
    added = got - want
    numbers = {t for t in added if _is_designator(t)}
    if numbers and not plain & (_KIND_WORDS | _ECHELONS):
        return False
    return (added - numbers) <= _KIND_WORDS | _ECHELONS | _QUALIFIERS


def _kinds(tokens: Set[str]) -> Set[str]:
    return {_KIND_CANON.get(t, t) for t in tokens if t in _KIND_WORDS}


def _own_word(t: str) -> bool:
    """A word that is the unit's own: not a number, echelon, kind or nation word."""
    return not (
        _is_designator(t) or t in _ECHELONS or t in _KIND_WORDS or t in _QUALIFIERS
    )


def _same_arm(want: Set[str], got: Set[str]) -> bool:
    """The unit's own words are the title's, and one's kind words contain the other's."""
    kw, kg = _kinds(want), _kinds(got)
    return {t for t in want if _own_word(t)} == {t for t in got if _own_word(t)} and (
        kw <= kg or kg <= kw
    )


def _parent_shape(wn: Set[int], gn_: Set[int], eg: Set[str]) -> bool:
    """The title is one echelon of the parent kind (a battalion or regiment) with a number of the
    unit's own."""
    return bool(gn_) and gn_ <= wn and len(eg) == 1 and eg <= _PARENT_ECHELONS


def _relation(want: Set[str], got: Set[str]) -> Optional[str]:
    """``"parent"`` / ``"lineage"`` when the title is the page of the unit's parent or of the unit
    it descends from, else None. Same number (a parent's number is one of the unit's), compatible
    kind: a company / battery of the 116th Infantry -> the 116th Infantry Regiment (parent); the
    70th Tank Battalion -> the 70th Armor Regiment (lineage)."""
    wn, gn_ = _designators(want), _designators(got)
    eg = {t for t in got if t in _ECHELONS}
    if not _parent_shape(wn, gn_, eg) or not _same_arm(want, got):
        return None
    ew = {t for t in want if t in _ECHELONS}
    return _relation_of(wn, gn_, ew, eg, bool(_kinds(want) and _kinds(got)))


def _descends(
    wn: Set[int], gn_: Set[int], ew: Set[str], eg: Set[str], has_kinds: bool
) -> bool:
    """The same number and kind at another parent-level echelon (battalion <-> regiment)."""
    return gn_ == wn and has_kinds and ew != eg and bool(ew) and ew <= _PARENT_ECHELONS


def _relation_of(
    wn: Set[int], gn_: Set[int], ew: Set[str], eg: Set[str], has_kinds: bool
) -> Optional[str]:
    """The relation from the numbers and echelons (``_relation``)."""
    small = bool(ew & _SMALL_ECHELONS) and (ew - _SMALL_ECHELONS) <= _PARENT_ECHELONS
    in_regiment = gn_ < wn and ew == {"battalion"} and eg == {"regiment"}
    if small or in_regiment:
        return "parent"  # "Company A, 116th Infantry"; "2nd Battalion, 116th Infantry"
    return "lineage" if _descends(wn, gn_, ew, eg, has_kinds) else None


def related_relation(group: Dict[str, Any], title: str) -> Optional[str]:
    """The relation (``parent`` / ``lineage``) of the page titled ``title`` to the group, or None."""
    got = _tokens(title)
    for n in group_names(group):
        if is_acronym(n):
            continue
        want = {t for t in _tokens(n) if len(t) > 1 or t.isdigit()}
        rel = _relation(want, got - {t for t in got if len(t) == 1 and t.isalpha()})
        if rel:
            return rel
    return None


_NEUTRAL_PAREN = frozenset(
    "wehrmacht heer luftwaffe kriegsmarine ss waffen world war ii ww2 wwii".split()
)


def _group_country_words(group: Dict[str, Any]) -> Set[str]:
    """The country words the group's nationality code and its names give."""
    code = str(group.get("country_of_origin") or group.get("nationality") or "").upper()
    words = set(_COUNTRY_WORDS.get(code, ()))
    for n in group_names(group):
        toks = _tokens(n.replace(".", ""))
        words |= toks & _ALL_COUNTRY_WORDS
        if {"u", "s"} <= _tokens(n):
            words |= _COUNTRY_WORDS["USA"]
    return words


def _country_conflict(group: Dict[str, Any], title: str) -> bool:
    """The title's parenthesis ("V Corps (Pakistan)") names something other than a country the
    group fits. A group with no country of its own (a code or a word in a name) is not judged.
    """
    m = re.search(r"\(([^)]*)\)", title.replace("_", " "))
    if not m:
        return False
    paren = set(re.findall(r"[a-z0-9]+", _fold(m.group(1))))
    own = _group_country_words(group)
    if not (paren & _ALL_COUNTRY_WORDS) or not own:
        return (
            False  # a regional / nickname qualifier ("(Northumbrian)") is not a country
        )
    name_words = set().union(*(_tokens(n) for n in group_names(group)))
    return not (paren & (own | name_words | _NEUTRAL_PAREN))


def page_title(url: str) -> Optional[str]:
    """The article title of a Wikipedia or Grokipedia page URL, or None."""
    from src.extraction.biography_sources import _raw_title

    if not isinstance(url, str):
        return None
    title = _raw_title({"page": url})
    return title.replace("_", " ") or None if isinstance(title, str) else None


def _extract_names_acronym(extract: Optional[str], acronym: str) -> bool:
    """The page's opening text gives the acronym WITH its expansion: "Oberkommando der Wehrmacht
    (OKW)", "OKW (Oberkommando der Wehrmacht)" or "OKW, the high command". The acronym merely
    appearing in the first 400 characters is not enough."""
    head = (extract or "")[:400]
    a = re.escape(acronym)
    lone = rf"(?<![A-Za-z0-9]){a}(?![A-Za-z0-9])"
    word = r"[^\W\d_][\w'’\-.]*"
    patterns = (
        rf"{word}(?:\s+{word}){{1,9}}\s*\(\s*{a}\s*\)",  # X (ACR)
        rf"{lone}\s*\(\s*[A-Z][^()]{{4,120}}\)",  # ACR (X)
        rf"{lone},\s+(?:the|a|an)\s+{word}\s+{word}",  # ACR, the X
    )
    return any(re.search(p, head) for p in patterns)


def _acronym_verdict(
    acronyms: List[str], full: List[str], title: str, extract: Optional[str]
) -> Tuple[bool, str]:
    """The verdict for a page that no full name matched: an acronym matches the page titled by
    it, or (a Wikipedia page) whose opening text gives it with its expansion."""
    if any(_title_matches(title, a) for a in acronyms):
        return True, ""
    if acronyms and extract:
        named = any(_extract_names_acronym(extract, a) for a in acronyms)
        return (True, "") if named else (False, "acronym_not_in_page")
    return False, (
        "acronym_without_expansion" if acronyms and not full else "title_differs"
    )


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", _fold(text.replace("_", " "))))


def _redirect_accepts(
    group: Dict[str, Any],
    names: List[str],
    redirected_from: Optional[List[str]],
    extract: Optional[str],
) -> bool:
    """Wikipedia redirects one of the group's EXACT names to this page, the unit is numbered or its
    name is in the page's opening text, and the page places the unit in WWII ("Third U.S. Army" ->
    "United States Army Central"; "Coast Artillery" -> "Coastal artillery" has no such name).
    """
    if not redirected_from or not extract:
        return False
    from src.extraction.equipment_identity import mentions_wwii

    if not mentions_wwii(extract):
        return False
    sources = {
        _plain(re.sub(r"\s*\(World War II\)\s*$", "", str(r), flags=re.I))
        for r in redirected_from
    }
    lead = f" {_plain(extract)} "
    for n in names:
        if _plain(n) in sources and (
            _designators(_tokens(n)) or f" {_plain(n)} " in lead
        ):
            return True
    return False


def _is_the_page(
    group: Dict[str, Any],
    names: List[str],
    title: str,
    extract: Optional[str],
    redirected_from: Optional[List[str]],
) -> bool:
    """The title is one of the group's full names, or its exact name redirects to the page."""
    full = [n for n in names if not is_acronym(n)]
    if any(_title_matches(title, n) for n in full):
        return True
    return _redirect_accepts(group, names, redirected_from, extract)


def page_matches(
    group: Dict[str, Any],
    title: Optional[str],
    extract: Optional[str] = None,
    redirected_from: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """``(True, "")`` when the page titled ``title`` is this group's; else ``(False, reason)``;
    the reason ``related_parent`` / ``related_lineage`` names the page of the unit's parent /
    lineage (kept as ``related_page``, not rejected)."""
    if not title:
        return False, "no_title"
    if _country_conflict(group, title):
        return False, "country_mismatch"
    names = group_names(group)
    full = [n for n in names if not is_acronym(n)]
    if _is_the_page(group, names, title, extract, redirected_from):
        return True, ""
    relation = related_relation(group, title)
    if relation:
        return False, f"related_{relation}"
    return _acronym_verdict([n for n in names if is_acronym(n)], full, title, extract)


def slug_picker(group: Dict[str, Any]) -> Callable[[str], Optional[str]]:
    """A Grokipedia search-result picker for ``group``: the first result whose slug is the group's
    page (``page_matches``), else None (``first_page_url``)."""
    from src.enrichment.grokipedia import first_page_url

    def _pick(body: str) -> Optional[str]:
        return first_page_url(
            body, matches=lambda slug: page_matches(group, slug.replace("_", " "))[0]
        )

    return _pick


def _known_verdict(group: Dict[str, Any], url: str) -> Optional[Tuple[bool, str]]:
    """The verdict already recorded on the group for ``url``: rejected by the CURRENT rules
    (``rules_version``; an entry from older rules is judged again) or kept as its related page.
    """
    for r in group.get("rejected_pages") or []:
        if (
            isinstance(r, dict)
            and r.get("url") == url
            and r.get("rules_version") == RULES_VERSION
        ):
            return False, "already_rejected"
    return _related_verdict(group, url)


def _related_verdict(group: Dict[str, Any], url: str) -> Optional[Tuple[bool, str]]:
    """``url`` is kept as one of the group's related (parent / lineage) pages: not its own."""
    for rp in [group.get("related_page")] + list(group.get("related_pages") or []):
        if isinstance(rp, dict) and rp.get("url") == url and rp.get("relation"):
            return False, f"related_{rp['relation']}"
    return None


def check_page(
    group: Dict[str, Any],
    url: str,
    extract: Optional[str] = None,
    redirected_from: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """Is the page at ``url`` (a Wikipedia or Grokipedia URL) this group's? A page rejected by the
    CURRENT rules is not; one rejected by older rules is judged again. The page already kept as
    the group's ``related_page`` is not its own."""
    known = _known_verdict(group, url)
    if known:
        return known
    is_grok = isinstance(url, str) and "grokipedia" in url
    return page_matches(
        group,
        page_title(url),
        None if is_grok else extract,
        None if is_grok else redirected_from,
    )


def _keep_related(group: Dict[str, Any], url: str, source: str, relation: str) -> None:
    from src.utils.observe import observe

    entry = {
        "url": url,
        "relation": relation,
        "source": source,
        "rules_version": RULES_VERSION,
    }
    pages = [p for p in group.get("related_pages") or [] if isinstance(p, dict)]
    if not any(p.get("url") == url for p in pages):
        pages.append(entry)  # a second source's page is kept, not dropped
    group["related_pages"] = pages
    if not isinstance(group.get("related_page"), dict):
        group["related_page"] = entry
    observe(
        "groups_wikipedia",
        "related_page_kept",
        status="ok",
        group=_label(group),
        url=str(url)[:160],
        relation=relation,
    )


def _label(group: Dict[str, Any]) -> str:
    return str(group.get("group_name") or group.get("name") or "?")[:60]


def reject_page(group: Dict[str, Any], url: str, source: str, reason: str) -> None:
    """Record the page on the group: a ``related_*`` reason as its ``related_page``, any other as
    rejected (once per rules version; an entry from older rules is replaced)."""
    from src.utils.observe import observe

    if reason.startswith("related_"):
        _keep_related(group, url, source, reason[len("related_") :])
        return
    rejected = [
        r
        for r in (group.get("rejected_pages") or [])
        if not (
            isinstance(r, dict)
            and r.get("url") == url
            and r.get("rules_version") != RULES_VERSION
        )
    ]
    if not any(isinstance(r, dict) and r.get("url") == url for r in rejected):
        rejected.append(
            {
                "url": url,
                "source": source,
                "reason": reason,
                "rules_version": RULES_VERSION,
                "rejected_at": utc_today_iso(),
            }
        )
    group["rejected_pages"] = rejected
    observe(
        "groups_wikipedia",
        "page_rejected",
        status="ok",
        group=_label(group),
        url=str(url)[:160],
        source=source,
        reason=reason,
    )
