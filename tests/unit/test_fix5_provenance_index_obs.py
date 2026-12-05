"""Fix 5: provenance / index / registry failures are observed, not swallowed."""

from unittest import mock

import pytest

from src.utils import observe


@pytest.fixture(autouse=True)
def _reset():
    observe.reset_counted_warnings()
    yield
    observe.reset_counted_warnings()


def _events(m):
    return [c.args[:2] for c in m.call_args_list]


def test_fetch_provenance_table_failure_is_counted():
    from src.utils import fetch_provenance

    with (
        mock.patch("src.utils.config.load_config", side_effect=RuntimeError("x")),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        assert fetch_provenance._table() is None
    assert ("fetch_provenance", "table_unavailable") in _events(warn)
    assert "CACHE_TABLE" in warn.call_args.kwargs["note"]


def test_fetch_provenance_write_failure_is_counted_and_not_raised():
    from src.utils import fetch_provenance

    table = mock.MagicMock()
    table.put_item.side_effect = RuntimeError("boom")
    with (
        mock.patch.object(fetch_provenance, "_table", return_value=table),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        assert (
            fetch_provenance._persist({"fetch_event_id": "e", "provider": "p"}) is False
        )
    assert ("fetch_provenance", "write_failed") in _events(warn)


def test_url_hygiene_pinned_record_failure_is_counted():
    from src.utils import url_hygiene

    with (
        mock.patch(
            "src.utils.fetch_provenance.record_fetch_event", side_effect=RuntimeError
        ),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        url_hygiene._record_pinned_fetch("https://example.org/a", 200, None)
    assert ("fetch_provenance", "record_failed") in _events(warn)
    assert "CACHE_TABLE" in warn.call_args.kwargs["note"]


def test_provenance_audit_failure_is_an_error_with_rerun_command(tmp_path):
    from src.utils import provenance_integrity as pi

    with (
        mock.patch.object(pi, "audit", side_effect=RuntimeError("x")),
        mock.patch("src.utils.observe.observe_error") as err,
    ):
        assert pi.run_for_phase(tmp_path, "P3") == {}
    assert ("provenance", "audit_failed") in _events(err)
    assert "validate_provenance.py" in err.call_args.kwargs["note"]


def test_provenance_alert_failure_is_an_error():
    from src.utils import provenance_integrity as pi

    with (
        mock.patch.object(pi, "_alert", side_effect=RuntimeError("x")),
        mock.patch("src.utils.observe.observe_error") as err,
    ):
        pi._maybe_alert_provenance({"total_missing_provenance": 2}, "P3")
    assert ("provenance", "audit_failed") in _events(err)


def test_entity_index_unreadable_record_fails_loudly(tmp_path):
    from src.utils import entity_index

    d = tmp_path / "people"
    d.mkdir()
    (d / "a.json").write_text("{}")
    with (
        mock.patch.object(entity_index, "_read_json") as rj,
        mock.patch("src.utils.observe.observe_error") as err,
    ):
        rj.side_effect = lambda p, failed: failed.append(f"{p.name}:OSError")
        with pytest.raises(entity_index.EntityIndexIncomplete):
            entity_index._build_from_contents(d, "PersonID", "name")
    assert ("entity_index", "read_failed") in _events(err)


def test_entity_index_bad_index_json_falls_back_without_raising(tmp_path):
    from src.utils import entity_index

    d = tmp_path / "people"
    d.mkdir()
    idx = d / "index.json"
    idx.write_text("{broken")
    with mock.patch("src.utils.observe.observe_error") as err:
        assert entity_index._build_from_index_json(d, idx, "PersonID") == {}
    assert ("entity_index", "read_failed") in _events(err)


def test_book_manifest_register_failure_is_an_error():
    from src.utils.book_manifest import BookManifest

    table = mock.MagicMock()
    table.update_item.side_effect = RuntimeError("x")
    with mock.patch("src.utils.observe.observe_error") as err:
        BookManifest(dynamo_table=table).register("bk", "people", "a.json")
    assert ("book_manifest", "register_failed") in _events(err)
    assert err.call_args.kwargs["book"] == "bk"


def test_book_manifest_read_failure_is_an_error():
    from src.utils.book_manifest import BookManifest

    table = mock.MagicMock()
    table.get_item.side_effect = RuntimeError("x")
    with mock.patch("src.utils.observe.observe_error") as err:
        assert BookManifest(dynamo_table=table).get_files("bk", "people") == []
    assert ("book_manifest", "read_failed") in _events(err)


def test_image_save_failure_is_an_error_and_no_local_copy(tmp_path):
    from src.extraction import images

    blocker = tmp_path / "f"
    blocker.write_text("x")  # a file where the storage dir should be
    with (
        mock.patch.object(
            images,
            "fetch_image_bytes_with_reason",
            return_value=(b"\x89PNG", "png", "ok"),
        ),
        mock.patch("src.utils.observe.observe_error") as err,
    ):
        local, *_ = images._download_image("https://e.org/a.png", "ID", blocker)
    assert local is None
    assert ("images", "save_failed") in _events(err)


def test_validation_stats_record_failure_is_counted():
    from src.utils import validation_stats as vs

    with (
        mock.patch.object(
            vs,
            "_lock",
            mock.MagicMock(__enter__=mock.Mock(side_effect=RuntimeError("x"))),
        ),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        vs.record_validation("people", "block")
    assert ("validation_stats", "record_failed") in _events(warn)


def test_unreadable_denylist_defers_the_url_and_counts_an_outage():
    """An unreadable denylist is neither "excluded" (SKIP_KNOWN records the URL as searched) nor
    "allowed": decide() defers the URL, and the failure counts toward the DynamoDB outage stop.
    """
    import pytest

    from src.utils import url_registry as ur

    table = mock.MagicMock()
    table.get_item.side_effect = RuntimeError("x")
    with (
        mock.patch.object(ur, "_table", return_value=table),
        mock.patch.object(ur.service_outage, "dynamodb_failed") as outage,
    ):
        with pytest.raises(ur.DenylistUnreadable):
            ur.is_domain_excluded("https://example.org/x")
        assert ur.decide("https://example.org/x") == (ur.DEFER_DOMAIN, None)
    assert outage.call_count == 2 and outage.call_args[0][0] == "domain_denylist"


def test_should_fetch_content_error_is_observed_and_fetches():
    from src.utils import url_registry as ur

    with (
        mock.patch.object(ur, "decide", side_effect=RuntimeError("x")),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        assert ur.should_fetch_content("https://example.org/x") is True
    assert ("url_registry", "should_fetch_failed") in _events(warn)


def test_registry_table_unavailable_is_observed_once():
    from src.utils import url_registry as ur

    with (
        mock.patch("src.utils.config.load_config", side_effect=RuntimeError("x")),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        ur._table()
        ur._table()
    assert _events(warn) == [("url_registry", "table_unavailable")]


def test_stale_reclaim_distinguishes_lost_race_from_other_errors():
    from botocore.exceptions import ClientError

    from src.utils import url_registry as ur

    rec = ur.UrlRecord(
        url="https://example.org/x",
        status="in_progress",
        relevant=False,
        context="",
        source="",
        examined_at=0,
        claimed_at=1,
    )

    def run(second_error):
        table = mock.MagicMock()
        cond = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
        )
        table.put_item.side_effect = [cond, second_error]
        with (
            mock.patch.object(ur, "_table", return_value=table),
            mock.patch.object(ur, "_load_raw", return_value=(rec, "raw")),
            mock.patch.object(ur, "is_domain_excluded", return_value=False),
            mock.patch("src.utils.observe.observe_warn") as warn,
            mock.patch.object(ur.service_outage, "dynamodb_failed"),
        ):
            return ur.claim("https://example.org/x"), _events(warn)

    lost = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
    )
    assert run(lost) == (False, [])
    won, ev = run(RuntimeError("throttle"))
    assert won is False and ("url_registry", "claim_failed") in ev


def test_recall_gap_failures_are_counted_per_kind():
    from src.extraction import recall_gap

    with mock.patch("src.utils.observe.observe_warn") as warn:
        recall_gap._gap_check_failed("detect", RuntimeError("x"))
        recall_gap._gap_check_failed("detect", RuntimeError("x"))
        recall_gap._gap_check_failed("record", RuntimeError("x"))
    assert _events(warn) == [("recall_gap", "check_failed")] * 2


def test_semantic_flags_failure_is_counted():
    from src.utils import semantic_flags

    with (
        mock.patch.dict(
            semantic_flags._VALIDATORS, {"zz": mock.Mock(side_effect=ValueError)}
        ),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        assert semantic_flags.flags_for("zz", {}) == []
    assert ("semantic_flags", "flag_failed") in _events(warn)


def test_image_place_and_event_provenance_and_link_assets_are_counted(tmp_path):
    from src.extraction import event_provenance, image_place_link, link_assets

    sec = tmp_path / "content" / "bk" / "source_section"
    sec.mkdir(parents=True)
    (sec / "bad.json").write_text("{nope")
    with mock.patch("src.utils.observe.observe_warn") as warn:
        assert event_provenance._build_event_section_index(tmp_path) == {}
        assert image_place_link._build_book_section_index(tmp_path) == {}
        assert link_assets._safe_load_blacklist(mock.Mock(side_effect=OSError)) is None
    scopes = {e[0] for e in _events(warn)}
    # an unreadable section file is said (a provenance gap), by each index builder
    assert {"event_provenance", "image_place", "link_asset"} <= scopes
