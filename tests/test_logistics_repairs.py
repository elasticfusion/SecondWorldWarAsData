"""Logistics repairs (owner 2026-12-16): dates from the context, units by exact name and merge
pointer, places from the quote / paragraph, a unit's plain movement moved to the unit.
"""

import json
from pathlib import Path

import pytest

from src.extraction import group_resolver as gr
from src.extraction import logistics as L
from src.extraction import logistics_repairs as lr

EV = "01HZZZZZZZZZZZZZZZZZZZZEV1"
SE = "01HZZZZZZZZZZZZZZZZZZZZSE1"
G_TODT = "01HZZZZZZZZZZZZZZZZZZZZGT1"
G_8TH = "01HZZZZZZZZZZZZZZZZZZZZG81"
G_OLD = "01HZZZZZZZZZZZZZZZZZZZZG0D"
P_UTAH = "01HZZZZZZZZZZZZZZZZZZZZPT1"
D6, D7 = "01HZZZZZZZZZZZZZZZZZZZZD06", "01HZZZZZZZZZZZZZZZZZZZZD07"
L_TODT, L_MOVE, L_NOUNIT, L_NODATE = (
    f"01HZZZZZZZZZZZZZZZZZZZZ{x}" for x in ("XT1", "XM1", "XN1", "XD1")
)

PARAS = {
    "Paragraph_010": "On 6 June the 8th Infantry landed on UTAH Beach.",
    "Paragraph_011": "Immediately 18,000 men of Organization Todt were taken off construction work.",
    "Paragraph_012": "Late on 7 June the battalions moved inland to their objectives.",
}


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _entity(d: Path, name: str, rec: dict) -> None:
    _write(d / name, rec)
    idx = (
        json.loads((d / "index.json").read_text())
        if (d / "index.json").exists()
        else {}
    )
    idx[name[:-5]] = name
    _write(d / "index.json", idx)


def _mention(paragraph=None):
    m = {"EventID": EV, "Sub_eventID": SE}
    if paragraph is not None:
        m["paragraph_numbers"] = [paragraph]
    return m


def _logistics(lid, kind, quote, paragraph, orgs=(), temporal=None):
    return {
        "LogisticsID": lid,
        "logistics_type": kind,
        "category": "general",
        "description": quote,
        "original_text": quote,
        "temporal": temporal or {"date_start": "unknown", "date_type": "unknown"},
        "status": "unresolved",
        "event_mentions": [_mention(paragraph)],
        "impacted_organizations": list(orgs),
        "_schema_version": "2.27",
    }


@pytest.fixture
def tree(tmp_path):
    out = tmp_path
    _write(
        out / "content" / "B" / "chapter1full-event.json",
        {
            "Event": {
                "EventID": EV,
                "Sub-events": [{"Sub-eventID": SE, "Sub-event_fulltext": PARAS}],
            }
        },
    )
    groups = out / "people_groups"
    for gid, name in ((G_TODT, "Organization Todt"), (G_8TH, "8th Infantry")):
        _entity(
            groups,
            f"{gid}.json",
            {
                "GroupID": gid,
                "group_name": name,
                "event_mentions": [{"EventID": EV, "Sub_eventID": SE}],
            },
        )
    _entity(
        out / "places",
        f"{P_UTAH}.json",
        {
            "PlaceID": P_UTAH,
            "current_name": "UTAH Beach",
            "event_mentions": [_mention()],
        },
    )
    for did, day, quote in (
        (D6, "1944-06-06", "On 6 June the 8th Infantry landed on UTAH Beach."),
        (
            D7,
            "1944-06-07",
            "Late on 7 June the battalions moved inland to their objectives.",
        ),
    ):
        _entity(
            out / "dates",
            f"{did}.json",
            {
                "DateID": did,
                "date_start": day,
                "event_mentions": [
                    {"EventID": EV, "Sub_eventID": SE, "original_text": quote}
                ],
            },
        )
    logistics = out / "logistics"
    recs = [
        _logistics(
            L_TODT,
            "capacity_constraint",
            "Immediately 18,000 men of Organization Todt were taken off construction work.",
            11,
            [{"group_name": "Organization Todt", "impact_description": ""}],
        ),
        _logistics(
            L_MOVE,
            "movement",
            "Late on 7 June the battalions moved inland to their objectives.",
            12,
            [{"PeopleGroupID": G_OLD, "group_name": "8th Infantry"}],
        ),
        _logistics(
            L_NOUNIT, "reinforcement", "Reinforcements could not be spared.", 11
        ),
        _logistics(
            L_NODATE,
            "supply_shortage",
            "The 8th Infantry lacked vehicles on UTAH Beach.",
            10,
        ),
    ]
    for r in recs:
        _entity(logistics, f"{r['LogisticsID']}.json", r)
    return out


def _load(out: Path, lid: str):
    p = out / "logistics" / f"{lid}.json"
    return json.loads(p.read_text()) if p.exists() else None


def test_an_unnumbered_group_links_by_its_exact_name(tree):
    lr.repair_logistics(tree)
    rec = _load(tree, L_TODT)
    assert rec["impacted_organizations"][0]["PeopleGroupID"] == G_TODT


def test_a_stale_group_id_is_re_resolved_and_the_movement_goes_to_the_unit(tree):
    counts = lr.repair_logistics(tree)
    assert counts["group_repointed"] == 1 and counts["recorded_on_units"] == 1
    rec = _load(tree, L_MOVE)  # the logistics record is KEPT, marked ...
    assert rec["recorded_on_unit"] == [G_8TH]
    assert rec["impacted_organizations"][0]["PeopleGroupID"] == G_8TH
    group = json.loads((tree / "people_groups" / f"{G_8TH}.json").read_text())
    (mv,) = group["movements"]  # ... and the unit holds it, with its provenance
    assert mv["LogisticsID"] == L_MOVE and mv["Sub_eventID"] == SE
    assert mv["original_text"].startswith("Late on 7 June")
    assert (mv["date"], mv["DateID"], mv["date_basis"]) == (
        "1944-06-07",
        D7,
        "same_sentence",
    )
    # the unit mentions the sub-event, so the link pass lists it there
    assert any(
        m.get("Sub_eventID") == SE
        and m.get("original_text", "").startswith("Late on 7 June")
        for m in group["event_mentions"]
    )


def test_the_link_pass_lists_the_unit_in_the_movements_sub_event(tree):
    from src.extraction.sub_event_links import record_mentions

    lr.repair_logistics(tree)
    group = json.loads((tree / "people_groups" / f"{G_8TH}.json").read_text())
    assert SE in {m.get("Sub_eventID") for m in record_mentions(group)}


def test_a_re_extracted_movement_is_not_given_twice(tree):
    lr.repair_logistics(tree)
    path = tree / "logistics" / f"{L_MOVE}.json"
    rec = json.loads(path.read_text())
    new_id = "01HZZZZZZZZZZZZZZZZZZZZXM2"  # a Phase 2 re-run mints a new LogisticsID
    rec.update(LogisticsID=new_id, recorded_on_unit=None)
    _entity(tree / "logistics", f"{new_id}.json", rec)
    lr.repair_logistics(tree)
    group = json.loads((tree / "people_groups" / f"{G_8TH}.json").read_text())
    assert len(group["movements"]) == 1


def test_a_missing_group_record_keeps_the_movement_unmarked(tree):
    (tree / "people_groups" / f"{G_8TH}.json").unlink()
    counts = lr.repair_logistics(tree)
    assert not _load(tree, L_MOVE).get("recorded_on_unit")
    assert counts["recorded_on_units"] == 0


def test_a_failed_group_write_is_retried_without_a_second_copy(tree, monkeypatch):
    import src.utils.record_delta as rd

    real = rd.persist_delta
    monkeypatch.setattr(rd, "persist_delta", lambda *a, **k: False)
    counts = lr.repair_logistics(tree)
    assert counts["write_failed"] >= 1 and not _load(tree, L_MOVE).get(
        "recorded_on_unit"
    )
    monkeypatch.setattr(rd, "persist_delta", real)
    lr.repair_logistics(tree)
    group = json.loads((tree / "people_groups" / f"{G_8TH}.json").read_text())
    assert len(group["movements"]) == 1 and _load(tree, L_MOVE)["recorded_on_unit"] == [
        G_8TH
    ]


def test_an_unreadable_merge_pointer_never_drops_a_link(tree, monkeypatch):
    from src.utils import id_aliases

    monkeypatch.setattr(id_aliases, "resolve", lambda entity, rid: None)
    counts = lr.repair_logistics(tree)
    org = _load(tree, L_MOVE)["impacted_organizations"][0]
    assert org["PeopleGroupID"] == G_OLD and counts["group_alias_unreadable"] == 1


def test_a_stale_id_that_resolves_to_nothing_is_kept(tree):
    path = tree / "logistics" / f"{L_MOVE}.json"
    rec = json.loads(path.read_text())
    rec["impacted_organizations"] = [{"PeopleGroupID": G_OLD, "group_name": "Rangers"}]
    path.write_text(json.dumps(rec))
    counts = lr.repair_logistics(tree)
    org = _load(tree, L_MOVE)["impacted_organizations"][0]
    assert org["PeopleGroupID"] is None and org["stale_PeopleGroupID"] == G_OLD
    assert counts["group_unlinked_stale"] == 1


def test_a_named_unresolved_unit_is_not_replaced_by_one_from_the_quote(tree):
    path = tree / "logistics" / f"{L_NODATE}.json"
    rec = json.loads(path.read_text())
    rec["impacted_organizations"] = [{"group_name": "Rangers"}]  # unresolved, but named
    path.write_text(json.dumps(rec))
    lr.repair_logistics(tree)
    orgs = _load(tree, L_NODATE)["impacted_organizations"]
    assert orgs == [{"group_name": "Rangers", "PeopleGroupID": None}] or orgs == [
        {"group_name": "Rangers"}
    ]


def test_a_malformed_record_is_skipped_and_counted(tree):
    path = tree / "logistics" / f"{L_TODT}.json"
    rec = json.loads(path.read_text())
    rec["impacted_organizations"] = [
        {"PeopleGroupID": ["not", "an", "id"], "group_name": "X"}
    ]
    rec["event_mentions"] = [
        {"EventID": EV, "Sub_eventID": SE, "paragraph_numbers": "x"}
    ]
    path.write_text(json.dumps(rec))
    counts = lr.repair_logistics(tree)
    assert counts["records"] == 4  # the others were repaired either way
    assert _load(tree, L_NODATE)["temporal"]["date_basis"] == "same_paragraph"


def test_an_unverified_model_date_is_model_context():
    ex = L.LogisticsExtraction.model_validate(
        {
            "type": "movement",
            "category": "general",
            "description": "d",
            "severity": "low",
            "original_text": "The battalions moved inland.",
            "date_start": "1944-06-07",
            "date_source": "On 7 June",
        }
    )
    assert L._build_temporal(ex, {}).date_basis == "model_context"


def test_a_movement_with_no_unit_stays_and_is_counted(tree):
    counts = lr.repair_logistics(tree)
    assert counts["movement_without_group"] == 1 and _load(tree, L_NOUNIT) is not None


def test_the_date_comes_from_the_same_paragraph(tree):
    lr.repair_logistics(tree)
    t = _load(tree, L_NODATE)["temporal"]
    assert (t["date_start"], t["DateID_start"], t["date_basis"]) == (
        "1944-06-06",
        D6,
        "same_paragraph",
    )
    assert t["date_paragraph"] == 10 and t["date_source_text"].startswith("On 6 June")


def test_a_paragraph_without_a_date_takes_the_nearest(tree):
    lr.repair_logistics(tree)
    t = _load(tree, L_TODT)["temporal"]
    assert (
        t["date_basis"] == "nearby_text" and t["date_paragraph"] == 10
    )  # tie: the one before


def test_a_stated_date_is_kept(tree):
    path = tree / "logistics" / f"{L_TODT}.json"
    rec = json.loads(path.read_text())
    rec["temporal"] = {"date_start": "1944-05", "date_type": "specific"}
    path.write_text(json.dumps(rec))
    lr.repair_logistics(tree)
    assert _load(tree, L_TODT)["temporal"] == {
        "date_start": "1944-05",
        "date_type": "specific",
    }


def test_the_unit_and_place_named_in_the_quote_are_linked(tree):
    counts = lr.repair_logistics(tree)
    rec = _load(tree, L_NODATE)
    assert rec["impacted_organizations"] == [
        {"PeopleGroupID": G_8TH, "group_name": "8th infantry", "link_basis": "quote"}
    ]
    assert rec["impacted_places"] == [
        {"PlaceID": P_UTAH, "place_name": "UTAH Beach", "place_basis": "quote"}
    ]
    assert counts["group_from_quote"] == 1 and counts["place_linked"] >= 1


def test_the_repair_is_idempotent(tree):
    lr.repair_logistics(tree)
    snapshot = {p.name: p.read_text() for p in sorted(tree.rglob("*.json"))}
    again = lr.repair_logistics(tree)
    assert {p.name: p.read_text() for p in sorted(tree.rglob("*.json"))} == snapshot
    assert again["dated"] == again["recorded_on_units"] == again["group_linked"] == 0


def test_resolve_group_by_name_is_unique_only(tmp_path):
    groups = tmp_path / "people_groups"
    _entity(groups, "a.json", {"GroupID": G_TODT, "group_name": "SHAEF"})
    _entity(
        groups,
        "b.json",
        {"GroupID": G_8TH, "group_name": "Allied HQ", "aliases": ["SHAEF"]},
    )
    names = gr.build_group_name_index(groups)
    assert gr.resolve_group_by_name("SHAEF", names) is None  # two records carry it
    assert gr.resolve_group_by_name("allied hq", names) == G_8TH


def test_phase2_keeps_the_stated_number_and_planned_status():
    item = L._normalize_logistics_shape(
        {
            "type": "reinforcement",
            "category": "general",
            "description": "d",
            "severity": "medium",
            "status": "planned",
            "quantity": {"amount": 3, "unit": "divisions", "shortfall": 1},
            "date_string": "1944-06-06",
            "date_source": "on D Day",
            "original_text": "Three divisions will be landed on D Day.",
        }
    )
    ex = L.LogisticsExtraction.model_validate(item)
    assert (
        ex.quantity is not None
        and ex.quantity.amount == 3
        and ex.quantity.shortage == 1
    )
    assert L._clamp_enum(ex.status, L._VALID_STATUSES, "unresolved") == "planned"
    t = L._build_temporal(ex, {})
    assert (t.date_basis, t.date_source_text) == ("stated", "on D Day")


def test_prompt_renders_with_the_new_rules():
    from src.utils.prompt_loader import render_prompt

    p = render_prompt("logistics", sub_event_block="X")
    assert "PLANNED IS NOT DONE" in p and "GIVE THE UNIT" in p
    assert "date_source" in p and "{'" not in p


def test_bare_string_units_are_kept(tree):
    path = tree / "logistics" / f"{L_NODATE}.json"
    rec = json.loads(path.read_text())
    rec["impacted_organizations"] = ["8th Infantry"]
    rec["impacted_places"] = None
    path.write_text(json.dumps(rec))
    counts = lr.repair_logistics(tree)
    after = _load(tree, L_NODATE)
    assert after["impacted_organizations"] == ["8th Infantry"]  # never replaced
    assert after["impacted_places"][0]["PlaceID"] == P_UTAH  # a null list is filled
    assert counts["record_failed"] == 0
