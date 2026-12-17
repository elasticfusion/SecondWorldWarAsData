"""Config-driven weights/thresholds for people deduplication scoring.

All values are overridable via ``config.yaml`` under ``dedup.people``. If a key (or
the whole block) is absent or invalid, the DEFAULTS below are used — which equal the
historical hardcoded behavior, so dedup is unchanged until deliberately tuned.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Defaults == prior hardcoded behavior. auto_merge_threshold is intentionally high so
# the richer scoring only improves human-review candidates; expanding auto-merge is a
# deliberate, operator-controlled threshold change.
_DEFAULTS: Dict[str, Any] = {
    "candidate_threshold": 0.5,
    "auto_merge_threshold": 999.0,
    "weights": {
        "shared_external_url": 3.0,
        "event_overlap_high": 1.5,
        "event_overlap_medium": 0.8,
        "shared_biographical": 0.5,
        "middle_initial_subset": 0.5,
        "same_last_name": 0.4,
    },
    "proximity": {
        "tight_radius_words": 60,
        "near_radius_words": 400,
        "loose_radius_words": 4000,
        "tight_weight": 0.8,
        "near_weight": 0.4,
        "loose_weight": 0.15,
        "cross_document_weight": 0.0,
        # two different first names on one surname named together are two people seen
        # together: this instead of the proximity weight
        "different_given_penalty": -0.8,
    },
    "conflicting_middle_initial_weight": -5.0,
    # Disambiguation veto: two FULL names whose surnames differ (beyond an OCR/spelling
    # variant) are different people, however alike the first names ("William E. Dreher, Jr."
    # vs "William R. Benn, Jr."). Lifted only by an identity signal (shared external URL,
    # title alias).
    "different_surname_weight": -5.0,
    "surname_variant_ratio": 0.8,
    "frequency": {"enabled": True, "dominant_surname_boost": 0.3},
    "commonness": {"enabled": True, "common_surname_damping": 0.5},
    # Nationality-aware surname rarity prior (scales bare-surname match evidence by how
    # rare the surname is in the person's nationality). Falls back to corpus-relative
    # commonness when nationality or a table entry is absent.
    "surname_frequency": {
        "enabled": True,
        "path": "data/surname_frequency.yaml",
        # multipliers applied to the surname-match contribution by rarity band
        "rare_multiplier": 1.5,
        "uncommon_multiplier": 1.1,
        "common_multiplier": 0.6,
        "very_common_multiplier": 0.4,
    },
    # Rank difference interacts with proximity: a DIFFERENT rank-set in tight proximity
    # is a mild negative (likely two people seen together); across wide separation it is
    # near-neutral (promotion over time is plausible). Dampen, never veto.
    # Rank as a signal of its own (owner 2026-12-15; src/dedup/rank_grades): the closest grades
    # of the two records. Far apart -> strong negative (two people), close -> small positive.
    "rank_signal": {
        "wide_gap": 4,
        "wide_penalty": -1.5,
        "close_gap": 1,
        "close_bonus": 0.3,
    },
    # Two candidates within this score of each other for one bare surname: a tie (no pick).
    "tie_margin": 0.1,
    "rank_proximity": {
        "enabled": True,
        "tight_penalty": -0.6,  # different rank-set + tight proximity
        "near_penalty": -0.2,  # different rank-set + near proximity
        "loose_penalty": 0.0,  # different rank-set + far apart -> neutral
    },
    # Shared people-group (unit) affiliation = a WEAK positive whose strength scales
    # INVERSELY with unit size (echelon). Smaller unit shared -> stronger (few people
    # share a company); regiment/division -> super-weak/noise. Matched on resolved
    # GroupID first, then normalized designation. Tiny weights: a NUDGE for a candidate
    # that already has name evidence — never decisive on its own.
    "shared_unit": {
        "enabled": True,
        "echelon_weights": {
            "squad": 0.6,
            "section": 0.6,
            "platoon": 0.5,
            "company": 0.4,
            "battery": 0.4,
            "squadron": 0.4,
            "battalion": 0.25,
            "regiment": 0.1,
            "group": 0.1,
            "brigade": 0.08,
            "division": 0.03,
            "wing": 0.03,
            "corps": 0.0,
            "army": 0.0,
            "fleet": 0.0,
            "command": 0.0,
        },
        "unknown_echelon_weight": 0.1,  # shared unit but echelon not classified
    },
}

# Groups (people-groups / units) dedup config. Canonical unit key is the primary
# matcher; proximity is a positive corroborator (promotes bare-number cases like
# "110th" near "110th Regiment"); key vetoes (service/arm/echelon mismatch) always win.
_GROUP_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "canonical_key": {"enabled": True, "infantry_default": True},
    "proximity": {
        "enabled": True,
        "tight_radius_words": 60,
        "near_radius_words": 400,
        "loose_radius_words": 4000,
        "tight_weight": 0.6,
        "near_weight": 0.3,
        "loose_weight": 0.1,
        "cross_document_weight": 0.0,
    },
}


@dataclass
class DedupConfig:
    candidate_threshold: float
    auto_merge_threshold: float
    weights: Dict[str, float]
    proximity: Dict[str, float]
    conflicting_middle_initial_weight: float
    frequency: Dict[str, Any]
    commonness: Dict[str, Any]
    surname_frequency: Dict[str, Any] = field(default_factory=dict)
    rank_proximity: Dict[str, Any] = field(default_factory=dict)
    rank_signal: Dict[str, Any] = field(default_factory=dict)
    tie_margin: float = 0.1
    shared_unit: Dict[str, Any] = field(default_factory=dict)
    different_surname_weight: float = -5.0
    surname_variant_ratio: float = 0.8

    def weight(self, key: str) -> float:
        return float(self.weights.get(key, _DEFAULTS["weights"].get(key, 0.0)))


def _num(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _merge(section: Dict[str, Any], defaults: Dict[str, Any]) -> Dict[str, Any]:
    """Shallow-merge a config sub-dict over defaults, coercing numbers; invalid or
    absent keys fall back to the default (with a debug note)."""
    out = dict(defaults)
    if not isinstance(section, dict):
        return out
    for k, dv in defaults.items():
        if k not in section:
            continue
        v = section[k]
        if isinstance(dv, bool):
            out[k] = bool(v)
        elif isinstance(dv, (int, float)):
            out[k] = _num(v, dv)
        else:
            out[k] = v
    return out


def load_dedup_config(config: Dict[str, Any] | None = None) -> DedupConfig:
    """Build a validated DedupConfig from a loaded config dict (or defaults)."""
    people: Dict[str, Any] = {}
    if isinstance(config, dict):
        people = (config.get("dedup") or {}).get("people") or {}

    return DedupConfig(
        candidate_threshold=_num(
            people.get("candidate_threshold"), _DEFAULTS["candidate_threshold"]
        ),
        auto_merge_threshold=_num(
            people.get("auto_merge_threshold"), _DEFAULTS["auto_merge_threshold"]
        ),
        weights=_merge(people.get("weights", {}), _DEFAULTS["weights"]),
        proximity=_merge(people.get("proximity", {}), _DEFAULTS["proximity"]),
        conflicting_middle_initial_weight=_num(
            people.get("conflicting_middle_initial_weight"),
            _DEFAULTS["conflicting_middle_initial_weight"],
        ),
        frequency=_merge(people.get("frequency", {}), _DEFAULTS["frequency"]),
        commonness=_merge(people.get("commonness", {}), _DEFAULTS["commonness"]),
        surname_frequency=_merge(
            people.get("surname_frequency", {}), _DEFAULTS["surname_frequency"]
        ),
        rank_proximity=_merge(
            people.get("rank_proximity", {}), _DEFAULTS["rank_proximity"]
        ),
        rank_signal=_merge(people.get("rank_signal", {}), _DEFAULTS["rank_signal"]),
        tie_margin=_num(people.get("tie_margin"), _DEFAULTS["tie_margin"]),
        shared_unit=_merge_shared_unit(people.get("shared_unit", {})),
        different_surname_weight=_num(
            people.get("different_surname_weight"),
            _DEFAULTS["different_surname_weight"],
        ),
        surname_variant_ratio=_num(
            people.get("surname_variant_ratio"), _DEFAULTS["surname_variant_ratio"]
        ),
    )


def _merge_shared_unit(section: Dict[str, Any]) -> Dict[str, Any]:
    """Merge shared_unit config over defaults, preserving the nested echelon_weights
    map (a provided map replaces the default map wholesale; absent -> default)."""
    out = {
        "enabled": _DEFAULTS["shared_unit"]["enabled"],
        "echelon_weights": dict(_DEFAULTS["shared_unit"]["echelon_weights"]),
        "unknown_echelon_weight": _DEFAULTS["shared_unit"]["unknown_echelon_weight"],
    }
    if isinstance(section, dict):
        if "enabled" in section:
            out["enabled"] = bool(section["enabled"])
        if isinstance(section.get("echelon_weights"), dict):
            out["echelon_weights"] = {
                str(k).lower(): _num(v, 0.0)
                for k, v in section["echelon_weights"].items()
            }
        if "unknown_echelon_weight" in section:
            out["unknown_echelon_weight"] = _num(
                section["unknown_echelon_weight"],
                _DEFAULTS["shared_unit"]["unknown_echelon_weight"],
            )
    return out


def default_dedup_config() -> DedupConfig:
    return load_dedup_config(None)


@dataclass
class GroupDedupConfig:
    canonical_key: Dict[str, Any]
    proximity: Dict[str, Any]


def load_group_dedup_config(
    config: Optional[Dict[str, Any]] = None,
) -> GroupDedupConfig:
    """Groups dedup config from config.yaml -> dedup.groups (defaults otherwise)."""
    groups: Dict[str, Any] = {}
    if isinstance(config, dict):
        groups = (config.get("dedup") or {}).get("groups") or {}
    ck = dict(_GROUP_DEFAULTS["canonical_key"])
    if isinstance(groups.get("canonical_key"), dict):
        for k in ck:
            if k in groups["canonical_key"]:
                ck[k] = bool(groups["canonical_key"][k])
    prox = _merge(groups.get("proximity", {}), _GROUP_DEFAULTS["proximity"])
    return GroupDedupConfig(canonical_key=ck, proximity=prox)


# ---- Nationality-aware surname-frequency table ----
_RARITY_MULT_KEY = {
    "rare": "rare_multiplier",
    "uncommon": "uncommon_multiplier",
    "common": "common_multiplier",
    "very_common": "very_common_multiplier",
}


@lru_cache(maxsize=4)
def _load_surname_table(path: str) -> Dict[str, Dict[str, str]]:
    """Load the curated nationality->surname->rarity table. Returns {} on any error
    (missing file / parse error) so the prior degrades gracefully to corpus commonness.
    """
    try:
        import yaml

        from pathlib import Path

        p = Path(path)
        if not p.is_file():
            return {}
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        raw = data.get("surnames", {}) or {}
        # normalize: upper nationality keys, lower surnames
        out: Dict[str, Dict[str, str]] = {}
        for nat, entries in raw.items():
            if isinstance(entries, dict):
                out[str(nat).upper()] = {
                    str(s).lower(): str(band).lower() for s, band in entries.items()
                }
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("surname-frequency table load failed (%s): %s", path, e)
        return {}


def surname_rarity_multiplier(
    cfg: DedupConfig, surname: str, nationality: Optional[str]
) -> Optional[float]:
    """Multiplier for a bare-surname match given the person's nationality, or None when
    the prior can't apply (disabled / no nationality / surname not in the table) — the
    caller then falls back to corpus-relative commonness.

    Rare surname in that nationality -> >1 (boost); common -> <1 (damp)."""
    sf = cfg.surname_frequency
    if not sf.get("enabled", True) or not surname or not nationality:
        return None
    table = _load_surname_table(str(sf.get("path", "data/surname_frequency.yaml")))
    nat = nationality.strip().upper()
    band = table.get(nat, {}).get(surname.strip().lower())
    if not band:
        return None
    return float(sf.get(_RARITY_MULT_KEY.get(band, ""), 1.0))
