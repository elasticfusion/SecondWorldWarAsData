"""Deterministic repair of stored people_groups / people records (owner 2026-12-16;
src/extraction/group_repairs): idempotent, schema-guarded writes, flags instead of deletions.
"""

import json
from pathlib import Path

import pytest

from src.enrichment import group_page_match as gpm
from src.extraction import group_repairs as gr
from src.utils.ids import new_ulid

EV, SE1, SE2 = new_ulid(), new_ulid(), new_ulid()
GK = "https://grokipedia.com/page/"
WP = "https://en.wikipedia.org/wiki/"


def _mention(se=SE1, quote="q"):
    return {"EventID": EV, "Sub_eventID": se, "Event_Name": "E", "book": "B", "author": "A", "series": "S",
            "original_text": quote}  # fmt: skip


def _group(name, **kw):
    r = {"GroupID": new_ulid(), "name": name, "group_name": name, "group_type": "military_unit",
         "event_mentions": [_mention()], "_schema_version": "2.35", "_last_updated": "2026-12-16"}  # fmt: skip
    r.update(kw)
    return r


def _put(out: Path, kind: str, rec, fname=None):
    d = out / kind
    d.mkdir(parents=True, exist_ok=True)
    f = d / (fname or f"{rec.get('group_name') or rec['name']}.json".replace(" ", "_"))
    f.write_text(json.dumps(rec))
    return f


def _read(f):
    return json.loads(f.read_text())


def _index(out, **entries):
    (out / "people_groups" / "index.json").write_text(json.dumps(entries))


def test_a_broken_name_is_fixed_with_the_index_key_and_a_second_run_changes_nothing(
    tmp_path,
):
    f = _put(tmp_path, "people_groups", _group("NAVAL COM-MANDERS BRITTANY"), "x.json")
    _index(tmp_path, **{"naval com-manders brittany": "x.json"})
    rep = gr.repair_groups(tmp_path)
    assert (
        rep.counts["names_fixed"] == 1
        and _read(f)["group_name"] == "NAVAL COMMANDERS BRITTANY"
    )
    assert _read(f)["name"] == "NAVAL COMMANDERS BRITTANY"
    idx = json.loads((tmp_path / "people_groups" / "index.json").read_text())
    assert idx == {"naval commanders brittany": "x.json"}
    before = f.read_text()
    assert (
        gr.repair_groups(tmp_path).counts["names_fixed"] == 0
        and f.read_text() == before
    )


def test_a_real_hyphen_is_left(tmp_path):
    f = _put(tmp_path, "people_groups", _group("Leigh-Mallory's tactical air forces"))
    assert gr.repair_groups(tmp_path).counts["names_fixed"] == 0
    assert _read(f)["group_name"] == "Leigh-Mallory's tactical air forces"


def test_flags_never_delete_and_are_added_once(tmp_path):
    chart = _put(
        tmp_path,
        "people_groups",
        _group(
            "Coast Artillery",
            event_mentions=[_mention(quote="Coast Artillery . . . . .")],
        ),
    )
    op = _put(
        tmp_path,
        "people_groups",
        _group("OVERLORD", event_mentions=[_mention(quote="the OVERLORD plan")]),
    )
    place = _put(tmp_path, "people_groups", _group("Colleville strong point"))
    rep = gr.repair_groups(tmp_path)
    assert (
        rep.counts["chart_fragment_flagged"]
        == rep.counts["operation_flagged"]
        == rep.counts["place_flagged"]
        == 1
    )
    assert (
        _read(chart)["triage_flags"][0]["kind"] == "chart_fragment"
        and _read(chart)["event_mentions"]
    )
    assert _read(op)["triage_flags"][0]["kind"] == "operation"
    assert _read(place)["triage_flags"][0]["basis"] == "place_word_in_name"
    gr.repair_groups(tmp_path)
    assert len(_read(op)["triage_flags"]) == 1


def test_a_title_held_by_a_person_of_its_sub_event_is_resolved_and_the_person_gains_the_title(
    tmp_path,
):
    pid = new_ulid()
    pf = _put(tmp_path, "people", {"PersonID": pid, "name": "Leigh-Mallory", "side": "allied", "event_mentions": [
        {**_mention(), "position_at_event": "Commander-in-Chief, AEAF"}]}, "lm.json")  # fmt: skip
    g = _put(tmp_path, "people_groups", _group("Commander-in-Chief, AEAF", country_of_origin="GBR",
                                               event_mentions=[_mention(quote="the Commander-in-Chief, AEAF said")]))  # fmt: skip
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["title_flagged"] == 1 and rep.counts["title_resolved"] == 1
    flag = _read(g)["triage_flags"][0]
    assert (
        flag["kind"] == "title"
        and flag["PersonID"] == pid
        and flag["basis"] == "same_sub_event_role"
    )
    assert any(
        m.get("identified_by", {}).get("PersonID") == pid
        for m in _read(pf)["event_mentions"]
    )


def test_a_title_nobody_holds_is_flagged_for_the_rerun(tmp_path):
    g = _put(tmp_path, "people_groups", _group("Supreme Commander"))
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["title_flagged"] == 1 and rep.counts["title_resolved"] == 0
    assert _read(g)["triage_flags"][0]["basis"] == "unresolved"


def test_commander_forces_are_ephemeral_linked_and_two_with_one_commander_are_duplicates(
    tmp_path,
):
    pid = new_ulid()
    _put(
        tmp_path,
        "people",
        {
            "PersonID": pid,
            "name": "George V. Millett",
            "rank": "Colonel",
            "event_mentions": [_mention()],
        },
        "m.json",
    )
    a = _put(
        tmp_path, "people_groups", _group("Col. George V. Millett's group"), "a.json"
    )
    b = _put(tmp_path, "people_groups", _group("Colonel Millett's force"), "b.json")
    _put(tmp_path, "people_groups", _group("XV Corps"), "c.json")
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["commander_forces"] == 2 and rep.counts["commander_linked"] == 2
    for f in (a, b):
        r = _read(f)
        assert (
            r["organization_lifecycle"] == "ephemeral"
            and r["commander"]["PersonID"] == pid
        )
    from src.dedup.find_duplicate_groups import find_duplicate_groups

    dups = [
        d
        for d in find_duplicate_groups(tmp_path / "people_groups")
        if "same commander (PersonID)" in d["reasons"]
    ]
    assert len(dups) == 1 and {p["filename"] for p in dups[0]["people"]} == {
        "a.json",
        "b.json",
    }


def test_an_ambiguous_commander_is_left_unlinked(tmp_path):
    for i, n in enumerate(("John Smith", "Jack Smith")):
        _put(
            tmp_path,
            "people",
            {"PersonID": new_ulid(), "name": n, "event_mentions": [_mention()]},
            f"s{i}.json",
        )
    f = _put(tmp_path, "people_groups", _group("Colonel Smith's force"))
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["commander_linked"] == 0 and "commander" not in _read(f)
    assert "organization_lifecycle" not in _read(f)  # not ephemeral on the name alone


def _parent(name, hier, se=SE1, nat="USA"):
    return _group(
        name,
        military_hierarchy=hier,
        country_of_origin=nat,
        event_mentions=[_mention(se)],
    )


def test_a_company_takes_the_one_battalion_of_its_side_in_its_sub_event(tmp_path):
    bn = _parent("2d Battalion, 116th Infantry", "battalion")
    _put(tmp_path, "people_groups", bn, "bn.json")
    _put(
        tmp_path,
        "people_groups",
        _parent("352d Division Fusilier battalion", "battalion", nat="DEU"),
        "de.json",
    )
    _put(tmp_path, "people_groups", _parent("29th Division", "division"), "div.json")
    co = _put(
        tmp_path,
        "people_groups",
        _group(
            "Company B",
            country_of_origin="USA",
            event_mentions=[_mention(quote="Company B moved forward")],
        ),
        "co.json",
    )
    rep = gr.repair_groups(tmp_path)
    r = _read(co)
    assert (
        rep.counts["parent_linked"] == 1
        and r["parent_organization"] == "2d Battalion, 116th Infantry"
    )
    assert (
        r["parent_group"]["GroupID"] == bn["GroupID"]
        and r["parent_group"]["Sub_eventID"] == SE1
    )
    assert r["parent_group"]["basis"] == "only_battalion_or_regiment_of_sub_event"
    assert r["parent_group"]["original_text"] == "Company B moved forward"


def test_several_battalions_in_the_sub_event_are_no_parent(tmp_path):
    for i, n in enumerate(("1st Battalion", "2d Battalion")):
        _put(tmp_path, "people_groups", _parent(n, "battalion"), f"b{i}.json")
    co = _put(
        tmp_path,
        "people_groups",
        _group("Company B", country_of_origin="USA"),
        "co.json",
    )
    gr.repair_groups(tmp_path)
    assert "parent_group" not in _read(co)


def test_a_company_in_sub_events_with_different_battalions_is_a_conflict_not_a_guess(
    tmp_path,
):
    _put(
        tmp_path,
        "people_groups",
        _parent("1st Battalion", "battalion", se=SE1),
        "b1.json",
    )
    _put(
        tmp_path,
        "people_groups",
        _parent("2d Battalion", "battalion", se=SE2),
        "b2.json",
    )
    co = _put(
        tmp_path,
        "people_groups",
        _group(
            "Company B",
            country_of_origin="USA",
            event_mentions=[_mention(SE1), _mention(SE2)],
        ),
        "co.json",
    )
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["parent_conflict"] == 1 and "parent_group" not in _read(co)


def test_a_wrong_page_is_cleared_recorded_and_looked_at_again(tmp_path):
    g = _group(
        "SHAEF", grokipedia_url=GK + "sladenia_shaefersi", wikipedia_url=WP + "Supreme_Headquarters_Allied_Expeditionary_Force",
        wikipedia_extract="x", wikipedia_checked_at="2026-12-09", common_name="Supreme Headquarters Allied Expeditionary Force",
    )  # fmt: skip
    f = _put(tmp_path, "people_groups", g)
    rep = gr.repair_groups(tmp_path)
    r = _read(f)
    assert rep.counts["pages_cleared"] == 1 and "grokipedia_url" not in r
    assert (
        r["wikipedia_url"].endswith("Expeditionary_Force")
        and "wikipedia_checked_at" not in r
    )
    assert r["rejected_pages"][0] == {"url": GK + "sladenia_shaefersi", "source": "grokipedia", "reason": "title_differs",
                                      "rules_version": gpm.RULES_VERSION, "rejected_at": r["rejected_pages"][0]["rejected_at"]}  # fmt: skip
    assert gr.repair_groups(tmp_path).counts["pages_cleared"] == 0


def test_a_generic_wikipedia_page_and_its_image_are_cleared(tmp_path):
    img = {
        "url": "https://x/i.jpg",
        "source": "wikipedia",
        "source_page_url": WP + "Coastal_artillery",
    }
    keep = {"url": "https://x/j.jpg", "source": "web"}
    f = _put(
        tmp_path,
        "people_groups",
        _group(
            "Coast Artillery",
            wikipedia_url=WP + "Coastal_artillery",
            wikipedia_extract="x",
            images=[img, keep],
        ),
    )
    gr.repair_groups(tmp_path)
    r = _read(f)
    assert "wikipedia_url" not in r and [i["url"] for i in r["images"]] == [keep["url"]]


def test_a_full_name_comes_from_the_source_page_and_the_book_name_stays(tmp_path):
    pf = _put(tmp_path, "people", {"PersonID": new_ulid(), "name": "Barton", "rank": "General", "event_mentions": [_mention()],
        "biographical_profile": {"biography_sources": [
            {"source": "Grokipedia", "page": GK + "Raymond_O._Barton", "confidence": 0.8},
            {"source": "Wikipedia", "page": WP + "x", "page_title": "Raymond O. Barton", "confidence": 0.9}]}}, "barton.json")  # fmt: skip
    rep = gr.repair_people(tmp_path)
    r = _read(pf)
    assert (
        rep.counts["full_names_set"] == 1
        and r["name"] == "Barton"
        and r["full_name"] == "Raymond O. Barton"
    )
    assert (
        r["full_name_source"]["source"] == "Grokipedia"
        and r["full_name_source"]["page"] == GK + "Raymond_O._Barton"
    )
    assert "Barton" in r["aliases"] and "Raymond O. Barton" in r["aliases"]
    assert (
        pf.name == "barton.json"
        and gr.repair_people(tmp_path).counts["full_names_set"] == 0
    )


@pytest.mark.parametrize(
    "entries",
    [
        [{"source": "Wikipedia", "page": WP + "Bob_Barker", "page_title": "Bob Barker", "confidence": 0.7}],  # surname-only hit
        [{"source": "Grokipedia", "page": GK + "raymond_o_barton", "confidence": 0.8}],  # lower-cased slug
        [{"source": "Wikipedia", "page_title": "Raymond O. Barton", "confidence": 0.9},
         {"source": "Grokipedia", "page": GK + "Robert_Barton", "confidence": 0.9}],  # two different people
        [{"source": "Wikidata", "page_title": "Q12345", "confidence": 0.9}],
        [{"source": "Wikipedia", "page_title": "Raymond O. Barton", "confidence": 0.9, "identity_check": {"x": 1}}],
        [{"source": "Wikipedia (native language)", "language": "German", "page_title": "Raymond O. Barton", "confidence": 0.9}],
    ],
)  # fmt: skip
def test_no_full_name_from_a_doubtful_source(tmp_path, entries):
    pf = _put(tmp_path, "people", {"PersonID": new_ulid(), "name": "Barton", "event_mentions": [_mention()],
                                   "biographical_profile": {"biography_sources": entries}}, "b.json")  # fmt: skip
    assert gr.repair_people(tmp_path).counts[
        "full_names_set"
    ] == 0 and "full_name" not in _read(pf)


def test_an_unknown_person_gets_the_command_it_heads_once_that_group_exists(tmp_path):
    gid = new_ulid()
    _put(tmp_path, "people_groups", _group("AEAF"), "aeaf.json")
    pf = _put(tmp_path, "people", {"PersonID": new_ulid(), "name": "Commander-in-Chief, AEAF", "identity": "unknown_person",
                                   "title": "Commander-in-Chief, AEAF", "event_mentions": [_mention()]}, "u.json")  # fmt: skip
    rep = gr.repair_people(tmp_path)
    assert (
        rep.counts["heads_group_linked"] == 1
        and _read(pf)["heads_group"]["group_name"] == "AEAF"
    )
    assert gid  # (a distinct id is not the one stored: the group's own GroupID is)


def test_one_bad_record_does_not_stop_the_others(tmp_path, monkeypatch):
    _put(tmp_path, "people_groups", _group("COM-MANDING X"), "bad.json")
    _put(
        tmp_path,
        "people_groups",
        _group("OVERLORD", event_mentions=[_mention(quote="Operation OVERLORD")]),
        "ok.json",
    )
    real = gr.fix_names

    def boom(rec, vocab, rep):
        if rec["name"] == "COM-MANDING X":
            raise ValueError("x")
        return real(rec, vocab, rep)

    monkeypatch.setattr(gr, "fix_names", boom)
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["record_failed"] == 1 and rep.counts["operation_flagged"] == 1


def test_the_link_pass_alerts_a_group_repair_that_fails_and_goes_on(
    tmp_path, monkeypatch
):
    from src.extraction import sub_event_links as sel

    alerts = []
    import src.utils.observe as ob

    monkeypatch.setattr(
        ob,
        "observe_error",
        lambda step, event, **k: alerts.append((step, event, k["note"])),
    )
    monkeypatch.setattr(gr, "repair_all", lambda out, book=None: 1 / 0)
    sel.link_sub_events(tmp_path)
    assert (
        alerts
        and alerts[0][:2] == ("group_repairs", "repair_failed")
        and "re-run Phase 2" in alerts[0][2]
    )


def test_the_link_pass_runs_the_group_repairs(tmp_path, monkeypatch):
    from src.extraction import sub_event_links as sel

    seen = []
    monkeypatch.setattr(
        gr, "repair_all", lambda out, book=None: seen.append((out, book))
    )
    sel.link_sub_events(tmp_path)
    assert seen == [(tmp_path, None)]


# ---- review fixes ---------------------------------------------------------------------------------


def test_chart_fragment_is_flagged_only_when_all_mentions_are_residue(tmp_path):
    mixed = _put(tmp_path, "people_groups", _group("Coast Artillery", event_mentions=[
        _mention(quote="Coast Artillery . . . . ."), _mention(quote="The Coast Artillery fired.")]), "m.json")  # fmt: skip
    allres = _put(tmp_path, "people_groups", _group("Infantry", event_mentions=[
        _mention(quote="Infantry . . . . ."), _mention(quote="Infantry . . . 12")]), "a.json")  # fmt: skip
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["chart_fragment_flagged"] == 1
    assert (
        "triage_flags" not in _read(mixed)
        and _read(allres)["triage_flags"][0]["kind"] == "chart_fragment"
    )


def test_a_force_is_ephemeral_only_when_its_commander_resolves(tmp_path):
    _put(tmp_path, "people", {"PersonID": new_ulid(), "name": "George V. Millett", "rank": "Colonel",
                              "event_mentions": [_mention()]}, "p.json")  # fmt: skip
    ok = _put(tmp_path, "people_groups", _group("Colonel Millett's force"), "ok.json")
    nobody = _put(
        tmp_path, "people_groups", _group("Colonel Nobody's force"), "no.json"
    )
    nation = _put(tmp_path, "people_groups", _group("Germany's forces"), "de.json")
    rep = gr.repair_groups(tmp_path)
    assert (
        _read(ok)["organization_lifecycle"] == "ephemeral"
        and _read(ok)["commander"]["name"]
    )
    assert "organization_lifecycle" not in _read(
        nobody
    ) and "organization_lifecycle" not in _read(nation)
    assert rep.counts["commander_forces"] == 1


def test_an_unresolved_title_flag_is_checked_again_each_run(tmp_path):
    g = _put(tmp_path, "people_groups", _group("Commander-in-Chief, AEAF", country_of_origin="GBR",
                                               event_mentions=[_mention(quote="the Commander-in-Chief, AEAF said")]))  # fmt: skip
    rep = gr.repair_groups(tmp_path)
    assert (
        _read(g)["triage_flags"][0]["basis"] == "unresolved"
        and rep.counts["title_flagged"] == 1
    )
    pf = _put(tmp_path, "people", {"PersonID": new_ulid(), "name": "Leigh-Mallory", "side": "allied",
                                   "event_mentions": [{**_mention(), "position_at_event": "Commander-in-Chief, AEAF"}]}, "lm.json")  # fmt: skip
    rep = gr.repair_groups(tmp_path)
    flags = _read(g)["triage_flags"]
    assert (
        len(flags) == 1
        and flags[0]["basis"] == "same_sub_event_role"
        and flags[0]["PersonID"]
    )
    assert rep.counts["title_resolved"] == 1 and rep.counts["title_flagged"] == 0
    assert (
        gr.repair_groups(tmp_path).counts["title_resolved"] == 0
    )  # a resolved flag is left
    assert pf.exists()


def test_a_parent_page_is_kept_as_related_page_not_cleared_as_wrong(tmp_path):
    f = _put(tmp_path, "people_groups", _group("Company A, 116th Infantry",
             wikipedia_url=WP + "116th_Infantry_Regiment", wikipedia_extract="x", wikipedia_checked_at="2026-12-09"))  # fmt: skip
    rep = gr.repair_groups(tmp_path)
    r = _read(f)
    assert rep.counts["pages_related"] == 1 and rep.counts["pages_cleared"] == 0
    assert "wikipedia_url" not in r and not r.get("rejected_pages")
    assert r["related_page"]["relation"] == "parent" and r["related_page"][
        "url"
    ].endswith("116th_Infantry_Regiment")
    assert gr.repair_groups(tmp_path).counts["pages_related"] == 0


def test_a_page_rejected_by_older_rules_is_checked_again_and_kept_when_it_now_matches(
    tmp_path,
):
    f = _put(tmp_path, "people_groups", _group("101st Airborne", wikipedia_url=WP + "101st_Airborne_Division_(United_States)",
             wikipedia_extract="x", country_of_origin="USA",
             rejected_pages=[{"url": WP + "101st_Airborne_Division_(United_States)", "source": "wikipedia", "reason": "title_differs"}]))  # fmt: skip
    rep = gr.repair_groups(tmp_path)
    assert rep.counts["pages_cleared"] == 0 and _read(f)["wikipedia_url"]


def test_a_stored_page_reached_by_a_recorded_redirect_is_kept(tmp_path):
    f = _put(tmp_path, "people_groups", _group("Third U.S. Army", wikipedia_url=WP + "United_States_Army_Central",
             wikipedia_extract="Formerly the Third U.S. Army in World War II.", wikipedia_redirected_from=["Third U.S. Army"]))  # fmt: skip
    assert (
        gr.repair_groups(tmp_path).counts["pages_cleared"] == 0
        and _read(f)["wikipedia_url"]
    )


def test_a_single_source_full_name_is_a_candidate_and_counted(tmp_path):
    src = {"source": "Wikipedia", "page": WP + "Bob_Barker", "confidence": 0.8}
    _put(tmp_path, "people", {"PersonID": new_ulid(), "name": "Barker", "rank": "General", "event_mentions": [_mention()],
                              "biographical_profile": {"biography_sources": [src]}}, "b.json")  # fmt: skip
    rep = gr.repair_people(tmp_path)
    assert rep.counts["full_names_set"] == 0 and rep.counts["full_name_candidates"] == 1
    rec = _read(tmp_path / "people" / "b.json")
    assert (
        "full_name" not in rec
        and rec["full_name_candidate"]["full_name"] == "Bob Barker"
    )
