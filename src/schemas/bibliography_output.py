"""Strict output schema for bibliography files (output/bibliography/*.json)."""

from src.schemas._common import SOURCE_LABEL_OBJECT
from src.schemas import (
    METADATA_PROPERTIES,
    QUALITY_FLAGS_PROPERTY,
    entity_version,
    enum_field,
    make_nullable,
    ulid_field,
)

# The ONLY form a bookseller listing may take (published on the site; the resolver builds it from
# the ASIN alone). (?![\s\S]) rather than $: Python's $ also matches before a trailing newline.
_BOOKSELLER_URL = r"^https://www\.amazon\.com/dp/[A-Z0-9]{10}(?![\s\S])"

# what can be wrong with a copy (D7: copy_issues; src/enrichment/copy_issues)
COPY_ISSUES = (
    "missing_pages",
    "illegible",
    "incomplete",
    "damaged",
    "wrong_edition",
    "wrong_document",
    "other",
)

BIBLIOGRAPHY_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("bibliography"),
    "title": "Bibliography Output File",
    "type": "object",
    "required": ["BibliographyID", "title"],
    "additionalProperties": False,
    "properties": {
        **METADATA_PROPERTIES,
        **QUALITY_FLAGS_PROPERTY,
        "BibliographyID": ulid_field(),
        # 2.31: the BibliographyIDs of records combined into this one (they cited the same
        # footnote text); a reference to one of them resolves to this record
        "merged_from": {
            "type": ["array", "null"],
            "items": ulid_field(),
            "uniqueItems": True,
        },
        "title": {"type": "string"},
        "alt_title": make_nullable("string"),
        "citation": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "author": {"type": ["array", "null"], "items": {"type": "string"}},
                "title": make_nullable("string"),
                "alt_title": make_nullable("string"),
                "publisher": make_nullable("string"),
                "publication_date": make_nullable("string"),
                "first_edition_date": make_nullable("string"),
                "publication_location": make_nullable("string"),
                "publication_country": make_nullable("string"),
                "isbn": make_nullable("string"),
                "isbn_edition": make_nullable("string"),
                "pages": make_nullable("string"),
                "volume": make_nullable("string"),
                "edition": make_nullable("string"),
                "translator": make_nullable("string"),
                "periodical_name": make_nullable("string"),
                "alt_periodical_name": make_nullable("string"),
                "document_type": make_nullable("string"),
                "author_death_date": make_nullable("string"),
            },
        },
        "availability": enum_field(
            ["online", "offline", "archive", "local", "unknown"], nullable=True
        ),
        # Provenance bag written by the resolver: prov keys from the biblio-note resolver + a
        # structured findings list. additionalProperties:true because the prov keys vary by source
        # type; this is internal provenance metadata. The keys that are PUBLISHED or relied on are
        # modeled: a bookseller listing (a pointer to buy, never an online copy; the URL is the
        # canonical https://www.amazon.com/dp/<ASIN> only, so a malformed or foreign URL cannot
        # reach the site) and when the listing search last ran.
        "source_metadata": {
            "type": ["object", "null"],
            "additionalProperties": True,
            "properties": {
                # 2.40: an exact download (exact_download): a NARA PDF built from scans keeps each
                # scan (url, size, sha256) and the approved scan-list fingerprint
                "download": {
                    "type": ["object", "null"],
                    "additionalProperties": True,
                    "properties": {
                        "scans": {
                            "type": ["array", "null"],
                            "maxItems": 25,
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "url": {"type": "string"},
                                    "size": {"type": "integer"},
                                    "sha256": {
                                        "type": "string",
                                        "pattern": "^[0-9a-f]{64}$",
                                    },
                                },
                            },
                        },
                        "manifest_sha256": {
                            "type": ["string", "null"],
                            "pattern": "^([0-9a-f]{64})?$",  # "" when none was found
                        },
                    },
                },
                "findings": {
                    "type": ["array", "null"],
                    "items": {
                        "type": "object",
                        "additionalProperties": True,
                        "properties": {
                            "url": make_nullable("string"),
                            "source": make_nullable("string"),
                            "kind": enum_field(["bookseller"], nullable=True),
                            # an Internet Archive copy: fully downloadable, or borrow-only
                            "access": enum_field(["download", "borrow"], nullable=True),
                        },
                        # a bookseller finding is held to the same URL rule as bookseller[]
                        "if": {
                            "properties": {"kind": {"const": "bookseller"}},
                            "required": ["kind"],
                        },
                        "then": {
                            "properties": {
                                "url": {"type": "string", "pattern": _BOOKSELLER_URL},
                                "source": {"enum": ["amazon"]},
                            },
                            "required": ["url", "source"],
                        },
                    },
                },
                "bookseller": {
                    "type": ["array", "null"],
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["url", "source", "kind"],
                        "properties": {
                            "url": {
                                "type": "string",
                                "pattern": _BOOKSELLER_URL,
                            },
                            "source": {"type": "string", "enum": ["amazon"]},
                            "kind": {"type": "string", "enum": ["bookseller"]},
                        },
                    },
                },
                "bookseller_searched_at": make_nullable("integer"),
            },
        },
        "resource_urls": {
            "type": ["array", "null"],
            "items": {"type": "string"},
        },
        "archive_reference_number": make_nullable("string"),
        "archive_physical_address": make_nullable("string"),
        # the NARA record group number (D12, owner 2026-11-25); archive_reference_number keeps the
        # full reference (the entry / box / file a pull needs)
        "record_group": {"type": ["integer", "null"], "minimum": 1, "maximum": 999},
        # a person's notes on a copy's problems (D7, src/enrichment/copy_issues): which copy (an
        # online URL or the held copy's key), what is wrong, who noted it and when (the note_id is
        # its copynote# row: the note's provenance)
        "copy_issues": {
            "type": ["array", "null"],
            "maxItems": 100,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["note_id", "copy", "issues", "noted_by", "noted_on"],
                "properties": {
                    "note_id": {"type": "string"},
                    "copy": {"type": "string", "maxLength": 2000},
                    "issues": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "enum": list(COPY_ISSUES)},
                    },
                    "pages": {"type": ["string", "null"], "maxLength": 40},
                    "note": {"type": ["string", "null"], "maxLength": 500},
                    "noted_by": {"type": "string", "maxLength": 60},
                    "noted_on": {"type": "string"},
                },
            },
        },
        # every edition of the cited work found (D13-Q4 / D13-Q5, src/enrichment/book_editions): an
        # ISBN belongs to the edition it was found on; cited = the edition of the citation's year
        "editions": {
            "type": ["array", "null"],
            "maxItems": 60,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["found_in", "found_at"],
                "properties": {
                    "found_in": {
                        "type": "string",
                        "enum": ["held", "online", "open_library", "amazon"],
                    },
                    "source_url": {"type": ["string", "null"], "maxLength": 500},
                    "title": {"type": ["string", "null"], "maxLength": 300},
                    "publisher": {"type": ["string", "null"], "maxLength": 300},
                    "year": {
                        "type": ["integer", "null"],
                        "minimum": 1500,
                        "maximum": 2100,
                    },
                    "publish_date": {"type": ["string", "null"], "maxLength": 300},
                    "isbn_10": {
                        "type": ["array", "null"],
                        "maxItems": 5,
                        "items": {"type": "string", "pattern": "^[0-9]{9}[0-9X]$"},
                    },
                    "isbn_13": {
                        "type": ["array", "null"],
                        "maxItems": 5,
                        "items": {"type": "string", "pattern": "^[0-9]{13}$"},
                    },
                    "edition_name": {"type": ["string", "null"], "maxLength": 300},
                    "physical_format": {"type": ["string", "null"], "maxLength": 300},
                    "pages": {
                        "type": ["integer", "null"],
                        "minimum": 1,
                        "maximum": 100000,
                    },
                    "found_at": {"type": "integer"},
                    "cited": {"type": ["boolean", "null"]},
                },
            },
        },
        # how it was found: written in the citation's reference, or inferred by a pattern
        "record_group_source": {
            "type": ["string", "null"],
            "enum": ["cited", "pattern", None],
        },
        "license": make_nullable("string"),
        "license_notes": make_nullable("string"),
        # "rule": copyright_calculator wrote the licence (a re-run may replace it); else decided
        # elsewhere (a person, the title pages, extraction) and never replaced by the rule
        "license_origin": enum_field(["rule"], nullable=True),
        "copyright_status": {
            "type": ["object", "null"],
            "properties": {
                "status": make_nullable("string"),
                "author_death_date": make_nullable("string"),
                "determination_basis": make_nullable("string"),
                "jurisdiction": make_nullable("string"),
                # where the author's death date came from: Open Library (url of the author
                # record) or Grok (model); "asked_at" says when
                "death_date_source": {
                    "type": ["object", "null"],
                    "properties": {
                        "source": enum_field(["open_library", "grok"], nullable=True),
                        "url": make_nullable("string"),
                        "model": make_nullable("string"),
                        "cache_type": make_nullable("string"),
                        "death_date": make_nullable("string"),
                        "asked_at": make_nullable("string"),
                    },
                },
            },
        },
        "source_qualification": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "description": (
                "QUALIFICATION (how a source qualifies for an asserted fact), NOT "
                "veracity. Two orthogonal axes + derivation provenance. Rating ladder: "
                "NARA/archival -> primary/contemporaneous = HIGH; densely-footnoted "
                "secondary -> secondary/dense = MED-HIGH; book w/ bibliography, few "
                "footnotes -> secondary/light = MED; bare web citing nothing -> "
                "secondary|tertiary/none = LOW; Grok fact with no cited URL -> unknown "
                "(flagged, untrusted) = LOWEST. See SOURCE_QUALIFICATION_DESIGN.md + "
                "URL_SOURCED_ENRICHMENT_DESIGN.md."
            ),
            "properties": {
                # Axis 1 — relationship to the event.
                "source_type": enum_field(
                    ["primary", "secondary", "tertiary", "reference", "unknown"],
                    nullable=True,
                ),
                # Axis 2a — proximity (meaningful for primary).
                "proximity": enum_field(
                    [
                        "participant",
                        "witness",
                        "contemporaneous",
                        "recollection",
                        "n/a",
                    ],
                    nullable=True,
                ),
                # Axis 2b — evidentiary support / footnote-apparatus (secondary/tertiary).
                "evidentiary_support": enum_field(
                    ["dense", "light", "none", "n/a"], nullable=True
                ),
                # Derivation provenance — so the qualifier signal is itself trustworthy.
                "method": enum_field(
                    ["derived", "llm_assisted", "manual"], nullable=True
                ),
                "basis": make_nullable("string"),
                "confidence": enum_field(["high", "medium", "low"], nullable=True),
            },
        },
        # 2.42 (D8/D9): this cited source's sourcing label (src/extraction/source_label_step)
        "source_label": SOURCE_LABEL_OBJECT,
        "search_status": enum_field(
            [
                "resolved",
                "not_found",
                "pending",
                "unresolved",
                # Statuses the resolver legitimately produces (were missing -> blocked at write):
                "held_unprocessed",  # raw source on hand, not yet ingested
                "not_citation",  # the "citation" was prose, not a real source reference
                "reference_identified",  # archival ref known (a NARA RG, or a NARA entry with no scans), no copy online
            ],
            nullable=True,
        ),
        "search_source": make_nullable("string"),
        "download_status": enum_field(
            ["pending", "downloaded", "extracted", "gated", "skipped", "error"],
            nullable=True,
        ),
        "download_path": make_nullable("string"),
        # 2.32: the cited work is in the corpus (src/extraction/bibliography_corpus): the defining
        # copy we hold (a PDF first) and the notes whose links matched it
        "held_in_corpus": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["BookID", "book", "volume", "linked_at"],
            "properties": {
                "BookID": ulid_field(),
                "book": {"type": "string", "maxLength": 300},
                "volume": {"type": "string", "maxLength": 300},
                "format": {"type": ["string", "null"], "maxLength": 300},
                # plain text from the book's title pages: escape it wherever it is shown
                "edition": {"type": ["string", "null"], "maxLength": 300},
                "copyright_date": {"type": ["string", "null"], "maxLength": 300},
                "linked_at": {"type": "string", "maxLength": 64},
                "evidence": {
                    "type": "array",
                    "maxItems": 20,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "book": {"type": ["string", "null"], "maxLength": 300},
                            "chapter": {"type": ["string", "null"], "maxLength": 300},
                            "reference_number": {
                                "type": ["string", "null"],
                                "maxLength": 40,
                            },
                            # the link as found in the note: a web URL only
                            "url": {
                                "type": ["string", "null"],
                                "maxLength": 2048,
                                "pattern": "^[Hh][Tt][Tt][Pp][Ss]?://",
                            },
                        },
                    },
                },
            },
        },
        "mentions": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "additionalProperties": False,
                # No required keys yet: requiring one is a BREAKING step (version_steps) that
                # needs a release upgrade and a check of the stored records first (owner
                # question). A mention carries no id of its own (D38; stored ones are dropped by
                # version_steps.drop_mention_ids). EventID cannot be
                # required: a deterministic-pass note carries no event at write time.
                "properties": {
                    "EventID": ulid_field(),
                    # nullable like every other entity's mention (casualties/images): a citation
                    # is not always tied to one sub-event
                    "Sub-eventID": ulid_field(nullable=True),
                    # 2.40: the source_section the citing note belongs to (durable attribution)
                    "SourceSectionID": ulid_field(nullable=True),
                    # 2.39: deterministic_ids.book_id(book): the citing book's identity
                    "BookID": ulid_field(),
                    # 2.43: the footnote the mention was made from = the Sub-eventID of its
                    # sub-event in <chapter>-notes-event.json (deterministic_ids.footnote_id), and
                    # which of the footnote's citations it is when it holds several ("a", "b")
                    "NoteSubEventID": ulid_field(nullable=True),
                    "piece": {"type": ["string", "null"], "maxLength": 4},
                    # 2.43: an "Ibid." after a note of SEVERAL works is attached to the first
                    # work only (it does not say which): the mention says so
                    "ibid_ambiguous": {"type": ["boolean", "null"]},
                    "book": make_nullable("string"),
                    "chapter": make_nullable("string"),
                    "reference_type": make_nullable("string"),
                    "reference_number": make_nullable("string"),
                    "verbatim_reference": make_nullable("string"),
                    "source_url": make_nullable("string"),
                    "volume": make_nullable("string"),
                    "pages": make_nullable("string"),
                },
            },
        },
    },
}
