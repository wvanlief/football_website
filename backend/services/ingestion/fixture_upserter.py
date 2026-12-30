from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple, Any
from sqlalchemy import exists
from sqlalchemy.orm import Session

from backend.database import Fixture, FixtureOdds, Tournament, TournamentTeam, Competition
from backend.services.ingestion.fixture_identity import find_existing_fixture, stamp_fixture
from backend.services.ingestion.team_resolver import TeamResolver
from backend.services.odds import add_model_odds
from backend.services.lifecycle import finish_fixture, is_settled


class UpsertResult:
    def __init__(
        self,
        created: int = 0,
        updated: int = 0,
        odds_added: int = 0,
        status: str = "success",
        message: str = "",
        unsettled: Optional[List[int]] = None,
        settled: Optional[List[int]] = None,
    ):
        self.created = created
        self.updated = updated
        self.odds_added = odds_added
        # Ids of fixtures reported Finished without both scores; left unsettled.
        self.unsettled = unsettled or []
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


class FixtureUpserter:
    """
    Unified fixture upserting engine.
    Strictly additive: creates or updates Fixture records without performing any DELETE operations.

    Features:
    - Matches existing fixtures by api_id, then a unique home/away pairing (a lone league-phase or
      group row never takes a knockout rematch), then ±12 hours.
    - Registers TournamentTeam associations when home/away teams are resolved.
    - Adds model FixtureOdds once both teams are known, at most one per UTC date.
    - Settles finished fixtures through finish_fixture(). Settling is idempotent,
      so a Finished payload is settled on every upsert. A Finished payload
      without both scores is not settled; its fixture id is reported.
    """
    def __init__(self, team_resolver: Optional[TeamResolver] = None):
        self.team_resolver = team_resolver or TeamResolver()
        self.unsettled: List[int] = []
        self.settled: List[int] = []

    def upsert_fixture(
        self,
        db: Session,
        tournament: Tournament,
        fixture_payload: Dict[str, Any],
        competition: Optional[Competition] = None
    ) -> Tuple[Fixture, bool]:
        """
        Upserts a single fixture payload into the given tournament.
        Returns tuple of (Fixture, is_created: bool).
        """
        comp = competition or (tournament.competition if tournament else None)
        provider_name = fixture_payload.get("provider_name", "football_data")
        
        # 1. Resolve Home & Away teams if raw data provided
        home_team = fixture_payload.get("home_team")
        if not home_team and fixture_payload.get("home_team_name"):
            home_team = self.team_resolver.resolve(
                db,
                provider_name=provider_name,
                raw_name=fixture_payload["home_team_name"],
                external_id=fixture_payload.get("home_team_external_id"),
                team_type="National" if (comp and comp.type == "International") else "Club",
                api_id=fixture_payload.get("home_team_api_id")
            )

        away_team = fixture_payload.get("away_team")
        if not away_team and fixture_payload.get("away_team_name"):
            away_team = self.team_resolver.resolve(
                db,
                provider_name=provider_name,
                raw_name=fixture_payload["away_team_name"],
                external_id=fixture_payload.get("away_team_external_id"),
                team_type="National" if (comp and comp.type == "International") else "Club",
                api_id=fixture_payload.get("away_team_api_id")
            )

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

        api_id = str(fixture_payload.get("api_id")) if fixture_payload.get("api_id") is not None else None
        date_utc = fixture_payload.get("date_utc") or datetime.now(timezone.utc)
        stage = fixture_payload.get("stage", "Group Stage")
        status = fixture_payload.get("status", "Scheduled")
        matchday = fixture_payload.get("matchday_number")

        fixture = self._find_existing_fixture(
            db, tournament, api_id, home_team, away_team, date_utc, stage
        )

        is_created = False
        feed_home_score = fixture_payload.get("home_score")
        feed_away_score = fixture_payload.get("away_score")

        if not fixture:
            fixture = Fixture(
                tournament_id=tournament.id if tournament else None,
                home_team_id=home_team.id if home_team else None,
                away_team_id=away_team.id if away_team else None,
                home_team_placeholder=fixture_payload.get("home_team_placeholder") or (fixture_payload.get("home_team_name") if not home_team else None),
                away_team_placeholder=fixture_payload.get("away_team_placeholder") or (fixture_payload.get("away_team_name") if not away_team else None),
                api_id=api_id,
                date_utc=date_utc,
                stage=stage,
                matchday_number=matchday,
                # Only settlement marks a fixture Finished (see step 4).
                status="Scheduled" if status == "Finished" else status,
                home_score=feed_home_score,
                away_score=feed_away_score,
                leg_number=fixture_payload.get("leg_number", 1)
            )
            db.add(fixture)
            db.flush()
            is_created = True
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

            if date_utc and fixture.date_utc != date_utc:
                fixture.date_utc = date_utc
            if stage and fixture.stage != stage:
                fixture.stage = stage
            if matchday is not None and fixture.matchday_number != matchday:
                fixture.matchday_number = matchday
            stamp_fixture(fixture, api_id)

        # 3. Add odds if none were recorded today. Settling scores the fixture, so its odds come first.
        self._ensure_fixture_odds(db, fixture)

        # 4. Handle score settling or status updates
        if status == "Finished":
            final_home = int(feed_home_score) if feed_home_score is not None else None
            final_away = int(feed_away_score) if feed_away_score is not None else None
            is_new_result = not is_settled(fixture, final_home, final_away)
            if not finish_fixture(fixture, final_home, final_away, db, update_standings=False):
                self.unsettled.append(fixture.id)
            elif is_new_result:
                self.settled.append(fixture.id)
        elif status == "Live":
            fixture.status = "Live"
            if feed_home_score is not None:
                fixture.home_score = int(feed_home_score)
            if feed_away_score is not None:
                fixture.away_score = int(feed_away_score)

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
    ) -> Optional[Fixture]:
        """Match by provider id, then a unique home/away row (no rematch possible), then stage, then kickoff window."""
        return find_existing_fixture(
            db, tournament, api_id, home_team, away_team, date_utc, stage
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
        fixture_payloads: List[Dict[str, Any]],
        competition: Optional[Competition] = None
    ) -> UpsertResult:
        """
        Batch upserts multiple fixture payloads. Returns UpsertResult summary.
        """
        created_count = 0
        updated_count = 0
        self.unsettled = []
        self.settled = []

        for payload in fixture_payloads:
            _, is_created = self.upsert_fixture(db, tournament, payload, competition=competition)
            if is_created:
                created_count += 1
            else:
                updated_count += 1

        db.flush()
        return UpsertResult(
            created=created_count,
            updated=updated_count,
            unsettled=list(self.unsettled),
            settled=list(self.settled),
        )
