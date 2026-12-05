"""Regression tests: 4 CRITICAL schema-invalid-write bugs + the central write guard."""

import json
from unittest.mock import patch

import jsonschema

from src.schemas.bibliography_output import BIBLIOGRAPHY_OUTPUT_SCHEMA
from src.schemas.casualties_output import CASUALTIES_OUTPUT_SCHEMA
from src.schemas.images_output import IMAGES_OUTPUT_SCHEMA


def test_images_event_ctx_uses_null_not_empty_string():
    # was: EventID/Sub-eventID "" (fails nullable ULID). Now None.
    rec = {
        "ImageID": "01HX7YZABCDEFGHJKMNPQRSTVW",
        "EventID": None,
        "Sub-eventID": None,
    }
    jsonschema.validate(rec, IMAGES_OUTPUT_SCHEMA)


def test_images_caption_fields_are_schema_valid():
    rec = {
        "ImageID": "01HX7YZABCDEFGHJKMNPQRSTVW",
        "caption_confidence": 0.4,
        "caption_method": "grok_vision",
        "needs_review": True,
    }
    jsonschema.validate(rec, IMAGES_OUTPUT_SCHEMA)


def test_casualties_omits_event_context_without_real_event_id():
    cas = {
        "CasualtyID": "01HX7YZABCDEFGHJKMNPQRSTVW",
        "type": "KIA",
        "source": {"EventID": None, "Sub-eventID": None, "book": "b", "chapter": "c"},
    }
    jsonschema.validate(cas, CASUALTIES_OUTPUT_SCHEMA)  # no event_context key -> valid


def test_bibliography_mention_omits_non_ulid_ids():
    bib = {
        "BibliographyID": "01HX7YZABCDEFGHJKMNPQRSTVW",
        "title": "X",
        "mentions": [
            {"MentionID": "01HX7YZABCDEFGHJKMNPQRSTVW", "book": "b", "chapter": "c"}
        ],
    }
    jsonschema.validate(bib, BIBLIOGRAPHY_OUTPUT_SCHEMA)


# --- central write guard ---


def test_guard_blocks_schema_invalid_record(tmp_path):
    from src.utils.file_lock import write_json_with_lock

    pdir = tmp_path / "people"
    pdir.mkdir()
    # missing required 'name' -> blocked, not written
    write_json_with_lock(pdir / "bad.json", {"PersonID": "01HX7YZABCDEFGHJKMNPQRSTVW"})
    assert not (pdir / "bad.json").exists()


def test_guard_never_invents_an_empty_reference_id(tmp_path):
    """An empty EventID is a REFERENCE: a random ULID there would point at nothing. The guard
    leaves it as it is (the schema refuses the write) and says which field it was."""
    from src.utils.file_lock import write_json_with_lock

    idir = tmp_path / "images"
    idir.mkdir()
    with patch("src.utils.observe.observe_warn_counted") as warn:
        written = write_json_with_lock(
            idir / "i.json",
            {"ImageID": "01HX7YZABCDEFGHJKMNPQRSTVW", "EventID": ""},
            entity="images",
        )
    assert written is False and not (idir / "i.json").exists()
    assert any(c.kwargs.get("field") == "EventID" for c in warn.call_args_list)


def test_guard_fills_an_empty_mention_id(tmp_path):
    """A mention id is the mention's own identity, so an empty one is filled."""
    from src.utils.file_lock import _repair_empty_ulids

    rec = {"event_mentions": [{"MentionID": "", "EventID": ""}]}
    left = _repair_empty_ulids(rec)
    mention = rec["event_mentions"][0]
    assert mention["MentionID"] and mention["EventID"] == ""
    assert left == ["EventID"]


def test_guard_preserves_existing_valid_ulid(tmp_path):
    # must NOT regenerate a valid, already-present ULID (merge safety)
    from src.utils.file_lock import write_json_with_lock

    pdir = tmp_path / "people"
    pdir.mkdir()
    pid = "01HX7YZABCDEFGHJKMNPQRSTVW"
    write_json_with_lock(
        pdir / "p.json", {"PersonID": pid, "name": "Smith"}, entity="people"
    )
    assert json.loads((pdir / "p.json").read_text())["PersonID"] == pid


def test_guard_validation_is_unconditional(monkeypatch, tmp_path):
    """There is NO opt-out: a schema-invalid record is blocked even if the old
    WWII_WRITE_VALIDATION=off env is set (the escape hatch was removed)."""
    monkeypatch.setenv("WWII_WRITE_VALIDATION", "off")  # must have NO effect now
    from src.utils.file_lock import write_json_with_lock

    pdir = tmp_path / "people"
    pdir.mkdir()
    # Missing the mandatory 'name' (a non-PK required field) -> must be BLOCKED regardless of env.
    # (A missing PersonID would auto-heal; 'name' is unrecoverable without reanalysis, so it blocks.)
    write_json_with_lock(pdir / "x.json", {"rank": "General"}, entity="people")
    assert not (pdir / "x.json").exists()  # blocked — the guard cannot be disabled
