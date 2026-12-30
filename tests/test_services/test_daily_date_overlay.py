import inspect
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

from backend.database import Competition, Fixture, Team, Tournament
from backend.services.providers.football_api import FootballApiProvider, normalize_match as from_football_api
from backend.services.providers.highlightly import (
    COMPETITION_COUNTRIES,
    COUNTRY_SPELLINGS,
    HighlightlyProvider,
    is_foreign_league,
    normalize_match as from_highlightly,
)
from backend.services.rate_limiter import APIRateLimiter
from backend.services.updater import (
    sync_global_live_scores,
    sync_non_fd_date_overlay,
    update_live_scores,
    update_results_and_odds,
)

UEL_FA = {
    "fixture": {
        "id": 77001,
        "date": "2026-09-25T19:00:00+00:00",
        "status": {"short": "NS"},
    },
    "league": {"id": 3, "name": "UEFA Europa League", "round": "League Stage - 1"},
    "teams": {
        "home": {"id": 496, "name": "Juventus"},
        "away": {"id": 81, "name": "Marseille"},
    },
    "goals": {"home": None, "away": None},
}

UEL_HL = {
    "id": 1392473362,
    "date": "2026-09-25T19:00:00.000Z",
    "league": {"name": "UEFA Europa League"},
    "homeTeam": {"id": 496, "name": "Juventus"},
    "awayTeam": {"id": 81, "name": "Marseille"},
    "state": {"description": "Not started", "score": {"current": None}},
}


def _uel(db_session):
    comp = Competition(
        name="UEFA Europa League",
        type="Cup",
        format_engine="league_phase_knockout",
        api_league_id=3,
    )
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.commit()
    return comp, tourney


def test_daily_docstring_names_fd_plus_two_football_api_calls():
    text = update_results_and_odds.__doc__
    assert "1 Football-Data.org" in text
    assert "2 Football-API" in text
    assert "Highlightly" in text


def test_live_path_polls_highlightly_then_api_football():
    source = inspect.getsource(update_live_scores) + inspect.getsource(sync_global_live_scores)
    assert "fetch_matches_by_date" in source
    assert "fetch_live_fixtures" in source
    assert "fetch_fixtures_by_date" not in source
    assert "sync_football_data_matches" not in source
    assert "finish_fixture" not in source
    assert "build_fixtures_feed_cache" not in source


def test_two_football_api_date_calls_skip_highlightly_on_200(db_session):
    _uel(db_session)

    with patch.object(
        FootballApiProvider,
        "fetch_fixtures_by_date",
        return_value=([from_football_api(UEL_FA)], False),
    ) as fa_fetch, patch.object(
        HighlightlyProvider, "fetch_matches_by_date"
    ) as hl_fetch:
        created, updated = sync_non_fd_date_overlay(
            db_session, ["2026-09-24", "2026-09-25"]
        )

    assert fa_fetch.call_count == 2
    assert [call.args[0] for call in fa_fetch.call_args_list] == [
        "2026-09-24",
        "2026-09-25",
    ]
    hl_fetch.assert_not_called()
    assert created == 1
    assert updated == 1
    stamped = db_session.query(Fixture).filter(Fixture.api_id == "fa_77001").one()
    assert stamped.stage == "League Phase"


def test_highlightly_failover_when_football_api_returns_4xx(db_session):
    _uel(db_session)

    with patch.object(
        FootballApiProvider,
        "fetch_fixtures_by_date",
        return_value=([], True),
    ) as fa_fetch, patch.object(
        HighlightlyProvider,
        "fetch_matches_by_date",
        return_value=[from_highlightly(UEL_HL)],
    ) as hl_fetch:
        created, _updated = sync_non_fd_date_overlay(db_session, ["2026-09-25"])

    fa_fetch.assert_called_once()
    hl_fetch.assert_called_once_with("2026-09-25")
    assert created == 1
    fixture = db_session.query(Fixture).filter(Fixture.api_id == "hl_1392473362").one()
    assert fixture.home_team.name == "Juventus"


def test_successful_football_api_date_falls_back_for_missing_competition(db_session):
    _uel(db_session)
    conference = Competition(
        name="UEFA Conference League", type="Cup", api_league_id=848,
    )
    db_session.add(conference)
    db_session.flush()
    db_session.add(Tournament(
        competition_id=conference.id, season_name="2026/27", status="Active",
    ))
    db_session.commit()
    conference_hl = {
        **UEL_HL,
        "id": 1392473363,
        "league": {"name": "UEFA Europa Conference League"},
    }
    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([from_football_api(UEL_FA)], False)), \
         patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=[from_highlightly(conference_hl)]) as hl_fetch:
        created, updated = sync_non_fd_date_overlay(db_session, ["2026-09-25"])

    hl_fetch.assert_called_once_with("2026-09-25")
    assert (created, updated) == (2, 0)
    assert {fixture.api_id for fixture in db_session.query(Fixture).all()} == {
        "fa_77001", "hl_1392473363",
    }


def test_empty_football_api_date_queries_highlightly_once(db_session):
    _uel(db_session)
    conference = Competition(name="UEFA Conference League", type="Cup", api_league_id=848)
    premier_league = Competition(name="Premier League", type="League", api_league_id=39)
    db_session.add_all([conference, premier_league])
    db_session.flush()
    db_session.add_all([
        Tournament(competition_id=conference.id, season_name="2026/27", status="Active"),
        Tournament(competition_id=premier_league.id, season_name="2026/27", status="Active"),
    ])
    db_session.commit()
    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([], False)), \
         patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=[]) as hl_fetch:
        assert sync_non_fd_date_overlay(db_session, ["2026-09-25"]) == (0, 0)

    hl_fetch.assert_called_once_with("2026-09-25")


@pytest.mark.parametrize("description,current,expected", [
    ("Finished", "2-x", ("Finished", 2, None)),
    ("Finished", None, ("Finished", None, None)),
    ("Finished", "2-1", ("Finished", 2, 1)),
    ("Not started", None, ("Scheduled", None, None)),
])
def test_highlightly_state_and_scores(description, current, expected):
    match = from_highlightly({**UEL_HL, "state": {"description": description, "score": {"current": current}}})
    assert (match.status, match.home_score, match.away_score) == expected


def test_finished_without_two_scores_is_not_settled(db_session):
    """The state is what the provider says; the write path refuses to settle it."""
    _uel(db_session)
    half = {**UEL_HL, "state": {"description": "Finished", "score": {"current": "2-x"}}}
    with patch.object(FootballApiProvider, "fetch_fixtures_by_date", return_value=([], True)), \
         patch.object(HighlightlyProvider, "fetch_matches_by_date", return_value=[from_highlightly(half)]):
        sync_non_fd_date_overlay(db_session, ["2026-09-25"])
    fixture = db_session.query(Fixture).one()
    assert (fixture.status, fixture.home_score, fixture.winner_id) == ("Scheduled", None, None)


def test_overlay_failure_rolls_back_and_daily_update_continues(db_session, capsys):
    _uel(db_session)
    with patch("backend.services.updater.sync_global_date_results", return_value=(0, 1)), \
         patch("backend.services.updater.sync_non_fd_date_overlay", side_effect=RuntimeError("overlay failed")), \
         patch.object(db_session, "rollback", wraps=db_session.rollback) as rollback, \
         patch("backend.services.updater.propagate_knockout_fixtures"), \
         patch("backend.services.updater.recalculate_tournament_team_standings"), \
         patch("backend.services.feed_builder.build_fixtures_feed_cache") as rebuild:
        result = update_results_and_odds(db_session)

    rollback.assert_called_once()
    rebuild.assert_called_once()
    assert result["fixtures_created"] == 0
    assert result["fixtures_updated_results"] == 1
    assert "Warning: Non-FD date overlay failed: overlay failed" in capsys.readouterr().out


def test_football_api_date_http_403_is_a_failure(monkeypatch):
    def _boom(*args, **kwargs):
        raise HTTPError("https://v3.football.api-sports.io/fixtures?date=2026-09-25", 403, "Forbidden", hdrs=None, fp=None)

    monkeypatch.setattr(
        "backend.services.providers.football_api.fetch_json_with_retry",
        _boom,
    )
    fixtures, failed = FootballApiProvider(api_key="test-key").fetch_fixtures_by_date("2026-09-25")
    assert fixtures == []
    assert failed is True


def test_highlightly_date_query_pages_and_optional_league_filter(monkeypatch):
    calls = []

    def _fetch(url, headers=None, **kwargs):
        calls.append((url, headers, kwargs.get("provider")))
        if "offset=0" in url:
            return {
                "data": [UEL_HL] * 100,
                "pagination": {"totalCount": 101, "offset": 0, "limit": 100},
            }
        return {"data": [], "pagination": {"totalCount": 101, "offset": 100, "limit": 100}}

    monkeypatch.setattr(
        "backend.services.providers.highlightly.fetch_json_with_retry",
        _fetch,
    )
    rows = HighlightlyProvider(api_key="hl-key").fetch_matches_by_date(
        "2026-09-25", league_name="UEFA Europa League"
    )
    assert len(rows) == 100
    assert "leagueName=UEFA+Europa+League" in calls[0][0]
    assert calls[0][1]["x-rapidapi-key"] == "hl-key"
    assert calls[0][1]["User-Agent"]
    assert calls[0][2] == "highlightly"
    assert "offset=100" in calls[1][0]
    assert APIRateLimiter.LIMITS["highlightly"] == {"per_min": 10, "per_day": 90}


# --- one Highlightly query per date (#257) ---------------------------------

@pytest.fixture
def highlightly(monkeypatch):
    """Fake API: ``pages`` answer the whole-date query by offset, ``by_name`` the leagueName one."""
    fake = SimpleNamespace(pages=[[]], by_name={}, total=None, calls=[])

    def fetch(url, headers=None, **kwargs):
        query = parse_qs(urlparse(url).query)
        name = query.get("leagueName", [None])[0]
        offset = int(query["offset"][0])
        fake.calls.append((query["date"][0], name, offset))
        page = fake.by_name.get(name, []) if name else fake.pages[offset // 100]
        if isinstance(page, Exception):
            raise page
        total = len(page) if name else fake.total or sum(len(p) for p in fake.pages if isinstance(p, list))
        return {"data": page, "pagination": {"totalCount": total}}

    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "hl-test")
    monkeypatch.setattr("backend.services.providers.highlightly.fetch_json_with_retry", fetch)
    monkeypatch.setattr("backend.services.rate_limiter.rate_limiter.wait_for_slot", lambda _provider: True)
    return fake


def _active(db_session, name, api_league_id=None, engine="cup"):
    comp = Competition(name=name, type="Cup", format_engine=engine, api_league_id=api_league_id)
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.commit()
    return tourney


def _row(match_id, league, home, away, country=None):
    row = {**UEL_HL, "id": match_id, "league": {"name": league},
           "homeTeam": {"id": match_id * 10, "name": home}, "awayTeam": {"id": match_id * 10 + 1, "name": away}}
    if country:
        row["country"] = {"name": country[0], "code": country[1]}
    return row


def _filler(count):
    return [_row(5000 + i, "Other League", f"X{i}", f"Y{i}") for i in range(count)]


def _overlay(db_session, dates=("2026-09-25",), football_api=((), False)):
    with patch.object(FootballApiProvider, "fetch_fixtures_by_date",
                      return_value=(list(map(from_football_api, football_api[0])), football_api[1])):
        return sync_non_fd_date_overlay(db_session, list(dates))


def _stamps(db_session):
    return {fixture.api_id for fixture in db_session.query(Fixture).all()}


def test_overlay_asks_each_date_once_for_all_competitions(db_session, highlightly):
    for name in ("UEFA Europa League", "UEFA Conference League", "FA Cup", "Coppa Italia"):
        _active(db_session, name)
    highlightly.pages = [[
        _row(1, "UEFA Europa League", "Juventus", "Marseille"),
        _row(2, "UEFA Europa Conference League", "Fiorentina", "Real Betis"),
        _row(3, "FA Cup", "Arsenal", "Chelsea", ("England", "GB-ENG")),
    ]]

    created, _updated = _overlay(db_session, ["2026-09-24", "2026-09-25"])

    # Coppa Italia had no match: the day is complete, so nothing more is asked.
    assert highlightly.calls == [("2026-09-24", None, 0), ("2026-09-25", None, 0)]
    assert created == 3
    assert _stamps(db_session) == {"hl_1", "hl_2", "hl_3"}


def test_overlay_reads_the_second_page_of_a_busy_day(db_session, highlightly):
    _active(db_session, "FA Cup")
    highlightly.pages = [_filler(100), [_row(3, "FA Cup", "Arsenal", "Chelsea")]]

    assert _overlay(db_session) == (1, 0)
    assert highlightly.calls == [("2026-09-25", None, 0), ("2026-09-25", None, 100)]


def test_overlay_creates_nothing_from_a_same_name_cup_of_another_country(db_session, highlightly, capsys):
    _active(db_session, "FA Cup")
    malaysia = _row(1, "FA Cup", "Selangor", "Johor", ("Malaysia", "MY"))
    highlightly.pages = [[malaysia]]

    assert _overlay(db_session) == (0, 0)
    assert db_session.query(Fixture).count() == db_session.query(Team).count() == 0
    assert "FA Cup (Malaysia)." in capsys.readouterr().out

    highlightly.pages = [[malaysia, _row(2, "FA Cup", "Arsenal", "Chelsea", ("England", "GB-ENG"))]]
    assert _overlay(db_session) == (1, 0)
    assert _stamps(db_session) == {"hl_2"}
    assert {team.name for team in db_session.query(Team).all()} == {"Arsenal", "Chelsea"}


def test_overlay_leaves_covered_owned_and_settled_competitions_alone(db_session, highlightly):
    _uel(db_session)
    _active(db_session, "Premier League", 39, engine="league")
    settled = _active(db_session, "Süper Lig", 203, engine="league")
    teams = [Team(name="Galatasaray", team_type="Club"), Team(name="Kocaelispor", team_type="Club")]
    db_session.add_all(teams)
    db_session.flush()
    db_session.add(Fixture(
        tournament_id=settled.id, home_team_id=teams[0].id, away_team_id=teams[1].id, api_id="fa_1",
        date_utc=datetime(2026, 9, 25, 17, tzinfo=timezone.utc), status="Finished", stage="Regular Season",
    ))
    db_session.commit()
    highlightly.pages = [[
        UEL_HL,
        _row(2, "UEFA Europa League", "Roma", "Porto"),
        _row(3, "Premier League", "Arsenal", "Chelsea", ("England", "GB-ENG")),
        _row(4, "Süper Lig", "Besiktas", "Trabzonspor", ("Turkey", "TR")),
        _row(5, "FA Cup", "Leeds", "Hull", ("England", "GB-ENG")),
        _row(6, "", "Unnamed", "League"),
    ]]

    # Football-API covers the Europa League; nothing else needs the day.
    assert _overlay(db_session, football_api=([UEL_FA], False)) == (1, 0)
    assert highlightly.calls == []

    _active(db_session, "FA Cup")
    assert _overlay(db_session, football_api=([UEL_FA], False)) == (1, 1)
    assert highlightly.calls == [("2026-09-25", None, 0)]
    assert _stamps(db_session) == {"fa_77001", "fa_1", "hl_5"}
    assert db_session.query(Team).filter(Team.name.in_(
        ["Roma", "Porto", "Arsenal", "Chelsea", "Besiktas", "Trabzonspor", "Unnamed"]
    )).count() == 0


@pytest.mark.parametrize("rest,total,pages_read", [
    ([_filler(100), _filler(100)], 412, 3),
    ([RuntimeError("highlightly down")], 150, 2),
], ids=["cut at the page limit", "failed page"])
def test_overlay_asks_by_name_only_when_a_page_is_missing(db_session, highlightly, rest, total, pages_read):
    for name in ("FA Cup", "Coppa Italia", "UEFA Conference League"):
        _active(db_session, name)
    highlightly.pages = [[_row(1, "FA Cup", "Arsenal", "Chelsea")] + _filler(99), *rest]
    highlightly.total = total
    highlightly.by_name = {
        "Coppa Italia": [_row(2, "Coppa Italia", "Juventus", "Inter", ("Italy", "IT"))],
        "UEFA Europa Conference League": [
            _row(3, "UEFA Europa Conference League", "Fiorentina", "Real Betis"),
        ],
    }

    assert _overlay(db_session) == (3, 0)
    assert [name for _date, name, _offset in highlightly.calls[:pages_read]] == [None] * pages_read
    assert sorted(name for _date, name, _offset in highlightly.calls[pages_read:]) == [
        "Coppa Italia", "UEFA Europa Conference League",
    ]
    assert _stamps(db_session) == {"hl_1", "hl_2", "hl_3"}


@pytest.mark.parametrize("bodies,incomplete", [
    ([{"data": [UEL_HL], "pagination": {"totalCount": 1}}], False),
    ([{"data": [], "pagination": {"totalCount": 0}}], False),
    ([{"data": [UEL_HL] * 100}] * 3, True),
    ([{"data": [UEL_HL] * 100}, {"data": [UEL_HL]}], False),
    ([{"data": [UEL_HL] * 100, "pagination": {"totalCount": 300}}] * 3, False),
    ([{"data": [UEL_HL] * 100, "pagination": {"totalCount": 301}}] * 3, True),
    ([{}], True),
    ([{"error": "quota"}], True),
])
def test_date_query_tells_whether_a_page_is_missing(monkeypatch, bodies, incomplete):
    answers = iter(bodies)
    monkeypatch.setattr(
        "backend.services.providers.highlightly.fetch_json_with_retry", lambda *a, **k: next(answers),
    )
    provider = HighlightlyProvider(api_key="hl-key")
    provider.fetch_matches_by_date("2026-09-25")
    assert provider.last_request_incomplete is incomplete


def test_every_national_competition_accepts_its_country_by_name_or_code():
    for competition, country in COMPETITION_COUNTRIES.items():
        for spelling in COUNTRY_SPELLINGS[country]:
            assert not is_foreign_league(competition, [spelling.upper()])
        assert not is_foreign_league(competition, [])
        assert is_foreign_league(competition, ["Ghana", "GH"])
    assert not is_foreign_league("Süper Lig", ["Turkey", "TR"])
    assert not is_foreign_league("Major League Soccer", ["USA", "US"])
    assert not is_foreign_league("UEFA Europa League", ["World"])
