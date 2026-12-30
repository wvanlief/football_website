"""The daily update refreshes eloratings.net ratings every day.

Original failure: only the tournament adapters called the sync, and the update
runs those only when the results sync created and updated nothing. On a day
with results no national team's rating moved.
"""
from datetime import datetime, timedelta, timezone

import pytest

from backend.database import ELO_BASIS_BASELINE, ELO_BASIS_PROVIDER, EloHistory, Fixture
from backend.services import elo as elo_service
from backend.services import updater
from backend.services.elo import sync_national_ratings
from backend.services.lifecycle import finish_fixture
from tests.factories import cup, fixture, league, team, tournament

NOW = datetime.now(timezone.utc).replace(microsecond=0)
STORED = 11.0  # A score no calculation gives, so an untouched row is recognisable.


@pytest.fixture
def eloratings(monkeypatch):
    """Serve ratings, or raise the given error, and record each fetch."""
    def serve(ratings):
        calls = []

        def fetch():
            calls.append(1)
            if isinstance(ratings, Exception):
                raise ratings
            return ratings

        monkeypatch.setattr(elo_service, "fetch_current_elo_ratings", fetch)
        return calls

    return serve


@pytest.fixture
def day(db_session, monkeypatch):
    """An active international competition with one match to settle and one to come."""
    db = db_session
    season = tournament(db, cup(db, "UEFA Nations League", type="International"))
    spain, italy = team(db, "Spain", team_type="National"), team(db, "Italy", 1700, team_type="National")
    played = fixture(db, season, spain, italy, kickoff=NOW - timedelta(days=1), watchability_score=STORED)
    upcoming = fixture(db, season, italy, spain, kickoff=NOW + timedelta(days=3), watchability_score=STORED)
    db.commit()

    def settle(session, *args):
        row = session.get(Fixture, played.id)
        if row.status != "Finished":
            finish_fixture(row, 2, 1, session, update_standings=False)
        return 0, 1

    monkeypatch.setattr(updater, "sync_global_date_results", settle)
    monkeypatch.setattr(updater, "sync_non_fd_date_overlay", lambda *args: (0, 0))
    monkeypatch.setattr(updater, "retry_overdue_results", lambda *args: None)
    monkeypatch.setattr("backend.services.feed_builder.build_fixtures_feed_cache", lambda *args, **kwargs: {})
    return spain, italy, played, upcoming


def _result(db, played):
    """The stored result, read after everything uncommitted is thrown away."""
    db.rollback()
    db.expire_all()
    return played.status, played.home_score, played.away_score


def test_a_day_with_results_still_syncs_national_teams(db_session, day, eloratings):
    spain, italy, played, upcoming = day
    fetches = eloratings({"Spain": 2258, "Italy": 1890})

    assert updater.update_results_and_odds(db_session)["fixtures_updated_results"] == 1

    assert len(fetches) == 1
    assert _result(db_session, played) == ("Finished", 2, 1)
    assert [(t.elo, t.elo_basis) for t in (spain, italy)] == [
        (2258, ELO_BASIS_PROVIDER), (1890, ELO_BASIS_PROVIDER)
    ]
    assert upcoming.watchability_score != STORED


@pytest.mark.parametrize("ratings", [
    {"Spain": 2258, "Italy": 1890},
    {"Italy": 1700},  # Nothing moves, so only the marker row can stop the second fetch.
])
def test_a_second_run_the_same_day_does_not_fetch_again(db_session, day, eloratings, ratings):
    fetches = eloratings(ratings)

    updater.update_results_and_odds(db_session)
    updater.update_results_and_odds(db_session)

    assert len(fetches) == 1


def test_the_next_day_fetches_again(db_session, day, eloratings):
    fetches = eloratings({"Italy": 1890})
    for days in (0, 0, 1):
        sync_national_ratings(db_session, NOW + timedelta(days=days))
        db_session.commit()
    assert len(fetches) == 2


@pytest.mark.parametrize("answer", [{}, OSError("502 Bad Gateway")])
def test_a_failed_fetch_keeps_the_results_and_is_tried_again(db_session, day, eloratings, answer):
    spain, italy, played, _ = day
    eloratings(answer)

    assert updater.update_results_and_odds(db_session)["status"] == "success"

    assert _result(db_session, played) == ("Finished", 2, 1)
    assert (italy.elo, spain.elo_basis) == (1700, ELO_BASIS_BASELINE)
    assert db_session.query(EloHistory).count() == 0

    fetches = eloratings({"Italy": 1890})
    updater.update_results_and_odds(db_session)
    assert (len(fetches), italy.elo) == (1, 1890)


def test_a_failure_after_the_fetch_rolls_back_only_the_national_ratings(
    db_session, day, eloratings, monkeypatch
):
    """The club ratings of the same run are kept too."""
    _, italy, played, _ = day
    club = team(db_session, "Flamengo", 1700, team_type="Club", elo_source="clubelo")
    db_session.commit()
    monkeypatch.setattr(elo_service, "fetch_clubelo_ratings", lambda: {"Flamengo": 1883})
    eloratings({"Italy": 1890})
    record = elo_service.record_elo_history

    def fail_for_italy(db, team_id, *args):
        return 1 / 0 if team_id == italy.id else record(db, team_id, *args)

    monkeypatch.setattr(elo_service, "record_elo_history", fail_for_italy)

    assert updater.update_results_and_odds(db_session)["status"] == "success"

    assert _result(db_session, played) == ("Finished", 2, 1)
    assert (italy.elo, club.elo) == (1700, 1883)


def test_a_failed_club_sync_does_not_stop_the_national_sync(db_session, day, eloratings, monkeypatch):
    _, italy, _, _ = day
    monkeypatch.setattr(updater, "sync_club_ratings", lambda *args: 1 / 0)
    eloratings({"Italy": 1890})

    updater.update_results_and_odds(db_session)

    assert italy.elo == 1890


def test_a_club_rating_of_today_does_not_stop_the_national_sync(db_session, day, eloratings):
    club = team(db_session, "Flamengo", 1883, team_type="Club", elo_source="clubelo")
    elo_service.record_elo_history(db_session, club.id, 1883, NOW)
    fetches = eloratings({"Italy": 1890})

    assert sync_national_ratings(db_session, NOW) == 1
    assert len(fetches) == 1


def test_a_quiet_day_asks_once_whatever_the_number_of_competitions(
    db_session, day, eloratings, monkeypatch
):
    """Also when the games feed is gone: the adapter then stopped before the sync."""
    for name in ("FIFA World Cup", "Copa America"):
        tournament(db_session, cup(db_session, name, type="International"))
    db_session.commit()
    monkeypatch.setattr(updater, "sync_global_date_results", lambda *args: (0, 0))

    def gone(*args, **kwargs):
        raise OSError("404 Not Found")

    monkeypatch.setattr(updater, "fetch_json", gone)
    fetches = eloratings(OSError("502 Bad Gateway"))

    updater.update_results_and_odds(db_session)

    assert len(fetches) == 1


def test_without_an_active_international_competition_nothing_is_fetched(db_session, eloratings):
    team(db_session, "Spain", 1700, team_type="National")
    tournament(db_session, league(db_session))
    tournament(db_session, cup(db_session, "FIFA World Cup", type="International"), "2026", status="Completed")
    fetches = eloratings({"Spain": 2258})

    assert sync_national_ratings(db_session, NOW) == 0
    assert fetches == []
