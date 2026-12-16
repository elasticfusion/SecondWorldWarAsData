"""The fields of a web photo on an entity record's ``images[]`` (written by
src/enrichment/web_photos: an OpenSERP image search, every photo confirmed by Grok vision; owner
2026-11-23). One definition, shared by every entity that holds photos - equipment, people,
places, people_groups - so the four never drift apart. All nullable (older entries lack them).
"""

import re

from src.schemas import enum_field, make_nullable, ulid_field

# the tagged checksum a photo record is keyed by (``photo_records.record_name`` names its file); the
# one definition, light enough for the dedup UI Lambda to import without the record-lock module
SHA256_TAGGED = re.compile(r"sha256:([0-9a-f]{64})")

WEB_PHOTO_PROPERTIES = {
    "url": make_nullable("string"),  # the image file's URL
    "local_path": make_nullable(
        "string"
    ),  # its stored copy (output/photos/files/<sha256>.<ext>)
    "source": make_nullable("string"),
    "caption": make_nullable("string"),  # read from the page it is on
    # whether Grok vision confirmed the image shows the subject, and the check's state
    "vision_verified": {"type": ["boolean", "null"]},
    "vision_check": enum_field(["pending", "verified", "rejected"], nullable=True),
    "vision_reason": make_nullable("string"),
    "vision_checked_at": make_nullable("string"),
    "phash": make_nullable(
        "string"
    ),  # perceptual hash (duplicate rejection across sites)
    "candidate_source": make_nullable("string"),  # openserp | wikipedia | legacy
    # provenance: the page the photo is on, when it was taken, the kept page, the photo's bytes
    "source_page_url": make_nullable("string"),
    "candidate_added_at": make_nullable("string"),
    "page_sha256": make_nullable("string"),
    "sha256": make_nullable("string"),
    # Grok vision: a 1939-1945 photograph? and the copyright basis (owner: assumed public domain)
    "period_photo": enum_field(["yes", "no", "unsure"], nullable=True),
    "copyright_status": make_nullable("string"),
    # the evidence behind that assumption (src/enrichment/photo_licence): where the photo came
    # from (us_government / wikimedia / book / unknown), the source's domain and, for Wikimedia,
    # the licence its file page states. The assumption itself stays (owner rule 2026-11-23).
    "licence_evidence": {
        "type": ["object", "null"],
        "properties": {
            "basis": {"type": "string"},
            "source_domain": make_nullable("string"),
            "licence_text": make_nullable("string"),
        },
        "additionalProperties": False,
    },
    # a kept photo whose period flag is "unsure" (or whose record needs a human look): why
    "needs_review": {"type": ["boolean", "null"]},
    "review_reason": make_nullable("string"),
    # the photo's own record (output/photos/records/<sha256>.json) and, for a figure printed in
    # an ingested book, its images record (the bytes stay in output/images/files: no second copy)
    "PhotoID": ulid_field(nullable=True),
    "ImageID": ulid_field(nullable=True),
    "copyright_date": make_nullable("string"),
}

# One photo record per stored file (output/photos/records/<sha256>.json), written by
# src/utils/photo_records: everything known about the file, and every entity it depicts.
DEPICTS_ITEM = {
    "type": "object",
    "properties": {
        "PersonID": ulid_field(nullable=True),
        "GroupID": ulid_field(nullable=True),
        "PlaceID": ulid_field(nullable=True),
        "EquipmentID": ulid_field(nullable=True),
        "name_as_captioned": make_nullable("string"),
        "position": {
            "type": ["integer", "null"]
        },  # 1-based, left to right, when captioned
    },
    "additionalProperties": False,
}
PHOTO_RECORD_VERSION = "1"
# every page the photo was found on, with the licence evidence that page gave (the record's own
# top-level fields are the first finder's; a second finder adds a source, never replaces one)
SOURCE_ITEM = {
    "type": "object",
    "properties": {
        "url": make_nullable("string"),
        "source_page_url": make_nullable("string"),
        "source": make_nullable("string"),
        "caption": make_nullable("string"),
        "page_sha256": make_nullable("string"),
        "found_at": make_nullable("string"),
        "licence_evidence": WEB_PHOTO_PROPERTIES["licence_evidence"],
    },
    "additionalProperties": False,
}
# the stored file: always output/photos/files/<sha256>.<ext> (a book figure keeps its copy in
# output/images/files and has no photo record; legacy unit-patch paths never get one)
PHOTO_FILE_PATH_PATTERN = r"^output/photos/files/[0-9a-f]{64}\.[a-z0-9]{2,5}$"
PHOTO_RECORD_SCHEMA = {
    "type": "object",
    "required": ["PhotoID", "sha256", "local_path", "depicts", "_schema_version"],
    "properties": {
        **{
            k: v
            for k, v in WEB_PHOTO_PROPERTIES.items()
            if k not in ("PhotoID", "ImageID", "needs_review", "review_reason")
        },
        "PhotoID": ulid_field(),
        "sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        "local_path": {"type": "string", "pattern": PHOTO_FILE_PATH_PATTERN},
        "needs_review": {"type": ["boolean", "null"]},
        "review_reason": make_nullable("string"),
        "depicts": {"type": "array", "items": DEPICTS_ITEM},
        "sources": {"type": "array", "items": SOURCE_ITEM},
        "_schema_version": {"type": "string"},
        "recorded_at": make_nullable("string"),
    },
    "additionalProperties": False,
}
