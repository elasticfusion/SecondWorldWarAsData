#!/usr/bin/env python3
"""Find duplicate equipment files based on name similarity and shared attributes."""

import json
import logging
import sys
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Repo root (src/dedup/<this>.py -> parents[2]); output/ and config/ resolve from here.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

SKIP_FILES = {
    "index.json",
    ".processed_events.json",
    "duplicate_report.json",
    "not_duplicates.json",
}


def _normalize(name: str) -> str:
    """Normalize equipment name for comparison."""
    import re

    from src.extraction.equipment_naming import expand_abbreviations

    name = expand_abbreviations(name).strip()  # AT = antitank, SP = self-propelled ...
    # Strip leading dots: ".50-caliber" -> "50-caliber"
    name = re.sub(r"^\.(\d)", r"\1", name)
    # Normalize "50-caliber" / "50 caliber" -> "50 cal"
    name = re.sub(r"(\d+)\s*-?\s*caliber", r"\1 cal", name)
    name = re.sub(r"(\d+)\s*-?\s*cal\b", r"\1 cal", name)
    # Normalize mm formats: "155-mm" / "155 mm" -> "155mm"
    name = re.sub(r"(\d+)\s*-?\s*mm\b", r"\1mm", name)
    # Normalize cm: "7.5-cm" -> "7.5cm"
    name = re.sub(r"(\d+\.?\d*)\s*-?\s*cm\b", r"\1cm", name)
    name = re.sub(r"[_\-]+", " ", name)
    return name


def _similarity(a: str, b: str) -> float:
    """Similarity ratio between two strings."""
    return SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


def _load_aliases() -> Dict[str, str]:
    """Load equipment alias table."""
    import yaml

    alias_file = PROJECT_ROOT / "config" / "equipment_aliases.yaml"
    if not alias_file.exists():
        from src.utils.observe import observe_error

        observe_error(
            "dedup",
            "equipment_aliases_missing",
            path=str(alias_file),
            note="alias table not found; equipment dedup runs without aliases",
        )
        return {}
    try:
        data = yaml.safe_load(alias_file.read_text(encoding="utf-8"))
        return {k.lower(): v.lower() for k, v in data.get("aliases", {}).items()}
    except Exception as e:  # noqa: BLE001 - degrade to no aliases, but loudly
        from src.utils.observe import observe_error

        observe_error(
            "dedup",
            "equipment_aliases_unreadable",
            path=str(alias_file),
            error=type(e).__name__,
        )
    return {}


_EQUIPMENT_ALIASES: Dict[str, str] = _load_aliases()


def _all_names(equip: Dict[str, Any]) -> List[str]:
    """Get primary names for an equipment item, including alias + canonical resolutions."""
    names = [equip.get("common_name", ""), equip.get("technical_identifier", "")]
    names.extend(equip.get("alternate_names", []))
    # The disambiguator-resolved canonical identity (Grok/learned/curated) — so records
    # resolved to the same canonical name across naming systems match in detection, not
    # just those covered by the curated alias table.
    if equip.get("canonical_name"):
        names.append(equip["canonical_name"])
    names = [n for n in names if n]
    # Add canonical names from alias table
    for n in list(names):
        canonical = _EQUIPMENT_ALIASES.get(n.lower())
        if canonical and canonical not in [x.lower() for x in names]:
            names.append(canonical)
    return names


def _best_name_match(equip1: Dict, equip2: Dict) -> float:
    """Best similarity between any pair of names from two equipment items."""
    names1 = _all_names(equip1)
    names2 = _all_names(equip2)
    if not names1 or not names2:
        return 0.0
    return max(_similarity(n1, n2) for n1 in names1 for n2 in names2)


def _same_category(equip1: Dict, equip2: Dict) -> bool:
    """Check if equipment shares a category."""
    c1 = equip1.get("category", "").lower()
    c2 = equip2.get("category", "").lower()
    return bool(c1 and c2 and c1 == c2)


def _name_contained(equip1: Dict, equip2: Dict) -> bool:
    """Check if one equipment's name is contained in the other's names."""
    names1 = [_normalize(n) for n in _all_names(equip1)]
    names2 = [_normalize(n) for n in _all_names(equip2)]
    for n1 in names1:
        for n2 in names2:
            # Require meaningful length and that the shorter name is >60% of the longer
            shorter, longer = sorted([n1, n2], key=len)
            if (
                len(shorter) >= 8
                and shorter in longer
                and len(shorter) / len(longer) > 0.6
            ):
                return True
    return False


def _load_exclusions(equipment_dir: Path) -> tuple:
    """Load excluded pairs from DynamoDB or local JSON."""
    from src.dedup.exclusions import get_exclusion_store

    store = get_exclusion_store("equipment", equipment_dir)
    return store.load(), store.load_name_exclusions()


def _any_captured(item: Dict) -> bool:
    """True if any mention flags this equipment as captured (structured flag, not a
    context substring). Also tolerates a legacy top-level signal."""
    for m in item.get("event_mentions", []) or []:
        if m.get("captured"):
            return True
    return bool(item.get("captured"))


def _caliber_verdict(
    item1: Dict, item2: Dict, name1: str, name2: str
) -> Optional[tuple]:
    """Two names that both state a caliber: the CALIBER with the weapon class and the COUNTRY OF
    ORIGIN decide (owner 2026-12-16: calibers overlap between nations, and a nation fires another's
    captured guns - the operator is per mention). ``(confidence, reasons, best_match)``, or None
    when a name states no caliber (the name similarity decides)."""
    from src.extraction.equipment_naming import (
        INCOMPATIBLE,
        LOOSE_CLASS,
        same_type,
    )

    verdict = same_type(name1, name2)
    if verdict is None:
        return None
    if verdict == INCOMPATIBLE:
        return 0.0, [], 0.0
    return _origin_verdict(item1, item2, verdict == LOOSE_CLASS)


def _origin_verdict(item1: Dict, item2: Dict, loose: bool) -> tuple:
    """Same caliber: the origins decide. Two designs (American vs German 75-mm) are not one."""
    o1, o2 = item1.get("country_of_origin") or "", item2.get("country_of_origin") or ""
    reasons = ["same_caliber"]
    if o1 and o2 and o1 != o2:
        return _differing_origins(item1, item2, reasons)
    if loose:
        return 0.6, reasons + ["class_or_design_differs_review"], 0.9
    if o1 and o2:
        return 0.95, reasons + ["same_origin"], 0.9
    return 0.8, reasons + ["origin_unknown_on_one_side"], 0.9


def _differing_origins(item1: Dict, item2: Dict, reasons: list) -> tuple:
    if not (_any_captured(item1) or _any_captured(item2)):
        return 0.0, [], 0.0
    # a mention flags captured use: one origin may be the captor's
    return 0.6, reasons + ["origins_differ_captured_use_flagged"], 0.9


def _names_veto(name1: str, name2: str) -> bool:
    """The names alone say two items: leading numbers differ ("105 mm" vs "155 mm"), or two
    operators' records ("German artillery" / "American artillery")."""
    import re

    num1, num2 = re.match(r"(\d+)", name1), re.match(r"(\d+)", name2)
    if num1 and num2 and num1.group(1) != num2.group(1):
        return True
    return _owners_differ(name1, name2)


def _owners_differ(name1: str, name2: str) -> bool:
    """Both names state a NATION and they are not the same one: the generic records split by
    operator (owner 2026-12-16) are never one item. Synonyms are one nation ("US" / "American",
    "Russian" / "Soviet"); a side ("Allied", "enemy") is not a nation, so it vetoes nothing.
    """
    import re

    from src.extraction.equipment_naming import nation_of_word

    def nations(name: str) -> set:
        found = (nation_of_word(t) for t in re.findall(r"[a-z.]+", name.lower()))
        return {n for n in found if n}

    a, b = nations(name1), nations(name2)
    return bool(a and b and a != b)


def _origins_veto(item1: Dict, item2: Dict) -> bool:
    o1, o2 = item1.get("country_of_origin", ""), item2.get("country_of_origin", "")
    return bool(
        o1 and o2 and o1 != o2 and not (_any_captured(item1) or _any_captured(item2))
    )


def _score_pair(item1: Dict, item2: Dict) -> tuple:
    """Score a pair of equipment items. Returns (confidence, reasons, best_match)."""
    import re

    name1 = item1.get("common_name", item1.get("name", ""))
    name2 = item2.get("common_name", item2.get("name", ""))

    if _names_veto(name1, name2):
        return 0.0, [], 0.0

    verdict = _caliber_verdict(item1, item2, name1, name2)
    if verdict is not None:
        return verdict

    # Veto on COUNTRY OF ORIGIN only (the equipment type's design/manufacture origin,
    # a stable identity property). We must NOT veto on who was *using* it: the British
    # used US-origin Shermans and the Germans used captured US/FR gear — those are the
    # SAME equipment type (same origin) and must stay ONE record. Operator lives on the
    # mention (operating_country / captured), never on this identity veto.
    # Genuine different origins (US M4 vs German Panther) -> veto, UNLESS a mention is flagged
    # captured (defensive: a mislabeled origin that actually reflects a captor).
    if _origins_veto(item1, item2):
        return 0.0, [], 0.0

    confidence = 0.0
    reasons = []

    best_match = _best_name_match(item1, item2)
    if best_match >= 0.85:
        confidence += 0.5
        reasons.append(f"name_similarity={best_match:.2f}")
    elif best_match >= 0.7:
        confidence += 0.3
        reasons.append(f"name_similarity={best_match:.2f}")

    if _name_contained(item1, item2):
        confidence += 0.2
        reasons.append("name_contained")

    if _same_category(item1, item2):
        confidence += 0.1
        reasons.append("same_category")

    return confidence, reasons, best_match


def _make_group(item1: Dict, item2: Dict, confidence: float, reasons: list) -> Dict:
    """Create a duplicate group entry from a pair."""
    return {
        "people": [
            {
                "filename": item1["_filename"],
                "name": item1.get("common_name", "?"),
                "EquipmentID": item1.get("EquipmentID", ""),
            },
            {
                "filename": item2["_filename"],
                "name": item2.get("common_name", "?"),
                "EquipmentID": item2.get("EquipmentID", ""),
            },
        ],
        "confidence": confidence,
        "reasons": list(dict.fromkeys(reasons)),
    }


def _load_equipment_items(equipment_dir: Path) -> list:
    """Load equipment data from files and index."""
    items = []
    seen_filenames: Set[str] = set()
    for ef in sorted(equipment_dir.glob("*.json")):
        if ef.name in SKIP_FILES:
            continue
        seen_filenames.add(ef.name)
        try:
            with open(ef, "r", encoding="utf-8") as f:
                data = json.load(f)
                data["_filename"] = ef.name
                items.append(data)
        except (json.JSONDecodeError, OSError):
            pass

    index_file = equipment_dir / "index.json"
    if index_file.exists():
        try:
            raw = json.loads(index_file.read_text(encoding="utf-8"))
            for name, filename in raw.items():
                if filename not in seen_filenames and filename not in SKIP_FILES:
                    items.append(
                        {"common_name": name, "name": name, "_filename": filename}
                    )
        except (json.JSONDecodeError, OSError):
            pass
    return items


def _is_excluded(
    item1: dict, item2: dict, excluded_pairs: set, excluded_names: set
) -> bool:
    """Check if a pair is excluded by filename or name."""
    pair_key = tuple(sorted([item1["_filename"], item2["_filename"]]))
    if pair_key in excluded_pairs:
        return True
    if excluded_names:
        from src.dedup.exclusions import _normalize_exclusion_name

        name1 = item1.get("common_name", item1.get("name", ""))
        name2 = item2.get("common_name", item2.get("name", ""))
        name_pair = tuple(
            sorted([_normalize_exclusion_name(name1), _normalize_exclusion_name(name2)])
        )
        if name_pair in excluded_names:
            return True
    return False


def find_potential_duplicates(equipment_dir: Path) -> List[Dict[str, Any]]:
    """Find potential duplicate equipment based on name similarity and category."""
    excluded_pairs, excluded_names = _load_exclusions(equipment_dir)
    items = _load_equipment_items(equipment_dir)
    logger.info("Analyzing %d equipment items for duplicates...", len(items))

    # Load recently-reviewed pairs to suppress
    from src.dedup.exclusions import load_reviewed_pairs

    reviewed = load_reviewed_pairs("equipment")

    # Incremental: only compare pairs where at least one file is new
    from src.dedup.incremental import get_last_dedup_run, get_new_files, should_compare

    since = get_last_dedup_run("equipment")
    new_files = get_new_files(equipment_dir, since)
    if new_files:
        logger.info(
            "Incremental dedup: %d new equipment files since last run", len(new_files)
        )

    # Score all pairs
    pairs = []
    for i, item1 in enumerate(items):
        for j in range(i + 1, len(items)):
            item2 = items[j]
            if not should_compare(item1["_filename"], item2["_filename"], new_files):
                continue
            if _is_excluded(item1, item2, excluded_pairs, excluded_names):
                continue
            if reviewed:
                pair_key = tuple(sorted([item1["_filename"], item2["_filename"]]))
                if pair_key in reviewed:
                    continue
            confidence, reasons, best_match = _score_pair(item1, item2)
            if confidence > 0.5 and best_match >= 0.7:
                pairs.append((item1, item2, confidence, reasons))

    # Group as pairs only (no chaining)
    duplicates = []
    processed: Set[str] = set()
    for item1, item2, confidence, reasons in pairs:
        if item1["_filename"] in processed or item2["_filename"] in processed:
            continue
        duplicates.append(_make_group(item1, item2, confidence, reasons))
        processed.add(item1["_filename"])
        processed.add(item2["_filename"])

    return duplicates


def generate_duplicate_report(equipment_dir: Path, output_file: Path) -> None:
    """Generate duplicate report."""
    duplicates = find_potential_duplicates(equipment_dir)

    from src.dedup.validation import validate_report_groups

    duplicates = validate_report_groups(duplicates, equipment_dir)
    report = {
        "total_equipment": len(
            [f for f in equipment_dir.glob("*.json") if f.name not in SKIP_FILES]
        ),
        "duplicate_groups": len(duplicates),
        "duplicates": duplicates,
    }
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    logger.info("Found %d duplicate group(s)", len(duplicates))
    logger.info("Report saved to %s", output_file)


def main() -> int:
    """CLI / ECS entry point: write output/equipment/duplicate_report.json. Returns exit code."""
    equipment_dir = PROJECT_ROOT / "output" / "equipment"

    if not equipment_dir.exists():
        logger.error("Equipment directory not found: %s", equipment_dir)
        return 1

    output_file = equipment_dir / "duplicate_report.json"
    generate_duplicate_report(equipment_dir, output_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
