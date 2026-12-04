"""WD8: licence check - government hosts only, per-site cached verdict, no blacklist writes,
verdict on the map record, one fetch per URL."""

import json
from pathlib import Path

import pytest

from src.extraction import openserp_maps as om
from src.extraction import search_external_maps as sem
from src.extraction.search_external_maps import VerificationUnavailable
from src.utils import search_cache


@pytest.fixture
def cache(monkeypatch):
    """The shared search cache, backed by a dict."""
    store = {}

    class B:
        def get(self, k):
            return store.get(k)

        def put(self, k, v, ttl_days=30):
            store[k] = (v, ttl_days)

    monkeypatch.setattr(search_cache, "_get_backend", lambda: B())
    monkeypatch.setattr(
        search_cache,
        "get_cached",
        lambda s, q: (store.get(search_cache._make_key(s, q)) or (None,))[0],
    )
    return store


class Grok:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def extract_json(self, **k):
        self.calls += 1
        return self.answer


@pytest.mark.parametrize(
    "host,expected",
    [
        ("www.loc.gov", True),
        ("nara.gov", True),
        ("NARA.GOV.", True),
        ("history.army.mil", False),
        ("evilgov.com", False),
        ("x.gov.evil.com", False),
        ("gov", False),
        ("", False),
        (None, False),
        ("dhc.westpoint.edu", False),
        ("harvard.edu", False),
        ("a..gov", False),
    ],
)
def test_only_real_gov_hosts_skip_the_check(host, expected):
    assert om._is_government_host(host) is expected


def test_edu_host_is_checked(monkeypatch, cache):
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("t" * 200, "https://u.edu/terms")
    )
    g = Grok({"non_commercial_allowed": False, "license": "All Rights Reserved"})
    v = om._check_license_terms("https://maps.u.edu/m", g)
    assert g.calls == 1 and v["allowed"] is False


def test_gov_host_is_public_domain_without_fetch_or_grok(monkeypatch, cache):
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: pytest.fail("fetched")
    )
    g = Grok({})
    v = om._check_license_terms("https://www.loc.gov:443/m", g)
    assert (
        v["allowed"]
        and v["license"] == "Public Domain (US Government host)"
        and g.calls == 0
    )


def test_verdict_is_judged_once_per_site_and_cached_90_days(monkeypatch, cache):
    fetched = []
    monkeypatch.setattr(
        om,
        "_find_license_text",
        lambda *a, **k: fetched.append(a[0]) or ("t" * 200, "https://x.org/terms"),
    )
    g = Grok({"non_commercial_allowed": False, "license": "ARR", "reason": "no"})
    v1 = om._check_license_terms("https://www.x.org/a", g)
    v2 = om._check_license_terms("https://x.org/b", g)
    assert g.calls == 1 and len(fetched) == 1 and v1 == v2
    ((raw, ttl),) = cache.values()
    assert ttl == 90
    assert set(json.loads(raw)) == {
        "allowed", "license", "reason", "terms_url", "asked_at",
    }  # fmt: skip
    assert v1["terms_url"] == "https://x.org/terms" and v1["reason"] == "no"


def test_unknown_and_unreadable_are_not_cached(monkeypatch, cache):
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("t" * 200, "https://x.org/t")
    )
    with pytest.raises(VerificationUnavailable):
        om._check_license_terms("https://x.org/a", Grok({}))
    monkeypatch.setattr(
        om,
        "_find_license_text",
        lambda *a, **k: (_ for _ in ()).throw(om.TermsUnreadable("u")),
    )
    assert om._check_license_terms("https://x.org/a", Grok({}))["allowed"] is False
    assert cache == {}


def test_no_licence_text_is_assumed_public_domain_and_cached(monkeypatch, cache):
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("", "https://x.org/m")
    )
    v = om._check_license_terms("https://x.org/m", Grok({}))
    assert v["allowed"] and v["license"].startswith("Public Domain (assumed")
    assert len(cache) == 1


def test_a_broken_cache_judges_again_and_warns(monkeypatch):
    class Dead:
        def get(self, k):
            raise RuntimeError("table down")

        def put(self, *a, **k):
            raise RuntimeError("table down")

    monkeypatch.setattr(search_cache, "_get_backend", lambda: Dead())
    warned = []
    import src.utils.observe as obs

    monkeypatch.setattr(
        obs, "observe_warn_counted", lambda *a, **k: warned.append(a[1]) or 1
    )
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("t" * 200, "https://x.org/t")
    )
    g = Grok({"non_commercial_allowed": True, "license": "CC0"})
    assert om._check_license_terms("https://x.org/a", g)["allowed"] is True
    assert warned == ["verdict_cache_unreadable", "verdict_cache_not_kept"]


def test_blacklist_file_is_never_written(monkeypatch, cache, tmp_path):
    assert not hasattr(om, "_add_to_blacklist")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("t" * 200, "https://x.org/t")
    )
    om._check_license_terms("https://x.org/a", Grok({"non_commercial_allowed": False}))
    assert not Path("config").exists()


def test_the_23_auto_added_entries_are_gone_and_static_ones_stay():
    text = Path("config/domain_blacklist.yaml").read_text()
    assert "(license rejected)" not in text and "# Blacklisted:" not in text
    import yaml

    bl = yaml.safe_load(text)["blacklist"]
    assert "ebay.com" in bl and "curtiswrightmaps.com" not in bl and len(bl) == 19


# --- the verdict lands on the map record ---------------------------------------------------


def test_apply_license_records_type_terms_url_and_reason():
    rec = {"license": "Unknown", "license_url": None}
    om._apply_license(
        rec,
        {
            "license": "CC-BY",
            "terms_url": "https://x.org/t",
            "reason": "r",
            "asked_at": "2026-12-04",
        },
    )
    assert rec == {
        "license": "CC-BY",
        "license_url": "https://x.org/t",
        "license_reason": "r",
        "license_checked_at": "2026-12-04",
    }
    rec2 = {"license": "Unknown", "license_url": None}
    om._apply_license(rec2, None)
    assert rec2 == {"license": "Unknown", "license_url": None}


def test_judge_returns_the_verdict(monkeypatch, tmp_path):
    monkeypatch.setattr(
        om,
        "_verify_map_relevance",
        lambda **k: (True, False, "https://x.org/i.png", {"d": 1}, "rid"),
    )
    v = {
        "allowed": True,
        "license": "CC0",
        "terms_url": "t",
        "reason": "r",
        "asked_at": "d",
    }
    monkeypatch.setattr(om, "_check_license_terms", lambda **k: v)
    monkeypatch.setattr(om, "_check_duplicate_map", lambda u, d: False)
    res = om._judge(
        {"url": "https://x.org/m", "title": "T"}, "P", None, "", None, 1, 1, tmp_path
    )
    assert res == ({"d": 1}, "rid", "https://x.org/i.png", v)
    monkeypatch.setattr(om, "_check_license_terms", lambda **k: {**v, "allowed": False})
    assert (
        om._judge(
            {"url": "https://x.org/m", "title": "T"},
            "P",
            None,
            "",
            None,
            1,
            1,
            tmp_path,
        )
        is None
    )


# --- one fetch per URL ---------------------------------------------------------------------


class Page:
    status_code = 200

    def __init__(self, text):
        self.text = text


def test_each_url_is_fetched_once_per_candidate(monkeypatch):
    from src.utils import url_hygiene

    seen = []

    def get(url, **k):
        seen.append(url)
        if url == "https://x.org/m":
            return Page('<a href="/terms">t</a> <footer>footer text</footer>')
        return type("R", (), {"status_code": 404, "text": ""})()

    monkeypatch.setattr(url_hygiene, "safe_get", get)
    monkeypatch.setattr(sem, "_host_gate", lambda u: sem._GATE_OK)
    # the link target 404s, the common paths 404, the footer re-reads the page
    text, found = om._find_license_text("https://x.org/m", 1, {})
    assert "footer text" in text and found == "https://x.org/m"
    assert len(seen) == len(
        set(seen)
    ), seen  # no URL twice (/terms was link AND common path)
    assert seen.count("https://x.org/m") == 1 and seen.count("https://x.org/terms") == 1


# ---- RC: honest basis, same-site licence links, shared hosts, scrubbed fields ----


def test_gov_reason_and_no_text_reason_name_the_basis(monkeypatch, cache):
    v = om._check_license_terms("https://www.loc.gov/m", Grok({}))
    assert v["reason"] == "US Government host (presumed)" and v["allowed"] is True
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("short", "https://x.org/m")
    )
    v = om._check_license_terms("https://x.org/m", Grok({}))
    assert v["license"] == "Public Domain (assumed: no licence stated)"
    assert v["reason"] == "terms page states no licence (owner rule 2026-12-04)"
    assert v["allowed"] is True


def test_real_grok_licence_is_recorded_as_grok_said(monkeypatch, cache):
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("t" * 200, "https://x.org/t")
    )
    g = Grok({"non_commercial_allowed": True, "license": "CC BY 4.0", "reason": "ok"})
    v = om._check_license_terms("https://x.org/m", g)
    assert v["license"] == "CC BY 4.0" and v["reason"] == "ok"


@pytest.mark.parametrize(
    "link,base,ok",
    [
        ("https://x.org/terms", "https://x.org", True),
        ("https://www.x.org/terms", "https://x.org", True),
        ("https://x.org/terms", "https://maps.x.org", True),  # parent domain
        ("https://evil.com/terms", "https://x.org", False),
        ("https://x.org.evil.com/terms", "https://x.org", False),
        ("https://sub.x.org/terms", "https://x.org", False),  # child is not a parent
        ("https://blogspot.com/terms", "https://a.blogspot.com", False),
        ("https://org/terms", "https://x.org", False),  # single label
    ],
)
def test_same_site(link, base, ok):
    assert om._same_site(link, base) is ok


def test_licence_link_to_another_host_is_not_followed():
    fetched = []

    def fetch(u):
        fetched.append(u)
        raise AssertionError("must not fetch")

    html = '<a href="https://evil.example/terms">Terms</a>'
    assert om._find_license_link(html, "https://x.org", 1, {}, fetch) == ("", "")
    assert fetched == []


def test_licence_link_on_same_host_is_followed():
    class R:
        text = "terms text"

    html = '<a href="https://x.org/terms">Terms</a>'
    got = om._find_license_link(html, "https://x.org", 1, {}, lambda u: R())
    assert got == ("terms text", "https://x.org/terms")


def test_shared_host_cache_key_includes_first_path_segment():
    assert om._verdict_key("https://www.x.org/a/b") == "x.org"
    assert (
        om._verdict_key("https://sites.google.com/site/Me/p")
        == "sites.google.com/site/me"
    )
    assert om._verdict_key("https://u.github.io/proj/x") == "u.github.io/proj/x"
    assert om._verdict_key("https://sites.google.com/") is None


def test_shared_host_publishers_get_separate_verdicts(monkeypatch, cache):
    monkeypatch.setattr(
        om,
        "_find_license_text",
        lambda *a, **k: ("t" * 200, "https://sites.google.com/t"),
    )
    g = Grok({"non_commercial_allowed": True, "license": "CC0"})
    om._check_license_terms("https://sites.google.com/site/a/m", g)
    om._check_license_terms("https://sites.google.com/site/b/m", g)
    assert g.calls == 2 and len(cache) == 2


def test_shared_host_without_segment_is_not_cached(monkeypatch, cache):
    monkeypatch.setattr(
        om, "_find_license_text", lambda *a, **k: ("t" * 200, "https://u.github.io/t")
    )
    g = Grok({"non_commercial_allowed": True, "license": "CC0"})
    om._check_license_terms("https://sites.google.com/", g)
    assert cache == {}


def test_verdict_fields_are_scrubbed_and_terms_url_cleaned():
    v = om._verdict(True, "CC\u202e0", "ok\u200b\nline", "https://x.org/t\u202e")
    assert v["license"] == "CC0" and v["reason"] == "ok line"
    assert v["terms_url"] == "https://x.org/t"  # bidi char scrubbed, then cleaned
    assert om._verdict(True, "a", "b", "javascript:alert(1)")["terms_url"] is None
    assert (
        om._verdict(True, "a", "b", "https://X.org:443/t")["terms_url"]
        == "https://x.org/t"
    )


def test_cached_verdict_is_scrubbed_on_read(cache):
    raw = json.dumps(
        {"allowed": True, "license": "P\u202ed", "reason": "r\u2028s",
         "terms_url": "https://x.org/t\u202e", "asked_at": "2026-01-01"}
    )  # fmt: skip
    cache[search_cache._make_key(om._VERDICT_SOURCE, "x.org")] = (raw, 90)
    v = om._cached_verdict("x.org")
    assert v["license"] == "Pd" and v["reason"] == "r s"
    assert v["terms_url"] == "https://x.org/t" and v["asked_at"] == "2026-01-01"


def test_apply_license_scrubs_the_record():
    rec = {}
    om._apply_license(
        rec,
        {"allowed": True, "license": "X\u202e", "reason": "a\u200bb",
         "terms_url": "https://x.org/t", "asked_at": "2026-01-01"},
    )  # fmt: skip
    assert rec["license"] == "X" and rec["license_reason"] == "ab"
    assert rec["license_url"] == "https://x.org/t"
