"""TODO 692 item 5: a page rejected for an entity stays rejected for that (entity, page) for good;
a site whose pages' own text was rejected for N different entities, none accepted, joins the
permanent denylist with an actionable notice; a page rejected for one entity is never rejected for
another."""

import importlib.util
import logging
from pathlib import Path

import pytest

from src.enrichment import openserp_enrichment as oe
from src.utils import page_rejections as pr
from src.utils import search_cache, url_registry

A, B = "people#01HAAAAAAAAAAAAAAAAAAAAAAA", "people#01HBBBBBBBBBBBBBBBBBBBBBBB"
URL = "https://namesakes.example/john-merrill-footballer"


@pytest.fixture
def denylist(monkeypatch):
    banned = {}
    monkeypatch.setattr(url_registry, "is_domain_excluded", lambda s: s in banned)

    def exclude(site, reason="", source=""):
        banned[site] = (reason, source)
        return True

    monkeypatch.setattr(url_registry, "exclude_domain", exclude)
    alerts = []
    monkeypatch.setattr(
        pr, "publish_alert", lambda s, m, **k: alerts.append((s, m)) or True
    )
    assert pr.mark_backfilled()
    return banned, alerts


@pytest.fixture
def ttls(monkeypatch):
    """The TTL of every cache write (the writes still happen)."""
    seen = []
    backend = search_cache._get_backend()
    real_put = backend.put

    def put(k, v, ttl_days=30):
        seen.append(ttl_days)
        real_put(k, v, ttl_days=ttl_days)

    monkeypatch.setattr(backend, "put", put)
    return seen


def _script():
    spec = importlib.util.spec_from_file_location(
        "lift_site_ban",
        Path(__file__).resolve().parent.parent / "scripts/lift_site_ban.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.use_dynamodb = (
        lambda: True
    )  # the tests' private local cache stands in for the table
    return mod


def _entity(n: int) -> str:
    return f"people#01H{n:023d}"


def _reject_n(site_url: str, n: int, ban_after: int = 5) -> None:
    for i in range(n):
        pr.reject(
            _entity(i), f"{site_url}{i}", "page", page_read=True, ban_after=ban_after
        )


class _Grok:
    pass


# ---- page_rejections ----------------------------------------------------------------------


def test_a_rejection_is_for_that_entity_only():
    pr.reject(A, URL, "page", page_read=False)
    assert pr.is_rejected(A, URL)
    assert not pr.is_rejected(B, URL)  # it may be about someone else
    assert not pr.is_rejected("", URL)


def test_a_rejection_is_kept_for_good(ttls):
    pr.reject(A, URL, "page", page_read=False)
    assert ttls == [pr.PERMANENT_DAYS]


def test_a_site_is_banned_after_n_entities(denylist, caplog):
    banned, alerts = denylist
    with caplog.at_level(logging.WARNING):
        for n in range(4):
            pr.reject(
                _entity(n), f"https://namesakes.example/p{n}", "page", page_read=True
            )
            # the same entity again does not count twice
            pr.reject(
                _entity(n), f"https://namesakes.example/q{n}", "page", page_read=True
            )
        assert not banned
        pr.reject(_entity(9), "https://namesakes.example/p9", "page", page_read=True)
    assert banned["namesakes.example"][1] == "page_rejections"
    assert len(alerts) == 1 and "lift_site_ban.py namesakes.example" in alerts[0][1]
    assert "re-checks of approved finds" in alerts[0][1]
    assert "OBSERV page_rejections.site_banned" in caplog.text
    # banned once: a sixth entity sends no second notice
    pr.reject(_entity(10), "https://namesakes.example/p10", "page", page_read=True)
    assert len(alerts) == 1


def test_no_ban_before_the_backfill(monkeypatch, caplog):
    banned = {}
    monkeypatch.setattr(url_registry, "is_domain_excluded", lambda s: False)
    monkeypatch.setattr(
        url_registry, "exclude_domain", lambda s, **k: banned.setdefault(s, 1)
    )
    with caplog.at_level(logging.WARNING):
        _reject_n("https://bad.example/", 3, ban_after=2)
    assert not banned
    assert "OBSERV page_rejections.backfill_missing" in caplog.text
    assert "--backfill-accepted" in caplog.text


def test_an_odd_site_name_is_never_banned(denylist, caplog):
    banned, alerts = denylist
    with caplog.at_level(logging.WARNING):
        for n in range(3):
            pr._count_for_site(_entity(n), "https://x$(id).evil.example/p", 2, ())
    assert not banned and not alerts
    assert "OBSERV page_rejections.site_not_banned_odd_name" in caplog.text


def test_title_rejections_never_ban_a_site(denylist):
    banned, _ = denylist
    for n in range(8):
        pr.reject(
            _entity(n), f"https://namesakes.example/p{n}", "title", page_read=False
        )
    assert not banned


def test_a_site_with_an_accepted_page_is_never_banned(denylist):
    banned, _ = denylist
    assert pr.accept("https://namesakes.example/the-right-merrill")
    _reject_n("https://namesakes.example/p", 8)
    assert not banned


@pytest.mark.parametrize(
    "url",
    [
        "https://history.army.mil/x",
        "https://en.wikipedia.org/wiki/X",
        "https://x.edu/y",
        "https://www.ibiblio.org/hyperwar/x",  # never listed by open_blocklists either
        "https://archive.org/details/x",
    ],
)
def test_exempt_sites_are_never_banned(denylist, url):
    banned, _ = denylist
    _reject_n(url, 8, ban_after=2)
    assert not banned


def test_exempt_suffix_is_a_whole_label():
    assert pr._is_exempt("army.mil", (".mil",))
    assert pr._is_exempt("en.wikipedia.org", ("wikipedia.org",))
    assert not pr._is_exempt("notwikipedia.org", ("wikipedia.org",))
    assert not pr._is_exempt("namesakes.example", ())


def test_a_failed_ban_is_said_and_tried_again(denylist, monkeypatch, caplog):
    _, alerts = denylist
    monkeypatch.setattr(url_registry, "exclude_domain", lambda *a, **k: False)
    with caplog.at_level(logging.WARNING):
        _reject_n("https://bad.example/", 3, ban_after=2)
    assert caplog.text.count("OBSERV page_rejections.site_ban_failed") == 2
    assert not alerts


def test_an_unreadable_denylist_bans_nothing(denylist, monkeypatch):
    def unreadable(_s):
        raise url_registry.DenylistUnreadable("x")

    monkeypatch.setattr(url_registry, "is_domain_excluded", unreadable)
    calls = []
    monkeypatch.setattr(url_registry, "exclude_domain", lambda *a, **k: calls.append(a))
    _reject_n("https://bad.example/", 3, ban_after=2)
    assert not calls


def test_accept_reads_before_it_writes(ttls):
    assert pr.accept("https://good.example/a") and len(ttls) == 1
    assert pr.accept("https://good.example/b") and len(ttls) == 1


# ---- the operator script ------------------------------------------------------------------


def test_the_lift_script_accepts_then_lifts(monkeypatch):
    mod = _script()
    lifted = []
    monkeypatch.setattr(url_registry, "is_domain_excluded", lambda s: True)
    monkeypatch.setattr(
        url_registry, "lift_domain_exclusion", lambda s: lifted.append(s) or True
    )
    assert mod.main(["https://www.namesakes.example/p1"]) == 0
    assert lifted == ["namesakes.example"] and pr.is_accepted("namesakes.example")
    monkeypatch.setattr(url_registry, "lift_domain_exclusion", lambda s: False)
    assert mod.main(["other.example"]) == 1
    # a failed accept lifts nothing (the site would be banned again)
    lifted.clear()
    monkeypatch.setattr(
        url_registry, "lift_domain_exclusion", lambda s: lifted.append(s) or True
    )
    monkeypatch.setattr(pr, "accept", lambda s: False)
    assert mod.main(["third.example"]) == 1 and not lifted


def test_the_lift_script_says_an_unreadable_denylist(monkeypatch):
    def unreadable(_s):
        raise url_registry.DenylistUnreadable("x")

    monkeypatch.setattr(url_registry, "is_domain_excluded", unreadable)
    assert _script().main(["fourth.example"]) == 1


def test_backfill_marks_sites_with_finds_accepted(monkeypatch):
    mod = _script()
    events = [
        {"provider": "openserp-find", "endpoint": "https://www.good.example/a"},
        {"provider": "nara", "endpoint": "https://other.example/b"},
        {"provider": "openserp-find", "endpoint": ""},
    ]
    monkeypatch.setattr("src.enrichment.fetch_review.load_events", lambda: (events, 2))
    assert mod.main(["--backfill-accepted"]) == 1
    assert not pr.is_accepted(pr.BACKFILL_MARK)  # bans stay off until it succeeds
    monkeypatch.setattr("src.enrichment.fetch_review.load_events", lambda: (events, 0))
    assert mod.main(["--backfill-accepted"]) == 0
    assert pr.is_accepted("good.example") and not pr.is_accepted("other.example")
    assert pr.is_accepted(pr.BACKFILL_MARK)


def test_the_script_needs_the_cache_table(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "lift_site_ban_real",
        Path(__file__).resolve().parent.parent / "scripts/lift_site_ban.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("CACHE_TABLE", raising=False)
    assert mod.main(["--backfill-accepted"]) == 2
    assert not pr.is_accepted(pr.BACKFILL_MARK)


def test_the_script_uses_a_private_aws_config(monkeypatch, tmp_path):
    from src.utils import config as cfg

    spec = importlib.util.spec_from_file_location(
        "lift_site_ban_real2",
        Path(__file__).resolve().parent.parent / "scripts/lift_site_ban.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    repo_cfg = tmp_path / "config.yaml"
    repo_cfg.write_text("paths: {}\napi: {}\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "_CONFIG_PATH", repo_cfg)
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setitem(search_cache._backend, "b", object())
    assert mod.use_dynamodb()
    assert cfg._CONFIG_PATH != repo_cfg
    aws = cfg.load_config()["aws"]
    assert aws["enabled"] is True and aws["cache_table"] == "dev-wwii-api-cache"
    assert repo_cfg.read_text(encoding="utf-8") == "paths: {}\napi: {}\n"
    assert "b" not in search_cache._backend


def test_lift_domain_exclusion_deletes_the_row(monkeypatch):
    deleted = []

    class T:
        def delete_item(self, Key):
            deleted.append(Key)

    monkeypatch.setattr(url_registry, "_table", lambda: T())
    assert url_registry.lift_domain_exclusion("https://www.bad.example/x")
    assert deleted == [{"cache_key": url_registry._excludedomain_key("bad.example")}]


# ---- the OpenSERP flow --------------------------------------------------------------------


def test_a_title_no_is_kept_for_good_with_its_context(monkeypatch, ttls):
    asked = []

    def ask(prompt, system, client, kind, parse):
        asked.append(prompt)
        return "NO"

    monkeypatch.setattr(oe, "_ask_verdicts", ask)
    assert not oe._verify_result(
        "Merrill FC", "John W. Merrill", _Grok(), url=URL, entity_key=A
    )
    assert ttls == [pr.PERMANENT_DAYS]
    assert not oe._verify_result(
        "Merrill FC", "John W. Merrill", _Grok(), url=URL, entity_key=A
    )
    assert len(asked) == 1
    # a new context (e.g. an alias) asks again: a title NO is a guess from one result line
    oe._verify_result("Merrill FC", "J. W. Merrill", _Grok(), url=URL, entity_key=A)
    assert len(asked) == 2
    # nor is it a page rejection (the page's own text was not read)
    assert not pr.is_rejected(A, URL)


def test_a_yes_keeps_the_retention_window(monkeypatch, ttls):
    monkeypatch.setattr(oe, "_ask_verdicts", lambda *a: "YES")
    assert oe._verify_result(
        "Merrill", "John W. Merrill", _Grok(), url=URL, entity_key=A
    )
    assert ttls == [oe._URL_FETCH_RETENTION_DAYS]


def test_a_batched_no_is_kept_for_good(monkeypatch, ttls):
    monkeypatch.setattr(oe, "_ask_verdicts", lambda *a: ["NO", "YES"])
    monkeypatch.setattr(oe, "_trace_batch", lambda *a: None)
    results = [{"title": "a", "url": URL}, {"title": "b", "url": URL + "2"}]
    out = oe._verify_results_batch("John W. Merrill", results, _Grok(), entity_key=A)
    assert out == [False, True]
    assert sorted(ttls) == sorted([pr.PERMANENT_DAYS, oe._URL_FETCH_RETENTION_DAYS])


def test_known_verdict_never_writes(monkeypatch):
    from src.utils.search_cache import cache_result

    key = oe._verify_key("John W. Merrill", "t", URL, A)
    cache_result("openserp_verify", key, "NO", positive_days=90)
    monkeypatch.setattr(
        search_cache._get_backend(), "put", lambda *a, **k: pytest.fail("a write")
    )
    assert oe._known_verdict(key, A, URL) == "NO"
    assert oe._known_verdict(oe._verify_key("other", "t", URL, A), A, URL) is None
    assert oe._known_verdict(oe._verify_key("other", "t", URL), "", URL) is None


def test_the_planner_does_not_ask_about_a_rejected_page(monkeypatch):
    from src.utils.find_queue import Origin

    origin = Origin(
        entity_type="people", entity_id="01HAAAAAAAAAAAAAAAAAAAAAAA", book="b"
    )
    monkeypatch.setattr(oe, "_find_known", lambda *a: False)
    monkeypatch.setattr(oe.find_queue, "is_queueable", lambda u: True)
    r = {"url": URL}
    assert oe._would_ask(r, origin, None, "John W. Merrill")
    pr.reject(A, URL, "page", page_read=False)
    assert not oe._would_ask(r, origin, None, "John W. Merrill")


def test_a_page_rejected_by_its_text_is_never_fetched_again(monkeypatch):
    fetched = []
    monkeypatch.setattr(oe, "_verify_result", lambda *a, **k: True)

    def summarize(url, context, client, provenance=None):
        fetched.append(url)
        return oe._NOT_ABOUT_SENTINEL

    monkeypatch.setattr(oe, "_summarize_url_page", summarize)
    counted = []
    monkeypatch.setattr(pr, "_count_for_site", lambda e, u, n, ex: counted.append(n))
    assert oe.process_positive_url(URL, "t", "s", "ctx", _Grok(), entity_key=A) is None
    assert pr.is_rejected(A, URL) and counted == [5]
    assert oe.process_positive_url(URL, "t", "s", "ctx", _Grok(), entity_key=A) is None
    assert fetched == [URL]


def test_an_unreliable_page_is_rejected_but_never_counts_for_a_ban(monkeypatch):
    monkeypatch.setattr(oe, "_verify_result", lambda *a, **k: True)
    monkeypatch.setattr(
        oe, "_summarize_url_page", lambda *a, **k: oe._UNRELIABLE_SENTINEL
    )
    monkeypatch.setattr(pr, "_count_for_site", lambda *a: pytest.fail("counted"))
    assert oe.process_positive_url(URL, "t", "s", "ctx", _Grok(), entity_key=A) is None
    assert pr.is_rejected(A, URL)


def test_an_unreliable_page_is_not_relevant_in_the_registry(monkeypatch):
    seen = []
    monkeypatch.setattr(
        oe, "_finalize_url", lambda u, r, relevant, c: seen.append(relevant)
    )
    oe._record_summary(URL, object(), oe._UNRELIABLE_SENTINEL, "ctx", {})
    assert seen == [False]


def test_no_entity_no_rejection(monkeypatch):
    monkeypatch.setattr(oe, "_verify_result", lambda *a, **k: True)
    monkeypatch.setattr(
        oe, "_summarize_url_page", lambda *a, **k: oe._NOT_ABOUT_SENTINEL
    )
    assert oe.process_positive_url(URL, "t", "s", "ctx", _Grok(), entity_key="") is None
    assert not pr.is_rejected("", URL)


def test_a_summarized_page_accepts_its_site(monkeypatch):
    monkeypatch.setattr(oe, "_verify_result", lambda *a, **k: True)
    monkeypatch.setattr(oe, "_summarize_url_page", lambda *a, **k: "About Merrill.")
    monkeypatch.setattr(oe.find_pages, "keep", lambda *a, **k: {"page_kept": False})
    monkeypatch.setattr(oe, "_with_document", lambda r, h: r)
    assert oe.process_positive_url(URL, "t", "s", "ctx", _Grok(), entity_key=A)
    assert pr.is_accepted("namesakes.example")


def test_bad_site_ban_settings_fall_back(monkeypatch, caplog):
    monkeypatch.setattr(
        oe,
        "_openserp_cfg",
        lambda: {"site_ban_entities": "x", "site_ban_exempt": "gov"},
    )
    with caplog.at_level(logging.WARNING):
        assert oe._site_ban_settings() == (pr.DEFAULT_BAN_AFTER, pr.DEFAULT_EXEMPT)
    assert "bad_site_ban_exempt" in caplog.text
