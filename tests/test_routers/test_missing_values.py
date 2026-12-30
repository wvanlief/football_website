"""A value the database does not hold stays missing in the payloads (#246).

Before the fix the feed sent 2.0/3.0/2.0 for a fixture with no odds rows, one
NULL watchability score turned the calendar into a 500, and one NULL sub-score
did the same to every endpoint that returns FixtureOut.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.database import FixtureOdds
from backend.services import feed_builder
from tests import factories

SUB_SCORES = ("competitiveness_score", "odds_score", "form_score", "narrative_score")


@pytest.fixture
def two_fixtures(db_session):
    """Two scheduled fixtures of one active league, kicking off in two days."""
    season = factories.tournament(db_session, factories.league(db_session))
    clubs = [factories.team(db_session, name) for name in ("Arsenal", "Chelsea", "Everton", "Fulham")]
    kickoff = datetime.now(timezone.utc) + timedelta(days=2)
    rows = [
        factories.fixture(db_session, season, clubs[0], clubs[1], kickoff=kickoff, watchability_score=70.0),
        factories.fixture(db_session, season, clubs[2], clubs[3], kickoff=kickoff, watchability_score=60.0),
    ]
    db_session.commit()
    return rows


def _add_odds(db, fixture, home, draw, away):
    db.add(FixtureOdds(
        fixture_id=fixture.id,
        recorded_at=datetime.now(timezone.utc),
        odds_home=home,
        odds_draw=draw,
        odds_away=away,
    ))
    db.commit()


def _week_by_id(client):
    response = client.get("/api/fixtures")
    assert response.status_code == 200
    return {row["id"]: row for row in response.json()["this_week"]}


def test_api_sends_no_odds_for_a_fixture_without_odds_rows(client, db_session, two_fixtures):
    """Original failure: the odds-less fixture came back as 2.0/3.0/2.0."""
    without, with_odds = two_fixtures
    _add_odds(db_session, with_odds, 1.9, 3.4, 4.1)

    rows = _week_by_id(client)
    assert rows[without.id]["odds"] is None
    assert rows[with_odds.id]["odds"] == {"home": 1.9, "draw": 3.4, "away": 4.1}

    detail = client.get(f"/api/fixtures/{without.id}")
    assert detail.status_code == 200
    assert detail.json()["odds"] is None


def test_feed_cache_carries_no_odds_for_a_fixture_without_odds_rows(
    db_session, two_fixtures, monkeypatch, tmp_path
):
    cache_path = tmp_path / "fixtures_feed_cache.json"
    monkeypatch.setattr(feed_builder, "CACHE_FILE_PATH", str(cache_path))
    without, with_odds = two_fixtures
    _add_odds(db_session, with_odds, 1.9, 3.4, 4.1)

    feed_builder.build_fixtures_feed_cache(db_session)

    odds = {row["id"]: row["odds"] for row in json.loads(cache_path.read_text(encoding="utf-8"))["fixtures"]}
    assert odds == {without.id: None, with_odds.id: {"home": 1.9, "draw": 3.4, "away": 4.1}}


def test_stored_odds_equal_to_the_placeholder_prices_are_still_sent(client, db_session, two_fixtures):
    """Adjacent case: 2.0/3.0/2.0 is a real price when a row holds it."""
    fixture = two_fixtures[0]
    _add_odds(db_session, fixture, 2.0, 3.0, 2.0)

    assert _week_by_id(client)[fixture.id]["odds"] == {"home": 2.0, "draw": 3.0, "away": 2.0}


def test_calendar_survives_a_null_watchability_score(client, db_session, two_fixtures):
    """Original failure: one NULL score made the whole calendar return 500."""
    unscored, scored = two_fixtures
    unscored.watchability_score = None
    db_session.commit()

    response = client.get("/api/fixtures/calendar")

    assert response.status_code == 200
    scores = {row["id"]: row["watchability_score"] for row in response.json()}
    assert scores == {unscored.id: None, scored.id: 60.0}


def test_calendar_keeps_a_real_zero_score(client, db_session, two_fixtures):
    """Adjacent case: 0 is a score, not a missing one."""
    fixture = two_fixtures[0]
    fixture.watchability_score = 0.0
    db_session.commit()

    scores = {row["id"]: row["watchability_score"] for row in client.get("/api/fixtures/calendar").json()}
    assert scores[fixture.id] == 0.0


def test_null_sub_scores_do_not_fail_the_fixture_endpoints(client, db_session, two_fixtures):
    """Original failure: a NULL sub-score made /api/fixtures and the detail return 500."""
    unscored, scored = two_fixtures
    for column in SUB_SCORES:
        setattr(unscored, column, None)
    db_session.commit()

    rows = _week_by_id(client)
    assert set(rows) == {unscored.id, scored.id}
    detail = client.get(f"/api/fixtures/{unscored.id}")
    assert detail.status_code == 200
    for watchability in (rows[unscored.id]["watchability"], detail.json()["watchability"]):
        assert [watchability[key] for key in ("competitiveness", "odds", "form", "narrative")] == [None] * 4
