"""Live score poll: Highlightly first, one API-Football fallback, score-only cache patch."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.database import Competition, Fixture, Team, Tournament
from backend.services.providers.football_api import FootballApiProvider
from backend.services.providers.football_data import apply_matches_to_existing_fixtures
from backend.services.providers.highlightly import HighlightlyProvider, _status_and_scores
from backend.services.queries import _FIXTURES_CACHE, _RECOMMENDED_CACHE
from backend.services.updater import update_live_scores
from backend.services import queries, updater


def test_live_queries_exclude_stale_rows_at_nine_hour_boundary(db_session, monkeypatch):
    now = datetime(2026, 10, 4, 0, 10, tzinfo=timezone.utc)
    start, end = queries.match_window_bounds(now)
    monkeypatch.setattr(queries, "match_window_bounds", lambda: (start, end))
    _comp, tourney = _competition(db_session, "Premier League")
    home, away = _pair(db_session, "Arsenal", "Chelsea")
    dates = [start - timedelta(hours=9, seconds=1), start - timedelta(hours=9),
             start - timedelta(hours=1), now]
    fixtures = []
    for index, kickoff in enumerate(dates):
        fixture, _ = _fixture(db_session, tourney, home, away, api_id=f"fd_{index}", status="Live")
        fixture.date_utc = kickoff
        fixtures.append(fixture)
    db_session.commit()
    expected = {fixture.id for fixture in fixtures[1:]}
    assert {f.id for f in queries.fixtures_in_match_window(db_session)} == expected
    assert {row["id"] for row in queries.list_match_window_scores(db_session)} == expected


@pytest.mark.parametrize("miss", [None, "empty", "error"])
def test_live_poll_queries_distinct_kickoff_dates_and_preserves_fallback(db_session, monkeypatch, miss):
    now = datetime(2026, 10, 4, 0, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(queries, "match_window_bounds", lambda: queries_bounds)
    queries_bounds = (now - timedelta(hours=3), now + timedelta(minutes=15))
    _comp, tourney = _competition(db_session, "Premier League", api_league_id=39)
    fixtures = []
    for index, minutes in enumerate([60, 45, 5]):
        home, away = _pair(db_session, f"Home {index}", f"Away {index}")
        fixture, _ = _fixture(db_session, tourney, home, away, api_id=f"fd_{index}")
        fixture.date_utc = now - timedelta(minutes=minutes)
        fixtures.append(fixture)
    db_session.commit()
    calls, fallback_calls = [], []

    def fetch(self, date, league_name=None):
        calls.append((date, league_name))
        if date == "2026-10-03" and miss:
            if miss == "error":
                raise RuntimeError("provider unavailable")
            return []
        return [_hl(f.id, f.date_utc, "Premier League", f.home_team.name, f.away_team.name,
                    "Second half", "2-1") for f in fixtures if f.date_utc.date().isoformat() == date]

    def fallback(self):
        fallback_calls.append(True)
        return [_fa(f.id, f.date_utc, 39, "Premier League", f.home_team.name, f.away_team.name,
                    "2H", 2, 1) for f in fixtures[:2]], False

    monkeypatch.setattr(HighlightlyProvider, "fetch_matches_by_date", fetch)
    monkeypatch.setattr(FootballApiProvider, "fetch_live_fixtures", fallback)
    assert updater.sync_global_live_scores(db_session) == (3, 0)
    assert calls == [("2026-10-03", None), ("2026-10-04", None)]
    assert len(fallback_calls) == int(miss is not None)
    assert all((f.status, f.home_score, f.away_score) == ("Live", 2, 1) for f in fixtures)


def _forbid(message):
    def _call(*_args, **_kwargs):
        raise AssertionError(message)

    return _call


@pytest.fixture(autouse=True)
def isolated_feed_cache(tmp_path, monkeypatch):
    cache_path = tmp_path / "fixtures_feed_cache.json"
    monkeypatch.setattr("backend.services.feed_builder.CACHE_FILE_PATH", str(cache_path))
    monkeypatch.setattr("backend.services.feed_builder.build_fixtures_feed_cache", _forbid("rebuild"))
    monkeypatch.setattr("backend.services.updater.sync_football_data_matches", _forbid("football-data"))
    monkeypatch.setattr(
        "backend.services.updater.recalculate_tournament_team_standings",
        _forbid("standings"),
    )
    monkeypatch.setattr("backend.services.updater.propagate_knockout_fixtures", _forbid("knockout"))
    monkeypatch.setattr("backend.services.lifecycle.finish_fixture", _forbid("finish_fixture"))
    monkeypatch.setattr(
        "backend.services.format_adapters.CompetitionSyncAdapter.sync_live_scores",
        _forbid("adapter live"),
    )
    return cache_path


def _keys(monkeypatch):
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "hl-test")
    monkeypatch.setenv("FOOTBALLAPI_API_KEY", "fa-test")


def _install_fetch(monkeypatch, handler):
    monkeypatch.setattr("backend.services.providers.highlightly.fetch_json_with_retry", handler)
    monkeypatch.setattr("backend.services.providers.football_api.fetch_json_with_retry", handler)


def _competition(db, name, api_league_id=None):
    comp = Competition(
        name=name,
        type="League",
        format_engine="league",
        api_league_id=api_league_id,
    )
    db.add(comp)
    db.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db.add(tourney)
    db.flush()
    return comp, tourney


def _pair(db, home_name, away_name):
    home = Team(name=home_name, elo=1800)
    away = Team(name=away_name, elo=1700)
    db.add_all([home, away])
    db.flush()
    return home, away


def _fixture(db, tourney, home, away, *, api_id="fd_4242", minutes_ago=30, status="Scheduled"):
    kickoff = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    fixture = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        api_id=api_id,
        stage="Regular Season",
        status=status,
        date_utc=kickoff,
        winner_id=None,
        watchability_score=91.5,
    )
    db.add(fixture)
    db.commit()
    db.refresh(fixture)
    return fixture, kickoff


def _hl(match_id, kickoff, league, home, away, description, score):
    return {
        "id": match_id,
        "date": kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "league": {"name": league},
        "homeTeam": {"id": 1, "name": home},
        "awayTeam": {"id": 2, "name": away},
        "state": {"description": description, "score": {"current": score}},
    }


def _fa(match_id, kickoff, league_id, league_name, home, away, short, home_goals, away_goals):
    return {
        "fixture": {
            "id": match_id,
            "date": kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": {"short": short},
        },
        "league": {"id": league_id, "name": league_name},
        "teams": {
            "home": {"id": 10, "name": home},
            "away": {"id": 11, "name": away},
        },
        "goals": {"home": home_goals, "away": away_goals},
    }


def test_in_play_states_including_extra_time_are_live():
    assert _status_and_scores({
        "state": {"description": "Second half", "score": {"current": "2-1"}},
    }) == ("Live", 2, 1)
    assert _status_and_scores({
        "state": {"description": "Extra time", "score": {"current": "1-1"}},
    }) == ("Live", 1, 1)
    assert _status_and_scores({
        "state": {"description": "Penalties", "score": {"current": "1-1"}},
    }) == ("Live", 1, 1)
    assert _status_and_scores({
        "state": {"description": "Break", "score": {"current": "1-1"}},
    }) == ("Live", 1, 1)
    assert _status_and_scores({
        "state": {"description": "After extra time", "score": {"current": "2-1"}},
    }) == ("Finished", 2, 1)
    assert _status_and_scores({
        "state": {"description": "After penalties", "score": {"current": "2-1"}},
    }) == ("Finished", 2, 1)


def test_highlightly_second_half_updates_fd_fixture_and_patches_score_only(
    db_session, monkeypatch, isolated_feed_cache
):
    _keys(monkeypatch)
    _comp, tourney = _competition(db_session, "Premier League", api_league_id=39)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    fixture, kickoff = _fixture(db_session, tourney, arsenal, chelsea, api_id="fd_4242")
    kickoff_before = fixture.date_utc
    team_count = db_session.query(Team).count()
    fixture_count = db_session.query(Fixture).count()

    other = {
        "id": fixture.id + 1000,
        "status": "Scheduled",
        "score": None,
        "watchability": {"overall": 40},
        "reasons": ["leave me"],
    }
    target = {
        "id": fixture.id,
        "status": "Scheduled",
        "score": None,
        "watchability": {"overall": 88, "tier": "Must Watch"},
        "reasons": ["derby"],
        "odds": {"home": 1.5, "draw": 3.2, "away": 4.1},
        "home_team": {"name": "Arsenal"},
    }
    isolated_feed_cache.write_text(json.dumps({
        "updated_at": "frozen",
        "total_fixtures": 2,
        "fixtures": [target, other],
    }), encoding="utf-8")
    _FIXTURES_CACHE["stale"] = (0, {"old": True})
    _RECOMMENDED_CACHE["stale"] = (0, [])

    calls = []

    def fetch(url, headers=None, **kwargs):
        calls.append(url)
        if "highlightly.net" in url:
            assert kwargs.get("use_cache") is False
            assert kwargs.get("provider") == "highlightly"
            return {
                "data": [
                    _hl(9001, kickoff, "Premier League", "Arsenal", "Chelsea", "Second half", "2-1"),
                    _hl(9002, kickoff, "Major League Soccer", "Inter Miami", "LA Galaxy", "Second half", "1-0"),
                ],
                "pagination": {"totalCount": 2},
            }
        raise AssertionError(url)

    _install_fetch(monkeypatch, fetch)
    result = update_live_scores(db_session, force=False)

    assert result["status"] == "success"
    assert result["fixtures_updated_live"] == 1
    assert result["fixtures_finished"] == 0
    assert len(calls) == 1
    assert "leagueName" not in calls[0]
    assert "live=all" not in calls[0]
    assert "football-data.org" not in calls[0]

    db_session.refresh(fixture)
    assert fixture.status == "Live"
    assert fixture.home_score == 2
    assert fixture.away_score == 1
    assert fixture.api_id == "fd_4242"
    assert fixture.winner_id is None
    assert fixture.watchability_score == 91.5
    assert fixture.date_utc == kickoff_before
    assert db_session.query(Team).count() == team_count
    assert db_session.query(Fixture).count() == fixture_count
    assert db_session.query(Team).filter(Team.name == "Inter Miami").count() == 0

    cached = json.loads(isolated_feed_cache.read_text(encoding="utf-8"))
    assert cached["updated_at"] == "frozen"
    assert cached["total_fixtures"] == 2
    by_id = {item["id"]: item for item in cached["fixtures"]}
    assert by_id[fixture.id]["status"] == "Live"
    assert by_id[fixture.id]["score"] == "2 - 1"
    assert by_id[fixture.id]["watchability"] == {"overall": 88, "tier": "Must Watch"}
    assert by_id[fixture.id]["reasons"] == ["derby"]
    assert by_id[fixture.id]["odds"] == {"home": 1.5, "draw": 3.2, "away": 4.1}
    assert by_id[fixture.id]["home_team"] == {"name": "Arsenal"}
    assert by_id[other["id"]] == other
    assert _FIXTURES_CACHE == {}
    assert _RECOMMENDED_CACHE == {}


def test_live_finished_match_is_settled_by_the_next_daily_sync(
    db_session, monkeypatch, isolated_feed_cache
):
    """The poll stores Finished and the score only; the daily sync settles the row.

    The daily sync used to skip it because status and score already matched,
    so the match never got a winner, streaks, or knockout propagation (#217).
    """
    _keys(monkeypatch)
    _comp, tourney = _competition(db_session, "Premier League", api_league_id=39)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    fixture, kickoff = _fixture(db_session, tourney, arsenal, chelsea, api_id="fd_4242", status="Live")
    fixture.home_score = 2
    fixture.away_score = 1
    db_session.commit()

    def fetch(url, headers=None, **kwargs):
        if "highlightly.net" in url:
            return {
                "data": [_hl(9001, kickoff, "Premier League", "Arsenal", "Chelsea", "Finished", "3-1")],
                "pagination": {"totalCount": 1},
            }
        raise AssertionError(url)

    _install_fetch(monkeypatch, fetch)
    result = update_live_scores(db_session, force=False)

    assert result["fixtures_updated_live"] == 0
    assert result["fixtures_finished"] == 1
    db_session.refresh(fixture)
    assert fixture.status == "Finished"
    assert fixture.home_score == 3
    assert fixture.away_score == 1
    assert fixture.winner_id is None
    assert fixture.watchability_score == 91.5
    assert fixture.api_id == "fd_4242"

    # Next daily sync: Football-Data.org reports the same final score.
    # apply_matches_to_existing_fixtures binds its own finish_fixture, so the
    # autouse guard on backend.services.lifecycle.finish_fixture does not apply.
    updated, finished = apply_matches_to_existing_fixtures(
        db_session,
        [{
            "id": 4242,
            "utcDate": kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": "FINISHED",
            "homeTeam": {"name": "Arsenal"},
            "awayTeam": {"name": "Chelsea"},
            "score": {"fullTime": {"home": 3, "away": 1}},
        }],
        tournament_id=tourney.id,
    )
    db_session.commit()

    assert (updated, finished) == (0, 1)
    db_session.refresh(fixture)
    db_session.refresh(arsenal)
    db_session.refresh(chelsea)
    assert (fixture.status, fixture.home_score, fixture.away_score) == ("Finished", 3, 1)
    assert fixture.winner_id == arsenal.id
    assert (arsenal.win_streak, arsenal.draw_streak, arsenal.loss_streak) == (1, 0, 0)
    assert (chelsea.win_streak, chelsea.draw_streak, chelsea.loss_streak) == (0, 0, 1)


def test_blank_api_id_takes_highlightly_stamp(db_session, monkeypatch):
    _keys(monkeypatch)
    _comp, tourney = _competition(db_session, "Premier League", api_league_id=39)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    fixture, kickoff = _fixture(db_session, tourney, arsenal, chelsea, api_id=None)

    def fetch(url, headers=None, **kwargs):
        if "highlightly.net" in url:
            return {
                "data": [_hl(9001, kickoff, "Premier League", "Arsenal", "Chelsea", "Second half", "1-0")],
                "pagination": {"totalCount": 1},
            }
        raise AssertionError(url)

    _install_fetch(monkeypatch, fetch)
    update_live_scores(db_session, force=False)
    db_session.refresh(fixture)
    assert fixture.api_id == "hl_9001"
    assert fixture.status == "Live"
    assert fixture.home_score == 1


def test_api_football_fallback_covers_highlightly_miss_and_ignores_unknown_league(
    db_session, monkeypatch
):
    _keys(monkeypatch)
    _pl, pl_tourney = _competition(db_session, "Premier League", api_league_id=39)
    _liga, liga_tourney = _competition(db_session, "La Liga", api_league_id=140)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    madrid, barca = _pair(db_session, "Real Madrid", "Barcelona")
    pl_fixture, pl_kickoff = _fixture(db_session, pl_tourney, arsenal, chelsea, api_id="fd_111")
    liga_fixture, liga_kickoff = _fixture(db_session, liga_tourney, madrid, barca, api_id=None)
    team_count = db_session.query(Team).count()
    fixture_count = db_session.query(Fixture).count()
    calls = []

    def fetch(url, headers=None, **kwargs):
        calls.append(url)
        if "highlightly.net" in url:
            return {
                "data": [_hl(1, pl_kickoff, "Premier League", "Arsenal", "Chelsea", "Second half", "2-1")],
                "pagination": {"totalCount": 1},
            }
        if "live=all" in url:
            assert kwargs.get("use_cache") is False
            assert kwargs.get("provider") == "football_api"
            return {
                "response": [
                    _fa(50, pl_kickoff, 39, "Premier League", "Arsenal", "Chelsea", "1H", 0, 0),
                    _fa(60, liga_kickoff, 140, "La Liga", "Real Madrid", "Barcelona", "2H", 1, 0),
                    _fa(70, liga_kickoff, 99999, "Andorran First Division", "FC Andorra", "UE Santa Coloma", "1H", 3, 0),
                ]
            }
        raise AssertionError(url)

    _install_fetch(monkeypatch, fetch)
    result = update_live_scores(db_session, force=False)

    assert result["fixtures_updated_live"] == 2
    assert [url for url in calls if "live=all" in url] == [
        "https://v3.football.api-sports.io/fixtures?live=all"
    ]
    assert sum("highlightly.net" in url for url in calls) == 1
    assert not any("football-data.org" in url for url in calls)

    db_session.refresh(pl_fixture)
    db_session.refresh(liga_fixture)
    assert pl_fixture.status == "Live"
    assert pl_fixture.home_score == 2
    assert pl_fixture.away_score == 1
    assert pl_fixture.api_id == "fd_111"
    assert liga_fixture.status == "Live"
    assert liga_fixture.home_score == 1
    assert liga_fixture.away_score == 0
    assert liga_fixture.api_id == "fa_60"
    assert db_session.query(Team).count() == team_count
    assert db_session.query(Fixture).count() == fixture_count
    assert db_session.query(Team).filter(Team.name == "FC Andorra").count() == 0


def test_live_poll_includes_mapped_leagues_and_conference_alias(db_session, monkeypatch):
    _keys(monkeypatch)
    _pl, pl_tourney = _competition(db_session, "Premier League", api_league_id=39)
    _conf, conf_tourney = _competition(db_session, "UEFA Conference League", api_league_id=848)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    fiorentina, betis = _pair(db_session, "Fiorentina", "Real Betis")
    pl_fixture, pl_kickoff = _fixture(db_session, pl_tourney, arsenal, chelsea, api_id="fd_39")
    conf_fixture, conf_kickoff = _fixture(db_session, conf_tourney, fiorentina, betis, api_id="fd_848")
    calls = []

    def fetch(url, headers=None, **kwargs):
        calls.append(url)
        return {
            "data": [
                _hl(1, pl_kickoff, "Premier League", "Arsenal", "Chelsea", "First half", "1-0"),
                _hl(2, conf_kickoff, "UEFA Europa Conference League",
                    "Fiorentina", "Real Betis", "Second half", "0-1"),
            ],
            "pagination": {"totalCount": 2},
        }

    _install_fetch(monkeypatch, fetch)
    result = update_live_scores(db_session, force=False)

    assert result["fixtures_updated_live"] == 2
    assert len(calls) == 1
    db_session.refresh(pl_fixture)
    db_session.refresh(conf_fixture)
    assert (pl_fixture.status, pl_fixture.home_score, pl_fixture.away_score) == ("Live", 1, 0)
    assert (conf_fixture.status, conf_fixture.home_score, conf_fixture.away_score) == ("Live", 0, 1)
    assert pl_fixture.api_id == "fd_39"
    assert conf_fixture.api_id == "fd_848"


# --- one Highlightly query per date (#257) ---------------------------------

def _serve(monkeypatch, pages, live_all=(), total=None):
    """Serve Highlightly ``pages`` by offset (an exception is raised) and one live=all body. Returns the URLs."""
    _keys(monkeypatch)
    calls = []

    def fetch(url, headers=None, **kwargs):
        calls.append(url)
        if "live=all" in url:
            return {"response": list(live_all)}
        assert "leagueName" not in url
        page = pages[int(url.rsplit("offset=", 1)[1]) // 100]
        if isinstance(page, Exception):
            raise page
        if isinstance(page, dict):
            return page
        count = sum(len(p) for p in pages if isinstance(p, list))
        return {"data": page, "pagination": {"totalCount": total or count}}

    _install_fetch(monkeypatch, fetch)
    return calls


def _filler(count, kickoff):
    return [_hl(90000 + i, kickoff, "Other League", f"X{i}", f"Y{i}", "Second half", "0-0") for i in range(count)]


def _two_matches(db):
    """One Premier League and one Serie A match in the live window, on the same date."""
    fixtures = []
    kickoff = datetime.now(timezone.utc) - timedelta(minutes=30)
    for name, league_id, home, away in [
        ("Premier League", 39, "Arsenal", "Chelsea"), ("Serie A", 135, "Juventus", "Inter"),
    ]:
        _comp, tourney = _competition(db, name, api_league_id=league_id)
        fixture, _ = _fixture(db, tourney, *_pair(db, home, away), api_id=f"fd_{league_id}")
        fixture.date_utc = kickoff
        fixtures.append(fixture)
    db.commit()
    return (*fixtures, kickoff)


def _state(fixture):
    return fixture.status, fixture.home_score, fixture.away_score


def test_live_competitions_of_one_date_share_one_highlightly_call(db_session, monkeypatch):
    epl, serie_a, kickoff = _two_matches(db_session)
    calls = _serve(monkeypatch, [[
        _hl(1, kickoff, "Premier League", "Arsenal", "Chelsea", "Second half", "2-1"),
        _hl(2, kickoff, "Serie A", "Juventus", "Inter", "First half", "0-1"),
    ]])

    assert updater.sync_global_live_scores(db_session) == (2, 0)
    assert len(calls) == 1
    assert f"date={kickoff.date().isoformat()}&" in calls[0]
    assert (_state(epl), _state(serie_a)) == (("Live", 2, 1), ("Live", 0, 1))


def test_live_reads_the_second_page_of_a_busy_day(db_session, monkeypatch):
    epl, serie_a, kickoff = _two_matches(db_session)
    calls = _serve(monkeypatch, [
        [_hl(1, kickoff, "Premier League", "Arsenal", "Chelsea", "Second half", "2-1")] + _filler(99, kickoff),
        [_hl(2, kickoff, "Serie A", "Juventus", "Inter", "First half", "0-1")],
    ])

    assert updater.sync_global_live_scores(db_session) == (2, 0)
    assert [url.rsplit("&", 1)[1] for url in calls] == ["offset=0", "offset=100"]
    assert (_state(epl), _state(serie_a)) == (("Live", 2, 1), ("Live", 0, 1))


def test_live_finds_leagues_under_highlightlys_own_names(db_session, monkeypatch, capsys):
    """The whole-date answer says "Jupiler Pro League" and "Premiership"; Northern Ireland has a "Premiership" too."""
    kickoff = datetime.now(timezone.utc) - timedelta(minutes=30)
    fixtures = []
    for name, league_id, home, away in [
        ("Belgian Pro League", 144, "Genk", "Gent"), ("Scottish Premiership", 179, "Celtic", "Rangers"),
    ]:
        _comp, tourney = _competition(db_session, name, api_league_id=league_id)
        fixture, _ = _fixture(db_session, tourney, *_pair(db_session, home, away))
        fixture.date_utc = kickoff
        fixtures.append(fixture)
    db_session.commit()

    def row(match_id, league, country, home, away, score):
        return {**_hl(match_id, kickoff, league, home, away, "Second half", score), "country": {"name": country}}

    calls = _serve(monkeypatch, [[
        row(1, "Premiership", "Northern Ireland", "Celtic", "Rangers", "9-9"),
        row(2, "Jupiler Pro League", "Belgium", "Genk", "Gent", "1-0"),
        row(3, "Premiership", "Scotland", "Celtic", "Rangers", "2-1"),
    ]])
    assert updater.sync_global_live_scores(db_session) == (2, 0)
    assert len(calls) == 1
    assert [_state(f) for f in fixtures] == [("Live", 1, 0), ("Live", 2, 1)]
    assert "Premiership (Northern Ireland)" in capsys.readouterr().out


def test_live_never_applies_a_same_name_league_of_another_country(db_session, monkeypatch, capsys):
    epl, serie_a, kickoff = _two_matches(db_session)
    ghana = _hl(1, kickoff, "Premier League", "Arsenal", "Chelsea", "Second half", "5-0")
    ghana["country"] = {"code": "GH", "name": "Ghana"}
    italy = _hl(2, kickoff, "Serie A", "Juventus", "Inter", "First half", "0-1")
    italy["country"] = {"code": "IT", "name": "Italy"}
    brazil = _hl(3, kickoff, "Serie A", "Juventus", "Inter", "Second half", "4-4")
    brazil["country"] = {"code": "BR", "name": "Brazil"}
    calls = _serve(monkeypatch, [[ghana, italy, brazil]], live_all=[
        _fa(7, kickoff, 570, "Premier League", "Arsenal", "Chelsea", "2H", 6, 0),
    ])

    assert updater.sync_global_live_scores(db_session) == (1, 0)
    assert _state(epl) == ("Scheduled", None, None)
    assert _state(serie_a) == ("Live", 0, 1)
    # Only a foreign row came back for the Premier League, so API-Football is tried once.
    assert [("live=all" in url) for url in calls] == [False, True]
    assert "Premier League (Ghana), Serie A (Brazil)." in capsys.readouterr().out


@pytest.mark.parametrize("second_page", [RuntimeError("highlightly down"), {}], ids=["error", "quota"])
def test_live_failed_page_keeps_the_first_page_and_tries_api_football(db_session, monkeypatch, second_page):
    epl, serie_a, kickoff = _two_matches(db_session)
    calls = _serve(monkeypatch, [
        [_hl(1, kickoff, "Premier League", "Arsenal", "Chelsea", "Second half", "2-1")] + _filler(99, kickoff),
        second_page,
    ], total=150, live_all=[_fa(60, kickoff, 135, "Serie A", "Juventus", "Inter", "2H", 1, 1)])

    assert updater.sync_global_live_scores(db_session) == (2, 0)
    assert sum("live=all" in url for url in calls) == 1
    assert (_state(epl), _state(serie_a)) == (("Live", 2, 1), ("Live", 1, 1))


def test_live_day_cut_at_the_page_limit_is_completed_by_api_football(db_session, monkeypatch):
    epl, serie_a, kickoff = _two_matches(db_session)
    unread, _ = _fixture(db_session, epl.tournament, *_pair(db_session, "Leeds", "Hull"), api_id="fd_1")
    unread.date_utc = kickoff
    db_session.commit()
    calls = _serve(monkeypatch, [
        [_hl(1, kickoff, "Premier League", "Arsenal", "Chelsea", "Finished", "3-1")] + _filler(99, kickoff),
        _filler(100, kickoff),
        _filler(100, kickoff),
    ], total=412, live_all=[
        _fa(50, kickoff, 39, "Premier League", "Arsenal", "Chelsea", "2H", 2, 1),
        _fa(51, kickoff, 39, "Premier League", "Leeds", "Hull", "2H", 0, 2),
        _fa(60, kickoff, 135, "Serie A", "Juventus", "Inter", "2H", 1, 1),
    ])

    assert updater.sync_global_live_scores(db_session) == (2, 1)
    assert sum("highlightly.net" in url for url in calls) == 3
    assert sum("live=all" in url for url in calls) == 1
    # A competition can be cut in two, so one with rows is completed too. The
    # final score already read is not turned back into an older live one.
    assert (_state(epl), _state(unread), _state(serie_a)) == (
        ("Finished", 3, 1), ("Live", 0, 2), ("Live", 1, 1),
    )


def test_live_empty_window_makes_no_request(db_session, monkeypatch):
    epl, serie_a, _kickoff = _two_matches(db_session)
    epl.date_utc = serie_a.date_utc = datetime.now(timezone.utc) + timedelta(days=5)
    db_session.commit()
    calls = _serve(monkeypatch, [])

    assert updater.sync_global_live_scores(db_session) == (0, 0)
    assert calls == []


def test_quiet_window_makes_no_provider_call(db_session, monkeypatch):
    _comp, tourney = _competition(db_session, "Premier League", api_league_id=39)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    _fixture(db_session, tourney, arsenal, chelsea, minutes_ago=-60 * 24 * 5)
    monkeypatch.setattr(HighlightlyProvider, "fetch_matches_by_date", _forbid("highlightly"))
    monkeypatch.setattr(FootballApiProvider, "fetch_live_fixtures", _forbid("football-api"))

    result = update_live_scores(db_session, force=False)
    assert result["status"] == "skipped"
    assert "No active match window" in result["message"]


def test_both_rate_limiters_skip_without_football_data(db_session, monkeypatch):
    _keys(monkeypatch)
    _comp, tourney = _competition(db_session, "Premier League", api_league_id=39)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    fixture, _kickoff = _fixture(db_session, tourney, arsenal, chelsea)
    monkeypatch.setattr("backend.services.rate_limiter.rate_limiter.try_call", lambda _provider: False)
    monkeypatch.setattr("urllib.request.urlopen", _forbid("network"))

    result = update_live_scores(db_session, force=False)
    assert result["status"] == "success"
    assert result["fixtures_updated_live"] == 0
    assert result["fixtures_finished"] == 0
    db_session.refresh(fixture)
    assert fixture.status == "Scheduled"
    assert fixture.home_score is None
    assert fixture.api_id == "fd_4242"


def test_scores_endpoint_returns_match_window_rows(client, db_session):
    _comp, tourney = _competition(db_session, "Premier League", api_league_id=39)
    arsenal, chelsea = _pair(db_session, "Arsenal", "Chelsea")
    home_b, away_b = _pair(db_session, "Liverpool", "Everton")
    home_c, away_c = _pair(db_session, "Spurs", "Wolves")
    in_window, _kickoff = _fixture(db_session, tourney, arsenal, chelsea, api_id="fd_1", status="Live")
    in_window.home_score = 1
    in_window.away_score = 0
    finished, _done = _fixture(
        db_session, tourney, home_b, away_b, api_id="fd_2", minutes_ago=50, status="Finished",
    )
    finished.home_score = 2
    finished.away_score = 0
    late_live, _late = _fixture(
        db_session, tourney, home_c, away_c, api_id="fd_3", minutes_ago=240, status="Live",
    )
    late_live.home_score = 0
    late_live.away_score = 0
    future = Fixture(
        tournament_id=tourney.id,
        home_team_id=arsenal.id,
        away_team_id=chelsea.id,
        api_id="fd_future",
        stage="Regular Season",
        status="Scheduled",
        date_utc=datetime.now(timezone.utc) + timedelta(days=5),
    )
    db_session.add(future)
    db_session.commit()

    response = client.get("/api/fixtures/scores")
    assert response.status_code == 200
    rows = response.json()
    assert rows == sorted(rows, key=lambda row: row["id"])
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) == {in_window.id, finished.id, late_live.id}
    assert by_id[in_window.id] == {"id": in_window.id, "status": "Live", "score": "1 - 0"}
    assert by_id[finished.id] == {"id": finished.id, "status": "Finished", "score": "2 - 0"}
    assert by_id[late_live.id] == {"id": late_live.id, "status": "Live", "score": "0 - 0"}
    assert future.id not in by_id
