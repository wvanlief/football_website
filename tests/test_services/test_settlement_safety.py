"""Settlement is safe, idempotent and never skipped (#217).

Each test reproduces a reported failure, checks the fix, and covers one
adjacent case. Streaks are derived from stored results, so settling the same
result again cannot double-count, and nothing needs to remember whether a row
was already settled.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.database import Competition, Fixture, Team, Tournament
from backend.services.ingestion.fixture_upserter import FixtureUpserter
from backend.services.lifecycle import finish_fixture
from backend.services.providers.football_data import apply_matches_to_existing_fixtures
from backend.services.seeder import seed
from backend.services.standings import recalculate_team_streaks
from backend.services.updater import _write_live_score

KICKOFF = datetime(2026, 9, 12, 14, 0, tzinfo=timezone.utc)
WC_JSON = Path("backend/data/world_cup_2026.json")


def _league(db, name="Premier League"):
    comp = Competition(name=name, type="League", format_engine="league")
    db.add(comp)
    db.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db.add(tourney)
    db.flush()
    return comp, tourney


def _teams(db, *names):
    teams = [Team(name=name, elo=1700) for name in names]
    db.add_all(teams)
    db.flush()
    return teams


def _fixture(db, tourney, home, away, *, kickoff=KICKOFF, status="Scheduled",
             home_score=None, away_score=None, api_id=None):
    fixture = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        api_id=api_id,
        stage="Regular Season",
        status=status,
        home_score=home_score,
        away_score=away_score,
        date_utc=kickoff,
    )
    db.add(fixture)
    db.flush()
    return fixture


def _payload(api_id, home, away, *, status="Finished", home_score=None, away_score=None,
             kickoff=KICKOFF):
    return {
        "api_id": api_id,
        "home_team": home,
        "away_team": away,
        "date_utc": kickoff,
        "stage": "Regular Season",
        "status": status,
        "home_score": home_score,
        "away_score": away_score,
    }


def _streaks(db, team):
    db.refresh(team)
    return team.win_streak, team.draw_streak, team.loss_streak


def _fd_match(match_id, home, away, home_goals, away_goals, kickoff=KICKOFF):
    return {
        "id": match_id,
        "utcDate": kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "FINISHED",
        "homeTeam": {"name": home.name},
        "awayTeam": {"name": away.name},
        "score": {"fullTime": {"home": home_goals, "away": away_goals}},
    }


# --- A Finished status without a score must not abort the batch -------------


def test_finished_payload_without_a_score_is_skipped_and_reported(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea, spurs, villa = _teams(db_session, "Arsenal", "Chelsea", "Spurs", "Villa")
    no_score = _fixture(db_session, tourney, arsenal, chelsea, api_id="fd_1")
    db_session.commit()

    result = FixtureUpserter().upsert_fixtures(db_session, tourney, [
        _payload("fd_1", arsenal, chelsea),
        _payload("fd_2", spurs, villa, home_score=2, away_score=0),
    ])
    db_session.commit()

    assert result.unsettled == [no_score.id]
    db_session.refresh(no_score)
    assert no_score.status == "Scheduled"
    assert (no_score.home_score, no_score.away_score, no_score.winner_id) == (None, None, None)

    settled = db_session.query(Fixture).filter_by(api_id="fd_2").one()
    assert settled.status == "Finished"
    assert settled.winner_id == spurs.id
    assert _streaks(db_session, spurs) == (1, 0, 0)
    assert _streaks(db_session, villa) == (0, 0, 1)


def test_new_finished_payload_with_one_score_is_not_stored_as_finished(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea = _teams(db_session, "Arsenal", "Chelsea")

    result = FixtureUpserter().upsert_fixtures(db_session, tourney, [
        _payload("fd_3", arsenal, chelsea, home_score=1, away_score=None),
    ])
    db_session.commit()

    fixture = db_session.query(Fixture).filter_by(api_id="fd_3").one()
    assert result.created == 1
    assert result.unsettled == [fixture.id]
    assert fixture.status != "Finished"
    assert fixture.winner_id is None
    assert _streaks(db_session, arsenal) == (0, 0, 0)


# --- Re-ingesting a result must not double-count streaks ---------------------


def test_reingesting_a_finished_result_does_not_double_count_streaks(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea = _teams(db_session, "Arsenal", "Chelsea")
    upserter = FixtureUpserter()
    payload = _payload("fd_10", arsenal, chelsea, home_score=2, away_score=1)

    upserter.upsert_fixtures(db_session, tourney, [payload])
    db_session.commit()
    first = (_streaks(db_session, arsenal), _streaks(db_session, chelsea))

    upserter.upsert_fixtures(db_session, tourney, [payload])
    upserter.upsert_fixtures(db_session, tourney, [payload])
    db_session.commit()

    assert first == ((1, 0, 0), (0, 0, 1))
    assert (_streaks(db_session, arsenal), _streaks(db_session, chelsea)) == first


def test_corrected_score_replaces_the_old_result_in_streaks(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea = _teams(db_session, "Arsenal", "Chelsea")
    upserter = FixtureUpserter()

    upserter.upsert_fixtures(db_session, tourney, [
        _payload("fd_11", arsenal, chelsea, home_score=2, away_score=1),
    ])
    upserter.upsert_fixtures(db_session, tourney, [
        _payload("fd_11", arsenal, chelsea, home_score=1, away_score=1),
    ])
    db_session.commit()

    assert _streaks(db_session, arsenal) == (0, 1, 0)
    assert _streaks(db_session, chelsea) == (0, 1, 0)


def test_streak_counts_consecutive_results_by_kickoff_not_settle_order(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea, spurs = _teams(db_session, "Arsenal", "Chelsea", "Spurs")
    later = _fixture(db_session, tourney, arsenal, spurs, kickoff=KICKOFF + timedelta(days=7))
    earlier = _fixture(db_session, tourney, arsenal, chelsea)

    finish_fixture(later, 3, 0, db_session, update_standings=False)
    finish_fixture(earlier, 1, 0, db_session, update_standings=False)
    finish_fixture(later, 3, 0, db_session, update_standings=False)
    db_session.commit()

    assert _streaks(db_session, arsenal) == (2, 0, 0)
    assert _streaks(db_session, chelsea) == (0, 0, 1)
    assert _streaks(db_session, spurs) == (0, 0, 1)


# --- The daily sync settles rows the live poll marked Finished --------------


def test_daily_sync_settles_a_match_the_live_poll_marked_finished(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea = _teams(db_session, "Arsenal", "Chelsea")
    fixture = _fixture(db_session, tourney, arsenal, chelsea, status="Live", api_id="fd_4242")
    assert _write_live_score(fixture, "Finished", 3, 1) == "finished"
    db_session.commit()
    assert fixture.winner_id is None

    updated, finished = apply_matches_to_existing_fixtures(
        db_session, [_fd_match(4242, arsenal, chelsea, 3, 1)], tournament_id=tourney.id
    )
    db_session.commit()

    assert (updated, finished) == (0, 1)
    db_session.refresh(fixture)
    assert (fixture.status, fixture.home_score, fixture.away_score) == ("Finished", 3, 1)
    assert fixture.winner_id == arsenal.id
    assert _streaks(db_session, arsenal) == (1, 0, 0)
    assert _streaks(db_session, chelsea) == (0, 0, 1)


def test_repeated_daily_sync_does_not_double_count_streaks(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea = _teams(db_session, "Arsenal", "Chelsea")
    _fixture(db_session, tourney, arsenal, chelsea, api_id="fd_4343")
    db_session.commit()
    match = _fd_match(4343, arsenal, chelsea, 0, 2)

    for _ in range(3):
        apply_matches_to_existing_fixtures(db_session, [match], tournament_id=tourney.id)
        db_session.commit()

    assert _streaks(db_session, arsenal) == (0, 0, 1)
    assert _streaks(db_session, chelsea) == (1, 0, 0)


def test_daily_sync_skips_a_finished_match_without_a_score(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea = _teams(db_session, "Arsenal", "Chelsea")
    fixture = _fixture(db_session, tourney, arsenal, chelsea, api_id="fd_4444")
    db_session.commit()
    match = _fd_match(4444, arsenal, chelsea, None, None)

    assert apply_matches_to_existing_fixtures(
        db_session, [match], tournament_id=tourney.id
    ) == (0, 0)
    db_session.refresh(fixture)
    assert fixture.status == "Scheduled"
    assert fixture.winner_id is None


# --- The bulk streak replay ignores Finished rows without a score ------------


def test_streak_replay_ignores_a_finished_row_without_a_score(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea, spurs = _teams(db_session, "Arsenal", "Chelsea", "Spurs")
    _fixture(db_session, tourney, arsenal, chelsea, status="Finished", home_score=2, away_score=0)
    _fixture(db_session, tourney, arsenal, chelsea, status="Finished",
             kickoff=KICKOFF + timedelta(days=7))
    _fixture(db_session, tourney, spurs, arsenal, status="Finished", home_score=1, away_score=1,
             kickoff=KICKOFF + timedelta(days=14))
    db_session.commit()

    recalculate_team_streaks(db_session)

    assert _streaks(db_session, arsenal) == (0, 1, 0)
    assert _streaks(db_session, chelsea) == (0, 0, 1)
    assert _streaks(db_session, spurs) == (0, 1, 0)


def test_streak_replay_matches_per_settle_streaks(db_session):
    _comp, tourney = _league(db_session)
    arsenal, chelsea = _teams(db_session, "Arsenal", "Chelsea")
    for day, (home_goals, away_goals) in enumerate([(1, 0), (2, 0), (0, 0)]):
        fixture = _fixture(db_session, tourney, arsenal, chelsea, kickoff=KICKOFF + timedelta(days=day))
        finish_fixture(fixture, home_goals, away_goals, db_session, update_standings=False)
    db_session.commit()
    per_settle = (_streaks(db_session, arsenal), _streaks(db_session, chelsea))

    recalculate_team_streaks(db_session)
    db_session.commit()

    assert per_settle == ((0, 1, 0), (0, 1, 0))
    assert (_streaks(db_session, arsenal), _streaks(db_session, chelsea)) == per_settle


# --- The seeder does not invent streaks --------------------------------------


def _static_elo(monkeypatch):
    static_elo = json.loads(WC_JSON.read_text(encoding="utf-8"))["elo_ratings"]
    monkeypatch.setattr("backend.services.seeder.fetch_current_elo_ratings", lambda: dict(static_elo))


def _reasons(db, home_name):
    home = db.query(Team).filter_by(name=home_name).one()
    fixture = db.query(Fixture).filter_by(home_team_id=home.id).one()
    return json.loads(fixture.reasons_json)


def test_world_cup_seed_does_not_invent_win_streaks(db_session, monkeypatch):
    _static_elo(monkeypatch)

    assert seed(db_session, {"kind": "world_cup"}).status == "success"

    spain = db_session.query(Team).filter_by(name="Spain").one()
    assert _streaks(db_session, spain) == (0, 0, 0)
    for home_name in ("Spain", "England"):
        assert not any("win streak" in reason for reason in _reasons(db_session, home_name))


def test_reseeding_keeps_the_streak_from_real_results(db_session, monkeypatch):
    _static_elo(monkeypatch)
    assert seed(db_session, {"kind": "world_cup"}).status == "success"
    spain = db_session.query(Team).filter_by(name="Spain").one()
    spain_match = db_session.query(Fixture).filter_by(home_team_id=spain.id).one()
    finish_fixture(spain_match, 2, 0, db_session)
    db_session.commit()

    assert seed(db_session, {"kind": "world_cup"}).status == "success"

    assert _streaks(db_session, spain) == (1, 0, 0)
    for home_name in ("Spain", "England"):
        assert not any("win streak" in reason for reason in _reasons(db_session, home_name))
