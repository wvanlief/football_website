import os
from dataclasses import replace
from typing import Dict, List, Optional, Set, Tuple
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session

from backend.utils import (
    CACHE_TTL_REFERENCE_LISTS,
    CACHE_TTL_SEASON_FIXTURES,
    fetch_json_with_retry,
)
from backend.services.ingestion import NameNormalizer, default_normalizer
from backend.services.ingestion.club_matching import infer_fixture_from_one_club, match_club
from backend.services.ingestion.fixture_identity import stamp_fixture
from backend.services.ingestion.normalized_match import (
    Club, League, NormalizedMatch, ROUND_ROBIN_STAGES, as_goals, ordinal, parse_utc, report_refused, unknown_words,
)
from backend.services.ingestion.team_resolver import TeamResolver
from backend.crud.mapping import get_team_by_external_id
from backend.database import Team, Fixture
from backend.services.lifecycle import record_match

PROVIDER_NAME = "football_data"

# Canonical env var first; remaining names are read fallbacks during cutover.
FOOTBALL_DATA_ORG_KEY_ENV_VARS = (
    "FOOTBALL_DATA_ORG_KEY",
    "FOOTBALL_DATA_API_KEY",
    "FOOTBALL_DATA_KEY",
)


def get_football_data_org_key() -> Optional[str]:
    """Return the Football-Data.org token, preferring ``FOOTBALL_DATA_ORG_KEY``."""
    for name in FOOTBALL_DATA_ORG_KEY_ENV_VARS:
        value = os.getenv(name)
        if value:
            return value
    return None

COMPETITION_CODE_MAP: Dict[str, str] = {
    "Premier League": "PL",
    "La Liga": "PD",
    "Serie A": "SA",
    "Bundesliga": "BL1",
    "Ligue 1": "FL1",
    "Eredivisie": "DED",
    "Primeira Liga": "PPL",
    "UEFA Champions League": "CL",
    "FIFA World Cup": "WC",
    "European Championship": "EC",
    "EFL Championship": "ELC",
    "Brasileirão Série A": "BSA",
}

# Every status of the v4 documentation, and HALF_TIME, which older payloads carry.
STATUS_MAP = {
    "SCHEDULED": "Scheduled",
    "TIMED": "Scheduled",
    "IN_PLAY": "Live",
    "PAUSED": "Live",
    "HALF_TIME": "Live",
    "EXTRA_TIME": "Live",
    "PENALTY_SHOOTOUT": "Live",
    "FINISHED": "Finished",
    "AWARDED": "Finished",
    "SUSPENDED": "Suspended",
    "POSTPONED": "Postponed",
    "CANCELLED": "Cancelled",
}

STAGE_MAP = {
    "REGULAR_SEASON": "Regular Season",
    "GROUP_STAGE": "Group Stage",
    "LEAGUE_STAGE": "League Phase",
    "LEAGUE_PHASE": "League Phase",
    "LEAGUE": "League Phase",
    "PRELIMINARY_ROUND": "Preliminary Round",
    "PRELIMINARY_SEMI_FINALS": "Preliminary Round",
    "PRELIMINARY_FINAL": "Preliminary Round",
    "QUALIFICATION": "Qualifying",
    **{f"QUALIFICATION_ROUND_{n}": f"{ordinal(n)} Qualifying Round" for n in (1, 2, 3)},
    # The last qualifying round. PLAYOFFS are the knockout play-offs after the league phase.
    "PLAYOFF_ROUND_1": "Qualifying",
    "PLAYOFF_ROUND_2": "Qualifying",
    "PLAYOFFS": "Play-offs",
    "PLAY_OFF_ROUND": "Play-offs",
    **{f"ROUND_{n}": f"{ordinal(n)} Round" for n in (1, 2, 3, 4)},
    "LAST_64": "Round of 64",
    "LAST_32": "Round of 32",
    "LAST_16": "Round of 16",
    "ROUND_OF_16": "Round of 16",
    "QUARTER_FINALS": "Quarter-final",
    "SEMI_FINALS": "Semi-final",
    "THIRD_PLACE": "3rd Place",
    "FINAL": "Final",
}


class FootballDataProvider:
    """
    Provider client for Football-Data.org (v4 API).
    Fetches teams, and matches as ``NormalizedMatch``.
    """
    def __init__(self, api_key: Optional[str] = None, team_resolver: Optional[TeamResolver] = None):
        self.api_key = api_key or get_football_data_org_key()
        self.normalizer = NameNormalizer()
        self.team_resolver = team_resolver or TeamResolver(self.normalizer)
        self.last_request_skipped = False

    def get_headers(self) -> Dict[str, str]:
        headers = {"User-Agent": "Mozilla/5.0"}
        if self.api_key:
            headers["X-Auth-Token"] = self.api_key
        return headers

    def call_api(
        self,
        endpoint: str,
        params: Optional[dict] = None,
        use_cache: bool = True,
        cache_ttl: float = CACHE_TTL_SEASON_FIXTURES,
    ) -> dict:
        query = ""
        if params:
            query = "?" + "&".join(f"{k}={v}" for k, v in params.items())
        url = f"https://api.football-data.org/v4/{endpoint}{query}"
        return fetch_json_with_retry(
            url,
            headers=self.get_headers(),
            use_cache=use_cache,
            cache_ttl=cache_ttl,
            provider="football_data_org",
            raise_on_rate_limit=True,
        )

    def get_competition_code(self, competition_name: str) -> Optional[str]:
        return COMPETITION_CODE_MAP.get(competition_name)

    def fetch_matches(self, date_from: str, date_to: str) -> List[NormalizedMatch]:
        """Fetch matches across covered competitions for a closed date range.

        Results and live-score sync must not use HTTP cache: scores change
        throughout the day.
        """
        try:
            res = self.call_api(
                "matches",
                {"dateFrom": date_from, "dateTo": date_to},
                use_cache=False,
            )
            if not isinstance(res, dict) or "matches" not in res:
                return []
            return normalize_matches(res["matches"])
        except Exception as e:
            print(f"Football-Data.org API error fetching matches {date_from}..{date_to}: {e}")
            return []

    def fetch_fixtures(
        self,
        competition_name: str,
        season: int,
        league_id: Optional[str] = None,
        *,
        use_cache: bool = True,
    ) -> List[NormalizedMatch]:
        """Every match of a season. ``league_id`` is unused: the plan's competitions have fixed codes."""
        self.last_request_skipped = False
        code = self.get_competition_code(competition_name)
        if not code:
            print(f"Football-Data.org: Competition '{competition_name}' not mapped to a code.")
            return []
        
        try:
            res = self.call_api(
                f"competitions/{code}/matches",
                {"season": season},
                use_cache=use_cache,
                cache_ttl=CACHE_TTL_SEASON_FIXTURES,
            )
            if not isinstance(res, dict) or "matches" not in res:
                return []
            return normalize_matches(res["matches"])
        except RuntimeError as e:
            self.last_request_skipped = True
            print(f"Football-Data.org API call skipped for {competition_name}: {e}")
            return []
        except Exception as e:
            print(f"Football-Data.org API error fetching fixtures for {competition_name}: {e}")
            return []

    def fetch_teams(self, competition_name: str, season: int) -> List[dict]:
        self.last_request_skipped = False
        code = self.get_competition_code(competition_name)
        if not code:
            return []
        try:
            res = self.call_api(
                f"competitions/{code}/teams",
                {"season": season},
                cache_ttl=CACHE_TTL_REFERENCE_LISTS,
            )
            if not isinstance(res, dict) or "teams" not in res:
                return []
            return res.get("teams", [])
        except RuntimeError as e:
            self.last_request_skipped = True
            print(f"Football-Data.org API call skipped for teams in {competition_name}: {e}")
            return []
        except Exception as e:
            print(f"Football-Data.org API error fetching teams for {competition_name}: {e}")
            return []

    def resolve_team(
        self,
        db: Session,
        raw_team_info: dict,
        team_type: str = "Club",
        default_elo: int = 1500,
        elo_source: Optional[str] = None,
        tournament_id: Optional[int] = None,
    ) -> Optional[Team]:
        """
        Resolves a raw Football-Data team dict through TeamResolver:
        mapping tables, NameNormalizer, then create. Stores crest URLs on logo_url.
        """
        club = _club(raw_team_info)
        return self.team_resolver.resolve(
            db,
            provider_name=PROVIDER_NAME,
            raw_name=club.name,
            external_id=club.external_id,
            team_type=team_type,
            default_elo=default_elo,
            country_code=club.country_code,
            logo_url=club.crest_url,
            elo_source=elo_source,
            alt_names=list(club.alternate_names),
            tournament_id=tournament_id,
        )


def match_status(raw_status: Optional[str]) -> str:
    """Map a Football-Data.org match status onto the domain status string."""
    return STATUS_MAP.get(raw_status or "SCHEDULED", "Scheduled")


def _pair(score: dict, key: str) -> Tuple[Optional[int], Optional[int]]:
    block = score.get(key) or {}
    return as_goals(block.get("home")), as_goals(block.get("away"))


def extract_match_scores(item: dict) -> Tuple[Optional[int], Optional[int]]:
    """Goals so far, or after full or extra time. A shootout is not part of them.

    ``fullTime`` counts the goals of a shootout too, so for such a match the
    score comes from the parts. ``halfTime`` says nothing about a final score.
    """
    score = item.get("score") or {}
    if score.get("duration") == "PENALTY_SHOOTOUT":
        regular, extra = _pair(score, "regularTime"), _pair(score, "extraTime")
        if None not in regular:
            return regular[0] + (extra[0] or 0), regular[1] + (extra[1] or 0)
        full, penalties = _pair(score, "fullTime"), _pair(score, "penalties")
        if None not in full + penalties:
            return full[0] - penalties[0], full[1] - penalties[1]
    keys = ["fullTime", "regularTime"]
    if match_status(item.get("status")) != "Finished":
        keys.append("halfTime")
    pairs = [_pair(score, key) for key in keys]
    complete = [pair for pair in pairs if None not in pair]
    partial = [pair for pair in pairs if pair != (None, None)]
    return (complete or partial or [(None, None)])[0]


def _club(raw: Optional[dict]) -> Club:
    raw = raw or {}
    name, short = raw.get("name") or None, raw.get("shortName") or None
    area = raw.get("area")
    country = area.get("name") if isinstance(area, dict) else None
    return Club(
        name=name or short,
        external_id=raw.get("id"),
        alternate_names=(short,) if name and short and short != name else (),
        country_code=default_normalizer.get_country_code(country) if country else None,
        crest_url=raw.get("crest") or None,
    )


def normalize_match(item: dict) -> Optional[NormalizedMatch]:
    match_id, kickoff = item.get("id"), parse_utc(item.get("utcDate"))
    if match_id is None or kickoff is None:
        report_refused(PROVIDER_NAME, match_id, f"no id or no valid date ({item.get('utcDate')!r})")
        return None
    raw_status, raw_stage = item.get("status"), item.get("stage")
    stage = STAGE_MAP.get(raw_stage)
    score = item.get("score") or {}
    home_score, away_score = extract_match_scores(item)
    home_penalties, away_penalties = _pair(score, "penalties")
    competition = item.get("competition") or {}
    return NormalizedMatch(
        api_id=f"fd_{match_id}",
        provider=PROVIDER_NAME,
        kickoff=kickoff,
        home=_club(item.get("homeTeam")),
        away=_club(item.get("awayTeam")),
        status=match_status(raw_status),
        stage=stage,
        matchday=as_goals(item.get("matchday")) if stage in ROUND_ROBIN_STAGES else None,
        home_score=home_score,
        away_score=away_score,
        home_penalties=home_penalties,
        away_penalties=away_penalties,
        extra_time=None not in _pair(score, "extraTime") or score.get("duration") == "EXTRA_TIME",
        league=League(competition.get("id"), competition.get("name") or "", competition.get("code")),
        unknown=unknown_words(
            status=None if raw_status in STATUS_MAP else raw_status,
            stage=None if stage else raw_stage,
        ),
    )


def normalize_matches(items: Optional[List[dict]]) -> List[NormalizedMatch]:
    return [match for item in items or [] if (match := normalize_match(item))]


def _match_team_for_sync(
    db: Session, club: Club, teams: List[Team], normalizer: NameNormalizer
) -> Tuple[Optional[Team], bool]:
    """Return ``(team, certain)`` from ``teams``.

    A stored mapping counts only when it points at one of ``teams``: it can
    point at a duplicate club row that has no fixtures in this tournament.
    """
    if club.external_id is not None:
        mapped = get_team_by_external_id(db, PROVIDER_NAME, str(club.external_id))
        if mapped and any(team.id == mapped.id for team in teams):
            return mapped, True
    return match_club([club.name, *club.alternate_names], teams, normalizer)


def _teams_in_tournament(db: Session, tournament_id: Optional[int]) -> List[Team]:
    """Clubs with a fixture in the tournament, or every team when it is unknown."""
    if tournament_id is None:
        return db.query(Team).all()
    pairs = db.query(Fixture.home_team_id, Fixture.away_team_id).filter(
        Fixture.tournament_id == tournament_id
    ).all()
    ids = {team_id for pair in pairs for team_id in pair if team_id is not None}
    return db.query(Team).filter(Team.id.in_(ids)).all()


def _incoming_competition_code(match: NormalizedMatch) -> Optional[str]:
    return match.league.code or COMPETITION_CODE_MAP.get(match.league.name)


def _fixture_competition_code(fixture: Fixture) -> Optional[str]:
    competition = fixture.tournament.competition if (fixture.tournament and fixture.tournament.competition) else None
    if not competition:
        return None
    return COMPETITION_CODE_MAP.get(competition.name)


def find_fixture_for_match(
    db: Session,
    match: NormalizedMatch,
    teams: List[Team],
    normalizer: NameNormalizer,
    tournament_id: Optional[int] = None,
) -> Optional[Fixture]:
    """Locate an existing fixture for a Football-Data.org match without creating rows.

    Match by provider id, then the only home/away row in that competition
    (stamp and kickoff may differ), then a ±12-hour window when several legs exist.
    When only one club is recognised, its fixture at that kickoff is used.
    """
    query = db.query(Fixture)
    if tournament_id is not None:
        query = query.filter(Fixture.tournament_id == tournament_id)

    fixture = query.filter(Fixture.api_id == match.api_id).first()
    if fixture:
        return fixture

    incoming_code = _incoming_competition_code(match)
    # Rows from before stamps had prefixes hold the bare id.
    for candidate in query.filter(Fixture.api_id == match.api_id.removeprefix("fd_")).all():
        expected_code = _fixture_competition_code(candidate)
        if tournament_id is not None:
            if incoming_code and expected_code and incoming_code != expected_code:
                continue
            return candidate
        if incoming_code and expected_code == incoming_code:
            return candidate

    home = _match_team_for_sync(db, match.home, teams, normalizer)
    away = _match_team_for_sync(db, match.away, teams, normalizer)
    home_team, away_team = home[0], away[0]
    match_dt = match.kickoff

    def _competition_ok(cand: Fixture) -> bool:
        expected_code = _fixture_competition_code(cand)
        if tournament_id is not None:
            if incoming_code and expected_code and incoming_code != expected_code:
                return False
            return True
        return incoming_code is not None and expected_code == incoming_code

    def _inferred() -> Optional[Fixture]:
        if tournament_id is None:
            return None
        found = infer_fixture_from_one_club(query.all(), home, away, match_dt)
        return found if found and _competition_ok(found) else None

    if not home_team or not away_team:
        return _inferred()

    candidates_q = query.filter(
        Fixture.home_team_id == home_team.id,
        Fixture.away_team_id == away_team.id,
    )
    pairing = [cand for cand in candidates_q.all() if _competition_ok(cand)]
    if not pairing:
        return _inferred()

    # One home/away row in this competition is that fixture, including when a
    # provider reissued the match id or another source already stamped the row.
    if len(pairing) == 1:
        return pairing[0]

    candidates = pairing
    if len(pairing) != 1:
        window_start = match_dt - timedelta(hours=12)
        window_end = match_dt + timedelta(hours=12)
        dated = []
        for cand in pairing:
            if not cand.date_utc:
                continue
            cand_dt = cand.date_utc
            if cand_dt.tzinfo is None:
                cand_dt = cand_dt.replace(tzinfo=timezone.utc)
            if window_start <= cand_dt <= window_end:
                dated.append(cand)
        candidates = dated

    for cand in candidates:
        expected_code = _fixture_competition_code(cand)
        if tournament_id is not None:
            if incoming_code and expected_code and incoming_code != expected_code:
                continue
            return cand
        if incoming_code is not None and expected_code == incoming_code:
            return cand
    return None


def apply_matches_to_existing_fixtures(
    db: Session,
    matches: List[NormalizedMatch],
    tournament_id: Optional[int] = None,
    only_fixture_ids: Optional[Set[int]] = None,
) -> Tuple[int, int]:
    """Write date, scores, and statuses from Football-Data.org matches onto existing fixtures.

    ``only_fixture_ids`` limits the write to those rows.
    Returns ``(non_finished_updates, finished_count)``. Never creates fixture rows.
    """
    if not matches:
        return 0, 0

    normalizer = NameNormalizer()
    teams = _teams_in_tournament(db, tournament_id)
    updated = 0
    finished = 0

    for match in matches:
        fixture = find_fixture_for_match(db, match, teams, normalizer, tournament_id=tournament_id)
        if not fixture:
            continue
        if only_fixture_ids is not None and fixture.id not in only_fixture_ids:
            continue

        stamp_fixture(fixture, match.api_id)
        if match.status == "Finished":
            # The live poll may already hold a score this report leaves out.
            match = replace(
                match,
                home_score=match.home_score if match.home_score is not None else fixture.home_score,
                away_score=match.away_score if match.away_score is not None else fixture.away_score,
            )
        outcome = record_match(fixture, match, db)
        if outcome == "finished":
            finished += 1
        elif outcome == "updated":
            updated += 1

    return updated, finished
