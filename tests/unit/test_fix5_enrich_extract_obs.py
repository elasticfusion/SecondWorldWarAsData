"""Fix 5 (observability) for the enrichment / extraction modules: a data-affecting failure is an
``observe_error`` (or a counted warning) with an actionable note, and an error is never recorded as
an answer (bibliography verify errors are not "does not match")."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest import mock

import pytest

from src.utils import observe, service_outage


@pytest.fixture(autouse=True)
def _fresh_state():
    observe.reset_counted_warnings()
    service_outage.reset()
    yield
    observe.reset_counted_warnings()
    service_outage.reset()


def _lines(caplog, token: str) -> list:
    return [r.getMessage() for r in caplog.records if token in r.getMessage()]


def _assert_error(caplog, token: str, *must: str) -> str:
    found = [m for m in _lines(caplog, token) if "status=error" in m]
    assert found, f"no status=error line for {token}: {caplog.text}"
    for text in must:
        assert text in found[0], f"{text!r} missing from {found[0]}"
    return found[0]


# --------------------------------------------------------------------------- bibliography_resolver


class _Boom:
    def chat_completion(self, *a, **k):
        raise RuntimeError("auth failed")


def test_bib_verify_error_is_an_outage_not_a_no(caplog):
    from src.enrichment import bibliography_resolver as br

    entry: dict = {}
    with caplog.at_level(logging.INFO), service_outage.watch() as outages:
        ok = br._verify_openserp_match(
            "q", "title", "https://x.example/a", _Boom(), entry
        )
    assert ok is False
    assert (
        entry.get("_backend_down") is True
    )  # recorded as backend_down, never "not found"
    assert outages == ["grok"]
    line = _lines(caplog, "bib.verify_openserp_error")[0]
    assert "err=" in line and "searched again next run" in line


def test_bib_verify_title_error_marks_the_outage(caplog):
    from src.enrichment import bibliography_resolver as br

    with caplog.at_level(logging.INFO), service_outage.watch() as outages:
        assert br._verify_match("A title", "a citation", _Boom()) is False
    assert outages == ["grok"]
    assert _lines(caplog, "bib.verify_title_error")


def test_bib_nara_verify_error_is_not_negative_cached():
    from src.enrichment import bibliography_resolver as br

    with pytest.raises(br._VerifyUnanswered):
        br._verify_nara_match("q", "title", _Boom())

    cached = []
    with (
        mock.patch("src.utils.search_cache.get_cached", return_value=None),
        mock.patch(
            "src.utils.search_cache.cache_result",
            side_effect=lambda *a, **k: cached.append(a),
        ),
        mock.patch.object(br, "_nara_rate_limit"),
        mock.patch.object(
            br, "_execute_nara_query", side_effect=br._VerifyUnanswered("RuntimeError")
        ),
    ):
        assert br._search_nara("q", "key", _Boom(), "v") is None
    assert cached == []  # an error is not a "NARA holds nothing"


def test_bib_summary_line_failure_is_counted(caplog):
    from src.enrichment import bibliography_resolver as br

    with caplog.at_level(logging.INFO):
        br._observe_resolved(
            Path("x.json"), None
        )  # data.get -> AttributeError inside the try
    assert _lines(caplog, "bib.summary_line_failed")


# --------------------------------------------------------------------------- openserp_enrichment


def test_openserp_entity_never_searched_is_observe_error(caplog):
    from src.enrichment import openserp_enrichment as oe

    trace = {"entity": "people", "name": "A B", "ids": {"PersonID": "X"}}
    with (
        caplog.at_level(logging.INFO),
        mock.patch(
            "src.utils.search_cache.bump_counter", return_value=oe.UNAVAILABLE_RUN_CAP
        ),
    ):
        oe._count_unavailable_run(trace)
    _assert_error(
        caplog, "openserp.entity_never_searched", "Check the OpenSERP", "days=5"
    )


def test_openserp_equipment_write_failed_is_observe_error(caplog, tmp_path):
    from src.enrichment import openserp_enrichment as oe

    f = tmp_path / "equipment" / "e.json"
    f.parent.mkdir()
    data = {"common_name": "Sherman", "EquipmentID": "E"}
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(oe, "_load_equipment_record", return_value=data),
        mock.patch.object(oe, "_openserp_recently_searched", return_value=False),
        mock.patch.object(oe, "_usable_entity_name", return_value=True),
        mock.patch(
            "src.enrichment.equipment_images.record_scope", return_value="specific"
        ),
        mock.patch("src.extraction.equipment_identity.SPECIFIC", "specific"),
        mock.patch.object(oe, "_search_entity", return_value=True),
        mock.patch("src.utils.record_delta.persist_delta", return_value=False),
    ):
        assert oe._process_equipment_file(f, "http://x", object()) is False
    # the refusal itself is alerted centrally (update_refused); the site adds no second alert
    assert "openserp.equipment_write_failed" not in caplog.text


def test_openserp_source_section_write_failed_is_observe_error(caplog, tmp_path):
    from src.enrichment import openserp_enrichment as oe

    f = tmp_path / "source_sections" / "s.json"
    f.parent.mkdir()
    data = {"operation": {"name": "Cobra"}}
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(oe, "_openserp_recently_searched", return_value=False),
        mock.patch.object(oe, "_search_entity", return_value=True),
        mock.patch("src.utils.record_delta.persist_delta", return_value=False),
    ):
        assert oe._process_one_source_section(f, data, "http://x", object()) is False
    assert "openserp.source_section_write_failed" not in caplog.text


def test_openserp_silent_passes_are_counted(caplog):
    from src.enrichment import openserp_enrichment as oe

    with (
        caplog.at_level(logging.INFO),
        mock.patch(
            "src.utils.url_registry.finalize_searched", side_effect=OSError("x")
        ),
        mock.patch(
            "src.utils.search_cache._get_backend", side_effect=RuntimeError("table")
        ),
    ):
        oe._finalize_url(
            "http://a",
            mock.Mock(final_url="", wayback_ts="", http_status=200),
            True,
            "c",
        )
        oe._cache_url_verdict("http://a", "REJECT")
    assert _lines(caplog, "openserp.finalize_url_failed")
    assert _lines(caplog, "openserp.verdict_cache_write_failed")


def test_openserp_prewrite_guard_failing_open_is_observed(caplog):
    from src.enrichment import openserp_enrichment as oe

    with (
        caplog.at_level(logging.INFO),
        mock.patch(
            "src.utils.file_lock._validate_entity", side_effect=RuntimeError("x")
        ),
    ):
        assert oe._validate_before_write({}, "people") is True
    _assert_error(caplog, "openserp.prewrite_guard_unavailable", "entity=people")


# --------------------------------------------------------------------------- equipment


def test_equipment_refine_failed_names_the_event_and_what_to_do(caplog):
    from src.extraction import equipment as eq

    class Bad:
        def extract_json(self, *a, **k):
            raise RuntimeError("x")

    event = {"Event": {"EventID": "EV1"}}
    with caplog.at_level(logging.INFO):
        eq._refine_equipment_item({"name": "M4", "original_text": "t"}, event, Bad())
    line = _assert_error(
        caplog, "equipment.refine_failed", "event_id=EV1", "Re-run Phase 2"
    )
    assert "item=M4" in line


def test_equipment_broad_failed_has_ids_and_note(caplog):
    from src.extraction import equipment as eq

    class Bad:
        def extract_json(self, *a, **k):
            raise RuntimeError("x")

    event = {"Event": {"EventID": "EV2"}}
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        eq._extract_equipment_broad_one({}, event, Bad())
    _assert_error(caplog, "equipment.broad_failed", "event_id=EV2", "re-run Phase 2")


def test_equipment_whole_event_empty_is_observe_error(caplog):
    from src.extraction import equipment as eq

    event = {"Event": {"EventID": "EV3", "Sub-events": []}}
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(
            eq, "_extract_equipment_broad_one", side_effect=ValueError("x")
        ),
    ):
        assert eq._extract_equipment_broad(event, object()) == []
    _assert_error(caplog, "equipment.broad_event_failed", "event_id=EV3")


def test_equipment_media_search_failures_are_counted(caplog):
    from src.extraction import equipment as eq

    with (
        caplog.at_level(logging.INFO),
        mock.patch("subprocess.run", side_effect=FileNotFoundError()),
    ):
        assert eq._run_openserp_search("q") == []
    assert _lines(caplog, "equipment.media_search_failed")


# --------------------------------------------------------------------------- weather_central


def test_weather_unreadable_registry_fails_loud_not_empty(caplog, tmp_path):
    from src.extraction._entity_common import load_processed_registry

    (tmp_path / ".processed_events.json").write_text("{not json")
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        load_processed_registry(tmp_path, "weather")
    _assert_error(caplog, "record.corrupt", "Restore it from S3")


def test_weather_place_index_failure_is_observed(caplog, tmp_path):
    from src.extraction import weather_central as wc

    with (
        caplog.at_level(logging.INFO),
        mock.patch(
            "src.extraction.places._build_place_name_index", side_effect=OSError("x")
        ),
    ):
        assert wc._build_places_name_index(tmp_path) == {}
    _assert_error(caplog, "weather.place_index_failed", "WITHOUT PlaceIDs")


# --------------------------------------------------------------------------- enrich_places


def test_enrich_places_corrupt_file_is_counted(caplog, tmp_path):
    from src.extraction import enrich_places as ep

    f = tmp_path / "p.json"
    f.write_text("{broken")
    with caplog.at_level(logging.INFO):
        assert ep.enrich_place(f, object()) is False
    line = _lines(caplog, "places.enrich_file_unreadable")[0]
    assert "file=p.json" in line


# --------------------------------------------------------------------------- people_groups


def test_groups_empty_response_has_ids_and_note(caplog):
    from src.extraction import people_groups as pg
    from src.grok_client import current_book

    class Empty:
        def extract_json(self, *a, **k):
            return None

    event = {"Event": {"EventID": "EV4"}}
    tok = current_book.set("BookX")
    try:
        with caplog.at_level(logging.INFO):
            assert (
                pg._call_groups_grok("p", Path("c-event.json"), event, Empty()) is None
            )
    finally:
        current_book.reset(tok)
    _assert_error(
        caplog, "groups.empty_response", "event_id=EV4", "book=BookX", "re-run Phase 2"
    )


# --------------------------------------------------------------------------- grok_client


def test_grok_concat_json_unrecoverable_has_a_note(caplog):
    import src.grok_client as gc

    client = object.__new__(gc.GrokClient)
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(client, "_decode_all_objects", return_value=([], True)),
    ):
        assert client._merge_concatenated_json("x{") is None
    _assert_error(
        caplog,
        "grok.concat_json_unrecoverable",
        "Re-run the phase",
        "reason=no_objects",
    )


# --------------------------------------------------------------------------- batch_parallel


def test_batch_entity_write_blocked_is_not_indexed(caplog, tmp_path):
    from src.extraction import batch_parallel as bp

    index: dict = {}
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(bp, "write_json_with_lock", return_value=False),
    ):
        out = bp._get_or_create_entity(
            "k", {}, index, tmp_path, lambda o: {"name": "n"}, "PersonID"
        )
    assert out == (None, None, None)
    assert index == {}  # a file that was never written is never indexed
    _assert_error(caplog, "entity.write_blocked", "BLOCKED")


def test_batch_entity_write_error_is_observe_error(caplog, tmp_path):
    from src.extraction import batch_parallel as bp

    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(bp, "write_json_with_lock", side_effect=OSError("disk")),
    ):
        out = bp._get_or_create_entity("k", {}, {}, tmp_path, lambda o: {}, "PersonID")
    assert out == (None, None, None)
    _assert_error(caplog, "entity.write_failed", "err=OSError", "re-run Phase 2")


def test_batch_path_escape_is_observe_error(caplog, tmp_path):
    from src.extraction import batch_parallel as bp

    outside = tmp_path / "outside"
    outside.mkdir()
    d = tmp_path / "people"
    d.mkdir()
    (d / "k.json").symlink_to(outside / "x.json")
    with caplog.at_level(logging.INFO):
        out = bp._get_or_create_entity(
            "k", {}, {"k": "k.json"}, d, lambda o: {}, "PersonID"
        )
    assert out[0] is None
    _assert_error(caplog, "entity.read_refused_path_escape", "symlink")


def test_batch_corrupt_indexed_entity_is_observe_error(caplog, tmp_path):
    from src.extraction import batch_parallel as bp

    (tmp_path / "k.json").write_text("{bad")
    with caplog.at_level(logging.INFO):
        bp._get_or_create_entity(
            "k", {}, {"k": "k.json"}, tmp_path, lambda o: {}, "PersonID"
        )
    _assert_error(caplog, "entity_index.load_skipped", "dropped=1")


def test_batch_unreadable_index_is_observe_error(caplog, tmp_path):
    from src.extraction._entity_common import load_json_index

    f = tmp_path / "index.json"
    f.write_text("{bad")
    from src.utils.entity_index import EntityIndexIncomplete

    with caplog.at_level(logging.INFO):
        with pytest.raises(EntityIndexIncomplete):
            load_json_index(f, "people")
    _assert_error(caplog, "record.corrupt", "duplicate")
    assert load_json_index(tmp_path / "none.json", "people") == {}


def test_batch_relationship_unreadable_endpoint_is_counted(caplog, tmp_path):
    from src.extraction import batch_parallel as bp

    with caplog.at_level(logging.INFO):
        bp._add_relationship(tmp_path / "a.json", tmp_path / "b.json", "near")
    assert _lines(caplog, "entity.relationship_endpoint_unreadable")


def test_batch_dropped_seids_are_reported(caplog, tmp_path):
    from src.extraction import batch_parallel as bp

    response = {"people": [{"sub_event_id": "nope", "people": [{"name": "x"}]}]}
    with caplog.at_level(logging.INFO):
        out = bp._process_batch_response(
            response,
            "people",
            "people",
            lambda o: "k",
            lambda o: {},
            tmp_path,
            {},
            "PersonID",
            {"S1": {"Sub-event_summary": "s"}},
            "EV",
            "name",
            {},
            "sub_event_ids",
        )
    assert out["count"] == 0
    assert _lines(caplog, "xref.seid_dropped")


# --------------------------------------------------------------------------- events


def test_events_blocked_save_reports_failure(caplog, tmp_path):
    from src.extraction import events as ev

    parsed = tmp_path / "ch1-parsed.json"
    parsed.write_text("{}")
    with (
        caplog.at_level(logging.INFO),
        mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False),
    ):
        assert (
            ev._save_event_output({"Event": {"EventID": "EV"}}, parsed, tmp_path)
            is None
        )
    _assert_error(caplog, "events.save_blocked", "event_id=EV", "re-run Phase 2")


def test_events_blocked_accepted_answer_is_not_cached(tmp_path):
    from src.extraction import events as ev

    cache = mock.Mock()
    with (
        mock.patch.object(ev, "_save_event_output", return_value=None),
        mock.patch.object(ev, "_cache_answer", cache),
    ):
        assert (
            ev._save_accepted({}, tmp_path / "p.json", tmp_path, 1, object(), ())
            is None
        )
    cache.assert_not_called()


def test_events_paragraph_range_invalid_is_observe_error(caplog):
    from jsonschema import ValidationError

    from src.extraction import events as ev

    parsed = {"paragraphs": [{"paragraph_number": i} for i in range(1, 4)]}
    response = {"Event": {"Sub-events": [{"paragraph_numbers": [90, 91, 92]}]}}
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(ev, "_valid_paragraph_set", return_value={1, 2, 3}),
        mock.patch.object(ev, "_cited_paragraph_numbers", return_value=[90, 91, 92]),
        pytest.raises(ValidationError),
    ):
        ev._validate_paragraph_range(response, parsed, 0)
    _assert_error(caplog, "events.paragraph_range_invalid", "attempt=1", "resubmitting")


def test_events_final_validation_failure_is_observe_error(caplog, tmp_path):
    from jsonschema import ValidationError

    from src.extraction import events as ev

    err = ValidationError("bad")
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(ev, "_try_fix_ulid_errors", return_value=None),
        pytest.raises(ValueError),
    ):
        ev._handle_validation_failure(
            {}, err, tmp_path / "c-parsed.json", tmp_path, "p", 2, 3
        )
    _assert_error(caplog, "events.validation_failed", "attempts=3")


# --------------------------------------------------------------------------- people / dates


def test_people_blocked_save_is_observed(caplog, tmp_path):
    from src.extraction import people as pe

    with (
        caplog.at_level(logging.INFO),
        mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False),
    ):
        pe._save_person_file(tmp_path / "p.json", {})
    _assert_error(caplog, "people.save_blocked", "file=p.json")


def test_people_all_attempts_failed_has_event_id(caplog, monkeypatch):
    from src.extraction import people as pe

    monkeypatch.delenv("PIPELINE_PHASE", raising=False)
    monkeypatch.setattr(pe, "create_people_prompt", lambda *a, **k: "prompt")

    class Bad:
        def extract_structured(self, **k):
            raise ValueError("x")

    with caplog.at_level(logging.INFO):
        out = pe._extract_people_for_sub_event(
            {"Sub-eventID": "S1"}, "EV5", "n", "Book", "a", "s", Bad(), 1
        )
    assert out is None
    _assert_error(caplog, "people.extract_failed", "event_id=EV5", "book=Book")


def test_dates_all_attempts_failed_has_event_id(caplog, monkeypatch, tmp_path):
    from src.extraction import dates as dt

    monkeypatch.delenv("PIPELINE_PHASE", raising=False)
    monkeypatch.setattr(dt, "create_date_prompt", lambda *a, **k: "prompt")

    class Bad:
        def extract_structured(self, *a, **k):
            raise ValueError("x")

    with caplog.at_level(logging.INFO):
        n = dt._extract_dates_for_sub_event(
            {"Sub-eventID": "S1"}, "EV6", "n", Bad(), tmp_path, {}, "Book", "a", "s", 1
        )
    assert n == 0
    _assert_error(caplog, "dates.extract_failed", "event_id=EV6", "book=Book")


# --------------------------------------------------------------------------- json_validator / supplemental / bios


def test_json_validator_write_blocked_returns_false(tmp_path):
    # the refusal itself is alerted centrally (file_lock write_json.update_refused)
    from src.utils import json_validator as jv

    with mock.patch.object(jv, "write_json_with_lock", return_value=False):
        assert jv.validate_and_write_json(tmp_path / "x.json", {"a": 1}) is False


def test_json_validator_raw_write_failure_is_observed(caplog, tmp_path):
    from src.utils import json_validator as jv

    with (
        caplog.at_level(logging.INFO),
        mock.patch("builtins.open", side_effect=OSError("disk full")),
        pytest.raises(OSError),
    ):
        jv.validate_and_write_json(tmp_path / "y.json", {"a": 1}, use_lock=False)
    _assert_error(caplog, "json_validator.write_failed", "err=OSError")


def test_supplemental_blocked_write_is_observe_error(caplog, tmp_path):
    from src.extraction import supplemental_advanced as sa

    with (
        caplog.at_level(logging.INFO),
        mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False),
    ):
        assert (
            sa._save_enriched_data(tmp_path / "s.json", {}, 2, entity="bibliography")
            is False
        )
    _assert_error(
        caplog, "supplemental.enrichment_write_blocked", "BLOCKED", "file=s.json"
    )


def test_biographies_unit_validation_error_is_counted(caplog):
    from src.extraction import enrich_biographies as eb

    with caplog.at_level(logging.INFO):
        assert eb._validate_and_canonicalize_unit(_Boom(), "4th Division") is None
    assert _lines(caplog, "biographies.unit_validation_failed")


def test_biographies_unit_validation_lets_batch_collection_propagate():
    from src.extraction import enrich_biographies as eb
    from src.grok_client import BatchModeCollecting

    class Collect:
        def chat_completion(self, *a, **k):
            raise BatchModeCollecting()

    with pytest.raises(BatchModeCollecting):
        eb._validate_and_canonicalize_unit(Collect(), "4th Division")


def test_biographies_person_validation_failure_is_observe_error(caplog, tmp_path):
    from src.extraction import enrich_biographies as eb

    f = tmp_path / "p.json"
    f.write_text("{}")
    person = {"name": "A B"}
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(
            eb, "_load_person_for_enrichment", return_value=(person, "A B", {})
        ),
        mock.patch.object(eb, "_run_enrichment_steps", return_value=True),
        mock.patch.object(eb, "_source_award_citations"),
        mock.patch.object(eb, "_derive_and_validate_title_memberships"),
        mock.patch(
            "src.utils.wikimedia_client.lookup_was_transient", return_value=False
        ),
        mock.patch("src.extraction.people.Person", side_effect=ValueError("bad")),
        mock.patch("src.utils.file_lock.write_json_with_lock") as write,
    ):
        assert eb.enrich_person_biography(f, object()) is False
    write.assert_not_called()
    _assert_error(caplog, "biographies.validation_failed", "file=p.json", "NOT saved")


def test_biographies_blocked_group_write_is_not_a_link(caplog, tmp_path):
    from src.extraction import enrich_biographies as eb

    g = tmp_path / "g.json"
    g.write_text(json.dumps({"members": []}))
    with (
        caplog.at_level(logging.INFO),
        mock.patch("src.utils.file_lock._guarded_save", return_value=False),
    ):
        # the guard alerts the refusal centrally (file_lock); the caller only reports "not linked"
        assert eb._add_member_to_group(g, "P1", "A B", {}) is False


# --------------------------------------------------------------------------- nominatim / maps


def test_nominatim_shared_cache_write_failure_is_counted(caplog):
    from src.enrichment import nominatim_geocode as ng
    from src.enrichment.places_grok_geocode import GeocodeResult

    res = GeocodeResult(found=True, confidence=0.9, note="n", source="osm")
    with (
        caplog.at_level(logging.INFO),
        mock.patch(
            "src.utils.search_cache._get_backend", side_effect=RuntimeError("x")
        ),
    ):
        ng._shared_put("ident", res)
    assert _lines(caplog, "geocode.shared_cache_write_failed")


def test_external_maps_page_outage_is_unknown_not_a_rejection():
    import pytest

    from src.extraction import search_external_maps as sem

    with (
        mock.patch.object(sem, "_host_gate", return_value="ok"),
        mock.patch("src.utils.url_hygiene.safe_get", side_effect=RuntimeError("x")),
        pytest.raises(sem.VerificationUnavailable),
    ):
        sem._download_page("http://x", 5)


def test_a_blocked_new_person_is_not_indexed_or_counted(tmp_path, monkeypatch):
    from src.extraction import people

    monkeypatch.setattr(people, "_enrich_person_phase2", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock", lambda *a, **k: False
    )
    index: dict = {}
    created = people._create_new_person(
        {"name": "A B"},
        tmp_path,
        index,
        "A B",
        "a b",
        "01ARZ3NDEKTSV4RRFFQ69G5FAV",
        None,
    )
    assert created is False and index == {}
