"""The one English month-name table: lower-case full name -> month number (1-12)."""

from __future__ import annotations

MONTHS = {
    name: number
    for number, name in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        start=1,
    )
}

# full names plus the 3-letter abbreviations and "sept" (military dates: "7 Nov 44", "15 Sept 1943")
MONTHS_WITH_ABBREVIATIONS = {
    **MONTHS,
    **{name[:3]: number for name, number in MONTHS.items()},
    "sept": 9,
}
