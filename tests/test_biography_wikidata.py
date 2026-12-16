"""TODO "Biography provenance, identity and languages" items 6 and 10 (owner 2026-12-15): a person's
Wikidata item (from the accepted English Wikipedia page) gives structured facts as their own
source, an identity check of the other sources, and the native-language article. Cases from the
S3 records: Albert Speer (Grokipedia matched his son, born 1934; German article), Andrew B.
Cunningham (British: no native article)."""

import json
import os

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.extraction import biography_sources as bs  # noqa: E402
from src.extraction import biography_wikidata as bw  # noqa: E402
from src.extraction import enrich_biographies as eb  # noqa: E402
from src.extraction import wikidata_person as wd  # noqa: E402
from src.utils.search_cache import TRANSIENT  # noqa: E402


def _time(t, precision=11):
    return {
        "snaktype": "value",
        "datavalue": {"value": {"time": t, "precision": precision}},
    }


def _item(qid, rank="normal", qualifiers=None):
    claim = {
        "rank": rank,
        "mainsnak": {"snaktype": "value", "datavalue": {"value": {"id": qid}}},
    }
    if qualifiers:
        claim["qualifiers"] = qualifiers
    return claim


SPEER = {
    "lastrevid": 2576500885,
    "claims": {
        "P569": [{"rank": "normal", "mainsnak": _time("+1905-03-19T00:00:00Z")}],
        "P570": [{"rank": "normal", "mainsnak": _time("+1981-09-01T00:00:00Z")}],
        "P19": [_item("Q2119")],
        "P27": [_item("Q183")],
        "P102": [_item("Q7320", qualifiers={"P580": [_time("+1931-03-01T00:00:00Z")]})],
        "P241": [_item("Q44687"), _item("Q1", rank="deprecated")],
    },
    "sitelinks": {
        "enwiki": {"title": "Albert Speer"},
        "dewiki": {"title": "Albert Speer"},
        "commonswiki": {"title": "Category:Albert Speer"},
    },
}
LABELS = {
    "Q2119": "Mannheim",
    "Q183": "Germany",
    "Q7320": "Nazi Party",
    "Q44687": "Schutzstaffel",
}


def _facts(entity=SPEER, qid="Q60045"):
    facts = wd.parse_item(qid, entity)
    facts["labels"] = dict(LABELS)
    return facts


def test_dates_keep_their_precision():
    assert (
        wd.wikidata_date({"time": "+1905-03-19T00:00:00Z", "precision": 11})
        == "1905-03-19"
    )
    assert (
        wd.wikidata_date({"time": "+1905-03-00T00:00:00Z", "precision": 10})
        == "1905-03"
    )
    assert wd.wikidata_date({"time": "+1905-00-00T00:00:00Z", "precision": 9}) == "1905"
    assert wd.wikidata_date({"time": "+1900-00-00T00:00:00Z", "precision": 7}) is None
    assert wd.wikidata_date({"time": "-0044-03-15T00:00:00Z", "precision": 11}) is None
    assert wd.wikidata_date("junk") is None


def test_the_facts_as_a_biography_answer():
    facts = _facts()
    assert facts["revision"] == 2576500885
    assert facts["sitelinks"] == {"en": "Albert Speer", "de": "Albert Speer"}
    got = wd.answer(facts)
    assert got["birth_date"] == "1905-03-19" and got["death_date"] == "1981-09-01"
    assert got["birth_place"] == "Mannheim" and got["nationality"] == "Germany"
    party, ss = got["group_affiliations"]  # the deprecated Q1 statement is not read
    assert party["group"] == "Nazi Party" and party["from"] == "1931-03-01"
    assert party["group_kind"] == "party"
    assert ss["group"] == "Schutzstaffel" and ss["group_kind"] == "armed_service"
    # each affiliation cites its own statement line, which is the answer's source text
    text = "\n".join(wd.statement_lines(facts))
    assert party["evidence"] in text and "[Q7320]" in party["evidence"]
    kept, dropped = bs.cite_affiliations(got, wd.SOURCE, wd.item_url("Q60045", 1), text)
    assert [a["group"] for a in kept] == ["Nazi Party", "Schutzstaffel"] and not dropped


def test_the_native_article_follows_citizenship():
    assert wd.native_article(_facts()) == ("de", "Albert Speer")
    british = dict(SPEER, claims={**SPEER["claims"], "P27": [_item("Q145")]})
    assert wd.native_article(_facts(british)) is None  # the English article is his own
    no_link = dict(SPEER, sitelinks={"enwiki": {"title": "Albert Speer"}})
    assert wd.native_article(_facts(no_link)) is None
    stateless = dict(
        SPEER, claims={k: v for k, v in SPEER["claims"].items() if k != "P27"}
    )
    assert wd.native_article(_facts(stateless)) is None


def test_a_source_of_another_person_is_flagged_not_removed():
    entries = [
        {"source": "Grokipedia", "page": "g", "values": {"birth_date": "1934-07-29"}},
        {"source": "Wikipedia", "page": "w", "values": {"birth_date": "1905-03-19"}},
        {"source": "Wikidata", "values": {"birth_date": "1905-03-19"}},
    ]
    assert wd.identity_check(entries, _facts(), "Albert Speer") == 1
    flag = entries[0]["identity_check"]
    assert flag["fields"] == {
        "birth_date": {"says": "1934-07-29", "wikidata": "1905-03-19"}
    }
    assert flag["against"].endswith("title=Q60045&oldid=2576500885")
    assert "identity_check" not in entries[1] and len(entries) == 3  # nothing removed


def test_facts_are_cached_and_an_outage_is_not_a_miss(monkeypatch):
    store = {}
    monkeypatch.setattr(
        "src.utils.search_cache.get_cached", lambda s, q: store.get((s, q))
    )
    monkeypatch.setattr(
        "src.utils.search_cache.cache_result",
        lambda s, q, v, **k: store.__setitem__((s, q), v or "NOT_FOUND"),
    )
    calls = []

    def get(params, subject, summary):
        calls.append(summary)
        if summary == "entity":
            return {"entities": {"Q60045": SPEER}}
        return {
            "entities": {q: {"labels": {"en": {"value": v}}} for q, v in LABELS.items()}
        }

    monkeypatch.setattr(wd, "_get", get)
    facts = wd.person_facts("Q60045", "Albert Speer")
    assert facts["labels"]["Q7320"] == "Nazi Party" and calls == ["entity", "labels"]
    assert (
        wd.person_facts("Q60045", "Albert Speer") == facts and len(calls) == 2
    )  # cached
    monkeypatch.setattr(wd, "_get", lambda *a: TRANSIENT)
    assert (
        wd.person_facts("Q42", "x") is TRANSIENT
        and ("wikidata_person", "Q42") not in store
    )
    assert wd.person_facts("not a qid", "x") is None


@pytest.fixture
def speer(monkeypatch):
    """Speer's pass: English Wikipedia page known (with its item), the facts and the German
    article stubbed, Grok answering the German text in English."""
    with eb._bio_cache_lock:
        eb._wikipedia_pages["Albert Speer"] = {
            "title": "Albert Speer",
            "wikidata": "Q60045",
            "confidence": 0.9,
        }
    monkeypatch.setattr(wd, "person_facts", lambda q, s: _facts())
    german = "Berthold Konrad Hermann Albert Speer (* 19. März 1905 in Mannheim) war ein deutscher Architekt."
    meta = {
        "title": "Albert Speer",
        "url": "https://de.wikipedia.org/w/index.php?title=Albert_Speer&oldid=272829489",
        "retrieved_at": "2026-12-16",
    }
    monkeypatch.setattr(bw, "native_text", lambda lang, t, p: (meta, german))
    asked = []

    def extract(name, text, source_name, client):
        asked.append(source_name)
        return {"birth_date": "1905-03-19", "biographical_details": "German architect."}

    monkeypatch.setattr(eb, "extract_biographical_data", extract)
    monkeypatch.setattr(bw, "native_enabled", lambda: True)
    yield asked
    with eb._bio_cache_lock:
        eb._wikipedia_pages.pop("Albert Speer", None)


def test_wikidata_and_the_native_article_are_recorded_as_sources(speer):
    bio = {
        "biography_sources": [
            {
                "source": "Grokipedia",
                "page": "g",
                "values": {"birth_date": "1934-07-29"},
            }
        ]
    }
    assert bw.wikidata_steps("Albert Speer", bio, object(), list(bs.SOURCES)) is True
    by = {s["source"]: s for s in bio["biography_sources"]}
    data = by["Wikidata"]
    assert data["page"].startswith("https://www.wikidata.org/w/index.php?title=Q60045")
    assert data["values"]["nationality"] == "Germany" and "language" not in data
    native = by["Wikipedia (native language)"]
    assert native["language"] == "German" and native["translated"] is True
    assert native["original_excerpt"].startswith("Berthold Konrad")
    assert native["page"].startswith("https://de.wikipedia.org/")
    assert speer == ["Wikipedia (de)"]  # one Grok request, for the German text
    assert (
        by["Grokipedia"]["identity_check"]["fields"]["birth_date"]["says"]
        == "1934-07-29"
    )
    assert {g["group"] for g in bio["group_affiliations"]} >= {"Nazi Party"}
    lookups = bio["biography_lookups"]
    assert (
        lookups["Wikidata"]["result"]
        == lookups["Wikipedia (native language)"]["result"]
        == "found"
    )


def test_an_outage_is_failed_never_not_found(speer, monkeypatch):
    monkeypatch.setattr(wd, "person_facts", lambda q, s: TRANSIENT)
    bio = {}
    assert bw.wikidata_steps("Albert Speer", bio, object(), list(bs.SOURCES)) is False
    assert {k: v["result"] for k, v in bio["biography_lookups"].items()} == {
        "Wikidata": "failed",
        "Wikipedia (native language)": "failed",
    }


def test_the_native_article_can_be_switched_off(speer, monkeypatch):
    monkeypatch.setattr(bw, "native_enabled", lambda: False)
    bio = {}
    bw.wikidata_steps("Albert Speer", bio, object(), list(bs.SOURCES))
    assert speer == []  # no Grok request
    # nothing recorded, and not due while off: switched back on, it is asked at once
    assert "Wikipedia (native language)" not in bio["biography_lookups"]
    person = {"biographical_profile": bio}
    assert "Wikipedia (native language)" not in bs.sources_to_ask(person)
    monkeypatch.setattr(bw, "native_enabled", lambda: True)
    assert "Wikipedia (native language)" in bs.sources_to_ask(person)


def test_without_a_wikipedia_page_nothing_is_fetched(monkeypatch):
    monkeypatch.setattr(wd, "person_facts", lambda q, s: pytest.fail("fetched"))
    bio = {}
    assert bw.wikidata_steps("Robert D. Rae", bio, object(), list(bs.SOURCES)) is False
    assert bio["biography_lookups"]["Wikidata"]["result"] == "not_found"


def test_a_recorded_wikipedia_entry_gives_the_item(monkeypatch):
    seen = []
    monkeypatch.setattr(bw, "_qid_of_title", lambda t, p: seen.append(t) or "Q39940")
    bio = {
        "biography_sources": [
            {"source": "Wikipedia", "page_title": "Andrew Cunningham"}
        ]
    }
    assert bw._person_qid("Andrew B. Cunningham", bio) == "Q39940"
    assert seen == ["Andrew Cunningham"]


def test_the_page_meta_carries_the_item_and_other_wikis():
    page = {
        "title": "Albert Speer",
        "lastrevid": 5,
        "pageprops": {"wikibase_item": "Q60045"},
    }
    meta = eb.wikipedia_page_meta(page, "https://de.wikipedia.org/")
    assert (
        meta["url"] == "https://de.wikipedia.org/w/index.php?title=Albert_Speer&oldid=5"
    )
    assert meta["wikidata"] == "Q60045"
    assert "wikidata" not in eb.wikipedia_page_meta(
        {"title": "X", "pageprops": {"wikibase_item": "bad"}}
    )
    assert eb._valid_wikipedia_meta(
        {
            "title": "A",
            "url": "https://en.wikipedia.org/wiki/A",
            "retrieved_at": "d",
            "confidence_basis": "b",
            "confidence": 0.9,
            "wikidata": "Q1",
        }
    )


def test_native_text_is_cached(monkeypatch):
    store = {}
    monkeypatch.setattr(
        "src.utils.search_cache.get_cached", lambda s, q: store.get((s, q))
    )
    monkeypatch.setattr(
        "src.utils.search_cache.cache_result",
        lambda s, q, v, **k: store.__setitem__((s, q), v or "NOT_FOUND"),
    )
    calls = []

    def fetch(provider, api, params, subject, **k):
        calls.append(api)
        return {
            "query": {
                "pages": {
                    "1": {"title": "Albert Speer", "lastrevid": 7, "extract": "Text"}
                }
            }
        }

    monkeypatch.setattr("src.utils.wikimedia_client.wikimedia_json_or_transient", fetch)
    meta, text = bw.native_text("de", "Albert Speer", "Albert Speer")
    assert text == "Text" and calls == ["https://de.wikipedia.org/w/api.php"]
    assert (
        bw.native_text("de", "Albert Speer", "Albert Speer") == (meta, text)
        and len(calls) == 1
    )
    assert (
        json.loads(
            store[("wikipedia_article_native", "de:Albert Speer")].split("\n")[0]
        )["revision"]
        == 7
    )


def test_a_wikipedia_outage_leaves_the_item_steps_failed(monkeypatch):
    # reviewer C1: no page because Wikipedia was down is not "no page": asked again next run
    monkeypatch.setattr(wd, "person_facts", lambda q, s: pytest.fail("fetched"))
    bio = {
        "biography_lookups": {
            "Wikipedia": {"asked_at": "2026-12-16", "result": "failed"}
        }
    }
    bw.wikidata_steps("Albert Speer", bio, object(), list(bs.SOURCES))
    assert bio["biography_lookups"]["Wikidata"]["result"] == "failed"
    assert bio["biography_lookups"]["Wikipedia (native language)"]["result"] == "failed"


def test_a_re_asked_source_is_checked_even_when_wikidata_was_found(speer):
    # reviewer C2: Grokipedia answers on a later pass; the Wikidata entry already exists
    today = __import__("src.utils.clock", fromlist=["x"]).utc_today_iso()
    bio = {
        "biography_lookups": {
            "Grokipedia": {"asked_at": today, "result": "found"},
            "Wikidata": {"asked_at": "2026-12-01", "result": "found"},
        },
        "biography_sources": [
            {"source": "Grokipedia", "page": "g", "values": {"death_date": "2021"}}
        ],
    }
    bw.wikidata_steps("Albert Speer", bio, object(), [])  # nothing of Wikidata's due
    assert (
        bio["biography_sources"][0]["identity_check"]["fields"]["death_date"][
            "wikidata"
        ]
        == "1981-09-01"
    )


def test_a_failing_step_is_recorded_failed_and_never_raises(speer, monkeypatch):
    monkeypatch.setattr(wd, "answer", lambda f: 1 / 0)
    bio = {}
    assert bw.wikidata_steps("Albert Speer", bio, object(), list(bs.SOURCES)) is False
    assert bio["biography_lookups"]["Wikidata"]["result"] == "failed"


def test_a_german_born_american_gets_the_german_article_too():
    von_braun = dict(
        SPEER, claims={**SPEER["claims"], "P27": [_item("Q183"), _item("Q30")]}
    )
    assert wd.native_article(_facts(von_braun)) == ("de", "Albert Speer")


def test_an_unknown_citizenship_is_logged(caplog):
    import logging

    belgian = dict(SPEER, claims={**SPEER["claims"], "P27": [_item("Q31")]})
    with caplog.at_level(logging.WARNING):
        assert wd.native_article(_facts(belgian)) is None
    assert (
        "citizenship_language_unknown" in caplog.text
        and "COUNTRY_LANGUAGE" in caplog.text
    )


def test_a_disputed_date_keeps_every_value_and_checks_against_all():
    two = dict(
        SPEER,
        claims={
            **SPEER["claims"],
            "P569": [
                {"rank": "normal", "mainsnak": _time("+1905-03-19T00:00:00Z")},
                {"rank": "normal", "mainsnak": _time("+1907-00-00T00:00:00Z", 9)},
            ],
        },
    )
    facts = _facts(two)
    assert facts["birth_dates"] == ["1905-03-19", "1907"]
    assert "date of birth: 1907" in wd.statement_lines(facts)
    entries = [{"source": "Grokipedia", "values": {"birth_date": "1907-05-01"}}]
    assert wd.identity_check(entries, facts, "x") == 0  # one stated value agrees


def test_the_preferred_statement_wins():
    pref = dict(
        SPEER,
        claims={
            **SPEER["claims"],
            "P27": [_item("Q30"), _item("Q183", rank="preferred")],
        },
    )
    assert [i["id"] for i in _facts(pref)["P27"]] == ["Q183"]


def test_labels_are_batched_and_cleaned(monkeypatch):
    sent = []

    def get(params, subject, summary):
        ids = params["ids"].split("|")
        sent.append(len(ids))
        return {
            "entities": {
                q: {"labels": {"en": {"value": f" Nazi\u200b  Party {q} "}}}
                for q in ids
            }
        }

    monkeypatch.setattr(wd, "_get", get)
    got = wd._labels([f"Q{i}" for i in range(1, 121)], "x")
    assert sent == [50, 50, 20] and got["Q7"] == "Nazi Party Q7"
    monkeypatch.setattr(wd, "_get", lambda *a: None)  # an unreadable answer
    assert (
        wd._labels(["Q1"], "x") is TRANSIENT
    )  # never cached as a fact without its name


def test_only_built_pages_are_citable():
    for good in (
        "https://en.wikipedia.org/wiki/A",
        "https://de.wikipedia.org/w/index.php?title=A&oldid=1",
        "https://www.wikidata.org/wiki/Q1",
    ):
        assert eb._citable_page(good)
    for bad in (
        "https://evil.org/",
        "https://de.wikipedia.org.evil.org/",
        "http://de.wikipedia.org/",
        None,
        7,
    ):
        assert not eb._citable_page(bad)


def test_a_step_that_finished_keeps_its_result_when_a_later_one_fails(
    speer, monkeypatch
):
    # round-2 review: Wikidata merged, then the native step raises: Wikidata stays "found"
    monkeypatch.setattr(bw, "_record_native", lambda *a: 1 / 0)
    bio = {}
    bw.wikidata_steps("Albert Speer", bio, object(), list(bs.SOURCES))
    assert bio["biography_lookups"]["Wikidata"]["result"] == "found"
    assert bio["biography_lookups"]["Wikipedia (native language)"]["result"] == "failed"


def test_the_items_own_lookups_today_do_not_trigger_a_check(monkeypatch):
    today = __import__("src.utils.clock", fromlist=["x"]).utc_today_iso()
    bio = {"biography_lookups": {"Wikidata": {"asked_at": today, "result": "found"}}}
    monkeypatch.setattr(bw, "_person_qid", lambda *a: pytest.fail("looked up"))
    assert bw.wikidata_steps("Albert Speer", bio, object(), []) is False


def test_the_flagged_value_is_cleaned_and_capped():
    entries = [
        {"source": "Grokipedia", "values": {"birth_date": "1934\u202e" + "x" * 200}}
    ]
    wd.identity_check(entries, _facts(), "Albert Speer")
    says = entries[0]["identity_check"]["fields"]["birth_date"]["says"]
    assert "\u202e" not in says and len(says) <= 80 and says.startswith("1934")
