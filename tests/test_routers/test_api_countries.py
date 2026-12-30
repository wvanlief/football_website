"""GET /api/country (the team list) and GET /api/country/{name} (#231)."""
from datetime import datetime, timedelta, timezone

import pytest

from backend.database import Fixture
from tests import factories

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _iso(kickoff):
    return kickoff.replace(tzinfo=None).isoformat()


@pytest.fixture
def world_cup(db_session):
    competition = factories.league(db_session, "World Cup", type="International",
                                   format_engine="group_knockout", badge="🏆")
    return factories.tournament(db_session, competition, season="2026")


def _teams(db, tournament, *names, group=None):
    rows = [factories.team(db, name) for name in names]
    for row in rows:
        factories.membership(db, tournament, row, group)
    return rows


def test_list_is_sorted_by_next_match_then_name(client, db_session, world_cup):
    zambia, albania, spain, france, malta, brazil = _teams(
        db_session, world_cup, "Zambia", "Albania", "Spain", "France", "Malta", "Brazil", group="C")
    spain.country_code = "ES"
    in_two_days, in_ten_days = NOW + timedelta(days=2), NOW + timedelta(days=10)
    factories.fixture(db_session, world_cup, malta, brazil, kickoff=in_ten_days)
    factories.fixture(db_session, world_cup, spain, france, kickoff=in_two_days)
    factories.fixture(db_session, world_cup, france, spain, kickoff=in_ten_days)

    body = client.get("/api/country").json()

    # Next match first, its home side before its away side, then the teams without a match.
    assert [row["name"] for row in body] == ["Spain", "France", "Malta", "Brazil", "Albania", "Zambia"]
    assert [row["next_match_date"] for row in body] == [
        _iso(in_two_days), _iso(in_two_days), _iso(in_ten_days), _iso(in_ten_days), None, None]
    # "Upcoming" means within seven days.
    assert [row["has_upcoming_game"] for row in body] == [True, True, False, False, False, False]
    assert body[0] == {
        "name": "Spain", "elo": 1500, "elo_basis": "baseline", "logo_url": "https://flagcdn.com/w80/es.png", "group_name": "C",
        "competition_name": "World Cup", "competition_badge": "🏆", "tournament_id": world_cup.id,
        "next_match_date": _iso(in_two_days), "has_upcoming_game": True,
    }


def test_list_ignores_finished_matches_and_undecided_sides(client, db_session, world_cup):
    spain, france = _teams(db_session, world_cup, "Spain", "France")
    factories.fixture(db_session, world_cup, spain, france, status="Finished", home_score=1, away_score=0,
                      kickoff=NOW + timedelta(hours=1))
    semi_final = NOW + timedelta(days=3)
    db_session.add(Fixture(tournament_id=world_cup.id, home_team_id=None, away_team_id=france.id,
                           home_team_placeholder="Winner QF1", stage="Semi-final",
                           date_utc=semi_final.replace(tzinfo=None)))
    db_session.flush()

    body = client.get("/api/country").json()

    assert [(row["name"], row["next_match_date"]) for row in body] == [("France", _iso(semi_final)), ("Spain", None)]


def test_list_covers_active_tournaments_unless_one_is_asked_for(client, db_session, world_cup):
    _teams(db_session, world_cup, "Spain")
    past = factories.tournament(db_session, world_cup.competition, season="2022", status="Completed")
    [qatar] = _teams(db_session, past, "Qatar", group="A")
    factories.fixture(db_session, past, qatar, factories.team(db_session, "Guest"), kickoff=NOW + timedelta(days=1))

    assert [row["name"] for row in client.get("/api/country").json()] == ["Spain"]

    [row] = client.get(f"/api/country?tournament_id={past.id}").json()
    assert (row["name"], row["group_name"], row["tournament_id"], row["has_upcoming_game"]) == ("Qatar", "A", past.id, True)


def test_list_is_empty_when_there_is_nothing_to_list(client, db_session, world_cup):
    assert client.get("/api/country").json() == []
    assert client.get("/api/country?tournament_id=999").json() == []


def test_detail_shows_the_group_the_form_and_the_next_matches(client, db_session, world_cup):
    spain, france, malta = _teams(db_session, world_cup, "Spain", "France", "Malta", group="B")
    spain.elo = 2050
    results = [(spain, france, 2, 0), (malta, spain, 0, 3), (spain, malta, 1, 1), (france, spain, 2, 1), (spain, france, 4, 0)]
    for days_ago, (home, away, home_score, away_score) in zip((10, 8, 6, 4, 2), results):
        factories.fixture(db_session, world_cup, home, away, status="Finished", kickoff=NOW - timedelta(days=days_ago),
                          home_score=home_score, away_score=away_score, stage="Group Stage")
    later = factories.fixture(db_session, world_cup, spain, malta, kickoff=NOW + timedelta(days=5))
    sooner = factories.fixture(db_session, world_cup, france, spain, kickoff=NOW + timedelta(days=1))
    factories.fixture(db_session, world_cup, france, malta, kickoff=NOW + timedelta(days=1))

    response = client.get(f"/api/country/Spain?tournament_id={world_cup.id}")

    assert response.status_code == 200
    body = response.json()
    assert (body["name"], body["elo"], body["group_name"]) == ("Spain", 2050, "B")
    assert body["form"] == ["W", "W", "D", "L", "W"]  # Oldest first.
    assert body["avg_goals_scored"] == 2.2 and body["is_high_scoring"] is True
    assert [match["id"] for match in body["future_matches"]] == [sooner.id, later.id]


def test_detail_shows_kickoffs_in_the_requested_time_zone(client, db_session, world_cup):
    spain, france = _teams(db_session, world_cup, "Spain", "France")
    kickoff = (NOW + timedelta(days=3)).replace(hour=20, minute=30, second=0)
    factories.fixture(db_session, world_cup, spain, france, kickoff=kickoff)

    def shown(tz):
        [match] = client.get(f"/api/country/Spain?tz={tz}").json()["future_matches"]
        return match["formatted_time"]

    assert shown("UTC") == "20:30"
    assert shown("Asia/Tokyo") == "05:30"


def test_detail_accepts_an_encoded_name(client, db_session, world_cup):
    _teams(db_session, world_cup, "Côte d'Ivoire")
    response = client.get("/api/country/C%C3%B4te%20d%27Ivoire")
    assert response.status_code == 200
    assert response.json()["name"] == "Côte d'Ivoire"


@pytest.mark.parametrize("path", ["/api/country/Atlantis", "/api/country/Atlantis?tournament_id=1", "/api/country/spain"])
def test_detail_of_an_unknown_name_is_not_found(client, db_session, world_cup, path):
    _teams(db_session, world_cup, "Spain")
    response = client.get(path)
    assert response.status_code == 404
    assert response.json() == {"detail": "Country not found"}


@pytest.mark.parametrize("path", ["/api/country?tournament_id=abc", "/api/country/Spain?tournament_id=abc"])
def test_a_tournament_id_that_is_not_a_number_is_rejected(client, path):
    assert client.get(path).status_code == 422
