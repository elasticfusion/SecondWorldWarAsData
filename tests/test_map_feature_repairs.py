"""Map feature repairs (owner 2026-12-16 map review): where a map is cited, a unit label read as map
notation folded into the unit it names, the commander linked to his person record.
"""

import json
from pathlib import Path

import pytest

from src.extraction import map_feature_repairs as mfr
from src.extraction import map_provenance as mp

BOOK = "Book"
BOOK_ID = None  # set from deterministic_ids in the tests that read it
MAP = "01HZZZZZZZZZZZZZZZZZZZZMA1"
EVENT, EVENT2 = "01HZZZZZZZZZZZZZZZZZZZZEV1", "01HZZZZZZZZZZZZZZZZZZZZEV2"
SUB_A, SUB_B, SUB_C = (f"01HZZZZZZZZZZZZZZZZZZZZS{x}1" for x in "ABC")
G_507, G_LEHR = "01HZZZZZZZZZZZZZZZZZZZZG51", "01HZZZZZZZZZZZZZZZZZZZZG52"
M_ELMS, M_LEHR, M_PERSON, M_77, M_KG = (
    f"01HZZZZZZZZZZZZZZZZZZZZM{x}" for x in ("E1", "H1", "P1", "77", "K1")
)
F_ELMS, F_LEHR, F_PERSON, F_77, F_KG = (
    f"01HZZZZZZZZZZZZZZZZZZZZF{x}" for x in ("E1", "H1", "P1", "77", "K1")
)
P_MILLETT, P_OTHER = "01HZZZZZZZZZZZZZZZZZZZZPM1", "01HZZZZZZZZZZZZZZZZZZZZPM2"
PLACE, DATE = "01HZZZZZZZZZZZZZZZZZZZZPC1", "01HZZZZZZZZZZZZZZZZZZZZDT1"

REF_TEXT = (
    "Late on 8 June two men from Colonel Timmes' force west of the Merderet discovered a passable "
    "road across the swamps north of la Fiere."
)
OTHER_TEXT = (
    "In the second chapter the same paragraph number holds something else entirely."
)


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _report(out, book="all"):
    """The write-only per-book link report (output/metrics/map_link_report-<book>.json)."""
    return out / mfr.REPORT_DIR / mfr.REPORT_FILE.format(book=book)


class ConditionalCheckFailedException(Exception):
    """What a DynamoDB conditional put raises (matched by name, as record_lock does)."""


class SharedTable:
    """The shared cache table: a put with the alert_window condition fails when the key is held."""

    def __init__(self):
        self.items = {}

    def put_item(self, Item, **_kw):
        if Item["cache_key"] in self.items:
            raise ConditionalCheckFailedException()
        self.items[Item["cache_key"]] = Item


def share(monkeypatch, table=None):
    """Make the repair see ``table`` as the shared cache table (as an ECS task does)."""
    table = SharedTable() if table is None else table
    monkeypatch.setattr(
        "src.utils.aws_clients.cache_table_or_none", lambda *a, **k: table
    )
    return table


def _read(path: Path):
    return json.loads(path.read_text())


def _chapter(out: Path, number: int, event_id: str, paras: dict, subs: dict, page=415):
    folder = out / "content" / BOOK
    _write(
        folder / f"chapter{number}full-parsed.json",
        {
            "book": BOOK,
            "chapter_number": number,
            "paragraphs": [
                {"absolute_number": n, "text": t, "page_number": page + n}
                for n, t in paras.items()
            ],
        },
    )
    _write(
        folder / f"chapter{number}full-event.json",
        {
            "Event": {
                "EventID": event_id,
                "Event_Name": f"Event {number}",
                "Sub-events": [
                    {
                        "Sub-eventID": sid,
                        "Sub-event_summary": f"Summary {sid[-3:]}",
                        "Sub-event_fulltext": {
                            f"Paragraph_{n:03d}": paras[n] for n in numbers
                        },
                    }
                    for sid, numbers in subs.items()
                ],
            }
        },
    )


def _mention(feature_id, label, **links):
    return {
        "MapID": MAP,
        "MapFeatureID": feature_id,
        "feature_kind": "unit_position",
        "original_label": label,
        "PlaceIDs": [PLACE],
        "DateIDs": [DATE],
        **links,
    }


def _group(out: Path, gid: str, name: str, events: bool, maps=()):
    rec = {
        "name": name,
        "group_name": name,
        "GroupID": gid,
        "event_mentions": (
            [
                {
                    "EventID": EVENT,
                    "Sub_eventID": SUB_A,
                    "Event_Name": "Event 1",
                    "Sub_event_Name": "x",
                    "book": BOOK,
                    "original_text": name,
                }
            ]
            if events
            else []
        ),
        "map_mentions": list(maps),
    }
    _write(out / "people_groups" / f"{name.replace('/', '_')}.json", rec)


def _feature(fid, label, gid, kind="unit_position", **props):
    base = {
        "FeatureID": fid,
        "feature_kind": kind,
        "original_label": label,
        "source": "map",
        "GroupID": gid,
        "PlaceID": None,
        "DateID": DATE,
        "DateIDs": [DATE],
        "affiliation": "friend",
        "echelon": "battalion",
        "branch": "airborne",
        "anchors": [{"label": "les Landes", "PlaceID": PLACE}],
    }
    base.update(props)
    return {"type": "Feature", "geometry": None, "properties": base}


def _world(tmp_path: Path) -> Path:
    """A book with two chapters; the 507th and Panzer Lehr (with event mentions); five groups only
    the map shows; Colonel Millett; one map citing paragraph 45 of chapter 1."""
    out = tmp_path / "output"
    _chapter(
        out, 1, EVENT, {44: "Before.", 45: REF_TEXT}, {SUB_A: [44, 45], SUB_B: [44]}
    )
    _chapter(out, 2, EVENT2, {45: OTHER_TEXT}, {SUB_C: [45]})
    _group(out, G_507, "507th Parachute Infantry", True)
    _group(out, G_LEHR, "Panzer Lehr", True)
    _group(
        out,
        "01HZZZZZZZZZZZZZZZZZZZZGE1",
        "Elms 507th Col Millett",
        False,
        [_mention(F_ELMS, "Elms 507th Col Millett")],
    )
    _group(out, "01HZZZZZZZZZZZZZZZZZZZZGH1", "LEHR", False, [_mention(F_LEHR, "LEHR")])
    _group(
        out,
        "01HZZZZZZZZZZZZZZZZZZZZGP1",
        "Col. Millett",
        False,
        [_mention(F_PERSON, "Col. Millett")],
    )
    _group(out, "01HZZZZZZZZZZZZZZZZZZZZG77", "XX 77", False, [_mention(F_77, "XX 77")])
    _group(
        out,
        "01HZZZZZZZZZZZZZZZZZZZZGK1",
        "Kampfgruppe Zeder",
        False,
        [_mention(F_KG, "Kampfgruppe Zeder")],
    )
    for pid, rank, events in (
        (P_MILLETT, "Colonel", True),
        (P_OTHER, "Private", False),
    ):
        name = "George V. Millett" if pid == P_MILLETT else "John Millett"
        _write(
            out / "people" / f"{name.lower()}.json",
            {
                "PersonID": pid,
                "name": name,
                "rank": rank,
                "event_mentions": (
                    [
                        {
                            "EventID": EVENT,
                            "Sub_eventID": SUB_A,
                            "Event_Name": "Event 1",
                            "Sub_event_Name": "x",
                            "book": BOOK,
                            "original_text": "Millett",
                        }
                    ]
                    if events
                    else []
                ),
            },
        )
    _write(
        out / "maps" / f"{MAP}.json",
        {
            "MapID": MAP,
            "map_title": "The Bridgehead",
            "references": [
                {"paragraph_number": 45, "text": REF_TEXT, "book": BOOK},
            ],
            "EventID": None,
            "Sub_eventID": None,
        },
    )
    _write(
        out / "map_features" / f"{MAP}.json",
        {
            "type": "FeatureCollection",
            "MapID": MAP,
            "features": [
                _feature(
                    F_ELMS,
                    "Elms 507th Col Millett",
                    "01HZZZZZZZZZZZZZZZZZZZZGE1",
                    additionalInformation="commander: Col Millett",
                ),
                _feature(
                    F_LEHR,
                    "LEHR",
                    "01HZZZZZZZZZZZZZZZZZZZZGH1",
                    echelon="division",
                    branch="armored",
                ),
                _feature(F_PERSON, "Col. Millett", "01HZZZZZZZZZZZZZZZZZZZZGP1"),
                _feature(
                    F_77,
                    "XX 77",
                    "01HZZZZZZZZZZZZZZZZZZZZG77",
                    echelon="division",
                    branch="infantry",
                ),
                _feature(
                    F_KG,
                    "Kampfgruppe Zeder",
                    "01HZZZZZZZZZZZZZZZZZZZZGK1",
                    echelon=None,
                    branch=None,
                ),
            ],
        },
    )
    return out


def _props(out: Path, fid: str):
    fc = _read(out / "map_features" / f"{MAP}.json")
    return next(
        f["properties"] for f in fc["features"] if f["properties"]["FeatureID"] == fid
    )


def _group_files(out: Path):
    return {
        _read(f)["group_name"]: _read(f)
        for f in (out / "people_groups").glob("*.json")
        if f.name != "index.json"
    }


def _snapshot(out: Path):
    return {
        str(f.relative_to(out)): f.read_bytes()
        for f in sorted(out.rglob("*.json"))
        if "_id_aliases" not in f.name
    }


APPLY = {"maps": {"repair_fold_apply": True}}
CHANGES = ("maps_written", "features_written", "groups_folded", "person_mentions_added")


# --- the owner's case: Millett --------------------------------------------------------------


def test_the_elms_507th_millett_feature_is_the_507th_with_its_commander(
    tmp_path, caplog
):
    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=True)
    # a unit only a map shows has no sub-event ref: folding it is not a "0 refs repointed" alert
    assert "rebase.zero" not in caplog.text
    p = _props(out, F_ELMS)
    assert p["GroupID"] == G_507  # repointed from the map-only group
    assert p["sub_unit"] == "elements"
    assert p["commander"] == "Col Millett"
    assert p["PersonID"] == P_MILLETT  # the colonel, not Private John Millett


def test_the_map_only_group_is_folded_into_the_507th_with_a_merge_pointer(tmp_path):
    out = _world(tmp_path)
    counts = mfr.repair_map_features(out, apply_fold=True)
    groups = _group_files(out)
    assert "Elms 507th Col Millett" not in groups
    regiment = groups["507th Parachute Infantry"]
    assert F_ELMS in {m["MapFeatureID"] for m in regiment["map_mentions"]}
    assert "Elms 507th Col Millett" in (regiment.get("aliases") or [])
    pointers = [json.loads(x) for x in _pointers().splitlines()]
    assert pointers[0]["old_id"] == "01HZZZZZZZZZZZZZZZZZZZZGE1"
    assert pointers[0]["survivor_id"] == G_507
    assert counts["groups_folded"] == 2


def test_millett_names_every_feature_that_names_him(tmp_path):
    out = _world(tmp_path)
    counts = mfr.repair_map_features(out, apply_fold=True)
    millett = _read(out / "people" / "george v. millett.json")
    by_feature = {m["MapFeatureID"]: m for m in millett["map_mentions"]}
    # the "Col. Millett" label names him too
    assert set(by_feature) == {F_ELMS, F_PERSON}
    mention = by_feature[F_ELMS]
    assert mention["GroupID"] == G_507 and mention["PlaceIDs"] == [PLACE]
    assert counts["person_mentions_added"] == 2


def _pointers() -> str:
    from src.utils import id_aliases

    return id_aliases._LOCAL_FILE.read_text()


def test_lehr_is_folded_by_its_exact_name_the_unnumbered_unit(tmp_path):
    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=True)
    assert _props(out, F_LEHR)["GroupID"] == G_LEHR
    assert "LEHR" not in _group_files(out)


def test_a_label_naming_only_a_commander_takes_the_person_and_no_group(tmp_path):
    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=True)
    p = _props(out, F_PERSON)
    assert p["GroupID"] is None and p["PersonID"] == P_MILLETT
    assert p["commander"] == "Col Millett"
    # no mention lost: the person holds it now; the map-only group named after him is never
    # deleted here (no merge pointer to give), it stays, empty, and is listed apart
    millett = _read(out / "people" / "george v. millett.json")
    assert {m["MapFeatureID"] for m in millett["map_mentions"]} == {F_ELMS, F_PERSON}
    emptied = _group_files(out)["Col. Millett"]
    assert emptied["map_mentions"] == []


def test_person_only_features_release_the_group_only_when_no_feature_names_it(tmp_path):
    out = _world(tmp_path)
    gid = "01HZZZZZZZZZZZZZZZZZZZZGP1"
    path = out / "map_features" / f"{MAP}.json"
    fc = _read(path)
    fc["features"].append(_feature("01HZZZZZZZZZZZZZZZZZZZZFP2", "Col. Millett", gid))
    _write(path, fc)
    group = out / "people_groups" / "Col. Millett.json"
    rec = _read(group)
    rec["map_mentions"].append(_mention("01HZZZZZZZZZZZZZZZZZZZZFP2", "Col. Millett"))
    _write(group, rec)
    counts = mfr.repair_map_features(out, apply_fold=True)
    # both features name only him: both released, the group is empty
    assert counts["group_mentions_released"] == 2
    assert _read(group)["map_mentions"] == []
    # a group a feature we do not own still names keeps its mentions
    out2 = _world(tmp_path / "two")
    path2 = out2 / "map_features" / f"{MAP}.json"
    fc2 = _read(path2)
    fc2["features"].append(
        _feature(
            "01HZZZZZZZZZZZZZZZZZZZZFP3",
            "Col. Millett",
            "01HZZZZZZZZZZZZZZZZZZZZGP1",
            kind="route",
        )
    )
    _write(path2, fc2)
    mfr.repair_map_features(out2, apply_fold=True)
    kept = _read(out2 / "people_groups" / "Col. Millett.json")["map_mentions"]
    assert [m["MapFeatureID"] for m in kept] == [F_PERSON]


def test_a_person_only_feature_with_no_person_keeps_its_group(tmp_path):
    out = _world(tmp_path)
    (out / "people" / "george v. millett.json").unlink()
    (out / "people" / "john millett.json").unlink()
    mfr.repair_map_features(out, apply_fold=True)
    assert _props(out, F_PERSON)["GroupID"] == "01HZZZZZZZZZZZZZZZZZZZZGP1"


def test_the_left_warning_is_not_repeated_for_the_same_set(
    tmp_path, caplog, monkeypatch
):
    share(monkeypatch)
    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=True)
    mfr.repair_map_features(out, apply_fold=True)
    said = [
        r for r in caplog.records if "map_only_groups_unresolved " in r.getMessage()
    ]
    assert len(said) == 1
    assert any(
        "map_only_groups_unresolved_unchanged" in r.getMessage() for r in caplog.records
    )
    # a new unit the maps show is a new set: said again
    _group(
        out,
        "01HZZZZZZZZZZZZZZZZZZZZG78",
        "XX 78",
        False,
        [_mention("01HZZZZZZZZZZZZZZZZZZZZF78", "XX 78")],
    )
    mfr.repair_map_features(out, apply_fold=True)
    said = [
        r for r in caplog.records if "map_only_groups_unresolved " in r.getMessage()
    ]
    assert len(said) == 2


def test_a_unit_that_matches_nothing_stays_and_is_said_once(tmp_path, caplog):
    out = _world(tmp_path)
    counts = mfr.repair_map_features(out, apply_fold=True)
    groups = _group_files(out)
    assert (
        "XX 77" in groups and _props(out, F_77)["GroupID"] == groups["XX 77"]["GroupID"]
    )
    # XX 77 is left ("Col. Millett" is emptied, listed apart; "Kampfgruppe Zeder" is a proper
    # name, not notation)
    assert counts["map_only_groups_left"] == 1
    assert counts["groups_person_only_empty"] == 1
    said = [r for r in caplog.records if "map_only_groups_unresolved" in r.getMessage()]
    assert len(said) == 1
    assert "Dedup Review UI" in said[0].getMessage() and "XX_77" in said[0].getMessage()
    assert "empty_person_groups=1" in said[0].getMessage()
    assert "Zeder" not in said[0].getMessage()


def test_the_book_and_its_id_are_stamped_on_the_features_file(tmp_path):
    from src.utils.deterministic_ids import book_id

    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=True)
    fc = _read(out / "map_features" / f"{MAP}.json")
    assert fc["book"] == BOOK and fc["BookID"] == book_id(BOOK)


def test_the_map_cites_its_chapter_event_sub_event_and_page(tmp_path):
    out = _world(tmp_path)
    counts = mfr.repair_map_features(out, apply_fold=True)
    rec = _read(out / "maps" / f"{MAP}.json")
    ref = rec["references"][0]
    assert ref["chapter"] == 1  # not chapter 2, which also has a paragraph 45
    assert (ref["EventID"], ref["Event_Name"]) == (EVENT, "Event 1")
    assert ref["Sub_eventID"] == SUB_A and ref["page_number"] == 460
    assert rec["EventID"] == EVENT and rec["Sub_eventID"] == SUB_A
    assert rec["Sub_event_Name"] == "Summary SA1"
    assert counts["references_resolved"] == 1 and counts["sub_events_set"] == 1


# --- idempotence ----------------------------------------------------------------------------


def test_a_second_run_changes_nothing(tmp_path):
    out = _world(tmp_path)
    first = mfr.repair_map_features(out, apply_fold=True)
    assert all(first[k] for k in ("groups_folded", "features_written", "maps_written"))
    before = _snapshot(out)
    pointers = _pointers()
    second = mfr.repair_map_features(out, apply_fold=True)
    assert all(second.get(k, 0) == 0 for k in CHANGES)
    assert (
        second["references_resolved"] == 0 and second.get("features_repointed", 0) == 0
    )
    assert _snapshot(out) == before and _pointers() == pointers


# --- when it must not fold ------------------------------------------------------------------


def test_a_group_with_a_mention_of_a_feature_we_cannot_see_is_not_folded(tmp_path):
    out = _world(tmp_path)
    elms = out / "people_groups" / "Elms 507th Col Millett.json"
    rec = _read(elms)
    rec["map_mentions"].append(_mention("01HZZZZZZZZZZZZZZZZZZZZFX1", "Elms 507th"))
    _write(elms, rec)
    mfr.repair_map_features(out, apply_fold=True)
    assert elms.exists()  # kept: the mention would be orphaned
    assert _props(out, F_ELMS)["GroupID"] == "01HZZZZZZZZZZZZZZZZZZZZGE1"
    assert _props(out, F_ELMS)["sub_unit"] == "elements"  # the notation is still read


def test_a_group_with_a_movement_of_its_own_is_not_folded(tmp_path):
    out = _world(tmp_path)
    elms = out / "people_groups" / "Elms 507th Col Millett.json"
    rec = _read(elms)
    rec["movements"] = [{"LogisticsID": "01HZZZZZZZZZZZZZZZZZZZZXG1", "kind": "move"}]
    _write(elms, rec)
    mfr.repair_map_features(out, apply_fold=True)
    assert elms.exists()


def test_features_that_resolve_to_different_units_leave_the_group(tmp_path):
    out = _world(tmp_path)
    shared = "01HZZZZZZZZZZZZZZZZZZZZGE1"
    path = out / "map_features" / f"{MAP}.json"
    fc = _read(path)
    fc["features"].append(
        _feature("01HZZZZZZZZZZZZZZZZZZZZFY1", "XX 77", shared, echelon="division")
    )
    _write(path, fc)
    elms = out / "people_groups" / "Elms 507th Col Millett.json"
    rec = _read(elms)
    rec["map_mentions"].append(_mention("01HZZZZZZZZZZZZZZZZZZZZFY1", "XX 77"))
    _write(elms, rec)
    mfr.repair_map_features(out, apply_fold=True)
    assert elms.exists() and _props(out, F_ELMS)["GroupID"] == shared


def test_an_ambiguous_commander_is_not_linked(tmp_path):
    out = _world(tmp_path)
    _write(
        out / "people" / "another millett.json",
        {
            "PersonID": "01HZZZZZZZZZZZZZZZZZZZZPM3",
            "name": "Paul Millett",
            "rank": "Colonel",
            "event_mentions": _read(out / "people" / "george v. millett.json")[
                "event_mentions"
            ],  # also in this book: nothing prefers either
        },
    )
    mfr.repair_map_features(out, apply_fold=True)
    p = _props(out, F_ELMS)
    assert p["commander"] == "Col Millett" and "PersonID" not in p  # two colonels: none


# --- provenance -----------------------------------------------------------------------------


def _ref(text=REF_TEXT, n=45):
    return {"paragraph_number": n, "text": text, "book": BOOK}


def test_a_paragraph_number_alone_is_not_enough_the_text_picks_the_chapter(tmp_path):
    out = _world(tmp_path)
    books = mp.BookChapters(out / "content")
    got1 = mp.resolve_reference(_ref(), books.chapters(BOOK))
    got2 = mp.resolve_reference(_ref(OTHER_TEXT), books.chapters(BOOK))
    assert got1 and got2
    assert (got1["chapter"], got1["Sub_eventID"]) == (1, SUB_A)
    assert (got2["chapter"], got2["EventID"], got2["Sub_eventID"]) == (2, EVENT2, SUB_C)
    assert mp.resolve_reference(_ref("Nothing like it."), books.chapters(BOOK)) is None
    assert mp.resolve_reference(_ref(n=99), books.chapters(BOOK)) is None


def test_the_same_text_in_two_chapters_is_not_guessed(tmp_path):
    out = _world(tmp_path)
    _chapter(out, 3, EVENT2, {45: REF_TEXT}, {SUB_C: [45]})
    books = mp.BookChapters(out / "content")
    assert mp.resolve_reference(_ref(), books.chapters(BOOK)) is None


def test_a_paragraph_in_two_sub_events_gives_the_event_not_the_sub_event(tmp_path):
    out = _world(tmp_path)
    _chapter(out, 1, EVENT, {45: REF_TEXT}, {SUB_A: [45], SUB_B: [45]})
    got = mp.resolve_reference(_ref(), mp.BookChapters(out / "content").chapters(BOOK))
    assert got and got["EventID"] == EVENT and got["Sub_eventID"] is None


def test_the_map_takes_what_every_reference_agrees_on():
    same_sub = [
        {"EventID": "E", "Event_Name": "n", "Sub_eventID": "S", "Sub_event_Name": "s"}
    ] * 2
    assert mp.agreed_location(same_sub)["Sub_eventID"] == "S"
    two_subs = [
        {"EventID": "E", "Event_Name": "n", "Sub_eventID": "S1", "Sub_event_Name": "a"},
        {"EventID": "E", "Event_Name": "n", "Sub_eventID": "S2", "Sub_event_Name": "b"},
    ]
    got = mp.agreed_location(two_subs)
    assert got["EventID"] == "E" and got["Sub_eventID"] is None
    two_events = [
        {"EventID": "E1", "Sub_eventID": "S1"},
        {"EventID": "E2", "Sub_eventID": "S2"},
    ]
    assert mp.agreed_location(two_events) == {
        "EventID": None,
        "Event_Name": None,
        "Sub_eventID": None,
        "Sub_event_Name": None,
    }
    assert mp.agreed_location([])["EventID"] is None


def test_an_unresolved_reference_is_counted_and_said(tmp_path, caplog):
    out = _world(tmp_path)
    path = out / "maps" / f"{MAP}.json"
    rec = _read(path)
    rec["references"].append(_ref("A paragraph the chapters do not have.", 7))
    _write(path, rec)
    counts = mfr.repair_map_features(out, apply_fold=True)
    assert counts["references_unresolved"] == 1
    assert counts["maps_not_linked"] == 1 and counts["maps_fully_linked"] == 0
    assert any(".maps_not_linked " in r.getMessage() for r in caplog.records)
    # the found reference still resolved, but the map is located only when EVERY reference is
    assert _read(path)["references"][0]["EventID"] == EVENT
    assert _read(path)["EventID"] is None


def test_a_stored_event_the_references_disagree_with_is_corrected(tmp_path):
    out = _world(tmp_path)
    path = out / "maps" / f"{MAP}.json"
    rec = _read(path)
    rec.update({"EventID": EVENT2, "Sub_eventID": SUB_C})
    _write(path, rec)
    counts = mfr.repair_map_features(out, apply_fold=True)
    got = _read(path)
    assert (got["EventID"], got["Sub_eventID"]) == (EVENT, SUB_A)
    assert counts["locations_corrected"] == 1


def test_a_stored_location_the_references_agree_with_is_kept(tmp_path):
    out = _world(tmp_path)
    path = out / "maps" / f"{MAP}.json"
    rec = _read(path)
    rec.update({"EventID": EVENT, "Event_Name": "Mine"})
    _write(path, rec)
    mfr.repair_map_features(out, apply_fold=True)
    assert _read(path)["Event_Name"] == "Mine"


def test_an_output_dir_with_no_maps_is_a_no_op(tmp_path):
    counts = mfr.repair_map_features(tmp_path / "output")
    assert all(counts.get(k, 0) == 0 for k in CHANGES)


# --- the Phase 3 step -----------------------------------------------------------------------


def test_the_phase3_step_runs_the_repair(tmp_path):
    import phase3_enrich_data as p3

    out = _world(tmp_path)
    assert p3._repair_map_features(out, APPLY) >= 1
    assert p3._repair_map_features(out, APPLY) == 0  # nothing left to change


@pytest.mark.parametrize(
    "name,review",
    [
        ("XX 4", True),  # notation
        ("Col. Millett", True),  # a person
        ("502d", True),  # a bare number: no group is made of it now
        ("1st and 2d Bns 501st Prcht Inf, 3d Bn 506th Prcht Inf", True),
        ("Kampfgruppe Zeder", False),  # a designation: a new unit, nothing to review
        ("502 PIR", False),
    ],
)
def test_which_map_only_groups_are_left_for_review(name, review):
    assert mfr._is_notation(name) is review
