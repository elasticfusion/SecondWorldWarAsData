"""Code-enrich MAJOR 5: a Wikipedia extract / image stored by Phase 3 (equipment, people_groups)
names the revision it was read from (CC BY-SA attribution) and the Commons credit of its image;
Phase 2 biographies and Phase 3 build the permalink with the same function; a record or cache entry
stored without a revision id is refreshed once."""

import json
from unittest.mock import patch

import pytest

import src.enrichment._wikipedia_common as wc
import src.enrichment.equipment_wikipedia as eq
import src.enrichment.groups_wikipedia as gr
import src.utils.wikimedia_client as WC
from src.extraction import enrich_biographies as eb
from src.extraction import wikidata_person as wp

PAGE = {
    "title": "M4 Sherman",
    "extract": "The M4 Sherman was a tank of WWII.",
    "lastrevid": 999,
    "revisions": [{"revid": 1234, "timestamp": "2026-11-02T10:11:12Z"}],
}
PERMALINK = "https://en.wikipedia.org/w/index.php?title=M4_Sherman&oldid=1234"


def _result(**extra):
    return {
        "extract": "tank " * 200,
        "wikipedia_url": "https://en.wikipedia.org/wiki/M4_Sherman",
        "image": "",
        "license": "unknown",
        **extra,
    }


def _fresh(**extra):
    return _result(revision_id=1234, permalink=PERMALINK, **extra)


def _imageinfo_resp(imageinfo):
    class R:
        status_code = 200

        @staticmethod
        def json():
            return {"query": {"pages": {"7": {"imageinfo": [imageinfo]}}}}

    return R()


# ---- the revision is requested and stored --------------------------------------------------------


def test_page_request_asks_for_revision_ids_and_timestamps():
    assert "info" in wc._PAGE_PARAMS["prop"] and "revisions" in wc._PAGE_PARAMS["prop"]
    assert wc._PAGE_PARAMS["rvprop"] == "ids|timestamp"
    assert "inprop" not in wc._PAGE_PARAMS  # the url info was never used


def test_page_result_stores_revision_id_timestamp_and_permalink():
    out = wc.page_result(PAGE, "M4 Sherman", lambda f: None)
    assert out["revision_id"] == 1234
    assert out["revision_timestamp"] == "2026-11-02T10:11:12Z"
    assert out["permalink"] == PERMALINK


def test_page_result_falls_back_to_lastrevid_and_invents_nothing():
    only_last = {k: v for k, v in PAGE.items() if k != "revisions"}
    out = wc.page_result(only_last, "M4 Sherman", lambda f: None)
    assert out["revision_id"] == 999 and "revision_timestamp" not in out
    none = {k: v for k, v in only_last.items() if k != "lastrevid"}
    out = wc.page_result(none, "M4 Sherman", lambda f: None)
    assert "revision_id" not in out and "permalink" not in out


def test_equipment_and_group_pages_carry_the_revision():
    page = {**PAGE, "extract": "A tank of the 1st Armored Division in World War II."}
    assert eq._extract_equipment_page(page, "M4 Sherman")["revision_id"] == 1234
    group = gr._extract_group_page(page, "M4 Sherman")
    assert group["permalink"] == PERMALINK


@pytest.mark.parametrize("entity", ["equipment", "group"])
def test_record_gets_revision_id_timestamp_and_permalink(entity):
    result = _fresh(revision_timestamp="2026-11-02T10:11:12Z")
    if entity == "equipment":
        rec = eq._apply_equipment_wikipedia({}, result)
    else:
        rec = gr._apply_group_wikipedia({}, result)
    assert rec["wikipedia_revision_id"] == 1234
    assert rec["wikipedia_revision_timestamp"] == "2026-11-02T10:11:12Z"
    assert rec["wikipedia_permalink"] == PERMALINK


def test_in_place_group_enrichment_records_the_revision(monkeypatch):
    monkeypatch.setattr(gr, "search_group_wikipedia", lambda name: _fresh())
    monkeypatch.setattr(gr, "_apply_group_grokipedia", lambda g, n: False)
    group = {"group_name": "1st Armored Division"}
    assert gr.enrich_group_from_wikipedia(group)
    assert group["wikipedia_revision_id"] == 1234


# ---- one permalink builder ---------------------------------------------------------------------


def test_phase2_and_phase3_permalinks_come_from_the_same_function():
    calls = []
    real = WC.wiki_page_url

    def spy(*a, **k):
        calls.append(a)
        return real(*a, **k)

    with patch.object(WC, "wiki_page_url", spy), patch.object(wc, "wiki_page_url", spy):
        phase3 = wc.page_result(PAGE, "M4 Sherman", lambda f: None)["permalink"]
        phase2 = eb.wikipedia_page_meta({"title": "M4 Sherman", "lastrevid": 1234})[
            "url"
        ]
        item = wp.item_url("Q42", 7)
    assert phase2 == phase3 == PERMALINK
    assert item == "https://www.wikidata.org/w/index.php?title=Q42&oldid=7"
    assert len(calls) == 3


def test_builder_forms():
    assert WC.wiki_page_url("M4 Sherman") == "https://en.wikipedia.org/wiki/M4_Sherman"
    assert (
        WC.wiki_page_url("Panzer IV (tank)", 5, "https://de.wikipedia.org/")
        == "https://de.wikipedia.org/w/index.php?title=Panzer_IV_(tank)&oldid=5"
    )
    assert WC.wiki_page_url("  ") is None


# ---- Commons credit and licence URL -------------------------------------------------------------


def test_commons_info_has_author_credit_licence_url_and_file_page():
    info = {
        "descriptionurl": "https://commons.wikimedia.org/wiki/File:Sherman.jpg",
        "extmetadata": {
            "LicenseShortName": {"value": "CC BY-SA 3.0"},
            "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/3.0"},
            "Artist": {"value": '<a href="//x/User:Bob">Bob &amp; Co</a>'},
            "Credit": {"value": "<span>Own work</span>"},
        },
    }
    with patch(
        "src.utils.wikimedia_client.wikimedia_get", return_value=_imageinfo_resp(info)
    ):
        got = wc.fetch_commons_info("Sherman.jpg")
    assert got == {
        "license": "CC BY-SA 3.0",
        "license_url": "https://creativecommons.org/licenses/by-sa/3.0",
        "author": "Bob & Co",
        "credit": "Own work",
        "file_page_url": "https://commons.wikimedia.org/wiki/File:Sherman.jpg",
    }


def test_commons_without_metadata_is_unknown_with_only_the_file_page():
    with patch(
        "src.utils.wikimedia_client.wikimedia_get",
        return_value=_imageinfo_resp({"extmetadata": {}}),
    ):
        got = wc.fetch_commons_info("A b.jpg")
    assert got == {
        "license": "unknown",
        "file_page_url": "https://commons.wikimedia.org/wiki/File:A_b.jpg",
    }


def test_commons_params_ask_for_the_description_url():
    with patch(
        "src.utils.wikimedia_client.wikimedia_get",
        return_value=_imageinfo_resp({}),
    ) as get:
        wc.fetch_commons_info("a.jpg")
    assert get.call_args.kwargs["params"]["iiprop"] == "extmetadata|url"


def test_image_entry_stores_credit_licence_and_urls():
    page = {**PAGE, "original": {"source": "https://up/x/Sherman.jpg?utm=1"}}
    info = {
        "license": "CC BY-SA 3.0",
        "license_url": "https://cc/by-sa",
        "author": "Bob",
        "credit": "Own work",
        "file_page_url": "https://commons/File:Sherman.jpg",
    }
    result = wc.page_result(page, "M4 Sherman", lambda f: info)
    rec = eq._apply_equipment_wikipedia({}, result)
    entry = rec["images"][0]
    assert entry["license"] == "CC BY-SA 3.0"
    assert (entry["author"], entry["credit"]) == ("Bob", "Own work")
    assert entry["license_url"] == "https://cc/by-sa"
    assert entry["file_page_url"] == "https://commons/File:Sherman.jpg"


def test_image_without_credit_gets_no_invented_keys_and_a_string_licence_still_works():
    page = {**PAGE, "original": {"source": "https://up/x/Sherman.jpg"}}
    result = wc.page_result(page, "M4 Sherman", lambda f: "CC0")
    rec = gr._apply_group_wikipedia({}, result)
    assert rec["images"][0]["license"] == "CC0"
    assert not {"author", "credit", "license_url", "file_page_url"} & set(
        rec["images"][0]
    )


def test_refresh_adds_the_credit_to_the_existing_image_entry_without_a_copy():
    rec = {"images": [{"url": "https://up/a.jpg", "license": "CC0", "source": "x"}]}
    wc.add_wikipedia_image(
        rec,
        {"image": "https://up/a.jpg", "license": "CC BY", "image_author": "Bob"},
    )
    assert len(rec["images"]) == 1
    assert rec["images"][0]["author"] == "Bob" and rec["images"][0]["license"] == "CC0"


# ---- stale entries are refreshed once ----------------------------------------------------------


@pytest.fixture
def memory_cache(monkeypatch):
    store = {}
    monkeypatch.setattr(
        "src.utils.search_cache.get_cached", lambda ns, key: store.get((ns, key))
    )
    monkeypatch.setattr(
        "src.utils.search_cache.cache_result",
        lambda ns, key, value, **k: store.__setitem__((ns, key), value),
    )
    monkeypatch.setattr("src.utils.wikimedia_client.mark_transient", lambda *a: None)
    return store


def test_kept_article_without_a_revision_is_fetched_again_once(
    monkeypatch, memory_cache
):
    wc._remember_article("equipment", "M4 Sherman", _result())  # the old shape
    fetches = []

    def fake(*a, **k):
        fetches.append(1)
        return {"query": {"pages": {"5": PAGE}}}

    monkeypatch.setattr(WC, "wikimedia_json_or_transient", fake)
    accept = lambda page, title: wc.page_result(
        page, title, lambda f: None
    )  # noqa: E731
    first = wc.lookup_wikipedia_page(
        "M4 Sherman", subject="equipment", accept_page=accept
    )
    again = wc.lookup_wikipedia_page(
        "M4 Sherman", subject="equipment", accept_page=accept
    )
    assert first["revision_id"] == again["revision_id"] == 1234
    assert len(fetches) == 1  # refreshed once; the second answer is the kept one


def test_search_cache_entry_without_a_revision_is_looked_up_again_once(memory_cache):
    memory_cache[("ns", "Sherman")] = json.dumps(_result())
    lookups = []

    def lookup(title):
        lookups.append(title)
        return _fresh()

    imgs: dict = {}
    import threading

    args = ("ns", "Sherman", lookup, ["Sherman"], imgs, threading.Lock())
    assert wc.cached_variant_search(*args)["revision_id"] == 1234
    assert wc.cached_variant_search(*args)["revision_id"] == 1234
    assert lookups == ["Sherman"]


def test_search_cache_entry_with_a_revision_is_not_looked_up_again(memory_cache):
    import threading

    memory_cache[("ns", "Sherman")] = json.dumps(_fresh())
    got = wc.cached_variant_search(
        "ns",
        "Sherman",
        lambda t: pytest.fail("fetched"),
        ["Sherman"],
        {},
        threading.Lock(),
    )
    assert got["revision_id"] == 1234


def test_needs_revision_only_for_a_stored_article_without_one():
    assert wc.needs_revision({"wikipedia_url": "u"})
    assert wc.needs_revision({"external_data": {"wikipedia_url": "u"}})
    assert not wc.needs_revision({"wikipedia_url": "u", "wikipedia_revision_id": 3})
    assert not wc.needs_revision({"wikipedia_checked_at": "2026-01-01"})  # a miss
    assert not wc.needs_revision(
        {"wikipedia_url": "u", "wikipedia_revision_unresolved_at": "2026-12-17"}
    )


STORED = "https://en.wikipedia.org/wiki/M4_Sherman"


def _run_file(monkeypatch, f, search=None, lookup=None):
    """Enrich ``f`` with ``update_enriched`` replaced by an in-place JSON write."""
    monkeypatch.setattr(
        eq, "search_equipment_wikipedia", search or (lambda n: pytest.fail("searched"))
    )
    monkeypatch.setattr(
        eq, "_lookup_equipment", lookup or (lambda t: pytest.fail("looked up"))
    )
    monkeypatch.setattr(
        "src.utils.url_registry.finalize_searched", lambda *a, **k: a[0]
    )

    def write(path, entity, mutate):
        rec = json.loads(path.read_text())
        path.write_text(json.dumps(mutate(rec) or rec))
        return True

    monkeypatch.setattr("src.enrichment.enrich_write.update_enriched", write)
    return eq._enrich_one_equipment_file(f)


def _old_record(tmp_path, url=STORED, **extra):
    f = tmp_path / "sherman.json"
    f.write_text(
        json.dumps(
            {
                "common_name": "M4 Sherman",
                "wikipedia_checked_at": "2026-10-01",
                "external_data": {"wikipedia_url": url},
                **extra,
            }
        )
    )
    return f


def test_an_old_record_is_refreshed_from_its_stored_article_and_only_once(
    monkeypatch, tmp_path
):
    f = _old_record(tmp_path)
    looked = []

    def lookup(title):
        looked.append(title)
        return _fresh()

    assert _run_file(monkeypatch, f, lookup=lookup) == (True, True)
    rec = json.loads(f.read_text())
    assert rec["wikipedia_revision_id"] == 1234
    assert rec["wikipedia_permalink"] == PERMALINK
    assert _run_file(monkeypatch, f) == (False, False)  # up to date: skipped
    assert looked == ["M4 Sherman"]  # the STORED title, not a name search


def test_a_refresh_keeps_the_stored_article_when_a_name_search_would_pick_another(
    monkeypatch, tmp_path
):
    """Stored URL X; a name search would return Y: X is kept and the revision of X stored."""
    f = _old_record(tmp_path)
    other = _fresh(wikipedia_url="https://en.wikipedia.org/wiki/Sherman_Firefly")
    searched = []

    def search(name):
        searched.append(name)
        return other

    got = _run_file(monkeypatch, f, search=search, lookup=lambda t: _fresh())
    rec = json.loads(f.read_text())
    assert got == (True, True) and not searched
    assert rec["external_data"]["wikipedia_url"] == STORED
    assert (
        rec["wikipedia_revision_id"] == 1234
        and "Firefly" not in rec["wikipedia_permalink"]
    )


def test_a_refresh_that_resolves_to_another_article_stamps_an_accurate_reason(
    monkeypatch, tmp_path
):
    f = _old_record(tmp_path)
    other = _fresh(wikipedia_url="https://en.wikipedia.org/wiki/Sherman_Firefly")
    with patch("src.utils.observe.observe_warn_counted") as warn:
        _run_file(monkeypatch, f, lookup=lambda t: other)
    rec = json.loads(f.read_text())
    assert rec["external_data"]["wikipedia_url"] == STORED  # not swapped
    assert (
        rec["wikipedia_revision_unresolved_at"] and "wikipedia_revision_id" not in rec
    )
    reason = warn.call_args.kwargs["reason"]
    assert reason.startswith("stored article could not be re-read:")
    assert "different article" in reason and "gone" not in reason


def test_a_refresh_with_no_page_does_not_claim_the_article_is_gone(
    monkeypatch, tmp_path
):
    f = _old_record(tmp_path)
    with patch("src.utils.observe.observe_warn_counted") as warn:
        _run_file(monkeypatch, f, lookup=lambda t: None)
    rec = json.loads(f.read_text())
    assert rec["wikipedia_revision_unresolved_at"]
    assert warn.call_args.args[:2] == ("wikipedia", "revision_unresolved")
    reason = warn.call_args.kwargs["reason"]
    assert reason.startswith("stored article could not be re-read:")
    assert "gone" not in reason
    assert _run_file(monkeypatch, f) == (False, False)  # not refetched every pass


def test_a_refresh_with_an_unreadable_stored_url_stamps_and_never_looks_up(
    monkeypatch, tmp_path
):
    f = _old_record(tmp_path, url="https://de.wikipedia.org/wiki/Sherman")
    with patch("src.utils.observe.observe_warn_counted") as warn:
        _run_file(monkeypatch, f)
    assert json.loads(f.read_text())["wikipedia_revision_unresolved_at"]
    assert "not an https en.wikipedia.org" in warn.call_args.kwargs["reason"]


def test_a_transient_refresh_stamps_nothing(monkeypatch, tmp_path):
    from src.utils.search_cache import TRANSIENT

    f = _old_record(tmp_path)
    assert _run_file(monkeypatch, f, lookup=lambda t: TRANSIENT) == (True, False)
    rec = json.loads(f.read_text())
    assert "wikipedia_revision_unresolved_at" not in rec


def test_refresh_redirect_normalised_title_compares_equal():
    assert wc._article_title("https://en.wikipedia.org/wiki/m4_Sherman%2C_x") == (
        "M4 Sherman, x",
        "",
    )
    assert wc._article_title(
        "https://en.wikipedia.org/w/index.php?title=M4_Sherman&oldid=5"
    ) == ("M4 Sherman", "")
    assert wc._article_title("http://en.wikipedia.org/wiki/X")[0] is None


def test_refresh_updates_extract_and_credit_but_adds_no_image(monkeypatch, tmp_path):
    f = _old_record(
        tmp_path,
        images=[{"url": "https://up/a.jpg", "license": "CC BY-SA 4.0"}],
    )
    res = _fresh(image="https://up/a.jpg", image_author="Bob")
    new_image = _fresh(image="https://up/new.jpg")
    _run_file(monkeypatch, f, lookup=lambda t: res)
    rec = json.loads(f.read_text())
    assert rec["images"] == [
        {"url": "https://up/a.jpg", "license": "CC BY-SA 4.0", "author": "Bob"}
    ]
    g = _old_record(tmp_path)
    _run_file(monkeypatch, g, lookup=lambda t: new_image)
    assert "images" not in json.loads(g.read_text())  # no unvetted image on a refresh


def test_group_prevet_does_not_vet_on_a_refresh_pass(monkeypatch):
    monkeypatch.setattr(gr, "search_group_wikipedia", lambda n: pytest.fail("searched"))
    stale = {"group_name": "1st Infantry Division", "wikipedia_url": "u"}
    assert gr.prevet_group_image(stale, result={"image": "https://up/a.jpg"}) == {}


def test_group_refresh_looks_up_the_stored_title(monkeypatch, tmp_path):
    f = tmp_path / "g.json"
    f.write_text(
        json.dumps(
            {
                "group_name": "1st Infantry Division",
                "wikipedia_checked_at": "2026-10-01",
                "wikipedia_url": "https://en.wikipedia.org/wiki/1st_Infantry_Division_(United_States)",
            }
        )
    )
    seen = []
    monkeypatch.setattr(gr, "search_group_wikipedia", lambda n: pytest.fail("searched"))
    monkeypatch.setattr(
        gr,
        "_lookup_group",
        lambda t: seen.append(t)
        or _fresh(
            wikipedia_url="https://en.wikipedia.org/wiki/1st_Infantry_Division_(United_States)"
        ),
    )
    monkeypatch.setattr(
        "src.utils.url_registry.finalize_searched", lambda *a, **k: a[0]
    )

    def write(path, entity, mutate):
        rec = json.loads(path.read_text())
        path.write_text(json.dumps(mutate(rec) or rec))
        return True

    monkeypatch.setattr("src.enrichment.enrich_write.update_enriched", write)
    assert gr._enrich_one_group_file(f) == (True, True)
    assert seen == ["1st Infantry Division (United States)"]
    assert json.loads(f.read_text())["wikipedia_revision_id"] == 1234


def test_a_checked_miss_without_an_article_is_not_refreshed(monkeypatch, tmp_path):
    f = tmp_path / "x.json"
    f.write_text(
        json.dumps({"common_name": "M4", "wikipedia_checked_at": "2026-10-01"})
    )
    assert _run_file(monkeypatch, f) == (False, False)


# ---- schema ------------------------------------------------------------------------------------


def test_schemas_accept_the_new_fields():
    import jsonschema

    from src.schemas.equipment_output import EQUIPMENT_OUTPUT_SCHEMA
    from src.schemas.groups_output import GROUPS_OUTPUT_SCHEMA

    rec = eq._apply_equipment_wikipedia(
        {},
        {
            **_fresh(revision_timestamp="2026-11-02T10:11:12Z"),
            "image": "https://up/a.jpg",
            "image_author": "Bob",
            "image_license_url": "https://cc",
            "image_file_page_url": "https://c/File:a.jpg",
        },
    )
    keys = (
        "wikipedia_revision_id",
        "wikipedia_revision_timestamp",
        "wikipedia_permalink",
        "images",
    )
    jsonschema.validate(
        {k: rec[k] for k in keys}, {**EQUIPMENT_OUTPUT_SCHEMA, "required": []}
    )
    grp = gr._apply_group_wikipedia(
        {}, _fresh(revision_timestamp="2026-11-02T10:11:12Z")
    )
    jsonschema.validate(
        {k: grp[k] for k in keys[:3]}, {**GROUPS_OUTPUT_SCHEMA, "required": []}
    )


# ---- review fixes: untrusted Commons metadata ------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "javascript:alert(1)",
        "data:text/html,<script>1</script>",
        "http://evil.example/x",
        "https://evil.example/x",
        "https://commons.wikimedia.org.evil.example/x",
        "https://user@evil.example/x",
        "//evil.example/x",
    ],
)
def test_unsafe_license_and_file_page_urls_are_dropped_and_counted(bad):
    with patch("src.utils.observe.observe_warn_counted") as warn:
        info = wc._info_from_imageinfo(
            "a b.jpg",
            {
                "descriptionurl": bad,
                "extmetadata": {
                    "LicenseShortName": {"value": "CC BY-SA 4.0"},
                    "LicenseUrl": {"value": bad},
                },
            },
        )
    assert "license_url" not in info
    assert info["file_page_url"] == "https://commons.wikimedia.org/wiki/File:a_b.jpg"
    assert [c.kwargs["field"] for c in warn.call_args_list] == [
        "license_url",
        "file_page_url",
    ]


def test_safe_license_and_file_page_urls_are_kept():
    info = wc._info_from_imageinfo(
        "a.jpg",
        {
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:a.jpg",
            "extmetadata": {
                "LicenseUrl": {
                    "value": "https://creativecommons.org/licenses/by-sa/4.0"
                }
            },
        },
    )
    assert info["license_url"] == "https://creativecommons.org/licenses/by-sa/4.0"
    assert info["file_page_url"] == "https://commons.wikimedia.org/wiki/File:a.jpg"


def test_schema_refuses_non_https_urls_and_long_credit():
    import jsonschema

    from src.schemas.photo_fields import WEB_PHOTO_PROPERTIES as P

    schema = {"type": "object", "properties": P}
    jsonschema.validate({"license_url": "https://creativecommons.org/x"}, schema)
    for bad in (
        {"license_url": "javascript:alert(1)"},
        {"file_page_url": "http://evil"},
        {"author": "x" * 501},
        {"credit": "x" * 501},
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, schema)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("&lt;script&gt;alert(1)&lt;/script&gt;", ""),
        ("<b>Bob</b> &amp; <i>Sue</i>", "Bob & Sue"),
        ("&lt;b&gt;Bob&lt;/b&gt;", "Bob"),
        ("<script>alert(1)</script>Bob", "Bob"),
        ("Bob <script", "Bob"),
        ("a\u202eb\u200bc\x00d\x1b", "abc d"),
    ],
)
def test_artist_is_plain_text_without_tags_or_controls(raw, expected):
    assert wc._plain({"value": raw}) == expected


def test_plain_text_never_holds_angle_brackets_and_is_capped():
    out = wc._plain({"value": "<<a>> 1 < 2 > 0 &amp;lt; " + "x" * 10_000})
    assert "<" not in out and ">" not in out
    assert len(wc._plain({"value": "A" * 10_000})) == 500


def test_html_to_text_falls_back_when_the_parser_fails(monkeypatch):
    from src.utils import html_safety as hs

    monkeypatch.setattr(
        hs._TextOnly, "feed", lambda self, d: (_ for _ in ()).throw(ValueError("x"))
    )
    assert hs.html_to_text("<b>a</b>") == " b a /b "


# ---- review fixes: builders and lookups ------------------------------------------------------


def test_wiki_page_url_only_for_https_wikimedia_hosts():
    ok = WC.wiki_page_url("X", 5, "https://de.wikipedia.org/")
    assert ok == "https://de.wikipedia.org/w/index.php?title=X&oldid=5"
    assert WC.wiki_page_url("X", base="https://www.wikidata.org") == (
        "https://www.wikidata.org/wiki/X"
    )
    for base in (
        "http://en.wikipedia.org/",
        "https://evil.example/",
        "https://en.wikipedia.org.evil.example/",
        "javascript:alert(1)//",
        "",
    ):
        assert WC.wiki_page_url("X", 5, base) is None


def test_commons_filename_is_percent_encoded_in_the_url_and_unquoted_in_the_lookup(
    monkeypatch,
):
    assert wc.commons_file_url("A b#c?.jpg") == (
        "https://commons.wikimedia.org/wiki/File:A_b%23c%3F.jpg"
    )
    seen = {}

    def fake_get(provider, url, **kw):
        seen.update(kw["params"])
        return type(
            "R", (), {"status_code": 200, "json": lambda s: {"query": {"pages": {}}}}
        )()

    monkeypatch.setattr(WC, "wikimedia_get", fake_get)
    out = wc.fetch_commons_info("Caf%C3%A9_Gare.jpg")  # an image URL's basename
    assert seen["titles"] == "File:Café_Gare.jpg"
    assert out["license"] == "unknown"
    assert (
        out["file_page_url"]
        == "https://commons.wikimedia.org/wiki/File:Caf%C3%A9_Gare.jpg"
    )


def test_revision_timestamp_must_be_iso8601_and_revisions_entries_must_be_objects():
    bad_ts = {**PAGE, "revisions": [{"revid": 5, "timestamp": "yesterday"}]}
    out = wc.page_result(bad_ts, "M4 Sherman", lambda f: None)
    assert out["revision_id"] == 5 and "revision_timestamp" not in out
    for junk in (["x"], [None], [7], "str", [[]]):
        out = wc.page_result({**PAGE, "revisions": junk}, "M4 Sherman", lambda f: None)
        assert out["revision_id"] == 999  # lastrevid
        assert "revision_timestamp" not in out


def test_an_article_the_api_gives_no_revision_is_not_refetched_on_every_lookup(
    monkeypatch, memory_cache
):
    no_rev = {k: v for k, v in PAGE.items() if k not in ("revisions", "lastrevid")}
    fetches = []

    def fake(*a, **k):
        fetches.append(1)
        return {"query": {"pages": {"5": no_rev}}}

    monkeypatch.setattr(WC, "wikimedia_json_or_transient", fake)
    accept = lambda page, title: wc.page_result(
        page, title, lambda f: None
    )  # noqa: E731
    for _ in range(3):
        got = wc.lookup_wikipedia_page(
            "M4 Sherman", subject="equipment", accept_page=accept
        )
    assert "revision_id" not in got and len(fetches) == 1
    # a marker from an earlier day is stale again
    key = ("wikipedia_article_equipment", wc._wiki_url("M4 Sherman"))
    memory_cache[key] = json.dumps({**got, wc.REVISION_UNAVAILABLE: "2000-01-01"})
    wc.lookup_wikipedia_page("M4 Sherman", subject="equipment", accept_page=accept)
    assert len(fetches) == 2


def test_people_and_places_images_carry_the_commons_credit(monkeypatch):
    from src.extraction import enrich_places as ep

    commons = {
        "license": "CC BY-SA 4.0",
        "author": "Bob",
        "credit": "Own work",
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0",
        "file_page_url": "https://commons.wikimedia.org/wiki/File:a.jpg",
    }
    monkeypatch.setattr(ep, "_fetch_image_license", lambda fn: commons)
    monkeypatch.setattr(
        "src.utils.url_registry.finalize_searched", lambda *a, **k: a[0]
    )
    page = {"title": "Paris", "original": {"source": "https://up/x/a.jpg"}}
    res = ep._build_wiki_place_result("Paris", page)
    place = {}
    ep._apply_place_wikipedia(place, res)
    img = place["images"][0]
    assert img["license"] == "CC BY-SA 4.0" and img["author"] == "Bob"
    assert img["file_page_url"] == commons["file_page_url"]

    monkeypatch.setattr(eb, "_fetch_image_license", lambda fn: commons)
    monkeypatch.setattr(eb, "_extract_page_image", lambda r: "https://up/x/a.jpg")
    monkeypatch.setattr(eb, "_extract_page_image_filename", lambda r: "a.jpg")
    monkeypatch.setattr(eb, "_preserve_person_photo", lambda *a, **k: None)
    eb._wikipedia_images.clear()
    eb._store_wikipedia_image("Jane Roe", {})
    info = eb.get_wikipedia_image("Jane Roe")
    eb._wikipedia_images.clear()
    assert info["license"] == "CC BY-SA 4.0" and info["credit"] == "Own work"
    assert info["license_url"] == commons["license_url"]

    monkeypatch.setattr(
        eb, "_fetch_image_license", lambda fn: "PD"
    )  # a bare string still works
    eb._store_wikipedia_image("Jane Roe", {})
    assert eb.get_wikipedia_image("Jane Roe")["license"] == "PD"
    eb._wikipedia_images.clear()


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.com\\.wikimedia.org/x",
        "https://evil.com .wikimedia.org/x",
        "https://commons.wikimedia.org\t/x",
        "https://commons.wikimedia.org:8443/x",
        "https://cömmons.wikimedia.org/x",
        "https://commons.wikimedia.org/x\x00",
    ],
)
def test_url_allowlist_refuses_parser_confusions(url):
    from src.enrichment._wikipedia_common import _https_url_on

    assert _https_url_on(url) is None


@pytest.mark.parametrize(
    "url,canonical",
    [
        (
            "HTTPS://Commons.Wikimedia.org/wiki/File:X.jpg",
            "https://commons.wikimedia.org/wiki/File:X.jpg",
        ),
        (
            "https://commons.wikimedia.org:443/wiki/File:X.jpg",
            "https://commons.wikimedia.org/wiki/File:X.jpg",
        ),
    ],
)
def test_url_allowlist_returns_the_canonical_url_the_schema_accepts(url, canonical):
    import re

    from src.enrichment._wikipedia_common import _https_url_on

    got = _https_url_on(url)
    assert got == canonical and re.match(r"^https://", got)


def test_html_to_text_bounds_its_input():
    import time

    from src.utils.html_safety import html_to_text

    t0 = time.monotonic()
    html_to_text("<a " * 500000)
    assert time.monotonic() - t0 < 2
