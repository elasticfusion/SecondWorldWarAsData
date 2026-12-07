"""Review follow-ups: one shared id-alignment rule for both batch routes, and a cap on
re-asking a schema-invalid structured answer."""

from unittest import mock

import pytest
from pydantic import BaseModel

import src.grok_client as gc
from src.utils import batch_api as ba


class Out(BaseModel):
    n: int


@pytest.fixture
def client(tmp_path):
    c = gc.GrokClient(tmp_path)
    c.batch_mode = True
    c._batch_collector = ba.BatchCollector()
    return c


# --- shared alignment rule ---------------------------------------------------------------------


def test_requires_id_alignment_rule():
    assert ba.requires_id_alignment([("a", "translation")], "phase2_x.py")
    assert ba.requires_id_alignment([("a", "events"), ("b", "vision")], "")
    assert ba.requires_id_alignment([("a", "events")], "phase3_enrich.py")
    assert not ba.requires_id_alignment([("a", "events"), ("b", "people")], "phase1.py")


def test_both_routes_use_the_shared_rule(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    import ecs_entrypoint as ecs

    captured = {}

    def fake_map(submitted, ordered, batch_id, strict=False):
        captured["strict"] = strict
        return mock.Mock(mapped={})

    monkeypatch.setattr(ecs, "_map_batch_results", fake_map)
    monkeypatch.setattr(ecs, "_current_phase_script", "phase2_script.py")
    monkeypatch.setattr(ecs, "_populate_cache", lambda *a, **k: 0)
    monkeypatch.setattr(ecs, "_check_batch_answers", lambda *a, **k: None)
    monkeypatch.setattr(
        ecs, "_submitted_from_local_metrics", lambda b: [("r1", "translation")]
    )
    monkeypatch.setattr(ba, "retrieve_results_ordered", lambda k, b: [])
    monkeypatch.setattr(ba, "verify_served_models", lambda *a, **k: None)
    monkeypatch.setattr(gc, "GrokClient", mock.Mock())
    monkeypatch.setattr(ecs.Path, "mkdir", lambda *a, **k: None)
    ecs._cache_batch_answers("b1")
    assert captured["strict"] is True  # Phase 2 + translation: never by position

    monkeypatch.setattr(
        ecs, "_submitted_from_local_metrics", lambda b: [("r1", "events")]
    )
    ecs._cache_batch_answers("b1")
    assert captured["strict"] is False


# --- structured re-ask cap ---------------------------------------------------------------------


def _bad(client):
    key = client.cache_key_for("P", None, "places")
    client._get_cache("places")[key] = '{"n": "x"}'
    return key


def test_invalid_structured_is_reasked_once_then_kept_and_alerted_once(client):
    key = _bad(client)
    with mock.patch.object(gc, "observe_error") as err:
        with pytest.raises(Exception):
            client.extract_structured("P", Out, cache_type="places")
        assert key not in client._get_cache("places")  # first: evicted for one re-ask
        assert not err.called
        for _ in range(3):  # the re-ask came back invalid again, every later round too
            _bad(client)
            with pytest.raises(Exception):
                client.extract_structured("P", Out, cache_type="places")
            assert key in client._get_cache("places")  # kept as evidence, no re-ask
    assert err.call_count == 1
    assert err.call_args.args[:2] == ("grok", "structured_invalid")
    assert err.call_args.kwargs["cache_type"] == "places"
    assert err.call_args.kwargs["schema"] == "Out"
