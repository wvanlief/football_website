from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
from sqlalchemy.orm import Session

from backend.crud.mapping import get_external_id_for_competition, link_competition_external_id
from backend.database import Competition, Tournament, Fixture
from backend.scoring import score
from backend.services.ingestion.normalized_match import NormalizedMatch
from backend.services.ingestion.preflight import PreflightGuard
from backend.services.ingestion.season import is_older_season
from backend.services.ingestion.team_resolver import TeamResolver
from backend.services.ingestion.fixture_upserter import FixtureUpserter, UpsertResult
from backend.services.ingestion.team_merge import merge_club_aliases
from backend.services.providers import football_api, football_data, highlightly, openfootball, thesportsdb
from backend.services.providers.football_api import FootballApiProvider
from backend.services.providers.football_data import COMPETITION_CODE_MAP, FootballDataProvider
from backend.services.providers.highlightly import HighlightlyProvider
from backend.services.providers.openfootball import OpenFootballProvider
from backend.services.providers.thesportsdb import TheSportsDBProvider


class Source(NamedTuple):
    """A provider as the engine sees it: ``fetch_fixtures(name, season, league_id)``."""

    name: str  # As stored on the external mappings.
    label: str
    provider: Any


class Fetched(NamedTuple):
    matches: List[NormalizedMatch]
    label: str = "none"
    skipped: Optional[str] = None  # Label of a provider that turned the request down.
    found_league_ids: Dict[str, str] = {}  # Provider name -> league id it looked up itself.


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
    - It also refuses a league season that would add stored clubs again under other names.
    - A fixture that kicks off outside the tournament's season is refused and logged.
    - Providers only fetch. They all return ``NormalizedMatch`` and the upserter writes it.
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
        self.openfootball_provider = openfootball_provider or OpenFootballProvider()
        self.football_api_provider = football_api_provider or FootballApiProvider()
        self.highlightly_provider = highlightly_provider or HighlightlyProvider()
        self.tsdb_provider = tsdb_provider or TheSportsDBProvider()

    def _chain(self, competition_name: str) -> List[Source]:
        """The providers to try for a competition, in order."""
        chain = [Source(football_data.PROVIDER_NAME, "Football-Data.org", self.fd_provider)]
        # openfootball has no 2026/27 European-cup dataset.
        if competition_name not in {"UEFA Europa League", "UEFA Conference League"}:
            chain.append(Source(openfootball.PROVIDER_NAME, "openfootball", self.openfootball_provider))
        if competition_name not in COMPETITION_CODE_MAP:
            chain.append(Source(football_api.PROVIDER_NAME, "Football-API", self.football_api_provider))
            chain.append(Source(highlightly.PROVIDER_NAME, "Highlightly", self.highlightly_provider))
        chain.append(Source(thesportsdb.PROVIDER_NAME, "TheSportsDB", self.tsdb_provider))
        return chain

    def _fetch_from(
        self, db: Session, source: Source, competition_name: str, api_season: int,
        competition: Optional[Competition], api_league_id: Optional[int] = None,
    ) -> Tuple[List[NormalizedMatch], Optional[str]]:
        """Return (matches, league id that the provider had to look up). Writes nothing."""
        league_id = None
        if getattr(source.provider, "uses_catalog_league_id", False):
            league_id = api_league_id or (competition.api_league_id if competition else None)
        elif competition:
            league_id = get_external_id_for_competition(db, competition.id, source.name)
        matches = source.provider.fetch_fixtures(competition_name, api_season, league_id) or []
        found = getattr(source.provider, "found_league_id", None)
        return matches, found if isinstance(found, str) else None

    def _fetch_season(
        self, db: Session, competition_name: str, api_season: int,
        competition: Optional[Competition], api_league_id: Optional[int],
    ) -> Fetched:
        """The season from the first provider of the chain that has it."""
        skipped = None
        found_league_ids: Dict[str, str] = {}
        for source in self._chain(competition_name):
            matches, found = self._fetch_from(
                db, source, competition_name, api_season, competition, api_league_id
            )
            if found:
                found_league_ids[source.name] = found
            if matches:
                print(f"Ingestion: using {source.label} for {competition_name} ({len(matches)} fixtures).")
                return Fetched(matches, source.label, skipped, found_league_ids)
            if getattr(source.provider, "last_request_skipped", False) is True:
                skipped = source.label
            print(f"Ingestion: {source.label} returned no fixtures for {competition_name}.")
        print(f"Ingestion: no provider has fixtures for {competition_name}.")
        return Fetched([], skipped=skipped, found_league_ids=found_league_ids)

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

        # 1. Provider fallback chain. Nothing is written yet, so an aborted seed leaves nothing behind.
        fetched = self._fetch_season(db, competition_name, api_season, comp, api_league_id)

        # 2. Run Pre-flight Safety Guard before any write
        self.preflight.check_fixture_count(db, tourney.id if tourney else None, len(fetched.matches))
        self.preflight.check_clubs(db, tourney, fetched.matches, self.team_resolver)

        # 3. Teams, then aliases, so that a duplicate club among them is folded too
        if seed_teams:
            seed_teams()
        _merge_aliases(db)

        # 4. Ensure Competition and Tournament exist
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
        tourney = _get_or_create_tournament(db, comp, season, has_fixtures=bool(fetched.matches))
        for provider_name, league_id in fetched.found_league_ids.items():
            link_competition_external_id(db, comp.id, provider_name, league_id)

        # 5. Batch Upsert Fixtures
        result = self.upserter.upsert_fixtures(db, tourney, fetched.matches, competition=comp)
        _merge_aliases(db)
        self._score_tournament_fixtures(db, tourney.id)
        if fetched.skipped:
            result.status = "skipped"
            result.message = f"{fetched.skipped} fixture request was skipped"
        db.commit()
        print(
            f"Ingestion: upserted {result.created} created / {result.updated} updated "
            f"fixtures for {competition_name} from {fetched.label}."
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

        source = Source(football_data.PROVIDER_NAME, "Football-Data.org", self.fd_provider)
        return self._overlay(db, source, tournament, competition, api_season, preflight=True)

    def overlay_from_thesportsdb(
        self,
        db: Session,
        tournament: Tournament,
        competition: Competition,
        api_season: int,
    ) -> UpsertResult:
        """Additive TheSportsDB overlay. Never falls back to openfootball or deletes a fixture."""
        # No pre-flight check: TheSportsDB often lists fewer events than are already stamped,
        # and an overlay only inserts or updates.
        source = Source(thesportsdb.PROVIDER_NAME, "TheSportsDB", self.tsdb_provider)
        return self._overlay(db, source, tournament, competition, api_season, preflight=False)

    def _overlay(
        self, db: Session, source: Source, tournament: Tournament, competition: Competition,
        api_season: int, *, preflight: bool,
    ) -> UpsertResult:
        """Write one provider's season onto a tournament. Leaves out matches that are not drawn yet."""
        matches, found_league_id = self._fetch_from(db, source, competition.name, api_season, competition)
        if found_league_id:
            link_competition_external_id(db, competition.id, source.name, found_league_id)
        if not matches:
            print(f"Overlay: {source.label} returned no fixtures for {competition.name}.")
            return UpsertResult(status="skipped", message=f"{source.label} returned no fixtures")
        if preflight:
            self.preflight.check_fixture_count(db, tournament.id, len(matches))

        # Fold alias duplicates before resolving teams, as seed_competition
        # does. A provider id mapped to a duplicate club would otherwise miss
        # the existing row's home/away ids and insert beside it.
        _merge_aliases(db)
        result = self.upserter.upsert_fixtures(
            db, tournament, matches, competition=competition, need_both_clubs=True
        )
        _merge_aliases(db)
        self._score_tournament_fixtures(db, tournament.id)
        db.flush()
        print(
            f"Overlay: {source.label} stamped/inserted "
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
