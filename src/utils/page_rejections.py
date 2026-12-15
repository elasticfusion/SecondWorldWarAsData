"""Permanent page rejections and the automatic site ban (owner 2026-12-12, TODO "Degraded search
engines" item 5: "a permanent cache of banned, non-relevant URLs").

* A page rejected for an entity (its title / snippet, or its own text, judged NOT about the entity)
  stays rejected for that (entity, page) for good (``PERMANENT_DAYS``; the relevance verdict cache
  keeps a NO for 90 days and keys it on the entity's context too). The page is identified by
  ``page_identity.page_key``. It is never rejected for anyone else: it may be about someone else.
* A SITE (``url_registry.site_of``) whose pages were read and rejected for ``ban_after`` different
  entities, and none of whose pages was ever accepted, joins the permanent site denylist
  (``url_registry.exclude_domain``) with an operator notice that says how to lift it
  (``scripts/lift_site_ban.py``). Only rejections of a page's own text count (a title / snippet NO
  is a guess from a search result line, and a good site returns many pages about namesakes);
  sites under an exempt suffix (``exempt``: .gov, .mil, .edu, wikipedia.org by default, plus every
  site ``open_blocklists`` never lists: archive.org, ibiblio.org, gutenberg.org, hathitrust.org, ...)
  are never banned. A ban also needs the one-off ``lift_site_ban.py --backfill-accepted`` to have
  run in the environment (``BACKFILL_MARK``): sites with pages accepted before the ban existed are
  otherwise unknown as accepted. A site whose name is not a plain host name is never banned
  automatically (its name goes into a shell command in the notice). Distinct entities are counted with the shared cache's atomic counters, so two tasks
  rejecting pages of one site for the same entity count it once.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Iterable, Optional

from src.utils.observe import observe, observe_warn_counted, publish_alert

PERMANENT_DAYS = 3650  # "permanent": the 10-year window of the other permanent records
REJECTED = "openserp_rejected"  # (entity, page) -> why it was rejected
SITE_ENTITY = (
    "openserp_site_rejected_by"  # counter per (site, entity): 1 = a new entity
)
SITE_COUNT = "openserp_site_rejections"  # counter per site: different entities rejected
SITE_ACCEPTED = "openserp_site_accepted"  # a site with a page accepted: never banned
DEFAULT_BAN_AFTER = 5  # owner-confirmed 2026-12-15 (TODO 692 item 5)
DEFAULT_EXEMPT = (".gov", ".mil", ".edu", "wikipedia.org")
LIFT_COMMAND = "scripts/lift_site_ban.py"
BACKFILL_MARK = (
    "__backfilled__"  # the SITE_ACCEPTED row the one-off backfill writes last
)
_PLAIN_HOST = re.compile(
    r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"
)


def _page_ref(entity_key: str, url: str) -> Optional[str]:
    from src.utils.page_identity import page_key

    page = page_key(url)
    if not entity_key or not page:
        return None
    return json.dumps(["entity", entity_key, page], ensure_ascii=False)


def is_rejected(entity_key: str, url: str) -> bool:
    """True when the page was rejected for this entity before (a cache read; unknown -> False,
    so the page is judged again rather than lost)."""
    from src.utils.search_cache import _get_backend, _make_key

    ref = _page_ref(entity_key, url)
    return bool(ref) and _get_backend().get(_make_key(REJECTED, ref)) is not None


def reject(
    entity_key: str,
    url: str,
    why: str,
    *,
    page_read: bool,
    ban_after: int = DEFAULT_BAN_AFTER,
    exempt: Iterable[str] = DEFAULT_EXEMPT,
) -> None:
    """Record the page as rejected for the entity, for good. ``page_read``: its own text was
    judged, so the rejection counts toward the site ban."""
    from src.utils.search_cache import _get_backend, _make_key

    ref = _page_ref(entity_key, url)
    if not ref:
        return
    try:
        _get_backend().put(_make_key(REJECTED, ref), why[:40], ttl_days=PERMANENT_DAYS)
    except (
        Exception
    ) as e:  # noqa: BLE001 - not kept: the page is judged again later (paid)
        observe_warn_counted(
            "page_rejections",
            "write_failed",
            key=(type(e).__name__,),
            err=type(e).__name__,
            note="a page rejection was not kept, so the page is judged again for this entity "
            "next run (paid Grok). Check the api-cache table access",
        )
        return
    if page_read:
        _count_for_site(entity_key, url, max(1, int(ban_after)), tuple(exempt))


def accept(url: str) -> bool:
    """A page of the site was accepted: the site is never banned automatically. True when it is
    recorded (or was already: one read, no write)."""
    from src.utils.url_registry import site_of

    site = site_of(url)
    return bool(site) and (is_accepted(site) or _mark_accepted(site))


def _mark_accepted(site: str) -> bool:
    from src.utils.search_cache import _get_backend, _make_key

    backend = _get_backend()
    try:
        backend.put(_make_key(SITE_ACCEPTED, site), "1", ttl_days=PERMANENT_DAYS)
        # the DynamoDB backend says a failed write as an outage and returns: read it back
        return backend.get(_make_key(SITE_ACCEPTED, site)) is not None
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "page_rejections",
            "accept_write_failed",
            key=(type(e).__name__,),
            err=type(e).__name__,
            note="a site's accepted page was not recorded, so the site could be banned after "
            f"rejections for other entities (lift with {LIFT_COMMAND}). Check the api-cache "
            "table access",
        )
        return False


def is_accepted(site: str) -> bool:
    from src.utils.search_cache import _get_backend, _make_key

    return bool(site) and _get_backend().get(_make_key(SITE_ACCEPTED, site)) is not None


def mark_backfilled() -> bool:
    """The one-off backfill of accepted sites ran in this environment (bans may start)."""
    return _mark_accepted(BACKFILL_MARK)


def _is_exempt(site: str, exempt: tuple) -> bool:
    from src.utils.config import load_config
    from src.utils.open_blocklists import exclusions

    suffixes = (*exempt, *exclusions(load_config().get("link_safety") or {}))
    return any(
        site == s.lstrip(".") or site.endswith(s if s.startswith(".") else "." + s)
        for s in suffixes
        if s
    )


def _count_for_site(entity_key: str, url: str, ban_after: int, exempt: tuple) -> None:
    from src.utils.search_cache import bump_counter
    from src.utils.url_registry import site_of

    site = site_of(url)
    if not site or _is_exempt(site, exempt):
        return
    # 1 only for the first rejection of this site for this entity (atomic: one task wins)
    if bump_counter(SITE_ENTITY, json.dumps([site, entity_key]), PERMANENT_DAYS) != 1:
        return
    entities = bump_counter(SITE_COUNT, site, PERMANENT_DAYS)
    if entities < ban_after or is_accepted(site):
        return
    _ban(site, entities, ban_after)


def _may_ban(site: str, entities: int) -> bool:
    """A plain host name in an environment whose accepted sites were backfilled (else said)."""
    if not _PLAIN_HOST.fullmatch(site):
        observe_warn_counted(
            "page_rejections",
            "site_not_banned_odd_name",
            key=(site,),
            every=1000,
            site=site,
            entities=entities,
            note="the site's name is not a plain host name, so it is not banned automatically. "
            "Look at its finds and ban it by hand in the URL-review page if it is junk",
        )
        return False
    if not is_accepted(BACKFILL_MARK):
        observe_warn_counted(
            "page_rejections",
            "backfill_missing",
            key=("backfill",),
            site=site,
            entities=entities,
            note=f"no site is banned until the accepted sites are backfilled once: run "
            f"python {LIFT_COMMAND} --backfill-accepted (AWS_PROFILE, CACHE_TABLE set)",
        )
        return False
    return True


def _ban(site: str, entities: int, ban_after: int) -> None:
    from src.utils.url_registry import (
        DenylistUnreadable,
        exclude_domain,
        is_domain_excluded,
    )

    if not _may_ban(site, entities):
        return
    try:
        if is_domain_excluded(site):
            return  # banned already (by a reviewer or an earlier rejection)
    except DenylistUnreadable:
        return  # said (a DynamoDB failure); the next rejection of the site tries again
    reason = (
        f"pages rejected for {entities} different entities, none accepted (automatic site "
        f"ban at {ban_after}, page_rejections)"
    )
    if not exclude_domain(site, reason=reason, source="page_rejections"):
        observe(
            "page_rejections",
            "site_ban_failed",
            status="warn",
            site=site,
            entities=entities,
            note="the site was not added to the denylist, so its pages keep being judged (paid "
            "Grok). Check the api-cache table access; the next rejection of the site tries again",
        )
        return
    lift = f"python {LIFT_COMMAND} {shlex.quote(site)}"
    observe(
        "page_rejections",
        "site_banned",
        status="warn",
        site=site,
        entities=entities,
        ban_after=ban_after,
        note=f"no page of this site is searched or judged any more. If the site is a good "
        f"source, lift the ban: {lift}",
    )
    publish_alert(
        f"OpenSERP: site {site} banned automatically",
        f"The site {site} was added to the permanent site denylist: its pages were read and "
        f"rejected for {entities} different entities and none was ever accepted (threshold "
        f"openserp.site_ban_entities = {ban_after}).\n\nIts pages are no longer searched or "
        f"judged, and re-checks of approved finds on it are skipped. If it is a good source, lift the ban (it is then never banned "
        f"automatically again):\n  AWS_PROFILE=wwii CACHE_TABLE=<env>-wwii-api-cache {lift}",
        attempts=3,
    )
