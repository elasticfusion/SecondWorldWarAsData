"""
OpenSERP integration for external maps search.

Uses real search engines (Google, Bing, DuckDuckGo) via OpenSERP
instead of asking Grok to search (which causes hallucinations).
"""

import json
import logging
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from src.extraction import map_licence
from src.utils import openserp_client
from src.extraction.map_common import base_map_record, external_map_fields
from src.extraction.search_external_maps import (
    VerificationUnavailable,
    _verify_map_relevance,
    fetch_or_unknown,
)
from src.grok_client import BatchModeCollecting, GrokClient
from src.utils.batch_pending import Pending
from src.utils.clock import utc_today_iso
from src.utils.http_pool import BROWSER_USER_AGENT
from src.utils.ids import new_ulid
from src.utils.observe import observe_info, observe_warn, observe_warn_counted

# User-Agent to avoid bot detection
USER_AGENT = BROWSER_USER_AGENT

logger = logging.getLogger(__name__)


_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
_US_GOVERNMENT_DOMAINS = ("gov", "mil")
# Used only when config/shared_hosting_domains.yaml is unusable. Fail-safe direction: an empty list
# would let a licence link climb to blogspot.com and a hostile page vouch for the whole host, so
# the biggest hosts stay hard-coded as a floor.
_FALLBACK_GOVERNMENT_DOMAINS = {
    "gov": "United States (TLD)",
    "mil": "United States military (TLD)",
}  # fmt: skip (law, not policy: the US floor)
_FALLBACK_SHARED_HOSTS = ("blogspot.com", "github.io", "github.com", "wordpress.com", "sites.google.com")  # fmt: skip


@lru_cache(maxsize=None)
def _load_domain_table(filename: str, mapping: bool = False) -> Any:
    """``domains`` of ``config/<filename>`` (yaml.safe_load), read once per process: a list of str,
    or with ``mapping`` a dict str -> str. ``None`` plus one alert when the file is missing,
    unreadable, has no ``domains`` or they have the wrong shape."""
    import yaml

    from src.utils.observe import observe_error

    path = _CONFIG_DIR / filename
    try:
        domains = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get(
            "domains"
        )
        if not domains:
            problem = "no 'domains' entries"
        elif _domains_shape_ok(domains, mapping):
            return _normalised(domains)
        else:
            problem = "'domains' must be a mapping of str to str" if mapping else "'domains' must be a list of str"  # fmt: skip
    except (OSError, yaml.YAMLError, AttributeError) as e:
        problem = type(e).__name__
    observe_error(
        "openserp_maps",
        "domain_table_unusable",
        note=f"restore {path} ({problem}); until then the safe fallback applies",
        table=filename,
        problem=problem,
    )
    return None


def _normalised(domains: Any) -> Any:
    """Domain entries lower-cased, without a leading/trailing dot ("Gov.UK" / ".gov.uk" match)."""

    def norm(d: str) -> str:
        return d.strip().lower().strip(".")

    if isinstance(domains, dict):
        return {norm(k): v for k, v in domains.items()}
    return [norm(d) for d in domains]


def _domains_shape_ok(domains: Any, mapping: bool) -> bool:
    if mapping:
        return isinstance(domains, dict) and all(
            isinstance(k, str) and isinstance(v, str) for k, v in domains.items()
        )
    return isinstance(domains, list) and all(isinstance(d, str) for d in domains)


def _reset_domain_tables() -> None:
    """Forget the cached tables (tests, or after editing a config file in a long-lived process)."""
    _load_domain_table.cache_clear()


def _domain_match(host: str, domains: Sequence[str]) -> Optional[str]:
    """The longest of ``domains`` that ``host`` is, or is a sub-domain of; never a substring."""
    hits = [d for d in domains if host == d or host.endswith("." + d)]
    return max(hits, key=len) if hits else None


def _government_match(host: Optional[str]) -> Optional[tuple]:
    """``(domain, country)`` when ``host`` is a government host listed in
    config/government_domains.yaml, else None. A host needs at least two labels (``gov`` alone is
    not a host) and no empty label. ``.edu`` is NOT trusted (owner 2026-12-04). A missing table
    falls back to the built-in US floor (``gov``, ``mil``); every other host gets the licence check.
    """
    h = (host or "").strip().lower().rstrip(".")
    labels = h.split(".")
    # the US floor (gov, mil) always applies, even if the table lacks it
    table = {
        **_FALLBACK_GOVERNMENT_DOMAINS,
        **(_load_domain_table("government_domains.yaml", mapping=True) or {}),
    }
    if len(labels) < 2 or not all(labels):
        return None
    domain = _domain_match(h, list(table))
    return (domain, str(table[domain])) if domain else None


def _is_government_host(host: Optional[str]) -> bool:
    """True for a real government host (``nara.gov``, ``x.army.mil``, ``gov.uk``, ``gouv.fr``);
    ``evilgov.com``, ``gov.uk.evil.com`` and ``notgov.uk`` are not."""
    return _government_match(host) is not None


def _government_verdict(match: tuple, url: str) -> dict:
    """The licence verdict for a government host, with the basis named per country."""
    domain, country = match
    if domain in _US_GOVERNMENT_DOMAINS:
        reason = "US Government host (presumed)"
        if domain != "gov":
            reason = f"US Government host {domain} (presumed)"
        return _verdict(True, "Public Domain (US Government host)", reason, url)
    return _verdict(
        True,
        f"Public Domain (presumed: government host, {country})",
        f"government host {domain}: presumed public domain by owner policy (government documents of any "
        "government are treated as public domain; not a legal determination for this country)",
        url,
    )


Fetch = Callable[[str], Any]


def _memo_fetch(page_timeout: int, headers: dict) -> Fetch:
    """A fetcher that GETs each URL once per candidate: the page, a link that points at a path
    also tried, and the footer check share one response (a ``None`` answer is kept too; a
    ``VerificationUnavailable`` is not, and propagates)."""
    seen: dict = {}

    def fetch(link: str) -> Any:
        if link not in seen:
            seen[link] = fetch_or_unknown(
                link, timeout=page_timeout, headers=headers, stage="license"
            )
        return seen[link]

    return fetch


def _find_license_link(
    html: str,
    base_url: str,
    page_timeout: int,
    headers: dict,
    fetch: Optional[Fetch] = None,
) -> tuple[str, str]:
    """Find and fetch license page from HTML links. Returns (license_text, license_url)."""
    fetch = fetch or _memo_fetch(page_timeout, headers)
    matches = re.findall(_LICENSE_LINK, html, re.IGNORECASE)
    if matches:
        link = matches[0]
        if not link.startswith("http"):
            link = f"{base_url}/{link.lstrip('/')}"
        if not _same_site(link, base_url):
            # a hostile page can point at its own permissive "terms" page on another host
            logger.info(f"   ⚠  Ignoring licence link to another host: {link[:120]}")
            return "", ""
        # a transient failure raises VerificationUnavailable (UNKNOWN), never "no license"
        response = fetch(link)
        if response is not None:
            logger.info(f"   📄 Found license page via link: {link}")
            return response.text[:10000], link
    return "", ""


# Shared-hosting domains: many unrelated publishers live under one registrable domain, so one
# page there cannot speak for the whole host. A licence link must not climb to such a parent, and
# a verdict is cached per host + first two path segments (or not at all when there is no segment).
def _shared_hosts() -> Sequence[str]:
    """The shared-hosting domains: config/shared_hosting_domains.yaml, else the built-in floor."""
    return _load_domain_table("shared_hosting_domains.yaml") or _FALLBACK_SHARED_HOSTS


def _is_shared_host(host: str) -> bool:
    return _domain_match(_site_key(host), _shared_hosts()) is not None


def _same_site(link: str, base_url: str) -> bool:
    """True when ``link`` is on the candidate's own host, or on a parent registrable domain of
    it (``x.org`` for ``maps.x.org``). Never a parent that is a shared-hosting domain, and never
    a single-label parent."""
    link_host = _site_key(urlparse(link).hostname or "")
    host = _site_key(urlparse(base_url).hostname or "")
    if not link_host or not host:
        return False
    if link_host == host:
        return True
    return (
        "." in link_host
        and host.endswith("." + link_host)
        and not _is_shared_host(link_host)
    )


_LICENSE_LINK = r'href=["\']([^"\']*(?:copyright|license|terms)[^"\']*)["\']'


def _try_common_license_paths(
    base_url: str,
    page_timeout: int,
    headers: dict,
    fetch: Optional[Fetch] = None,
) -> tuple[str, str]:
    """Try common license page paths. Returns (license_text, license_url)."""
    fetch = fetch or _memo_fetch(page_timeout, headers)
    license_paths = [
        "/terms",
        "/terms-of-use",
        "/license",
        "/copyright",
        "/about/terms",
        "/legal",
        "/terms-and-conditions",
    ]

    for path in license_paths:
        # a 404 is a real "no such page"; a timeout / 429 / 5xx raises VerificationUnavailable
        response = fetch(f"{base_url}{path}")
        if response is not None:
            logger.info(f"   📄 Found license page: {path}")
            return response.text[:10000], f"{base_url}{path}"

    return "", ""


def _extract_footer_license(html: str) -> str:
    """Extract license info from page footer/copyright sections."""
    patterns = [
        r"(?i)<footer.*?>(.*?)</footer>",
        r"(?i)copyright.*?(?=<|$).{0,500}",
        r"(?i)license.*?(?=<|$).{0,500}",
        r"(?i)terms.*?(?=<|$).{0,500}",
    ]

    license_text = ""
    for pattern in patterns:
        matches = re.findall(pattern, html, re.DOTALL)
        if matches:
            license_text += " ".join(matches[:3])
            if len(license_text) > 2000:
                break

    return license_text


def _discard_license_answer(prompt: str, grok_client: GrokClient) -> None:
    """Evict the cached unusable licence answer (extract_json caches any JSON that parses; same
    request key as supplemental_advanced._discard_unusable_answer), so the next run asks again.
    """
    discard = getattr(type(grok_client), "discard_cached_completion", None)
    if discard is None:
        return
    try:
        grok_client.discard_cached_completion(
            prompt, temperature=0.0, cache_type="license_check"
        )
    except Exception as e:  # noqa: BLE001 - best effort; the check is already UNKNOWN
        logger.debug("Could not discard the licence answer: %s", e)


def _verdict(
    allowed: bool,
    license_: Any,
    reason: Any,
    terms_url: Any,
    asked_at: Optional[str] = None,
) -> dict:
    """One site verdict: what is cached per site and recorded on the map record. Every text is
    hostile-page-derived (Grok echoes the page): bidi/format/control characters are removed and
    the terms URL must pass ``clean_url`` (else None)."""
    from src.utils.url_hygiene import clean_url, scrub

    return {
        "allowed": allowed,
        "license": " ".join(scrub(license_ or "Unknown").split())[:100] or "Unknown",
        "reason": " ".join(scrub(reason).split())[:300],
        "terms_url": clean_url(scrub(terms_url).strip()) if terms_url else None,
        "asked_at": asked_at or utc_today_iso(),
    }


ASSUMED_PUBLIC_DOMAIN = "Public Domain (assumed: no licence stated)"


def _unrecognised(stated: Any) -> str:
    """The reason for a licence the table does not list, and a counted warning that names it (the
    operator's fix is an alias in config/map_licences.yaml, then a restart)."""
    from src.utils.observe import observe_warn_counted
    from src.utils.url_hygiene import scrub

    shown = " ".join(scrub(str(stated)).split())[:80]
    observe_warn_counted(
        "openserp_maps",
        "licence_unrecognised",
        key=(shown.lower(),),
        license=shown,
        note=f"a site states the licence {shown!r}, which config/map_licences.yaml does not list, "
        "so its maps are rejected; if it is a real reuse licence, add an alias to "
        "config/map_licences.yaml and restart the process",
    )
    return f"licence {shown!r} is not a recognised licence that permits reuse"


def _licence_decision(result: dict) -> tuple[bool, str]:
    """``(allowed, reason)`` from the licence TYPE the site states (owner decision 913): allowed
    only for a licence in config/map_licences.yaml that permits reuse, and only when the model's
    boolean agrees; a non-commercial licence is allowed for this non-commercial check and says so
    in the reason. The model's boolean alone is never enough."""
    stated = result.get("license")
    found = map_licence.classify(stated)
    why = str(result.get("reason") or "")
    if not result.get("non_commercial_allowed"):
        return False, why or f"the terms restrict this use (licence {stated!r})"
    if found is None:  # the model said yes, the stated licence does not back it
        return False, _unrecognised(stated)
    if found[1] == map_licence.REUSE_NON_COMMERCIAL:
        why = f"non-commercial use only. {why}"
    return True, why


def _analyze_license_with_grok(
    domain: str, url: str, license_text: str, grok_client: GrokClient
) -> dict:
    """Analyze license terms with Grok. Returns the verdict (``_verdict``) for the terms page
    ``url``; raises ``VerificationUnavailable`` for an answer that is not a real one."""
    from src.utils.prompt_loader import render_prompt
    from src.utils.url_hygiene import scrub

    # the page cannot close its own fence (prompts/license_check.yaml: <<<PAGE ... PAGE>>>)
    fenced = scrub(license_text).replace("PAGE>>>", "PAGE> >>")
    prompt = render_prompt("license_check", url=scrub(url), page_content=fenced)

    result = grok_client.extract_json(
        prompt=prompt, cache_type="license_check", temperature=0.0
    )

    # prompts/license_check.yaml answers {"license", "non_commercial_allowed", ...}
    allowed = result.get("non_commercial_allowed") if isinstance(result, dict) else None
    if not isinstance(allowed, bool):
        _discard_license_answer(
            prompt, grok_client
        )  # else the bad answer repeats every run
        raise VerificationUnavailable(
            "license", "the answer has no boolean non_commercial_allowed"
        )
    allowed, why = _licence_decision(result)
    result = {**result, "reason": why or result.get("reason")}
    logger.info(
        f"   📋 License: {result.get('license', 'Unknown')} - {result.get('reason', 'Unknown')}"
    )
    if not allowed:
        logger.warning(f"   🚫 {domain}: license prohibits use (cached as the verdict)")
    observe_info(
        "openserp_maps", "licence_verdict", site=domain[:80], allowed=allowed,
        licence=str(result.get("license"))[:60], basis="site_licence_type",
    )  # fmt: skip
    return _verdict(allowed, result.get("license"), result.get("reason"), url)


def _license_from_page_links(
    url: str,
    base_url: str,
    page_timeout: int,
    headers: dict,
    fetch: Optional[Fetch] = None,
) -> tuple:
    """Try license page via links on the page. Returns (text, license_url) or ("", "").
    Raises ``VerificationUnavailable`` on a transient fetch failure."""
    fetch = fetch or _memo_fetch(page_timeout, headers)
    # a transient failure raises VerificationUnavailable: never "no license found"
    response = fetch(url)
    if response is not None:
        text, found_url = _find_license_link(
            response.text, base_url, page_timeout, headers, fetch
        )
        if text:
            return text, found_url
    return "", ""


class TermsUnreadable(Exception):
    """The terms page answered permanently (blocked host, 403/404): the terms cannot be read, so
    the licence is NOT known to be free. A rejection (never "public domain") that is not cached
    as the site's verdict and does not retry."""


def _license_from_footer(
    url: str, page_timeout: int, headers: dict, fetch: Optional[Fetch] = None
) -> tuple:
    """Check main page footer for license text. Returns (text, url), or ("", "") when the page
    answered but states no license. Raises ``VerificationUnavailable`` on a transient failure
    (timeout, 429, 5xx) and ``TermsUnreadable`` on a permanent one (blocked host, 4xx).
    """
    fetch = fetch or _memo_fetch(page_timeout, headers)
    response = fetch(url)
    if response is None:
        raise TermsUnreadable(url)
    text = _extract_footer_license(response.text)
    return (text, url) if text else ("", "")


def _find_license_text(url: str, page_timeout: int, headers: dict) -> tuple:
    """Try to find license text from a URL. Returns (text, license_url). Each URL is fetched
    once (one shared ``_memo_fetch``)."""
    base_url = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    fetch = _memo_fetch(page_timeout, headers)

    # Try license page via links on the page
    text, found_url = _license_from_page_links(
        url, base_url, page_timeout, headers, fetch
    )
    if text:
        return text, found_url

    # Try common paths
    text, found_url = _try_common_license_paths(base_url, page_timeout, headers, fetch)
    if text:
        return text, found_url or url

    # Check main page footer
    text, found_url = _license_from_footer(url, page_timeout, headers, fetch)
    if text:
        return text, found_url

    return "", url


_VERDICT_SOURCE = "license_verdict"  # search_cache source: one verdict per site
VERDICT_TTL_DAYS = 90


def _site_key(host: str) -> str:
    """The cache key of a site: its lower-case hostname without ``www.``."""
    host = host.strip().lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _verdict_key(url: str) -> Optional[str]:
    """The cache key of the site a candidate URL is on. On a shared-hosting domain the first two
    path segments are part of the key (``sites.google.com/site/<name>``, ``github.com/<user>/
    <repo>``: a different publisher may live under each); with no segment there is no safe key,
    so None: judged each time, never cached."""
    host = _site_key(urlparse(url).hostname or "")
    if not host or not _is_shared_host(host):
        return host or None
    segments = [s.lower() for s in urlparse(url).path.split("/") if s][:2]
    return "/".join([host, *segments]) if segments else None


def _cache_trouble(event: str, error: BaseException, note: str) -> None:
    from src.utils.grok_models import GrokUnreachable
    from src.utils.observe import observe_warn_counted

    if isinstance(error, GrokUnreachable):
        raise error  # a run stop is never swallowed
    observe_warn_counted(
        "openserp_maps", event, key=(type(error).__name__,), note=note,
        error=type(error).__name__,
    )  # fmt: skip


def _recheck_licence(verdict: dict) -> dict:
    """A cached "allowed" is held to the CURRENT licence table (the table may have tightened since
    it was stored, up to VERDICT_TTL_DAYS ago): a licence it no longer recognises is downgraded
    to not allowed, no Grok call. The owner-rule "no licence stated" verdict has no licence text
    to check and stands."""
    if not verdict["allowed"] or verdict["license"] == ASSUMED_PUBLIC_DOMAIN:
        return verdict
    if map_licence.classify(verdict["license"]) is not None:
        return verdict
    return _verdict(
        False,
        verdict["license"],
        _unrecognised(verdict["license"]) + " (cached verdict re-checked)",
        verdict["terms_url"],
        verdict["asked_at"],
    )


def _cached_verdict(site: str) -> Optional[dict]:
    """The site's cached verdict, or None (not judged yet, or the cache is unreadable: the
    site is judged again, which costs one Grok call, not a wrong answer)."""
    from src.utils import search_cache

    try:
        raw = search_cache.get_cached(_VERDICT_SOURCE, site)
        data = json.loads(raw) if raw and raw != "NOT_FOUND" else None
        if isinstance(data, dict) and isinstance(data.get("allowed"), bool):
            return _recheck_licence(_verdict(  # sanitised again: the cache may hold older, unscrubbed text
                data["allowed"], data.get("license"), data.get("reason"),
                data.get("terms_url"), str(data.get("asked_at") or "") or None,
            ))  # fmt: skip
    except Exception as e:  # noqa: BLE001 - judged again
        _cache_trouble(
            "verdict_cache_unreadable", e,
            "A cached licence verdict could not be read, so the site is judged again (one "
            "Grok call per candidate). Check the search cache table / cache/search_cache dir",
        )  # fmt: skip
    return None


def _store_verdict(site: str, verdict: dict) -> None:
    """Keep the site's verdict for VERDICT_TTL_DAYS, so it is judged once, not per candidate."""
    from src.utils import search_cache

    try:
        search_cache.cache_result(
            _VERDICT_SOURCE, site, json.dumps(verdict), positive_days=VERDICT_TTL_DAYS
        )
    except Exception as e:  # noqa: BLE001 - judged again next time
        _cache_trouble(
            "verdict_cache_not_kept", e,
            "A licence verdict could not be cached, so every candidate on this site is "
            "judged again (Grok cost). Check the search cache table / cache/search_cache dir",
        )  # fmt: skip


def _judge_site(
    url: str, grok_client: GrokClient, page_timeout: int
) -> tuple[dict, bool]:
    """Fetch and judge the site's terms: (verdict, keep). ``keep`` is False for a verdict that
    is not the site's answer (an unreadable terms page)."""
    domain = urlparse(url).netloc
    try:
        license_text, license_url = _find_license_text(
            url, page_timeout, {"User-Agent": USER_AGENT}
        )
    except TermsUnreadable:
        logger.info(f"   🚫 Terms not readable for {url}: treated as rejected")
        return _verdict(False, "Unknown", "terms page could not be read", url), False
    if not license_text or len(license_text) < 50:
        logger.info(f"   ✅ No license found for {domain} - assuming public domain")
        # owner rule: a terms page that loaded and states no licence is assumed public domain
        reason = "terms page states no licence (owner rule 2026-12-04)"
        return (
            _verdict(
                True,
                ASSUMED_PUBLIC_DOMAIN,
                reason,
                license_url or url,
            ),
            True,
        )
    return (
        _analyze_license_with_grok(
            domain, license_url or url, license_text, grok_client
        ),
        True,
    )


def _check_license_terms(
    url: str, grok_client: GrokClient, page_timeout: int = 10
) -> dict:
    """The site's verdict on non-commercial use of its images: ``{"allowed", "license", "reason",
    "terms_url", "asked_at"}``. A government host (config/government_domains.yaml) or a configured public-domain source
    (config/map_licences.yaml) is public domain without a Grok call; any other site is judged from the
    licence type its terms state, once (cached per site for VERDICT_TTL_DAYS), so a "not allowed" is the cached verdict, not
    a blacklist edit. Not allowed also when the terms page is permanently unreadable (not
    cached). Raises ``VerificationUnavailable`` when undecided (Grok error, transient fetch
    failure, answer without ``non_commercial_allowed``): never a rejection, never cached.
    """
    try:
        host = urlparse(url).hostname or ""
        gov = _government_match(host)
        if gov:
            logger.info(f"   ✅ Government host ({host}) - skipping license check")
            return _government_verdict(gov, url)
        pd_host = map_licence.is_public_domain_host(host)
        if pd_host:
            logger.info(
                f"   ✅ Public-domain source ({pd_host}) - skipping license check"
            )
            observe_info("openserp_maps", "licence_verdict", site=host[:80], allowed=True, basis="public-domain source")  # fmt: skip
            return _verdict(True, "Public Domain (known public-domain source)", f"{pd_host} is a configured public-domain source (config/map_licences.yaml)", url)  # fmt: skip
        site = _verdict_key(url)
        cached = _cached_verdict(site) if site else None
        if cached is not None:
            logger.info(f"   ♻️  Cached license verdict for {site}")
            return cached
        verdict, keep = _judge_site(url, grok_client, page_timeout)
        if keep and site:
            _store_verdict(site, verdict)
        return verdict
    except (BatchModeCollecting, VerificationUnavailable):
        raise  # queued for the batch / unknown: not an answer
    except Exception as e:
        raise VerificationUnavailable("license", f"{type(e).__name__}: {e}") from e


def search_with_openserp(
    place_name: str,
    date: Optional[str],
    limit: int = 50,
    openserp_url: str = "http://localhost:7001",
) -> Optional[List[Dict[str, Any]]]:
    """Search for maps using OpenSERP (real search engines).

    Returns: List of search results with url, title, description, engine; ``[]`` when the search
    answered with nothing; ``None`` when it FAILED (tool missing or erroring, timeout, bad output),
    which is not an answer: the caller must not mark the place searched (TODO gap 13).
    """
    try:
        # Build search query
        year = ""
        if date:
            year = date.split("-")[0]
        query = f'WWII map "{place_name}" {year}'.strip()

        # Log the search URL
        import urllib.parse

        encoded_query = urllib.parse.quote(query)
        base = openserp_client.current_url(openserp_url)
        search_url = f"{base}/mega/search?text={encoded_query}&engines=google,bing,duckduckgo&limit={limit}"
        logger.info(f"   OpenSERP URL: {search_url}")

        # Run Go search tool
        cmd = [
            "./tools/search_maps",
            "-place",
            place_name,
            "-limit",
            str(limit),
            "-openserp",
            base,  # the current address: a replaced task is followed (openserp_client)
        ]

        if date:
            cmd.extend(["-date", date])

        result = subprocess.run(  # nosec B603 B404
            cmd,
            capture_output=True,
            text=True,
            timeout=120,  # OpenSERP can take 40-60 seconds per search
        )

        if result.returncode != 0:
            return _search_failed(place_name, f"exit {result.returncode}")
        found = json.loads(result.stdout)
        if not isinstance(found, list):
            return _search_failed(place_name, "output is not a list")
        return found

    except subprocess.TimeoutExpired:
        return _search_failed(place_name, "timeout >120s")
    except FileNotFoundError:
        return _search_failed(place_name, "./tools/search_maps is not in this image")
    except Exception as e:  # pylint: disable=broad-exception-caught
        return _search_failed(place_name, type(e).__name__)


def _search_failed(place_name: str, reason: str) -> Optional[List[Dict[str, Any]]]:
    """Log a failed external map search (not an answer: the place stays unsearched)."""
    observe_warn(
        "openserp_maps",
        "search_failed",
        place=place_name[:80],
        reason=reason,
        note=(
            "the place is left unsearched and is tried again next run; if the tool is missing, "
            "build it (go build -o tools/search_maps tools/search_maps.go) and COPY it in the "
            "Dockerfile, or set external_maps.enabled: false"
        ),
    )
    return None


def _get_event_context(place_data: dict) -> tuple[str, Optional[str]]:
    """Extract event context and date from place data. Returns (event_context, date)."""
    event_mentions = place_data.get("event_mentions", [])
    event_context = "WWII operations"
    date = None

    if event_mentions:
        first_mention = event_mentions[0]
        event_name = first_mention.get("Event_Name", "")
        sub_event_name = first_mention.get("Sub_event_Name", "")
        if event_name and sub_event_name:
            event_context = f"{event_name} - {sub_event_name}"

    return event_context, date


def _check_duplicate_map(url: str, output_dir: Path) -> bool:
    """Check if map URL already exists in output. Returns True if duplicate."""
    existing = list(output_dir.glob("*.json"))
    for existing_file in existing:
        if existing_file.name in ("index.json", "duplicate_report.json"):
            continue
        try:
            with open(existing_file, encoding="utf-8") as f:
                existing_data = json.load(f)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue  # malformed/non-record file -> skip (don't drop the whole place)
        if existing_data.get("external_source_url") == url:
            return True
    return False


_MAP_IMAGE_EXTS = ("jpg", "jpeg", "png", "gif", "tif", "tiff")


def _download_map_image(
    url: str,
    map_id: str,
    image_storage_path: str,
    page_timeout: int,
    image_timeout: int,
    approved_image_url: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Download map image to storage. Returns (success, image_path).

    ``approved_image_url`` is the exact image the vision verifier approved — download THAT (not a
    re-extracted map_images[0], which could be a different/unverified image on the page). Only
    re-extract (and take the first) when no approved url is threaded (back-compat)."""
    try:
        from src.extraction.map_common import download_map_image

        storage_dir = Path(image_storage_path)
        storage_dir.mkdir(parents=True, exist_ok=True)

        if approved_image_url:
            img_url = approved_image_url
        else:
            from src.extraction.search_external_maps import _extract_map_images
            from src.utils.url_hygiene import safe_get

            headers = {"User-Agent": USER_AGENT}
            page_response = safe_get(url, timeout=page_timeout, headers=headers)
            if page_response is None or page_response.status_code != 200:
                logger.info(
                    "   ⚠ map page fetch yielded no content (blocked/non-200): %s", url
                )
                return False, None
            map_images = _extract_map_images(
                page_response.text, url, page_has_map_keyword=True
            )
            if not map_images:
                logger.info("   ⚠ no map images found on page: %s", url)
                return False, None
            img_url = map_images[0]["url"]

        # the one shared SSRF-safe, atomic download (map_common.download_map_image)
        saved, _ext = download_map_image(
            img_url, map_id, storage_dir, allowed_exts=_MAP_IMAGE_EXTS
        )
        if not saved:
            return False, None
        logger.info(f"   💾 Saved image: {Path(saved).name}")
        return True, saved

    except Exception as e:
        logger.warning(f"   ⚠️  Failed to download image: {e}")
        return False, None


def _create_map_record(
    map_id: str,
    result: dict,
    place_data: dict,
    place_name: str,
    date: Optional[str],
    image_path: Optional[str],
    event_id: Optional[str] = None,
    event_name: Optional[str] = None,
    sub_event_id: Optional[str] = None,
    sub_event_name: Optional[str] = None,
) -> dict:
    """Create map record dictionary."""
    # Detect file format from image path
    file_format = None
    if image_path:
        ext = Path(image_path).suffix.lstrip(".")
        if ext in ("jpg", "jpeg", "png", "tif", "tiff", "gif", "pdf"):
            file_format = "jpg" if ext == "jpeg" else ext

    return {
        **base_map_record(
            map_id=map_id,
            map_title=result["title"],
            description=result.get("description", ""),
            map_type=None,
            source_url=result.get("url"),
            local_path=f"output/external_maps/{map_id}.json",
            local_image_path=image_path,
            file_format=file_format,
            storage_backend="filesystem",
            event_id=event_id,
            event_name=event_name,
            sub_event_id=sub_event_id,
            sub_event_name=sub_event_name,
            place_name=place_name,
            place_id=None,
            date=date,
            date_id=None,
        ),
        **external_map_fields(
            external_source=(result.get("engine") or "unknown").title(),
            external_source_url=result["url"],
            archive_id=None,
            license_="Unknown",
            license_url=None,
            date_created=None,
            creator=None,
            found_via=f"OpenSERP {result['engine']} search",
            found_date=utc_today_iso(),
        ),
    }


_MAP_VISION_KIND = (
    "external_maps_verification"  # search_external_maps._verify_map_relevance
)


def _process_search_result(
    result: dict,
    place_name: str,
    place_data: dict,
    date: Optional[str],
    event_context: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    image_storage_path: Optional[str],
    output_dir: Path,
    downloaded_urls: set,
    event_id: Optional[str] = None,
    event_name: Optional[str] = None,
    sub_event_id: Optional[str] = None,
    sub_event_name: Optional[str] = None,
    trusted_hosts: Optional[Sequence[str]] = None,
) -> tuple[bool, int]:
    """Process a single search result. Returns (imported, skipped_count). D17: a find on a trusted
    host (Wikipedia / Wikimedia) is imported once Grok approves it; any other goes to a person
    (``map_finds.queue``) - and a find already queued is never judged by Grok again."""
    from src.extraction import map_finds

    url = result["url"]
    if url in downloaded_urls:
        logger.info(f"   ⏭  Already downloaded: {result['title'][:60]}...")
        return False, 1
    hosts = map_finds.DEFAULT_TRUSTED_HOSTS if trusted_hosts is None else trusted_hosts
    trusted = map_finds.is_trusted_host(url, hosts)
    if not trusted and not map_finds.can_queue(place_data, url):
        logger.info(f"   ⏭  Already in the review queue: {result['title'][:60]}...")
        return False, 1
    judged = _judge(result, place_name, date, event_context, grok_client, page_timeout, image_timeout, output_dir)  # fmt: skip
    if judged is None:
        return False, 0
    depicted, request_id, approved_image_url, verdict = judged
    draft = _create_map_record(
        new_ulid(), result, place_data, place_name, date, None,
        event_id, event_name, sub_event_id, sub_event_name,
    )  # fmt: skip
    _apply_license(draft, verdict)
    _apply_depicted(draft, depicted, grok_client, request_id, approved_image_url or url)
    downloaded_urls.add(url)
    if not (trusted and map_finds.is_trusted_host(approved_image_url or url, hosts)):
        _queue_for_a_person(place_data, url, draft, approved_image_url, trusted)
        return False, 0
    timeouts = (page_timeout, image_timeout)
    ok = _import_trusted(
        draft, approved_image_url, image_storage_path, timeouts, output_dir
    )
    return ok, 0


def _import_trusted(
    draft: dict,
    image_url: Optional[str],
    image_storage_path: Optional[str],
    timeouts: tuple,
    output_dir: Path,
) -> bool:
    """A trusted-host find Grok approved becomes its record now (D17: no person needed)."""
    from src.extraction import map_finds

    record = map_finds.finished(
        draft,
        map_finds.trust(map_finds.TRUSTED_HOST, map_finds.OPENSERP),
        image_url,
        image_storage_path,
        timeouts,
    )
    if record is None or not map_finds.write(output_dir, record):
        return False
    logger.info(f"   ✅ Imported (trusted host): {str(draft.get('map_title'))[:60]}")
    return True


def _queue_for_a_person(
    place_data: dict,
    url: str,
    draft: dict,
    image_url: Optional[str],
    trusted_page: bool,
) -> None:
    """D17: a person decides (a trusted page whose image is elsewhere, too). Raises
    ``find_queue.FindNotStored`` when it could not be stored (the place is searched again).
    """
    from src.extraction import map_finds

    if trusted_page and not map_finds.can_queue(place_data, url):
        return
    try:
        map_finds.queue(
            place_data, url, draft, map_finds.OPENSERP, image_url,
            map_finds.image_sha256(image_url),
        )  # fmt: skip
    except map_finds.Refused as e:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(  # not retried: a retry would spend Grok again on the same find
            "map_finds",
            "not_queued",
            key=(str(e),),
            note="a map Grok approved was not queued for review: its image could not be "
            "fetched to pin it; check the image host (or the image fetch) if this repeats",
            url=url[:120],
        )


def _judge(
    result: dict,
    place_name: str,
    date: Optional[str],
    event_context: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    output_dir: Path,
) -> Optional[tuple]:
    """Grok's validation of a web find (vision relevance, then the licence unless a government
    map); the free duplicate check runs first: (depicted, request_id, approved_image_url, licence verdict or
    None), or None (refused).
    """
    url = result["url"]
    if output_dir is not None and _check_duplicate_map(
        url, output_dir
    ):  # free: before any paid vision / licence call
        logger.info("   ⚠  Already imported")
        return None
    logger.info(f"   🔍 Verifying: {result['title'][:60]}...")
    is_relevant, is_government_map, approved_image_url, depicted, request_id = (
        _verify_map_relevance(
            map_url=url,
            map_title=result["title"],
            map_description=result.get("description", ""),
            place_name=place_name,
            date=date,
            event_context=event_context,
            grok_client=grok_client,
            page_timeout=page_timeout,
            image_timeout=image_timeout,
        )
    )
    if not is_relevant:
        logger.info("   ⚠  Rejected by verification")
        return None
    verdict = None  # a government map (Grok vision) is not licence-checked: licence stays Unknown
    if not is_government_map:
        verdict = _check_license_terms(
            url=url, grok_client=grok_client, page_timeout=page_timeout
        )
        if not verdict["allowed"]:
            logger.info("   ⚠  Rejected by license check")
            return None
    return depicted, request_id, approved_image_url, verdict


def _apply_license(record: dict, verdict: Optional[dict]) -> None:
    """Grok's licence answer for the site, kept on the record (licence type, the terms page it
    read, the reason and when it was asked); no verdict leaves the licence Unknown."""
    if not verdict:
        return
    verdict = _verdict(  # one sanitising path for everything written to a record
        bool(verdict.get("allowed")), verdict.get("license"), verdict.get("reason"),
        verdict.get("terms_url"), verdict.get("asked_at"),
    )  # fmt: skip
    record["license"] = verdict.get("license") or "Unknown"
    record["license_url"] = verdict.get("terms_url")
    record["license_reason"] = verdict.get("reason")
    record["license_checked_at"] = verdict.get("asked_at")


def _apply_depicted(
    record: dict,
    depicted: Any,
    grok_client: GrokClient,
    request_id: Any,
    image_url: str,
) -> None:
    """What the map shows (the vision answer that approved it), kept on the record with provenance
    (owner 2026-11-17: no longer recycled as a prose source)."""
    from src.extraction import map_depicted

    map_depicted.apply(
        record,
        depicted,
        map_depicted.provenance(
            map_depicted.verdict_for({"is_relevant": True, "depicted": depicted}),
            kind=_MAP_VISION_KIND,
            model=map_depicted.model_for(grok_client, _MAP_VISION_KIND),
            request_id=request_id,  # the approving vision request's id (provenance)
            image_url=image_url,
            found_in="openserp",
        ),
    )


def _is_map_derived_only(event_mentions: Any) -> bool:
    """True iff a place's provenance is ENTIRELY map-derived (every event_mention's book is
    'map-*'). Such places must not seed new map searches (map-as-source loop guard). A place with
    any prose source (or no mentions) returns False and searches normally."""
    ems = event_mentions or []
    books = [m.get("book") for m in ems if isinstance(m, dict)]
    return bool(books) and all(
        isinstance(b, str) and b.startswith("map-") for b in books
    )


def _event_fields(place_data: dict) -> tuple:
    """First event_mention's (context, date, EventID, Event_Name, Sub_eventID, Sub_event_Name)."""
    ems = place_data.get("event_mentions", []) or []
    if not ems:
        return "WWII operations", None, None, None, None, None
    first = ems[0]
    en = first.get("Event_Name", "")
    sn = first.get("Sub_event_Name", "")
    ctx = f"{en} - {sn}" if en and sn else "WWII operations"
    return (
        ctx,
        None,
        first.get("EventID"),
        en,
        first.get("Sub_eventID"),
        sn,
    )


def _unverified(url: str, err: VerificationUnavailable) -> None:
    """A candidate's verdict is UNKNOWN (an error, not a rejection): an actionable alert; the
    candidate is skipped and its place is left unmarked so the next run asks again."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "openserp_maps",
        "verification_unavailable",
        key=(err.stage, err.reason[:60]),
        note="Grok (vision/license) or a terms page did not answer, so a map was skipped "
        "UNJUDGED (not rejected) and its place will be searched again next run; check "
        "https://status.x.ai, the Grok key/credit and the map host if this repeats",
        stage=err.stage,
        reason=err.reason[:120],
        url=url[:120],
    )


_REQUIRED_RESULT_STR_FIELDS = ("url", "title")


def _result_shape_problem(result: Any) -> Optional[str]:
    """Why a search result cannot be processed (None when its shape is fine): a dict whose
    url/title are non-empty strings. Checked up front so a real code bug raised while
    processing a well-formed result is never swallowed as "malformed"."""
    if not isinstance(result, dict):
        return f"not_a_dict:{type(result).__name__}"
    for field in _REQUIRED_RESULT_STR_FIELDS:
        value = result.get(field)
        if not isinstance(value, str) or not value.strip():
            return f"bad_{field}"
    for field in ("description", "engine"):  # optional, but a str when present
        value = result.get(field)
        if value is not None and not isinstance(value, str):
            return f"bad_{field}"
    return None


def _process_results(
    results: list,
    place_name: str,
    place_data: dict,
    date: Optional[str],
    event_context: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    image_storage_path: Optional[str],
    output_dir: Path,
    downloaded_urls: set,
    event_ids: tuple,
    trusted_hosts: Optional[Sequence[str]],
) -> tuple:
    """Judge a place's search results: (imported, skipped_downloaded, leave_unmarked) - unmarked
    when a find a person must see could not be stored or any verdict was unknown."""
    from src.utils.find_queue import FindNotStored

    imported = skipped_downloaded = 0
    unverified = False
    for result in results:
        problem = _result_shape_problem(result)
        if problem:
            # skipped and counted (by reason, not per result): one malformed result must not
            # abort the place, whose retry would repeat the paid verification before it
            observe_warn_counted(
                "openserp_maps",
                "malformed_result",
                key=(problem,),
                note="a search result had the wrong shape and was skipped; if this repeats, "
                "check the OpenSERP engine output for this place",
                place=place_name[:80],
                reason=problem,
            )
            continue
        try:
            event_id, event_name, sub_event_id, sub_event_name = event_ids
            was_imported, skipped = _process_search_result(
                result,
                place_name,
                place_data,
                date,
                event_context,
                grok_client,
                page_timeout,
                image_timeout,
                image_storage_path,
                output_dir,
                downloaded_urls,
                event_id=event_id,
                event_name=event_name,
                sub_event_id=sub_event_id,
                sub_event_name=sub_event_name,
                trusted_hosts=trusted_hosts,
            )
        except FindNotStored:
            return imported, skipped_downloaded, True
        except VerificationUnavailable as e:
            _unverified(result.get("url", ""), e)
            unverified = True
            continue
        imported += 1 if was_imported else 0
        skipped_downloaded += skipped
    return imported, skipped_downloaded, unverified


def _process_place_file(
    place_file: Path,
    idx: int,
    total: int,
    history,
    skip_searched: bool,
    search_limit: int,
    openserp_url: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    image_storage_path: Optional[str],
    output_dir: Path,
    downloaded_urls: set,
    trusted_hosts: Optional[Sequence[str]] = None,
) -> tuple:
    """Process a single place file for map search. Returns (imported, skipped_searched, skipped_downloaded)."""
    with open(place_file, encoding="utf-8") as f:
        place_data = json.load(f)

    place_name = place_data.get("current_name", "")
    if not place_name:
        return 0, 0, 0

    # LOOP GUARD (map-as-source): a place whose provenance is ONLY a map source must NOT seed new
    # map searches (else map -> place -> map -> ... recursion). Prose-sourced places search normally.
    if _is_map_derived_only(place_data.get("event_mentions")):
        observe_info(
            "map_source",
            "search_skipped",
            place=place_name,
            reason="map_derived_only",
            note="loop guard: a map-derived place does not seed new map searches",
        )
        return 0, 1, 0

    if skip_searched and history.has_searched(place_name):
        logger.info(f"[{idx}/{total}] {place_name} - ⏭️  Previously searched")
        return 0, 1, 0

    logger.info(f"[{idx}/{total}] {place_name}")

    event_context, date, event_id, event_name, sub_event_id, sub_event_name = (
        _event_fields(place_data)
    )

    results = search_with_openserp(
        place_name, date, limit=search_limit, openserp_url=openserp_url
    )

    if results is None:
        return (
            0,
            0,
            0,
        )  # the search failed (said by _search_failed): not an answer, not marked
    if not results:
        logger.info("   ⚠ No results from OpenSERP")
        history.mark_searched(place_name)  # an answer: nothing found
        return 0, 0, 0

    logger.info(f"   ✓ Found {len(results)} potential map(s) from OpenSERP")

    imported, skipped_downloaded, unmarked = _process_results(
        results,
        place_name,
        place_data,
        date,
        event_context,
        grok_client,
        page_timeout,
        image_timeout,
        image_storage_path,
        output_dir,
        downloaded_urls,
        (event_id, event_name, sub_event_id, sub_event_name),
        trusted_hosts,
    )
    if unmarked:
        # a find a person must see could not be stored, or a verdict was unknown (Grok / terms
        # page down): the place is searched again next run (said by find_queue / _unverified)
        return imported, 0, skipped_downloaded

    # marked only now (task 1.2f): a run killed while processing the results searches again
    history.mark_searched(place_name)
    return imported, 0, skipped_downloaded


def import_openserp_maps(
    places_dir: Path,
    output_dir: Path,
    grok_client: GrokClient,
    max_places: Optional[int] = None,
    search_limit: int = 50,
    openserp_url: str = "http://localhost:7001",
    page_timeout: int = 10,
    image_timeout: int = 30,
    image_storage_path: Optional[str] = None,
    skip_searched: bool = True,
    trusted_hosts: Optional[Sequence[str]] = None,
) -> int:
    """Search for maps using OpenSERP: a find Grok approves on a trusted host (Wikipedia /
    Wikimedia) is imported; any other goes to a person first (D17, ``map_finds``).

    Args:
        places_dir: Directory containing place JSON files
        output_dir: Directory to save imported maps
        grok_client: Grok API client for verification
        max_places: Maximum number of places to search (None for all)
        search_limit: Maximum results per search
        openserp_url: OpenSERP service URL
        page_timeout: Timeout for page downloads (seconds)
        image_timeout: Timeout for image downloads (seconds)
        image_storage_path: Path to store downloaded images (if enabled)
        skip_searched: Skip places that have been searched before

    Returns: Number of maps imported
    """
    from src.extraction.search_history import SearchHistory

    output_dir.mkdir(parents=True, exist_ok=True)

    # Initialize search history
    history = SearchHistory()
    downloaded_urls = history.get_downloaded_urls(output_dir)

    if skip_searched:
        logger.info(
            f"Search history: {len(history.searched_places)} places previously searched"
        )
    if downloaded_urls:
        logger.info(
            f"Found {len(downloaded_urls)} previously downloaded URLs (will skip)"
        )

    # Get all places
    place_files = sorted(places_dir.glob("*.json"))
    total_places = len(place_files)

    if max_places:
        place_files = place_files[:max_places]
        logger.info(
            f"Searching maps for {len(place_files)} of {total_places} places via OpenSERP (limited for testing)..."
        )
    else:
        logger.info(f"Searching maps for {len(place_files)} places via OpenSERP...")

    imported = 0
    skipped_searched = 0
    skipped_downloaded = 0
    pending = Pending()

    for idx, place_file in enumerate(place_files, 1):
        try:
            result_imported, result_skipped_s, result_skipped_d = _process_place_file(
                place_file,
                idx,
                len(place_files),
                history,
                skip_searched,
                search_limit,
                openserp_url,
                grok_client,
                page_timeout,
                image_timeout,
                image_storage_path,
                output_dir,
                downloaded_urls,
                trusted_hosts,
            )
            imported += result_imported
            skipped_searched += result_skipped_s
            skipped_downloaded += result_skipped_d
        except BatchModeCollecting as e:
            pending.note(
                e
            )  # queued for the batch: the next place's requests are queued too
            continue
        except Exception as e:
            logger.warning(f"Error processing {place_file.name}: {e}")
            continue

    # Summary
    if skipped_searched > 0:
        logger.info(f"\n⏭️  Skipped {skipped_searched} previously searched place(s)")
    if skipped_downloaded > 0:
        logger.info(f"⏭️  Skipped {skipped_downloaded} previously downloaded URL(s)")

    pending.raise_if_queued()  # batch rounds: the step is pending, the next pass has the answers
    return imported
