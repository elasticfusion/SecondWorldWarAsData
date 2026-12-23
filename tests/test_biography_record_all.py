"""TODO "Biography provenance, identity and languages" items 1, 2, 3, 5, 12b (owner 2026-12-15):
every source's answer is recorded and nothing is resolved; each source is asked on its own; stated
group affiliations cite their sentence and page and link to (or create) a people group; the whole
Wikipedia article is read; award citations run whatever the biography lookups found."""

import json
import logging

import pytest

from src.extraction import biography_sources as bs
from src.extraction import enrich_biographies as eb
from src.utils.clock import utc_today_iso

GROK_PAGE = "https://grokipedia.com/page/Albert_Speer_(born_1934)"
WIKI_PAGE = "https://en.wikipedia.org/w/index.php?title=Albert_Speer&oldid=1389607229"
NSDAP = {
    "group": "National Socialist German Workers' Party",
    "native_name": "Nationalsozialistische Deutsche Arbeiterpartei",
    "abbreviations": ["NSDAP", "Nazi Party"],
    "group_kind": "party",
    "role": "member",
    "from": "1931",
    "evidence": "An architect by training, Speer joined the Nazi Party in 1931.",
}


def _grok_answer():
    return {
        "_source": "Grokipedia",
        "_source_url": GROK_PAGE,
        "birth_date": "1934-07-29",
        "death_date": "2017-09-15",
        "education": [{"institution": "Technical University of Munich"}],
    }


def _wiki_answer():
    return {
        "_source": "Wikipedia",
        "_source_url": WIKI_PAGE,
        "_page_title": "Albert Speer",
        "_retrieved_at": "2026-12-08",
        "_confidence": 0.9,
        "_confidence_basis": "exact title match; military-relevant extract",
        "birth_date": "1905-03-19",
        "death_date": "1981-09-01",
        "birth_place": "Mannheim",
        "group_affiliations": [NSDAP, {"group": "No sentence"}],
        "references": ["Hitler"],
        "made_up": "x",
        # the text the answer came from (set by _search_and_enrich): sentences are checked in it
        "_source_text": "Speer was a German architect. "
        + NSDAP["evidence"]
        + " He served.",
    }


# ---- recording every source -------------------------------------------------------------------


def test_both_sources_are_recorded_and_nothing_is_resolved():
    profile = {}
    assert eb._merge_enrichment(profile, _grok_answer())
    assert eb._merge_enrichment(profile, _wiki_answer())
    grok, wiki = profile["biography_sources"]
    # the first value recorded stays at the top level; the later one is kept in its entry
    assert (
        profile["birth_date"] == "1934-07-29" and profile["birth_place"] == "Mannheim"
    )
    assert wiki["values"]["birth_date"] == "1905-03-19"
    assert wiki["differs_from"] == {
        "birth_date": "Grokipedia",
        "death_date": "Grokipedia",
    }
    assert "differs_from" not in grok
    assert wiki["fields_set"] == ["birth_place", "group_affiliations"]
    assert wiki["fields_sourced"] == [
        "birth_date",
        "birth_place",
        "death_date",
        "group_affiliations",
    ]
    # untrusted keys and follow-up lists are not values
    assert "made_up" not in wiki["values"] and "references" not in wiki["values"]
    assert wiki["page"] == WIKI_PAGE and wiki["confidence"] == 0.9
    assert grok["page"] == GROK_PAGE


def test_a_stated_affiliation_cites_its_sentence_and_page():
    profile = {}
    eb._merge_enrichment(profile, _wiki_answer())
    (aff,) = profile["group_affiliations"]  # the one without a sentence is dropped
    # the text only says "Nazi Party": the source's own name is used, not Grok's canonical one
    # (a page cannot pair a real sentence with an arbitrary group name)
    assert aff["group"] == "Nazi Party" and aff["evidence"] == NSDAP["evidence"]
    assert "native_name" not in aff and "abbreviations" not in aff
    assert aff["source"] == "Wikipedia" and aff["source_page"] == WIKI_PAGE
    assert aff["from"] == "1931" and aff["implied_from_title"] is False


def test_names_the_text_uses_are_kept():
    text = (
        "The National Socialist German Workers' Party (Nationalsozialistische Deutsche "
        "Arbeiterpartei, NSDAP) ruled Germany. " + NSDAP["evidence"]
    )
    (aff,), _ = bs.cite_affiliations({"group_affiliations": [NSDAP]}, "W", None, text)
    assert aff["group"] == NSDAP["group"] and aff["native_name"] == NSDAP["native_name"]
    # an alias must be in the sentence itself: "NSDAP" is only elsewhere on the page
    assert aff["abbreviations"] == ["Nazi Party"]


def test_a_sentence_that_names_none_of_the_groups_names_is_dropped():
    hostile = {
        **NSDAP,
        "group": "Royal Society",
        "native_name": "",
        "abbreviations": [],
    }
    kept, dropped = bs.cite_affiliations(
        {"group_affiliations": [hostile]},
        "W",
        None,
        NSDAP["evidence"] + " Royal Society.",
    )
    assert kept == [] and dropped == 1


def test_asking_a_source_again_replaces_its_entry():
    profile = {}
    eb._merge_enrichment(profile, _wiki_answer())
    eb._merge_enrichment(profile, _wiki_answer())
    assert [s["source"] for s in profile["biography_sources"]] == ["Wikipedia"]


def test_a_date_and_its_year_are_the_same():
    profile = {"birth_date": "1905"}
    eb._merge_enrichment(profile, {"_source": "Wikipedia", "birth_date": "1905-03-19"})
    assert "differs_from" not in profile["biography_sources"][0]


def test_differences_are_observed(caplog):
    profile = {}
    eb._merge_enrichment(profile, _grok_answer())
    with caplog.at_level(logging.INFO):
        eb._merge_enrichment(profile, _wiki_answer())
    assert "OBSERV biographies.sources_differ" in caplog.text


def test_a_source_with_no_values_records_nothing():
    profile = {}
    assert not eb._merge_enrichment(profile, {"_source": "Wikipedia", "made_up": "x"})
    assert "biography_sources" not in profile


# ---- per-source lookups -------------------------------------------------------------------------


def _pages(sources):
    """The page sources among ``sources`` (Wikidata and the native-language article come from
    the Wikipedia page's item: tests/test_biography_wikidata.py)."""
    return [x for x in sources if x in ("Grokipedia", "Wikipedia")]


def test_a_legacy_enriched_record_is_asked_of_the_missing_source_only():
    cunningham = {
        "name": "Andrew B. Cunningham",
        "enrichment_status": "enriched",
        "biographical_profile": {
            "biography_sources": [{"source": "Wikipedia", "values": {"rank": "x"}}]
        },
    }
    assert _pages(bs.sources_to_ask(cunningham)) == ["Grokipedia"]


def test_an_answered_source_is_not_asked_again_and_a_miss_waits_its_window(monkeypatch):
    def lookups(result, days_ago_ok):
        monkeypatch.setattr(
            "src.enrichment.enrichment_gate.should_re_search", lambda d: days_ago_ok
        )
        return {
            "biographical_profile": {
                "biography_lookups": {
                    "Grokipedia": {"asked_at": "2026-01-01", "result": "found"},
                    "Wikipedia": {"asked_at": "2026-01-01", "result": result},
                }
            }
        }

    assert _pages(bs.sources_to_ask(lookups("not_found", False))) == []
    assert _pages(bs.sources_to_ask(lookups("not_found", True))) == ["Wikipedia"]
    assert _pages(bs.sources_to_ask(lookups("failed", False))) == ["Wikipedia"]


def test_a_legacy_not_found_record_waits_its_window(monkeypatch):
    person = {"enrichment_status": "not_found", "last_enrichment_search": "2026-12-01"}
    monkeypatch.setattr(
        "src.enrichment.enrichment_gate.should_re_search", lambda d: False
    )
    assert _pages(bs.sources_to_ask(person)) == []
    monkeypatch.setattr(
        "src.enrichment.enrichment_gate.should_re_search", lambda d: True
    )
    assert _pages(bs.sources_to_ask(person)) == ["Grokipedia", "Wikipedia"]


@pytest.fixture
def no_extras(monkeypatch):
    monkeypatch.setattr(eb, "_follow_references", lambda *a, **k: False)
    monkeypatch.setattr(eb, "_queue_suggested_urls", lambda *a, **k: None)
    monkeypatch.setattr(
        eb, "_derive_and_validate_title_memberships", lambda *a, **k: None
    )
    awards = []
    monkeypatch.setattr(
        eb, "_source_award_citations", lambda p: awards.append(p["name"])
    )
    return awards


def test_only_the_due_source_is_asked(monkeypatch, no_extras):
    asked = []
    monkeypatch.setattr(
        eb, "search_grokipedia", lambda n: asked.append("G") or "Grok text"
    )
    monkeypatch.setattr(
        eb, "search_wikipedia", lambda n: asked.append("W") or "Wiki text"
    )
    monkeypatch.setattr(
        eb,
        "extract_biographical_data",
        lambda n, t, s, g: {"_source": s, "birth_place": "X"},
    )
    person = {
        "name": "Andrew B. Cunningham",
        "enrichment_status": "enriched",
        "biographical_profile": {
            "biography_sources": [{"source": "Wikipedia", "values": {"rank": "x"}}]
        },
    }
    assert eb.enrich_person_from_sources(person, object())
    assert asked == ["G"]
    lk = person["biographical_profile"]["biography_lookups"]["Grokipedia"]
    assert lk == {"asked_at": utc_today_iso(), "result": "found"}
    assert person["enrichment_status"] == "enriched"


def test_a_miss_and_an_outage_are_recorded_apart(monkeypatch, no_extras):
    from src.utils.wikimedia_client import PEOPLE, mark_transient

    def outage(name):
        mark_transient(PEOPLE, name, "lookup")
        return None

    monkeypatch.setattr(eb, "search_grokipedia", outage)
    monkeypatch.setattr(eb, "search_wikipedia", lambda n: None)
    person = {"name": "R. D. Rae", "biographical_profile": {}}
    assert eb.enrich_person_from_sources(person, object())
    got = person["biographical_profile"]["biography_lookups"]
    assert got["Grokipedia"]["result"] == "failed"
    assert got["Wikipedia"]["result"] == "not_found"
    # an outage is not a miss: the person is not stamped not_found
    assert "enrichment_status" not in person and "last_enrichment_search" not in person
    assert _pages(bs.sources_to_ask(person)) == ["Grokipedia"]  # asked next run


def test_award_citations_run_when_no_biography_is_found(
    tmp_path, monkeypatch, no_extras
):
    """TODO 12b: Capt. Robert D. Rae has no Grokipedia / Wikipedia page, but the award step
    still runs for him."""
    f = tmp_path / "robert d rae.json"
    f.write_text(
        json.dumps({"PersonID": "01M9CBS5S9J5V8N07SFQNN4THT", "name": "Robert D. Rae"})
    )
    monkeypatch.setattr(eb, "search_grokipedia", lambda n: None)
    monkeypatch.setattr(eb, "search_wikipedia", lambda n: None)
    assert eb.enrich_person_biography(f, object()) is False
    assert no_extras == ["Robert D. Rae"]
    saved = json.loads(f.read_text())
    assert saved["enrichment_status"] == "not_found"
    # no Wikipedia page: no Wikidata item either, both recorded as not found (no request)
    assert set(saved["biographical_profile"]["biography_lookups"]) == set(bs.SOURCES)


# ---- the whole Wikipedia article ---------------------------------------------------------------


def test_the_whole_wikipedia_article_is_asked_and_cached_apart():
    _, params = eb._build_wikipedia_request("Raymond O. Barton")
    assert "exintro" not in params and params["explaintext"] == "True"
    assert eb._WIKI_CACHE == "wikipedia_article"  # lead-section answers are not reused
    packed = eb._pack_wikipedia({}, "x" * (eb._WIKI_CACHE_BYTES + 10))
    assert len(packed.encode("utf-8")) <= eb._WIKI_CACHE_BYTES


def test_the_cached_article_is_capped_in_bytes():
    """Non-Latin text is several bytes a character: the cap is in bytes, so a DynamoDB item
    never passes 400 KB (a refused write counts as an outage)."""
    packed = eb._pack_wikipedia({"title": "Георгий Жуков"}, "Жуков " * 100_000)
    assert len(packed.encode("utf-8")) <= eb._WIKI_CACHE_BYTES
    assert packed.endswith(("Жуков", "Жуков ", "Жуко", "Жук", "Жу", "Ж", " "))


def test_the_extraction_reads_up_to_the_configured_length(monkeypatch, caplog):
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda: {"enrichment": {"biography_text_chars": 1234}},
    )
    assert eb._bio_text_chars() == 1234
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda: {"enrichment": {"biography_text_chars": "x"}},
    )
    with caplog.at_level(logging.WARNING):
        assert eb._bio_text_chars() == eb._BIO_TEXT_CHARS_DEFAULT == 30000
    assert "bad_biography_text_chars" in caplog.text


# ---- affiliations to people groups ---------------------------------------------------------------


def _stated(**extra):
    aff = {**NSDAP, "source": "Wikipedia", "source_page": WIKI_PAGE, **extra}
    return aff


def test_an_affiliation_finds_its_group_by_its_native_name(tmp_path, monkeypatch):
    g = tmp_path / "nsdap.json"
    g.write_text("{}")
    monkeypatch.setattr(
        eb, "_create_provisional_group", lambda *a, **k: pytest.fail("made")
    )
    index = {"nationalsozialistische deutsche arbeiterpartei": "nsdap.json"}
    got = eb._affiliation_group_file(_stated(), index, tmp_path, {"name": "A"})
    assert got == g


def test_a_stated_affiliation_creates_its_group_with_provenance(tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(
        eb,
        "_create_provisional_group",
        lambda *a: made.append(a) or tmp_path / "new.json",
    )
    person = {"name": "Albert Speer", "event_mentions": []}
    assert (
        eb._affiliation_group_file(_stated(), {}, tmp_path, person)
        == tmp_path / "new.json"
    )
    name, canon, _idx, _dir, _person, kind = made[0]
    assert name == canon["canonical"] == NSDAP["group"]
    assert kind["group_type"] == "political_party"
    assert WIKI_PAGE in kind["description"]
    # the page's sentence is the name's provenance, not part of the description (a later prompt
    # reads descriptions)
    assert NSDAP["evidence"] not in kind["description"]
    prov = kind["provenance"]["group_name"]
    assert prov["evidence"] == NSDAP["evidence"] and prov["page"] == WIKI_PAGE
    assert kind["aliases"] == [NSDAP["native_name"], "NSDAP", "Nazi Party"]
    assert "Albert Speer" in kind["context"]


def test_a_title_implied_or_unsupported_affiliation_creates_nothing(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        eb, "_create_provisional_group", lambda *a, **k: pytest.fail("made")
    )
    person = {"name": "A"}
    assert (
        eb._affiliation_group_file(
            {"group": "House", "implied_from_title": True, "evidence": "x"},
            {},
            tmp_path,
            person,
        )
        is None
    )
    assert eb._affiliation_group_file({"group": "X"}, {}, tmp_path, person) is None


def test_the_member_entry_names_the_stating_source(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(eb, "_affiliation_group_file", lambda *a: tmp_path / "g.json")
    monkeypatch.setattr(
        eb, "_add_member_to_group", lambda f, pid, n, m: seen.append(m) or True
    )
    assert eb._link_affiliations(
        [_stated()], {}, tmp_path, "01H", "Albert Speer", {"name": "x"}
    )
    entry = eb._member_entry("01H", "Albert Speer", seen[0])
    assert entry["role"] == "member" and entry["from_date"] == "1931"
    assert entry["stated_by"] == "Wikipedia" and entry["source_page"] == WIKI_PAGE


def test_the_unit_group_is_unchanged():
    kind = eb._unit_group_kind("4th Division", "Raymond O. Barton")
    assert kind["group_type"] == "military_unit"
    assert "service record of Raymond O. Barton" in kind["description"]


# ---- review fixes (2026-12-15) ----------------------------------------------------------------


def test_an_affiliation_is_recorded_only_with_its_sentence_in_the_text(caplog):
    profile = {}
    answer = _wiki_answer()
    answer["_source_text"] = "Speer was a German architect."  # not the sentence
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()  # the warning is counted process-wide
    with caplog.at_level(logging.WARNING):
        eb._merge_enrichment(profile, answer)
    assert not profile.get("group_affiliations")
    assert "OBSERV biographies.affiliations_not_recorded" in caplog.text
    # the answer itself is still recorded in full
    assert profile["biography_sources"][0]["values"]["group_affiliations"]


def test_affiliation_fields_are_coerced_and_capped():
    raw = {
        **NSDAP,
        "from": 1931,
        "to": True,
        "abbreviations": "NSDAP",
        "role": "x" * 500,
        "group": "Nazi Party",
        "evidence": NSDAP["evidence"],
    }
    (aff,), dropped = bs.cite_affiliations(
        {"group_affiliations": [raw]}, "Wikipedia", WIKI_PAGE, NSDAP["evidence"]
    )
    assert dropped == 0
    assert aff["from"] == "1931" and "to" not in aff and "abbreviations" not in aff
    assert len(aff["role"]) == 120
    assert bs._as_text("G" * 400, bs._AFF_TEXT["group"]) == "G" * 120
    from src.extraction.people import GroupAffiliation

    GroupAffiliation(
        **aff
    )  # schema-valid: the person record is never lost to a bad type


def test_at_most_twenty_affiliations_per_answer():
    text = " ".join(f"He joined club number {i} in 1930." for i in range(30))
    affs = [
        {"group": f"club number {i}", "evidence": f"He joined club number {i} in 1930."}
        for i in range(30)
    ]
    kept, dropped = bs.cite_affiliations({"group_affiliations": affs}, "W", None, text)
    assert len(kept) == bs.MAX_AFFILIATIONS and dropped == 10


def test_a_followed_reference_is_not_the_persons_answer():
    profile = {"birth_date": "1905"}
    ref = {
        "_source": "Grokipedia: 82nd Airborne Division",
        "birth_place": "X",
        "birth_date": "1917",
        "group_affiliations": [NSDAP],
        "_source_text": NSDAP["evidence"],
    }
    assert eb._merge_enrichment(profile, ref, reference=True)
    (entry,) = profile["biography_sources"]
    assert entry["fields_set"] == ["birth_place"]
    assert "values" not in entry and "differs_from" not in entry
    assert not profile.get("group_affiliations")


def test_an_empty_fields_set_credits_the_record():
    profile = {
        "birth_date": "1905",
        "biography_sources": [
            {"source": "Grokipedia", "fields_set": [], "fields_sourced": ["birth_date"]}
        ],
    }
    eb._merge_enrichment(profile, {"_source": "Wikipedia", "birth_date": "1906"})
    assert profile["biography_sources"][-1]["differs_from"] == {"birth_date": "record"}


def test_an_enriched_person_is_never_downgraded(monkeypatch, no_extras):
    monkeypatch.setattr(eb, "search_grokipedia", lambda n: None)
    monkeypatch.setattr(eb, "search_wikipedia", lambda n: None)
    person = {
        "name": "X Y",
        "enrichment_status": "enriched",
        "biographical_profile": {},
    }
    assert eb.enrich_person_from_sources(person, object())
    assert person["enrichment_status"] == "enriched"


def test_a_merge_keeps_every_sources_lookup():
    from src.extraction.people import _merge_biography_lookups

    a = {"Grokipedia": {"asked_at": "2026-12-01", "result": "not_found"}}
    b = {
        "Grokipedia": {"asked_at": "2026-12-09", "result": "found", "page": "p"},
        "Wikipedia": {"asked_at": "2026-12-09", "result": "not_found"},
    }
    got = _merge_biography_lookups(a, b)
    assert got["Grokipedia"]["result"] == "found" and set(got) == {
        "Grokipedia",
        "Wikipedia",
    }
    assert _merge_biography_lookups(b, a)["Grokipedia"]["result"] == "found"


def test_abbreviations_are_not_lookup_names_and_unknown_kinds_create_nothing(
    tmp_path, monkeypatch
):
    (tmp_path / "ss.json").write_text("{}")
    made = []
    monkeypatch.setattr(eb, "_create_provisional_group", lambda *a: made.append(a))
    aff = _stated(abbreviations=["SS"])
    eb._affiliation_group_file(aff, {"ss": "ss.json"}, tmp_path, {"name": "A"})
    assert (
        made  # not joined to the "SS" group: a new group (with SS as an alias) is made
    )
    made.clear()
    odd = _stated(group_kind="secret_society")
    assert (
        eb._affiliation_group_file(odd, {}, tmp_path, {"name": "A"}) is None
        and not made
    )


# ---- a source answered by the first extraction prompt is asked once more ---------------------------


def test_an_entry_without_its_whole_answer_is_asked_again():
    """Owner 2026-12-16 ("include all biography/people related fixes"): every stored entry before
    people 2.34 lacks ``values`` - it was extracted by a prompt that asked for no non-US ranks /
    units / schools and no group affiliations (Cunningham). Each such source is due once more.
    """
    legacy = {
        "enrichment_status": "enriched",
        "biographical_profile": {
            "biography_sources": [{"source": "Grokipedia"}, {"source": "Wikipedia"}]
        },
    }
    assert _pages(bs.sources_to_ask(legacy)) == ["Grokipedia", "Wikipedia"]
    recorded = {
        "enrichment_status": "enriched",
        "biographical_profile": {
            "biography_sources": [
                {"source": "Grokipedia", "values": {"rank": "x"}},
                {"source": "Wikipedia", "values": {"rank": "x"}},
            ]
        },
    }
    assert _pages(bs.sources_to_ask(recorded)) == []


def test_a_source_asked_again_keeps_its_credit_and_does_not_differ_from_itself():
    profile = {
        "birth_place": "Rathmines, Dublin",
        "biography_sources": [
            {
                "source": "Wikipedia",
                "page": "https://en.wikipedia.org/wiki/A",
                "fields_sourced": ["birth_place", "birth_date"],
            }
        ],
    }
    before = json.loads(json.dumps(profile))
    values = {"birth_place": "Dublin", "ranks": [{"rank": "Admiral of the Fleet"}]}
    profile["ranks"] = values["ranks"]  # what the merge fills
    entry = bs.source_entry(
        before, profile, "Wikipedia", {"page": "https://en.wikipedia.org/wiki/A"}, values,
        ["birth_place"],
    )  # fmt: skip
    assert "differs_from" not in entry  # a re-extraction is not a disagreement
    bs.put_entry(profile, entry)
    [only] = profile["biography_sources"]  # replaced, not added
    assert only["values"] == values
    # birth_place / birth_date were set by the replaced entry: still credited to Wikipedia
    assert set(only["fields_set"]) == {"birth_place", "birth_date", "ranks"}


def test_a_source_asked_again_still_differs_from_another_source():
    before = {
        "birth_place": "Mannheim",
        "biography_sources": [
            {"source": "Grokipedia", "page": "g", "fields_set": ["birth_place"]},
            {"source": "Wikipedia", "page": "w"},
        ],
    }
    entry = bs.source_entry(
        before,
        before,
        "Wikipedia",
        {"page": "w"},
        {"birth_place": "Munich"},
        ["birth_place"],
    )
    assert entry["differs_from"] == {"birth_place": "Grokipedia"}


def test_a_replaced_entry_keeps_its_place_so_credit_does_not_move():
    # two legacy entries both list birth_date; only Grokipedia is asked again: it stays first
    profile = {
        "biography_sources": [
            {"source": "Grokipedia", "page": "g", "fields_sourced": ["birth_date"]},
            {"source": "Wikipedia", "page": "w", "fields_sourced": ["birth_date"]},
        ]
    }
    bs.put_entry(
        profile,
        {
            "source": "Grokipedia",
            "page": "g",
            "values": {"birth_date": "x"},
            "fields_set": [],
        },
    )
    assert [s["source"] for s in profile["biography_sources"]] == [
        "Grokipedia",
        "Wikipedia",
    ]
    assert bs._first_setter(profile, "birth_date") == "Grokipedia"


def test_a_re_ask_that_finds_nothing_leaves_the_entry_and_is_not_asked_again(
    monkeypatch,
):
    from src.enrichment import enrichment_gate

    monkeypatch.setattr(enrichment_gate, "should_re_search", lambda d: False)
    today = utc_today_iso()
    person = {
        "enrichment_status": "enriched",
        "biographical_profile": {
            "biography_sources": [{"source": "Wikipedia", "page": "w"}],
            "biography_lookups": {
                "Wikipedia": {"asked_at": today, "result": "not_found"}
            },
        },
    }
    assert "Wikipedia" not in bs.sources_to_ask(
        person
    )  # the lookup, not the legacy rule, decides
    assert person["biographical_profile"]["biography_sources"] == [
        {"source": "Wikipedia", "page": "w"}
    ]
