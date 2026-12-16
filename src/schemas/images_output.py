"""Strict output schema for image files (output/images/*.json).

Images are media records (photos/diagrams) discovered in sources, linked to the entity
graph via Event/Place/Date mention IDs. Previously there was NO enforced output schema for
image records (and the historical extraction-time image schema did not match real records) —
this closes that gap so image records are version-gated like every other entity.
"""

from src.schemas import (
    METADATA_PROPERTIES,
    entity_version,
    make_nullable,
    ulid_field,
    url_field,
)

IMAGES_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("images"),
    "title": "Images Output File",
    "type": "object",
    "required": ["ImageID"],
    "additionalProperties": False,
    "properties": {
        **METADATA_PROPERTIES,
        "ImageID": ulid_field(),
        "image_title": make_nullable("string"),
        "image_type": make_nullable("string"),
        "content_type": make_nullable("string"),
        "resource_type": make_nullable("string"),
        "source": make_nullable("string"),
        "url": make_nullable("string"),
        "local_copy": make_nullable("string"),
        "url_capture_date": make_nullable("string"),
        "license": make_nullable("string"),
        # the chapter's copyright_date (parsed-file meta), kept beside `license`; null when unstated
        "copyright_date": make_nullable("string"),
        "description": make_nullable("string"),
        "extracted_date": make_nullable("string"),
        # Entity-graph links (nullable — an image may not resolve to all of them)
        "EventID": ulid_field(nullable=True),
        "Event_Name": make_nullable("string"),
        "SourceSectionID": ulid_field(nullable=True),
        "Sub-eventID": ulid_field(nullable=True),
        "Sub-event_Name": make_nullable("string"),
        "place_name": make_nullable("string"),
        "PlaceID": ulid_field(nullable=True),
        "date": make_nullable("string"),
        "DateID": ulid_field(nullable=True),
        # 2.34 (owner 2026-12-16): the DATE OF THE ACTION the image illustrates and how it was
        # found, strongest first: caption (the caption names it) | image_text (written in the
        # image, read by vision) | nearby_text (the closest dated paragraph of its sub-event) |
        # sub_event_range | event_range. NOT when the photo was taken (that is dateCreated).
        # date_end closes a range; date_source_text is the verbatim text the date came from and
        # date_paragraph its paragraph (provenance).
        "date_end": make_nullable("string"),
        "date_basis": {
            "type": ["string", "null"],
            "enum": [
                "caption",
                "image_text",
                "nearby_text",
                "sub_event_range",
                "event_range",
                None,
            ],
        },
        "date_source_text": make_nullable("string"),
        "date_paragraph": {"type": ["integer", "null"], "minimum": 0},
        # 2.34: how the place was found: caption (the caption / title names it) | sub_event_only
        # (the sub-event mentions one place)
        "place_basis": {
            "type": ["string", "null"],
            "enum": ["caption", "sub_event_only", None],
        },
        # 2.34: a date WRITTEN in the image (vision, verbatim): {text, source}
        "date_in_image": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "text": {"type": "string"},
                "source": {"type": "string"},
            },
            "required": ["text"],
        },
        # Grok-vision captioning pass (optional; present when images.vision_caption is on).
        "caption_confidence": {"type": ["number", "null"]},
        "caption_method": make_nullable("string"),
        "needs_review": {"type": ["boolean", "null"]},
        # Captioner's own map/photo/diagram verdict (kept so it is not silently discarded).
        "vision_classification": make_nullable("string"),
        # Map-vs-image decision (2.28, src/extraction/media_classify). map_check: not_map | map |
        # pending_vision (ambiguous non-ibiblio image awaiting the Phase 3 Grok-vision check).
        # map_check_basis: ibiblio_url | vision_required | grok_vision. When vision finds a map the
        # Map entity is created and superseded_by_map_id points at it (provenance both ways).
        "map_check": {
            "type": ["string", "null"],
            "enum": ["not_map", "map", "pending_vision", None],
        },
        "map_check_basis": make_nullable("string"),
        "is_map": {"type": ["boolean", "null"]},
        "map_vision_checked_at": make_nullable("string"),
        # Undecided vision attempts; at the cap the image goes to a human (needs_review).
        "map_vision_attempts": {"type": ["integer", "null"], "minimum": 0},
        # Phase 3 runs in which the image host did not answer (429/5xx/timeout): not a vision
        # attempt; at the cap the image goes to a human (needs_review). Task 1.2f, 2026-11-18.
        "host_unavailable_runs": {"type": ["integer", "null"], "minimum": 0},
        "superseded_by_map_id": ulid_field(nullable=True),
        # 2.33: the map-vs-image decision was handed to a person (attempt cap, host never
        # answers, rejected URL); image_map_vision skips the image until a person clears it
        "map_vision_needs_human": {"type": ["boolean", "null"]},
        # 2.34: Phase 3 runs in which the vision CALL failed (no answer; not an attempt), and when
        # an image handed to a person without any Grok answer was given back to vision (once)
        "map_vision_call_failures": {"type": ["integer", "null"], "minimum": 0},
        "map_vision_released_at": make_nullable("string"),
        # --- schema.org ImageObject/MediaObject-aligned additive fields (adopted 2026-10-27; see
        # docs/current/design/SCHEMA_ORG_REVIEW.md §5). All nullable; our strict idiom. Existing
        # url/local_copy/license/description/SourceSectionID(=isBasedOn)/PlaceID/url_capture_date
        # /extracted_date/caption_confidence/needs_review are KEPT (no schema.org equivalent for the
        # last two). ---
        # contentUrl / thumbnailUrl (schema.org): the canonical content URL vs a thumbnail, distinct
        # from our ingestion `url`/`local_copy`.
        "contentUrl": url_field(nullable=True),
        "thumbnailUrl": url_field(nullable=True),
        # Licensing (schema.org ImageObject + Google Images): richer than the single `license` string.
        "creditText": make_nullable("string"),
        "copyrightNotice": make_nullable("string"),
        "copyrightHolder": make_nullable("string"),
        "acquireLicensePage": url_field(nullable=True),
        # contentLocation (schema.org): the PLACE the image DEPICTS, as a typed PlaceID link (M3/M5
        # compute this). Distinct from the top-level PlaceID (the place the image is tied to by its text).
        "contentLocation": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "PlaceID": ulid_field(nullable=True),
                "name": make_nullable("string"),
            },
        },
        # dateCreated / datePublished (schema.org): when the photo was TAKEN / first PUBLISHED —
        # historically meaningful + DISTINCT from our ingestion dates (url_capture_date/extracted_date).
        # null-over-guess (rarely known precisely).
        "dateCreated": make_nullable("string"),
        "datePublished": make_nullable("string"),
        # caption (schema.org): the display caption text (the figure caption as shown). Our vision
        # caption lives via description + caption_confidence; this is the source-shown caption.
        "caption": make_nullable("string"),
        # Media technical metadata (schema.org ImageObject): width/height in px, MIME, EXIF bag.
        "width": {"type": ["integer", "null"], "minimum": 0},
        "height": {"type": ["integer", "null"], "minimum": 0},
        "encodingFormat": make_nullable("string"),
        "exifData": {"type": ["object", "null"]},
    },
}
