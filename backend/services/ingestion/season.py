"""Which kickoffs belong to a tournament's season."""
import re
from datetime import date, datetime, timezone
from typing import Optional


def season_dates(season_name: Optional[str]) -> Optional[tuple[date, date]]:
    """First and last UTC day of a season, or ``None`` when its name has an unknown format.

    "2026" is that calendar year. "2026/27" runs from 15 June 2026 to 30 June 2027:
    European qualifying can start in late June, and finals and play-offs end in June.
    """
    name = (season_name or "").strip()
    if re.fullmatch(r"[1-9]\d{3}", name):
        return date(int(name), 1, 1), date(int(name), 12, 31)
    split = re.fullmatch(r"([1-9]\d{3})[/-](\d{4}|\d{2})", name)
    if split:
        start = int(split[1])
        if str(start + 1).endswith(split[2]):
            return date(start, 6, 15), date(start + 1, 6, 30)
    return None


def is_outside_season(season_name: Optional[str], kickoff: datetime) -> bool:
    """False for an unknown season format: nothing can be said about the kickoff."""
    dates = season_dates(season_name)
    if dates is None:
        return False
    if kickoff.tzinfo is not None:
        kickoff = kickoff.astimezone(timezone.utc)
    return not dates[0] <= kickoff.date() <= dates[1]


def is_older_season(season_name: Optional[str], than: Optional[str]) -> bool:
    """Compare start years, so "2026" is not older than "2026/27". False when either is unknown."""
    first, second = season_dates(season_name), season_dates(than)
    return first is not None and second is not None and first[0].year < second[0].year
