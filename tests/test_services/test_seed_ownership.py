"""#228: which rows and fields a seed may write, and what an aborted seed leaves behind."""
from datetime import datetime, timezone

import pytest

import backend.services.seeder as seeder
from backend.database import (
    Base, Competition, EloHistory, ExternalTeamMapping, Fixture, FixtureOdds, Team, Tournament, TournamentTeam,
)
from backend.services.ingestion.engine import IngestionEngine
from backend.services.ingestion.fixture_upserter import FixtureUpserter
from backend.services.ingestion.preflight import IngestionAborted
from backend.services.ingestion.season import is_outside_season
from backend.services.providers.football_data import FootballDataProvider


def _match(match_id, kickoff, home="Arsenal", away="Chelsea"):
    return {
        "id": match_id, "utcDate": kickoff, "status": "TIMED", "stage": "REGULAR_SEASON", "matchday": 1,
        "homeTeam": {"id": f"{home}-id", "name": home}, "awayTeam": {"id": f"{away}-id", "name": away},
    }


@pytest.fixture
def provider(monkeypatch, tmp_path):
    """Football-Data.org with one Premier League match, unless a test replaces it."""
    data = {"matches": [_match(1, "2026-08-22T14:00:00Z")], "teams": []}
    monkeypatch.setenv("FOOTBALL_DATA_ORG_KEY", "test-key")
    monkeypatch.setattr(FootballDataProvider, "fetch_fixtures", lambda *args, **kwargs: list(data["matches"]))
    monkeypatch.setattr(FootballDataProvider, "fetch_teams", lambda *args, **kwargs: list(data["teams"]))
    monkeypatch.setattr(seeder, "fetch_clubelo_ratings", lambda: {})
    monkeypatch.setattr("backend.services.feed_builder.CACHE_FILE_PATH", str(tmp_path / "feed.json"))
    return data


def _stored(db, season="2026/27", status="Active", name="Premier League", **fields):
    comp = db.query(Competition).filter_by(name=name).first()
    if comp is None:
        comp = Competition(name=name, type="League", format_engine="league", **fields)
        db.add(comp)
        db.flush()
    tournament = Tournament(competition_id=comp.id, season_name=season, status=status)
    db.add(tournament)
    db.commit()
    return comp, tournament


def _every_row(db):
    return {
        table.name: sorted(map(repr, db.execute(table.select()).fetchall()))
        for table in Base.metadata.sorted_tables
    }


def _statuses(db):
    db.expire_all()
    return {t.season_name: t.status for t in db.query(Tournament).all()}


# --- tournament status --------------------------------------------------------

def test_reseeding_a_completed_tournament_leaves_it_completed(db_session, provider):
    _stored(db_session, status="Completed")

    IngestionEngine().seed_competition(db_session, "Premier League", season="2026/27")

    assert _statuses(db_session) == {"2026/27": "Completed"}
    assert db_session.query(Fixture).count() == 1


def test_a_new_season_completes_only_the_older_ones(db_session, provider):
    _stored(db_session, season="2025/26")
    _stored(db_session, season="2027/28")

    IngestionEngine().seed_competition(db_session, "Premier League", season="2026/27")

    assert _statuses(db_session) == {"2025/26": "Completed", "2026/27": "Active", "2027/28": "Active"}


def test_a_new_season_without_fixtures_leaves_the_running_one_active(db_session, provider, monkeypatch):
    """Seeded before the calendar is out: completing 2026/27 would stop its updates."""
    _stored(db_session, season="2026/27")
    provider["matches"] = []
    engine = IngestionEngine()
    monkeypatch.setattr(engine.openfootball_provider, "fetch_fixtures", lambda *args: [])
    monkeypatch.setattr(engine.tsdb_provider, "fetch_fixtures", lambda *args, **kwargs: [])

    engine.seed_competition(db_session, "Premier League", season="2027/28", api_season=2027)

    assert _statuses(db_session) == {"2026/27": "Active", "2027/28": "Active"}


def test_reseeding_a_season_changes_no_other_season(db_session, provider):
    _stored(db_session, season="2025/26")
    _stored(db_session, season="2026/27", status="Completed")

    IngestionEngine().seed_competition(db_session, "Premier League", season="2026/27")

    assert _statuses(db_session) == {"2025/26": "Active", "2026/27": "Completed"}


def test_a_calendar_year_season_does_not_complete_the_split_season_it_starts_in(db_session, provider):
    """`seed-competition --season 2026` creates "2026" next to the running "2026/27"."""
    _stored(db_session, season="2026/27")

    IngestionEngine().seed_competition(db_session, "Premier League", season="2026")

    assert _statuses(db_session) == {"2026/27": "Active", "2026": "Active"}


# --- competition fields -------------------------------------------------------

def test_world_cup_reseed_keeps_status_and_competition_fields(db_session, monkeypatch):
    monkeypatch.setattr(seeder, "fetch_current_elo_ratings", lambda: {})
    monkeypatch.setattr(seeder, "update_odds_from_api", lambda *args, **kwargs: None)
    seeder.seed_database(db_session)
    comp = db_session.query(Competition).one()
    assert (comp.home_advantage_elo, comp.neutral_venue) == (0, True)
    comp.home_advantage_elo, comp.neutral_venue, comp.badge = 40, False, "🏆"
    comp.type, comp.format_engine, comp.relegation_spots = "Cup", "cup", 1
    comp.odds_api_sport_key = "old_key"
    db_session.query(Tournament).one().status = "Completed"
    db_session.commit()

    seeder.seed_database(db_session)

    db_session.expire_all()
    assert (comp.home_advantage_elo, comp.neutral_venue, comp.badge) == (40, False, "🏆")
    assert (comp.type, comp.format_engine, comp.relegation_spots) == ("Cup", "cup", 1)
    assert comp.odds_api_sport_key == "soccer_fifa_world_cup"
    assert _statuses(db_session) == {"2026": "Completed"}


def test_league_reseed_updates_only_the_provider_keys(db_session, provider):
    comp, _ = _stored(db_session, api_league_id=1, odds_api_sport_key="kept", home_advantage_elo=77, badge="🦁")

    IngestionEngine().seed_competition(
        db_session, "Premier League", season="2026/27", api_league_id=39, home_advantage_elo=100, badge="⚽"
    )

    db_session.expire_all()
    assert (comp.api_league_id, comp.odds_api_sport_key) == (39, "kept")
    assert (comp.home_advantage_elo, comp.badge) == (77, "🦁")


# --- aborted seeds ------------------------------------------------------------

def _league_that_will_abort(db, provider):
    """Ten stamped matches against one fetched, with work waiting for every step of a seed."""
    comp, tournament = _stored(db, status="Completed", home_advantage_elo=77, badge="🦁")
    _stored(db, season="2025/26")
    alias, canonical = Team(name="Man City", team_type="Club"), Team(name="Manchester City", team_type="Club")
    db.add_all([alias, canonical])
    db.flush()
    db.add(TournamentTeam(tournament_id=tournament.id, team_id=alias.id))
    db.add_all(
        Fixture(tournament_id=tournament.id, api_id=f"fd_{i}", stage="Regular Season", status="Scheduled",
                date_utc=datetime(2026, 9, 1 + i, tzinfo=timezone.utc))
        for i in range(10)
    )
    db.commit()
    provider["teams"] = [{"id": 5, "name": "New Club", "shortName": "New Club", "crest": "https://x/5.png"}]


def test_an_aborted_seed_leaves_every_table_as_it_was(db_session, provider):
    _league_that_will_abort(db_session, provider)
    before = _every_row(db_session)

    with pytest.raises(IngestionAborted):
        seeder.seed_single_competition(db_session, league_id=39)

    assert _every_row(db_session) == before


def test_seed_all_does_not_commit_an_aborted_seed_with_the_next_one(db_session, provider, monkeypatch):
    _league_that_will_abort(db_session, provider)
    monkeypatch.setattr(seeder, "seed_database", lambda db: None)
    monkeypatch.setattr(seeder, "DEFAULT_LEAGUES_TO_SEED", [seeder.DEFAULT_LEAGUES_BY_ID[39]])
    before = _every_row(db_session)

    details = seeder.seed_all_default_competitions(db_session)
    db_session.commit()

    assert details["Premier League"].startswith("Error: Aborting ingestion")
    assert _every_row(db_session) == before


def test_an_aborted_seed_forgets_the_league_id_the_fetch_linked(db_session, provider, monkeypatch):
    """The TheSportsDB fetch stores its league id before the pre-flight check runs."""
    _league_that_will_abort(db_session, provider)
    provider["matches"] = []
    engine = IngestionEngine()
    monkeypatch.setattr(engine.openfootball_provider, "fetch_fixtures", lambda *args: [])
    monkeypatch.setattr(engine.tsdb_provider, "call_api", lambda *args, **kwargs: {"events": []})
    before = _every_row(db_session)

    with pytest.raises(IngestionAborted):
        engine.seed_competition(db_session, "Premier League", season="2026/27")

    assert _every_row(db_session) == before


def test_a_seed_stores_teams_and_fixtures_together(db_session, provider):
    provider["teams"] = [{"id": 5, "name": "New Club", "shortName": "New Club", "crest": "https://x/5.png"}]

    seeder.seed_single_competition(db_session, league_id=39)
    db_session.rollback()

    assert db_session.query(Team).filter_by(name="New Club").one().logo_url == "https://x/5.png"
    assert db_session.query(Fixture).count() == 1


# --- the "no deletes" promise -------------------------------------------------

def test_a_seed_that_merges_an_alias_keeps_fixtures_odds_and_ratings(db_session, provider, capsys):
    _, tournament = _stored(db_session)
    alias = Team(name="Man City", team_type="Club", elo=1900)
    canonical = Team(name="Manchester City", team_type="Club", elo=1950)
    other = Team(name="Everton", team_type="Club")
    db_session.add_all([alias, canonical, other])
    db_session.flush()
    when = datetime(2026, 9, 1)
    fixture = Fixture(tournament_id=tournament.id, home_team_id=alias.id, away_team_id=other.id, api_id="fd_7",
                      date_utc=when, stage="Regular Season", status="Scheduled")
    db_session.add(fixture)
    db_session.flush()
    odds = FixtureOdds(fixture_id=fixture.id, recorded_at=when, odds_home=1.5, odds_draw=4, odds_away=6)
    ratings = [EloHistory(team_id=team.id, elo_rating=team.elo, recorded_at=when) for team in (alias, canonical)]
    db_session.add_all([odds, *ratings, ExternalTeamMapping(
        team_id=alias.id, provider_name="football_data", external_id="65")])
    db_session.add_all(TournamentTeam(tournament_id=tournament.id, team_id=t.id) for t in (alias, canonical))
    db_session.commit()
    kept = canonical.id, fixture.id, odds.id, {row.id for row in ratings}

    IngestionEngine().seed_competition(db_session, "Premier League", season="2026/27")

    db_session.expire_all()
    assert db_session.query(Team).filter_by(name="Man City").count() == 0
    assert db_session.get(Fixture, kept[1]).home_team_id == kept[0]
    assert db_session.get(FixtureOdds, kept[2]).fixture_id == kept[1]
    assert {row.id for row in db_session.query(EloHistory).filter_by(team_id=kept[0])} >= kept[3]
    assert db_session.query(ExternalTeamMapping).filter_by(external_id="65").one().team_id == kept[0]
    assert "Merged 'Man City'" in capsys.readouterr().out


# --- lookup -------------------------------------------------------------------

def test_a_league_id_that_is_only_a_primary_key_is_not_found(db_session, provider):
    db_session.add(Competition(id=7777, name="Test Cup", type="Cup", api_league_id=5555))
    db_session.commit()

    with pytest.raises(ValueError, match="7777 not found"):
        seeder.seed_single_competition(db_session, league_id=7777)
    assert seeder.seed_single_competition(db_session, league_id=5555)["competition"] == "Test Cup"


def test_a_new_competition_is_fetched_with_its_catalog_id(db_session, provider, monkeypatch):
    """The fetch runs before the competition exists, so the id comes from the seed."""
    provider["matches"] = []
    engine = IngestionEngine()
    asked = []
    monkeypatch.setattr(engine.openfootball_provider, "fetch_fixtures", lambda *args: [])
    monkeypatch.setattr(engine.football_api_provider, "fetch_fixtures",
                        lambda *args, league_id=None: asked.append(league_id))
    monkeypatch.setattr(engine.highlightly_provider, "fetch_fixtures", lambda *args: [])
    monkeypatch.setattr(engine.tsdb_provider, "fetch_fixtures", lambda *args, **kwargs: [])

    engine.seed_competition(db_session, "Test Cup", season="2026/27", api_league_id=5555)

    assert asked == [5555]


# --- season window ------------------------------------------------------------

NEXT_SEASON = [
    _match(1, "2026-08-21T19:00:00Z"),
    _match(2, "2027-05-30T15:00:00Z", home="Chelsea", away="Arsenal"),
]


def test_a_seed_refuses_fixtures_of_the_next_season(db_session, provider, capsys):
    """#258: the 2026/27 calendar was also stored under 2025/26."""
    _, tournament = _stored(db_session, season="2025/26")
    provider["matches"] = [_match(9, "2026-05-24T15:00:00Z", home="Everton"), *NEXT_SEASON]

    result = IngestionEngine().seed_competition(db_session, "Premier League", season="2025/26", api_season=2025)

    assert [f.api_id for f in db_session.query(Fixture).filter_by(tournament_id=tournament.id)] == ["fd_9"]
    assert (result.created, result.refused) == (1, 2)
    out = capsys.readouterr().out
    assert "refused fd_1 Arsenal v Chelsea on 2026-08-21: outside the Premier League 2025/26 season" in out
    assert "refused fd_2 " in out


def test_an_overlay_refuses_fixtures_of_the_next_season(db_session, provider):
    comp, tournament = _stored(db_session, season="2025/26")
    provider["matches"] = NEXT_SEASON

    IngestionEngine().overlay_from_football_data(db_session, tournament, comp, 2025)

    assert db_session.query(Fixture).count() == 0


def test_a_stored_match_is_not_moved_out_of_its_season(db_session):
    _, tournament = _stored(db_session, season="2025/26")
    kickoff = datetime(2026, 5, 24, 15)
    db_session.add(Fixture(tournament_id=tournament.id, api_id="fd_1", date_utc=kickoff, stage="Regular Season"))
    db_session.commit()

    FixtureUpserter().upsert_fixtures(db_session, tournament, [
        {"api_id": "fd_1", "date_utc": datetime(2026, 8, 21, tzinfo=timezone.utc)},
        {"api_id": "fd_1", "date_utc": None},  # Stored at the current time, which is after this season.
    ])

    assert db_session.query(Fixture).one().date_utc == kickoff


@pytest.mark.parametrize("season, inside, outside", [
    # Qualifying rounds in late June and July, a final in June.
    ("2026/27", ["2026-06-16", "2026-07-07", "2027-06-05", "2027-06-30"], ["2026-06-14", "2027-07-01"]),
    ("2025/2026", ["2025-07-08", "2026-05-30"], ["2026-07-07"]),
    ("1999/00", ["1999-08-07", "2000-05-14"], ["2000-08-19"]),
    # Calendar years: Brazil starts in January, the World Cup ends in July.
    ("2026", ["2026-01-01", "2026-07-19", "2026-12-31"], ["2025-12-31", "2027-01-01"]),
    # Unknown formats say nothing about the kickoff.
    ("2026/29", ["1990-01-01"], []),
    ("Apertura", ["1990-01-01"], []),
    ("", ["1990-01-01"], []),
    (None, ["1990-01-01"], []),
])
def test_season_window(season, inside, outside):
    assert [day for day in inside if is_outside_season(season, datetime.fromisoformat(day))] == []
    assert [day for day in outside if not is_outside_season(season, datetime.fromisoformat(day))] == []


def test_season_window_compares_utc_days():
    assert not is_outside_season("2026", datetime.fromisoformat("2027-01-01T00:30:00+01:00"))
    assert is_outside_season("2026", datetime.fromisoformat("2026-12-31T22:00:00-03:00"))
