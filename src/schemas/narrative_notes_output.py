"""Permissive output schema for narrative-note records (output/narrative_notes/*.json).

A narrative note is a POINTER record, one per footnote/endnote of a chapter (2.27, owner 2026-12-16),
written by ``footnote_notes.pointer_record`` in Phase 2: where the note is (book / chapter / number /
paragraph / page), what it annotates (EventID + Sub-eventID of the narrative sub-event), where its full
text is (``NoteSubEventID``: the Sub-eventID of its sub-event in ``<chapter>-notes-event.json``, which is
also this record's ``NarrativeNoteID``) and which bibliography records it cites (``BibliographyIDs``).
Records of 2.26 (written by Phase 3 for a not_citation bibliography record) carry ``text``. Enforced: the
record's own id and the types of the fields the writers set. Open (additionalProperties true)
otherwise, so a field a writer adds later is not refused; tighten once the stored shapes are audited.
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
        "text": {
            "type": "string"
        },  # 2.26 only: a pointer record holds no text of its own
        # 2.27: the pointer fields
        "kind": {
            "type": ["string", "null"],
            "enum": ["citation", "prose", "hybrid", None],
        },
        "NoteSubEventID": ulid_field(nullable=True),
        "NoteEventID": ulid_field(nullable=True),
        "EventID": ulid_field(nullable=True),
        "Sub-eventID": ulid_field(nullable=True),
        "paragraph_number": {"type": ["integer", "null"]},
        "page_number": {"type": ["integer", "null"]},
        "BibliographyIDs": {"type": ["array", "null"], "items": ulid_field()},
        "book": {"type": ["string", "null"]},
        "chapter": _NULLABLE_SCALAR,
        "reference_type": {"type": ["string", "null"]},
        "reference_number": _NULLABLE_SCALAR,
        "source_url": {"type": ["string", "null"]},
        "mentions": {"type": "array", "items": {"type": "object"}},
        "origin": {"type": "string"},
    },
}
