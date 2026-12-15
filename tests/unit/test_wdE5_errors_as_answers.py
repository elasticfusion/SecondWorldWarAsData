"""E5: an S3 / sanitizer / manifest failure is never recorded as an answer (missing figure,
page too complex, no manifest yet)."""

from __future__ import annotations

from unittest import mock

import pytest
from botocore.exceptions import ClientError

from src.ingestion import book_figures as B
from src.utils import find_pages, html_safety, open_blocklists as ob

KEY = "contentrepository/Book/_figures/files/p0001-0.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "GetObject")


@pytest.fixture
def s3_only(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTENT_SYNC_ROOT", str(tmp_path))
    monkeypatch.setenv("S3_BUCKET", "bkt")


def _read_with(err):
    client = mock.Mock()
    client.get_object.side_effect = err
    with (
        mock.patch("boto3.client", return_value=client),
        mock.patch.object(B, "observe_warn_counted") as warn,
        mock.patch("src.utils.service_outage.failed") as outage,
    ):
        return B.read_figure(KEY), warn, outage


def test_access_denied_is_a_deferred_outage_not_missing(s3_only):
    res, warn, outage = _read_with(_client_error("AccessDenied"))
    assert res == (None, None)
    events = [c.args[1] for c in warn.call_args_list]
    assert events == ["read_deferred"]
    assert warn.call_args.kwargs["err"] == "ClientError"
    outage.assert_called_once_with("s3", "read_figure", "ClientError")


def test_throttling_is_a_deferred_outage(s3_only):
    _res, warn, outage = _read_with(_client_error("SlowDown"))
    assert [c.args[1] for c in warn.call_args_list] == ["read_deferred"]
    assert outage.called


def test_a_missing_key_is_missing(s3_only):
    res, warn, outage = _read_with(_client_error("NoSuchKey"))
    assert res == (None, None)
    assert [c.args[1] for c in warn.call_args_list] == ["read_failed"]
    assert warn.call_args.kwargs["reason"] == "missing"
    outage.assert_not_called()


# --- html_safety / find_pages ------------------------------------------------------------------
def test_a_failing_sanitizer_child_raises_sanitizer_failed_and_says_it_once(
    monkeypatch,
):
    html_safety.reset_state()
    proc = mock.Mock(
        returncode=html_safety.NOT_RUNNABLE_EXIT,
        stderr="ModuleNotFoundError: nh3",
        stdout="",
    )
    with (
        mock.patch.object(html_safety.subprocess, "run", return_value=proc),
        mock.patch("src.utils.observe.observe_error") as err,
    ):
        for _ in range(3):
            with pytest.raises(html_safety.SanitizerFailed):
                html_safety.strip_active_content("<p>x</p>")
    assert err.call_count == 1
    assert "nh3" in err.call_args.kwargs["note"]
    assert not issubclass(html_safety.SanitizerFailed, html_safety.PageTooComplex)


def test_find_pages_treats_a_sanitizer_failure_as_an_outage_not_too_complex():
    with (
        mock.patch.object(
            html_safety,
            "strip_active_content",
            side_effect=html_safety.SanitizerFailed("x"),
        ),
        mock.patch("src.utils.service_outage.failed") as outage,
        mock.patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        assert find_pages.clean("https://e.org/", "<p>x</p>") is None
    outage.assert_called_once_with("html_sanitizer", "strip", "SanitizerFailed")
    assert not [c for c in warn.call_args_list if c.args[1] == "page_too_complex"]


def test_find_pages_still_says_too_complex_for_a_complex_page():
    with (
        mock.patch.object(
            html_safety,
            "strip_active_content",
            side_effect=html_safety.PageTooComplex("big"),
        ),
        mock.patch("src.utils.service_outage.failed") as outage,
        mock.patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        assert find_pages.clean("https://e.org/", "<p>x</p>") is None
    outage.assert_not_called()
    assert warn.call_args.args[1] == "page_too_complex"


# --- open_blocklists ---------------------------------------------------------------------------
def test_manifest_none_only_when_not_found():
    store = mock.Mock()
    store.read_json.side_effect = FileNotFoundError()
    assert ob._manifest(store) is None
    store.read_json.side_effect = _client_error("NoSuchKey")
    assert ob._manifest(store) is None
    store.read_json.side_effect = None
    store.read_json.return_value = {"sources": {}}
    assert ob._manifest(store) == {"sources": {}}


@pytest.mark.parametrize(
    "err",
    [_client_error("AccessDenied"), _client_error("SlowDown"), ValueError("bad json")],
)
def test_manifest_other_errors_raise(err):
    store = mock.Mock()
    store.read_json.side_effect = err
    with pytest.raises(type(err)):
        ob._manifest(store)


def test_refresh_aborts_and_keeps_the_list_on_a_manifest_error():
    store = mock.Mock()
    store.read_json.side_effect = _client_error("AccessDenied")
    with (
        mock.patch.object(ob, "_store", return_value=store),
        mock.patch.object(ob, "_download_all") as dl,
        mock.patch.object(ob, "observe_error") as err,
    ):
        assert ob.refresh(force=True) == 0
    dl.assert_not_called()
    store.write_json.assert_not_called()
    assert err.call_args.args[:2] == ("open_blocklists", "refresh_failed")
