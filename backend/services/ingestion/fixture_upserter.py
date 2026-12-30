from datetime import datetime, timedelta, timezone
from typing import Dict, List, NamedTuple, Optional, Tuple, Any
from sqlalchemy import exists
from sqlalchemy.orm import Session

from backend.database import Fixture, FixtureOdds, Team, Tournament, TournamentTeam, Competition
from backend.services.ingestion.fixture_identity import find_existing_fixture, stamp_fixture
from backend.services.ingestion.normalized_match import (
    ROUND_ROBIN_STAGES, NormalizedMatch, default_stage,
)
from backend.services.ingestion.season import is_outside_season
from backend.services.ingestion.team_resolver import AmbiguousClub, TeamResolver
from backend.services.knockout import number_legs
from backend.services.odds import add_model_odds
from backend.services.lifecycle import is_settled, record_match


class UpsertResult:
    def __init__(
        self,
        created: int = 0,
        updated: int = 0,
        odds_added: int = 0,
        status: str = "success",
        message: str = "",
        unsettled: Optional[List[int]] = None,
        refused: int = 0,
        settled: Optional[List[int]] = None,
    ):
        self.created = created
        self.updated = updated
        self.odds_added = odds_added
        # Ids of fixtures reported Finished without both scores; left unsettled.
        self.unsettled = unsettled or []
        # Payloads that kick off outside the tournament's season; not stored.
        self.refused = refused
        # Ids of fixtures whose result is new in this batch.
        self.settled = settled or []
        self.status = status
        self.message = message

    def to_dict(self) -> dict:
        return {
            "created": self.created,
            "updated": self.updated,
            "odds_added": self.odds_added,
        }


class _Resolved(NamedTuple):
    match: NormalizedMatch
    home: Optional[Team]
    away: Optional[Team]


class FixtureUpserter:
    """
    The one place where a provider's ``NormalizedMatch`` reaches the database.
    Strictly additive: creates or updates Fixture records without performing any DELETE operations.

    Features:
    - Resolves both clubs of a match once. A match with an ambiguous club is skipped and
      logged; no id is linked and no club or fixture is created for it.
    - Matches existing fixtures by api_id, then a unique home/away pairing (a lone league-phase or
      group row never takes a knockout rematch), then ±12 hours, then stage.
    - Keeps the stamp of a higher-priority provider; the other fields are still updated.
    - Registers TournamentTeam associations when home/away teams are resolved.
    - Adds model FixtureOdds once both teams are known, at most one per UTC date.
    - Writes kickoff, state and score through record_match(), which settles a Finished
      match. A Finished match without both scores is not settled; its fixture id is reported.
    - Numbers the legs of home-and-away ties, also when one leg was stored by an earlier batch.
    - Refuses and logs a batch's fixtures that kick off outside the tournament's season.
    """
    def __init__(self, team_resolver: Optional[TeamResolver] = None):
        self.team_resolver = team_resolver or TeamResolver()
        self.unsettled: List[int] = []
        self.settled: List[int] = []

    def upsert_fixture(
        self,
        db: Session,
        tournament: Tournament,
        match: NormalizedMatch,
        competition: Optional[Competition] = None,
    ) -> Tuple[Optional[Fixture], bool]:
        """
        Upserts a single match into the given tournament.
        Returns tuple of (Fixture, is_created: bool), or (None, False) when a club is ambiguous.
        """
        comp = competition or (tournament.competition if tournament else None)
        resolved = self._resolve_clubs(db, tournament, match, comp)
        if resolved is None:
            return None, False
        return self._write(db, tournament, resolved, comp)

    def _resolve_clubs(
        self, db: Session, tournament: Tournament, match: NormalizedMatch, comp: Optional[Competition]
    ) -> Optional[_Resolved]:
        try:
            home, away = self.team_resolver.resolve_clubs(
                db,
                match.provider,
                (match.home, match.away),
                team_type="National" if (comp and comp.type == "International") else "Club",
                tournament_id=tournament.id if tournament else None,
            )
        except AmbiguousClub as refusal:
            print(f"Team matching: match skipped, {refusal}")
            return None
        return _Resolved(match, home, away)

    def _write(
        self,
        db: Session,
        tournament: Tournament,
        resolved: _Resolved,
        comp: Optional[Competition],
        refused: Optional[Dict[str, int]] = None,
        create: bool = True,
    ) -> Tuple[Optional[Fixture], bool]:
        """Store one match. A stamp that a higher-priority provider's stamp keeps out
        is added to ``refused``. With ``create=False`` a match that fits no row is
        left alone and the fixture is None.
        """
        match, home_team, away_team = resolved
        fixture = self._find_existing_fixture(
            db, tournament, match.api_id, home_team, away_team, match.kickoff, match.stage, refused
        )

        if not fixture and not create:
            return None, False

        # Register TournamentTeam relationships
        added_teams = set()
        for t in (home_team, away_team):
            if t and tournament and t.id not in added_teams:
                added_teams.add(t.id)
                tt = db.query(TournamentTeam).filter(
                    TournamentTeam.tournament_id == tournament.id,
                    TournamentTeam.team_id == t.id
                ).first()
                if not tt:
                    db.add(TournamentTeam(tournament_id=tournament.id, team_id=t.id))

        is_created = fixture is None
        trusted = True
        if is_created:
            fixture = Fixture(
                tournament_id=tournament.id if tournament else None,
                home_team_id=home_team.id if home_team else None,
                away_team_id=away_team.id if away_team else None,
                home_team_placeholder=None if home_team else match.home.name,
                away_team_placeholder=None if away_team else match.away.name,
                api_id=match.api_id,
                date_utc=match.kickoff,
                stage=match.stage or default_stage(comp),
                matchday_number=match.matchday,
                status="Scheduled",
                leg_number=match.leg_number or 1,
            )
            db.add(fixture)
            db.flush()
        else:
            # Never overwrite an existing home or away team; placeholders may still be filled.
            if home_team and fixture.home_team_id is None:
                fixture.home_team_id = home_team.id
                fixture.home_team_placeholder = None
                db.expire(fixture, ["home_team"])
            if away_team and fixture.away_team_id is None:
                fixture.away_team_id = away_team.id
                fixture.away_team_placeholder = None
                db.expire(fixture, ["away_team"])

            _write_stage(fixture, match, comp)
            if match.leg_number:
                fixture.leg_number = match.leg_number
            trusted = stamp_fixture(fixture, match.api_id)
            if not trusted and refused is not None:
                refused[match.api_id] = fixture.id

        # Settling scores the fixture, so its odds come first.
        self._ensure_fixture_odds(db, fixture)

        is_new_result = not is_settled(fixture, match.home_score, match.away_score)
        outcome = record_match(fixture, match, db, trusted=trusted)
        db.flush()  # Sessions do not autoflush, and later matches look rows up by kickoff.
        if match.status == "Finished":
            if outcome != "finished":
                self.unsettled.append(fixture.id)
            elif is_new_result:
                self.settled.append(fixture.id)

        return fixture, is_created

    def _find_existing_fixture(
        self,
        db: Session,
        tournament: Optional[Tournament],
        api_id: Optional[str],
        home_team: Optional[Any],
        away_team: Optional[Any],
        date_utc: datetime,
        stage: Optional[str],
        refused: Optional[Dict[str, int]] = None,
    ) -> Optional[Fixture]:
        """Match by provider id, then a unique home/away row (no rematch possible), then kickoff window, then stage."""
        return find_existing_fixture(
            db, tournament, api_id, home_team, away_team, date_utc, stage, refused
        )

    def _ensure_fixture_odds(self, db: Session, fixture: Fixture) -> bool:
        """
        Adds model odds for a fixture if no odds entry exists for the current UTC date (date deduplication).
        Returns True if new odds row was added.
        """
        # recorded_at holds naive UTC, so the bounds are naive too.
        now_time = datetime.now(timezone.utc).replace(tzinfo=None)
        today = now_time.replace(hour=0, minute=0, second=0, microsecond=0)
        recorded_today = db.query(exists().where(
            FixtureOdds.fixture_id == fixture.id,
            FixtureOdds.recorded_at >= today,
            FixtureOdds.recorded_at < today + timedelta(days=1),
        )).scalar()
        if recorded_today:
            return False

        return add_model_odds(db, fixture, now_time)

    def upsert_fixtures(
        self,
        db: Session,
        tournament: Tournament,
        matches: List[NormalizedMatch],
        competition: Optional[Competition] = None,
        need_both_clubs: bool = False,
    ) -> UpsertResult:
        """
        Batch upserts multiple matches. Returns UpsertResult summary.
        With ``need_both_clubs`` a match whose clubs are not drawn yet is left out.
        """
        created_count = 0
        updated_count = 0
        self.unsettled = []
        self.settled = []
        refused: Dict[str, int] = {}
        comp = competition or (tournament.competition if tournament else None)

        matches, refused_count = self._refuse_other_seasons(tournament, matches, comp)
        resolved = [
            row for match in matches
            if (row := self._resolve_clubs(db, tournament, match, comp))
            and (not need_both_clubs or (row.home and row.away))
        ]

        # Rows are created last. Clubs that meet twice in one stage leave two
        # candidates, and a meeting moved to another day is only recognised once
        # the other one is taken.
        unmatched = []
        for row in resolved:
            fixture, _ = self._write(db, tournament, row, comp, refused, create=False)
            if fixture is None:
                unmatched.append(row)
            else:
                updated_count += 1

        for row in unmatched:
            _, is_created = self._write(db, tournament, row, comp, refused)
            if is_created:
                created_count += 1
            else:
                updated_count += 1

        db.flush()
        # A league has no ties, even when its play-offs repeat a pairing.
        if resolved and tournament and default_stage(comp) != "Regular Season":
            number_legs(db, tournament.id)
            db.flush()
        return UpsertResult(
            created=created_count,
            updated=updated_count,
            unsettled=list(self.unsettled),
            refused=refused_count,
            settled=list(self.settled),
        )

    def _refuse_other_seasons(
        self,
        tournament: Optional[Tournament],
        matches: List[NormalizedMatch],
        comp: Optional[Competition],
    ) -> Tuple[List[NormalizedMatch], int]:
        """Drop and log matches outside the season. Returns (kept, number refused)."""
        if not tournament:
            return matches, 0
        kept = []
        for match in matches:
            if not is_outside_season(tournament.season_name, match.kickoff):
                kept.append(match)
                continue
            print(
                f"Ingestion: refused {match.api_id} {match.home.name or '?'} v {match.away.name or '?'} "
                f"on {match.kickoff:%Y-%m-%d}: "
                f"outside the {comp.name if comp else '?'} {tournament.season_name} season."
            )
        return kept, len(matches) - len(kept)


def _write_stage(fixture: Fixture, match: NormalizedMatch, comp: Optional[Competition]) -> None:
    if match.stage is None:
        # The label that every cup match used to get.
        if fixture.stage == "Regular Season" and default_stage(comp) == "Knockout Round":
            fixture.stage, fixture.matchday_number = "Knockout Round", None
        return
    if match.stage == "Qualifying" and (fixture.stage or "").endswith("Qualifying Round"):
        return  # Another provider named the round.
    fixture.stage = match.stage
    if match.stage not in ROUND_ROBIN_STAGES:
        fixture.matchday_number = None
    elif match.matchday is not None:
        fixture.matchday_number = match.matchday
