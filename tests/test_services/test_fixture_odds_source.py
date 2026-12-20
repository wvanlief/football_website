"""Regression tests for #219: bookmaker odds survive ELO recalculation.

Covers D12 (apply_elo_matches overwrote the latest odds row in place),
D13 (the shared DEFAULT_ODDS object was mutated for fixtures without odds)
and D60 (a fixture without odds scored 96 on odds, near the maximum).
"""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from backend.database import (
    DEFAULT_ODDS,
    Competition,
    Fixture,
    FixtureOdds,
    Team,
    Tournament,
)
from backend.scoring import score
from backend.services.elo import apply_elo_matches
from backend.services.enrichment import enrich_fixture
from backend.services.odds import calculate_default_odds, update_odds_from_api

BOOKMAKER_PRICES = (1.9, 3.4, 4.1)


def _make_fixture(db) -> Fixture:
    competition = Competition(
        name="Odds Cup",
        type="Cup",
        format_engine="cup",
        neutral_venue=False,
        home_advantage_elo=100,
    )
    db.add(competition)
    db.flush()
    tournament = Tournament(competition_id=competition.id, season_name="2026", status="Active")
    home = Team(name="Arsenal", team_type="Club", elo=1800, form_score=60.0)
    away = Team(name="Chelsea", team_type="Club", elo=1750, form_score=55.0)
    db.add_all([tournament, home, away])
    db.flush()
    fixture = Fixture(
        tournament_id=tournament.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=datetime.now(timezone.utc) + timedelta(days=3),
        stage="Final",
        status="Scheduled",
    )
    db.add(fixture)
    db.flush()
    return fixture


def _record_bookmaker_odds(db, monkeypatch, fixture, prices=BOOKMAKER_PRICES):
    """Store bookmaker odds through the real The Odds API writer."""
    home_price, draw_price, away_price = prices
    payload = [{
        "home_team": "Arsenal",
        "away_team": "Chelsea",
        "bookmakers": [{
            "markets": [{
                "outcomes": [
                    {"name": "Arsenal", "price": home_price},
                    {"name": "Draw", "price": draw_price},
                    {"name": "Chelsea", "price": away_price},
                ],
            }],
        }],
    }]
    monkeypatch.setenv("THE_ODDS_API_KEY", "test-key")
    monkeypatch.setattr(
        "backend.services.odds.fetch_json_with_retry", lambda *args, **kwargs: payload
    )
    update_odds_from_api([fixture], db, sport_key="soccer_test")
    db.commit()


def _review_file(tmp_path) -> str:
    path = tmp_path / "elo_name_review.json"
    path.write_text(json.dumps([]), encoding="utf-8")
    return str(path)


def _odds_rows(db, fixture):
    return (
        db.query(FixtureOdds)
        .filter(FixtureOdds.fixture_id == fixture.id)
        .order_by(FixtureOdds.id)
        .all()
    )


def _prices(row):
    return (row.odds_home, row.odds_draw, row.odds_away)


def _model_prices():
    return calculate_default_odds(1800, 1750, neutral_venue=False, home_advantage=100)


# D12: apply_elo_matches must never overwrite bookmaker odds.

def test_apply_elo_matches_keeps_bookmaker_odds(db_session, monkeypatch, tmp_path):
    fixture = _make_fixture(db_session)
    _record_bookmaker_odds(db_session, monkeypatch, fixture)

    apply_elo_matches(db_session, _review_file(tmp_path))

    rows = _odds_rows(db_session, fixture)
    assert [_prices(r) for r in rows] == [BOOKMAKER_PRICES, _model_prices()]
    assert [r.source for r in rows] == ["bookmaker", "elo_model"]
    db_session.expire(fixture)
    assert _prices(fixture.latest_odds) == BOOKMAKER_PRICES


def test_apply_elo_matches_adds_one_model_row_per_change(db_session, tmp_path):
    fixture = _make_fixture(db_session)
    db_session.add(FixtureOdds(
        fixture_id=fixture.id,
        recorded_at=datetime.now(timezone.utc) - timedelta(days=5),
        odds_home=2.5,
        odds_draw=4.2,
        odds_away=2.6,
    ))
    db_session.commit()
    review = _review_file(tmp_path)

    apply_elo_matches(db_session, review)
    apply_elo_matches(db_session, review)

    rows = _odds_rows(db_session, fixture)
    assert [_prices(r) for r in rows] == [(2.5, 4.2, 2.6), _model_prices()]
    assert {r.source for r in rows} == {"elo_model"}
    db_session.expire(fixture)
    assert _prices(fixture.latest_odds) == _model_prices()


# D13: a fixture without odds gets a new model row; the shared default stays put.

def test_apply_elo_matches_inserts_model_row_for_fixture_without_odds(db_session, tmp_path):
    fixture = _make_fixture(db_session)
    db_session.commit()

    apply_elo_matches(db_session, _review_file(tmp_path))

    assert _prices(DEFAULT_ODDS) == (2.0, 3.0, 2.0)
    rows = _odds_rows(db_session, fixture)
    assert [(_prices(r), r.source) for r in rows] == [(_model_prices(), "elo_model")]


def test_default_odds_cannot_be_mutated():
    with pytest.raises(AttributeError):
        DEFAULT_ODDS.odds_home = 1.5
    assert _prices(DEFAULT_ODDS) == (2.0, 3.0, 2.0)


# D60: no odds means no odds signal, not an even-money near-maximum.

def test_fixture_without_odds_scores_neutral_on_odds(db_session):
    fixture = _make_fixture(db_session)

    result = score(fixture, db_session)

    assert result.odds_score == 50.0
    assert fixture.odds_score == 50.0
    assert not any("Bookmakers" in reason for reason in result.reasons)


def test_even_bookmaker_odds_still_score_high(db_session, monkeypatch):
    fixture = _make_fixture(db_session)
    _record_bookmaker_odds(db_session, monkeypatch, fixture, prices=(2.0, 3.0, 2.0))

    result = score(fixture, db_session)

    assert result.odds_score == 96.0
    assert any("Bookmakers" in reason for reason in result.reasons)


# Readers of the latest odds (scoring and the feed) prefer bookmaker rows.

def test_latest_odds_prefers_bookmaker_over_newer_model_row(db_session, monkeypatch):
    fixture = _make_fixture(db_session)
    _record_bookmaker_odds(db_session, monkeypatch, fixture)
    db_session.add(FixtureOdds(
        fixture_id=fixture.id,
        recorded_at=datetime.now(timezone.utc),
        odds_home=2.5,
        odds_draw=4.2,
        odds_away=2.6,
    ))
    db_session.commit()
    db_session.expire(fixture)

    assert _prices(fixture.latest_odds) == BOOKMAKER_PRICES
    feed_row = enrich_fixture(fixture, db_session, ZoneInfo("UTC"))
    assert feed_row["odds"] == {"home": 1.9, "draw": 3.4, "away": 4.1}
    # 1.9 vs 4.1: proximity 45.0, draw index 64.0 -> 0.8 * 45 + 0.2 * 64
    assert score(fixture, db_session).odds_score == 48.8


def test_latest_odds_uses_newest_model_row_without_bookmaker_odds(db_session):
    fixture = _make_fixture(db_session)
    now = datetime.now(timezone.utc)
    db_session.add_all([
        FixtureOdds(fixture_id=fixture.id, recorded_at=now - timedelta(days=2),
                    odds_home=2.5, odds_draw=4.2, odds_away=2.6),
        FixtureOdds(fixture_id=fixture.id, recorded_at=now,
                    odds_home=2.2, odds_draw=4.2, odds_away=3.0),
    ])
    db_session.commit()
    db_session.expire(fixture)

    assert _prices(fixture.latest_odds) == (2.2, 4.2, 3.0)
