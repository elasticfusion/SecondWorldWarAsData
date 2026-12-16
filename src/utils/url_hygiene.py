"""Clean-URL hygiene: validate + normalize a URL before it is fetched, Grok-evaluated,
or stored as a URL-registry key (URL_SOURCED_ENRICHMENT_DESIGN.md).

A URL entering the registry becomes (a) a fetch target, (b) a DynamoDB key component,
and (c) provenance written onto a record. So it must be CLEAN before any of that:

  * well-formed http/https with a real host,
  * SSRF-safe — reject localhost / loopback / private + link-local ranges / the cloud
    metadata IP / non-http schemes (javascript:, data:, file:, ...),
  * normalized — lowercase scheme+host, drop default ports, strip the fragment and
    common tracking params — so the same resource dedups to ONE registry key.

Pure functions, no I/O, fail-closed (invalid -> None / False).
"""

from __future__ import annotations

import ipaddress
import logging
import re
import unicodedata
from typing import NamedTuple, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from src.utils.http_pool import BROWSER_USER_AGENT
from src.utils.observe import observe
from src.utils.text_controls import (  # noqa: F401 - re-exported public names
    INVISIBLE,
    LINE_CONTROLS,
    REDACTED,
    SECRET_PARAMS,
    SECRET_PREFIXES,
    is_secret_param,
    scrub,
)

logger = logging.getLogger(__name__)

_ALLOWED_SCHEMES = ("http", "https")

# Query params that are TRACKING / SESSION noise, never resource identity: they are dropped from
# the identity (clean_url). EVERY other query param is kept, because the document often lives in
# the query (viewtopic.php?t=1 vs ?t=2, NARA ?naid=, viewers ?page=) and dropping it would merge
# distinct sources into one registry key / dedup identity / fetched page. Matched case-insensitively
# by exact name, plus the ``utm_`` prefix. To stop one more tracker from splitting identities, add
# its name here.
_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "yclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "sid",
        "sessionid",
        "phpsessid",
        "jsessionid",
        "ref",
        "ref_src",
        "_ga",
        # cache busters: a random/timestamp value that changes every request and names nothing.
        # Deliberately NOT "ts" / "t" / "v": those can be a content id (viewtopic.php?t=1).
        "cb",
        "_",
    }
)
_TRACKING_PREFIXES = ("utm_",)

# Query params that carry a CREDENTIAL (login token, signed-URL signature, session). They are
# never part of a URL's identity (a registry key / DynamoDB item / log line must not hold a
# secret, and a rotating token would split one page into many identities), their values are
# redacted in every log line (``redact_url``), and a URL carrying one is never sent to a third
# party (``has_secret_params``: no Wayback lookup). The live fetch still uses the original URL.
# The rule lives in text_controls (a leaf both url_hygiene and observe can import).
_SECRET_PARAMS = SECRET_PARAMS
_SECRET_PREFIXES = SECRET_PREFIXES
_REDACTED = REDACTED

_MAX_URL_LEN = 2048


def _host_is_safe(host: str) -> bool:
    """Reject SSRF-risky hosts: localhost, the cloud metadata IP, and any private/
    loopback/link-local/reserved IP — INCLUDING non-canonical encodings (decimal
    2130706433, hex 0x7f000001, octal 0177.0.0.1, short-form 127.1, trailing-dot
    169.254.169.254.) that `ipaddress` refuses to parse but the socket layer still
    resolves to loopback/metadata. A genuine multi-label DNS hostname is allowed.

    CAVEAT: this validates the host STRING only. A DNS name that passes here can still
    RESOLVE to a private IP (DNS rebinding). The fetch layer MUST additionally resolve
    the host and re-check every returned address (and re-validate each redirect hop)
    before connecting — clean_url alone does not make a URL fetch-safe."""
    if not host:
        return False
    # Normalize UNICODE homographs BEFORE classification: NFKC collapses ideographic dots (。 U+3002)
    # and fullwidth digits (１２７) to ASCII, and IDNA maps a unicode label to its ASCII form — so a
    # host like '127。0。0。1' / '１２７.0.0.1' (which getaddrinfo resolves to 127.0.0.1) is caught by
    # the numeric detection below instead of passing as a DNS name. A legitimate IDN (münchen.de)
    # still passes via its punycode/decoded ASCII. Fail-safe: on an IDNA error keep the NFKC form.
    host = unicodedata.normalize("NFKC", host)
    try:
        host = host.encode("idna").decode("ascii")
    except (
        Exception
    ):  # noqa: BLE001 - not IDNA-encodable (e.g. an IP literal) -> use NFKC form
        pass
    host = host.lower().strip("[]").rstrip(".")  # strip IPv6 brackets + trailing dot
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return False
    if host == "169.254.169.254":  # cloud instance metadata
        return False
    # Canonical IP literal?
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    # Non-canonical numeric host (decimal/hex/dotted-hex/mixed-radix/octal/short-form) that
    # ipaddress rejects but the socket layer still resolves to loopback/metadata.
    if ip is None:
        ip = _coerce_numeric_host(host)
        if ip is False:  # looked numeric but uncoercible -> reject (never a DNS name)
            return False
    if ip is not None:
        return ip_is_safe(ip)
    return True  # a DNS hostname (has alphabetic chars) — allowed (see CAVEAT)


# A numeric host LABEL: a 0x-hex literal, OR all digits (decimal; a leading-zero form like '0177'
# is read as OCTAL by inet_aton). A label with any other alpha char is a real DNS name.
_NUM_HOST_LABEL = re.compile(r"^(0[xX][0-9a-fA-F]+|[0-9]+)$")


def _coerce_numeric_host(host: str):
    """If ``host`` is a would-be numeric IPv4 in ANY non-canonical encoding (hex 0x7f000001, dotted-
    hex 0x7f.0x0.0x0.0x1, mixed-radix 127.0.0.0x1, decimal 2130706433, octal 0177.0.0.1, short-form
    127.1), return its ipaddress object; return None if it's a genuine DNS name (has a non-numeric
    label); return False if it LOOKS numeric but can't be coerced (reject — never a DNS name).
    """
    import socket

    labels = host.split(".")
    if not (labels and all(_NUM_HOST_LABEL.match(lbl) for lbl in labels)):
        return None  # a real DNS name
    try:
        return ipaddress.ip_address(socket.inet_aton(host))
    except (OSError, ValueError):
        try:  # inet_aton rejects a single bare 0x… ; try a plain int coerce
            return ipaddress.ip_address(int(host, 0) & 0xFFFFFFFF)
        except (OSError, ValueError):
            return False


def ip_is_safe(ip) -> bool:
    """True iff ``ip`` (an ipaddress object or string) is a PUBLIC address — not
    private/loopback/link-local/reserved/multicast/unspecified/metadata. Shared by the
    host-string check and the fetcher's resolved-IP (DNS-rebinding) check."""
    try:
        if not isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            ip = ipaddress.ip_address(str(ip))
    except ValueError:
        return False
    if str(ip) == "169.254.169.254":  # cloud metadata (also caught by link_local)
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


HOST_OK, HOST_BLOCKED, HOST_TRANSIENT = "ok", "blocked", "transient"


def resolve_host(host: str):
    """``(ips, verdict)`` for ``host``: resolve it and require EVERY address to be public.
    verdict ``ok`` (ips = the vetted list), ``blocked`` (resolves to a non-public address, or to
    nothing, or a host name that cannot be encoded (UnicodeError/ValueError): a permanent answer)
    or ``transient`` (DNS failed in a way that may pass later: EAI_AGAIN or another OSError). ips is None unless ``ok``.
    """
    import socket

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        return None, (HOST_TRANSIENT if e.errno == socket.EAI_AGAIN else HOST_BLOCKED)
    except ValueError:
        # UnicodeError (an over-long / malformed IDNA label) is a ValueError: the same host fails
        # the same way every time, so it is refused (a permanent answer), never retried forever
        return None, HOST_BLOCKED
    except Exception:  # noqa: BLE001 - OSError and anything unforeseen: may pass later
        return None, HOST_TRANSIENT
    ips = []
    for info in infos:
        addr = str(info[4][0])
        ip = addr.split("%", 1)[0]  # strip IPv6 zone id
        if not ip_is_safe(ip):
            return None, HOST_BLOCKED
        ips.append(ip)
    return (ips, HOST_OK) if ips else (None, HOST_BLOCKED)


def resolved_host_is_safe(host: str):
    """DNS-rebinding defense (the FETCHER's responsibility per clean_url's caveat):
    resolve ``host`` and require EVERY resolved address to be public (ip_is_safe).
    Returns the list of resolved IP strings if ALL are safe, else None (unsafe or
    unresolvable). The caller should PIN the connection to one of these vetted IPs so a
    rebind between check and connect cannot slip through. ``resolve_host`` says WHY."""
    return resolve_host(host)[0]


def _vet_fetch_target(url: str):
    """``(target, host, ips, verdict)``: THE pre-request check, shared by ``fetch_refusal`` and
    ``safe_get`` so they cannot diverge. ``target`` is the URL to request (``validated_fetch_url``:
    as given, minus the fragment), ``host`` its lowercased host, ``ips`` the vetted public
    addresses; ``verdict`` is ``ok`` / ``blocked`` / ``transient`` (``resolve_host``). A URL that
    fails the scheme/host/credential rules is ``blocked`` with ``target`` None."""
    target = validated_fetch_url(url)
    if not target:
        return None, "", None, HOST_BLOCKED
    host = (urlparse(target).hostname or "").lower()
    ips, verdict = resolve_host(host)
    return target, host, ips, verdict


def fetch_refusal(url: str) -> str:
    """Why ``safe_get(url)`` would refuse ``url`` before any request: ``blocked`` (bad
    scheme/host/credentials, or a host that is or resolves to a non-public address: a permanent
    answer), ``transient`` (DNS to be asked again later) or ``ok``. ``safe_get`` runs this very
    check (``_vet_fetch_target``), so the two agree by construction."""
    return _vet_fetch_target(url)[3]


def http_url_or_none(url: object) -> Optional[str]:
    """``url`` (stripped) when it is a string with an http/https scheme, else None.

    Scheme filter only, NOT ``clean_url``: it does not normalise, vet the host or drop params. For
    a URL a source document supplied that is stored as provenance and shown downstream (a
    ``javascript:`` / ``data:`` / ``file:`` URL injected by a crafted document must never reach a
    page or an export). A URL that is FETCHED goes through ``validated_fetch_url``."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    return url if url.lower().startswith(("http://", "https://")) else None


def is_clean_url(url: str) -> bool:
    """True iff ``url`` is a well-formed, SSRF-safe http/https URL. Does NOT normalize."""
    return clean_url(url) is not None


# LINE_CONTROLS / INVISIBLE / scrub: one definition in src.utils.text_controls (re-exported here).
# what a URL may never contain (rejected, not repaired)
_URL_CONTROL = re.compile(LINE_CONTROLS.pattern[:-1] + INVISIBLE.pattern[1:])


def has_url_junk(raw: str) -> bool:
    """A link target that is malformed: a control character (line break, NUL, ESC) or whitespace
    inside it. Such a target is rejected, never repaired, so a hostile or broken link cannot be
    reshaped into a different URL."""
    return bool(_URL_CONTROL.search(raw) or re.search(r"\s", raw))


def _prevalidate_url_string(url):
    """clean_url's STRING-level guards (fail-closed, in order): non-str/empty, over-length.
    Returns the stripped URL string, or None to reject."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if not url or len(url) > _MAX_URL_LEN or _URL_CONTROL.search(url):
        return (
            None  # a control character (newline, NUL, ESC) is never part of a clean URL
        )
    return url


def _parse_and_validate_url(url):
    """Parse + run clean_url's reject guards in order; return ``(scheme, parsed)`` or None.
    Preserves EXACTLY clean_url's fail-closed sequence: non-str/empty, over-length, parse
    failure (a port that is not a number included), disallowed scheme, missing netloc/hostname, unsafe host, credentials-in-URL.
    """
    url = _prevalidate_url_string(url)
    if url is None:
        return None
    try:
        p = urlparse(url)
        p.port  # noqa: B018 - a port that is not a number (or out of range) raises here
    except Exception:  # noqa: BLE001 - any parse failure -> not clean
        return None

    scheme = (p.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        return None
    if not p.netloc or not p.hostname:
        return None
    if not _host_is_safe(p.hostname):
        return None
    # Reject credentials-in-URL (an anti-pattern + a dedup hazard) BEFORE rebuilding netloc.
    if p.username or p.password:
        return None
    return scheme, p


def clean_url(url: str) -> Optional[str]:
    """Validate + NORMALIZE a URL. Returns the canonical form, or None if the URL is
    malformed, uses a disallowed scheme, targets an unsafe host, or is over-long.

    Normalization: lowercase scheme+host, drop a default port (80/443), strip the
    fragment, drop TRACKING and CREDENTIAL query params (``_TRACKING_PARAMS``, ``utm_*``,
    ``_SECRET_PARAMS``, ``x-amz-*``) and keep every
    other param, sorted so their order does not matter. This is the IDENTITY of a URL (registry
    key, dedup key): do NOT fetch it, fetch ``validated_fetch_url``. Path case preserved.
    """
    validated = _parse_and_validate_url(url)
    if validated is None:
        return None
    scheme, p = validated

    netloc = _normalize_netloc(scheme, p)
    query = _filter_identity_query(p.query)
    path = p.path or "/"
    # Drop RFC-3986 path params (the ';' segment, e.g. ';jsessionid=') — session tracking lives
    # there and would otherwise leak into the dedup key. Fragment dropped.
    return urlunparse((scheme, netloc, path, "", query, ""))


def _normalize_netloc(scheme: str, p) -> str:
    """Lowercase host + drop a default port (80/443). Caller has already rejected userinfo."""
    host = p.hostname.lower()
    if p.port and not (
        (scheme == "http" and p.port == 80) or (scheme == "https" and p.port == 443)
    ):
        return f"{host}:{p.port}"
    return host


def _is_tracking_param(name: str) -> bool:
    n = name.lower()
    return n in _TRACKING_PARAMS or n.startswith(_TRACKING_PREFIXES)


def _is_secret_param(name: str) -> bool:
    return is_secret_param(name)


def has_secret_params(url: str) -> bool:
    """True if ``url``'s query carries a credential-like param (see ``_SECRET_PARAMS``)."""
    try:
        query = urlparse(str(url)).query
    except ValueError:
        return False
    return any(_is_secret_param(k) for k, _ in parse_qsl(query, keep_blank_values=True))


def redact_url(url) -> str:
    """``url`` safe for a log line / provenance row: the value of every credential-like query
    param becomes ``REDACTED``. Never raises; a URL that will not parse is cut to 120 chars.
    """
    text = str(url)
    try:
        parts = urlparse(text)
        if not parts.query or not has_secret_params(text):
            return text
        pairs = [
            (k, _REDACTED if _is_secret_param(k) else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        return urlunparse(parts._replace(query=urlencode(pairs)))
    except ValueError:
        return text[:120]


def _filter_identity_query(raw_query: str) -> str:
    """Drop tracking/session params (``_is_tracking_param``) and credential params
    (``_is_secret_param``) and keep the rest, sorted by
    (name, value) for a stable key: ``?t=1`` and ``?t=2`` stay distinct, ``?b=2&a=1`` equals
    ``?a=1&b=2``. Names are lowercased (as before) so case variants share a key."""
    return urlencode(
        sorted(
            (k.lower(), v)
            for k, v in parse_qsl(raw_query, keep_blank_values=True)
            if not (_is_tracking_param(k) or _is_secret_param(k))
        )
    )


def validated_fetch_url(url: str) -> Optional[str]:
    """The URL to actually REQUEST: ``url`` exactly as given (query, path params and all: a
    server may need a session id or a tracking-looking param) minus the fragment, once it passes
    every ``clean_url`` safety rule (scheme, host string, credentials, control chars, length).
    None if refused. ``clean_url`` is the identity for keys; this is the address to fetch.
    """
    validated = _parse_and_validate_url(url)
    if validated is None:
        return None
    return urlunparse(validated[1]._replace(fragment=""))


# --- SSRF-safe FETCH layer -------------------------------------------------------
# clean_url / resolved_host_is_safe are PURE validators (no I/O). The functions below
# are the fetch layer that the caveat in _host_is_safe demands: they clean the URL,
# re-resolve the host and reject non-public IPs (DNS-rebinding), and REFUSE redirects
# (a redirect can bounce a clean host to 169.254.169.254 / an internal address). Every
# untrusted-URL GET in the pipeline MUST route through here (or images.fetch_image_bytes
# for image bytes) rather than calling requests.get directly.

_SAFE_FETCH_TIMEOUT = 30
_SAFE_FETCH_UA = BROWSER_USER_AGENT
_SAFE_FETCH_MAX_BYTES = 10 * 1024 * 1024  # 10MB cap on a fetched page/body


PINNED_TRIES = 3  # one shared retry policy for every pinned fetch (task 1.2f)
PINNED_RETRY_STATUSES = (429, 502, 503, 504)
PINNED_MAX_WAIT_S = 30.0
PINNED_FAST_FAIL_S = 10.0  # a network error is retried only if it failed this fast


def _retry_wait(resp, attempt: int) -> float:
    """Seconds before the next try: the server's Retry-After (seconds form) if it gives one,
    else 2 s, 4 s; capped so one page never holds a step for long."""
    # `is not None`: a requests.Response is falsy for every error status (bool() = .ok)
    raw = (
        (getattr(resp, "headers", None) or {}).get("Retry-After")
        if resp is not None
        else None
    )
    try:
        wait = float(raw) if raw is not None else 2.0 * (attempt + 1)
    except (TypeError, ValueError):
        wait = 2.0 * (attempt + 1)
    return max(0.0, min(wait, PINNED_MAX_WAIT_S))


def _pinned_get(cleaned_url, host, vetted_ips, *, timeout, headers):
    """``_pinned_get_once`` with the shared retry policy (task 1.2f): a 429/502/503/504 answer,
    or a network error that failed fast (refused, reset: under PINNED_FAST_FAIL_S on every
    vetted IP), is retried up to PINNED_TRIES times with Retry-After / 2 s, 4 s waits. A stall
    (the caller's timeout used up) and a TLS failure are not retried, so a hostile or dead host
    costs one try. The last answer (or error) goes to the caller, which decides what an outage
    means for its record (src/utils/service_outage). Callers must not add their own retry loop
    on top (DRY); a caller with its own fallback (url_fetch -> Wayback) uses _pinned_get_once.
    """
    import time

    import requests

    resp = None
    for attempt in range(PINNED_TRIES):
        last = attempt == PINNED_TRIES - 1
        started = time.monotonic()
        try:
            resp = _pinned_get_once(
                cleaned_url, host, vetted_ips, timeout=timeout, headers=headers
            )
        except (requests.ConnectionError, requests.Timeout) as e:
            slow = time.monotonic() - started >= PINNED_FAST_FAIL_S
            if last or slow or isinstance(e, requests.exceptions.SSLError):
                raise
            resp = None
        else:
            if resp.status_code not in PINNED_RETRY_STATUSES or last:
                return resp
            resp.close()  # streamed: free the connection before the retry
        wait = _retry_wait(resp, attempt)
        observe(
            "fetch",
            "retry",
            status="ok",
            http_status=getattr(resp, "status_code", "none"),
            host=host,
            attempt=(attempt + 1),
            wait_s=round(wait, 0),
        )
        time.sleep(wait)
    raise AssertionError("unreachable")  # the last try returns or raises


def _pinned_get_once(cleaned_url, host, vetted_ips, *, timeout, headers):
    """SSRF-safe GET that PINS the TCP connection to a VETTED resolved IP, closing the DNS-rebinding
    TOCTOU: ``resolved_host_is_safe`` vetted the IPs, but a plain ``requests.get(hostname_url)``
    re-resolves at connect time, so a short-TTL attacker name could answer public on the check and
    loopback/metadata on the connect. We instead connect to one of the already-vetted IPs while
    keeping the ``Host`` header (and, for https, the TLS SNI + cert hostname) = the original host.

    Always allow_redirects=False (a redirect re-opens SSRF) and streamed (caller caps the body).
    Tries each vetted IP in turn (all are public/safe) so a single unreachable address (e.g. an
    unroutable IPv6 first record) doesn't fail the fetch the way a hard first-IP pin would.
    """
    import ipaddress

    import requests
    from requests.adapters import HTTPAdapter

    from src.utils import link_safety

    # every pinned GET - each redirect hop included - is refused for a known-malicious URL
    # checked on the identity URL: credential params (token, X-Amz-*) are never sent to Google
    if link_safety.is_flagged(
        clean_url(cleaned_url) or cleaned_url, seen_in=f"fetch ({host[:60]})"
    ):
        raise link_safety.LinkFlagged("possibly malicious (Google Safe Browsing)")
    scheme = urlparse(cleaned_url).scheme
    parts = urlparse(cleaned_url)
    port = parts.port
    req_headers = dict(headers or {})
    req_headers["Host"] = parts.netloc  # preserve vhost routing + logging

    class _PinnedHTTPSAdapter(HTTPAdapter):
        """Open the pool against the vetted IP but keep TLS SNI + cert check against ``host``."""

        def init_poolmanager(self, *a, **kw):
            kw["server_hostname"] = host  # TLS SNI + cert hostname = original host
            kw["assert_hostname"] = host
            return super().init_poolmanager(*a, **kw)

    def _attempt(ip):
        is_v6 = ":" in ip and isinstance(
            ipaddress.ip_address(ip), ipaddress.IPv6Address
        )
        ip_hostpart = f"[{ip}]" if is_v6 else ip
        netloc_ip = f"{ip_hostpart}:{port}" if port else ip_hostpart
        ip_url = parts._replace(netloc=netloc_ip).geturl()
        sess = requests.Session()
        if scheme == "https":
            sess.mount("https://", _PinnedHTTPSAdapter())
        try:
            return sess.get(
                ip_url,
                timeout=timeout,
                headers=req_headers,
                allow_redirects=False,
                stream=True,
            )
        finally:
            sess.close()

    last_exc = None
    for ip in vetted_ips:
        try:
            resp = _attempt(ip)
            _record_pinned_fetch(cleaned_url, getattr(resp, "status_code", None), None)
            return resp
        except Exception as exc:  # noqa: BLE001 - try the next vetted IP
            last_exc = exc
    _record_pinned_fetch(cleaned_url, None, last_exc)
    raise last_exc if last_exc else RuntimeError("no vetted IPs to connect")


class VetResult(NamedTuple):
    """Result of :func:`vet_url_for_fetch`: the (possibly params-folded) URL to fetch, the host to
    resolve/pin against, and the vetted public IPs to pin the connection to."""

    url: str
    host: str
    vetted: list


def vet_url_for_fetch(url: str, *, scope: str, params: Optional[dict] = None):
    """THE single SSRF-prelude chokepoint for an UNTRUSTED (web/LLM/entry-derived) fetch URL.

    Collapses the clean_url-gate + resolved_host_is_safe assembly that every untrusted-source
    fetcher otherwise hand-rolls, so a future SSRF hardening change lands in ONE place and reaches
    every caller. Steps:
      1. (optional) fold ``params`` into the URL query (callers that pass a params dict),
      2. ``clean_url`` gate — http(s) + reject loopback/private/link-local/metadata host,
      3. ``resolved_host_is_safe`` — resolve + require every resolved IP public (DNS-rebind guard),
    emitting a canonical ``OBSERV {scope}.fetch_blocked ssrf=1 [...] status=warn`` on either block.

    Returns a :class:`VetResult` ``(url, host, vetted_ips)`` on success, else ``None``. The caller
    then pins with ``_pinned_get(result.url, result.host, result.vetted, ...)`` and keeps its own
    pacing / body-cap / response handling. The ORIGINAL (not clean_url-normalized) url is returned
    so a significant query string is preserved — ``_pinned_get`` only rewrites the netloc.
    """
    if params:
        s = urlparse(url)
        merged = dict(parse_qsl(s.query)) | {k: str(v) for k, v in params.items()}
        url = urlunparse(
            (s.scheme, s.netloc, s.path, s.params, urlencode(merged), s.fragment)
        )
    if clean_url(url) is None:
        observe(
            scope,
            "fetch_blocked",
            status="warn",
            ssrf=1,
            url=redact_url(url)[:120],
            note="refused: the URL fails the SSRF guard; the source must be fixed",
        )
        return None
    host = (urlparse(url).hostname or "").lower()
    vetted = resolved_host_is_safe(host)
    if vetted is None:
        observe(
            scope,
            "fetch_blocked",
            status="warn",
            ssrf=1,
            resolve=1,
            host=host,
            note="refused: the host resolves to a blocked address or does not resolve",
        )
        return None
    return VetResult(url=url, host=host, vetted=vetted)


def _record_pinned_fetch(cleaned_url, status, exc) -> None:
    """Record a fetch-provenance event for an SSRF-pinned untrusted-source GET. Fail-safe;
    status only (the body is streamed/byte-capped by the caller, never consumed here).
    """
    try:
        from urllib.parse import urlparse as _up

        from src.utils.fetch_provenance import (
            ERROR,
            HIT,
            MISS,
            TEXTUAL,
            record_fetch_event,
        )

        if exc is not None:
            outcome, summary = ERROR, None
        elif status is not None and 200 <= status < 300:
            outcome, summary = HIT, f"status={status}"
        else:
            outcome, summary = MISS, f"status={status}"
        record_fetch_event(
            provider=f"pinned:{(_up(cleaned_url).hostname or '')[:60]}",
            endpoint=redact_url(cleaned_url),
            kind=TEXTUAL,
            http_status=status,
            outcome=outcome,
            result_summary=summary,
            error=(f"{type(exc).__name__}: {exc}" if exc is not None else None),
        )
    except (
        Exception
    ) as exc:  # noqa: BLE001 - telemetry must never affect the SSRF fetch
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "fetch_provenance",
            "record_failed",
            key=("pinned",),
            reason=type(exc).__name__,
            note="check CACHE_TABLE / IAM; fetched content has no provenance row",
        )


def safe_get(url, *, timeout=None, headers=None, max_bytes=_SAFE_FETCH_MAX_BYTES):
    """SSRF-safe HTTP GET of an UNTRUSTED URL. Returns a ``requests.Response`` whose
    ``.content``/``.text`` is already bounded to ``max_bytes``, or ``None`` if the URL
    is blocked (bad scheme/host, host resolves to a non-public IP) or the request fails.

    WHICH URL IS REQUESTED: ``validated_fetch_url(url)``, i.e. ``url`` as given (every query
    param, including a login token or signed-URL signature the server needs) minus the fragment.
    NOT ``clean_url(url)``: that is the IDENTITY (registry/dedup key) and drops tracking and
    credential params, so fetching it would lose the token and could serve a different page.
    It is the same address ``url_fetch.fetch`` requests. Credential values are redacted in every
    log line (``redact_url``).

    Guards (same discipline as images.fetch_image_bytes):
      1. ``_vet_fetch_target`` (the check ``fetch_refusal`` reports on): http(s) only, no
         credentials-in-URL, reject loopback/private/link-local/metadata host, resolve the host
         and reject if ANY resolved IP is non-public (DNS-rebinding defense).
      2. the connection is pinned to a vetted IP and allow_redirects=False: a redirect could
         bounce a clean host to an internal address, so redirects are refused (surfaced as the
         3xx response, not followed).
      3. streamed read with a hard byte cap (defends against decompression/size abuse).

    Callers that only need HTML text should prefer ``fetch_text_safe``.
    """
    resp, _reason = safe_get_with_reason(
        url, timeout=timeout, headers=headers, max_bytes=max_bytes
    )
    return resp


def safe_get_with_reason(
    url, *, timeout=None, headers=None, max_bytes=_SAFE_FETCH_MAX_BYTES
):
    """``safe_get`` that also says why there is no response: (response, "ok"), or (None, reason)
    with reason "blocked" (URL refused by the guards), "timeout" (connect/read timed out or the
    body did not arrive in time: the host is not answering now, an outage, not a dead link) or
    "error" (any other failure). Same guards as ``safe_get``."""
    import requests

    target, host, vetted, verdict = _vet_fetch_target(url)
    if verdict != HOST_OK or not target:
        logger.warning(
            "safe_get blocked (%s): %s", verdict, redact_url(target or url)[:120]
        )
        return None, "blocked"
    req_headers = {"User-Agent": _SAFE_FETCH_UA}
    if headers:
        req_headers.update(headers)
    eff_timeout = timeout or _SAFE_FETCH_TIMEOUT
    try:
        resp = _pinned_get(
            target,
            host,
            vetted,
            timeout=eff_timeout,
            headers=req_headers,
        )
        body, why = _capped_body_and_reason(resp, max_bytes, target)
        if body is None:
            resp.close()
            # a failed fetch, like any other (the warning says why)
            return None, "timeout" if why == "too_slow" else "error"
        resp._content = body  # noqa: SLF001 - cap the body
        return resp, "ok"
    except requests.Timeout as exc:
        logger.debug("safe_get timed out for %s: %s", redact_url(target), exc)
        return None, "timeout"
    except Exception as exc:  # noqa: BLE001 - any network failure -> None (fail-closed)
        logger.debug("safe_get failed for %s: %s", redact_url(target), exc)
        return None, "error"


# The longest a body may take to arrive, whatever the per-read timeout: a host that drips one
# byte per read never trips a socket timeout, so only a wall-clock deadline bounds it. A large cap
# gets longer (``body_deadline_s``: at least 100 KB/s), so a 25 MB NARA scan is not cut short.
BODY_DEADLINE_S = 120.0
_MIN_RATE_BYTES_S = 100_000


def body_deadline_s(max_bytes: int) -> float:
    return max(BODY_DEADLINE_S, max_bytes / _MIN_RATE_BYTES_S)


def stream_capped(
    resp, max_bytes: int, deadline_s: Optional[float] = None
) -> Tuple[bytes, str]:
    """(body, why) - the ONE capped body reader. Streams ``resp`` with a decompressed cap (memory),
    a COMPRESSED-read cap (wire read + CPU: the gzip-bomb guard; ``resp.raw.tell()`` is bytes read
    off the socket, pre-decode) and a wall-clock deadline. ``why`` is ``ok``, ``too_large``,
    ``compressed_too_large`` or ``too_slow``; the body read so far is returned in every case.
    """
    import threading
    import time

    chunks: list = []
    size = 0
    raw = getattr(resp, "raw", None)
    limit = deadline_s or body_deadline_s(max_bytes)
    ends = time.monotonic() + limit
    # a host that drips one byte at a time keeps each read inside its own timeout: the watchdog
    # closes the response at the deadline, which ends the blocked read (the loop then sees the
    # deadline passed). One short-lived timer per body read.
    watchdog = threading.Timer(limit, _close_quietly, args=(resp,))
    watchdog.daemon = True
    watchdog.start()
    try:
        return _stream_chunks(resp, raw, max_bytes, ends, chunks, size)
    except (
        Exception
    ):  # noqa: BLE001 - a read ended by the watchdog (or the host): what arrived
        if time.monotonic() > ends:
            return b"".join(chunks), "too_slow"
        raise
    finally:
        watchdog.cancel()


def _close_quietly(resp) -> None:
    try:
        resp.close()
    except Exception:  # noqa: BLE001 - closing a response that is already gone
        pass


def _stream_chunks(resp, raw, max_bytes: int, ends: float, chunks: list, size: int):
    """The capped read loop of ``stream_capped``."""
    import time

    for chunk in resp.iter_content(8192):
        chunks.append(chunk)
        size += len(chunk)
        try:
            compressed = int(raw.tell()) if raw is not None else 0
        except (
            Exception
        ):  # noqa: BLE001 - raw not tell-able: the decompressed cap still holds
            compressed = 0
        if compressed > max_bytes:
            return b"".join(chunks), "compressed_too_large"
        if size > max_bytes:
            return b"".join(chunks), "too_large"
        if time.monotonic() > ends:
            return b"".join(chunks), "too_slow"
    # a stream the watchdog closed ends quietly: past the deadline it is NOT a whole body
    if time.monotonic() > ends:
        return b"".join(chunks), "too_slow"
    return b"".join(chunks), "ok"


def _read_capped_body(resp, max_bytes, cleaned) -> Optional[bytes]:
    """``stream_capped`` for safe_get. An over-long body is TRUNCATED to the cap (callers compare
    its size with their cap, as before); a gzip bomb or a body that did not arrive in time is NO
    body (None): half a page must never be read as the page."""
    return _capped_body_and_reason(resp, max_bytes, cleaned)[0]


def _capped_body_and_reason(resp, max_bytes, cleaned):
    """(body, why) for ``_read_capped_body``: ``why`` is stream_capped's reason."""
    body, why = stream_capped(resp, max_bytes)
    if why == "ok":
        return body, why
    logger.warning(
        "safe_get body %s (cap %d bytes, deadline %.0f s): %s",
        why,
        max_bytes,
        body_deadline_s(max_bytes),
        redact_url(cleaned),
    )
    return (body if why == "too_large" else None), why


def fetch_text_safe(
    url, *, timeout=None, headers=None, max_bytes=_SAFE_FETCH_MAX_BYTES
):
    """SSRF-safe fetch returning (text, status_code) for a 200 response, else (None, status)
    or (None, None) if blocked/failed. Convenience wrapper over ``safe_get`` for the common
    'grab the HTML of an untrusted page' case."""
    resp = safe_get(url, timeout=timeout, headers=headers, max_bytes=max_bytes)
    if resp is None:
        return None, None
    if resp.status_code != 200:
        return None, resp.status_code
    try:
        return resp.text, 200
    except Exception:  # noqa: BLE001
        return None, resp.status_code
