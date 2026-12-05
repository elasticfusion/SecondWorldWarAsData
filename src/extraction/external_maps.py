#!/usr/bin/env python3
"""External Maps Extraction.

Import external maps from YAML file and link to events/places/dates.
"""

# pylint: disable=W1203

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from src.extraction.map_common import base_map_record, external_map_fields
from src.utils.entity_records import mention_sub_event
from src.utils.ids import new_ulid

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)


def load_yaml(yaml_path: Path) -> List[Dict[str, Any]]:
    """Load external maps from YAML file."""
    try:
        with open(yaml_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not isinstance(data, dict):
            logger.error(
                f"Invalid YAML structure in {yaml_path}: expected dict, got {type(data)}"
            )
            return []

        maps = data.get("maps", [])
        if not isinstance(maps, list):
            logger.error(
                f"Invalid 'maps' field in {yaml_path}: expected list, got {type(maps)}"
            )
            return []

        return maps

    except yaml.YAMLError as e:
        logger.error(f"Failed to parse YAML file {yaml_path}: {e}")
        return []
    except Exception as e:
        logger.error(f"Error reading {yaml_path}: {e}")
        return []


def _extract_place_name_from_file(place_file: Path) -> str:
    """Extract place name from filename."""
    filename = place_file.stem  # Remove .json
    return filename.rsplit("_", 1)[0].replace("_", " ").lower()


def _matches_place_keywords(
    place_keywords: List[str], place_name_file: str, place_name_data: str
) -> bool:
    """Check if any keyword matches place names."""
    return any(
        kw.lower() in place_name_file or kw.lower() in place_name_data
        for kw in place_keywords
    )


def _get_first_event_mention(
    event_mentions: list,
) -> Optional[tuple[str, str, str, str]]:
    """Get first valid event mention. Returns (EventID, Event_Name, Sub_eventID, Sub_event_Name)."""
    for mention in event_mentions:
        if mention.get("Event_Name") and mention.get("Sub_event_Name"):
            return (
                mention.get("EventID"),
                mention.get("Event_Name"),
                mention_sub_event(mention),
                mention.get("Sub_event_Name"),
            )
    return None


def find_event_from_place(
    place_keywords: List[str], places_dir: Path
) -> Optional[tuple[str, str, str, str]]:
    """Find event context from place keywords.

    Works backwards: place → event/sub-event (more efficient than searching all events)

    Returns: (EventID, Event_Name, Sub_eventID, Sub_event_Name) or None
    """
    if not places_dir.exists():
        return None

    for place_file in places_dir.glob("*.json"):
        try:
            with open(place_file, encoding="utf-8") as f:
                place_data = json.load(f)

            # Match against filename and data
            place_name_from_file = _extract_place_name_from_file(place_file)
            place_name_from_data = (place_data.get("place_name") or "").lower()

            # Match place keywords
            if not _matches_place_keywords(
                place_keywords, place_name_from_file, place_name_from_data
            ):
                continue

            # Get first non-null event mention
            event_mentions = place_data.get("event_mentions", [])
            result = _get_first_event_mention(event_mentions)
            if result:
                return result

        except (json.JSONDecodeError, KeyError) as e:
            logger.debug(f"  Skipping place file {place_file.name}: {e}")
            continue
        except Exception as e:
            logger.debug(f"  Error reading {place_file.name}: {e}")
            continue

    return None


def find_place_mention_id(
    place_keywords: List[str], sub_event_id: str, places_dir: Path
) -> Optional[str]:
    """Find PlaceMentionID from keywords within event context."""
    for place_file in places_dir.glob("*.json"):
        try:
            with open(place_file, encoding="utf-8") as f:
                place_data = json.load(f)

            # Check if place is mentioned in this sub-event
            event_mentions = place_data.get("event_mentions", [])
            if not any(mention_sub_event(m) == sub_event_id for m in event_mentions):
                continue

            # Match keywords
            place_name = place_data.get("place_name", "").lower()
            if any(kw.lower() in place_name for kw in place_keywords):
                return place_data.get("PlaceID")

        except (json.JSONDecodeError, KeyError) as e:
            logger.debug(f"  Skipping place file {place_file.name}: {e}")
            continue
        except Exception as e:
            logger.debug(f"  Error reading {place_file.name}: {e}")
            continue

    return None


def find_date_match(date_str: str, sub_event_id: str, dates_dir: Path) -> Optional[str]:
    """Find DateMentionID from date within event context."""
    for date_file in dates_dir.glob("*.json"):
        try:
            with open(date_file, encoding="utf-8") as f:
                date_data = json.load(f)

            # Check if date matches (date_start is spec field, date is legacy)
            file_date = date_data.get("date_start") or date_data.get("date")
            if file_date != date_str:
                continue

            # Check if date is mentioned in this sub-event
            event_mentions = date_data.get("event_mentions", [])
            for mention in event_mentions:
                if mention_sub_event(mention) == sub_event_id:
                    return date_data.get("DateID")

        except (json.JSONDecodeError, KeyError) as e:
            logger.debug(f"  Skipping date file {date_file.name}: {e}")
            continue
        except Exception as e:
            logger.debug(f"  Error reading {date_file.name}: {e}")
            continue

    return None


def create_map_record(
    map_data: Dict[str, Any],
    event_match: tuple[str, str, str, str],
    place_mention_id: Optional[str],
    date_mention_id: Optional[str],
    storage_backend: str,
) -> Dict[str, Any]:
    """Create map record with all metadata."""
    event_id, event_name, sub_event_id, sub_event_name = event_match
    map_id = new_ulid()

    record = {
        **base_map_record(
            map_id=map_id,
            map_title=map_data["title"],
            description=map_data.get("description"),
            map_type=map_data.get("map_type"),
            source_url=map_data.get("file_url"),
            local_path=f"output/external_maps/{map_id}.json",
            local_image_path=None,
            file_format=None,
            storage_backend=storage_backend,
            event_id=event_id,
            event_name=event_name,
            sub_event_id=sub_event_id,
            sub_event_name=sub_event_name,
            place_name=map_data.get("place_keywords", [None])[0],
            place_mention_id=place_mention_id,
            date=map_data.get("date"),
            date_mention_id=date_mention_id,
        ),
        **external_map_fields(
            external_source=map_data["external_source"],
            external_source_url=map_data["external_source_url"],
            archive_id=map_data.get("archive_id"),
            license_=map_data["license"],
            license_url=map_data.get("license_url"),
            date_created=map_data.get("date_created"),
            creator=map_data.get("creator"),
            found_via=map_data.get("found_via"),
            found_date=map_data.get("found_date"),
        ),
    }
    from src.extraction import map_finds

    # D17: the curated list is a person's: trusted as it is
    record["found_trust"] = map_finds.trust(
        map_finds.HUMAN_SUBMITTED, map_finds.CURATED
    )
    return record


def _validate_required_fields(map_data: Dict[str, Any]) -> Optional[str]:
    """Validate required fields in map data.

    Returns: Error message if validation fails, None if valid
    """
    required = [
        "title",
        "external_source",
        "external_source_url",
        "license",
        "place_keywords",
    ]
    missing = [f for f in required if not map_data.get(f)]

    if missing:
        return f"Missing required fields: {', '.join(missing)}"

    if (
        not isinstance(map_data["place_keywords"], list)
        or not map_data["place_keywords"]
    ):
        return "place_keywords must be a non-empty list"

    return None


def _check_duplicate(
    output_dir: Path, sub_event_id: str, external_source_url: str
) -> bool:
    """Check if map already exists for this sub-event.

    Returns: True if duplicate found
    """
    for existing_file in output_dir.glob("*.json"):
        try:
            with open(existing_file, encoding="utf-8") as f:
                existing = json.load(f)

            if mention_sub_event(existing) == sub_event_id:
                # Check if same external source
                if existing.get("external_source_url") == external_source_url:
                    return True

        except Exception:
            continue

    return False


def _save_record(output_path: Path, record: Dict[str, Any]) -> tuple[bool, str]:
    """Write a map record through the schema guard; (False, why) when it is refused."""
    from src.utils.file_lock import write_json_with_lock

    if not write_json_with_lock(output_path, record, entity="maps"):
        return (
            False,
            f"✗ Schema guard refused {output_path.name} (see the BLOCKED line)",
        )
    return True, f"✓ Saved: {output_path.name}"


def _process_single_map(
    map_data: Dict[str, Any],
    output_dir: Path,
    places_dir: Path,
    dates_dir: Path,
    storage_backend: str,
    allowed_licenses: List[str],
) -> tuple[bool, str]:
    """Process a single map entry.

    Returns: (success: bool, message: str)
    """
    # Validate required fields
    validation_error = _validate_required_fields(map_data)
    if validation_error:
        return False, f"✗ {validation_error}"

    # Validate license
    license_type = map_data["license"]
    if license_type not in allowed_licenses:
        return False, f"✗ License '{license_type}' not in allowed list"

    # Required: Find event via place keywords
    place_keywords = map_data.get("place_keywords", [])
    if not place_keywords:
        return False, "✗ No place_keywords provided"

    event_match = find_event_from_place(place_keywords, places_dir)
    if not event_match:
        return False, f"✗ No place match for keywords: {place_keywords}"

    logger.info(f"  ✓ Event: {event_match[1]} / {event_match[3]}")

    # Get place mention ID
    place_mention_id = find_place_mention_id(place_keywords, event_match[2], places_dir)
    if place_mention_id:
        logger.info(f"  ✓ Place: {place_keywords[0]}")

    # Check for duplicate
    if _check_duplicate(
        output_dir, event_match[2], map_data.get("external_source_url", "")
    ):
        return False, "⚠ Map already exists for this sub-event"

    # Optional: Find date match
    date_mention_id = None
    date_str = map_data.get("date")
    if date_str and dates_dir.exists():
        date_mention_id = find_date_match(date_str, event_match[2], dates_dir)
        if date_mention_id:
            logger.info(f"  ✓ Date: {date_str}")

    # Create and save record
    record = create_map_record(
        map_data,
        event_match,
        place_mention_id,
        date_mention_id,
        storage_backend,
    )

    output_path = output_dir / f"{record['MapID']}.json"
    return _save_record(output_path, record)


def import_maps(
    yaml_path: Path,
    output_dir: Path,
    places_dir: Path,
    dates_dir: Path,
    storage_backend: str = "filesystem",
    allowed_licenses: Optional[List[str]] = None,
) -> int:
    """Import external maps from YAML file.

    Returns: Number of maps successfully imported
    """
    # Validate directories exist
    if not places_dir.exists():
        logger.error(f"Places directory not found: {places_dir}")
        logger.error("Run phase2_extract.py first to extract places")
        return 0

    if not dates_dir.exists():
        logger.warning(f"Dates directory not found: {dates_dir}")
        logger.warning("Date linking will be skipped")

    output_dir.mkdir(parents=True, exist_ok=True)

    # Default allowed licenses
    if allowed_licenses is None:
        allowed_licenses = ["Public Domain", "CC0", "CC-BY", "CC-BY-SA"]

    maps_data = load_yaml(yaml_path)
    if not maps_data:
        logger.warning("No maps found in YAML file")
        return 0

    imported = 0
    skipped = 0

    for map_data in maps_data:
        title = map_data.get("title", "Unknown")
        logger.info(f"\n📍 Processing: {title}")

        try:
            success, message = _process_single_map(
                map_data,
                output_dir,
                places_dir,
                dates_dir,
                storage_backend,
                allowed_licenses,
            )

            if success:
                logger.info(f"  {message}")
                imported += 1
            else:
                logger.error(f"  {message}")
                skipped += 1

        except (OSError, IOError) as e:
            logger.error(f"  ✗ File operation failed: {e}")
            skipped += 1
        except (KeyError, ValueError) as e:
            logger.error(f"  ✗ Data validation failed: {e}")
            skipped += 1

    # Summary
    if skipped > 0:
        logger.info(f"\n⚠ Skipped {skipped} map(s) due to errors")

    _rebuild_index(output_dir)
    return imported


def _rebuild_index(output_dir: Path) -> None:
    """Add every map file of output_dir to index.json (``persist_index``: merged under the lock,
    read back and validated, never a full overwrite)."""
    from src.extraction._entity_common import persist_index
    from src.utils.observe import observe_warn_counted

    index = {}
    for f in output_dir.glob("*.json"):
        if f.name == "index.json":
            continue
        try:
            with f.open(encoding="utf-8") as fh:
                data = json.load(fh)
            map_id = data.get("MapID", f.stem)
            index[map_id] = f.name
        except (json.JSONDecodeError, OSError, AttributeError) as e:
            observe_warn_counted(
                "external_maps",
                "index_skipped_unreadable",
                key=(type(e).__name__,),
                file=f.name,
                note="a map file could not be read, so it is missing from index.json; repair "
                "or delete the file, then re-run the import",
            )
    persist_index(output_dir / "index.json", index)
    logger.info(f"  Updated index.json ({len(index)} maps)")


def main():
    """Run external maps import process."""
    project_root = Path(__file__).parent.parent
    yaml_path = project_root / "external_maps.yaml"

    if not yaml_path.exists():
        logger.error(f"✗ File not found: {yaml_path}")
        logger.info("\nCreate external_maps.yaml with map metadata.")
        logger.info("See docs/current/features/external-maps/README.md for format.")
        return

    output_dir = project_root / "output" / "external_maps"
    events_dir = project_root / "output" / "events"
    places_dir = project_root / "output" / "places"
    dates_dir = project_root / "output" / "dates"

    logger.info("=" * 60)
    logger.info("External Maps Import")
    logger.info("=" * 60)

    try:
        imported = import_maps(yaml_path, output_dir, events_dir, places_dir, dates_dir)
        logger.info(f"\n{'=' * 60}")
        logger.info(f"✓ Imported {imported} external maps")
        logger.info(f"{'=' * 60}")
    except Exception as e:
        logger.error(f"\n✗ Import failed: {e}")
        raise


if __name__ == "__main__":
    main()
