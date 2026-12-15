"""A person with more than one role is saved, every role kept (2026-12-09: Grok answered
pietro_badoglio's role_type as ['military_leader', 'political_leader'] and the record failed
validation - people.person_invalid - and was not saved)."""

import jsonschema
import pytest

from src.extraction.people import BiographicalProfile
from src.schemas.people_output import PEOPLE_OUTPUT_SCHEMA


@pytest.mark.parametrize(
    "value,stored",
    [
        (["military_leader", "political_leader"], "military_leader, political_leader"),
        (["military_leader", "military_leader", " "], "military_leader"),
        ([], None),
        ([None], None),
        ("civilian", "civilian"),
        (None, None),
    ],
)
def test_role_type_is_one_string_with_every_role(value, stored):
    assert BiographicalProfile(role_type=value).role_type == stored
    assert (
        BiographicalProfile(birth_place=value).birth_place == stored
    )  # one shared rule


def test_the_stored_value_passes_the_people_schema():
    bio = BiographicalProfile(role_type=["military_leader", "political_leader"])
    role_schema = PEOPLE_OUTPUT_SCHEMA["properties"]["biographical_profile"][
        "properties"
    ]["role_type"]
    jsonschema.validate(bio.role_type, role_schema)


# --- the record that is SAVED is fixed, not only the validated copy (review 2026-12-09) -------


def _record(**bio):
    return {
        "PersonID": "01M9CC4Q1CKGT76KCSXAX50GA2",
        "name": "Pietro Badoglio",
        "biographical_profile": bio,
    }


def test_the_saved_record_holds_text_not_the_list(monkeypatch):
    from src.extraction import people

    monkeypatch.setattr(people, "observe_error", lambda *a, **k: pytest.fail(k))
    rec = _record(
        role_type=["military_leader", "political_leader"],
        birth_place=["Grazzano Monferrato", "Italy"],
    )
    assert people._validate_person_or_alert(rec, "batch_apply", "pietro_badoglio.json")
    bio = rec["biographical_profile"]  # the dict the caller saves
    assert bio["role_type"] == "military_leader, political_leader"
    assert bio["birth_place"] == "Grazzano Monferrato, Italy"
    role_schema = PEOPLE_OUTPUT_SCHEMA["properties"]["biographical_profile"][
        "properties"
    ]
    jsonschema.validate(bio["role_type"], role_schema["role_type"])
    jsonschema.validate(bio["birth_place"], role_schema["birth_place"])


def test_a_list_for_a_code_or_date_field_is_not_guessed_and_still_alerts(monkeypatch):
    from src.extraction import people

    alerts = []
    monkeypatch.setattr(people, "observe_error", lambda *a, **k: alerts.append(a))
    rec = _record(nationality=["ITA", "FRA"])
    assert not people._validate_person_or_alert(rec, "batch_apply", "x.json")
    assert alerts and rec["biographical_profile"]["nationality"] == ["ITA", "FRA"]


def test_joining_is_logged_not_alerted(monkeypatch, caplog):
    import logging

    from src.extraction import people

    with caplog.at_level(logging.INFO):
        people._validate_person_or_alert(_record(role_type=["a", "b"]), "w", "f.json")
    assert "OBSERV people.text_list_joined status=ok" in caplog.text


def test_a_new_person_is_saved_with_text_too(tmp_path, monkeypatch):
    """A first-seen person goes through _create_new_person, not _validate_person_or_alert."""
    from src.extraction import people

    saved = {}
    monkeypatch.setattr(people, "_enrich_person_phase2", lambda *a, **k: None)
    monkeypatch.setattr(
        people, "_save_person_file", lambda f, p: saved.setdefault("p", p) or True
    )
    person = _record(role_type=["military_leader", "political_leader"])
    people._create_new_person(
        person,
        tmp_path,
        {},
        "Pietro Badoglio",
        "pietro badoglio",
        person["PersonID"],
        None,
    )
    assert saved["p"]["biographical_profile"]["role_type"] == (
        "military_leader, political_leader"
    )
