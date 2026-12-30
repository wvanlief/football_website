"""Results missed on match day: club matching, call pacing, and the overdue retry."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from backend.database import Competition, ExternalTeamMapping, Fixture, Team, Tournament
from backend.services import updater
from backend.services.providers import football_data, highlightly
from backend.services.providers.football_api import FootballApiProvider
from backend.services.providers.football_data import (
    FootballDataProvider,
    apply_matches_to_existing_fixtures,
)
from backend.services.providers.highlightly import HighlightlyProvider
from backend.services.rate_limiter import APIRateLimiter, rate_limiter

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_limiter():
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def _tournament(db, name, type_="League", engine="league", api_league_id=None):
    comp = Competition(name=name, type=type_, format_engine=engine, api_league_id=api_league_id)
    db.add(comp)
    db.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db.add(tourney)
    db.flush()
    return tourney


def _team(db, name, team_type="Club"):
    team = Team(name=name, team_type=team_type, elo=1600, country_code="XXX")
    db.add(team)
    db.flush()
    return team


def _fixture(db, tourney, home, away, when, status="Scheduled"):
    fixture = Fixture(
        tournament_id=tourney.id, home_team_id=home.id, away_team_id=away.id,
        date_utc=when, stage="Regular Season", status=status,
    )
    db.add(fixture)
    db.flush()
    return fixture


def _fd(match_id, home, away, when, score=(2, 1), status="FINISHED", code="FL1"):
    def side(value):
        ext, name, short = value
        return {"id": ext, "name": name, "shortName": short}
    return football_data.normalize_match({
        "id": match_id, "utcDate": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": status,
        "competition": {"code": code}, "homeTeam": side(home), "awayTeam": side(away),
        "score": {"fullTime": {"home": score[0], "away": score[1]}},
    })


def _hl(match_id, league, home, away, when, score="2 - 1", state="Finished"):
    return {
        "id": match_id, "date": when.isoformat(), "league": {"name": league},
        "homeTeam": {"id": 1, "name": home}, "awayTeam": {"id": 2, "name": away},
        "state": {"description": state, "score": {"current": score}},
    }


# --- club matching -------------------------------------------------------

@pytest.mark.parametrize("official,short,stored,decoy", [
    ("Paris Saint-Germain FC", "PSG", "Paris Saint Germain", None),
    ("FC Famalicão", "Famalicão", "Famalicao", None),
    ("São Paulo FC", "São Paulo", "Sao Paulo", None),
    ("EC Vitória", "Vitória", "Vitoria", "Porto Vitória"),
    ("AZ", "AZ", "AZ Alkmaar", "Brazil"),
    ("Stade Rennais FC 1901", "Stade Rennais", "Rennes", None),
    ("Unlisted Spelling", "Unlisted", "Rennes", None),
    ("CA Mineiro", "Mineiro", "Atletico-MG", "America Mineiro"),
])
def test_provider_club_spelling_settles_the_fixture(db_session, official, short, stored, decoy):
    if decoy:
        _team(db_session, decoy)
    tourney = _tournament(db_session, "Ligue 1")
    club, rival = _team(db_session, stored), _team(db_session, "Lille")
    when = NOW - timedelta(days=2)
    fixture = _fixture(db_session, tourney, club, rival, when)

    result = apply_matches_to_existing_fixtures(
        db_session, [_fd(1, (10, official, short), (20, "Lille OSC", "Lille"), when)], tourney.id
    )

    assert result == (0, 1)
    assert (fixture.status, fixture.home_score, fixture.away_score) == ("Finished", 2, 1)


def test_mapping_to_a_duplicate_club_row_does_not_hide_the_fixture(db_session):
    tourney = _tournament(db_session, "Serie A")
    duplicate = _team(db_session, "Roma")
    roma, juve = _team(db_session, "AS Roma"), _team(db_session, "Juventus")
    db_session.add(ExternalTeamMapping(
        provider_name="football_data", external_id="100", team_id=duplicate.id,
    ))
    when = NOW - timedelta(days=8)
    fixture = _fixture(db_session, tourney, roma, juve, when)

    apply_matches_to_existing_fixtures(
        db_session,
        [_fd(1, (100, "AS Roma", "Roma"), (109, "Juventus FC", "Juventus"), when, code="SA")],
        tourney.id,
    )

    assert fixture.status == "Finished"


def test_unknown_club_is_not_inferred_outside_the_kickoff_window_or_role(db_session):
    tourney = _tournament(db_session, "Ligue 1")
    rennes, lille = _team(db_session, "Rennes"), _team(db_session, "Lille")
    other_day = _fixture(db_session, tourney, rennes, lille, NOW - timedelta(days=20))
    reverse = _fixture(db_session, tourney, lille, rennes, NOW - timedelta(days=2))

    result = apply_matches_to_existing_fixtures(
        db_session,
        [_fd(1, (10, "Unlisted Spelling", "Unlisted"), (20, "Lille OSC", "Lille"),
             NOW - timedelta(days=2))],
        tourney.id,
    )

    assert result == (0, 0)
    assert {other_day.status, reverse.status} == {"Scheduled"}


def test_known_opponent_that_contradicts_the_row_is_not_inferred(db_session):
    tourney = _tournament(db_session, "Ligue 1")
    lyon, lille, nice = (_team(db_session, name) for name in ("Lyon", "Lille", "Nice"))
    when = NOW - timedelta(days=2)
    fixture = _fixture(db_session, tourney, lyon, lille, when)
    _fixture(db_session, tourney, nice, lyon, NOW + timedelta(days=30))

    apply_matches_to_existing_fixtures(
        db_session, [_fd(1, (1, "Nice", "Nice"), (2, "Lille", "Lille"), when)], tourney.id
    )

    assert fixture.status == "Scheduled"


# --- call pacing ---------------------------------------------------------

class _Clock:
    def __init__(self):
        self.now, self.slept = 1_000_000.0, []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    fake = _Clock()
    with patch("backend.services.rate_limiter.time", fake):
        yield fake


def test_wait_for_slot_waits_out_the_minute_quota(clock):
    for _ in range(APIRateLimiter.LIMITS["highlightly"]["per_min"]):
        assert rate_limiter.try_call("highlightly")
    assert rate_limiter.wait_for_slot("highlightly") is True
    assert 0 < sum(clock.slept) <= 61
    assert rate_limiter.try_call("highlightly")


def test_wait_for_slot_does_not_wait_for_the_daily_quota(clock):
    for _ in range(APIRateLimiter.LIMITS["highlightly"]["per_day"]):
        rate_limiter.wait_for_slot("highlightly")
        assert rate_limiter.try_call("highlightly")
    clock.slept.clear()
    clock.now += 61
    assert rate_limiter.wait_for_slot("highlightly") is False
    assert clock.slept == []


def test_daily_overlay_reaches_competitions_past_the_tenth(db_session, clock, monkeypatch):
    """A day cut at the page limit asks for the missing competitions by name, beyond the minute quota."""
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    for index in range(14):
        _tournament(db_session, f"Cup {index}", type_="Cup", engine="cup")
    db_session.commit()
    asked = []

    def respond(url, **kwargs):
        if not rate_limiter.try_call(kwargs["provider"]):
            raise RuntimeError("rate limited")
        asked.append(url)
        if "leagueName" in url:
            return {"data": [], "pagination": {"totalCount": 0}}
        row = _hl(1, "Other League", "A", "B", NOW)
        return {"data": [row] * 100, "pagination": {"totalCount": 500}}

    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([], False)), \
         patch("backend.services.providers.highlightly.fetch_json_with_retry", side_effect=respond):
        updater.sync_non_fd_date_overlay(db_session, ["2026-12-27"])

    assert sum("leagueName" not in url for url in asked) == 3
    assert sum("leagueName" in url for url in asked) == 14


def test_overlay_skips_a_league_whose_day_is_already_settled(db_session):
    tourney = _tournament(db_session, "Süper Lig")
    a, b = _team(db_session, "Galatasaray"), _team(db_session, "Kocaelispor")
    done = _fixture(db_session, tourney, a, b, NOW - timedelta(days=1), status="Finished")
    db_session.commit()

    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([], False)), \
         patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=[]) as fetch:
        updater.sync_non_fd_date_overlay(db_session, ["2026-12-27"])
        fetch.assert_not_called()
        done.status = "Scheduled"
        db_session.commit()
        updater.sync_non_fd_date_overlay(db_session, ["2026-12-27"])
        fetch.assert_called_once()


def test_football_api_error_body_counts_as_a_failure():
    body = {"errors": {"plan": "Free plans do not have access to this date."}, "response": []}
    with patch("backend.services.providers.football_api.fetch_json_with_retry", return_value=body):
        assert FootballApiProvider(api_key="k").fetch_fixtures_by_date("2026-12-27") == ([], True)
    with patch("backend.services.providers.football_api.fetch_json_with_retry",
               return_value={"errors": [], "response": []}):
        assert FootballApiProvider(api_key="k").fetch_fixtures_by_date("2026-12-27") == ([], False)


# --- overdue retry -------------------------------------------------------

def test_overdue_football_data_result_is_recovered_weeks_later(db_session, monkeypatch):
    monkeypatch.setenv("FOOTBALL_DATA_ORG_KEY", "test")
    tourney = _tournament(db_session, "Ligue 1")
    a, b, c = (_team(db_session, name) for name in ("Lyon", "Lille", "Nice"))
    old = NOW - timedelta(days=60)
    missed = _fixture(db_session, tourney, a, b, old)
    settled = _fixture(db_session, tourney, b, c, old, status="Finished")
    settled.home_score, settled.away_score = 0, 0
    db_session.commit()
    season = [
        _fd(1, (1, "Lyon", "Lyon"), (2, "Lille", "Lille"), old),
        _fd(2, (2, "Lille", "Lille"), (3, "Nice", "Nice"), old, score=(5, 5)),
    ]

    with patch.object(FootballDataProvider, "fetch_fixtures", return_value=season) as fetch:
        result = updater.retry_overdue_results(db_session, now=NOW)

    fetch.assert_called_once()
    assert missed.status == "Finished"
    assert (settled.home_score, settled.away_score) == (0, 0)  # only overdue rows are touched
    assert result == {"overdue": 1, "recovered": 1}


def test_overdue_highlightly_result_is_recovered_without_creating_rows(db_session, monkeypatch):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    tourney = _tournament(db_session, "Süper Lig")
    a, b = _team(db_session, "Galatasaray"), _team(db_session, "Kocaelispor")
    old = NOW - timedelta(days=40)
    missed = _fixture(db_session, tourney, a, b, old)
    db_session.commit()
    rows = [
        _hl(1, "Süper Lig", "Galatasaray", "Kocaelispor", old),
        _hl(2, "Süper Lig", "Unknown FC", "Other FC", old),
    ]

    with patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=list(map(highlightly.normalize_match, rows))):
        result = updater.retry_overdue_results(db_session, now=NOW)

    assert (missed.status, missed.home_score, missed.away_score) == ("Finished", 2, 1)
    assert result["recovered"] == 1
    assert db_session.query(Fixture).count() == 1
    assert db_session.query(Team).count() == 2


def test_overdue_retry_ignores_a_same_name_league_of_another_country(db_session, monkeypatch):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    tourney = _tournament(db_session, "FA Cup", type_="Cup", engine="cup")
    a, b = _team(db_session, "Arsenal"), _team(db_session, "Chelsea")
    old = NOW - timedelta(days=3)
    missed = _fixture(db_session, tourney, a, b, old)
    db_session.commit()
    row = _hl(1, "FA Cup", "Arsenal", "Chelsea", old)

    def from_country(code, name):
        return [highlightly.normalize_match({**row, "country": {"code": code, "name": name}})]

    with patch.object(HighlightlyProvider, "fetch_matches_by_date") as fetch:
        fetch.return_value = from_country("MY", "Malaysia")
        assert updater.retry_overdue_results(db_session, now=NOW)["recovered"] == 0
        fetch.return_value = from_country("GB-ENG", "England")
        assert updater.retry_overdue_results(db_session, now=NOW)["recovered"] == 1
    assert missed.status == "Finished"


def test_retry_ignores_future_recent_and_inactive_fixtures(db_session, monkeypatch):
    monkeypatch.setenv("FOOTBALL_DATA_ORG_KEY", "test")
    tourney = _tournament(db_session, "Ligue 1")
    a, b = _team(db_session, "Lyon"), _team(db_session, "Lille")
    _fixture(db_session, tourney, a, b, NOW + timedelta(hours=2))
    _fixture(db_session, tourney, b, a, NOW - timedelta(hours=1), status="Live")
    past = _tournament(db_session, "Serie A")
    past.status = "Completed"
    _fixture(db_session, past, a, b, NOW - timedelta(days=200))
    db_session.commit()

    with patch.object(FootballDataProvider, "fetch_fixtures") as fetch:
        assert updater.retry_overdue_results(db_session, now=NOW) == {"overdue": 0, "recovered": 0}
    fetch.assert_not_called()


def test_postponed_match_stays_unfinished(db_session, monkeypatch):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    tourney = _tournament(db_session, "Süper Lig")
    a, b = _team(db_session, "Galatasaray"), _team(db_session, "Kocaelispor")
    old = NOW - timedelta(days=3)
    fixture = _fixture(db_session, tourney, a, b, old)
    db_session.commit()
    row = _hl(1, "Süper Lig", "Galatasaray", "Kocaelispor", old, score=None, state="Postponed")

    with patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=[highlightly.normalize_match(row)]):
        assert updater.retry_overdue_results(db_session, now=NOW)["recovered"] == 0
    assert fixture.status == "Scheduled"


def test_highlightly_retry_stays_in_budget_and_rotates(db_session, monkeypatch):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    a, b = _team(db_session, "Galatasaray"), _team(db_session, "Kocaelispor")
    count = updater.OVERDUE_HIGHLIGHTLY_CALLS + 5
    for index in range(count):
        _fixture(db_session, _tournament(db_session, f"League {index:02d}"), a, b, NOW - timedelta(days=9))
    db_session.commit()
    seen = set()

    for day in range(count):
        with patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=[]) as fetch:
            updater.retry_overdue_results(db_session, now=NOW + timedelta(days=day))
        assert fetch.call_count == updater.OVERDUE_HIGHLIGHTLY_CALLS
        seen |= {call.kwargs["league_name"] for call in fetch.call_args_list}

    assert len(seen) == count


def test_daily_update_runs_the_retry_and_survives_its_failure(db_session):
    with patch.object(updater, "sync_global_date_results", return_value=(0, 1)), \
         patch.object(updater, "sync_non_fd_date_overlay", return_value=(0, 0)), \
         patch.object(updater, "retry_overdue_results", side_effect=RuntimeError("boom")) as retry, \
         patch("backend.services.feed_builder.build_fixtures_feed_cache"):
        assert updater.update_results_and_odds(db_session)["status"] == "success"
    retry.assert_called_once()


def test_one_club_match_from_another_competition_is_ignored(db_session):
    tourney = _tournament(db_session, "Ligue 1")
    rennes, lille = _team(db_session, "Rennes"), _team(db_session, "Lille")
    when = NOW - timedelta(days=2)
    fixture = _fixture(db_session, tourney, rennes, lille, when)
    match = _fd(1, (10, "Stade Rennais FC 1901", "Stade Rennais"), (20, "Lille", "Lille"), when, code="CL")

    assert apply_matches_to_existing_fixtures(db_session, [match], tourney.id) == (0, 0)
    assert fixture.status == "Scheduled"


# --- Highlightly league names, countries and moved dates ------------------

def _country(row, name):
    return {**row, "country": {"name": name}}


@pytest.mark.parametrize("ours,theirs,country", [
    ("Belgian Pro League", "Jupiler Pro League", "Belgium"),
    ("Scottish Premiership", "Premiership", "Scotland"),
])
def test_retry_asks_highlightly_by_its_own_league_name(db_session, monkeypatch, ours, theirs, country):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    tourney = _tournament(db_session, ours)
    a, b = _team(db_session, "Union St. Gilloise"), _team(db_session, "Lommel United")
    stored = NOW - timedelta(days=9)
    played = stored + timedelta(days=1, hours=3)
    fixture = _fixture(db_session, tourney, a, b, stored)
    db_session.commit()
    row = _country(_hl(1, theirs, "Union Saint-Gilloise", "Lommel SK", played), country)

    with patch("backend.services.providers.highlightly.fetch_json_with_retry",
               return_value={"data": [row], "pagination": {"totalCount": 1}}) as fetch:
        assert updater.retry_overdue_results(db_session, now=NOW)["recovered"] == 1

    url = fetch.call_args.args[0]
    assert f"leagueName={theirs.replace(' ', '+')}" in url and f"countryName={country}" in url
    assert fixture.date_utc.replace(tzinfo=timezone.utc) == played
    assert db_session.query(Team).count() == 2


def test_same_cup_name_from_another_country_is_not_imported(db_session):
    _tournament(db_session, "FA Cup", type_="Cup", engine="cup")
    db_session.commit()
    when = NOW - timedelta(days=1)
    thai = _country(_hl(1, "FA Cup", "Warin Chamrap", "Romklao United", when), "Thailand")
    english = _country(_hl(2, "FA Cup", "Truro City", "Sutton United", when), "England")

    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([], False)), \
         patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=list(map(highlightly.normalize_match, (thai, english)))):
        assert updater.sync_non_fd_date_overlay(db_session, ["2026-12-27"]) == (1, 0)

    assert {team.name for team in db_session.query(Team)} == {"Truro City", "Sutton United"}


def test_overlay_never_adds_clubs_or_matches_to_a_seeded_league(db_session):
    tourney = _tournament(db_session, "Belgian Pro League")
    a, b = _team(db_session, "Union St. Gilloise"), _team(db_session, "Genk")
    when = NOW - timedelta(days=1)
    fixture = _fixture(db_session, tourney, a, b, when)
    db_session.commit()
    rows = [_country(row, "Belgium") for row in (
        _hl(1, "Jupiler Pro League", "Union Saint-Gilloise", "Genk", when),
        _hl(2, "Jupiler Pro League", "Unheard Of", "Also Unheard Of", when),
    )]

    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([], False)), \
         patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=list(map(highlightly.normalize_match, rows))):
        updater.sync_non_fd_date_overlay(db_session, ["2026-12-27"])

    assert fixture.status == "Finished"
    assert (db_session.query(Team).count(), db_session.query(Fixture).count()) == (2, 1)


def test_overlay_asks_by_highlightlys_name_when_the_day_is_cut_and_only_settles(db_session, monkeypatch):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    monkeypatch.setattr(rate_limiter, "wait_for_slot", lambda provider: True)
    when = NOW - timedelta(days=1)
    tourney = _tournament(db_session, "Scottish Premiership")
    fixture = _fixture(db_session, tourney, _team(db_session, "Celtic"), _team(db_session, "Rangers"), when)
    turkish = _tournament(db_session, "Süper Lig")
    _fixture(db_session, turkish, _team(db_session, "Rizespor"), _team(db_session, "Göztepe"), when)
    db_session.commit()
    rows = [
        _country(_hl(1, "Premiership", "Celtic", "Rangers", when, score="9 - 9"), "Northern Ireland"),
        _country(_hl(2, "Premiership", "Celtic", "Rangers", when), "Scotland"),
        _country(_hl(3, "Premiership", "Unheard Of", "Also Unheard Of", when), "Scotland"),
    ]
    by_name = []

    def fetch(url, **kwargs):
        if "leagueName" not in url:  # 300 matches read, 301 exist
            other = [_country(_hl(9, "Other League", "X", "Y", when), "Peru")] * 100
            return {"data": other, "pagination": {"totalCount": 301}}
        by_name.append(url)
        found = rows if "leagueName=Premiership" in url else []
        return {"data": found, "pagination": {"totalCount": len(found)}}

    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([], False)), \
         patch("backend.services.providers.highlightly.fetch_json_with_retry", side_effect=fetch):
        assert updater.sync_non_fd_date_overlay(db_session, [when.date().isoformat()]) == (0, 1)

    assert (fixture.status, fixture.home_score, fixture.away_score) == ("Finished", 2, 1)
    assert (db_session.query(Team).count(), db_session.query(Fixture).count()) == (4, 2)
    # Only a country name seen in the live API is sent: a wrong spelling would return nothing.
    assert ["countryName=Scotland" in url for url in by_name] == [True, False]
    assert "countryName" not in by_name[1]


def test_moved_match_uses_the_nearest_meeting_only(db_session, monkeypatch):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "test")
    tourney = _tournament(db_session, "Scottish Premiership")
    a, b = _team(db_session, "Celtic"), _team(db_session, "Rangers")
    first = _fixture(db_session, tourney, a, b, NOW - timedelta(days=90))
    second = _fixture(db_session, tourney, a, b, NOW - timedelta(days=20))
    db_session.commit()

    def played(when):
        row = _country(_hl(1, "Premiership", "Celtic", "Rangers FC", when), "Scotland")
        with patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=[highlightly.normalize_match(row)]), \
             patch.object(HighlightlyProvider, "fetch_fixtures", return_value=[highlightly.normalize_match(row)]):
            updater.retry_overdue_results(db_session, now=NOW)

    played(NOW - timedelta(days=50))
    assert {first.status, second.status} == {"Scheduled"}
    played(NOW - timedelta(days=18))
    assert (first.status, second.status) == ("Scheduled", "Finished")


def test_large_backlogs_go_first_and_every_other_competition_gets_a_turn():
    class T:
        def __init__(self, id_):
            self.id = id_
    tournaments = [T(i) for i in range(20)]
    overdue = {t.id: [None] * (100 + t.id if t.id >= 14 else 1) for t in tournaments}
    orders = [[t.id for t in updater._retry_order(tournaments, overdue, day)] for day in range(16)]
    assert all(order[:4] == [19, 18, 17, 16] and sorted(order) == list(range(20)) for order in orders)
    assert {order[4] for order in orders} == set(range(16))
