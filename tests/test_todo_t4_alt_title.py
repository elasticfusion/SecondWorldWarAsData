"""TODO 4868: alt_title expansion runs from ``enrich_bibliography`` (per-record Grok call,
idempotent), ``set_alt_title`` writes BOTH copies, and the write guard blocks a mismatch.
"""

import json
from pathlib import Path

import pytest

from src.extraction import supplemental_advanced as sa
from src.utils.entity_records import set_alt_title

VERBATIM = "See Ltr, Craig to OCMH, 20 Apr 56."
EXPANDED = "Letter, Craig to Office of the Chief of Military History, 20 April 1956"


class _Grok:
    def __init__(self):
        self.calls = 0

    def chat_completion(self, **k):
        self.calls += 1
        return f'"{EXPANDED}"'  # quoted: the quotes are stripped


def _bib():
    return {
        "alt_title": None,
        "citation": {"title": "Unknown", "alt_title": None, "verbatim": VERBATIM},
    }


@pytest.fixture
def only_alt_title(monkeypatch):
    for name in ("_enrich_isbn", "_enrich_copyright"):
        monkeypatch.setattr(sa, name, lambda *a, **k: False)
    monkeypatch.setattr(sa, "_enrich_archive_url", lambda *a, **k: False)


# --- set_alt_title: both copies -------------------------------------------------------------


def test_set_alt_title_writes_both_copies():
    rec = {"citation": {"title": "T", "alt_title": "old"}, "alt_title": "old"}
    set_alt_title(rec, "New title")
    assert rec["alt_title"] == "New title" == rec["citation"]["alt_title"]


def test_set_alt_title_creates_a_missing_citation_and_accepts_none():
    rec = {}
    set_alt_title(rec, "X")
    assert rec == {"alt_title": "X", "citation": {"alt_title": "X"}}
    set_alt_title(rec, None)
    assert rec["alt_title"] is None and rec["citation"]["alt_title"] is None


def test_set_alt_title_replaces_a_non_object_citation():
    rec = {"citation": "garbage"}
    set_alt_title(rec, "X")
    assert rec["citation"] == {"alt_title": "X"}


# --- the write guard blocks a mismatch ------------------------------------------------------


def test_guard_blocks_a_drifted_alt_title_and_allows_matching(tmp_path):
    from src.utils.file_lock import _bibliography_alt_title_ok

    f = tmp_path / "bib_x.json"
    drift = {"alt_title": "A", "citation": {"alt_title": "B"}}
    assert _bibliography_alt_title_ok(drift, "bibliography", f, "new", False) is False
    same = {"alt_title": "A", "citation": {"alt_title": "A"}}
    assert _bibliography_alt_title_ok(same, "bibliography", f, "new", False) is True
    # only bibliography records are held to it
    assert _bibliography_alt_title_ok(drift, "people", f, "new", False) is True


# --- _enrich_alt_title -----------------------------------------------------------------------


def test_enrich_alt_title_sets_both_copies_from_the_verbatim_reference():
    data = _bib()
    g = _Grok()
    assert sa._enrich_alt_title(data, data["citation"], {}, g) is True
    assert data["alt_title"] == EXPANDED == data["citation"]["alt_title"]
    assert g.calls == 1


def test_enrich_alt_title_is_idempotent_and_needs_a_client_and_a_verbatim():
    data = _bib()
    g = _Grok()
    sa._enrich_alt_title(data, data["citation"], {}, g)
    assert sa._enrich_alt_title(data, data["citation"], {}, g) is False
    assert g.calls == 1  # already expanded: no second paid call
    assert sa._enrich_alt_title(_bib(), {"verbatim": VERBATIM}, {}, None) is False
    empty = {"alt_title": None, "citation": {"alt_title": None}}
    assert sa._enrich_alt_title(empty, empty["citation"], {}, g) is False
    assert g.calls == 1


# --- wired into enrich_bibliography ----------------------------------------------------------


def test_enrich_bibliography_runs_the_expansion_per_record_and_saves_both_copies(
    tmp_path, monkeypatch, only_alt_title
):
    saved = {}

    def _save(bib_file, data, n, entity="", before=None):
        saved[Path(bib_file).name] = json.loads(json.dumps(data))
        return True

    monkeypatch.setattr(sa, "_save_enriched_data", _save)
    for i in range(2):
        (tmp_path / f"bib_{i}.json").write_text(json.dumps(_bib()))
    (tmp_path / "index.json").write_text("{}")
    g = _Grok()

    assert sa.enrich_bibliography(tmp_path, {}, g) == 2
    assert g.calls == 2  # one direct Grok call per record
    for rec in saved.values():
        assert rec["alt_title"] == EXPANDED == rec["citation"]["alt_title"]


def test_enrich_bibliography_second_run_makes_no_grok_call(tmp_path, only_alt_title):
    """The real write path (schema guard included): the file now holds both copies, so the
    next run neither changes nor re-asks."""
    f = tmp_path / "bib_a.json"
    f.write_text(json.dumps(_bib()))
    g = _Grok()
    assert sa.enrich_bibliography(tmp_path, {}, g) == 1
    stored = json.loads(f.read_text())
    assert stored["alt_title"] == EXPANDED == stored["citation"]["alt_title"]
    assert sa.enrich_bibliography(tmp_path, {}, g) == 0
    assert g.calls == 1
