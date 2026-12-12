"""Follow the links on a page Grok has just verified (D20, owner 2026-11-29).

When Grok confirms a found page (an OpenSERP page about an entity, a page Grok suggested for a
person, an online copy of a cited work), the links ON that page are looked at once:

* only links to the SAME SITE as the page (``link_policy.link_scope``), none to a site on
  ``links.follow.exclude_sites`` (NARA's catalog by default: its pages link to catalog navigation);
  at most ``links.follow.same_domain.max_per_page`` (20) per page; never the page itself, an anchor
  on it, or a link the caller already has (``skip``);
* **Grok check 1** - is the link likely about the entity / the cited work (``link_relevancy``: one
  word, from the link's text and URL);
* **Grok check 2** - for a yes, the caller's own check of the page (``handle``: the same check a
  search result gets), which queues it for a person with ``followed_from`` (the parent page) as its
  provenance.

One hop: a page reached by following is not followed again (the caller passes ``followed_from``).
Both checks run in batch mode under ``--batch`` (``BatchModeCollecting``: queued, answered in the
next round; an unanswered round is handed to the batch poller, which brings the NAT up and relaunches
the task). The links are read from the page as it was kept (``find_pages``: cleaned, flagged links
removed), or from the fetched page cleaned the same way; the page is parsed with the standard
library's linear HTML parser, never a regex.
"""

from __future__ import annotations

import logging
import threading
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urldefrag, urljoin, urlsplit
from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

DEFAULT_EXCLUDE_SITES = ("archives.gov", "web.archive.org")
# hosts whose subdomains are other sites (beyond open_blocklists.SHARED_PLATFORMS)
_SHARED_HOSTS = ("archive.org",)
DEFAULT_MAX_PER_RUN = 2000  # links followed per run (a process), across every page
_MAX_HTML_CHARS = (
    2_000_000  # a cleaned page is within this already (find_pages caps what is kept)
)
_budget: Dict[str, Any] = {"spent": set(), "said": False}
_budget_lock = threading.Lock()
_MAX_PAGE_LINKS = (
    5000  # links read from one page (the cap on what is judged is max_per_page)
)
_TEXT_CHARS = 200

Handle = Callable[[str, str], Any]  # (url, link text) -> the caller's check 2 + queue


class _Anchors(HTMLParser):
    """The (href, text) of each <a> on a page (linear: the standard library's parser)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Tuple[str, str]] = []
        self._href: Optional[str] = None
        self._text: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "a" and len(self.links) < _MAX_PAGE_LINKS:
            self._close()
            self._href = next((v for k, v in attrs if k == "href" and v), None)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._close()

    def handle_data(self, data: str) -> None:
        if self._href is not None and sum(map(len, self._text)) < _TEXT_CHARS:
            self._text.append(data)

    def _close(self) -> None:
        if self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
        self._href, self._text = None, []


def _loaded_config() -> Dict[str, Any]:
    try:
        from src.utils.config import load_config

        return load_config() or {}
    except Exception as e:  # noqa: BLE001 - the defaults
        observe_warn_counted(
            "followed_links",
            "config_unreadable",
            key=(type(e).__name__,),
            error=type(e).__name__,
            reason=str(e)[:200],
            note="The config could not be loaded, so link following runs on its defaults "
            "(max_per_run, exclude_sites). Fix the config file / src.utils.config.load_config",
        )
        return {}


def _config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if config is None:
        config = _loaded_config()
    if not isinstance(config, dict):
        return {}
    return (config.get("links") or {}).get("follow") or {}


def exclude_sites(config: Optional[Dict[str, Any]] = None) -> Tuple[str, ...]:
    raw = _config(config).get("exclude_sites")
    if not isinstance(raw, list):
        return DEFAULT_EXCLUDE_SITES
    return tuple(str(h).strip().lower() for h in raw if "." in str(h))


def _excluded(url: str, sites: Tuple[str, ...]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in sites)


def candidates(
    page_url: str, html: str, config: Optional[Dict[str, Any]] = None
) -> List[Tuple[str, str]]:
    """The links on ``html`` (a CLEANED page: kept, or ``cleaned_html``) that may be followed: same
    site (on a shared platform or archive.org only the same host), not excluded, not known to be
    malicious, not the page itself, http(s), each once, at most ``max_per_page``."""
    from src.utils import link_policy
    from src.utils.url_hygiene import clean_url

    limit = link_policy.follow_limits(link_policy.SAME_DOMAIN, config)["max_per_page"]
    sites = exclude_sites(config)
    parser = _Anchors()
    try:
        parser.feed((html or "")[:_MAX_HTML_CHARS])
        parser.close()
        parser._close()  # an <a> still open at EOF is a link too (HTMLParser never ends it)
    except Exception as e:  # noqa: BLE001 - a page that cannot be read gives no links
        observe_warn_counted(
            "followed_links",
            "html_unparsable",
            key=(type(e).__name__,),
            url=page_url[:200],
            error=type(e).__name__,
            note="A verified page's HTML could not be parsed, so none of its links are followed. "
            "Check the error type and the page (url) in the task log",
        )
        return []
    own = urldefrag(page_url)[0]
    exact = _exact_host_only(page_url)
    out: Dict[str, str] = {}
    for href, text in parser.links:
        url = clean_url(urldefrag(urljoin(page_url, href.strip()))[0])
        if (
            url
            and url != own
            and url not in out
            and _in_scope(url, page_url, exact, sites)
        ):
            out[url] = text[:_TEXT_CHARS]
        if len(out) >= limit:
            break
    return _not_flagged(list(out.items()), page_url)


def follow(
    page_url: str,
    html: str,
    *,
    context: str,
    grok_client: Any,
    handle: Handle,
    skip: Optional[Callable[[str], bool]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    """Follow the links on a verified page (see the module). ``context`` names what the page is
    about (Grok check 1's question); ``handle(url, text)`` is the caller's check 2 and queue (truthy
    when it queued the page); ``skip(url)`` says the caller already has the link. Returns counts.
    A queued batch request (``BatchModeCollecting``) is raised once all links were looked at, so a
    whole page's checks go in the same round; ``find_queue.FindNotStored`` from ``handle`` is raised
    at once (the caller leaves the entity unsearched); any other error on one link is said and the
    rest go on (following never stops the page itself from being queued)."""
    from src.grok_client import BatchModeCollecting
    from src.utils.batch_pending import Pending
    from src.utils.find_queue import FindNotStored

    if config is None:
        config = _loaded_config()  # once per page, not once per link
    counts = {"links": 0, "known": 0, "irrelevant": 0, "relevant": 0, "queued": 0}
    pending = Pending()
    for url, text in candidates(page_url, html, config):
        counts["links"] += 1
        if skip is not None and skip(url):
            counts["known"] += 1
            continue
        if not _spend(url, config):
            break
        try:
            _one(url, text, context, grok_client, handle, counts)
        except BatchModeCollecting as e:
            pending.note(e)
        except FindNotStored:
            raise
        except Exception as e:  # noqa: BLE001 - one link must never lose the page
            _link_failed(url, e)
    _say(page_url, counts)
    pending.raise_if_queued()
    return counts


def _say(page_url: str, counts: Dict[str, int]) -> None:
    from src.utils.find_queue import clean_for_log

    observe(
        "followed_links",
        "page",
        status="ok",
        url=clean_for_log(page_url),
        links=counts["links"],
        known=counts["known"],
        irrelevant=counts["irrelevant"],
        relevant=counts["relevant"],
        queued=counts["queued"],
    )


def _in_scope(url: str, page_url: str, exact: bool, sites: Tuple[str, ...]) -> bool:
    from src.utils import link_policy

    if _excluded(url, sites):
        return False
    if exact:
        return urlsplit(url).hostname == urlsplit(page_url).hostname
    return link_policy.link_scope(url, page_url) == link_policy.SAME_DOMAIN


def _exact_host_only(page_url: str) -> bool:
    """The page is on a shared platform (its subdomains are other people's sites) or on archive.org
    (whose subdomains include the Wayback copies of any site): only its own host is followed.
    """
    from src.utils.open_blocklists import SHARED_PLATFORMS

    host = (urlsplit(page_url).hostname or "").lower()
    return any(
        host == p or host.endswith("." + p) for p in (*SHARED_PLATFORMS, *_SHARED_HOSTS)
    )


def _not_flagged(links: List[Tuple[str, str]], page_url: str) -> List[Tuple[str, str]]:
    """``links`` without any the link check flags (one batched check; a kept page's links beyond its
    check cap were kept unchecked)."""
    from src.utils.link_safety import flagged

    bad = flagged([u for u, _ in links], f"followed from {page_url[:150]}")
    return [(u, t) for u, t in links if u not in bad]


def _one(
    url: str, text: str, context: str, grok_client: Any, handle: Handle, counts
) -> None:
    from src.extraction.link_relevancy import should_enqueue_link

    keep, _verdict = should_enqueue_link(
        url, text, context=context, grok_client=grok_client
    )
    if not keep:
        counts["irrelevant"] += 1
        return
    counts["relevant"] += 1
    counts["queued"] += 1 if handle(url, text) else 0


def _spend(url: str, config: Optional[Dict[str, Any]]) -> bool:
    """``url`` from the run's budget (``links.follow.max_per_run`` distinct links: a link asked
    again in a later batch pass is not counted again); False once it is spent (said once).
    """
    raw = _config(config).get("max_per_run", DEFAULT_MAX_PER_RUN)
    ok = isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0
    cap = raw if ok else DEFAULT_MAX_PER_RUN
    with _budget_lock:
        spent = _budget["spent"]
        if url in spent:
            return True
        if len(spent) >= cap:
            if not _budget["said"]:
                _budget["said"] = True
                observe(
                    "followed_links",
                    "budget_spent",
                    status="warn",
                    cap=cap,
                    note=(
                        "no more links are followed this run (the pages themselves "
                        "are still queued); raise links.follow.max_per_run if more "
                        "are wanted"
                    ),
                )
            return False
        spent.add(url)
        return True


def _link_failed(url: str, e: Exception) -> None:
    from src.utils.find_queue import clean_for_log

    observe_warn_counted(
        "followed_links",
        "link_failed",
        key=(type(e).__name__,),
        note="a followed link could not be checked; it is skipped and its page is still queued. "
        "Check the error type in the task log",
        url=clean_for_log(url),
        error=type(e).__name__,
    )


def kept_html(url: str) -> str:
    """The page kept for ``url`` (``find_pages``), as text, or "" when none."""
    from src.utils import find_pages

    try:
        body = find_pages.load(find_pages.lookup(url))
    except Exception as e:  # noqa: BLE001 - no kept page: nothing to follow
        observe_warn_counted(
            "followed_links",
            "kept_page_unreadable",
            key=(type(e).__name__,),
            url=url[:200],
            error=type(e).__name__,
            note="The kept copy of a verified page could not be read (find_pages), so its links "
            "are not followed. Check find_pages storage access / the error type",
        )
        return ""
    return body.decode("utf-8", errors="replace") if body else ""


def cleaned_html(url: str, raw: str) -> str:
    """A fetched page cleaned as a kept page is (``find_pages.clean``, flagged links removed), for a
    page that is not kept (an online copy's check). "" when it cannot be cleaned."""
    from src.utils import find_pages
    from src.utils.link_safety import strip_flagged_links

    safe = find_pages.clean(url, raw or "")
    return strip_flagged_links(safe, page_url=url)[0] if safe else ""


def reset_budget() -> None:
    """A new run's budget (tests; one process is one run)."""
    with _budget_lock:
        _budget.update(spent=set(), said=False)
