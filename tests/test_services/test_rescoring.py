"""Regression tests for #232: re-score only the fixtures that can change.

Covers L11 (a rating change re-scored every fixture in the database), L17
(every seed or overlay re-scored finished matches too) and L12 (propagated
knockout fixtures got made-up odds and no score, from one query per fixture).
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

import backend.services.rescoring as rescoring
from backend import cli
from backend.database import Fixture, FixtureDependency, FixtureOdds
from backend.services import updater
from backend.services.elo import apply_elo_matches, sync_ratings_for_competition
from backend.services.format_adapters import CompetitionSyncAdapter
from backend.services.ingestion.engine import IngestionEngine
from backend.services.ingestion.fixture_upserter import FixtureUpserter
from backend.services.knockout import propagate_knockout_fixtures
from backend.services.lifecycle import finish_fixture
from backend.services.odds import calculate_default_odds
from tests.factories import cup, fixture, league, membership, team, tournament

NOW = datetime.now(timezone.utc).replace(microsecond=0)
STORED = 11.0  # A score no calculation gives, so an untouched row is recognisable.
TIE = "Round of 16"


def _club(db, name, elo=1700):
    row = team(db, name, elo=elo)
    row.team_type = "Club"
    row.form_score = 60.0
    db.flush()
    return row


def _match(db, season, home, away, days, **kwargs):
    kwargs.setdefault("watchability_score", STORED)
    return fixture(db, season, home, away, kickoff=NOW + timedelta(days=days), **kwargs)


def _open_slot(db, season, stage="Quarter-final", days=20, **kwargs):
    row = Fixture(
        tournament_id=season.id, stage=stage, status="Scheduled",
        date_utc=(NOW + timedelta(days=days)).replace(tzinfo=None), **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _link(db, source, target, slot, result_type="winner"):
    db.add(FixtureDependency(
        source_fixture_id=source.id, target_fixture_id=target.id, slot=slot, result_type=result_type
    ))
    db.flush()


def _review(tmp_path, ratings) -> str:
    path = tmp_path / "review.json"
    path.write_text(json.dumps([
        {"api_football_name": name, "clubelo_name": name, "elo": elo, "status": "approved"}
        for name, elo in ratings.items()
    ]), encoding="utf-8")
    return str(path)


def _prices(db, row):
    db.flush()
    rows = db.query(FixtureOdds).filter_by(fixture_id=row.id).order_by(FixtureOdds.id)
    return [(o.odds_home, o.odds_draw, o.odds_away) for o in rows]


def _queries(db, action) -> int:
    seen = []
    listener = lambda *args: seen.append(args[2])  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        action()
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    return len(seen)


# L11: a rating change re-scores the upcoming fixtures of the teams that moved.

def test_apply_elo_matches_rescores_only_upcoming_fixtures_of_moved_teams(db_session, tmp_path):
    db = db_session
    comp = league(db, home_advantage_elo=100)
    season, old_season = tournament(db, comp), tournament(db, comp, "2025/26", status="Completed")
    moved, same, other = _club(db, "Moved"), _club(db, "Same"), _club(db, "Other")
    same.form_score = 60.0  # What a rating of 1700 gives.
    upcoming = [
        _match(db, season, moved, other, 3),
        _match(db, season, other, moved, 4),
        _match(db, season, moved, same, 5, status="Postponed"),
    ]
    untouched = [
        _match(db, season, same, other, 3),
        _match(db, old_season, moved, other, -200, status="Finished", home_score=1, away_score=0),
        _match(db, season, moved, same, -1),
        _match(db, season, same, moved, 0, status="Live"),
    ]
    db.commit()

    assert apply_elo_matches(db, _review(tmp_path, {"Moved": 1850, "Same": 1700}))

    db.expire_all()
    assert all(row.watchability_score not in (0, STORED) for row in upcoming)
    assert [row.watchability_score for row in untouched] == [STORED] * 4
    assert _prices(db, upcoming[0]) == [
        calculate_default_odds(1850, 1700, neutral_venue=False, home_advantage=100)
    ]
    assert [_prices(db, row) for row in untouched] == [[]] * 4


def test_apply_elo_matches_scores_a_finished_match_that_never_had_a_score(db_session, tmp_path):
    db = db_session
    season = tournament(db, league(db), status="Completed")
    row = _match(db, season, _club(db, "A"), _club(db, "B"), -90, status="Finished",
                 home_score=1, away_score=0, watchability_score=0.0)
    db.commit()

    apply_elo_matches(db, _review(tmp_path, {}))

    db.expire_all()
    assert row.watchability_score > 0


def test_interrupted_apply_elo_matches_is_repaired_by_the_next_run(db_session, tmp_path, monkeypatch):
    db = db_session
    season = tournament(db, league(db))
    moved = _club(db, "Moved")
    row = _match(db, season, moved, _club(db, "Other"), 3)
    db.commit()
    review = _review(tmp_path, {"Moved": 1850})

    def crash(*args, **kwargs):
        raise RuntimeError("killed")

    with monkeypatch.context() as patch:
        patch.setattr("backend.scoring._compute_watchability", crash)
        with pytest.raises(RuntimeError):
            apply_elo_matches(db, review)
    db.rollback()
    assert moved.elo == 1700  # Kept, it would look unchanged to the next run.
    assert _prices(db, row) == []

    apply_elo_matches(db, review)

    db.expire_all()
    assert (moved.elo, row.watchability_score != STORED) == (1850, True)


def test_daily_rating_sync_rescores_the_teams_that_moved(db_session, monkeypatch):
    db = db_session
    comp = cup(db, "Nations Cup", type="International", home_advantage_elo=0)
    season = tournament(db, comp)
    spain, italy, malta = (team(db, name, elo=1700) for name in ("Spain", "Italy", "Malta"))
    moved, same = _match(db, season, spain, italy, 3), _match(db, season, italy, malta, 3)
    db.commit()
    monkeypatch.setattr(
        "backend.services.elo.fetch_current_elo_ratings", lambda: {"Spain": 1900, "Italy": 1700}
    )

    assert sync_ratings_for_competition(db, comp, NOW) == 1
    db.commit()

    db.expire_all()
    assert moved.watchability_score not in (0, STORED)
    assert same.watchability_score == STORED


def test_failed_daily_rating_sync_keeps_no_rating_without_its_scores(db_session, monkeypatch):
    """The daily update catches the error and commits what it had."""
    db = db_session
    comp = cup(db, "Nations Cup", type="International")
    season = tournament(db, comp)
    spain = team(db, "Spain", elo=1700)
    settled = _match(db, season, spain, team(db, "Italy", elo=1700), 3)
    db.commit()
    settled.home_score = 2
    monkeypatch.setattr("backend.services.elo.fetch_current_elo_ratings", lambda: {"Spain": 1900})
    monkeypatch.setattr("backend.scoring._compute_watchability", lambda *a, **k: 1 / 0)

    with pytest.raises(ZeroDivisionError):
        sync_ratings_for_competition(db, comp, NOW)
    db.commit()

    db.expire_all()
    assert (spain.elo, settled.home_score) == (1700, 2)


# L17: a seed or an overlay leaves settled matches alone.

class _Provider:
    """Stands in for TheSportsDB and returns ready payloads."""

    def __init__(self, payloads):
        self.payloads = payloads

    def fetch_fixtures(self, *args, **kwargs):
        return self.payloads

    def normalize_fixture_payload(self, db, item, *args, **kwargs):
        return dict(item)


def _payload(home, away, api_id, days, **kwargs):
    return {"home_team": home, "away_team": away, "api_id": api_id, "stage": "Regular Season",
            "date_utc": (NOW + timedelta(days=days)).replace(tzinfo=None), **kwargs}


def _overlay(db, season, payloads):
    IngestionEngine(tsdb_provider=_Provider(payloads)).overlay_from_thesportsdb(
        db, season, season.competition, 2026
    )
    db.commit()
    db.expire_all()


def test_overlay_rescores_upcoming_but_not_settled_matches(db_session):
    db = db_session
    season = tournament(db, league(db, home_advantage_elo=100))
    a, b, c = _club(db, "A", 1800), _club(db, "B"), _club(db, "C")
    payloads = [
        _payload(a, b, "won", -7, status="Finished", home_score=2, away_score=0),
        _payload(b, a, "drawn", -6, status="Finished", home_score=1, away_score=1),
        _payload(b, c, "corrected", -5, status="Finished", home_score=1, away_score=0),
        _payload(c, a, "next", 5),
    ]
    _overlay(db, season, payloads)
    rows = {row.api_id: row for row in db.query(Fixture)}
    assert all(row.watchability_score > 0 for row in rows.values())
    for row in rows.values():
        row.watchability_score = STORED
    db.commit()

    payloads[2]["away_score"] = 3
    _overlay(db, season, payloads)

    changed = {api_id for api_id, row in rows.items() if row.watchability_score != STORED}
    assert changed == {"corrected", "next"}


def test_first_overlay_scores_finished_matches_with_the_whole_batch_and_their_odds(db_session):
    """The first result is settled when only two clubs of the league are known."""
    db = db_session
    season = tournament(db, league(db, home_advantage_elo=100))
    a, b, c, d = (_club(db, name, elo) for name, elo in (("A", 1900), ("B", 1600), ("C", 1700), ("D", 1700)))

    _overlay(db, season, [
        _payload(a, b, "1", -7, status="Finished", home_score=2, away_score=0),
        _payload(c, d, "2", -7, status="Finished", home_score=1, away_score=0),
    ])

    first = db.query(Fixture).filter_by(api_id="1").one()
    assert "Gameweek 1 of 6 league clash." in json.loads(first.reasons_json)
    assert first.odds_score != 50.0  # 50 means it was scored without odds.


def test_settling_the_same_result_again_keeps_the_score(db_session):
    db = db_session
    row = _match(db, tournament(db, league(db)), _club(db, "A"), _club(db, "B"), -1)
    row.status, row.home_score, row.away_score = "Finished", 2, 1  # As the live poll writes it.

    finish_fixture(row, 2, 1, db)
    settled = row.watchability_score
    assert settled not in (0, STORED)

    row.watchability_score = STORED
    finish_fixture(row, 2, 1, db)
    assert row.watchability_score == STORED

    finish_fixture(row, 2, 2, db)
    assert row.watchability_score != STORED


# L12: propagated fixtures are priced like any other fixture, then scored.

def _semi_and_final(db, **competition):
    comp = cup(db, "Venue Cup", **competition)
    season = tournament(db, comp)
    winner, loser, waiting = _club(db, "Winner", 1900), _club(db, "Loser", 1600), _club(db, "Waiting", 1750)
    semi = _match(db, season, winner, loser, -2, stage="Semi-final", status="Finished", home_score=1, away_score=0)
    final = _open_slot(db, season, "Final", home_team_placeholder="Winner SF", away_team_id=waiting.id)
    _link(db, semi, final, "home")
    db.commit()
    return semi, final


@pytest.mark.parametrize("venue", [
    {"neutral_venue": False, "home_advantage_elo": 60},
    {"neutral_venue": False, "home_advantage_elo": 0},
    {"neutral_venue": True, "home_advantage_elo": 60},
])
def test_propagated_fixture_gets_venue_odds_and_a_score(db_session, venue):
    db = db_session
    _, final = _semi_and_final(db, **venue)
    assert final.home_team is None  # Loaded before the team is known.

    propagate_knockout_fixtures(db)
    db.commit()

    assert final.home_team.name == "Winner"
    assert _prices(db, final) == [calculate_default_odds(
        1900, 1750, neutral_venue=venue["neutral_venue"], home_advantage=venue["home_advantage_elo"]
    )]
    assert final.watchability_score > 0
    assert final.odds_score != 50.0


def test_corrected_result_replaces_prices_and_scores_the_propagated_team(db_session):
    db = db_session
    semi, final = _semi_and_final(db, home_advantage_elo=60)
    propagate_knockout_fixtures(db)
    db.commit()
    assert (final.home_team.name, final.home_team_placeholder) == ("Winner", None)
    first_score = final.watchability_score
    db.add(FixtureOdds(fixture_id=final.id, recorded_at=NOW, odds_home=1.5, odds_draw=4.0, odds_away=6.0,
                       source="bookmaker"))
    db.commit()

    finish_fixture(semi, 0, 2, db)
    propagate_knockout_fixtures(db)
    db.commit()

    assert final.home_team.name == "Loser"
    assert _prices(db, final) == [
        calculate_default_odds(1900, 1750, neutral_venue=False, home_advantage=60),
        (1.5, 4.0, 6.0),
        calculate_default_odds(1600, 1750, neutral_venue=False, home_advantage=60),
    ]
    assert final.watchability_score != first_score
    propagate_knockout_fixtures(db)
    assert len(_prices(db, final)) == 3


def test_fixture_with_one_known_team_gets_no_odds_and_no_score(db_session):
    db = db_session
    _, final = _semi_and_final(db)
    final.away_team_id = None
    db.commit()

    propagate_knockout_fixtures(db)
    db.commit()

    assert final.home_team_id is not None
    assert _prices(db, final) == []
    assert not final.watchability_score


def test_propagation_runs_through_a_chain_of_finished_rounds(db_session):
    """The later round has the lower id, so one pass is not enough."""
    db = db_session
    season = tournament(db, cup(db))
    a, b, c, d = (_club(db, name) for name in "ABCD")
    final = _open_slot(db, season, "Final", away_team_id=d.id)
    semi = _open_slot(db, season, "Semi-final", days=-1, away_team_id=c.id)
    semi.status, semi.home_score, semi.away_score = "Finished", 2, 0
    quarter = _match(db, season, a, b, -5, stage="Quarter-final", status="Finished", home_score=0, away_score=1)
    _link(db, quarter, semi, "home")
    _link(db, semi, final, "home")
    db.commit()

    propagate_knockout_fixtures(db)
    db.commit()

    assert (semi.home_team_id, final.home_team_id) == (b.id, b.id)
    assert semi.watchability_score > 0
    assert final.watchability_score > 0


def test_propagation_query_count_does_not_grow_with_the_bracket(db_session):
    db = db_session
    comp = cup(db)

    def add_ties(season, count):
        for i in range(count):
            a, b = _club(db, f"{season.season_name} A{i}"), _club(db, f"{season.season_name} B{i}")
            _match(db, season, a, b, -9, stage=TIE, status="Finished", home_score=1, away_score=0)
            leg2 = _match(db, season, b, a, -2, stage=TIE, status="Finished", home_score=0, away_score=0)
            leg2.leg_number = 2
            target = _open_slot(db, season, home_team_id=a.id)
            _link(db, leg2, target, "home")
        db.commit()
        db.expire_all()

    add_ties(tournament(db, comp, "2025/26"), 2)
    small = _queries(db, lambda: propagate_knockout_fixtures(db))
    add_ties(tournament(db, comp, "2026/27"), 12)
    large = _queries(db, lambda: propagate_knockout_fixtures(db))

    assert large == small <= 3


def test_propagation_does_not_load_a_league(db_session):
    db = db_session
    _semi_and_final(db)
    season = tournament(db, league(db))
    row = _match(db, season, _club(db, "X"), _club(db, "Y"), -3, stage="Regular Season", status="Finished",
                 home_score=1, away_score=0)
    db.commit()
    league_row = row.id
    db.expunge_all()
    loaded = []
    listener = lambda target, context: loaded.append(target.id)  # noqa: E731
    event.listen(Fixture, "load", listener)
    try:
        propagate_knockout_fixtures(db)
    finally:
        event.remove(Fixture, "load", listener)

    assert loaded
    assert league_row not in loaded


def test_failed_propagation_is_rolled_back_so_the_next_run_repeats_it(db_session, monkeypatch):
    db = db_session
    _, final = _semi_and_final(db)

    def new_bookmaker_odds(*args, **kwargs):
        db.add(FixtureOdds(fixture_id=final.id, recorded_at=NOW, odds_home=1.5, odds_draw=4.0, odds_away=6.0,
                           source="bookmaker"))

    final.tournament.competition.odds_api_sport_key = "soccer_test"
    db.commit()
    monkeypatch.setattr(updater, "sync_global_date_results", lambda *a: (0, 1))
    monkeypatch.setattr(updater, "sync_non_fd_date_overlay", lambda *a: (0, 0))
    monkeypatch.setattr(updater, "retry_overdue_results", lambda *a: None)
    monkeypatch.setattr(updater, "update_odds_from_api", new_bookmaker_odds)
    monkeypatch.setattr("backend.services.feed_builder.build_fixtures_feed_cache", lambda *a: None)
    monkeypatch.setattr("backend.scoring._compute_watchability", lambda *a, **k: 1 / 0)

    updater.update_results_and_odds(db)

    db.expire_all()
    assert final.home_team_id is None
    assert _prices(db, final) == [(1.5, 4.0, 6.0)]


# One helper prices every fixture.

def test_upserter_prices_a_fixture_only_once_both_teams_are_known(db_session):
    db = db_session
    season = tournament(db, cup(db, home_advantage_elo=0))
    a, b = _club(db, "A", 1800), _club(db, "B", 1600)
    payload = _payload(a, None, "77", 9, stage="Final", away_team_placeholder="Winner SF")

    row, _ = FixtureUpserter().upsert_fixture(db, season, payload)
    assert row.away_team is None
    assert _prices(db, row) == []

    again, created = FixtureUpserter().upsert_fixture(db, season, {**payload, "away_team": b})
    assert (again.id, created) == (row.id, False)
    assert _prices(db, row) == [calculate_default_odds(1800, 1600, neutral_venue=False, home_advantage=0)]


def test_games_feed_uses_a_home_advantage_of_zero(db_session):
    db = db_session
    comp = cup(db, "Games Cup", home_advantage_elo=0, api_league_id=900)
    season = tournament(db, comp, "2026")
    _club(db, "A", 1800), _club(db, "B", 1600)
    db.commit()
    game = {"home_score": None, "away_score": None, "finished": "FALSE", "type": "group", "stadium_id": "1",
            "local_date": (NOW + timedelta(days=9)).strftime("%m/%d/%Y %H:%M")}
    games = {"games": [
        {**game, "id": 1, "home_team_name_en": "A", "away_team_name_en": "B"},
        {**game, "id": 2, "home_team_label": "Winner 1", "away_team_name_en": "B"},
    ]}

    CompetitionSyncAdapter(fetch_json=lambda url, *a, **k: games if url.endswith("games") else []).sync_results(
        db, season
    )

    rows = {row.api_id: row for row in db.query(Fixture)}
    assert _prices(db, rows["1"]) == [calculate_default_odds(1800, 1600, neutral_venue=False, home_advantage=0)]
    assert _prices(db, rows["2"]) == []


# The full re-score stays available from the command line.

def test_recalculate_rescores_unplayed_matches_and_finished_ones_on_request(db_session, monkeypatch):
    db = db_session
    monkeypatch.setattr(cli, "build_fixtures_feed_cache", lambda *a: None)
    season = tournament(db, league(db, home_advantage_elo=100))
    a, b = _club(db, "A", 1800), _club(db, "B", 1600)
    upcoming, overdue = _match(db, season, a, b, 3), _match(db, season, b, a, -3)
    finished = _match(db, season, a, b, -9, status="Finished", home_score=1, away_score=0)
    db.commit()

    cli.recalculate(db)
    db.expire_all()
    assert STORED not in (upcoming.watchability_score, overdue.watchability_score)
    assert finished.watchability_score == STORED
    assert _prices(db, upcoming) == [calculate_default_odds(1800, 1600, neutral_venue=False, home_advantage=100)]

    cli.recalculate(db, include_finished=True)
    db.expire_all()
    assert finished.watchability_score != STORED
    assert _prices(db, finished) == []
    assert len(_prices(db, upcoming)) == 1


def test_upcoming_means_a_kickoff_at_or_after_the_given_clock(db_session):
    db = db_session
    season = tournament(db, league(db))
    a, b = _club(db, "A"), _club(db, "B")
    past, at_now = _match(db, season, a, b, 0), _match(db, season, b, a, 1)

    assert rescoring.rescore_upcoming(db, tournament_id=season.id, now=NOW + timedelta(days=1)) == 1
    assert (past.watchability_score, at_now.watchability_score == STORED) == (STORED, False)
