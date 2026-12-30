from typing import Any, Callable, List, Optional, Tuple
from sqlalchemy.orm import Session

from backend.crud.mapping import link_competition_external_id
from backend.database import Competition, Tournament, Fixture
from backend.scoring import score
from backend.services.ingestion.preflight import IngestionAborted, PreflightGuard
from backend.services.ingestion.season import is_older_season
from backend.services.ingestion.team_resolver import TeamResolver
from backend.services.ingestion.fixture_upserter import FixtureUpserter, UpsertResult
from backend.services.ingestion.team_merge import merge_club_aliases
from backend.services.providers.football_api import FootballApiProvider
from backend.services.providers.football_data import COMPETITION_CODE_MAP, FootballDataProvider
from backend.services.providers.highlightly import HighlightlyProvider
from backend.services.providers.openfootball import OpenFootballProvider
from backend.services.providers.thesportsdb import PROVIDER_NAME as THESPORTSDB, TheSportsDBProvider


def _merge_aliases(db: Session) -> None:
    """Fold duplicate clubs, except those that would delete a match: a person runs that merge."""
    for line in merge_club_aliases(db, commit=False, remove_matches=False):
        if line.startswith("Merged") or (line.startswith("Skipped") and "stored under both names" in line):
            print(f"Ingestion: {line}")


def _get_or_create_competition(db: Session, name: str, **fields) -> Competition:
    """Return the competition, created with ``fields`` when missing.

    On an existing row a seed owns only ``api_league_id`` and
    ``odds_api_sport_key``, and only when it has a value. Type, format, home
    advantage, neutral venue, promotion and relegation spots and badge are set
    on creation and then left alone.
    """
    comp = db.query(Competition).filter(Competition.name == name).first()
    if not comp:
        comp = Competition(name=name, **fields)
        db.add(comp)
    else:
        for key in ("api_league_id", "odds_api_sport_key"):
            if fields.get(key):
                setattr(comp, key, fields[key])
    db.flush()
    return comp


def _get_or_create_tournament(
    db: Session, competition: Competition, season: str, *, has_fixtures: bool = True
) -> Tournament:
    """Return the season's tournament, created as Active when missing.

    A seed sets the status only on creation, which also completes the older
    seasons of the competition. An existing tournament and its sibling seasons
    are left alone. Without fixtures the older seasons stay Active: a season
    seeded before its calendar is out must not stop updates of the running one.
    """
    seasons = db.query(Tournament).filter(Tournament.competition_id == competition.id)
    tourney = seasons.filter(Tournament.season_name == season).first()
    if tourney:
        return tourney
    for other in seasons.filter(Tournament.status == "Active").all():
        if has_fixtures and is_older_season(other.season_name, than=season):
            other.status = "Completed"
            print(f"Ingestion: {competition.name} {other.season_name} completed by the new season {season}.")
    tourney = Tournament(competition_id=competition.id, season_name=season, status="Active")
    db.add(tourney)
    db.flush()
    return tourney


class IngestionEngine:
    """
    Core Deep Ingestion Engine coordinating multi-provider fallback chains,
    pre-flight safety guards, team resolution, and fixture upserting.

    Guarantees:
    - Seeding never deletes a fixture, odds row or rating history. An alias merge
      may remove the duplicate club and its redundant tournament or provider
      links, after moving everything else to the kept club. Each merge is logged.
    - Pre-flight guard checks fetched fixture count against DB to prevent data loss.
      A seed fetches and checks first; when the check aborts, nothing has changed.
    - A fixture that kicks off outside the tournament's season is refused and logged.
    - Fallback chain: Football-Data.org -> openfootball -> Football-API
      (competitions absent from Football-Data.org) -> Highlightly season dump
      -> TheSportsDB.
    """
    def __init__(
        self,
        preflight_guard: Optional[PreflightGuard] = None,
        team_resolver: Optional[TeamResolver] = None,
        fixture_upserter: Optional[FixtureUpserter] = None,
        fd_provider: Optional[FootballDataProvider] = None,
        openfootball_provider: Optional[OpenFootballProvider] = None,
        football_api_provider: Optional[FootballApiProvider] = None,
        highlightly_provider: Optional[HighlightlyProvider] = None,
        tsdb_provider: Optional[TheSportsDBProvider] = None,
    ):
        self.preflight = preflight_guard or PreflightGuard()
        self.team_resolver = team_resolver or TeamResolver()
        self.upserter = fixture_upserter or FixtureUpserter(team_resolver=self.team_resolver)
        self.fd_provider = fd_provider or FootballDataProvider(team_resolver=self.team_resolver)
        self.openfootball_provider = openfootball_provider or OpenFootballProvider(
            team_resolver=self.team_resolver
        )
        self.football_api_provider = football_api_provider or FootballApiProvider(
            team_resolver=self.team_resolver
        )
        self.highlightly_provider = highlightly_provider or HighlightlyProvider(
            team_resolver=self.team_resolver
        )
        self.tsdb_provider = tsdb_provider or TheSportsDBProvider(
            team_resolver=self.team_resolver
        )
        self._fixture_request_skipped = False

    def _collect_raw_fixtures(
        self,
        competition_name: str,
        api_season: int,
        db: Optional[Session] = None,
        competition: Optional[Competition] = None,
        api_league_id: Optional[int] = None,
    ) -> Tuple[List[dict], Optional[object], str]:
        fd_fixtures = self.fd_provider.fetch_fixtures(competition_name, api_season) or []
        fd_skipped = getattr(self.fd_provider, "last_request_skipped", False) is True
        self._fixture_request_skipped = fd_skipped
        if fd_fixtures:
            print(
                f"Ingestion: using Football-Data.org for {competition_name} "
                f"({len(fd_fixtures)} fixtures)."
            )
            self._fixture_request_skipped = False
            return fd_fixtures, self.fd_provider, "Football-Data.org"

        skip_openfootball = competition_name in {
            "UEFA Europa League",
            "UEFA Conference League",
        }
        if skip_openfootball:
            print(
                f"Ingestion: Football-Data.org returned no fixtures for {competition_name}; "
                f"skipping openfootball (no 2026/27 European-cup dataset)."
            )
            of_fixtures: List[dict] = []
        else:
            print(
                f"Ingestion: Football-Data.org returned no fixtures for {competition_name}; "
                f"trying openfootball."
            )
            of_fixtures = self.openfootball_provider.fetch_fixtures(competition_name, api_season) or []
        if of_fixtures:
            print(
                f"Ingestion: using openfootball for {competition_name} "
                f"({len(of_fixtures)} fixtures)."
            )
            return of_fixtures, self.openfootball_provider, "openfootball"

        if competition_name not in COMPETITION_CODE_MAP:
            league_id = api_league_id or (competition.api_league_id if competition is not None else None)
            print(
                f"Ingestion: trying Football-API for {competition_name} "
                f"before TheSportsDB."
            )
            fa_fixtures = self.football_api_provider.fetch_fixtures(
                competition_name,
                api_season,
                league_id=league_id,
            ) or []
            fa_fixtures = [
                item for item in fa_fixtures
                if self.football_api_provider.is_valid_fixture_payload(item)
            ]
            if fa_fixtures:
                print(
                    f"Ingestion: using Football-API for {competition_name} "
                    f"({len(fa_fixtures)} fixtures)."
                )
                self._fixture_request_skipped = False
                return fa_fixtures, self.football_api_provider, "Football-API"

            print(
                f"Ingestion: trying Highlightly for {competition_name} "
                f"before TheSportsDB."
            )
            hl_fixtures = self.highlightly_provider.fetch_fixtures(
                competition_name, api_season
            ) or []
            if hl_fixtures:
                print(
                    f"Ingestion: using Highlightly for {competition_name} "
                    f"({len(hl_fixtures)} fixtures)."
                )
                self._fixture_request_skipped = False
                return hl_fixtures, self.highlightly_provider, "Highlightly"

        print(
            f"Ingestion: trying TheSportsDB for {competition_name}."
        )
        tsdb_fixtures = self.tsdb_provider.fetch_fixtures(
            competition_name, api_season, db=db, competition=competition
        ) or []
        if tsdb_fixtures:
            print(
                f"Ingestion: using TheSportsDB for {competition_name} "
                f"({len(tsdb_fixtures)} fixtures)."
            )
            return tsdb_fixtures, self.tsdb_provider, "TheSportsDB"

        print(
            f"Ingestion: no fixtures from Football-Data.org, openfootball, "
            f"Football-API, Highlightly, or TheSportsDB for {competition_name}."
        )
        return [], None, "none"

    def seed_competition(
        self,
        db: Session,
        competition_name: str,
        competition_type: str = "League",
        format_engine: str = "league",
        season: str = "2026/27",
        api_league_id: Optional[int] = None,
        api_season: int = 2026,
        badge: Optional[str] = None,
        home_advantage_elo: int = 100,
        odds_api_sport_key: Optional[str] = None,
        seed_teams: Optional[Callable[[], Any]] = None,
    ) -> UpsertResult:
        """
        Seeds or updates a competition using the multi-provider fallback chain.
        Fetches and runs the pre-flight guard first. Only then creates or updates
        the Competition and Tournament, merges aliases and batch-upserts fixtures.

        ``seed_teams`` writes the competition's teams without committing. It runs
        after the guard, so an aborted seed does not leave them behind.
        """
        comp = db.query(Competition).filter(Competition.name == competition_name).first()
        tourney = comp and db.query(Tournament).filter(
            Tournament.competition_id == comp.id,
            Tournament.season_name == season
        ).first()

        # 1. Provider Fallback Chain: Football-Data.org -> openfootball -> Football-API -> Highlightly -> TheSportsDB
        raw_fixtures, provider, source_name = self._collect_raw_fixtures(
            competition_name, api_season, db=db, competition=comp, api_league_id=api_league_id
        )

        # 2. Run Pre-flight Safety Guard before any other write
        try:
            self.preflight.check_fixture_count(db, tourney.id if tourney else None, len(raw_fixtures))
        except IngestionAborted:
            db.rollback()  # The TheSportsDB fetch may have linked its league id.
            raise

        # 3. Teams, then aliases, so that a duplicate club among them is folded too
        if seed_teams:
            seed_teams()
        _merge_aliases(db)

        # 4. Ensure Competition and Tournament exist
        is_new_competition = comp is None
        comp = _get_or_create_competition(
            db,
            competition_name,
            type=competition_type,
            format_engine=format_engine,
            badge=badge,
            api_league_id=api_league_id,
            odds_api_sport_key=odds_api_sport_key,
            home_advantage_elo=home_advantage_elo,
        )
        tourney = _get_or_create_tournament(db, comp, season, has_fixtures=bool(raw_fixtures))
        if is_new_competition and provider is self.tsdb_provider and raw_fixtures[0].get("idLeague"):
            # The fetch could not store the league id: there was no competition to link it to.
            link_competition_external_id(db, comp.id, THESPORTSDB, raw_fixtures[0]["idLeague"])

        normalized_fixtures = []
        if provider:
            for item in raw_fixtures:
                extra = {}
                if provider is self.tsdb_provider:
                    extra["competition_name"] = competition_name
                norm_item = provider.normalize_fixture_payload(
                    db, item, tourney.id, competition_type, **extra
                )
                if norm_item:
                    normalized_fixtures.append(norm_item)

        # 5. Batch Upsert Fixtures
        result = self.upserter.upsert_fixtures(db, tourney, normalized_fixtures, competition=comp)
        _merge_aliases(db)
        self._score_tournament_fixtures(db, tourney.id)
        if self._fixture_request_skipped:
            result.status = "skipped"
            result.message = "Football-Data.org fixture request was skipped"
        db.commit()
        print(
            f"Ingestion: upserted {result.created} created / {result.updated} updated "
            f"fixtures for {competition_name} from {source_name}."
        )
        return result

    def overlay_from_football_data(
        self,
        db: Session,
        tournament: Tournament,
        competition: Competition,
        api_season: int,
    ) -> UpsertResult:
        """Additive Football-Data.org overlay. Never falls back to other providers or deletes a fixture."""
        if not getattr(self.fd_provider, "api_key", None):
            print(
                f"Overlay: skipped for {competition.name}; Football-Data.org key is not configured."
            )
            return UpsertResult(
                status="skipped",
                message="Football-Data.org key is not configured",
            )

        raw_fixtures = self.fd_provider.fetch_fixtures(competition.name, api_season) or []
        if not raw_fixtures:
            print(
                f"Overlay: Football-Data.org returned no fixtures for {competition.name}."
            )
            return UpsertResult(
                status="skipped",
                message="Football-Data.org returned no fixtures",
            )

        self.preflight.check_fixture_count(db, tournament.id, len(raw_fixtures))

        # Fold alias duplicates before resolving teams, as seed_competition
        # does. A provider id mapped to a duplicate club would otherwise miss
        # the existing row's home/away ids and insert beside it.
        _merge_aliases(db)

        normalized_fixtures = []
        for item in raw_fixtures:
            norm_item = self.fd_provider.normalize_fixture_payload(
                db, item, tournament.id, competition.type or "Cup"
            )
            if not norm_item:
                continue
            if not norm_item.get("home_team") or not norm_item.get("away_team"):
                continue
            normalized_fixtures.append(norm_item)

        result = self.upserter.upsert_fixtures(
            db, tournament, normalized_fixtures, competition=competition
        )
        _merge_aliases(db)
        self._score_tournament_fixtures(db, tournament.id)
        db.flush()
        print(
            f"Overlay: Football-Data.org stamped/inserted "
            f"{result.created} created / {result.updated} updated "
            f"fixtures for {competition.name}."
        )
        return result

    def overlay_from_thesportsdb(
        self,
        db: Session,
        tournament: Tournament,
        competition: Competition,
        api_season: int,
    ) -> UpsertResult:
        """Additive TheSportsDB overlay. Never falls back to openfootball or deletes a fixture."""
        raw_fixtures = self.tsdb_provider.fetch_fixtures(
            competition.name, api_season, db=db, competition=competition
        ) or []
        if not raw_fixtures:
            print(
                f"Overlay: TheSportsDB returned no fixtures for {competition.name}."
            )
            return UpsertResult(
                status="skipped",
                message="TheSportsDB returned no fixtures",
            )

        # Additive overlay must INSERT/UPDATE a subset; never abort (or DELETE)
        # because TheSportsDB returned fewer events than already-stamped rows.

        # Fold alias duplicates before resolving teams (see overlay_from_football_data).
        _merge_aliases(db)

        normalized_fixtures = []
        for item in raw_fixtures:
            norm_item = self.tsdb_provider.normalize_fixture_payload(
                db,
                item,
                tournament.id,
                competition.type or "Cup",
                competition_name=competition.name,
            )
            if not norm_item:
                continue
            if not norm_item.get("home_team") or not norm_item.get("away_team"):
                continue
            normalized_fixtures.append(norm_item)

        if not normalized_fixtures:
            print(
                f"Overlay: TheSportsDB returned no ingestible fixtures for {competition.name}."
            )
            return UpsertResult(
                status="skipped",
                message="TheSportsDB returned no ingestible fixtures",
            )

        result = self.upserter.upsert_fixtures(
            db, tournament, normalized_fixtures, competition=competition
        )
        _merge_aliases(db)
        self._score_tournament_fixtures(db, tournament.id)
        db.flush()
        print(
            f"Overlay: TheSportsDB stamped/inserted "
            f"{result.created} created / {result.updated} updated "
            f"fixtures for {competition.name}."
        )
        return result

    def _score_tournament_fixtures(self, db: Session, tournament_id: int) -> None:
        fixtures = (
            db.query(Fixture)
            .filter(Fixture.tournament_id == tournament_id)
            .all()
        )
        for fixture in fixtures:
            if fixture.home_team_id and fixture.away_team_id:
                score(fixture, db)

    def sync_tournament(self, db: Session, tournament: Tournament) -> UpsertResult:
        """
        Synchronizes ongoing fixtures for an existing tournament.
        """
        comp = tournament.competition
        season_year = 2026
        try:
            season_year = int(tournament.season_name.split("/")[0])
        except (ValueError, AttributeError):
            pass

        return self.seed_competition(
            db,
            competition_name=comp.name,
            competition_type=comp.type,
            format_engine=comp.format_engine,
            season=tournament.season_name,
            api_league_id=comp.api_league_id,
            api_season=season_year,
            badge=comp.badge,
            home_advantage_elo=comp.home_advantage_elo or 100,
            odds_api_sport_key=comp.odds_api_sport_key
        )


def seed_competition(
    db: Session,
    competition_name: str,
    competition_type: str = "League",
    format_engine: str = "league",
    season: str = "2026/27",
    api_league_id: Optional[int] = None,
    api_season: int = 2026,
    badge: Optional[str] = None,
    home_advantage_elo: int = 100,
    odds_api_sport_key: Optional[str] = None,
    engine: Optional[IngestionEngine] = None,
    seed_teams: Optional[Callable[[], Any]] = None,
) -> UpsertResult:
    """Public convenience function for seeding a competition.

    Pass ``engine`` to reuse one instance (and its provider clients) across a
    batch. A new engine is created when the argument is omitted.
    """
    engine = engine or IngestionEngine()
    return engine.seed_competition(
        db,
        competition_name=competition_name,
        competition_type=competition_type,
        format_engine=format_engine,
        season=season,
        api_league_id=api_league_id,
        api_season=api_season,
        badge=badge,
        home_advantage_elo=home_advantage_elo,
        odds_api_sport_key=odds_api_sport_key,
        seed_teams=seed_teams,
    )
