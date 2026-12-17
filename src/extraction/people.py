"""People extraction from event data."""

import copy
import json
import logging
import re
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.extraction._entity_common import (
    load_book_metadata,
    load_json_index,
    event_registry_key,
    is_event_processed,
    load_processed_registry,
    parsed_sibling,
    persist_index,
    save_processed_registry,
)
from src.extraction.recall_gap import _text_from_sub_event, record_people_recall_gaps
from src.extraction.starvation_signal import note_empty_fulltext_skip
from src.grok_client import (
    BatchModeCollecting,
    GrokAPIError,
    GrokClient,
    current_book,
)
from src.schemas.version_steps import LEGACY_MENTION_ID_KEYS
from src.utils.entity_records import canonical_event_mention, merge_mentions
from src.utils.ids import new_ulid
from src.utils.json_validator import fix_invalid_ulids
from src.utils.observe import (
    observe,
    observe_anomaly,
    observe_error,
    observe_warn_counted,
)
from src.utils.prompt_loader import get_system_prompt
from src.utils.text_utils import normalize_name, require_name_key
from src.utils.yield_observer import observe_extraction

logger = logging.getLogger(__name__)

# Schema version this module targets — derived from the central per-entity map.
from src.schemas import entity_version as _entity_version

SCHEMA_TARGET = _entity_version("people")

# Compiled regex patterns for performance
_SPECIAL_CHARS_PATTERN = re.compile(r"[^\w\s-]")
_WHITESPACE_PATTERN = re.compile(r"\s+")


# Rank abbreviation normalization
RANK_ABBREVIATIONS = {
    # US/Commonwealth shared
    "Gen.": "General",
    "Gen": "General",
    "Lt. Gen.": "Lieutenant General",
    "Lt Gen": "Lieutenant General",
    "Lt.-Gen.": "Lieutenant General",
    "Maj. Gen.": "Major General",
    "Maj Gen": "Major General",
    "Maj.-Gen.": "Major General",
    "Brig. Gen.": "Brigadier General",
    "Brig Gen": "Brigadier General",
    "Col.": "Colonel",
    "Col": "Colonel",
    "Lt. Col.": "Lieutenant Colonel",
    "Lt Col": "Lieutenant Colonel",
    "Lt.-Col.": "Lieutenant Colonel",
    "Maj.": "Major",
    "Maj": "Major",
    "Capt.": "Captain",
    "Capt": "Captain",
    "Lt.": "Lieutenant",
    "Lt": "Lieutenant",
    "1st Lt.": "First Lieutenant",
    "1st Lt": "First Lieutenant",
    "2nd Lt.": "Second Lieutenant",
    "2nd Lt": "Second Lieutenant",
    "Sgt.": "Sergeant",
    "Sgt": "Sergeant",
    "Cpl.": "Corporal",
    "Cpl": "Corporal",
    "Pvt.": "Private",
    "Pvt": "Private",
    "Adm.": "Admiral",
    "Adm": "Admiral",
    "Vice Adm.": "Vice Admiral",
    "Vice Adm": "Vice Admiral",
    "Rear Adm.": "Rear Admiral",
    "Rear Adm": "Rear Admiral",
    "Cmdr.": "Commander",
    "Cmdr": "Commander",
    "Lt. Cmdr.": "Lieutenant Commander",
    "Lt Cmdr": "Lieutenant Commander",
    # British/Canadian
    "Brig.": "Brigadier",
    "Brig": "Brigadier",
    "Fld. Mshl.": "Field Marshal",
    "FM": "Field Marshal",
    "F.M.": "Field Marshal",
    "Gp. Capt.": "Group Captain",
    "Gp Capt": "Group Captain",
    "Wg. Cdr.": "Wing Commander",
    "Sqn. Ldr.": "Squadron Leader",
    "Flt. Lt.": "Flight Lieutenant",
    # French
    "Gén.": "Général",
    "Mal.": "Maréchal",
    "Cdt.": "Commandant",
    "Cdt": "Commandant",
    "Lcl.": "Lieutenant-Colonel",
    "Cne.": "Capitaine",
    # German
    "Generalfeldmarschall": "Generalfeldmarschall",
    "GFM": "Generalfeldmarschall",
    "Gen.d.Inf.": "General der Infanterie",
    "Gen.d.Art.": "General der Artillerie",
    "Gen.d.Kav.": "General der Kavallerie",
    "Gen.d.Pz.Tr.": "General der Panzertruppen",
    "Generaloberst": "Generaloberst",
    "Generalleutnant": "Generalleutnant",
    "Generalmajor": "Generalmajor",
    "Oberst": "Oberst",
    "Oberstleutnant": "Oberstleutnant",
    "Oberstlt.": "Oberstleutnant",
    "Hptm.": "Hauptmann",
    "Oblt.": "Oberleutnant",
    "SS-Obergruppenführer": "SS-Obergruppenführer",
    "SS-Gruppenführer": "SS-Gruppenführer",
    "SS-Brigadeführer": "SS-Brigadeführer",
    "SS-Oberführer": "SS-Oberführer",
}


def _rank_key(rank: str) -> str:
    """A rank's spelling as looked up: case, dots, hyphens and spacing ignored ("lt. col.",
    "Lt.Col.", "LT-COL" -> "lt col")."""
    return " ".join(re.sub(r"[.\-]", " ", rank).casefold().split())


_RANKS_BY_KEY = {_rank_key(k): v for k, v in RANK_ABBREVIATIONS.items()}


@lru_cache(maxsize=1000)
def _normalize_rank(rank: str) -> str:
    """Normalize rank abbreviations to full names (exact spelling first, then ignoring case,
    dots, hyphens and spacing)."""
    if not isinstance(rank, str):
        return rank
    return RANK_ABBREVIATIONS.get(rank) or _RANKS_BY_KEY.get(_rank_key(rank), rank)


@lru_cache(maxsize=500)
def _normalize_branch(branch: str) -> str:
    """Normalize branch names."""
    branch_map = {
        "US Army": "U.S. Army",
        "U.S Army": "U.S. Army",
        "US Navy": "U.S. Navy",
        "U.S Navy": "U.S. Navy",
        "US Air Force": "U.S. Air Force",
        "U.S Air Force": "U.S. Air Force",
        "US Marine Corps": "U.S. Marine Corps",
        "U.S Marine Corps": "U.S. Marine Corps",
        # owner 2026-12-15 (Barton): one rank was recorded twice, once per spelling
        "United States Army": "U.S. Army",
        "United States Navy": "U.S. Navy",
        "United States Army Air Forces": "U.S. Army Air Forces",
        "US Army Air Forces": "U.S. Army Air Forces",
        "USAAF": "U.S. Army Air Forces",
        "United States Marine Corps": "U.S. Marine Corps",
        "USMC": "U.S. Marine Corps",
        "United States Air Force": "U.S. Air Force",
    }
    return branch_map.get((branch or "").strip(), branch)


@lru_cache(maxsize=1000)
def _normalize_unit(unit: str) -> str:
    """Normalize unit names."""
    unit_map = {
        "OPD, War Department": "Operations Division (OPD), War Department",
        "OPD": "Operations Division (OPD), War Department",
        "Operations Division": "Operations Division (OPD), War Department",
    }
    return unit_map.get(unit, unit)


def _normalize_units(units: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Normalize unit names and carry the structured affiliation fields through."""
    normalized = []
    for u in units:
        norm_unit = _normalize_unit(u.get("unit", ""))
        normalized.append(
            {
                "unit": norm_unit,
                "from": u.get("from"),
                "to": u.get("to"),
                "GroupID": u.get("GroupID"),
                "designation": u.get("designation"),
                "echelon": u.get("echelon"),
                "unit_number": u.get("unit_number"),
            }
        )
    return normalized


def _pick_best_unit(entries: list[Dict[str, Any]]) -> Dict[str, Any]:
    """Pick the richest unit entry from a group of duplicates: prefer the one with both
    dates, then preserve any structured affiliation field present on ANY duplicate, then drop
    None keys so records stay clean (migration-safe)."""

    # Sort by priority: both dates > one date > no dates
    def priority(x):
        has_from = x["from"] is not None
        has_to = x["to"] is not None
        return (
            has_from and has_to,
            has_from or has_to,
            x["from"] or "",
            x["to"] or "",
        )

    best = max(entries, key=priority)
    # Preserve the richest structured affiliation across duplicates: a GroupID
    # or designation present on ANY duplicate should survive onto the kept one.
    for field in ("GroupID", "designation", "echelon", "unit_number"):
        if not best.get(field):
            for e in entries:
                if e.get(field):
                    best[field] = e[field]
                    break
    # Drop keys that are None so records stay clean (migration-safe).
    return {k: v for k, v in best.items() if v is not None}


def _deduplicate_units(units: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Deduplicate and normalize units.

    Priority: Unit with dates > Unit with partial dates > Unit no dates
    """
    if not units:
        return []

    # Normalize all units (carry the structured affiliation fields through)
    normalized = _normalize_units(units)

    # Group by unit name; a unit with no name by its GroupID, else its designation (units with
    # no name but different designations / GroupIDs are different units, never one "" entry)
    groups: Dict[str, list[Dict[str, Any]]] = {}
    for u in normalized:
        key = str(u.get("unit") or u.get("GroupID") or u.get("designation") or "")
        groups.setdefault(key, []).append(u)

    # For each group, keep best entry
    result = []
    for entries in groups.values():
        result.append(_pick_best_unit(entries))

    return result


def _award_date_priority(x: Dict[str, Any]) -> tuple:
    """Most specific date first: full date (YYYY-MM-DD) > year only > no date."""
    date = x.get("date_awarded")
    if not date:
        return (0, "")
    date = str(date)
    return (2 if "-" in date else 1, date)


def _dates_compatible(a: Any, b: Any) -> bool:
    """Two dates may name the same event: either is missing, or one is a prefix of the other
    ("1944" and "1944-06-06")."""
    a, b = str(a or "").strip(), str(b or "").strip()
    return not a or not b or a.startswith(b) or b.startswith(a)


def _same_award(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Two entries of one (award, class) are the SAME award unless their dates conflict or both
    carry a different citation (a second Silver Star keeps its own date / citation)."""
    if not _dates_compatible(a.get("date_awarded"), b.get("date_awarded")):
        return False
    ca = " ".join(str(a.get("citation_text") or "").lower().split())
    cb = " ".join(str(b.get("citation_text") or "").lower().split())
    return not ca or not cb or ca == cb


def _fill_missing(best: Dict[str, Any], others: list[Dict[str, Any]]) -> Dict[str, Any]:
    """``best`` (copied) with every empty key filled from the first ``others`` entry holding it."""
    out = dict(best)
    for o in others:
        for k, v in o.items():
            if v not in (None, "", [], {}) and out.get(k) in (None, "", [], {}):
                out[k] = v
    return out


def _cluster_awards(entries: list[Dict[str, Any]]) -> list[list[Dict[str, Any]]]:
    """Split the entries of one (award, class) into clusters of the same award."""
    clusters: list[list[Dict[str, Any]]] = []
    for a in entries:
        for cluster in clusters:
            if all(_same_award(a, m) for m in cluster):
                cluster.append(a)
                break
        else:
            clusters.append([a])
    return clusters


def _deduplicate_awards(awards: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Deduplicate military awards.

    The same (award, class) with compatible dates and citations is ONE award (the most specific
    date wins; fields another copy holds fill the gaps). Repeat awards with different dates or
    citations stay distinct, so a second Silver Star is not lost.
    """
    groups: Dict[tuple[str, Optional[str]], list[Dict[str, Any]]] = {}
    for a in awards or []:
        groups.setdefault((a.get("award", ""), a.get("class")), []).append(a)

    result = []
    for entries in groups.values():
        for cluster in _cluster_awards(entries):
            best = max(cluster, key=_award_date_priority)
            result.append(_fill_missing(best, [c for c in cluster if c is not best]))
    return result


def _best_rank_entry(dated: list[Dict[str, Any]]) -> Dict[str, Any]:
    """The entry whose date wins: a date compatible with the others ("1944" / "1944-06-06") yields
    the most specific one; only between conflicting dates is the earliest taken."""
    best = dated[0]
    for e in dated[1:]:
        if _dates_compatible(best["date"], e["date"]):
            if len(str(e["date"])) > len(str(best["date"])):
                best = e
        elif str(e["date"]) < str(best["date"]):
            best = e
    return best


def _deduplicate_ranks(ranks: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Deduplicate and normalize ranks.

    One entry per (rank, branch). A rank is first held on its EARLIEST date (the promotion):
    between conflicting dates the earliest wins; among compatible ones ("1944" / "1944-06-06")
    the most specific; a dated entry beats an undated one. Other keys any copy
    carries are kept.
    """
    if not ranks:
        return []

    groups: Dict[tuple[str, Optional[str]], list[Dict[str, Any]]] = {}
    for r in ranks:
        entry = dict(r)
        entry["rank"] = _normalize_rank(r.get("rank", ""))
        entry["branch"] = (
            _normalize_branch(r.get("branch", "")) if r.get("branch") else None
        )
        entry["date"] = r.get("date")
        groups.setdefault((entry["rank"], entry["branch"]), []).append(entry)

    result = []
    for entries in groups.values():
        dated = [e for e in entries if e["date"]]
        best = _best_rank_entry(dated) if dated else entries[0]
        result.append(_fill_missing(best, [e for e in entries if e is not best]))
    return result


# The single-value biographical fields that are FREE TEXT: a model may answer one as a LIST (a
# person with two roles, two birthplace names - 2026-12-09: pietro_badoglio's role_type), and
# the list is kept as comma-separated text, every value in order (the form the biography prompt
# itself uses). Codes, ids and dates (nationality, primary_group_id, birth_date, ...) are NOT
# joined: a list there is not one value, so it still fails validation with its alert.
BIO_TEXT_FIELDS = ("role_type", "birth_place", "death_place", "biographical_details")


def join_text(value: Any) -> Any:
    """A list/tuple of text as one comma-separated string (blanks, None and duplicates dropped,
    order kept; nothing left -> None). Anything else is returned as it is."""
    if not isinstance(value, (list, tuple)):
        return value
    items = [str(v).strip() for v in value if v is not None and str(v).strip()]
    return ", ".join(dict.fromkeys(items)) or None


def normalize_bio_text_fields(record: dict) -> int:
    """Join, IN the record that will be saved, every free-text biographical field answered as a
    list (the model's own copy is checked separately, so the stored record must be fixed here).
    Returns how many fields were joined."""
    bio = record.get("biographical_profile")
    if not isinstance(bio, dict):
        return 0
    joined = 0
    for field in BIO_TEXT_FIELDS:
        if isinstance(bio.get(field), (list, tuple)):
            bio[field] = join_text(bio[field])
            joined += 1
    return joined


class MilitaryAward(BaseModel):
    """Military award or decoration received by a person."""

    award: str
    class_: Optional[str] = Field(default=None, alias="class")
    date_awarded: Optional[str] = None

    # --- Source record / provenance (migration-safe: all optional) ---
    citation_text: Optional[str] = None  # citation (English; translated if needed)
    citation_text_original: Optional[str] = None  # verbatim source text if non-English
    citation_language: Optional[str] = (
        None  # source language (e.g. "German"); provenance
    )
    source_name: Optional[str] = None  # e.g. "American War Library", "Hall of Valor"
    source_url: Optional[str] = None  # per-recipient page the citation came from
    retrieved_date: Optional[str] = None  # ISO-8601 date the source page was fetched
    preserved_path: Optional[str] = None  # where the fetched source page is kept
    verified: Optional[bool] = None  # True only when source recipient matched person
    # Per-source attempt log (source/outcome/error-with-URL/attempted_date) so a later
    # run knows what was tried + why it failed (no blind re-hammering). Optional.
    sourcing_attempts: Optional[list] = None
    # 2.35: the book's award list that names the person (src/extraction/award_lists: EventID,
    # Sub_eventID, book, heading, line) and "(P)" on that line
    listed_in: Optional[dict] = None
    posthumous: Optional[bool] = None

    model_config = ConfigDict(populate_by_name=True)


class MilitaryRank(BaseModel):
    """Military rank held by a person."""

    rank: str
    date: Optional[str] = None
    branch: Optional[str] = None


class UnitServed(BaseModel):
    """Military unit in which a person served.

    ``unit`` is the free-text unit name as written. The structured fields enable
    unit-scoped work (e.g. targeting a unit's own recipients page) without first
    doing full entity resolution, and ``GroupID`` links to the resolved
    people_groups entity once resolution has run.
    """

    unit: str
    from_: Optional[str] = Field(default=None, alias="from")
    to: Optional[str] = None

    # (A) Link to the resolved people_groups entity (ULID), when known. Empty until
    # unit entity-resolution runs; present = authoritative person->unit affiliation.
    GroupID: Optional[str] = Field(
        default=None, description="26-char ULID of the people_groups unit"
    )
    # (B) Structured, normalized unit identity — usable immediately for unit-scoped
    # sourcing even before GroupID resolution:
    designation: Optional[str] = Field(
        default=None, description="Canonical designation, e.g. '9th Infantry Division'"
    )
    echelon: Optional[str] = Field(
        default=None,
        description="Echelon type: division|corps|army|regiment|battalion|company|brigade|group|fleet|squadron|wing",
    )
    unit_number: Optional[str] = Field(
        default=None,
        description="Numeric designator, e.g. '9' for 9th Infantry Division",
    )

    model_config = ConfigDict(populate_by_name=True)


class GroupAffiliation(BaseModel):
    """A person's membership in a people_group that is NOT a military unit — e.g. a
    legislative body (House/Senate), a state/constituency, or a political party.

    Civilians (and officials) can belong to several groups concurrently
    ("Representative John Smith from NJ, a Republican" → House + New Jersey + Republican
    Party). Such memberships are often **implied by a title/honorific**, which is a
    POINT-IN-TIME attribute: a later honorific ("Senator Smith") does NOT prove the
    person held that role in the source's timeframe. Memberships derived from a title
    are therefore born **date-unverified** and must be confirmed by a deliberate
    temporal-validation step before being asserted as fact or trusted as strong
    dedup evidence. See docs/current/features/people/biographical-enrichment.md.
    """

    group: str  # free-text group name ("House of Representatives", "New Jersey", "Republican Party")
    GroupID: Optional[str] = Field(
        default=None, description="26-char ULID of the resolved people_groups entity"
    )
    group_kind: Optional[str] = Field(
        default=None,
        description="legislature|state|party|executive|judiciary|civilian_org",
    )
    # --- Temporal provenance (the honorific-is-point-in-time guard) ---
    implied_from_title: Optional[bool] = Field(
        default=None,
        description="True if derived from a title/honorific/alias rather than stated membership",
    )
    date_verified: Optional[bool] = Field(
        default=None,
        description=(
            "True ONLY after temporal validation confirmed the membership held in the "
            "source timeframe. False/None = NOT yet confirmed — must not be asserted as "
            "fact; weak dedup evidence only."
        ),
    )
    as_of_source_date: Optional[str] = Field(
        default=None,
        description="The source document's date/year the implied membership is 'as of'",
    )
    source_title: Optional[str] = Field(
        default=None, description="The title/honorific the membership was implied from"
    )
    # --- Stated membership from a biography source (2.34) ---
    role: Optional[str] = None  # "member", "Reich Minister", "officer"
    from_date: Optional[str] = Field(default=None, alias="from")
    to_date: Optional[str] = Field(default=None, alias="to")
    native_name: Optional[str] = (
        None  # "Nationalsozialistische Deutsche Arbeiterpartei"
    )
    abbreviations: list[str] = Field(default_factory=list)  # "NSDAP", "Nazi Party"
    evidence: Optional[str] = None  # the source's own sentence that states it
    source: Optional[str] = None  # "Wikipedia" / "Grokipedia"
    source_page: Optional[str] = None  # the page the sentence is on

    model_config = ConfigDict(populate_by_name=True)


class Education(BaseModel):
    """Educational institution attended by a person. ``institution`` may be unknown (a degree or
    year with no named school, e.g. "graduated in law, 1912"): nullable, as the people schema has
    it, so such an entry never makes the whole person record fail validation and go unsaved.
    """

    institution: Optional[str] = None
    degree: Optional[str] = None
    year: Optional[str] = None


class Family(BaseModel):
    """Family information for a person."""

    spouse: Optional[str] = None
    children: list[str] = Field(default_factory=list)


class BiographySource(BaseModel):
    """Source of biographical information."""

    source: str
    page: Optional[str] = None  # Can be single page or range (e.g., "16" or "16-17")
    confidence: Optional[float] = None
    fields_sourced: list[str] = Field(
        default_factory=list,
        description="List of biographical fields sourced from this reference",
    )
    # Provenance links (schema 2.25): the sub-event this bio fact came from (filled at
    # extraction) + the backing bibliography entry (resolved in Phase 3 from the footnote).
    EventID: Optional[str] = None
    Sub_eventID: Optional[str] = None
    BibliographyID: Optional[str] = None
    # 2.34 (owner 2026-12-15: "capture all data ... DO NOT RESOLVE CONFLICTS"): everything this
    # source said, the fields it was first to set at the top level, and per field the source whose
    # (first-recorded) top-level value it disagrees with
    values: Optional[dict] = None
    fields_set: list[str] = Field(default_factory=list)
    differs_from: Optional[dict] = None

    model_config = {"populate_by_name": True}

    @field_validator("page", mode="before")
    @classmethod
    def convert_page_to_string(cls, v):
        """Convert page to string if it's an int."""
        if v is None:
            return None
        return str(v)


class BiographicalProfile(BaseModel):
    """Biographical profile information for a person."""

    birth_date: Optional[str] = None
    birth_place: Optional[str] = None
    death_date: Optional[str] = None
    death_place: Optional[str] = None
    nationality: Optional[str] = Field(
        default=None,
        description=(
            "ISO 3166-1 alpha-3 country code of the person's nationality/citizenship "
            "(e.g. 'USA', 'GBR', 'DEU', 'FRA', 'CAN'). Optional: often not stated in "
            "narrative/OOB sources and may be inferred by enrichment (unit, award, "
            "source) rather than extracted. Do not fabricate at extraction time."
        ),
    )
    nationality_served: Optional[str] = Field(
        default=None,
        description=(
            "ISO 3166-1 alpha-3 code of the POWER the person served under, when it "
            "differs from `nationality` (e.g. a French national in the Waffen-SS = "
            "FRA nationality, DEU served; a Pole in the RAF = POL/GBR). Optional; "
            "leave null when it equals `nationality`."
        ),
    )
    role_type: Optional[str] = None
    primary_group_id: Optional[str] = Field(
        default=None,
        description=(
            "26-char ULID of the person's PRIMARY people_groups unit — a derived, "
            "point-in-time convenience pointer (populated by resolution/dedup, not "
            "extraction). The authoritative, time-aware affiliations remain the "
            "per-unit `units_served[].GroupID` links; this is a shortcut to the "
            "principal one and must never be the sole source of a person->unit link."
        ),
    )
    ranks: list[MilitaryRank] = Field(default_factory=list)
    units_served: list[UnitServed] = Field(default_factory=list)
    group_affiliations: list[GroupAffiliation] = Field(
        default_factory=list,
        description=(
            "Non-unit group memberships (legislature/state/party/etc), possibly "
            "concurrent. Title-implied memberships are date-unverified until a "
            "temporal-validation step confirms them."
        ),
    )
    education: list[Education] = Field(default_factory=list)
    military_awards: list[MilitaryAward] = Field(default_factory=list)
    family: Optional[Family] = None
    aliases: list[str] = Field(default_factory=list)
    biography_sources: list[BiographySource] = Field(default_factory=list)
    # 2.34: per external source, when it was last asked and what came back (found / not_found /
    # failed, with the page): an answered source is not asked again, a miss after the window
    biography_lookups: Optional[dict] = None
    biographical_details: Optional[str] = None

    @field_validator(*BIO_TEXT_FIELDS, mode="before")
    @classmethod
    def _text_list_as_text(cls, value: Any) -> Any:
        """A free-text field answered as a LIST is kept as comma-separated text (``join_text``)."""
        return join_text(value)


class PersonEventMention(BaseModel):
    """Event mention linking a person to a specific event."""

    Event_Name: str
    EventID: str = Field(description="26-character ULID")
    Sub_event_Name: str = Field(alias="Sub-event_Name")
    Sub_eventID: str = Field(description="26-character ULID", alias="Sub-eventID")
    book: Optional[str] = None
    author: Optional[str] = None
    series: Optional[str] = None
    date: Optional[str] = None
    position_at_event: Optional[str] = None
    life_event: Optional[str] = None
    original_text: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True)


class Person(BaseModel):
    """Person entity with biographical information and event mentions."""

    PersonID: Optional[str] = Field(
        default=None,
        description="server-minted (required on the stored record); LLM must NOT supply it",
    )
    name: str
    biographical_profile: Optional[BiographicalProfile] = None
    event_mentions: list[PersonEventMention] = Field(default_factory=list)


class PeopleOutput(BaseModel):
    """Output container for extracted people entities."""

    People: list[Person]


def create_people_prompt(
    sub_event: Dict[str, Any],
    event_id: str,
    event_name: str,
    book: str = "",
    author: str = "",
    series: str = "",
    empty_counter: Optional[dict] = None,
) -> str:
    """Create prompt for people extraction from a sub-event."""
    sub_event_id = sub_event.get("Sub-eventID", "")
    sub_event_summary = sub_event.get("Sub-event_summary", "")
    fulltext = sub_event.get("Sub-event_fulltext", {})

    from src.utils.paragraph_numbers import in_paragraph_order

    text_parts = [text for _key, text in in_paragraph_order(fulltext)]
    text = "\n\n".join(text_parts)

    if not text.strip():
        note_empty_fulltext_skip("people", sub_event_id, empty_counter)
        return ""

    from src.utils.prompt_loader import render_prompt

    prompt = render_prompt(
        "people",
        book=book,
        author=author,
        series=series,
        event_name=event_name,
        event_id=event_id,
        sub_event_summary=sub_event_summary,
        sub_event_id=sub_event_id,
        text=text,
    )

    return prompt


def _name_to_filename(name: str, person_id: str) -> str:
    """Convert person name to safe filename ending in the ULID's random part (the timestamp head
    made two same-millisecond people with alike names share a file; new files only)."""
    from src.extraction.batch_parallel import entity_id_suffix

    # Remove special characters, keep alphanumeric and spaces
    safe_name = _SPECIAL_CHARS_PATTERN.sub("", name)
    # Replace spaces with underscores
    safe_name = _WHITESPACE_PATTERN.sub("_", safe_name)
    # Limit length and add the ULID's random part for uniqueness
    safe_name = safe_name[:50]
    return f"{safe_name}_{entity_id_suffix(person_id)}.json"


def _load_person_file(person_file: Path) -> Dict[str, Any]:
    """Load a person file."""
    with open(person_file, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_person_file(person_file: Path, person_data: Dict[str, Any]) -> bool:
    """Save a person file (via write_json_with_lock: cross-host flock, crash-atomic write, the
    write-time schema guard). False (alerted) when the schema guard blocked it."""
    from src.utils.file_lock import write_json_with_lock

    if write_json_with_lock(person_file, person_data) is False:
        observe_error(
            "people",
            "save_blocked",
            note="the schema guard blocked this person record (see the BLOCKED line above for "
            "the field), so it is NOT saved; fix the cause and re-run Phase 2 people for the "
            "book",
            file=person_file.name,
            book=current_book.get() or "",
        )
        return False
    return True


def _backfill_identity_locked(path: Path, name: str) -> Optional[bool]:
    """Fill a missing ``name`` / ``PersonID`` on the record's CURRENT content under its file lock
    (read-modify-write: a concurrent writer's update is kept). None: not a record (skipped);
    False: nothing missing; True: repaired and saved. Raises ``_BackfillBlocked`` when the write
    guard refused the repair (alerted centrally by ``locked_json``)."""
    from src.utils.file_lock import locked_json

    with locked_json(path) as (rec, save):
        if not isinstance(rec, dict) or not rec:
            return None
        changed = False
        if not rec.get("name"):
            rec["name"] = name
            changed = True
            observe(
                "person",
                "repaired",
                status="ok",
                field="name",
                name=name,
            )
        if not rec.get("PersonID"):
            rec["PersonID"] = new_ulid()
            changed = True
            observe(
                "person",
                "repaired",
                status="ok",
                field="PersonID",
                name=name,
            )
        if not changed:
            return False
        if not save(rec):
            raise _BackfillBlocked(name)
        return True


class _BackfillBlocked(Exception):
    """The schema guard refused an identity repair (the record stays as it was)."""


def backfill_people_identity(people_dir: Path) -> tuple:
    """Repair EXISTING person records missing `name`/`PersonID` in place (MED fix companion).

    Legacy records (pre-HIGH#7 server-side mint) were persisted without a top-level name or
    PersonID — a commander-level entity with no primary key won't resolve in any cross-reference.
    Recover `name` from the filename stem (which IS the normalized name) and MINT a PersonID. Writes
    only records that were missing a field, via the locked read-modify-write path; a write the
    schema guard refused is counted as blocked, not fixed. Returns (scanned, fixed).
    """
    import glob as _glob

    from src.utils.entity_index import strip_id_tail
    from src.utils.entity_records import is_record_file

    scanned = fixed = blocked = 0
    for f in _glob.glob(str(people_dir / "*.json")):
        if not is_record_file(Path(f)):
            continue  # the index, reports and curated lists are not person records
        # the file is "<Name>_<8 id chars>.json": the name is the stem without its id tail
        name = strip_id_tail(Path(f).stem).replace("_", " ").strip()
        try:
            repaired = _backfill_identity_locked(Path(f), name)
        except _BackfillBlocked:
            scanned += 1
            blocked += 1
            continue
        except Exception as e:  # noqa: BLE001 - per-file best-effort
            observe_warn_counted(
                "people",
                "identity_backfill_skipped",
                key=(type(e).__name__,),
                note="a person file could not be read or repaired (unreadable JSON or a disk "
                "error); inspect the file named and restore it from S3 (versioned)",
                file=Path(f).name,
                err=type(e).__name__,
            )
            continue
        if repaired is None:
            continue
        scanned += 1
        if repaired:
            fixed += 1
    if blocked:
        observe_error(
            "people",
            "identity_backfill_blocked",
            note="the schema guard refused some person identity repairs (see the BLOCKED lines "
            "above for the field, e.g. a malformed PersonID the guard will not replace with a "
            "random one); those records still lack name/PersonID: fix the violation and "
            "re-run the backfill",
            blocked=blocked,
        )
    observe(
        "person",
        "identity_backfill",
        status="ok",
        scanned=scanned,
        fixed=fixed,
        blocked=blocked,
    )
    return scanned, fixed


def _merge_list_field(existing: list, new: list, dedupe_func=None) -> list:
    """Merge list fields with optional deduplication function."""
    if dedupe_func:
        return dedupe_func(existing + new)
    # JSON-based deduplication for other fields
    item_set = {json.dumps(item, sort_keys=True) for item in existing}
    for item in new:
        item_json = json.dumps(item, sort_keys=True)
        if item_json not in item_set:
            existing.append(item)
    return existing


def _merge_family(
    existing_family: Dict[str, Any], new_family: Dict[str, Any]
) -> Dict[str, Any]:
    """Merge family information."""
    if not existing_family:
        return new_family
    if not new_family:
        return existing_family

    if not existing_family.get("spouse") and new_family.get("spouse"):
        existing_family["spouse"] = new_family["spouse"]

    existing_children = existing_family.get("children", [])
    new_children = new_family.get("children", [])
    child_set = set(existing_children)
    for child in new_children:
        if child not in child_set:
            existing_children.append(child)
    existing_family["children"] = existing_children
    return existing_family


# The single-value biographical_profile fields a later source may fill when they are missing
# (people extraction and the biography enrichment merge the same list).
BIO_SIMPLE_FIELDS = (
    "birth_date",
    "birth_place",
    "death_date",
    "death_place",
    "nationality",
    "nationality_served",
    "role_type",
    "primary_group_id",
    "biographical_details",
)


def _update_missing_fields(
    existing_bio: Dict[str, Any], new_bio: Dict[str, Any]
) -> None:
    """Update biographical fields if new data exists and old doesn't."""
    for field in BIO_SIMPLE_FIELDS:
        if new_bio.get(field) and not existing_bio.get(field):
            existing_bio[field] = new_bio[field]


def _merge_event_mentions(existing: Dict[str, Any], new_person: Dict[str, Any]) -> None:
    """Append new event mentions onto ``existing`` in place (src/utils/entity_records
    .merge_mentions: the same statement of the same sub-event is one mention)."""
    existing_mentions = existing.get("event_mentions", [])
    merge_mentions(existing_mentions, new_person.get("event_mentions", []))
    existing["event_mentions"] = existing_mentions


def _merge_one_affiliation(have: Dict[str, Any], aff: Dict[str, Any]) -> None:
    """Fold ``aff`` into ``have`` (same group): fill its empty keys; when only ``aff`` is
    date-verified, take its values."""
    if aff.get("date_verified") and not have.get("date_verified"):
        have.update({k: v for k, v in aff.items() if v is not None})
        return
    for k, v in aff.items():
        if have.get(k) in (None, "") and v not in (None, ""):
            have[k] = v


def _merge_group_affiliations(existing: list, new: list) -> list:
    """Union of two ``group_affiliations`` lists by group name (case-insensitive)."""
    merged = [dict(a) for a in existing or [] if isinstance(a, dict)]
    by_name = {str(a.get("group", "")).lower(): a for a in merged}
    for aff in (a for a in new or [] if isinstance(a, dict)):
        have = by_name.get(str(aff.get("group", "")).lower())
        if have is None:
            have = dict(aff)
            merged.append(have)
            by_name[str(aff.get("group", "")).lower()] = have
        else:
            _merge_one_affiliation(have, aff)
    return merged


def _better_lookup(have: Any, lk: Dict[str, Any]) -> bool:
    """``lk`` replaces ``have``: nothing yet, or ``have`` did not answer and ``lk`` answered or
    is later."""
    if have is None:
        return True
    if have.get("result") == "found":
        return False
    later = str(lk.get("asked_at") or "") > str(have.get("asked_at") or "")
    return lk.get("result") == "found" or later


def _merge_biography_lookups(a: Any, b: Any) -> Dict[str, Any]:
    """Per source, the lookup that answered (found) else the latest one: a merged record keeps
    every source's lookup, so an answered source is not asked again."""
    out: Dict[str, Any] = {}
    for got in (x for x in (a, b) if isinstance(x, dict)):
        for source, lk in got.items():
            if isinstance(lk, dict) and _better_lookup(out.get(source), lk):
                out[source] = dict(lk)
    return out


def _merge_bio_lists(existing_bio: Dict[str, Any], new_bio: Dict[str, Any]) -> None:
    """Merge the deduplicated list fields + family + missing scalars of a biographical
    profile, mutating ``existing_bio`` in place (both bios known to be present)."""
    existing_bio["military_awards"] = _merge_list_field(
        existing_bio.get("military_awards", []),
        new_bio.get("military_awards", []),
        _deduplicate_awards,
    )
    existing_bio["ranks"] = _merge_list_field(
        existing_bio.get("ranks", []), new_bio.get("ranks", []), _deduplicate_ranks
    )
    existing_bio["units_served"] = _merge_list_field(
        existing_bio.get("units_served", []),
        new_bio.get("units_served", []),
        _deduplicate_units,
    )
    existing_bio["education"] = _merge_list_field(
        existing_bio.get("education", []), new_bio.get("education", [])
    )
    existing_bio["aliases"] = _merge_list_field(
        existing_bio.get("aliases", []), new_bio.get("aliases", [])
    )
    existing_bio["group_affiliations"] = _merge_group_affiliations(
        existing_bio.get("group_affiliations", []),
        new_bio.get("group_affiliations", []),
    )
    existing_bio["biography_sources"] = _merge_list_field(
        existing_bio.get("biography_sources", []),
        new_bio.get("biography_sources", []),
    )
    lookups = _merge_biography_lookups(
        existing_bio.get("biography_lookups"), new_bio.get("biography_lookups")
    )
    if lookups:
        existing_bio["biography_lookups"] = lookups

    # Merge family
    new_family = new_bio.get("family")
    if new_family:
        existing_family = existing_bio.get("family", {})
        existing_bio["family"] = _merge_family(existing_family, new_family)

    # Update missing fields
    _update_missing_fields(existing_bio, new_bio)


def merge_person(
    existing: Dict[str, Any], new_person: Dict[str, Any]
) -> Dict[str, Any]:
    """Merge new person data into existing person record (public: the dedup merge uses it)."""
    # Add new event mentions (deduplicate by Sub_eventID)
    _merge_event_mentions(existing, new_person)
    # the merged-away record's photos (its file is deleted: they would lose their only record)
    from src.utils.entity_records import merge_images

    merge_images(existing, new_person)

    # Merge biographical profile if new data is more complete
    new_bio = new_person.get("biographical_profile")
    existing_bio = existing.get("biographical_profile")

    if new_bio and existing_bio:
        _merge_bio_lists(existing_bio, new_bio)
    elif new_bio:
        existing["biographical_profile"] = new_bio

    return existing


_merge_person = merge_person  # the name the extraction code and its tests use


def _check_if_processed(event_file: Path, people_dir: Path) -> bool:
    """Check if event file has already been processed. Returns True if processed."""
    processed = load_processed_registry(people_dir, "people")
    # the people registry lives in output/people/, shared by every book (not per-book)
    if is_event_processed(processed, event_file, per_book=False):
        from src.utils.config import should_reprocess

        if not should_reprocess("people"):
            logger.info(
                f"Event already processed for people extraction: {event_file.name}"
            )
            return True

    return False


# Phase-2 people-enrichment coverage counters (observability). A wholesale no-op (0 of N people
# enriched) previously produced ZERO aggregate signal — only per-person lines when the path ran —
# so an enrichment regression was invisible. Emitted as an `enrich.summary` rollup per run with a
# 0-of-N anomaly warning. Both the sync (_process_person) and batch (_enrich_person_batch_apply)
# paths funnel through _enrich_person_phase2, so counting there covers both.
#
# TASK-LOCAL via ContextVar (mirrors grok_client.current_book): chapters run CONCURRENTLY
# (asyncio.gather, max_parallel=3), so a shared module dict would interleave — one chapter's reset
# zeroing another's in-flight counts. A ContextVar gives each async task (and the sync path) its own
# counter dict, so resets/summaries never cross chapters.
_enrich_counts: ContextVar[Dict[str, int]] = ContextVar("enrich_counts")


def _reset_enrich_counts() -> None:
    _enrich_counts.set(
        {
            "total": 0,
            "enriched": 0,
            "skipped": 0,
            "already": 0,
            "collecting": 0,
            "errors": 0,
        }
    )


def _bump_enrich(key: str) -> None:
    """Increment a task-local enrichment counter (fail-safe: a missing/unset context is a no-op)."""
    c = _enrich_counts.get(None)
    if c is not None and key in c:
        c[key] += 1


def _emit_enrich_summary(path: str) -> None:
    """Emit the phase-level people-enrichment coverage rollup + a 0-of-N anomaly warning."""
    c = _enrich_counts.get(None)
    if c is None:  # summary called without a prior reset — nothing to report
        return
    observe(
        "enrich",
        "summary",
        status="ok",
        entity="person",
        path=path,
        total=c["total"],
        enriched=c["enriched"],
        skipped=c["skipped"],
        already_enriched=c.get("already", 0),
        collecting=c["collecting"],
        errors=c["errors"],
    )
    # Anomaly: people NEEDED enrichment (not already enriched and fresh) but NONE was enriched or
    # queued -> the enrichment path is effectively dead (the class of bug that hid before). A run
    # whose people were all enriched already is not an anomaly (2026-12-08: total=1 skipped=1
    # alerted as "zero_enriched" - a benign alert). Only ``already`` (the already-enriched gate)
    # is subtracted: ``skipped`` also counts lookups that found nothing or failed, which is the
    # dead path this alert exists to catch.
    needed = c["total"] - c.get("already", 0)
    if needed > 0 and c["enriched"] == 0 and c["collecting"] == 0:
        observe_anomaly(
            "enrich",
            "zero_enriched",
            entity="person",
            path=path,
            extracted=c["total"],
            needed=needed,
            enriched=0,
            collecting=0,
            note="people were extracted but none enriched or queued; enrichment may be "
            "disabled or broken. Check the enrichment config and logs, then re-run",
        )


def _observe_enrich_persisted(person_data: dict, enriched_now: bool) -> None:
    """Emit the ``enrich.persisted`` OBSERV line (counterpart to ``enrich.collecting``).

    ``enriched_now`` distinguishes "this call populated it" from a short-circuit
    (already-enriched / fresh not-found); has_bio=0 means fetched/returned but no
    profile. Shared by the serial and the bounded-parallel fetch paths so the
    observability is identical regardless of which path ran.
    """
    bio = person_data.get("biographical_profile") or {}
    n_sources = len(bio.get("biography_sources", []) or []) if bio else 0
    observe(
        "enrich",
        "persisted",
        status="ok",
        entity="person",
        name=person_data.get("name", "?"),
        enriched_now=(1 if enriched_now else 0),
        has_bio=(1 if bio else 0),
        sources=n_sources,
    )


def _enrich_person_phase2(
    person_data: dict, grok_client, prefetched: bool = False
) -> None:
    """Phase-2 Grokipedia/Wikipedia enrichment of a person dict IN PLACE, before the
    native people save path commits it. Fail-safe: a fetch error (or batch-mode
    collection) must never abort extraction — log + continue so the un-enriched record
    still saves and Phase 2 proceeds.

    ``prefetched=True`` means the bounded-parallel pre-fetch pass already ran
    ``enrich_person_from_sources`` (and already bumped the counters + emitted
    ``enrich.persisted``) on this record's data, so the serial persist step must
    NOT fetch or count again — it is a no-op here (the enriched dict just saves).
    """
    if grok_client is None:
        return
    if prefetched:
        return
    _bump_enrich("total")
    try:
        from src.extraction.enrich_biographies import (
            _is_already_enriched,
            enrich_person_from_sources,
        )

        if _is_already_enriched(person_data):
            # no fetch, not a failed lookup; it is ALSO counted "skipped" below (the parallel
            # path counts it so, and the enrichment anomaly check reads both counters)
            _bump_enrich("already")  # gated inside: no fetch, not a failed lookup
        enriched_now = enrich_person_from_sources(person_data, grok_client)
        _bump_enrich("enriched" if enriched_now else "skipped")
        _observe_enrich_persisted(person_data, bool(enriched_now))
    except BatchModeCollecting:
        # Batch COLLECT pass: the enrichment request was queued, not answered. MUST propagate so the
        # person is NOT saved as "done"/un-enriched — the RETRIEVE pass then applies the batch result
        # and persists biographical_profile. Swallowing this (broad except below) was why people bio
        # enrichment was 0/N (same class as the optional-entity-zero bug).
        _bump_enrich("collecting")
        observe(
            "enrich",
            "collecting",
            status="ok",
            entity="person",
            name=person_data.get("name", "?"),
        )
        raise
    except (
        Exception
    ) as e:  # noqa: BLE001 - enrichment is additive; never block extraction
        _bump_enrich("errors")
        observe_warn_counted(
            "people",
            "enrich_skipped",
            key=(type(e).__name__,),
            note="a person's Phase-2 enrichment failed, so the record is saved without it (it "
            "is enriched on its next mention); if err repeats, fix its cause",
            person=str(person_data.get("name", "?"))[:60],
            err=type(e).__name__,
        )


def _validate_person_or_alert(record: dict, where: str, file: str) -> bool:
    """True when ``record`` is a valid Person; otherwise alert (what to do) and False, so the
    caller does not save it. Free-text fields answered as lists are joined in ``record`` first
    (``normalize_bio_text_fields``): the caller saves ``record``, not the validated copy.
    """
    joined = normalize_bio_text_fields(record)
    if joined:
        observe(
            "people",
            "text_list_joined",
            status="ok",
            where=where,
            file=file,
            fields=joined,
        )
    try:
        Person(**record)
        return True
    except (
        Exception
    ) as e:  # noqa: BLE001 - pydantic ValidationError or a bad field type
        observe_error(
            "people",
            "person_invalid",
            note="the person record failed validation after merge/enrichment, so it was NOT "
            "saved (the stored record is unchanged); fix the field named in err or the Person "
            "model, then re-run Phase 2 people for the book",
            where=where,
            file=file,
            person_id=str(record.get("PersonID") or ""),
            err=f"{type(e).__name__}: {str(e)[:300]}",
            book=current_book.get() or "",
        )
        return False


def _enrich_person_batch_apply(
    entity_file: Path, grok_client: Optional[GrokClient]
) -> None:
    """Phase-2 Grokipedia/Wikipedia enrichment for a person FINALIZED on the batch
    RETRIEVE/apply path (batch_parallel._process_entity_obj). The generic batch path
    creates/saves the person record without enrichment — unlike the synchronous
    ``_process_person`` path which enriches via ``_enrich_person_phase2`` before save.

    The record is read WITHOUT a lock and enriched on a copy (the network lookups take minutes
    and must not block other writers of the file); the fields enrichment changed are then written
    onto the CURRENT record under the file lock (``persist_delta``), so a concurrent
    writer's update is kept. Same ``_is_already_enriched`` gate, so a person is never enriched
    twice.

    Fail-safe: any enrichment error (including a batch-mode collect) must NEVER abort
    extraction — the already-saved (un-enriched) record is left intact.
    """
    if grok_client is None:
        return
    from src.utils.record_delta import persist_delta
    from src.schemas.schema_contract import read_for_update

    try:
        try:
            data = _load_person_file(entity_file)
        except FileNotFoundError:
            return  # merged away since it was written; nothing to enrich
        data, skip = read_for_update(data, SCHEMA_TARGET, logger, entity_file.name)
        if skip or not isinstance(data, dict) or not data.get("name"):
            return
        before = copy.deepcopy(data)
        # _enrich_person_phase2 is itself fail-safe (swallows fetch errors) and
        # re-raises BatchModeCollecting; catch that here so a collect never aborts
        # the batch apply — the un-enriched record stays saved.
        try:
            _enrich_person_phase2(data, grok_client)
        except BatchModeCollecting:
            observe(
                "enrich",
                "collecting",
                status="ok",
                entity="person",
                path="batch",
                name=data.get("name", "?"),
            )
            return
        if not _validate_person_or_alert(data, "batch_apply", entity_file.name):
            return
        persist_delta(entity_file, before, data, entity_file.parent.name)
    except (
        Exception
    ) as e:  # noqa: BLE001 - enrichment is additive; never block extraction
        observe_warn_counted(
            "people",
            "batch_enrich_skipped",
            key=(type(e).__name__,),
            note="a person's Phase-2 enrichment failed and was not saved (the record is "
            "unchanged and is enriched again on its next mention); if err repeats, fix its cause",
            file=entity_file.name,
            err=type(e).__name__,
        )


def _mint_person_ids(person: dict, person_id: str) -> None:
    """Mint the server-side PersonID (HIGH#7a), logging when an LLM-supplied value was replaced, and
    drop any mention id the LLM sent. Mutates ``person`` in place."""
    llm_person_id = person.get("PersonID")
    person["PersonID"] = person_id
    if llm_person_id and llm_person_id != person_id:
        observe(
            "id",
            "minted",
            status="ok",
            entity="person",
            field="PersonID",
            replaced_llm_value="1",
        )
    # No mention carries an id of its own (owner D38), and an LLM-sent DateID is never trusted (a
    # date link is set from the real dates index): such values are dropped, and counted.
    for _m in person.get("event_mentions", []) or []:
        if isinstance(_m, dict):
            for _key in (*LEGACY_MENTION_ID_KEYS, "DateID"):
                if _m.pop(_key, None):
                    observe(
                        "id",
                        "dropped",
                        status="ok",
                        entity="person",
                        field=_key,
                        replaced_llm_value="1",
                    )


def _merge_with_identity(
    existing: dict, person: dict, name: str, person_id: str
) -> dict:
    """``_merge_person`` plus the integrity guard (MED fix): a person record MUST have name +
    PersonID. Legacy records (pre-HIGH#7) and the merge path could leave the survivor without
    them (merge keeps ``existing``, which may predate the server-side mint); backfill from the
    known name + minted id so no nameless/ID-less person persists."""
    merged = _merge_person(existing, person)
    if not merged.get("name"):
        merged["name"] = name
        observe(
            "person",
            "repaired",
            status="ok",
            field="name",
            name=name,
        )
    if not merged.get("PersonID"):
        merged["PersonID"] = person_id
        observe(
            "person",
            "repaired",
            status="ok",
            field="PersonID",
            name=name,
        )
    return merged


def _update_existing_person(
    person_file: Path,
    person: dict,
    name: str,
    person_id: str,
    grok_client: Optional[GrokClient],
    prefetched: bool = False,
) -> bool:
    """Merge ``person`` into the existing record, enrich, validate, and save (native people save
    path). True when the record was saved; False (alerted) when it was not.

    The slow Phase-2 network enrichment (~3 min/person) runs on a COPY of the merged record with
    NO lock held. The save then re-reads the record under the file lock, re-merges ``person`` and
    sets only the fields the enrichment changed (stale-snapshot fix: a concurrent writer's update
    survives). BatchModeCollecting from the enrichment propagates before anything is written.

    ``prefetched``: the bounded-parallel fetch already enriched ``person``; the merge carries that
    bio into the record and ``_enrich_person_phase2`` is a no-op (already counted).
    """
    from src.schemas.schema_contract import read_for_update
    from src.utils.file_lock import locked_json
    from src.utils.record_delta import apply_delta

    # Read the historical record under this module's schema contract: a FUTURE-schema record is
    # skipped gracefully (code not built for it); older records merge best-effort.
    snapshot, skip = read_for_update(
        _load_person_file(person_file), SCHEMA_TARGET, logger, name
    )
    if skip:
        return False
    # Enrichment sees the merged view (so an already-enriched person is skipped) but only its
    # delta is applied under the lock. Deep copies: the merge shares nested objects with `person`.
    view = _merge_with_identity(
        copy.deepcopy(snapshot), copy.deepcopy(person), name, person_id
    )
    before = copy.deepcopy(view)
    _add_list_awards(view)  # before enrichment: its award-citation lookup sees them
    _enrich_person_phase2(view, grok_client, prefetched=prefetched)

    with locked_json(person_file) as (fresh, save):
        fresh, skip = read_for_update(fresh, SCHEMA_TARGET, logger, name)
        if skip:
            return False
        merged = _merge_with_identity(fresh, person, name, person_id)
        apply_delta(merged, before, view)
        if not _validate_person_or_alert(merged, "update_existing", person_file.name):
            return False
        # a refused save is alerted centrally (file_lock update_refused): not counted as updated
        return bool(save(merged))


def _add_list_awards(person: dict) -> None:
    """The awards the book's award lists give this person (src/extraction/award_lists)."""
    from src.extraction.award_lists import add_list_awards

    add_list_awards(person)


def _create_new_person(
    person: dict,
    people_dir: Path,
    index: dict,
    name: str,
    name_key: str,
    person_id: str,
    grok_client: Optional[GrokClient],
    prefetched: bool = False,
) -> bool:
    """Create a brand-new person file + index entry (enrich before save). Mutates ``index``.
    False when the file was not saved (alerted): it is then not indexed.

    ``prefetched``: the bounded-parallel fetch already enriched ``person`` (and
    counted it), so ``_enrich_person_phase2`` is a no-op and only the serial save
    + index update run here.
    """
    filename = _name_to_filename(name, person_id)
    person_file = people_dir / filename
    _add_list_awards(person)  # before enrichment: its award-citation lookup sees them
    _enrich_person_phase2(person, grok_client, prefetched=prefetched)
    normalize_bio_text_fields(
        person
    )  # a list answered for a free-text field: kept as text
    if not _save_person_file(person_file, person):
        return False
    index[name_key] = filename
    logger.debug("  Created: %s", name)
    return True


def _update_if_stored(
    person_file: Path,
    person: dict,
    name: str,
    person_id: str,
    grok_client: Optional[GrokClient],
    prefetched: bool,
) -> Optional[bool]:
    """``_update_existing_person`` when the indexed file is stored: its result, or None when
    the file is not there (merged away, even between the check and the read: the caller then
    creates the person). A stored file that is not valid JSON is reported once as corrupt
    (``record.corrupt``) and nothing is saved (False)."""
    from src.utils.entity_records import report_corrupt

    if not person_file.exists():
        return None
    try:
        return _update_existing_person(
            person_file, person, name, person_id, grok_client, prefetched
        )
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as e:
        report_corrupt(person_file, "people.update", e)
        return False


def _process_person(
    person: dict,
    people_dir: Path,
    index: dict,
    grok_client: Optional[GrokClient] = None,
    prefetched: bool = False,
) -> tuple[bool, bool]:
    """Process a single person. Returns (is_new, is_updated).

    ``prefetched``: the per-person network enrichment already ran in the
    bounded-parallel pre-fetch pass, so the serial persist here skips re-fetching
    (see ``_enrich_person_phase2``).
    """
    name = person["name"]
    # HIGH#7a: PersonID is a NEW entity id — MINT it server-side, never trust the LLM's value.
    # (A PersonID is not embedded in the prompt as a reference, so there is nothing to honor; a
    # hallucinated/colliding LLM id would otherwise become a cross-reference target.)
    person_id = new_ulid()
    _mint_person_ids(person, person_id)
    name_key = require_name_key(name, "people", "person")
    if (
        not name_key
    ):  # alerted; never index a person under "" (would merge distinct people)
        return False, False

    # Check in-memory index for existing person
    existing_filename = index.get(name_key)

    if existing_filename:
        # Update existing person
        person_file = people_dir / existing_filename
        updated = _update_if_stored(
            person_file, person, name, person_id, grok_client, prefetched
        )
        if updated is not None:
            logger.debug("  Updated: %s (saved=%s)", name, updated)
            return False, updated
        else:
            # Index points to missing file, create new
            created = _create_new_person(
                person,
                people_dir,
                index,
                name,
                name_key,
                person_id,
                grok_client,
                prefetched,
            )
            return created, False
    else:
        # New person
        created = _create_new_person(
            person,
            people_dir,
            index,
            name,
            name_key,
            person_id,
            grok_client,
            prefetched,
        )
        return created, False


def _extract_people_for_sub_event(
    sub_event: dict,
    event_id: str,
    event_name: str,
    book: str,
    author: str,
    series: str,
    grok_client: GrokClient,
    max_retries: int,
    empty_counter: Optional[dict] = None,
) -> Optional[list]:
    """Extract people for a single sub-event with retry logic."""
    sub_event_id = sub_event.get("Sub-eventID", "")
    logger.info("  Processing sub-event %s", sub_event_id)

    prompt = create_people_prompt(
        sub_event, event_id, event_name, book, author, series, empty_counter
    )
    if not prompt:
        return []

    for attempt in range(max_retries):
        try:
            people_output = grok_client.extract_structured(
                prompt=prompt,
                schema=PeopleOutput,
                system_prompt=get_system_prompt("people"),
                use_cache=(attempt == 0),
                cache_type="people",
            )

            people_dict: Dict[str, Any] = people_output.model_dump(by_alias=True)
            people_dict = fix_invalid_ulids(people_dict, "PersonID")  # type: ignore

            extracted_people = people_dict.get("People", [])
            # The model keeps the LLM-facing alias spelling (Sub-eventID); the stored mention
            # uses the schema's (Sub_eventID). The ids are the KNOWN event and sub-event's,
            # never the model's echo (a hallucinated id would become a cross-reference).
            for _p in extracted_people:
                _p["event_mentions"] = [
                    canonical_event_mention(_m) for _m in _p.get("event_mentions") or []
                ]
            _pin_mention_ids(extracted_people, event_id, sub_event_id)
            logger.info("  ✓ Processed %d people", len(extracted_people))
            return extracted_people

        except (
            ValueError,
            KeyError,
            json.JSONDecodeError,
            TypeError,
            GrokAPIError,
        ) as e:
            if attempt < max_retries - 1:
                logger.warning(f"  ⚠ Attempt {attempt + 1} failed: {e}")
                logger.info(f"  Retrying ({attempt + 2}/{max_retries})...")
            else:
                import os

                if os.environ.get("PIPELINE_PHASE"):
                    # batch mode: the caller raises the event-level error; say this sub-event's
                    # reason so it is not lost
                    observe_warn_counted(
                        "people",
                        "sync_extract_failed_batch",
                        key=(type(e).__name__,),
                        note="the sync people fallback failed for this sub-event in batch mode "
                        "and the event is re-queued; if this repeats, check the Grok reply "
                        "shape for the people prompt",
                        sub_event_id=sub_event_id,
                        reason=type(e).__name__,
                    )
                else:
                    observe_error(
                        "people",
                        "extract_failed",
                        note="every attempt to extract this sub-event's people failed and none "
                        "were saved; re-run Phase 2 people for the book",
                        event_id=event_id,
                        sub_event_id=sub_event_id,
                        attempts=max_retries,
                        reason=type(e).__name__,
                        book=book,
                    )
                return None

    return None


def _pin_mention_ids(people: list, event_id: str, sub_event_id: str) -> int:
    """Set every mention's ``EventID`` / ``Sub_eventID`` to the sub-event being extracted (the
    one the text came from). Returns how many model-supplied ids differed (said, informational:
    the stored ids are the known ones either way)."""
    replaced = 0
    for person in people:
        for m in person.get("event_mentions") or []:
            if not isinstance(m, dict):
                continue
            for key, value in (("EventID", event_id), ("Sub_eventID", sub_event_id)):
                if not value:
                    continue
                if m.get(key) and m.get(key) != value:
                    replaced += 1
                m[key] = value
    if replaced:
        observe(
            "people",
            "mention_ids_pinned",
            status="ok",
            replaced=replaced,
            sub_event_id=sub_event_id,
            note="the model echoed other event ids in its mentions; the known event and "
            "sub-event ids were stored",
        )
    return replaced


def _mark_event_processed(
    event_file: Path,
    people_dir: Path,
    event_data: dict,
    new_people_count: int,
    updated_people_count: int,
) -> None:
    """Mark event file as processed in registry."""
    save_processed_registry(
        people_dir,
        "people",
        {
            event_registry_key(event_file): {
                "processed_at": _now_iso(),
                "extracted_date": event_data.get("extracted_date", ""),
                "new_people": new_people_count,
                "updated_people": updated_people_count,
            }
        },
    )


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record_recall_gaps_safe(
    people_dir: Path,
    event_id: str,
    sub_event_id: str,
    sub_event: dict,
    extracted_people: Optional[list],
) -> None:
    """Fail-safe wrapper: detect+queue people recall-gaps for one sub-event. Never raises."""
    try:
        text = _text_from_sub_event(sub_event)
        if not text.strip():
            return
        record_people_recall_gaps(
            people_dir, event_id, sub_event_id, text, list(extracted_people or [])
        )
    except Exception as e:  # noqa: BLE001 - recall-gap review must never fail the run
        observe_warn_counted(
            "people",
            "recall_gap_review_failed",
            key=(type(e).__name__,),
            note="the people recall-gap check failed for this sub-event, so people the model "
            "may have missed there are not queued for review: if err repeats, fix its cause "
            "(src/extraction/recall_gap.py)",
            sub_event_id=sub_event_id,
            err=type(e).__name__,
        )


def _already_enriched_on_disk_view(person: dict, people_dir: Path, index: dict) -> bool:
    """Return True iff ``person`` maps to an EXISTING on-disk record and the SAME
    merged view the serial path enriches is already-enriched (so it must be SKIPPED
    from the parallel pre-fetch, exactly like serial).

    DIVERGENCE FIX (PR #640): the serial persist path enriches on
    ``merged = _merge_person(existing_on_disk, person)`` (``_update_existing_person``),
    so ``_is_already_enriched`` sees the on-disk ``biographical_profile`` and SKIPS
    an already-enriched person (no fetch, counted ``skipped``). The parallel
    pre-fetch, however, ran ``enrich_person_from_sources`` on the RAW freshly
    extracted person (no on-disk bio yet — the merge happened later in the now-no-op
    persist), so the gate saw NO profile => a redundant network fetch => the later
    ``_merge_bio_lists`` folded new data in and the CONTENT could differ from serial.

    This resolves each person against the people index exactly as
    ``_process_person`` does (``normalize_name`` -> index -> existing file), builds
    the SAME merged view as ``_merge_person`` on a THROWAWAY copy (so the real
    person dict and the serial persist's authoritative re-merge are untouched), and
    returns whether that view is already-enriched. Evaluating the gate on the merged
    view makes the parallel skip decision identical to serial — counts AND content
    then match for both fresh-new and already-enriched-update cases.

    Fail-safe: a per-person read/merge error is logged and treated as "not
    already-enriched" (the person keeps its raw view and is fetched — the pre-fix
    behavior for that one record) so pre-gating never aborts extraction.
    """
    from src.extraction.enrich_biographies import _is_already_enriched
    from src.schemas.schema_contract import read_for_update

    name = person.get("name")
    if not name:
        return False
    name_key = normalize_name(name)
    existing_filename = index.get(name_key) if name_key else None
    if not existing_filename:
        return False
    person_file = people_dir / existing_filename
    if not person_file.exists():
        return False
    try:
        existing_person = _load_person_file(person_file)
        existing_person, skip = read_for_update(
            existing_person, SCHEMA_TARGET, logger, name
        )
        if skip:
            return False
        # Build the SAME merged view the serial path gates on, on a throwaway deep
        # copy so neither the on-disk record nor the person dict is mutated here
        # (the serial persist re-reads + re-merges authoritatively under its lock).
        merged = _merge_person(copy.deepcopy(existing_person), copy.deepcopy(person))
        return _is_already_enriched(merged)
    except Exception as e:  # noqa: BLE001 - pre-gating is best-effort; never block
        observe_warn_counted(
            "people",
            "pregate_bio_check_failed",
            key=(type(e).__name__,),
            note="the already-enriched check failed, so this person's biography is fetched "
            "again (extra Grok/web cost, same result): if err repeats, inspect the person "
            "record named",
            person=str(name)[:60],
            err=type(e).__name__,
        )
        return False


def _partition_already_enriched(
    collected: list, people_dir: Path, index: dict
) -> tuple[list, list]:
    """Split ``collected`` into (to_fetch, already_enriched) using the serial path's
    merged-view gate (``_already_enriched_on_disk_view``). Already-enriched people are
    kept OUT of the parallel pool so the parallel path skips them identically to
    serial; the serial persist afterwards commits them unchanged (no fetch)."""
    to_fetch: list = []
    already: list = []
    for person in collected:
        if person and _already_enriched_on_disk_view(person, people_dir, index):
            already.append(person)
        else:
            to_fetch.append(person)
    return to_fetch, already


def _maybe_prefetch_enrichment(
    collected: list, grok_client, people_dir: Path, index: dict
) -> bool:
    """Run the bounded-parallel Phase-2 network fetch for ``collected`` people if eligible.

    THROUGHPUT FIX: the per-person fetch (enrich_person_from_sources) is dominated
    by fixed network timeouts (~3 min/person) and does no file I/O, so running it
    across a small bounded thread pool collapses wall-clock for a batch. Persist
    stays serial downstream. Returns True iff the parallel pre-fetch ran (so the
    serial persist must skip re-enriching); False keeps the fully-serial path
    (single person, batch-collecting mode, worker=1, or config kill switch).

    Fail-safe: any error setting up / running the pool logs and returns False so
    extraction falls back to the proven serial path rather than aborting.
    """
    try:
        from src.extraction import bio_enrich_parallel as _bp
        from src.utils.config import load_config

        config = load_config()
        if not _bp.should_parallelize(collected, grok_client, config):
            return False

        from src.extraction.enrich_biographies import enrich_person_from_sources

        # DIVERGENCE FIX (PR #640): gate on the SAME merged on-disk view the serial
        # path uses, so an already-enriched-on-disk person is SKIPPED from the pool
        # (no redundant fetch, no content drift) — identical to serial. Only
        # genuinely-unenriched people are fetched in the pool.
        to_fetch, already = _partition_already_enriched(collected, people_dir, index)

        # Account for the skipped (already-enriched) people on the MAIN thread,
        # mirroring the serial _enrich_person_phase2 skip accounting (total+skipped
        # + enrich.persisted OBSERV) so the enrich.summary totals match serial. The
        # serial persist runs these with prefetched=True (a no-op there), so they
        # are counted ONCE, here.
        for person in already:
            _bump_enrich("total")
            _bump_enrich("skipped")
            _bump_enrich("already")
            _observe_enrich_persisted(person, False)

        _bp.prefetch_enrichment(
            to_fetch,
            grok_client,
            config,
            enrich_person_from_sources,
            _bump_enrich,
            _observe_enrich_persisted,
        )
        return True
    except Exception as e:  # noqa: BLE001 - never let the pool setup abort extraction
        observe_warn_counted(
            "people",
            "parallel_enrich_unavailable",
            key=(type(e).__name__,),
            note="the parallel biography pre-fetch could not start, so people are enriched "
            "one at a time (slower, same result): if err repeats, check the enrichment pool "
            "setup in src/extraction/batch_parallel.py",
            err=type(e).__name__,
        )
        return False


def extract_people(
    event_file: Path,
    grok_client: GrokClient,
    output_dir: Path,
    max_retries: int = 3,
) -> Optional[Path]:
    """
    Extract people from event file and save as individual files.

    Args:
        event_file: Path to event JSON file
        grok_client: Grok API client
        output_dir: Root output directory (contains all books)

    Returns:
        Path to people directory, or None if failed
    """
    # People directory - individual files per person
    people_dir = output_dir / "people"
    people_dir.mkdir(parents=True, exist_ok=True)

    # Check if already processed
    if _check_if_processed(event_file, people_dir):
        return people_dir

    _reset_enrich_counts()  # per-event people-enrichment coverage (summary emitted before return)

    with open(event_file, "r", encoding="utf-8") as f:
        event_data = json.load(f)

    # Get book metadata
    book, author, series = load_book_metadata(parsed_sibling(event_file))

    event_name = event_data.get("Chapter", "")
    event_obj = event_data.get("Event", {})
    event_id = event_obj.get("EventID", "")
    sub_events = event_obj.get("Sub-events", [])

    new_people_count = 0
    updated_people_count = 0

    # Load index
    index_file = people_dir / "index.json"
    index = load_json_index(index_file)
    index_base = dict(index)  # persist_index writes only what this run adds or changes

    empty_counter: dict = {"empty": 0}
    failed_sub_events = 0

    # Pass 1 — extract people for every sub-event (serial Grok extraction + recall-gap
    # surfacing). Collect the people so the slow per-person Phase-2 network enrichment
    # can run in a bounded thread pool BEFORE the serial persist, instead of one-at-a-time.
    collected: list = []
    for sub_event in sub_events:
        sub_event_id = sub_event.get("Sub-eventID", "")
        extracted_people = _extract_people_for_sub_event(
            sub_event,
            event_id,
            event_name,
            book,
            author,
            series,
            grok_client,
            max_retries,
            empty_counter,
        )

        if (
            extracted_people is None
        ):  # every attempt failed (already alerted): retry next run
            failed_sub_events += 1

        # RECALL-GAP (fail-safe): surface rank-anchored names in the source that extraction missed.
        _record_recall_gaps_safe(
            people_dir, event_id, sub_event_id, sub_event, extracted_people
        )

        if not extracted_people:
            continue
        collected.extend(extracted_people)

    # Pass 2 (THROUGHPUT FIX) — parallelize ONLY the independent per-person network fetch
    # (enrich_person_from_sources: pure, no file I/O). Persist stays serial/locked below.
    # Batch-collecting mode and the config kill switch fall through to the serial path.
    prefetched = _maybe_prefetch_enrichment(collected, grok_client, people_dir, index)

    # Pass 3 — persist serially (locked index + per-person write). When prefetched, the
    # enrichment already ran (and counted) so this only commits; otherwise the serial
    # _enrich_person_phase2 fetches here exactly as before.
    for person in collected:
        is_new, is_updated = _process_person(
            person, people_dir, index, grok_client, prefetched
        )
        if is_new:
            new_people_count += 1
        if is_updated:
            updated_people_count += 1

    # Save index
    persist_index(index_file, index, base=index_base)

    _emit_enrich_summary("sync")

    if failed_sub_events:
        # Deferred, not dropped: an event with a failed sub-event is NOT marked processed, so the
        # next run extracts it again (the successful sub-events merge idempotently).
        observe_error(
            "people",
            "event_not_marked_processed",
            note=f"{failed_sub_events} sub-event(s) failed to extract, so this event is not "
            "marked processed; fix the cause and re-run Phase 2 people for the book",
            event_id=event_id,
            failed=failed_sub_events,
            book=book,
        )
    else:
        _mark_event_processed(
            event_file, people_dir, event_data, new_people_count, updated_people_count
        )

    logger.info(
        "People directory: %d new, %d updated", new_people_count, updated_people_count
    )
    observe_extraction(
        "people", event_data, new_people_count + updated_people_count, empty_counter
    )

    return people_dir
