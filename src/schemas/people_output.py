"""Strict output schema for people files (output/people/*.json)."""

from src.schemas import (
    EVENT_MENTIONS_SCHEMA,
    METADATA_PROPERTIES,
    date_field,
    entity_version,
    enum_field,
    make_nullable,
    ulid_field,
    url_field,
)
from src.schemas._common import IDENTIFIED_BY
from src.schemas.photo_fields import WEB_PHOTO_PROPERTIES

PEOPLE_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("people"),
    "title": "People Output File",
    "type": "object",
    "required": ["PersonID", "name"],
    "additionalProperties": False,
    "properties": {
        **METADATA_PROPERTIES,
        "PersonID": ulid_field(),
        "name": {"type": "string", "minLength": 1},
        # DEPRECATED (2.37): no longer written - a constant "English" said nothing; the write
        # guard and version_steps.drop_source_language drop it; a mention has its own language
        # (MENTION_LANGUAGE). Still accepted so a stored record from before stays valid.
        "source_language": make_nullable("string"),
        # 2.38 (owner 2026-12-16): the person's full name as a source gives it ("Barton" -> "Raymond
        # O. Barton"), with the page that gives it. ``name`` stays what the book says (and an alias).
        "full_name": make_nullable("string"),
        "full_name_source": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "source": make_nullable("string"),
                "page": make_nullable("string"),
                "page_title": make_nullable("string"),
            },
        },
        # 2.38: a fuller name ONE source gives for a book name that has no given name ("Barker" ->
        # "Bob Barker"): not the person's full name until a second source agrees or the identity
        # check passes (then it becomes full_name)
        "full_name_candidate": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "full_name": make_nullable("string"),
                "source": make_nullable("string"),
                "page": make_nullable("string"),
                "page_title": make_nullable("string"),
                "reason": make_nullable("string"),
            },
        },
        # 2.38: a TITLE used instead of a person ("Supreme Commander") is a person. ``identity``
        # "unknown_person": nobody could be named from the text; ``title`` is the post; ``side``
        # the side it served; ``heads_group`` the command it heads, when that group exists;
        # ``identified_by`` how (basis), the words that show it, and the RequestID of the Grok
        # request that answered, when one did.
        "identity": enum_field(["named", "unknown_person"], nullable=True),
        "title": make_nullable("string"),
        "heads_group": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "GroupID": ulid_field(),
                "group_name": make_nullable("string"),
                "basis": make_nullable("string"),
            },
        },
        "identified_by": IDENTIFIED_BY,
        "rank": make_nullable("string"),
        "nationality": make_nullable("string"),
        "side": enum_field(["allied", "axis", "neutral", "civilian"], nullable=True),
        "event_mentions": EVENT_MENTIONS_SCHEMA,
        "biographical_profile": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "birth_date": make_nullable("string"),
                "death_date": make_nullable("string"),
                "birth_place": make_nullable("string"),
                "death_place": make_nullable("string"),
                "family": {"type": ["array", "object", "string", "null"]},
                "nationality": make_nullable("string"),
                "nationality_served": make_nullable("string"),
                "role_type": make_nullable("string"),
                "primary_group_id": make_nullable("string"),
                "biographical_details": make_nullable("string"),
                "ranks": {
                    "type": ["array", "null"],
                    "items": {
                        "type": ["object", "string"],
                        "properties": {
                            "rank": {"type": "string"},
                            "date": make_nullable("string"),
                            "branch": make_nullable("string"),
                        },
                    },
                },
                "military_awards": {
                    "type": ["array", "null"],
                    "items": {
                        "type": ["object", "string"],
                        "properties": {
                            "award": {"type": "string"},
                            "class": make_nullable("string"),
                            "date_awarded": make_nullable("string"),
                            # Provenance of the citation page: the date it was truly fetched and
                            # the storage path of the preserved copy.
                            "retrieved_date": make_nullable("string"),
                            "preserved_path": make_nullable("string"),
                            # 2.35: the book's award list naming the person, "(P)" posthumous
                            "listed_in": {"type": ["object", "null"]},
                            "posthumous": {"type": ["boolean", "null"]},
                        },
                    },
                },
                "aliases": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "biography_sources": {
                    "type": ["array", "null"],
                    "items": {
                        "type": ["object", "string"],
                        "properties": {
                            "source": make_nullable("string"),
                            "page": make_nullable("string"),
                            "confidence": {"type": ["number", "string", "null"]},
                            "fields_sourced": {"type": ["array", "null"]},
                            # Provenance of an external (Wikipedia) bio: page title, retrieved
                            # date, and the rule that produced `confidence`.
                            "page_title": make_nullable("string"),
                            "retrieved_at": make_nullable("string"),
                            "confidence_basis": make_nullable("string"),
                            # Provenance: the sub-event this biographical fact was extracted from,
                            # so a bio claim traces into the event graph (filled at extraction).
                            "EventID": ulid_field(nullable=True),
                            "Sub_eventID": ulid_field(nullable=True),
                            # The bibliography entry backing this source WHEN it is a
                            # footnote/endnote citation — resolved in Phase 3 (join on
                            # Sub_eventID + the footnote reference_number to a bibliography
                            # mention). NOT filled at extraction: the extractor sees no footnote
                            # markers, so the model must not guess a BibliographyID.
                            "BibliographyID": ulid_field(nullable=True),
                            # 2.34: the source's whole answer; the fields it set first; per field
                            # the source whose top-level value it disagrees with (recorded, never
                            # resolved: owner 2026-12-15)
                            "values": {"type": ["object", "null"]},
                            "fields_set": {"type": ["array", "null"]},
                            "differs_from": {"type": ["object", "null"]},
                            # 2.36: the language of the source's text (English, German, ...; none for
                            # Wikidata's structured facts); a translated answer (values in
                            # English) keeps the start of its own text; an entry whose birth /
                            # death year disagrees with Wikidata's is flagged (recorded, never
                            # removed): TODO items 6, 10
                            "language": make_nullable("string"),
                            "translated": {"type": ["boolean", "null"]},
                            "original_excerpt": make_nullable("string"),
                            "identity_check": {"type": ["object", "null"]},
                        },
                    },
                },
                # 2.34: per source ("Grokipedia", "Wikipedia"; 2.36 "Wikidata", "Wikipedia
                # (native language)"): last asked, result, page
                "biography_lookups": {
                    "type": ["object", "null"],
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["asked_at", "result"],
                        "properties": {
                            "asked_at": {"type": "string"},
                            "result": {"enum": ["found", "not_found", "failed"]},
                            "page": make_nullable("string"),
                        },
                    },
                },
                "units_served": {
                    "type": ["array", "null"],
                    "items": {
                        "type": ["object", "string"],
                        "properties": {
                            "unit": {"type": "string"},
                            "from": make_nullable("string"),
                            "to": make_nullable("string"),
                            "GroupID": make_nullable("string"),
                            # Structured unit fields the prompt emits (for later entity
                            # resolution); nullable/additive.
                            "designation": make_nullable("string"),
                            "echelon": make_nullable("string"),
                            "unit_number": make_nullable("string"),
                        },
                    },
                },
                "group_affiliations": {
                    "type": ["array", "null"],
                    "items": {
                        "type": "object",
                        "additionalProperties": True,
                        "properties": {
                            "group": {"type": "string"},
                            "GroupID": make_nullable("string"),
                            "group_kind": make_nullable("string"),
                            "implied_from_title": {"type": ["boolean", "null"]},
                            "date_verified": {"type": ["boolean", "null"]},
                            "as_of_source_date": make_nullable("string"),
                            "source_title": make_nullable("string"),
                            # 2.32: every title-membership answer (title_memberships): when it was
                            # asked, the answer, and the Grok model + RequestID behind it
                            "checked_at": make_nullable("string"),
                            "check_answer": make_nullable("string"),
                            "check_model": make_nullable("string"),
                            "check_request_id": make_nullable("string"),
                            # 2.34: a membership a biography source states, with its sentence
                            "role": make_nullable("string"),
                            "from": make_nullable("string"),
                            "to": make_nullable("string"),
                            "native_name": make_nullable("string"),
                            "abbreviations": {"type": ["array", "null"]},
                            "evidence": make_nullable("string"),
                            "source": make_nullable("string"),
                            "source_page": make_nullable("string"),
                        },
                    },
                },
                "education": {
                    "type": ["array", "null"],
                    "items": {
                        "type": ["object", "string"],
                        "properties": {
                            "degree": make_nullable("string"),
                            "institution": make_nullable("string"),
                            "year": {"type": ["number", "string", "null"]},
                        },
                    },
                },
                "wikipedia_url": url_field(nullable=True),
                "grokipedia_url": url_field(nullable=True),
            },
        },
        "aliases": {"type": ["array", "null"], "items": {"type": "string"}},
        "enrichment_status": enum_field(["enriched", "not_found"], nullable=True),
        "last_enrichment_search": date_field(nullable=True),
        "openserp_searched": {"type": ["boolean", "null"]},
        "openserp_searched_at": {"type": ["number", "string", "null"]},
        "oob_convergence_note": make_nullable("string"),
        "name_resolution": {"type": ["object", "null"]},
        "images": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "properties": {
                    # a web photo's fields (src/enrichment/web_photos; 2.28)
                    **WEB_PHOTO_PROPERTIES,
                    "url": {"type": "string"},
                    "title": make_nullable("string"),
                    "source": make_nullable("string"),
                    # Durable attribution: the ULID of the source_section this image came from
                    # (schemas evolve — nullable so pre-existing records remain valid).
                    "SourceSectionID": ulid_field(nullable=True),
                },
            },
        },
        "academic_references": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "title": make_nullable("string"),
                    "type": make_nullable("string"),
                    "source": make_nullable("string"),
                },
            },
        },
        "military_awards": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "title": make_nullable("string"),
                    "source": make_nullable("string"),
                },
            },
        },
    },
}
