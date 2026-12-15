"""OR group D: a gated NARA record says how to release it; LinkFlagged is terminal."""

from unittest import mock

import pytest

from src.enrichment import exact_download as ed
from src.utils.link_safety import LinkFlagged

BIB = "01HX7YZABCDEFGHJKMNPQRSTVW"


def _entry(source="nara_catalog"):
    return {
        "BibliographyID": BIB,
        "citation": {"title": "T", "author": "A"},
        "search_status": "resolved",
        "source_metadata": {"findings": [{"url": "https://catalog.archives.gov/id/1",
            "source": source, "verified_by": "exact_match", "naId": "1"}]},
    }  # fmt: skip


def test_gated_without_approval_item_warns_with_how_to_release():
    entry = _entry()
    finding = entry["source_metadata"]["findings"][0]
    with (
        mock.patch.object(ed, "observe_warn_counted") as warn,
        mock.patch.object(ed, "observe") as ok,
    ):
        ed._gate(entry, finding, {"pages": 99}, None, "Name", "pdf")
    assert entry["download_status"] == "gated"
    ok.assert_not_called()
    kw = warn.call_args.kwargs
    assert warn.call_args.args == ("exact_download", "gated_no_approval")
    assert "intake_key" in kw["note"] and "NARA_MAX_SCANS" in kw["note"]
    assert kw["key"] == ("nara_catalog", "too_many")


def test_gated_with_approval_item_keeps_ok_line():
    entry = _entry("archive_org")
    finding = entry["source_metadata"]["findings"][0]
    meta = {"stored_key": "source/exact/x", "intake_key": f"{ed.INTAKE_PREFIX}N.pdf",
            "url": "https://archive.org/download/x/x.pdf"}  # fmt: skip
    with (
        mock.patch.object(ed, "observe_warn_counted") as warn,
        mock.patch.object(ed, "observe") as ok,
        mock.patch("src.utils.find_queue.entity_origin", return_value={"a": 1}),
        mock.patch("src.utils.find_queue.enqueue_find") as enq,
    ):
        ed._gate(entry, finding, {"pages": 99}, meta, "Name", "pdf")
    warn.assert_not_called()
    ok.assert_called_once()
    enq.assert_called_once()


def test_link_flagged_is_refused_not_unavailable(tmp_path):
    with mock.patch.object(ed, "_hop", side_effect=LinkFlagged("bad")):
        with pytest.raises(ed.Refused):
            ed.fetch(
                "https://archive.org/download/x/x.pdf", "archive_org", tmp_path / "f"
            )


def test_other_hop_error_stays_unavailable(tmp_path):
    with mock.patch.object(ed, "_hop", side_effect=ConnectionError("down")):
        with pytest.raises(ed.Unavailable):
            ed.fetch(
                "https://archive.org/download/x/x.pdf", "archive_org", tmp_path / "f"
            )


def test_link_flagged_record_ends_as_error_and_is_not_retried():
    entry = _entry("archive_org")
    with mock.patch.object(ed, "download_one", side_effect=ed.Refused("link flagged")):
        assert ed._attempt(entry, {}, None, "b") == "refused"
    assert entry["download_status"] == "error"
    assert ed._waiting_state(entry) == "skipped"
