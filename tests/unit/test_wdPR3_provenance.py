"""PR3: web_results capture keys, legacy NARA / CDO as WARN, lazy validators, quote keys."""

from pathlib import Path
from unittest import mock

from scripts import validate_phase3 as vp3
from scripts import validate_provenance as vp
from src.models import Metadata
from src.parser import _quote_key, parse_content_file


def _levels(gaps):
    return {g.level for g in gaps}


# --- 1: web_results ---------------------------------------------------------------------------
def test_web_results_openserp_fetched_at_is_clean():
    rec = {
        "web_results": [
            {"url": "https://a/x", "source": "openserp", "fetched_at": 1700000000},
            {
                "url": "https://a/y",
                "source": "openserp",
                "fetched_at": None,
                "page_fetched_at": 1700000001,
            },
            {
                "url": "https://a/z",
                "source": "openserp",
                "archive_capture_date": "2020-01-01",
            },
        ]
    }
    assert vp.web_gaps(rec) == []


def test_web_results_without_any_capture_date_still_warns_but_no_licence_asked():
    gaps = vp.web_gaps({"web_results": [{"url": "https://a/x", "source": "openserp"}]})
    assert len(gaps) == 1
    assert gaps[0].detail["missing"] == {"capture date": 1}


def test_images_still_need_licence():
    rec = {
        "images": [
            {
                "url": "https://a/i.jpg",
                "source": "openserp",
                "candidate_source": "openserp",
                "retrieved_at": "2020",
            }
        ]
    }
    gaps = vp.web_gaps(rec)
    assert [(g.level, g.detail["missing"]) for g in gaps] == [(vp.HARD, {"licence": 1})]


# --- 2: legacy records ------------------------------------------------------------------------
def test_nara_only_resolved_bibliography_is_warn():
    gaps = vp.bibliography_gaps(
        {"search_status": "resolved", "archive_reference_number": "RG 407"}
    )
    assert _levels(gaps) == {vp.WARN}
    assert _levels(vp.bibliography_gaps({"search_status": "resolved"})) == {vp.HARD}


def test_legacy_cdo_observation_warns_current_writer_hard():
    legacy = {"noaa_observed": {"station_id": "GHCND:X", "tmax": 3}}
    assert _levels(vp.noaa_gaps(legacy)) == {vp.WARN}
    current = {"noaa_observed": {"station_id": "GHCND:X", "source": "noaa_cdo"}}
    assert _levels(vp.noaa_gaps(current)) == {vp.HARD}


# --- 3: robustness ----------------------------------------------------------------------------
def test_web_entities_is_lazy_and_survives_a_bad_schema():
    vp.web_entities.cache_clear()
    vp._BAD_SCHEMAS.clear()
    real = vp._er.load_schema
    first = vp._er.ENTITY_REGISTRY[0]

    def flaky(spec):
        if spec.name == first.name:
            raise ValueError("boom")
        return real(spec)

    with (
        mock.patch.object(vp._er, "load_schema", flaky),
        mock.patch.object(vp, "observe_error") as err,
    ):
        found = vp.web_entities()
    assert first.name not in found and err.called
    assert first.name in vp._BAD_SCHEMAS
    vp.web_entities.cache_clear()
    vp._BAD_SCHEMAS.clear()
    assert vp.WEB_ENTITIES == vp.web_entities()


def test_crashing_record_check_is_a_hard_finding():
    f = vp.Findings("b", "3")
    with mock.patch.object(vp, "check_source_fields", side_effect=KeyError("x")):
        vp._safe_source_fields(f, "places/p.json", "places", {})
    assert any(
        x["check"] == "P3-CHK" and x["where"] == "places/p.json" for x in f.items
    )


def test_phase3_corpus_scan_names_a_crashing_record(tmp_path):
    rep = mock.Mock()
    spec = mock.Mock(output_glob="g", name="places")
    spec.name = "places"
    with (
        mock.patch.object(vp3, "_source_field_entities", return_value=[spec]),
        mock.patch.object(vp3, "_entity_files", return_value=[Path("p.json")]),
        mock.patch.object(vp3, "_load", return_value={}),
        mock.patch.object(vp3, "record_gaps", side_effect=KeyError("x")),
    ):
        vp3.check_source_fields(tmp_path, rep)
    assert rep.fail.call_args.args[0] == "P3-CHK"


def test_book_map_ids_missing_registry_entry_is_a_finding(tmp_path):
    f = vp.Findings("b", "3")
    with mock.patch.object(vp, "_spec", return_value=None):
        vp.check_map_features(f, tmp_path, "b")
    assert any(x["check"] == "P3-M1" for x in f.items)


# --- 4: quote keys ----------------------------------------------------------------------------
def test_quote_key_normalises_page_anchor_and_footnote_markers():
    raw = '> "The line <span id="page12"></span>held*\\--12--*<sup>[3](http://u#fn3)</sup>  firm."'
    assert _quote_key(raw) == '"The line held firm."'


def test_quote_spanning_page_anchor_with_footnote_gets_attribution(tmp_path):
    src = tmp_path / "c.md"
    src.write_text(
        "Opening prose.\n\nIn the words of General Ingersoll, Top Secret (pp. 270-271):\n\n"
        '"The enemy attack came at dawn <span id="page12"></span>and the line<sup>[3](http://u#fn3)</sup> '
        'held firm," he wrote.\n\nClosing prose.',
        encoding="utf-8",
    )
    meta = Metadata(book="b", chapter_title="t", author="a", series="", license="")
    doc = parse_content_file(
        src,
        section_id="a",
        start_paragraph_num=1,
        metadata=meta,
        apply_structure_repair=True,
    )
    got = [p for p in doc.paragraphs if p.quote_attribution]
    assert len(got) == 1 and "Ingersoll" in str(got[0].quote_attribution)
