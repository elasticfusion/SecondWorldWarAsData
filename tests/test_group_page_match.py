"""A Wikipedia / Grokipedia page belongs to a group only when its title is one of the group's
names (owner 2026-12-16: SHAEF -> a fish, "Coast Artillery" -> the generic topic)."""

import pytest

from src.enrichment import group_page_match as gpm
from src.enrichment import groups_wikipedia as gw

GK = "https://grokipedia.com/page/"
WP = "https://en.wikipedia.org/wiki/"


def _g(name, **kw):
    return {"group_name": name, "name": name, **kw}


@pytest.mark.parametrize(
    "group, url",
    [
        (_g("SHAEF"), GK + "sladenia_shaefersi"),
        (_g("OKW"), GK + "okanagan_westside"),
        (_g("OKH"), GK + "Preventing_Packet_Capture_Using_OkHttp_in_Android"),
        (_g("COSSAC"), GK + "cossacks_european_wars"),
        (_g("AEAF"), GK + "australian_effects_animation_festival"),
        (_g("Commanding Admiral Atlantic Coast"), GK + "atlantic_coast_airlines"),
        (
            _g(
                "Coast Artillery",
                common_name="United States Army Coast Artillery Corps",
            ),
            GK + "malta_coast_artillery",
        ),
        (
            _g(
                "Coast Artillery",
                common_name="United States Army Coast Artillery Corps",
            ),
            WP + "Coastal_artillery",
        ),
        (_g("101st Abn Div"), GK + "Div_(mythology)"),
        (_g("175th Infantry Regiment"), GK + "175th_ohio_infantry_regiment"),
        (_g("5th Alpini Division"), GK + "5th_alpini_regiment"),
        (_g("XV Corps", country_of_origin="USA"), GK + "XV_Corps_(India)"),
        (_g("V U.S. CORPS"), GK + "V_Corps_(Pakistan)"),
    ],
)
def test_a_wrong_page_is_rejected(group, url):
    ok, reason = gpm.check_page(group, url)
    assert not ok and reason


@pytest.mark.parametrize(
    "group, url, extract",
    [
        (
            _g(
                "SHAEF",
                enrichment_data={
                    "full_name": "Supreme Headquarters Allied Expeditionary Force"
                },
            ),
            GK + "Supreme_Headquarters_Allied_Expeditionary_Force",
            None,
        ),
        (
            _g("OKW"),
            WP + "Oberkommando_der_Wehrmacht",
            "The Oberkommando der Wehrmacht (OKW) was the high command",
        ),
        (_g("Panzer Lehr Division"), WP + "Panzer_Lehr_Division", None),
        (_g("506th Parachute Infantry Regiment"), WP + "506th_Infantry_Regiment", None),
        (_g("XLVII Panzer Corps"), WP + "XXXXVII_Panzer_Corps", None),
        (_g("Army Group Center"), WP + "Army_Group_Centre", None),
        (_g("Fuehrer Headquarters"), WP + "F%C3%BChrer_Headquarters", None),
        (_g("914th Regiment"), GK + "914th_grenadier_regiment_wehrmacht", None),
        (_g("U.S. V Corps"), WP + "V_Corps_(United_States)", None),
        (
            _g("British 50th Division", country_of_origin="GBR"),
            WP + "50th_(Northumbrian)_Infantry_Division",
            None,
        ),
        (_g("Southwest Pacific Area"), WP + "South_West_Pacific_Area", None),
    ],
)
def test_the_groups_own_page_is_accepted(group, url, extract):
    assert gpm.check_page(group, url, extract) == (True, "")


def test_an_acronym_alone_has_no_grokipedia_page_without_its_expansion():
    assert gpm.check_page(_g("OKW"), GK + "Oberkommando_der_Wehrmacht") == (
        False,
        "acronym_without_expansion",
    )


def test_a_rejected_page_stays_rejected_and_is_recorded_once():
    g = _g("SHAEF")
    gpm.reject_page(g, GK + "x", "grokipedia", "title_differs")
    gpm.reject_page(g, GK + "x", "grokipedia", "title_differs")
    assert [r["url"] for r in g["rejected_pages"]] == [GK + "x"]
    assert gpm.check_page(g, GK + "x") == (False, "already_rejected")


def test_the_picker_takes_the_first_matching_result_not_the_first_result():
    body = '<a data-slug="sladenia_shaefersi"></a><a data-slug="Supreme_Headquarters_Allied_Expeditionary_Force"></a>'
    g = _g("SHAEF", common_name="Supreme Headquarters Allied Expeditionary Force")
    assert (
        gpm.slug_picker(g)(body)
        == GK + "Supreme_Headquarters_Allied_Expeditionary_Force"
    )
    assert gpm.slug_picker(_g("SHAEF"))(body) is None


def test_group_names_gathers_every_name_and_the_abbreviation_in_brackets():
    g = _g(
        "OKW",
        aliases=["Armed Forces High Command (OKW)"],
        enrichment_data={"full_name": "Oberkommando der Wehrmacht (OKW)"},
    )
    names = gpm.group_names(g)
    assert (
        "Oberkommando der Wehrmacht" in names
        and "Armed Forces High Command" in names
        and "OKW" in names
    )


# ---- the enrichment paths use it ---------------------------------------------------------------


def test_a_generic_wikipedia_hit_is_not_applied_and_is_recorded(monkeypatch):
    g = _g("Coast Artillery")
    hit = {
        "wikipedia_url": WP + "Coastal_artillery",
        "extract": "Coastal artillery is the branch ...",
    }
    monkeypatch.setattr(gw, "_apply_group_grokipedia", lambda grp, name: False)
    monkeypatch.setattr(gw, "search_group_wikipedia", lambda name: hit)
    assert gw.enrich_group_from_wikipedia(g) is False
    assert "wikipedia_url" not in g and g["wikipedia_checked_at"]
    assert g["rejected_pages"][0]["url"] == WP + "Coastal_artillery"


def test_the_groups_own_wikipedia_page_is_applied(monkeypatch):
    g = _g("Panzer Lehr Division")
    hit = {
        "wikipedia_url": WP + "Panzer_Lehr_Division",
        "extract": "Panzer Lehr ... 1944 World War II division",
        "image": None,
    }
    monkeypatch.setattr(gw, "_apply_group_grokipedia", lambda grp, name: False)
    monkeypatch.setattr(gw, "search_group_wikipedia", lambda name: hit)
    assert gw.enrich_group_from_wikipedia(g) is True
    assert g["wikipedia_url"] == WP + "Panzer_Lehr_Division"


def test_grokipedia_is_asked_with_the_groups_picker_and_namespace(monkeypatch):
    import src.enrichment.grokipedia as gk

    seen = {}

    def fake(name, **kw):
        seen.update(kw)
        return GK + "sladenia_shaefersi", False  # a stale cached first hit

    monkeypatch.setattr(gk, "resolve_grokipedia_url_status", fake)
    g = _g("SHAEF", common_name="Supreme Headquarters Allied Expeditionary Force")
    assert (
        gw._apply_group_grokipedia(g, "SHAEF") is False
    )  # checked again after the cache
    assert seen["namespace"] == gw.GROKIPEDIA_NAMESPACE and callable(seen["pick"])
    assert (
        "grokipedia_url" not in g and g["rejected_pages"][0]["source"] == "grokipedia"
    )


def test_an_acronym_only_group_is_not_searched_on_grokipedia(monkeypatch):
    import src.enrichment.grokipedia as gk

    monkeypatch.setattr(
        gk, "resolve_grokipedia_url_status", lambda *a, **k: pytest.fail("searched")
    )
    assert gw._apply_group_grokipedia(_g("OKW"), "OKW") is False


def test_first_page_url_default_is_unchanged_and_matches_replaces_the_name_test():
    import src.enrichment.grokipedia as gk

    body = '<a data-slug="Foo_Bar"></a><a data-slug="Baz"></a>'
    assert gk.first_page_url(body) == GK + "Foo_Bar"
    assert gk.first_page_url(body, matches=lambda s: s == "Baz") == GK + "Baz"


def test_a_stored_group_without_a_grokipedia_page_is_looked_up_with_its_names(
    monkeypatch, tmp_path
):
    import json

    from src.utils.ids import new_ulid

    f = tmp_path / "g.json"
    f.write_text(
        json.dumps(
            {
                "GroupID": new_ulid(),
                "group_name": "Panzer Lehr Division",
                "event_mentions": [],
            }
        )
    )
    monkeypatch.setattr(
        gw,
        "_apply_group_grokipedia",
        lambda g, n: g.update(grokipedia_url=GK + "Panzer_Lehr_Division") or True,
    )
    assert gw._grokipedia_for_file(f) is True
    assert json.loads(f.read_text())["grokipedia_url"] == GK + "Panzer_Lehr_Division"


def test_a_checked_or_already_linked_group_is_not_looked_up_again(
    monkeypatch, tmp_path
):
    import json

    from src.utils.ids import new_ulid

    monkeypatch.setattr(
        gw, "_apply_group_grokipedia", lambda g, n: pytest.fail("looked up")
    )
    for extra in ({"grokipedia_url": GK + "x"}, {"wikipedia_checked_at": "2026-12-16"}):
        f = tmp_path / f"g{len(extra)}{next(iter(extra))}.json"
        f.write_text(
            json.dumps(
                {"GroupID": new_ulid(), "group_name": "Panzer Lehr Division", **extra}
            )
        )
        assert gw._grokipedia_for_file(f) is False


def test_a_rejected_page_found_by_the_file_lookup_is_recorded(monkeypatch, tmp_path):
    import json

    from src.utils.ids import new_ulid

    f = tmp_path / "g.json"
    f.write_text(
        json.dumps(
            {
                "GroupID": new_ulid(),
                "group_name": "Panzer Lehr Division",
                "event_mentions": [],
            }
        )
    )

    def apply(g, n):
        gpm.reject_page(g, GK + "wrong", "grokipedia", "title_differs")
        return False

    monkeypatch.setattr(gw, "_apply_group_grokipedia", apply)
    assert gw._grokipedia_for_file(f) is True
    rec = json.loads(f.read_text())
    assert (
        "grokipedia_url" not in rec and rec["rejected_pages"][0]["url"] == GK + "wrong"
    )


# ---- review fixes (M1): short forms, redirects, parent / lineage, rules version, acronyms ------


@pytest.mark.parametrize(
    "name, url",
    [
        ("101st Airborne", WP + "101st_Airborne_Division_(United_States)"),
        ("82d Airborne", WP + "82nd_Airborne_Division"),
        ("1st Infantry", WP + "1st_Infantry_Division_(United_States)"),
        ("Panzer Lehr", WP + "Panzer_Lehr_Division"),
        ("SS Panzer Division Das Reich", WP + "2nd_SS_Panzer_Division_Das_Reich"),
        ("2d Armored", WP + "2nd_Armored_Division_(United_States)"),
    ],
)
def test_a_short_name_matches_a_title_that_only_adds_echelon_kind_or_nation(name, url):
    assert gpm.check_page(_g(name, country_of_origin="USA"), url) == (True, "")


@pytest.mark.parametrize(
    "name, url",
    [
        ("101st Airborne", WP + "82nd_Airborne_Division"),  # another number
        ("Infantry", WP + "Infantry_Division_(United_States)"),  # nothing of its own
        ("1st Infantry Regiment", WP + "1st_Infantry_Division_(United_States)"),
        ("Panzer Lehr", WP + "Panzer_Lehr_Division_Memorial_Park"),  # a non-unit word
        ("Division", WP + "2nd_Armored_Division"),
    ],
)
def test_added_words_never_turn_another_unit_into_the_groups_page(name, url):
    assert not gpm.check_page(_g(name, country_of_origin="USA"), url)[0]


def test_a_redirect_from_the_groups_exact_name_is_accepted_when_the_name_is_in_the_lead():
    lead = "United States Army Central, formerly the Third U.S. Army, fought in World War II."
    g = _g("Third U.S. Army")
    url = WP + "United_States_Army_Central"
    assert not gpm.check_page(g, url, lead)[0]
    assert gpm.check_page(g, url, lead, ["Third U.S. Army"]) == (True, "")
    assert gpm.check_page(g, url, lead, ["Third U.S. Army (World War II)"])[0]


def test_a_redirect_needs_the_name_in_the_lead_or_a_number_and_a_wwii_extract():
    g = _g("Coast Artillery")
    url = WP + "Coastal_artillery"
    lead = "Coastal artillery is the branch of an army that defends coasts in World War II."
    assert not gpm.check_page(g, url, lead, ["Coast Artillery"])[0]
    num = _g("3rd Army")
    other = WP + "Army_of_the_West"
    assert gpm.check_page(num, other, "A field army of World War II.", ["3rd Army"])[0]
    assert not gpm.check_page(num, other, "A modern field army.", ["3rd Army"])[0]
    assert not gpm.check_page(g, url, lead, ["Something Else"])[0]


@pytest.mark.parametrize(
    "name, url, relation",
    [
        ("Company A, 116th Infantry", WP + "116th_Infantry_Regiment", "parent"),
        ("70th Tank Battalion", WP + "70th_Armor_Regiment", "lineage"),
    ],
)
def test_the_page_of_a_parent_or_lineage_is_kept_as_related_page_not_rejected(
    name, url, relation
):
    g = _g(name)
    ok, reason = gpm.check_page(g, url)
    assert (ok, reason) == (False, f"related_{relation}")
    gpm.reject_page(g, url, "wikipedia", reason)
    assert g["related_page"]["url"] == url and g["related_page"]["relation"] == relation
    assert not g.get("rejected_pages")
    assert gpm.check_page(g, url) == (False, f"related_{relation}")


def test_another_unit_with_the_same_number_is_not_a_relation():
    assert (
        gpm.related_relation(_g("70th Tank Battalion"), "70th Infantry Division")
        is None
    )
    assert (
        gpm.related_relation(_g("Company A, 116th Infantry"), "29th Infantry Regiment")
        is None
    )


def test_a_rejected_page_records_the_rules_version_and_an_older_one_is_checked_again():
    g = _g("Panzer Lehr Division")
    url = WP + "Panzer_Lehr_Division"
    g["rejected_pages"] = [
        {"url": url, "source": "wikipedia", "reason": "title_differs"}
    ]
    assert gpm.check_page(g, url) == (True, "")  # an entry without a version is old
    gpm.reject_page(_h := _g("SHAEF"), GK + "x", "grokipedia", "title_differs")
    assert _h["rejected_pages"][0]["rules_version"] == gpm.RULES_VERSION
    bad = _g(
        "SHAEF",
        rejected_pages=[{"url": GK + "x", "source": "grokipedia", "rules_version": 1}],
    )
    assert gpm.check_page(bad, GK + "x")[1] != "already_rejected"
    gpm.reject_page(bad, GK + "x", "grokipedia", "title_differs")
    assert [r["rules_version"] for r in bad["rejected_pages"]] == [gpm.RULES_VERSION]
    assert gpm.check_page(bad, GK + "x") == (False, "already_rejected")


@pytest.mark.parametrize(
    "extract, ok",
    [
        ("The Oberkommando der Wehrmacht (OKW) was the high command", True),
        ("OKW (Oberkommando der Wehrmacht) was the high command", True),
        ("OKW, the German high command, was formed in 1938", True),
        ("A species of fish named after OKW researchers in 1938 near the coast", False),
        ("OKW", False),
    ],
)
def test_an_acronym_must_come_with_its_expansion_in_the_lead(extract, ok):
    assert gpm.check_page(_g("OKW"), WP + "Some_Page", extract)[0] is ok


def test_the_enrichment_stores_the_redirect_and_a_stored_page_is_rechecked_with_it():
    from src.extraction import group_repairs as gr

    g = _g(
        "Third U.S. Army",
        wikipedia_url=WP + "United_States_Army_Central",
        wikipedia_extract="Formerly the Third U.S. Army, World War II.",
    )
    rep = gr.Report()
    gr.clear_wrong_pages(g, rep)  # no redirect recorded: not provably the unit's page
    assert "wikipedia_url" not in g
    g2 = _g(
        "Third U.S. Army",
        wikipedia_url=WP + "United_States_Army_Central",
        wikipedia_extract="Formerly the Third U.S. Army, World War II.",
        wikipedia_redirected_from=["Third U.S. Army"],
    )
    gr.clear_wrong_pages(g2, gr.Report())
    assert g2["wikipedia_url"].endswith("United_States_Army_Central")


def test_keep_redirects_writes_and_drops_the_stored_titles():
    rec = {}
    gw._keep_redirects(rec, {"redirected_from": ["A"]})
    assert rec["wikipedia_redirected_from"] == ["A"]
    gw._keep_redirects(rec, {})
    assert "wikipedia_redirected_from" not in rec


def test_wikipedia_answer_carries_the_redirect_source_to_page_result():
    from src.enrichment import _wikipedia_common as wc

    data = {
        "query": {
            "redirects": [
                {"from": "Third U.S. Army", "to": "United States Army Central"}
            ],
            "pages": {"1": {"title": "United States Army Central", "extract": "x"}},
        }
    }
    (page,) = list(wc._entity_pages(data, "Third U.S. Army"))
    out = wc.page_result(page, "Third U.S. Army", lambda f: "CC0")
    assert out["redirected_from"] == ["Third U.S. Army"]
    plain = {"query": {"pages": {"1": {"title": "X", "extract": "x"}}}}
    (p2,) = list(wc._entity_pages(plain, "X"))
    assert "redirected_from" not in wc.page_result(p2, "X", lambda f: "CC0")


def test_the_file_lookup_merges_rejected_pages_with_those_the_record_has_now(
    monkeypatch, tmp_path
):
    import json

    from src.utils.ids import new_ulid

    f = tmp_path / "g.json"
    f.write_text(
        json.dumps(
            {
                "GroupID": new_ulid(),
                "group_name": "Panzer Lehr Division",
                "event_mentions": [],
            }
        )
    )
    seen_by_lock = {}

    def apply(g, n):
        gpm.reject_page(g, GK + "wrong", "grokipedia", "title_differs")
        # another writer adds a rejection after the probe was read, before the write
        rec = json.loads(f.read_text())
        rec["rejected_pages"] = [
            {
                "url": WP + "other",
                "source": "wikipedia",
                "rules_version": gpm.RULES_VERSION,
            }
        ]
        f.write_text(json.dumps(rec))
        seen_by_lock["done"] = True
        return False

    monkeypatch.setattr(gw, "_apply_group_grokipedia", apply)
    assert gw._grokipedia_for_file(f) is True
    urls = {r["url"] for r in json.loads(f.read_text())["rejected_pages"]}
    assert urls == {GK + "wrong", WP + "other"}


def test_page_title_uses_the_shared_url_title_reader():
    assert gpm.page_title(GK + "Raymond_O._Barton") == "Raymond O. Barton"
    assert gpm.page_title(WP + "Panzer_Lehr_Division") == "Panzer Lehr Division"
    assert (
        gpm.page_title("https://en.wikipedia.org/w/index.php?title=X_Y&oldid=5")
        == "X Y"
    )
    assert (
        gpm.page_title("https://example.com/a") is None and gpm.page_title(None) is None
    )


def test_a_second_sources_related_page_is_kept_not_dropped():
    from src.enrichment.group_page_match import _keep_related

    g = {"group_name": "Company A, 116th Infantry"}
    _keep_related(
        g,
        "https://en.wikipedia.org/wiki/116th_Infantry_Regiment",
        "wikipedia",
        "parent",
    )
    _keep_related(
        g, "https://grokipedia.com/page/116th_Infantry_Regiment", "grokipedia", "parent"
    )
    assert [p["source"] for p in g["related_pages"]] == ["wikipedia", "grokipedia"]
    assert g["related_page"]["source"] == "wikipedia"
