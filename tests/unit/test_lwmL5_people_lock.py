"""L5: person enrichment runs outside the file lock; a post-merge validation failure alerts
with the PersonID and leaves the stored file unchanged."""

import json
from unittest.mock import patch

from src.extraction import people


def _rec(pid="01HZZZZZZZZZZZZZZZZZZZZZZZ"):
    return {"name": "John Smith", "PersonID": pid}


def test_enrichment_runs_without_lock_and_invalid_merge_alerts(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps(_rec()))
    before_text = f.read_text()
    held = []

    def fake_enrich(view, client, prefetched=False):
        # the lock file must not be held during enrichment
        held.append(any(p.suffix == ".lock" for p in tmp_path.iterdir()))
        view["rank"] = "Colonel"

    with (
        patch.object(people, "_enrich_person_phase2", side_effect=fake_enrich),
        patch.object(people, "_validate_person_or_alert", return_value=False),
    ):
        ok = people._update_existing_person(f, _rec(), "John Smith", "x", None)
    assert ok is False
    assert held == [False]
    assert f.read_text() == before_text


def test_validation_alert_carries_person_id():
    with (
        patch.object(people, "Person", side_effect=ValueError("bad")),
        patch.object(people, "observe_error") as oe,
    ):
        assert (
            people._validate_person_or_alert({"PersonID": "PID1"}, "w", "f.json")
            is False
        )
    assert oe.call_args.kwargs["person_id"] == "PID1"
