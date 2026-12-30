"""TheSportsDB v1 provider — tertiary fixture fallback (ADR-0002)."""
from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlencode

from backend.utils import (
    CACHE_TTL_REFERENCE_LISTS,
    CACHE_TTL_SEASON_FIXTURES,
    fetch_json_with_retry,
)
from backend.services.ingestion.normalized_match import (
    Club, League, NormalizedMatch, as_goals, ordinal, parse_utc, report_refused, round_of, unknown_words,
)

PROVIDER_NAME = "thesportsdb"
BASE_URL = "https://www.thesportsdb.com/api/v1/json"
FREE_API_KEY = "123"

# UEFA cups not on the Football-Data.org free plan. League ids must be resolved via
# search, and the engine stores them on ExternalCompetitionMapping — never folklore constants.
SEARCH_RESOLVED_COMPETITIONS: Set[str] = {
    "UEFA Europa League",
    "UEFA Conference League",
}

UEFA_LEAGUE_PHASE_COMPETITIONS: Set[str] = {
    "UEFA Champions League",
    "UEFA Europa League",
    "UEFA Conference League",
}

GROUP_STAGE_COMPETITIONS: Set[str] = {
    "FIFA World Cup",
    "European Championship",
    "UEFA Nations League",
    "Copa Libertadores",
    "Copa Sudamericana",
}

CUP_COMPETITIONS: Set[str] = {
    "FA Cup",
    "EFL Cup",
    "Copa del Rey",
    "Coupe de France",
    "Coppa Italia",
    "DFB Pokal",
    "KNVB Beker",
    "Taça de Portugal",
    "Copa Argentina",
    "Copa do Brasil",
    "CONCACAF Champions Cup",
}

LEAGUE_SEARCH_ALIASES: Dict[str, Set[str]] = {
    "UEFA Europa League": {
        "uefaeuropa league",
        "uefaeuropaleague",
        "europaleague",
        "uefaeuropa",
    },
    "UEFA Conference League": {
        "uefaconferenceleague",
        "uefaeuropaconferenceleague",
        "europaconferenceleague",
        "conferenceleague",
        "uefaeuropa conferenceleague",
    },
}

# Canonical competition names → TheSportsDB idLeague for domestic coverage.
# Do not add Europa / Conference folklore ids here.
LEAGUE_ID_MAP: Dict[str, str] = {
    "Premier League": "4328",
    "EFL Championship": "4329",
    "Scottish Premiership": "4330",
    "Bundesliga": "4331",
    "Serie A": "4332",
    "Ligue 1": "4334",
    "La Liga": "4335",
    "Eredivisie": "4337",
    "Belgian Pro League": "4338",
    "Süper Lig": "4339",
    "Primeira Liga": "4344",
    "Major League Soccer": "4346",
    "Brasileirão Série A": "4351",
    "FIFA World Cup": "4429",
    "UEFA Champions League": "4480",
    "FA Cup": "4482",
    "Copa del Rey": "4483",
    "Coupe de France": "4484",
    "DFB Pokal": "4485",
    "UEFA Nations League": "4490",
    "Copa Argentina": "4500",
    "Copa Libertadores": "4501",
    "European Championship": "4502",
    "Coppa Italia": "4506",
    "Taça de Portugal": "4510",
    "EFL Cup": "4570",
    "Liga Profesional Argentina": "4406",
    "CONCACAF Champions Cup": "4721",
    "Copa Sudamericana": "4724",
    "Copa do Brasil": "4725",
    "KNVB Beker": "4902",
}

CALENDAR_YEAR_COMPETITIONS: Set[str] = {
    "Major League Soccer",
    "Brasileirão Série A",
    "Copa do Brasil",
    "Liga Profesional Argentina",
    "Copa Argentina",
    "Copa Libertadores",
    "Copa Sudamericana",
    "CONCACAF Champions Cup",
    "FIFA World Cup",
}

STATUS_MAP = {
    "FT": "Finished",
    "AET": "Finished",
    "PEN": "Finished",
    "Match Finished": "Finished",
    "AWD": "Finished",
    "WO": "Finished",
    "Awarded": "Finished",
    "1H": "Live",
    "2H": "Live",
    "HT": "Live",
    "ET": "Live",
    "BT": "Live",
    "P": "Live",
    "INT": "Live",
    "LIVE": "Live",
    "Not Started": "Scheduled",
    "NS": "Scheduled",
    "TBD": "Scheduled",
    "Postponed": "Postponed",
    "PST": "Postponed",
    "Match Postponed": "Postponed",
    "Cancelled": "Cancelled",
    "Canceled": "Cancelled",
    "CANC": "Cancelled",
    "Match Cancelled": "Cancelled",
    # Started, but neither finished nor annulled yet.
    "Abandoned": "Suspended",
    "ABD": "Suspended",
    "Match Abandoned": "Suspended",
    "Suspended": "Suspended",
    "SUSP": "Suspended",
    "Match Suspended": "Suspended",
}

# Codes that ``intRound`` uses instead of a round number.
KNOCKOUT_ROUND_CODES = {
    125: "Quarter-final",
    150: "Semi-final",
    160: "Play-offs",
    170: "Play-offs",
    180: "Play-offs",
    200: "Final",
}
QUALIFYING_ROUND_CODE = 400


def parse_event_status(raw_status: Optional[str], postponed: Optional[str] = None) -> str:
    """Map a TheSportsDB event status onto the domain status string."""
    status = STATUS_MAP.get(raw_status or "", "Scheduled")
    # The flag stays on when the match is played later.
    if status == "Scheduled" and str(postponed or "").strip().lower() == "yes":
        return "Postponed"
    return status


def read_event_round(competition_name: str, raw_round) -> Tuple[Optional[str], Optional[int]]:
    """(stage, matchday) of ``intRound``: a matchday, a cup round or a knockout code."""
    number = as_goals(raw_round)
    if not number:
        return None, None
    if number >= QUALIFYING_ROUND_CODE:
        return "Qualifying", None
    if number in KNOCKOUT_ROUND_CODES:
        return KNOCKOUT_ROUND_CODES[number], None
    if competition_name in UEFA_LEAGUE_PHASE_COMPETITIONS:
        if number <= 8:
            return "League Phase", number
        if number == 32:
            return "Play-offs", None  # Before the round of 16.
    elif competition_name in GROUP_STAGE_COMPETITIONS:
        if number <= 6:
            return "Group Stage", number
    elif competition_name in CUP_COMPETITIONS:
        if number <= 9:
            return f"{ordinal(number)} Round", None
    elif number <= 50:
        return "Regular Season", number
    if number in (16, 32, 64, 128):
        return round_of(number), None
    return None, None


def _kickoff(item: dict) -> Tuple[Optional[datetime], bool]:
    """The UTC kickoff, and whether its time is known. Noon stands for a missing time."""
    exact = parse_utc(item.get("strTimestamp"))
    if exact is None and item.get("dateEvent") and item.get("strTime"):
        exact = parse_utc(f"{item['dateEvent']}T{item['strTime']}")
    if exact is not None:
        return exact, True
    return parse_utc(f"{item['dateEvent']}T12:00" if item.get("dateEvent") else None), False


def normalize_match(item: dict, competition_name: str) -> Optional[NormalizedMatch]:
    event_id = item.get("idEvent")
    kickoff, time_known = _kickoff(item)
    home, away = item.get("strHomeTeam"), item.get("strAwayTeam")
    if event_id is None or kickoff is None or not home or not away:
        report_refused(PROVIDER_NAME, event_id, f"no id, club or valid date ({item.get('dateEvent')!r})")
        return None
    raw_status, raw_round = item.get("strStatus"), item.get("intRound")
    stage, matchday = read_event_round(competition_name, raw_round)
    return NormalizedMatch(
        api_id=f"tsdb_{event_id}",
        provider=PROVIDER_NAME,
        kickoff=kickoff,
        home=Club(home, item.get("idHomeTeam"), crest_url=item.get("strHomeTeamBadge")),
        away=Club(away, item.get("idAwayTeam"), crest_url=item.get("strAwayTeamBadge")),
        status=parse_event_status(raw_status, item.get("strPostponed")),
        stage=stage,
        matchday=matchday,
        home_score=as_goals(item.get("intHomeScore")),
        away_score=as_goals(item.get("intAwayScore")),
        extra_time=raw_status == "AET",
        time_known=time_known,
        league=League(item.get("idLeague"), item.get("strLeague") or ""),
        unknown=unknown_words(
            status=None if raw_status in STATUS_MAP else raw_status,
            round=None if stage or not as_goals(raw_round) else f"{raw_round} of {competition_name}",
        ),
    )


def season_string(competition_name: str, season: int) -> str:
    """TheSportsDB season query: calendar year or split `YYYY-YYYY+1`."""
    if competition_name in CALENDAR_YEAR_COMPETITIONS:
        return str(season)
    return f"{season}-{season + 1}"


def _alnum_name(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _candidate_names(item: dict) -> Iterable[str]:
    yield item.get("strLeague") or ""
    alternate = item.get("strLeagueAlternate") or ""
    for part in str(alternate).split(","):
        yield part.strip()


def _is_soccer_league(item: dict) -> bool:
    sport = str(item.get("strSport") or "").strip().lower()
    return sport in {"", "soccer", "football"}


def league_match_kind(competition_name: str, item: dict) -> Optional[str]:
    """'exact' or 'alias' when a soccer league row is the requested competition."""
    if not isinstance(item, dict) or not _is_soccer_league(item):
        return None
    wanted = _alnum_name(competition_name)
    if not wanted:
        return None
    aliases = {
        _alnum_name(alias)
        for alias in LEAGUE_SEARCH_ALIASES.get(competition_name, set())
    }
    aliases.discard("")
    aliases.discard(wanted)
    names = [_alnum_name(name) for name in _candidate_names(item)]
    if wanted in names:
        return "exact"
    if any(name in aliases for name in names if name):
        return "alias"
    return None


def match_league_record(competition_name: str, item: dict) -> bool:
    """True when a TheSportsDB league row is the requested competition."""
    return league_match_kind(competition_name, item) is not None


class TheSportsDBProvider:
    """
    Provider client for TheSportsDB (v1 JSON API).
    Fetches season events as ``NormalizedMatch``.
    """

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("THESPORTSDB_API_KEY") or FREE_API_KEY
        # The league id the last fetch had to look up itself. The engine stores it for the next one.
        self.found_league_id: Optional[str] = None

    def get_league_id(self, competition_name: str) -> Optional[str]:
        if competition_name in SEARCH_RESOLVED_COMPETITIONS:
            return None
        return LEAGUE_ID_MAP.get(competition_name)

    def call_api(
        self,
        endpoint: str,
        params: Optional[dict] = None,
        cache_ttl: float = CACHE_TTL_SEASON_FIXTURES,
    ) -> dict:
        # The v1 API puts the key in the URL path. backend.utils masks it in
        # log lines and keeps URLs out of cache files.
        query = f"?{urlencode(params)}" if params else ""
        url = f"{BASE_URL}/{self.api_key}/{endpoint}{query}"
        return fetch_json_with_retry(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            provider=PROVIDER_NAME,
            cache_ttl=cache_ttl,
        )

    def search_league_id(self, competition_name: str) -> Optional[str]:
        """Resolve idLeague from TheSportsDB search endpoints. No folklore fallback."""
        queries = [
            ("search_all_leagues.php", {"c": "Europe", "s": "Soccer"}),
            ("all_leagues.php", None),
        ]
        try:
            alias_id: Optional[str] = None
            for endpoint, params in queries:
                res = self.call_api(endpoint, params, cache_ttl=CACHE_TTL_REFERENCE_LISTS)
                if not isinstance(res, dict):
                    continue
                rows = res.get("countries") or res.get("leagues") or []
                if not isinstance(rows, list):
                    continue
                for item in rows:
                    kind = league_match_kind(competition_name, item)
                    league_id = item.get("idLeague") if isinstance(item, dict) else None
                    if not kind or not league_id:
                        continue
                    if kind == "exact":
                        return str(league_id)
                    if alias_id is None:
                        alias_id = str(league_id)
            return alias_id
        except Exception as exc:
            print(f"TheSportsDB API error searching leagues for {competition_name}: {exc}")
            return None

    def resolve_league_id(self, competition_name: str) -> Optional[str]:
        """Our own list, or a search for the euro cups: no folklore ids for those."""
        if competition_name in SEARCH_RESOLVED_COMPETITIONS:
            return self.search_league_id(competition_name)
        return LEAGUE_ID_MAP.get(competition_name)

    def fetch_fixtures(
        self, competition_name: str, season: int, league_id: Optional[str] = None
    ) -> List[NormalizedMatch]:
        """Every match of a season. ``league_id`` is the stored one, if any."""
        self.found_league_id = None
        if not league_id:
            league_id = self.found_league_id = self.resolve_league_id(competition_name)
        if not league_id:
            print(f"TheSportsDB: could not resolve league id for '{competition_name}'.")
            return []

        season_s = season_string(competition_name, season)
        try:
            res = self.call_api(
                "eventsseason.php",
                {"id": league_id, "s": season_s},
                cache_ttl=CACHE_TTL_SEASON_FIXTURES,
            )
            if not isinstance(res, dict):
                return []
            events = res.get("events") or []
            if not isinstance(events, list):
                return []
            return [
                match for item in events
                if str(item.get("idLeague") or "") == str(league_id)
                and (match := normalize_match(item, competition_name))
            ]
        except Exception as exc:
            print(f"TheSportsDB API error fetching fixtures for {competition_name}: {exc}")
            return []

    def fetch_teams(self, competition_name: str, season: int, league_id: Optional[str] = None) -> List[dict]:
        league_id = league_id or self.resolve_league_id(competition_name)
        if not league_id:
            return []
        try:
            res = self.call_api(
                "lookup_all_teams.php",
                {"id": league_id},
                cache_ttl=CACHE_TTL_REFERENCE_LISTS,
            )
            if not isinstance(res, dict):
                return []
            return res.get("teams") or []
        except Exception as exc:
            print(f"TheSportsDB API error fetching teams for {competition_name}: {exc}")
            return []
