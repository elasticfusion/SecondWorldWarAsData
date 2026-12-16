"""The person's full name, from the page the biography found (owner 2026-12-16, "Barton" ->
"Raymond O. Barton"): set with its source, the book's name kept as name and alias, new files named
by it, stored files never renamed."""

import json

from src.extraction import biography_sources as bs
from src.extraction import enrich_biographies as eb
from src.extraction import people
from src.utils.ids import new_ulid

GK = "https://grokipedia.com/page/"
WP = "https://en.wikipedia.org/wiki/"


def _person(**kw):
    p = {
        "PersonID": new_ulid(),
        "name": "Barton",
        "rank": "General",
        "event_mentions": [],
        "biographical_profile": {"biography_sources": [
            {"source": "Grokipedia", "page": GK + "Raymond_O._Barton", "confidence": 0.8},
            {"source": "Wikipedia", "page": WP + "Raymond_O._Barton", "confidence": 0.6},
        ]},
    }  # fmt: skip
    p.update(kw)
    return p


def test_full_name_is_taken_from_the_page_title_with_its_source():
    p = _person()
    assert bs.apply_full_name(p) is True
    assert p["name"] == "Barton" and p["full_name"] == "Raymond O. Barton"
    assert p["full_name_source"] == {
        "source": "Grokipedia",
        "page": GK + "Raymond_O._Barton",
        "page_title": "Raymond O. Barton",
    }
    assert p["aliases"] == ["Barton", "Raymond O. Barton"]
    assert bs.apply_full_name(p) is False  # set once


def test_a_name_the_book_already_gives_in_full_is_not_replaced():
    p = _person(name="Raymond O. Barton")
    assert bs.apply_full_name(p) is False and "full_name" not in p


def test_a_different_first_initial_is_another_person():
    p = _person(name="Charles Barton")
    assert bs.apply_full_name(p) is False


def test_the_enrichment_finish_step_sets_it(monkeypatch):
    monkeypatch.setattr(eb, "_source_award_citations", lambda p: None)
    monkeypatch.setattr(eb, "_derive_and_validate_title_memberships", lambda p, g: None)
    p = _person()
    eb._finish_enrichment(p, p["biographical_profile"], None, added=True)
    assert p["full_name"] == "Raymond O. Barton"


def test_a_new_person_file_is_named_by_the_full_name_and_indexed_by_the_book_name(
    tmp_path, monkeypatch
):
    def enrich(person, grok, prefetched=False):
        bs.apply_full_name(person)

    monkeypatch.setattr(people, "_enrich_person_phase2", enrich)
    monkeypatch.setattr(people, "_add_list_awards", lambda p: None)
    index = {}
    p = _person()
    assert people._create_new_person(
        p, tmp_path, index, "Barton", "barton", p["PersonID"], None
    )
    (fname,) = [f.name for f in tmp_path.glob("*.json")]
    assert fname.startswith("Raymond_O_Barton_") and index == {"barton": fname}
    assert json.loads((tmp_path / fname).read_text())["name"] == "Barton"


def test_a_person_without_a_full_name_keeps_the_book_name_in_the_file_name(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(people, "_enrich_person_phase2", lambda *a, **k: None)
    monkeypatch.setattr(people, "_add_list_awards", lambda p: None)
    p = _person()
    p["biographical_profile"] = {}
    assert people._create_new_person(
        p, tmp_path, {}, "Barton", "barton", p["PersonID"], None
    )
    assert next(tmp_path.glob("*.json")).name.startswith("Barton_")


def _scored(name, title, source, page):
    """A source entry whose confidence is the REAL scorer's (enrich_biographies._wikipedia_match)."""
    conf, _ = eb._wikipedia_match(name, title, "direct")
    return {"source": source, "page": page, "confidence": conf}


def test_a_surname_hit_is_not_the_full_name_it_is_a_candidate():
    """The real scorer gives "Barker" -> "Bob Barker" 0.8 (a surname-initial artefact)."""
    name = "Barker"
    entry = _scored(name, "Bob Barker", "Wikipedia", WP + "Bob_Barker")
    assert entry["confidence"] >= 0.8
    p = _person(name=name, biographical_profile={"biography_sources": [entry]})
    assert bs.apply_full_name(p) is True  # the record changed: a candidate was written
    assert "full_name" not in p and "full_name_source" not in p
    assert p["full_name_candidate"]["full_name"] == "Bob Barker"
    assert p["full_name_candidate"]["reason"] == "no_given_name_single_source"
    assert bs.apply_full_name(p) is False  # idempotent


def test_barton_is_set_when_two_sources_agree_though_the_real_scorer_gives_0_6():
    entries = [
        _scored("Barton", "Raymond O. Barton", "Grokipedia", GK + "Raymond_O._Barton"),
        _scored("Barton", "Raymond O. Barton", "Wikipedia", WP + "Raymond_O._Barton"),
    ]
    assert {e["confidence"] for e in entries} == {0.6}
    p = _person(biographical_profile={"biography_sources": entries})
    assert bs.apply_full_name(p) is True
    assert p["full_name"] == "Raymond O. Barton" and "full_name_candidate" not in p


def test_a_candidate_becomes_the_full_name_when_a_second_source_agrees():
    entry = _scored(
        "Barton", "Raymond O. Barton", "Wikipedia", WP + "Raymond_O._Barton"
    )
    p = _person(biographical_profile={"biography_sources": [entry]})
    assert bs.apply_full_name(p) and "full_name" not in p and p["full_name_candidate"]
    p["biographical_profile"]["biography_sources"].append(
        _scored("Barton", "Raymond O. Barton", "Grokipedia", GK + "Raymond_O._Barton")
    )
    assert bs.apply_full_name(p) and p["full_name"] == "Raymond O. Barton"
    assert "full_name_candidate" not in p


def test_one_source_passing_the_era_and_military_check_is_enough():
    entry = _scored(
        "Barton", "Raymond O. Barton", "Wikipedia", WP + "Raymond_O._Barton"
    )
    entry["values"] = {"birth_date": "1889-09-08", "ranks": [{"rank": "Major General"}]}
    p = _person(biographical_profile={"biography_sources": [entry]})
    assert bs.apply_full_name(p) and p["full_name"] == "Raymond O. Barton"
    modern = _scored("Barker", "Bob Barker", "Wikipedia", WP + "Bob_Barker")
    modern["values"] = {
        "birth_date": "1923-12-12"
    }  # in the era, but no military record
    q = _person(name="Barker", biographical_profile={"biography_sources": [modern]})
    assert bs.apply_full_name(q) and "full_name" not in q


def test_a_name_with_a_given_name_keeps_the_single_source_rule():
    entry = _scored(
        "Raymond Barton", "Raymond O. Barton", "Wikipedia", WP + "Raymond_O._Barton"
    )
    p = _person(
        name="Raymond Barton", biographical_profile={"biography_sources": [entry]}
    )
    assert bs.apply_full_name(p) and p["full_name"] == "Raymond O. Barton"
