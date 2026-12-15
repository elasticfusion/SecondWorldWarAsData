"""Relevancy gate for outbound document links before human-review enqueue (M4, step 3b).

Owner rule (2026-11-17): Grok judges EVERY link before a human sees it - a trusted source is no
exception (``trusted_sources`` in config.yaml, ``src/utils/link_policy``, only marks the item for the
reviewer). One one-word verdict:

  * domain on the license-rejection ``blacklist`` -> DROP (never queued, never fetched);
  * Grok YES -> queue; Grok NO -> drop;
  * UNKNOWN, an unusable reply, a Grok error or no client -> ``undecided``: NOT queued, and nothing
    is recorded, so a later run asks again. (The old default was to queue "when in doubt": a link
    nobody had judged reached a human.)

No network I/O here beyond the Grok call; the link itself is never fetched.
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional
from urllib.parse import urlparse
from src.grok_client import BatchModeCollecting
from src.utils.observe import observe_warn_counted
from src.utils.text_controls import scrub

logger = logging.getLogger(__name__)


def _host_matches(url: str, domains: List[str]) -> bool:
    """True if ``url``'s host equals or is a subdomain of any entry (entries may carry a path
    fragment, which is ignored for the host comparison). Mirrors source_retrieval.is_blacklisted.
    """
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        host = ""
    if not host:
        return False
    for entry in domains:
        dom = entry.split("/", 1)[0].strip().lower()
        if dom and (host == dom or host.endswith("." + dom)):
            return True
    return False


def is_whitelisted(url: str, whitelist: Optional[List[str]] = None) -> bool:
    """True if the link is to a trusted source: ``whitelist`` (host or subdomain match) when given,
    else the configured trusted sources (host AND path prefix). Marks the item for the reviewer; it
    does NOT skip the Grok verdict."""
    if whitelist is not None:
        return _host_matches(url, whitelist)
    from src.utils.link_policy import trust_basis

    return trust_basis(url) is not None


_TEXT_MAX = 200


def _identity(prompt: str, book: str) -> dict:
    """BookID + RequestID of one relevancy question, for its log lines (a one-word answer cannot
    echo them; the batch returns the request id with each result). Never raises."""
    try:
        from src.utils import request_identity
        from src.utils.deterministic_ids import book_id

        return {
            "BookID": book_id(book),
            "RequestID": request_identity.request_id(prompt, None, "link_relevancy"),
        }
    except Exception:  # noqa: BLE001 - identity is log context only
        return {}


def grok_link_verdict(
    grok_client: Any, text: str, url: str, context: str
) -> Optional[str]:
    """Grok's one-word verdict on a cited link: ``YES``, ``NO``, ``UNKNOWN``, or None (an unusable
    reply twice, or an error). A queued batch request is not a verdict (``BatchModeCollecting``).
    """
    text = scrub(text)[:_TEXT_MAX]  # untrusted link text: one line, bounded
    prompt = ""
    try:
        prompt = (
            "You are curating a World War II primary-source history corpus. A document links to "
            "the resource below. Would a WWII historian consider this link a relevant primary/"
            "reference source worth reviewing (not an ad, nav/boilerplate, or unrelated site)?\n"
            f"Link text: {text!r}\nURL: {url!r}\nContext: {context[:400]!r}\n"
            "Answer with exactly one word: YES, NO, or UNKNOWN."
        )
        from src.utils.grok_choice import ask_choice, can_reask, evictor

        return ask_choice(
            lambda: grok_client.chat_completion(prompt),
            ("YES", "NO", "UNKNOWN"),
            evictor(grok_client, prompt),
            what="link_relevancy",
            reask=can_reask(grok_client),
        )
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "link_asset",
            "grok_error",
            key=(type(e).__name__,),
            reason=str(e)[:120],
            url=url[:200],
            **_identity(prompt, context),
            note="the link's relevancy was not answered (a Grok error): it is undecided, not "
            "queued, and asked again next run. A repeating error: check the Grok key/quota",
        )
        return None


def should_enqueue_link(
    url: str,
    text: str,
    *,
    context: str = "",
    grok_client: Any = None,
    whitelist: Optional[List[str]] = None,
    blacklist: Optional[List[str]] = None,
) -> tuple:
    """Relevancy verdict for one link: ``(enqueue, verdict)``, verdict one of ``relevant`` |
    ``irrelevant`` | ``blacklisted`` | ``undecided``. Only ``relevant`` is queued. ``whitelist`` is
    kept for callers that name trusted hosts; it no longer skips the Grok question. Never raises
    (but a queued batch request propagates)."""
    try:
        if blacklist and _host_matches(url, blacklist):
            return (False, "blacklisted")
        if grok_client is None:
            return (False, "undecided")  # nobody judged it: nobody is shown it
        verdict = grok_link_verdict(grok_client, text, url, context)
        if verdict == "YES":
            return (True, "relevant")
        if verdict == "NO":
            return (False, "irrelevant")
        return (False, "undecided")
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "link_asset",
            "relevancy_failed",
            key=(type(e).__name__,),
            reason=type(e).__name__,
            url=url[:200],
            book=context[:80],
            note="the link relevancy gate raised, so the link is undecided (not queued) and "
            "asked again next run; a repeating error is a code defect in should_enqueue_link",
        )
        return (False, "undecided")
