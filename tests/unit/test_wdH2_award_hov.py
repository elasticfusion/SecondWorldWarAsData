"""H2: Hall of Valor URL recognition, unverifiable-citation memory, alias keep, fetch counting,
periodic safety re-check, unreadable stored page warning."""

import hashlib
import json
from datetime import date, timedelta

import pytest

from scripts import reverify_award_citations as mod
from src.enrichment import award_hall_of_valor as hov
from src.enrichment.award_hall_of_valor import (
    MATCH_RULE,
    HallOfValorSource,
    _is_hov_citation,
    is_hov_url,
    recent_unverifiable_reason,
    reverify_person_citations,
)

URL = "https://valor.militarytimes.com/recipient/recipient-1/"
NAME = HallOfValorSource.name


def _html(title):
    return (
        f"<html><head><title>{title} - Hall of Valor: Silver Star</title></head></html>"
    )


def _src(tmp_path, page=None, fetch=None):
    s = HallOfValorSource(tmp_path / "c", session=object())
    if page is not None:
        k = tmp_path / "c" / f"{hashlib.sha256(URL.encode()).hexdigest()[:16]}.html"
        k.write_text(page)
    s.fetched = []

    def _get(url):
        s.fetched.append(url)
        return fetch

    s._get = _get
    return s


def _person(name="Audie Murphy", aliases=None, **award):
    a = {
        "award": "Silver Star",
        "citation_text": "for gallantry in action",
        "source_name": NAME,
        "source_url": URL,
        "retrieved_date": "2026-01-01",
        "verified": True,
    }
    a.update(award)
    p = {"name": name, "military_awards": [a]}
    if aliases is not None:
        p["biographical_profile"] = {"aliases": aliases}
    return p


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    hov.run_summary(reset=True)
    monkeypatch.setattr(hov, "observe_warn_counted", lambda *a, **k: None)


# 1. URL parsing
@pytest.mark.parametrize(
    "url,ok",
    [
        (URL, True),
        ("https://valor.militarytimes.com", True),
        ("https://valor.militarytimes.com.evil.com/recipient/recipient-1/", False),
        ("https://valor.militarytimes.com@evil.com/", False),
        ("https://user:pw@valor.militarytimes.com/x", False),
        ("http://valor.militarytimes.com/x", False),
        ("https://valor.militarytimes.com:8443/x", False),
        ("https://evil.com/?https://valor.militarytimes.com/", False),
        ("https://www.valor.militarytimes.com/x", False),
        ("", False),
        (None, False),
    ],
)
def test_is_hov_url(url, ok):
    assert is_hov_url(url) is ok


def test_lookalike_url_is_not_a_hov_citation_and_not_fetched(tmp_path):
    bad = "https://valor.militarytimes.com.evil.com/recipient/recipient-1/"
    award = {"citation_text": "x", "source_url": bad, "source_name": "Other"}
    assert _is_hov_citation(award) is False
    # a HoV-named award with a foreign URL is flagged, never fetched
    p = _person(source_url=bad)
    src = _src(tmp_path, fetch=_html("Audie Murphy"))
    assert reverify_person_citations(p, [src]) == {"unverifiable": 1}
    assert src.fetched == []
    assert p["military_awards"][0]["sourcing_attempts"][0]["reason"] == "foreign_url"


# 2. unverifiable memory
def test_unverifiable_not_refetched_within_window(tmp_path):
    p = _person()
    src = _src(tmp_path, fetch=None)
    assert reverify_person_citations(p, [src]) == {"unverifiable": 1}
    a = p["military_awards"][0]
    att = a["sourcing_attempts"][0]
    assert (
        att["outcome"] == "citation_unverifiable"
        and att["reason"] == "page_unavailable"
    )
    assert att["attempted_date"] and att["source_url"] == URL
    assert reverify_person_citations(p, [src]) == {"already_flagged": 1}
    assert src.fetched == [URL] and len(a["sourcing_attempts"]) == 1
    assert hov.run_summary()["reverify_already_flagged"] == 1


def test_unverifiable_retried_after_window_updates_entry(tmp_path):
    p = _person()
    src = _src(tmp_path, fetch=None)
    reverify_person_citations(p, [src])
    a = p["military_awards"][0]
    old = (date.today() - timedelta(days=hov.UNVERIFIABLE_RETRY_DAYS + 1)).isoformat()
    a["sourcing_attempts"][0]["attempted_date"] = old
    assert recent_unverifiable_reason(a, URL) is None
    assert reverify_person_citations(p, [src]) == {"unverifiable": 1}
    assert src.fetched == [URL, URL]
    assert len(a["sourcing_attempts"]) == 1  # refreshed in place
    assert a["sourcing_attempts"][0]["attempted_date"] != old


def test_name_not_full_flag_rechecked_when_name_is_fixed(tmp_path):
    p = _person(name="Murphy")
    src = _src(tmp_path, page=_html("Audie Murphy"))
    assert reverify_person_citations(p, [src]) == {"unverifiable": 1}
    assert reverify_person_citations(p, [src]) == {"already_flagged": 1}
    p["name"] = "Audie Murphy"  # fixed: free to re-check at once
    assert reverify_person_citations(p, [src]) == {"ok": 1}
    assert p["military_awards"][0]["match_rule"] == MATCH_RULE


# 3. aliases
def test_alias_match_keeps_citation(tmp_path):
    p = _person(name="Bud Smith", aliases=["Harold Smith"])
    src = _src(tmp_path, page=_html("Harold Smith"))
    assert reverify_person_citations(p, [src]) == {"ok": 1}
    a = p["military_awards"][0]
    assert a["match_rule"] == MATCH_RULE and a["citation_text"]
    assert hov.run_summary()["reverified_ok_via_alias"] == 1


def test_top_level_alias_and_no_alias_match_still_removes(tmp_path):
    p = _person(name="Bud Smith")
    p["aliases"] = ["Harold Smith"]
    assert reverify_person_citations(
        p, [_src(tmp_path, page=_html("Harold Smith"))]
    ) == {"ok": 1}
    p2 = _person(name="Bud Smith", aliases=["Hal Smith", "Harold Jones"])
    assert reverify_person_citations(
        p2, [_src(tmp_path / "x", page=_html("Harold Smith"))]
    ) == {"removed": 1}


def test_single_token_name_with_full_alias_is_checked(tmp_path):
    p = _person(name="Bud", aliases=["Harold Smith"])
    assert reverify_person_citations(
        p, [_src(tmp_path, page=_html("Harold Smith"))]
    ) == {"ok": 1}


# 4. real fetches only
def test_polite_fetches_count_network_only(tmp_path, monkeypatch):
    s = HallOfValorSource(tmp_path / "c", session=object())
    monkeypatch.setattr(
        HallOfValorSource, "polite_get", lambda self, url, **kw: "<html>"
    )
    mod._count_reads(s)
    k = tmp_path / "c" / f"{hashlib.sha256(URL.encode()).hexdigest()[:16]}.html"
    k.write_text("cached")
    s._get(URL)  # disk-cache hit
    assert s.counts["polite_fetches"] == 0
    s._get(URL + "other")  # miss: a real fetch
    assert s.counts["polite_fetches"] == 1


def test_dry_run_documented():
    assert "real polite web" in mod.__doc__ and "fetch cache" in mod.__doc__
    with pytest.raises(SystemExit):
        mod.main(["--help"])


def test_help_mentions_dry_run_fetches(capsys):
    with pytest.raises(SystemExit):
        mod.main(["--help"])
    assert "real polite web fetches" in capsys.readouterr().out.replace("\n", " ")


# 5. periodic safety re-check
def test_write_guard_rechecks_every_n_writes_and_seconds(monkeypatch):
    calls = []
    g = mod._WriteGuard(lambda: calls.append(1))
    t = [1000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: t[0])
    for _ in range(mod.SAFETY_EVERY_WRITES):
        g.before_write()
    assert len(calls) == 1  # first write only
    g.before_write()
    assert len(calls) == 2  # after N writes
    t[0] += mod.SAFETY_EVERY_SECONDS + 1
    g.before_write()
    assert len(calls) == 3  # after the interval
    mod._WriteGuard(None).before_write()  # local run: no safety, no error


# 6. unreadable stored copy
def test_unreadable_stored_page_is_counted_warning(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        hov, "observe_warn_counted", lambda s, e, **kw: seen.append((e, kw["key"]))
    )

    class Bad:
        def exists(self, p):
            return True

        def read_bytes(self, p):
            raise OSError("boom")

    s = HallOfValorSource(tmp_path / "c", session=object(), storage=Bad())
    assert s._cached_page(URL) is None
    assert seen == [("stored_page_unreadable", ("OSError",))]
    assert hov.run_summary()["stored_page_unreadable"] == 1


def test_script_exit_zero_for_already_flagged(tmp_path, monkeypatch):
    out = tmp_path / "data" / "output" / "people"
    out.mkdir(parents=True)
    p = {"PersonID": "01ARZ3NDEKTSV4RRFFQ69G5FA1", **_person(name="Murphy")}
    (out / "01ARZ3NDEKTSV4RRFFQ69G5FA1.json").write_text(json.dumps(p))
    args = [
        "--local",
        str(tmp_path / "data"),
        "--apply",
        "--report",
        str(tmp_path / "r.json"),
    ]
    monkeypatch.setattr(HallOfValorSource, "polite_get", lambda self, url, **kw: None)
    assert mod.main(args) == 1  # NEW failure
    assert mod.main(args) == 0  # already flagged
    assert json.loads((tmp_path / "r.json").read_text())["already_flagged"]
