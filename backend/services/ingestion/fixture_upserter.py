from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple, Any
from sqlalchemy.orm import Session

from backend.database import Fixture, FixtureOdds, Tournament, TournamentTeam, Competition
from backend.services.ingestion.fixture_identity import find_existing_fixture, stamp_fixture
from backend.services.ingestion.season import is_outside_season
from backend.services.ingestion.team_resolver import TeamResolver
from backend.services.odds import calculate_default_odds
from backend.services.lifecycle import finish_fixture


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
    ):
        self.created = created
        self.updated = updated
        self.odds_added = odds_added
        # Ids of fixtures reported Finished without both scores; left unsettled.
        self.unsettled = unsettled or []
        # Payloads that kick off outside the tournament's season; not stored.
        self.refused = refused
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
      group row never takes a knockout rematch), then ±12 hours, then stage.
    - Keeps the stamp of a higher-priority provider; the other fields are still updated.
    - Registers TournamentTeam associations when home/away teams are resolved.
    - Adds default FixtureOdds with date deduplication (no duplicate odds entries for the same date).
    - Settles finished fixtures through finish_fixture(). Settling is idempotent,
      so a Finished payload is settled on every upsert. A Finished payload
      without both scores is not settled; its fixture id is reported.
    - Refuses and logs a batch's fixtures that kick off outside the tournament's season.
    """
    def __init__(self, team_resolver: Optional[TeamResolver] = None):
        self.team_resolver = team_resolver or TeamResolver()
        self.unsettled: List[int] = []

    def upsert_fixture(
        self,
        db: Session,
        tournament: Tournament,
        fixture_payload: Dict[str, Any],
        competition: Optional[Competition] = None,
        refused: Optional[Dict[str, int]] = None,
        create: bool = True,
    ) -> Tuple[Optional[Fixture], bool]:
        """
        Upserts a single fixture payload into the given tournament.
        Returns tuple of (Fixture, is_created: bool). A stamp that a higher-priority
        provider's stamp keeps out is added to ``refused``. With ``create=False`` a
        payload that matches no row is left alone and the fixture is None.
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
                api_id=fixture_payload.get("home_team_api_id"),
                tournament_id=tournament.id if tournament else None,
            )

        away_team = fixture_payload.get("away_team")
        if not away_team and fixture_payload.get("away_team_name"):
            away_team = self.team_resolver.resolve(
                db,
                provider_name=provider_name,
                raw_name=fixture_payload["away_team_name"],
                external_id=fixture_payload.get("away_team_external_id"),
                team_type="National" if (comp and comp.type == "International") else "Club",
                api_id=fixture_payload.get("away_team_api_id"),
                tournament_id=tournament.id if tournament else None,
            )

        api_id = str(fixture_payload.get("api_id")) if fixture_payload.get("api_id") is not None else None
        date_utc = fixture_payload.get("date_utc") or datetime.now(timezone.utc)
        stage = fixture_payload.get("stage", "Group Stage")
        status = fixture_payload.get("status", "Scheduled")
        matchday = fixture_payload.get("matchday_number")

        fixture = self._find_existing_fixture(
            db, tournament, api_id, home_team, away_team, date_utc, stage, refused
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
                # Only settlement marks a fixture Finished (see step 3).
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
            if away_team and fixture.away_team_id is None:
                fixture.away_team_id = away_team.id
                fixture.away_team_placeholder = None

            if date_utc and fixture.date_utc != date_utc:
                fixture.date_utc = date_utc
            if stage and fixture.stage != stage:
                fixture.stage = stage
            if matchday is not None and fixture.matchday_number != matchday:
                fixture.matchday_number = matchday
            if not stamp_fixture(fixture, api_id) and refused is not None:
                refused[api_id] = fixture.id

        # 3. Handle score settling or status updates
        if status == "Finished":
            final_home = int(feed_home_score) if feed_home_score is not None else None
            final_away = int(feed_away_score) if feed_away_score is not None else None
            if not finish_fixture(fixture, final_home, final_away, db, update_standings=False):
                self.unsettled.append(fixture.id)
        elif status == "Live":
            fixture.status = "Live"
            if feed_home_score is not None:
                fixture.home_score = int(feed_home_score)
            if feed_away_score is not None:
                fixture.away_score = int(feed_away_score)

        # 4. Add initial odds if creating or missing, using date deduplication
        self._ensure_fixture_odds(db, fixture, home_team, away_team, comp)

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

    def _ensure_fixture_odds(
        self,
        db: Session,
        fixture: Fixture,
        home_team: Optional[Any],
        away_team: Optional[Any],
        competition: Optional[Competition]
    ) -> bool:
        """
        Adds default odds for a fixture if no odds entry exists for the current date (date deduplication).
        Returns True if new odds row was added.
        """
        now_time = datetime.now(timezone.utc)
        record_date = now_time.date()

        # Check if an odds snapshot was already recorded for this fixture today
        existing = db.query(FixtureOdds).filter(
            FixtureOdds.fixture_id == fixture.id
        ).all()
        for o in existing:
            if o.recorded_at and o.recorded_at.date() == record_date:
                return False

        h_elo = home_team.elo if home_team and hasattr(home_team, "elo") else 1700
        a_elo = away_team.elo if away_team and hasattr(away_team, "elo") else 1700

        neutral = competition.neutral_venue if competition else True
        home_adv = (competition.home_advantage_elo or 100) if competition else 100

        odds_h, odds_d, odds_a = calculate_default_odds(h_elo, a_elo, neutral_venue=neutral, home_advantage=home_adv)

        init_odds = FixtureOdds(
            fixture_id=fixture.id,
            recorded_at=now_time,
            odds_home=odds_h,
            odds_draw=odds_d,
            odds_away=odds_a
        )
        db.add(init_odds)
        db.flush()
        return True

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
        refused: Dict[str, int] = {}

        fixture_payloads, refused_count = self._refuse_other_seasons(tournament, fixture_payloads, competition)

        # Rows are created last. Clubs that meet twice in one stage leave two
        # candidates, and a meeting moved to another day is only recognised once
        # the other one is taken.
        unmatched = []
        for payload in fixture_payloads:
            fixture, _ = self.upsert_fixture(
                db, tournament, payload, competition=competition, refused=refused, create=False
            )
            if fixture is None:
                unmatched.append(payload)
            else:
                updated_count += 1

        for payload in unmatched:
            _, is_created = self.upsert_fixture(
                db, tournament, payload, competition=competition, refused=refused
            )
            if is_created:
                created_count += 1
            else:
                updated_count += 1

        db.flush()
        return UpsertResult(
            created=created_count,
            updated=updated_count,
            unsettled=list(self.unsettled),
            refused=refused_count,
        )

    def _refuse_other_seasons(
        self,
        tournament: Optional[Tournament],
        fixture_payloads: List[Dict[str, Any]],
        competition: Optional[Competition],
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Drop and log payloads outside the season. Returns (kept, number refused)."""
        if not tournament:
            return fixture_payloads, 0
        kept = []
        refused = 0
        comp = competition or tournament.competition
        for payload in fixture_payloads:
            # upsert_fixture stores a payload without a date at the current time.
            kickoff = payload.get("date_utc") or datetime.now(timezone.utc)
            if not is_outside_season(tournament.season_name, kickoff):
                kept.append(payload)
                continue
            refused += 1
            home, away = (
                getattr(payload.get(f"{side}_team"), "name", None) or payload.get(f"{side}_team_name") or "?"
                for side in ("home", "away")
            )
            print(
                f"Ingestion: refused {payload.get('api_id')} {home} v {away} on {kickoff:%Y-%m-%d}: "
                f"outside the {comp.name if comp else '?'} {tournament.season_name} season."
            )
        return kept, refused
