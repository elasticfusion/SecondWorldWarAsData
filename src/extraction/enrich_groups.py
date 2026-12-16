"""Enrich people_groups with external data (Wikipedia/Grokipedia)."""

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from src.enrichment.enrichment_gate import should_re_search
from src.grok_client import BatchModeCollecting, GrokClient
from src.utils.record_delta import persist_delta
from src.utils.clock import utc_today_iso
from src.utils.observe import (
    observe,
    observe_anomaly,
    observe_error,
    observe_info,
    observe_warn_counted,
)
from src.utils.url_hygiene import scrub

logger = logging.getLogger(__name__)

SKIP_FILES = frozenset(
    [
        "index.json",
        "not_duplicates.json",
        "duplicate_report.json",
        "related_groups_report.json",
        ".processed_events.json",
    ]
)

PROMPT = """Look up this WWII military unit/organization: {name}

Return JSON with:
- full_name: Official full designation (e.g., "101st Airborne Division (United States)")
- unit_type: division, corps, army, army_group, brigade, regiment, battalion, or other
- joint: true when the body is JOINT (forces of more than one nation under one command, e.g.
  "Mediterranean Air Command" of USAAF and RAF units), else false
- nationality: ISO 3166-1 alpha-3 country code; null when the body is joint (its nations go in
  member_countries)
- branch: army, navy, air_force, marines, ss, or other
- parent_unit: Higher formation (e.g., "VII Corps" for a division)
- sub_organizations: Array of major subordinate units (e.g., ["Heer (Army)", "Luftwaffe (Air Force)"]). null if none or unknown
- member_countries: Array of member countries (ISO 3166-1 alpha-3 codes, e.g. ["DEU", "ITA", "JPN"]) for an alliance
  OR a joint command (the nations whose forces it held). null if neither
- commanding_officers: Array of {{"name": "...", "role": "commander" or "deputy", "from_date": "YYYY-MM",
  "to_date": "YYYY-MM", "source_url": "the Wikipedia, Grokipedia or Wikidata page URL that names him, or null"}}
  for the WWII period only: the commander AND each deputy the source names (one entry per person and role)
- notable_operations: Array of operation/battle names this unit participated in
- formed_date: When unit was formed (YYYY or YYYY-MM)
- disbanded_date: When unit was disbanded (YYYY or YYYY-MM, null if still active)
- description: 1-2 sentence summary of the unit's WWII role

CRITICAL: Only include facts you are confident about. Use null for unknown fields.
Return ONLY valid JSON, no markdown."""


_ALLIANCE_MAP = {
    "USA": "Allied Powers",
    "US": "Allied Powers",
    "GBR": "Allied Powers",
    "CAN": "Allied Powers",
    "FRA": "Allied Powers",
    "POL": "Allied Powers",
    "SUN": "Allied Powers",
    "DEU": "Axis Powers",
    "ITA": "Axis Powers",
    "JPN": "Axis Powers",
}


# Nationality code -> Wikipedia-style country suffix for disambiguation.
_COUNTRY_NAME = {
    "USA": "United States",
    "US": "United States",
    "GBR": "United Kingdom",
    "UK": "United Kingdom",
    "CAN": "Canada",
    "AUS": "Australia",
    "NZL": "New Zealand",
    "FRA": "France",
    "POL": "Poland",
    "DEU": "Germany",
    "ITA": "Italy",
    "JPN": "Japan",
    "SUN": "Soviet Union",
    "RUS": "Soviet Union",
    "IND": "India",
    "ZAF": "South Africa",
    "NLD": "Netherlands",
    "BEL": "Belgium",
}


def _build_enrichment_query(data: dict) -> tuple[str, str]:
    """Build a DISAMBIGUATED lookup query from the record's structured identity, to
    avoid Wikipedia disambiguation errors (bare '9th Division' -> wrong country).

    Returns (query, canonical_name):
      - resolve a nickname to its canonical unit name first;
      - append the Wikipedia-style '(Country)' suffix from the record's nationality
        when known (mirrors Wikipedia's own article-title convention);
    Falls back to the plain name when no disambiguators are available.
    """
    name = data.get("name") or data.get("group_name") or ""
    from src.dedup.unit_key import NicknameTableError, resolve_nickname

    try:
        canonical = resolve_nickname(name) or name
    except NicknameTableError:
        raise  # the table is required: the step must hold, not guess a name
    except Exception:
        canonical = name
    nat = _text(data.get("nationality") or data.get("country_of_origin")).upper()
    country = _COUNTRY_NAME.get(nat)
    query = canonical
    if country and country.lower() not in canonical.lower():
        query = f"{canonical} ({country})"
    return query, canonical


_OFFICER_HOSTS = frozenset(
    {"en.wikipedia.org", "grokipedia.com", "www.grokipedia.com", "www.wikidata.org"}
)


def _clean_officer(o: Dict[str, Any]) -> bool:
    """One officer entry in place; True when it has no usable source."""
    from urllib.parse import urlparse

    from src.utils.source_labels import UNSOURCED

    role = o.get("role")
    o["role"] = (
        role.strip().lower()[:40] if isinstance(role, str) and role.strip() else None
    )
    url = o.get("source_url")
    host = urlparse(url).netloc.lower() if isinstance(url, str) else ""
    if isinstance(url, str) and url.startswith("https://") and host in _OFFICER_HOSTS:
        o.pop("source_label", None)
        return False
    o["source_url"] = None
    o["source_label"] = UNSOURCED
    return True


def _clean_commanding_officers(enrichment: Any) -> int:
    """Owner 2026-12-16 (joint commands): each commanding officer carries his role (commander /
    deputy) and the page that names him. Kept as the model gave them, none resolved or dropped:
    a role that is neither is lower-cased as written; a source URL that is not a Wikipedia /
    Grokipedia / Wikidata page is removed, and an entry with none is labelled ``unsourced``
    (Grok's own knowledge). In place; returns how many entries have no source."""
    items = (
        enrichment.get("commanding_officers") if isinstance(enrichment, dict) else None
    )
    if not isinstance(items, list):
        return 0
    return sum(_clean_officer(o) for o in items if isinstance(o, dict))


def _text(value) -> str:
    """A stripped string, or "" for anything that is not a string (a dict/list/None from a
    hand-edited or LLM-written record must not raise)."""
    return value.strip() if isinstance(value, str) else ""


def _canonical_nat(raw) -> str:
    """Canonical nationality code ("UK"/"United Kingdom"/"GBR" all -> "GBR"), reusing the award
    registry's normaliser; an unrecognised value falls back to its upper-cased text."""
    from src.enrichment.award_sources import canonical_nationality

    text = _text(raw)
    return canonical_nationality(text) or text.upper()


def _nationality_contradiction(data: dict, enrich: dict) -> Optional[str]:
    """Return a reason string if record + enrichment nationalities are BOTH known and differ
    (after normalising spellings, so GBR == UK), else None (unknown on either side is
    permissive)."""
    rec_nat = _canonical_nat(data.get("nationality") or data.get("country_of_origin"))
    got_nat = _canonical_nat(enrich.get("nationality"))
    if rec_nat and got_nat and rec_nat != got_nat:
        return f"nationality contradiction (record {rec_nat} vs enrichment {got_nat})"
    return None


def _echelon_contradiction(data: dict, enrich: dict) -> Optional[str]:
    """Return a reason string if record echelon/hierarchy + enrichment unit_type are BOTH known
    and differ, else None (unknown on either side is permissive)."""
    rec_ech = _text(data.get("military_hierarchy")).lower()
    got_ech = _text(enrich.get("unit_type")).lower()
    if rec_ech and got_ech and rec_ech != got_ech:
        return f"echelon contradiction (record {rec_ech} vs enrichment {got_ech})"
    return None


def _enrichment_agrees(data: dict, enrich: dict) -> tuple[bool, str]:
    """Wrong-article GUARD: reject enrichment that CONTRADICTS the record's known facts
    (the hallmark of a mis-resolved Wikipedia disambiguation). Checks nationality and
    echelon/hierarchy; a mismatch where BOTH sides are known -> reject. Unknown on
    either side is permissive. Returns (ok, reason)."""
    # Nationality agreement
    reason = _nationality_contradiction(data, enrich)
    if reason:
        return (False, reason)
    # Echelon / hierarchy agreement
    reason = _echelon_contradiction(data, enrich)
    if reason:
        return (False, reason)
    return True, "agrees"


def _promoted(enrich: dict) -> dict:
    """The top-level fields an enrichment fills (only where empty): ONE mapping for the promotion
    and for undoing it (``reset_book_prior``)."""
    # unit_type is the hierarchy (division, corps, etc.) — group_type is the spec enum
    unit_type = enrich.get("unit_type")
    nat = enrich.get("nationality")
    return {
        "group_type": "military_unit" if unit_type else None,
        "country_of_origin": enrich.get("nationality"),
        "description": enrich.get("description"),
        "military_hierarchy": unit_type,
        "parent_organization": enrich.get("parent_unit"),
        "common_name": enrich.get("full_name"),
        "sub_organizations": enrich.get("sub_organizations"),
        "member_countries": enrich.get("member_countries"),
        "alliance_membership": (
            [_ALLIANCE_MAP[nat]]
            if isinstance(nat, str) and nat in _ALLIANCE_MAP
            else None
        ),
    }


_ENRICHMENT_STAMPS = (
    "enrichment_data",
    "enrichment_status",
    "enrichment_ambiguity_reason",
    "last_enrichment_search",
)


# never undone by reset_book_prior: always "military_unit" for a unit, whoever set it
_KEPT_ON_RESET = frozenset({"group_type"})


def reset_book_prior(data: dict, file_name: str = "") -> bool:
    """A nationality taken from the source book's title (removed 2026-12-03) is dropped, with the
    enrichment looked up under it (its query carried that country) and the fields that enrichment
    filled, so Grok judges the unit from its text and it is enriched again. A field is undone only
    when it still equals the enrichment's value and has no provenance of its own (``group_type`` is
    never undone); the enrichment refills what was right. True when the record changed.
    """
    from src.extraction.group_source_recheck import from_book_prior

    if not from_book_prior(data):
        return False
    data.pop("nationality", None)
    provenance = data["_provenance"]
    provenance.pop("nationality", None)
    dropped = []
    enrich = data.get("enrichment_data")
    if isinstance(enrich, dict):
        for key, value in _promoted(enrich).items():
            if key in _KEPT_ON_RESET or key in provenance:
                continue
            if value and data.get(key) == value:
                data.pop(key, None)
                dropped.append(key)
    for key in _ENRICHMENT_STAMPS:
        data.pop(key, None)
    observe(
        "groups",
        "book_prior_reset",
        status="ok",
        file=scrub(str(file_name))[:80],
        dropped=(",".join(dropped) or "-"),
        note=(
            "a nationality taken from the source book's title was dropped with the "
            "enrichment looked up under it; Grok re-judges the unit"
        ),
    )
    return True


def _commit_group(group_file: Path, base: dict, data: dict) -> bool:
    """Save only what this step changed in ``data`` (vs ``base``, the snapshot it started from)
    into the record on disk, re-read under the lock, so a concurrent writer's fields survive the
    Grok call between the read and this write. False = not written (the guard alerts).
    """
    return persist_delta(
        group_file, base, data, "people_groups", entity="people_groups"
    )


def _saved_book_prior_reset(data: dict, group_file: Path) -> None:
    """Reset a book-prior record and save it at once, so the wrong nationality leaves the stored
    record even when the enrichment that follows fails or is not reached this run."""
    base = copy.deepcopy(data)
    if not reset_book_prior(data, group_file.name):
        return
    if not _commit_group(group_file, base, data):
        observe_error(
            "groups",
            "book_prior_reset_not_saved",
            file=scrub(group_file.name)[:80],
            note="the reset of a book-title nationality was refused by the schema guard, so the "
            "stored record still carries it; check the record against the people_groups schema",
        )


def _promote_enrichment(data):
    """Promote enrichment_data fields to spec-level top-level fields."""
    enrich = data.get("enrichment_data")
    if not enrich or not isinstance(enrich, dict):
        return

    for key, value in _promoted(enrich).items():
        if value and not data.get(key):
            data[key] = value


def _maybe_source_recheck(data, grok_client) -> None:
    """SOURCE-FIRST gap-fill (env-gated, fail-safe): recover missing critical fields (nationality, CC
    parent division) from the RETAINED source text BEFORE the external lookup, so Wikipedia/Grok can
    disambiguate (e.g. '9th Division (United States)'). Makes a Grok call; gap-fill-only.
    """
    import os as _os

    if _os.getenv("GROUP_SOURCE_RECHECK", "true").lower() != "true":
        return
    try:
        from src.extraction.group_source_recheck import recheck_group_from_source

        n = recheck_group_from_source(data, grok_client)
        if n:
            logger.info("  ✓ Source-recheck recovered %d critical field(s)", n)
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001 - never block enrichment
        logger.warning("source-recheck skipped: %s", e)


def _load_enrichable_group(group_file: Path):
    """Load a people_group file + decide whether it should be enriched. Returns (data, name) to
    proceed, or None to skip (unreadable, no name — resolved from name OR group_name — already
    enriched, or a still-fresh not_found). Fail-safe."""
    try:
        with open(group_file, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "groups",
            "enrich_group_unreadable",
            key=(type(e).__name__,),
            note="a people_group file could not be read or parsed, so it was not enriched; "
            "fix or restore the file and re-run group enrichment",
            file=scrub(group_file.name)[:80],
            err=type(e).__name__,
        )
        return None
    if not isinstance(data, dict):
        observe_warn_counted(
            "groups",
            "enrich_group_not_object",
            key=(type(data).__name__,),
            note="a people_group file is not a JSON object, so it was not enriched; "
            "fix the file and re-run group enrichment",
            file=scrub(group_file.name)[:80],
        )
        return None
    name = data.get("name") or data.get("group_name") or ""
    if not name:
        observe(
            "groups",
            "enrich_skip_no_name",
            status="ok",
            file=group_file.name,
        )
        return None
    # before the skips: an enriched record is reset too
    _saved_book_prior_reset(data, group_file)
    if data.get("enrichment_data"):
        logger.debug("Already enriched: %s", name)
        return None
    status = data.get("enrichment_status")
    if status in ("not_found", "ambiguous"):
        # ambiguous is gated like not_found: re-sent to Grok only once the stamp is stale
        if not should_re_search(data):
            logger.debug("Previously searched (%s): %s", status, name)
            return None
        logger.info("Re-searching (stale %s): %s", status, name)
    return data, name


def enrich_group(group_file: Path, grok_client: GrokClient, loaded=None) -> bool:
    """Enrich a single people_group file. Returns True if enriched. ``loaded`` is the
    ``_load_enrichable_group`` result when the caller already read the file (read once).
    """
    loaded = loaded or _load_enrichable_group(group_file)
    if loaded is None:
        return False
    data, name = loaded
    base = copy.deepcopy(
        data
    )  # what is on disk now; the final write applies only the diff

    logger.info("Enriching: %s", name)
    _maybe_source_recheck(data, grok_client)

    # Build a DISAMBIGUATED query from the record's identity (nickname-resolved +
    # '(Country)' suffix) so Wikipedia/Grok resolves the correct article, not a
    # disambiguation page or a same-named unit of another nation. (Runs AFTER the
    # source-recheck so the recovered nationality feeds the disambiguation.)
    query, _canonical = _build_enrichment_query(data)

    try:
        enrichment = grok_client.extract_json(
            prompt=PROMPT.format(name=query),
            use_cache=True,
            cache_type="group_enrichment",
        )
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer; the pass is repeated on the answer
    except Exception as e:
        # M3: a transient error is NOT a clean negative — do NOT stamp not_found
        # (that suppresses retries for the whole re-search window). Leave the
        # entity unstamped so the next run retries it.
        logger.warning("Group '%s' enrichment errored — leaving for retry: %s", name, e)
        return False

    _clean_commanding_officers(enrichment)
    if not isinstance(enrichment, dict):
        data["enrichment_status"] = "not_found"
        data["last_enrichment_search"] = utc_today_iso()
        _commit_group(group_file, base, data)  # a refusal is alerted by the guard
        return False  # not_found is no enrichment either way

    # Wrong-article GUARD: if the returned enrichment CONTRADICTS the record's known
    # nationality/echelon, it is almost certainly a mis-resolved disambiguation (wrong
    # same-named unit). Do NOT stamp the wrong data; mark 'ambiguous' (retriable, visible).
    ok, reason = _enrichment_agrees(data, enrichment)
    if not ok:
        logger.warning("  ⚠ Enrichment rejected for %s — %s", name, reason)
        observe_warn_counted(
            "groups",
            "enrichment_rejected",
            key=(reason.split(" (")[0],),
            note="the looked-up article contradicts the record, so it was not applied and the "
            "group is marked ambiguous (retried after the re-search window); check the record's "
            "nationality/echelon and the unit name",
            group=scrub(name)[:80],
            reason=reason[:120],
        )
        data["enrichment_status"] = "ambiguous"
        data["enrichment_ambiguity_reason"] = reason
        data["last_enrichment_search"] = utc_today_iso()
        _commit_group(group_file, base, data)
        return False

    return _apply_group_enrichment(data, enrichment, group_file, name, base)


def _label_grok_source(enrichment: Any) -> None:
    """D8/D9: facts Grok gives from its own knowledge, with no source URL, are ``unsourced``
    (kept, labelled). A source Grok names is to be fetched and evaluated (not built yet), so a
    sourced answer gets no label here."""
    from src.utils.source_labels import UNSOURCED

    src = enrichment.get("_source") if isinstance(enrichment, dict) else None
    if not isinstance(src, dict) or src.get("type") != "grok":
        return
    # derived every time (a label Grok's answer carried itself is never kept); a URL is only
    # CLAIMED until it is fetched and evaluated, so it removes the label rather than setting one
    src.pop("source_label", None)
    if not (src.get("url") or src.get("source_url") or enrichment.get("source_url")):
        src["source_label"] = UNSOURCED


def _stamp_group_source(enrichment: dict, name: str) -> None:
    """Stamp the enrichment's provenance + the OBSERV line (never blocks the write)."""
    # Provenance: stamp the SOURCE of these derived facts so a historian can cite them (owner
    # 2026-10-19 — enrichment_data was previously unsourced). The group enrichment is produced by
    # the Grok model (cache_type=group_enrichment), grounded on its WWII/Grokipedia knowledge.
    try:

        if isinstance(enrichment, dict) and "_source" not in enrichment:
            enrichment["_source"] = {
                "type": "grok",
                "query": name,
                "retrieved_at": utc_today_iso(),
            }
        _label_grok_source(enrichment)
        observe_info(
            "enrich",
            "persisted",
            entity="people_group",
            name=name,
            source="grok",
            fields=(
                len([k for k in enrichment if not k.startswith("_")])
                if isinstance(enrichment, dict)
                else 0
            ),
        )
    except Exception:  # noqa: BLE001 - attribution/OBSERV must never block the write
        pass


def _apply_group_enrichment(
    data: dict,
    enrichment: dict,
    group_file: Path,
    name: str,
    base: Optional[dict] = None,
) -> bool:
    """Apply group enrichment with a DIFF guard: if byte-identical to what we already
    hold, refresh only the staleness stamp (limit updates); else rewrite + promote.
    Groups previously overwrote enrichment_data unconditionally on every re-search.
    (The wrong-article guard already ran in enrich_group.) ``base`` is the snapshot ``data`` was
    read as; only the fields changed since are written, onto the record re-read under the lock.
    Returns True iff the record was written (a guard refusal is alerted centrally, not counted).
    """
    from src.enrichment.enrichment_gate import diff_enrichment

    # Compare only the real facts — exclude the "_source" provenance meta so a stored record
    # (which carries _source) doesn't always diff as "changed" vs a fresh Grok result (which does
    # not yet), which would churn rewrites + move retrieved_at on every re-enrich.
    def _facts_only(ed):
        return (
            {k: v for k, v in ed.items() if not k.startswith("_")}
            if isinstance(ed, dict)
            else ed
        )

    unchanged = not diff_enrichment(
        {"enrichment_data": _facts_only(data.get("enrichment_data"))},
        {"enrichment_data": _facts_only(enrichment)},
    )
    data["enrichment_status"] = "enriched"
    data["last_enrichment_search"] = utc_today_iso()
    if not data.get("group_name") and data.get("name"):
        data["group_name"] = data["name"]  # alias of name per spec
    base = {} if base is None else base
    if unchanged:
        _label_grok_source(
            data.get("enrichment_data")
        )  # records enriched before D8/D9 labels
        saved = _commit_group(group_file, base, data)
        if saved:
            logger.debug("  = Enrichment unchanged for %s (stamp refreshed only)", name)
        return saved
    data["enrichment_data"] = enrichment
    _stamp_group_source(enrichment, name)
    _promote_enrichment(data)
    if not _commit_group(group_file, base, data):
        return False
    logger.info("  ✓ Enriched %s", name)
    return True


def _collect_group_enrichments(futures, total: int) -> int:
    """Drain the group-enrichment futures, counting successes + logging progress. Returns the
    enriched count."""
    from src.extraction._entity_common import drain_enrichment_futures

    return drain_enrichment_futures(futures, total, "group")


def _report_group_summary(total: int, needed: int, enriched: int) -> None:
    """Canonical coverage rollup + anomaly, gated on how many files actually NEEDED enrichment."""
    # Canonical coverage rollup + anomaly. Gate the anomaly on how many files actually NEEDED
    # enrichment (not already-enriched / fresh-not_found) so a benign re-run of an already-enriched
    # corpus — where every enrich_group returns False legitimately — does NOT raise a false anomaly.
    observe(
        "groups",
        "summary",
        status="ok",
        total=total,
        needed=needed,
        enriched=enriched,
        skipped=(total - enriched),
    )
    if needed > 0 and enriched == 0:
        observe_anomaly(
            "groups",
            "zero_enriched",
            needed=needed,
            enriched=0,
            note="no enrichable group was enriched; Grok or Wikipedia enrichment is failing or "
            "unreachable. Check their logs and re-run group enrichment",
        )


def enrich_all_groups(
    groups_dir: Path,
    grok_client: GrokClient,
    max_groups: Optional[int] = None,
    max_workers: int = 6,
) -> int:
    """Enrich all people_groups in directory.

    Returns number of groups enriched.
    """
    if not groups_dir.exists():
        logger.error("Directory not found: %s", groups_dir)
        return 0

    # Fail the step up front: a NicknameTableError raised inside a worker would be swallowed by
    # drain_enrichment_futures (one failure must not abort the drain) and the step would pass.
    from src.extraction.group_resolver import require_nickname_table

    require_nickname_table()

    group_files = [f for f in groups_dir.glob("*.json") if f.name not in SKIP_FILES]

    if max_groups:
        group_files = group_files[:max_groups]

    logger.info("Enriching %d people groups...", len(group_files))

    total = len(group_files)
    # Snapshot how many groups NEED enrichment BEFORE the loop — _load_enrichable_group returns None
    # for a just-enriched record, so counting it AFTER the loop always yields ~0 (misleading summary).
    loaded = {gf: _load_enrichable_group(gf) for gf in group_files}
    todo = [gf for gf in group_files if loaded[gf] is not None]
    needed = len(todo)

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(enrich_group, gf, grok_client, loaded[gf]): gf for gf in todo
        }
        enriched = _collect_group_enrichments(futures, needed)

    logger.info("Group enrichment complete: %d/%d enriched", enriched, len(group_files))
    _report_group_summary(total, needed, enriched)
    return enriched
