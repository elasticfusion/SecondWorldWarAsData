"""E3: an outage is never recorded as an answer (exact_download, document_link, fetch_provenance)."""

from unittest import mock

import pytest

from src.enrichment import document_link as dl
from src.enrichment import exact_download as ed
from src.utils import fetch_provenance as fp
from src.utils import url_hygiene as uh
from src.utils.observe import reset_counted_warnings


@pytest.fixture(autouse=True)
def _reset():
    reset_counted_warnings()
    dl.reset_budget()
    yield
    reset_counted_warnings()
    dl.reset_budget()


# ---- exact_download ----


def _resolve(monkeypatch, ips, verdict):
    monkeypatch.setattr(uh, "resolve_host", lambda host: (ips, verdict))


def test_dns_failure_is_unavailable_not_refused(monkeypatch):
    _resolve(monkeypatch, None, uh.HOST_TRANSIENT)
    with pytest.raises(ed.Unavailable):
        ed._hop("https://archive.org/download/x/x.pdf", "archive_org")


def test_non_public_address_is_refused(monkeypatch):
    _resolve(monkeypatch, None, uh.HOST_BLOCKED)
    with pytest.raises(ed.Refused):
        ed._hop("https://archive.org/download/x/x.pdf", "archive_org")


def test_dns_failure_is_retried_not_recorded_as_error(monkeypatch):
    entry = {"BibliographyID": "B" * 26, "download_status": "skipped"}
    monkeypatch.setattr(
        ed, "download_one", mock.Mock(side_effect=ed.Unavailable("DNS did not answer"))
    )
    with mock.patch("src.utils.service_outage.failed") as failed:
        assert ed._attempt(entry, {}, None, "b") == "unavailable"
    assert failed.called
    assert entry.get("download_status") != "error"
    assert (
        ed._waiting_state(entry) == "waiting"
    )  # held for RETRY_HOURS, then tried again


# ---- document_link ----


def test_archive_metadata_outage_raises_unchecked_and_is_not_cached(monkeypatch):
    monkeypatch.setattr(
        "src.extraction.supplemental_search.fetch_archive_org_metadata",
        lambda ident: None,
    )
    with pytest.raises(dl._Unchecked):
        dl.candidates("https://archive.org/details/abc", "")
    backend = {}
    monkeypatch.setattr(
        "src.utils.search_cache._get_backend",
        lambda: mock.Mock(
            get=backend.get, put=lambda k, v, ttl_days=30: backend.update({k: v})
        ),
    )
    assert dl.find("https://archive.org/details/abc") is None
    assert backend == {}  # no "no document" kept


def test_parse_failure_raises_unchecked_and_warns(monkeypatch):
    monkeypatch.setattr(dl._Links, "feed", mock.Mock(side_effect=RuntimeError("boom")))
    with mock.patch("src.enrichment.document_link.observe_warn_counted") as warn:
        with pytest.raises(dl._Unchecked):
            dl._parsed("<html>")
    assert warn.call_args.args[:2] == ("document_link", "unchecked")
    assert warn.call_args.kwargs["note"]


def test_unchecked_candidate_is_a_counted_warning_not_info():
    with mock.patch(
        "src.enrichment.document_link.check", side_effect=dl._Unchecked("down 503")
    ):
        with mock.patch("src.enrichment.document_link.observe_warn_counted") as warn:
            with pytest.raises(dl._Unchecked):
                dl._checked("https://example.org/a.pdf")
    assert warn.called and "next time" in warn.call_args.kwargs["note"]


# ---- fetch_provenance ----


def test_event_state_tri_state(tmp_path, monkeypatch):
    monkeypatch.setattr(fp, "_table", lambda: None)
    monkeypatch.setattr(fp, "_LOCAL_DIR", tmp_path / "ev")
    fp._LOCAL_SEEN.clear()
    key = ("origin", "https://example.org/a")
    assert fp.event_state("prov", key) == fp.NOT_RECORDED
    assert fp.event_recorded("prov", key) is False


def test_event_state_recorded(monkeypatch):
    table = mock.Mock()
    table.get_item.return_value = {"Item": {"x": 1}}
    monkeypatch.setattr(fp, "_table", lambda: table)
    assert fp.event_state("prov", ("o", "u")) == fp.RECORDED
    assert fp.event_recorded("prov", ("o", "u")) is True
    table.get_item.return_value = {}
    assert fp.event_state("prov", ("o", "u")) == fp.NOT_RECORDED


def test_event_state_unknown_on_error_warns_and_is_not_recorded(monkeypatch):
    table = mock.Mock()
    table.get_item.side_effect = RuntimeError("throttled")
    monkeypatch.setattr(fp, "_table", lambda: table)
    with mock.patch("src.utils.observe.observe_warn_counted") as warn:
        assert fp.event_state("prov", ("o", "u")) == fp.UNKNOWN
    assert warn.call_args.args[:2] == ("fetch_provenance", "event_state_unknown")
    assert "retried next run" in warn.call_args.kwargs["note"]
    assert fp.event_recorded("prov", ("o", "u")) is False
