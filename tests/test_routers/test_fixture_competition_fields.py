"""Fixture endpoints keep the competition name, badge and tournament_id (issue #241).

``enrich_fixture`` and the feed cache always carried them; ``FixtureOut`` did
not declare them, so every response dropped the keys.
"""
from datetime import datetime, timedelta, timezone

import pytest

from backend.services.feed_builder import build_fixtures_feed_cache
from backend.services.queries import invalidate_fixtures_cache
from tests import factories

BUCKETS = ("today", "tomorrow", "this_week", "finished")


@pytest.fixture
def seeded(db_session):
    """One fixture per homepage bucket in a league, plus one in a cup without a badge."""
    now = datetime.now(timezone.utc)
    home = factories.team(db_session, "Home FC")
    away = factories.team(db_session, "Away FC")
    league = factories.tournament(db_session, factories.league(db_session, name="Süper Lig", badge="🇹🇷"))
    cup = factories.tournament(db_session, factories.cup(db_session, name="Taça de Portugal"))
    cup.competition.badge = None

    def add(tournament, days, **kwargs):
        return factories.fixture(
            db_session, tournament, home, away, kickoff=now + timedelta(days=days), **kwargs
        ).id

    league_ids = [
        add(league, 0),
        add(league, 1),
        add(league, 3, watchability_score=80.0),
        add(league, -1, status="Finished", home_score=2, away_score=1),
    ]
    cup_id = add(cup, 1)
    db_session.commit()

    expected = {fixture_id: (league.id, "Süper Lig", "🇹🇷") for fixture_id in league_ids}
    expected[cup_id] = (cup.id, "Taça de Portugal", None)
    return {"league_id": league.id, "league_ids": league_ids, "expected": expected}


@pytest.fixture
def feed_cache_path(db_session, seeded, monkeypatch, tmp_path):
    """Serve reads from a feed cache file, as production does. TESTING=True skips that path."""
    monkeypatch.setattr(
        "backend.services.feed_builder.CACHE_FILE_PATH", str(tmp_path / "fixtures_feed_cache.json")
    )
    build_fixtures_feed_cache(db_session)
    monkeypatch.setenv("TESTING", "False")

    def no_database_read(*_args, **_kwargs):
        raise AssertionError("the feed-cache path must not query fixtures")

    monkeypatch.setattr("backend.services.queries.eligible_fixtures", no_database_read)
    monkeypatch.setattr("backend.services.queries.eligible_recommended_fixtures", no_database_read)
    invalidate_fixtures_cache()
    yield
    invalidate_fixtures_cache()


def _competition_fields(rows):
    return {
        row["id"]: (row["tournament_id"], row["competition_name"], row["competition_badge"])
        for row in rows
    }


def _grouped_rows(client, url):
    response = client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert all(data[bucket] for bucket in BUCKETS), "every bucket needs a fixture"
    return [row for bucket in BUCKETS for row in data[bucket]]


def test_fixtures_from_the_feed_cache_name_their_competition(client, seeded, feed_cache_path):
    """Original failure: the cached rows had the three keys and the response had none."""
    rows = _grouped_rows(client, "/api/fixtures")
    assert _competition_fields(rows) == seeded["expected"]


def test_fixtures_of_one_tournament_name_their_competition(client, seeded):
    rows = _grouped_rows(client, f"/api/fixtures?tournament_id={seeded['league_id']}")
    assert _competition_fields(rows) == {
        fixture_id: seeded["expected"][fixture_id] for fixture_id in seeded["league_ids"]
    }


def test_recommended_from_the_feed_cache_names_the_competition(client, seeded, feed_cache_path):
    fields = _competition_fields(client.get("/api/fixtures/recommended").json())
    assert fields
    assert fields == {fixture_id: seeded["expected"][fixture_id] for fixture_id in fields}


def test_recommended_from_the_database_names_the_competition(client, seeded):
    fields = _competition_fields(client.get("/api/fixtures/recommended").json())
    assert fields
    assert fields == {fixture_id: seeded["expected"][fixture_id] for fixture_id in fields}


def test_fixture_detail_names_its_competition(client, seeded):
    rows = [client.get(f"/api/fixtures/{fixture_id}").json() for fixture_id in seeded["expected"]]
    assert _competition_fields(rows) == seeded["expected"]


def test_unknown_competition_is_null_not_an_error(client, db_session):
    """Adjacent case: a fixture whose tournament row is gone still loads, with a null name."""
    home = factories.team(db_session, "Home FC")
    away = factories.team(db_session, "Away FC")
    tournament = factories.tournament(db_session, factories.league(db_session))
    fixture = factories.fixture(db_session, tournament, home, away)
    fixture.tournament_id = 999
    db_session.commit()

    response = client.get(f"/api/fixtures/{fixture.id}")
    assert response.status_code == 200
    assert response.json()["competition_name"] is None
    assert response.json()["tournament_id"] == 999
