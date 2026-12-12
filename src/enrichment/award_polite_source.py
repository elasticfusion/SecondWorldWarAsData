"""Shared base for award-citation sources that enforces POLITE access for every
adapter — politeness is a rule for all sites, not a per-adapter afterthought.

A ``PoliteSource`` subclass gets, for free and uniformly:
  * a per-HOST rate limiter honoring the registry's ``crawl_delay`` (process-wide,
    thread-safe), so concurrent enrichment can't hammer a host;
  * an on-disk response cache (fetch each URL at most once per run/corpus);
  * the shared full browser header profile (http_pool.browser_headers);
  * primary-source PAGE PRESERVATION to the storage backend (local/S3);
  * fail-safe fetching (returns None on error; never raises to the caller).

Subclasses implement only parsing (``lookup``) and call ``self.polite_get(url)``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from src.utils.clock import utc_now_iso

logger = logging.getLogger(__name__)

# Process-wide, per-host rate-limit state (shared across all PoliteSource instances).
_host_locks: Dict[str, threading.Lock] = {}
_host_last: Dict[str, float] = {}
_registry_lock = threading.Lock()

# Default politeness floor if a source declares no crawl_delay.
_DEFAULT_CRAWL_DELAY = 2.0


def _host_lock(host: str) -> threading.Lock:
    with _registry_lock:
        if host not in _host_locks:
            _host_locks[host] = threading.Lock()
        return _host_locks[host]


def _throttle_host(host: str, min_interval: float) -> None:
    """Block until at least ``min_interval`` seconds have passed since the last
    request to ``host`` (atomic check-then-sleep-then-update per host)."""
    lock = _host_lock(host)
    with lock:
        last = _host_last.get(host, 0.0)
        wait = min_interval - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        _host_last[host] = time.monotonic()


_CAP_MAX_BYTES = 10 * 1024 * 1024  # 10MB cap on a fetched (untrusted) source page


def _cap_body(resp, name: str, url: str) -> bool:
    """Materialize a BYTE-CAPPED body onto a streamed response so .text is bounded (an untrusted
    award source must not OOM the task). Uses the shared ``stream_capped`` reader. An over-cap,
    bomb or too-slow body is a FAILURE (False): a truncated page is never cached or preserved as
    the complete source."""
    from src.utils.observe import observe_warn_counted
    from src.utils.url_hygiene import stream_capped

    try:
        body, why = stream_capped(resp, _CAP_MAX_BYTES)
    except Exception as exc:  # noqa: BLE001 - mid-stream transport error -> transient
        logger.warning("%s body read failed [url=%s]: %s", name, url, exc)
        return False
    if why != "ok":
        observe_warn_counted(
            "award_polite_source",
            "body_truncated",
            key=(name, why),
            note=f"{name} body rejected ({why}, cap {_CAP_MAX_BYTES} bytes); not cached. "
            "Check the source page size or raise the cap.",
            url=url,
        )
        return False
    resp._content = body  # noqa: SLF001 - intentional: cap the body
    return True


class PoliteSource:
    """Base class: enforces rate-limit + cache + headers + preservation."""

    #: human-readable source name (stored in provenance); override in subclass.
    name: str = "polite source"

    def __init__(
        self,
        cache_dir: Path,
        *,
        source_id: str,
        crawl_delay: float = _DEFAULT_CRAWL_DELAY,
        session: Any = None,
        storage: Any = None,
    ):
        self._cache = Path(cache_dir)
        self._cache.mkdir(parents=True, exist_ok=True)
        self._source_id = source_id
        self._crawl_delay = max(float(crawl_delay or 0.0), 0.0)
        if session is None:
            from src.utils.http_pool import get_session

            session = get_session()
        self._session = session
        self._storage = storage
        self.last_error: Optional[str] = None  # URL-tagged last fetch error, if any
        # Provenance observed by THIS process per cache file, so page_provenance still returns the
        # date just observed when the cache/sidecar write failed.
        self._observed: Dict[str, dict] = {}

    def _ssrf_ok(self, url: str):
        """SSRF-validate an untrusted source url via the shared url_hygiene.vet_url_for_fetch
        chokepoint. Sets self.last_error on a block. Returns the VETTED IPs (for connection
        pinning) if safe, else None."""
        from src.utils.url_hygiene import vet_url_for_fetch

        vet = vet_url_for_fetch(url, scope="award")
        if vet is None:
            self.last_error = f"ssrf-blocked [url={url}]"
            return None
        return vet.vetted

    def _pinned_fetch(self, url, resolve_host, vetted, extra_headers):
        """Pinned GET to a vetted IP (closes DNS-rebind TOCTOU). _pinned_get records its own
        fetch-provenance event internally, so no manual record here (avoids double rows).
        """
        from src.utils.url_hygiene import _pinned_get
        from src.utils.http_pool import browser_headers

        return _pinned_get(
            url,
            resolve_host,
            vetted,
            timeout=30,
            headers=browser_headers(extra_headers),
        )

    def polite_get(
        self, url: str, *, extra_headers: Optional[dict] = None
    ) -> Optional[str]:
        """Rate-limited, cached, full-header GET that preserves the fetched page.

        Returns the response text, or None on cache-miss failure / non-200.
        """
        self.last_error = None
        key = self._cache / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.html"
        if key.exists():
            text = key.read_text(encoding="utf-8", errors="replace")
            self._ensure_preserved(url, key, text)
            return text

        host = urlparse(url).netloc or self._source_id

        # The source url is UNTRUSTED (award-citation / search-derived). SSRF-gate AND capture the
        # vetted IPs so the fetch PINS to them — closing the DNS-rebind TOCTOU that a host-only
        # recorded_fetch left open (a short-TTL name could pass the resolve check then connect to an
        # internal/metadata address). Matches source_retrieval._download_to_quarantine.
        vetted = self._ssrf_ok(url)
        if vetted is None:
            return None
        resolve_host = (urlparse(url).hostname or "").lower()

        _throttle_host(host, self._crawl_delay)

        try:
            resp = self._pinned_fetch(url, resolve_host, vetted, extra_headers)
        except Exception as e:  # noqa: BLE001 - transient; caller tries next source
            msg = f"{type(e).__name__}: {e} [url={url}]"
            logger.warning("%s fetch failed %s", self.name, msg)
            self.last_error = msg
            return None

        if resp.status_code != 200:
            msg = f"HTTP {resp.status_code} [url={url}]"
            logger.warning("%s %s", self.name, msg)
            self.last_error = msg
            return None
        return self._handle_response(resp, url, key)

    def _handle_response(self, resp, url, key) -> Optional[str]:
        """Byte-cap the body, cache it, and preserve the page. Returns the text or None."""
        # Byte-cap the body (untrusted award source — a multi-GB response must not OOM the task).
        if not _cap_body(resp, self.name, url):
            self.last_error = f"body read failed [url={url}]"
            return None
        text = resp.text
        try:
            # atomic (temp + replace): a parallel reader never sees a half-written cache file
            tmp = key.with_name(f"{key.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, key)
        except Exception as e:  # noqa: BLE001 - cache best-effort
            logger.debug("cache write skipped for %s: %s", url, e)

        fetched_at = utc_now_iso()
        headers = getattr(resp, "headers", None) or {}
        preserved = self._preserve(url, text, headers.get("Content-Type", "text/html"))
        # preserve_page is idempotent by path: on a re-fetch the stored bytes are the FIRST fetch's.
        # Keep that fetch's date so fetched_at and preserved_path always describe the same bytes.
        prior = self._read_meta(key)
        if (
            preserved
            and prior.get("preserved_path") == preserved
            and prior.get("fetched_at")
        ):
            fetched_at = prior["fetched_at"]
        self._write_meta(key, {"fetched_at": fetched_at, "preserved_path": preserved})
        return text

    # -- provenance sidecar: <cache>.meta.json = {fetched_at, preserved_path} ----------------
    @staticmethod
    def _meta_file(key: Path) -> Path:
        return key.with_name(f"{key.name}.meta.json")

    def _read_meta(self, key: Path) -> dict:
        """The validated sidecar for a cached page: only ``fetched_at`` (ISO) and ``preserved_path``
        (a str under the award preserve prefix) are accepted; anything else is ignored with an
        alert. A legacy cache file without a sidecar has NO fetch date (its mtime can be a restore
        time, so it is never used). If the sidecar is missing/unreadable, the provenance this
        process observed for the file is used."""
        meta: dict = {}
        try:
            raw = json.loads(self._meta_file(key).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                meta = self._valid_meta(key, raw)
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001 - corrupt sidecar: treated as absent
            logger.warning("award cache sidecar unreadable for %s: %s", key, e)
        seen = self._observed.get(key.name) or {}
        for field in ("fetched_at", "preserved_path"):
            if not meta.get(field) and seen.get(field):
                meta[field] = seen[field]
        return meta

    @staticmethod
    def _valid_meta(key: Path, raw: dict) -> dict:
        from src.enrichment.award_source_pages import PRESERVE_PREFIX
        from src.utils.observe import observe_warn_counted

        meta: dict = {}
        fetched, path = raw.get("fetched_at"), raw.get("preserved_path")
        if fetched is not None:
            try:
                if not isinstance(fetched, str):
                    raise ValueError("not a string")
                datetime.fromisoformat(fetched)
                meta["fetched_at"] = fetched
            except ValueError:
                observe_warn_counted(
                    "award_polite_source",
                    "meta_field_invalid",
                    key=("fetched_at",),
                    note="an award cache sidecar has a non-ISO fetched_at, so it was ignored and "
                    "the citation has no retrieved_date; delete the .meta.json and re-fetch",
                    cache_file=key.name,
                )
        if path is not None:
            if isinstance(path, str) and path.startswith(f"{PRESERVE_PREFIX}/"):
                meta["preserved_path"] = path
            else:
                observe_warn_counted(
                    "award_polite_source",
                    "meta_field_invalid",
                    key=("preserved_path",),
                    note="an award cache sidecar has a preserved_path outside the "
                    f"'{PRESERVE_PREFIX}/' prefix, so it was ignored; delete the .meta.json and "
                    "re-fetch to preserve the page again",
                    cache_file=key.name,
                )
        return meta

    def _write_meta(self, key: Path, meta: dict) -> None:
        self._observed[key.name] = dict(meta)
        try:
            from src.utils.file_lock import atomic_write_bytes

            atomic_write_bytes(self._meta_file(key), json.dumps(meta).encode("utf-8"))
        except (
            Exception
        ) as e:  # noqa: BLE001 - provenance sidecar best-effort, but alert
            from src.utils.observe import observe_warn_counted

            observe_warn_counted(
                "award_polite_source",
                "meta_write_failed",
                key=(type(e).__name__,),
                note="the fetch-date/preserved-path sidecar for a cached award page was not "
                "written, so its date is only known to this process; check the cache directory "
                "permissions/space",
                error=str(e)[:200],
            )

    def _preserve(self, url: str, text: str, content_type: str) -> Optional[str]:
        """Preserve the page to storage once; return its stored path, or None."""
        if self._storage is None:
            return None
        from src.enrichment.award_source_pages import preserve_page
        from src.utils.observe import observe_warn_counted

        path = preserve_page(
            self._storage, self._source_id, url, text.encode("utf-8"), content_type
        )
        if path is None:
            observe_warn_counted(
                "award_polite_source",
                "preserve_failed",
                key=(self._source_id,),
                note="a fetched award page was not preserved to storage, so its citation has no "
                "preserved_path; check storage permissions and re-run (the next cache hit retries)",
                url=url,
            )
        return path

    def _ensure_preserved(self, url: str, key: Path, text: str) -> None:
        """Cache hit: preserve the page once when no preserved_path is recorded yet."""
        if self._storage is None:
            return
        meta = self._read_meta(key)
        if meta.get("preserved_path"):
            return
        path = self._preserve(url, text, "text/html")
        if path:
            meta["preserved_path"] = path
            self._write_meta(key, meta)

    def page_provenance(self, url: str) -> Dict[str, Optional[str]]:
        """{retrieved_date, preserved_path} of the cached page for ``url`` (the TRUE fetch
        date, not the run date); values are None when unknown."""
        key = self._cache / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.html"
        meta = self._read_meta(key)
        fetched = meta.get("fetched_at")
        return {
            "retrieved_date": str(fetched)[:10] if fetched else None,
            "preserved_path": meta.get("preserved_path"),
        }

    # Subclasses must implement the AwardCitationSource protocol.
    def lookup(
        self, person_name: str, award_hint: str = ""
    ) -> List[Any]:  # pragma: no cover
        raise NotImplementedError
