"""Group XE: image place conflict alert, stable award error file name, review_reject constants,
quarantined record is not counted as uploaded."""

import json
from unittest import mock


from src.enrichment import award_source_pages as asp
from src.extraction import image_place_link as ipl
from src.ingestion import review_reject as rr


def _setup(tmp_path, first_id):
    out = tmp_path / "out"
    (out / "images").mkdir(parents=True)
    imf = out / "images" / "img1.json"
    imf.write_text(
        json.dumps(
            {
                "url": "http://x/1.jpg",
                "contentLocation": {"PlaceID": first_id, "name": "A"},
            }
        )
    )
    return out, imf


def _place(tmp_path, pid, name):
    p = tmp_path / f"{name}.json"
    p.write_text(json.dumps({"PlaceID": pid}))
    return p


def test_second_different_place_is_kept_out_and_alerted(tmp_path):
    out, imf = _setup(tmp_path, "01AAA")
    with (
        mock.patch.object(ipl, "_find_image_record_by_url", return_value=imf),
        mock.patch.object(ipl, "observe_warn_counted") as w,
    ):
        ok = ipl._set_image_content_location(
            out, "http://x/1.jpg", _place(tmp_path, "01BBB", "b"), "B"
        )
    assert ok is False
    assert json.loads(imf.read_text())["contentLocation"]["PlaceID"] == "01AAA"
    kw = w.call_args.kwargs
    assert kw["kept"] == "01AAA" and kw["ignored"] == "01BBB" and kw["note"]


def test_same_place_again_is_silent(tmp_path):
    out, imf = _setup(tmp_path, "01AAA")
    with (
        mock.patch.object(ipl, "_find_image_record_by_url", return_value=imf),
        mock.patch.object(ipl, "observe_warn_counted") as w,
    ):
        assert (
            ipl._set_image_content_location(
                out, "u", _place(tmp_path, "01AAA", "a"), "A"
            )
            is False
        )
    w.assert_not_called()


def test_error_file_name_ignores_error_text_details():
    a = [
        {
            "source": "NARA",
            "outcome": "error",
            "error": "HTTP 503 at 12:01:05 after 3.2s",
        }
    ]
    b = [
        {
            "source": "NARA",
            "outcome": "error",
            "error": "HTTP 503 at 14:44:59 after 9.9s",
        }
    ]
    c = [{"source": "Other", "outcome": "error", "error": "HTTP 503"}]
    pa, _ = asp._build_sourcing_error_record("P", "n", "Silver Star", a)
    pb, _ = asp._build_sourcing_error_record("P", "n", "Silver Star", b)
    pc, _ = asp._build_sourcing_error_record("P", "n", "Silver Star", c)
    assert pa == pb != pc


def test_category_constants_and_clear_metadata_marker_name():
    assert (rr.QUARANTINE_CATEGORY, rr.RECORD_QUARANTINE_CATEGORY) == (
        "phase3-validation",
        "phase3-records",
    )
    s3 = mock.Mock()
    rr.clear_metadata_gap(s3, "b", "My Book")
    assert (
        s3.head_object.call_args.kwargs["Key"] == "needs-review/metadata/My_Book.json"
    )
    assert (
        s3.delete_object.call_args.kwargs["Key"] == "needs-review/metadata/My_Book.json"
    )


def test_ecs_uses_review_reject_constants():
    import ecs_entrypoint as ee

    assert ee.QUARANTINE_CATEGORY is rr.QUARANTINE_CATEGORY
    assert ee.RECORD_QUARANTINE_CATEGORY is rr.RECORD_QUARANTINE_CATEGORY


def test_quarantined_record_is_not_reported_uploaded(tmp_path, monkeypatch):
    import ecs_entrypoint as ee
    from src.utils import shared_record_upload as sru

    f = tmp_path / "p.json"
    f.write_text("{}")
    monkeypatch.setenv("CACHE_TABLE", "t")
    monkeypatch.setattr(sru, "is_shared_record", lambda k: True)
    monkeypatch.setattr(ee, "_cache_table", lambda: object())
    monkeypatch.setattr(ee, "_is_unchanged_download", lambda k, p: False)
    monkeypatch.setattr(ee, "_base_root", lambda: tmp_path)
    monkeypatch.setattr(sru, "upload_record", lambda *a, **k: "quarantined")
    with mock.patch.object(ee, "observe_warn_counted") as w:
        assert (
            ee._upload_file(
                mock.Mock(), f, "output/people/p.json", "output/people/p.json"
            )
            is False
        )
    assert w.call_args.args[:2] == ("sync", "record_quarantined")
    monkeypatch.setattr(sru, "upload_record", lambda *a, **k: "merged")
    assert (
        ee._upload_file(mock.Mock(), f, "output/people/p.json", "output/people/p.json")
        is True
    )
