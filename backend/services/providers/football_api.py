"""API-Football v3 fixture overlay. Not Football-Data.org.

One fixtures call per league. Squad endpoints and badge CDN hosts are out of scope.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from backend.utils import fetch_json_with_retry, redact_secrets
from backend.services.ingestion.team_resolver import TeamResolver, skip_ambiguous_clubs

PROVIDER_NAME = "football_api"
BASE_URL = "https://v3.football.api-sports.io"

# Catalog ids that are not on the Football-Data.org free plan.
LEAGUE_ID_BY_NAME = {
    "UEFA Europa League": 3,
    "UEFA Conference League": 848,
}

STATUS_MAP = {
    "NS": "Scheduled",
    "TBD": "Scheduled",
    "PST": "Postponed",
    "CANC": "Postponed",
    "ABD": "Postponed",
    "AWD": "Postponed",
    "WO": "Postponed",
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


def _as_score(value) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def live_score_fields(item: dict) -> Optional[dict]:
    """Names, kickoff, status, and scores. Does not create teams or fixtures."""
    if not isinstance(item, dict):
        return None
    fixture = item.get("fixture") or {}
    teams = item.get("teams") or {}
    home_name = (teams.get("home") or {}).get("name") or ""
    away_name = (teams.get("away") or {}).get("name") or ""
    if not home_name or not away_name:
        return None
    short = ((fixture.get("status") or {}).get("short") or "NS").upper()
    status = STATUS_MAP.get(short, "Scheduled")
    goals = item.get("goals") or {}
    home_score = _as_score(goals.get("home"))
    away_score = _as_score(goals.get("away"))
    if status == "Finished" and (home_score is None or away_score is None):
        status = "Live"
    league = item.get("league") or {}
    return {
        "match_id": fixture.get("id"),
        "date_utc": _parse_date(fixture.get("date")),
        "home_name": home_name,
        "away_name": away_name,
        "status": status,
        "home_score": home_score,
        "away_score": away_score,
        "league_id": league.get("id"),
        "league_name": league.get("name") or "",
    }


def get_football_api_key() -> Optional[str]:
    value = os.getenv("FOOTBALLAPI_API_KEY")
    return value or None


def _parse_date(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _stage_and_matchday(round_name: Optional[str]) -> tuple[str, Optional[int]]:
    text = (round_name or "").strip()
    lower = text.lower()
    matchday = None
    numbered = re.search(r"(\d+)\s*$", text)
    if numbered:
        matchday = int(numbered.group(1))
    if "league stage" in lower or "league phase" in lower:
        return "League Phase", matchday
    if "qualif" in lower:
        return "Qualifying", None
    if "group" in lower:
        return "Group Stage", matchday
    return "Regular Season", matchday


class FootballApiProvider:
    """Fetch a season fixture list from API-Football and normalize it for upsert."""

    def __init__(self, api_key: Optional[str] = None, team_resolver: Optional[TeamResolver] = None):
        self.api_key = api_key if api_key is not None else get_football_api_key()
        self.team_resolver = team_resolver or TeamResolver()
        self.last_request_skipped = False

    def fetch_fixtures(
        self,
        competition_name: str,
        season: int,
        league_id: Optional[int] = None,
    ) -> list[dict]:
        resolved_league = league_id or LEAGUE_ID_BY_NAME.get(competition_name)
        if not resolved_league or not self.api_key:
            return []
        self.last_request_skipped = False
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
        return response if isinstance(response, list) else []

    def fetch_fixtures_by_date(self, match_date: str) -> tuple[list[dict], bool]:
        """One ``GET /fixtures?date=`` call.

        Returns ``(fixtures, failed)``. ``failed`` is true on HTTP 4xx or transport
        errors, and on a 200 whose body reports errors. An empty 200 is ``([], False)``.
        """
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
        return response, False

    def fetch_live_fixtures(self) -> tuple[list[dict], bool]:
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
        return response, False

    @staticmethod
    def is_valid_fixture_payload(item: dict) -> bool:
        """Check normalization requirements without mutating teams or mappings."""
        if not isinstance(item, dict):
            return False
        fixture = item.get("fixture") or {}
        fixture_id = fixture.get("id")
        date_utc = _parse_date(fixture.get("date"))
        teams = item.get("teams") or {}
        home = teams.get("home") or {}
        away = teams.get("away") or {}
        home_name = home.get("name") or ""
        away_name = away.get("name") or ""
        if fixture_id is None or not date_utc or not home_name or not away_name:
            return False

        short = ((fixture.get("status") or {}).get("short") or "NS").upper()
        goals = item.get("goals") or {}
        return STATUS_MAP.get(short, "Scheduled") != "Finished" or (
            goals.get("home") is not None and goals.get("away") is not None
        )

    @skip_ambiguous_clubs
    def normalize_fixture_payload(
        self,
        db: Session,
        item: dict,
        tournament_id: int,
        competition_type: str = "Cup",
    ) -> Optional[dict]:
        if not self.is_valid_fixture_payload(item):
            return None
        fixture = item.get("fixture") or {}
        fixture_id = fixture.get("id")
        date_utc = _parse_date(fixture.get("date"))
        teams = item.get("teams") or {}
        home = teams.get("home") or {}
        away = teams.get("away") or {}
        home_name = home.get("name") or ""
        away_name = away.get("name") or ""

        team_type = "National" if competition_type == "International" else "Club"
        home_team = self.team_resolver.resolve(
            db,
            provider_name=PROVIDER_NAME,
            raw_name=home_name,
            external_id=home.get("id"),
            team_type=team_type,
            tournament_id=tournament_id,
        )
        away_team = self.team_resolver.resolve(
            db,
            provider_name=PROVIDER_NAME,
            raw_name=away_name,
            external_id=away.get("id"),
            team_type=team_type,
            tournament_id=tournament_id,
        )

        league = item.get("league") or {}
        stage, matchday = _stage_and_matchday(league.get("round"))
        short = ((fixture.get("status") or {}).get("short") or "NS").upper()
        status = STATUS_MAP.get(short, "Scheduled")
        goals = item.get("goals") or {}
        home_score = goals.get("home")
        away_score = goals.get("away")

        return {
            "api_id": f"fa_{fixture_id}",
            "provider": PROVIDER_NAME,
            "provider_name": PROVIDER_NAME,
            "tournament_id": tournament_id,
            "home_team": home_team,
            "away_team": away_team,
            "home_team_name": home_name,
            "away_team_name": away_name,
            "date_utc": date_utc,
            "stage": stage,
            "matchday_number": matchday,
            "status": status,
            "home_score": home_score,
            "away_score": away_score,
        }
