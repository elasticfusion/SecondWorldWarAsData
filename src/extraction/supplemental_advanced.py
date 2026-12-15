"""Phase 3: Advanced supplemental material features.

Implements:
- ISBN extraction for books
- Copyright determination using author death dates
- Archive URL verification
- Enhanced license detection
"""

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from src.grok_client import BatchModeCollecting
from src.utils.batch_pending import Pending
from src.utils.clock import utc_now, utc_now_iso
from src.utils.observe import observe, observe_error, observe_warn_counted

logger = logging.getLogger(__name__)

# Compiled regex patterns for performance
_ISBN_PATTERN = re.compile(r"^\d{9}[\dX]$|^\d{13}$")
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_isbn_publication_year(pub_date: str) -> bool:
    """Check if publication year is after 1966 (when ISBNs started). Returns True if valid."""
    if pub_date and pub_date != "UNKNOWN":
        try:
            year = int(pub_date.split("-")[0])
            if year < 1966:
                logger.debug("Book published before 1966, no ISBN")
                return False
        except (ValueError, IndexError):
            pass
    return True


def _get_author_from_citation(citation: Dict[str, Any]) -> str:
    """Extract author string from citation."""
    authors = citation.get("author", [])
    if isinstance(authors, str):
        return authors
    elif isinstance(authors, list) and authors:
        return authors[0]
    return ""


def _isbn_checksum_ok(isbn: str) -> bool:
    """ISBN-10 (mod 11, last char may be X = 10) or ISBN-13 (mod 10, EAN weights 1,3) checksum."""
    if len(isbn) == 10:
        total = sum((10 if c == "X" else int(c)) * (10 - i) for i, c in enumerate(isbn))
        return total % 11 == 0
    total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(isbn))
    return total % 10 == 0


def _validate_isbn(isbn: str) -> Optional[str]:
    """Validate and clean an ISBN (hyphens/spaces dropped, X upper-cased). Returns the ISBN-10
    or ISBN-13 only when its check digit is right, else None (an LLM invents plausible digits).
    """
    cleaned = (isbn or "").replace("-", "").replace(" ", "").upper()
    if cleaned == "NOT_FOUND":
        return None
    if _ISBN_PATTERN.match(cleaned) and _isbn_checksum_ok(cleaned):
        logger.debug("Found ISBN: %s", cleaned)
        return cleaned

    logger.debug("Invalid ISBN: %s", cleaned)
    return None


def _isbn_from_answer(response: str) -> Optional[str]:
    """The ISBN text in an answer: the prompt asks for JSON ({"isbn": ...}); a bare ISBN is
    also accepted. None for a null/absent ISBN (Grok's real "not found")."""
    text = (response or "").strip()[
        :500
    ]  # an ISBN answer is short; bounds the regex work
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, dict):
        parsed = parsed.get("isbn")
    if parsed is None or isinstance(parsed, bool):
        return None
    value = str(parsed).strip()
    return None if not value or value.upper() == "NOT_FOUND" else value


def extract_isbn(citation: Dict[str, Any], grok_client: Any) -> Optional[str]:
    """Extract ISBN for books using LLM."""
    # Check publication date
    pub_date = citation.get("publication_date", "")
    if not _check_isbn_publication_year(pub_date):
        return None

    # Get author and title
    author = _get_author_from_citation(citation)
    title = citation.get("title", "")

    if not (author and title):
        logger.debug("Missing author or title for ISBN lookup")
        return None

    publisher = citation.get("publisher", "")

    from src.utils.prompt_loader import render_prompt

    prompt = render_prompt(
        "isbn_lookup",
        title=title,
        author=author,
        publisher=publisher,
        pub_date=pub_date,
    )

    try:
        response = grok_client.chat_completion(
            prompt=prompt, cache_type="supplemental_advanced", use_cache=True
        )
        answer = _isbn_from_answer(response)
        if not answer or answer.strip().upper() == "NOT_FOUND":
            return None  # Grok's real answer: no ISBN known
        isbn = _validate_isbn(answer)
        if isbn is None:
            observe_warn_counted(
                "supplemental_advanced",
                "isbn_rejected",
                key=("isbn_rejected",),
                note="Grok returned an ISBN that is not a valid ISBN-10/13 (bad length or check "
                "digit), so it was NOT stored; the record is asked again next run. If this is "
                "frequent, review the isbn_lookup prompt",
                title=title[:60],
                answer=answer[:30],
            )
        return isbn

    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:
        logger.debug("ISBN extraction error: %s", e)
        return None


_DEATH_UNKNOWN = (
    "UNKNOWN"  # Grok's real answer "not known / still alive" (NOT a failed lookup)
)
_DEATH_YEAR_PATTERN = re.compile(r"^\d{4}$")


def _death_date_from_answer(answer: Any) -> Optional[str]:
    """The death date a parsed answer carries: a date, "UNKNOWN" (Grok really answered null/unknown),
    or None (an unusable answer: not a JSON object, or a value that is not YYYY[-MM-DD]).
    """
    if not isinstance(answer, dict):
        return None
    value = answer.get("death_date")
    if value is None and ("death_date" in answer or answer.get("unknown") is True):
        return _DEATH_UNKNOWN
    if isinstance(value, str):
        value = value.strip()
        if (
            value.upper() == _DEATH_UNKNOWN
        ):  # the literal string is the real unknown too
            return _DEATH_UNKNOWN
        if _DATE_PATTERN.match(value) or _DEATH_YEAR_PATTERN.match(value):
            return value
    return None


_DEATH_PROMPT_TEMPERATURE = 0.1  # extract_json's default: the request key to discard


def _discard_unusable_answer(author: str, prompt: str, grok_client: Any) -> None:
    """Evict the cached answer of this request. extract_json caches any JSON that parses, so an
    unusable one (wrong keys, "1995-03") would otherwise be read back, and fail, on every run
    without Grok ever being asked again. extract_json shares chat_completion's cache key
    (prompt, temperature, model, system prompt), which is what discard_cached_completion drops.
    """
    discard = getattr(type(grok_client), "discard_cached_completion", None)
    if discard is None:
        return
    try:
        grok_client.discard_cached_completion(
            prompt,
            temperature=_DEATH_PROMPT_TEMPERATURE,
            cache_type="supplemental_advanced",
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - eviction is best effort; the lookup is already a miss
        logger.debug("Could not discard the death date answer for %s: %s", author, e)


def _alert_death_date_failed(author: str, reason: str) -> None:
    """One counted alert per failure TYPE (an outage over thousands of authors is one alert, then
    every 25th), the author is a field."""
    observe_warn_counted(
        "supplemental_advanced",
        "death_date_lookup_failed",
        key=("death_date_lookup_failed", reason),
        note=(
            "Grok death-date lookup errored or answered unusably; copyright_status left "
            "empty and will be re-asked on the next run. If it repeats for many authors, "
            "check Grok availability/credits (reason names the error type)."
        ),
        reason=reason,
        author=author,
    )


def get_author_death_date(author: str, grok_client: Any) -> Optional[str]:
    """Get author's death date using LLM.

    Returns a date (YYYY-MM-DD or YYYY), "UNKNOWN" when Grok really answered unknown/alive, and None
    when there is NO answer (Grok error or an unusable reply, or no author). None is never a verdict:
    the caller must leave the field empty so the next run asks again. A failed lookup alerts here
    (counted per error type); an unusable answer is also evicted from the cache."""
    if not author:
        return None

    from src.utils.prompt_loader import render_prompt as _rp

    prompt = _rp("author_death_date", author=author)

    try:
        answer = grok_client.extract_json(
            prompt=prompt, cache_type="supplemental_advanced", use_cache=True
        )
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:
        logger.debug("Death date lookup error for %s: %s", author, e)
        _alert_death_date_failed(author, type(e).__name__)
        return None

    death_date = _death_date_from_answer(answer)
    if death_date is None:
        logger.debug("Unusable death date answer for %s: %r", author, answer)
        _discard_unusable_answer(author, prompt, grok_client)
        _alert_death_date_failed(author, "unusable_answer")
    return death_date


def _extract_pub_year(pub_date: str) -> Optional[int]:
    """Extract publication year from date string (the one strict parser: copyright_calculator)."""
    from src.extraction.copyright_calculator import parse_year

    return parse_year(pub_date)


def _is_us_government_work(publisher: str) -> bool:
    """Check if publisher is a US Government entity (the one pattern: copyright_calculator)."""
    from src.extraction.copyright_calculator import us_government_publisher

    return us_government_publisher(publisher)


# the death-date sources whose date rests on a NAME match (see calculator.status_for_sourced)
_NAME_MATCHED_SOURCES = frozenset({"open_library", "grok"})


def _determine_by_term(
    pub_year: Optional[int],
    author_death_date: Optional[str],
    country: Optional[str],
    current_year: int,
    published: bool = True,
    name_matched: bool = False,
) -> tuple[str, str]:
    """The one term rule (copyright_calculator.status_for_sourced). Returns (status, basis)."""
    from src.extraction.copyright_calculator import (
        parse_death_year,
        status_for_sourced,
    )

    status, basis, _ = status_for_sourced(
        pub_year,
        parse_death_year(author_death_date),
        country,
        current_year,
        published,
        name_matched,
    )
    return status, basis


def determine_copyright_status(
    citation: Dict[str, Any],
    author_death_date: Optional[str],
    jurisdiction: Optional[str] = None,
    death_date_source: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Determine copyright status from the publication date, author death date and country (the
    one rule: copyright_calculator). ``jurisdiction`` defaults to the citation's
    publication_country; none is unknown, never the USA. ``death_date_source`` names where the
    death date came from (a name-matched source cannot decide public domain alone)."""
    from src.extraction import copyright_calculator as cc

    jurisdiction = jurisdiction or citation.get("publication_country")
    status = {
        "status": "unknown",
        "author_death_date": author_death_date,
        "determination_basis": "",
        "jurisdiction": cc.country_code(jurisdiction) or jurisdiction,
    }
    exception = cc.citation_exception(citation)
    if exception:
        status["status"], status["determination_basis"] = (
            cc.PUBLIC_DOMAIN,
            exception,
        )
        return status
    source = (death_date_source or {}).get("source")
    status["status"], status["determination_basis"] = _determine_by_term(
        _extract_pub_year(citation.get("publication_date", "")),
        author_death_date,
        jurisdiction,
        utc_now().year,
        # the enricher's citations name the kind as "type" (a book, an article)
        cc.published_work(
            {
                **citation,
                "document_type": citation.get("document_type") or citation.get("type"),
            }
        ),
        source in _NAME_MATCHED_SOURCES,
    )
    return status


def verify_archive_url(url: str, timeout: int = 10) -> Dict[str, Any]:
    """Verify archive URL is accessible and material is listed."""
    result = {
        "verified": False,
        "verification_date": utc_now_iso(),
        "verification_notes": None,
    }

    try:
        from src.utils.url_hygiene import safe_get

        response = safe_get(url, timeout=timeout)
        if response is None:
            result["verification_notes"] = "blocked or unreachable"
            logger.debug("Archive URL blocked/unreachable: %s", url)
            return result
        response.raise_for_status()

        result["verified"] = True
        result["verification_notes"] = f"HTTP {response.status_code}"
        logger.debug("Archive URL verified: %s", url)

    except requests.RequestException as e:
        result["verification_notes"] = f"HTTP error: {e}"
        observe_warn_counted(
            "supplemental_advanced",
            "archive_url_unreachable",
            key=("archive_url_unreachable", type(e).__name__),
            note="the archive URL could not be verified (it stays unverified and is retried next "
            "run); if it persists check the URL or the network",
            url=url[:120],
            reason=type(e).__name__,
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - any other failure is not "verified", and is said
        result["verification_notes"] = f"error: {type(e).__name__}"
        observe_error(
            "supplemental_advanced",
            "archive_url_verify_failed",
            note="verifying an archive URL raised an unexpected error; the URL stays "
            "unverified. Fix the cause (url_hygiene.safe_get), then re-run Phase 3",
            url=url[:120],
            err=f"{type(e).__name__}: {str(e)[:80]}",
        )

    return result


def _load_supplemental_data(supplemental_file: Path) -> Optional[Any]:
    """Load supplemental data from file."""
    try:
        with open(supplemental_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.error("Error reading supplemental file: %s", e)
        return None


def _extract_materials_from_data(data: Any) -> list:
    """Extract materials list from data (handles both list and dict formats)."""
    if isinstance(data, list):
        # Array of sub-event objects
        all_materials = []
        for sub_event in data:
            # Normalize plural key variant from legacy data
            if (
                "Supplemental_Materials" in sub_event
                and "Supplemental_Material" not in sub_event
            ):
                sub_event["Supplemental_Material"] = sub_event.pop(
                    "Supplemental_Materials"
                )
            all_materials.extend(sub_event.get("Supplemental_Material", []))
        return all_materials
    else:
        # Single object with materials array
        return data.get("materials", [])


def _stamp_isbn_source(material: dict, grok_client: Any, isbn: str) -> None:
    """Record where an ISBN came from (it is an LLM answer, not a record): source_metadata.isbn_source."""
    meta = material.get("source_metadata")
    if meta is None:
        meta = material["source_metadata"] = {}
    if isinstance(meta, dict):
        meta["isbn_source"] = {
            **_grok_provenance(grok_client),
            "isbn": isbn,
            "checksum_verified": True,
        }


def _enrich_isbn(
    material: dict, citation: dict, config: dict, grok_client: Any
) -> bool:
    """Enrich material with ISBN. Returns True if enriched."""
    material_type = citation.get("type", "")

    if (
        material_type == "book"
        and config.get("extract_isbn", False)
        and not citation.get("isbn")
    ):
        isbn = extract_isbn(citation, grok_client)
        if isbn:
            citation["isbn"] = isbn
            _stamp_isbn_source(material, grok_client, isbn)
            return True

    return False


def _grok_provenance(grok_client: Any) -> Dict[str, Any]:
    """Where an LLM answer came from: source, model, cache type, when asked."""
    model = None
    try:
        model = grok_client._get_model("supplemental_advanced")
    except Exception:  # a client without a model map: the source is still recorded
        model = getattr(grok_client, "model", None)
    return {
        "source": "grok",
        "model": model,
        "cache_type": "supplemental_advanced",
        "asked_at": utc_now_iso(),
    }


def _death_date_provenance(
    grok_client: Any, answer_date: str, author: str = ""
) -> Dict[str, Any]:
    """Where a death date came from (it is an LLM answer, not a record): deterministic provenance,
    with the RequestID of the question (``request_identity.request_id``, the same hash the request
    carries) so the answer can be traced to its request."""
    out = {**_grok_provenance(grok_client), "death_date": answer_date}
    if author:
        from src.utils import request_identity
        from src.utils.prompt_loader import render_prompt as _rp

        out["request_id"] = request_identity.request_id(
            _rp("author_death_date", author=author), None, "supplemental_advanced"
        )
    return out


def _open_library_death_source(entry: dict) -> Optional[Dict[str, Any]]:
    """The author's death date from Open Library (deterministic, free): a source dict or None."""
    from src.enrichment.book_editions import author_death_date

    try:
        found = author_death_date(entry)
    except Exception as e:  # noqa: BLE001 - Grok is the fallback; the failure is said
        observe_warn_counted(
            "supplemental_advanced",
            "open_library_death_date_failed",
            key=("open_library_death_date_failed", type(e).__name__),
            note="the Open Library author lookup raised; Grok is asked instead. Check "
            "src.enrichment.book_editions.author_death_date",
            reason=type(e).__name__,
        )
        return None
    return {**found, "asked_at": utc_now_iso()} if found else None


def _write_copyright_status(
    material: dict, citation: dict, author: str, grok_client: Any
) -> bool:
    """Look up the author's death date (Open Library first, Grok only when it has none) and write
    copyright_status with its death_date_source. A failed lookup writes NOTHING (deferred, never
    dropped: the field stays empty so the next run asks again) and alerts.
    """
    source = _open_library_death_source({**material, "citation": citation})
    death_date = source["death_date"] if source else None
    if death_date is None:
        death_date = get_author_death_date(author, grok_client)
        if death_date is None:
            return False  # alerted by get_author_death_date
        source = _death_date_provenance(grok_client, death_date, author)
    copyright_status = determine_copyright_status(
        citation, death_date, citation.get("publication_country"), source
    )
    copyright_status["death_date_source"] = source
    material["copyright_status"] = copyright_status
    return True


def _enrich_copyright(
    material: dict, citation: dict, config: dict, grok_client: Any
) -> bool:
    """Enrich material with copyright status. Returns True if enriched."""
    if not config.get("determine_copyright", False):
        return False

    from src.extraction.copyright_calculator import (
        drop_inherited_licence,
        drop_unsourced_unknown_death,
    )

    record_id = material.get("BibliographyID") or ""
    reset = drop_inherited_licence(material, record_id)
    reset = drop_unsourced_unknown_death(material, record_id) or reset
    author = _get_author_from_citation(citation)

    if author and not material.get("copyright_status"):
        wrote = _write_copyright_status(material, citation, author, grok_client)
        return wrote or reset

    return reset


def _enrich_archive_url(material: dict, config: dict) -> bool:
    """Enrich material with archive URL verification. Returns True if enriched."""
    if not config.get("verify_archive_urls", False):
        return False

    archive_info = material.get("archive_info", {})
    archive_url = archive_info.get("archive_url")

    if archive_url and not archive_info.get("verified"):
        verification = verify_archive_url(archive_url)
        archive_info.update(verification)
        return True

    return False


def _merge_changes(fresh: dict, before: dict, after: dict) -> None:
    """Apply what enrichment changed (``before`` -> ``after``) onto ``fresh`` in place, one level
    deep for dict values, so a concurrent writer's other fields survive."""
    for key, new in after.items():
        old = before.get(key)
        if new == old:
            continue
        if isinstance(new, dict) and isinstance(old, dict):
            cur = fresh.get(key)
            if isinstance(cur, dict):
                _merge_changes(cur, old, new)
                continue
        fresh[key] = new


def _save_merged(path: Path, before: dict, after: dict) -> bool:
    """Read-modify-write under the file lock: re-read the record, apply only enrichment's changes
    and save through the central guard. False when the guard refused (or the record is gone).
    """
    from src.utils.file_lock import locked_json

    with locked_json(path) as (fresh, save):
        if not isinstance(fresh, dict) or not fresh:
            return False
        _merge_changes(fresh, before, after)
        return bool(save(fresh))


def _save_enriched_data(
    supplemental_file: Path,
    data: Any,
    enriched_count: int,
    entity: Optional[str] = None,
    before: Optional[dict] = None,
) -> bool:
    """Save enriched data to file. Returns True if successful.

    When ``entity`` is given (e.g. "bibliography"), the write goes through the central write-guard
    (schema + mandatory-field validation + validation_stats alert on a block) instead of a raw
    write. With ``entity`` None (the supplemental-container file, not a single schema-governed
    entity) the write still goes through ``write_json_with_lock`` (locked, atomic).
    When ``before`` (the record as first read) is given, only the changes since then are merged onto
    the file's CURRENT content under its lock, so a concurrent update is not overwritten.
    """
    if enriched_count == 0:
        return True

    if entity:
        # NOTE: the guard validates against the schema resolved from the FILE PATH
        # (parent-dir name), not this entity arg — entity only version-stamps metadata.
        # Pass an entity whose name matches the output dir (bibliography -> output/bibliography/).
        from src.utils.file_lock import write_json_with_lock

        if before is not None:
            written = _save_merged(supplemental_file, before, data)
        else:
            written = write_json_with_lock(supplemental_file, data, entity=entity)
        if not written:
            observe_error(
                "supplemental",
                "enrichment_write_blocked",
                note="the schema guard blocked the enriched record (see the BLOCKED line above "
                "for the field); the enrichment is lost for this file until fixed - re-run "
                "Phase 3 enrichment for the book",
                entity=entity,
                file=supplemental_file.name,
                enriched=enriched_count,
            )
            return False
        logger.info("Enriched %d materials with advanced features", enriched_count)
        return True

    from src.utils.file_lock import write_json_with_lock

    try:
        if not write_json_with_lock(supplemental_file, data, entity="supplemental"):
            observe_error(
                "supplemental",
                "enrichment_write_blocked",
                note="the schema guard blocked the enriched supplemental file; the enrichment is "
                "lost for this file until fixed - re-run Phase 3 enrichment for the book",
                file=supplemental_file.name,
                enriched=enriched_count,
            )
            return False
        logger.info("Enriched %d materials with advanced features", enriched_count)
        return True
    except OSError as e:
        observe_error(
            "supplemental",
            "enrichment_write_failed",
            note="the enriched supplemental file could not be written; check disk space and "
            "permissions, then re-run Phase 3 enrichment for the book",
            file=supplemental_file.name,
            enriched=enriched_count,
            err=type(e).__name__,
        )
        return False


def enrich_bibliography(
    bibliography_dir: Path,
    config: Dict[str, Any],
    grok_client: Any,
) -> int:
    """Enrich bibliography files with ISBN, copyright, and archive verification.

    Reads individual bibliography JSON files from output/bibliography/.
    Returns number of files enriched.
    """
    if not bibliography_dir.exists():
        logger.warning("Bibliography directory not found: %s", bibliography_dir)
        return 0

    bib_files = [
        f
        for f in bibliography_dir.glob("*.json")
        if f.name not in ("index.json", "review_queue.json")
    ]

    if not bib_files:
        logger.info("No bibliography files found")
        return 0

    enriched_count = 0
    pending = (
        Pending()
    )  # batch rounds: visit every record so each one's requests are queued
    for bib_file in sorted(bib_files):
        with pending.item():
            if _enrich_bib_file(bib_file, config, grok_client):
                enriched_count += 1

    total = len(bib_files)
    logger.info("Enriched %d of %d bibliography files", enriched_count, total)
    # Q2 coverage observability: a machine-parseable rollup. NOTE: this is the ISBN/copyright/alt_title
    # enrichment step — finding nothing to add for a record is NORMAL (most records have no derivable
    # ISBN/copyright), so a 0-of-N here is NOT a failure and must NOT raise an anomaly (that was a
    # false alarm: the actual resolution + its genuine-failure anomaly live in
    # bibliography_resolver.resolve_bibliography_dir -> OBSERV bibliography.resolve_summary/anomaly).
    observe(
        "bibliography",
        "summary",
        status="ok",
        total=total,
        enriched=enriched_count,
        skipped=(total - enriched_count),
    )
    pending.raise_if_queued()
    return enriched_count


def _set_alt_title(data: dict, citation: dict, value: str) -> None:
    """Write alt_title to the ONE canonical place (top-level) and keep citation.alt_title
    in lockstep so the two copies never drift (validated by the output schema check)."""
    from src.utils.entity_records import set_alt_title

    data["citation"] = citation
    set_alt_title(data, value)


def _alt_title_looks_expanded(text: str) -> bool:
    """Heuristic: already-expanded titles have no bare green-book shorthand tokens, so we
    don't re-spend a Grok call. Conservative — only skips when clearly already full words.
    """
    if not text:
        return False
    shorthand = re.compile(
        r"\b(Interv|Ltr|Memo|Rpt|Jnl|Opns?|Div|Regt|Bn|Gp|Hq|AAR|FO|OCMH|FUSA|MS)\b"
    )
    return not shorthand.search(text)


def _enrich_alt_title(
    data: dict, citation: dict, config: dict, grok_client: Any
) -> bool:
    """Grok-expand the citation's verbatim shorthand into a full, searchable alt_title
    (SEMANTIC — Grok's job, not deterministic). Idempotent: skips if already expanded or if
    no Grok client. Returns True if alt_title changed."""
    if grok_client is None:
        return False
    verbatim = _resolve_verbatim(data, citation)
    if not verbatim:
        return False
    current = data.get("alt_title") or citation.get("alt_title") or ""
    if _alt_title_looks_expanded(current) and current:
        return False  # already expanded — don't re-spend a call

    expanded = _call_alt_title_expansion(grok_client, verbatim)
    if expanded and expanded != current:
        _set_alt_title(data, citation, expanded)
        logger.info("alt_title expanded: %r -> %r", verbatim[:50], expanded[:60])
        return True
    return False


def _resolve_verbatim(data: dict, citation: dict) -> str:
    """Resolve the citation's verbatim shorthand: citation.verbatim -> record verbatim_reference
    -> first mention's verbatim_reference. Returns the stripped string ('' if none)."""
    verbatim = citation.get("verbatim") or data.get("verbatim_reference") or ""
    if not verbatim:
        for m in data.get("mentions") or []:
            if m.get("verbatim_reference"):
                verbatim = m["verbatim_reference"]
                break
    return (verbatim or "").strip()


def _call_alt_title_expansion(grok_client: Any, verbatim: str) -> str:
    """Grok-expand the verbatim shorthand into a full searchable title. Fail-safe: a missing
    prompt template or a Grok error returns '' (leave alt_title as-is, never crash)."""
    from src.utils.prompt_loader import render_prompt

    try:
        prompt = render_prompt("bibliography_alt_title", verbatim=verbatim)
    except Exception:
        return ""
    # UNBOUND by design (owner rule 2026-11-11, src/utils/request_identity): the shorthand names a
    # work cited by many books, so the answer is about no single book (a BookID would be false and
    # would split the cache per book), and it is free text that cannot echo ids. Its proof is the
    # request id the batch returns with each result (batch_api.align_by_request_id), as for
    # ``bibliography_verify``. Pinned by tests/unit/test_loG3_bibliography.py.
    try:
        resp = grok_client.chat_completion(
            prompt=prompt,
            system_prompt=(
                "You expand WWII military-citation shorthand (US Army Green Book "
                "footnotes) into a full, human-readable, catalog-searchable title. Expand "
                "unit/document-type abbreviations and resolve a person to their full name "
                "only when you are confident. Do NOT invent facts. Return ONLY the expanded "
                "title text, no quotes or commentary."
            ),
            temperature=0.0,
            use_cache=True,
            cache_type="bibliography_alt_title",
        )
        return (resp or "").strip().strip('"').strip()
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001 - enrichment must never crash the pass
        logger.debug("alt_title expansion failed: %s", e)
        return ""


def _enrich_bib_file(bib_file: Path, config: Dict[str, Any], grok_client: Any) -> bool:
    """Enrich a single bibliography file. Returns True if changed."""
    data = _load_supplemental_data(bib_file)
    if not data or not isinstance(data, dict):
        return False

    citation = data.get("citation", {})
    if not citation or not isinstance(citation, dict):
        return False

    before = copy.deepcopy(
        data
    )  # to merge only OUR changes onto the file's current content
    changed = False
    pending = (
        Pending()
    )  # batch rounds: every sub-step queues its request in the same round
    for step in (
        lambda: _enrich_alt_title(data, citation, config, grok_client),
        lambda: _enrich_isbn(data, citation, config, grok_client),
        lambda: _enrich_copyright(data, citation, config, grok_client),
        lambda: _enrich_archive_url(data, config),
    ):
        with pending.item():
            changed = step() or changed

    if changed:
        # Honor the write-guard return: a schema-blocked write did NOT persist, so do not report
        # this record as enriched (which would inflate OBSERV bibliography.summary — the same
        # silent-success class fixed in the resolver/reconcile paths).
        if not _save_enriched_data(
            bib_file, data, 1, entity="bibliography", before=before
        ):
            pending.raise_if_queued()
            return False
    pending.raise_if_queued()  # what was answered is saved; the rest is asked next round
    return changed


def enrich_with_advanced_features(
    supplemental_file: Path,
    config: Dict[str, Any],
    grok_client: Any,
) -> int:
    """Enrich supplemental materials with Phase 3 features.

    Returns:
        Number of materials enriched
    """
    if not supplemental_file.exists():
        logger.warning("Supplemental file not found: %s", supplemental_file)
        return 0

    # Load materials
    data = _load_supplemental_data(supplemental_file)
    if data is None:
        return 0

    materials = _extract_materials_from_data(data)

    enriched_count = 0

    for material in materials:
        citation = material.get("citation", {})
        if not citation or not isinstance(citation, dict):
            logger.debug("Skipping material with invalid citation")
            continue

        # Enrich with various features
        if _enrich_isbn(material, citation, config, grok_client):
            enriched_count += 1

        if _enrich_copyright(material, citation, config, grok_client):
            enriched_count += 1

        if _enrich_archive_url(material, config):
            enriched_count += 1

    # Write updated file
    if not _save_enriched_data(supplemental_file, data, enriched_count):
        return 0

    return enriched_count
