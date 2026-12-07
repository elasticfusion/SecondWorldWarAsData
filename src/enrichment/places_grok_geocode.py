"""Online geocoding of un-geocoded place records via the Grok client.

The offline pass (:mod:`src.enrichment.places_geo`) leaves a work-queue of named
places that have no coordinates. This module resolves those, one place at a time,
by asking Grok for the coordinates of a *historical WWII* place (any theater —
European, Mediterranean, North African, CBI, Pacific, or naval), using the
record's hierarchy/country context to fix the region, and writing the result back
in the same nested ``coordinates`` schema the
extractor uses, then deriving ``bounding_box``/``map_urls`` via the offline
enricher (single source of truth for that derivation).

Design choices that match the existing pipeline:

* Asks through :meth:`GrokClient.extract_json` with the request-bound kind ``place_geocode``
  (``src/utils/request_identity``): repeated runs hit its cache (no duplicate spend) and an
  answer that does not echo the request's RequestID is never trusted.
* Verification, not fabrication: Grok returns a confidence and may return
  ``found=false``; a low-confidence or not-found result is recorded as an
  ``enrichment_status`` note and left un-geocoded (never a guessed coordinate).
* Idempotent: a place already geocoded, or already marked attempted, is skipped
  unless ``force=True``.

Only places whose name looks like a real settlement/feature are attempted
(unit-relative areas such as "5th Division sector" are skipped — see
:func:`src.enrichment.places_geo.is_geocodable_name`).
"""

from __future__ import annotations

import re
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Tuple

from pydantic import BaseModel, Field

from src.enrichment.places_geo import coords_verified, enrich_place, is_geocodable_name
from src.utils.record_delta import snapshot
from src.grok_client import BatchModeCollecting
from src.utils.clock import utc_now_iso
from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

# Confidence at/below which a Grok geocode is treated as unreliable: recorded for
# review but not written as a coordinate.
MIN_GEOCODE_CONFIDENCE = 0.5

# Marks a place's enrichment_status once a geocode has been attempted, so a
# re-run does not re-spend on it. Source-neutral (the geocoder may be OSM, Grok,
# or a cascade); the specific geocoder is recorded in the place's
# ``geocode_source`` field for provenance.
_STATUS_GEOCODED = "geocoded"
_STATUS_NOT_FOUND = "geocode_not_found"
_STATUS_LOW_CONF = "geocode_low_confidence"
# Transient geocode failure (API outage) — NON-terminal: deliberately NOT in _already_attempted, so
# a normal (non-force) re-run RETRIES it (a one-off Nominatim/Grok outage must not permanently mark a
# real place not_found).
_STATUS_ERROR = "geocode_error"

# T2-B (opt-in): elevation capture config. DEFAULT OFF — populated only when the phase-3 caller
# enables it (config places.capture_elevation). When on, a confident geocode also fetches the modern
# terrain elevation at the resolved coords from a DEM (reusing elevation_verify.terrain_elevation —
# cached, SSRF-safe, fail-safe) and stores it as places.elevation_m. The elevation is the MEASURED
# DEM value at the coordinates — NEVER derived from a 'Hill N' designation (the name-number may be
# feet or meters; we do not assume).
_ELEVATION_ENABLED = False
_ELEVATION_CACHE_DIR: Optional[Path] = None


def configure_elevation(enabled: bool, cache_dir: Optional[Path]) -> None:
    """Enable/disable opt-in elevation_m capture + set its on-disk cache dir. Called once by the
    phase-3 geocode setup from config. Default (unconfigured) is OFF."""
    global _ELEVATION_ENABLED, _ELEVATION_CACHE_DIR
    _ELEVATION_ENABLED = bool(enabled)
    _ELEVATION_CACHE_DIR = cache_dir


_SKIP_FILES = frozenset(
    {
        "index.json",
        "duplicate_report.json",
        "not_duplicates.json",
        "not_related.json",
        "review_queue.json",
        "related_groups_report.json",
        ".processed_events.json",
    }
)

_SYSTEM_PROMPT = (
    "You are a historical geographer specializing in World War II across ALL "
    "theaters: European, Mediterranean, North African, China-Burma-India (CBI), "
    "Pacific (incl. Central Pacific), and the naval theaters (North Atlantic, "
    "Pacific). Given a place name as it appears in operational records — plus any "
    "hierarchy/country context provided — return its modern coordinates. Use the "
    "provided context to place the name in the correct region (the same name can "
    "occur in different theaters). Names may be towns, rivers, forests, islands, "
    "atolls, reefs, terrain features, or open-ocean/maritime positions (which have "
    "coordinates but no country). If you cannot identify the place with reasonable "
    "confidence, say so rather than guessing."
)


class GeocodeResult(BaseModel):
    """Structured geocode answer from Grok."""

    found: bool = Field(description="True if the place was confidently identified")
    latitude: Optional[float] = Field(default=None, description="WGS84 latitude")
    longitude: Optional[float] = Field(default=None, description="WGS84 longitude")
    country: Optional[str] = Field(
        default=None, description="Modern country name, if known"
    )
    confidence: float = Field(
        default=0.0, description="Confidence in [0,1] that the coordinates are correct"
    )
    note: Optional[str] = Field(
        default=None, description="Any disambiguation or uncertainty note"
    )
    source: str = Field(
        default="grok",
        description="Geocoder that produced this result (e.g. grok, osm)",
    )
    # T2-C: identity cross-walk URLs captured from the geocoder (e.g. OSM relation/way, a
    # wikidata extratag) -> folded into place.sameAs[]. Empty unless the geocoder supplied them.
    external_ids: list = Field(
        default_factory=list,
        description="Identity URLs (OSM/Wikidata) for sameAs cross-walk",
    )
    # Provenance of the answer (all optional: only real values are ever set).
    query: Optional[str] = Field(
        default=None, description="The place name the geocoder was asked about"
    )
    model: Optional[str] = Field(
        default=None,
        description="Grok model the request was sent to (Grok geocoders only)",
    )
    request_id: Optional[str] = Field(
        default=None,
        description="request_identity.request_id of the Grok request (hash of what was asked)",
    )
    unparsed: bool = Field(
        default=False,
        description="True if Grok's reply could not be read as a geocode, even after one fresh "
        "ask: NOT a not-found (retried next run, never stored as terminal) and NOT an outage",
    )
    transient: bool = Field(
        default=False,
        description="True if this is a transient failure (API timeout/5xx/exception), NOT a genuine "
        "not-found — the caller must NOT persist a terminal not_found status (which would "
        "permanently skip the place on non-force re-runs).",
    )


@dataclass
class GeocodeRunReport:
    """Summary of a Grok geocoding run."""

    attempted: int = 0
    geocoded: int = 0
    not_found: int = 0
    low_confidence: int = 0
    skipped: int = 0
    errors: int = 0
    # Skip-reason breakdown (OBSERV): why a place was skipped, so "skipped N" is never
    # a black box. Sums to `skipped`.
    skip_no_name: int = 0
    skip_non_geocodable: int = 0  # unit-relative area ("5th Division sector"), etc.
    skip_has_coords: int = 0  # already geocoded (doesn't need it)
    skip_already_attempted: int = 0  # prior attempt recorded (not forced)
    unreadable: int = (
        0  # corrupt/unreadable place file (parse/OS error) — a real loss, not a skip
    )
    # left retriable (geocode_error): an outage, a Grok error or an unreadable reply (task 1.2f)
    retriable: int = 0
    # batch rounds: requests queued for the batch (not an answer, not an error); the pass raises
    # BatchModeCollecting once the whole directory has been visited
    queued: int = 0
    details: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Return a JSON-serializable dict."""
        return {
            "attempted": self.attempted,
            "geocoded": self.geocoded,
            "not_found": self.not_found,
            "low_confidence": self.low_confidence,
            "skipped": self.skipped,
            "errors": self.errors,
            "skip_no_name": self.skip_no_name,
            "skip_non_geocodable": self.skip_non_geocodable,
            "skip_has_coords": self.skip_has_coords,
            "skip_already_attempted": self.skip_already_attempted,
            "unreadable": self.unreadable,
            "retriable": self.retriable,
            "details": self.details,
        }


def _norm_person_name(text: str) -> str:
    """Normalize a name for the person cross-check using the SAME normalizer the people index was
    built with (``text_utils.normalize_name``: case-fold + ASCII-fold accents + punctuation strip),
    so hyphenated/accented/apostrophe names (Saint-Lô, O'Brien) match their index keys. Fail-safe to
    a simple lowering if the import is unavailable."""
    try:
        from src.utils.text_utils import normalize_name

        return normalize_name(text or "")
    except Exception:  # noqa: BLE001
        return " ".join(re.sub(r"[^0-9a-z]+", " ", (text or "").lower()).split())


def _known_person_names(places_dir: Path) -> set:
    """Set of normalized person names from the sibling ``people/index.json`` (keys ARE normalized
    names). Used to reject a prose-fallback toponym that is actually a PERSON ("General Patton" ->
    "Patton"). Empty set if unavailable. Best-effort."""
    try:
        idx = places_dir.parent / "people" / "index.json"
        if not idx.is_file():
            return set()
        data = json.loads(idx.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return set()
        return {
            _norm_person_name(k)
            for k in data
            if not k.startswith("_")  # skip _schema_version/_last_updated
        }
    except Exception:  # noqa: BLE001 - cross-check is best-effort
        return set()


_ULID_TAIL = re.compile(r"[_\-. ]*[0-9A-HJKMNP-TV-Z]{26}$", re.IGNORECASE)


def _stem_name(stem: str) -> str:
    """The place name in a file stem: the entity-id tail (``Aachen_01HZ...``) is not part of it
    (it would never match a corroborating mention)."""
    from src.utils.entity_index import strip_id_tail

    return strip_id_tail(_ULID_TAIL.sub("", stem.strip())).strip()


def clean_free_text(value: object, cap: int = 200) -> str:
    """Grok- or exception-authored text, safe to store in a place record that reviewers read:
    control/invisible characters removed, whitespace collapsed, at most ``cap`` characters.
    """
    from src.utils.text_controls import scrub

    return " ".join(scrub(value).split())[:cap]


def _place_name(
    place: dict, stem: Optional[str] = None, person_names: Optional[set] = None
) -> Optional[str]:
    """Return the best display name for a place, or None.

    Primary source is an explicit name field; next the FILE STEM (the deterministic entity key is
    the already-resolved place name, e.g. ``berlin.json`` -> "berlin" / ``ulm.json`` -> "ulm"), which
    is clean by construction and must NOT be rejected for being short. Only as a last resort — a
    record carrying no name anywhere, with the toponym trapped inside a mention's prose
    ``original_text`` — do we try to recover a name from that prose, and then only a capitalized
    toponym corroborated by context (never the whole clause).
    """
    name = (
        place.get("current_name")
        or place.get("name")
        or place.get("place_name")
        or place.get("identified_as")
    )
    if name:
        return name
    # The file stem IS the place name (entity key). Clean, already-resolved — short is fine.
    if stem:
        s = _stem_name(stem)
        if s and s.lower() not in ("index", "duplicate_report"):
            return s
    # Last resort: recover a toponym from a mention's prose.
    return _recover_name_from_mentions(place, stem, person_names)


def _recover_name_from_mentions(
    place: dict, stem: Optional[str], person_names: Optional[set]
) -> Optional[str]:
    """Last-resort name recovery: scan each mention's prose ``original_text`` for a capitalized
    toponym corroborated by the stem (never a whole clause). Rejects a candidate that matches a
    known PERSON name (a bare proper noun from prose may be a person, not a place). Returns the
    first accepted toponym or None."""
    for m in (place.get("event_mentions") or []) + (place.get("mentions") or []):
        ot = ((m or {}).get("original_text") or "").strip()
        cand = _toponym_from_prose(ot, corroborate=stem)
        if not cand:
            continue
        if person_names:
            matched = _matches_known_person(cand, person_names)
            if matched:
                observe(
                    "geocode",
                    "prose_candidate_is_person",
                    status="ok",
                    rejected=cand,
                    matched_person=matched,
                )
                continue
        return cand
    return None


def _matches_known_person(candidate: str, person_names: set):
    """Return the matched person key if ``candidate`` is a known person name (optionally with a
    leading military TITLE), else None. Title-aware: after stripping a leading run of title tokens
    the remainder must EQUAL a known person key, so a place sharing a trailing surname ("Patton
    Ridge") is not rejected. KNOWN LIMITATION (accepted): a place whose LEADING words are title
    tokens and whose remainder equals a person surname ("Field Marshal Ridge" + person "ridge")
    would be rejected — rare, and the only cost is the place stays ungeocoded+flagged (not
    mis-located). The matched key is returned so a rejection is debuggable."""
    norm = _norm_person_name(candidate)
    if not norm:
        return None
    if norm in person_names:
        return norm
    tokens = norm.split()
    i = 0
    while i < len(tokens) and tokens[i] in _MILITARY_TITLE_TOKENS:
        i += 1
    if i > 0:
        remainder = " ".join(tokens[i:])
        if remainder and remainder in person_names:
            return remainder
    return None


# Leading title tokens that may prefix a person's name in prose (normalized, punctuation-stripped).
_MILITARY_TITLE_TOKENS = frozenset(
    {
        "general",
        "gen",
        "lieutenant",
        "lt",
        "colonel",
        "col",
        "major",
        "maj",
        "captain",
        "capt",
        "sergeant",
        "sgt",
        "corporal",
        "cpl",
        "private",
        "pvt",
        "field",
        "marshal",
        "admiral",
        "adm",
        "brigadier",
        "brig",
        "commander",
        "cmdr",
        "commodore",
        "president",
        "prime",
        "minister",
        "generalmajor",
        "generaloberst",
        "oberst",
        "hauptmann",
        "leutnant",
        "feldmarschall",
    }
)


# Common function/connective words that are not part of a place name. This set is deliberately
# SMALL: its only job is to bound a capitalized phrase (so "They attacked Aachen" yields "Aachen",
# not "They ... Aachen"). It intentionally does NOT try to classify proper nouns — two capitalized
# words in a row do NOT disqualify a place ("New York City", "New Jersey", "Monte Cassino"), and a
# codename/surname phrase ("Operation Cobra", "General Patton") is extracted INTACT and handed to the
# Grok geocoder, which quickly returns not-found for a non-place. Over-stripping here would fragment
# real multi-word toponyms, so we keep the list to genuine function words only.
_PROSE_CAP_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "they",
        "we",
        "he",
        "she",
        "it",
        "his",
        "her",
        "their",
        "our",
        "this",
        "that",
        "these",
        "those",
        "and",
        "but",
        "or",
        "nor",
        "for",
        "so",
        "yet",
        "on",
        "in",
        "at",
        "by",
        "to",
        "of",
        "german",
        "germans",
        "american",
        "americans",
        "british",
        "allied",
        "allies",
        "enemy",
        "when",
        "while",
        "after",
        "before",
        "during",
        "then",
        "now",
        "two",
        "three",
        "first",
        "second",
    }
)


def _toponym_from_prose(text: str, corroborate: Optional[str] = None) -> Optional[str]:
    """Recover a place name from a prose ``original_text`` using capitalization + context.

    Mid-sentence capitalization is the signal: a capitalized token that is NOT sentence-initial and
    NOT a prose stopword is very likely a proper noun. We extract the longest run of such capitalized
    tokens (handles "Monte Cassino", "Saint-Lô", "Hürtgen Forest"). To guard the hard
    sentence-initial case ("Ulm was on fire." — "Ulm" is capitalized only because it starts the
    sentence), a sentence-initial single capitalized token is accepted ONLY if ``corroborate`` (the
    file stem) matches it. Returns None when nothing qualifies (record stays ungeocoded + flagged,
    rather than geocoded off prose).
    """
    # RADON-INHERENT (C16): a single stateful scanner — the while-loop maintains run state
    # (sentence-initial tracking, run extension, boundary close) + a final corroboration guard, all
    # sharing mutable locals. Pulling the scan into a helper would pass that state bundle back and
    # forth and obscure the algorithm; the _norm/_is_cap/_ends_sentence closures are already split.
    t = (text or "").strip()
    if not t or len(t) > 200:
        return None
    # Token stream with position; a token is "name-like capitalized" if it starts with an
    # uppercase/accented-uppercase letter and is not a stopword.
    tokens = re.findall(r"[^\s]+", t)

    def _norm(tok: str) -> str:
        return re.sub(r"[^0-9A-Za-zÀ-ÿ'’-]", "", tok)

    def _is_cap(tok: str) -> bool:
        w = _norm(tok)
        if not w or w.lower() in _PROSE_CAP_STOPWORDS:
            return False
        return w[0].isupper() or (len(w) == 1 and w.isalpha() and w.isupper())

    def _ends_sentence(tok: str) -> bool:
        # A sentence terminator may be followed by closing wrappers ("Aachen." / (Metz.) / 'Caen.');
        # strip trailing wrapping chars before testing so a quoted/parenthesized boundary still
        # closes the run (otherwise adjacent-sentence cities could fuse).
        return tok.rstrip("\"'”’)]}»").endswith((".", "!", "?"))

    # Find the longest consecutive run of capitalized name-like tokens, tracking whether the run
    # begins at sentence start (index 0, or right after sentence-ending punctuation). A run STOPS at
    # a sentence boundary: a token ending in . ! ? (possibly wrapped in closing quotes/brackets)
    # closes the current run (so "Aachen. Cologne" does not fuse into a fake "Aachen Cologne" — they
    # are two separate runs, each subject to the sentence-initial corroboration guard below).
    best: list = []
    best_sentence_initial = True
    i = 0
    prev_ended_sentence = True  # position 0 is sentence-initial
    while i < len(tokens):
        if _is_cap(tokens[i]):
            run = [tokens[i]]
            run_initial = prev_ended_sentence
            # If this very token ends a sentence, the run is just this token.
            ends_sentence = _ends_sentence(tokens[i])
            j = i + 1
            while not ends_sentence and j < len(tokens) and _is_cap(tokens[j]):
                run.append(tokens[j])
                ends_sentence = _ends_sentence(tokens[j])
                j += 1
            if len(run) > len(best):
                best = run
                best_sentence_initial = run_initial
            prev_ended_sentence = _ends_sentence(tokens[j - 1])
            i = j
        else:
            prev_ended_sentence = _ends_sentence(tokens[i])
            i += 1

    if not best:
        return None
    cand = " ".join(_norm(x) for x in best).strip()
    if not cand:
        return None
    # A capitalized run that BEGINS a sentence is ambiguous — the leading token may be capitalized
    # only because it starts the sentence ("Ulm was on fire." / "Monte Cassino fell."). A
    # sentence-initial run (single OR multi-token) is therefore accepted only when the file stem
    # corroborates its first token. A run that is NOT sentence-initial is a confident mid-sentence
    # proper-noun phrase and is accepted as-is.
    if best_sentence_initial:
        if corroborate and _norm(best[0]).lower() == corroborate.strip().lower():
            return cand
        return None
    return cand


def _needs_geocode(place: dict) -> bool:
    """True if a place has no coordinates yet - or only a GUESS (Phase-2 extraction coordinates:
    no ``geocode_source``, not stated exact; ``places_geo.coords_verified``). Phase 2 no longer
    asks for coordinates, but 215 places of the corpus (2026-11-12) still carry such guesses with
    a made-up confidence 0.8: without this the geocoder skipped every one of them."""
    if not _has_coords(place):
        return True
    return not coords_verified(place)


def _has_coords(place: dict) -> bool:
    coords = place.get("coordinates") or {}
    lat, lon = coords.get("latitude"), coords.get("longitude")
    return not (lat in (None, 0, 0.0) and lon in (None, 0, 0.0))


_GUESS_FIELDS = ("coordinates", "latitude", "longitude", "bounding_box", "map_urls")


def _drop_guess(place: dict) -> None:
    """Remove an unverified (Phase-2 guessed) coordinate and what was derived from it: the
    geocoder could not confirm it, and once the place carries a ``geocode_source`` a kept guess
    would read as a real geocode (``places_geo.coords_verified``)."""
    for key in _GUESS_FIELDS:
        place.pop(key, None)
    observe(
        "geocode",
        "guess_dropped",
        status="ok",
        place=str(place.get("PlaceID") or place.get("current_name") or "?")[:40],
        note="unconfirmed Phase-2 coordinate removed",
    )


def _prompt_for(name: str, place: dict) -> str:
    """Build the geocoding prompt, including any hierarchy/alias context."""
    context_bits = []
    hierarchy = place.get("hierarchy")
    if hierarchy:
        context_bits.append(f"Known hierarchy/context: {hierarchy}")
    aliases = place.get("aliases") or place.get("historical_names")
    if aliases:
        context_bits.append(f"Also known as: {', '.join(map(str, aliases))}")
    from src.utils import geocode_context

    area = geocode_context.from_record(place)
    if area:
        context_bits.append(f"Expected area: {geocode_context.describe(area)}")
    context = ("\n" + "\n".join(context_bits)) if context_bits else ""
    return (
        f"Place name from WWII US Army records: {name!r}.{context}\n"
        "Return the modern WGS84 latitude/longitude, modern country, a confidence "
        "in [0,1], and set found=false if you cannot identify it confidently.\n"
        "Output ONLY a compact JSON object, no prose, of the form: "
        '{"found": true, "latitude": 50.77, "longitude": 6.08, '
        '"country": "Germany", "confidence": 0.9, "note": null}'
    )


def geocode_place(name: str, place: dict, grok_client: Any) -> GeocodeResult:
    """Ask Grok to geocode one place name; returns the structured result.

    Asks through ``ask_geocode`` (request-bound ``extract_json``) with an explicit bare-JSON
    instruction and reads the reply into :class:`GeocodeResult`. (This is more robust than the generic
    structured-output path for terse geocode replies: it avoids a reasoning
    model wrapping the answer in prose that trips JSON parsing.)
    """
    result = ask_geocode(grok_client, _prompt_for(name, place), _SYSTEM_PROMPT, "grok")
    result.query = name
    return result


GEOCODE_KIND = (
    "place_geocode"  # request-bound (request_identity.REQUEST_BOUND), owner Q7
)
_GEOCODE_TEMPERATURE = 0.1


def _ask_geocode_once(
    grok_client: Any, prompt: str, system_prompt: str, source: str
) -> Tuple[GeocodeResult, bool]:
    """One identity-checked geocode ask: ``(result, final)``; ``final`` = return it as is (an
    identity mismatch or a Grok error: retried next run, never re-asked now)."""
    from src.grok_client import GrokIdentityError, GrokParseError, GrokTruncationError

    try:
        data = grok_client.extract_json(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=_GEOCODE_TEMPERATURE,
            cache_type=GEOCODE_KIND,
        )
    except BatchModeCollecting:
        raise  # queued for the batch: not an error
    except GrokIdentityError as exc:
        # the answer belongs to another request: never used (the client evicted it and
        # alerted); retried next run
        return _unusable(source, f"answer identity mismatch: {exc}", "identity"), True
    except (GrokParseError, GrokTruncationError) as exc:
        return _unread(f"unreadable reply: {clean_free_text(exc)}"), False
    except Exception as exc:  # noqa: BLE001 - one place's error: retried next run
        logger.warning("Geocode (%s) Grok call failed: %s", source, exc)
        return (
            GeocodeResult(
                found=False,
                note=f"grok error: {clean_free_text(exc)}",
                source=source,
                transient=True,
            ),
            True,
        )
    return _geocode_from_data(data), False


def ask_geocode(
    grok_client: Any, prompt: str, system_prompt: str, source: str
) -> GeocodeResult:
    """The ONE way a Grok geocoder asks and reads its answer (places, hills, situational areas;
    task 1.2f). The request is REQUEST-BOUND (owner Q7, 2026-12-07): asked through ``extract_json``
    with ``place_geocode``, so it carries its own RequestID and an answer that does not echo it is
    never trusted (``src/utils/request_identity``).

    A Grok error is ``transient`` (the place is retried next run, never stored as not-found; an
    outage itself stops the run, it is not an Exception). A reply that cannot be read, or whose
    identity is wrong, is evicted from the cache and (unreadable only) asked once more; still
    unusable, it is ``unparsed``: retried next run, never a not-found."""
    from src.utils.grok_choice import can_reask, evictor

    evict = evictor(
        grok_client, prompt, system_prompt, GEOCODE_KIND, _GEOCODE_TEMPERATURE
    )
    result = GeocodeResult(found=False, note="not asked", unparsed=True, source=source)
    for attempt in (1, 2) if can_reask(grok_client) else (1,):
        result, final = _ask_geocode_once(grok_client, prompt, system_prompt, source)
        if final:
            return result
        result.source = source
        result.model, result.request_id = _grok_identity(
            grok_client, prompt, system_prompt
        )
        if not result.unparsed:
            return result
        # never keep an unreadable reply as THE answer (it would be re-read every run)
        if evict is not None:
            evict()
        observe(
            "geocode",
            "unparsed_reply",
            status="warn",
            source=source,
            attempt=attempt,
            note=result.note or "",
        )
    return result


def _unread(note: str) -> GeocodeResult:
    return GeocodeResult(found=False, note=note, unparsed=True)


def _unusable(source: str, note: str, why: str) -> GeocodeResult:
    """A reply that is never used and not asked again now (retried next run)."""
    observe(
        "geocode",
        "unparsed_reply",
        status="warn",
        source=source,
        attempt=1,
        note=f"{why}: {note}"[:200],
    )
    return GeocodeResult(found=False, note=note, unparsed=True, source=source)


def _grok_identity(
    grok_client: Any, prompt: str, system_prompt: str
) -> "tuple[Optional[str], Optional[str]]":
    """(model, RequestID) of a geocode request, each only when real: the model the client sends
    ``place_geocode`` requests to, and the RequestID it asked with - recorded only when the
    answer ECHOED it (``answer_was_proven``): an answer accepted without its echo is not proven to
    be this request's, and its provenance must not claim it."""
    from src.extraction.source_recheck import answer_identity

    ident = answer_identity(grok_client, prompt, GEOCODE_KIND, system_prompt)
    rid = ident.get("request_id")
    proven = getattr(grok_client, "answer_was_proven", None)
    if rid and not (
        callable(proven)
        and proven(prompt, system_prompt, GEOCODE_KIND, _GEOCODE_TEMPERATURE)
    ):
        rid = None
    return ident.get("model"), rid


_OSM_OBJECT_URL = re.compile(
    r"^https://www\.openstreetmap\.org/(node|way|relation)/(\d+)$"
)
_PROVENANCE_KEYS = (
    "geocode_query",
    "geocode_license",
    "geocode_attribution",
    "geocode_osm_type",
    "geocode_osm_id",
    "geocode_model",
    "geocode_request_id",
)
OSM_LICENSE = "ODbL"
OSM_ATTRIBUTION = "© OpenStreetMap contributors"


def _osm_object(external_ids: list) -> Optional[tuple]:
    """(osm_type, osm_id) from the OSM object URL the geocoder captured, else None."""
    for url in external_ids or []:
        found = _OSM_OBJECT_URL.match(str(url))
        if found:
            return found.group(1), int(found.group(2))
    return None


def _record_geocode_provenance(place: dict, result: "GeocodeResult") -> None:
    """Stamp where/when/how a stored coordinate came from. Only values the geocoder really
    supplied: OSM -> licence + attribution + object type/id (from its captured URL); Grok ->
    model + RequestID (when the client has one). ``geocoded_at`` and ``geocode_query`` always.

    ``geocoded_at`` is the time the answer was APPLIED: the client does not expose when a cached
    answer was first given, so for a cache hit it is the apply time, not the ask time.
    """
    for (
        stale
    ) in _PROVENANCE_KEYS:  # a re-geocode must not keep the previous geocoder's values
        place.pop(stale, None)
    place["geocoded_at"] = utc_now_iso()
    if result.query:
        place["geocode_query"] = result.query
    if result.source == "osm":
        place["geocode_license"] = OSM_LICENSE
        place["geocode_attribution"] = OSM_ATTRIBUTION
        obj = _osm_object(list(getattr(result, "external_ids", None) or []))
        if obj:
            place["geocode_osm_type"], place["geocode_osm_id"] = obj
    if result.model:
        place["geocode_model"] = result.model
    if result.request_id:
        place["geocode_request_id"] = result.request_id


def _parse_geocode_reply(raw: str) -> GeocodeResult:
    """Parse a Grok reply (text) into a GeocodeResult, tolerating code fences/prose.

    Extracts the first JSON object in the reply; a reply with no parseable JSON (or one that
    is not a geocode) is ``unparsed`` rather than raising, so one odd reply never aborts a
    batch - and is never read as "not found" (task 1.2f).
    """
    text = (raw or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return _unread("no JSON in reply")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return _unread("unparseable reply")
    return _geocode_from_data(data)


def _geocode_from_data(data: Any) -> GeocodeResult:
    """A parsed JSON answer as a GeocodeResult; anything that is not a geocode object is
    ``unparsed`` (never a not-found)."""
    from pydantic import ValidationError

    if not isinstance(data, dict):
        return _unread("reply is not a JSON object")
    try:
        result = GeocodeResult.model_validate(data)
    except (ValidationError, TypeError):
        return _unread("unparseable reply")
    # our own flags, never Grok's: a reply cannot mark itself an outage or unreadable
    result.unparsed = result.transient = False
    # Grok-authored free text is shown to reviewers: bounded and without control characters
    if result.note:
        result.note = clean_free_text(result.note)
    if result.country:
        result.country = clean_free_text(result.country, 80)
    return result


def _valid_wgs84(lat, lon) -> bool:
    """True if (lat, lon) are within WGS84 range. Guards against an LLM returning an
    impossible coordinate (e.g. lat=999) that must never be persisted as a geocode."""
    return (
        lat is not None
        and lon is not None
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
    )


def _reject_out_of_range(place: dict, result: GeocodeResult) -> str:
    """Record a confident-but-impossible coordinate as not-found (never persist garbage)."""
    observe(
        "geocode",
        "out_of_range",
        status="warn",
        place=str(place.get("PlaceID") or place.get("name") or "?")[:40],
        lat=result.latitude,
        lon=result.longitude,
        source=result.source,
        note="rejected",
    )
    place["enrichment_status"] = _STATUS_NOT_FOUND
    place["geocode_source"] = result.source
    place["geo_review"] = (
        f"rejected out-of-range coordinates ({result.latitude}, {result.longitude})"
    )
    return _STATUS_NOT_FOUND


def _non_geocoded_status(place: dict, result: GeocodeResult) -> Optional[str]:
    """Handle the non-happy-path geocode outcomes (transient outage / not-found / low-confidence),
    folding the status into ``place``. Returns the status set, or None if the result is a confident
    hit that ``_apply_result`` should persist as coordinates."""
    if getattr(result, "unparsed", False):
        # Grok's reply could not be read, even after a fresh ask: non-terminal (retried next
        # run), and not an outage (the geocoder-down streak ignores it)
        place["enrichment_status"] = _STATUS_ERROR
        place["geocode_source"] = result.source
        return _STATUS_ERROR
    if getattr(result, "transient", False):
        # Transient API failure — non-terminal so a non-force re-run retries (never permanently
        # mark a real place not_found on a one-off outage).
        place["enrichment_status"] = _STATUS_ERROR
        place["geocode_source"] = result.source
        observe(
            "geocode",
            "transient_error",
            status="ok",
            place=str(place.get("PlaceID") or place.get("name") or "?")[:40],
            note_=str(result.note)[:80],
        )
        return _STATUS_ERROR
    if not result.found or result.latitude is None or result.longitude is None:
        place["enrichment_status"] = _STATUS_NOT_FOUND
        place["geocode_source"] = result.source
        return _STATUS_NOT_FOUND
    if result.confidence <= MIN_GEOCODE_CONFIDENCE:
        place["enrichment_status"] = _STATUS_LOW_CONF
        place["geocode_source"] = result.source
        if result.note:
            place["geo_review"] = f"low-confidence geocode: {result.note}"
        return _STATUS_LOW_CONF
    return None


def _clear_geocode_provenance(place: dict) -> None:
    """A place left WITHOUT a geocoded coordinate carries no geocode provenance (a previous
    geocoder's values would read as this outcome's). A place that keeps coordinates keeps its.
    """
    if not _has_coords(place):
        for key in (*_PROVENANCE_KEYS, "geocoded_at"):
            place.pop(key, None)


def _apply_result(place: dict, result: GeocodeResult) -> str:
    """Fold a geocode result into ``place``; return the enrichment_status set.

    A confident hit writes nested ``coordinates`` (with precision/confidence) and
    derives bounding box / map URLs via the offline enricher. A not-found or
    low-confidence result records a status note and leaves the place un-geocoded
    (never a guessed coordinate).
    """
    guessed = _has_coords(place) and not coords_verified(place)
    early = _non_geocoded_status(place, result)
    if early is not None:
        if guessed:
            _drop_guess(place)
        _clear_geocode_provenance(place)
        return early

    # WGS84 range guard: a confident result with impossible coordinates (e.g. an LLM returning
    # lat=999) must NOT be persisted as a valid geocode. Reject as not-found.
    if not _valid_wgs84(result.latitude, result.longitude):
        status = _reject_out_of_range(place, result)
        _clear_geocode_provenance(place)
        return status

    place["coordinates"] = {
        "latitude": result.latitude,
        "longitude": result.longitude,
        "precision": "approximate",
        "confidence": round(result.confidence, 2),
    }
    # Mirror to the top-level latitude/longitude the schema also carries at the root — the
    # semantic quality-flag check (_geo_flags) reads the TOP-LEVEL fields, so without this a
    # successfully-geocoded place would still be flagged geo_missing_coords.
    place["latitude"] = result.latitude
    place["longitude"] = result.longitude
    if result.country:
        place["country"] = result.country
    place["geocode_source"] = result.source
    _record_geocode_provenance(place, result)
    place["enrichment_status"] = _STATUS_GEOCODED
    # T2-C: fold any identity cross-walk ids the geocoder captured (OSM/Wikidata) into sameAs[].
    ext = getattr(result, "external_ids", None)
    if ext:
        try:
            from src.extraction.enrich_places import _add_place_sameas

            _add_place_sameas(place, extra=list(ext))
            observe(
                "place",
                "sameas_osm",
                status="ok",
                count=len(ext),
            )
        except Exception as e:  # noqa: BLE001
            observe_warn_counted(
                "geocode",
                "sameas_fold_failed",
                key=(type(e).__name__,),
                note="the OSM/Wikidata links of a geocoded place were not folded into sameAs; "
                "code defect in _add_place_sameas, fix it and re-run the geocode step",
                err=type(e).__name__,
            )
    _capture_elevation(place, result.latitude, result.longitude)
    enrich_place(place)  # derive bounding_box + map_urls + any outlier flag
    return _STATUS_GEOCODED


def _capture_elevation(place: dict, lat: float, lon: float) -> None:
    """T2-B (opt-in): set places.elevation_m = the MEASURED DEM elevation at the resolved coords.
    Reuses elevation_verify.terrain_elevation (cached, SSRF-safe, provenance-recorded). Default OFF;
    fail-safe (never blocks the geocode); NEVER derived from a 'Hill N' name-number. null-over-guess.
    """
    if not _ELEVATION_ENABLED or _ELEVATION_CACHE_DIR is None:
        return
    try:
        from src.enrichment.elevation_verify import terrain_elevation

        elev = terrain_elevation(lat, lon, _ELEVATION_CACHE_DIR)
        if isinstance(elev, (int, float)):
            place["elevation_m"] = round(float(elev), 1)
            observe(
                "place",
                "elevation",
                status="ok",
                m=round(place["elevation_m"], 1),
            )
    except Exception as e:  # noqa: BLE001 - elevation is best-effort, never fatal
        observe_warn_counted(
            "geocode",
            "elevation_capture_failed",
            key=(type(e).__name__,),
            note="a place's measured elevation was not captured (the geocode itself is kept); "
            "check the elevation service/cache if this repeats",
            err=type(e).__name__,
        )


def _already_attempted(place: dict) -> bool:
    """True if this place was already geocoded or attempted.

    Recognizes the current source-neutral statuses and the legacy ``grok_*``
    names an earlier run wrote, so a normal (non-force) re-run does not
    re-attempt them.
    """
    return place.get("enrichment_status") in (
        _STATUS_GEOCODED,
        _STATUS_NOT_FOUND,
        _STATUS_LOW_CONF,
        # Legacy names from before status labels were made source-neutral.
        "grok_geocoded",
        "grok_geocode_not_found",
        "grok_geocode_low_confidence",
    )


def geocode_places_dir(
    places_dir: Path,
    grok_client: Any,
    write: bool = False,
    force: bool = False,
    limit: Optional[int] = None,
    geocoder: Optional[Any] = None,
) -> GeocodeRunReport:
    """Geocode un-geocoded, geocodable place files in ``places_dir`` via Grok.

    Args:
        places_dir: The places output directory.
        grok_client: A ``GrokClient`` (or compatible) exposing
            ``extract_json``. May be None if a non-LLM ``geocoder`` is given.
        write: Persist updated place files when True.
        force: Re-attempt places already marked attempted.
        limit: Optional cap on the number of geocode calls (for a bounded run).
        geocoder: Optional ``geocode(name, place, client) -> GeocodeResult``
            callable used instead of the default Grok geocoder. Use
            :func:`cascade_geocoder` to try one geocoder then fall back to
            another (e.g. Nominatim first, Grok for misses).

    Returns:
        A :class:`GeocodeRunReport`.
    """
    resolve = geocoder or geocode_place
    report = GeocodeRunReport()
    if not places_dir.is_dir():
        return report

    # Build the known-person-names set ONCE for the run (entity-context cross-check, #449 follow-up).
    person_names = _known_person_names(places_dir)
    if person_names:
        observe(
            "geocode",
            "person_crosscheck_loaded",
            status="ok",
            names=len(person_names),
        )
    else:
        observe(
            "geocode",
            "person_crosscheck_unavailable",
            status="ok",
            note="no people index: prose toponym person-disambiguation disabled this pass",
        )

    _geocode_all(
        places_dir, grok_client, write, force, limit, report, resolve, person_names
    )
    if report.queued:
        # batch rounds: every place was visited (so every request is queued); the step is
        # pending and the next pass has the answers. What was answered is already written.
        exc = BatchModeCollecting(f"{report.queued} geocode requests queued")
        exc.geocoded = report.geocoded  # type: ignore[attr-defined]
        raise exc
    _log_geocode_summary(report)
    return report


GEOCODER_DOWN_STREAK = 5  # transient failures in a row: the geocoder is down
_GROK_SOURCES = frozenset({"grok", "grok_hill", "situational"})


def _geocode_all(places_dir, grok_client, write, force, limit, report, resolve, people):
    """Geocode every place file; stop the pass when the geocoder looks down (owner decision
    D8d: GEOCODER_DOWN_STREAK transient failures in a row -> alert, stamp nothing more).
    """
    streak = 0
    for path in sorted(places_dir.glob("*.json")):
        if path.name in _SKIP_FILES:
            continue
        if limit is not None and report.attempted + report.queued >= limit:
            break
        attempted = report.attempted
        _geocode_one_file(path, grok_client, write, force, report, resolve, people)
        if report.attempted > attempted:  # this place was geocoded (not skipped)
            # a transient result, or the geocoder raising (no status), both mean "not answered"
            last = report.details[-1]
            # the streak means "Nominatim is down": a Grok geocoder's error or unreadable reply
            # is not that (a real Grok outage stops the run on its own)
            transient = (
                last.get("status") in (_STATUS_ERROR, None)
                and not last.get("unparsed")
                and last.get("source") not in _GROK_SOURCES
            )
            streak = streak + 1 if transient else 0
        if streak >= GEOCODER_DOWN_STREAK:
            _alert_geocoder_down(streak)
            return


def _alert_geocoder_down(streak: int) -> None:
    """Owner decision D8d (task 1.2f): Nominatim unreachable -> skip geocoding for this run,
    stamp nothing (the places already tried are left retriable), alert."""
    from src.utils.observe import observe_error

    observe_error(
        "geocode",
        "geocoder_unavailable",
        note=(
            f"{streak} places in a row failed transiently, so the geocoder (Nominatim) looks "
            "down: geocoding is skipped for the rest of this run and no coordinates were "
            "guessed. Those places are left retriable; check Nominatim status if this repeats"
        ),
        streak=streak,
    )


def _log_geocode_summary(report: "GeocodeRunReport") -> None:
    """Emit the run-summary logs + canonical OBSERV for a geocode directory pass."""
    logger.info(
        "Geocoding: attempted %d, geocoded %d, not-found %d, low-conf %d, "
        "skipped %d, errors %d",
        report.attempted,
        report.geocoded,
        report.not_found,
        report.low_confidence,
        report.skipped,
        report.errors,
    )
    try:
        observe(
            "geocode",
            "dir",
            status=(
                "warn"
                if (report.unreadable or report.errors or report.retriable)
                else "ok"
            ),
            attempted=report.attempted,
            geocoded=report.geocoded,
            not_found=report.not_found,
            low_conf=report.low_confidence,
            errors=report.errors,
            unreadable=report.unreadable,
            retriable=report.retriable,
            skipped=report.skipped,
            skip_no_name=report.skip_no_name,
            skip_non_geocodable=report.skip_non_geocodable,
            skip_has_coords=report.skip_has_coords,
            skip_already_attempted=report.skip_already_attempted,
        )
    except Exception:  # noqa: BLE001 - observability must never break the pass
        pass


def _checked_against_area(result: "GeocodeResult", place: dict) -> "GeocodeResult":
    """A hit far outside the place's expected area (``geocode_context``: the map it was read from)
    is another place of the same name: it is demoted below the confidence threshold, so the next
    geocoder is tried and, if none does better, the place is flagged low confidence for review
    instead of being given the wrong coordinates."""
    from src.utils.geocode_context import outside

    if not getattr(result, "found", False):
        return result
    away = outside(place, result.latitude, result.longitude)
    if away is None:
        return result
    observe(
        "geocode",
        "outside_map_area",
        status="ok",
        place=str(place.get("PlaceID") or "?")[:40],
        km=round(away, 0),
        source=result.source,
    )
    note = f"{away:.0f} km from the area of the map it was read from"
    return result.model_copy(
        update={
            "confidence": min(result.confidence, MIN_GEOCODE_CONFIDENCE),
            "note": f"{result.note}; {note}" if result.note else note,
        }
    )


def cascade_geocoder(*geocoders: Any) -> Any:
    """Compose geocoders into one that tries each until a confident hit.

    Returns a ``geocode(name, place, client) -> GeocodeResult`` callable that
    calls each geocoder in order and returns the first result that is ``found``
    with confidence above the low threshold. If none is confident, it returns
    the best (highest-confidence) result seen — so a low-confidence match is
    still surfaced (and flagged) rather than discarded.
    """

    def geocode(name: str, place: dict, client: Any) -> GeocodeResult:
        best: Optional[GeocodeResult] = None
        transient_seen: Optional[GeocodeResult] = None
        for n, geocoder in enumerate(geocoders):
            result = _checked_against_area(geocoder(name, place, client), place)
            if not result.query:
                result.query = name
            if n == 0 and getattr(result, "transient", False):
                # the authoritative geocoder (Nominatim) is down: never fall through to an
                # LLM guess - leave the place retriable (owner decision D8d, task 1.2f)
                return result
            if result.found and result.confidence > MIN_GEOCODE_CONFIDENCE:
                return result
            # an outage or an unreadable reply: both retriable, neither a not-found
            retriable = getattr(result, "transient", False) or getattr(
                result, "unparsed", False
            )
            if retriable and transient_seen is None:
                transient_seen = result
            if best is None or result.confidence > best.confidence:
                best = result
        # No confident hit. If ANY geocoder failed transiently (outage/timeout/5xx), prefer that
        # transient result over a genuine miss — otherwise a one-off outage masked by another
        # geocoder's low-confidence miss would be persisted as a TERMINAL geocode_not_found and
        # never retried (_already_attempted skips it on a non-force re-run). A transient must stay
        # retriable. Gate on a CONFIDENT best (found AND confidence above the low threshold): a
        # merely-found LOW-confidence result is itself non-terminal (recorded as low_confidence),
        # so it must not suppress a retriable transient.
        best_is_confident = bool(
            best and best.found and best.confidence > MIN_GEOCODE_CONFIDENCE
        )
        if transient_seen is not None and not best_is_confident:
            return transient_seen
        return best if best is not None else GeocodeResult(found=False)

    return geocode


def _skip_geocode(
    place: dict, name: Optional[str], force: bool, report: GeocodeRunReport
) -> bool:
    """True (and the skip counted, attributed to its reason as OBSERV rather than a black-box
    "skipped") when this place is not geocoded this run."""
    if not name:
        reason = "skip_no_name"
    elif not is_geocodable_name(name):
        reason = "skip_non_geocodable"
    elif not _needs_geocode(place):
        reason = "skip_has_coords"
    elif _already_attempted(place) and not force:
        reason = "skip_already_attempted"
    else:
        return False
    report.skipped += 1
    setattr(report, reason, getattr(report, reason) + 1)
    return True


def _geocode_one_file(
    path: Path,
    grok_client: Any,
    write: bool,
    force: bool,
    report: GeocodeRunReport,
    resolve: Any,
    person_names: Optional[set] = None,
) -> None:
    """Geocode a single place file, updating ``report`` (and file if ``write``)."""
    from src.utils.entity_records import load_record

    # A corrupt place file is a real loss (that place never gets geocoded): load_record alerts
    # it and Phase 3 holds the book at the end (task 1.2f PART 2)
    place = load_record(path, "geocode")
    if place is None:
        report.unreadable += 1
        return

    name = _place_name(place, stem=path.stem, person_names=person_names)
    if _skip_geocode(place, name, force, report):
        return

    report.attempted += 1
    before = snapshot(place)
    try:
        result = resolve(name, place, grok_client)
    except BatchModeCollecting:
        # QUEUED for the batch: not attempted yet, not an error (an error here fed the
        # "geocoder is down" streak, the 0-of-N anomaly and the error rate)
        report.attempted -= 1
        report.queued += 1
        return
    except Exception as exc:  # noqa: BLE001 - record and continue the batch
        report.errors += 1
        report.details.append({"name": name, "error": str(exc)})
        logger.warning("Geocode failed for %s: %s", name, exc)
        return

    status = _apply_result(place, result)
    if write and not _write_place(path, before, place):
        # refused (the writer alerted update_refused) or the record is gone: nothing was stored,
        # so it is not counted as geocoded and is attempted again next run
        report.errors += 1
        report.details.append({"name": name, "error": "write refused"})
        return
    _tally(report, status)
    report.details.append(
        {
            "name": name,
            "status": status,
            "confidence": result.confidence,
            "unparsed": result.unparsed,
            "source": result.source,
        }
    )


def _tally(report: GeocodeRunReport, status: str) -> None:
    """Increment the report counter matching a geocode status."""
    if status == _STATUS_GEOCODED:
        report.geocoded += 1
    elif status == _STATUS_NOT_FOUND:
        report.not_found += 1
    elif status == _STATUS_LOW_CONF:
        report.low_confidence += 1
    elif status == _STATUS_ERROR:
        report.retriable += 1


def _write_place(path: Path, before: dict, place: dict) -> bool:
    """Persist the geocode result onto the place's CURRENT record: only the fields this step
    changed, under the file lock (the geocode ran for seconds on a copy; a whole-record write
    would undo a concurrent writer's update). False when the record is gone or the schema guard
    refused it (alerted by the writer)."""
    from src.utils.record_delta import persist_delta

    return persist_delta(path, before, place, "geocode")
