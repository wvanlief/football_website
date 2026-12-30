"""The shape every provider returns (ADR-0002, #188)."""
import inspect
import re
from datetime import datetime, timedelta, timezone

import pytest

from backend.services.ingestion import engine
from backend.services.ingestion.normalized_match import (
    NormalizedMatch, Round, as_goals, default_stage, is_stage, read_round,
)
from backend.services.providers import football_api, football_data, highlightly, openfootball, thesportsdb
from tests.factories import cup, league, reported_match

WHEN = "2026-09-24T19:00:00+00:00"
KICKOFF = datetime.fromisoformat(WHEN)
CLUBS = {"homeTeam": {"id": 1, "name": "Ajax"}, "awayTeam": {"id": 2, "name": "PSV"}}
RAW = {
    football_data: {"matches": [{"id": 1, "utcDate": WHEN, **CLUBS}]},
    openfootball: {"matches": [{"date": "2026-09-24", "time": "20:00", "team1": "Ajax", "team2": "PSV"}]},
    football_api: {"response": [{
        "fixture": {"id": 1, "date": WHEN}, "teams": {"home": CLUBS["homeTeam"], "away": CLUBS["awayTeam"]},
    }]},
    highlightly: {"data": [{"id": 1, "date": WHEN, **CLUBS}]},
    thesportsdb: {"events": [{
        "idEvent": "1", "idLeague": "4482", "strTimestamp": WHEN, "strHomeTeam": "Ajax", "strAwayTeam": "PSV",
    }]},
}


@pytest.mark.parametrize("module,fetch", [
    (football_data, lambda: football_data.FootballDataProvider("k").fetch_fixtures("Premier League", 2026, None)),
    (football_data, lambda: football_data.FootballDataProvider("k").fetch_matches("2026-09-24", "2026-09-24")),
    (openfootball, lambda: openfootball.OpenFootballProvider().fetch_fixtures("Premier League", 2026, None)),
    (football_api, lambda: football_api.FootballApiProvider("k").fetch_fixtures("FA Cup", 2026, 45)),
    (football_api, lambda: football_api.FootballApiProvider("k").fetch_fixtures_by_date("2026-09-24")[0]),
    (football_api, lambda: football_api.FootballApiProvider("k").fetch_live_fixtures()[0]),
    (highlightly, lambda: highlightly.HighlightlyProvider("k").fetch_fixtures("FA Cup", 2026, None)),
    (highlightly, lambda: highlightly.HighlightlyProvider("k").fetch_matches_by_date("2026-09-24")),
    (thesportsdb, lambda: thesportsdb.TheSportsDBProvider("k").fetch_fixtures("FA Cup", 2026, None)),
], ids=["fd season", "fd dates", "of season", "fa season", "fa date", "fa live", "hl season", "hl date", "tsdb season"])
def test_every_fetch_returns_the_same_shape(monkeypatch, module, fetch):
    monkeypatch.setattr(module, "fetch_json_with_retry", lambda *args, **kwargs: RAW[module])
    (match,) = fetch()
    assert type(match) is NormalizedMatch
    assert (match.provider, match.kickoff, match.status) == (module.PROVIDER_NAME, KICKOFF, "Scheduled")
    assert (match.home.name, match.away.name) == ("Ajax", "PSV")
    assert (match.home_score, match.away_score, match.leg_number) == (None, None, None)


def test_the_engine_treats_every_provider_alike():
    """Which providers a competition tries is decided in one place; nothing else asks who answers."""
    source = inspect.getsource(engine)
    assert not re.search(r"\b(?:is|is not|==|!=) self\.\w*provider", source)
    for provider in (
        football_data.FootballDataProvider, openfootball.OpenFootballProvider, football_api.FootballApiProvider,
        highlightly.HighlightlyProvider, thesportsdb.TheSportsDBProvider,
    ):
        assert list(inspect.signature(provider.fetch_fixtures).parameters)[1:4] == list(
            inspect.signature(football_data.FootballDataProvider.fetch_fixtures).parameters)[1:4]


@pytest.mark.parametrize("fields", [
    {"status": "TIMED"},
    {"stage": "LAST_32"},
    {"stage": "Round of 17"},
    {"stage": "Round of 16", "matchday": 16},
    {"matchday": 3},
    {"leg_number": 3},
])
def test_a_provider_cannot_send_words_of_its_own(fields):
    with pytest.raises(ValueError):
        reported_match("fd_1", "Ajax", "PSV", KICKOFF, **fields)


@pytest.mark.parametrize("when", [None, KICKOFF.replace(tzinfo=None)])
def test_a_kickoff_needs_a_time_zone(when):
    with pytest.raises(ValueError, match="time zone"):
        reported_match("fd_1", "Ajax", "PSV", when)


def test_a_kickoff_is_kept_in_utc():
    local = KICKOFF.astimezone(timezone(timedelta(hours=2)))
    assert reported_match("fd_1", "Ajax", "PSV", local).kickoff.utcoffset() == timedelta(0)


@pytest.mark.parametrize("text,expected", [
    ("Quarter-finals - 2nd Leg", Round("Quarter-final", None, 2)),
    ("Semi-finals (1st Leg)", Round("Semi-final", None, 1)),
    ("2nd Round", Round("2nd Round")),
    ("Group B - 3", Round("Group Stage", 3)),
    ("Clausura - 9", Round("Regular Season", 9)),
    ("1/256-finals", Round("Round of 512")),
    ("Round of 16", Round("Round of 16")),
    ("Preliminary Round", Round("Preliminary Round")),
    ("Friendlies", Round()),
    ("", Round()),
    (None, Round()),
])
def test_read_round(text, expected):
    assert read_round(text) == expected
    assert expected.stage is None or is_stage(expected.stage)


def test_read_round_understands_every_stage_we_store():
    """A stored label is compared with a reported one, so ours must read as themselves."""
    for stage in ("Group Stage", "Regular Season", "League Phase", "Preliminary Round", "Qualifying",
                  "1st Qualifying Round", "3rd Qualifying Round", "Play-offs", "4th Round", "Round of 128",
                  "Quarter-final", "Semi-final", "3rd Place", "Final", "Knockout Round"):
        assert is_stage(stage) and read_round(stage).stage == stage


def test_a_new_match_without_a_stage_gets_the_one_of_its_competition(db_session):
    assert default_stage(cup(db_session)) == "Knockout Round"
    assert default_stage(league(db_session)) == "Regular Season"
    assert default_stage(cup(db_session, "UEFA Europa League", format_engine="league_phase_knockout")) == "League Phase"
    assert default_stage(cup(db_session, "Copa Libertadores", format_engine="group_knockout")) == "Group Stage"


@pytest.mark.parametrize("raw,goals", [("2", 2), (3, 3), ("", None), (None, None), ("x", None)])
def test_as_goals(raw, goals):
    assert as_goals(raw) == goals
