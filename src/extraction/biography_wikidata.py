"""The Wikidata steps of a person's biography enrichment (TODO "Biography provenance, identity and
languages" items 6 and 10; the fetching and parsing is ``wikidata_person``).

After Grokipedia and English Wikipedia were asked, a person whose English Wikipedia page is known
gets, from that page's Wikidata item:

1. a "Wikidata" source entry - its structured facts, recorded like any source (no Grok call);
2. the identity check of every other source's entry against Wikidata's birth / death year;
3. a "Wikipedia (native language)" source entry - the item's article in the language of the
   person's (non-English-speaking) citizenship, extracted by the same prompt, its values in
   English (``translated``), its language and the start of its own text kept.

Each is a lookup of its own (``biography_lookups``): found / not_found / failed, the same rules as
the other sources. An outage is ``failed``, never ``not_found``.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from src.extraction import wikidata_person as wd
from src.utils.clock import utc_today_iso
from src.utils.observe import observe_warn_counted

_NATIVE_CACHE = "wikipedia_article_native"
_NATIVE_CACHE_BYTES = 300_000  # under DynamoDB's 400 KB item limit
_BASIS = "the Wikidata item of the person's accepted English Wikipedia page"


def wikidata_steps(
    person_name: str,
    bio_profile: Dict[str, Any],
    grok_client: Any,
    due: List[str],
) -> bool:
    """Run the due Wikidata steps for one person, and the identity check whenever any source was
    asked this pass. True when a source gave data. Never raises (but a batch-collected
    extraction): a failure records the due steps as failed, asked again next run."""
    from src.grok_client import BatchModeCollecting

    try:
        return _steps(person_name, bio_profile, grok_client, due)
    except BatchModeCollecting:
        raise
    except (
        Exception
    ) as e:  # noqa: BLE001 - one person's odd item must not lose its other data
        observe_warn_counted(
            "biographies",
            "wikidata_step_failed",
            key=(type(e).__name__,),
            person=person_name[:60],
            err=type(e).__name__,
            note="the Wikidata / native-language step raised; recorded as failed, asked again "
            "next run (the other sources' data is kept). If it repeats, open the person's "
            "Wikidata item and fix src/extraction/wikidata_person for that data",
        )
        _record_all(bio_profile, due, "failed")
        return False


def _record_all(bio_profile: Dict[str, Any], due: List[str], result: str) -> None:
    """Record ``result`` for each due step not already recorded today (a step that finished
    before another one failed keeps its own result)."""
    from src.extraction import biography_sources as bs

    today = utc_today_iso()
    done = bs.lookups(bio_profile)
    for source in (wd.SOURCE, wd.NATIVE):
        if source in due and (done.get(source) or {}).get("asked_at") != today:
            bs.record_lookup(bio_profile, source, result, None, today)


def _steps(
    person_name: str, bio_profile: Dict[str, Any], grok_client: Any, due: List[str]
) -> bool:
    asked = [s for s in (wd.SOURCE, wd.NATIVE) if s in due]
    if not asked and not _asked_today(bio_profile):
        return False
    found = _item_facts(person_name, bio_profile, asked)
    if found is None:
        return False  # an outage: the due steps are recorded failed
    qid, facts = found
    added = _record_due(person_name, bio_profile, grok_client, asked, qid, facts)
    if (
        facts
    ):  # after every source of this pass is recorded: a re-asked one is checked too
        wd.identity_check(
            bio_profile.get("biography_sources") or [], facts, person_name
        )
    return added


def _record_due(person_name, bio_profile, grok_client, asked, qid, facts) -> bool:
    today = utc_today_iso()
    added = False
    if wd.SOURCE in asked:
        added = _record_wikidata(person_name, bio_profile, facts, qid, today)
    if wd.NATIVE in asked:
        native = _record_native(person_name, bio_profile, grok_client, facts, today)
        added = native or added
    return added


def _item_facts(
    person_name: str, bio_profile: Dict[str, Any], asked: List[str]
) -> Optional[tuple]:
    """(qid, facts) of the person's item - (None, None) without one - or None after an outage
    (the due steps then recorded failed: a page unknown because Wikipedia was down is not a
    missing page)."""
    from src.extraction import biography_sources as bs
    from src.utils.search_cache import TRANSIENT

    qid = _person_qid(person_name, bio_profile)
    if qid is TRANSIENT or (qid is None and _wikipedia_failed(bio_profile)):
        _record_all(bio_profile, asked, bs.FAILED)
        return None
    facts = wd.person_facts(qid, person_name) if qid else None
    if facts is TRANSIENT:
        _record_all(bio_profile, asked, bs.FAILED)
        return None
    return qid, facts


def _asked_today(bio_profile: Dict[str, Any]) -> bool:
    """A page source was asked this pass (its entry is then checked against Wikidata); the
    Wikidata steps' own lookups do not count (a same-day re-run would fetch again for nothing).
    """
    from src.extraction import biography_sources as bs

    today = utc_today_iso()
    return any(
        lk.get("asked_at") == today
        for source, lk in bs.lookups(bio_profile).items()
        if source not in (wd.SOURCE, wd.NATIVE)
    )


def _wikipedia_failed(bio_profile: Dict[str, Any]) -> bool:
    from src.extraction import biography_sources as bs

    lk = bs.lookups(bio_profile).get("Wikipedia") or {}
    return lk.get("result") == bs.FAILED


# ---- which item ----------------------------------------------------------------------------------


def _person_qid(person_name: str, bio_profile: Dict[str, Any]) -> Any:
    """The Wikidata item of the person's English Wikipedia page: from this pass's page, else from
    the recorded Wikipedia entry's page title (one pageprops request). None without a page,
    ``TRANSIENT`` on an outage."""
    from src.extraction import enrich_biographies as eb

    with eb._bio_cache_lock:
        meta = dict(eb._wikipedia_pages.get(person_name) or {})
    if wd.valid_qid(meta.get("wikidata")):
        return meta["wikidata"]
    title = meta.get("title") or _recorded_wikipedia_title(bio_profile)
    return _qid_of_title(title, person_name) if title else None


def _recorded_wikipedia_title(bio_profile: Dict[str, Any]) -> Optional[str]:
    for s in bio_profile.get("biography_sources") or []:
        if (
            isinstance(s, dict)
            and s.get("source") == "Wikipedia"
            and s.get("page_title")
        ):
            return str(s["page_title"])[:300]
    return None


def _qid_of_title(title: str, person_name: str) -> Any:
    from src.utils.search_cache import TRANSIENT
    from src.utils.wikimedia_client import WIKIPEDIA_API, wikimedia_json_or_transient

    data = wikimedia_json_or_transient(
        "wikipedia",
        WIKIPEDIA_API,
        {
            "action": "query",
            "titles": title,
            "prop": "pageprops",
            "ppprop": "wikibase_item",
            "redirects": "1",
        },
        person_name,
        summary="wikibase_item",
    )
    if data is TRANSIENT:
        return TRANSIENT
    for page_id, page in ((data or {}).get("query", {}).get("pages") or {}).items():
        qid = (
            (page.get("pageprops") or {}).get("wikibase_item")
            if page_id != "-1"
            else None
        )
        if wd.valid_qid(qid):
            return qid
    return None


def _wikipedia_confidence(person_name: str, bio_profile: Dict[str, Any]) -> Any:
    """The English Wikipedia match's confidence: the item is that page's."""
    from src.extraction import enrich_biographies as eb

    with eb._bio_cache_lock:
        meta = eb._wikipedia_pages.get(person_name) or {}
    if meta.get("confidence") is not None:
        return meta["confidence"]
    for s in bio_profile.get("biography_sources") or []:
        if isinstance(s, dict) and s.get("source") == "Wikipedia":
            return s.get("confidence")
    return None


# ---- 1. the Wikidata entry -----------------------------------------------------------------------


def _record_wikidata(
    person_name: str,
    bio_profile: Dict[str, Any],
    facts: Optional[Dict[str, Any]],
    qid: Optional[str],
    today: str,
) -> bool:
    from src.extraction import biography_sources as bs
    from src.extraction import enrich_biographies as eb

    data = wd.answer(facts) if facts else {}
    if not data or not qid:
        bs.record_lookup(bio_profile, wd.SOURCE, bs.NOT_FOUND, None, today)
        return False
    page = wd.item_url(qid, (facts or {}).get("revision"))
    data.update(
        _source=wd.SOURCE,
        _source_url=page,
        _page_title=qid,
        _retrieved_at=today,
        _confidence=_wikipedia_confidence(person_name, bio_profile),
        _confidence_basis=_BASIS,
        _source_text="\n".join(wd.statement_lines(facts or {})),
    )
    added = eb._merge_enrichment(bio_profile, data)
    bs.record_lookup(
        bio_profile, wd.SOURCE, bs.FOUND if added else bs.NOT_FOUND, page, today
    )
    return added


# ---- 3. the native-language article --------------------------------------------------------------


def native_enabled() -> bool:
    """``enrichment.native_wikipedia`` (default true): the native-language article is extracted
    (one Grok request per person whose citizenship is not English-speaking)."""
    from src.utils.config import load_config

    raw = (load_config().get("enrichment") or {}).get("native_wikipedia", True)
    return raw is not False


def _record_native(
    person_name: str,
    bio_profile: Dict[str, Any],
    grok_client: Any,
    facts: Optional[Dict[str, Any]],
    today: str,
) -> bool:
    from src.extraction import biography_sources as bs
    from src.extraction import enrich_biographies as eb
    from src.utils.search_cache import TRANSIENT
    from src.utils.wikimedia_client import PEOPLE, lookup_was_transient

    if not native_enabled():
        return False  # left unrecorded: switched back on, it is asked at once
    article = wd.native_article(facts) if facts else None
    if not article:
        bs.record_lookup(bio_profile, wd.NATIVE, bs.NOT_FOUND, None, today)
        return False
    lang, title = article
    got = native_text(lang, title, person_name)
    if got is TRANSIENT:
        bs.record_lookup(bio_profile, wd.NATIVE, bs.FAILED, None, today)
        return False
    meta, text = got if got else ({}, "")
    data = (
        eb.extract_biographical_data(
            person_name, text, f"Wikipedia ({lang})", grok_client
        )
        if text
        else None
    )
    if lookup_was_transient(PEOPLE, person_name, data):
        bs.record_lookup(bio_profile, wd.NATIVE, bs.FAILED, None, today)
        return False
    if not data:
        bs.record_lookup(bio_profile, wd.NATIVE, bs.NOT_FOUND, None, today)
        return False
    chars = eb._bio_text_chars()
    data.update(
        _source=wd.NATIVE,
        _source_url=meta.get("url"),
        _page_title=meta.get("title"),
        _retrieved_at=meta.get("retrieved_at"),
        _confidence=_wikipedia_confidence(person_name, bio_profile),
        _confidence_basis=f"the {lang} sitelink of {_BASIS}",
        _source_text=text[:chars],
        _language=wd.language_name(lang),
        _translated=True,
        _original_excerpt=wd.clean(text, 500),
    )
    page = meta.get("url")
    added = eb._merge_enrichment(bio_profile, data)
    bs.record_lookup(
        bio_profile, wd.NATIVE, bs.FOUND if added else bs.NOT_FOUND, page, today
    )
    return added


def native_text(lang: str, title: str, person_name: str) -> Any:
    """(page meta, text) of ``title`` on ``lang``'s Wikipedia, None when it has no text, or
    ``TRANSIENT``. Cached (``wikipedia_article_native``, key "<lang>:<title>")."""
    from src.extraction import enrich_biographies as eb
    from src.utils.search_cache import TRANSIENT, cache_result, get_cached
    from src.utils.wikimedia_client import wikimedia_json_or_transient

    key = f"{lang}:{title}"
    cached = get_cached(_NATIVE_CACHE, key)
    if cached == "NOT_FOUND":
        return None
    unpacked = _unpack(cached) if cached else None
    if unpacked:
        return unpacked
    base = f"https://{lang}.wikipedia.org/"
    api, params = eb._build_wikipedia_request(title, f"{base}w/api.php")
    data = wikimedia_json_or_transient(
        "wikipedia", api, params, person_name, summary=f"native={lang}"
    )
    if data is TRANSIENT:
        return TRANSIENT
    page = eb._extract_page(data or {}) or {}
    text = str(page.get("extract") or "")
    if not text.strip():
        cache_result(_NATIVE_CACHE, key, None)
        return None
    meta = eb.wikipedia_page_meta(page, base)
    cache_result(_NATIVE_CACHE, key, _pack(meta, text))
    return meta, text


def _pack(meta: Dict[str, Any], text: str) -> str:
    header = json.dumps(meta, sort_keys=True) + "\n"
    room = max(0, _NATIVE_CACHE_BYTES - len(header.encode("utf-8")))
    return header + text.encode("utf-8")[:room].decode("utf-8", errors="ignore")


def _unpack(cached: str) -> Any:
    header, _, text = str(cached).partition("\n")
    try:
        meta = json.loads(header)
    except ValueError:
        meta = None
    if not isinstance(meta, dict) or not text or not str(meta.get("url") or ""):
        observe_warn_counted(
            "biographies",
            "native_cache_unreadable",
            key=("native",),
            every=50,
            note="a cached native-language article could not be read; it is fetched again "
            "(Wikipedia is free). Many of these: check the wikipedia_article_native rows",
        )
        return None
    return meta, text
