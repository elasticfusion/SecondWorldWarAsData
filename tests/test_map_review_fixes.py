"""Review fixes of the map-feature branch (owner 2026-12-16): every map linked to its sub-events
and the unlinked ones reported; a commander corroborated; a book name that is a book; the fold
report-only by default, whitelisted, human-decision aware, crash safe and book scoped.
"""

import json

import pytest

from src.extraction import map_person_match as pm
from src.extraction import map_provenance as mp
from src.extraction import map_feature_repairs as mfr
from src.extraction import map_unit_label as mul
from tests.test_map_feature_repairs import (
    BOOK,
    EVENT,
    F_ELMS,
    F_LEHR,
    F_PERSON,
    G_507,
    MAP,
    REF_TEXT,
    SUB_A,
    _chapter,
    _feature,
    _group_files,
    _mention,
    _props,
    _read,
    _report,
    _snapshot,
    _world,
    _write,
)

G_ELMS = "01HZZZZZZZZZZZZZZZZZZZZGE1"
MAP2, MAP3, MAP4, MAP5 = (f"01HZZZZZZZZZZZZZZZZZZZZMB{i}" for i in "1234")


def _repair(out, **kw):
    return mfr.repair_map_features(out, apply_fold=kw.pop("apply_fold", True), **kw)


def _add_map(out, map_id, refs, **extra):
    _write(
        out / "maps" / f"{map_id}.json",
        {"MapID": map_id, "map_title": "t", "references": refs, **extra},
    )


def _ref(text=REF_TEXT, n=45, **kw):
    return {"paragraph_number": n, "text": text, "book": BOOK, **kw}


def _said(caplog, event):
    return [r.getMessage() for r in caplog.records if f".{event} " in r.getMessage()]


# --- M1: every map linked, and what is not is counted and said ------------------------------


def test_every_kind_of_unlinked_map_is_counted_and_listed_in_one_warning(
    tmp_path, caplog
):
    out = _world(tmp_path)  # MAP: one reference, found: linked
    _add_map(out, MAP2, [])  # no references
    _add_map(
        out, MAP3, [{"paragraph_number": 5, "book": BOOK}]
    )  # a reference with no text
    _add_map(out, MAP4, [_ref("Nothing like it.", 7)])  # not found
    # found, but no sub-event holds the paragraph: the event only
    _chapter(
        out, 4, "01HZZZZZZZZZZZZZZZZZZZZEV4", {45: "A paragraph in no sub-event."}, {}
    )
    _add_map(out, MAP5, [_ref("A paragraph in no sub-event.")])
    counts = _repair(out)
    assert counts["maps_checked"] == 5
    assert counts["maps_fully_linked"] == 1 and counts["maps_not_linked"] == 4
    assert counts["maps_no_references"] == 1
    assert counts["references_no_text"] == 1
    assert counts["references_unresolved"] == 1
    assert counts["references_no_sub_event"] == 1 and counts["references_no_event"] == 0
    said = _said(caplog, "maps_not_linked")
    assert len(said) == 1 and "4 of 5 maps" in said[0]
    # EVERY map id is on its own line and in the report file (the log field is bounded)
    lines = _said(caplog, "map_not_linked")
    assert {m for m in (MAP2, MAP3, MAP4, MAP5) if any(m in x for x in lines)} == {
        MAP2,
        MAP3,
        MAP4,
        MAP5,
    }
    report = _read(_report(out))
    assert set(report["maps_not_linked"]) == {MAP2, MAP3, MAP4, MAP5}
    assert report["maps_not_linked"][MAP2] == {
        "maps_no_references": 1,
        "book_unknown": 1,
    }
    assert report["maps_not_linked"][MAP5] == {"references_no_sub_event": 1}


def test_a_reference_in_no_event_is_counted(tmp_path):
    out = _world(tmp_path)
    _chapter(out, 4, None, {45: "In a chapter with no event id."}, {})
    _add_map(out, MAP2, [_ref("In a chapter with no event id.")])
    counts = _repair(out)
    assert counts["references_no_event"] == 1 and counts["references_no_sub_event"] == 1


def test_all_maps_linked_says_nothing(tmp_path, caplog):
    out = _world(tmp_path)
    counts = _repair(out)
    assert counts["maps_fully_linked"] == 1 and counts["maps_not_linked"] == 0
    assert not _said(caplog, "maps_not_linked")
    assert _read(_report(out))["maps_not_linked"] == {}


def test_a_map_with_one_reference_unresolved_is_located_by_none(tmp_path):
    out = _world(tmp_path)
    path = out / "maps" / f"{MAP}.json"
    rec = _read(path)
    rec["references"].append(_ref("Not in the chapters.", 9))
    _write(path, rec)
    _repair(out)
    got = _read(path)
    assert got["EventID"] is None  # no partial location
    assert got["references"][0]["Sub_eventID"] == SUB_A  # the reference keeps its own


def test_a_resolved_reference_never_loses_its_ids_and_the_regression_is_said(
    tmp_path, caplog
):
    out = _world(tmp_path)
    path = out / "maps" / f"{MAP}.json"
    rec = _read(path)
    rec["references"][0].update(
        {"EventID": EVENT, "Sub_eventID": "01HZZZZZZZZZZZZZZZZZZZZSZ1"}
    )
    _write(path, rec)
    # the paragraph is now in two sub-events: it resolves to the event only (Sub_eventID None)
    _chapter(
        out,
        1,
        EVENT,
        {44: "Before.", 45: REF_TEXT},
        {SUB_A: [45], "01HZZZZZZZZZZZZZZZZZZZZSB1": [45]},
    )
    counts = _repair(out)
    ref = _read(path)["references"][0]
    assert ref["Sub_eventID"] == "01HZZZZZZZZZZZZZZZZZZZZSZ1"  # kept
    assert counts["references_regressed"] == 1
    assert _said(caplog, "reference_regressed")


def test_a_second_run_counts_the_same(tmp_path):
    out = _world(tmp_path)
    _add_map(out, MAP2, [])
    first = _repair(out)
    before = _snapshot(out)
    second = _repair(out)
    for key in ("maps_fully_linked", "maps_not_linked", "maps_no_references"):
        assert first[key] == second[key]
    assert _snapshot(out) == before


# --- M2: a commander needs corroboration ---------------------------------------------------------


def _people(tmp_path, rows):
    out = tmp_path / "output"
    for pid, name, rank, books, side, nat in rows:
        _write(
            out / "people" / f"{pid}.json",
            {
                "PersonID": pid,
                "name": name,
                "rank": rank,
                "side": side,
                "nationality": nat,
                "event_mentions": [{"book": b} for b in books],
            },
        )
    return pm.load_person_index(out / "people")


PA, PB = "01HZZZZZZZZZZZZZZZZZZZZPA1", "01HZZZZZZZZZZZZZZZZZZZZPB1"


def test_a_lone_surname_with_another_rank_and_an_unrelated_book_is_none(tmp_path):
    idx = _people(tmp_path, [(PA, "George Millett", "Private", ["Other"], None, None)])
    assert pm.resolve_person("Col Millett", idx, BOOK) is None
    assert pm.resolve_person("Col Millett", idx, None) is None


def test_a_lone_surname_with_the_rank_or_the_book_is_linked(tmp_path):
    idx = _people(tmp_path, [(PA, "George Millett", "Colonel", ["Other"], None, None)])
    assert pm.resolve_person("Col Millett", idx, BOOK) == PA  # the rank agrees
    idx = _people(
        tmp_path / "b", [(PA, "George Millett", "Private", [BOOK], None, None)]
    )
    assert pm.resolve_person("Col Millett", idx, BOOK) == PA  # the book mentions him


def test_the_symbol_side_must_fit_the_person(tmp_path):
    idx = _people(tmp_path, [(PA, "Hans Millett", "Colonel", [BOOK], "axis", "German")])
    assert pm.resolve_person("Col Millett", idx, BOOK, "friend") is None
    assert pm.resolve_person("Col Millett", idx, BOOK, "hostile") == PA
    assert pm.resolve_person("Col Millett", idx, BOOK, None) == PA  # no symbol: no veto
    idx = _people(
        tmp_path / "n", [(PA, "Hans Millett", "Colonel", [BOOK], None, "German")]
    )
    assert (
        pm.resolve_person("Col Millett", idx, BOOK, "friend") is None
    )  # the nationality says it
    idx = _people(tmp_path / "u", [(PA, "Hans Millett", "Colonel", [BOOK], None, None)])
    assert (
        pm.resolve_person("Col Millett", idx, BOOK, "friend") == PA
    )  # side unknown: no veto


@pytest.mark.parametrize(
    "text,want",
    [
        ("Elms Col Inf", None),
        ("Lt Col Div", None),
        ("Maj Armd", None),
        ("TF Brig Gen Bn", None),
        ("Col Millett Inf", "Col Millett"),  # the surname, then a word that is not
    ],
)
def test_notation_words_are_not_surnames(text, want):
    assert mul._take_person(text)[1] == want


def test_a_non_breaking_space_does_not_hide_the_commander():
    assert mul._take_person("Col\u00a0Millett")[1] == "Col Millett"
    assert mul.commander_in("commander:\tCol \u00a0 Millett")


# --- L4: a runaway label is cut, a sentence is no group ------------------------------------------


def test_a_label_is_read_up_to_200_characters():
    parsed = mul.parse_unit_label("Kampfgruppe " + "x" * 400)
    assert len(parsed.raw) <= mul.MAX_LABEL


def test_a_designation_over_8_words_or_80_characters_is_not_creatable():
    assert mul.creatable("Kampfgruppe Peiper")
    assert not mul.creatable(" ".join(["Kampfgruppe"] * 9))
    assert not mul.creatable("Kampfgruppe " + "a" * 80)


# --- M3: a book is a book --------------------------------------------------------------------------


def test_a_book_name_that_is_no_slug_or_has_no_content_is_not_a_book(tmp_path):
    content = tmp_path / "content"
    (content / "Real_Book").mkdir(parents=True)
    ok = {"references": [{"book": "Real_Book"}]}
    assert mp.map_book(ok, content) == "Real_Book"
    for bad in ("..", ".", "../x", "a/b", "No_Such_Book", ""):
        assert mp.map_book({"references": [{"book": bad}]}, content) == ""
    assert mp.map_book({"features_provenance": {"found_in": ".."}}, content) == ""
    assert mp.map_book({}, content, "..") == ""
    assert mp.BookChapters(content).chapters("..") == []


def test_a_map_of_no_book_is_counted_and_gets_no_book_id(tmp_path):
    out = _world(tmp_path)
    _add_map(out, MAP2, [_ref(book="..")])
    _write(
        out / "map_features" / f"{MAP2}.json",
        {"type": "FeatureCollection", "MapID": MAP2, "features": []},
    )
    counts = _repair(out)
    assert counts["maps_book_unknown"] == 1
    fc = _read(out / "map_features" / f"{MAP2}.json")
    assert "BookID" not in fc and "book" not in fc
    assert MAP2 in _read(_report(out))["maps_not_linked"]


# --- M4: the dedup of references names the chapter -------------------------------------------------


def test_the_same_text_in_two_named_chapters_is_two_references():
    from src.extraction.map_common import _dedup_references

    a = {"book": "B", "paragraph_number": 5, "text": "Same words", "chapter": 1}
    b = {**a, "chapter": 2}
    merged, added = _dedup_references([a], [b, dict(a)])
    assert added == 1 and len(merged) == 2


# --- the minors ---------------------------------------------------------------------------------------


def test_the_same_number_in_two_nationalities_with_no_symbol_is_not_guessed(tmp_path):
    from src.extraction.map_unit_match import load_group_index, resolve_unit

    d = tmp_path / "people_groups"
    for gid, name, nat in (
        ("01HZZZZZZZZZZZZZZZZZZZZGU1", "4th Infantry Division", "United States"),
        ("01HZZZZZZZZZZZZZZZZZZZZGU2", "4th Infantry Division", "German"),
    ):
        _write(d / f"{gid}.json", {"GroupID": gid, "name": name, "nationality": nat})
    idx = load_group_index(d)
    assert resolve_unit("4th Infantry Division", None, None, idx)[0] is None
    assert (
        resolve_unit("4th Infantry Division", "friend", None, idx)[0]
        == "01HZZZZZZZZZZZZZZZZZZZZGU1"
    )
    assert (
        resolve_unit("4th Infantry Division", "hostile", None, idx)[0]
        == "01HZZZZZZZZZZZZZZZZZZZZGU2"
    )


def test_a_features_file_that_cannot_be_written_is_not_counted(tmp_path, monkeypatch):
    out = _world(tmp_path)
    monkeypatch.setattr(
        mfr,
        "_update",
        lambda path, change, real=mfr._update: _fail_features(path, change, real),
    )
    counts = _repair(out)
    assert counts["features_write_failed"] == 1
    assert counts.get("features_written", 0) == 0
    assert (
        counts.get("features_commander", 0) == 0
        and counts.get("person_mentions_added", 0) == 0
    )


def _fail_features(path, change, real):
    if path.parent.name != "map_features":
        return real(path, change)
    from src.extraction.map_feature_repairs import Updated

    rec = json.loads(path.read_text())
    return Updated(True, False, change(rec))  # changed, but the guard refused the save


def test_a_person_mention_that_cannot_be_written_is_not_counted(tmp_path, monkeypatch):
    import src.extraction.map_feature_links as links

    out = _world(tmp_path)
    monkeypatch.setattr(links, "append_map_mentions", lambda f, m: False)
    counts = _repair(out)
    assert (
        counts.get("person_mentions_added", 0) == 0
        and counts["person_mentions_failed"] >= 1
    )
    # the person does not hold the mentions: nothing is released from the group
    assert counts.get("group_mentions_released", 0) == 0
    assert _read(out / "people_groups" / "Col. Millett.json")["map_mentions"]


# --- security M1: report-only unless maps.repair_fold_apply -----------------------------------------------


def _snapshot_groups(out):
    return {k: v for k, v in _snapshot(out).items() if "people_groups" in k}


def _group_ids(out):
    fc = _read(out / "map_features" / f"{MAP}.json")
    return {
        f["properties"]["FeatureID"]: f["properties"]["GroupID"] for f in fc["features"]
    }


def test_the_fold_is_report_only_by_default(tmp_path, caplog):
    out = _world(tmp_path)
    groups, feature_groups = _snapshot_groups(out), _group_ids(out)
    counts = mfr.repair_map_features(out)
    # not merged, not repointed, not released
    assert _snapshot_groups(out) == groups and _group_ids(out) == feature_groups
    assert counts["fold_plan_size"] == 2 and counts.get("groups_folded", 0) == 0
    plan = _said(caplog, "fold_plan")
    assert len(plan) == 2
    assert any(
        f"old={G_ELMS}" in x and f"target={G_507}" in x and "label=Elms" in x
        for x in plan
    )
    assert len(_said(caplog, "fold_plan_not_applied")) == 1
    # the provenance still runs: it only adds
    assert _read(out / "maps" / f"{MAP}.json")["EventID"] == EVENT


def test_the_phase3_step_reads_the_switch(tmp_path):
    import phase3_enrich_data as p3

    out = _world(tmp_path)
    p3._repair_map_features(
        out, {"maps": {"repair_fold_apply": "yes"}}
    )  # not True: report-only
    assert (out / "people_groups" / "Elms 507th Col Millett.json").exists()
    p3._repair_map_features(out, {"maps": {"repair_fold_apply": True}})
    assert not (out / "people_groups" / "Elms 507th Col Millett.json").exists()


def test_the_config_example_has_the_switch_off():
    import yaml

    cfg = yaml.safe_load(open("config.yaml.example"))
    assert cfg["maps"]["repair_fold_apply"] is False


def test_the_repair_is_scoped_to_the_book(tmp_path):
    out = _world(tmp_path)
    (out / "content" / "Other_Book").mkdir(parents=True)
    _add_map(out, MAP2, [_ref(book="Other_Book")])
    # the other book's feature names the same map-only group the first book's names
    _write(
        out / "map_features" / f"{MAP2}.json",
        {
            "type": "FeatureCollection",
            "MapID": MAP2,
            "features": [
                _feature("01HZZZZZZZZZZZZZZZZZZZZFO1", "Elms 507th Col Millett", G_ELMS)
            ],
        },
    )
    counts = _repair(out, book=BOOK)
    assert counts["maps_out_of_scope"] == 1 and counts["maps_checked"] == 1
    assert _props(out, F_ELMS).get("sub_unit") == "elements"
    other = _read(out / "map_features" / f"{MAP2}.json")["features"][0]["properties"]
    assert "sub_unit" not in other and other["GroupID"] == G_ELMS
    # a group an out-of-scope feature names is not folded: its feature would be orphaned
    assert (out / "people_groups" / "Elms 507th Col Millett.json").exists()
    assert _props(out, F_ELMS)["GroupID"] == G_ELMS
    # Lehr is named only by this book: folded
    assert _props(out, F_LEHR)["GroupID"] != "01HZZZZZZZZZZZZZZZZZZZZGH1"


def test_a_book_name_of_all_or_none_means_every_book(tmp_path):
    out = _world(tmp_path)
    assert _repair(out, book="all")["maps_checked"] == 1
    assert _repair(out, book=None)["maps_checked"] == 1


# --- security M2: only a group holding nothing else is folded ---------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"description": "A human wrote this."},
        {"notes": ["checked by hand"]},
        {"enrichment_status": {"wikipedia": "done"}},
        {"wikipedia_url": "https://en.wikipedia.org/wiki/X"},
    ],
)
def test_a_group_holding_anything_else_is_left_for_review(tmp_path, extra, caplog):
    out = _world(tmp_path)
    path = out / "people_groups" / "Elms 507th Col Millett.json"
    rec = _read(path)
    rec.update(extra)
    _write(path, rec)
    counts = _repair(out)
    assert path.exists() and _props(out, F_ELMS)["GroupID"] == G_ELMS
    assert counts["groups_left_foreign_data"] == 1
    assert "foreign_data=1" in _said(caplog, "map_only_groups_unresolved")[0]


def test_a_merge_that_refuses_is_said_and_retried(tmp_path, caplog, monkeypatch):
    import src.dedup.merge as merge

    out = _world(tmp_path)
    monkeypatch.setattr(
        merge, "merge_generic", lambda *a, **k: None
    )  # refuses: deletes nothing
    counts = _repair(out)
    assert counts["groups_fold_failed"] == 2
    assert len(_said(caplog, "groups_fold_failed")) == 1


def test_a_group_with_only_whitelisted_or_empty_keys_is_folded(tmp_path):
    out = _world(tmp_path)
    path = out / "people_groups" / "Elms 507th Col Millett.json"
    rec = _read(path)
    rec.update(
        {
            "description": None,
            "aliases": ["Elms"],
            "wikipedia_checked_at": "2026-12-01",
            "_last_updated": "2026-12-01",
        }
    )
    _write(path, rec)
    assert _repair(out)["groups_folded"] == 2
    assert not path.exists()


# --- security M3: a human's "not duplicates" is respected ------------------------------------------------


def test_a_pair_a_human_marked_not_duplicates_is_not_folded(tmp_path):
    out = _world(tmp_path)
    _write(
        out / "people_groups" / "not_related.json",
        {
            "exclusions": [
                {
                    "person1": "507th Parachute Infantry.json",
                    "person2": "Elms 507th Col Millett.json",
                }
            ]
        },
    )
    counts = _repair(out)
    assert (out / "people_groups" / "Elms 507th Col Millett.json").exists()
    assert counts["groups_left_not_duplicates"] == 1 and counts["groups_folded"] == 1


def test_a_pair_excluded_by_name_is_not_folded(tmp_path):
    out = _world(tmp_path)
    _write(
        out / "people_groups" / "not_related.json",
        {"exclusions": []},
    )
    from src.dedup.exclusions import get_exclusion_store

    get_exclusion_store("groups", out / "people_groups").add_by_name(
        "Elms 507th Col Millett", "507th Parachute Infantry"
    )
    counts = _repair(out)
    assert counts["groups_left_not_duplicates"] == 1


def test_unreadable_exclusions_fold_nothing(tmp_path, caplog):
    out = _world(tmp_path)
    (out / "people_groups" / "not_related.json").write_text("{not json")
    counts = _repair(out)
    assert counts.get("groups_folded", 0) == 0
    assert _said(caplog, "exclusions_unreadable")


# --- security M4: a crash in the middle converges ------------------------------------------------------


def _converged(out):
    """The records a clean run ends with."""
    return {
        "groups": sorted(_group_files(out)),
        "elms": _props(out, F_ELMS),
        "person": _props(out, F_PERSON),
    }


def test_a_crash_between_the_features_and_the_delete_converges(tmp_path, monkeypatch):
    import src.dedup.merge as merge

    clean = _world(tmp_path / "clean")
    _repair(clean)
    out = _world(tmp_path / "crash")
    real = merge.merge_generic

    def boom(*a, **k):
        raise RuntimeError("killed")

    monkeypatch.setattr(merge, "merge_generic", boom)
    with pytest.raises(RuntimeError):
        _repair(out)
    # the features already name the real unit; the map-only group is still there, undeleted
    assert _props(out, F_ELMS)["GroupID"] == G_507
    assert (out / "people_groups" / "Elms 507th Col Millett.json").exists()
    monkeypatch.setattr(merge, "merge_generic", real)
    counts = _repair(out)
    assert counts["groups_folded"] == 2
    assert _converged(out) == _converged(clean)
    # and its mentions are on the real unit: none lost
    regiment = _group_files(out)["507th Parachute Infantry"]
    assert F_ELMS in {m["MapFeatureID"] for m in regiment["map_mentions"]}


def test_a_feature_naming_a_group_that_is_gone_follows_its_merge_pointer(tmp_path):
    from src.utils import id_aliases

    out = _world(tmp_path)
    (out / "people_groups" / "Elms 507th Col Millett.json").unlink()
    assert id_aliases.record("people_groups", G_ELMS, G_507, "test")
    counts = _repair(out)
    assert _props(out, F_ELMS)["GroupID"] == G_507
    assert counts["features_realiased"] == 1


def test_the_mentions_of_a_folded_unit_name_the_new_group(tmp_path):
    out = _world(tmp_path)
    place = "01HZZZZZZZZZZZZZZZZZZZZPC1"
    pf = out / "places" / "les_landes.json"
    _write(
        pf,
        {
            "PlaceID": place,
            "name": "les Landes",
            "map_mentions": [
                {
                    "MapID": MAP,
                    "MapFeatureID": F_ELMS,
                    "GroupID": G_ELMS,
                    "feature_kind": "unit_position",
                }
            ],
        },
    )
    feature = _read(out / "map_features" / f"{MAP}.json")
    feature["features"][0]["properties"]["PlaceID"] = place
    _write(out / "map_features" / f"{MAP}.json", feature)
    counts = _repair(out)
    assert _read(pf)["map_mentions"][0]["GroupID"] == G_507
    assert counts["mentions_repointed"] == 1
    assert _repair(out).get("mentions_repointed", 0) == 0


# --- L2: only units vote ---------------------------------------------------------------------------------


def test_a_route_naming_the_group_does_not_vote_but_follows_the_fold(tmp_path):
    out = _world(tmp_path)
    path = out / "map_features" / f"{MAP}.json"
    fc = _read(path)
    fc["features"].append(
        _feature(
            "01HZZZZZZZZZZZZZZZZZZZZFR1",
            "route",
            G_ELMS,
            kind="route",
            uniqueDesignation="XX 77",
        )
    )
    _write(path, fc)
    group = out / "people_groups" / "Elms 507th Col Millett.json"
    rec = _read(group)
    rec["map_mentions"].append(_mention("01HZZZZZZZZZZZZZZZZZZZZFR1", "route"))
    _write(group, rec)
    _repair(out)
    assert not group.exists()
    assert _props(out, "01HZZZZZZZZZZZZZZZZZZZZFR1")["GroupID"] == G_507
