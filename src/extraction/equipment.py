"""Military equipment extraction from event data."""

import hashlib
import json
import math
import logging
import re
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field, ValidationError, field_validator

from src.extraction._entity_common import (
    load_processed_registry,
    save_processed_registry,
)
from src.grok_client import (
    BatchModeCollecting,
    GrokClient,
    current_book,
    for_chapter_book,
)
from src.schemas import entity_version as _entity_version
from src.utils.cache_identity import content_cache_key, strip_private
from src.utils.clock import utc_now_iso, utc_today_iso
from src.utils.entity_records import load_record, mention_sub_event, merge_mentions
from src.utils.file_lock import locked_json
from src.utils.http_pool import BROWSER_USER_AGENT
from src.utils.ids import new_ulid
from src.utils.json_io import ALERT, RAISE, read_json
from src.utils.paragraph_numbers import coerce_paragraph_numbers
from src.utils.json_validator import fix_invalid_ulids
from src.utils.drop_report import CODE, MODEL_OUTPUT, PROMPT_CONTRACT, report_drop
from src.utils.observe import (
    observe,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)
from src.utils.yield_observer import observe_extraction

logger = logging.getLogger(__name__)

# Schema version this module targets — derived from the central per-entity map.

SCHEMA_TARGET = _entity_version("equipment")


# Pydantic models for structured extraction
class UsingUnit(BaseModel):
    """Unit using equipment."""

    PeopleGroupID: str = Field(description="26-character ULID")
    name: str = Field(description="Unit name")


class UsingPerson(BaseModel):
    """Person using equipment."""

    PersonID: str = Field(description="26-character ULID")
    name: str = Field(description="Person name")


class SupportingUnit(BaseModel):
    """Supporting unit with equipment."""

    support_type: str = Field(
        description="Type: armor, naval, aircraft, artillery, etc."
    )
    PeopleGroupID: Optional[str] = Field(default=None, description="26-character ULID")
    unit_name: Optional[str] = Field(default=None, description="Unit name")
    EquipmentID: Optional[str] = Field(default=None, description="Equipment ULID")
    equipment_name: Optional[str] = Field(default=None, description="Equipment name")


class SupportingUnitInput(BaseModel):
    """LLM-provided supporting unit (resolved to IDs by _link_supporting_units)."""

    unit_name: Optional[str] = Field(default=None, description="Supporting unit name")
    support_type: Optional[str] = Field(
        default=None,
        description="The supporting unit's OWN arm (aircraft/artillery/armor/…)",
    )
    equipment_name: Optional[str] = Field(
        default=None, description="Equipment the supporting unit used (if named)"
    )


class EnvironmentalPerformanceInput(BaseModel):
    """How this equipment performed under a stated environmental/weather CONDITION, as the
    SOURCE narrates it (e.g. 'the M4 performed badly in sub-zero temperatures'). This is
    equipment-performance conditioned on weather/terrain — distinct from the ambient Weather
    entity (which records the event's weather state). Narrative-sourced; original_text
    mandatory for traceability."""

    condition: Optional[str] = Field(
        default=None,
        description="The condition (e.g. 'sub-zero temperatures', 'snow', 'bocage', 'mud')",
    )
    effect: Optional[str] = Field(
        default=None,
        description="The effect on performance (e.g. 'performed badly', 'track wear', 'engine overheating')",
    )
    original_text: Optional[str] = Field(
        default=None, description="Verbatim passage (REQUIRED for traceability)"
    )


class CrewAccountInput(BaseModel):
    """A crew member's firsthand account of operating this equipment, as the SOURCE
    narrates it. Narrative-sourced only — source tracking is mandatory: original_text
    (verbatim) + book identify the origin. PersonID is resolved from person_name."""

    person_name: Optional[str] = Field(default=None, description="Named crew member")
    role: Optional[str] = Field(
        default=None, description="e.g. commander, driver, gunner"
    )
    observations: Optional[str] = Field(
        default=None, description="What they reported about the equipment"
    )
    original_text: Optional[str] = Field(
        default=None, description="Verbatim passage (REQUIRED for traceability)"
    )
    book: Optional[str] = Field(default=None, description="Source book/title")


class RelatedEquipmentInput(BaseModel):
    """A relationship the SOURCE draws between this equipment and ANOTHER DISTINCT piece
    (its own record), e.g. predecessor/successor, or a distinct related configuration.
    Narrative-sourced only — original_text is required for traceability. Inline
    sub-designations (M4A1, 'up-gunned M4') are NOT related_equipment; they are variants.
    """

    relationship: str = Field(description="predecessor | successor | variant")
    name: str = Field(
        description="Name of the DISTINCT related equipment (e.g. 'M26 Pershing')"
    )
    basis: Optional[str] = Field(
        default=None,
        description="Short/verbatim reason the source relates them (e.g. '76mm gun vs "
        "the standard 75mm'). Null if the source just names the relation.",
    )
    original_text: Optional[str] = Field(
        default=None, description="Verbatim passage asserting the relationship"
    )


class PerformanceNotes(BaseModel):
    """Performance observations."""

    successes: List[str] = Field(default_factory=list)
    failures: List[str] = Field(default_factory=list)
    field_modifications: List[str] = Field(default_factory=list)


class MediaItem(BaseModel):
    """Media item (photo, video, audio, document)."""

    media_type: str = Field(description="photo, video, audio, document")
    url: str = Field(description="URL to media")
    title: Optional[str] = Field(default=None, description="Media title/caption")
    source: str = Field(description="wikipedia, commons, archive, etc.")
    license: Optional[str] = Field(default=None, description="License info")
    description: Optional[str] = Field(default=None, description="Media description")
    image_scope: str = Field(
        default="representative",
        description=(
            "representative = a generic/stock image illustrating the equipment TYPE "
            "(the DEFAULT — books routinely use stock photos; do NOT claim it depicts "
            "this event). documentary = the source EXPLICITLY asserts the image is of "
            "this specific event/engagement. Vision identifies the TYPE, never the event."
        ),
    )


class EquipmentMention(BaseModel):
    """Equipment mention in event."""

    book: Optional[str] = None
    author: Optional[str] = None
    series: Optional[str] = None
    chapter: Optional[str] = None
    paragraph_numbers: List[int] = Field(default_factory=list)
    variant_mentioned: Optional[str] = None
    context: Optional[str] = None
    original_text: Optional[str] = None
    operating_country: Optional[str] = Field(
        default=None, description="Who used it in this mention (per-mention operator)"
    )
    captured: bool = Field(
        default=False, description="Captured and used against its origin (per-mention)"
    )
    quantity: Optional[int] = Field(
        default=None, description="Exact count stated for this mention (per-mention)"
    )
    quantity_text: Optional[str] = Field(
        default=None, description="Verbatim count phrase (e.g. 'several') (per-mention)"
    )
    PlaceID: Optional[str] = Field(
        default=None, description="Linked place for this mention (denormalized)"
    )
    place_name: Optional[str] = Field(
        default=None, description="Place name for this mention (per-mention)"
    )
    assertion_source: Optional[str] = Field(
        default=None, description="narrative | media_narration (how presence asserted)"
    )
    EventID: str = Field(description="Links to Event.EventID")
    Event_Name: Optional[str] = None
    Sub_eventID: Optional[str] = Field(
        default=None,
        description="Links to Sub-eventID in Event.Sub-events[]; null when none",
    )
    Sub_event_Name: Optional[str] = None
    date: Optional[str] = None
    DateID: Optional[str] = Field(default=None, description="Links to date file")
    using_unit: Optional[UsingUnit] = None
    using_person: Optional[UsingPerson] = None
    supporting_units: List[SupportingUnit] = Field(default_factory=list)
    performance_notes: Optional[PerformanceNotes] = None
    media: List[MediaItem] = Field(
        default_factory=list, description="Photos, videos, documents"
    )


class Variant(BaseModel):
    """Equipment variant — managed INLINE in the same record file. May carry its own
    specifications/images (M4A1 vs M4A3E8 differ)."""

    variant_name: str
    differences: Optional[str] = None
    alternate_names: List[str] = Field(default_factory=list)
    specifications: Optional[Dict[str, Any]] = Field(
        default=None, description="This variant's own specs (if they differ)"
    )
    images: List[Dict[str, Any]] = Field(
        default_factory=list, description="This variant's own images"
    )


class ExternalDataPoint(BaseModel):
    """Single data point from external source."""

    field: str
    value: str
    verified: bool = False
    notes: Optional[str] = None


class ExternalSource(BaseModel):
    """External data source."""

    source_type: str = Field(description="museum, archive, reference, etc.")
    source_name: str
    url: str
    data_points: List[ExternalDataPoint] = Field(default_factory=list)


class ExternalData(BaseModel):
    """External supplemental data."""

    grokipedia_url: Optional[str] = None
    wikipedia_url: Optional[str] = None
    additional_sources: List[ExternalSource] = Field(default_factory=list)


class EquipmentExtraction(BaseModel):
    """LLM extraction output."""

    common_name: str = Field(description="Common name (e.g., 'Sherman', 'Tiger')")
    technical_identifier: Optional[str] = Field(
        default=None,
        description="Official designation (e.g., 'M4', 'Panzerkampfwagen VI')",
    )
    description: Optional[str] = Field(default=None, description="General description")
    alternate_names: List[str] = Field(default_factory=list)
    category: str = Field(
        description="armor, aircraft, naval, artillery, infantry_weapons, etc."
    )
    subcategory: Optional[str] = Field(
        default=None, description="e.g., medium_tank, fighter, destroyer"
    )
    country_of_origin: Optional[str] = Field(
        default=None,
        description=(
            "DESIGN/MANUFACTURE origin of this equipment TYPE — the country that "
            "built/designed it, NOT whoever is using it here (a Sherman is 'USA' "
            "even when used by the British). ISO 3166-1 alpha-3 (e.g., 'USA', "
            "'DEU', 'GBR', 'FRA', 'ITA', 'JPN', 'CAN')"
        ),
    )
    operating_country: Optional[str] = Field(
        default=None,
        description=(
            "Who was USING the equipment in THIS mention (may differ from origin: "
            "British using US Shermans -> 'GBR'; Germans using captured US gear -> "
            "'DEU'). ISO 3166-1 alpha-3. Per-mention, does NOT change the equipment "
            "type's identity."
        ),
    )
    captured: bool = Field(
        default=False,
        description=(
            "True if the equipment was CAPTURED and used against its origin (e.g. a "
            "German-operated captured US M10). Per-mention."
        ),
    )
    component: Optional[str] = Field(
        default=None,
        description=(
            "'ammunition' when this mention is the AMMUNITION of the weapon named by common_name "
            "(a component of the weapon designed to fire it). Per-mention."
        ),
    )
    component_name: Optional[str] = Field(
        default=None,
        description="The ammunition as written ('105-mm. high explosive'). Per-mention.",
    )
    quantity: Optional[int] = Field(
        default=None,
        description=(
            "Exact number of THIS equipment stated for THIS mention (e.g. '10 M4 "
            "Shermans' -> 10). Null if not an exact number (use quantity_text for "
            "vague counts)."
        ),
    )
    quantity_text: Optional[str] = Field(
        default=None,
        description=(
            "Verbatim count phrase exactly as the source states it (e.g. 'several', "
            "'a handful', 'about a dozen', or '10'). Preserves vague counts without "
            "fabricating a number. Null if no count is stated."
        ),
    )
    place_name: Optional[str] = Field(
        default=None,
        description=(
            "Where this equipment was, per THIS mention (e.g. 'the crossroads in "
            "Cherbourg'). Strongly preferred but optional. Linked to a PlaceID when "
            "resolvable."
        ),
    )
    assertion_source: Optional[str] = Field(
        default=None,
        description=(
            "How the source ASSERTS this equipment was present: 'narrative' (stated "
            "in the text) or 'media_narration' (a video/audio narration explicitly "
            "says so). Only create a mention when the source ASSERTS presence; "
            "ambient/stock footage that does not assert it must NOT be extracted."
        ),
    )
    presence: str = Field(
        default="present",
        description=(
            "Whether the source asserts this equipment was PRESENT, ABSENT, or in SHORTAGE: "
            "'present' (it was there/used), 'absent' (the source states it was NOT there / "
            "unavailable — e.g. 'not a single German plane', 'no supporting artillery'), "
            "'shortage' (present but insufficient — e.g. 'very few heavy weapons'), 'unknown' (the quote "
            "does not say; never invented as 'present'). An absent/"
            "shortage mention is a VALID equipment fact — do NOT drop it."
        ),
    )
    absence_reason: Optional[str] = Field(
        default=None,
        description=(
            "When presence is 'absent' or 'shortage', WHY: 'battlefield' (combat/air-superiority/"
            "suppression/destruction prevented it — e.g. 'not a single German plane'), 'logistics' "
            "(a supply/movement/scheduling failure — e.g. 'two AA gun battalions scheduled for D-Day "
            "could not come in until the following day'), or 'unstated' (absence asserted, cause not "
            "given). null when presence is 'present'. A 'logistics' absence is ALSO a logistics fact."
        ),
    )
    variants: List[Variant] = Field(default_factory=list)
    specifications: Optional[Dict[str, Any]] = Field(
        default=None, description="Technical specs"
    )
    using_unit_name: Optional[str] = Field(
        default=None, description="Unit using equipment"
    )
    using_person_name: Optional[str] = Field(
        default=None, description="Person using equipment"
    )
    performance_successes: List[str] = Field(default_factory=list)
    performance_failures: List[str] = Field(default_factory=list)
    field_modifications: List[str] = Field(default_factory=list)
    maintenance_issues: List[str] = Field(default_factory=list)
    variant_mentioned: Optional[str] = Field(
        default=None, description="Which variant in this event"
    )
    context: Optional[str] = Field(default=None, description="Brief situation summary")
    original_text: Optional[str] = Field(
        default=None, description="Text mentioning equipment"
    )
    paragraph_numbers: List[int] = Field(
        default_factory=list, description="Paragraph numbers where mentioned"
    )
    extended_text: Optional[str] = Field(
        default=None,
        description=(
            "Code-assembled 3-paragraph window (the reference paragraph plus the one "
            "before and after), verbatim from the source — attribution context + audit."
        ),
    )
    supporting_units: List["SupportingUnitInput"] = Field(
        default_factory=list,
        description=(
            "Supporting units in combined-arms ops (e.g. air support, artillery). Each "
            "has unit_name, support_type (the SUPPORTING unit's own arm — aircraft/"
            "artillery/armor — NOT this equipment's type), and the equipment it used."
        ),
    )
    related_equipment: List["RelatedEquipmentInput"] = Field(
        default_factory=list,
        description=(
            "Relationships the SOURCE draws between this equipment and another DISTINCT "
            "piece (predecessor/successor/variant). Only when the text asserts it. Do "
            "NOT list inline sub-designations here (M4A1, 'up-gunned M4' are variants)."
        ),
    )
    crew_accounts: List["CrewAccountInput"] = Field(
        default_factory=list,
        description=(
            "Firsthand crew accounts of operating this equipment that the SOURCE "
            "narrates. Each MUST carry original_text (verbatim) — source tracking is "
            "mandatory. Do not invent accounts."
        ),
    )
    environmental_performance: List["EnvironmentalPerformanceInput"] = Field(
        default_factory=list,
        description=(
            "How the equipment performed under weather/terrain CONDITIONS the SOURCE "
            "states (e.g. 'M4 performed badly in sub-zero temperatures'). Each MUST carry "
            "original_text. This is condition-linked PERFORMANCE — do NOT record the "
            "event's ambient weather here (that is the Weather entity's job)."
        ),
    )

    @field_validator("specifications", mode="before")
    @classmethod
    def validate_specifications(cls, v):  # pylint: disable=unused-argument
        """Convert string specifications to None."""
        _ = cls  # Used by decorator
        if isinstance(v, str):
            return None
        return v

    @field_validator("variants", mode="before")
    @classmethod
    def validate_variants(cls, v):  # pylint: disable=unused-argument
        """Convert string variants to empty list."""
        _ = cls  # Used by decorator
        if isinstance(v, str):
            return []
        if isinstance(v, list):
            # Filter out any string items
            return [item for item in v if isinstance(item, dict)]
        return v


def _load_json_files(
    directory: Path, skip_files: List[str]
) -> List[tuple[Path, Dict[str, Any]]]:
    """Load all JSON files from directory, skipping specified files.

    Un-loadable files are SKIPPED (control-flow unchanged) but now COUNTED: a silently-shrunk
    cross-ref index drops backlinks for every skipped entity, so N un-loadable files must be loud.
    The catch-all skip is raised DEBUG->WARNING per-file and an aggregate OBSERV
    equipment.index_load_skipped dropped=N is emitted when N>0. Fail-safe (never raises).
    """
    results: List[tuple[Path, Dict[str, Any]]] = []
    if not directory.exists():
        return results

    dropped = 0
    for json_file in directory.glob("*.json"):
        if json_file.name in skip_files:
            continue
        data = load_record(json_file, "equipment")  # corrupt: alerted once per file
        if data is None:
            dropped += 1
            continue
        results.append((json_file, data))

    if dropped > 0:
        observe(
            "equipment",
            "index_load_skipped",
            status="warn",
            dropped=dropped,
            dir=directory.name,
        )
    return results


def _build_people_index(output_root: Path) -> Dict[str, str]:
    """Build people name -> PersonID index."""
    people_dir = output_root / "people"
    skip_files = [
        "index.json",
        "duplicate_report.json",
        "not_duplicates.json",
        ".processed_events.json",
    ]

    index = {}
    for _, person_data in _load_json_files(people_dir, skip_files):
        if "PersonID" in person_data and "name" in person_data:
            index[person_data["name"]] = person_data["PersonID"]

    return index


def _build_groups_index(output_root: Path) -> Dict[str, str]:
    """Build group name -> GroupID index (includes aliases)."""
    groups_dir = output_root / "people_groups"
    skip_files = ["index.json", ".processed_events.json", "related_groups_report.json"]

    index = {}
    for _, group_data in _load_json_files(groups_dir, skip_files):
        group_id = group_data.get("GroupID") or group_data.get("PeopleGroupID")
        group_name = group_data.get("group_name") or group_data.get("name")

        if group_id and group_name:
            index[group_name] = group_id
            # Also index aliases
            for alias in group_data.get("aliases", []):
                index[alias] = group_id

    return index


def _build_dates_index(output_root: Path) -> Dict[str, Dict[str, str]]:
    """Build (EventID:Sub_eventID) -> DateID index."""
    dates_dir = output_root / "dates"
    skip_files = ["index.json"]

    index = {}
    for _, date_data in _load_json_files(dates_dir, skip_files):
        if "DateID" not in date_data:
            continue

        # Index by EventID + Sub_eventID for lookup
        for mention in date_data.get("event_mentions", []):
            if "EventID" in mention and "Sub_eventID" in mention:
                key = f"{mention['EventID']}:{mention['Sub_eventID']}"
                index[key] = {"DateID": date_data["DateID"]}

    return index


def load_entity_indices(output_root: Path) -> tuple[dict, dict, dict]:
    """Load entity indices from output directory.

    Returns:
        Tuple of (people_index, people_groups_index, dates_index)

    Raises:
        FileNotFoundError: If output_root doesn't exist
    """
    if not output_root.exists():
        raise FileNotFoundError(f"Output root directory not found: {output_root}")

    people_index = _build_people_index(output_root)
    people_groups_index = _build_groups_index(output_root)
    dates_index = _build_dates_index(output_root)

    logger.info(
        "Loaded %s people, %s groups, %s date mentions",
        len(people_index),
        len(people_groups_index),
        len(dates_index),
    )
    return people_index, people_groups_index, dates_index


def load_equipment_index(equipment_dir: Path) -> Dict[str, Path]:
    """Load equipment index mapping name to file path.

    Returns:
        Dict mapping common_name (and canonical_name, when it differs and is not already a key)
        to file path. The canonical key is what a later process matches a resolved identity on
        (named vessels match ONLY by canonical name): without it every Phase 2 resume would
        create a second record for the same ship.
    """
    index: Dict[str, Path] = {}
    if not equipment_dir.exists():
        return index

    canonical: Dict[str, Path] = {}
    for eq_file in sorted(equipment_dir.glob("*.json")):
        if eq_file.name in ("index.json", ".processed_events.json"):
            continue
        eq_data = load_record(eq_file, "equipment")  # corrupt: alerted once per file
        if eq_data is None:
            continue
        if "common_name" in eq_data:
            index[eq_data["common_name"]] = eq_file
        if eq_data.get("canonical_name"):
            canonical.setdefault(eq_data["canonical_name"], eq_file)

    for name, eq_file in canonical.items():
        index.setdefault(
            name, eq_file
        )  # a common_name key wins (that record IS the name)
    return index


def _verify_media_with_vision(
    image_data: bytes,
    equipment_name: str,
    equipment_category: str,
    media_title: str,
    grok_client: GrokClient,
) -> tuple[Optional[bool], str]:
    """Verify media relevance using Grok vision API.

    Returns ``(is_relevant, reason)``: True / False when vision (or the image check) decided;
    None when it could not decide (Grok error / no verdict) - retry, never reject.
    """
    import base64

    from src.utils.prompt_loader import render_prompt

    prepared, problem = _prepare_image_for_vision(image_data)
    if prepared is None:
        return False, problem
    prompt = render_prompt(
        "equipment_vision",
        equipment_name=equipment_name,
        equipment_category=equipment_category,
        image_title=media_title,
    )
    try:
        result = grok_client.extract_json_with_image_base64(
            prompt=prompt,
            image_base64=base64.b64encode(prepared).decode(),
            cache_type="vision_verification",
            temperature=0.0,
        )
    except BatchModeCollecting:
        raise
    except Exception as e:  # noqa: BLE001 - undecided, retried by the caller
        logger.warning("Vision verification failed: %s", e)
        result = None
    if isinstance(result, dict):
        verdict = result.get("is_relevant")
        reason = str(result.get("reason") or "Unknown")
        return (verdict if isinstance(verdict, bool) else None), reason
    # UNDECIDED (not a rejection): Grok errored or gave no verdict. The caller retries it (attempt
    # cap -> needs_review) instead of discarding a possibly correct image.
    return None, "Verification failed"


_VISION_MAX_MB = 5
# the only formats ever decoded from fetched bytes: an untrusted file that claims to be an image
# must not reach a decoder like EPS (which runs Ghostscript)
_DECODE_FORMATS = ["JPEG", "PNG", "GIF", "TIFF", "WEBP", "BMP"]
_VISION_MAX_PIXELS = (
    50_000_000  # decompression-bomb cap (held on Image.MAX_IMAGE_PIXELS too)
)


def _prepare_image_for_vision(image_data: bytes) -> tuple[Optional[bytes], str]:
    """Validate the image and make it vision-ready (PNG/JPEG/GIF, < _VISION_MAX_MB).
    Returns (bytes, "") or (None, reason) for an image that must be rejected."""
    from io import BytesIO

    from PIL import Image

    # Decompression-bomb defense: cap decoded pixels so a crafted tiny file that expands to a
    # huge raster raises DecompressionBombError. The cap MUST be held across the ENTIRE decode —
    # verify() AND the rasterizing convert()/resize() below (those fully decode pixels).
    _prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = 50_000_000
    try:
        img = Image.open(BytesIO(image_data), formats=_DECODE_FORMATS)
        img.verify()
        img = Image.open(
            BytesIO(image_data), formats=_DECODE_FORMATS
        )  # Reload after verify
        if img.width * img.height > _VISION_MAX_PIXELS:
            # Pillow only RAISES above 2x MAX_IMAGE_PIXELS (it warns between 1x and 2x): enforce
            # the cap explicitly before convert()/resize() rasterize it.
            observe_warn(
                "equipment", "image_bomb_rejected", err=f"{img.width}x{img.height}"
            )
            return None, f"Image rejected (too many pixels: {img.width}x{img.height})"
        if img.format not in ["PNG", "JPEG", "JPG", "GIF"]:
            logger.debug("Converting %s to PNG", img.format)
            buffer = BytesIO()
            img.convert("RGB").save(buffer, format="PNG")
            image_data = buffer.getvalue()
        image_data = _shrink_image(image_data)
    except Image.DecompressionBombError as e:
        observe_warn("equipment", "image_bomb_rejected", err=str(e)[:120])
        return None, f"Image rejected (decompression bomb): {e}"
    except Exception as e:  # noqa: BLE001 - any decode failure is an invalid image
        return None, f"Invalid image: {e}"
    finally:
        Image.MAX_IMAGE_PIXELS = _prev_max
    size_mb = len(image_data) / (1024 * 1024)
    if size_mb > _VISION_MAX_MB:
        return None, f"Image too large ({size_mb:.1f}MB)"
    return image_data, ""


def _shrink_image(image_data: bytes) -> bytes:
    """Downscale (PNG, LANCZOS) in 10% steps until under _VISION_MAX_MB or scale hits 0.1.
    Caller holds the decompression-bomb pixel cap."""
    from io import BytesIO

    from PIL import Image

    size_mb = len(image_data) / (1024 * 1024)
    if size_mb <= _VISION_MAX_MB:
        return image_data
    logger.debug("Resizing image (%.1fMB -> target <%dMB)", size_mb, _VISION_MAX_MB)
    img = Image.open(BytesIO(image_data), formats=_DECODE_FORMATS)
    scale = 0.7
    while size_mb > _VISION_MAX_MB and scale > 0.1:
        new_size = (int(img.width * scale), int(img.height * scale))
        buffer = BytesIO()
        img.resize(new_size, Image.Resampling.LANCZOS).save(
            buffer, format="PNG", optimize=True
        )
        image_data = buffer.getvalue()
        size_mb = len(image_data) / (1024 * 1024)
        scale -= 0.1
    return image_data


def _build_external_data(
    enriched: Dict[str, Any], equipment_data: Dict[str, Any]
) -> None:
    """Build/merge external_data from enrichment URLs.

    Creates external_data when absent and MERGES into it when already present (e.g. when
    Grokipedia enrichment created it earlier and a later Wikipedia text lookup needs to
    add wikipedia_url). Existing URL values are not overwritten — gap-fill only."""
    wiki_url = enriched.get("wikipedia_url")
    grok_url = enriched.get("grokipedia_url")
    if not (wiki_url or grok_url):
        return
    ext = equipment_data.get("external_data")
    if not isinstance(ext, dict):
        ext = {}
        equipment_data["external_data"] = ext
    if grok_url and not ext.get("grokipedia_url"):
        ext["grokipedia_url"] = grok_url
    if wiki_url and not ext.get("wikipedia_url"):
        ext["wikipedia_url"] = wiki_url


def _merge_enriched_data(
    equipment_data: Dict[str, Any], enriched: Dict[str, Any]
) -> None:
    """Merge enriched data into equipment data (don't overwrite existing)."""
    for key in ["description", "specifications", "alternate_names", "variants"]:
        if key in enriched and enriched[key]:
            if key not in equipment_data or not equipment_data[key]:
                equipment_data[key] = enriched[key]
                logger.debug("  Enriched %s: %s", key, type(enriched[key]).__name__)
    _build_external_data(enriched, equipment_data)
    _merge_source_tracked_reference(equipment_data, enriched)


def _merge_source_tracked_reference(
    equipment_data: Dict[str, Any], enriched: Dict[str, Any]
) -> None:
    """Populate enrichment-sourced reference facts (timeline / technical_evolution /
    logistics) and STAMP each with its source + source_url so even reference facts trace
    to where they came from. Gap-fill only (don't overwrite existing)."""
    source, source_url = _enrichment_source(enriched)
    # timeline + logistics are objects -> stamp source on the object
    for key in ("timeline", "logistics"):
        val = enriched.get(key)
        if isinstance(val, dict) and val and not equipment_data.get(key):
            val = {**val, "source": source, "source_url": source_url}
            equipment_data[key] = val
    # technical_evolution is a list of change records -> stamp source on each
    evo = enriched.get("technical_evolution")
    if isinstance(evo, list) and evo and not equipment_data.get("technical_evolution"):
        equipment_data["technical_evolution"] = [
            {**e, "source": source, "source_url": source_url}
            for e in evo
            if isinstance(e, dict)
        ]


def _enrichment_source(enriched: Dict[str, Any]) -> tuple:
    """Return (source_name, source_url) for provenance stamping based on which external
    URL the enrichment carried."""
    if enriched.get("grokipedia_url"):
        return "grokipedia", enriched["grokipedia_url"]
    if enriched.get("wikipedia_url"):
        return "wikipedia", enriched["wikipedia_url"]
    return "enrichment", None


def _apply_wikipedia_text_extract(
    equipment_data: Dict[str, Any], common_name: str
) -> Optional[Tuple[str, str]]:
    """Phase-2 Wikipedia TEXT for a SPECIFIC record. Reuses
    src/enrichment/equipment_wikipedia.search_equipment_wikipedia (the single source of the
    Wikipedia HTTP code). The article is kept ONLY if its text places the subject in WWII
    (owner rule: "world war" qualifies the TEXT, the JSON response): otherwise neither its URL
    nor its extract is stored and ``wikipedia_wwii_relevant`` is False. Gated on
    wikipedia_checked_at (a miss is stamped; a transient failure is not, so it retries).

    Returns (text, url) to ground the description, or None. Raises _SourceDeferred when
    Wikipedia could not be reached (the record is NOT stamped, so it is retried)."""

    if equipment_data.get("wikipedia_checked_at"):
        return _stored_wikipedia_text(equipment_data)

    result = _lookup_wikipedia_text(common_name)
    if result is None:
        raise _SourceDeferred(f"wikipedia: {common_name}")  # unknown, not a miss: retry
    equipment_data["wikipedia_checked_at"] = utc_today_iso()
    if not result.get("extract"):
        return None
    return _keep_if_wwii(
        equipment_data, common_name, result["extract"], result.get("wikipedia_url")
    )


def _stored_wikipedia_text(equipment_data: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """The (extract, url) already kept on a checked record, or None."""
    url = (equipment_data.get("external_data") or {}).get("wikipedia_url")
    text = equipment_data.get("wikipedia_extract")
    return (text, url) if text and url else None


def _lookup_wikipedia_text(common_name: str) -> Optional[Dict[str, Any]]:
    """search_equipment_wikipedia result; {} for a definite miss; None when the lookup failed or
    was transient (unknown - the caller must not stamp it as checked)."""
    from src.utils.wikimedia_client import EQUIPMENT, lookup_was_transient

    try:
        from src.enrichment.equipment_wikipedia import search_equipment_wikipedia

        result = search_equipment_wikipedia(common_name)
    except Exception as e:  # noqa: BLE001 - enrichment is best-effort, never block
        logger.debug("Wikipedia text lookup failed for %s: %s", common_name, e)
        return None
    if lookup_was_transient(EQUIPMENT, common_name, result):
        return None
    return result or {}


def _keep_if_wwii(
    equipment_data: Dict[str, Any],
    common_name: str,
    extract: str,
    wiki_url: Optional[str],
) -> Optional[Tuple[str, str]]:
    """Store the Wikipedia URL + extract only when the text places the subject in WWII."""
    from src.extraction.equipment_identity import mentions_wwii

    relevant = mentions_wwii(extract)
    equipment_data["wikipedia_wwii_relevant"] = relevant
    if not relevant or not wiki_url:
        observe_info(
            "equipment",
            "wikipedia_not_wwii",
            name=common_name,
            url=wiki_url,
            note="article text does not place it in WWII; not used",
        )
        return None
    # wikipedia_url lives ONLY under external_data (EQUIPMENT_OUTPUT_SCHEMA is
    # additionalProperties: False), matching the grokipedia_url convention.
    _build_external_data({"wikipedia_url": wiki_url}, equipment_data)
    equipment_data["wikipedia_extract"] = extract[:500]
    return extract, wiki_url


class _SourceDeferred(Exception):
    """An encyclopedia lookup failed TRANSIENTLY (outage / 429 / network): the record must not be
    stamped as enriched or checked, so the next run retries it (a miss would be permanent).
    """


def _grokipedia_article(
    equipment_data: Dict[str, Any], common_name: str
) -> Tuple[Optional[str], Optional[str]]:
    """(url, article text) - either may be None for a genuine miss. Raises _SourceDeferred when
    Grokipedia could not be reached or its page could not be read (unknown, not a miss).
    """
    from src.utils.search_cache import TRANSIENT

    try:
        from src.enrichment.grokipedia import (
            fetch_grokipedia_article_text,
            resolve_grokipedia_url_status,
        )

        grok_url = (equipment_data.get("external_data") or {}).get("grokipedia_url")
        if not grok_url:
            grok_url, transient = resolve_grokipedia_url_status(common_name)
            if transient:
                raise _SourceDeferred(f"grokipedia search: {common_name}")
        text = fetch_grokipedia_article_text(grok_url) if grok_url else None
    except (_SourceDeferred, BatchModeCollecting):
        raise
    except Exception as e:  # noqa: BLE001 - a parser bug is unknown, not a miss: retry
        observe_warn(
            "equipment",
            "grokipedia_error",
            name=common_name,
            err=type(e).__name__,
            note="Grokipedia lookup failed; the next run asks again",
        )
        raise _SourceDeferred(f"grokipedia error: {common_name}") from e
    if text is TRANSIENT:
        raise _SourceDeferred(f"grokipedia article: {grok_url}")
    return grok_url, (text if isinstance(text, str) and text else None)


def _apply_grokipedia_text(
    equipment_data: Dict[str, Any], common_name: str
) -> Optional[Tuple[str, str]]:
    """Phase-2 Grokipedia for a SPECIFIC record: resolve the article, fetch its TEXT, keep it
    only if the text places the subject in WWII (its URL goes to external_data.grokipedia_url).
    Returns (text, url) to ground the description, or None (null-over-fake). Raises
    _SourceDeferred when Grokipedia could not be reached."""
    from src.extraction.equipment_identity import mentions_wwii

    grok_url, text = _grokipedia_article(equipment_data, common_name)
    if not (grok_url and text):
        return None
    if not mentions_wwii(text):
        observe_info(
            "equipment",
            "grokipedia_not_wwii",
            name=common_name,
            url=grok_url,
            note="article text does not place it in WWII; not used",
        )
        return None
    _build_external_data({"grokipedia_url": grok_url}, equipment_data)
    return text, grok_url


_GROUNDING_CHARS = 6000  # source text handed to the description prompt


def _enrich_from_encyclopedias(
    equipment_data: Dict[str, Any], common_name: str, grok_client: GrokClient
) -> None:
    """Phase-2 TEXT enrichment of a SPECIFIC record (images are vision-checked in Phase 3).

    1. Grokipedia + Wikipedia article text, each kept only if it places the subject in WWII.
    2. The Grok description / specifications / timeline are written FROM that text and cite it
       (description_source_url; reference blocks stamped with source + source_url). With no
       qualifying text there is NO Grok description: facts with no source are not generated.
    Raises _SourceDeferred when either source was unreachable: nothing is generated from a
    partial view (the description would be written once, without the missing source).
    """
    sources = [
        s
        for s in (
            _apply_grokipedia_text(equipment_data, common_name),
            _apply_wikipedia_text_extract(equipment_data, common_name),
        )
        if s
    ]
    if not sources:
        observe_info(
            "equipment",
            "enrich_no_source",
            name=common_name,
            note="no WWII Grokipedia/Wikipedia text; description not generated",
        )
        return
    # an equal share per source: a cited source is never cut off entirely by the other one
    share = _GROUNDING_CHARS // len(sources)
    source_text = "\n\n".join(f"[{url}]\n{text[:share]}" for text, url in sources)
    primary_url = sources[0][1]
    logger.info("Enriching equipment data for: %s", common_name)
    enriched = _enrich_equipment_data(
        common_name,
        equipment_data.get("technical_identifier"),
        equipment_data["category"],
        grok_client,
        source_text=source_text,
        source_urls=[url for _text, url in sources],
    )
    if not enriched:
        return
    # cite the page the facts came from (the reference blocks are stamped from these keys)
    key = "grokipedia_url" if "grokipedia.com" in primary_url else "wikipedia_url"
    enriched[key] = primary_url
    had_description = bool(equipment_data.get("description"))
    _merge_enriched_data(equipment_data, enriched)
    if not had_description and equipment_data.get("description"):
        equipment_data["description_source_url"] = primary_url


def _compute_image_hash(image_path) -> Optional[str]:
    """Compute perceptual hash for image deduplication.

    Args:
        image_path: Path to an image file, or the image's raw bytes (Phase 3 holds fetched
            images in memory and never writes them to the ephemeral filestore)

    Returns:
        Hash string or None if failed
    """
    from io import BytesIO

    label = getattr(image_path, "name", "<bytes>")
    if isinstance(image_path, (bytes, bytearray)):
        image_path = BytesIO(image_path)
    try:
        import imagehash
        from PIL import Image

        # Decompression-bomb defense: imagehash.average_hash fully decodes the raster, so cap decoded
        # pixels (a bomb file on disk would otherwise expand uncapped here).
        _prev_max = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = 50_000_000
        try:
            with Image.open(image_path, formats=_DECODE_FORMATS) as img:
                # Use average hash (fast and effective for duplicates)
                return str(imagehash.average_hash(img))
        finally:
            Image.MAX_IMAGE_PIXELS = _prev_max
    except Exception as e:
        try:
            from PIL import Image as _Img

            if isinstance(e, _Img.DecompressionBombError):
                observe(
                    "equipment",
                    "hash_image_bomb_rejected",
                    status="warn",
                    file=label,
                    err=str(e)[:120],
                )
                return None
        except Exception:  # noqa: BLE001
            pass
        logger.debug("Failed to compute hash for %s: %s", label, e)
        return None


def _extract_image_urls_from_page(
    page_url: str, equipment_name: str, grok_client: GrokClient
) -> List[str]:
    """Extract actual image URLs from a wiki page using Grok.

    Args:
        page_url: URL of the wiki page
        equipment_name: Equipment name for context
        grok_client: Grok API client

    Returns:
        List of direct image URLs
    """
    try:
        # Fetch page content. page_url is UNTRUSTED (wiki/search-derived), so route through
        # fetch_text_safe (SSRF-safe: clean_url + DNS-rebind resolve-check + no redirects + cap).
        headers = {
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate, br",
            "DNT": "1",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }

        from src.utils.url_hygiene import fetch_text_safe

        page_content, status = fetch_text_safe(page_url, timeout=30, headers=headers)
        if page_content is None:
            observe_warn(
                "equipment",
                "page_blocked",
                http_status=status,
                url=str(page_url)[:120],
                note="ssrf_or_fetch_fail; the page was not used",
            )
            return []

        # Ask Grok to extract image URLs
        from src.utils.prompt_loader import render_prompt

        prompt = render_prompt(
            "equipment_urls", equipment_name=equipment_name, page_content=page_content
        )

        result = grok_client.extract_json(
            prompt=prompt, cache_type="equipment_image_extraction", temperature=0.0
        )

        if isinstance(result, list):
            # Filter for valid image URLs
            image_urls = []
            for url in result:
                if isinstance(url, str) and url.startswith("http"):
                    # Ensure it's a direct image URL
                    if any(
                        ext in url.lower()
                        for ext in [".jpg", ".jpeg", ".png", ".svg", ".gif", ".webp"]
                    ):
                        image_urls.append(url)
            return image_urls

    except Exception as e:
        _media_search_failed("page_images", type(e).__name__)

    return []


def _build_search_query(
    common_name: str, technical_identifier: Optional[str], year: Optional[str]
) -> str:
    """Build search query for OpenSERP."""
    identifier = technical_identifier or common_name
    year_str = year if year else "1939-1945"
    return f"{identifier} {common_name} WWII {year_str} photo wikipedia commons"


def _media_search_failed(op: str, reason: str) -> None:
    """An equipment media search step failed: the equipment is written without those images (a
    later enrichment run may add them), counted rather than one line per item."""
    observe_warn_counted(
        "equipment",
        "media_search_failed",
        key=(op, reason),
        note="equipment media lookup failed, so records are written without these images; check "
        "tools/search_media and the OpenSERP service, then re-run Phase 3 image enrichment",
        op=op,
        reason=reason,
    )


def _run_openserp_search(search_query: str) -> list:
    """Run OpenSERP search and return results."""
    import subprocess  # nosec B404

    try:
        result = subprocess.run(  # nosec B603 B404
            ["./tools/search_media", search_query],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        if result.returncode != 0:
            _media_search_failed("search_exit", f"exit{result.returncode}")
            return []

        return json.loads(result.stdout)

    except FileNotFoundError:
        _media_search_failed("tool_missing", "FileNotFoundError")
        return []
    except subprocess.TimeoutExpired:
        _media_search_failed("search_timeout", "TimeoutExpired")
        return []
    except json.JSONDecodeError as e:
        _media_search_failed("search_parse", type(e).__name__)
        return []


def _extract_images_from_pages(
    page_results: list, common_name: str, grok_client: GrokClient
) -> list:
    """Extract image URLs from wiki pages."""
    media_list = []

    for page in page_results[:3]:  # Limit to first 3 pages
        if not isinstance(page, dict) or "url" not in page:
            continue

        page_url = page["url"]
        image_urls = _extract_image_urls_from_page(page_url, common_name, grok_client)

        for img_url in image_urls[:2]:  # Max 2 images per page
            media_list.append(
                {
                    "media_type": "photo",
                    "url": img_url,
                    "title": page.get("title", ""),
                    "source": page.get("source", "unknown"),
                    "license": "See source",
                    "description": f"From {page_url}",
                }
            )

    return media_list


def _extract_media_with_openserp(
    common_name: str,
    technical_identifier: Optional[str],
    category: str,
    grok_client: GrokClient,
    year: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Extract media URLs using OpenSERP (real search engines).

    Args:
        common_name: Equipment common name
        technical_identifier: Technical designation
        category: Equipment category
        grok_client: Grok API client for extracting images from pages
        year: Year for temporal filtering (e.g., "1944")

    Returns:
        List of media items with direct image URLs
    """
    search_query = _build_search_query(common_name, technical_identifier, year)

    try:
        page_results = _run_openserp_search(search_query)
        if not page_results:
            return []

        logger.debug(
            "Found %s wiki pages via OpenSERP for %s", len(page_results), common_name
        )

        media_list = _extract_images_from_pages(page_results, common_name, grok_client)
        logger.debug("Extracted %s image URLs from wiki pages", len(media_list))

        return media_list

    except Exception as e:
        _media_search_failed("search_error", type(e).__name__)
        return []


def _filter_wikipedia_image_titles(pages: dict) -> list:
    """From a Wikipedia API 'pages' payload, keep only real image file titles — drop icons/logos/
    commons chrome and non-image extensions."""
    _SKIP = (
        "icon",
        "logo",
        "flag",
        "symbol",
        "commons-",
        "edit-",
        "question_book",
        "wikiproject",
        "padlock",
        "ambox",
    )
    titles = []
    for page in pages.values():
        for img in page.get("images", []):
            title = img.get("title", "")
            low = title.lower()
            if any(skip in low for skip in _SKIP):
                continue
            if low.endswith((".jpg", ".jpeg", ".png", ".svg")):
                titles.append(title)
    return titles


def _build_wikipedia_media_list(file_pages: dict) -> list:
    """Build the media-entry list from Commons imageinfo pages. Extracted verbatim
    from _extract_media_from_wikipedia — same image/* mime filter, same thumburl→url
    fallback, same field shapes and truncation. No network I/O (operates on already-
    fetched API JSON), so the SSRF-safe fetch boundary is unchanged."""
    media_list = []
    for fp in file_pages.values():
        info = (fp.get("imageinfo") or [{}])[0]
        mime = info.get("mime", "")
        if not mime.startswith("image/"):
            continue
        url = info.get("thumburl") or info.get("url")
        if not url:
            continue
        meta = info.get("extmetadata", {})
        media_list.append(
            {
                "media_type": "photo",
                "url": url,
                "title": fp.get("title", "").replace("File:", ""),
                "source": "commons",
                "license": meta.get("LicenseShortName", {}).get("value", "Unknown"),
                "description": (
                    meta.get("ImageDescription", {}).get("value", "") or ""
                )[:200],
            }
        )
    return media_list


_PIN_KIND = (
    "equipment_enrichment_pin"  # book-scoped cache kind (grok_client.BOOK_CACHE_TYPES)
)
_PIN_WINDOW_S = 48 * 3600  # batch window: a pin older than this is stale and dropped
_PIN_FP_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _enrichment_cache_key(
    grok_client: GrokClient,
    identifier: str,
    common_name: str,
    category: str,
    source_urls: Optional[List[str]],
    article_fingerprint: Optional[str] = "",
) -> Optional[str]:
    """Stable key over the equipment_enrichment model, the prompt template, the record, its source
    URLs and ``article_fingerprint`` (``page_content.text_fingerprint`` of the article text sent to
    Grok, owner 2026-12-16): an article edited upstream under the same URL gets a fresh answer, a
    cosmetic re-fetch difference does not. ``article_fingerprint=None`` gives the PIN id instead:
    the same identity minus the fingerprint (its own namespace), so pin and key cannot drift apart.
    None (the prompt-hash key) when the source URLs are unknown.
    """
    if not source_urls:
        return None
    inputs: List[Any] = [identifier, common_name, category, sorted(source_urls)]
    if article_fingerprint is not None:
        inputs.append(article_fingerprint)
    return content_cache_key(
        (
            "equipment:enrich:v2"
            if article_fingerprint is not None
            else "equipment:pin:v1"
        ),
        _kind_model(grok_client, "equipment_enrichment"),
        identifier,
        template="equipment_enrichment",
        inputs=inputs,
    )


def _pin_warn(event: str, pin_id: Any, note: str, **fields: Any) -> None:
    observe_warn_counted("equipment", event, key=(str(pin_id),), note=note, **fields)


def _pin_read(pins: Any, pin_id: str) -> Optional[str]:
    """The pinned article fingerprint of a queued request, or None (no pin, an unreadable, malformed
    or stale one; the last two are dropped)."""
    try:
        if pin_id not in pins:
            return None
        raw = pins[pin_id]
    except Exception as e:  # noqa: BLE001 - cache backend errors vary
        _pin_warn(
            "pin_read_failed",
            pin_id,
            f"pin read failed ({type(e).__name__}); check DynamoDB access to the cache table. "
            "The article is keyed on its live text; the queued answer may be re-asked once",
        )
        return None
    try:
        pin = json.loads(raw) if isinstance(raw, str) else raw
        fp, ts = str(pin["fp"]), float(pin["ts"])
        if not _PIN_FP_RE.match(fp):
            raise ValueError("fingerprint format")
        # NaN / infinity / a future time would never expire (json.loads accepts NaN, Infinity)
        if not math.isfinite(ts) or ts > time.time() + 60:
            raise ValueError("timestamp")
    except (KeyError, TypeError, ValueError) as e:
        _pin_warn(
            "pin_malformed",
            pin_id,
            f"pin ignored and dropped ({type(e).__name__}); a malformed {_PIN_KIND} entry means "
            "another writer or an old format wrote it. The queued answer may be re-asked once",
        )
        _pin_drop(pins, pin_id)
        return None
    if time.time() - ts > _PIN_WINDOW_S:
        _pin_drop(pins, pin_id)  # the batch it belonged to is long over
        return None
    return fp


def _pin_write(pins: Any, pin_id: str, fingerprint: str) -> None:
    """Pin ``fingerprint`` for the retrieve pass. Never raises: the request is already queued and
    ``BatchModeCollecting`` must reach the caller."""
    try:
        pins[pin_id] = json.dumps({"fp": fingerprint, "ts": time.time()})
    except Exception as e:  # noqa: BLE001 - cache backend errors vary
        _pin_warn(
            "pin_write_failed",
            pin_id,
            f"pin write failed ({type(e).__name__}); check DynamoDB access to the cache table. "
            "The queued answer may be re-asked once",
        )


def _pin_drop(pins: Any, pin_id: str) -> None:
    """Best effort: a pin that stays is ignored once stale."""
    try:
        pins.pop(pin_id, None)
    except Exception as e:  # noqa: BLE001 - cache backend errors vary
        _pin_warn(
            "pin_delete_failed",
            pin_id,
            f"pin delete failed ({type(e).__name__}); check DynamoDB access to the cache table. "
            f"The pin is ignored after {_PIN_WINDOW_S // 3600} h",
        )


def _enrichment_fingerprint(
    grok_client: GrokClient, pin_id: Optional[str], source_text: str
) -> Tuple[str, Any, bool]:
    """(article fingerprint, pin cache, pinned) for one enrichment call. A request queued by the
    batch collect pass pins the fingerprint it was keyed on; the retrieve pass re-fetches the
    article (which may differ) and must find that request's answer, so it reuses the pin. Once
    answered the pin is dropped and the live text decides again."""
    from src.utils.page_content import text_fingerprint

    pins = grok_client._get_cache(_PIN_KIND)
    pinned = _pin_read(pins, pin_id) if pin_id else None
    if pinned:
        return pinned, pins, True
    return text_fingerprint(source_text), pins, False


def _enrich_equipment_data(
    common_name: str,
    technical_identifier: Optional[str],
    category: str,
    grok_client: GrokClient,
    source_text: str = "",
    source_urls: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Structured facts for one specific equipment record, written FROM ``source_text`` (the
    WWII-qualified Grokipedia/Wikipedia article text; each block prefixed by its URL).

    Returns a dict (description, specifications, ...) or {} on failure. BatchModeCollecting
    propagates (batch collect pass: the request is queued, the retrieve pass answers it).
    The cache key includes a fingerprint of the article text (an edited article is asked again).
    The article is re-fetched in the retrieve pass, so the collect pass pins its fingerprint
    (``_enrichment_fingerprint``) and the retrieve pass reuses it.
    """
    if not source_text:
        return {}
    identifier = technical_identifier or common_name

    from src.utils.prompt_loader import render_prompt

    prompt = render_prompt(
        "equipment_enrichment",
        identifier=identifier,
        common_name=common_name,
        category=category,
        country="",
        source_text=source_text,
    )

    try:
        pin_id = _enrichment_cache_key(
            grok_client, identifier, common_name, category, source_urls, None
        )
        fingerprint, pins, pinned = _enrichment_fingerprint(
            grok_client, pin_id, source_text
        )
        # Use extract_json: the model wraps JSON in a ```json fence, which a bare
        # json.loads(chat_completion(...)) cannot parse (it silently returned {} for
        # every record — caught by a live run). extract_json strips the fence.
        try:
            enriched = grok_client.extract_json(
                prompt,
                temperature=0.1,
                use_cache=True,
                cache_type="equipment_enrichment",
                cache_key=_enrichment_cache_key(
                    grok_client,
                    identifier,
                    common_name,
                    category,
                    source_urls,
                    fingerprint,
                ),
            )
        except BatchModeCollecting:
            if pin_id:  # the retrieve pass keys on this, not its re-fetch
                _pin_write(pins, pin_id, fingerprint)
            raise
        if pinned and pin_id:
            _pin_drop(pins, pin_id)
        logger.debug("Enriched data for %s", common_name)
        return enriched if isinstance(enriched, dict) else {}
    except BatchModeCollecting:
        raise
    except Exception as e:
        logger.warning("Failed to enrich equipment data for %s: %s", common_name, e)
        return {}


def _best_fuzzy_candidate(name_lower, equipment_index):
    """Best (match, ratio) over index common_names AND each file's alternate_names. Fail-safe:
    unreadable entries are skipped."""
    from src.extraction.equipment_identity import is_vessel_key

    best_match, best_ratio = None, 0.0
    for existing_name in equipment_index.keys():
        if is_vessel_key(existing_name):
            continue  # a ship title / unresolved-vessel key is matched exactly, never fuzzily
        ratio = SequenceMatcher(None, name_lower, existing_name.lower()).ratio()
        if ratio > best_ratio:
            best_ratio, best_match = ratio, existing_name
    for existing_name, eq_file in equipment_index.items():
        if is_vessel_key(existing_name):
            continue
        eq_data = load_record(
            Path(eq_file), "equipment"
        )  # corrupt: alerted once per file
        if eq_data is None:
            continue
        for alt_name in eq_data.get("alternate_names", []):
            ratio = SequenceMatcher(None, name_lower, str(alt_name).lower()).ratio()
            if ratio > best_ratio:
                best_ratio, best_match = ratio, existing_name
    return best_match, best_ratio


def _fuzzy_match_equipment(
    name: str, equipment_index: Dict[str, Path], threshold: float = 0.80
) -> Optional[str]:
    """Find best fuzzy match for equipment name.

    Checks both common_name and alternate_names from equipment files.

    Args:
        name: Equipment name to match
        equipment_index: Index of existing equipment
        threshold: Minimum similarity ratio (0.0-1.0), default 0.80

    Returns:
        Matched equipment name or None
    """
    if not equipment_index:
        return None

    name_lower = name.lower()
    best_match, best_ratio = _best_fuzzy_candidate(name_lower, equipment_index)

    if best_ratio >= threshold and not _equipment_numeric_conflict(name, best_match):
        logger.debug("Fuzzy matched '%s' to '%s' (%.2f)", name, best_match, best_ratio)
        return best_match
    if best_ratio >= threshold:
        # A high string-similarity match whose NUMERIC tokens differ (e.g. "105-mm howitzer"
        # vs "155-mm howitzer", ratio 0.93) is a DISTINCT piece of equipment — refusing the
        # merge here is the fix for the XChannel-8 equipment undercount (7 extracted collapsed
        # to 3 via fuzzy over-merge of different calibers). Loud so the near-miss is greppable.
        observe_warn(
            "equipment",
            "fuzzy_merge_blocked",
            name=name,
            candidate=best_match,
            ratio=round(best_ratio, 2),
            reason="numeric_token_conflict",
            note="kept as DISTINCT equipment",
        )

    return None


_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10}
_ROMAN_TOKEN = re.compile(r"(?<![\w.])([IVX]{1,4})(?!\w)")
# a model suffix glued to the number: the "A1" of "M4A1", the "A3E8" of "M4A3E8"
_MODEL_SUFFIX = re.compile(r"(?<![\w])[A-Za-z]{0,3}\d+((?:[A-Z]\d*)+)(?![\w])")
# "Ausf. D" / "Ausf G": the German variant letter (the letter is upper-case in the sources)
_AUSF_LETTER = re.compile(
    r"\bAusf(?:\.|uhrung|ührung)?\s*([A-Z]\d?)(?![\w])", re.IGNORECASE
)


def _roman_numbers(name: str) -> set:
    """Roman-numeral tokens of ``name`` as numbers ("Panzer IV" -> {4}). Only upper-case standalone
    I/V/X words count (a lower-case word never matches)."""
    found = set()
    for m in _ROMAN_TOKEN.finditer(name or ""):
        token = m.group(1)
        if not token:
            continue
        total = 0
        for ch, nxt in zip(token, token[1:] + " "):
            value = _ROMAN_VALUES[ch]
            total += -value if _ROMAN_VALUES.get(nxt, 0) > value else value
        found.add(total)
    return found


def _variant_tokens(name: str) -> set:
    """Model-suffix / Ausf. letter tokens of ``name`` ({"A1"} for "M4A1", {"ausf:D"} for "Ausf. D")."""
    tokens = {m.group(1) for m in _MODEL_SUFFIX.finditer(name or "")}
    tokens |= {f"ausf:{m.group(1).upper()}" for m in _AUSF_LETTER.finditer(name or "")}
    return tokens


def _equipment_numeric_conflict(a: str, b: str) -> bool:
    """True if two equipment names carry DIFFERENT designations, which means they are distinct
    equipment and must NOT be fuzzy-merged despite a high string ratio.

    Three independent checks, any one blocks the merge:
    * integers: "105-mm howitzer" vs "155-mm howitzer" -> {105} vs {155}, disjoint -> CONFLICT.
      "M4 Sherman" vs "M4 Sherman (75mm)" share 4 -> no conflict. If one name has no numbers,
      or they share a number, there is no conflict.
    * roman numerals, compared as numbers: "Panzer IV" vs "Panzer VI", "Tiger I" vs "Tiger II"
      -> CONFLICT; "Panzer IV" vs "PzKpfw IV" -> same {4} -> no conflict.
    * model suffixes when BOTH names carry one: "M4A1" vs "M4A3" (A1 vs A3), "Ausf. D" vs
      "Ausf. G" -> CONFLICT. "M4" vs "M4A1" (one bare) stays a legitimate variant: allowed.
    """
    na = set(re.findall(r"\d+", a or ""))
    nb = set(re.findall(r"\d+", b or ""))
    if na and nb and na.isdisjoint(nb):
        return True
    return any(
        x and y and x != y
        for x, y in (
            (_roman_numbers(a), _roman_numbers(b)),
            (_variant_tokens(a), _variant_tokens(b)),
        )
    )


def _find_matching_equipment(
    common_name: str,
    equipment_index: Dict[str, Path],
    technical_id: str = "",
    canonical_name: str = "",
    canonical_only: bool = False,
) -> Optional[str]:
    """Find matching equipment. Canonical identity (resolved across US/German/British
    naming systems) is the MOST stable key, so check it first — this is what lets the
    disambiguator actually prevent cross-naming splits (M4 vs Sherman V -> one record).
    ``canonical_only`` (named vessels): match the resolved ship title ONLY - "Quincy" by name
    or fuzzily would merge two different ships.
    """
    if canonical_name and canonical_name in equipment_index:
        return canonical_name
    if canonical_only:
        return None
    # Check technical_identifier next (stable)
    if technical_id and technical_id in equipment_index:
        return technical_id
    if common_name in equipment_index:
        return common_name
    return _fuzzy_match_equipment(common_name, equipment_index)


def _stable_dedup(items: list) -> list:
    """Order-preserving dedup that also accepts unhashable items (dicts/lists)."""
    out: list = []
    seen: set = set()
    for item in items:
        try:
            k = json.dumps(item, sort_keys=True, default=str)
        except (TypeError, ValueError):
            k = repr(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def _merge_variants(existing: dict, incoming: list) -> None:
    """Merge variants by variant_name; first writer wins. A variant with no name is kept as-is
    (deduplicated) rather than raising KeyError."""
    merged: Dict[str, dict] = {}
    nameless: list = []
    for v in list(existing.get("variants") or []) + list(incoming):
        name = v.get("variant_name") if isinstance(v, dict) else None
        if not name:
            nameless.append(v)
        elif name not in merged:
            merged[name] = v
    existing["variants"] = _stable_dedup(list(merged.values()) + nameless)


def _fill_if_empty(existing: dict, equipment_data: dict, key: str) -> None:
    """First non-empty value wins; a description keeps the source URL it was written from."""
    if existing.get(key):
        return
    existing[key] = equipment_data[key]
    if key == "description" and equipment_data.get("description_source_url"):
        existing["description_source_url"] = equipment_data["description_source_url"]


def _merge_one_field(existing: dict, equipment_data: dict, key: str) -> None:
    incoming = equipment_data.get(key)
    if not incoming:
        return
    if key == "alternate_names":
        existing[key] = _stable_dedup(list(existing.get(key) or []) + incoming)
    elif key == "variants":
        _merge_variants(existing, incoming)
    elif key == "specifications" and isinstance(incoming, dict):
        existing[key] = {**incoming, **(existing.get(key) or {})}
    else:
        _fill_if_empty(existing, equipment_data, key)


def _merge_equipment_fields(existing: dict, equipment_data: dict) -> None:
    """Merge equipment fields from new data into existing, deterministically: the FIRST
    non-empty description/subcategory wins (it keeps its description_source_url), specifications
    are merged key by key with existing keys winning, lists keep first-seen order."""
    for key in (
        "description",
        "alternate_names",
        "subcategory",
        "variants",
        "specifications",
    ):
        _merge_one_field(existing, equipment_data, key)

    _merge_related_equipment(existing, equipment_data)
    _merge_crew_accounts(existing, equipment_data)
    _merge_environmental_performance(existing, equipment_data)


def _merge_environmental_performance(existing: dict, equipment_data: dict) -> None:
    """Accumulate condition-linked environmental_performance across mentions, deduped by
    (condition, original_text). Conflicts/different conditions are all kept."""
    incoming = equipment_data.get("environmental_performance") or []
    if not incoming:
        return
    merged = list(existing.get("environmental_performance") or [])
    _accumulate_deduped(
        merged,
        incoming,
        lambda e: ((e.get("condition") or "").lower(), e.get("original_text") or ""),
    )
    existing["environmental_performance"] = merged


def _accumulate_deduped(merged: list, incoming: list, key_fn) -> None:
    """Append items from ``incoming`` into ``merged`` in order, skipping any whose
    ``key_fn(item)`` already appears (seed the seen-set from ``merged``). Mutates
    ``merged`` in place — byte-identical dedup semantics to the inline loops it
    replaces (same ordering, same first-wins collapse, conflicts kept)."""
    seen = {key_fn(item) for item in merged}
    for item in incoming:
        k = key_fn(item)
        if k not in seen:
            merged.append(item)
            seen.add(k)


def _merge_crew_accounts(existing: dict, equipment_data: dict) -> None:
    """Accumulate narrative-sourced crew_accounts across mentions, deduped by
    (person_name, original_text). Each account keeps its own source (original_text+book).
    """
    incoming = equipment_data.get("crew_accounts") or []
    if not incoming:
        return
    merged = list(existing.get("crew_accounts") or [])
    _accumulate_deduped(
        merged,
        incoming,
        lambda a: ((a.get("person_name") or "").lower(), a.get("original_text") or ""),
    )
    existing["crew_accounts"] = merged


def _merge_related_equipment(existing: dict, equipment_data: dict) -> None:
    """Accumulate narrative-sourced related_equipment across mentions, deduped by
    (lowercased relationship, lowercased name). New relationships are added; exact duplicates
    collapse (conflicting/different relationships are all kept — each is traceable)."""
    incoming = equipment_data.get("related_equipment") or []
    if not incoming:
        return
    merged = list(existing.get("related_equipment") or [])
    _accumulate_deduped(
        merged,
        incoming,
        lambda r: (
            (r.get("relationship") or "").lower(),
            (r.get("name") or "").lower(),
        ),
    )
    existing["related_equipment"] = merged


def _enrichment_delta(
    eq_file: Path,
    new_mention: dict,
    equipment_data: dict,
    matched_name: str,
    grok_client: Optional[GrokClient],
) -> dict:
    """The fields an enrichment RETRY would set on the stored record, worked out on a COPY with the
    lock NOT held (the Grok / encyclopedia calls take seconds to minutes and must not block the
    other writers of the record). {} when there is nothing to retry. A record whose first
    enrichment FAILED was saved without an enrichment_status stamp; a later mention is our chance
    to retry (idempotent: _enrich_on_identity no-ops once stamped). May raise BatchModeCollecting
    before anything is written, as before."""
    import copy

    from src.schemas.schema_contract import read_for_update

    if not grok_client:
        return {}
    try:
        work = read_json(eq_file, default=None, on_corrupt=RAISE)
    except Exception:  # noqa: BLE001 - locked_json reads it again and reports it
        return {}
    if not isinstance(work, dict):
        return {}
    work, skip = read_for_update(work, SCHEMA_TARGET, logger, matched_name)
    if skip or work.get("enrichment_status"):
        return {}
    if not merge_mentions(work["event_mentions"], [copy.deepcopy(new_mention)]):
        return (
            {}
        )  # the mention is already there: nothing is merged, so nothing is retried
    _merge_equipment_fields(work, equipment_data)
    before = copy.deepcopy(work)
    _enrich_on_identity(work, grok_client)
    return {k: v for k, v in work.items() if k not in before or before[k] != v}


def _merge_into_existing(
    eq_file: Path,
    new_mention: dict,
    equipment_data: dict,
    matched_name: str,
    grok_client: Optional[GrokClient] = None,
) -> Path:
    """Merge mention into existing equipment file."""
    logger.debug("Merging mention into existing equipment: %s", matched_name)

    # Load existing
    from src.schemas.schema_contract import read_for_update

    # slow work first, on a copy: the lock below covers only the read-modify-write
    enrichment = _enrichment_delta(
        eq_file, new_mention, equipment_data, matched_name, grok_client
    )

    with locked_json(eq_file) as (existing, save):
        # Read the historical record under this module's schema contract: a FUTURE-schema
        # record is skipped gracefully (code not built for it); older records merge
        # best-effort (upgrade case-by-case if registered).
        existing, skip = read_for_update(existing, SCHEMA_TARGET, logger, matched_name)
        if not skip:
            # The mention may already be there (entity_records.merge_mentions: the same statement
            # of the same sub-event)
            if not merge_mentions(existing["event_mentions"], [new_mention]):
                logger.debug(
                    "Mention for %s already exists, skipping",
                    new_mention.get("Sub_eventID"),
                )
                return eq_file

            # Update optional fields
            _merge_equipment_fields(existing, equipment_data)

            # Enrichment RETRY result: only the fields enrichment set, and only while no other
            # writer has enriched the record in the meantime.
            if enrichment and not existing.get("enrichment_status"):
                existing.update(enrichment)

            # Stamp last-modified (equipment previously only set extracted_date on create).
            existing["_last_updated"] = utc_today_iso()

            # Save (False: the write guard refused it; it alerted, and the mention is not stored)
            save(existing)

    return eq_file


# Generic/category words + classification phrases that, alone, do NOT constitute a
# specific identity. Includes subcategory classes ("medium tank" vs "M4" — a common
# disambiguation: the category is NOT the specific vehicle).
_GENERIC_EQUIPMENT_WORDS = {
    "tank",
    "tanks",
    "gun",
    "guns",
    "machine gun",
    "machine guns",
    "artillery",
    "aircraft",
    "plane",
    "planes",
    "vehicle",
    "vehicles",
    "truck",
    "trucks",
    "weapon",
    "weapons",
    "rifle",
    "rifles",
    "equipment",
    "armor",
    "cannon",
    "howitzer",
    "mortar",
    # category / subcategory CLASSIFICATION phrases (not a specific designation)
    "medium tank",
    "heavy tank",
    "light tank",
    "tank destroyer",
    "armored car",
    "armoured car",
    "self-propelled gun",
    "assault gun",
    "field gun",
    "field howitzer",
    "anti-tank gun",
    "anti-aircraft gun",
    "anti-tank",
    "anti-aircraft",
    "fighter",
    "bomber",
    "fighter-bomber",
    "fighter bomber",
    "automatic rifle",
    "submachine gun",
    "half-track",
    "half track",
    "utility vehicle",
    "landing craft",
    "artillery piece",
    "field piece",
}


def _normalize_generic(name: str) -> str:
    """Normalize a name for generic-phrase comparison: underscores->spaces, collapse ws."""
    import re as _re

    return _re.sub(r"\s+", " ", name.replace("_", " ")).strip()


def _normalize_designation(name: str) -> str:
    """Normalize a designation so one curated alias matches surface variants:
    lowercase; unify Pz.Kpfw./PzKpfw/Panzerkampfwagen -> panzer; strip Sd.Kfz. punctuation;
    collapse punctuation/spacing. (roman<->arabic is handled separately where needed.)
    """
    import re as _re

    s = name.lower().strip()
    s = _re.sub(r"\bpanzerkampfwagen\b", "panzer", s)
    s = _re.sub(r"\bpz\.?\s*kpfw\.?\b", "panzer", s)
    s = _re.sub(r"\bpzkpfw\b", "panzer", s)
    s = _re.sub(r"\bsd\.?\s*kfz\.?\b", "sdkfz", s)
    s = s.replace(".", " ")
    s = _re.sub(r"[\s_]+", " ", s).strip()
    return s


def _equipment_aliases() -> Dict[str, str]:
    """Cached nickname/abbreviation -> canonical technical name map (config-driven).
    Keys are NORMALIZED (_normalize_designation) so one entry covers surface variants.
    """
    global _EQUIPMENT_ALIAS_CACHE
    if _EQUIPMENT_ALIAS_CACHE is None:
        import yaml

        alias_file = (
            Path(__file__).parent.parent.parent / "config" / "equipment_aliases.yaml"
        )
        try:
            data = yaml.safe_load(alias_file.read_text(encoding="utf-8"))
            _EQUIPMENT_ALIAS_CACHE = {
                _normalize_designation(k): v.lower()
                for k, v in (data.get("aliases") or {}).items()
            }
        except Exception:  # noqa: BLE001 - absent/malformed table -> no aliases
            _EQUIPMENT_ALIAS_CACHE = {}
    return _EQUIPMENT_ALIAS_CACHE


def _canonical_equipment_name(name: str) -> str:
    """Resolve a nickname to its canonical technical name for enrichment lookups
    (sherman -> m4 sherman); unchanged if not an alias."""
    if not name:
        return name
    return _equipment_aliases().get(_normalize_designation(name), name)


_EQUIPMENT_ALIAS_CACHE: Optional[Dict[str, str]] = None


def _resolve_canonical_identity(
    equipment_data: dict, grok_client: Optional[GrokClient]
) -> str:
    """Resolve the record's designation to a canonical identity
    (exact→alias→learned→fuzzy→Grok) and stamp canonical_name/identity_source/
    country_of_origin. Returns the name to use for enrichment. Idempotent: if already
    resolved, returns the stamped canonical_name without re-resolving."""
    if equipment_data.get("canonical_name"):
        return equipment_data["canonical_name"]
    from src.extraction.equipment_disambiguation import resolve_designation

    canonical_name = _canonical_equipment_name(equipment_data["common_name"])
    ident = resolve_designation(equipment_data["common_name"], grok_client)
    if ident and ident.get("identity_source") not in (None, "raw"):
        canonical_name = ident["canonical_name"]
        equipment_data["canonical_name"] = canonical_name
        equipment_data["identity_source"] = ident["identity_source"]
        for k in ("variant_of", "distinguishing_features", "lineage_source"):
            if ident.get(k) and not equipment_data.get(k):
                equipment_data[k] = ident[k]
        if ident.get("nationality_of_origin") and not equipment_data.get(
            "country_of_origin"
        ):
            equipment_data["country_of_origin"] = _normalize_origin(
                ident["nationality_of_origin"]
            )
    return canonical_name


def _normalize_origin(nationality: Optional[str]) -> Optional[str]:
    """Normalize a free-text origin to a canonical ISO alpha-3 (USSR/Soviet/Russia -> SUN,
    etc.) via the shared award-registry mapper, so dedup's origin veto compares consistent
    codes. Falls back to the uppercased input when unmapped (never drops a stated value).
    """
    if not nationality:
        return nationality
    try:
        from src.enrichment.award_sources import canonical_nationality

        return canonical_nationality(nationality) or nationality.strip().upper()
    except Exception:  # noqa: BLE001 - normalization is best-effort
        return nationality.strip().upper()


def _is_alias_name(name: str) -> bool:
    """A nickname in the alias table, as written or without a trailing class word
    ("Sherman tank" -> "sherman", "Tommy gun")."""
    norm = _normalize_designation(name or "")
    aliases = _equipment_aliases()
    if norm in aliases:
        return True
    words = norm.split()
    return (
        len(words) > 1
        and _normalize_generic(words[-1]) in _GENERIC_EQUIPMENT_WORDS
        and (" ".join(words[:-1]) in aliases)
    )


GROK_SPECIFIC_MIN_CONFIDENCE = 0.8


def _identity_scope(equipment_data: dict, grok_client: Optional[GrokClient]) -> str:
    """SPECIFIC (enrich: Grokipedia/Wikipedia text, Phase 3 images) or GENERIC (kept in the JSON
    with its mentions, never searched). Owner rule 2026-11-07: "cannon", "trench", "rifle" stay
    unenriched; "M1 Garand", "Sherman tank" are searched.

    Deterministic first (designation / alias -> specific; bare caliber / class word -> generic;
    a named vessel was resolved before matching). Otherwise the canonical resolver decides
    (alias tables, then Grok, cached): specific only with a canonical designation at
    >= GROK_SPECIFIC_MIN_CONFIDENCE. ``technical_identifier`` is NOT evidence: the extractor fills
    it with the bare name ("trench")."""
    from src.extraction.equipment_identity import (
        GENERIC,
        SPECIFIC,
        deterministic_scope,
        has_designation,
    )

    stamped = equipment_data.get("identity_scope")
    if stamped in (SPECIFIC, GENERIC):
        return stamped
    name = equipment_data.get("common_name") or ""
    tech = (equipment_data.get("technical_identifier") or "").strip()
    if tech and tech.lower() != name.strip().lower() and has_designation(tech):
        return (
            SPECIFIC  # a real designation ("M4"), not the bare name copied ("trench")
        )
    scope = deterministic_scope(
        name,
        equipment_data.get("category"),
        _is_alias_name(name),
        _GENERIC_EQUIPMENT_WORDS,
        equipment_data.get("subcategory"),
    )
    if scope:
        return scope
    return SPECIFIC if _resolver_says_specific(name, grok_client) else GENERIC


def _resolver_says_specific(name: str, grok_client: Optional[GrokClient]) -> bool:
    """The canonical resolver's verdict: a table match (exact/alias/learned/fuzzy) is specific;
    a Grok disambiguation only with a canonical name at >= GROK_SPECIFIC_MIN_CONFIDENCE.
    """
    from src.extraction.equipment_disambiguation import resolve_designation

    ident = resolve_designation(name, grok_client) or {}
    source = ident.get("identity_source")
    if source in ("exact", "alias", "learned_alias", "fuzzy"):
        return True
    if source != "grok_disambiguation" or not ident.get("canonical_name"):
        return False
    try:
        confidence = float(ident.get("confidence") or 0.0)
    except (TypeError, ValueError):
        return False
    return confidence >= GROK_SPECIFIC_MIN_CONFIDENCE


def _is_enrichment_target(equipment_data: dict, grok_client: GrokClient) -> bool:
    """Not yet enriched, not an unresolved vessel, and SPECIFIC (the scope is stamped here;
    a GENERIC record stays in the JSON unenriched)."""
    from src.extraction.equipment_identity import GENERIC, UNRESOLVED

    if equipment_data.get("enrichment_status") == "enriched":
        return False  # already successfully enriched — never re-enrich
    if equipment_data.get("identity_scope") == UNRESOLVED:
        return False
    scope = _identity_scope(equipment_data, grok_client)
    equipment_data["identity_scope"] = scope
    if scope == GENERIC:
        logger.debug(
            "Generic equipment kept unenriched: %s", equipment_data.get("common_name")
        )
        return False
    return True


def _alert_enrich_deferred(equipment_data: dict, err: Exception) -> None:
    """One counted alert per name (the wikimedia/grokipedia transient lines say why)."""

    name = str(equipment_data.get("common_name") or "")
    observe_warn_counted(
        "equipment",
        "enrich_deferred",
        key=(name,),
        every=10**9,
        note=(
            "Grokipedia/Wikipedia was unreachable, so this record was left unenriched and is "
            "retried on its next mention or Phase 2 run; if this repeats, check the "
            "wikimedia.transient / grokipedia lines in this task's log"
        ),
        name=name,
        source=str(err),
    )


def _enrich_on_identity(
    equipment_data: dict, grok_client: Optional[GrokClient]
) -> None:
    """Grokipedia/Wikipedia TEXT enrichment, triggered by identity resolution. Fires once per
    SPECIFIC record (enrichment_status stamp); GENERIC records are stamped and left unenriched;
    an UNRESOLVED vessel is never searched (needs review). Images are not fetched here: Phase 3
    gathers candidates for specific records and Grok vision must confirm each one."""
    from src.grok_client import BatchModeCollecting

    if not grok_client or not _is_enrichment_target(equipment_data, grok_client):
        return
    # CANONICAL DISAMBIGUATION (exact→alias→fuzzy→Grok, cached): resolve to a canonical
    # identity so enrichment/dedup use one name across US/German/British naming systems.
    canonical_name = _resolve_canonical_identity(equipment_data, grok_client)
    # LIMIT UPDATES: skip if we checked Grokipedia/Wikipedia within the staleness window.
    from src.enrichment.enrichment_gate import (
        diff_enrichment,
        should_check_enrichment,
        stamp_checked,
    )

    if not should_check_enrichment(equipment_data):
        logger.debug(
            "Skipping enrichment (checked recently): %s",
            equipment_data.get("common_name"),
        )
        return
    try:
        before = {k: v for k, v in equipment_data.items()}
        _enrich_from_encyclopedias(equipment_data, canonical_name, grok_client)
        # DIFF the revised entry: which keys did enrichment actually change/add?
        changed = diff_enrichment(before, equipment_data)
        equipment_data["enrichment_status"] = "enriched"
        stamp_checked(equipment_data)  # stamp WHEN we checked (all grok/wiki checks)
        if changed:
            logger.info(
                "Enrichment updated %s: %s", equipment_data["common_name"], changed
            )
        else:
            logger.debug(
                "Enrichment no-op for %s (no new data)", equipment_data["common_name"]
            )
    except BatchModeCollecting:
        raise  # batch collect pass: queued; the retrieve pass enriches (never stamp here)
    except _SourceDeferred as e:
        # Unknown, not a miss: no enrichment_status and no checked stamp, so it is retried.
        _alert_enrich_deferred(equipment_data, e)
    except Exception as e:  # noqa: BLE001 - enrichment is best-effort, never block
        # A failure is NOT a negative result: no checked stamp and no enrichment_status, so the
        # record is retried on its next mention / Phase 2 run.
        name = str(equipment_data.get("common_name") or "")
        # keyed by exception TYPE: an outage (Grok/Wikipedia down) hits every record, and one
        # alert per record would flood SNS. The count rides in each (1st, then every 25th) alert.
        observe_warn_counted(
            "equipment",
            "enrich_failed",
            key=(type(e).__name__,),
            note=(
                "identity enrichment raised; the record was left unenriched and unstamped, so "
                "it is retried next run. Fix the cause named in `error` if this repeats"
            ),
            name=name,
            error=f"{type(e).__name__}: {e}",
        )


class EquipmentWriteRefused(RuntimeError):
    """The schema guard refused an equipment record (write_json_with_lock returned False)."""


def _create_new_equipment(
    equipment_data: dict,
    new_mention: dict,
    equipment_dir: Path,
    equipment_index: Dict[str, Path],
    grok_client: Optional[GrokClient],
    enable_enrichment: bool,
    enrich_now: bool = True,
) -> Path:
    """Create new equipment file. ``enrich_now=False``: the caller has already enriched
    ``equipment_data`` (outside its lock: the encyclopedia calls take seconds to minutes).
    """
    common_name = equipment_data["common_name"]
    logger.debug("Creating new equipment file: %s", common_name)

    # Enrichment follows IDENTITY RESOLUTION: once a record has a specific designation
    # (M4 Sherman, M2 .50 cal), Grokipedia/Wikipedia text enrichment is the natural next step
    # — not an opt-in flag. Generic records (bare "tank") stay unenriched. Enriched once,
    # stamped (never re-enriched). Images: Phase 3 (vision-checked).
    if enrich_now:
        _enrich_on_identity(equipment_data, grok_client)

    equipment_id = new_ulid()
    equipment_data["EquipmentID"] = equipment_id
    equipment_data["event_mentions"] = [new_mention]
    equipment_data["extracted_date"] = utc_now_iso()
    equipment_data["_last_updated"] = utc_today_iso()

    # Path-traversal guard (common_name is LLM-derived): harden + contain (write does
    # mkdir(parents=True)); fall back to the equipment ULID.
    from src.extraction.batch_parallel import (
        _contained_entity_path,
        _safe_entity_filename,
    )

    safe_name = common_name.replace(" ", "_").replace("/", "_")[:120]
    _eqname = _safe_entity_filename(
        f"{safe_name}_{equipment_id[-8:]}.json", f"equipment_{equipment_id[-12:]}"
    )
    eq_file = _contained_entity_path(equipment_dir, _eqname)
    if eq_file is None:
        eq_file = equipment_dir / f"equipment_{equipment_id[-12:]}.json"

    from src.utils.file_lock import write_json_with_lock

    if not write_json_with_lock(eq_file, equipment_data, entity="equipment"):
        # refused by the write guard (alerted there): nothing is indexed, so no mention points at
        # a record that does not exist; _persist_equipment_item reports the item as not saved
        raise EquipmentWriteRefused(
            f"the equipment record for {common_name!r} was refused by the write guard"
        )

    # Update index (prefer technical_identifier for stability)
    index_key = equipment_data.get("technical_identifier") or common_name
    equipment_index[index_key] = eq_file
    # Also index by common_name for lookup compatibility
    if index_key != common_name:
        equipment_index[common_name] = eq_file
    # And by canonical identity, so a later mention under a different national designation
    # (M4 vs Sherman V) resolves to THIS record.
    canonical = equipment_data.get("canonical_name")
    if canonical and canonical not in equipment_index:
        equipment_index[canonical] = eq_file

    return eq_file


def merge_or_create_equipment(
    equipment_data: dict,
    new_mention: dict,
    equipment_dir: Path,
    equipment_index: Dict[str, Path],
    grok_client: Optional[GrokClient] = None,
    enable_enrichment: bool = False,
) -> Path:
    """Merge mention into existing equipment or create new file.

    Args:
        equipment_data: Equipment data (common_name, category, etc.)
        new_mention: New mention to add (carries the mention's date + source paragraph)
        equipment_dir: Output directory
        equipment_index: Index of existing equipment
        grok_client: Grok API client for enrichment
        enable_enrichment: Whether to enrich new equipment with external data

    Returns:
        Path to equipment file
    """
    common_name = equipment_data["common_name"]

    # A NAMED VESSEL is resolved to ONE ship BEFORE matching ("Quincy" on 6 Jun 1944 is
    # USS Quincy (CA-71); in Aug 1942 CA-39) and then matches ONLY on that resolved title, so two
    # ships of the same name never merge.
    vessel = _resolve_named_vessel(equipment_data, new_mention, grok_client)

    # Find matching equipment (canonical identity is the most stable key)
    technical_id = equipment_data.get("technical_identifier", "")
    canonical = equipment_data.get("canonical_name", "")
    enriched = False
    while True:
        with _FIND_OR_CREATE_LOCK:
            # chapters run in parallel threads, each with its own index snapshot: see the records
            # the others created this run, and find + create as ONE step - else two chapters each
            # created their own "M4 Sherman" (left to the dedup review)
            _see_created_this_run(equipment_index, equipment_dir)
            matched_name = _find_matching_equipment(
                common_name,
                equipment_index,
                technical_id,
                canonical,
                canonical_only=vessel,
            )
            if matched_name:
                break
            if enriched:
                return _create_and_register(
                    equipment_data,
                    new_mention,
                    equipment_dir,
                    equipment_index,
                    grok_client,
                    enable_enrichment,
                )
        # Not found: enrich OUTSIDE the lock (the encyclopedia calls take seconds to minutes and
        # must not hold up the other chapters), then look again under it - another chapter may
        # have created the record meanwhile. BatchModeCollecting propagates: nothing is written.
        _enrich_on_identity(equipment_data, grok_client)
        canonical = equipment_data.get("canonical_name", "")
        enriched = True
    return _merge_into_existing(
        equipment_index[matched_name],
        new_mention,
        equipment_data,
        matched_name,
        grok_client,
    )


def _create_and_register(
    equipment_data: dict,
    new_mention: dict,
    equipment_dir: Path,
    equipment_index: Dict[str, Path],
    grok_client: Optional[GrokClient],
    enable_enrichment: bool,
) -> Path:
    """Create the (already enriched) record; the caller holds _FIND_OR_CREATE_LOCK."""
    known = set(equipment_index)
    created = _create_new_equipment(
        equipment_data,
        new_mention,
        equipment_dir,
        equipment_index,
        grok_client,
        enable_enrichment,
        enrich_now=False,
    )
    for key in set(equipment_index) - known:
        _CREATED_THIS_RUN[key] = equipment_index[key]
    return created


def _see_created_this_run(
    equipment_index: Dict[str, Path], equipment_dir: Path
) -> None:
    """Add to a chapter's index the records the other chapter threads created this run (in the
    same output, still there)."""
    for key, path in _CREATED_THIS_RUN.items():
        if (
            key not in equipment_index
            and path.parent == equipment_dir
            and path.exists()
        ):
            equipment_index[key] = path


# merge_or_create_equipment's find + create, across the chapter threads of one process. Creates are
# serialised on purpose (a create's identity resolution + enrichment run under it): a NEW type is
# rare after the first chapters, merges into existing records take no lock, and in batch mode the
# Grok calls only queue (BatchModeCollecting releases it at once).
_FIND_OR_CREATE_LOCK = threading.RLock()
_CREATED_THIS_RUN: Dict[str, Path] = {}


def _resolve_named_vessel(
    equipment_data: dict, new_mention: dict, grok_client: Optional[GrokClient]
) -> bool:
    """For a named vessel, stamp canonical_name / identity_source / identity_scope /
    identity_resolution from src/extraction/equipment_identity.resolve_vessel. Returns True when
    the record is a named vessel (resolved or not). An unresolved vessel gets a distinct
    canonical key so it never merges with a resolved ship, and is never searched."""
    from src.extraction.equipment_identity import (
        SPECIFIC,
        UNRESOLVED,
        is_named_vessel,
        resolve_vessel,
    )

    name = equipment_data.get("common_name") or ""
    if not is_named_vessel(
        name, equipment_data.get("category"), equipment_data.get("subcategory")
    ):
        return False
    resolution = resolve_vessel(
        name, new_mention, equipment_data.get("subcategory"), grok_client
    )
    transient = resolution.pop("transient", False)
    equipment_data["identity_resolution"] = resolution
    title = resolution.get("resolved_title")
    if title:
        equipment_data["canonical_name"] = title
        equipment_data["identity_source"] = "vessel_disambiguation"
        equipment_data["identity_scope"] = SPECIFIC
        return True
    equipment_data["identity_scope"] = UNRESOLVED
    if transient:
        resolution["transient"] = True  # why it is unresolved (Wikipedia unreachable)
    year = (resolution.get("date_used") or "")[:4]
    # Keyed by the mention year: "Quincy" in 1942 and in 1944 are different ships, so unresolved
    # mentions from different years must not collect in one record.
    equipment_data["canonical_name"] = (
        f"{name} (unresolved vessel, {year})" if year else f"{name} (unresolved vessel)"
    )

    observe_warn_counted(
        "equipment",
        "vessel_unresolved",
        key=(name, resolution.get("date_used") or ""),
        every=10**9,
        note=(
            "Wikipedia was unreachable while identifying this ship; set canonical_name to the "
            "ship's Wikipedia article title (the mention date is in identity_resolution) - it is "
            "not searched until then"
            if transient
            else "the named ship could not be identified from its Wikipedia candidates and "
            "the mention date; set canonical_name to the right ship article (identity_resolution "
            "lists the candidates) - it is not searched until then"
        ),
        vessel=name,
        date=resolution.get("date_used"),
        candidates=len(resolution.get("candidates") or []),
        transient=transient,
    )
    return True


def _ids(event_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The ``event_id`` and ``book`` fields an equipment alert carries so it names the chapter to
    re-run (never raises)."""
    event = (event_data or {}).get("Event") if isinstance(event_data, dict) else None
    event_id = event.get("EventID", "") if isinstance(event, dict) else ""
    return {"event_id": event_id, "book": current_book.get() or ""}


def _validate_event_data(event_data: Dict[str, Any], event_file: Path) -> bool:
    """Validate event data structure. Returns True if valid."""
    if "Event" not in event_data:
        logger.error("Missing 'Event' key in %s", event_file)
        return False
    if "EventID" not in event_data["Event"]:
        logger.error("Missing 'EventID' in %s", event_file)
        return False
    return True


def _windows_empty(
    windows_event: Optional[Dict[str, Any]], event_data: Dict[str, Any]
) -> bool:
    """True (said LOUDLY) for a chapter given windows but none in them: nothing is asked - never
    the whole event, the events' own text."""
    if windows_event is None or windows_event["Event"].get("Sub-events"):
        return False
    from src.utils.observe import observe_error

    observe_error(
        "equipment",
        "windows_empty",
        event_id=event_data.get("Event", {}).get("EventID", ""),
        note="no paragraph windows for this chapter (parsed paragraphs missing "
        "absolute_number/text?): nothing asked - equipment=0 here is a FAILURE",
    )
    return True


def _extract_equipment_with_llm(
    event_data: Dict[str, Any],
    grok_client: GrokClient,
    max_retries: int,
    windows_event: Optional[Dict[str, Any]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Multi-run equipment extraction: Run-1 BROAD (recall) -> Run-2 REFINE (per-item precision).
    Returns the classified item list that _process_equipment_item consumes (same contract as the
    old single-prompt path). Run-3 disambiguation + merge remain downstream, unchanged.

    Each run is ONE stage over all its requests (``sub_events.run_all``): sync -> the calls run
    concurrently; batch collect pass -> every request is queued, then BatchModeCollecting is
    raised once (one batch round per stage, not one per item). NEVER-DROP: every broad item
    yields a refined record (or a loud fallback), per the design.
    """
    from src.extraction import sub_events as fan

    # Discovery in the chapter's paragraph windows of the parsed text (src/extraction/windows) when
    # given: items are pinned to the window paragraphs their quotes came from, and every later
    # stage (refine context, mention -> sub-event) reads the REAL event by those paragraphs.
    if _windows_empty(windows_event, event_data):
        return []
    broad_items = _extract_equipment_broad(windows_event or event_data, grok_client)
    if not broad_items:
        return []
    done = fan.run_all(
        lambda item: _refine_or_fallback(item, event_data, grok_client),
        broad_items,
        "equipment",
        event_data,
        label=lambda item: str(item.get("name") or "")[:60],
        what="refine_items",
    )
    refined: List[Dict[str, Any]] = []
    fallbacks = 0
    for _item, rec in done:
        if not rec:
            continue
        if rec.pop(
            "_refine_fallback", False
        ):  # strip transient flag; count the degradation
            fallbacks += 1
        refined.append(rec)
    # ACTIONABLE: refine FAILED to classify some items (model/parse degradation) — they survive as
    # minimal present records (never dropped), but a non-zero count is a real quality signal to act
    # on. Fires only when it genuinely happens (not a dead alarm).
    if fallbacks:
        observe(
            "equipment",
            "refine_degraded",
            status="warn",
            broad=len(broad_items),
            fallbacks=fallbacks,
            event_id=(event_data.get("Event") or {}).get("EventID", ""),
            note="refine returned no usable classification; kept minimal present record",
        )
    return fix_invalid_ulids(refined, "EquipmentID", skip_keys={_SETTLED_SE})


def _extract_equipment_broad(
    event_data: Dict[str, Any], grok_client: GrokClient
) -> List[Dict[str, Any]]:
    """Run 1 — BROAD recall, one call PER SUB-EVENT (``sub_events``): asked for the whole chapter
    at once, chapter 8 gave 99 items; one sub-event at a time, 358 / 331 / 317 (2026-11-12).
    Returns raw items [{name, original_text, paragraph_numbers}], each pinned to its sub-event's
    paragraphs. A failed sub-event is counted and alerted; the others are kept. Honors
    batch_mode (BatchModeCollecting is raised once every sub-event's request is queued).
    """
    from src.extraction import sub_events as per_sub_event

    if not per_sub_event.views(
        event_data
    ):  # no sub-events: ask about the event whole, as before
        try:
            return _extract_equipment_broad_one({}, event_data, grok_client)
        except BatchModeCollecting:
            raise
        except Exception as e:  # noqa: BLE001 - a loud empty, not a crash
            # _extract_equipment_broad_one alerts broad_failed for the whole-event call; this
            # covers the rest of the event (prompt render, cache key, pinning), which it does not
            observe_error(
                "equipment",
                "broad_event_failed",
                note="equipment extraction produced nothing for this whole event; re-run Phase 2 "
                "equipment for the book (the event is not marked processed)",
                reason=type(e).__name__,
                **_ids(event_data),
            )
            return []
    found = per_sub_event.run_sync(
        lambda se, view: _extract_equipment_broad_one(se, view, grok_client),
        event_data,
        "equipment",
    )
    return [item for items in found for item in items]


def _broad_run(se: Dict[str, Any]) -> str:
    """The BROAD run name in the cache key: whole event "broad", a sub-event "broad:<id>"."""
    if not se:
        return "broad"
    sid = (
        se.get("Sub-eventID")
        or hashlib.sha256(
            json.dumps(strip_private(se), sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
    )
    return f"broad:{sid}"


def _extract_equipment_broad_one(
    se: Dict[str, Any], view: Dict[str, Any], grok_client: GrokClient
) -> List[Dict[str, Any]]:
    """One BROAD call for one sub-event (``view`` = the event narrowed to it). Raises on failure."""
    from src.utils.prompt_loader import render_prompt

    prompt = render_prompt(
        "equipment_extract_broad",
        event_data=json.dumps(view, indent=2, sort_keys=True),
    )
    # per sub-event: the EventID alone would give every sub-event the first one's cached answer;
    # a sub-event without an ID is keyed on its content (never "broad", the whole-event key)
    _key = _equipment_run_cache_key(
        view,
        grok_client,
        _broad_run(se),
        kind="equipment_broad",
        template="equipment_extract_broad",
        inputs=view,
    )
    try:
        out = grok_client.extract_json(
            prompt, temperature=0.1, cache_type="equipment_broad", cache_key=_key
        )
    except BatchModeCollecting:
        raise
    except Exception as e:
        if (
            not se
        ):  # whole-event call; a sub-event's failure is alerted by sub_events.run_sync
            observe_error(
                "equipment",
                "broad_failed",
                note="the broad equipment call for this event failed; re-run Phase 2 equipment "
                "for the book and check the Grok errors in this log",
                reason=type(e).__name__,
                **_ids(view),
            )
        raise
    if isinstance(out, dict):
        for _k in ("Equipment", "equipment"):
            if _k in out:
                out = out[_k]
                break
    items: List[Any] = out if isinstance(out, list) else []
    return _pin_all(items, se)


# Private item keys: the sub-event an item was settled in, and (an unquoted item only) that
# sub-event's paragraph numbers as refine CONTEXT. Never cited, never persisted:
# ``_prepare_equipment_item`` pops both before the item is validated.
_SETTLED_SE = "_settled_se"
_CONTEXT_NUMS = "_context_nums"


def _pin_all(items: List[Any], se: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every answer item pinned to ``se`` (``_pin_to_sub_event``); the ones the text does not
    support dropped and counted."""
    from src.extraction.windows import observe_drops

    pinned = [_pin_to_sub_event(it, se) for it in items if isinstance(it, dict)]
    kept = [it for it in pinned if it is not None]
    observe_drops("equipment", se, unsupported=len(pinned) - len(kept))
    return kept


def _sub_event_paragraphs(se: Dict[str, Any]) -> Dict[int, str]:
    """{paragraph number: text} of one sub-event (numbers run through the whole chapter)."""
    from src.utils.paragraph_numbers import paragraph_number

    paras: Dict[int, str] = {}
    fulltext = se.get("Sub-event_fulltext", {})
    for key, text in (fulltext.items() if isinstance(fulltext, dict) else []):
        n = paragraph_number(key)
        if n is not None:
            paras[n] = str(text)
    return paras


def _pin_to_sub_event(
    item: Dict[str, Any], se: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """The item settled against the window / sub-event it was found in (``windows.settle_item``):
    its quote the source's, its paragraph_numbers the ones that quote is in - so the mention is
    attributed by them (``_find_sub_event``), never by the paragraph numbers the model gave. None
    when the text supports neither its quote nor its name. A sub-event without paragraphs: the
    item as given."""
    from src.extraction.windows import settle_item

    fulltext = se.get("Sub-event_fulltext") if isinstance(se, dict) else None
    if not isinstance(fulltext, dict) or not _sub_event_paragraphs(se):
        return item
    item = {**item, "paragraph_numbers": []}
    nums = settle_item(item, fulltext, "equipment", str(se.get("Sub-eventID", "")))
    if nums is None:
        return None
    if not item.get(
        "paragraph_numbers"
    ):  # unquoted: no citation, the window is context
        item[_SETTLED_SE] = str(se.get("Sub-eventID", ""))
        item[_CONTEXT_NUMS] = sorted(_sub_event_paragraphs(se))
    return item


def _build_extended_text(
    event_data: Dict[str, Any], paragraph_numbers: List[int]
) -> str:
    """Code-assemble extended_text = paragraph(n-1) + (n) + (n+1), VERBATIM from the event's
    Sub-event_fulltext ({"Paragraph_N": text}). Deterministic — never LLM-reproduced."""
    if not paragraph_numbers:
        return ""
    para = _paragraph_lookup(event_data)
    if not para:
        return ""
    wanted = _window_para_nums(paragraph_numbers, para)
    return "\n\n".join(para[w] for w in wanted)


def _paragraph_lookup(event_data: Dict[str, Any]) -> Dict[int, str]:
    """Gather {absolute_paragraph_number: verbatim_text} across all sub-events."""
    from src.utils.paragraph_numbers import paragraph_number

    para: Dict[int, str] = {}
    for se in event_data.get("Event", {}).get("Sub-events", []):
        for k, v in (se.get("Sub-event_fulltext") or {}).items():
            n = paragraph_number(k)
            if n is not None and isinstance(v, str):
                para[n] = v
    return para


def _window_para_nums(paragraph_numbers: List[int], para: Dict[int, str]) -> List[int]:
    """The sorted set of present paragraph numbers in the (n-1, n, n+1) windows."""
    wanted: set = set()
    for n in paragraph_numbers:
        wanted.update(w for w in (n - 1, n, n + 1) if w in para)
    return sorted(wanted)


# Side-specific equipment NAME cues (German weapon terms a US source leaves in German): if the item
# name itself is one of these, the operator is unambiguously Axis. Lower-cased substring match.
_AXIS_WEAPON_NAME_CUES = (
    "nebelwerfer",
    "werfer",
    "panzerfaust",
    "panzerschreck",
    "stug",
    "sturmgeschutz",
    "sturmgeschütz",
    "nebel",
    "flak 88",
    "88-mm flak",
    "mg 42",
    "mg 34",
    "maschinengewehr",
    "panzer iv",
    "panzer v",
    "panther",
    "tiger",
    "teller mine",
    "schu mine",
    "s-mine",
)
# Formation/command tokens that mark a side when they appear in the source span/context.
_AXIS_FORMATION_CUES = (
    "ob west",
    "oberbefehlshaber",
    "wehrmacht",
    "ss panzer",
    "panzer lehr",
    "luftwaffe",
    "panzergrenadier",
    "volksgrenadier",
    "fallschirm",
    "kampfgruppe",
)
_ALLIED_FORMATION_CUES = (
    "u.s.",
    "american",
    "u.s. army",
    "first army",
    "vii corps",
    "v corps",
    "ranger",
    "airborne division",
    "royal navy",
    "raf",
    "british second army",
)


def _formation_side(blob: str) -> tuple:
    """(side, reason) when the text names formations/commands of EXACTLY ONE side; else (None, "")."""
    axis = any(c in blob for c in _AXIS_FORMATION_CUES)
    allied = any(c in blob for c in _ALLIED_FORMATION_CUES)
    if axis and not allied:
        return "DEU", "axis_formation_only"
    if allied and not axis:
        return "USA", "allied_formation_only"
    return None, ""


def _detect_equipment_side(rec: Dict[str, Any], extended_text: str) -> tuple:
    """Return (side, reason) for an UNAMBIGUOUS single-side cue, else (None, ""). A side-specific
    weapon NAME wins; otherwise the span/context must name formations/commands of EXACTLY ONE side
    (mixed or none -> no inference)."""
    name = (rec.get("common_name") or rec.get("name") or "").lower()
    if any(c in name for c in _AXIS_WEAPON_NAME_CUES):
        return "DEU", "axis_weapon_name"
    blob = " ".join(
        [name, (rec.get("original_text") or "").lower(), (extended_text or "").lower()]
    )
    return _formation_side(blob)  # single-side formation cue, else (None, "")


def _backfill_operating_country(rec: Dict[str, Any], extended_text: str) -> None:
    """DETERMINISTIC backstop (the LLM is inconsistent on borderline spans): when refine left
    operating_country EMPTY but there is an UNAMBIGUOUS side cue, fill it in code. Fires ONLY on a
    clear single-side cue — a side-specific weapon NAME, or when the span/context names formations/
    commands of EXACTLY ONE side. Stays null (no over-reach) for cue-less or mixed-side items. Loud
    OBSERV so the deterministic fill is traceable (never a silent guess)."""
    if rec.get("operating_country"):
        return  # trust the model when it answered
    side, reason = _detect_equipment_side(rec, extended_text)
    if not side:
        return
    rec["operating_country"] = side
    observe(
        "equipment",
        "operating_country_backfilled",
        status="ok",
        item=(rec.get("common_name") or "")[:60],
        side=side,
        cue=reason,
        note="operating_country was null; filled deterministically from an unambiguous side cue",
    )


def _refine_or_fallback(
    item: Dict[str, Any], event_data: Dict[str, Any], grok_client: GrokClient
) -> Optional[Dict[str, Any]]:
    """``_refine_equipment_item``, NEVER-DROP on any error outside the refine call too: the
    broad find survives as the minimal fallback record (counted as ``refine_degraded``).
    """
    try:
        return _refine_equipment_item(item, event_data, grok_client)
    except BatchModeCollecting:
        raise
    except Exception as e:  # noqa: BLE001 - never lose the broad find
        name = str(item.get("name") or item.get("common_name") or "").strip()
        observe_error(
            "equipment",
            "refine_failed",
            note="refining this equipment item failed; the broad find was kept as a minimal "
            "record. Re-run Phase 2 equipment for the book to refine it",
            reason=type(e).__name__,
            item=name[:40],
            **_ids(event_data),
        )
        rec = _unwrap_refined_record(None, name)
        rec["original_text"] = str(item.get("original_text", "")).strip() or None
        rec["paragraph_numbers"] = list(
            item.get("paragraph_numbers") or []
        )  # pinned ints
        if item.get(_SETTLED_SE):
            rec[_SETTLED_SE] = item[_SETTLED_SE]
        return rec


def _context_nums(item: Dict[str, Any]) -> List[int]:
    """The paragraphs of the window an unquoted item was settled in (refine context only)."""
    return [n for n in item.get(_CONTEXT_NUMS) or [] if isinstance(n, int)]


def _refine_equipment_item(
    item: Dict[str, Any], event_data: Dict[str, Any], grok_client: GrokClient
) -> Optional[Dict[str, Any]]:
    """Run 2 — REFINE one broad item into a full classified record. NEVER drops: on failure returns
    a minimal record preserving name + original_text (+ extended_text) so recall is not lost.
    """
    name = str(item.get("name") or item.get("common_name") or "").strip()
    original_text = str(item.get("original_text", "")).strip()
    from src.utils.paragraph_numbers import coerce_paragraph_numbers

    # LLM output: may be ["12"], "12", 12, ... -> ints (unreadable entries dropped loudly)
    paras = coerce_paragraph_numbers(
        item.get("paragraph_numbers"), scope="equipment.broad", subject=name
    )
    extended_text = _build_extended_text(event_data, paras)
    context = extended_text or _build_extended_text(event_data, _context_nums(item))
    out = _call_refine(name, original_text, context, event_data, grok_client)
    rec = _unwrap_refined_record(out, name)
    # provenance: always carry both the tight anchor + the context window
    rec.setdefault("common_name", name)
    rec["original_text"] = original_text or rec.get("original_text")
    if extended_text:
        rec["extended_text"] = extended_text
    if paras:
        # The refine response may carry its own paragraph_numbers (LLM shape): normalise it too, and
        # fall back to the broad item's numbers.
        rec["paragraph_numbers"] = (
            coerce_paragraph_numbers(
                rec.get("paragraph_numbers"), scope="equipment.refine", subject=name
            )
            or paras
        )
    elif item.get(_SETTLED_SE):
        rec["paragraph_numbers"] = (
            []
        )  # unquoted: numbers the model gives are not credited
    if item.get(_SETTLED_SE):
        rec[_SETTLED_SE] = item[_SETTLED_SE]
    _backfill_operating_country(rec, extended_text)
    return rec


def _call_refine(
    name: str,
    original_text: str,
    extended_text: str,
    event_data: Dict[str, Any],
    grok_client: GrokClient,
) -> Any:
    """Render + call the refine prompt for one item. Propagates BatchModeCollecting; on any other
    error emits a loud OBSERV and returns None (the caller's never-drop fallback takes over).
    """
    from src.utils.prompt_loader import render_prompt

    theater_hint = (event_data.get("Event") or {}).get("Event_Name", "") or "ETO"
    prompt = render_prompt(
        "equipment_refine",
        item_name=name,
        item_original_text=original_text,
        context=extended_text[:4000],
        theater_hint=theater_hint,
    )
    # Unambiguous per-item run id: sha256 of the FULL (name, original_text) tuple — a ':'-joined
    # name:quote[:40] could alias two DISTINCT items (':' in name, or identical first-40 chars),
    # making them share a refine cache entry -> mis-classification. json.dumps delimits the parts.
    _item_sig = hashlib.sha256(
        json.dumps([name, original_text], sort_keys=True).encode("utf-8")
    ).hexdigest()
    _key = _equipment_run_cache_key(
        event_data,
        grok_client,
        f"refine:{_item_sig}",
        kind="equipment_refine",
        template="equipment_refine",
        inputs=[name, original_text, extended_text[:4000], theater_hint],
    )
    try:
        return grok_client.extract_json(
            prompt, temperature=0.1, cache_type="equipment_refine", cache_key=_key
        )
    except BatchModeCollecting:
        raise
    except (
        Exception
    ) as e:  # noqa: BLE001 - never lose the item; caller emits a minimal record
        observe_error(
            "equipment",
            "refine_failed",
            note="the refine call for this equipment item failed; the broad find is kept as a "
            "minimal record. Re-run Phase 2 equipment for the book to refine it",
            reason=type(e).__name__,
            item=name[:40],
            **_ids(event_data),
        )
        return None


def _unwrap_refined_record(out: Any, name: str) -> Dict[str, Any]:
    """Pull the single refined record out of the model response. NEVER-DROP: if the response is
    empty/unusable, return a minimal record preserving the broad find so recall is not lost.
    """
    if isinstance(out, dict):
        for _k in ("Equipment", "equipment"):
            lst = out.get(_k)
            if isinstance(lst, list) and lst:
                return lst[0]
        if out.get("common_name"):
            return out
    # NEVER-DROP: a broad find IS a source assertion of presence; stamp assertion_source so the
    # downstream assertion gate (_equipment_mention_fails_gate) KEEPS it instead of silently
    # dropping a present mention with no assertion_source. Recall must not be lost on refine failure.
    return {
        "common_name": name,
        "name": name,
        "category": "other",
        "presence": "unknown",  # the source's words were not classified: never invented "present"
        "assertion_source": "narrative",  # the assertion gate still keeps it (recall is not lost)
        "_refine_fallback": True,  # transient flag: refine produced nothing usable (stripped below)
    }


def _kind_model(grok_client: GrokClient, kind: str) -> str:
    """The model ``kind`` (a cache type) is answered by; "default" for a client without one."""
    _get_model = getattr(grok_client, "_get_model", None)
    return str(_get_model(kind)) if callable(_get_model) else "default"


def _equipment_run_cache_key(
    event_data: Dict[str, Any],
    grok_client: GrokClient,
    run: str,
    *,
    kind: str,
    template: str,
    inputs: Any,
) -> Optional[str]:
    """Stable per-RUN (and per-item for refine) cache key: the EventID and ``run`` ('broad:<id>' or
    'refine:<sig>') scope it; the model of ``kind``, the prompt ``template`` and the exact
    ``inputs`` of the user message are folded in (``cache_identity``), so an edited prompt or a
    changed text gets a fresh answer while an unchanged one still hits. None without an EventID.
    The equipment calls send no system prompt, so none is part of the key.
    """
    _event_id = (event_data.get("Event") or {}).get("EventID", "")
    if not _event_id:
        return None
    return content_cache_key(
        "equipment:v3",
        _kind_model(grok_client, kind),
        f"{run}:{_event_id}",
        template=template,
        inputs=inputs,
    )


def _warn_sub_event_unmatched(
    event_data: Dict[str, Any],
    paragraph_numbers: List[int],
    reason: str = "no_paragraph_match",
) -> None:
    """No single sub-event can be attributed to the item: counted, actionable."""
    observe_warn_counted(
        "equipment",
        "sub_event_unmatched",
        key=(reason,),
        event_id=event_data["Event"].get("EventID", ""),
        paragraphs=",".join(str(n) for n in paragraph_numbers[:5]),
        note="the mention has no sub-event (Sub_eventID left null, no guess, no date link): its "
        "paragraphs match no sub-event or it has none and the event has several; review "
        "events coverage for this EventID",
    )


def _match_sub_event(
    sub_events: List[Dict[str, Any]],
    paragraph_numbers: List[int],
    settled_se: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The sub-event holding the paragraphs, or (unquoted) the one the item was settled in."""
    from src.utils.paragraph_numbers import paragraph_number as _para_number

    for se in sub_events:
        if not paragraph_numbers:
            if settled_se and se.get("Sub-eventID") == settled_se:
                return se
            continue
        fulltext = se.get("Sub-event_fulltext", {})
        if isinstance(fulltext, dict) and any(
            _para_number(key) in paragraph_numbers for key in fulltext
        ):
            return se
    return None


def _find_sub_event(
    event_data: Dict[str, Any],
    paragraph_numbers: List[int],
    settled_se: Optional[str] = None,
) -> Dict[str, Any]:
    """Find the sub-event matching the given paragraph numbers; an item with no paragraphs
    (unquoted) belongs to the sub-event it was settled in (``settled_se``). Never guesses:
    returns {} unless the match is unambiguous (or the event has exactly one sub-event).
    """
    sub_events = event_data["Event"].get("Sub-events", [])
    if not sub_events:
        return {}
    found = _match_sub_event(sub_events, paragraph_numbers, settled_se)
    if found is not None:
        return found
    if len(sub_events) == 1:
        return sub_events[0]
    _warn_sub_event_unmatched(
        event_data,
        paragraph_numbers,
        "no_paragraph_match" if paragraph_numbers else "no_paragraphs_unsettled",
    )
    return {}


def _build_mention(
    eq: EquipmentExtraction,
    event_data: Dict[str, Any],
    using_unit: Optional[Dict[str, str]],
    using_person: Optional[Dict[str, str]],
    performance_notes: Optional[Dict[str, List[str]]],
    supporting_units: List[Dict[str, Any]],
    dates_index: Dict[str, Dict[str, str]],
    output_root: Path,
    places_index: Optional[Dict[str, str]] = None,
    settled_se: Optional[str] = None,
) -> Dict[str, Any]:
    """Build equipment mention with all metadata."""
    sub_event = _find_sub_event(event_data, eq.paragraph_numbers, settled_se)
    mention = {
        "EventID": event_data["Event"]["EventID"],
        "Sub_eventID": sub_event.get("Sub-eventID"),
    }

    # Add metadata and event names
    _add_metadata_to_mention(mention, event_data)
    _add_event_names_to_mention(mention, event_data)

    _populate_mention_fields(mention, eq, sub_event, places_index)

    # Link to date
    _link_date_to_mention(mention, dates_index, output_root)

    # Add linked entities
    if using_unit:
        mention["using_unit"] = using_unit
    if using_person:
        mention["using_person"] = using_person
    if supporting_units:
        mention["supporting_units"] = supporting_units
    if performance_notes:
        mention["performance_notes"] = performance_notes

    return mention


def _copy_component(mention: Dict[str, Any], eq: EquipmentExtraction) -> None:
    """Ammunition is a component of the weapon that fires it (owner 2026-12-16)."""
    if eq.component:
        mention["component"] = eq.component
        if eq.component_name:
            mention["component_name"] = eq.component_name


def _populate_mention_fields(
    mention: Dict[str, Any],
    eq: EquipmentExtraction,
    sub_event: Dict[str, Any],
    places_index: Optional[Dict[str, str]],
) -> None:
    """Populate the equipment-specific per-mention fields (quantity/operator/place/…)."""
    if eq.paragraph_numbers:
        mention["paragraph_numbers"] = eq.paragraph_numbers
    if eq.variant_mentioned:
        mention["variant_mentioned"] = eq.variant_mentioned
    if eq.context:
        mention["context"] = eq.context
    if eq.original_text:
        mention["original_text"] = eq.original_text
    # Per-mention operator (distinct from the equipment type's country_of_origin)
    if eq.operating_country:
        mention["operating_country"] = eq.operating_country
    if eq.captured:
        mention["captured"] = True
    _copy_component(mention, eq)
    # Per-mention quantity: exact number AND/OR the verbatim count phrase.
    if eq.quantity is not None:
        mention["quantity"] = eq.quantity
    if eq.quantity_text:
        mention["quantity_text"] = eq.quantity_text
    _resolve_mention_place(mention, eq, sub_event, places_index)
    if eq.assertion_source:
        mention["assertion_source"] = eq.assertion_source


def _resolve_place_id(
    place_name: str, places_index: Optional[Dict[str, str]]
) -> Optional[str]:
    """Resolve a stated place_name to a single PlaceID, fuzzily.

    The index is alias-aware (keyed on current_name + aliases, lowercased). Matching, in
    order of confidence: exact -> whole-word containment (longest key) -> SequenceMatcher
    ratio >= 0.88 (conservative — guards against e.g. Carentan vs Cherbourg). Below
    threshold -> no match (leave PlaceID null; never guess).
    """
    if not place_name or not places_index:
        return None
    name = place_name.lower().strip()
    if name in places_index:
        return places_index[name]
    return _place_contains_match(name, places_index) or _place_fuzzy_match(
        name, places_index
    )


def _place_contains_match(name: str, places_index: Dict[str, str]) -> Optional[str]:
    """Longest index key that appears as a whole-word phrase in the stated name."""
    import re as _re

    best_pid = None
    best_len = 0
    for key, pid in places_index.items():
        if len(key) >= 4 and len(key) > best_len:
            if _re.search(rf"\b{_re.escape(key)}\b", name):
                best_len, best_pid = len(key), pid
    return best_pid


def _place_fuzzy_match(
    name: str, places_index: Dict[str, str], threshold: float = 0.88
) -> Optional[str]:
    """Best SequenceMatcher match at or above a conservative threshold, else None."""
    from difflib import SequenceMatcher as _SM

    best_pid = None
    best_ratio = 0.0
    for key, pid in places_index.items():
        ratio = _SM(None, name, key).ratio()
        if ratio > best_ratio:
            best_ratio, best_pid = ratio, pid
    return best_pid if best_ratio >= threshold else None


def _resolve_mention_place(
    mention: Dict[str, Any],
    eq: EquipmentExtraction,
    sub_event: Dict[str, Any],
    places_index: Optional[Dict[str, str]],
) -> None:
    """A mention is ONE assertion about ONE place. Resolve the mention's OWN stated
    place_name to a single PlaceID (authoritative — what the source said); only when no
    place_name was stated, fall back to the sub-event's place if it is a single one."""
    if eq.place_name:
        mention["place_name"] = eq.place_name
        place_id = _resolve_place_id(eq.place_name, places_index)
        if place_id:
            mention["PlaceID"] = place_id
        return
    sub_places = sub_event.get("places") or []
    if len(sub_places) == 1:
        mention["PlaceID"] = sub_places[0]


def _build_equipment_data(eq: EquipmentExtraction) -> Dict[str, Any]:
    """Build equipment data dict from extraction."""
    equipment_data = {
        "common_name": eq.common_name,
        "technical_identifier": eq.technical_identifier or eq.common_name,
        "category": eq.category,
        # presence/absence is a first-class fact (absent/shortage equipment is valid signal) —
        # persist it so downstream (incl. the logistics cross-link for logistics-caused absences)
        # can act on it. Default 'present'.
        "presence": eq.presence or "present",
    }
    if eq.extended_text:
        equipment_data["extended_text"] = eq.extended_text
    _add_optional_equipment_fields(equipment_data, eq)
    return equipment_data


def _add_optional_equipment_fields(
    equipment_data: Dict[str, Any], eq: "EquipmentExtraction"
) -> None:
    """Attach the optional/present-only fields to the equipment record dict (in place)."""
    if eq.absence_reason:
        equipment_data["absence_reason"] = eq.absence_reason
    if eq.description:
        equipment_data["description"] = eq.description
    if eq.alternate_names:
        equipment_data["alternate_names"] = list(eq.alternate_names)  # type: ignore[assignment]
    if eq.subcategory:
        equipment_data["subcategory"] = eq.subcategory
    if eq.country_of_origin:
        equipment_data["country_of_origin"] = _normalize_origin(eq.country_of_origin)
    if eq.variants:
        equipment_data["variants"] = [v.model_dump() for v in eq.variants]  # type: ignore[assignment]
    if eq.specifications:
        equipment_data["specifications"] = dict(eq.specifications)  # type: ignore[assignment]


def _recheck_equipment_fields(
    equipment_data: Dict[str, Any],
    mention: Dict[str, Any],
    grok_client: Optional[GrokClient],
) -> None:
    """Source-first gap-fill of the record's missing country_of_origin/category (quantity and
    place are the mention's, from refine) from the mention's retained original_text, before
    merge/dedup. The
    recheck reads event_mentions[].original_text; pass the mention context transiently so
    it doesn't leak into the merge payload. Fail-open."""
    if not grok_client:
        return
    from src.extraction.equipment_source_recheck import recheck_equipment_from_source

    injected = "event_mentions" not in equipment_data
    if injected:
        equipment_data["event_mentions"] = [mention]
    try:
        recheck_equipment_from_source(equipment_data, grok_client)
    except BatchModeCollecting:
        raise  # batch collect pass: queued; the record must not be written without it
    except Exception as e:  # noqa: BLE001 - never block extraction
        logger.debug("equipment source-recheck skipped: %s", e)
    finally:
        if injected:
            equipment_data.pop("event_mentions", None)


def _coerce_equipment_common_name(eq_data: Dict[str, Any]) -> None:
    """FIELD ALIGNMENT (XChannel-8 2026-10-29, groups-class bug): prompts/equipment.yaml instructs
    the model to emit "name" (e.g. "M4 Sherman"), but EquipmentExtraction REQUIRES common_name.
    Without this, every item failed model_validate -> "Skipping invalid equipment" -> 0 equipment
    persisted on a chapter that clearly has equipment. Map name->common_name when common_name is
    absent (resilient to either field; mirrors the places.py current_name coercion). In place.
    """
    if (
        isinstance(eq_data, dict)
        and not eq_data.get("common_name")
        and eq_data.get("name")
    ):
        eq_data["common_name"] = eq_data["name"]


def _equipment_is_formation_leak(eq: "EquipmentExtraction") -> bool:
    """FORMATION-LEAK GATE: broad can over-capture a UNIT/FORMATION (division/regiment/corps) as
    equipment; refine flags it with NOT_EQUIPMENT_FORMATION at the start of context. The caller
    routes it OUT of equipment (belongs to groups) and reports it as a drop. True = routed out.
    """
    return (eq.context or "").startswith("NOT_EQUIPMENT_FORMATION")


def _equipment_mention_fails_gate(eq: "EquipmentExtraction") -> bool:
    """Assertion gate: a PRESENT mention requires an assertion_source (rejects ambient/stock
    footage). An ABSENT/SHORTAGE mention is ITSELF an assertion ("no supporting artillery" IS the
    stated fact) and is KEPT even without assertion_source — dropping it would lose a valid
    equipment fact (XChannel-8 absence class). True = drop."""
    is_absence = (eq.presence or "present") in ("absent", "shortage")
    return not eq.assertion_source and not is_absence


# --- per-item validation: repair a bad OPTIONAL field, count every drop ---------------------------
# Drop classes (what to fix): prompt_contract = the model answered as the prompt allows and the
# validator rejects it (fix the prompt or the validator); model_output = the model returned
# something unusable (re-run the book); code = a defect here.
_REQUIRED_FIELDS = frozenset(
    n for n, f in EquipmentExtraction.model_fields.items() if f.is_required()
)
_MAX_REPAIR_ROUNDS = 3
_REPAIR_ACTION = (
    "the item and its quote were kept and only this field was repaired: if it repeats, align the "
    "equipment prompt and EquipmentExtraction (src/extraction/equipment.py)"
)
_DROP_TALLY: Dict[str, Dict[str, int]] = {}
_DROP_TALLY_LOCK = threading.Lock()


def _tally_drop(event_id: str, reason: str) -> None:
    with _DROP_TALLY_LOCK:
        by_reason = _DROP_TALLY.setdefault(event_id, {})
        by_reason[reason] = by_reason.get(reason, 0) + 1


def _take_drop_tally(event_id: str) -> Dict[str, int]:
    """The per-reason drop counts of one event since the last call (the yield rollup reads it)."""
    with _DROP_TALLY_LOCK:
        return _DROP_TALLY.pop(event_id, {})


def _drop_item(
    eq_data: Any,
    ctx: Dict[str, Any],
    *,
    reason: str,
    klass: str,
    field: str = "",
    message: str = "",
) -> None:
    """One dropped item: reported through ``report_drop`` (sub-event, quote, field, message) and
    tallied for the event's yield rollup."""
    is_dict = isinstance(eq_data, dict)
    report_drop(
        "equipment",
        klass,
        field or reason,
        f"{reason}: {message}" if message else reason,
        sub_event_id=ctx.get("sub_event", ""),
        event_id=ctx.get("event_id", ""),
        quote=str(eq_data.get("original_text") or "") if is_dict else "",
        item=eq_data,
    )
    _tally_drop(str(ctx.get("event_id", "")), reason)


# the prompt (equipment_refine) says a record's presence is NEVER null; every other optional field
# it lets the model leave null
_PROMPT_FORBIDS_NULL = frozenset({"presence"})
_PRESENCE_VALUES = frozenset({"present", "absent", "shortage", "unknown"})


def _count_repair(
    eq_data: Dict[str, Any],
    field: str,
    action: str,
    ctx: Dict[str, Any],
    msg: str,
    raw: Any,
) -> None:
    """One counted ``equipment.field_repaired`` (the item and its quote are kept). ``raw`` is the
    value the model returned: the class is the prompt's contract when it is a null the prompt
    allows for THIS field, otherwise the model's output."""
    klass = (
        PROMPT_CONTRACT
        if raw is None and field not in _PROMPT_FORBIDS_NULL
        else MODEL_OUTPUT
    )
    observe_warn_counted(
        "equipment",
        "field_repaired",
        key=(field, action),
        note=_REPAIR_ACTION,
        field=field,
        action=action,
        drop_class=klass,
        sub_event=ctx.get("sub_event", ""),
        quote=str(eq_data.get("original_text") or "")[:80],
        err=msg[:200],
        event_id=ctx.get("event_id", ""),
    )


def _repair_presence(eq_data: Dict[str, Any], ctx: Dict[str, Any]) -> None:
    """presence must be present/absent/shortage/unknown (any case); anything else, or null, becomes
    "unknown" (counted): it is never defaulted to "present", the source may not say."""
    if "presence" not in eq_data:
        return
    raw = eq_data["presence"]
    value = raw.strip().lower() if isinstance(raw, str) else raw
    if value in _PRESENCE_VALUES:
        eq_data["presence"] = value
        return
    eq_data["presence"] = "unknown"
    _count_repair(
        eq_data, "presence", "presence_unknown", ctx, f"{raw!r} is not allowed", raw
    )


def _repair_field(
    eq_data: Dict[str, Any], field: str, ctx: Dict[str, Any], err: Any
) -> None:
    """Repair or drop ONE bad optional field in place (the item and its quote are kept), counted."""
    raw = eq_data.get(field)
    if field == "quantity":
        if isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
            if str(raw).strip() and not eq_data.get("quantity_text"):
                eq_data["quantity_text"] = str(raw).strip()
        eq_data[field], action = None, "quantity_to_text"
    elif field == "paragraph_numbers":
        eq_data[field] = coerce_paragraph_numbers(raw, scope="equipment.item")
        action = "paragraph_numbers_coerced"
    else:
        eq_data.pop(field, None)
        action = "field_dropped"
    _count_repair(eq_data, field, action, ctx, str(err.get("msg", "")), raw)


def _drop_fatal(eq_data: Any, ctx: Dict[str, Any], errors: Sequence[Any]) -> bool:
    """Drop the item (counted) when an error is on a required field; True = dropped."""
    fatal = [x for x in errors if not x["loc"] or x["loc"][0] in _REQUIRED_FIELDS]
    if not fatal:
        return False
    x = fatal[0]
    field = str(x["loc"][0]) if x["loc"] else ""
    _drop_item(
        eq_data,
        ctx,
        reason=f"required:{field}:{x['type']}",
        klass=MODEL_OUTPUT,
        field=field,
        message=str(x["msg"]),
    )
    return True


def _validate_item(
    eq_data: Any, ctx: Dict[str, Any]
) -> Optional["EquipmentExtraction"]:
    """The EquipmentExtraction for ``eq_data``. A bad optional field is repaired (counted) and the
    item kept; a bad required field, or anything unexpected, is a counted drop (None).
    """
    if not isinstance(eq_data, dict):
        _drop_item(eq_data, ctx, reason="not_an_object", klass=MODEL_OUTPUT)
        return None
    _coerce_equipment_common_name(eq_data)
    _repair_presence(eq_data, ctx)
    for _ in range(_MAX_REPAIR_ROUNDS):
        try:
            return EquipmentExtraction.model_validate(eq_data)
        except ValidationError as e:
            errors = e.errors()
        except (
            Exception
        ) as e:  # noqa: BLE001 - a defect here is counted, never crashes a chapter
            _drop_item(
                eq_data, ctx, reason=type(e).__name__, klass=CODE, message=str(e)
            )
            return None
        if _drop_fatal(eq_data, ctx, errors):
            return None
        for x in errors:
            _repair_field(eq_data, str(x["loc"][0]), ctx, x)
    _drop_item(
        eq_data, ctx, reason="repair_exhausted", klass=CODE, message="still invalid"
    )
    return None


def _validate_and_gate_equipment(
    eq_data: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
) -> Optional["EquipmentExtraction"]:
    """Validate the raw item and apply the drop gates. Returns the EquipmentExtraction to persist,
    or None when the item is invalid, fails the assertion gate, or is a formation leak. Every drop
    is a counted ``equipment.item_dropped`` (``ctx``: sub_event, event_id, book).
    """
    ctx = ctx or {}
    eq = _validate_item(eq_data, ctx)
    if eq is None:
        return None
    # ASSERTION GATE: a present-mention needs an assertion_source (reject ambient/stock footage);
    # an ABSENT/SHORTAGE mention is itself an assertion and is kept.
    if _equipment_mention_fails_gate(eq):
        _drop_item(
            eq_data,
            ctx,
            reason="no_assertion_source",
            klass=MODEL_OUTPUT,
            field="assertion_source",
            message="a present mention without assertion_source (ambient/unasserted)",
        )
        return None
    # FORMATION-LEAK GATE: a unit/formation captured as equipment is routed out (loud OBSERV).
    if _equipment_is_formation_leak(eq):
        _drop_item(
            eq_data,
            ctx,
            reason="formation_leak",
            klass=MODEL_OUTPUT,
            field="context",
            message=f"unit/formation captured as equipment, belongs to groups: "
            f"{(eq.common_name or '')[:60]}",
        )
        return None
    return eq


def _process_equipment_item(
    eq_data: Dict[str, Any],
    event_data: Dict[str, Any],
    people_index: Dict[str, str],
    people_groups_index: Dict[str, str],
    dates_index: Dict[str, Dict[str, str]],
    output_root: Path,
    output_dir: Path,
    equipment_index: Dict[str, Path],
    grok_client: GrokClient,
    enable_enrichment: bool = False,
    places_index: Optional[Dict[str, str]] = None,
) -> Optional[Path]:
    """Process a single equipment item. Returns equipment file path or None."""
    prepared = _prepare_equipment_item(
        eq_data,
        event_data,
        people_index,
        people_groups_index,
        dates_index,
        output_root,
        equipment_index,
        grok_client,
        places_index,
    )
    if prepared is None:
        return None
    return _persist_equipment_item(
        prepared,
        people_index,
        output_dir,
        equipment_index,
        grok_client,
        enable_enrichment,
    )


def _prepare_equipment_item(
    eq_data: Dict[str, Any],
    event_data: Dict[str, Any],
    people_index: Dict[str, str],
    people_groups_index: Dict[str, str],
    dates_index: Dict[str, Dict[str, str]],
    output_root: Path,
    equipment_index: Dict[str, Path],
    grok_client: GrokClient,
    places_index: Optional[Dict[str, str]] = None,
) -> Optional[Tuple["EquipmentExtraction", Dict[str, Any], Dict[str, Any]]]:
    """Everything before a write: validate + gate, link, build the mention and record, resolve
    the canonical identity, re-check fields from the source. Writes nothing, so the items of a
    chapter can be prepared concurrently (and, on a batch collect pass, all queued at once).
    Returns (eq, mention, equipment_data) or None when the item is gated out."""
    settled_se = eq_data.get(_SETTLED_SE)
    eq_data = {
        k: v for k, v in eq_data.items() if k not in (_SETTLED_SE, _CONTEXT_NUMS)
    }
    eq = _validate_and_gate_equipment(
        eq_data, {"sub_event": str(settled_se or ""), **_ids(event_data)}
    )
    if eq is None:
        return None

    # Link entities
    using_unit = _link_entity(eq.using_unit_name, people_groups_index, "unit")
    using_person = _link_entity(eq.using_person_name, people_index, "person")
    performance_notes = _build_performance_notes(eq)
    supporting_units = _link_supporting_units(
        eq.supporting_units, people_groups_index, eq.category, equipment_index
    )

    # Build mention and equipment data
    mention = _build_mention(
        eq,
        event_data,
        using_unit,
        using_person,
        performance_notes,
        supporting_units,
        dates_index,
        output_root,
        places_index,
        settled_se,
    )
    equipment_data = _build_equipment_data(eq)

    # Resolve canonical identity BEFORE matching so it can serve as the merge key (lets
    # the disambiguator actually prevent cross-naming splits: M4 vs Sherman V -> one
    # record). Stamps canonical_name/identity_source/country_of_origin on equipment_data.
    if grok_client:
        _resolve_canonical_identity(equipment_data, grok_client)

    # SOURCE-RECHECK: recover the record's missing country_of_origin (the dedup veto) and
    # category from the retained original_text BEFORE merge/dedup.
    _recheck_equipment_fields(equipment_data, mention, grok_client)
    _apply_naming_rules(equipment_data, mention)
    return eq, mention, equipment_data


def _apply_naming_rules(
    equipment_data: Dict[str, Any], mention: Dict[str, Any]
) -> None:
    """Owner 2026-12-16 (equipment review), deterministic, before the record is matched:

    * AMMUNITION is a component of the weapon designed to fire it: "88-mm. shells" is a mention
      of the 88-mm weapon (``component: ammunition``, the ammunition as written kept), not an item;
    * a GENERIC item named by a class word only ("artillery", "mines") has no design origin and is
      its OPERATOR's, from the context: "German artillery" and "American artillery" are two records.
    """
    from src.extraction import equipment_naming as naming
    from src.extraction.equipment_identity import GENERIC, deterministic_scope

    name = equipment_data.get("common_name") or ""
    if naming.is_ammunition(name) and naming.bare_caliber(name):
        mention.setdefault("component", "ammunition")
        mention.setdefault("component_name", name)
        weapon = naming.bare_caliber(name) or name
        _rename(equipment_data, name, weapon)
        return
    if naming.is_conjunction(name):
        observe_info(
            "equipment",
            "conjunction_name",
            name=name[:60],
            note="two items in one name: the extraction prompt asks for one entry each",
        )
    scope = deterministic_scope(
        name,
        equipment_data.get("category"),
        _is_alias_name(name),
        _GENERIC_EQUIPMENT_WORDS,
        equipment_data.get("subcategory"),
    )
    if scope != GENERIC or any(c.isdigit() for c in name):
        return
    equipment_data["identity_scope"] = GENERIC
    equipment_data.pop("country_of_origin", None)  # a class word has no design origin
    _rename(
        equipment_data,
        name,
        naming.qualify_generic(name, mention.get("operating_country")),
    )


def _rename(equipment_data: Dict[str, Any], old: str, new: str) -> None:
    """``new`` is the record's name (and its bare technical_identifier: the matcher reads it before
    the name); the name as written stays findable as an alternate."""
    if not new or new == old:
        return
    equipment_data["common_name"] = new
    if (equipment_data.get("technical_identifier") or "") in ("", old):
        equipment_data["technical_identifier"] = new
    alternates = equipment_data.setdefault("alternate_names", [])
    if old and old not in alternates:
        alternates.append(old)


def _link_record_level(
    eq: "EquipmentExtraction",
    equipment_data: Dict[str, Any],
    people_index: Dict[str, str],
    output_dir: Path,
    equipment_index: Dict[str, Path],
    grok_client: GrokClient,
    mention: Dict[str, Any],
) -> None:
    """Stamp the narrative-sourced record-level links on ``equipment_data``."""

    # Record-level related_equipment (narrative-sourced). Resolve/auto-create distinct
    # related records so links carry a real EquipmentID.
    if eq.related_equipment:
        equipment_data["related_equipment"] = _link_related_equipment(
            eq.related_equipment,
            equipment_index,
            output_dir,
            grok_client,
            mention,
        )

    # Record-level crew_accounts (narrative-sourced; original_text mandatory; person-linked)
    if eq.crew_accounts:
        linked_accounts = _link_crew_accounts(eq.crew_accounts, people_index)
        if linked_accounts:
            equipment_data["crew_accounts"] = linked_accounts

    # Record-level environmental_performance (condition-linked; original_text mandatory)
    if eq.environmental_performance:
        linked_env = _link_environmental_performance(eq.environmental_performance)
        if linked_env:
            equipment_data["environmental_performance"] = linked_env


def _persist_equipment_item(
    prepared: Tuple["EquipmentExtraction", Dict[str, Any], Dict[str, Any]],
    people_index: Dict[str, str],
    output_dir: Path,
    equipment_index: Dict[str, Path],
    grok_client: GrokClient,
    enable_enrichment: bool = False,
) -> Optional[Path]:
    """Link related records and merge or create the equipment file. Writes, so the items of a
    chapter are persisted one after another. On a batch collect pass a call here (vessel
    disambiguation, enrichment) raises BatchModeCollecting before this item's record is written;
    an item already written is a no-op when its chapter is processed again (one mention per
    sub-event)."""
    eq, mention, equipment_data = prepared
    _link_record_level(
        eq,
        equipment_data,
        people_index,
        output_dir,
        equipment_index,
        grok_client,
        mention,
    )

    # Merge or create
    try:
        eq_file = merge_or_create_equipment(
            equipment_data,
            mention,
            output_dir,
            equipment_index,
            grok_client,
            enable_enrichment,
        )
        logger.debug("Updated equipment file: %s", eq_file.name)
        return eq_file
    except BatchModeCollecting:
        raise  # batch collect pass: a Grok call was queued; the retrieve pass saves it
    except Exception as e:
        observe_error(
            "equipment",
            "save_failed",
            note="an equipment record was NOT written; re-run Phase 2 equipment for the book",
            item=str(eq.common_name)[:60],
            reason=type(e).__name__,
            event_id=mention.get("EventID", "") if isinstance(mention, dict) else "",
            book=current_book.get() or "",
        )
        return None


def _load_event_data(event_file: Path) -> Optional[Dict[str, Any]]:
    """Load and validate event data from file."""
    event_data = read_json(
        event_file,
        default=None,
        on_corrupt=ALERT,
        scope="equipment",
        note=f"{event_file.name} cannot be read, so no equipment is extracted from it; repair "
        "the file (re-run Phase 2 events for the chapter), then re-run the step",
    )
    if event_data is None:
        logger.error("Failed to load event file %s (missing or unreadable)", event_file)
        return None

    if not _validate_event_data(event_data, event_file):
        return None

    return event_data


def _rebuild_index_alerted(output_dir: Path) -> None:
    """Rebuild equipment/index.json; a failure is alerted (never raised) so the chapter's other
    work finishes."""
    try:
        generate_equipment_index(output_dir)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "equipment",
            "index_generation_failed",
            note="equipment/index.json was NOT rebuilt, so new records are missing from it; "
            "fix the error named here and re-run Phase 2 equipment (or rebuild the index)",
            error=f"{type(e).__name__}: {e}",
        )


def _finalize_extraction(
    output_dir: Path,
    modified_files: List[Path],
    event_file: Path,
    processed: Dict[str, bool],
) -> None:
    """Generate index and mark event as processed."""
    if modified_files:
        _rebuild_index_alerted(output_dir)

    processed[str(event_file)] = True
    save_processed_registry(output_dir, "equipment", {str(event_file): True})


def _link_supporting_units(
    supporting_units_in: List["SupportingUnitInput"],
    people_groups_index: Dict[str, str],
    equipment_category: str,
    equipment_index: Optional[Dict[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """Link supporting units to IDs.

    - support_type is the SUPPORTING unit's OWN arm (e.g. a P-47 wing supporting a tank
      is 'aircraft'), NOT the parent equipment's category. Falls back to the parent
      category only if the supporting unit's type is unknown.
    - Resolves PeopleGroupID by unit_name and EquipmentID by equipment_name.
    """
    linked: List[Dict[str, Any]] = []
    for su in supporting_units_in:
        support: Dict[str, Any] = {
            "support_type": su.support_type or equipment_category,
        }
        if su.unit_name:
            support["unit_name"] = su.unit_name
            group_id = people_groups_index.get(su.unit_name)
            if group_id:
                support["PeopleGroupID"] = group_id
            else:
                logger.debug("Supporting unit not found: %s", su.unit_name)
        if su.equipment_name:
            support["equipment_name"] = su.equipment_name
            eq_id = _resolve_support_equipment_id(su.equipment_name, equipment_index)
            if eq_id:
                support["EquipmentID"] = eq_id
        linked.append(support)
    return linked


def _resolve_support_equipment_id(
    name: str, equipment_index: Optional[Dict[str, Path]]
) -> Optional[str]:
    """Resolve a supporting unit's equipment name to an EquipmentID. Mirrors the main
    match path (not just exact): exact → curated-alias canonical → fuzzy, so a nickname or
    variant ("Jug", "Thunderbolt", "P-47D") links to the canonical P-47 record."""
    if not equipment_index:
        return None
    # exact
    path = equipment_index.get(name)
    # curated-alias canonical (sherman -> m4 sherman); match case-insensitively
    if not path:
        canonical = _equipment_aliases().get(_normalize_designation(name))
        if canonical:
            lower = {k.lower(): v for k, v in equipment_index.items()}
            path = lower.get(canonical.lower())
    # fuzzy (reuse the main matcher), then map matched key -> path
    if not path:
        matched = _fuzzy_match_equipment(name, equipment_index)
        if matched:
            path = equipment_index.get(matched)
    if not path:
        return None
    rec = load_record(
        Path(path), "equipment"
    )  # best-effort link; corrupt: alerted once
    return rec.get("EquipmentID") if rec else None


def _link_crew_accounts(
    crew_in: List["CrewAccountInput"], people_index: Dict[str, str]
) -> List[Dict[str, Any]]:
    """Build record-level crew_accounts (narrative-sourced). Require original_text (source
    tracking is mandatory — drop accounts without it). Resolve person_name -> PersonID via
    the people index (exact then fuzzy)."""
    linked: List[Dict[str, Any]] = []
    for acc in crew_in:
        if not acc.original_text:
            logger.debug("Dropping crew account without original_text (untraceable)")
            continue
        entry: Dict[str, Any] = {
            "person_name": acc.person_name,
            "role": acc.role,
            "observations": acc.observations,
            "original_text": acc.original_text,
            "book": acc.book,
        }
        if acc.person_name:
            pid = _resolve_person_id(acc.person_name, people_index)
            if pid:
                entry["PersonID"] = pid
        linked.append(entry)
    return linked


def _link_environmental_performance(
    env_in: List["EnvironmentalPerformanceInput"],
) -> List[Dict[str, Any]]:
    """Build record-level environmental_performance (condition-linked, narrative-sourced).
    original_text is mandatory — drop untraceable entries."""
    linked: List[Dict[str, Any]] = []
    for ep in env_in:
        if not ep.original_text:
            logger.debug("Dropping environmental_performance without original_text")
            continue
        linked.append(
            {
                "condition": ep.condition,
                "effect": ep.effect,
                "original_text": ep.original_text,
            }
        )
    return linked


def _resolve_person_id(
    name: str, people_index: Dict[str, str], threshold: float = 0.88
) -> Optional[str]:
    """Resolve a person name to a PersonID: exact (case-insensitive) then conservative
    fuzzy. The people index is keyed on the raw name, so compare case-insensitively."""
    key = name.strip().lower()
    lower_index = {k.lower(): v for k, v in people_index.items()}
    if key in lower_index:
        return lower_index[key]
    best, best_ratio = None, 0.0
    for pname, pid in lower_index.items():
        ratio = SequenceMatcher(None, key, pname).ratio()
        if ratio > best_ratio:
            best_ratio, best = ratio, pid
    return best if best_ratio >= threshold else None


def _link_related_equipment(
    related_in: List["RelatedEquipmentInput"],
    equipment_index: Dict[str, Path],
    output_dir: Path,
    grok_client: Optional[GrokClient] = None,
    source_mention: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Build the record-level related_equipment list. Each entry is narrative-sourced
    (original_text retained). Resolve name->EquipmentID; auto-create a minimal distinct
    record when the related piece has no record yet (minimal schema = EquipmentID +
    common_name). Never called for inline sub-designations (prompt keeps those out)."""
    linked: List[Dict[str, Any]] = []
    for rel in related_in:
        if not rel.name:
            continue
        entry: Dict[str, Any] = {
            "relationship": rel.relationship,
            "name": rel.name,
            "basis": rel.basis,
            "original_text": rel.original_text,
        }
        eq_id = _resolve_support_equipment_id(rel.name, equipment_index)
        if not eq_id:
            # Auto-create a minimal distinct record so the link resolves to a real ID.
            eq_id = _autocreate_minimal_equipment(
                rel.name,
                equipment_index,
                output_dir,
                grok_client,
                _stub_mention(source_mention, rel.original_text, rel.relationship),
            )
        if eq_id:
            entry["EquipmentID"] = eq_id
        linked.append(entry)
    return linked


# WHERE a stub is named in the source - what it inherits from the mention of the record that names
# it. Only the event and paragraphs: the source names it there, it does not say it was present
# (no sub-event, date, operator or quantity claims).
_SOURCE_LOCATION_KEYS = ("EventID", "Event_Name", "paragraph_numbers", "book")


def _stub_mention(
    source_mention: Optional[Dict[str, Any]],
    original_text: Optional[str],
    relation: str = "",
) -> Optional[Dict[str, Any]]:
    """The provenance of an auto-created related-equipment stub: where the source NAMES it (the
    naming mention's event and paragraphs) with the relation's own verbatim text. A naming
    reference, not a presence claim: no sub-event or date, no ``assertion_source``, and
    ``context`` says how it is named. None without a source mention that has an EventID.
    """
    if not isinstance(source_mention, dict) or not source_mention.get("EventID"):
        return None
    mention = {
        k: source_mention[k]
        for k in _SOURCE_LOCATION_KEYS
        if source_mention.get(k) is not None
    }
    mention["original_text"] = original_text or source_mention.get("original_text")
    mention["context"] = f"named as related equipment ({relation or 'related'})"
    return mention


def _stub_equipment_id(name: str) -> str:
    """EquipmentID of a NEW related-equipment stub: deterministic from the normalised name, so two
    ECS tasks that both create a stub for the same piece write the SAME file, which the shared-record
    upload merges (``shared_record_upload``) instead of keeping two records. Used only for stubs
    created from now on; existing records keep the id they have. A name with no letters or digits
    gets a random ULID."""
    from src.utils.deterministic_ids import equipment_stub_id

    return equipment_stub_id(name) or new_ulid()


def _write_stub(
    name: str,
    record: Dict[str, Any],
    equipment_index: Dict[str, Path],
    output_dir: Path,
) -> Optional[str]:
    """Write the stub file, register it in the index and ``_CREATED_THIS_RUN``; the caller holds
    ``_FIND_OR_CREATE_LOCK``. A file already there (an earlier run or task, same deterministic id)
    is never overwritten: its id is returned and it is registered."""
    from src.extraction.batch_parallel import (
        _contained_entity_path,
        _safe_entity_filename,
    )
    from src.utils.file_lock import write_json_with_lock

    equipment_id = record["EquipmentID"]
    # Path-traversal guard (name is LLM-derived): harden + contain; fall back to the ULID.
    safe_name = name.replace(" ", "_").replace("/", "_")[:120]
    _eqname = _safe_entity_filename(
        f"{safe_name}_{equipment_id[-8:]}.json", f"equipment_{equipment_id[-12:]}"
    )
    eq_file = _contained_entity_path(output_dir, _eqname)
    if eq_file is None:
        eq_file = output_dir / f"equipment_{equipment_id[-12:]}.json"
    if eq_file.exists():
        present = read_json(eq_file, default=None, on_corrupt=ALERT, scope="equipment")
        if isinstance(present, dict) and present.get("EquipmentID"):
            equipment_index[name] = _CREATED_THIS_RUN[name] = eq_file
            return str(present["EquipmentID"])
        from src.utils.observe import observe_error

        observe_error(
            "equipment",
            "stub_file_unreadable",
            note=(
                f"stub file {eq_file} exists but is unreadable or has no EquipmentID; it was NOT "
                "overwritten and no stub was created. Repair or remove the file, then re-run."
            ),
            equipment=name,
            path=str(eq_file),
        )
        return None
    if not write_json_with_lock(eq_file, record, entity="equipment"):
        # refused by the write guard (alerted there): no record, so no index entry and no
        # EquipmentID for the link to point at; it falls back to the name only
        return None
    equipment_index[name] = _CREATED_THIS_RUN[name] = eq_file
    logger.info("  ＋ Auto-created related equipment record: %s", name)
    return equipment_id


def _autocreate_minimal_equipment(
    name: str,
    equipment_index: Dict[str, Path],
    output_dir: Path,
    grok_client: Optional[GrokClient] = None,
    mention: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Create a minimal equipment record (EquipmentID + common_name) for a distinct piece
    the narrative relates but that has no record yet. Because the stub has no mention of
    its own, enrichment is its ONLY source of substance — so if the name is a specific
    identity (e.g. 'M26 Pershing') it is enriched on creation (Grokipedia/Wikipedia text;
    images come from Phase 3). Registers it in the index. Returns the EquipmentID."""
    try:
        with (
            _FIND_OR_CREATE_LOCK
        ):  # another chapter thread may have created it meanwhile
            _see_created_this_run(equipment_index, output_dir)
            known_id = _resolve_support_equipment_id(name, equipment_index)
        if known_id:
            return known_id
        equipment_id = _stub_equipment_id(name)
        record: Dict[str, Any] = {
            "EquipmentID": equipment_id,
            "common_name": name,
            "extracted_date": utc_now_iso(),
            # the mention that names it: a stub is traceable to its source like any record
            "event_mentions": [mention] if mention else [],
        }
        # Enrich the stub on identity (no Sub_eventID -> no date context). Outside the lock: the
        # encyclopedia calls take long and must not hold up the other chapters.
        _enrich_on_identity(record, grok_client)
        with _FIND_OR_CREATE_LOCK:
            return _write_stub(name, record, equipment_index, output_dir)
    except BatchModeCollecting:
        raise  # batch collect pass: the stub's enrichment is queued; it is created next round
    except Exception as e:  # noqa: BLE001 - best-effort; link falls back to name-only
        observe_warn_counted(
            "equipment",
            "autocreate_failed",
            key=(type(e).__name__,),
            name=name[:60],
            error=f"{type(e).__name__}: {e}",
            note="a related-equipment record could not be created, so the link holds the name "
            "only; fix the error named here and re-run Phase 2 equipment for the book",
        )
        return None


def _link_entity(
    entity_name: Optional[str], entity_index: Dict[str, str], entity_type: str
) -> Optional[Dict[str, str]]:
    """Link entity name -> ID conservatively. Exact → case-insensitive → UNAMBIGUOUS
    whole-word containment → bounded fuzzy (`SequenceMatcher ≥ 0.88`). A name that could
    match several index entries (e.g. a bare "Smith" with multiple Smiths) is AMBIGUOUS and
    returns no link — never silently grab the wrong person/unit. (Previously an unbounded
    substring match could link "Sergeant Smith" to any "Smith".)"""
    if not entity_name or not entity_index:
        return None
    id_key = "PersonID" if entity_type == "person" else "PeopleGroupID"

    # 1. exact
    entity_id = entity_index.get(entity_name)
    if entity_id:
        return {id_key: entity_id, "name": entity_name}

    name_lower = entity_name.lower().strip()

    # 2. case-insensitive exact
    for idx_name, idx_id in entity_index.items():
        if idx_name.lower() == name_lower:
            return {id_key: idx_id, "name": idx_name}

    # 3. unambiguous whole-word containment, then 4. bounded fuzzy
    return _link_contained(
        name_lower, entity_index, id_key, entity_type
    ) or _link_fuzzy(name_lower, entity_index, id_key)


def _link_contained(name_lower, entity_index, id_key, entity_type):
    """Link only if exactly ONE index entry contains the stated name as a whole phrase
    (ambiguous -> no link). Returns a link dict, None (fall through to fuzzy), or signals
    ambiguity by returning None after logging."""
    import re as _re

    if len(name_lower) < 4:
        return None
    contained = [
        (n, i)
        for n, i in entity_index.items()
        if _re.search(rf"\b{_re.escape(name_lower)}\b", n.lower())
    ]
    if len(contained) == 1:
        return {id_key: contained[0][1], "name": contained[0][0]}
    if len(contained) > 1:
        logger.debug(
            "%s '%s' ambiguous (%d candidates) — no link",
            entity_type,
            name_lower,
            len(contained),
        )
    return None


def _link_fuzzy(name_lower, entity_index, id_key, threshold: float = 0.88):
    """Bounded fuzzy match (reject distant). Returns a link dict or None."""
    best, best_ratio = None, 0.0
    for idx_name, idx_id in entity_index.items():
        ratio = SequenceMatcher(None, name_lower, idx_name.lower()).ratio()
        if ratio > best_ratio:
            best_ratio, best = ratio, (idx_name, idx_id)
    if best and best_ratio >= threshold:
        return {id_key: best[1], "name": best[0]}
    return None


def _build_performance_notes(eq: EquipmentExtraction) -> Optional[Dict[str, List[str]]]:
    """Build performance notes from equipment data."""
    if not any(
        [
            eq.performance_successes,
            eq.performance_failures,
            eq.field_modifications,
            eq.maintenance_issues,
        ]
    ):
        return None
    return {
        "successes": eq.performance_successes,
        "failures": eq.performance_failures,
        "field_modifications": eq.field_modifications,
        "maintenance_issues": eq.maintenance_issues,
    }


def _add_metadata_to_mention(
    mention: Dict[str, Any], event_data: Dict[str, Any]
) -> None:
    """Add book metadata to mention. The book is the slug, like every other record's mention (not
    the display title: one book, one name): the event's ``metadata`` when it has one, else the book
    this chapter is extracted for (``current_book``) - event files carry no ``metadata``, so every
    equipment mention had no book (2026-12-10: 2,586 on USA-E-XChannel)."""
    metadata = event_data.get("metadata", {})
    book = metadata.get("book") or current_book.get() or ""
    if book:
        mention["book"] = book
    if metadata.get("author"):
        mention["author"] = metadata["author"]
    if metadata.get("series"):
        mention["series"] = metadata["series"]
    if metadata.get("chapter_title"):
        mention["chapter"] = metadata["chapter_title"]


def _add_event_names_to_mention(
    mention: Dict[str, Any], event_data: Dict[str, Any]
) -> None:
    """Add event names to mention."""
    if event_data["Event"].get("Event_Name"):
        mention["Event_Name"] = event_data["Event"]["Event_Name"]
    # Find the sub-event matching the mention's Sub_eventID
    sub_event_id = mention_sub_event(mention)
    for se in event_data["Event"].get("Sub-events", []):
        if se.get("Sub-eventID") == sub_event_id and se.get("Sub-event_Name"):
            mention["Sub_event_Name"] = se["Sub-event_Name"]
            break


def _link_date_to_mention(
    mention: Dict[str, Any], dates_index: Dict[str, Dict[str, str]], output_root: Path
) -> None:
    """Link date to mention."""
    event_id = mention["EventID"]
    sub_event_id = mention_sub_event(mention)
    if not sub_event_id:
        return
    date_key = f"{event_id}:{sub_event_id}"
    if date_key not in dates_index:
        return

    mention["DateID"] = dates_index[date_key]["DateID"]

    # Add human-readable date
    date_file = output_root / "dates" / f"{dates_index[date_key]['DateID']}.json"
    date_data = load_record(
        date_file, "equipment"
    )  # missing / corrupt: skipped (alerted)
    if date_data:
        date_val = date_data.get("date_start") or date_data.get("date")
        if date_val:
            mention["date"] = date_val
    logger.debug("Linked to date %s", mention["DateID"])


def _observe_equipment_items_dropped(
    extracted: int, persisted: int, event_data: Optional[Dict[str, Any]] = None
) -> None:
    """De-swallow per-item equipment drops (schema-invalid model_validate + no-asserted-presence
    skips). A systematic schema drift that drops every item otherwise reads as a benign 0: count
    the extracted->persisted gap and surface it LOUD when dropped>0. Fail-safe (never raises).
    """
    by_reason = _take_drop_tally(_ids(event_data)["event_id"])
    dropped = extracted - persisted
    if dropped > 0:
        observe(
            "equipment",
            "items_dropped",
            status="warn",
            dropped=dropped,
            extracted=extracted,
            persisted=persisted,
            validation_dropped=sum(by_reason.values()),
            by_reason=",".join(f"{k}={v}" for k, v in sorted(by_reason.items())),
            **_ids(event_data),
        )


def _observe_persist_shortfall(
    event_data: Dict[str, Any], refined: int, persisted: int
) -> None:
    """NEVER-DROP at the PERSISTENCE boundary: refine produced `refined` records; if fewer
    persisted, items were dropped downstream (e.g. the assertion gate / merge) — a loud,
    actionable loss. No-op when all persisted."""
    if persisted >= refined:
        return
    observe(
        "equipment",
        "persist_shortfall",
        status="warn",
        refined=refined,
        persisted=persisted,
        event_id=(event_data.get("Event") or {}).get("EventID", ""),
        note="refined equipment items did not all persist (gate/merge drop)",
    )


def _load_event_indices(
    event_file: Path, output_dir: Path, output_root: Path
) -> Optional[tuple]:
    """(people, people_groups, dates, equipment, places) name indices, or None (alerted) when they
    cannot be loaded."""
    try:
        people_index, people_groups_index, dates_index = load_entity_indices(
            output_root
        )
        equipment_index = load_equipment_index(output_dir)
        # Places name -> PlaceID index. Use the places module's OWN alias-aware index
        # (keys on current_name AND every alias) rather than a bare 'name' lookup, so a
        # mention's place_name resolves even when the source uses an alias/variant. Falls
        # back to the generic index if the places module is unavailable.
        try:
            from src.extraction.places import _build_place_name_index

            places_index, _ = _build_place_name_index(output_root / "places")
        except Exception:  # noqa: BLE001 - fall back to the generic name index
            from src.utils.entity_index import build_name_index

            places_index = build_name_index(
                output_root / "places", "PlaceID", "current_name"
            )
    except Exception as e:
        observe_error(
            "equipment",
            "indices_failed",
            note="the entity indices could not be loaded, so this event's equipment was skipped; "
            "re-run Phase 2 equipment for the book after fixing the file named by the error type",
            reason=type(e).__name__,
            event_file=str(event_file)[-120:],
            book=current_book.get() or "",
        )
        return None
    return people_index, people_groups_index, dates_index, equipment_index, places_index


@for_chapter_book
def extract_equipment_from_event(
    event_file: Path,
    output_dir: Path,
    grok_client: GrokClient,
    output_root: Optional[Path] = None,
    max_retries: int = 3,
    enable_enrichment: bool = False,
) -> List[Path]:
    """Extract equipment from event file.

    Args:
        event_file: Path to event JSON file
        output_dir: Output directory for equipment files
        grok_client: Grok API client
        output_root: Root output directory (defaults to output_dir.parent)
        max_retries: Maximum retry attempts per extraction
        enable_enrichment: Enable external data enrichment (Wikipedia/Grokipedia)

    Returns:
        List of created/updated equipment file paths
    """
    logger.info("Extracting equipment from %s", event_file)

    # Setup
    output_dir.mkdir(parents=True, exist_ok=True)
    processed = load_processed_registry(output_dir, "equipment")
    if str(event_file) in processed:
        from src.utils.config import should_reprocess

        if not should_reprocess("equipment"):
            logger.debug("  Already processed, skipping")
            return []

    # Load and validate event data
    event_data = _load_event_data(event_file)
    if not event_data:
        return []

    try:
        return _extract_loaded_event(
            event_file,
            event_data,
            output_dir,
            output_root or output_dir.parent,
            grok_client,
            max_retries,
            enable_enrichment,
            processed,
        )
    finally:
        # an event that stopped early (a batch collect pass, a failure) must not leave its drop
        # counts for the next run of the same event to add to
        _take_drop_tally(_ids(event_data)["event_id"])


def _extract_loaded_event(
    event_file: Path,
    event_data: Dict[str, Any],
    output_dir: Path,
    output_root: Path,
    grok_client: GrokClient,
    max_retries: int,
    enable_enrichment: bool,
    processed: Any,
) -> List[Path]:
    """The extraction of one loaded event (see ``extract_equipment_from_event``)."""
    indices = _load_event_indices(event_file, output_dir, output_root)
    if indices is None:
        return []
    people_index, people_groups_index, dates_index, equipment_index, places_index = (
        indices
    )

    # Extract equipment using LLM: discovery in the chapter's paragraph windows (windows)
    from src.extraction import windows

    windows_event = windows.window_event_for(event_file, windows.window_size())
    equipment_list = _extract_equipment_with_llm(
        event_data, grok_client, max_retries, windows_event=windows_event
    )
    if not equipment_list:
        logger.info("  No equipment extracted")
        observe_extraction("equipment", event_data, 0)
        return []

    failures: List[Tuple[str, BaseException]] = []
    modified_files = _prepare_and_persist_items(
        equipment_list,
        event_data,
        (people_index, people_groups_index, dates_index, places_index),
        output_root,
        output_dir,
        equipment_index,
        grok_client,
        enable_enrichment,
        failures,
    )

    _observe_persist_shortfall(event_data, len(equipment_list), len(modified_files))

    # Finalize. An item that FAILED (alerted as items_failed) leaves the chapter unmarked, so the
    # next run retries it; the items already written are no-ops then (the same statement of the
    # same sub-event is one mention: entity_records.merge_mentions).
    if failures:
        if modified_files:
            _rebuild_index_alerted(output_dir)
    else:
        _finalize_extraction(output_dir, modified_files, event_file, processed)
    _observe_equipment_items_dropped(
        len(equipment_list), len(modified_files), event_data
    )
    # yield MUST measure PERSISTED reality, not the pre-drop model list — the XChannel-8 false-OK
    # was produced=len(equipment_list)=7 while only 3 persisted (verdict=ok hid the 7->3 loss).
    observe_extraction("equipment", event_data, len(modified_files))
    return modified_files


def _item_label(d: Any) -> str:
    rec = d[2] if isinstance(d, tuple) else d
    return str(rec.get("common_name") or rec.get("name") or "")[:60]


def _prepare_and_persist_items(
    equipment_list: List[Dict[str, Any]],
    event_data: Dict[str, Any],
    indices: Tuple[Any, Any, Any, Any],
    output_root: Path,
    output_dir: Path,
    equipment_index: Dict[str, Path],
    grok_client: GrokClient,
    enable_enrichment: bool,
    failures: Optional[List[Tuple[str, BaseException]]] = None,
) -> List[Path]:
    """Process a chapter's items in two stages (``sub_events.run_all``): PREPARE every item
    concurrently (identity, then source re-check; no writes), then PERSIST them one after another
    (shared files). On a batch collect pass a stage queues every item's request before raising:
    a prepare-stage round writes nothing; in the persist stage an item that queues a request
    (vessel disambiguation, enrichment) is left for the next round while the others are written.
    Either way the chapter's registry entry is not marked. Failed items go to ``failures``.
    """
    from src.extraction import sub_events as fan

    people_index, people_groups_index, dates_index, places_index = indices
    prepared = fan.run_all(
        lambda d: _prepare_equipment_item(
            d,
            event_data,
            people_index,
            people_groups_index,
            dates_index,
            output_root,
            equipment_index,
            grok_client,
            places_index,
        ),
        equipment_list,
        "equipment",
        event_data,
        label=_item_label,
        what="items",
        failures=failures,
    )
    persisted = fan.run_all(
        lambda p: _persist_equipment_item(
            p, people_index, output_dir, equipment_index, grok_client, enable_enrichment
        ),
        [p for _d, p in prepared if p is not None],
        "equipment",
        event_data,
        label=_item_label,
        workers=1,
        what="items",
        failures=failures,
    )
    return [f for _p, f in persisted if f]


def _relation_source(
    mentions: List[Dict[str, Any]], original_text: Optional[str]
) -> Optional[Dict[str, Any]]:
    """The relating record's mention a relation was stated in: the one whose verbatim text holds
    the relation's text (or is held by it), else its only mention. None when it is ambiguous.
    """
    text = " ".join(str(original_text or "").split()).casefold()
    if text:
        for m in mentions:
            own = " ".join(str(m.get("original_text") or "").split()).casefold()
            if own and (text in own or own in text):
                return m
    return mentions[0] if len(mentions) == 1 else None


def _load_equipment_records(
    equipment_dir: Path,
) -> Dict[str, Tuple[Path, Dict[str, Any]]]:
    """{EquipmentID: (file, record)} of the equipment records in ``equipment_dir``."""
    from src.utils.entity_records import is_record_file, load_json

    records: Dict[str, Tuple[Path, Dict[str, Any]]] = {}
    for f in equipment_dir.glob("*.json"):
        data = load_json(f) if is_record_file(f) else None
        if isinstance(data, dict) and data.get("EquipmentID"):
            records[data["EquipmentID"]] = (f, data)
    return records


def _backfill_one(
    data: Dict[str, Any], rel: Any, records: Dict[str, Any], stubs: set
) -> bool:
    """Give the stub ``rel`` names (if it is a still-mentionless one) the mention it was named in.
    True when stored."""
    eid = rel.get("EquipmentID") if isinstance(rel, dict) else None
    if not isinstance(eid, str) or eid not in stubs:
        return False
    stub_file, stub = records[eid]
    if stub.get("event_mentions"):
        return False
    src = _relation_source(data.get("event_mentions") or [], rel.get("original_text"))
    mention = _stub_mention(
        src, rel.get("original_text"), rel.get("relationship") or ""
    )
    if not (mention and _store_stub_mention(stub_file, mention)):
        return False
    stub["event_mentions"] = [mention]  # the in-memory copy follows what is stored
    return True


def _backfill_from(data: Dict[str, Any], records: Dict[str, Any], stubs: set) -> int:
    """Give each still-mentionless stub ``data`` relates to the mention it was named in."""
    return sum(
        _backfill_one(data, rel, records, stubs)
        for rel in data.get("related_equipment") or []
    )


def _store_stub_mention(stub_file: Path, mention: Dict[str, Any]) -> bool:
    """Give the stub on disk its mention, under the record's lock (re-read: it may have changed
    since the directory was loaded; only ``event_mentions`` is set, and only while it is empty).
    True when stored."""
    with locked_json(stub_file) as (stub, save):
        if not stub or stub.get("event_mentions"):
            return False
        stub["event_mentions"] = [mention]
        return bool(save(stub))  # False: refused by the write guard, which alerted


def backfill_stub_mentions(equipment_dir: Path) -> int:
    """Deterministic provenance repair: an auto-created related-equipment stub written with no
    mention (before stubs inherited one) gets the mention of the record that names it, from that
    record's ``related_equipment`` entry. Idempotent. Stubs it cannot place are reported.
    Returns the number repaired."""
    if not equipment_dir.exists():
        return 0
    records = _load_equipment_records(equipment_dir)
    stubs = {eid for eid, (_f, d) in records.items() if not d.get("event_mentions")}
    repaired = sum(
        _backfill_from(d, records, stubs) for _f, d in list(records.values())
    )
    _observe_stub_backfill(records, stubs, repaired)
    return repaired


def _observe_stub_backfill(records: Dict[str, Any], stubs: set, repaired: int) -> None:
    left = sorted(
        records[e][0].name for e in stubs if not records[e][1].get("event_mentions")
    )
    observe(
        "equipment",
        "stub_backfill",
        status="ok",
        stubs=len(stubs),
        repaired=repaired,
        unplaced=len(left),
    )
    if left:
        from src.utils.observe import observe_warn

        observe_warn(
            "equipment",
            "stub_without_source",
            count=len(left),
            example=left[0],
            note="equipment records with no mention and no relating record that names them: "
            "find who wrote them (grep the file name in the Phase 2 logs) and give them a "
            "mention or delete them",
        )


def generate_equipment_index(equipment_dir: Path) -> None:
    """Generate index.json mapping equipment names to files."""
    index = {}
    unreadable = set()

    for eq_file in equipment_dir.glob("*.json"):
        if eq_file.name in ("index.json", ".processed_events.json"):
            continue
        try:
            eq_data = read_json(eq_file, default=None, on_corrupt=RAISE)
            index[eq_data["common_name"]] = eq_file.name
        except (
            Exception
        ) as e:  # noqa: BLE001 - one unreadable record must not stop the rebuild
            unreadable.add(eq_file.name)
            observe_warn_counted(
                "equipment",
                "index_record_skipped",
                key=(type(e).__name__,),
                file=eq_file.name,
                err=type(e).__name__,
                note="an equipment record could not be read or has no common_name, so it is "
                "missing from index.json; repair or delete the file and rebuild the index",
            )

    # the rebuilt index replaces the old one, under the same lock as every other index writer
    with locked_json(equipment_dir / "index.json") as (old, save):
        # a record that could not be read this time keeps the entries it had (they are not lost
        # because the file is unreadable now)
        index.update({k: v for k, v in old.items() if v in unreadable})
        save(dict(sorted(index.items())))

    logger.info("Generated index with %d equipment entries", len(index))


if __name__ == "__main__":
    import sys

    from src.grok_client import GrokClient  # pylint: disable=reimported

    logging.basicConfig(level=logging.INFO)

    if len(sys.argv) < 2:
        print("Usage: python -m src.extraction.equipment <event_file>")
        sys.exit(1)

    event_file = Path(sys.argv[1])
    output_dir = Path("output/equipment")
    output_root = Path("output")
    cache_dir = Path("cache/api")

    grok = GrokClient(cache_dir)

    files = extract_equipment_from_event(
        event_file,
        output_dir,
        grok,
        output_root,
    )

    print(f"\nCreated {len(files)} equipment files:")
    for file_path in files:
        print(f"  {file_path}")
