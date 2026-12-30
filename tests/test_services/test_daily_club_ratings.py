"""The daily update refreshes ClubElo ratings every day.

Original failure: only the tournament adapters called the sync, and the update
runs those only when the results sync created and updated nothing. On a day
with results no club rating moved.
"""
from datetime import datetime, timedelta, timezone

import pytest

from backend.database import ELO_BASIS_BASELINE, ELO_BASIS_PROVIDER, EloHistory, Fixture
from backend.services import elo as elo_service
from backend.services import updater
from backend.services.elo import ClubEloRatings, approved_clubelo_names, namesakes, sync_club_ratings
from backend.services.lifecycle import finish_fixture
from tests.factories import cup, fixture, league, team, tournament

NOW = datetime.now(timezone.utc).replace(microsecond=0)
STORED = 11.0  # A score no calculation gives, so an untouched row is recognisable.


def _club(db, name, elo=None):
    return team(db, name, elo=elo, team_type="Club", elo_source="clubelo")


@pytest.fixture
def clubelo(monkeypatch):
    """Serve ratings, or raise the given error, and record each fetch."""
    def serve(ratings):
        calls = []

        def fetch():
            calls.append(1)
            if isinstance(ratings, Exception):
                raise ratings
            return ratings

        monkeypatch.setattr(elo_service, "fetch_clubelo_ratings", fetch)
        return calls

    return serve


@pytest.fixture
def day(db_session, monkeypatch):
    """A club competition with one match to settle and one to come."""
    db = db_session
    season = tournament(db, cup(db, "Copa Libertadores"))
    home, away = _club(db, "Flamengo"), _club(db, "Palmeiras", 1700)
    played = fixture(db, season, home, away, kickoff=NOW - timedelta(days=1), watchability_score=STORED)
    upcoming = fixture(db, season, away, home, kickoff=NOW + timedelta(days=3), watchability_score=STORED)
    db.commit()

    def settle(session, *args):
        row = session.get(Fixture, played.id)
        if row.status == "Finished":
            return 0, 1
        finish_fixture(row, 2, 1, session, update_standings=False)
        return 0, 1

    monkeypatch.setattr(updater, "sync_global_date_results", settle)
    monkeypatch.setattr(updater, "sync_non_fd_date_overlay", lambda *args: (0, 0))
    monkeypatch.setattr(updater, "retry_overdue_results", lambda *args: None)
    monkeypatch.setattr("backend.services.feed_builder.build_fixtures_feed_cache", lambda *args, **kwargs: {})
    return home, away, played, upcoming


def _result(db, played):
    """The stored result, read after everything uncommitted is thrown away."""
    db.rollback()
    db.expire_all()
    return played.status, played.home_score, played.away_score


def test_a_day_with_results_still_syncs_ratings(db_session, day, clubelo):
    home, away, played, upcoming = day
    fetches = clubelo({"Flamengo": 1883, "Palmeiras": 1843})

    assert updater.update_results_and_odds(db_session)["fixtures_updated_results"] == 1

    assert len(fetches) == 1
    assert _result(db_session, played) == ("Finished", 2, 1)
    assert [(t.elo, t.elo_basis) for t in (home, away)] == [
        (1883, ELO_BASIS_PROVIDER), (1843, ELO_BASIS_PROVIDER)
    ]
    assert upcoming.watchability_score != STORED


@pytest.mark.parametrize("ratings", [
    {"Flamengo": 1883, "Palmeiras": 1843},
    {"Palmeiras": 1700},  # Nothing moves, so only the marker row can stop the second fetch.
])
def test_a_second_run_the_same_day_does_not_fetch_again(db_session, day, clubelo, ratings):
    fetches = clubelo(ratings)

    updater.update_results_and_odds(db_session)
    updater.update_results_and_odds(db_session)

    assert len(fetches) == 1


def test_the_next_day_fetches_again(db_session, day, clubelo):
    fetches = clubelo({"Palmeiras": 1843})
    for days in (0, 0, 1):
        sync_club_ratings(db_session, NOW + timedelta(days=days))
        db_session.commit()
    assert len(fetches) == 2


@pytest.mark.parametrize("answer", [ClubEloRatings(), OSError("502 Bad Gateway")])
def test_a_failed_fetch_keeps_the_results_and_is_tried_again(db_session, day, clubelo, answer):
    home, away, played, _ = day
    clubelo(answer)

    assert updater.update_results_and_odds(db_session)["status"] == "success"

    assert _result(db_session, played) == ("Finished", 2, 1)
    assert (away.elo, home.elo_basis) == (1700, ELO_BASIS_BASELINE)
    assert db_session.query(EloHistory).count() == 0

    fetches = clubelo({"Palmeiras": 1843})
    updater.update_results_and_odds(db_session)
    assert (len(fetches), away.elo) == (1, 1843)


def test_a_failure_after_the_fetch_rolls_back_only_the_ratings(db_session, day, clubelo, monkeypatch):
    home, away, played, _ = day
    clubelo({"Palmeiras": 1843})
    monkeypatch.setattr(elo_service, "record_elo_history", lambda *args: 1 / 0)

    assert updater.update_results_and_odds(db_session)["status"] == "success"

    assert _result(db_session, played) == ("Finished", 2, 1)
    assert away.elo == 1700
    # The later steps still ran, on a clean session.
    assert (home.elo, home.elo_basis) == (1620, ELO_BASIS_BASELINE)


def test_a_quiet_day_asks_clubelo_once_whatever_the_number_of_competitions(
    db_session, day, clubelo, monkeypatch
):
    """Each adapter used to ask, so a dead ClubElo was asked once per competition."""
    for index in range(3):
        tournament(db_session, league(db_session, f"League {index}", api_league_id=900 + index))
    db_session.commit()
    monkeypatch.setattr(updater, "sync_global_date_results", lambda *args: (0, 0))
    monkeypatch.setattr(updater, "fetch_json", lambda *args, **kwargs: {"games": []})
    fetches = clubelo(OSError("502 Bad Gateway"))

    updater.update_results_and_odds(db_session)

    assert len(fetches) == 1


def test_without_clubs_clubelo_is_not_asked(db_session, clubelo):
    team(db_session, "France", 2100, team_type="National", elo_source="eloratings")
    fetches = clubelo({"France": 1})
    assert sync_club_ratings(db_session, NOW) == 0
    assert fetches == []


# --- the reviewed names ---------------------------------------------------------

def test_a_namesake_does_not_rate_the_club(db_session, clubelo):
    """ClubElo's "Portuguesa" is Venezuelan; the club of the Copa do Brasil is another one."""
    portuguesa, bahia = _club(db_session, "Portuguesa"), _club(db_session, "Bahia")
    clubelo({"Portuguesa": 1414, "Bahia": 1729})

    assert "Portuguesa" in namesakes()
    assert sync_club_ratings(db_session, NOW) == 1
    assert portuguesa.elo_basis == ELO_BASIS_BASELINE
    assert (bahia.elo, bahia.elo_basis) == (1729, ELO_BASIS_PROVIDER)


@pytest.mark.parametrize("club, right, wrong", [
    ("Club Nacional", "Nacional Montevideo", "Club Nacional"),  # Uruguay; ClubElo's own is Paraguayan.
    ("Libertad", "Libertad de Loja", "Libertad"),               # Ecuador; ClubElo's own is Paraguayan.
    ("Bohemians", "Bohemians Dublin", "Bohemians"),             # Ireland; ClubElo's own is Czech.
])
def test_an_approved_name_beats_an_equal_name_of_another_club(db_session, clubelo, club, right, wrong):
    row = _club(db_session, club)
    clubelo({wrong: 1111, right: 1642})
    sync_club_ratings(db_session, NOW)
    assert row.elo == 1642


def test_american_clubs_that_clubelo_spells_differently_are_mapped():
    names = approved_clubelo_names()
    expected = {
        "Los Angeles FC": "LAFC",
        "Vancouver Whitecaps": "Vancouver Whitecaps",
        "Argentinos JRS": "Argentinos Juniors",
        "Gremio": "Gremio",
        "Atletico-MG": "Atletico Mineiro",
        "Sporting CP": "Sporting",
    }
    assert {club: names.get(club) for club in expected} == expected
