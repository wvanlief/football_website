"""API-Football v3 fixture overlay. Not Football-Data.org.

One fixtures call per league. Squad endpoints and badge CDN hosts are out of scope.
"""
from __future__ import annotations

import os
from typing import Optional

from backend.utils import fetch_json_with_retry, redact_secrets
from backend.services.ingestion.normalized_match import (
    Club, League, NormalizedMatch, ROUND_ROBIN_STAGES, as_goals, league_phase_cup_round, parse_utc, read_round,
    report_refused, unknown_words,
)

PROVIDER_NAME = "football_api"
BASE_URL = "https://v3.football.api-sports.io"

# Catalog ids that are not on the Football-Data.org free plan.
LEAGUE_ID_BY_NAME = {
    "UEFA Europa League": 3,
    "UEFA Conference League": 848,
}

# UEFA cups with a league phase, the Champions League included.
LEAGUE_PHASE_IDS = {2, *LEAGUE_ID_BY_NAME.values()}

STATUS_MAP = {
    "NS": "Scheduled",
    "TBD": "Scheduled",
    "PST": "Postponed",
    "CANC": "Cancelled",
    "SUSP": "Suspended",
    "ABD": "Suspended",  # Started, but neither finished nor annulled yet.
    "AWD": "Finished",
    "WO": "Finished",
    "1H": "Live",
    "HT": "Live",
    "2H": "Live",
    "ET": "Live",
    "BT": "Live",
    "P": "Live",
    "LIVE": "Live",
    "INT": "Live",
    "FT": "Finished",
    "AET": "Finished",
    "PEN": "Finished",
}


def _league_id(item: dict):
    return (item.get("league") or {}).get("id")


def normalize_match(item: dict) -> Optional[NormalizedMatch]:
    fixture = item.get("fixture") or {}
    league = item.get("league") or {}
    teams = item.get("teams") or {}
    home, away = teams.get("home") or {}, teams.get("away") or {}
    match_id, kickoff = fixture.get("id"), parse_utc(fixture.get("date"))
    if match_id is None or kickoff is None or not home.get("name") or not away.get("name"):
        report_refused(PROVIDER_NAME, match_id, f"no id, club or valid date ({fixture.get('date')!r})")
        return None

    short = ((fixture.get("status") or {}).get("short") or "NS").upper()
    round_ = read_round(league.get("round"))
    if league.get("id") in LEAGUE_PHASE_IDS:
        round_ = league_phase_cup_round(round_, kickoff)
    # ``goals`` counts extra time but not the shootout.
    goals = item.get("goals") or {}
    score = item.get("score") or {}
    penalties, extra_time = score.get("penalty") or {}, score.get("extratime") or {}
    return NormalizedMatch(
        api_id=f"fa_{match_id}",
        provider=PROVIDER_NAME,
        kickoff=kickoff,
        home=Club(home["name"], home.get("id")),
        away=Club(away["name"], away.get("id")),
        status=STATUS_MAP.get(short, "Scheduled"),
        stage=round_.stage,
        matchday=round_.matchday if round_.stage in ROUND_ROBIN_STAGES else None,
        home_score=as_goals(goals.get("home")),
        away_score=as_goals(goals.get("away")),
        home_penalties=as_goals(penalties.get("home")),
        away_penalties=as_goals(penalties.get("away")),
        extra_time=short == "AET" or as_goals(extra_time.get("home")) is not None,
        leg_number=round_.leg_number,
        league=League(league.get("id"), league.get("name") or ""),
        unknown=unknown_words(
            status=None if short in STATUS_MAP else short,
            round=None if round_.stage else league.get("round"),
        ),
    )


def _has_result_or_needs_none(match: NormalizedMatch) -> bool:
    return match.status != "Finished" or None not in (match.home_score, match.away_score)


def get_football_api_key() -> Optional[str]:
    value = os.getenv("FOOTBALLAPI_API_KEY")
    return value or None


class FootballApiProvider:
    """Fetch a season, a date or the running matches as ``NormalizedMatch``."""

    # ``Competition.api_league_id`` holds this provider's league ids.
    uses_catalog_league_id = True

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key if api_key is not None else get_football_api_key()
        # League ids of the matches the last date request refused. They had a row that day.
        self.last_refused: set = set()

    def fetch_fixtures(
        self,
        competition_name: str,
        season: int,
        league_id: Optional[int] = None,
    ) -> list[NormalizedMatch]:
        """Every match of a season. One that is over without a score is left to the next provider."""
        resolved_league = league_id or LEAGUE_ID_BY_NAME.get(competition_name)
        if not resolved_league or not self.api_key:
            return []
        url = f"{BASE_URL}/fixtures?league={resolved_league}&season={season}"
        try:
            payload = fetch_json_with_retry(
                url,
                headers={"x-apisports-key": self.api_key},
                use_cache=False,
                provider="football_api",
            )
        except Exception as exc:
            print(f"Football-API error for {competition_name}: {exc}")
            return []
        if not isinstance(payload, dict):
            return []
        response = payload.get("response") or []
        return self._normalize(response) if isinstance(response, list) else []

    def _normalize(self, items: list[dict]) -> list[NormalizedMatch]:
        matches, self.last_refused = [], set()
        for item in items:
            match = normalize_match(item)
            if match and _has_result_or_needs_none(match):
                matches.append(match)
            else:
                self.last_refused.add(_league_id(item))
        return matches

    def fetch_fixtures_by_date(self, match_date: str) -> tuple[list[NormalizedMatch], bool]:
        """One ``GET /fixtures?date=`` call.

        Returns ``(fixtures, failed)``. ``failed`` is true on HTTP 4xx or transport
        errors, and on a 200 whose body reports errors. An empty 200 is ``([], False)``.
        """
        self.last_refused = set()
        if not self.api_key:
            return [], False
        url = f"{BASE_URL}/fixtures?date={match_date}"
        try:
            payload = fetch_json_with_retry(
                url,
                headers={"x-apisports-key": self.api_key},
                use_cache=False,
                provider="football_api",
            )
        except Exception as exc:
            print(f"Football-API date error for {match_date}: {exc}")
            return [], True
        if not isinstance(payload, dict):
            return [], True
        # A refused request (plan, quota, key) is HTTP 200 with an errors body.
        if payload.get("errors"):
            print(f"Football-API refused date {match_date}: {redact_secrets(payload['errors'])}")
            return [], True
        response = payload.get("response") or []
        if not isinstance(response, list):
            return [], True
        return self._normalize(response), False

    def fetch_live_fixtures(self) -> tuple[list[NormalizedMatch], bool]:
        """One ``GET /fixtures?live=all`` call. No cache.

        Returns ``(fixtures, failed)``. A rate-limit placeholder and transport
        errors are failures. An empty 200 is ``([], False)``.
        """
        if not self.api_key:
            return [], True
        url = f"{BASE_URL}/fixtures?live=all"
        try:
            payload = fetch_json_with_retry(
                url,
                headers={"x-apisports-key": self.api_key},
                use_cache=False,
                provider="football_api",
            )
        except Exception as exc:
            print(f"Football-API live error: {exc}")
            return [], True
        if not isinstance(payload, dict) or "response" not in payload:
            return [], True
        response = payload.get("response") or []
        if not isinstance(response, list):
            return [], True
        return [match for item in response if (match := normalize_match(item))], False
