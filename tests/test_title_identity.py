"""A title is a person (owner 2026-12-16): resolution by the sub-event's own people, then one Grok
request (BookID + RequestID, a quote that is in the text), else an unknown person."""

import json
from unittest.mock import MagicMock


from src.extraction import title_identity as ti
from src.extraction.person_match import PersonIndex, person_rec
from src.schemas import ENTITY_SCHEMA_VERSIONS  # noqa: F401
from src.utils import request_identity
from src.utils.ids import new_ulid

SE = new_ulid()
TEXT = "At Versailles the Supreme Commander, General Eisenhower, decided to launch the attack on 6 June 1944."


def _person(name, position, se=SE, side=None, rank="General"):
    return {
        "PersonID": new_ulid(),
        "name": name,
        "rank": rank,
        "side": side,
        "event_mentions": [
            {
                "Sub_eventID": se,
                "position_at_event": position,
                "original_text": f"{name} {position}",
            }
        ],
    }


def _idx(*people):
    return PersonIndex([person_rec(p) for p in people])


def test_a_title_kind_is_book_bound_so_its_request_carries_both_ids():
    assert "title_person" in request_identity.BOOK_BOUND


def test_side_comes_from_the_alliance_then_the_country():
    assert ti.side_of("DEU", None) == "axis"
    assert ti.side_of(None, ["Allied Powers"]) == "allied"
    assert ti.side_of("USA", ["Axis Powers"]) == "axis"
    assert ti.side_of(None, None) is None


def test_the_holder_of_the_same_post_in_the_same_sub_event_is_the_person():
    ike = _person("Dwight D. Eisenhower", "Supreme Commander", side="allied")
    other = _person(
        "Bernard Montgomery", "Commander of the 21st Army Group", side="allied"
    )
    person, quote, basis = ti.by_role(
        "Supreme Commander", [SE], _idx(ike, other), "allied"
    )
    assert (
        person.person_id == ike["PersonID"]
        and basis == ti.SAME_SUB_EVENT
        and "Eisenhower" in quote
    )


def test_a_deputy_or_chief_of_staff_of_the_post_is_not_its_holder():
    morgan = _person(
        "Frederick E. Morgan", "Chief of Staff to the Supreme Allied Commander (COSSAC)"
    )
    person, _q, why = ti.by_role("Supreme Allied Commander", [SE], _idx(morgan), None)
    assert person is None and why == "none"


def test_two_holders_in_one_sub_event_are_ambiguous():
    a = _person("A One", "Supreme Commander")
    b = _person("B Two", "Supreme Commander")
    assert ti.by_role("Supreme Commander", [SE], _idx(a, b), None)[2] == "ambiguous"


def test_the_side_must_fit():
    hitler = _person("Adolf Hitler", "Supreme Commander", side="axis")
    assert ti.by_role("Supreme Commander", [SE], _idx(hitler), "allied")[0] is None


def _client(answer, rid="0123456789abcdef"):
    c = MagicMock()
    c.extract_json.return_value = answer
    c.request_id_for.return_value = rid
    return c


def test_grok_names_the_person_with_a_quote_that_is_in_the_text():
    ike = _person("Dwight D. Eisenhower", "Allied commander")
    c = _client(
        {
            "person": {
                "name": "Dwight D. Eisenhower",
                "quote": "the Supreme Commander, General Eisenhower, decided",
                "side": "allied",
                "date": "1944-06-06",
            }
        }
    )
    h = ti.by_grok(
        c,
        "Supreme Commander",
        "allied",
        SE,
        TEXT,
        {"book": "B", "author": "A"},
        _idx(ike),
    )
    assert h.basis == ti.GROK_CONTEXT and h.person.person_id == ike["PersonID"]
    assert h.request_id == "0123456789abcdef" and h.date == "1944-06-06"
    assert h.quote_shows == "title_and_surname"
    kwargs = c.extract_json.call_args.kwargs
    assert (
        kwargs["cache_type"] == "title_person"
    )  # a book-bound kind: the client stamps BookID + RequestID
    assert "Supreme Commander" in c.extract_json.call_args.args[0]


def test_a_quote_that_is_not_in_the_text_is_never_used(monkeypatch):
    warned = []
    monkeypatch.setattr(ti, "observe_warn", lambda *a, **k: warned.append(k))
    c = _client(
        {
            "person": {
                "name": "Dwight D. Eisenhower",
                "quote": "the Supreme Commander flew to London",
                "side": "allied",
            }
        }
    )
    assert ti.by_grok(c, "Supreme Commander", "allied", SE, TEXT, {}, _idx()) is None
    assert warned and "NOT used" in warned[0]["note"]


def test_a_quote_that_shows_neither_the_title_nor_the_name_is_not_used():
    c = _client(
        {
            "person": {
                "name": "Omar Bradley",
                "quote": "decided to launch the attack on 6 June 1944",
                "side": "allied",
            }
        }
    )
    assert ti.by_grok(c, "Supreme Commander", "allied", SE, TEXT, {}, _idx()) is None


def test_no_person_answer_is_no_holder():
    assert (
        ti.by_grok(
            _client({"person": None}), "Supreme Commander", None, SE, TEXT, {}, _idx()
        )
        is None
    )
    assert (
        ti.by_grok(_client({}), "Supreme Commander", None, SE, TEXT, {}, _idx()) is None
    )


def test_a_named_person_without_a_people_record_keeps_the_name_given():
    c = _client(
        {
            "person": {
                "name": "Dwight D. Eisenhower",
                "quote": "the Supreme Commander, General Eisenhower",
                "side": "allied",
            }
        }
    )
    h = ti.by_grok(c, "Supreme Commander", "allied", SE, TEXT, {}, _idx())
    assert h.person is None and h.candidate_name == "Dwight D. Eisenhower"


def test_resolution_order_role_then_grok_then_unresolved():
    ike = _person("Dwight D. Eisenhower", "Supreme Commander", side="allied")
    c = _client({"person": None})
    h = ti.resolve_title("Supreme Commander", "allied", [SE], {SE: TEXT}, _idx(ike), c)
    assert h.basis == ti.SAME_SUB_EVENT and not c.extract_json.called
    h = ti.resolve_title(
        "Supreme Commander", "allied", [SE], {SE: TEXT}, _idx(), c, own_quote="q"
    )
    assert h.basis == ti.UNRESOLVED and h.quote == "q" and c.extract_json.called
    h = ti.resolve_title("Supreme Commander", "allied", [SE], {}, _idx(), None)
    assert h.basis == ti.UNRESOLVED


def test_identified_by_carries_basis_quote_and_request_id():
    h = ti.Holder(ti.GROK_CONTEXT, None, "q", "rid", "Name", "allied", "1944")
    assert h.identified_by("Supreme Commander") == {
        "basis": "grok_context", "quote": "q", "request_id": "rid", "candidate_name": "Name",
        "title": "Supreme Commander", "side": "allied", "date": "1944", "resolved_at": h.identified_by("x")["resolved_at"],
    }  # fmt: skip


def test_the_command_a_title_heads_is_linked_only_when_it_exists():
    names = {"aeaf": {"GroupID": new_ulid(), "group_name": "AEAF"}}
    assert ti.heads_group_of("Commander-in-Chief, AEAF", names)["group_name"] == "AEAF"
    assert ti.heads_group_of("Commander-in-Chief, AEAF", {}) is None
    assert ti.heads_group_of("Supreme Commander", names) is None


def test_an_unknown_person_record_validates_against_the_people_schema():
    from src.schemas.people_output import PEOPLE_OUTPUT_SCHEMA
    from jsonschema import Draft7Validator

    h = ti.Holder(ti.UNRESOLVED, None, "the Supreme Commander said", side="allied")
    m = ti.title_mention(
        {"EventID": new_ulid(), "Sub_eventID": SE, "book": "B", "original_text": "x"},
        "Supreme Commander",
        h,
    )
    rec = ti.unknown_person_record(
        new_ulid(),
        "Supreme Commander",
        "allied",
        h,
        {"GroupID": new_ulid(), "group_name": "SHAEF", "basis": "title_names_command"},
        [m],
    )
    errors = list(
        Draft7Validator(PEOPLE_OUTPUT_SCHEMA).iter_errors(json.loads(json.dumps(rec)))
    )
    assert not errors, errors


# ---- review fixes: S1 / S2 / S3 / S5 / W5 / W6 ----------------------------------------------------


def _ask(person, people=(), title="Supreme Commander", text=TEXT):
    return ti.by_grok(
        _client({"person": person}),
        title,
        "allied",
        SE,
        text,
        {"book": "B"},
        _idx(*people),
    )


def test_a_name_with_no_word_is_never_used_and_never_raises(monkeypatch):
    warned = []
    monkeypatch.setattr(ti, "observe_warn", lambda *a, **k: warned.append(k))
    for bad in ("", "   ", "...", "123", "-- ."):
        assert (
            _ask({"name": bad, "quote": "the Supreme Commander, General Eisenhower"})
            is None
        )
    assert len(warned) == 5 and all("no word" in w["note"] for w in warned)


def test_holder_from_with_no_words_does_not_raise():
    h = ti._holder_from({"name": " . ", "quote": "q"}, "allied", _idx(), SE, None)
    assert h.person is None and h.candidate_name == "."


def test_the_surname_must_be_a_word_of_the_quote_of_three_letters_or_more():
    t = "the Supreme Commander said that a general ran things"
    ok = {"name": "Dwight Eisenhower", "quote": "the Supreme Commander said"}
    assert ti._shows("Supreme Commander", ok, t) == "title"
    # "Ike" is shorter than three letters; "Eisen" is a prefix of no word of the quote
    assert (
        ti._shows("Bosun", {"name": "X Ike", "quote": "the Supreme Commander said"}, t)
        is None
    )
    t2 = "General Eisenhower decided and the Gen. staff agreed"
    assert (
        ti._shows(
            "Bosun", {"name": "A Eisen", "quote": "General Eisenhower decided"}, t2
        )
        is None
    )
    assert (
        ti._shows(
            "Bosun", {"name": "A Eisenhower", "quote": "General Eisenhower decided"}, t2
        )
        == "surname_only"
    )
    # a surname inside another word ("Gen" in "General") is not shown
    assert (
        ti._shows("Bosun", {"name": "A Gen", "quote": "General Eisenhower decided"}, t2)
        is None
    )


def test_a_quote_that_shows_only_the_title_does_not_link_a_person_outside_the_sub_event():
    elsewhere = _person(
        "Dwight D. Eisenhower", "Supreme Commander", se=new_ulid(), side="allied"
    )
    h = _ask(
        {"name": "Dwight D. Eisenhower", "quote": "the Supreme Commander, General"},
        [elsewhere],
    )
    assert h.person is None and h.candidate_name == "Dwight D. Eisenhower"
    assert h.quote_shows == "title"
    here = _person("Dwight D. Eisenhower", "x", side="allied")
    h2 = _ask(
        {"name": "Dwight D. Eisenhower", "quote": "the Supreme Commander, General"},
        [here],
    )
    assert h2.person is not None and h2.quote_shows == "title"
    assert h2.identified_by("Supreme Commander")["quote_shows"] == "title"


def test_the_models_name_date_and_quote_are_capped():
    big = "General Eisenhower " + "x" * 900
    text = TEXT + " " + big
    h = _ask(
        {"name": "Dwight Eisenhower " + "y" * 300, "quote": big, "date": "d" * 200},
        text=text,
    )
    assert h is None or (
        len(h.candidate_name or "") <= 120
        and len(h.date or "") <= 60
        and len(h.quote or "") <= 600
    )
    h = ti._holder_from(
        {"name": "N" * 500, "quote": "q", "date": "d" * 200}, "allied", _idx(), SE, None
    )
    assert len(h.candidate_name) == 120 and len(h.date) == 60


def test_chief_of_staff_must_name_the_same_command_as_the_title():
    assert ti.role_fits("Chief of Staff, Third Army", "Chief of Staff, Third Army")
    assert not ti.role_fits("Chief of Staff, Third Army", "Chief of Staff, First Army")
    assert not ti.role_fits("Chief of Staff, Third Army", "Chief of Staff")
    assert ti.role_fits(
        "Commanding General, VII Corps", "Commanding General, VII Corps"
    )
    assert not ti.role_fits(
        "Commanding General, VII Corps", "Commanding General, V Corps"
    )
    assert ti.role_fits(
        "Supreme Commander", "Supreme Commander"
    )  # other posts: unchanged


def test_a_record_with_no_side_does_not_pass_a_side_check():
    nobody = _person("Adolf Hitler", "Supreme Commander", side=None)
    assert ti.by_role("Supreme Commander", [SE], _idx(nobody), "axis")[0] is None
    assert ti.by_role("Supreme Commander", [SE], _idx(nobody), None)[0] is not None


def test_quote_shows_is_in_the_people_schema():
    from src.schemas._common import IDENTIFIED_BY

    assert "quote_shows" in IDENTIFIED_BY["properties"]
