"""Regression tests for #48: odds are looked up with a fixed number of queries.

Covers A9 (the once-a-day check loaded every odds row of the fixture) and L3
(``latest_odds`` ran one query per fixture on the team page, the group page and
knockout propagation).
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from backend.crud import fixture as crud_fixture
from backend.database import DEFAULT_ODDS, Base, Fixture, FixtureDependency, FixtureOdds
from backend.services import feed_builder, queries
from backend.services.ingestion import fixture_upserter
from backend.services.ingestion.fixture_identity import as_utc
from backend.services.ingestion.fixture_upserter import FixtureUpserter
from backend.services.knockout import propagate_knockout_fixtures
from tests.factories import FROZEN_NOW, cup, fixture, league, membership, reported_match, team, tournament

MIDNIGHT = datetime(2026, 6, 15)  # Naive UTC, like recorded_at.
TICK = timedelta(microseconds=1)
BOOKMAKER = {"home": 1.9, "draw": 3.4, "away": 4.1}


def _odds_selects(db, action) -> tuple[list, object]:
    """The odds queries ``action`` runs when the session holds no loaded data, and its result."""
    db.commit()
    db.expire_all()
    seen = []

    def listener(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT") and "fixture_odds" in statement:
            seen.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        result = action()
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    return seen, result


def _add_odds(db, row, recorded_at=MIDNIGHT, source="elo_model", prices=(2.5, 4.2, 2.6)):
    home, draw, away = prices
    db.add(FixtureOdds(
        fixture_id=row.id, recorded_at=recorded_at, source=source,
        odds_home=home, odds_draw=draw, odds_away=away,
    ))
    db.flush()


def _add_bookmaker_then_model_odds(db, row):
    _add_odds(db, row, MIDNIGHT - timedelta(days=3), "bookmaker", tuple(BOOKMAKER.values()))
    _add_odds(db, row)


# A9: at most one model row per UTC day, asked of the database.

@pytest.fixture(params=["sqlite", "postgres"])
def any_db(request):
    if request.param == "sqlite":
        yield request.getfixturevalue("db_session")
        return
    engine = request.getfixturevalue("postgres")
    Base.metadata.create_all(engine)
    with sessionmaker(autoflush=False, bind=engine)() as db:
        yield db


@pytest.fixture
def clock(monkeypatch):
    """Set the upserter's clock to a naive UTC time."""
    def set_to(moment):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.replace(tzinfo=timezone.utc).astimezone(tz)

        monkeypatch.setattr(fixture_upserter, "datetime", Clock)

    return set_to


def _match(db):
    season = tournament(db, league(db))
    return season, fixture(db, season, team(db, "Home", 1800), team(db, "Away", 1700), stamp="1")


def _recorded(db, row):
    db.flush()
    return [when for when, in db.query(FixtureOdds.recorded_at)
            .filter(FixtureOdds.fixture_id == row.id).order_by(FixtureOdds.id)]


@pytest.mark.parametrize("recorded_at, adds_a_row", [
    (MIDNIGHT - TICK, True),
    (MIDNIGHT, False),
    (MIDNIGHT + timedelta(days=1) - TICK, False),
    (MIDNIGHT + timedelta(days=1), True),
], ids=["just before today", "start of today", "end of today", "start of tomorrow"])
@pytest.mark.parametrize("source", ["elo_model", "bookmaker"])
def test_any_row_of_the_utc_day_prevents_a_second_one(any_db, clock, recorded_at, adds_a_row, source):
    _, row = _match(any_db)
    _add_odds(any_db, row, recorded_at, source)
    now = MIDNIGHT + timedelta(hours=12)
    clock(now)

    assert FixtureUpserter()._ensure_fixture_odds(any_db, row) is adds_a_row
    any_db.commit()

    assert _recorded(any_db, row) == [recorded_at] + [now] * adds_a_row


def test_upserts_around_midnight_record_one_row_per_day(any_db, clock):
    season, row = _match(any_db)
    match = reported_match("1", row.home_team, row.away_team, as_utc(row.date_utc), stage=row.stage)
    upserter = FixtureUpserter()

    for moment in (MIDNIGHT - 2 * TICK, MIDNIGHT - TICK, MIDNIGHT, MIDNIGHT + TICK):
        clock(moment)
        upserter.upsert_fixture(any_db, season, match)  # No commit in between.

    assert _recorded(any_db, row) == [MIDNIGHT - 2 * TICK, MIDNIGHT]


def test_daily_check_runs_one_query_and_loads_no_odds_rows(db_session, clock):
    db = db_session
    _, row = _match(db)
    for days in range(30):
        _add_odds(db, row, MIDNIGHT - timedelta(days=days))
    clock(MIDNIGHT)
    row_id = row.id
    db.commit()
    db.expunge_all()
    loaded = []
    listener = lambda target, context: loaded.append(target.id)  # noqa: E731
    event.listen(FixtureOdds, "load", listener)
    try:
        seen, added = _odds_selects(
            db, lambda: FixtureUpserter()._ensure_fixture_odds(db, db.get(Fixture, row_id))
        )
    finally:
        event.remove(FixtureOdds, "load", listener)

    assert added is False
    assert len(seen) == 1
    assert loaded == []


def test_new_row_shows_in_an_odds_history_that_was_already_read(db_session, clock):
    _, row = _match(db_session)
    clock(MIDNIGHT)
    assert row.latest_odds is DEFAULT_ODDS

    assert FixtureUpserter()._ensure_fixture_odds(db_session, row)

    assert [odds.source for odds in row.odds_history] == ["elo_model"]
    assert row.latest_odds is row.odds_history[0]


# L3: a list of 50 fixtures costs as many odds queries as a list of 5.

def _feed(db, season_id):
    return feed_builder.build_fixtures_feed_cache(db, now=FROZEN_NOW)["fixtures"]


def _tournament_fixtures(db, season_id):
    return queries.get_grouped_fixtures(db, "UTC", tournament_id=season_id, now=FROZEN_NOW)["tomorrow"]


def _global_hot_list(db, season_id):
    if os.path.exists(feed_builder.CACHE_FILE_PATH):
        os.remove(feed_builder.CACHE_FILE_PATH)
    return queries.get_recommended_fixtures(db, "UTC", now=FROZEN_NOW)


def _tournament_hot_list(db, season_id):
    return queries.get_recommended_fixtures(db, "UTC", tournament_id=season_id, now=FROZEN_NOW)


def _team_page(db, season_id):
    return queries.get_country_details(db, "Hub", "UTC", tournament_id=season_id)["future_matches"]


def _league_page(db, season_id):
    return queries.get_group_details(db, "standings", "UTC", tournament_id=season_id)["fixtures"]


def _calendar(db, season_id):
    return queries.get_calendar_fixtures(
        db, "UTC", tournament_id=season_id, start_date_str="2026-06-01", end_date_str="2026-12-31"
    )


def _season(db):
    season = tournament(db, league(db))
    clubs = [team(db, name) for name in ("Hub", *(f"Club {i}" for i in range(10)))]
    for club in clubs:
        membership(db, season, club)
    return season, clubs


def _add_matches(db, season, clubs, count, days_ahead=1):
    """``count`` matches of the first club on one day, each with two odds rows."""
    hub, *others = clubs
    for i in range(count):
        row = fixture(
            db, season, hub, others[i % len(others)], stage="Regular Season", watchability_score=80.0,
            kickoff=MIDNIGHT + timedelta(days=days_ahead, minutes=20 * i),
        )
        _add_bookmaker_then_model_odds(db, row)


OFF_SEASON = 90  # Days ahead: outside the feed window, so its fallback query supplies the list.


@pytest.mark.parametrize("read, days_ahead", [
    (_feed, 1),
    (_feed, OFF_SEASON),
    (_global_hot_list, 1),
    (_tournament_hot_list, 1),
    (_tournament_hot_list, OFF_SEASON),
    (_tournament_fixtures, 1),
    (_team_page, 1),
    (_league_page, 1),
])
def test_odds_queries_do_not_grow_with_the_list(db_session, read, days_ahead):
    db = db_session
    season, clubs = _season(db)
    season_id = season.id
    _add_matches(db, season, clubs, 5, days_ahead)
    few, five = _odds_selects(db, lambda: read(db, season_id))
    _add_matches(db, season, clubs, 45, days_ahead)
    many, fifty = _odds_selects(db, lambda: read(db, season_id))

    assert (len(five), len(fifty)) == (5, 50)
    assert len(few) == len(many) == 1
    # The older bookmaker row beats the newer model row.
    assert [row["odds"] for row in fifty] == [BOOKMAKER] * 50


def test_calendar_reads_no_odds(db_session):
    db = db_session
    season, clubs = _season(db)
    season_id = season.id
    _add_matches(db, season, clubs, 50)

    seen, rows = _odds_selects(db, lambda: _calendar(db, season_id))

    assert len(rows) == 50
    assert seen == []


def test_group_of_a_cup_loads_odds_once(db_session):
    """Its table also asks for the group's fixtures once per team, and needs no odds."""
    db = db_session
    season = tournament(db, cup(db, format_engine="group_knockout"))
    clubs = [team(db, name) for name in "ABCD"]
    for club in clubs:
        membership(db, season, club, group_name="A")
    pairs = [(home, away) for home in clubs for away in clubs if home is not away]
    for home, away in pairs:
        row = fixture(db, season, home, away, stage="Group Stage", status="Finished", home_score=1, away_score=0)
        _add_bookmaker_then_model_odds(db, row)
    season_id = season.id

    seen, page = _odds_selects(db, lambda: queries.get_group_details(db, "A", "UTC", tournament_id=season_id))

    assert [row["odds"] for row in page["fixtures"]] == [BOOKMAKER] * len(pairs)
    assert len(seen) == 1


def test_group_fixtures_leave_odds_out_unless_asked(db_session):
    db = db_session
    season, clubs = _season(db)
    season_id, names = season.id, [club.name for club in clubs]
    _add_matches(db, season, clubs, 5)

    seen, rows = _odds_selects(db, lambda: crud_fixture.get_fixtures_for_group(db, names, tournament_id=season_id))

    assert len(rows) == 5
    assert seen == []


def test_propagation_loads_the_odds_of_all_its_targets_at_once(db_session):
    db = db_session
    comp = cup(db)

    def add_ties(name, count):
        season = tournament(db, comp, name)
        for i in range(count):
            a, b, c = (team(db, f"{name} {side}{i}", 1700) for side in "ABC")
            source = fixture(db, season, a, b, stage="Semi-final", status="Finished", home_score=1, away_score=0,
                             kickoff=FROZEN_NOW - timedelta(days=2))
            target = Fixture(tournament_id=season.id, stage="Final", status="Scheduled", away_team_id=c.id,
                             date_utc=FROZEN_NOW.replace(tzinfo=None) + timedelta(days=9))
            db.add(target)
            db.flush()
            db.add(FixtureDependency(source_fixture_id=source.id, target_fixture_id=target.id,
                                     slot="home", result_type="winner"))
            _add_bookmaker_then_model_odds(db, target)
        return season.id

    add_ties("2024/25", 2)
    few, _ = _odds_selects(db, lambda: propagate_knockout_fixtures(db, now=FROZEN_NOW))
    season_id = add_ties("2025/26", 12)
    many, _ = _odds_selects(db, lambda: propagate_knockout_fixtures(db, now=FROZEN_NOW))

    assert len(few) == len(many) == 1
    finals = db.query(Fixture).filter_by(tournament_id=season_id, stage="Final").all()
    assert all(row.home_team_id and row.watchability_score > 0 for row in finals)
    # The bookmaker row, the old model row, and one new model row for the pairing.
    assert [len(row.odds_history) for row in finals] == [3] * 12
