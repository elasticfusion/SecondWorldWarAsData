"""Group F (round OR): intra_corpus failure visibility + source_section batch-mode propagation."""

import json
from unittest.mock import MagicMock

import pytest

from src.extraction import intra_corpus as IC
from src.extraction import source_section as SS
from src.grok_client import BatchModeCollecting


def _capture(monkeypatch, name):
    calls = []
    monkeypatch.setattr(IC, name, lambda *a, **k: calls.append((a, k)))
    return calls


def test_volumes_present_unreadable_record_is_unknown_not_partial(
    tmp_path, monkeypatch
):
    sec = tmp_path / "source_section"
    sec.mkdir()
    (sec / "a.json").write_text(json.dumps({"source": {"book": "USA-E-XChannel"}}))
    (sec / "b.json").write_text("{not json")
    errs = _capture(monkeypatch, "observe_error")
    assert IC._corpus_volumes_present(tmp_path) is None
    assert errs and errs[0][0][:2] == ("intra_corpus", "volumes_scan_failed")
    assert errs[0][1]["note"]


def test_volumes_present_ok_returns_set(tmp_path):
    sec = tmp_path / "source_section"
    sec.mkdir()
    (sec / "a.json").write_text(json.dumps({"source": {"book": "USA-E-XChannel"}}))
    assert IC._corpus_volumes_present(tmp_path) == {"USA-E-XChannel"}


def test_section_resolved_by_slug_when_index_is_keyed_on_title(monkeypatch):
    sid = "01M6SYKS8T0TTYKFFNRYAA1D8C"
    warns = _capture(monkeypatch, "observe_warn_counted")
    out = IC.process_doc_links(
        '<a href="https://www.ibiblio.org/hyperwar/USA/USA-E-Omaha/index.html">x</a>',
        "https://www.ibiblio.org/hyperwar/USA/USA-E-XChannel/index.html",
        "Patton_at_the_Bulge",
        book_to_section={"patton at the bulge": sid},
        quiet=True,
    )
    assert not warns
    assert (
        IC._section_for_book("Patton_at_the_Bulge", {"patton at the bulge": sid}) == sid
    )
    assert out["error"] is False


def test_missing_section_warns_with_note(monkeypatch):
    warns = _capture(monkeypatch, "observe_warn_counted")
    IC.process_doc_links("", "", "Unknown_Book", book_to_section={}, quiet=True)
    assert warns and warns[0][1]["note"] and warns[0][1]["key"] == ("Unknown_Book",)


def test_process_doc_links_error_is_observe_error_with_note(monkeypatch):
    errs = _capture(monkeypatch, "observe_error")
    monkeypatch.setattr(
        "src.extraction.link_assets.extract_link_assets",
        MagicMock(side_effect=RuntimeError("boom")),
    )
    out = IC.process_doc_links("x", "u", "B", book_to_section={}, quiet=True)
    assert out["error"] is True
    assert errs and errs[0][1]["note"]


def test_derive_batch_mode_propagates(monkeypatch):
    monkeypatch.setattr(
        SS, "derive_summary_and_operation", MagicMock(side_effect=BatchModeCollecting())
    )
    with pytest.raises(BatchModeCollecting):
        SS._derive_and_fetch({}, {}, "E", None, None, 0.5)


@pytest.mark.parametrize("target", ["fetch_section_articles"])
def test_article_fetch_batch_mode_propagates(monkeypatch, target):
    monkeypatch.setattr(SS, target, MagicMock(side_effect=BatchModeCollecting()))
    with pytest.raises(BatchModeCollecting):
        SS._fetch_section_extras({}, None, "E")


def test_media_fetch_batch_mode_propagates(monkeypatch):
    monkeypatch.setattr(SS, "fetch_section_articles", lambda r: False)
    monkeypatch.setattr(
        "src.extraction.source_section_media.fetch_section_media",
        MagicMock(side_effect=BatchModeCollecting()),
    )
    with pytest.raises(BatchModeCollecting):
        SS._fetch_section_extras({}, None, "E")


def test_parsed_sibling_read_batch_mode_propagates(tmp_path, monkeypatch):
    ev = tmp_path / "c1-event.json"
    ev.write_text("{}")
    (tmp_path / "c1-parsed.json").write_text("{}")
    monkeypatch.setattr(SS, "_find_section_record_by_event_id", lambda *a, **k: None)
    monkeypatch.setattr("json.loads", MagicMock(side_effect=BatchModeCollecting()))
    with pytest.raises(BatchModeCollecting):
        SS._load_or_build_section_record(ev, tmp_path, "E", {})


def test_volumes_scan_failure_names_the_unreadable_file(tmp_path, monkeypatch):
    sec = tmp_path / "source_section"
    sec.mkdir()
    (sec / "bad.json").write_text("{not json")
    errs = _capture(monkeypatch, "observe_error")
    assert IC._corpus_volumes_present(tmp_path) is None
    kw = errs[0][1]
    assert kw["path"].endswith("bad.json") and "bad.json" in kw["note"]


def test_slug_key_keeps_whole_title_unlike_source_candidate():
    assert IC._slug_key(" Dr. No ") == "dr._no"
