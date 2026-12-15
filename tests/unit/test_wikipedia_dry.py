"""Fix 8 DRY guards: the shared Wikipedia lookup/file loop, the one Wikimedia JSON call and
User-Agent, and the trigger's Phase-0 submit / source-rename check."""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import src.enrichment._wikipedia_common as wc
import src.enrichment.equipment_wikipedia as eq
import src.enrichment.groups_wikipedia as gr
import src.utils.wikimedia_client as WC
from src.utils.search_cache import TRANSIENT

REPO = Path(__file__).resolve().parents[2]


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _page(extract, image=None):
    page = {"title": "T", "extract": extract}
    if image:
        page["original"] = {"source": image}
    return page


TRACKED = "https://upload.wikimedia.org/x/Unit_SSI.svg?utm_source=en.wikipedia.org#frag"


@pytest.fixture(autouse=True)
def _no_registry(monkeypatch):
    monkeypatch.setattr("src.utils.url_registry.should_fetch_content", lambda u: True)
    monkeypatch.setattr(
        "src.utils.url_registry.finalize_searched", lambda *a, **k: None
    )


# --- drift fixes ----------------------------------------------------------------------------------


def test_groups_strip_tracking_params_before_the_licence_lookup(monkeypatch):
    seen = []
    monkeypatch.setattr(gr, "_fetch_license", lambda fn: seen.append(fn) or "CC0")
    extract = "The 1st Infantry Division was a division that fought in World War II."
    res = gr._extract_group_page(_page(extract, TRACKED), "1st Infantry Division")
    assert res is not None
    assert seen == ["Unit_SSI.svg"]  # no ?utm_... / #frag
    assert res["image"] == TRACKED  # the stored image URL is unchanged
    assert res["license"] == "CC0"


def test_equipment_images_are_deduplicated_on_a_rerun():
    result = {"image": "https://x/a.jpg", "license": "CC0"}
    rec = {
        "wikipedia_url": None,
        "images": [{"url": "https://x/a.jpg", "license": "CC0", "source": "wikipedia"}],
    }
    result = {
        **result,
        "wikipedia_url": "https://en.wikipedia.org/wiki/T",
        "extract": "e",
    }
    eq._apply_equipment_wikipedia(rec, result)
    eq._apply_equipment_wikipedia(rec, result)
    assert [i["url"] for i in rec["images"]] == ["https://x/a.jpg"]
    rec2 = {}
    eq._apply_equipment_wikipedia(rec2, result)
    assert rec2["images"][0]["source"] == "wikipedia"


# --- shared lookup --------------------------------------------------------------------------------


def _lookup(monkeypatch, data, accept, title="T"):
    monkeypatch.setattr(WC, "wikimedia_json_or_transient", lambda *a, **k: data)
    return wc.lookup_wikipedia_page(title, subject="equipment", accept_page=accept)


def test_lookup_returns_first_accepted_page_and_skips_missing(monkeypatch):
    data = {"query": {"pages": {"-1": {"missing": ""}, "5": {"title": "T"}}}}
    got = _lookup(monkeypatch, data, lambda page, title: {"title": page["title"]})
    assert got == {"title": "T"}
    # a different article URL: the first accepted result is kept per article, not per test
    assert _lookup(monkeypatch, data, lambda page, title: None, title="U") is None


@pytest.mark.parametrize("answer", [TRANSIENT, None])
def test_lookup_not_a_genuine_miss_when_unreachable_or_unusable(monkeypatch, answer):
    assert _lookup(monkeypatch, answer, lambda p, t: {"x": 1}) is TRANSIENT


def test_lookup_error_is_observed_and_transient(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: calls.append((a, k))
    )

    def boom(page, title):
        raise KeyError("x")

    data = {"query": {"pages": {"5": {"title": "T"}}}}
    assert _lookup(monkeypatch, data, boom) is TRANSIENT
    ((args, kwargs),) = calls
    assert args[:2] == ("wikipedia", "lookup_failed")
    assert kwargs["note"]


def test_url_registry_errors_are_observed_not_swallowed(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: calls.append(a[:2])
    )

    def boom(*a, **k):
        raise RuntimeError("registry down")

    monkeypatch.setattr("src.utils.url_registry.should_fetch_content", boom)
    monkeypatch.setattr("src.utils.url_registry.finalize_searched", boom)
    data = {"query": {"pages": {"5": {"title": "T"}}}}
    got = _lookup(monkeypatch, data, lambda p, t: wc.page_result(p, t, lambda f: None))
    assert got
    assert (
        "wikipedia",
        "url_registry_failed",
    ) not in calls  # lookup no longer reads it
    assert wc.record_article_searched(got) is False  # finalize_searched raised
    assert calls.count(("wikipedia", "url_registry_failed")) == 1


def test_enrich_files_runs_each_file_and_sleeps_after_lookups(tmp_path, monkeypatch):
    for n in ("a", "b", "index", "c"):
        (tmp_path / f"{n}.json").write_text("{}")
    slept = []
    monkeypatch.setattr(wc.time, "sleep", slept.append)
    seen = []

    def one(f):
        seen.append(f.stem)
        return (f.stem != "c", f.stem == "a")

    assert wc.enrich_files(tmp_path, one, label="X") == 1
    assert seen == ["a", "b", "c"] and slept == [1, 1]
    assert (
        wc.enrich_files(tmp_path, lambda f: (False, True), label="X", max_items=2) == 2
    )


def test_enrich_file_skips_checked_and_does_not_stamp_a_transient(
    tmp_path, monkeypatch
):
    f = tmp_path / "e.json"
    f.write_text(json.dumps({"common_name": "Panther"}))
    calls = {}
    monkeypatch.setattr(
        "src.enrichment.enrich_write.update_enriched",
        lambda *a, **k: calls.setdefault("stamped", True),
    )
    monkeypatch.setattr(eq, "_lookup_equipment", lambda t: TRANSIENT)
    monkeypatch.setattr("src.utils.search_cache.get_cached", lambda *a: None)
    assert eq._enrich_one_equipment_file(f) == (True, False)
    assert "stamped" not in calls
    f.write_text(json.dumps({"common_name": "Panther", "wikipedia_checked_at": "x"}))
    assert eq._enrich_one_equipment_file(f) == (False, False)


# --- the Wikimedia User-Agent and JSON call -------------------------------------------------------


def test_user_agent_is_descriptive_and_sent(monkeypatch):
    ua = WC.USER_AGENT
    assert "Mozilla" not in ua and "SecondWorldWarAsData" in ua and "http" in ua
    got = {}

    def fake_get(provider, endpoint, **kw):
        got.update(kw)
        return _Resp({"query": {}})

    monkeypatch.setattr(WC, "wikimedia_get", fake_get)
    assert WC.wikimedia_json("wikipedia", "https://en.wikipedia.org/w/api.php", {}, "s")
    assert got["headers"]["User-Agent"] == ua
    assert wc.WIKI_HEADERS["User-Agent"] == ua


def test_no_browser_user_agent_in_the_wikimedia_modules():
    for rel in (
        "src/enrichment/_wikipedia_common.py",
        "src/enrichment/equipment_wikipedia.py",
        "src/enrichment/groups_wikipedia.py",
        "src/enrichment/equipment_images.py",
        "src/extraction/enrich_places.py",
        "src/extraction/enrich_biographies.py",
        "src/extraction/equipment_identity.py",
        "src/extraction/source_section_articles.py",
        "src/extraction/source_section_media.py",
    ):
        text = (REPO / rel).read_text()
        assert not re.search(r"Mozilla/5\.0|Chrome/\d", text), rel


@pytest.mark.parametrize(
    "resp,expected",
    [
        (TRANSIENT, None),
        (_Resp(ValueError("bad")), None),
        (_Resp(["list"]), None),
        (_Resp({"query": {}}), {"query": {}}),
    ],
)
def test_wikimedia_json_contract(monkeypatch, resp, expected):
    monkeypatch.setattr(WC, "wikimedia_get", lambda *a, **k: resp)
    assert WC.wikimedia_json("wikipedia", "https://x/api.php", {}, "s") == expected


def test_wikimedia_json_non_200_is_a_miss_and_or_transient_keeps_the_sentinel(
    monkeypatch,
):
    bad = _Resp({"query": {}})
    bad.status_code = 404
    monkeypatch.setattr(WC, "wikimedia_get", lambda *a, **k: bad)
    assert WC.wikimedia_json_or_transient("wikipedia", "https://x", {}, "s") is None
    monkeypatch.setattr(WC, "wikimedia_get", lambda *a, **k: TRANSIENT)
    assert (
        WC.wikimedia_json_or_transient("wikipedia", "https://x", {}, "s") is TRANSIENT
    )


def test_wikimedia_json_error_body_is_observed(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: calls.append((a, k))
    )
    monkeypatch.setattr(
        WC, "wikimedia_get", lambda *a, **k: _Resp({"error": {"code": "maxlag"}})
    )
    assert WC.wikimedia_json("wikipedia", "https://x", {}, "s") is None
    ((args, kwargs),) = calls
    assert args == ("wikimedia", "error_body") and kwargs["code"] == "maxlag"
    assert kwargs["note"]


# --- trigger: _submit_phase0 and _source_renamed --------------------------------------------------


@pytest.fixture
def th(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    import lambda_handlers.trigger_handler as th

    return th


def test_submit_phase0_launches_the_task_with_the_key_env(th, monkeypatch):
    monkeypatch.setattr(th, "_source_renamed", lambda key, slug: False)
    with patch.object(th, "_run_task") as run:
        th._submit_phase0(
            "contentrepository/books/Patton at the Bulge.epub",
            "td",
            "content-uploaded-convert",
            "CONVERT_KEY",
        )
    args, kwargs = run.call_args
    assert args == ("td", "content-uploaded-convert")
    assert kwargs["book_name"] == "Patton_at_the_Bulge"
    assert kwargs["extra_env"] == [
        {
            "name": "CONVERT_KEY",
            "value": "contentrepository/books/Patton at the Bulge.epub",
        }
    ]


@pytest.mark.parametrize("blocker", ["_unnamed_upload", "_source_renamed"])
def test_submit_phase0_launches_nothing_for_a_rejected_upload(th, blocker):
    with (
        patch.object(th, "_unnamed_upload", return_value=blocker == "_unnamed_upload"),
        patch.object(th, "_source_renamed", return_value=blocker == "_source_renamed"),
        patch.object(th, "_run_task") as run,
    ):
        th._submit_phase0("contentrepository/A/A.mp4", "td", "src", "VIDEO_KEY")
    run.assert_not_called()


def test_source_renamed_fails_closed_when_the_check_cannot_run(th):
    """The owner rule (a slug is immutable): an upload whose rename check could not run is NOT
    processed; it is recorded in needs-review with how to retry."""
    s3 = MagicMock()
    s3.head_object.side_effect = RuntimeError("s3 down")
    with (
        patch.object(th, "get_s3", return_value=s3),
        patch("src.ingestion.review_reject.reject_to_review") as rej,
    ):
        assert th._source_renamed("contentrepository/A/A.pdf", "A") is True
    assert rej.call_args.kwargs["category"] == "source-check-failed"
    assert "re-upload s3://" in rej.call_args.kwargs["alert_message"]


def test_an_upload_that_is_gone_is_not_parked(th):
    from botocore.exceptions import ClientError

    s3 = MagicMock()
    s3.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    with (
        patch.object(th, "get_s3", return_value=s3),
        patch("src.ingestion.review_reject.reject_to_review") as rej,
    ):
        assert th._source_renamed("contentrepository/A/A.pdf", "A") is True
    rej.assert_not_called()


def test_a_binding_error_fails_closed_too(th):
    s3 = MagicMock()
    s3.head_object.return_value = {"ContentLength": 10}
    with (
        patch.object(th, "get_s3", return_value=s3),
        patch.object(th, "_title_checksum", return_value="sha256:x"),
        patch.object(th.dynamo, "put_item", side_effect=RuntimeError("ddb down")),
        patch("src.ingestion.review_reject.reject_to_review") as rej,
    ):
        assert th._source_renamed("contentrepository/A/A.pdf", "A") is True
    assert rej.call_args.kwargs["category"] == "source-check-failed"


def test_source_renamed_reject_failure_is_observed_and_still_blocks(th):
    s3 = MagicMock()
    s3.head_object.return_value = {"ContentLength": 3}
    with (
        patch.object(th, "get_s3", return_value=s3),
        patch.object(th, "_title_checksum", return_value="sha256:z"),
        patch.object(th, "_bind_source", return_value="Other"),
        patch("src.ingestion.review_reject.reject_to_review", side_effect=OSError("x")),
        patch.object(th, "observe_error") as err,
    ):
        assert th._source_renamed("contentrepository/A/A.pdf", "A") is True
    assert err.call_args.args[:2] == ("intake", "reject_to_review_failed")


# --- the shared month table / record types --------------------------------------------------------


def test_one_month_table_and_one_archive_type_list():
    from src.extraction import copyright_calculator as cc
    from src.extraction import equipment_identity as ei
    from src.extraction import map_feature_links as mfl
    from src.utils.month_names import MONTHS

    assert ei.MONTHS is MONTHS and mfl.MONTHS is MONTHS and MONTHS["december"] == 12
    assert cc.ARCHIVE_TYPES <= cc.RECORD_TYPES and "interview" in cc.RECORD_TYPES


# --- fix 8 review: error codes and the contact ---------------------------------------------------


@pytest.mark.parametrize(
    "code", ["maxlag", "ratelimited", "readonly", "internal_api_error_DBQueryError"]
)
def test_a_transient_mediawiki_error_code_alerts_and_is_transient(monkeypatch, code):
    calls = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: calls.append((a, k))
    )
    monkeypatch.setattr(
        WC, "wikimedia_get", lambda *a, **k: _Resp({"error": {"code": code}})
    )
    assert (
        WC.wikimedia_json_or_transient("wikipedia", "https://x", {}, "s") is TRANSIENT
    )
    assert WC.wikimedia_json("wikipedia", "https://x", {}, "s") is None
    assert calls and calls[0][0] == ("wikimedia", "error_body")


@pytest.mark.parametrize("code", ["missingtitle", "invalidtitle", "nosuchpage", None])
def test_any_other_mediawiki_error_code_is_a_quiet_miss(monkeypatch, code):
    calls = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: calls.append((a, k))
    )
    monkeypatch.setattr(
        WC, "wikimedia_get", lambda *a, **k: _Resp({"error": {"code": code}})
    )
    assert WC.wikimedia_json_or_transient("wikipedia", "https://x", {}, "s") is None
    assert not calls


def test_user_agent_contact_comes_from_the_env_with_the_repo_as_fallback(monkeypatch):
    monkeypatch.setenv("WIKIMEDIA_CONTACT", "ops@example.org")
    assert "(ops@example.org;" in WC.build_user_agent()
    monkeypatch.setenv("WIKIMEDIA_CONTACT", "a@b.org)\r\nX-Evil: 1")
    ua = WC.build_user_agent()
    assert "\n" not in ua and "\r" not in ua and ")" not in ua.split(";")[0]
    monkeypatch.delenv("WIKIMEDIA_CONTACT")
    assert "github.com/elasticfusion/SecondWorldWarAsData" in WC.build_user_agent()


def test_wikimedia_redirects_are_followed_only_to_wikimedia_hosts():
    assert WC.is_wikimedia_host("en.wikipedia.org")
    assert WC.is_wikimedia_host("commons.wikimedia.org")
    assert WC.is_wikimedia_host("www.wikidata.org")
    assert not WC.is_wikimedia_host("evilwikipedia.org")
    assert not WC.is_wikimedia_host("wikipedia.org.evil.com")
    assert not WC.is_wikimedia_host(None)


class _Redirect:
    def __init__(self, location, url="https://en.wikipedia.org/w/api.php"):
        self.status_code = 302
        self.headers = {"Location": location}
        self.url = url


def test_a_redirect_off_wikimedia_is_refused_and_one_to_wikimedia_is_followed(
    monkeypatch,
):
    sent = []
    ok = _Resp({"query": {}})
    monkeypatch.setattr(WC, "_pace", lambda h: None)

    def fake_send(provider, endpoint, subject, request):
        sent.append((endpoint, request["allow_redirects"], request["params"]))
        return ok

    monkeypatch.setattr(WC, "_send", fake_send)
    req = {"allow_redirects": False, "params": {"a": 1}}
    evil = _Redirect("https://169.254.169.254/latest/meta-data")
    assert WC._follow_redirects(evil, "wikipedia", "s", req) is evil
    assert not sent
    http = _Redirect("http://en.wikipedia.org/x")
    assert WC._follow_redirects(http, "wikipedia", "s", req) is http
    good = _Redirect("/w/api.php?action=query")
    assert WC._follow_redirects(good, "wikipedia", "s", req) is ok
    assert sent == [("https://en.wikipedia.org/w/api.php?action=query", False, None)]


def test_wikimedia_get_never_lets_the_session_follow_redirects(monkeypatch):
    seen = {}
    monkeypatch.setattr(WC, "_pace", lambda h: None)
    monkeypatch.setattr(WC, "_wait_if_short", lambda h: True)

    def fake_send(provider, endpoint, subject, request):
        seen.update(request)
        return _Resp({})

    monkeypatch.setattr(WC, "_send", fake_send)
    WC.wikimedia_get(
        "wikipedia", "https://en.wikipedia.org/w/api.php", allow_redirects=True
    )
    assert seen["allow_redirects"] is False
