"""Round lo, group D: shared map download, atomic image write, tri-state figure read."""

from unittest import mock

import pytest
from botocore.exceptions import ClientError

from src.extraction import images as im
from src.extraction import maps
from src.ingestion import book_figures as B
from src.utils.search_cache import TRANSIENT

KEY = "contentrepository/Book/_figures/files/p0001-0.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _err(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "GetObject")


@pytest.fixture
def s3_only(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTENT_SYNC_ROOT", str(tmp_path))
    monkeypatch.setenv("S3_BUCKET", "bkt")


def _read(err):
    client = mock.Mock()
    client.get_object.side_effect = err
    with mock.patch("boto3.client", return_value=client):
        return B.read_figure_tri_state(KEY)


def test_maps_has_no_duplicate_downloader():
    assert not hasattr(maps, "_download_map_image")


def test_missing_key_is_none_not_transient(s3_only):
    assert _read(_err("NoSuchKey")) == (None, None)


def test_s3_outage_is_transient(s3_only):
    assert _read(_err("SlowDown")) == (TRANSIENT, None)
    assert _read(_err("AccessDenied")) == (TRANSIENT, None)


def test_legacy_read_figure_still_none_pair_on_outage(s3_only):
    client = mock.Mock()
    client.get_object.side_effect = _err("SlowDown")
    with mock.patch("boto3.client", return_value=client):
        assert B.read_figure(KEY) == (None, None)


def test_book_figure_transient_reason_is_deferred_not_unreadable():
    with mock.patch.object(B, "read_figure_tri_state", return_value=(TRANSIENT, None)):
        assert im._book_figure(KEY) == (None, None, "figure_deferred")
    assert "figure_deferred" in im.TRANSIENT_FETCH_REASONS


def test_book_figure_missing_stays_unreadable():
    with mock.patch.object(B, "read_figure_tri_state", return_value=(None, None)):
        assert im._book_figure(KEY) == (None, None, "figure_unreadable")


def test_download_image_raises_only_when_asked(tmp_path):
    with mock.patch.object(
        im,
        "fetch_image_bytes_with_reason",
        return_value=(None, None, "figure_deferred"),
    ):
        assert im._download_image(KEY, "I1", tmp_path) == (None,) * 5
        with pytest.raises(im.FigureDeferred):
            im._download_image(KEY, "I1", tmp_path, defer_transient=True)


def test_download_image_writes_atomically(tmp_path):
    with (
        mock.patch.object(
            im, "fetch_image_bytes_with_reason", return_value=(PNG, "png", "ok")
        ),
        mock.patch.object(im, "atomic_write_bytes") as w,
    ):
        im._download_image("http://x/a.png", "I1", tmp_path)
    w.assert_called_once_with(tmp_path / "I1.png", PNG)


def test_deferred_figure_leaves_image_unrecorded_and_alerts(tmp_path):
    existing: set = set()
    index: dict = {}
    img = {"url": KEY, "alt_text": "a photo"}
    with (
        mock.patch.object(
            im, "_process_single_image", side_effect=im.FigureDeferred(KEY)
        ),
        mock.patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        out = im._extract_one_image(
            img,
            None,
            "Book",
            tmp_path,
            tmp_path,
            True,
            tmp_path,
            None,
            tmp_path,
            index,
            existing,
        )
    assert out == (0, 0, 0)
    assert index == {} and existing == set()
    assert not list(tmp_path.glob("*.json"))
    assert warn.call_args.args[:2] == ("images", "figure_deferred")
    assert warn.call_args.kwargs["note"]
