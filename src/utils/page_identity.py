"""Which PAGE a URL is, so a page found before is not found again (owner 2026-12-11).

Owner: "we wouldn't want to duplicate any of those findings if we found them before". A search
result is skipped when the entity's record already cites the page anywhere (a Phase 2 Wikipedia
biography, an award's source, an image's source page, ...) - ``record_pages`` - or when any finder
already queued it for that entity (``openserp_enrichment._find_known``).

``page_key`` is the page, not the address: the URL's identity (``clean_url``), except that a
Wikipedia article is its language and title, whatever the form - ``/wiki/Anthony_McAuliffe``,
the revision permalink Phase 2 cites (``/w/index.php?title=Anthony_McAuliffe&oldid=...``), the
mobile host (``en.m.wikipedia.org``) or the percent-encoded title are the same page.
"""

from __future__ import annotations

from typing import Any, FrozenSet, Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

_WIKIPEDIA = ".wikipedia.org"
_MAX_DEPTH = 8  # a record is shallow; deeper is not walked
_MAX_URLS = 2000  # the URLs read from one record
_ID_FIELDS = (
    "PersonID",
    "PlaceID",
    "GroupID",
    "PeopleGroupID",
    "BibliographyID",
    "EventID",
)


def _wikipedia_key(host: str, path: str, query: str) -> Optional[str]:
    lang = host[: -len(_WIKIPEDIA)].split(".")[0]
    title = ""
    if path.startswith("/wiki/"):
        title = path[len("/wiki/") :]
    elif path == "/w/index.php":
        title = dict(parse_qsl(query)).get("title", "")
    title = unquote(title).replace("_", " ").strip()
    if not lang or not title:
        return None
    # MediaWiki: the first letter of a title is case-insensitive, the rest is not
    return f"wikipedia:{lang}:{title[:1].upper()}{title[1:]}"


def page_key(url: str) -> Optional[str]:
    """The page ``url`` is (None: not a safe http(s) URL)."""
    from src.utils.url_hygiene import clean_url

    clean = clean_url(url) if isinstance(url, str) else None
    if not clean:
        return None
    parts = urlsplit(clean)
    host = parts.hostname or ""
    if host.endswith(_WIKIPEDIA):
        return _wikipedia_key(host, parts.path, parts.query) or clean
    return clean


def _urls_in(record: Any) -> List[str]:
    """Every http(s) string in ``record`` (a JSON record), shallowest first - a record's own
    citations sit near its top, long mention lists deeper - at most ``_MAX_URLS``, ``_MAX_DEPTH``
    deep. Hitting either cap is said (``_say_capped``): a URL not read may be found again.
    """
    urls, cap = _walk(record)
    if cap:
        _say_capped(cap, record)
    return urls


def _walk(record: Any) -> Tuple[List[str], str]:
    """(the URLs, "" or the cap that stopped the walk: "urls" / "depth")."""
    from collections import deque

    queue = deque([(record, 0)])
    urls: List[str] = []
    cap = ""
    while queue:
        node, depth = queue.popleft()
        if _is_url(node):
            if len(urls) >= _MAX_URLS:
                return urls, "urls"
            urls.append(node)
        elif isinstance(node, (dict, list)) and depth < _MAX_DEPTH:
            queue.extend((v, depth + 1) for v in _children(node))
        elif isinstance(node, (dict, list)) and node:
            cap = "depth"  # something left unread (an empty one is not)
    return urls, cap


def _is_url(node: Any) -> bool:
    return isinstance(node, str) and node.startswith(("http://", "https://"))


def _children(node: Any) -> Iterable[Any]:
    return node.values() if isinstance(node, dict) else node


def _say_capped(cap: str, record: Any) -> None:
    from src.utils.observe import observe_warn_counted

    rid = ""
    if isinstance(record, dict):
        rid = next((str(record[k]) for k in _ID_FIELDS if record.get(k)), "")[:26]
    observe_warn_counted(
        "page_identity",
        "record_capped",
        key=(cap,),
        note=f"a record was read only to its {cap} cap (_MAX_URLS {_MAX_URLS}, _MAX_DEPTH "
        f"{_MAX_DEPTH}), so a page it cites beyond that may be found again (one Grok request "
        "and a review item). Raise the cap in src/utils/page_identity.py if this repeats",
        cap=cap,
        record=rid,
    )


def record_pages(record: Any) -> FrozenSet[str]:
    """The ``page_key`` of every http(s) URL anywhere in ``record`` (a JSON record)."""
    return frozenset(k for k in map(page_key, _urls_in(record)) if k)


def on_record(url: str, pages: FrozenSet[str]) -> bool:
    """Whether ``url`` is a page already in ``pages`` (``record_pages``)."""
    key = page_key(url)
    return bool(key) and key in pages
