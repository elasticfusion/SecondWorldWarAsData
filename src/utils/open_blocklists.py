"""Tier 1 of the link check (D29, owner 2026-11-24 / 2026-11-28): open-source blocklists, checked
locally, so only the URLs they do not flag are sent to Google (``link_safety``).

Lists (each licence confirmed for our use - checked inside our systems, never redistributed):

* ``phishing_database`` - Phishing.Database active phishing domains (MIT).
* ``phishindex`` - PhishIndex malicious domains (MIT, commercial use stated; it repackages PhishTank,
  Destroylist and URLAbuse (CC BY 4.0) data, whose own terms apply if flagged domains are ever
  published).
* ``hagezi_tif`` - HaGeZi threat-intelligence feeds, medium (GPL-3.0: obligations apply to
  redistribution, which we do not do; the copies stay private in the data bucket).

Dropped: PhishTank directly (terms not confirmed) and abuse.ch URLhaus (free only for not-for-profit
use). The Phishing.Database exact-URL list (66 MB) is not used. The Public Suffix List (MPL-2.0,
publicsuffix.org) is fetched with them: a listed entry that is a public suffix (``netlify.app``,
``co.uk``, one EC2 host) matches only that host, never the sites under it.

``refresh`` (a Phase 3 step) downloads each at most once a day into the data bucket
(``link-lists/<source>/<date>.txt``: the bytes as served, with URL, licence, fetch time, sha256 and
entry count as provenance). A list that fails, looks truncated, or changes size by more than
``_MAX_CHANGE`` keeps its last copy (said). The index - the sorted 64-bit hash of every listed domain
with which lists list it (``link-lists/index-<sha256>.txt``, fixed-width text lines; 9 bytes a domain in
memory) - is rebuilt only when a list's content changed, and ``manifest.json`` (written last) names the index
and of each list it was built from. Everything is text: nothing here skips ClamAV staging.

``match``: a host or a parent domain on a list (a domain entry covers its subdomains; above a URL
shortener's or shared platform's root nothing matches); a host on ``link_safety.list_exclusions``
(and the sites the project depends on) is never flagged by a list - Google still checks it. The
index is read once per process (outside the lock; again after a day, or 5 minutes after a failed
read) and checked against its sha256 and order. A list not refreshed for ``STALE_DAYS`` is said.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import logging
import threading
import time
from array import array
from bisect import bisect_left
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.utils.clock import utc_now_iso, utc_today_iso
from src.utils.hashing import sha256_hex
from src.utils.observe import observe, observe_error

logger = logging.getLogger(__name__)

SOURCES: Dict[str, Dict[str, str]] = {
    "phishing_database": {
        "url": "https://raw.githubusercontent.com/Phishing-Database/Phishing.Database/master/"
        "phishing-domains-ACTIVE.txt",
        "licence": "MIT",
        "home": "https://github.com/Phishing-Database/Phishing.Database",
    },
    "phishindex": {
        "url": "https://raw.githubusercontent.com/PhishIndex/phishindex-blocklist/main/Data/"
        "Malicious%20Domains/txt/all_domains.txt",
        "licence": "MIT",
        "home": "https://github.com/PhishIndex/phishindex-blocklist",
    },
    "hagezi_tif": {
        "url": "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/"
        "tif.medium-onlydomains.txt",
        "licence": "GPL-3.0",
        "home": "https://github.com/hagezi/dns-blocklists",
    },
}
PSL = {
    "url": "https://publicsuffix.org/list/public_suffix_list.dat",
    "licence": "MPL-2.0",
    "home": "https://publicsuffix.org/",
}
# never flagged by a list (a domain hit there would remove a site the project relies on); Google
# Safe Browsing still checks them. Config adds more (link_safety.list_exclusions).
DEFAULT_EXCLUSIONS = (
    "archive.org", "archives.gov", "loc.gov", "ibiblio.org", "gutenberg.org", "wikipedia.org",
    "wikimedia.org", "google.com", "googleusercontent.com", "github.com",
    "githubusercontent.com", "amazon.com", "openlibrary.org", "army.mil", "navy.mil", "af.mil",
    "defense.gov", "hathitrust.org", "fold3.com",
)  # fmt: skip
# URL shorteners and shared platforms whose own host serves every user (bit.ly and netlify.app
# were listed at their root 2026-11-28): their root and anything above it never match; a listed
# site under them (evil.netlify.app) still does. The Public Suffix List covers most platforms.
SHARED_PLATFORMS = (
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly",
    "github.io", "gitlab.io", "blogspot.com", "wordpress.com", "weebly.com", "wixsite.com",
    "netlify.app", "vercel.app", "pages.dev", "workers.dev", "r2.dev", "firebaseapp.com",
    "web.app", "herokuapp.com", "azurewebsites.net", "appspot.com", "cloudfront.net",
    "amazonaws.com", "sharepoint.com", "dropbox.com", "000webhostapp.com", "glitch.me",
)  # fmt: skip
PREFIX = "link-lists"
_LOCAL_DIR = Path("cache/link-lists")
REFRESH_HOURS = 24
STALE_DAYS = 3
_MAX_BYTES = 64 * 1024 * 1024  # a larger download is refused
_MIN_ENTRIES = 1000  # fewer: truncated or changed - the last copy is kept
_MAX_ENTRIES = 3_000_000  # more: not the list that was reviewed - the last copy is kept
_MAX_CHANGE = (
    0.5  # a list shrinking or growing by more than half since its last copy is held
)
_KEEP_DAYS = 30  # dated copies kept for provenance
_CONNECT_S, _READ_S, _DEADLINE_S = 10, 60, 300
_RELOAD_S, _RETRY_S = 24 * 3600, 300
_EXACT = 0x80  # mask bit: the entry is a public suffix - it matches only that host
_LINE = 20  # "<16 hex digits> <2 hex digits>\n"

_state: Dict[str, Any] = {
    "index": None,
    "manifest": None,
    "next": 0.0,
    "loading": False,
}
_lock = threading.Lock()
_loaded_cv = threading.Condition(_lock)
_FIRST_WAIT_S = (
    30  # the longest a thread waits for the first load (then checks without lists)
)

Index = Tuple[
    array, bytes
]  # sorted domain hashes, and each one's mask (list bits + _EXACT)


def _store() -> Any:
    from src.utils.find_pages import data_bucket_storage

    return data_bucket_storage(PREFIX, _LOCAL_DIR)


def _hash(domain: str) -> int:
    return int.from_bytes(
        hashlib.blake2b(domain.encode(), digest_size=8).digest(), "big"
    )


def parse(text: str) -> List[str]:
    """The domains in a list file: one per line, comments and blanks skipped, lowercased, a
    leading ``*.`` or ``.`` dropped; anything but a plain ASCII domain (a Unicode name, which
    ``link_safety.normalize`` never yields - its hosts are punycode -, an IP, a URL) is skipped.
    """
    out = []
    for line in text.splitlines():
        d = line.split("#", 1)[0].strip().lower().lstrip("*").lstrip(".").rstrip(".")
        if (
            d
            and "." in d
            and d.isascii()
            and all(c.isalnum() or c in "-._" for c in d)
            and not _is_ip(d)
        ):
            out.append(d)
    return out


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


# --- the Public Suffix List --------------------------------------------------------------------


def suffix_rules(text: str) -> Tuple[Set[str], Set[str], Set[str]]:
    """(rules, wildcard bases, exceptions) of the Public Suffix List (ICANN and private sections)."""
    rules: Set[str] = set()
    wild: Set[str] = set()
    exc: Set[str] = set()
    for line in text.splitlines():
        rule = line.strip().split(" ", 1)[0].lower()
        if not rule or rule.startswith("//"):
            continue
        try:
            rule = rule if rule.isascii() else rule.encode("idna").decode("ascii")
        except UnicodeError:
            continue
        if rule.startswith("!"):
            exc.add(rule[1:])
        elif rule.startswith("*."):
            wild.add(rule[2:])
        else:
            rules.add(rule)
    return rules, wild, exc


def is_public_suffix(domain: str, psl: Tuple[Set[str], Set[str], Set[str]]) -> bool:
    rules, wild, exc = psl
    if domain in exc:
        return False
    if domain in rules:
        return True
    parts = domain.split(".", 1)
    return len(parts) == 2 and parts[1] in wild


# --- the index ---------------------------------------------------------------------------------


def build_index(
    lists: Dict[str, Iterable[str]],
    psl: Optional[Tuple[Set[str], Set[str], Set[str]]] = None,
) -> Index:
    """The index of ``lists`` (list name -> its domains): sorted unique hashes and their masks; a
    public-suffix entry carries ``_EXACT``."""
    order = list(SOURCES)
    assert len(order) <= 7, "seven list bits per mask"  # nosec B101 - a code invariant
    masks: Dict[int, int] = {}
    for name, domains in lists.items():
        bit = 1 << order.index(name)
        for d in domains:
            h = _hash(d)
            exact = _EXACT if psl and is_public_suffix(d, psl) else 0
            masks[h] = masks.get(h, 0) | bit | exact
    keys = sorted(masks)
    return array("Q", keys), bytes(masks[k] for k in keys)


def index_text(index: Index) -> str:
    hashes, masks = index
    return "".join(f"{h:016x} {m:02x}\n" for h, m in zip(hashes, masks))


def index_from_bytes(data: bytes) -> Index:
    """The index from its file, parsed in place (about the file's size plus 9 bytes a domain at
    peak). Raises ValueError on a malformed or unsorted file."""
    if len(data) % _LINE:
        raise ValueError("the index file is not whole lines")
    n = len(data) // _LINE
    hashes = array("Q", bytes(8 * n))
    masks = bytearray(n)
    view = memoryview(data)
    last = -1
    for i in range(n):
        line = view[i * _LINE : (i + 1) * _LINE]
        if line[16] != 32 or line[19] != 10:
            raise ValueError(f"line {i + 1} is malformed")
        h = int(bytes(line[:16]), 16)
        if h <= last:
            raise ValueError(f"line {i + 1} is out of order")
        hashes[i], masks[i], last = h, int(bytes(line[17:19]), 16), h
    return hashes, bytes(masks)


def _entry(index: Index, domain: str) -> int:
    """The mask of ``domain`` (0 when not listed)."""
    hashes, masks = index
    h = _hash(domain)
    i = bisect_left(hashes, h)
    return masks[i] if i < len(hashes) and hashes[i] == h else 0


def _parents(host: str) -> List[str]:
    """``host`` and each parent domain with at least two labels; [] for an IP literal."""
    host = host.lower().rstrip(".")
    if _is_ip(host.strip("[]")):
        return []
    labels = host.split(".")
    return [".".join(labels[i:]) for i in range(len(labels) - 1)]


_EXCLUDED: Dict[Tuple[str, ...], frozenset] = {}


def exclusions(config: Optional[Dict[str, Any]] = None) -> frozenset:
    extra = (config or {}).get("list_exclusions")
    more = tuple(
        str(h).strip().lower() for h in (extra if isinstance(extra, list) else [])
    )
    if more not in _EXCLUDED:
        _EXCLUDED[more] = frozenset(DEFAULT_EXCLUSIONS) | {h for h in more if "." in h}
    return _EXCLUDED[more]


def match(
    host: str, config: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """The list match for ``host``: ``{"domain": the listed domain, "match": "domain" | "host",
    "lists": [{name, file, sha256, fetched_at}]}`` (the copies that list it: provenance), or None
    (not listed, excluded, or no index: said)."""
    loaded = _loaded()
    parents = _parents(host or "")
    if loaded is None or not parents or set(parents) & exclusions(config):
        return None
    index, manifest = loaded
    for p in parents:
        if p in SHARED_PLATFORMS:
            return None  # a platform's root (and anything above it) is never matched
        mask = _entry(index, p)
        if mask and (p == parents[0] or not mask & _EXACT):
            return _hit(p, mask, manifest)
    return None


def _hit(domain: str, mask: int, manifest: Dict[str, Any]) -> Dict[str, Any]:
    sources = manifest.get("sources") or {}
    order = manifest.get("order") or list(
        SOURCES
    )  # the bit order the index was built with
    lists = [
        {
            "name": n,
            **{
                k: (sources.get(n) or {}).get(k)
                for k in ("file", "sha256", "fetched_at")
            },
        }
        for bit, n in enumerate(order)
        if mask >> bit & 1
    ]
    return {
        "domain": domain,
        "match": "host" if mask & _EXACT else "domain",
        "lists": lists,
    }


def _loaded() -> Optional[Tuple[Index, Dict[str, Any]]]:
    """The index and its manifest (read once per process, again after a day; 5 minutes after a
    failed read). The read happens outside the lock; while the FIRST load runs, other threads wait
    for it (at most ``_FIRST_WAIT_S``), so no URL goes unchecked at start-up; a reload never blocks
    them (they use the current index)."""
    with _lock:
        if _state["loading"] and _state["index"] is None:
            _loaded_cv.wait_for(lambda: not _state["loading"], timeout=_FIRST_WAIT_S)
        current = (
            (_state["index"], _state["manifest"])
            if _state["index"] is not None
            else None
        )
        if _state["loading"] or time.time() < _state["next"]:
            return current
        _state["loading"] = True
    got = None
    try:
        got = _read_index()
    finally:
        with _lock:
            _state["loading"] = False
            if got is not None:
                _state["index"], _state["manifest"] = got
                _state["next"] = time.time() + _RELOAD_S
            else:
                _state["next"] = time.time() + _RETRY_S
            _loaded_cv.notify_all()
    return got if got is not None else current  # a failed read keeps the last good one


def _read_index() -> Optional[Tuple[Index, Dict[str, Any]]]:
    try:
        store = _store()
        manifest = _shaped(store.read_json("manifest.json"))
        data = store.read_bytes(_index_file(manifest))
        if sha256_hex(data) != manifest.get("index_sha256"):
            raise ValueError("the index file is not the index the manifest describes")
        index = index_from_bytes(data)
    except Exception as e:  # noqa: BLE001 - no index: not checked by the lists (said)
        _say_off(f"{type(e).__name__}: {e}"[:120])
        return None
    _say_if_stale(manifest)
    observe(
        "open_blocklists",
        "loaded",
        status="ok",
        domains=len(index[0]),
        built_at=manifest.get("built_at"),
    )
    return index, manifest


def _shaped(manifest: Any) -> Dict[str, Any]:
    """The manifest when it has the shape a refresh writes (data read back from the store), else
    ValueError."""
    order = manifest.get("order") if isinstance(manifest, dict) else None
    ok = (
        isinstance(manifest, dict)
        and isinstance(manifest.get("sources"), dict)
        and isinstance(order, list)
        and len(order) <= 7
        and all(isinstance(n, str) for n in order)
    )
    if not ok:
        raise ValueError("the manifest is not in the shape a refresh writes")
    return manifest


def _index_file(manifest: Dict[str, Any]) -> str:
    """The index file the manifest names (named by its sha256, and the manifest is written last:
    a reader never pairs a manifest with another index)."""
    name = str(manifest.get("index_file") or "")
    if not (name.startswith("index-") and name.endswith(".txt") and "/" not in name):
        raise ValueError("the manifest names no index file")
    return name


def loaded() -> bool:
    """Whether the lists are being checked in this process (an index is loaded)."""
    return _loaded() is not None


def _say_off(why: str) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "open_blocklists",
        "unavailable",
        key=("index",),
        every=100000,
        note="the open-source blocklists are not checked in this process (no valid index under "
        "link-lists/ in the data bucket); Google Safe Browsing still is if its key is set. Run "
        "Phase 3 (step link_lists) and check the task role's S3 read access to link-lists/",
        why=why,
    )


def _say_if_stale(manifest: Dict[str, Any]) -> None:
    """A list not refreshed for ``STALE_DAYS`` (its download keeps failing) is said."""
    from src.utils.observe import observe_warn_counted

    for name, meta in (manifest.get("sources") or {}).items():
        age = _age_days((meta or {}).get("fetched_at"))
        if age is None or age > STALE_DAYS:
            observe_warn_counted(
                "open_blocklists",
                "stale",
                key=(str(name),),
                every=100000,
                note=f"the blocklist {name} is {age if age is not None else '?'} days old (more "
                f"than {STALE_DAYS}): its daily download is failing; see "
                "open_blocklists.download_failed in the Phase 3 logs",
            )


def _age_days(when: Any) -> Optional[float]:
    try:
        at = _dt.datetime.fromisoformat(str(when))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=_dt.timezone.utc)
    return round((_dt.datetime.now(_dt.timezone.utc) - at).total_seconds() / 86400, 1)


def reset() -> None:
    """Forget the loaded index (tests, a refresh in this process)."""
    with _lock:
        _state.update(index=None, manifest=None, next=0.0, loading=False)


# --- the daily refresh (Phase 3) -------------------------------------------------------------


def refresh(force: bool = False) -> int:
    """Download each list (at most once a day), keep it with its provenance, and rebuild the index
    when one changed. Returns the number of lists downloaded now. Never raises: a failure keeps
    the last index (said)."""
    try:
        return _refresh(force)
    except Exception as e:  # noqa: BLE001 - a refresh must never stop Phase 3
        observe_error(
            "open_blocklists",
            "refresh_failed",
            err=type(e).__name__,
            note="the blocklist index was not rebuilt (the last one is used; the manifest is "
            "untouched); check S3 access to link-lists/ (manifest.json unreadable?) and the "
            "log above",
        )
        return 0


def _refresh(force: bool) -> int:
    store = _store()
    manifest = _manifest(store) or {}
    if not force and _tried_today(manifest):
        return 0
    sources = _kept_sources(manifest)
    before = {n: m.get("sha256") for n, m in sources.items()}
    psl = manifest.get("psl") or None
    fetched = _download_all(store, sources)
    new_psl = _keep(store, "psl", PSL, psl) or psl
    if sources and _changed(manifest, sources, before, psl, new_psl):
        manifest = _rebuilt(store, manifest, sources, new_psl, fetched)
    else:  # unchanged: the copies are the same, their fetch times are today's
        manifest.update(sources=sources, psl=new_psl)
    manifest["attempted_at"] = utc_now_iso()
    if store.write_json("manifest.json", manifest) is False:  # last: it names the index
        return fetched  # refused (alerted centrally): not recorded, so not reported as current
    _say_if_stale(manifest)
    return fetched


def _tried_today(manifest: Dict[str, Any]) -> bool:
    tried = _age_days(manifest.get("attempted_at"))
    return tried is not None and tried * 24 < REFRESH_HOURS


def _rebuilt(
    store: Any,
    manifest: Dict[str, Any],
    sources: Dict[str, Dict[str, Any]],
    psl: Optional[Dict[str, Any]],
    fetched: int,
) -> Dict[str, Any]:
    """The new manifest after the index is rebuilt (the previous index file is kept)."""
    previous = str(manifest.get("index_file") or "")
    new = _write_index(store, sources, psl, fetched)
    _prune_indexes(store, [new["index_file"], previous])
    return new


def _changed(
    manifest: Dict[str, Any],
    sources: Dict[str, Dict[str, Any]],
    before: Dict[str, Any],
    psl: Optional[Dict[str, Any]],
    new_psl: Optional[Dict[str, Any]],
) -> bool:
    """The index must be rebuilt: a list's or the suffix list's content changed, the list order
    changed, or there is no index yet."""
    return bool(
        any(m.get("sha256") != before.get(n) for n, m in sources.items())
        or (new_psl and new_psl.get("sha256") != (psl or {}).get("sha256"))
        or manifest.get("order") != list(SOURCES)
        or not manifest.get("index_file")
    )


def _kept_sources(manifest: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The manifest's list copies still in ``SOURCES`` (a dropped list goes)."""
    raw = manifest.get("sources")
    if not isinstance(raw, dict):
        return {}
    return {
        n: m
        for n, m in raw.items()
        if n in SOURCES and isinstance(m, dict) and m.get("file")
    }


def _download_all(store: Any, sources: Dict[str, Dict[str, Any]]) -> int:
    """Download each list into ``store`` and note it in ``sources``; the number downloaded."""
    fetched = 0
    for name, spec in SOURCES.items():
        meta = _keep(store, name, spec, sources.get(name))
        if meta is not None:
            sources[name] = meta
            fetched += 1
    return fetched


def _keep(
    store: Any, name: str, spec: Dict[str, str], previous: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Download one file and keep it (its provenance), or None (said; the last copy stays). The
    same bytes as the last copy only refresh its ``fetched_at`` (no new copy)."""
    body = _download(name, spec["url"])
    if body is None:
        return None
    sha = sha256_hex(body)  # of the bytes as served
    if previous and previous.get("sha256") == sha and previous.get("file"):
        return {**previous, "fetched_at": utc_now_iso()}
    text = body.decode("utf-8", errors="replace")
    entries = len(parse(text)) if name != "psl" else len(suffix_rules(text)[0])
    why = _implausible(entries, (previous or {}).get("entries"))
    if why:
        _failed(name, why)
        return None
    path = f"{name}/{utc_today_iso()}.txt"
    store.write_bytes(path, body)
    return {
        "url": spec["url"],
        "licence": spec["licence"],
        "home": spec["home"],
        "fetched_at": utc_now_iso(),
        "sha256": sha,
        "entries": entries,
        "file": path,
    }


def _implausible(entries: int, before: Any) -> Optional[str]:
    if entries < _MIN_ENTRIES:
        return f"only {entries} entries (truncated or changed?)"
    if entries > _MAX_ENTRIES:
        return f"{entries} entries (more than {_MAX_ENTRIES}: not the list that was reviewed)"
    if isinstance(before, int) and before > 0:
        change = abs(entries - before) / before
        if change > _MAX_CHANGE:
            return (
                f"{entries} entries against {before} last time (changed by "
                f"{change:.0%}: held - if the change is real, delete its manifest entry)"
            )
    return None


def _download(name: str, url: str) -> Optional[bytes]:
    """The file's bytes, read to the end (capped, a total deadline), or None (said). The URL is one
    of ours (``SOURCES``, ``PSL``), never a found link, so it is fetched directly - the link check
    cannot be asked about the lists it is built from; redirects are not followed."""
    import requests

    deadline = time.monotonic() + _DEADLINE_S
    try:
        with requests.get(
            url,
            timeout=(_CONNECT_S, _READ_S),
            stream=True,
            allow_redirects=False,
            headers={"User-Agent": "SecondWorldWarAsData-linkcheck/1.0"},
        ) as resp:
            if resp.status_code != 200:
                _failed(name, f"HTTP {resp.status_code}")
                return None
            body = bytearray()
            for chunk in resp.iter_content(1024 * 1024):
                body += chunk
                if len(body) > _MAX_BYTES or time.monotonic() > deadline:
                    _failed(
                        name,
                        f"larger than {_MAX_BYTES} bytes or slower than {_DEADLINE_S} s",
                    )
                    return None
    except Exception as e:  # noqa: BLE001 - said; the last copy is kept
        _failed(name, type(e).__name__)
        return None
    return bytes(body)


def _failed(name: str, why: str) -> None:
    observe(
        "open_blocklists",
        "download_failed",
        status="warn",
        list=name,
        why=why[:160],
        note=f"its last copy is used; if this repeats for {STALE_DAYS} days it is said "
        "stale (check egress to its host, or whether the list moved: "
        "open_blocklists.SOURCES)",
    )


def _manifest(store: Any) -> Optional[Dict[str, Any]]:
    """The kept manifest, or None when there is none YET (a missing file / S3 key). Any other
    failure (throttling, access denied, a corrupt file) RAISES: reading it as "none yet" would
    reset the plausibility baseline and forget the kept copies. ``refresh`` alerts and keeps
    the current list."""
    from src.utils.aws_clients import is_s3_not_found

    try:
        m = store.read_json("manifest.json")
    except FileNotFoundError:
        return None
    except Exception as e:
        if is_s3_not_found(e):
            return None
        raise
    if not isinstance(m, dict):
        raise ValueError("manifest.json is not a JSON object")
    return m


def _verified(store: Any, meta: Dict[str, Any]) -> str:
    """A kept file's text, checked against its recorded sha256 (a changed copy is refused)."""
    body = store.read_bytes(meta["file"])
    if sha256_hex(body) != meta.get("sha256"):
        raise ValueError(f"{meta['file']} is not the copy its manifest entry describes")
    return body.decode("utf-8", errors="replace")


def _write_index(
    store: Any,
    sources: Dict[str, Dict[str, Any]],
    psl: Optional[Dict[str, Any]],
    fetched: int,
) -> Dict[str, Any]:
    rules = suffix_rules(_verified(store, psl)) if psl else None
    if rules is None:
        observe(
            "open_blocklists",
            "no_suffix_list",
            status="warn",
            note=(
                "the Public Suffix List is not kept yet, so a listed public suffix "
                "covers the sites under it this run; see "
                "open_blocklists.download_failed list=psl"
            ),
        )
    index = build_index(
        {n: parse(_verified(store, m)) for n, m in sources.items()}, rules
    )
    data = index_text(index).encode("ascii")
    sha = sha256_hex(data)
    store.write_bytes(
        f"index-{sha[:16]}.txt", data
    )  # the manifest naming it is written last
    manifest = {
        "built_at": utc_now_iso(),
        "domains": len(index[0]),
        "index_sha256": sha,
        "index_file": f"index-{sha[:16]}.txt",
        "order": list(SOURCES),
        "sources": sources,
        "psl": psl,
    }
    _prune(store, [*sources.values(), *([psl] if psl else [])])
    reset()
    observe(
        "open_blocklists",
        "refreshed",
        status="ok",
        fetched=fetched,
        domains=len(index[0]),
        exact=sum(1 for m in index[1] if m & _EXACT),
        sources=",".join(f"{n}:{m.get('entries')}" for n, m in sorted(sources.items())),
    )
    return manifest


def _prune(store: Any, used_meta: List[Dict[str, Any]]) -> None:
    """Dated copies older than ``_KEEP_DAYS`` go (the ones the index uses always stay)."""
    used = {m["file"] for m in used_meta}
    cutoff = (
        _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=_KEEP_DAYS)
    ).strftime("%Y-%m-%d")
    for name in [*SOURCES, "psl"]:
        for path in store.list_files(name, "*.txt"):
            if path not in used and Path(path).name[:10] < cutoff:
                store.delete(path)


def _prune_indexes(store: Any, keep: List[str]) -> None:
    """Index files other than the current and the previous one go (a reader may still hold the
    previous manifest for a moment)."""
    for path in store.list_files("", "index-*.txt"):
        if Path(path).name not in keep:
            store.delete(path)
