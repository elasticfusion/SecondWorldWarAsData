"""G3: citations attached under the older Hall of Valor rule are re-verified with the full-name
rule (match_rule marker, removal + provenance, unverifiable + warning, run summary, switch).
"""

import hashlib

import pytest

from src.enrichment import award_hall_of_valor as hov
from src.enrichment.award_hall_of_valor import (
    MATCH_RULE,
    HallOfValorSource,
    reverify_person_citations,
)
from src.extraction import enrich_biographies as eb

URL = "https://valor.militarytimes.com/recipient/recipient-1/"
NAME = HallOfValorSource.name


def _html(title):
    return (
        f"<html><head><title>{title} - Hall of Valor: Silver Star</title></head></html>"
    )


class _Storage:
    def __init__(self, files=None):
        self.files = files or {}

    def exists(self, p):
        return p in self.files

    def read_bytes(self, p):
        return self.files[p]


def _src(tmp_path, page=None, storage=None, fetch=None):
    s = HallOfValorSource(tmp_path / "c", session=object(), storage=storage)
    if page is not None:
        key = tmp_path / "c" / f"{hashlib.sha256(URL.encode()).hexdigest()[:16]}.html"
        key.write_text(page)
    s.fetched = []

    def _get(url):
        s.fetched.append(url)
        return fetch

    s._get = _get
    return s


def _person(name="Audie Murphy", **award):
    a = {
        "award": "Silver Star",
        "citation_text": "for gallantry in action",
        "source_name": NAME,
        "source_url": URL,
        "retrieved_date": "2026-01-01",
        "verified": True,
    }
    a.update(award)
    return {"name": name, "military_awards": [a]}


@pytest.fixture
def warns(monkeypatch):
    hov.run_summary(reset=True)
    seen = []
    monkeypatch.setattr(
        hov, "observe_warn_counted", lambda s, e, **kw: seen.append((e, kw["key"]))
    )
    return seen


def test_different_first_name_removed_with_provenance(tmp_path, warns):
    p = _person()
    src = _src(tmp_path, page=_html("Alan Murphy"))
    assert reverify_person_citations(p, [src]) == {"removed": 1}
    a = p["military_awards"][0]
    assert a["award"] == "Silver Star"
    for f in (
        "citation_text",
        "source_name",
        "source_url",
        "verified",
        "retrieved_date",
    ):
        assert f not in a
    att = a["sourcing_attempts"][0]
    assert att["outcome"] == "citation_removed" and att["removed_source_url"] == URL
    assert "Alan Murphy" in att["reason"]
    assert src.fetched == []  # cached copy: no web request
    assert hov.run_summary()["reverified_removed"] == 1
    assert warns == [("citation_removed_wrong_recipient", ("full_name_v2",))]


def test_matching_gets_marker(tmp_path, warns):
    p = _person()
    src = _src(tmp_path, page=_html("Audie Leon Murphy"))
    assert reverify_person_citations(p, [src]) == {"ok": 1}
    a = p["military_awards"][0]
    assert a["match_rule"] == MATCH_RULE and a["verified"] is True
    assert a["citation_text"] and "sourcing_attempts" not in a
    assert hov.run_summary()["reverified_ok"] == 1 and warns == []


def test_preserved_copy_used_without_fetch(tmp_path, warns):
    from src.enrichment.award_source_pages import _page_path

    st = _Storage({_page_path("us_hall_of_valor", URL): _html("Audie Murphy").encode()})
    p = _person()
    src = _src(tmp_path, storage=st)
    assert reverify_person_citations(p, [src]) == {"ok": 1}
    assert src.fetched == []


def test_no_copy_and_fetch_fails_is_unverified_with_warning(tmp_path, warns):
    p1, p2 = _person(), _person(name="Joe Smith")
    src = _src(tmp_path, fetch=None)
    reverify_person_citations(p1, [src])
    reverify_person_citations(p2, [src])
    a = p1["military_awards"][0]
    assert a["verified"] is False and a["citation_text"]
    assert "match_rule" not in a
    assert a["sourcing_attempts"][0]["reason"] == "page_unavailable"
    assert src.fetched == [
        URL,
        URL,
    ]  # polite fetch attempted only because no copy existed
    assert hov.run_summary()["reverified_unverifiable"] == 2
    assert warns == [("citation_unverifiable", ("page_unavailable",))] * 2
    # a rerun does not grow the provenance list
    reverify_person_citations(p1, [src])
    assert len(a["sourcing_attempts"]) == 1


def test_no_copy_fetch_succeeds(tmp_path, warns):
    p = _person()
    src = _src(tmp_path, fetch=_html("Audie Murphy"))
    assert reverify_person_citations(p, [src]) == {"ok": 1}
    assert src.fetched == [URL]


def test_marked_and_other_source_untouched(tmp_path, warns):
    p = _person(match_rule=MATCH_RULE)
    p["military_awards"].append(
        {
            "award": "Iron Cross",
            "citation_text": "x",
            "source_name": "Other",
            "source_url": "http://o/",
        }
    )
    before = repr(p["military_awards"])
    src = _src(tmp_path, page=_html("Alan Murphy"))
    assert reverify_person_citations(p, [src]) == {}
    assert repr(p["military_awards"]) == before and src.fetched == [] and warns == []


def test_new_rule_citation_gets_marker(tmp_path):
    s = HallOfValorSource(tmp_path / "c", session=object())
    body = (
        "<p>presenting the Silver Star to Audie Murphy for gallantry in action "
        "on 26 January 1945 at Holtzwihr, France, with great courage under fire.</p>"
    )
    cites = s._citations_from_page(
        URL, _html("Audie Murphy") + body, "Audie Murphy", ""
    )
    assert cites and cites[0].match_rule == MATCH_RULE
    from src.enrichment.award_sources import _source_one_award

    class _S:
        name = "s"

        def lookup(self, n, a=""):
            return cites

    award = {"award": "Silver Star"}
    assert _source_one_award(award, "Audie Murphy", [_S()])
    assert award["match_rule"] == MATCH_RULE


def test_disabled_switch_does_nothing(monkeypatch):
    monkeypatch.setenv("AWARD_CITATIONS_ENABLED", "false")
    called = []
    monkeypatch.setattr(hov, "reverify_person_citations", lambda *a: called.append(a))
    p = _person()
    before = repr(p)
    eb._source_award_citations(p)
    assert called == [] and repr(p) == before


def test_enabled_runs_reverify_before_sourcing(monkeypatch):
    monkeypatch.setenv("AWARD_CITATIONS_ENABLED", "true")
    order = []
    monkeypatch.setattr(eb, "_award_storage", lambda: None)
    monkeypatch.setattr(
        hov, "reverify_person_citations", lambda *a: order.append("reverify")
    )
    import src.enrichment.award_sources as asrc

    monkeypatch.setattr(
        asrc, "enrich_person_awards", lambda *a: order.append("source") or 0
    )
    monkeypatch.setattr(asrc, "should_source_awards", lambda p: True)
    import src.enrichment.award_registry as reg

    monkeypatch.setattr(reg, "sources_for", lambda *a, **k: [])
    monkeypatch.setattr(reg, "make_selector", lambda **k: None)
    eb._source_award_citations(_person())
    assert order == ["reverify", "source"]


def test_changed_record_is_written(monkeypatch, tmp_path):
    """enrich_person_biography re-verifies, then writes the (changed) record via the guard."""
    import json
    import src.utils.file_lock as fl
    import src.extraction.people as people

    monkeypatch.setenv("AWARD_CITATIONS_ENABLED", "true")
    person = _person()
    person["nationality"] = "USA"
    monkeypatch.setattr(
        eb, "_load_person_for_enrichment", lambda f: (person, "Audie Murphy", {})
    )
    monkeypatch.setattr(eb, "_run_enrichment_steps", lambda *a: True)
    monkeypatch.setattr(eb, "_derive_and_validate_title_memberships", lambda *a: None)
    monkeypatch.setattr(people, "Person", lambda **k: None)

    def _reverify(p, srcs):  # stands in for the page check: strips the citation
        p["military_awards"][0].pop("citation_text")
        return {"removed": 1}

    monkeypatch.setattr(hov, "reverify_person_citations", _reverify)
    import src.enrichment.award_registry as reg

    monkeypatch.setattr(reg, "sources_for", lambda *a, **k: [])
    monkeypatch.setattr(eb, "_award_storage", lambda: None)
    import src.enrichment.award_sources as asrc

    monkeypatch.setattr(asrc, "should_source_awards", lambda p: True)
    monkeypatch.setattr(asrc, "enrich_person_awards", lambda *a: 0)
    written = {}
    monkeypatch.setattr(
        eb,
        "persist_delta",
        lambda f, base, mine, scope, entity=None: written.update(
            d=json.loads(json.dumps(mine))
        )
        or True,
    )
    from src.utils import wikimedia_client as wc

    monkeypatch.setattr(wc, "lookup_was_transient", lambda *a: False)
    assert eb.enrich_person_biography(tmp_path / "p.json", object()) is True
    assert "citation_text" not in written["d"]["military_awards"][0]


def test_a_reverified_citation_is_verified_again():
    from src.enrichment import award_hall_of_valor as hov

    award = {"verified": False, "source_url": "https://valor.militarytimes.com/hero/1"}
    hov._apply_verdict(award, "John Smith", "ok", "")
    assert award["verified"] is True and award["match_rule"] == hov.MATCH_RULE
