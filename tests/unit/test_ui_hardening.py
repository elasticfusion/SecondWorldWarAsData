"""Hardening of the two Basic-auth review UIs (dedup, urlreview): no HTML injection, CSRF refused,
inputs validated, no data loss on assign/reclassify/undo/complete, no internals in an error.
"""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import lambda_handlers.dedup_ui_handler as dd
import lambda_handlers.urlreview_ui_handler as ur
from lambda_handlers import _ui_common as common
from tests.test_dedup_ui_rebase_refs import FakeStorage
from tests.ui_events import HOST, post_event

HOSTILE = "<img src=x onerror=alert(1)>');fetch('//evil')//"
POST_PATHS = [
    (dd, "/dedup/api/action"),
    (dd, "/dedup/api/complete"),
    (dd, "/dedup/api/undo"),
    (dd, "/dedup/api/assign"),
    (dd, "/dedup/api/reclassify"),
    (dd, "/dedup/api/rename"),
    (ur, "/urlreview/api/action"),
    (ur, "/urlreview/api/submit"),
]


@pytest.fixture
def storage(monkeypatch):
    fs = FakeStorage()
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    monkeypatch.setattr("src.utils.storage.S3Storage", lambda **kw: fs)
    return fs


@pytest.fixture
def observed(monkeypatch):
    seen = []
    monkeypatch.setattr(
        dd, "observe_error", lambda scope, event, **kw: seen.append((scope, event, kw))
    )
    monkeypatch.setattr(
        common,
        "observe_error",
        lambda scope, event, **kw: seen.append((scope, event, kw)),
    )
    return seen


def _body(resp):
    return json.loads(resp["body"])


# ---------- HTML: nothing from the data is parsed as HTML ----------


def test_dedup_page_never_puts_data_into_html_or_inline_handlers():
    page = dd._serve_ui()["body"]
    for banned in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "onclick",
        "onchange",
    ):
        assert banned not in page, banned
    assert "document.write" not in page
    # data fields reach the DOM only through textContent / properties
    assert "textContent: p.name" in page
    assert "p.name+'" not in page and "+p.name" not in page
    assert (
        "encodeURIComponent(p.filename" not in page
    )  # no filename in a handler string


def test_urlreview_page_only_assigns_constant_strings_to_innerhtml():
    page = ur._serve_ui()["body"]
    for m in re.finditer(r"innerHTML\s*=\s*([^;\n]+)", page):
        assert re.fullmatch(r"""\s*("[^"]*"|'[^']*')\s*""", m.group(1)), m.group(0)
    assert "onclick=" not in page.replace(".onclick =", "")


@pytest.mark.parametrize("resp", [dd._serve_ui(), ur._serve_ui()])
def test_pages_carry_the_security_headers(resp):
    h = resp["headers"]
    csp = h["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "connect-src 'self'" in csp and "form-action 'none'" in csp
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["Referrer-Policy"] == "no-referrer"


def test_no_cors_wildcard_on_dedup_responses():
    assert "Access-Control-Allow-Origin" not in dd._json_response(200, {})["headers"]


# ---------- CSRF ----------


@pytest.mark.parametrize("mod,path", POST_PATHS)
def test_wrong_content_type_is_refused(mod, path, storage):
    ev = post_event(path, headers={"Content-Type": "text/plain"})
    assert mod.handler(ev, None)["statusCode"] == 415


@pytest.mark.parametrize("mod,path", POST_PATHS)
def test_cross_origin_is_refused(mod, path, storage):
    ev = post_event(path, headers={"Origin": "https://evil.example"})
    assert mod.handler(ev, None)["statusCode"] == 403
    ev = post_event(path, headers={"Origin": f"http://{HOST}"})  # scheme differs
    assert mod.handler(ev, None)["statusCode"] == 403


@pytest.mark.parametrize("mod,path", POST_PATHS)
def test_cross_site_fetch_metadata_is_refused(mod, path, storage):
    ev = post_event(path, headers={"Sec-Fetch-Site": "cross-site"})
    assert mod.handler(ev, None)["statusCode"] == 403
    ev = post_event(
        path, headers={"Origin": f"https://{HOST}", "Sec-Fetch-Site": "same-site"}
    )
    assert mod.handler(ev, None)["statusCode"] == 403


@pytest.mark.parametrize("mod,path", POST_PATHS)
def test_a_post_with_neither_origin_nor_fetch_metadata_is_refused(mod, path, storage):
    ev = post_event(path)
    del ev["headers"]["Origin"]
    assert mod.handler(ev, None)["statusCode"] == 403


def test_sec_fetch_site_same_origin_passes_the_check_without_origin():
    ev = post_event("/x", headers={"Sec-Fetch-Site": "same-origin"})
    del ev["headers"]["Origin"]
    common.check_post(ev)  # no raise


def test_header_names_are_case_insensitive():
    ev = post_event("/x")
    ev["headers"] = {k.lower(): v for k, v in ev["headers"].items()}
    common.check_post(ev)


@pytest.mark.parametrize("mod,path", POST_PATHS)
@pytest.mark.parametrize("raw", [None, "", "   ", "not json", "[1]", '"s"', "7"])
def test_missing_or_non_object_body_is_a_400_without_internals(mod, path, raw, storage):
    ev = post_event(path)
    ev["body"] = raw
    resp = mod.handler(ev, None)
    assert resp["statusCode"] == 400
    text = resp["body"]
    assert "Traceback" not in text and "JSONDecodeError" not in text
    assert "Expecting" not in text and "test-bucket" not in text


# ---------- validation ----------


@pytest.mark.parametrize(
    "bad",
    ["a/b.json", "../x.json", "..", "a\\b.json", "x.txt", "", None, 5, ["a.json"]],
)
def test_safe_name_refuses_paths_and_non_json(bad):
    with pytest.raises(common.UiError) as exc:
        common.safe_name(bad)
    assert exc.value.status == 400


def test_safe_name_accepts_a_plain_name():
    assert common.safe_name("alan brooke.json") == "alan brooke.json"


@pytest.mark.parametrize(
    "bad",
    [
        "../1",
        "12",
        "1700000000000/x",
        "abc",
        1700000000000,
        None,
        "1700000000000\n",
        "1700000000000-",
        "1700000000000-short",
        "1700000000000-../../x00000",
        "1700000000000-0123456789AB-",
    ],
)
def test_snapshot_id_is_digits_and_an_optional_ulid_suffix(bad):
    with pytest.raises(common.UiError):
        common.safe_snapshot_id(bad)


@pytest.mark.parametrize("good", ["1700000000000", "1700000000000-01HX7YZABCDE"])
def test_snapshot_id_accepts_both_forms(good):
    assert common.safe_snapshot_id(good) == good


def test_entity_type_is_a_closed_set_everywhere(storage):
    for path in ("action", "assign", "reclassify", "rename"):
        ev = post_event(
            f"/dedup/api/{path}",
            {
                "action": "skip",
                "entity_type": "../../etc",
                "group_filenames": ["a.json"],
                "source_file": "a.json",
                "target_file": "b.json",
                "target_type": "people",
                "filename": "a.json",
            },
        )
        resp = dd.handler(ev, None)
        assert resp["statusCode"] == 400, path
    for path in ("/dedup/api/detail/secrets/a.json", "/dedup/api/search/secrets/abc"):
        assert (
            dd.handler({"httpMethod": "GET", "path": path}, None)["statusCode"] == 400
        )


@pytest.mark.parametrize("name", ["a/b.json", "..%2Fx.json", "../x.json"])
def test_detail_filename_with_path_is_refused(name, storage):
    resp = dd.handler(
        {"httpMethod": "GET", "path": f"/dedup/api/detail/people/{name}"}, None
    )
    assert resp["statusCode"] == 400


@pytest.mark.parametrize("bad", ["1", 1.5, True, -1, None, [0], {"a": 1}])
def test_primary_index_must_be_a_non_negative_int(bad, storage):
    ev = post_event(
        "/dedup/api/action",
        {
            "action": "merge",
            "entity_type": "people",
            "group_filenames": ["a.json"],
            "primary_index": bad,
        },
    )
    assert dd.handler(ev, None)["statusCode"] == 400


@pytest.mark.parametrize("bad", ["1", [[1]], [True], [-1], ["a"], {"a": 1}, [1.5]])
def test_excluded_indices_must_be_a_list_of_ints(bad, storage):
    ev = post_event(
        "/dedup/api/action",
        {
            "action": "merge",
            "entity_type": "people",
            "group_filenames": ["a.json"],
            "excluded_indices": bad,
        },
    )
    assert dd.handler(ev, None)["statusCode"] == 400


def test_group_filenames_with_a_path_are_refused(storage):
    ev = post_event(
        "/dedup/api/action",
        {"action": "skip", "entity_type": "people", "group_filenames": ["../x.json"]},
    )
    assert dd.handler(ev, None)["statusCode"] == 400


def test_an_unexpected_failure_is_a_generic_500_and_observed(
    storage, observed, monkeypatch
):
    def boom(*a, **k):
        raise RuntimeError("secret-bucket-name s3://x/y")

    monkeypatch.setattr(dd, "_get_groups", boom)
    resp = dd.handler({"httpMethod": "GET", "path": "/dedup/api/groups"}, None)
    assert resp["statusCode"] == 500
    assert "secret-bucket-name" not in resp["body"]
    assert observed and observed[0][1] == "unhandled"
    assert observed[0][2]["note"]  # actionable


def test_urlreview_unexpected_failure_is_generic(monkeypatch, observed):
    def boom():
        raise RuntimeError("secret-internal-detail")

    monkeypatch.setattr(ur, "_get_pending", boom)
    resp = ur.handler({"httpMethod": "GET", "path": "/urlreview/api/pending"}, None)
    assert resp["statusCode"] == 500 and "secret-internal-detail" not in resp["body"]
    assert observed


def test_detail_read_error_is_not_reported_as_deleted():
    st = MagicMock()
    st.read_json.side_effect = PermissionError("AccessDenied bucket-x")
    resp = dd._get_detail(st, "people", "a.json")
    assert resp["statusCode"] == 500 and "bucket-x" not in resp["body"]
    st.read_json.side_effect = KeyError("a")
    assert _body(dd._get_detail(st, "people", "a.json"))["_deleted"] is True


# ---------- data loss ----------


def test_assign_with_the_same_source_and_target_is_refused(storage):
    storage.write_json("output/people/a.json", {"PersonID": "P", "name": "A"})
    ev = post_event(
        "/dedup/api/assign",
        {"entity_type": "people", "source_file": "a.json", "target_file": "a.json"},
    )
    assert dd.handler(ev, None)["statusCode"] == 400
    assert storage.exists("output/people/a.json")


def test_assign_merges_into_a_distinct_target(storage, monkeypatch):
    monkeypatch.setattr(dd, "_append_to_manifest", lambda keys: None)
    storage.write_json(
        "output/people/a.json",
        {"PersonID": "01M00000000000000000000001", "name": "A", "event_mentions": []},
    )
    storage.write_json(
        "output/people/b.json",
        {"PersonID": "01M00000000000000000000002", "name": "B", "event_mentions": []},
    )
    storage.write_json(
        "output/people/duplicate_report.json",
        {"duplicates": [{"people": [{"filename": "a.json"}, {"filename": "c.json"}]}]},
    )
    ev = post_event(
        "/dedup/api/assign",
        {"entity_type": "people", "source_file": "a.json", "target_file": "b.json"},
    )
    assert dd.handler(ev, None)["statusCode"] == 200
    assert not storage.exists("output/people/a.json")
    assert storage.read_json("output/people/b.json")["aliases"] == ["A"]


def test_assign_of_a_record_not_in_the_report_is_refused(storage):
    """M3: "Assign to..." acts only on a reported member; nothing else is touched."""
    storage.write_json("output/people/a.json", {"name": "A", "event_mentions": []})
    storage.write_json("output/people/b.json", {"name": "B", "event_mentions": []})
    storage.write_json("output/people/duplicate_report.json", {"duplicates": []})
    ev = post_event(
        "/dedup/api/assign",
        {"entity_type": "people", "source_file": "a.json", "target_file": "b.json"},
    )
    assert dd.handler(ev, None)["statusCode"] == 409
    assert storage.exists("output/people/a.json")


def test_reclassify_keeps_the_fields_and_mints_a_ulid(storage, monkeypatch):
    monkeypatch.setattr(dd, "_append_to_manifest", lambda keys: None)
    monkeypatch.setattr(dd, "_relist_reclassified", lambda *a: None)
    src = {
        "PersonID": "01PERSONIDPERSONIDPERSONID1",
        "name": "1st Army",
        "aliases": ["First Army"],
        "event_mentions": [{"EventID": "01HX7YZABCDEFGHJKMNPQRSTEV"}],
    }
    storage.write_json("output/people/1st army.json", src)
    ev = post_event(
        "/dedup/api/reclassify",
        {"entity_type": "people", "target_type": "groups", "filename": "1st army.json"},
    )
    assert dd.handler(ev, None)["statusCode"] == 200
    out = storage.read_json("output/people_groups/1st army.json")
    assert out["aliases"] == ["First Army"] and out["event_mentions"] == [
        {"EventID": "01HX7YZABCDEFGHJKMNPQRSTEV"}
    ]
    assert "PersonID" not in out  # no other category's ID
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", out["GroupID"])
    assert out["GroupID"] != src["PersonID"]
    assert not storage.exists("output/people/1st army.json")


def test_reclassify_never_overwrites_an_existing_target(storage):
    storage.write_json("output/people/x.json", {"name": "X", "PersonID": "P1"})
    storage.write_json(
        "output/people_groups/x.json", {"name": "Other", "GroupID": "G1"}
    )
    ev = post_event(
        "/dedup/api/reclassify",
        {"entity_type": "people", "target_type": "groups", "filename": "x.json"},
    )
    assert dd.handler(ev, None)["statusCode"] == 409
    assert storage.read_json("output/people_groups/x.json")["name"] == "Other"
    assert storage.exists("output/people/x.json")


def test_reclassify_of_a_field_the_target_forbids_is_refused_and_names_it(
    storage, observed, monkeypatch
):
    """m14: provenance the target category's schema has no field for is never dropped: the
    move is refused (422) and the reply names the field; the source stays."""
    monkeypatch.setattr(dd, "_relist_reclassified", lambda *a: None)
    storage.write_json(
        "output/people/1st army.json",
        {
            "PersonID": "01PERSONIDPERSONIDPERSONID1",
            "name": "1st Army",
            "verbatim_reference": "p. 4",
            "event_mentions": [],
        },
    )
    ev = post_event(
        "/dedup/api/reclassify",
        {"entity_type": "people", "target_type": "groups", "filename": "1st army.json"},
    )
    out = dd.handler(ev, None)
    assert out["statusCode"] == 422
    assert "verbatim_reference" in _body(out)["reason"]
    assert storage.exists("output/people/1st army.json")
    assert not storage.exists("output/people_groups/1st army.json")
    assert observed and observed[0][1] == "reclassify_not_written"


def test_reclassify_keeps_the_source_when_the_write_guard_blocks_the_record(
    storage, observed
):
    storage.write_json("output/people/x.json", {"name": "X", "PersonID": "P1"})
    real = storage.write_json
    # a real storage returns False (never raises) when its own guard refuses the record
    storage.write_json = lambda path, data: (
        False if "people_groups" in path else real(path, data)
    )
    ev = post_event(
        "/dedup/api/reclassify",
        {"entity_type": "people", "target_type": "groups", "filename": "x.json"},
    )
    assert dd.handler(ev, None)["statusCode"] == 422
    assert storage.exists("output/people/x.json")
    assert observed and observed[0][1] == "reclassify_not_written"


def test_rename_to_a_name_containing_a_slash_stays_in_the_entity_dir(
    storage, monkeypatch
):
    """m5: the new name is built by the extractor's file-name rule (special characters
    dropped, the id tail added), so a '/' in the name can never write under another prefix.
    """
    monkeypatch.setattr(dd, "_append_to_manifest", lambda keys: None)
    monkeypatch.setattr(dd, "flush_moves", lambda *a: None)
    storage.write_json(
        "output/people/a.json", {"name": "Evil/../Name", "PersonID": PID_A}
    )
    ev = post_event(
        "/dedup/api/rename", {"entity_type": "people", "filename": "a.json"}
    )
    out = dd.handler(ev, None)
    assert out["statusCode"] == 200
    new = _body(out)["new"]
    assert "/" not in new and ".." not in new and new.endswith(".json")
    assert all(
        k.startswith("output/people/") and ".." not in k
        for k in storage.data
        if "vil" in k
    )


def test_rename_onto_an_existing_record_is_refused(storage):
    rec = {"name": "Bee", "PersonID": PID_A}
    taken = dd._content_filename("people", "Bee", rec)
    storage.write_json("output/people/a.json", rec)
    storage.write_json(f"output/people/{taken}", {"name": "Bee", "PersonID": PID_B})
    ev = post_event(
        "/dedup/api/rename", {"entity_type": "people", "filename": "a.json"}
    )
    assert dd.handler(ev, None)["statusCode"] == 409
    assert storage.read_json(f"output/people/{taken}")["PersonID"] == PID_B
    assert storage.exists("output/people/a.json")


PID_A = "01HX7YZABCDEFGHJKMNPQRSTA1"
PID_B = "01HX7YZABCDEFGHJKMNPQRSTB2"


def _manifest(storage, sid, **over):
    m = {"entity_type": "people", "prefix": "output/people", "files": ["a.json"]}
    m.update(over)
    storage.write_json(f"dedup/history/{sid}/manifest.json", m)
    storage.write_json(f"dedup/history/{sid}/people/a.json", {"name": "A"})


def test_undo_restores_a_valid_snapshot(storage):
    _manifest(storage, "1700000000000")
    resp = dd.handler(
        post_event("/dedup/api/undo", {"snapshot_id": "1700000000000"}), None
    )
    assert resp["statusCode"] == 200 and _body(resp)["restored"] == 1
    assert storage.read_json("output/people/a.json") == {"name": "A"}


@pytest.mark.parametrize(
    "over",
    [
        {"prefix": "output/secrets"},
        {"entity_type": "../x"},
        {"files": ["../../x.json"]},
        {"files": ["a/b.json"]},
        {"files": "a.json"},
    ],
)
def test_undo_revalidates_the_stored_manifest(storage, observed, over):
    _manifest(storage, "1700000000000", **over)
    before = set(storage.data)
    resp = dd.handler(
        post_event("/dedup/api/undo", {"snapshot_id": "1700000000000"}), None
    )
    assert resp["statusCode"] in (400, 422)
    assert set(storage.data) == before  # nothing restored anywhere


def test_undo_failure_to_restore_is_observed(storage, observed):
    _manifest(storage, "1700000000000", files=["a.json", "gone.json"])
    resp = dd.handler(
        post_event("/dedup/api/undo", {"snapshot_id": "1700000000000"}), None
    )
    assert resp["statusCode"] == 500 and _body(resp)["restored"] == 1
    assert [e for _, e, _ in observed] == ["undo_restore_failed"]


def test_an_incomplete_snapshot_refuses_the_merge(observed):
    st = MagicMock()
    st.exists.return_value = False
    st.read_json.return_value = {"name": "A"}
    st.write_json.side_effect = OSError("S3 write denied")
    with pytest.raises(common.UiError) as exc:
        dd._save_merge_snapshot("people", [{"filename": "a.json"}], st)
    assert exc.value.status == 503
    assert observed and observed[0][1] == "snapshot_incomplete"


def test_a_snapshot_id_needs_no_search_and_never_repeats():
    """C11: an id is the millisecond plus a ULID-derived suffix, so two merges in one millisecond
    (or two containers) never share one; no store lookup is made to find a free one."""
    st = MagicMock()
    ids = {dd._new_snapshot_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(common.safe_snapshot_id(i) == i for i in ids)
    st.exists.assert_not_called()


def test_two_snapshots_in_one_millisecond_get_two_ids(monkeypatch):
    st = FakeStorage()
    monkeypatch.setattr("time.time", lambda: 1700000000.0)
    first = dd._save_merge_snapshot("people", [], st)
    second = dd._save_merge_snapshot("people", [], st)
    assert first != second and first.startswith("1700000000000-")
    assert st.read_json(f"dedup/history/{first}/manifest.json")["timestamp"] == (
        "1700000000000"
    )
    assert st.exists(f"dedup/history/{second}/manifest.json")


def test_a_member_already_merged_away_needs_no_snapshot():
    st = FakeStorage()
    st.write_json("output/people/a.json", {"name": "A"})
    sid = dd._save_merge_snapshot(
        "people", [{"filename": "a.json"}, {"filename": "b.json"}], st
    )
    assert st.read_json(f"dedup/history/{sid}/manifest.json")["files"] == ["a.json"]


def test_a_failed_release_publish_rolls_the_complete_flag_back(
    storage, observed, monkeypatch
):
    monkeypatch.setenv("DEDUP_COMPLETE_TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    sns = MagicMock()
    sns.publish.side_effect = RuntimeError("no sns")
    monkeypatch.setattr("boto3.client", lambda *a, **k: sns)
    resp = dd.handler(post_event("/dedup/api/complete"), None)
    assert resp["statusCode"] == 502 and "no sns" not in resp["body"]
    assert storage.read_json(dd.STATUS_KEY)["complete"] is False
    assert observed[0][1] == "complete_publish_failed" and observed[0][2]["rolled_back"]


def test_a_successful_release_leaves_complete_true(storage, monkeypatch):
    monkeypatch.setenv("DEDUP_COMPLETE_TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    sns = MagicMock()
    monkeypatch.setattr("boto3.client", lambda *a, **k: sns)
    assert dd.handler(post_event("/dedup/api/complete"), None)["statusCode"] == 200
    assert storage.read_json(dd.STATUS_KEY)["complete"] is True
    sns.publish.assert_called_once()


# ---------- observability ----------


def test_manifest_append_failure_is_an_error_alert(observed, monkeypatch):
    monkeypatch.setattr(
        dd, "get_dynamo_table", MagicMock(side_effect=RuntimeError("x"))
    )
    dd._append_to_manifest(["output/people/a.json"])
    assert observed[0][1] == "manifest_append_failed" and observed[0][2]["note"]


def test_rebase_read_failure_is_observed(observed):
    st = MagicMock()
    st.read_json.side_effect = OSError("x")
    out = dd.RebaseOutcome()
    dd._rebase_one_event_file(
        st, "output/content/b/1-event.json", {"people": {"o": "n"}}, out
    )
    assert out.failed == 1 and out.refs == 0
    assert observed[0][1] == "rebase.read_failed"


def test_rebase_of_a_non_object_event_file_is_a_failure_not_a_crash(observed):
    """m9: a list (not an event object) is counted as failed; the merge then deletes nothing."""
    st = MagicMock()
    st.read_json.return_value = ["not", "an", "event"]
    out = dd.RebaseOutcome()
    dd._rebase_one_event_file(
        st, "output/content/b/1-event.json", {"people": {"o": "n"}}, out
    )
    assert out.failed == 1 and observed[0][1] == "rebase.read_failed"


def test_reviewed_state_failure_is_observed(observed, monkeypatch):
    monkeypatch.setenv("CACHE_TABLE", "t")
    monkeypatch.setattr(
        dd, "get_dynamo_table", MagicMock(side_effect=RuntimeError("x"))
    )
    dd._record_reviewed("people", [{"filename": "a.json"}, {"filename": "b.json"}])
    assert observed[0][1] == "reviewed_not_recorded"


def test_dedup_uses_the_shared_table_helper_not_a_literal_name():
    import inspect

    assert "dev-wwii-api-cache" not in inspect.getsource(dd)


# ---------- urlreview Exclude guard ----------


def test_exclude_is_throttled_per_item_and_in_total(monkeypatch):
    monkeypatch.setattr(ur, "_exclude_log", {})
    assert ur._exclude_allowed("e1", 100.0)
    assert not ur._exclude_allowed("e1", 101.0)  # same item again
    for i in range(ur._EXCLUDE_MAX - 1):
        assert ur._exclude_allowed(f"x{i}", 102.0)
    assert not ur._exclude_allowed("one-more", 103.0)  # over the cap
    assert ur._exclude_allowed(
        "one-more", 100.0 + ur._EXCLUDE_WINDOW_S + 5
    )  # window passed


def test_a_throttled_exclude_does_not_call_grok(monkeypatch):
    monkeypatch.setenv("GROK_API_KEY", "k")
    monkeypatch.setattr(ur, "_exclude_log", {"e1": __import__("time").monotonic()})
    called = []
    monkeypatch.setattr(ur, "_grok_client", lambda: called.append(1))
    resp = ur._do_exclude({"fetch_event_id": "e1"}, "e1")
    assert resp["statusCode"] == 429 and not called


# ---------- mdreview: on the shared hardening ----------

import lambda_handlers.mdreview_ui_handler as md  # noqa: E402

PAGES = "/mdreview/api/pages"


def _md_get(path, params=None):
    return {"httpMethod": "GET", "path": path, "queryStringParameters": params}


class _MdS3:
    def __init__(self):
        self.puts = {}

    def put_object(self, Bucket, Key, Body):  # noqa: N803
        self.puts[Key] = Body

    def get_object(self, Bucket, Key):  # noqa: N803
        raise KeyError(Key)


@pytest.fixture
def md_s3(monkeypatch):
    fake = _MdS3()
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    monkeypatch.setattr(md, "_s3", lambda: fake)
    return fake


def _save(body, **kw):
    return md.handler(post_event("/mdreview/api/save", body, **kw), None)


def test_mdreview_save_is_csrf_checked(md_s3):
    good = {"book": "bk", "page": 3, "markdown": "x"}
    assert _save(good)["statusCode"] == 200
    assert _save(good, headers={"Origin": "https://evil.example"})["statusCode"] == 403
    assert _save(good, headers={"Content-Type": "text/plain"})["statusCode"] == 415
    assert list(md_s3.puts) == ["ocr-output/bk/reviewed/p3.md"]


def test_mdreview_pages_carry_all_security_headers():
    for resp in (
        md.handler(_md_get("/mdreview"), None),
        md.handler(_md_get("/nope"), None),
    ):
        h = resp["headers"]
        assert h["X-Frame-Options"] == "DENY"
        assert "max-age" in h["Strict-Transport-Security"]
        assert h["X-Content-Type-Options"] == "nosniff"
    page = md.handler(_md_get("/mdreview"), None)
    assert "frame-ancestors 'none'" in page["headers"]["Content-Security-Policy"]
    assert "img-src data:" in page["headers"]["Content-Security-Policy"]


def test_mdreview_page_never_puts_data_into_html_or_inline_handlers():
    page = md._HTML_UI
    for banned in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "onclick",
        "onchange",
    ):
        assert banned not in page, banned
    assert "addEventListener" in page and "'Content-Type':'application/json'" in page


@pytest.mark.parametrize(
    "book", ["../x", "a/b", "..", ".", "a b", "", None, 5, ["a"], "x" * 300]
)
def test_mdreview_book_must_be_a_safe_slug(md_s3, book):
    assert _save({"book": book, "page": 1, "markdown": "x"})["statusCode"] == 400
    ev = _md_get("/mdreview/api/page", {"book": book, "page": "1"})
    assert md.handler(ev, None)["statusCode"] == 400
    assert not md_s3.puts


@pytest.mark.parametrize("page", [0, -1, True, "7", 1.5, None, 10**6])
def test_mdreview_save_page_must_be_a_page_number(md_s3, page):
    assert _save({"book": "bk", "page": page, "markdown": "x"})["statusCode"] == 400
    assert not md_s3.puts


@pytest.mark.parametrize("page", ["0", "-1", "1e3", "x", "", "1234567"])
def test_mdreview_get_page_must_be_digits(md_s3, page):
    ev = _md_get("/mdreview/api/page", {"book": "bk", "page": page})
    assert md.handler(ev, None)["statusCode"] == 400


def test_mdreview_markdown_must_be_a_bounded_string(md_s3):
    assert _save({"book": "bk", "page": 1, "markdown": 5})["statusCode"] == 400
    big = "x" * (md._MAX_MARKDOWN_BYTES + 1)
    assert _save({"book": "bk", "page": 1, "markdown": big})["statusCode"] == 413


def test_mdreview_unexpected_failure_is_generic_and_observed(md_s3, observed):
    md_s3.put_object = MagicMock(side_effect=RuntimeError("secret-bucket-detail"))
    resp = _save({"book": "bk", "page": 1, "markdown": "x"})
    assert resp["statusCode"] == 500 and "secret" not in resp["body"]
    assert observed and observed[0][0] == "mdreview_ui"


def test_mdreview_a_read_error_is_a_500_not_an_empty_page(md_s3, observed):
    err = type("E", (Exception,), {"response": {"Error": {"Code": "AccessDenied"}}})
    md_s3.get_object = MagicMock(side_effect=err())
    ev = _md_get("/mdreview/api/page", {"book": "bk", "page": "1"})
    assert md.handler(ev, None)["statusCode"] == 500 and observed


def test_mdreview_recovery_key_with_an_unsafe_book_is_never_listed():
    assert md._parse_recovery_key("ocr-output/a b/recovery/p1.recovery.json") == (
        None,
        None,
    )


# ---------- reserved / unsafe record names ----------


@pytest.mark.parametrize(
    "bad",
    [
        "index.json",
        "duplicate_report.json",
        "not_duplicates.json",
        "not_related.json",
        "related_groups_report.json",
        "review_queue.json",
        ".processed_events.json",
        ".json",
        ".hidden.json",
        "a\x00b.json",
        "a\nb.json",
        "a\x7fb.json",
        "a\tb.json",
    ],
)
def test_safe_name_refuses_reserved_dotted_and_control_names(bad):
    with pytest.raises(common.UiError) as exc:
        common.safe_name(bad)
    assert exc.value.status == 400


def test_safe_name_still_accepts_ordinary_record_names():
    for ok in ("1st army.json", "O'Brien, J.json", "x.y.json"):
        assert common.safe_name(ok) == ok


def test_every_page_and_json_response_has_frame_and_hsts_headers():
    for resp in (common.json_response(200, {}), common.html_response(200, "x")):
        assert resp["headers"]["X-Frame-Options"] == "DENY"
        assert resp["headers"]["Strict-Transport-Security"]


# ---------- reclassify: references ----------

PID = "01HZ0000000000000000000001"


def _event_file(storage, ref_key="people", ids=(PID,)):
    storage.write_json(
        "output/content/bk/chapter1-event.json",
        {"Event": {"Sub-events": [{ref_key: list(ids)}]}},
    )


def _reclassify(storage, monkeypatch, filename="x.json"):
    monkeypatch.setattr(dd, "_append_to_manifest", lambda keys: None)
    ev = post_event(
        "/dedup/api/reclassify",
        {"entity_type": "people", "target_type": "groups", "filename": filename},
    )
    return dd.handler(ev, None)


def test_reclassify_of_a_referenced_record_is_refused_and_changes_nothing(
    storage, monkeypatch
):
    storage.write_json("output/people/x.json", {"name": "X", "PersonID": PID})
    _event_file(storage)
    before = dict(storage.data)
    resp = _reclassify(storage, monkeypatch)
    assert resp["statusCode"] == 409 and "dangling" in _body(resp)["error"]
    assert storage.data == before


def test_reclassify_of_an_unreferenced_record_moves_it_and_logs_the_old_id(
    storage, monkeypatch, caplog
):
    storage.write_json("output/people/x.json", {"name": "X", "PersonID": PID})
    _event_file(storage, ids=("01HZ0000000000000000000002",))  # another person
    _event_file_groups = storage.read_json("output/content/bk/chapter1-event.json")
    _event_file_groups["Event"]["Sub-events"].append({"peoplegroups": [PID]})
    storage.write_json("output/content/bk/chapter1-event.json", _event_file_groups)
    with caplog.at_level("INFO"):
        resp = _reclassify(storage, monkeypatch)
    assert resp["statusCode"] == 200
    assert storage.exists("output/people_groups/x.json")
    assert f"old_id={PID}" in caplog.text


def test_reclassify_is_refused_when_an_event_file_cannot_be_read(
    storage, monkeypatch, observed
):
    storage.write_json("output/people/x.json", {"name": "X", "PersonID": PID})
    _event_file(storage, ids=())
    real = storage.read_json

    def read(path):
        if path.endswith("-event.json"):
            raise OSError("denied")
        return real(path)

    storage.read_json = read
    resp = _reclassify(storage, monkeypatch)
    assert resp["statusCode"] == 409 and storage.exists("output/people/x.json")
    assert observed[0][1] == "reclassify_refs_unreadable"


def test_reclassify_is_refused_when_events_cannot_be_listed(
    storage, monkeypatch, observed
):
    storage.write_json("output/people/x.json", {"name": "X", "PersonID": PID})

    def boom(*a, **k):
        raise OSError("denied")

    storage.list_files = boom
    resp = _reclassify(storage, monkeypatch)
    assert resp["statusCode"] == 409 and storage.exists("output/people/x.json")
    assert any(o[1] == "reclassify_refs_unlisted" for o in observed)


def test_reclassify_of_equipment_needs_no_reference_check(storage, monkeypatch):
    storage.write_json("output/equipment/x.json", {"name": "X", "EquipmentID": PID})
    monkeypatch.setattr(dd, "_append_to_manifest", lambda keys: None)
    ev = post_event(
        "/dedup/api/reclassify",
        {"entity_type": "equipment", "target_type": "groups", "filename": "x.json"},
    )
    assert dd.handler(ev, None)["statusCode"] == 200


# ---------- undo snapshot / restore under the write guard ----------


def test_a_snapshot_blocked_by_the_schema_guard_refuses_the_merge(
    observed, monkeypatch
):
    st = FakeStorage()
    st.write_json("output/people/a.json", {"name": "A"})
    monkeypatch.setattr("src.utils.file_lock._validate_entity", lambda *a, **k: False)
    with pytest.raises(common.UiError) as exc:
        dd._save_merge_snapshot("people", [{"filename": "a.json"}], st)
    assert exc.value.status == 503
    assert observed[0][1] == "snapshot_incomplete" and observed[0][2]["failed"] == 1
    assert not any(k.startswith("dedup/history") for k in st.data)


def test_an_undo_blocked_by_the_schema_guard_is_a_500_and_an_alert(
    storage, observed, monkeypatch
):
    _manifest(storage, "1700000000000")
    monkeypatch.setattr(
        "src.utils.file_lock._validate_entity",
        lambda path, *a, **k: "dedup/history" in str(path),
    )
    resp = dd.handler(
        post_event("/dedup/api/undo", {"snapshot_id": "1700000000000"}), None
    )
    assert resp["statusCode"] == 500 and _body(resp)["restored"] == 0
    assert observed[0][1] == "undo_restore_failed"
    assert observed[0][2]["error_type"] == "_RestoreBlocked"
    assert not storage.exists("output/people/a.json")


# ---------- M5 / M6 ----------

GROUP_BODY = {
    "action": "skip",
    "entity_type": "people",
    "group_filenames": ["a.json"],
    "primary_index": 0,
}


def _s3_error(code):
    return type("ClientError", (Exception,), {"response": {"Error": {"Code": code}}})()


def test_a_missing_report_is_409_gone(storage):
    resp = dd.handler(post_event("/dedup/api/action", GROUP_BODY), None)
    assert resp["statusCode"] == 409 and _body(resp)["result"] == "gone"


def test_an_unreadable_report_is_a_500_and_an_alert_not_gone(
    storage, observed, monkeypatch
):
    storage.read_json = MagicMock(side_effect=_s3_error("AccessDenied"))
    resp = dd.handler(post_event("/dedup/api/action", GROUP_BODY), None)
    assert resp["statusCode"] == 500 and "gone" not in resp["body"]
    assert observed and observed[0][0] == "dedup_ui"


def test_a_group_not_in_the_report_is_still_409_gone(storage):
    storage.write_json(
        "output/people/duplicate_report.json",
        {"duplicates": [{"people": [{"filename": "z.json"}]}]},
    )
    resp = dd.handler(post_event("/dedup/api/action", GROUP_BODY), None)
    assert resp["statusCode"] == 409


def test_mark_complete_with_no_status_file_starts_a_fresh_status(storage):
    assert dd.handler(post_event("/dedup/api/complete"), None)["statusCode"] == 200
    assert storage.read_json(dd.STATUS_KEY) == {"reviewed": {}, "complete": True}


def test_mark_complete_refuses_when_the_status_cannot_be_read(storage, observed):
    storage.data[dd.STATUS_KEY] = {"reviewed": {"people": [1]}}
    real = storage.read_json

    def _read(path):
        if path == dd.STATUS_KEY:
            raise _s3_error("InternalError")
        return real(path)

    storage.read_json = _read
    resp = dd.handler(post_event("/dedup/api/complete"), None)
    assert resp["statusCode"] == 500
    assert storage.data[dd.STATUS_KEY] == {
        "reviewed": {"people": [1]}
    }  # not overwritten
    assert observed[0][1] == "status_unreadable"


# ---------- urlreview Exclude without a Grok key ----------


@pytest.fixture
def no_key(monkeypatch):
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    monkeypatch.setattr("src.utils.config.load_config", lambda *a, **k: {"secrets": {}})
    monkeypatch.setattr(ur, "_exclude_log", {})


def test_exclude_without_a_key_is_url_only_with_no_grok_and_no_warning(
    no_key, monkeypatch, caplog
):
    seen = []

    def fake_exclude(find, grok):
        seen.append(grok)
        return {"ok": True, "scope": "url", "host": ""}

    monkeypatch.setattr("src.enrichment.fetch_review.exclude_fetch_find", fake_exclude)
    warned = []
    monkeypatch.setattr(ur, "observe_warn_counted", lambda *a, **k: warned.append(a))
    with caplog.at_level("INFO"):
        resp = ur._do_exclude({"fetch_event_id": "e1"}, "e1")
        ur._do_exclude(
            {"fetch_event_id": "e1"}, "e1"
        )  # again: not throttled (no Grok cost)
    assert resp["statusCode"] == 200 and seen == [None, None]
    assert not warned and not [r for r in caplog.records if r.levelname != "INFO"]
    assert "urlreview.exclude_url_only" in caplog.text
    assert ur._exclude_log == {}


def test_grok_client_without_a_key_is_none_and_never_builds_a_client(
    no_key, monkeypatch
):
    monkeypatch.setattr(
        "src.utils.backends.create_cache_backend",
        lambda *a, **k: pytest.fail("built a cache backend with no key"),
    )
    assert ur._grok_client() is None


def test_a_failed_exclude_with_a_key_does_not_block_the_retry(monkeypatch):
    monkeypatch.setenv("GROK_API_KEY", "k")
    monkeypatch.setattr(ur, "_exclude_log", {})
    monkeypatch.setattr(ur, "_grok_client", lambda: object())
    monkeypatch.setattr(
        "src.enrichment.fetch_review.exclude_fetch_find",
        lambda find, grok: {"ok": False, "scope": "url", "host": ""},
    )
    assert ur._do_exclude({"fetch_event_id": "e1"}, "e1")["statusCode"] == 500
    assert "e1" not in ur._exclude_log  # the retry is allowed
    assert ur._do_exclude({"fetch_event_id": "e1"}, "e1")["statusCode"] == 500


def test_the_review_reset_writes_not_complete_and_says_when_it_cannot():
    from unittest import mock

    from src.dedup import REVIEW_STATUS_KEY, reset_review_status

    s3 = mock.MagicMock()
    assert reset_review_status(s3, "b", "trigger", "BookA") is True
    put = s3.put_object.call_args.kwargs
    assert put["Key"] == REVIEW_STATUS_KEY
    assert json.loads(put["Body"]) == {"complete": False, "reviewed": {}}
    s3.put_object.side_effect = RuntimeError("denied")
    with mock.patch("src.utils.observe.observe_error") as err:
        assert reset_review_status(s3, "b", "trigger", "BookA") is False
    assert err.call_args.args[:2] == ("dedup", "review_reset_failed")
    assert REVIEW_STATUS_KEY in err.call_args.kwargs["note"]


def test_every_phase1_launch_path_resets_the_review_before_it_launches():
    import inspect

    import lambda_handlers.dispatcher_handlers as dh
    import lambda_handlers.trigger_handler as th

    run = inspect.getsource(th._run_task)
    assert run.index("reset_review_status(") < run.index("_launch_ecs_task(")
    assert "reset_review_status(" in inspect.getsource(dh.enumerate_pending)


def test_the_dispatcher_role_may_reset_only_the_review_status():
    from src.dedup import REVIEW_STATUS_KEY

    text = (
        Path(__file__).resolve().parents[2] / "cloudformation/dispatcher.yaml"
    ).read_text()
    assert f"${{DataBucketName}}/{REVIEW_STATUS_KEY}" in text
    assert "s3:DeleteObject" not in text


def test_the_phase1_task_no_longer_writes_the_review_status():
    import inspect

    import ecs_entrypoint as ee

    assert "review_status" not in inspect.getsource(ee._prepare_phase1).split('"""')[2]


# ---------- M11: an unreadable report is never "no duplicates" ----------


def _unreadable_people_report(storage):
    real = storage.read_json

    def _read(path):
        if path == "output/people/duplicate_report.json":
            raise _s3_error("InternalError")
        return real(path)

    storage.read_json = _read


def test_an_unreadable_report_is_a_500_not_an_empty_tab(storage, observed):
    _unreadable_people_report(storage)
    resp = dd.handler({"httpMethod": "GET", "path": "/dedup/api/groups"}, None)
    assert resp["statusCode"] == 500
    assert observed[0][1] == "report_unreadable"


def test_a_missing_report_is_an_empty_tab(storage):
    resp = dd.handler({"httpMethod": "GET", "path": "/dedup/api/groups"}, None)
    assert resp["statusCode"] == 200 and _body(resp)["people"] == []


def test_mark_complete_refuses_when_a_report_cannot_be_read(storage, observed):
    _unreadable_people_report(storage)
    resp = dd.handler(post_event("/dedup/api/complete"), None)
    assert resp["statusCode"] == 500
    assert dd.STATUS_KEY not in storage.data  # nothing released
    assert observed[0][1] == "report_unreadable"


def test_manifest_append_is_one_atomic_update_of_the_read_field(monkeypatch):
    """m4: no read-modify-write (two reviewers' keys both kept), into the ``keys`` list the
    Phase 2 manifest reader reads."""
    table = MagicMock()
    monkeypatch.setattr(dd, "get_dynamo_table", lambda name: table)
    dd._append_to_manifest(["output/people/a.json", "output/people/a.json"])
    table.get_item.assert_not_called()
    table.put_item.assert_not_called()
    kw = table.update_item.call_args.kwargs
    assert "list_append" in kw["UpdateExpression"]
    assert kw["ExpressionAttributeNames"] == {"#k": "keys"}
    assert kw["ExpressionAttributeValues"][":k"] == ["output/people/a.json"]


def test_removing_an_entry_drops_a_group_left_with_one_member(storage):
    """m12: the members stay under the group's own key; a one-member group is dropped."""
    storage.write_json(
        "output/people_groups/duplicate_report.json",
        {
            "duplicates": [
                {"groups": [{"filename": "a.json"}, {"filename": "b.json"}]},
                {
                    "groups": [
                        {"filename": "a.json"},
                        {"filename": "c.json"},
                        {"filename": "d.json"},
                    ]
                },
            ]
        },
    )
    dd._remove_entry_from_report("groups", "a.json", storage)
    report = storage.read_json("output/people_groups/duplicate_report.json")
    assert report["duplicates"] == [
        {"groups": [{"filename": "c.json"}, {"filename": "d.json"}]}
    ]
