"""Shared geographic helpers.

Single home for great-circle distance so features (NOAA station-distance, place
deduplication, map features) share one tested implementation instead of each
re-deriving haversine.
"""

from math import asin, cos, radians, sin, sqrt
from typing import Optional

EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points, in kilometres."""
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    # rounding can push ``a`` just past 1 for near-antipodal points: clamp, else asin raises
    return 2 * asin(sqrt(min(1.0, max(0.0, a)))) * EARTH_RADIUS_KM


def haversine_km_opt(
    lat1: Optional[float],
    lon1: Optional[float],
    lat2: Optional[float],
    lon2: Optional[float],
) -> Optional[float]:
    """haversine_km that tolerates missing coordinates (returns None if any is None)."""
    if lat1 is None or lon1 is None or lat2 is None or lon2 is None:
        return None
    try:
        return haversine_km(float(lat1), float(lon1), float(lat2), float(lon2))
    except (ValueError, TypeError):
        return None


COMPASS_16 = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)  # fmt: skip


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial compass bearing from point 1 to point 2, in degrees clockwise from north [0, 360)."""
    from math import atan2, degrees

    p1, p2 = radians(lat1), radians(lat2)
    dlon = radians(lon2 - lon1)
    x = sin(dlon) * cos(p2)
    y = cos(p1) * sin(p2) - sin(p1) * cos(p2) * cos(dlon)
    return degrees(atan2(x, y)) % 360.0


def compass16(bearing: float) -> str:
    """The 16-point compass name (N, NNE, NE, ...) of a bearing in degrees."""
    return COMPASS_16[int(((bearing % 360.0) + 11.25) // 22.5) % 16]


_MAX_LAT, _MAX_LON = 90.0, 180.0


def wrap_lon(lon: float) -> float:
    """``lon`` wrapped into [-180, 180) (190 -> -170)."""
    return (lon + 180.0) % 360.0 - 180.0


def median_lon(lons: "list[float]") -> float:
    """The median longitude of points that may straddle the antimeridian (179.5 and -179.5 are
    1 degree apart, their median is 180, not 0): measured as offsets from the first point.
    """
    import statistics

    ref = lons[0]
    offsets = [wrap_lon(x - ref) for x in lons]
    return wrap_lon(ref + statistics.median(offsets))


def bounding_box(lat: float, lon: float, half_deg: float = 0.9) -> dict:
    """A new bounding box (+-``half_deg`` degrees, 0.9 by default) around a coordinate.

    The box is ``half_deg`` wide in LONGITUDE at every latitude too, so it is narrower in km away
    from the equator (the size every stored place box already has; widening it needs a backfill,
    see docs/current/TODO.md). Edges are clamped to +-90 / +-180. A fresh dict on every call:
    callers store it into records, so it must never be a shared (cached) object.
    """
    return {
        "north": round(min(lat + half_deg, _MAX_LAT), 4),
        "south": round(max(lat - half_deg, -_MAX_LAT), 4),
        "east": round(min(lon + half_deg, _MAX_LON), 4),
        "west": round(max(lon - half_deg, -_MAX_LON), 4),
    }


def map_urls(lat: float, lon: float) -> dict:
    """Map-service URLs (Google Maps, OpenStreetMap) for a coordinate."""
    return {
        "google_maps": f"https://www.google.com/maps?q={lat},{lon}",
        "openstreetmap": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}&zoom=12",
    }
