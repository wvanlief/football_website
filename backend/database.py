import os
from typing import NamedTuple
from dotenv import load_dotenv
load_dotenv()

from sqlalchemy import create_engine, inspect, Column, Integer, String, Float, ForeignKey, DateTime, Boolean, UniqueConstraint, func, select
from sqlalchemy.orm import Session, column_property, declarative_base, sessionmaker, relationship

# The one place that picks the database: the app, predeploy.py and alembic/env.py all use it.
DATABASE_URL = os.getenv("DATABASE_PUBLIC_URL") or os.getenv("DATABASE_URL", "sqlite:///./football_games.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

connect_args = {}
if DATABASE_URL.startswith("sqlite"):
    connect_args["check_same_thread"] = False

engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class Competition(Base):
    __tablename__ = "competitions"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True, nullable=False)
    type = Column(String, nullable=False) # League, Cup, International
    format_engine = Column(String, default="group_knockout")  # "league" | "cup" | "group_knockout" | "league_phase_knockout" | "nations_league"
    odds_api_sport_key = Column(String, nullable=True)        # e.g. "soccer_epl"
    home_advantage_elo = Column(Integer, default=0)           # e.g. +70 for leagues, 0 for WC
    neutral_venue = Column(Boolean, default=False)            # default status for home advantage calculations
    relegation_spots = Column(Integer, default=0)
    promotion_spots = Column(Integer, default=0)
    relegation_playoff_spots = Column(Integer, default=0)
    api_league_id = Column(Integer, nullable=True)
    badge = Column(String, nullable=True, default="⚽")
    
    tournaments = relationship("Tournament", back_populates="competition", cascade="all, delete-orphan")
    external_mappings = relationship("ExternalCompetitionMapping", back_populates="competition", cascade="all, delete-orphan")


class Tournament(Base):
    __tablename__ = "tournaments"
    
    id = Column(Integer, primary_key=True, index=True)
    competition_id = Column(Integer, ForeignKey("competitions.id", ondelete="CASCADE"), nullable=False, index=True)
    season_name = Column(String, nullable=False) # e.g. 2026
    status = Column(String, default="Active") # Active, Completed
    
    competition = relationship("Competition", back_populates="tournaments")
    fixtures = relationship("Fixture", back_populates="tournament", cascade="all, delete-orphan")
    tournament_teams = relationship("TournamentTeam", back_populates="tournament", cascade="all, delete-orphan")

ELO_BASIS_PROVIDER = "provider"  # rated by ClubElo or eloratings.net
ELO_BASIS_BASELINE = "baseline"  # no provider rates the team: a regional estimate


class Team(Base):
    __tablename__ = "teams"
    
    __table_args__ = (
        UniqueConstraint("name", "country_code", name="uq_team_name_country"),
    )
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True, nullable=False)
    country_code = Column(String, nullable=True)
    team_type = Column(String, default="National")    # "National" | "Club"
    elo_source = Column(String, default="eloratings") # "eloratings" | "clubelo" | "manual"
    api_id = Column(Integer, nullable=True, unique=True, index=True)  # API-Football club id, no other provider's
    logo_url = Column(String, nullable=True) # Crest URL a provider supplied; the API returns badge_url
    
    # ELO & Form cache (stored on team for fast lookup)
    elo = Column(Integer, default=1500)
    # What `elo` is worth. Unlike `elo_source`, which only says which provider to ask.
    elo_basis = Column(
        String, nullable=False, default=ELO_BASIS_BASELINE, server_default=ELO_BASIS_BASELINE
    )
    form_score = Column(Float, default=50.0) # 0 to 100
    win_streak = Column(Integer, default=0)
    draw_streak = Column(Integer, default=0)
    loss_streak = Column(Integer, default=0)

    @property
    def badge_url(self) -> str:
        """The crest or flag to show, which the API returns as ``logo_url``."""
        if self.logo_url and self.logo_url.startswith("http"):
            return self.logo_url
        if self.team_type == "Club":
            football_api_id = self.football_api_id or self.api_id
            if football_api_id:
                return f"https://media.api-sports.io/football/teams/{football_api_id}.png"
        if self.logo_url:
            return self.logo_url
        if self.team_type == "National" and self.country_code and len(self.country_code) == 2:
            return f"https://flagcdn.com/w80/{self.country_code.lower()}.png"
        return "/static/badges/default.png"


    contracts = relationship("PlayerContract", back_populates="team", cascade="all, delete-orphan")
    tournament_teams = relationship("TournamentTeam", back_populates="team", cascade="all, delete-orphan")
    elo_history = relationship("EloHistory", back_populates="team", cascade="all, delete-orphan")
    external_mappings = relationship("ExternalTeamMapping", back_populates="team", cascade="all, delete-orphan")

class TournamentTeam(Base):
    __tablename__ = "tournament_teams"
    
    tournament_id = Column(Integer, ForeignKey("tournaments.id", ondelete="CASCADE"), primary_key=True, index=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True, index=True)
    group_name = Column(String, nullable=True) # A, B, C, etc.
    tournament_status = Column(String, default="Active") # Active, Eliminated, Champion
    final_stage_reached = Column(String, nullable=True) # Group Stage, Round of 16, etc.
    division = Column(String, nullable=True)          # e.g. "A", "B", "C", "D"
    promoted = Column(Boolean, default=False)
    relegated = Column(Boolean, default=False)
    
    # Standings Cache
    points = Column(Integer, default=0)
    wins = Column(Integer, default=0)
    draws = Column(Integer, default=0)
    losses = Column(Integer, default=0)
    goals_for = Column(Integer, default=0)
    goals_against = Column(Integer, default=0)
    
    tournament = relationship("Tournament", back_populates="tournament_teams")
    team = relationship("Team", back_populates="tournament_teams")

class Player(Base):
    __tablename__ = "players"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    position = Column(String, nullable=True) # Forward, Midfielder, Defender, Goalkeeper
    form_score = Column(Float, default=50.0)
    
    contracts = relationship("PlayerContract", back_populates="player", cascade="all, delete-orphan")
    match_stats = relationship("PlayerMatchStat", back_populates="player", cascade="all, delete-orphan")

class PlayerContract(Base):
    __tablename__ = "player_contracts"
    
    id = Column(Integer, primary_key=True, index=True)
    player_id = Column(Integer, ForeignKey("players.id", ondelete="CASCADE"), nullable=False, index=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    type = Column(String, default="Country") # Club, Country
    is_active = Column(Boolean, default=True)
    
    player = relationship("Player", back_populates="contracts")
    team = relationship("Team", back_populates="contracts")

ODDS_SOURCE_BOOKMAKER = "bookmaker"  # prices observed from The Odds API
ODDS_SOURCE_MODEL = "elo_model"      # prices computed by calculate_default_odds


class FallbackOdds(NamedTuple):
    """Placeholder ``latest_odds`` returns for a fixture with no odds rows.

    Immutable: assigning to it raises AttributeError, so it cannot leak one
    fixture's odds into every other odds-less fixture. Scoring and the feed
    check ``Fixture.odds_history`` and treat an odds-less fixture as having no
    odds, so these prices are never shown or scored.
    """
    odds_home: float = 2.0
    odds_draw: float = 3.0
    odds_away: float = 2.0

DEFAULT_ODDS = FallbackOdds()

class Fixture(Base):
    __tablename__ = "fixtures"
    
    __table_args__ = (
        UniqueConstraint("tournament_id", "api_id", name="uq_fixture_tournament_api"),
    )
    
    id = Column(Integer, primary_key=True, index=True)
    tournament_id = Column(Integer, ForeignKey("tournaments.id", ondelete="CASCADE"), nullable=False, index=True)
    home_team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True)
    away_team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True)
    date_utc = Column(DateTime, nullable=False, index=True)
    stage = Column(String, nullable=False) # Group Stage, Round of 16, etc.
    status = Column(String, default="Scheduled") # Scheduled, Live, Finished, Postponed, Suspended, Cancelled
    home_score = Column(Integer, nullable=True)
    away_score = Column(Integer, nullable=True)
    matchday_number = Column(Integer, nullable=True)  # Game Week number
    
    # Placeholders & External ID mapping
    home_team_placeholder = Column(String, nullable=True)
    away_team_placeholder = Column(String, nullable=True)
    api_id = Column(String, nullable=True, index=True)

    # Knockout extension fields
    home_penalty_score = Column(Integer, nullable=True)
    away_penalty_score = Column(Integer, nullable=True)
    has_extra_time = Column(Boolean, default=False)
    has_penalties = Column(Boolean, default=False)
    leg_number = Column(Integer, default=1)
    winner_id = Column(Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True)
    
    # Watchability Cache
    watchability_score = Column(Float, default=0.0)
    competitiveness_score = Column(Float, default=0.0)
    odds_score = Column(Float, default=0.0)
    form_score = Column(Float, default=0.0)
    narrative_score = Column(Float, default=0.0)
    reasons_json = Column(String, default="[]") # JSON list of narrative explanations
    
    tournament = relationship("Tournament", back_populates="fixtures")
    home_team = relationship("Team", foreign_keys=[home_team_id])
    away_team = relationship("Team", foreign_keys=[away_team_id])
    winner_team = relationship("Team", foreign_keys=[winner_id])
    
    odds_history = relationship("FixtureOdds", back_populates="fixture", cascade="all, delete-orphan")
    player_stats = relationship("PlayerMatchStat", back_populates="fixture", cascade="all, delete-orphan")

    @property
    def latest_odds(self):
        """Newest bookmaker row, else newest model row, else DEFAULT_ODDS."""
        if self.odds_history:
            return max(
                self.odds_history,
                key=lambda o: (o.source == ODDS_SOURCE_BOOKMAKER, o.id),
            )
        return DEFAULT_ODDS

class FixtureOdds(Base):
    __tablename__ = "fixture_odds"
    
    id = Column(Integer, primary_key=True, index=True)
    fixture_id = Column(Integer, ForeignKey("fixtures.id", ondelete="CASCADE"), nullable=False, index=True)
    recorded_at = Column(DateTime, nullable=False, index=True)
    odds_home = Column(Float, nullable=False)
    odds_draw = Column(Float, nullable=False)
    odds_away = Column(Float, nullable=False)
    source = Column(
        String,
        nullable=False,
        default=ODDS_SOURCE_MODEL,
        server_default=ODDS_SOURCE_MODEL,
    )

    fixture = relationship("Fixture", back_populates="odds_history")

class PlayerMatchStat(Base):
    __tablename__ = "player_match_stats"
    
    id = Column(Integer, primary_key=True, index=True)
    fixture_id = Column(Integer, ForeignKey("fixtures.id", ondelete="CASCADE"), nullable=False, index=True)
    player_id = Column(Integer, ForeignKey("players.id", ondelete="CASCADE"), nullable=False, index=True)
    rating_score = Column(Float, default=0.0)
    
    # Specific player metrics
    goals = Column(Integer, default=0)
    assists = Column(Integer, default=0)
    minutes_played = Column(Integer, default=0)
    passes_completed = Column(Integer, default=0)
    tackles_made = Column(Integer, default=0)
    yellow_cards = Column(Integer, default=0)
    red_cards = Column(Integer, default=0)
    
    # Extensible metrics JSON field
    stats_json = Column(String, nullable=True) # for saves, fouls, clean sheets, etc.
    
    fixture = relationship("Fixture", back_populates="player_stats")
    player = relationship("Player", back_populates="match_stats")

class EloHistory(Base):
    __tablename__ = "elo_history"
    
    id = Column(Integer, primary_key=True, index=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    recorded_at = Column(DateTime, nullable=False, index=True)
    elo_rating = Column(Integer, nullable=False)
    
    team = relationship("Team", back_populates="elo_history")

class FixtureDependency(Base):
    __tablename__ = "fixture_dependencies"
    
    id = Column(Integer, primary_key=True)
    source_fixture_id = Column(Integer, ForeignKey("fixtures.id", ondelete="CASCADE"), index=True)
    target_fixture_id = Column(Integer, ForeignKey("fixtures.id", ondelete="CASCADE"), index=True)
    slot = Column(String)         # "home" | "away"
    result_type = Column(String)  # "winner" | "loser"

class ExternalTeamMapping(Base):
    __tablename__ = "external_team_mappings"
    
    __table_args__ = (
        UniqueConstraint("provider_name", "external_id", name="uq_external_team_mapping"),
    )
    
    id = Column(Integer, primary_key=True, index=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_name = Column(String, nullable=False, index=True)
    external_id = Column(String, nullable=False, index=True)
    
    team = relationship("Team", back_populates="external_mappings")

# Loaded with the team, so badge_url costs no query per team. min() because a merged club can have
# two ids; FILTER instead of WHERE because SQLite would otherwise scan every football_api row per team.
Team.football_api_id = column_property(
    select(func.min(ExternalTeamMapping.external_id).filter(ExternalTeamMapping.provider_name == "football_api"))
    .where(ExternalTeamMapping.team_id == Team.id)
    .correlate_except(ExternalTeamMapping)
    .scalar_subquery()
)

class ExternalCompetitionMapping(Base):
    __tablename__ = "external_competition_mappings"
    
    __table_args__ = (
        UniqueConstraint("provider_name", "external_id", name="uq_external_competition_mapping"),
    )
    
    id = Column(Integer, primary_key=True, index=True)
    competition_id = Column(Integer, ForeignKey("competitions.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_name = Column(String, nullable=False, index=True)
    external_id = Column(String, nullable=False, index=True)
    
    competition = relationship("Competition", back_populates="external_mappings")

def check_schema():
    """Check at startup that the migrations have run. Only migrations change the schema.

    A missing table stops the app. A missing column is printed as a warning,
    because it breaks only the pages that read that table.
    """
    found = {table: {c["name"] for c in columns} for (_, table), columns in inspect(engine).get_multi_columns().items()}
    fix = "Run `python predeploy.py` to create or update the schema, then start the app again."

    missing_tables = sorted(Base.metadata.tables.keys() - found.keys())
    if missing_tables:
        raise RuntimeError(f"The database is missing these tables: {', '.join(missing_tables)}. {fix}")

    missing_columns = [
        f"{table.name}.{column.name}"
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if column.name not in found[table.name]
    ]
    if missing_columns:
        print(f"WARNING: the database is missing these columns: {', '.join(missing_columns)}. {fix}")

def open_session() -> Session:
    """Open a session, which the caller closes. All app code opens its sessions here.

    SessionLocal is looked up at call time, so tests/conftest.py points every
    caller at the test database by replacing it on this module.
    """
    return SessionLocal()

def get_db():
    db = open_session()
    try:
        yield db
    finally:
        db.close()
