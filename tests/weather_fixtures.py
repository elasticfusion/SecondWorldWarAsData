"""Shared fixtures of the weather tests: a weather record needs a date AND its Date entity."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

DATE_ID = "01M6W8ZCHP9A3NYBQSXBHDN9GA"
DATE_ID_2 = "01M6W8ZCHP9A3NYBQSXBHDN9GB"


def write_date_entity(
    root: Path,
    day: str = "1944-06-06",
    date_id: str = DATE_ID,
    mentions: Optional[List[Dict[str, Any]]] = None,
    date_end: Optional[str] = None,
) -> Path:
    """``<root>/dates/<DateID>.json`` for ``day`` (what ``weather_central`` links a date to)."""
    d = Path(root) / "dates"
    d.mkdir(parents=True, exist_ok=True)
    rec = {
        "DateID": date_id,
        "date_start": day,
        "date_end": date_end,
        "event_mentions": mentions or [],
    }
    f = d / f"{date_id}.json"
    f.write_text(json.dumps(rec), encoding="utf-8")
    return f


def weather_record(**over: Any) -> Dict[str, Any]:
    """A schema-valid weather record (2.31: date and DateID required)."""
    rec: Dict[str, Any] = {
        "WeatherID": "01M6W8ZCHP9A3NYBQSXBHDN9GC",
        "date": "1944-06-06",
        "DateID": DATE_ID,
        "date_basis": "stated",
        "location": {"place_name": "Omaha Beach", "PlaceID": None},
        "source_type": "extracted",
        "extracted_data": {"description": "rain", "observation_type": "observed"},
        "event_mentions": [],
    }
    rec.update(over)
    return rec
