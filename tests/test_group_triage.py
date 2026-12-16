"""What becomes of an extracted "group" that is not one (owner 2026-12-16; src/extraction/
group_triage): hyphens, chart fragments, operations, places, titles, commander forces, parents.
"""

import json

import pytest

from src.extraction import group_triage as gt
from src.utils.ids import new_ulid

EV, SE1, SE2 = new_ulid(), new_ulid(), new_ulid()
TEXT1 = (
    "The Colleville strong point was held by the 916th Grenadier Regiment. Company B moved forward "
    "with the 2d Battalion, 116th Infantry. Colonel Millett's force attacked. the Supreme Commander "
    "decided."
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import src.extraction.enrich_places as ep

    monkeypatch.setattr(ep, "enrich_place_from_grokipedia", lambda rec: None)
    monkeypatch.setattr(ep, "enrich_place_from_wikipedia", lambda rec: None)


def _ctx(tmp_path, **kw):
    se = {
        SE1: {
            "Sub-event_summary": "s1",
            "Sub-event_fulltext": {"Paragraph_001": TEXT1},
        },
        SE2: {
            "Sub-event_summary": "s2",
            "Sub-event_fulltext": {"Paragraph_001": "the Supreme Commander flew."},
        },
    }
    return gt.Ctx(
        tmp_path,
        {"book": "B", "author": "A", "series": "S"},
        EV,
        "Event",
        se,
        vocab={"commanding"},
        **kw,
    )


def _resp(*objs, seid=SE1):
    return {"groups": [{"sub_event_id": seid, "groups": list(objs)}]}


def _names(resp):
    return [o["name"] for it in resp["groups"] for o in it["groups"]]


def _vet(tmp_path, *objs, seid=SE1, ctx=None):
    r = _resp(*objs, seid=seid)
    c = ctx or _ctx(tmp_path)
    gt.vet_groups(r, "groups", "groups", c)
    return r, c


def test_a_line_break_hyphen_is_closed_in_the_answer(tmp_path):
    r, c = _vet(tmp_path, {"name": "NAVAL COM-MANDERS BRITTANY", "original_text": "x"})
    assert _names(r) == ["NAVAL COMMANDERS BRITTANY"] and c.counts["hyphen_fixed"] == 1


def test_a_broken_title_is_closed_up_then_routed_as_a_title(tmp_path):
    r, c = _vet(
        tmp_path,
        {
            "name": "COM-MANDING ADMIRAL. ATLANTIC COAST",
            "country": "DEU",
            "original_text": "x",
        },
    )
    assert _names(r) == [] and c.counts["title"] == 1
    [f] = [f for f in (tmp_path / "people").glob("*.json") if f.name != "index.json"]
    assert json.loads(f.read_text())["title"] == "COMMANDING ADMIRAL. ATLANTIC COAST"


def test_a_chart_fragment_makes_no_group(tmp_path):
    r, c = _vet(
        tmp_path,
        {"name": "Coast Artillery", "original_text": "Coast Artillery . . . . ."},
        {"name": "XV Corps", "original_text": "XV Corps attacked"},
    )
    assert _names(r) == ["XV Corps"] and c.counts["chart_fragment"] == 1


def test_an_operation_makes_no_group_and_is_counted(tmp_path):
    r, c = _vet(
        tmp_path, {"name": "OVERLORD", "original_text": "the OVERLORD plan began"}
    )
    assert _names(r) == [] and c.counts["operation"] == 1
    assert not (tmp_path / "people_groups").exists()


def test_an_operation_leaves_a_durable_pointer_once_per_sub_event_and_name(tmp_path):
    obj = {
        "name": "Operation Cobra",
        "original_text": "Operation Cobra began",
        "context": "c",
    }
    _vet(tmp_path, dict(obj))
    _vet(tmp_path, dict(obj))  # a re-run: not written twice
    lines = (tmp_path / gt.OPERATIONS_REVIEW).read_text().splitlines()
    [e] = [json.loads(x) for x in lines]
    assert (
        e["name"] == "Operation Cobra" and e["sub_event_id"] == SE1 and e["book"] == "B"
    )
    assert e["original_text"] == "Operation Cobra began" and e["event_id"] == EV
    _vet(tmp_path, dict(obj, name="Operation Neptune"))
    assert len((tmp_path / gt.OPERATIONS_REVIEW).read_text().splitlines()) == 2


def test_a_bare_code_name_is_an_operation_only_with_operation_context_in_the_quote(
    tmp_path,
):
    for quote in ("Greif was a German shepherd", "the ship Torch sailed"):
        r, c = _vet(
            tmp_path,
            {
                "name": quote.split()[0] if quote[0] == "G" else "Torch",
                "original_text": quote,
            },
        )
        assert c.counts.get("operation", 0) == 0
    r, c = _vet(
        tmp_path, {"name": "Greif", "original_text": "the Greif forces crossed"}
    )
    assert c.counts["operation"] == 1 and _names(r) == []
    r, c = _vet(tmp_path, {"name": "Torch", "original_text": "Operation Torch began"})
    assert c.counts["operation"] == 1


def test_the_operation_pointer_failure_is_alerted_with_an_action(tmp_path, monkeypatch):
    warned = []
    monkeypatch.setattr(gt, "observe_warn", lambda *a, **k: warned.append((a, k)))
    (tmp_path / "review").write_text("a file where a directory should be")
    r, _c = _vet(
        tmp_path, {"name": "Operation Cobra", "original_text": "Operation Cobra"}
    )
    assert _names(r) == [] and warned and "re-run Phase 2" in warned[0][1]["note"]


def test_a_chart_fragment_and_an_operation_are_informational_not_warnings(
    tmp_path, monkeypatch
):
    seen = []
    monkeypatch.setattr(
        gt, "observe_info", lambda scope, event, **k: seen.append(event)
    )
    monkeypatch.setattr(gt, "observe_warn_counted", lambda *a, **k: seen.append("WARN"))
    _vet(
        tmp_path,
        {"name": "Coast Artillery", "original_text": "Coast Artillery . . . ."},
        {"name": "Operation Cobra", "original_text": "Operation Cobra"},
    )
    assert "chart_fragment_dropped" in seen and "operation_not_a_group" in seen
    assert "WARN" not in seen


def test_an_uncertain_place_is_kept_as_a_group_and_flagged(tmp_path):
    r, c = _vet(
        tmp_path,
        {"name": "Pointe du Hoc concrete bunkers area", "original_text": "x"},
        {"name": "Fort Garry Horse", "original_text": "the Fort Garry Horse landed"},
    )
    assert _names(r) == ["Pointe du Hoc concrete bunkers area", "Fort Garry Horse"]
    first, second = r["groups"][0]["groups"]
    assert first["triage_flags"][0]["basis"] == "place_word_uncertain"
    assert "triage_flags" not in second  # a unit: certain, not flagged
    assert c.counts["place_uncertain"] == 1


def test_a_fortified_place_becomes_a_place_with_its_defender(tmp_path):
    groups = tmp_path / "people_groups"
    groups.mkdir()
    gid = new_ulid()
    (groups / "g.json").write_text(
        json.dumps({"GroupID": gid, "group_name": "916th Grenadier Regiment", "group_type": "military_unit",
                    "event_mentions": []})
    )  # fmt: skip
    q = "The Colleville strong point was held by the 916th Grenadier Regiment."
    r, c = _vet(
        tmp_path,
        {"name": "Colleville strong point", "original_text": q, "context": "defended"},
    )
    assert _names(r) == [] and c.counts["place"] == 1
    [pf] = [f for f in (tmp_path / "places").glob("*.json") if f.name != "index.json"]
    place = json.loads(pf.read_text())
    assert place["geography_type"] == "fortification"
    assert (
        place["event_mentions"][0]["Sub_eventID"] == SE1
        and place["event_mentions"][0]["original_text"] == q
    )
    assert place["origin"]["entity"] == "people_groups"
    [d] = place["defended_by"]
    assert d["group_name"] == "916th Grenadier Regiment" and d["original_text"] == q


def test_a_place_that_cannot_be_written_is_kept_as_a_flagged_group(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(gt, "route_place", lambda *a, **k: False)
    r, c = _vet(tmp_path, {"name": "WN 62", "original_text": "WN 62 held"})
    assert _names(r) == ["WN 62"]
    assert r["groups"][0]["groups"][0]["triage_flags"][0]["kind"] == "place"
    assert c.counts["place_kept"] == 1


def _people(tmp_path, *recs):
    d = tmp_path / "people"
    d.mkdir(exist_ok=True)
    idx = {}
    for i, r in enumerate(recs):
        (d / f"p{i}.json").write_text(json.dumps(r))
        idx[r["name"].lower()] = f"p{i}.json"
    (d / "index.json").write_text(json.dumps(idx))
    return d


def test_a_title_nobody_holds_becomes_one_unknown_person_per_title_and_side(tmp_path):
    obj = {
        "name": "Supreme Commander",
        "country": "USA",
        "original_text": "the Supreme Commander decided.",
    }
    r, c = _vet(tmp_path, dict(obj))
    assert _names(r) == [] and c.counts["title"] == 1
    r, c = _vet(
        tmp_path, dict(obj, original_text="the Supreme Commander flew."), seid=SE2
    )
    files = [f for f in (tmp_path / "people").glob("*.json") if f.name != "index.json"]
    assert len(files) == 1
    rec = json.loads(files[0].read_text())
    assert (
        rec["identity"] == "unknown_person"
        and rec["title"] == "Supreme Commander"
        and rec["side"] == "allied"
    )
    assert rec["identified_by"]["basis"] == "unresolved"
    assert {m["Sub_eventID"] for m in rec["event_mentions"]} == {SE1, SE2}
    assert all(m["title"] == "Supreme Commander" for m in rec["event_mentions"])


def test_a_title_held_by_a_person_of_its_sub_event_adds_the_title_to_his_mentions(
    tmp_path,
):
    pid = new_ulid()
    _people(tmp_path, {"PersonID": pid, "name": "Dwight D. Eisenhower", "rank": "General", "side": "allied",
                       "event_mentions": [{"Sub_eventID": SE1, "position_at_event": "Supreme Commander", "original_text": "Eisenhower"}]})  # fmt: skip
    r, _c = _vet(
        tmp_path,
        {
            "name": "Supreme Commander",
            "country": "USA",
            "original_text": "the Supreme Commander decided.",
        },
    )
    assert _names(r) == []
    rec = json.loads((tmp_path / "people" / "p0.json").read_text())
    added = [m for m in rec["event_mentions"] if m.get("identified_by")]
    assert (
        added[0]["identified_by"]["basis"] == "same_sub_event_role"
        and added[0]["identified_by"]["PersonID"] == pid
    )
    assert len([f for f in (tmp_path / "people").glob("*.json")]) == 2  # no new person


def test_a_title_that_heads_an_existing_command_links_it(tmp_path):
    groups = tmp_path / "people_groups"
    groups.mkdir()
    gid = new_ulid()
    (groups / "aeaf.json").write_text(
        json.dumps({"GroupID": gid, "group_name": "AEAF", "event_mentions": []})
    )
    _vet(
        tmp_path,
        {
            "name": "Commander-in-Chief, AEAF",
            "country": "GBR",
            "original_text": "the Commander-in-Chief, AEAF",
        },
    )
    [f] = [f for f in (tmp_path / "people").glob("*.json") if f.name != "index.json"]
    assert json.loads(f.read_text())["heads_group"]["GroupID"] == gid


def test_a_force_named_after_its_commander_is_ephemeral_with_the_commander(tmp_path):
    pid = new_ulid()
    _people(
        tmp_path,
        {
            "PersonID": pid,
            "name": "George V. Millett",
            "rank": "Colonel",
            "event_mentions": [{"Sub_eventID": SE1, "book": "B", "original_text": "q"}],
        },
    )
    r, c = _vet(
        tmp_path,
        {
            "name": "Colonel Millett's force",
            "original_text": "Colonel Millett's force attacked.",
        },
    )
    o = r["groups"][0]["groups"][0]
    assert o["organization_lifecycle"] == "ephemeral"
    assert o["commander"]["PersonID"] == pid and o["commander"][
        "original_text"
    ].startswith("Colonel Millett")
    assert c.counts["commander_linked"] == 1


def test_a_commander_force_without_a_resolved_person_is_not_marked_ephemeral(tmp_path):
    r, _c = _vet(tmp_path, {"name": "Colonel Millett's force", "original_text": "q"})
    o = r["groups"][0]["groups"][0]
    assert "organization_lifecycle" not in o and "commander" not in o


def test_a_commander_in_another_sub_event_and_book_is_not_linked(tmp_path):
    _people(tmp_path, {"PersonID": new_ulid(), "name": "George V. Millett", "rank": "Colonel",
                       "event_mentions": [{"Sub_eventID": SE2, "book": "OTHER", "original_text": "q"}]})  # fmt: skip
    r, c = _vet(tmp_path, {"name": "Colonel Millett's force", "original_text": "q"})
    o = r["groups"][0]["groups"][0]
    assert "commander" not in o and c.people().why == {"no_context": 1}


@pytest.mark.parametrize(
    "name", ["Germany's forces", "Wehrmacht's men", "Rangers' force"]
)
def test_a_nation_organisation_or_plural_unit_is_not_a_commander(tmp_path, name):
    r, c = _vet(tmp_path, {"name": name, "original_text": "q"})
    assert "organization_lifecycle" not in r["groups"][0]["groups"][0]
    assert not c.counts.get("commander_force")


def test_model_supplied_lifecycle_and_parent_organization_are_dropped(tmp_path):
    r, _c = _vet(tmp_path, {"name": "XV Corps", "original_text": "XV Corps attacked",
                            "organization_lifecycle": "ephemeral", "parent_organization": "Fake Army"})  # fmt: skip
    o = r["groups"][0]["groups"][0]
    assert "organization_lifecycle" not in o and "parent_organization" not in o


def test_unknown_person_titles_of_two_books_or_commands_are_two_records(tmp_path):
    def make(book, title, seid):
        ctx = _ctx(tmp_path)
        ctx.meta["book"] = book
        _vet(
            tmp_path,
            {"name": title, "country": "USA", "original_text": f"the {title} said"},
            seid=seid,
            ctx=ctx,
        )

    make("B1", "Chief of Staff, Third Army", SE1)
    make("B2", "Chief of Staff, Third Army", SE2)  # another book: its own record
    make("B1", "Chief of Staff, First Army", SE1)  # another command: its own record
    files = [f for f in (tmp_path / "people").glob("*.json") if f.name != "index.json"]
    assert len(files) == 3


def test_a_parent_is_kept_only_with_a_quote_that_is_in_the_text(tmp_path):
    quote = "Company B moved forward with the 2d Battalion, 116th Infantry"
    good = {"name": "Company B", "original_text": "Company B moved forward", "parent": "2d Battalion, 116th Infantry",
            "parent_quote": quote}  # fmt: skip
    bad = dict(good, name="Company C", parent_quote="Company C was in the 3d Battalion")
    r, _c = _vet(tmp_path, good, bad)
    g, b = r["groups"][0]["groups"]
    assert g["parent_organization"] == "2d Battalion, 116th Infantry"
    assert g["parent_group"] == {"GroupID": None, "group_name": "2d Battalion, 116th Infantry", "basis": "named_in_text",
                                 "original_text": quote, "Sub_eventID": SE1}  # fmt: skip
    assert "parent_group" not in b and "parent" not in b


def test_fields_only_the_pipeline_sets_are_never_taken_from_an_answer(tmp_path):
    r, _c = _vet(tmp_path, {"name": "XV Corps", "original_text": "XV Corps", "commander": {"PersonID": "x"},
                            "triage_flags": [1], "parent_group": {"x": 1}, "rejected_pages": [1]})  # fmt: skip
    o = r["groups"][0]["groups"][0]
    assert not {"commander", "triage_flags", "parent_group", "rejected_pages"} & set(o)


def test_an_item_with_an_unknown_sub_event_is_cleaned_but_not_routed(tmp_path):
    r, _c = _vet(
        tmp_path, {"name": "WN 62", "original_text": "x"}, seid="not-a-sub-event"
    )
    assert _names(r) == ["WN 62"]  # the normal path drops the mangled sub-event id


def test_the_batch_spec_wires_the_vet_hook_and_keeps_only_the_fields_triage_set():
    from unittest.mock import MagicMock

    from src.extraction import batch_parallel as bp

    spec = bp._people_groups_spec("this sub-event", MagicMock())
    assert callable(spec["vet"])
    rec = spec["make_record"]({"name": "X", "country": "USA", "organization_lifecycle": "ephemeral",
                               "commander": {"PersonID": new_ulid()}, "junk": 1})  # fmt: skip
    assert (
        rec["organization_lifecycle"] == "ephemeral"
        and "junk" not in rec
        and rec["nationality"] == "USA"
    )
    for rule in (
        "TITLE is a PERSON",
        "PLACE is not a unit",
        "OPERATION is not a unit",
        "parent_quote",
    ):
        assert rule in spec["prompt_header"]


def test_a_vetted_record_passes_the_schema_guard(tmp_path):
    from jsonschema import Draft7Validator

    from src.schemas.groups_output import GROUPS_OUTPUT_SCHEMA

    pid = new_ulid()
    rec = {"GroupID": new_ulid(), "group_name": "Colonel Millett's force", "organization_lifecycle": "ephemeral",
           "commander": {"PersonID": pid, "name": "George V. Millett", "rank": "Colonel", "basis": "surname", "original_text": "q"},
           "parent_group": {"GroupID": None, "group_name": "2d Bn", "basis": "named_in_text", "original_text": "q", "Sub_eventID": SE1},
           "triage_flags": [gt.flag("place", "place_word_in_name", "d", "q", PlaceID=new_ulid())],
           "rejected_pages": [{"url": "https://x", "source": "grokipedia", "reason": "title_differs", "rejected_at": "2026-12-16"}]}  # fmt: skip
    assert not list(Draft7Validator(GROUPS_OUTPUT_SCHEMA).iter_errors(rec))


def test_the_batch_path_writes_only_the_real_units_and_files_the_rest(
    tmp_path, monkeypatch
):
    """End to end through ``extract_people_groups_batch_async`` with a mocked Grok answer."""
    import asyncio
    from unittest.mock import MagicMock

    from src.extraction import batch_parallel as bp

    monkeypatch.setattr(bp, "_enrich_each", _noop_enrich)
    event = {"Event": {"EventID": EV, "Event_Name": "Event", "Sub-events": [
        {"Sub-eventID": SE1, "Sub-event_summary": "s1", "Sub-event_fulltext": {"Paragraph_001": TEXT1}}]}}  # fmt: skip
    answer = _resp(
        {"name": "2d Battalion, 116th Infantry", "country": "USA", "original_text": "the 2d Battalion, 116th Infantry"},
        {"name": "Coast Artillery", "country": "USA", "original_text": "Coast Artillery . . . . ."},
        {"name": "OVERLORD", "original_text": "the OVERLORD plan"},
        {"name": "Colleville strong point", "country": "DEU", "original_text": "The Colleville strong point was held"},
        {"name": "Supreme Commander", "country": "USA", "original_text": "the Supreme Commander decided."},
    )  # fmt: skip
    grok = MagicMock()
    grok.extract_json.return_value = answer
    res = asyncio.run(
        bp.extract_people_groups_batch_async(
            event, grok, tmp_path, {"book": "B", "author": "A", "series": "S"}
        )
    )
    assert res["count"] == 1
    written = [
        json.loads(f.read_text())["group_name"]
        for f in (tmp_path / "people_groups").glob("*.json")
        if f.name != "index.json"
    ]
    assert written == ["2d Battalion, 116th Infantry"]
    assert [
        json.loads(f.read_text())["geography_type"]
        for f in (tmp_path / "places").glob("*.json")
        if f.name != "index.json"
    ] == ["fortification"]
    assert [
        json.loads(f.read_text())["identity"]
        for f in (tmp_path / "people").glob("*.json")
        if f.name != "index.json"
    ] == ["unknown_person"]


async def _noop_enrich(*_a, **_k):
    return None


def test_a_title_request_queued_for_the_batch_writes_nothing_and_is_repeated(
    tmp_path, monkeypatch
):
    import asyncio
    from unittest.mock import MagicMock

    from src.extraction import batch_parallel as bp
    from src.grok_client import BatchModeCollecting

    monkeypatch.setattr(bp, "_enrich_each", _noop_enrich)
    event = {"Event": {"EventID": EV, "Event_Name": "Event", "Sub-events": [
        {"Sub-eventID": SE1, "Sub-event_summary": "s1", "Sub-event_fulltext": {"Paragraph_001": TEXT1}}]}}  # fmt: skip
    first = MagicMock()
    first.extract_json.side_effect = [_resp({"name": "XV Corps", "original_text": "XV Corps"},
                                           {"name": "Supreme Commander", "original_text": "the Supreme Commander decided."}),
                                      BatchModeCollecting()]  # fmt: skip
    res = asyncio.run(
        bp.extract_people_groups_batch_async(
            event, first, tmp_path, {"book": "B", "author": "A", "series": "S"}
        )
    )
    assert res["count"] == 0
    assert not (tmp_path / "people_groups").exists() or not [
        f for f in (tmp_path / "people_groups").glob("*.json") if f.name != "index.json"
    ]
