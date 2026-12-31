"""Read the checked-in holiday format without loading Django."""

import json
from datetime import date


def parse_holiday_calendar(raw: str) -> dict[int, dict[date, str]]:
    data = json.loads(raw)
    if not isinstance(data, dict) or not data:
        raise ValueError("Expected Melbourne public holidays grouped by year")

    calendar = {}
    for year, holidays in data.items():
        if not isinstance(holidays, dict) or not holidays:
            raise ValueError(f"Missing Melbourne public holidays for {year}")
        parsed = {}
        for key, name in holidays.items():
            day = date.fromisoformat(key)
            if day.isoformat() != key or key[:4] != year:
                raise ValueError(f"Invalid Melbourne public holiday date {key} for {year}")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"Invalid Melbourne public holiday name for {key}")
            parsed[day] = name
        calendar[int(year)] = parsed
    return calendar
