"""D8/D9 sourcing labels: rules (src/utils/source_labels), the bibliography step and the sub-event
labels written by the link pass (src/extraction/source_label_step, sub_event_links)."""

import json
from pathlib import Path

import pytest

from src.extraction import source_label_step as S
from src.extraction import sub_event_links as L
from src.utils import source_labels as R

EID = "01K00000000000000000000EV1"
SE1 = "01K00000000000000000000S01"
SE2 = "01K00000000000000000000S02"
BIB_P = "01K00000000000000000000B01"
BIB_U = "01K00000000000000000000B02"
DATE = "01K00000000000000000000D01"


def _w(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


# --- rules -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dtype,year,expect,basis",
    [
        ("letter", 1947, "primary", "participant_account"),
        ("memoir", 1975, "primary", "participant_account"),  # late memoirs count
        ("memo", 1944, "primary", "record"),
        ("government_document", None, "primary", "record_undated"),
        ("report", 1955, None, "record_dated_outside_window"),
        ("book", 1946, "primary", "published_within_window"),  # within 3 years
        ("book", 1949, None, "published_outside_window"),
        ("article", None, None, "published_undated"),
        (None, None, None, "unclassified"),
    ],
)
def test_document_rules(dtype, year, expect, basis):
    got = R.classify_document(dtype, year, [1944, 1945])
    assert (got["label"], got["basis"], got["method"]) == (expect, basis, "derived")


def test_window_uses_the_median_event_year():
    # one stray late date ("promoted in 1950") does not make a 1951 book contemporary
    assert R.classify_document("book", 1951, [1942, 1943, 1944, 1950])["label"] is None


def test_three_year_window_is_inclusive():
    assert R.classify_document("book", 1948, [1945])["label"] == "primary"
    assert R.classify_document("book", 1949, [1945])["label"] is None


def test_not_found_is_unlocatable_and_archive_is_primary():
    assert (
        R.classify_document("book", None, [], not_found=True)["label"] == "unlocatable"
    )
    assert (
        R.classify_document("other", None, [], archived=True)["basis"]
        == "archival_holding"
    )


def test_citation_reads_record_fields():
    rec = {"citation": {"document_type": "book", "publication_date": "1951"}}
    assert R.classify_citation(rec, [1944])["basis"] == "published_outside_window"
    rec = {"citation": {}, "search_status": "not_found"}
    assert R.classify_citation(rec, [1944])["label"] == "unlocatable"


def test_configured_book_is_secondary_unknown_book_has_no_label():
    assert R.classify_book("USA-E-XChannel", [1944])["label"] == "secondary"
    assert R.classify_book("Nope", [1944]) == R.label(None, "book_not_configured")


def test_manual_label_is_kept():
    manual = {"label": "primary", "basis": "owner", "method": "manual"}
    assert R.keep_manual(manual, R.label(None, "unclassified")) is manual


def test_sub_event_split_and_labels_match_schema():
    from src.schemas._common import SOURCE_LABELS

    assert R.sub_event_label("secondary", True) == "secondary_cited"
    assert R.sub_event_label("secondary", False) == "secondary_uncited"
    assert R.sub_event_label("primary", False) == "primary"
    assert tuple(R.LABELS) == tuple(SOURCE_LABELS)


# --- the steps ---------------------------------------------------------------------------------


@pytest.fixture
def out(tmp_path, monkeypatch):
    o = tmp_path / "output"
    _w(
        o / "dates" / "d.json",
        {
            "DateID": DATE,
            "date_start": "1944-06-06",
            "event_mentions": [{"EventID": EID, "Sub_eventID": SE1}],
        },
    )
    _w(
        o / "bibliography" / "p.json",
        {
            "BibliographyID": BIB_P,
            "title": "Memo",
            "citation": {"title": "Memo", "document_type": "memo"},
            "mentions": [{"EventID": EID, "Sub-eventID": SE1}],
        },
    )
    _w(
        o / "bibliography" / "u.json",
        {
            "BibliographyID": BIB_U,
            "title": "A book",
            "citation": {"title": "A book", "document_type": "book"},
            "mentions": [{"EventID": EID, "Sub-eventID": SE1}],
        },
    )
    _w(
        o / "content" / "USA-E-XChannel" / "ch1-event.json",
        {
            "Event": {
                "EventID": EID,
                "Sub-events": [
                    {"Sub-eventID": SE1, "Footnote_References": [{"n": 1}]},
                    {"Sub-eventID": SE2},
                ],
            }
        },
    )
    return o


def _bib(out, name):
    return json.loads((out / "bibliography" / name).read_text())


def _event(out):
    return json.loads(
        (out / "content" / "USA-E-XChannel" / "ch1-event.json").read_text()
    )


def test_bibliography_step_labels_and_alerts_the_rest(out, monkeypatch):
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn", lambda *a, **k: seen.append(k)
    )
    assert S.label_bibliography(out) == 2
    assert _bib(out, "p.json")["source_label"]["label"] == "primary"
    assert _bib(out, "u.json")["source_label"] == R.label(None, "published_undated")
    assert (
        seen
        and seen[0]["review_published_undated"] == 1
        and "u.json" in seen[0]["sample"]
    )
    assert S.label_bibliography(out) == 0  # idempotent


def test_manual_bibliography_label_survives(out):
    rec = _bib(out, "u.json")
    rec["source_label"] = {
        "label": "secondary_cited",
        "basis": "owner",
        "method": "manual",
    }
    _w(out / "bibliography" / "u.json", rec)
    S.label_bibliography(out)
    assert _bib(out, "u.json")["source_label"]["method"] == "manual"


def test_link_pass_labels_event_and_sub_events(out, monkeypatch):
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    S.label_bibliography(out)
    L.link_sub_events(out)
    ev = _event(out)["Event"]
    assert ev["source_label"]["label"] == "secondary"
    se1, se2 = ev["Sub-events"]
    assert se1["source_label"] == "secondary_cited"
    assert se2["source_label"] == "secondary_uncited"
    # the cited primary memo is listed with its label, not taken over as the sub-event's label
    assert se1["cited_sources"] == [
        {"BibliographyID": BIB_P, "source_label": "primary"},
        {"BibliographyID": BIB_U, "source_label": None},
    ]


def test_labelled_event_validates(out, monkeypatch):
    from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema
    from src.schemas.schema_contract import get_validator

    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    S.label_bibliography(out)
    L.link_sub_events(out)
    for name, data in (("events", _event(out)), ("bibliography", _bib(out, "p.json"))):
        spec = next(s for s in ENTITY_REGISTRY if s.name == name)
        assert not list(get_validator(load_schema(spec)).iter_errors(data)), name


def test_unconfigured_book_is_alerted(out, monkeypatch):
    _w(
        out / "content" / "Other" / "x-event.json",
        {"Event": {"EventID": "01K00000000000000000000EV2", "Sub-events": []}},
    )
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: seen.append(k)
    )
    L.link_sub_events(out)
    assert seen[0]["books_not_labelled"] == 1 and "book:Other" in seen[0]["sample"]


def test_grok_unit_enrichment_without_source_is_unsourced():
    from src.extraction.enrich_groups import _label_grok_source

    e = {"_source": {"type": "grok"}}
    _label_grok_source(e)
    assert e["_source"]["source_label"] == "unsourced"
    e = {"_source": {"type": "grok", "url": "https://x"}}
    _label_grok_source(e)
    assert "source_label" not in e["_source"]


def test_phase3_step_counts_nothing_as_enriched(monkeypatch, tmp_path):
    import phase3_enrich_data

    calls = []
    monkeypatch.setattr(
        S, "label_bibliography", lambda out, book=None: calls.append(out) or 5
    )
    assert phase3_enrich_data._label_sources(tmp_path) == 0
    assert calls == [tmp_path]


def test_a_work_made_long_before_the_events_is_not_contemporary():
    assert R.classify_document("book", 1930, [1944])["label"] is None
    assert (
        R.classify_document("memo", 1930, [1944])["basis"]
        == "record_dated_outside_window"
    )
    assert R.classify_document("book", 1942, [1944])["label"] == "primary"


def test_manual_event_label_survives_the_link_pass(out, monkeypatch):
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    path = out / "content" / "USA-E-XChannel" / "ch1-event.json"
    data = json.loads(path.read_text())
    manual = {"label": "primary", "basis": "owner", "method": "manual"}
    data["Event"]["source_label"] = manual
    _w(path, data)
    L.link_sub_events(out)
    ev = _event(out)["Event"]
    assert ev["source_label"] == manual
    assert (
        ev["Sub-events"][1]["source_label"] == "primary"
    )  # follows the (manual) book label


def test_link_pass_is_idempotent(out, monkeypatch):
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    S.label_bibliography(out)
    L.link_sub_events(out)
    assert L.link_sub_events(out) == 0


def test_without_bibliography_the_stored_cited_list_is_kept(out, monkeypatch):
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    S.label_bibliography(out)
    L.link_sub_events(out)
    before = _event(out)["Event"]["Sub-events"][0]["cited_sources"]
    for f in (out / "bibliography").glob("*.json"):
        f.unlink()
    L.link_sub_events(out)
    assert _event(out)["Event"]["Sub-events"][0]["cited_sources"] == before


def test_book_of_uses_the_folder_under_out_content(tmp_path):
    out = tmp_path / "content" / "x" / "output"  # a "content" folder ABOVE out
    f = out / "content" / "Book" / "ch-event.json"
    assert L._book_of(out, f) == "Book"


def test_book_scoped_labelling_only_touches_that_books_citations(out, monkeypatch):
    monkeypatch.setattr("src.utils.observe.observe_warn", lambda *a, **k: None)
    other = {
        "BibliographyID": "01K00000000000000000000B09",
        "title": "T",
        "citation": {"title": "T", "document_type": "memo"},
        "mentions": [{"EventID": "01K00000000000000000000EV9", "Sub-eventID": SE1}],
    }
    _w(out / "bibliography" / "o.json", other)
    S.label_bibliography(out, "USA-E-XChannel")
    assert "source_label" not in _bib(out, "o.json")
    assert _bib(out, "p.json")["source_label"]["label"] == "primary"


def test_failed_write_is_an_error_review_is_a_warning(out, monkeypatch):
    errs, warns = [], []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: errs.append(a[1])
    )
    monkeypatch.setattr(
        "src.utils.observe.observe_warn", lambda *a, **k: warns.append(a[1])
    )
    S.label_bibliography(out)
    assert warns == ["sources_need_a_person"] and errs == []


def test_grok_label_from_the_answer_itself_is_not_trusted():
    from src.extraction.enrich_groups import _label_grok_source

    e = {"_source": {"type": "grok", "source_label": "primary"}}
    _label_grok_source(e)
    assert e["_source"]["source_label"] == "unsourced"


def test_bibliography_merge_keeps_a_manual_label():
    from src.extraction.bibliography import _merge_bib_records

    manual = {"label": "secondary_cited", "basis": "owner", "method": "manual"}
    a = {"BibliographyID": "01K00000000000000000000B01", "title": "T", "mentions": []}
    b = {
        "BibliographyID": "01K00000000000000000000B02",
        "title": "T",
        "mentions": [],
        "source_label": manual,
    }
    assert _merge_bib_records([a, b])["source_label"] == manual
