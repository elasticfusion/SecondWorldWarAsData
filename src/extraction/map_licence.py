"""Licence policy for external maps (owner decision 913).

The verdict for a map on a non-government site comes from the licence TYPE the site's terms page
states, matched against the table in ``config/map_licences.yaml``; the model's own "allowed"
boolean is never enough. Pure functions, no network.
"""

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

REUSE_FULL = "full"
REUSE_NON_COMMERCIAL = "non_commercial"
_REUSE = (REUSE_FULL, REUSE_NON_COMMERCIAL)

_CONFIG = Path(__file__).resolve().parents[2] / "config" / "map_licences.yaml"
_NON_WORD = re.compile(r"[^a-z0-9]+")
_VERSION = re.compile(r"\b\d+(?: \d+)*\b")  # "4.0" -> "4 0" once punctuation is a space
# "3.0 us": a two-letter ISO country code (a CC "port") closing the text after a version number
_PORT = re.compile(r"\b(\d+(?: \d+)*) ([a-z]{2})$")
_ELEMENTS = frozenset({"by", "nc", "nd", "sa"})  # licence elements, not country codes


def _drop_port(m: "re.Match[str]") -> str:
    return m.group(0) if m.group(2) in _ELEMENTS else m.group(1)


def _normalise(text: str, filler: frozenset) -> str:
    """Lower case, punctuation and version numbers removed (and a country code right after the
    version: "CC BY 3.0 US" is "cc by"), filler words dropped."""
    spaced = _PORT.sub(_drop_port, _NON_WORD.sub(" ", text.lower()).strip())
    words = _VERSION.sub(" ", spaced).split()
    return " ".join(w for w in words if w not in filler)


def _licence_table(licences: Any, filler: frozenset) -> dict:
    """``{normalised alias: (licence key, reuse)}``; ValueError for an empty alias (it would match
    an empty or filler-only licence text) or one alias listed under two different licences.
    """
    table: dict = {}
    for key, spec in (licences or {}).items():
        if spec["reuse"] not in _REUSE:
            raise ValueError(f"{key}: reuse must be one of {_REUSE}")
        for alias in spec["aliases"]:
            norm = _normalise(str(alias), filler)
            if not norm:
                raise ValueError(f"{key}: alias {alias!r} is empty once normalised")
            entry = (key, spec["reuse"])
            if table.setdefault(norm, entry) != entry:
                raise ValueError(
                    f"{key}: alias {alias!r} is also listed under {table[norm][0]}"
                )
    if not table:
        raise ValueError("no licences")
    return table


def _hosts(raw: Any) -> tuple:
    """The public-domain hosts: a list of hostnames with at least two labels (a bare ``com`` would
    match every site of that suffix); ValueError otherwise."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("public_domain_hosts must be a list of hosts")
    hosts = tuple(str(h).strip().lower().strip(".") for h in raw)
    for h in hosts:
        labels = h.split(".")
        if len(labels) < 2 or not all(labels):
            raise ValueError(
                f"public_domain_hosts: {h!r} is not a host (needs 2+ labels)"
            )
    return hosts


@lru_cache(maxsize=None)
def _policy() -> Optional[tuple]:
    """``(filler, {normalised alias: (licence key, reuse)}, public-domain hosts)`` from the config;
    ``None`` plus one alert when it is unusable (then nothing is recognised: fail closed).
    """
    import yaml

    from src.utils.observe import observe_error

    try:
        data = yaml.safe_load(_CONFIG.read_text(encoding="utf-8")) or {}
        filler = frozenset(str(w).lower() for w in data.get("filler_words") or [])
        table = _licence_table(data.get("licences"), filler)
        hosts = _hosts(data.get("public_domain_hosts"))
        return filler, table, hosts
    except (
        OSError,
        yaml.YAMLError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
    ) as e:
        observe_error(
            "map_licence",
            "licence_table_unusable",
            note=f"restore {_CONFIG} ({type(e).__name__}: {e}); until then no external-map licence "
            "is recognised and every non-government map is rejected; restart the process after fixing it "
            "(the table is read once per process)",
            error=type(e).__name__,
        )
        return None


def reset() -> None:
    """Forget the cached table (tests, or after editing the config in a long-lived process)."""
    _policy.cache_clear()


def classify(license_: Any) -> Optional[tuple]:
    """``(licence key, reuse)`` for a recognised licence that permits reuse, else None: unknown,
    none, n/a, copyrighted, all rights reserved, missing, not a string, or any unlisted text.
    """
    policy = _policy()
    if policy is None or not isinstance(license_, str):
        return None
    filler, table, _hosts = policy
    return table.get(_normalise(license_, filler))


def is_public_domain_host(host: Optional[str]) -> Optional[str]:
    """The configured public-domain source ``host`` is (or is a sub-domain of), else None."""
    policy = _policy()
    h = (host or "").strip().lower().rstrip(".")
    if policy is None or not h:
        return None
    hits = [d for d in policy[2] if h == d or h.endswith("." + d)]
    return max(hits, key=len) if hits else None
