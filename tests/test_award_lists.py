"""TODO item 12a (owner 2026-12-15): a person in the book's award list gets that award, citing the
list; "(P)" is posthumous; a narrative passage gives no award. Mention shapes from the S3 records
of Capt. Robert D. Rae and Lt. Col. William L. Turner (USA-E-XChannel, Appendix I)."""

import json

from src.extraction import award_lists as al

APPENDIX = {
    "Event_Name": "Appendix I: Recipients of the Distinguished Service Cross",
    "EventID": "2AXSD8972SW6BWRFHTT89YNFQ7",
    "Sub_event_Name": "Introductory note and complete alphabetical list of soldiers awarded the "
    "Distinguished Service Cross for operations described in the volume, including posthumous "
    "awards indicated by (P).",
    "Sub_eventID": "3DAKY579PAA565JJXE8FE05EJ0",
    "book": "USA-E-XChannel",
}
NARRATIVE = {
    "Event_Name": "The Capture of Cherbourg (8 June–1 July)",
    "EventID": "5TQNE72XEHV4RGDYCN36H9DNVD",
    "Sub_event_Name": "82d Airborne secures la Fière causeway and Merderet bridgehead.",
    "Sub_eventID": "7EXYM007VXH7G6M1XVMHRQKHHA",
    "book": "USA-E-XChannel",
    "original_text": "In the meantime, General Gavin ... committed the company of the 507th "
    "under Capt. R. D. Rae with orders to sweep the causeway stragglers across with him.",
}


def _rae():
    return {
        "name": "Robert D. Rae",
        "nationality": "USA",
        "event_mentions": [{**APPENDIX, "original_text": "Rae, Capt. Robert D."}],
    }


def test_a_listed_person_gets_the_award_citing_the_list():
    person = _rae()
    assert al.add_list_awards(person) == 1
    (award,) = person["biographical_profile"]["military_awards"]
    assert award["award"] == "Distinguished Service Cross"
    assert "posthumous" not in award
    listed = award["listed_in"]
    assert listed["EventID"] == APPENDIX["EventID"]
    assert listed["Sub_eventID"] == APPENDIX["Sub_eventID"]
    assert (
        listed["book"] == "USA-E-XChannel" and listed["line"] == "Rae, Capt. Robert D."
    )
    assert listed["heading"].startswith("Introductory note")


def test_p_is_posthumous():
    turner = {
        "name": "William L. Turner",
        "event_mentions": [
            {**APPENDIX, "original_text": "Turner, Lt. Col. William L. (P)"},
            {
                **NARRATIVE,
                "original_text": "fifty men of the 1st Battalion (Lt. Col. "
                "William L. Turner) had assembled in the regimental zone.",
            },
        ],
    }
    assert al.add_list_awards(turner) == 1
    (award,) = turner["biographical_profile"]["military_awards"]
    assert award["posthumous"] is True


def test_a_narrative_passage_gives_no_award():
    person = {
        "name": "R. D. Rae",
        "event_mentions": [
            NARRATIVE,
            # a narrative heading that names an award: not a list
            {
                **NARRATIVE,
                "Sub_event_Name": "Gavin is awarded the Silver Star for la Fière",
                "original_text": "Rae, Capt. Robert D.",
            },
            # a list heading, but the line is prose, not an entry
            {**APPENDIX, "original_text": "The awards below were made for gallantry."},
        ],
    }
    assert al.add_list_awards(person) == 0
    assert "biographical_profile" not in person


def test_headings_name_the_whole_award():
    """Review 2026-12-15: the award's whole name, not its first decoration word."""
    cases = {
        "Recipients of the Medal of Honor": "Medal of Honor",
        "Recipients of the Congressional Medal of Honor": "Congressional Medal of Honor",
        "Recipients of the Silver Star Medal": "Silver Star Medal",
        "Recipients of the Knight's Cross of the Iron Cross with Oak Leaves": (
            "Knight's Cross of the Iron Cross"
        ),
        "Recipients of the Order of the Bath": "Order of the Bath",
        "Appendix I: Recipients of the Distinguished Service Cross": (
            "Distinguished Service Cross"
        ),
        APPENDIX["Sub_event_Name"]: "Distinguished Service Cross",
    }
    for heading, award in cases.items():
        assert al._award_in(heading) == award, heading


def test_headings_that_are_not_one_award_lists_give_nothing(caplog):
    import logging

    assert al._award_in("Gavin awarded the Silver Star") is None  # no list
    assert al._award_in("List of units in the order of battle") is None  # no award
    # a casualty register is not an award list
    assert al._award_in("Register of casualties awarded the Purple Heart") is None
    with caplog.at_level(logging.WARNING):
        assert (
            al._award_in("Recipients of the Medal of Honor and the Bronze Star") is None
        )
    assert "two_awards_in_heading" in caplog.text


def test_entries_are_names_not_prose():
    rae = {"name": "Robert D. Rae"}
    assert al._is_entry("Rae, Capt. Robert D.", rae)
    assert not al._is_entry("Rae, however, ordered the company forward.", rae)
    assert not al._is_entry("Smith, Capt. John", rae)  # another person's entry
    assert al._is_entry("Müller, Hptm. Hans", {"name": "Hans Müller"})
    assert al._is_entry("De la Cruz, Pvt. J.", {"name": "J. De la Cruz"})
    assert al._is_entry("St. Clair, Lt. A.", {"name": "A. St. Clair"})


def test_the_event_heading_is_read_only_when_the_sub_event_has_none():
    person = {"name": "Robert D. Rae"}
    narrative_inside_appendix = {
        **APPENDIX,
        "Sub_event_Name": "Introductory note on the sources of the citations",
        "original_text": "Rae, Capt. Robert D.",
    }
    assert al.listed_award(narrative_inside_appendix, person) is None
    no_sub = {**APPENDIX, "Sub_event_Name": "", "original_text": "Rae, Capt. Robert D."}
    assert al.listed_award(no_sub, person)["award"] == "Distinguished Service Cross"


def test_an_award_already_recorded_gains_its_list_and_is_not_repeated():
    person = _rae()
    person["biographical_profile"] = {
        "military_awards": [
            {"award": "Distinguished Service Cross", "citation_text": "x"}
        ]
    }
    assert al.add_list_awards(person) == 1
    (award,) = person["biographical_profile"]["military_awards"]
    assert award["citation_text"] == "x" and award["listed_in"]["line"]
    assert al.add_list_awards(person) == 0  # idempotent


def test_a_listed_award_gains_its_posthumous_flag():
    turner = {
        "name": "William L. Turner",
        "event_mentions": [
            {**APPENDIX, "original_text": "Turner, Lt. Col. William L. (P)"}
        ],
        "biographical_profile": {
            "military_awards": [
                {"award": "Distinguished Service Cross", "listed_in": {"line": "x"}}
            ]
        },
    }
    assert al.add_list_awards(turner) == 1
    assert turner["biographical_profile"]["military_awards"][0]["posthumous"] is True


def test_the_award_validates_against_the_person_model():
    from src.extraction.people import MilitaryAward

    person = _rae()
    al.add_list_awards(person)
    MilitaryAward(**person["biographical_profile"]["military_awards"][0])


def test_the_phase3_step_saves_and_cites_only_people_it_changed(tmp_path, monkeypatch):
    people = tmp_path / "people"
    people.mkdir()
    (people / "robert d rae.json").write_text(json.dumps(_rae()))
    (people / "r d rae.json").write_text(
        json.dumps({"name": "R. D. Rae", "event_mentions": [NARRATIVE]})
    )
    saved, cited = [], []
    monkeypatch.setattr(
        "src.utils.record_delta.persist_delta",
        lambda f, base, mine, scope, entity=None: saved.append(f.name) or True,
    )
    assert al.run(tmp_path, cite=lambda p: cited.append(p["name"])) == 1
    assert saved == ["robert d rae.json"] and cited == ["Robert D. Rae"]


def test_an_uncited_listed_award_is_cited_on_a_later_run(tmp_path, monkeypatch):
    """Review: an award added in Phase 2 (its prefetch had already looked up citations) still
    gets its citation lookup from the Phase 3 step."""
    person = _rae()
    al.add_list_awards(person)
    people = tmp_path / "people"
    people.mkdir()
    (people / "robert d rae.json").write_text(json.dumps(person))
    cited = []

    def cite(p):
        cited.append(p["name"])
        p["biographical_profile"]["military_awards"][0]["citation_text"] = "For heroism"

    saved = []
    monkeypatch.setattr(
        "src.utils.record_delta.persist_delta",
        lambda f, base, mine, scope, entity=None: saved.append(f.name) or True,
    )
    assert al.run(tmp_path, cite=cite) == 1
    assert cited == ["Robert D. Rae"] and saved == ["robert d rae.json"]


def test_phase2_adds_list_awards_before_the_enrichment(tmp_path, monkeypatch):
    from src.extraction import people as P

    order = []
    monkeypatch.setattr(P, "_add_list_awards", lambda p: order.append("awards"))
    monkeypatch.setattr(
        P,
        "_enrich_person_phase2",
        lambda p, g, prefetched=False: order.append("enrich"),
    )
    monkeypatch.setattr(P, "_save_person_file", lambda f, p: True)
    P._create_new_person(
        _rae(), tmp_path, {}, "Robert D. Rae", "robert d rae", "01H", None
    )
    assert order == ["awards", "enrich"]


def test_the_step_is_wired_into_phase3():
    from pathlib import Path

    text = Path("phase3_enrich_data.py").read_text(encoding="utf-8")
    assert '_run_step("award_lists"' in text


# ---- second review (2026-12-15) ----------------------------------------------------------


def test_more_awards_after_the_first_give_none():
    for heading in (
        "Recipients of the Silver Star & Bronze Star",
        "Recipients of the Silver Star or Bronze Star",
        "Recipients of the Silver Star, Bronze Star and Purple Heart",
        "Recipients of the Silver Star / Bronze Star",
    ):
        assert al._award_in(heading) is None, heading
    assert al._award_in("Recipients of the Navy and Marine Corps Medal") == (
        "Navy and Marine Corps Medal"
    )


def test_the_surname_is_a_whole_word_and_the_initial_agrees():
    assert not al._is_entry("Ray, Capt. John", {"name": "Murray Smith"})
    assert not al._is_entry("Lee, Pvt. A.", {"name": "John Fleet"})
    assert not al._is_entry("Rae, Capt. John", {"name": "Robert D. Rae"})
    assert al._is_entry("Rae, Capt. Robert D.", {"name": "R. D. Rae"})
    # a surname-only record has no first name to check
    assert al._is_entry("Arnold, Capt. Edgar L.", {"name": "Arnold"})


def test_a_tried_citation_is_not_looked_up_every_run(tmp_path):
    person = _rae()
    al.add_list_awards(person)
    person["biographical_profile"]["military_awards"][0]["sourcing_attempts"] = [
        {"source": "Hall of Valor", "outcome": "not_found"}
    ]
    people = tmp_path / "people"
    people.mkdir()
    (people / "robert d rae.json").write_text(json.dumps(person))
    assert al.run(tmp_path, cite=lambda p: (_ for _ in ()).throw(AssertionError)) == 0


def test_an_award_with_its_abbreviation_is_the_same_award():
    assert al._norm("Distinguished Service Cross (DSC)") == al._norm(
        "Distinguished Service Cross"
    )


def test_a_legacy_sub_event_key_is_read():
    legacy = {
        "Event_Name": APPENDIX["Event_Name"],
        "Sub-event_Name": APPENDIX["Sub_event_Name"],
        "original_text": "Rae, Capt. Robert D.",
    }
    assert al.listed_award(legacy, {"name": "Robert D. Rae"})["award"] == (
        "Distinguished Service Cross"
    )


# ---- third review (2026-12-15) -------------------------------------------------------------


def test_a_rank_letter_is_not_the_first_initial():
    assert not al._is_entry("Rae, Capt. Robert D.", {"name": "Charles Rae"})
    assert not al._is_entry("Rae, Col. Robert D.", {"name": "Charles Rae"})
    assert al._is_entry("Rae, Capt. Robert D.", {"name": "Robert D. Rae"})
    assert al._is_entry(
        "Turner, Lt. Col. William L. (P)", {"name": "William L. Turner"}
    )


def test_an_award_name_ends_at_its_last_decoration_word():
    cases = {
        "Recipients of the Distinguished Service Cross at Omaha Beach": (
            "Distinguished Service Cross"
        ),
        "Recipients of the Silver Star who served in Normandy": "Silver Star",
        "Recipients of the Distinguished Service Cross of the 1st Division": (
            "Distinguished Service Cross"
        ),
        "Recipients of the Distinguished Service Cross Army Air Forces": (
            "Distinguished Service Cross"
        ),
        "Recipients of the Order of the Bath": "Order of the Bath",
        "Recipients of the Medal of Honor": "Medal of Honor",
    }
    for heading, award in cases.items():
        assert al._award_in(heading) == award, heading
    assert al._award_in("Recipients of the " + "Grand " * 30 + "Cross") is None


def test_no_citation_lookup_for_a_person_the_sources_cannot_ask_about(tmp_path):
    person = _rae()
    person.pop("nationality")
    people = tmp_path / "people"
    people.mkdir()
    (people / "robert d rae.json").write_text(json.dumps(person))
    al.run(tmp_path, cite=lambda p: (_ for _ in ()).throw(AssertionError("asked")))


def test_top_level_aliases_and_an_odd_profile():
    person = {
        "name": "Bob Smith",
        "aliases": ["Robert D. Rae"],
        "biographical_profile": "x",
    }
    assert al._is_entry("Rae, Capt. Robert D.", person)


# ---- fourth review (2026-12-15) ------------------------------------------------------------


def test_a_longer_order_name_is_skipped_not_cut():
    assert al._award_in("Recipients of the Order of the Red Banner of Labour") is None
    assert al._award_in("Recipients of the Order of St. Michael and St. George") is None
    assert al._award_in("Recipients of the Order of the Bath") == "Order of the Bath"


def test_more_ranks_and_a_ranked_name():
    assert al._is_entry("Rae, LTC Robert D.", {"name": "Robert D. Rae"})
    assert al._is_entry("Rae, Capt. Robert D.", {"name": "Capt. Robert D. Rae"})


def test_one_bad_record_does_not_stop_the_step(tmp_path, monkeypatch, caplog):
    import logging

    people = tmp_path / "people"
    people.mkdir()
    (people / "a bad.json").write_text(
        json.dumps({"name": "Bad", "biographical_profile": "x"})
    )
    (people / "robert d rae.json").write_text(json.dumps(_rae()))
    real = al._one_record

    def flaky(f, cite):
        if f.name == "a bad.json":
            raise RuntimeError("boom")
        return real(f, cite)

    monkeypatch.setattr(al, "_one_record", flaky)
    monkeypatch.setattr("src.utils.record_delta.persist_delta", lambda *a, **k: True)
    with caplog.at_level(logging.WARNING):
        assert al.run(tmp_path) == 1
    assert "OBSERV award_lists.record_failed" in caplog.text


def test_an_odd_profile_is_not_a_crash():
    assert al._uncited_listed({"name": "x", "biographical_profile": "x"}) is False
