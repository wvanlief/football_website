"""Highlightly fixtures: a season dump for the seeder, and a date-page failover for the daily updater."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode

from sqlalchemy.orm import Session

from backend.utils import fetch_json_with_retry
from backend.services.ingestion.team_resolver import TeamResolver
from backend.services.rate_limiter import rate_limiter

PROVIDER_NAME = "highlightly"
BASE_URL = "https://soccer.highlightly.net"
# Cloudflare rejects urllib's default Python user agent with HTTP 403 (error 1010).
REQUEST_USER_AGENT = "findfootball.games"
PAGE_LIMIT = 100
MAX_PAGES = 3
MAX_SEASON_PAGES = 8

LEAGUE_PHASE_NAMES = {
    "UEFA Europa League",
    "UEFA Conference League",
    "UEFA Europa Conference League",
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

# The name alone does not identify a national competition: Thailand also has an "FA Cup",
# and Northern Ireland a "Premiership". Competitions not listed here have a unique name.
COMPETITION_COUNTRIES = {
    "Premier League": "England",
    "FA Cup": "England",
    "EFL Cup": "England",
    "La Liga": "Spain",
    "Copa del Rey": "Spain",
    "Serie A": "Italy",
    "Coppa Italia": "Italy",
    "Bundesliga": "Germany",
    "DFB Pokal": "Germany",
    "Ligue 1": "France",
    "Coupe de France": "France",
    "Eredivisie": "Netherlands",
    "KNVB Beker": "Netherlands",
    "Primeira Liga": "Portugal",
    "Taça de Portugal": "Portugal",
    "Scottish Premiership": "Scotland",
    "Belgian Pro League": "Belgium",
    "Süper Lig": "Turkey",
    "Major League Soccer": "USA",
    "US Open Cup": "USA",
    "Brasileirão Série A": "Brazil",
    "Copa do Brasil": "Brazil",
    "Liga Profesional Argentina": "Argentina",
    "Copa Argentina": "Argentina",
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


def _parse_date(raw: Optional[str]):
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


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


def is_foreign_league(competition_name: str, country: list[str]) -> bool:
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


def _status_and_scores(item: dict) -> tuple[str, Optional[int], Optional[int]]:
    state = item.get("state")
    description = ""
    current = None
    if isinstance(state, dict):
        description = state.get("description") or ""
        current = (state.get("score") or {}).get("current")
    elif isinstance(state, str):
        description = state
        current = item.get("score")
    lowered = description.lower()
    # Concluded states are checked before in-play tokens so "after extra time"
    # and "after penalties" are not left Live by the "extra" / "penalt" tokens.
    concluded = {"ft", "ended", "aet", "full time", "after penalties", "after extra time"}
    in_play = ("live", "half", "progress", "1st", "2nd", "extra", "penalt", "break")
    if "finish" in lowered or lowered in concluded:
        status = "Finished"
    elif any(token in lowered for token in in_play):
        status = "Live"
    else:
        status = "Scheduled"
    home_score = away_score = None
    if isinstance(current, str) and "-" in current:
        left, right = current.split("-", 1)
        try:
            home_score = int(left.strip())
        except ValueError:
            pass
        try:
            away_score = int(right.strip())
        except ValueError:
            pass
    if status == "Finished" and (home_score is None or away_score is None):
        status = "Live"
    return status, home_score, away_score


def live_score_fields(item: dict) -> Optional[dict]:
    """Names, kickoff, status, and scores. Does not create teams or fixtures."""
    if not isinstance(item, dict):
        return None
    home_name, _home_ext = _team_name(item, "home", "homeTeam")
    away_name, _away_ext = _team_name(item, "away", "awayTeam")
    if not home_name or not away_name:
        return None
    status, home_score, away_score = _status_and_scores(item)
    return {
        "match_id": item.get("id"),
        "date_utc": _parse_date(item.get("date")),
        "home_name": home_name,
        "away_name": away_name,
        "status": status,
        "home_score": home_score,
        "away_score": away_score,
        "league_name": _league_name(item),
        "country": _country(item),
    }


class HighlightlyProvider:
    """Season dump for seeding, and a date query for the daily updater."""

    def __init__(self, api_key: Optional[str] = None, team_resolver: Optional[TeamResolver] = None,
                 wait_for_quota: bool = False):
        self.api_key = api_key if api_key is not None else get_highlightly_api_key()
        # Background jobs wait out the minute quota instead of dropping the request.
        self.wait_for_quota = wait_for_quota
        self.team_resolver = team_resolver or TeamResolver()
        # True when the last date query failed or left a page unread.
        self.last_request_incomplete = False

    def fetch_fixtures(self, competition_name: str, season: int, league_id: Optional[int] = None) -> list[dict]:
        """One or more ``GET /matches?leagueName=&season=`` pages. ``league_id`` is unused."""
        del league_id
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
                return ours
            if incomplete:
                return []
        print(f"Highlightly: no season fixtures for {competition_name} season {season}.")
        return []

    def fetch_matches_by_date(
        self,
        match_date: str,
        league_name: Optional[str] = None,
    ) -> list[dict]:
        """Every match of a UTC date, or only those of ``league_name``.

        ``last_request_incomplete`` then tells whether a page is missing.
        """
        self.last_request_incomplete = not self.api_key
        if not self.api_key:
            return []
        params = {"date": match_date}
        if league_name:
            params["leagueName"] = league_name
        rows, self.last_request_incomplete = self._collect_pages(
            params, MAX_PAGES, f"date {match_date}"
        )
        return rows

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

    def normalize_fixture_payload(
        self,
        db: Session,
        item: dict,
        tournament_id: int,
        competition_type: str = "Cup",
    ) -> Optional[dict]:
        match_id = item.get("id")
        date_utc = _parse_date(item.get("date"))
        home_name, home_ext = _team_name(item, "home", "homeTeam")
        away_name, away_ext = _team_name(item, "away", "awayTeam")
        if match_id is None or not date_utc or not home_name or not away_name:
            return None

        team_type = "National" if competition_type == "International" else "Club"
        home_team = self.team_resolver.resolve(
            db,
            provider_name=PROVIDER_NAME,
            raw_name=home_name,
            external_id=home_ext,
            team_type=team_type,
        )
        away_team = self.team_resolver.resolve(
            db,
            provider_name=PROVIDER_NAME,
            raw_name=away_name,
            external_id=away_ext,
            team_type=team_type,
        )
        league = _league_name(item)
        stage = "League Phase" if league in LEAGUE_PHASE_NAMES else "Regular Season"
        status, home_score, away_score = _status_and_scores(item)
        return {
            "api_id": f"hl_{match_id}",
            "provider": PROVIDER_NAME,
            "provider_name": PROVIDER_NAME,
            "tournament_id": tournament_id,
            "home_team": home_team,
            "away_team": away_team,
            "date_utc": date_utc,
            "stage": stage,
            "status": status,
            "home_score": home_score,
            "away_score": away_score,
        }
