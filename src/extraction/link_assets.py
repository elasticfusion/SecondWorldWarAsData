"""Extract + recognize ALL outbound links in a parsed document (M4, multimodal epic).

HyperWar-style pages cite external assets through ordinary links — a footnote to a Medal-of-Honor
citation page (``../../MoH_P-T.html#roosevelt``), an in-page award anchor (``#pinder``), a command
chart image (``charts/USA-E-XChannel-4.jpg``), scanned reports (``*.pdf``), archival footage
(``*.mp4``), etc. Nothing downstream FOLLOWS these. This module is step one of closing that gap: it
pulls every link out of the parsed markdown, resolves it against the source document's URL
(relative paths + ``#anchor`` fragments), and RECOGNIZES the target's media type by reusing the
ingestion front-end's detector (:mod:`src.ingestion.media_detection`) — html / image / pdf / tif
(-> image) / video (-> moving_image) / docx / epub / text / unsupported.

Recognition is deterministic and offline (extension-based); it performs NO network I/O — a link is
only FETCHED later, after a human affirms it in review (see image_person_link's sibling enqueue
path). Pure of side effects; fail-safe (never raises into the pipeline).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import urljoin, urlparse

from src.grok_client import BatchModeCollecting
from src.ingestion.media_detection import _from_extension
from src.utils.batch_pending import Pending
from src.utils.url_hygiene import has_url_junk
from src.ingestion.source_metadata import MediaType

logger = logging.getLogger(__name__)

from src.utils.observe import observe, observe_info, observe_warn  # noqa: E402

# [text](target) - ordinary markdown links. Images (![...]) are handled by the M2/M3 image path, so
# exclude a leading '!' via a negative lookbehind. target stops at the first ')' or whitespace.
# Every quantifier is bounded (untrusted text: an unclosed "[" must not scan quadratically), and the
# text is scanned in SCAN_CAP pieces (parser._cap_scanned). Raw HTML anchors that survive
# conversion use the same bounds as parser._HTML_ANCHOR_RE, but a quoted href may hold a space or
# a line break so that a malformed target is REJECTED (has_url_junk), not cut short and repaired.
_HTML_HREF = re.compile(
    r"<a\s[^>]{0,500}?href=[\"']([^\"'>]{1,2000})[\"'][^>]{0,500}>(.{0,4000}?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_MD_LINK = re.compile(r"(?<!\!)\[([^\]]{0,500})\]\(([^)\s]{1,2000})\)")


@dataclass
class LinkAsset:
    """A recognized outbound link: resolved URL + its link text + detected media type."""

    url: str  # resolved (absolute, or a same-doc "#anchor")
    text: str  # the link's anchor text
    media_type: MediaType  # media_detection verdict (image/html/pdf/moving_image/.../unsupported)
    is_anchor: bool  # True for a same-document #fragment (intra-corpus navigation)


def _link_failed(kind: str, exc: Exception, note: str) -> None:
    """A link-asset step failed and a link/blacklist was lost: one counted warning per step kind
    and error type."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "link_asset",
        "step_failed",
        key=(kind, type(exc).__name__),
        step=kind,
        reason=type(exc).__name__,
        note=note,
    )


def _recognize_media_type(url: str) -> MediaType:
    """Detect the link target's media type from its path extension (offline). ``unsupported`` when
    no extension matches (e.g. an extensionless page or a bare ``#anchor``)."""
    try:
        path = urlparse(url).path or url
        return _from_extension(Path(path)) or "unsupported"
    except Exception:  # noqa: BLE001
        return "unsupported"


def _resolve_target(target: str, base_url: str) -> Optional[tuple]:
    """Resolve a raw link target against ``base_url``. Returns (resolved_url, is_anchor) or None to
    skip (empty / unusable). A pure ``#fragment`` is same-document navigation (kept as the fragment
    when there is no base). Fail-safe."""
    try:
        t = (target or "").strip()
        if has_url_junk(t):
            # malformed (line break, control character, inner space): rejected, not repaired
            observe_info(
                "link_asset", "malformed", url=ascii(t[:200]), outcome="skipped"
            )
            return None
        if not t or t.startswith(("mailto:", "javascript:", "tel:")):
            return None
        if t.startswith("#"):
            return (t, True)  # same-document anchor
        if t.startswith(("http://", "https://")):
            return (t, False)
        # relative path (optionally with its own #frag) -> resolve against the source doc URL
        if base_url:
            resolved = urljoin(base_url, t)
            if resolved.startswith(("http://", "https://")):
                return (resolved, False)
        return None
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "resolve_target",
            e,
            "a link target could not be resolved and is dropped; code defect in "
            "_resolve_target, fix it and re-run the link-asset step for the book",
        )
        return None


def extract_link_assets(content: str, base_url: str = "") -> List[LinkAsset]:
    """Extract + recognize every outbound link in ``content`` (markdown + surviving HTML anchors),
    resolved against ``base_url`` (the source document URL), deduped by resolved URL. Pure;
    fail-safe -> [] on any error."""
    out: List[LinkAsset] = []
    seen: set = set()
    try:
        for text, target in _iter_raw_links(content):
            try:  # one bad link must not drop the links after it
                resolved = _resolve_target(target, base_url)
                if resolved is None:
                    continue
                url, is_anchor = resolved
                if url in seen:
                    continue
                seen.add(url)
                mt = "unsupported" if is_anchor else _recognize_media_type(url)
                out.append(
                    LinkAsset(
                        url=url, text=text.strip(), media_type=mt, is_anchor=is_anchor
                    )
                )
            except Exception as e:  # noqa: BLE001
                _link_failed(
                    "extract_link",
                    e,
                    "one link could not be read and was skipped (the others were kept); code "
                    "defect in extract_link_assets, fix it and re-run the link-asset step",
                )
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "extract",
            e,
            "link extraction stopped early, so later links of this content are not queued; "
            "code defect in extract_link_assets, fix it and re-run the link-asset step",
        )
    return out


def _iter_raw_links(content: str):
    """Yield (text, target) for each markdown link and HTML anchor in ``content``."""
    from src.parser import _cap_scanned

    for piece in _cap_scanned(content or "", "link_assets"):
        for m in _MD_LINK.finditer(piece):
            yield m.group(1), m.group(2)
        for m in _HTML_HREF.finditer(piece):
            yield re.sub(r"<[^>]{0,2000}>", "", m.group(2)), m.group(1)


def enqueue_doc_links(
    content: str,
    base_url: str,
    book: str,
    *,
    grok_client: Any = None,
    whitelist: Optional[List[str]] = None,
    blacklist: Optional[List[str]] = None,
    source_section_id: str = "",
) -> dict:
    """Extract + recognize every link in one parsed doc, relevance-gate each, and enqueue the kept
    ones for HUMAN review (fetch_provenance TEXTUAL PENDING, provider=``link-asset``) carrying the
    recognized media type + relevancy verdict + provenance. ``source_section_id`` is the ULID of the
    originating source_section, carried on the event so an affirmed asset's eventual entity link is
    ULID-attributed (M6 chart ingest already reads origin_SourceSectionID from here). Same-document
    ``#anchor`` navigation is NOT enqueued. Returns a summary. Fail-safe.
    """
    summary = {
        "links": 0,
        "enqueued": 0,
        "already_queued": 0,
        "dropped": 0,
        "undecided": 0,
        "failed": 0,
        "anchors": 0,
        "in_corpus": 0,
    }
    pending = Pending()
    try:
        from src.enrichment.source_retrieval import load_blacklist
        from src.extraction.link_relevancy import should_enqueue_link

        wl = whitelist if whitelist is not None else None
        bl = (
            blacklist if blacklist is not None else _safe_load_blacklist(load_blacklist)
        )
        if bl is None:
            summary["failed"] += 1
            return summary  # fail closed: no licence gate, no links queued (retried next run)

        def judge(la: "LinkAsset"):
            return should_enqueue_link(
                la.url,
                la.text,
                context=book,
                grok_client=grok_client,
                whitelist=wl,
                blacklist=bl,
            )

        from src.extraction.intra_corpus import classify_link

        for la in extract_link_assets(content, base_url):
            summary["links"] += 1
            if la.is_anchor:
                summary["anchors"] += 1
                continue
            if classify_link(la.url, base_url) != "external":
                # another HyperWar volume, or a page of this one: indexed by intra_corpus_links
                # only (owner decision, TODO Group 9), never judged by Grok or queued here too
                summary["in_corpus"] += 1
                continue
            _handle_link(la, book, base_url, source_section_id, summary, pending, judge)
    except Exception as e:  # noqa: BLE001 - enqueue must never crash the pipeline
        observe_warn("link_asset", "error", reason=str(e)[:120])
    if pending:
        # batch rounds: the summary is not final (queued links are neither enqueued nor dropped)
        pending.raise_if_queued()
    observe(
        "link_asset",
        "summary",
        status="ok",
        book=book,
        links=summary["links"],
        enqueued=summary["enqueued"],
        already_queued=summary["already_queued"],
        dropped=summary["dropped"],
        undecided=summary["undecided"],
        failed=summary["failed"],
        anchors=summary["anchors"],
        in_corpus=summary["in_corpus"],
    )
    return summary


def _safe_load_blacklist(loader) -> Optional[List[str]]:
    """Load the license-rejection blacklist; None on any error: the caller queues NO links (fail
    closed - an empty list would switch the licence gate off)."""
    try:
        return loader()
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "load_blacklist",
            e,
            "the license-rejection blacklist could not be loaded, so this document's links were "
            "NOT queued (licence gate fails closed) and are retried next run; check "
            "config/domain_blacklist.yaml",
        )
        return None


def _handle_link(
    la: "LinkAsset",
    book: str,
    base_url: str,
    source_section_id: str,
    summary: dict,
    pending: Any,
    judge: Any,
) -> None:
    """One link: skip it if an earlier run recorded it (no Grok request), else have Grok judge it
    and queue it only when relevant."""
    if _already_queued(la, book, base_url, source_section_id):
        summary["already_queued"] += 1
        return
    try:
        enqueue, verdict = judge(la)
    except BatchModeCollecting as e:
        # relevancy QUEUED for the batch: neither enqueued for review nor dropped; the next pass
        # has the verdict. Every link queues its own request.
        pending.note(e)
        return
    if verdict == "undecided":
        # Grok could not say (UNKNOWN, an unusable reply, an error, no client): not queued and
        # nothing recorded, so a later run asks again
        summary["undecided"] += 1
        return
    if not enqueue:
        summary["dropped"] += 1
        observe_info("link_asset", "dropped", verdict=verdict, url=la.url)
        return
    _enqueue_one(la, book, base_url, verdict, source_section_id, summary)


def _origin(book: str, source_url: str, source_section_id: str):
    from src.utils import find_queue

    return find_queue.Origin(
        entity_type="source_section" if source_section_id else "",
        entity_id=source_section_id,
        book=book,
        source_url=source_url,
    )


def _legacy_key(la: "LinkAsset", book: str, source_url: str, ssid: str) -> tuple:
    """The once_key releases before the shared queue used for the same link."""
    return (book, ssid or source_url, la.url)


def _already_queued(
    la: "LinkAsset", book: str, source_url: str, source_section_id: str
) -> bool:
    from src.utils import find_queue

    return find_queue.already_queued(
        "link-asset",
        la.url,
        _origin(book, source_url, source_section_id),
        _legacy_key(la, book, source_url, source_section_id),
    )


def _enqueue_one(
    la: "LinkAsset",
    book: str,
    source_url: str,
    verdict: str,
    source_section_id: str,
    summary: dict,
) -> None:
    """Queue one Grok-approved link through the shared ``find_queue.enqueue_find`` (once per link per
    source section; a link a human rejected or submitted is never queued again). Carries the
    originating source_section ULID (``origin_SourceSectionID``) so an affirmed asset's eventual
    entity link is ULID-attributed, and whether the link is to a trusted source (for the reviewer).
    Fail-safe."""
    from src.extraction.link_relevancy import is_whitelisted
    from src.utils import find_queue

    try:
        status = find_queue.enqueue_find(
            provider="link-asset",
            url=la.url,
            verdict=verdict,
            origin=_origin(book, source_url, source_section_id),
            legacy_key=_legacy_key(la, book, source_url, source_section_id),
            summary=f"{la.media_type} link ({verdict}) from {book} <{source_url}>: {la.text[:80]}",
            params={
                "media_type": la.media_type,
                "link_text": la.text[:200],
                "origin_SourceSectionID": source_section_id or None,
                "trusted_source": is_whitelisted(la.url),
            },
        )
        if status == find_queue.REFUSED:
            summary["dropped"] += 1
            return
        if status == find_queue.FAILED:
            summary[
                "failed"
            ] += 1  # already logged as an error by find_queue; tried again next run
            return
        if status != find_queue.ENQUEUED:
            summary["already_queued"] += 1
            return
        summary["enqueued"] += 1
        observe_info(
            "link_asset",
            "enqueued",
            media=la.media_type,
            verdict=verdict,
            source_url=source_url,
            source_section=source_section_id or "-",
            url=la.url,
        )
    except Exception as e:  # noqa: BLE001
        observe_warn("link_asset", "error", url=la.url, reason=str(e)[:120])
