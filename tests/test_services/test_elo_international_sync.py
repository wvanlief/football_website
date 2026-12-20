"""The eloratings.net sync must only rate national teams.

Regression for AS Monaco: the international sync matched every team by name,
so the Ligue 1 club "Monaco" took the Monaco national team's rating (903).
"""
from datetime import datetime, timedelta, timezone

import pytest

from backend.database import Competition, EloHistory, Team
from backend.services.elo import elo_to_form, sync_ratings_for_competition

SYNC_TIME = datetime(2026, 8, 12, 8, 45, tzinfo=timezone.utc)

# Shaped like eloratings.net: en.teams.tsv is "code<TAB>name", World.tsv has
# the team code in column 3 and its rating in column 4.
TEAMS_TSV = "FR\tFrance\nMC\tMonaco\nAD\tAndorra\n"
WORLD_TSV = (
    "1\t1\tFR\t2069\t1\t2163\n"
    "200\t200\tMC\t903\t193\t909\n"
    "190\t190\tAD\t1010\t180\t1020\n"
)


@pytest.fixture
def eloratings_http(monkeypatch):
    """Serve canned eloratings.net payloads; fail on any other URL."""
    calls = []

    def fake_fetch(url, provider=None, **kwargs):
        calls.append(url)
        if url.endswith("/en.teams.tsv"):
            return TEAMS_TSV.encode("utf-8")
        if url.endswith("/World.tsv"):
            return WORLD_TSV.encode("utf-8")
        raise AssertionError(f"unexpected HTTP call in test: {url}")

    monkeypatch.setattr("backend.services.elo.fetch_url_with_retry", fake_fetch)
    return calls


def _sync(db_session, competition, when=SYNC_TIME):
    """Sync, then commit, as CompetitionSyncAdapter.sync_results does."""
    updated = sync_ratings_for_competition(db_session, competition, when)
    db_session.commit()
    return updated


def _international(db_session):
    competition = Competition(name="UEFA Nations League", type="International")
    db_session.add(competition)
    return competition


def _club(name, elo, country_code):
    return Team(
        name=name,
        country_code=country_code,
        team_type="Club",
        elo_source="clubelo",
        elo=elo,
        form_score=elo_to_form(elo),
    )


def _national(name, elo, country_code):
    return Team(
        name=name,
        country_code=country_code,
        team_type="National",
        elo_source="eloratings",
        elo=elo,
        form_score=elo_to_form(elo),
    )


def test_club_named_like_a_country_keeps_its_club_rating(db_session, eloratings_http):
    competition = _international(db_session)
    monaco_club = _club("Monaco", 1717, "MON")
    db_session.add(monaco_club)
    db_session.commit()

    assert _sync(db_session, competition) == 0

    assert monaco_club.elo == 1717
    assert monaco_club.form_score == elo_to_form(1717)
    assert db_session.query(EloHistory).filter_by(team_id=monaco_club.id).count() == 0
    assert any(url.endswith("/World.tsv") for url in eloratings_http)


def test_national_rating_goes_to_the_national_team_not_the_club(db_session, eloratings_http):
    competition = _international(db_session)
    monaco_club = _club("Monaco", 1717, "MON")
    monaco_national = _national("Monaco", 1500, "MCO")
    andorra_club = _club("Andorra", 1450, "AND")
    db_session.add_all([monaco_club, monaco_national, andorra_club])
    db_session.commit()

    assert _sync(db_session, competition) == 1

    assert monaco_national.elo == 903
    assert monaco_club.elo == 1717
    assert andorra_club.elo == 1450
    rated = {row.team_id for row in db_session.query(EloHistory).all()}
    assert rated == {monaco_national.id}


def test_national_team_still_gets_its_international_rating(db_session, eloratings_http):
    competition = _international(db_session)
    france = _national("France", 2000, "FRA")
    db_session.add(france)
    db_session.commit()

    assert _sync(db_session, competition) == 1

    assert france.elo == 2069
    assert france.form_score == elo_to_form(2069)
    history = db_session.query(EloHistory).filter_by(team_id=france.id).one()
    assert history.elo_rating == 2069


def test_international_sync_does_not_mark_the_daily_clubelo_sync_done(
    db_session, eloratings_http, monkeypatch
):
    international = _international(db_session)
    league = Competition(name="Ligue 1", type="League")
    monaco_club = _club("Monaco", 1717, "MON")
    db_session.add_all([league, monaco_club])
    db_session.commit()
    monkeypatch.setattr(
        "backend.services.elo.fetch_clubelo_ratings", lambda: {"Monaco": 1755}
    )

    _sync(db_session, international)
    updated = _sync(db_session, league, SYNC_TIME + timedelta(hours=1))

    assert updated == 1
    assert monaco_club.elo == 1755
