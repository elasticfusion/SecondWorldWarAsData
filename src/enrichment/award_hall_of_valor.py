"""Hall of Valor (valor.militarytimes.com) — direct award-citation source.

The largest public database of US valor citations (Medal of Honor + all service
crosses complete, Silver Star partial). Verified accessible from our IP
(HTTP 200, nginx) with a permissive robots.txt (`Disallow:` empty + sitemap), so
polite direct fetching is allowed. (Contrast valor.defense.gov, which is
Akamai-IP-blocked and carries no citation text anyway — see AWARD_SOURCING.md.)

Access shape (verified 2026-10-02):
- Search: ``GET /?s=<name>`` (WordPress) → HTML listing recipient links.
- Recipient page: ``/recipient/recipient-<id>/`` → the person's awards, each with
  its citation text.

Politeness: one shared rate limiter (>= 1 request/second), on-disk cache so a
re-run makes no repeat calls, descriptive User-Agent. Verification-not-
fabrication: a citation is returned only when the recipient page's name matches
the queried person AND (if given) the award matches.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections import Counter
from html import unescape
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import quote_plus

from src.enrichment.award_sources import AwardCitation, today_iso
from src.enrichment.award_polite_source import PoliteSource
from src.utils.file_lock import _get_file_lock
from src.utils.observe import observe_warn_counted
from src.utils.text_utils import normalize_name

logger = logging.getLogger(__name__)

_BASE = "https://valor.militarytimes.com"

# Run summary. A surname search returns many people who are not the one queried, so a rejected
# page is the normal outcome, not an alert: it is counted here and reported once per run.
_run_counts: Counter = Counter()
_run_counts_lock = threading.Lock()


def _count(event: str) -> None:
    with _run_counts_lock:
        _run_counts[event] += 1


def run_summary(reset: bool = False) -> dict:
    """{event: count} for this run (``name_not_verified`` = pages of a different person rejected).
    The phase logs it once at its end; ``reset`` starts the next run."""
    with _run_counts_lock:
        out = dict(_run_counts)
        if reset:
            _run_counts.clear()
    return out


def log_run_summary(reset: bool = True) -> dict:
    """Log the run summary at INFO (nothing when empty) and return it."""
    out = run_summary(reset=reset)
    if out:
        logger.info("Hall of Valor run summary: %s", out)
    return out


# Normalize common award-name variants so an entity's award string matches the
# site's award labels.
_AWARD_ALIASES = {
    "dsc": "Distinguished Service Cross",
    "distinguished service cross": "Distinguished Service Cross",
    "moh": "Medal of Honor",
    "medal of honor": "Medal of Honor",
    "navy cross": "Navy Cross",
    "silver star": "Silver Star",
}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


def _canonical_award(award: str) -> str:
    # Strip trailing parentheticals/suffixes the site appends (e.g.
    # "Medal of Honor (Posthumously)", "Silver Star (1st Oak Leaf Cluster)") so the
    # award matches the entity's plain award string + the alias table.
    base = re.sub(r"\s*\([^)]*\)\s*$", "", award or "").strip()
    base = re.sub(r"\s*-\s*(posthumous(ly)?)\s*$", "", base, flags=re.I).strip()
    return _AWARD_ALIASES.get(_norm(base), base)


class HallOfValorSource(PoliteSource):
    """An :class:`AwardCitationSource` backed by valor.militarytimes.com."""

    name = "Military Times Hall of Valor"

    def __init__(
        self,
        cache_dir: Path,
        session: Any = None,
        storage: Any = None,
        source_id: str = "us_hall_of_valor",
        crawl_delay: float = 1.1,
        extra_headers: Optional[dict] = None,
    ):
        super().__init__(
            cache_dir,
            source_id=source_id,
            crawl_delay=crawl_delay,
            session=session,
            storage=storage,
        )
        self._extra_headers = extra_headers

    def _get(self, url: str) -> Optional[str]:
        # One fetch per URL at a time: the on-disk cache file is written non-atomically by
        # PoliteSource, so a second worker thread asking for the same URL (e.g. a search page for a
        # shared surname) could read a half-written cache file. Holding a per-URL lock makes the
        # second caller wait and then hit the finished cache (also saves the duplicate request).
        key = Path("hall_of_valor_url") / hashlib.sha256(url.encode()).hexdigest()
        with _get_file_lock(key):
            return self.polite_get(url, extra_headers=self._extra_headers)

    def _recipient_urls(self, name: str) -> List[str]:
        html = self._get(f"{_BASE}/?s={quote_plus(name)}")
        if not html:
            return []
        urls = re.findall(
            r'href="(https://valor\.militarytimes\.com/recipient/recipient-\d+/)"',
            html,
        )
        # De-dupe, preserve order; cap to a few candidates (politeness + relevance).
        seen: set = set()
        out: List[str] = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                out.append(u)
        return out[:5]

    def _citations_from_page(
        self, url: str, html: str, want_name: str, want_award: str
    ) -> List[AwardCitation]:
        """Build matching AwardCitations from one recipient page (name/award/WWII filtered)."""
        page_name = self._page_name(html)
        if not page_name:
            _count("page_name_missing")
            observe_warn_counted(
                "award_hall_of_valor",
                "page_name_missing",
                key=("no_title",),
                url=url,
                note="A Hall of Valor recipient page has no parsable <title>, so the recipient "
                "cannot be verified and no citation was attached. The page layout may have "
                "changed: compare the page with _page_name() and fix the title pattern",
            )
            return []
        if not _names_match(want_name, page_name):
            _count("name_not_verified")
            logger.debug(
                "Hall of Valor page %s is %r, not a full-name match for %r: not attached",
                url,
                page_name,
                want_name,
            )
            return []  # wrong/unverifiable recipient: do not attach
        results: List[AwardCitation] = []
        for award_name, citation in self._parse_awards(html):
            if want_award and _canonical_award(award_name) != want_award:
                continue
            if not citation:
                continue
            if not _is_wwii_citation(citation):
                continue  # not a WWII award (e.g. a same-name recipient's 1898 MoH)
            results.append(
                AwardCitation(
                    citation_text=citation,
                    source_name=self.name,
                    source_url=url,
                    retrieved_date=today_iso(),
                    award=_canonical_award(award_name),
                    # Full-name match with the recipient page (see _names_match) +
                    # (optional) award matched.
                    verified=True,
                )
            )
        return results

    def lookup(self, person_name: str, award_hint: str = "") -> List[AwardCitation]:
        want_award = _canonical_award(award_hint) if award_hint else ""
        want_name = person_name
        results: List[AwardCitation] = []
        for url in self._recipient_urls(person_name):
            html = self._get(url)
            if not html:
                continue
            results.extend(self._citations_from_page(url, html, want_name, want_award))
        return results

    @staticmethod
    def _page_name(html: str) -> str:
        m = re.search(r"<title>([^<]+?)\s*-\s*Hall of Valor", html, re.I)
        return unescape(m.group(1)).strip() if m else ""

    @staticmethod
    def _parse_awards(html: str):
        """Yield (award_name, citation_text) pairs from a recipient page.

        Real structure (verified): each citation is prose of the form
        "...takes pleasure in presenting the <AWARD> to <rank/name> ... for
        <gallantry language> ... in action ...". The award name is embedded in the
        "presenting the <AWARD> to" phrase; multiple blocks appear per recipient.
        Strip tags to prose, split on the preamble, extract (award, citation).
        """
        prose = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        prose = unescape(re.sub(r"<[^>]+>", " ", prose))
        prose = re.sub(r"\s+", " ", prose).strip()

        starts = [
            m.start() for m in re.finditer(r"presenting the .{3,60}? to ", prose, re.I)
        ]
        if not starts:
            return
        starts.append(len(prose))
        for i in range(len(starts) - 1):
            block = prose[starts[i] : starts[i + 1]].strip()
            am = re.search(r"presenting the (.{3,60}?) to ", block, re.I)
            award = am.group(1).strip() if am else ""
            cite = _extract_citation(block)
            if award and cite:
                yield award, cite


def _is_wwii_citation(citation: str) -> bool:
    """True if the citation plausibly describes a WWII-era award. WWII window is
    1939-1945 with slack (1937-1946) for Sino-Japanese / early-Pacific / occupation
    actions. Rule: accept if a WWII-era year appears; REJECT if year(s) appear but
    none is WWII-era (e.g. a same-name recipient's 1898 Spanish-American War MoH);
    accept when no year is present (don't over-reject undated prose)."""
    years = [int(y) for y in re.findall(r"\b(1[89]\d\d)\b", citation or "")]
    if not years:
        return True
    return any(1937 <= y <= 1946 for y in years)


def _extract_citation(prose: str) -> str:
    """Return the citation sentence(s) from a prose block, or '' if none looks like
    a citation. Citations typically contain 'for ... in action' / 'gallantry' /
    'extraordinary heroism' / 'conspicuous'."""
    low = prose.lower()
    if len(prose) < 60:
        return ""
    markers = (
        "for extraordinary heroism",
        "for conspicuous gallantry",
        "for gallantry",
        "in action",
        "distinguished himself",
        "distinguished herself",
        "intrepidity",
    )
    if not any(m in low for m in markers):
        return ""
    # Trim to the citation portion: start at the first marker.
    starts = [low.find(m) for m in markers if low.find(m) >= 0]
    begin = min(starts) if starts else 0
    return prose[begin:][:4000].strip()


_RANKS = frozenset(
    "general lieutenant colonel major captain sergeant corporal private admiral commander "
    "ensign seaman lt gen col maj capt sgt cpl pfc pvt adm cdr ltjg lt. gen. col. maj. capt. "
    "brigadier field marshal first second staff master technical chief petty officer "
    "warrant sergeant-major mr dr".split()
)
_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})


def _name_parts(name: str) -> Optional[tuple]:
    """(first, middles, last, suffix) of a normalised name with leading ranks stripped, or
    None when fewer than two name tokens remain (a single token cannot be a full name).
    """
    toks = normalize_name(name or "").split()
    suffix = ""
    if toks and toks[-1] in _SUFFIXES:
        suffix = toks.pop()
    while len(toks) > 2 and toks[0] in _RANKS:
        toks.pop(0)
    if len(toks) < 2:
        return None
    return toks[0], toks[1:-1], toks[-1], suffix


def _middles_consistent(ma: list, mb: list) -> bool:
    """Middle names agree when either side has none, or when each pair of middle tokens is equal
    or one is the initial of the other. Differing middles (John A. Smith vs John B. Smith) are
    different people."""
    if not ma or not mb:
        return True
    return all(
        x == y or x[:1] == y[:1] and 1 in (len(x), len(y)) for x, y in zip(ma, mb)
    )


def _names_match(a: str, b: str) -> bool:
    """FULL-name match between the queried name and the recipient page name.

    Rule (normalised via normalize_name, leading ranks stripped): first name and surname must be
    equal in FULL (an initial is never enough, so "A. Murphy" != "Audie Murphy"); middle names
    must be consistent when both sides have one (equal, or one is the other's initial) and
    are ignored when only one side has one; a Jr/Sr/III suffix must agree when both have one.
    Same surname + same first initial is NOT a match: that attached another person's citation.
    """
    pa, pb = _name_parts(a), _name_parts(b)
    if pa is None or pb is None:
        return False
    if pa[0] != pb[0] or pa[2] != pb[2]:
        return False
    if pa[3] and pb[3] and pa[3] != pb[3]:
        return False
    return _middles_consistent(pa[1], pb[1])
