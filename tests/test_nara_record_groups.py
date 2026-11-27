"""NARA record groups from config, not code (owner 2026-11-25, D12 / D15).

The citation patterns moved, unchanged, from bibliography_resolver._RG_LOOKUP into
config/nara_record_groups.yaml beside NARA's own record-group index (titles + holdings), built by
scripts/build_nara_record_groups.py. A record gets its group as a number (``record_group``) and the
address NARA's index gives for it, instead of one blanket College Park line for every group.
"""

from pathlib import Path

import pytest
import yaml

import scripts.build_nara_record_groups as B
from src.enrichment import bibliography_resolver as BR
from src.enrichment import nara_record_groups as NRG

FIXTURE = Path("tests/fixtures/nara_index/401-to-500.html")


def test_the_index_page_parses_into_titles_and_holdings():
    groups = B.parse_page(FIXTURE.read_text())
    assert sorted(groups) == [407, 408]
    rg407 = groups[407]
    assert rg407["title"].startswith("Records of the Adjutant General's Office")
    textual = [h for h in rg407["holdings"] if h["kind"] == "Textual"]
    big = max(textual, key=lambda h: h["cubic_feet"])
    assert (big["unit"], big["location"]) == ("NWCT2", "College Park, MD")
    assert any(h["kind"] == "Maps and Charts" for h in rg407["holdings"])
    assert not any(h["unit"].upper().startswith("TOTAL") for h in rg407["holdings"])


def test_a_page_with_no_record_group_stops_the_build(tmp_path):
    for name in B.PAGES:
        (tmp_path / name).write_text("<html>moved</html>")
    with pytest.raises(SystemExit, match="layout changed"):
        B.build(tmp_path)


def test_a_rebuild_keeps_our_patterns_and_refuses_one_naming_an_unknown_group(
    tmp_path, monkeypatch
):
    out = tmp_path / "rg.yaml"
    out.write_text(yaml.safe_dump({"patterns": [{"rg": 407, "pattern": r"\bAAR\b"}]}))
    monkeypatch.setattr(
        B, "build", lambda html_dir=None: B.parse_page(FIXTURE.read_text())
    )
    with pytest.raises(
        SystemExit, match="layout changed"
    ):  # 2 groups: far fewer than NARA lists
        B.main(["--out", str(out)])
    monkeypatch.setattr(B, "MIN_GROUPS", 2)
    assert B.main(["--out", str(out)]) == 0
    doc = yaml.safe_load(out.read_text())
    assert doc["patterns"] == [{"rg": 407, "pattern": r"\bAAR\b"}]
    assert sorted(doc["record_groups"]) == [407, 408]
    assert doc["source"]["url"].startswith("https://www.archives.gov/")
    out.write_text(yaml.safe_dump({"patterns": [{"rg": 999, "pattern": "x"}]}))
    with pytest.raises(SystemExit, match="does not list"):
        B.main(["--out", str(out)])


def test_the_shipped_config_is_complete():
    doc = yaml.safe_load(NRG.CONFIG.read_text())
    groups, patterns = doc["record_groups"], doc["patterns"]
    assert len(groups) > 500 and len(patterns) == 49
    assert {p["rg"] for p in patterns} <= set(groups)
    assert doc["source"]["generator"] == "scripts/build_nara_record_groups.py"


@pytest.mark.parametrize(
    "citation, rg",
    [
        ("MS # B-810, Foreign Military Studies", 549),
        ("KTB OB WEST, 6 Jun 44", 242),
        ("War Diary, USS Augusta, Jun 44", 38),
        ("CCS 58th mtg, 16 Jan 43", 218),
        ("VII Corps G-3 Journal, 12 Jun 44", 407),  # the generic Army rule stays last
        ("Bomb Group mission report, G-3 annex", 18),  # air before the generic G-3 rule
        ("A memoir of the war", None),
    ],
)
def test_citations_name_their_record_group(citation, rg):
    assert NRG.lookup(citation) == rg
    got = BR._lookup_record_group(citation)
    assert got == ((f"RG {rg}", rg) if rg else None)


def test_the_address_comes_from_where_nara_holds_the_group():
    assert (
        NRG.address(407)
        == "National Archives and Records Administration (NARA), College Park, MD"
    )
    several = NRG.address(
        127
    )  # Marine Corps: no location holds 90% of its textual records
    assert "held at several locations" in several and "St. Louis, MO" in several
    assert "catalog entry" in several
    assert NRG.address(99999) is None


def test_a_record_gets_its_group_number_reference_and_address():
    entry = {"citation": {"title": "VII Corps G-3 Journal"}}
    extra = BR._identify_record_group(entry, "VII Corps G-3 Journal, 12 Jun 44", None)
    assert extra == {
        "archive_reference_number": "RG 407",
        "record_group": 407,
        "record_group_source": "pattern",  # inferred from the words, not stated
        "archive_physical_address": NRG.address(407),
    }


def test_a_reference_that_names_its_group_is_kept_and_the_blanket_address_replaced():
    entry = {
        "archive_reference_number": "RG 127, Box 12, File 3",
        "archive_physical_address": BR._BLANKET_NARA_ADDRESS,
    }
    extra = BR._identify_record_group(entry, "anything", None)
    assert extra["record_group"] == 127 and "archive_reference_number" not in extra
    assert extra["record_group_source"] == "cited"
    assert extra["archive_physical_address"] == NRG.address(127)
    # an address someone set by hand is kept
    entry["archive_physical_address"] = "NARA St. Louis, reading room 2"
    assert "archive_physical_address" not in BR._identify_record_group(entry, "x", None)


def test_the_pull_list_reads_the_field_then_the_reference():
    from src.enrichment.nara_pull_list import record_group

    assert (
        record_group({"record_group": 331, "archive_reference_number": "RG 407"}) == 331
    )
    assert record_group({"archive_reference_number": "RG 407, Entry 427"}) == 407
    assert record_group({"archive_reference_number": "Box 3"}) is None


def test_a_missing_config_degrades_to_no_group_and_says_so(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(NRG, "CONFIG", tmp_path / "none.yaml")
    NRG._load.cache_clear()
    try:
        assert NRG.lookup("VII Corps G-3 Journal") is None
        assert "nara_record_groups.unusable" in caplog.text
    finally:
        NRG._load.cache_clear()


def test_the_record_group_field_is_in_the_schema():
    from src.schemas.schema_contract import bring_forward

    rec = {
        "BibliographyID": "01M00000000000000000000001",
        "title": "VII Corps G-3 Journal",
        "record_group": 407,
        "_schema_version": "2.33",
    }
    assert bring_forward(rec, "bibliography").usable
    assert not bring_forward({**rec, "record_group": "407"}, "bibliography").usable


@pytest.mark.parametrize("ref", ["RG 0", "RG 000", "RG 998, Box 1"])
def test_a_number_nara_does_not_list_is_never_a_record_group(ref):
    assert NRG.from_reference(ref) is None
    assert BR._identify_record_group({"archive_reference_number": ref}, "", None) == {}


def test_a_reused_resolution_carries_the_record_group():
    assert {"record_group", "record_group_source"} <= set(BR._REUSE_FIELDS)
    cached = {
        "search_status": "resolved",
        "record_group": 407,
        "record_group_source": "pattern",
    }
    entry = {}
    BR._reuse_cached_resolution(entry, cached)
    assert entry["record_group"] == 407 and entry["record_group_source"] == "pattern"


def test_a_long_citation_is_scanned_only_in_part(monkeypatch):
    assert NRG.lookup("x " * 5000 + "VII Corps G-3 Journal") is None  # past the cap
    assert NRG.lookup("VII Corps G-3 Journal " + "x " * 5000) == 407


def test_a_bad_pattern_fails_the_build_not_a_run(tmp_path):
    out = tmp_path / "rg.yaml"
    out.write_text(yaml.safe_dump({"patterns": [{"rg": 407, "pattern": "(unclosed"}]}))
    import re

    with pytest.raises(re.error):
        B.main(["--out", str(out), "--html-dir", str(FIXTURE.parent)])
