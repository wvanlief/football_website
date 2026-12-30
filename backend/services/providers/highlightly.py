"""Highlightly fixtures: a season dump for the seeder, and a date-page failover for the daily updater."""
from __future__ import annotations

import os
import re
from typing import Optional, Sequence
from urllib.parse import urlencode

from backend.utils import fetch_json_with_retry
from backend.services.ingestion.club_country import COMPETITION_COUNTRIES
from backend.services.ingestion.normalized_match import (
    Club, League, NormalizedMatch, ROUND_ROBIN_STAGES, as_goals, league_phase_cup_round, parse_utc, read_round,
    report_refused, unknown_words,
)
from backend.services.rate_limiter import rate_limiter

PROVIDER_NAME = "highlightly"
BASE_URL = "https://soccer.highlightly.net"
# Cloudflare rejects urllib's default Python user agent with HTTP 403 (error 1010).
REQUEST_USER_AGENT = "findfootball.games"
PAGE_LIMIT = 100
MAX_PAGES = 3
MAX_SEASON_PAGES = 8

LEAGUE_PHASE_NAMES = {
    "UEFA Champions League",
    "UEFA Europa League",
    "UEFA Conference League",
    "UEFA Europa Conference League",
}

# ``state.description`` in lower case without spaces or punctuation.
STATUS_MAP = {
    **dict.fromkeys(("notstarted", "ns", "scheduled", "tobeannounced", "tba", "tbd"), "Scheduled"),
    **dict.fromkeys((
        "firsthalf", "1sthalf", "1h", "halftime", "ht", "secondhalf", "2ndhalf", "2h", "extratime", "et",
        "firstextra", "secondextra", "1stextra", "2ndextra", "breaktime", "break", "penalties", "penaltyshootout",
        "inprogress", "live", "interrupted",
    ), "Live"),
    **dict.fromkeys((
        "finished", "ft", "fulltime", "ended", "matchfinished", "aet", "afterextratime", "finishedafterextratime",
        "afterpenalties", "finishedafterpenalties", "awarded", "walkover",
    ), "Finished"),
    "postponed": "Postponed",
    "suspended": "Suspended",
    "abandoned": "Suspended",  # Started, but neither finished nor annulled yet.
    "cancelled": "Cancelled",
    "canceled": "Cancelled",
}

# Our name -> Highlightly's leagueName, read from the live API on 2026-12-28.
LEAGUE_NAMES = {
    "Belgian Pro League": "Jupiler Pro League",
    "Scottish Premiership": "Premiership",
}
# Other names Highlightly may use, tried after ours.
SEASON_LEAGUE_ALIASES = {
    "UEFA Conference League": ["UEFA Europa Conference League"],
}

# A match carries ``country: {code, name}``; the code is ISO 3166. Either one is enough.
COUNTRY_SPELLINGS = {
    "England": {"england", "gb-eng"},
    "Spain": {"spain", "es"},
    "Italy": {"italy", "it"},
    "Germany": {"germany", "de"},
    "France": {"france", "fr"},
    "Netherlands": {"netherlands", "the netherlands", "holland", "nl"},
    "Portugal": {"portugal", "pt"},
    "Scotland": {"scotland", "gb-sct"},
    "Belgium": {"belgium", "be"},
    "Turkey": {"turkey", "türkiye", "turkiye", "tr"},
    "USA": {"usa", "united states", "united states of america", "us"},
    "Brazil": {"brazil", "brasil", "br"},
    "Argentina": {"argentina", "ar"},
}
# Read from the live API on 2026-12-28, so safe to send as ``countryName``. A spelling
# Highlightly does not know would return no match at all.
CONFIRMED_COUNTRY_NAMES = {"Belgium", "England", "Scotland"}


def get_highlightly_api_key() -> Optional[str]:
    value = os.getenv("HIGHLIGHTLY_API_KEY")
    return value or None


def catalog_name(league_name: str) -> str:
    """Our competition name for a Highlightly league name. Check the country too: ``is_foreign_league``."""
    for ours, theirs in LEAGUE_NAMES.items():
        if league_name == theirs:
            return ours
    for ours, aliases in SEASON_LEAGUE_ALIASES.items():
        if league_name in aliases:
            return ours
    return league_name


def date_query_name(competition_name: str) -> str:
    """The leagueName to send for a date request."""
    return season_query_names(competition_name)[-1]


def season_query_names(competition_name: str) -> list[str]:
    if competition_name in LEAGUE_NAMES:
        return [LEAGUE_NAMES[competition_name]]
    names = [competition_name]
    for alias in SEASON_LEAGUE_ALIASES.get(competition_name, []):
        if alias not in names:
            names.append(alias)
    return names


def _league_name(item: dict) -> str:
    league = item.get("league")
    if isinstance(league, dict):
        return league.get("name") or ""
    return league or ""


def _country(item: dict) -> list[str]:
    """The name and code of the match's country, whichever are given."""
    country = item.get("country")
    values = [country.get("name"), country.get("code")] if isinstance(country, dict) else [country]
    return [value.strip() for value in values if isinstance(value, str) and value.strip()]


def is_foreign_league(competition_name: str, country: Sequence[str]) -> bool:
    """True when a match of that name belongs to another country. An unknown country is not foreign."""
    expected = COMPETITION_COUNTRIES.get(competition_name)
    if not expected or not country:
        return False
    return COUNTRY_SPELLINGS[expected].isdisjoint(value.casefold() for value in country)


def _team_name(item: dict, flat_key: str, nested_key: str) -> tuple[str, Optional[object]]:
    nested = item.get(nested_key) or {}
    if isinstance(nested, dict) and nested.get("name"):
        return nested.get("name") or "", nested.get("id")
    return item.get(flat_key) or "", None


def _pair(value) -> tuple[Optional[int], Optional[int]]:
    """Both goals of "2 - 1"."""
    if not isinstance(value, str) or "-" not in value:
        return None, None
    home, away = value.split("-", 1)
    return as_goals(home), as_goals(away)


def _status(description: str) -> Optional[str]:
    return STATUS_MAP.get(re.sub(r"[^a-z0-9]", "", description.lower()))


def match_league(item: dict) -> League:
    return League(name=_league_name(item), country=tuple(_country(item)))


def normalize_match(item: dict) -> Optional[NormalizedMatch]:
    match_id, kickoff = item.get("id"), parse_utc(item.get("date"))
    home_name, home_id = _team_name(item, "home", "homeTeam")
    away_name, away_id = _team_name(item, "away", "awayTeam")
    if match_id is None or kickoff is None or not home_name or not away_name:
        report_refused(PROVIDER_NAME, match_id, f"no id, club or valid date ({item.get('date')!r})")
        return None

    state = item.get("state")
    score = state.get("score") if isinstance(state, dict) else {"current": item.get("score")}
    score = score or {}
    description = (state.get("description") if isinstance(state, dict) else state) or ""
    status = _status(description)
    home_score, away_score = _pair(score.get("current"))
    home_penalties, away_penalties = _pair(score.get("penalties"))

    league = match_league(item)
    round_ = read_round(item.get("round"))
    if league.name in LEAGUE_PHASE_NAMES:
        round_ = league_phase_cup_round(round_, kickoff)
    return NormalizedMatch(
        api_id=f"hl_{match_id}",
        provider=PROVIDER_NAME,
        kickoff=kickoff,
        home=Club(home_name, home_id),
        away=Club(away_name, away_id),
        status=status or "Scheduled",
        stage=round_.stage,
        matchday=round_.matchday if round_.stage in ROUND_ROBIN_STAGES else None,
        home_score=home_score,
        away_score=away_score,
        home_penalties=home_penalties,
        away_penalties=away_penalties,
        extra_time="extra time" in description.lower(),
        leg_number=round_.leg_number,
        league=league,
        unknown=unknown_words(status=None if status else description, round=None if round_.stage else item.get("round")),
    )


class HighlightlyProvider:
    """Season dump for seeding, and a date query for the daily updater."""

    def __init__(self, api_key: Optional[str] = None, wait_for_quota: bool = False):
        self.api_key = api_key if api_key is not None else get_highlightly_api_key()
        # Background jobs wait out the minute quota instead of dropping the request.
        self.wait_for_quota = wait_for_quota
        # True when the last date query failed or left a page unread.
        self.last_request_incomplete = False
        # Leagues of the matches the last date query refused. They had a row that day.
        self.last_refused: list[League] = []

    def fetch_fixtures(
        self, competition_name: str, season: int, league_id: Optional[str] = None
    ) -> list[NormalizedMatch]:
        """One or more ``GET /matches?leagueName=&season=`` pages. ``league_id`` is unused."""
        if not self.api_key:
            print(f"Highlightly: HIGHLIGHTLY_API_KEY is not set; skipping {competition_name}.")
            return []
        for league_name in season_query_names(competition_name):
            rows, incomplete = self._collect_pages(
                {"leagueName": league_name, "season": season},
                MAX_SEASON_PAGES,
                f"{competition_name} season {season} ({league_name})",
            )
            ours = [row for row in rows if not is_foreign_league(competition_name, _country(row))]
            if len(ours) < len(rows):
                print(f"Highlightly: ignored {len(rows) - len(ours)} {league_name} matches of other countries.")
            if ours:
                return self._normalize(ours)
            if incomplete:
                return []
        print(f"Highlightly: no season fixtures for {competition_name} season {season}.")
        return []

    def fetch_matches_by_date(
        self,
        match_date: str,
        league_name: Optional[str] = None,
    ) -> list[NormalizedMatch]:
        """Every match of a UTC date, or only those of ``league_name``.

        ``last_request_incomplete`` then tells whether a page is missing.
        """
        self.last_request_incomplete = not self.api_key
        self.last_refused = []
        if not self.api_key:
            return []
        params = {"date": match_date}
        if league_name:
            params["leagueName"] = league_name
        rows, self.last_request_incomplete = self._collect_pages(
            params, MAX_PAGES, f"date {match_date}"
        )
        return self._normalize(rows)

    def _normalize(self, rows: list[dict]) -> list[NormalizedMatch]:
        matches, self.last_refused = [], []
        for row in rows:
            match = normalize_match(row)
            if match:
                matches.append(match)
            else:
                self.last_refused.append(match_league(row))
        return matches

    def _collect_pages(self, base_params: dict, max_pages: int, label: str) -> tuple[list[dict], bool]:
        """Return ``(matches, incomplete)``. ``incomplete`` means a page failed or was not read."""
        matches: list[dict] = []
        offset = 0
        total = None
        for _page in range(max_pages):
            params = dict(base_params)
            params["limit"] = PAGE_LIMIT
            params["offset"] = offset
            page, total, failed = self._request_page(params, label)
            if failed:
                return matches, True
            if not page:
                break
            matches.extend(page)
            offset += PAGE_LIMIT
            if total is not None and offset >= int(total):
                break
            if len(page) < PAGE_LIMIT:
                break
        if total is None:
            # Full pages up to the limit: more probably follow.
            incomplete = len(matches) >= max_pages * PAGE_LIMIT
        else:
            incomplete = len(matches) < int(total)
        if incomplete:
            print(f"Highlightly: stopped at {len(matches)} of {total or 'an unknown total'} for {label}.")
        return matches, incomplete

    def _request_page(self, params: dict, label: str) -> tuple[list[dict], Optional[int], bool]:
        country = COMPETITION_COUNTRIES.get(catalog_name(params.get("leagueName", "")))
        if country in CONFIRMED_COUNTRY_NAMES:
            params = {**params, "countryName": country}
        url = f"{BASE_URL}/matches?{urlencode(params)}"
        if self.wait_for_quota:
            rate_limiter.wait_for_slot("highlightly")
        try:
            payload = fetch_json_with_retry(
                url,
                headers={
                    "User-Agent": REQUEST_USER_AGENT,
                    "Accept": "application/json",
                    "x-rapidapi-key": self.api_key,
                },
                use_cache=False,
                provider="highlightly",
            )
        except Exception as exc:
            print(f"Highlightly error for {label}: {exc}")
            return [], None, True
        if not isinstance(payload, dict):
            return [], None, True
        page = payload.get("data")
        total = (payload.get("pagination") or {}).get("totalCount")
        if not page:
            plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else None
            detail = payload.get("errors") or payload.get("error") or (plan or {}).get("message")
            if detail:
                print(f"Highlightly: no matches for {label} ({detail}).")
        # A request blocked by our own quota, or an error body, has no "data" list.
        if not isinstance(page, list):
            return [], None, True
        return page, total, False
