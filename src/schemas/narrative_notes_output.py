"""Permissive output schema for narrative-note records (output/narrative_notes/*.json).

A narrative note is a not_citation footnote moved out of ``output/bibliography/`` by
``bibliography_resolver._narrative_note`` (the only writer): its text plus the provenance of where it
was found (book / chapter / reference / source_url / mentions). Enforced: the record's own id
(``NarrativeNoteID``, the ULID of the bibliography record it came from, or a fresh one) and the
types of the fields the writer always sets. Open (additionalProperties true) otherwise, so a field
the writer adds later is not refused; tighten once the stored shapes are audited.
"""

from src.schemas import METADATA_PROPERTIES, entity_version, ulid_field

_NULLABLE_SCALAR = {"type": ["string", "integer", "null"]}

NARRATIVE_NOTES_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("narrative_notes"),
    "title": "Narrative Note Output File",
    "type": "object",
    "required": ["NarrativeNoteID"],
    "additionalProperties": True,
    "properties": {
        # _last_updated may be None when the source record had none; the guard re-stamps it
        **{k: v for k, v in METADATA_PROPERTIES.items() if k != "_last_updated"},
        "_last_updated": {"type": ["string", "null"]},
        "NarrativeNoteID": ulid_field(),
        "text": {"type": "string"},
        "book": {"type": ["string", "null"]},
        "chapter": _NULLABLE_SCALAR,
        "reference_type": {"type": ["string", "null"]},
        "reference_number": _NULLABLE_SCALAR,
        "source_url": {"type": ["string", "null"]},
        "mentions": {"type": "array", "items": {"type": "object"}},
        "origin": {"type": "string"},
    },
}
