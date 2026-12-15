"""Is this Wikipedia / Grokipedia lead image the person (or unit), from the right time?

Owner decision Q14 (2026-12-07): an image attached to a PERSON (portrait) or a UNIT (people_groups
lead image) that is not that person / unit, or is from another time frame ("don't think war, think
time frame": a 1960s photo for a 1944 account), is thrown away. One shared check serves both
callers (src/extraction/enrich_biographies, src/enrichment/groups_wikipedia): Grok vision is asked
ONCE per image (``cache_type="portrait_check"``, request-bound: the answer echoes its RequestID;
the client's cache and the batch API make a repeat free and queue a miss under ``--batch``):

    Does this image show <name> (<person / military unit>) around <years>?  YES / NO / UNKNOWN

    YES      keep the image.
    NO       discard it: not stored, one counted warning with the entity and the URL.
    UNKNOWN  keep it, marked unverified (``vision_verified`` null, ``vision_check`` "pending",
             the verdict in ``vision_reason``): the image record has those fields, so no schema
             change is needed. The same applies when the check could not run (no client, vision
             error, image not fetchable): the image is kept and flagged, never silently trusted.

The image is only ever fetched through ``url_hygiene.safe_get`` (SSRF-safe, no redirects, byte cap)
and vision is sent the prepared derivative of those same bytes.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from src.grok_client import BatchModeCollecting
from src.utils.clock import utc_now_iso
from src.utils.observe import observe_warn_counted
from src.utils.url_hygiene import redact_url, scrub

logger = logging.getLogger(__name__)

KIND = "portrait_check"  # request-bound (request_identity.REQUEST_BOUND)
PERSON, UNIT = "person", "military unit"
YES, NO, UNKNOWN = "YES", "NO", "UNKNOWN"
_VERDICTS = (YES, NO, UNKNOWN)
_PROMPT = "portrait_check"
_NAME_MAX = 120
_REASON_MAX = 300


@dataclass(frozen=True)
class Verdict:
    """The outcome for one image. ``asked`` is False when vision never ran (the verdict is then
    NO for an unusable image, else UNKNOWN with the reason it could not be checked)."""

    verdict: str
    reason: str
    asked: bool = False
    request_id: Optional[str] = None
    model: Optional[str] = None
    checked_at: Optional[str] = None

    @property
    def keep(self) -> bool:
        return self.verdict != NO


# --- the time clause ---------------------------------------------------------------------------


def _mentions(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = rec.get("event_mentions") or rec.get("mentions") or []
    return [m for m in raw if isinstance(m, dict)]


def year_range(
    rec: Dict[str, Any], years: Optional[Dict[Any, Any]] = None
) -> Optional[str]:
    """``"1944"`` / ``"1943-1945"``: the years of the events the entity is mentioned in, else the
    ``events_through`` year of its books (config/source_labels.yaml), else None (no time clause).

    ``years`` is ``source_label_step.event_years(out)``, ``{(EventID, Sub-eventID): {year}}``;
    loading it reads the dates records, so a caller that has it passes it in.
    """
    found: set = set()
    if years:
        from src.extraction.source_label_step import years_cited_by

        found = set(years_cited_by({"mentions": _mentions(rec)}, years))
    if not found:
        found = _book_years(_mentions(rec))
    if not found:
        return None
    low, high = min(found), max(found)
    return str(low) if low == high else f"{low}-{high}"


def _book_years(mentions: Iterable[Dict[str, Any]]) -> set:
    books = {str(m["book"]) for m in mentions if m.get("book")}
    if not books:
        return set()
    try:
        from src.utils.source_labels import rules, year_of

        configured = rules()["books"]
    except (
        Exception
    ) as e:  # noqa: BLE001 - the time clause is optional; say why it is missing
        observe_warn_counted(
            "portrait_check",
            "source_labels_unreadable",
            key=(type(e).__name__,),
            err=type(e).__name__,
            note="config/source_labels.yaml could not be read, so portrait checks ask without a "
            "time frame; fix the file",
        )
        return set()
    out = set()
    for book in books:
        entry = configured.get(book)
        year = year_of(entry.get("events_through")) if isinstance(entry, dict) else None
        if year:
            out.add(year)
    return out


# --- the check ---------------------------------------------------------------------------------


def _prompt(name: str, kind: str, time_range: Optional[str]) -> str:
    from src.utils.prompt_loader import render_prompt

    clause = f" around {time_range}" if time_range else ""
    # the name is untrusted text from an article: JSON-encoded, so a quote or backslash in it
    # cannot end the quoted subject (the system prompt also says the name is data)
    subject = f"{json.dumps(scrub(name)[:_NAME_MAX])} (a {kind})"
    return render_prompt(_PROMPT, subject=subject, time_clause=clause)


def _unchecked(reason: str) -> Verdict:
    return Verdict(UNKNOWN, reason, asked=False)


def _no_client(kind: str, name: str) -> Verdict:
    observe_warn_counted(
        "portrait_check",
        "no_client",
        key=(kind,),
        entity=name[:60],
        note="no Grok client was available, so lead images were kept UNVERIFIED (flagged "
        "pending); the caller must be handed the pipeline's GrokClient, then re-run enrichment",
    )
    return _unchecked("no Grok client, not checked")


def check_image(
    image_bytes: Optional[bytes],
    name: str,
    kind: str,
    time_range: Optional[str],
    grok_client: Any,
) -> Verdict:
    """One Grok vision call on these bytes (cached by the client; queued under ``--batch``).

    Raises ``BatchModeCollecting`` when the request was queued (not an answer, not a failure).
    """
    if not image_bytes:
        return _unchecked("image bytes not available, not checked")
    if grok_client is None:
        return _no_client(kind, name)
    from src.extraction.equipment import _prepare_image_for_vision

    prepared, problem = _prepare_image_for_vision(image_bytes)
    if prepared is None:  # about the bytes: not something that can be a portrait
        return Verdict(NO, f"unusable image: {scrub(problem)[:150]}", asked=False)
    from src.utils.prompt_loader import get_system_prompt

    prompt = _prompt(name, kind, time_range)
    system = get_system_prompt(_PROMPT)
    b64 = base64.b64encode(prepared).decode("ascii")
    try:
        answer = grok_client.extract_json_with_image_base64(
            prompt=prompt,
            image_base64=b64,
            system_prompt=system,
            temperature=0.0,
            use_cache=True,
            cache_type=KIND,
        )
    except BatchModeCollecting:
        raise
    except Exception as e:  # noqa: BLE001 - no answer is not a NO: keep, flagged
        observe_warn_counted(
            "portrait_check",
            "vision_failed",
            key=(type(e).__name__,),
            err=type(e).__name__,
            entity=name[:60],
            note="no vision answer, so the image was kept UNVERIFIED (flagged pending); check "
            "Grok availability / the XAI key",
        )
        return _unchecked(f"vision failed ({type(e).__name__}), not checked")
    return _parse(answer, grok_client, prompt, b64, system)


def _parse(
    answer: Any, grok_client: Any, prompt: str, b64: str, system: Optional[str]
) -> Verdict:
    verdict = (
        str(answer.get("verdict", "")).strip().upper()
        if isinstance(answer, dict)
        else ""
    )
    reason = scrub(str(answer.get("reason") or ""))[:_REASON_MAX] if verdict else ""
    if verdict not in _VERDICTS:
        verdict, reason = UNKNOWN, "vision answer not usable"
    try:
        rid = grok_client.vision_base64_request_id(prompt, b64, KIND, system)
    except Exception:  # noqa: BLE001 - provenance: unknown is recorded as null
        rid = None
    try:
        model = str(grok_client._get_model(KIND)) or None
    except Exception:  # noqa: BLE001 - provenance only
        model = None
    return Verdict(verdict, reason, True, rid, model, utc_now_iso())


def vet(
    image_bytes: Optional[bytes],
    name: str,
    kind: str,
    url: str,
    time_range: Optional[str],
    grok_client: Any,
) -> Verdict:
    """``check_image`` plus the discard accounting: a NO is counted and warned once per kind (the
    entity and URL of each are in the warning's fields and the debug log)."""
    verdict = check_image(image_bytes, name, kind, time_range, grok_client)
    if verdict.verdict == NO:
        shown = redact_url(url)[:200]
        logger.debug("portrait_check NO for %s: %s (%s)", name, shown, verdict.reason)
        observe_warn_counted(
            "portrait_check",
            "image_discarded",
            key=(kind,),
            entity=name[:60],
            url=shown,
            reason=verdict.reason[:150],
            note="a Wikipedia/Grokipedia lead image was discarded (not this "
            f"{kind}, or from another time frame); no action unless the count is high, then "
            "check the article match for that entity",
        )
    return verdict


# --- the record --------------------------------------------------------------------------------


def provenance_text(v: Verdict) -> str:
    """The verdict, its reason, RequestID and model in one string (``vision_reason``: the image
    record has no field of its own for the RequestID or model)."""
    parts = [f"{KIND} {v.verdict}: {v.reason}".strip()]
    if v.request_id or v.model:
        parts.append(f"[request_id={v.request_id or ''} model={v.model or ''}]")
    return " ".join(parts)


def image_fields(v: Verdict) -> Dict[str, Any]:
    """The fields of a KEPT image's record (src/schemas/photo_fields.WEB_PHOTO_PROPERTIES) that
    carry the verdict: YES is verified; UNKNOWN is not confirmed (``vision_verified`` null,
    ``vision_check`` "pending") with the verdict in ``vision_reason``."""
    fields: Dict[str, Any] = {"vision_reason": provenance_text(v)[:500]}
    if v.checked_at:
        fields["vision_checked_at"] = v.checked_at
    if v.verdict == YES:
        fields.update(vision_verified=True, vision_check="verified")
    else:
        fields.update(vision_verified=None, vision_check="pending")
    return fields


def cache_fields(v: Verdict) -> Dict[str, Any]:
    """The verdict as a plain dict, for a cache entry that is not an image record."""
    return {
        "verdict": v.verdict,
        "reason": v.reason,
        "request_id": v.request_id,
        "model": v.model,
        "checked_at": v.checked_at,
    }


# --- fetching and clients ----------------------------------------------------------------------


def fetch_image(url: str) -> Optional[bytes]:
    """The image's bytes through the SSRF-safe fetch (``url_hygiene.safe_get``), or None. A fetch
    that failed (blocked, or not a 200 with a body) is a counted warning with the status.
    """
    from src.utils.http_pool import browser_headers
    from src.utils.url_hygiene import safe_get

    resp = safe_get(url, headers=browser_headers(), timeout=30)
    status = None if resp is None else resp.status_code
    if resp is None or status != 200 or not resp.content:
        observe_warn_counted(
            "portrait_check",
            "image_fetch_failed",
            key=(status,),
            url=redact_url(url)[:200],
            http_status=status,
            note="a lead image could not be downloaded, so it was kept UNVERIFIED (flagged "
            "pending). A 403/429 from upload.wikimedia.org means Wikimedia is blocking us: "
            "check the User-Agent/IP standing; status None means the URL was refused "
            "(SSRF guard) or the connection failed",
        )
        return None
    return bytes(resp.content)


def vet_url(
    url: str,
    name: str,
    kind: str,
    rec: Dict[str, Any],
    grok_client: Any = None,
    years: Optional[Dict[Any, Any]] = None,
) -> Verdict:
    """Fetch the image (SSRF-safe) and ``vet`` it for ``name``; the time frame is read from
    ``rec``'s event mentions. An image that cannot be fetched, or a call with no ``grok_client``
    (nothing is downloaded then), is UNKNOWN: kept, flagged pending.
    """
    if grok_client is None:
        return _no_client(kind, name)
    body = fetch_image(url)
    if body is None:
        return _unchecked("image not fetchable, not checked")
    return vet(body, name, kind, url, year_range(rec, years), grok_client)
