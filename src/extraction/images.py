"""Image extraction from source material.

Extracts images parsed in Phase 1, creates spec-compliant image entities
with event/place/date linking, and optionally downloads image files.
"""

import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import AbstractSet, Any, Dict, Optional, Tuple

from src.extraction._entity_common import load_json_index
from src.utils.clock import utc_now_iso_z
from src.utils.entity_records import load_record
from src.utils.file_lock import atomic_write_bytes
from src.utils.http_pool import BROWSER_USER_AGENT
from src.utils.ids import new_ulid
from src.utils.json_io import ALERT, RAISE, read_json
from src.utils.observe import (
    observe,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)
from src.utils.search_cache import TRANSIENT

logger = logging.getLogger(__name__)

_ISO_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_MONTHS = (
    "january february march april may june july august september october november december"
).split()
_MIN_LABEL_CHARS = 3


def fold_text(text: Any) -> str:
    """Lowercase, accents removed, markdown emphasis dropped: how a caption is compared with a
    name ("LA FIERE CAUSEWAY" names la Fière Causeway)."""
    import unicodedata

    raw = unicodedata.normalize("NFKD", str(text or "").replace("*", ""))
    return "".join(c for c in raw if not unicodedata.combining(c)).lower()


_AMBIGUOUS_MIN_IMAGES = (
    10  # fewer images than this: a high ambiguous ratio is not a finding
)

_DOWNLOAD_TIMEOUT = 30
_USER_AGENT = BROWSER_USER_AGENT
_MAX_IMAGE_BYTES = 25 * 1024 * 1024  # 25MB cap per image
# Image records carry their book only inside `source`; one prefix, one parser (DRY).
IMAGE_SOURCE_PREFIX = "Original book illustration - "


def book_from_image_source(record: Dict[str, Any]) -> str:
    """The source book of an image record (from its ``source``), or "" if not recorded."""
    src = str(record.get("source") or "")
    return (
        src[len(IMAGE_SOURCE_PREFIX) :] if src.startswith(IMAGE_SOURCE_PREFIX) else ""
    )


def no_url_key(record: Dict[str, Any]) -> str:
    """Dedupe key of an image record that has no URL (no bytes to hash, so its identity is its
    book + title + printed caption + located sub-event): a re-run must not write it again.
    """
    import hashlib

    parts = [
        book_from_image_source(record),
        str(record.get("image_title") or ""),
        str(record.get("caption") or ""),
        str(record.get("Sub-eventID") or ""),
    ]
    return "nourl:" + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def fetch_image_bytes(url: str) -> Tuple[Optional[bytes], Optional[str]]:
    """SSRF-safe fetch of an image URL. Returns (bytes, ext) or (None, None).

    Image URLs originate from UNTRUSTED source HTML (ibiblio), so this must NOT be a bare
    requests.get: (1) clean_url enforces http(s) + rejects loopback/private/link-local/cloud-
    metadata hosts; (2) resolved_host_is_safe re-checks every RESOLVED IP (DNS-rebinding);
    (3) allow_redirects=False — a redirect can send a clean host to an internal address
    (169.254.169.254), so redirects are refused rather than blindly followed; (4) the body is
    byte-capped and must be image/* content.
    """

    body, ext, _reason = fetch_image_bytes_with_reason(url)
    return body, ext


# fetch reasons that mean the image host did not answer (retry later), not that the image is bad
TRANSIENT_FETCH_REASONS = frozenset(
    {"fetch_timeout", "bad_status_transient", "figure_deferred"}
)


class FigureDeferred(Exception):
    """A book figure could not be read now (S3 outage / throttling / access): not an answer. The
    image is left unwritten so the next run retries it."""


def _vetted(url: str) -> "tuple[str, str]":
    """(the clean URL, "") when the image may be downloaded, else ("", why): not a safe URL, or
    known to be malicious (``link_safety``: the URL as given, its query included; alerted when
    flagged)."""
    from src.utils import link_safety
    from src.utils.url_hygiene import clean_url

    cleaned = clean_url(url)
    if not cleaned:
        logger.debug("image fetch blocked (scheme/host): %s", url)
        return "", "ssrf_blocked"
    if link_safety.is_flagged(url, seen_in="image download"):
        return "", "flagged"
    return cleaned, ""


def fetch_image_bytes_with_reason(url: str, timeout: Optional[float] = None):
    """Like ``fetch_image_bytes`` but ALSO returns a specific ``reason`` string on failure so the
    caller's OBSERV line can distinguish a real SSRF block from a benign not-an-image rejection
    (the single ``ssrf_or_invalid`` reason previously conflated: ssrf_blocked / not_an_image /
    fetch_error / too_large). Returns (bytes, ext, "ok") on success, (None, None, <reason>) on
    failure."""
    figure = _book_figure(url)
    if figure is not None:
        return figure
    cleaned, blocked = _vetted(url)
    if blocked:
        return None, None, blocked
    resp, resp_reason = _safe_image_response_with_reason(cleaned, timeout)
    if resp is None:
        return None, None, resp_reason
    try:
        from src.utils.url_hygiene import stream_capped

        content_type = resp.headers.get("content-type", "").lower()
        body, why = stream_capped(resp, _MAX_IMAGE_BYTES)
        if why == "too_slow":
            logger.warning("image download too slow, skipping: %s", cleaned)
            return None, None, "fetch_timeout"  # the host is not answering usefully now
        if why != "ok":
            logger.warning(
                "image exceeded %d bytes (%s), skipping: %s",
                _MAX_IMAGE_BYTES,
                why,
                cleaned,
            )
            return None, None, "too_large"
        if "image" not in content_type and len(body) < 1000:
            return None, None, "not_an_image"
        if not _is_valid_image_body(body, content_type):
            logger.debug(
                "rejected non-image content (ct=%s): %s", content_type, cleaned
            )
            return None, None, "not_an_image"
        return body, _ext_for(content_type, cleaned), "ok"
    except Exception as exc:  # noqa: BLE001 - fetch failure must be non-fatal
        logger.debug("Failed to download %s: %s", cleaned, exc)
        return None, None, "fetch_error"


def _book_figure(url: str):
    """(bytes, ext, reason) of a book's own figure (src/ingestion/book_figures: a pipeline-written
    file in the system namespace, read from storage - never fetched over HTTP); None when ``url``
    is not a figure key."""
    from src.ingestion import book_figures

    if not book_figures.is_figure_key(url):
        return None
    body, ext = book_figures.read_figure_tri_state(url)
    if body is TRANSIENT:  # an outage is never recorded as "unreadable"
        return None, None, "figure_deferred"
    if body is None or not _is_valid_image_body(body, ""):  # magic bytes only
        return None, None, "figure_unreadable"
    return body, ext, "ok"


def _safe_image_response(cleaned: str):
    """SSRF-safe GET of an already-clean_url'd image URL: resolve+vet the host (DNS-rebinding) and
    PIN the connection to a vetted IP (keeps Host + TLS SNI = host, allow_redirects=False). Returns
    a streamed 200 ``requests.Response``, or None if blocked/non-200/failed."""
    resp, _reason = _safe_image_response_with_reason(cleaned)
    return resp


def _safe_image_response_with_reason(cleaned: str, timeout: Optional[float] = None):
    """Reason-aware variant of ``_safe_image_response``. Returns (response, "ok") or
    (None, <ssrf_blocked|fetch_timeout|fetch_error|bad_status|bad_status_transient>).

    The GET is ``url_hygiene.safe_get`` (the public SSRF-safe fetch: host vetted, connection
    pinned to a vetted IP, no redirects, body capped, one fetch-provenance event per request),
    never the private pinned getter. A timeout (or a body too slow to arrive) is ``fetch_timeout``
    (an outage, asked again); any other transport failure is ``fetch_error``."""
    from src.utils.url_hygiene import (
        HOST_BLOCKED,
        HOST_OK,
        fetch_refusal,
        redact_url,
        safe_get_with_reason,
    )

    refusal = fetch_refusal(cleaned)
    if refusal != HOST_OK:
        if refusal == HOST_BLOCKED:
            logger.warning(
                "image fetch blocked (host resolves non-public): %s",
                redact_url(cleaned)[:120],
            )
            return None, "ssrf_blocked"
        return None, "fetch_timeout"  # DNS did not answer now: asked again next run
    resp, why = safe_get_with_reason(
        cleaned,
        timeout=timeout or _DOWNLOAD_TIMEOUT,
        headers={"User-Agent": _USER_AGENT},
        max_bytes=_MAX_IMAGE_BYTES
        + 1,  # one byte over the cap, so stream_capped sees too_large
    )
    if resp is None:
        if why == "blocked":
            return None, _blocked_reason(cleaned)
        # a timeout is the host not answering now (an outage: asked again), not a dead link
        return None, "fetch_timeout" if why == "timeout" else "fetch_error"
    if resp.status_code != 200:
        # 429 / 5xx: the host is down or throttling, not a dead link (task 1.2f)
        transient = resp.status_code == 429 or resp.status_code >= 500
        return None, "bad_status_transient" if transient else "bad_status"
    return resp, "ok"


def _blocked_reason(cleaned: str) -> str:
    """Reason for a refusal by safe_get's own vetting after fetch_refusal said ok: a DNS transient
    is an outage (fetch_timeout, asked again), anything else a permanent refusal."""
    from src.utils.url_hygiene import HOST_BLOCKED, HOST_OK, fetch_refusal

    recheck = fetch_refusal(cleaned)
    return "ssrf_blocked" if recheck in (HOST_OK, HOST_BLOCKED) else "fetch_timeout"


def _is_valid_image_body(body: bytes, content_type: str) -> bool:
    """Accept only a real image: trust an image/* content-type, else require a known image
    magic-byte signature — blocks a non-image body (HTML error page, PDF, zip) from being saved
    under an image extension."""
    _MAGIC = (
        b"\xff\xd8\xff",  # jpeg
        b"\x89PNG\r\n\x1a\n",  # png
        b"GIF87a",
        b"GIF89a",  # gif
        b"II*\x00",
        b"MM\x00*",  # tiff
        b"RIFF",  # webp (RIFF....WEBP)
    )
    return content_type.startswith("image/") or any(
        body.startswith(sig) for sig in _MAGIC
    )


def _ext_for(content_type: str, cleaned: str) -> str:
    """Pick the file extension from content-type (preferred) or the URL suffix."""
    low = cleaned.lower()
    if "png" in content_type or low.endswith(".png"):
        return "png"
    if "tif" in content_type or low.endswith((".tif", ".tiff")):
        return "tif"
    if "gif" in content_type or low.endswith(".gif"):
        return "gif"
    return "jpg"


def _classify_content_type(alt_text: str, url: str) -> str:
    """Image-record content_type hint from the shared classifier (map | photograph | diagram)."""
    from src.extraction.media_classify import classify_media

    return classify_media(alt_text, url).content_type


def _image_matches_sub_event(se: dict, url: str, resource_id: str, alt: str) -> bool:
    """True if the image (by url / resource_id / sufficiently-long alt text) appears in the
    sub-event's serialized fulltext."""
    fulltext = json.dumps(se.get("Sub-event_fulltext", {}))
    return bool(
        (url and url in fulltext)
        or (resource_id and resource_id in fulltext)
        or (alt and len(alt) > 10 and alt in fulltext)
    )


def _find_sub_event_for_image(img: dict, event_data: dict) -> Optional[Dict[str, str]]:
    """Find which sub-event contains this image. Returns event context dict."""
    url = img.get("url", "")
    alt = img.get("alt_text", "")
    resource_id = img.get("resource_id", "")

    event = event_data.get("Event", {})
    event_id = event.get("EventID") or None
    event_name = event_data.get("Chapter", "")

    sub_events = event.get("Sub-events", []) or []
    for se in sub_events:
        if _image_matches_sub_event(se, url, resource_id, alt):
            return _event_ctx(event_id, event_name, se)
    # FALLBACK 1: the image's anchor paragraph (parser) lies INSIDE a sub-event's source
    # paragraphs -> that sub-event (exact containment only — never the "nearest" sub-event).
    se = _sub_event_containing(sub_events, img.get("paragraph_number") or 0)
    if se is not None:
        return _event_ctx(event_id, event_name, se)
    # FALLBACK 2: the figure IS in this chapter's source, so the chapter event is a TRUE (coarser)
    # provenance link. Without it, a figure between paragraphs had no link at all.
    if event_id:
        return {
            "EventID": event_id,
            "Event_Name": event_name,
            "Sub-eventID": None,
            "Sub-event_Name": None,
        }
    return None


def _sub_event_containing(sub_events: list, para: int) -> Optional[dict]:
    from src.utils.paragraph_numbers import paragraph_number

    if not para:
        return None
    for se in sub_events:
        # by number: event files hold padded ("Paragraph_007") and older unpadded keys
        if any(
            paragraph_number(k) == para for k in (se.get("Sub-event_fulltext") or {})
        ):
            return se
    return None


def _event_ctx(event_id, event_name, se: dict) -> Dict[str, Any]:
    return {
        "EventID": event_id,
        "Event_Name": event_name,
        "Sub-eventID": se.get("Sub-eventID") or None,
        "Sub-event_Name": se.get("Sub-event_summary", ""),
    }


class _LinkIndex:
    """Sub_eventID -> candidate entities of one kind (place or date), built ONCE per run (lazily,
    on first lookup) from the entity directory instead of rescanning every record per image.

    A candidate is ``(entity_id, label)``: the entity's own id (PlaceID / DateID; no mention id,
    owner D38) and its display value (place name / date).
    """

    def __init__(self, entity_dir: Path, kind: str, id_key: str) -> None:
        self._dir = entity_dir
        self.kind = kind
        self._id_key = id_key
        self._by_sub_event: Optional[Dict[str, Dict[str, Tuple[str, Any]]]] = None
        # entity id -> every name a caption may use for it (a place's aliases too)
        self._names: Dict[str, "list[str]"] = {}
        self._built_sig: Tuple[int, int] = (0, 0)
        self.builds = 0
        self.rebuilds = 0
        self.stats: Counter = Counter()  # linked / ambiguous / none, per lookup

    def _label(self, data: dict) -> Any:
        if self.kind == "date":
            return data.get("date_start") or data.get("date")
        return data.get("current_name")

    def _build(self) -> Dict[str, Dict[str, Tuple[str, Any]]]:
        self.builds += 1
        out: Dict[str, Dict[str, Tuple[str, Any]]] = {}
        index_file = self._dir / "index.json"
        if not index_file.exists():
            return out
        index = load_json_index(index_file)  # unreadable index raises (holds the book)
        for fname in index.values():
            data = load_record(self._dir / fname, "images")  # corrupt: alerted, skipped
            if data is None:
                continue
            entity_id = data.get(self._id_key)
            if entity_id and self.kind == "place":
                from src.extraction.places import _record_names

                self._names[entity_id] = _record_names(data)
            for m in data.get("event_mentions") or []:
                seid = m.get("Sub_eventID")
                if not (seid and entity_id):
                    continue
                # first mention of each distinct entity wins; entities are what can be ambiguous
                out.setdefault(seid, {}).setdefault(
                    entity_id, (entity_id, self._label(data))
                )
        return out

    def _signature(self) -> Tuple[int, int]:
        """(index.json mtime, directory mtime) in ns: changes when places/dates are added or
        rewritten after the index was built (a record edited in place, with the index file
        untouched, is not seen: Phase 2 runs images after the entity steps, so none is expected).
        """
        sig = []
        for path in (self._dir / "index.json", self._dir):
            try:
                sig.append(path.stat().st_mtime_ns)
            except OSError:
                sig.append(0)
        return sig[0], sig[1]

    def _candidates(self, sub_event_id: str) -> Dict[str, Tuple[str, Any]]:
        sig = self._signature()
        if self._by_sub_event is None or sig != self._built_sig:
            if self._by_sub_event is not None:
                self.rebuilds += 1  # the entity files changed under the run
            self._built_sig = sig
            self._by_sub_event = self._build()
        return self._by_sub_event.get(sub_event_id) or {}

    def _label_forms(self, label: Any, entity_id: str = "") -> "list[str]":
        """The texts a caption could use for a candidate (lowercase, accents folded: a caption
        prints "LA FIERE" for la Fière): its label and, for a place, its aliases."""
        names = [str(label or "")] + list(self._names.get(entity_id) or [])
        forms = []
        for name in names:
            text = fold_text(name).strip()
            if len(text) >= _MIN_LABEL_CHARS and text not in forms:
                forms.append(
                    text
                )  # a shorter one ("A", "of") names nothing: never matched
        if not forms:
            return []
        text = forms[0]
        m = _ISO_DAY.match(text) if self.kind == "date" else None
        if m:
            y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
            if 1 <= mo <= 12:
                month = _MONTHS[mo - 1]
                forms += [f"{d} {month} {y}", f"{month} {d}, {y}", f"{month} {d} {y}"]
        return forms

    def _named_in(self, cands: Dict[str, Tuple[str, Any]], text: str) -> list:
        """The candidates the image's own text names, as ``(candidate, position, form)``: where
        the earliest of its names stands in the text, and that name."""
        low = fold_text(text)
        found = []
        for cand in cands.values():
            hits = [
                (m.start(), f)
                for f in self._label_forms(cand[1], cand[0])
                for m in [re.search(rf"(?<!\w){re.escape(f)}(?!\w)", low)]
                if m
            ]
            if hits:
                pos, form = min(hits)
                found.append((cand, pos, form))
        return found

    @staticmethod
    def _subject(named: list, text: str) -> list:
        """Of several named candidates, the one the image is OF: a name inside a longer named one
        is that one ("la fiere" in "la fiere causeway"); then the only one in the caption's LEAD
        sentence ("LA FIERE CAUSEWAY. Merderet River is in foreground." is the causeway). Two in
        one sentence ("Troops at Bastogne and Houffalize") stay ambiguous."""
        forms = [n[2] for n in named]
        kept = [n for n in named if not any(_inside_form(n[2], f) for f in forms)]
        if len(kept) > 1:
            kept = _only_in_lead(kept, text)
        return [n[0] for n in kept]

    def link_with_basis(
        self, sub_event_id: str, text: str = ""
    ) -> Tuple[Optional[str], Optional[Any], Optional[str]]:
        """(entity id, label, basis) - basis ``caption`` (the text names it) or ``sub_event_only``
        (the sub-event mentions only this one); (None, None, None) for none or ambiguous.
        """
        cands = self._candidates(sub_event_id)
        if not cands:
            self.stats["none"] += 1
            return None, None, None
        basis = "sub_event_only"
        named = self._subject(self._named_in(cands, text), text) if text else []
        if len(cands) > 1 or named:
            basis = "caption"
            if len(named) != 1:
                self.stats["ambiguous"] += 1
                return None, None, None
            cands = {named[0][0]: named[0]}
        for entity_id, label in cands.values():
            self.stats["linked"] += 1
            return entity_id, label, basis
        return None, None, None  # pragma: no cover - cands is non-empty here

    def link(
        self, sub_event_id: str, text: str = ""
    ) -> Tuple[Optional[str], Optional[Any]]:
        """(entity id, label) of the entity this image belongs to; (None, None) for none.

        One candidate: it. Several (a sub-event usually mentions several places and dates): the one
        the image's own ``text`` (caption / alt text) is OF (``_subject``); otherwise none
        (ambiguous: linked to none, counted in the end-of-run summary)."""
        entity_id, label, _basis = self.link_with_basis(sub_event_id, text)
        return entity_id, label


# a full stop after one of these does not end a sentence ("Gen. Bradley at Isigny.")
_ABBREVIATIONS = ("u.s", "gen", "lt", "col", "maj", "capt", "mt", "st", "sgt", "cpt")
_SENTENCE_END = re.compile(r"\.\s+(?=[A-Z])")


def _inside_form(form: str, longer: str) -> bool:
    """``form`` appears in ``longer`` as a whole-word sequence ("la fiere" in "la fiere
    causeway", not "aix" in "aixe")."""
    return (
        form != longer
        and re.search(rf"(?<!\w){re.escape(form)}(?!\w)", longer) is not None
    )


def _lead_end(text: str) -> int:
    """Length (in folded characters) of the caption's lead sentence: up to the first full stop
    followed by a capital, ignoring a stop that ends an abbreviation. Found on the ORIGINAL text
    (the capital is needed), then measured folded: folding works per character, so the folded
    prefix is the prefix of the folded text and positions stay consistent."""
    raw = str(text or "")
    for m in _SENTENCE_END.finditer(raw):
        word = re.search(r"(\w+(?:\.\w+)*)$", raw[: m.start()])
        if word and (
            word.group(1).lower() in _ABBREVIATIONS or len(word.group(1)) == 1
        ):
            continue  # an abbreviation or an initial ("Omar N. Bradley")
        return len(fold_text(raw[: m.start()]))
    return len(fold_text(raw))


def _only_in_lead(named: list, text: str) -> list:
    """The one named candidate in the caption's lead sentence, else all of them (ambiguous)."""
    lead = _lead_end(text)
    in_lead = [n for n in named if n[1] < lead]
    return in_lead if len(in_lead) == 1 else named


def report_links(*indexes: "_LinkIndex") -> None:
    """End of run: one summary per kind (linked / ambiguous / none). Escalates to a warning only
    when most images with a sub-event stayed ambiguous (>50%, at least 10 images): then the
    place/date mentions do not tell the images apart and the links need a better rule.
    """
    for ix in indexes:
        n = sum(ix.stats.values())
        if not n:
            continue
        fields: Dict[str, Any] = dict(
            kind=ix.kind,
            linked=ix.stats["linked"],
            ambiguous=ix.stats["ambiguous"],
            none=ix.stats["none"],
            rebuilds=ix.rebuilds,
        )
        if n >= _AMBIGUOUS_MIN_IMAGES and ix.stats["ambiguous"] * 2 > n:
            observe_warn(
                "images",
                "ambiguous_entity_links",
                note=f"most images could not be linked to one {ix.kind}: their sub-events mention "
                f"several and the captions name none. Review the image {ix.kind} links, or add a "
                f"rule that picks the {ix.kind} from the paragraph",
                **fields,
            )
        else:
            observe_info("images", "entity_links", **fields)


def _place_links(places_dir: Path) -> _LinkIndex:
    return _LinkIndex(places_dir, "place", "PlaceID")


def _date_links(dates_dir: Path) -> _LinkIndex:
    return _LinkIndex(dates_dir, "date", "DateID")


def _relativize(filepath: Path) -> str:
    """Return ``filepath`` relative to its ``output/`` ancestor (e.g. 'images/files/X.jpg'),
    so stored local_copy paths are portable, never absolute '/app/...'. Falls back to the
    last 3 path components if there is no 'output' ancestor."""
    parts = filepath.parts
    if "output" in parts:
        i = len(parts) - 1 - parts[::-1].index("output")
        return str(Path(*parts[i + 1 :]))
    return str(Path(*parts[-3:])) if len(parts) >= 3 else filepath.name


def _ext_to_mime(ext: Optional[str]) -> Optional[str]:
    """Map a file extension to an image MIME type (schema.org encodingFormat). None if unknown."""
    if not ext:
        return None
    return {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "gif": "image/gif",
        "webp": "image/webp",
        "tif": "image/tiff",
        "tiff": "image/tiff",
        "bmp": "image/bmp",
    }.get(ext.lower().lstrip("."))


def _image_dimensions(body: bytes) -> Tuple[Optional[int], Optional[int]]:
    """(width, height) in px from image bytes via PIL, or (None, None). Fail-safe + decompression-
    bomb guarded (never raises, never crashes the image pass)."""
    try:
        import io

        from PIL import Image as _PILImage

        with _PILImage.open(io.BytesIO(body)) as im:
            w, h = im.size
        return int(w), int(h)
    except Exception as exc:  # noqa: BLE001 - dimensions are best-effort metadata
        logger.debug("image dimensions unavailable: %s", exc)
        return None, None


# What to do about each fetch failure reason (the alert says it; counted per reason, not per image)
_FETCH_FAILURE_NOTES = {
    "ssrf_blocked": "the image URL points at a non-public host and was refused: fix the image URL in "
    "the source (it should be a public http(s) address)",
    "flagged": "the image URL is on a malicious-link list and was refused: check the source link",
    "not_an_image": "the URL did not return an image (an HTML page or error body): fix the image "
    "URL in the source",
    "too_large": "the image is over the size cap and was not kept: fetch it by hand if needed",
    "bad_status": "the image host answered with an error status (a dead link): fix or replace "
    "the image URL",
    "bad_status_transient": "the image host is down or throttling: re-run the images step later",
    "fetch_timeout": "the image host did not answer in time: re-run the images step later",
    "fetch_error": "the image could not be fetched (host refused, TLS or network failure): check "
    "the image URL, then re-run the images step",
    "figure_unreadable": "the book's own figure file is unreadable in storage: re-run Phase 0 for "
    "the book",
}
# a chapter whose image fetches mostly fail has a broken source or an unreachable host
FETCH_FAIL_MIN_ATTEMPTS = 5
FETCH_FAIL_RATE_ALERT = 0.5


def _note_fetch(tally: Optional[Counter], url: str, reason: str) -> None:
    """Count one image fetch (``tally`` = the chapter's) and, for a failure, count its reason
    (one alert per reason, repeats summarised) so a failure is never silently discarded.
    """
    if tally is not None:
        tally["attempts"] += 1
        if reason != "ok":
            tally["failed"] += 1
            tally[f"reason:{reason}"] += 1
    if reason == "ok" or reason == "figure_deferred":  # deferred has its own alert
        return
    from src.utils.url_hygiene import redact_url

    observe_warn_counted(
        "images",
        "fetch_failed",
        key=(reason,),
        reason=reason,
        url=redact_url(url)[:120],
        note=_FETCH_FAILURE_NOTES.get(
            reason,
            "the image fetch failed: check the image URL and re-run the images step",
        ),
    )


def report_fetch_failure_rate(book: str, chapter: str, tally: Counter) -> bool:
    """End of a chapter: alert (error) when most of its image fetches failed. True when alerted."""
    attempts, failed = tally.get("attempts", 0), tally.get("failed", 0)
    if attempts < FETCH_FAIL_MIN_ATTEMPTS or failed / attempts <= FETCH_FAIL_RATE_ALERT:
        return False
    from src.utils.observe import observe_error

    reasons = {k[7:]: v for k, v in tally.items() if k.startswith("reason:")}
    observe_error(
        "images",
        "fetch_failure_rate",
        book=book,
        chapter=chapter,
        attempts=attempts,
        failed=failed,
        reasons=reasons,
        note="most of this chapter's image fetches failed: see the images.fetch_failed alerts for "
        "the reasons, fix the image URLs (or wait out a host outage), then re-run the images "
        "step for the book",
    )
    return True


def _download_image(
    url: str,
    image_id: str,
    storage_dir: Path,
    defer_transient: bool = False,
    tally: Optional[Counter] = None,
) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[int], Optional[str]]:
    """Download image (SSRF-safe). Returns (relative_local_path, file_format, width, height,
    encodingFormat) or (None,)*5 on failure. Media metadata (dims + MIME) is derived from the
    SAME bytes we download — deterministic, no extra fetch. Fail-safe.

    local_copy is stored RELATIVE (to the ``output/`` root, e.g. ``images/files/<id>.jpg``) so
    records are portable across containers/hosts (never an absolute ``/app/...`` path).

    ``defer_transient``: a book figure that could not be read now (outage) raises
    ``FigureDeferred`` instead of returning the same (None,)*5 as a missing one, so the caller
    can leave the image to be retried next run. ``tally``: the chapter's fetch counts (attempts,
    failures by reason), for the failure-rate alert.
    """
    body, ext, reason = fetch_image_bytes_with_reason(url)
    _note_fetch(tally, url, "ok" if body is not None else reason)
    if body is None:
        if defer_transient and reason == "figure_deferred":
            raise FigureDeferred(url)
        return None, None, None, None, None
    width, height = _image_dimensions(body)
    mime = _ext_to_mime(ext)
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
        filepath = storage_dir / f"{image_id}.{ext}"
        atomic_write_bytes(filepath, body)
        return _relativize(filepath), ext, width, height, mime
    except Exception as exc:  # noqa: BLE001 - write failure must be non-fatal
        from src.utils.observe import observe_error

        # The fetch succeeded but the bytes were not kept: local_copy stays None (the record then
        # carries only the source url, never a path to a file that does not exist).
        observe_error(
            "images",
            "save_failed",
            image_id=image_id,
            error=type(exc).__name__,
            note="the image was fetched but not saved, so its record has no local_copy. Check "
            "disk space / permissions on the images storage dir, then re-run the images step "
            "for the book",
        )
        return None, None, width, height, mime


_TITLE_MAX = 100


def _ends_headline(word: str) -> bool:
    """A word closing the headline: it ends in '.'/':' and is not an abbreviation (U.S., GEN.,
    a number like '1.')."""
    if not word.endswith((".", ":")):
        return False
    core = word.rstrip(".:")
    return "." not in core and len(core) > 3


def _caption_title(caption: Optional[str]) -> Optional[str]:
    """The caption's ALL-CAPS headline ("ALLIED INVASION CHIEFS" from "ALLIED INVASION CHIEFS.
    Left to right: ..."): leading words with no lowercase letter, up to the word that ends the
    headline - so abbreviations ("U.S. TROOPS LAND.", "GEN. EISENHOWER") are kept and a
    following sentence's "A"/"I" does not leak in."""
    if not caption:
        return None
    words = []
    for word in caption.split():
        if any(c.islower() for c in word):
            break
        words.append(word)
        if _ends_headline(word):
            break
    head = " ".join(words).rstrip(".:,;").strip()
    if len(head) > _TITLE_MAX:  # an all-caps caption has no headline break
        head = head[:_TITLE_MAX].rsplit(" ", 1)[0].rstrip(".:,;")
    return head if sum(c.isalpha() for c in head) >= 3 else None


UNKNOWN_LICENSE = "unknown"


def chapter_license(
    chapter_meta: Optional[Dict[str, Any]], own_figure: bool = True
) -> Dict[str, Any]:
    """The licence fields an image inherits from its chapter (the parsed file's ``license`` and
    ``copyright_date``, set at intake by src/ingestion/book_metadata). A chapter that states no
    licence gives "unknown": public domain is never assumed. Only the book's OWN figures inherit
    (owner rule 2026-12-03: a licence is not inherited from the citing page): a third-party image
    (``own_figure`` False) is "unknown" until a licence lookup decides."""
    meta = (chapter_meta or {}) if own_figure else {}
    lic = str(meta.get("license") or "").strip()
    date = str(meta.get("copyright_date") or "").strip()
    return {"license": lic or UNKNOWN_LICENSE, "copyright_date": date or None}


def _create_image_record(
    img: dict,
    image_id: str,
    event_ctx: Optional[Dict[str, str]],
    place_id: Optional[str],
    place_name: Optional[str],
    date_id: Optional[str],
    date_val: Optional[str],
    local_copy: Optional[str],
    book: str,
    chapter_meta: Optional[Dict[str, Any]] = None,
    capture_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Create spec-compliant image record. ``chapter_meta``: the chapter's parsed file (its
    ``license`` / ``copyright_date`` become the image's); ``capture_date``: when the image bytes
    were fetched (None when they were not)."""
    url = img.get("url")
    alt = img.get("alt_text", "")
    # The PRINTED caption Phase 1 paired to the figure (src/parser._pair_image_captions): source
    # text, so it is kept verbatim and is the best title when there is no alt text.
    caption = (img.get("caption") or "").strip() or None
    content_type = _classify_content_type(alt, url or "")
    from src.ingestion import book_figures

    own_figure = bool(url) and book_figures.is_figure_key(url)
    if own_figure:  # read from storage, not fetched over HTTP: no capture date
        capture_date = None

    record: Dict[str, Any] = {
        "ImageID": image_id,
        "image_title": alt or _caption_title(caption) or "Untitled",
        "image_type": "source_material",
        "content_type": content_type,
        "source": f"{IMAGE_SOURCE_PREFIX}{book}",
        "place_name": place_name,
        "PlaceID": place_id,
        "date": date_val,
        "DateID": date_id,
        "resource_type": "online" if url else "offline",
        "url": url,
        "local_copy": local_copy,
        "url_capture_date": capture_date,
        **chapter_license(chapter_meta, own_figure),
        "description": alt,
        "caption": caption,
        "extracted_date": utc_now_iso_z(),
    }

    if event_ctx:
        record.update(event_ctx)
    else:
        record["EventID"] = None
        record["Event_Name"] = None
        record["Sub-eventID"] = None
        record["Sub-event_Name"] = None

    return record


def _set_media_metadata(
    record: Dict[str, Any],
    image_id: str,
    width: Optional[int],
    height: Optional[int],
    encoding_format: Optional[str],
) -> None:
    """Set schema.org media metadata (width/height/encodingFormat) on an image record when known.
    Null-over-guess; fail-safe (mutates ``record`` in place)."""
    if width is not None and height is not None:
        record["width"] = width
        record["height"] = height
        logger.debug(
            "image media_meta image=%s width=%d height=%d fmt=%s",
            image_id,
            width,
            height,
            encoding_format or "-",
        )
    if encoding_format:
        record["encodingFormat"] = encoding_format


def _load_event_data(parsed_file: Path) -> Optional[dict]:
    """Load corresponding event file for a parsed file."""
    event_file = parsed_file.parent / parsed_file.name.replace(
        "-parsed.json", "-event.json"
    )
    if not event_file.exists():
        return None
    return read_json(
        event_file,
        default=None,
        on_corrupt=ALERT,
        scope="images",
        note=f"{event_file.name} cannot be read, so this chapter's images are stored without "
        "their event link; repair the file or re-run Phase 2 events for the chapter, then "
        "re-run the images step",
    )


def _apply_vision_caption(
    record: Dict[str, Any],
    captioner: Any,
    local_copy: str,
    storage_dir: Path,
    img: dict,
    event_ctx: Optional[dict],
    place_name: Optional[str],
    date_val: Optional[str],
    book: str,
) -> None:
    """VISION step: identify the image (don't OCR it). Only when enabled + we have local bytes
    to look at. Captioner never raises / never fabricates. Mutates ``record`` in place.
    """
    try:
        # local_copy is RELATIVE (stored portably); read the bytes from the actual
        # storage_dir (which _download_image wrote to) rather than the relative string.
        image_bytes = (storage_dir / Path(local_copy).name).read_bytes()
    except OSError:
        image_bytes = None
    caption = captioner.caption(
        image_bytes,
        {
            "alt_text": img.get("alt_text", ""),
            "caption": img.get("caption") or "",
            "sub_event_name": (event_ctx or {}).get("Sub-event_Name", ""),
            "place_name": place_name or "",
            "date": date_val or "",
            "book": book,
            "classification": record.get("content_type", "unknown"),
            "image_id": record.get("ImageID", ""),  # for logs only: not in the prompt
            "url": record.get("url") or "",
        },
    )
    cap = caption.to_dict()
    if cap["description"]:
        record["description"] = cap["description"]
    # Keep the vision classification (was discarded) — but ONLY a real vision verdict, never the
    # context-only keyword prior echoed back without image bytes. _stamp_map_check reconciles it
    # with the URL rule; Phase 3 reuses it for ambiguous images (no second Grok call).
    if cap["caption_method"] == "grok-vision":
        record["vision_classification"] = cap["classification"]
    record["caption_confidence"] = cap["caption_confidence"]
    record["caption_method"] = cap["caption_method"]
    record["needs_review"] = cap["needs_review"]


def _stamp_map_check(record: Dict[str, Any], verdict: Any) -> None:
    """Record the map-vs-image decision on the image record. Ambiguous (non-ibiblio) images are
    marked ``pending_vision``: Phase 3 (image_map_vision.resolve_pending) MUST run Grok vision on
    them — deferred, never skipped. A captioner 'map' verdict on an ambiguous image keeps it
    pending for that same vision check."""
    from src.extraction.media_classify import (
        MAP_CHECK_MAP,
        MAP_CHECK_NOT_MAP,
        MAP_CHECK_PENDING,
    )

    record["map_check_basis"] = verdict.basis
    if verdict.kind == "map":
        record["map_check"] = MAP_CHECK_MAP
        record["is_map"] = True
        record["content_type"] = "map"
    elif verdict.kind == "image":
        record["map_check"] = MAP_CHECK_NOT_MAP
        record["is_map"] = False
        if record.get("vision_classification") == "map":
            # URL rule is authoritative for ibiblio; a disagreeing vision caption needs a human.
            record["needs_review"] = True
            from src.utils.observe import observe_warn

            observe_warn(
                "images",
                "classification_conflict",
                note=(
                    "ibiblio URL says image but vision says map; open the image and, if it is a "
                    "map, report the URL so the ibiblio path rule can be corrected"
                ),
                image_id=record.get("ImageID"),
                url=record.get("url"),
            )
    else:
        record["map_check"] = MAP_CHECK_PENDING
        record["is_map"] = None


def _entity_links(
    img: dict,
    event_ctx: Optional[dict],
    places_dir: Path,
    dates_dir: Path,
    place_links: Optional[_LinkIndex],
    date_links: Optional[_LinkIndex],
) -> Tuple[Optional[str], Optional[Any], Optional[str], Optional[Any]]:
    """(PlaceID, place name, DateID, date) of the image's sub-event; the image's
    own caption and alt text break a tie between several candidates."""
    if not (event_ctx and event_ctx.get("Sub-eventID")):
        return None, None, None, None
    seid = event_ctx["Sub-eventID"]
    own_text = f"{img.get('alt_text') or ''} {img.get('caption') or ''}"
    place_id, place_name = (place_links or _place_links(places_dir)).link(
        seid, own_text
    )
    date_id, date_val = (date_links or _date_links(dates_dir)).link(seid, own_text)
    return place_id, place_name, date_id, date_val


def _process_single_image(
    img: dict,
    event_data: Optional[dict],
    book: str,
    places_dir: Path,
    dates_dir: Path,
    download: bool,
    storage_dir: Path,
    captioner: Optional[Any] = None,
    place_links: Optional[_LinkIndex] = None,
    date_links: Optional[_LinkIndex] = None,
    chapter_meta: Optional[Dict[str, Any]] = None,
    tally: Optional[Counter] = None,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Process one image. Returns (record, local_copy).

    When ``captioner`` is provided and the image was downloaded locally, run a
    Grok-vision captioning pass (identify the photo/diagram using the linked
    surrounding context) and populate ``description`` + caption fields. The
    deterministic ``content_type`` is the prior; vision fills the semantic
    residual, low-confidence results are flagged needs_review, never fabricated.
    """
    from src.utils.deterministic_ids import chapter_image_id

    chapter_event = ((event_data or {}).get("Event") or {}).get("EventID")
    image_id = (
        chapter_image_id(book, chapter_event, img["url"])
        if img.get("url")
        else new_ulid()  # no URL names the image: nothing stable to key it on
    )

    event_ctx = None
    if event_data:
        event_ctx = _find_sub_event_for_image(img, event_data)

    place_id, place_name, date_id, date_val = _entity_links(
        img, event_ctx, places_dir, dates_dir, place_links, date_links
    )

    local_copy = None
    width = height = None
    encoding_format = None
    capture_date = None
    url = img.get("url", "")
    if download and url:
        local_copy, _, width, height, encoding_format = _download_image(
            url, image_id, storage_dir, defer_transient=True, tally=tally
        )
        if local_copy:
            capture_date = utc_now_iso_z()  # the bytes were fetched just now

    record = _create_image_record(
        img,
        image_id,
        event_ctx,
        place_id,
        place_name,
        date_id,
        date_val,
        local_copy,
        book,
        chapter_meta,
        capture_date,
    )
    # Tier-1 deterministic media metadata (schema.org images 2.27+) — derived from the bytes we
    # already downloaded; only set when known (null-over-guess). Fail-safe.
    _set_media_metadata(record, image_id, width, height, encoding_format)

    # VISION step: identify the image (don't OCR it). Only when enabled + we have
    # local bytes to look at. Captioner never raises / never fabricates.
    if captioner is not None and local_copy:
        _apply_vision_caption(
            record,
            captioner,
            local_copy,
            storage_dir,
            img,
            event_ctx,
            place_name,
            date_val,
            book,
        )

    return record, local_copy


def _load_existing_urls(images_dir: Path, index: dict) -> set:
    """Build set of already-indexed URLs to skip duplicates."""
    urls: set = set()
    for fname in index.values():
        data = load_record(
            images_dir / fname, "images"
        )  # corrupt: alerted once, skipped
        if data and data.get("url"):
            urls.add(data["url"])
        elif data:
            urls.add(no_url_key(data))  # a url-less image is deduped by its key
    return urls


def _doc_map_urls(parsed: Dict[str, Any]) -> AbstractSet[str]:
    """URLs the parser listed in this doc's maps[] (persisted as Maps by Phase 3)."""
    return {
        str(m.get("url") or "") for m in parsed.get("maps") or [] if isinstance(m, dict)
    }


def extract_images(
    output_dir: Path,
    places_dir: Path,
    dates_dir: Path,
    download: bool = True,
    image_storage_path: Optional[Path] = None,
    captioner: Optional[Any] = None,
) -> int:
    """Extract images from parsed files, link to events, save as entities.

    When ``captioner`` is None, it is built from config: a Grok-vision
    ``ImageCaptioner`` if ``images.vision_caption`` is enabled, else no captioning
    (description stays the alt text — prior behavior). Returns: number extracted.
    """
    images_dir = output_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    # Default UNDER output/ (synced to S3). The old cache/images default was ephemeral —
    # downloaded bytes would die with the container if a config omitted the path.
    storage_dir = image_storage_path or (output_dir / "images" / "files")

    if captioner is None:
        try:
            from src.utils.config import load_config

            if load_config().get("images", {}).get("vision_caption", False):
                from src.extraction.image_captioner import ImageCaptioner

                captioner = ImageCaptioner()
                logger.info("Image vision captioning enabled")
        except Exception as e:  # noqa: BLE001 - captioning is optional
            observe_error(
                "images",
                "captioner_init_failed",
                note="vision captioning was requested (images.vision_caption) but the captioner "
                "could not start, so this run's images get NO vision caption or classification; "
                "fix the error named (XAI_API_KEY / config) and re-run the images step",
                err=type(e).__name__,
                detail=str(e)[:160],
            )

    index_path = images_dir / "index.json"
    index = load_json_index(index_path, "images")  # an unreadable index raises

    existing_urls = _load_existing_urls(images_dir, index)
    place_links = _place_links(
        places_dir
    )  # one Sub_eventID index per run, built on first use
    date_links = _date_links(dates_dir)

    extracted = 0
    downloaded = 0
    files_scanned = 0
    images_seen = 0
    skipped = 0

    for parsed_file in sorted(output_dir.rglob("*-parsed.json")):
        parsed = read_json(parsed_file, default={}, on_corrupt=RAISE, scope="images")
        imgs = parsed.get("images", [])
        if not imgs:
            continue
        files_scanned += 1

        book = parsed.get("book", "")
        event_data = _load_event_data(parsed_file)
        doc_map_urls = _doc_map_urls(parsed)
        tally: Counter = Counter()  # this chapter's image fetches

        for img in imgs:
            images_seen += 1
            e_d, d_d, s_d = _extract_one_image(
                img,
                event_data,
                book,
                places_dir,
                dates_dir,
                download,
                storage_dir,
                captioner,
                images_dir,
                index,
                existing_urls,
                doc_map_urls,
                place_links,
                date_links,
                parsed,
                tally,
            )
            extracted += e_d
            downloaded += d_d
            skipped += s_d
        report_fetch_failure_rate(book, parsed_file.stem, tally)

    # Save index under a LOCKED union-merge: re-read the on-disk index inside the lock and merge
    # THIS run's entries, rather than a raw full overwrite that would clobber a concurrent image
    # run's additions (lost update). locked_json treats index.json as a non-entity file (no schema
    # stamp), so it round-trips unchanged except for the merged keys.
    from src.utils.file_lock import locked_json

    with locked_json(index_path) as (disk_index, save):
        if not isinstance(disk_index, dict):
            disk_index = {}
        disk_index.update(index)
        save(disk_index)

    report_links(place_links, date_links)
    logger.info(
        "Image extraction complete: %d extracted, %d downloaded", extracted, downloaded
    )
    observe(
        "images",
        "extract",
        status="ok",
        files_scanned=files_scanned,
        images_seen=images_seen,
        extracted=extracted,
        downloaded=downloaded,
        skipped=skipped,
    )
    return extracted


def register_image(book: str, filename: str) -> None:
    """Record an image file in the book manifest: a book-scoped Phase 3 downloads ONLY manifested
    images, and it must see pending_vision images to run the deferred map-vision check. The ONE
    image registrar (every image writer calls it). Never raises: the record is already saved.
    """
    from src.extraction.batch_parallel import _register_entity

    try:
        if not book:
            raise ValueError("no book")
        _register_entity(book, "images", filename)
    except (
        Exception
    ) as e:  # noqa: BLE001 - manifest is an index; the record is already saved
        observe(
            "images",
            "manifest_register_failed",
            status="warn",
            image=filename,
            err=type(e).__name__,
            note=(
                "a book-scoped Phase 3 will not see this image; re-run Phase 2 for "
                "the book"
            ),
        )


def _remove_orphan_download(
    local_copy: Optional[str], storage_dir: Path, image_id: str
) -> None:
    """Delete the image file downloaded for a record that was refused (nothing points at it)."""
    if not local_copy:
        return
    from src.utils.observe import observe_error

    target = storage_dir / Path(local_copy).name
    try:
        target.unlink(missing_ok=True)
    except OSError as e:
        observe_error(
            "images",
            "orphan_download_not_removed",
            note="an image file was downloaded for a record the schema guard refused and could "
            "not be deleted; remove the file named so it does not linger without a record",
            image_id=image_id,
            file=target.name,
            err=type(e).__name__,
        )


def _alert_figure_deferred(book: str, url: str) -> None:
    """Deferred, not dropped: the image has no record and is not in existing_urls, so the next run
    retries it. Counted per book, not per image."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "images",
        "figure_deferred",
        key=(book,),
        book=book,
        figure_key=str(url)[:160],
        note="a book figure could not be read from S3 (outage/throttling/access): the image "
        "is NOT recorded and is retried next run. Check S3 health and the task role's "
        "s3:GetObject on the data bucket, then re-run the images step",
    )


def _process_or_defer(img, head: tuple, links: tuple, chapter: tuple = (None, None)):
    """(record, local_copy) of one image, or None when its figure is deferred (alerted).
    ``chapter``: (the chapter's parsed file, its fetch tally)."""
    try:
        return _process_single_image(img, *head, *links, *chapter)
    except FigureDeferred:
        _alert_figure_deferred(head[1], str(img.get("url", "")))
        return None


def _write_image_record(record, local_copy, ctx: tuple, alt: str, url: str):
    """Write + index + register one image record; (extracted, downloaded, skipped) deltas."""
    images_dir, storage_dir, index, existing_urls, book = ctx
    if not url and no_url_key(record) in existing_urls:
        return 0, 0, 1  # the same url-less image was written by an earlier run
    out_file = images_dir / f"{record['ImageID']}.json"
    from src.utils.file_lock import write_json_with_lock

    if not write_json_with_lock(out_file, record, entity="images"):
        # refused by the schema guard (alerted there): not indexed, registered or counted, and the
        # file this run downloaded for it is an orphan with no record, so it is removed
        _remove_orphan_download(local_copy, storage_dir, record["ImageID"])
        return 0, 0, 0
    index[record["ImageID"]] = out_file.name
    register_image(book, out_file.name)
    existing_urls.add(url or no_url_key(record))
    logger.info(
        "  ✓ %s — %s",
        alt[:50] or "Untitled",
        "linked" if record.get("EventID") else "unlinked",
    )
    return 1, (1 if local_copy else 0), 0


def _extract_one_image(
    img,
    event_data,
    book,
    places_dir,
    dates_dir,
    download,
    storage_dir,
    captioner,
    images_dir,
    index,
    existing_urls,
    doc_map_urls: AbstractSet[str] = frozenset(),
    place_links: Optional[_LinkIndex] = None,
    date_links: Optional[_LinkIndex] = None,
    chapter_meta: Optional[Dict[str, Any]] = None,
    tally: Optional[Counter] = None,
) -> "Tuple[int, int, int]":
    """Process one parsed image: skip if already-seen or a map, else build+write the entity, update
    the index/existing_urls (by reference), and download the file. Returns (extracted, downloaded,
    skipped) deltas (each 0 or 1)."""
    url = img.get("url", "")
    alt = img.get("alt_text", "")
    if url and url in existing_urls:
        return 0, 0, 1
    from src.extraction.media_classify import classify_media

    verdict = classify_media(alt, url)
    if verdict.kind == "map" and url in doc_map_urls:
        # Deterministic map (ibiblio /maps/) the parser listed in maps[]: Phase 3's in-doc map
        # step persists it as a Map entity — never also stored as an image (no duplicate).
        # A map NOT in maps[] (e.g. a bare ![](maps/x.jpg)) falls through: it is recorded with
        # map_check=map and Phase 3 (image_map_vision) persists it as a Map — never dropped.
        return 0, 0, 1

    processed = _process_or_defer(
        img,
        (event_data, book, places_dir, dates_dir, download, storage_dir, captioner),
        (place_links, date_links),
        (chapter_meta, tally),
    )
    if processed is None:
        return 0, 0, 0
    record, local_copy = processed
    _stamp_map_check(record, verdict)
    return _write_image_record(
        record,
        local_copy,
        (images_dir, storage_dir, index, existing_urls, book),
        alt,
        url,
    )
