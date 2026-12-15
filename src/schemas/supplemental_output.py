"""Permissive output schema for supplemental-material container files (output/supplemental/*.json).

The only writer today is ``src.extraction.supplemental_advanced`` (``_save_enriched_data``), which
reads and writes whatever container the file holds. ``_extract_materials_from_data`` documents the
two shapes it handles:

  * an object ``{"materials": [<material>, ...], ...}`` (the current shape), or
  * a legacy sub-event object / array of them, each carrying ``Supplemental_Material`` (or the
    legacy plural ``Supplemental_Materials``).

This schema therefore ENFORCES ONLY types (containers must be arrays of objects; the reference
fields MaterialID / EventID / Sub-eventID are plain nullable strings, because output/supplemental
had no schema before and stored containers may hold "" / placeholder / lower-case ids; the ULID
check lives at extraction: ``json_schemas.SUPPLEMENTAL_SCHEMA`` and
``supplemental._resolve_reference_id``) and is open (additionalProperties true) everywhere else:
the per-material fields (citation, copyright_status, source_metadata ...) are extractor output
that ``json_schemas.SUPPLEMENTAL_SCHEMA`` already validates at extraction time. Tighten it field by
field once the stored shapes are audited; never narrow it blind (that would refuse real records).
"""

from src.schemas import METADATA_PROPERTIES, entity_version

# legacy-tolerant reference id: any string or null (see module docstring)
_REF_ID = {"type": ["string", "null"]}

_MATERIAL = {
    "type": "object",
    "properties": {
        "MaterialID": _REF_ID,
        "EventID": _REF_ID,
        "Sub-eventID": _REF_ID,
        "citation": {"type": ["object", "null"]},
        "source_metadata": {"type": ["object", "null"]},
    },
    "additionalProperties": True,
}

_MATERIALS = {"type": "array", "items": _MATERIAL}

SUPPLEMENTAL_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("supplemental"),
    "title": "Supplemental Output File",
    # object (current) or array of legacy sub-event objects; `properties` applies to objects only
    # and `items` to arrays only (JSON Schema ignores a keyword for the other type).
    "type": ["object", "array"],
    "properties": {
        **METADATA_PROPERTIES,
        "EventID": _REF_ID,
        "Sub-eventID": _REF_ID,
        "materials": _MATERIALS,
        "Supplemental_Material": _MATERIALS,
        "Supplemental_Materials": _MATERIALS,
    },
    "items": {
        "type": "object",
        "properties": {
            "EventID": _REF_ID,
            "Sub-eventID": _REF_ID,
            "Supplemental_Material": _MATERIALS,
            "Supplemental_Materials": _MATERIALS,
        },
        "additionalProperties": True,
    },
    "additionalProperties": True,
}
