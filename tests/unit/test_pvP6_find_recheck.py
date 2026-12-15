"""find_recheck provenance: a kept page that is missing/altered is never replaced by the live page
as baseline (flagged for review, alerted); only a find that kept no page gets a baseline; a corrupt
re-check record is alerted."""

import json
import logging

import pytest

from src.enrichment import find_recheck as fr
from src.utils import find_pages
from src.utils.observe import reset_counted_warnings

NOW = 2_000_000_000.0
LATER = NOW + 180 * 86400
HTML = "<html><body><p>The 3rd Armored at Mons.</p></body></html>"


def _event(**params):
    return {
        "fetch_event_id": "01HFETCHEVENT",
        "endpoint": "https://example.org/x",
        "provider": "openserp-find",
        "request_params": params,
    }


@pytest.fixture(autouse=True)
def _saved(monkeypatch):
    reset_counted_warnings()
    saved = {}
    monkeypatch.setattr(fr, "_save", lambda fid, rec: saved.__setitem__(fid, rec))
    return saved


def test_missing_kept_page_is_flagged_not_baselined(monkeypatch, _saved, caplog):
    def gone(params):
        raise find_pages.PageUnusable("the page could not be read (KeyError)")

    monkeypatch.setattr(find_pages, "load", gone)
    event = _event(page_kept=True, page_sha256="sha256:" + "a" * 64)
    with caplog.at_level(logging.WARNING):
        out = fr._compare(event, None, HTML, NOW, LATER)
    rec = _saved["01HFETCHEVENT"]
    assert out == fr.PAGE_UNUSABLE
    assert rec["needs_review"] == "kept_page_unusable"
    assert rec["status"] != fr.BASELINE
    assert not rec["text_sha256"]  # the live page is not the baseline
    assert rec["live_text_sha256"].startswith("sha256:")
    assert rec["next_check_at"] == LATER
    assert "find_recheck.kept_page_unusable" in caplog.text
    assert "01HFETCHEVENT" in caplog.text


def test_old_baseline_is_kept_when_flagged(monkeypatch, _saved):
    state = {
        "status": fr.UNCHANGED,
        "text_sha256": "sha256:old",
        "text_sha_algo": "content-v1",
        "history": [],
    }
    monkeypatch.setattr(
        find_pages,
        "load",
        lambda p: (_ for _ in ()).throw(find_pages.PageUnusable("x")),
    )
    # a recorded baseline wins: the kept page is not consulted, the comparison goes on
    out = fr._compare(_event(page_kept=True, page_sha256="s"), state, HTML, NOW, LATER)
    assert out == fr.CHANGED or out == fr.FAILED  # compared with the old baseline
    assert out != fr.BASELINE


def test_kept_page_with_no_state_baseline_never_replaced(monkeypatch, _saved):
    monkeypatch.setattr(find_pages, "load", lambda p: None)
    out = fr._compare(_event(page_kept=True), None, HTML, NOW, LATER)
    assert out == fr.PAGE_UNUSABLE


def test_no_kept_page_gets_the_live_baseline(monkeypatch, _saved):
    monkeypatch.setattr(find_pages, "load", lambda p: None)
    out = fr._compare(_event(page_kept=False), None, HTML, NOW, LATER)
    assert out == fr.BASELINE
    assert _saved["01HFETCHEVENT"]["text_sha256"].startswith("sha256:")


def test_summary_warns_on_flagged(monkeypatch, caplog):
    event = _event(page_kept=True, page_sha256="s")
    event.update(review_status="submitted")
    monkeypatch.setattr(fr, "due_finds", lambda e, n, d: [(event, None)])
    monkeypatch.setattr("src.enrichment.fetch_review.load_events", lambda: ([], 0))
    monkeypatch.setattr(fr, "recheck_one", lambda *a: fr.PAGE_UNUSABLE)
    with caplog.at_level(logging.WARNING):
        fr.run({}, now=NOW)
    assert "find_recheck.summary" in caplog.text


@pytest.mark.parametrize("raw", ["{not json", json.dumps([1]), json.dumps({"x": 1})])
def test_corrupt_state_is_alerted(monkeypatch, raw, caplog):
    monkeypatch.setattr("src.utils.search_cache.get_cached", lambda s, k: raw)
    with caplog.at_level(logging.WARNING):
        assert fr.state_for("01HFETCHEVENT") is None
    assert "find_recheck.state_corrupt" in caplog.text


def test_valid_and_missing_state_are_silent(monkeypatch, caplog):
    monkeypatch.setattr(
        "src.utils.search_cache.get_cached", lambda s, k: json.dumps({"status": "dead"})
    )
    with caplog.at_level(logging.WARNING):
        assert fr.state_for("a")["status"] == "dead"
        monkeypatch.setattr("src.utils.search_cache.get_cached", lambda s, k: None)
        assert fr.state_for("a") is None
    assert "state_corrupt" not in caplog.text
