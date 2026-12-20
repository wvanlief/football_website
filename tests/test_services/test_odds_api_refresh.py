"""The Odds API refresh (#225).

Covers L22 (odds went through the never-expiring HTTP cache, so the daily
refresh recorded the first response forever) and L10 (the API key in the
URL leaked into logs and cache files, matching failures were dropped by a
silent ``except: pass``, and the job-wide handler printed one line with no
stack trace).
"""
import http.client
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from backend.database import Competition, Fixture, FixtureOdds, Team, Tournament
from backend.services.odds import update_odds_from_api
from backend.services.rate_limiter import rate_limiter

ODDS_KEY = "odds-key-SECRET-0002"
SPORT_KEY = "soccer_test"


@pytest.fixture(autouse=True)
def odds_env(tmp_path, monkeypatch):
    # The HTTP cache lives under the relative backend/data/cache: keep it in tmp.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("THE_ODDS_API_KEY", ODDS_KEY)
    rate_limiter.reset()
    yield tmp_path
    rate_limiter.reset()


def _make_fixture(db) -> Fixture:
    competition = Competition(name="Odds Cup", type="Cup", format_engine="cup")
    db.add(competition)
    db.flush()
    tournament = Tournament(competition_id=competition.id, season_name="2026", status="Active")
    home = Team(name="Arsenal", team_type="Club", elo=1800, form_score=60.0)
    away = Team(name="Chelsea", team_type="Club", elo=1750, form_score=55.0)
    db.add_all([tournament, home, away])
    db.flush()
    fixture = Fixture(
        tournament_id=tournament.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=datetime.now(timezone.utc) + timedelta(days=3),
        stage="Final",
        status="Scheduled",
    )
    db.add(fixture)
    db.flush()
    return fixture


def _match(home, away, outcomes):
    return {
        "home_team": home,
        "away_team": away,
        "bookmakers": [{"markets": [{"outcomes": outcomes}]}],
    }


def _arsenal_chelsea(home_price, draw_price, away_price):
    return _match(
        "Arsenal",
        "Chelsea",
        [
            {"name": "Arsenal", "price": home_price},
            {"name": "Draw", "price": draw_price},
            {"name": "Chelsea", "price": away_price},
        ],
    )


def _serve(mock_urlopen, *payloads):
    """Make urlopen answer successive calls with the given JSON payloads."""
    bodies = [json.dumps(payload).encode("utf-8") for payload in payloads]
    mock_urlopen.return_value.__enter__.return_value.read.side_effect = bodies


def _recorded_prices(db, fixture):
    db.flush()  # the test session does not autoflush
    rows = (
        db.query(FixtureOdds)
        .filter(FixtureOdds.fixture_id == fixture.id)
        .order_by(FixtureOdds.id)
        .all()
    )
    return [(row.odds_home, row.odds_draw, row.odds_away) for row in rows]


def test_next_day_refresh_records_the_new_prices(db_session):
    fixture = _make_fixture(db_session)

    with patch("urllib.request.urlopen") as mock_urlopen:
        _serve(mock_urlopen, [_arsenal_chelsea(1.9, 3.4, 4.1)], [_arsenal_chelsea(2.2, 3.3, 3.5)])
        update_odds_from_api([fixture], db_session, sport_key=SPORT_KEY)

        next_day = datetime.now(timezone.utc) + timedelta(days=1)
        with patch("backend.utils.datetime") as mock_datetime:
            mock_datetime.now.return_value = next_day
            update_odds_from_api([fixture], db_session, sport_key=SPORT_KEY)

    assert mock_urlopen.call_count == 2
    assert _recorded_prices(db_session, fixture) == [(1.9, 3.4, 4.1), (2.2, 3.3, 3.5)]


def test_odds_response_is_never_written_to_the_http_cache(db_session, odds_env):
    fixture = _make_fixture(db_session)

    with patch("urllib.request.urlopen") as mock_urlopen:
        _serve(mock_urlopen, [_arsenal_chelsea(1.9, 3.4, 4.1)])
        update_odds_from_api([fixture], db_session, sport_key=SPORT_KEY)

    cache_dir = odds_env / "backend" / "data" / "cache"
    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []
    assert _recorded_prices(db_session, fixture) == [(1.9, 3.4, 4.1)]


def test_failed_odds_fetch_does_not_log_the_api_key(db_session, capsys):
    fixture = _make_fixture(db_session)

    def unauthorized(request, *args, **kwargs):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    with patch("urllib.request.urlopen", side_effect=unauthorized):
        update_odds_from_api([fixture], db_session, sport_key=SPORT_KEY)

    out = capsys.readouterr().out
    assert "401" in out
    assert ODDS_KEY not in out
    assert _recorded_prices(db_session, fixture) == []


def test_unexpected_error_logs_a_redacted_traceback(db_session, capsys):
    """A sport key with a space makes http.client raise InvalidURL quoting the full URL."""
    fixture = _make_fixture(db_session)
    error = http.client.InvalidURL(
        "URL can't contain control characters. "
        f"'/v4/sports/soccer epl/odds/?apiKey={ODDS_KEY}&regions=eu&markets=h2h' "
        "(found at least ' ')"
    )

    with patch("urllib.request.urlopen", side_effect=error):
        update_odds_from_api([fixture], db_session, sport_key="soccer epl")

    out = capsys.readouterr().out
    assert ODDS_KEY not in out
    assert "Traceback" in out
    assert "InvalidURL" in out


def test_unmatched_outcomes_are_logged_not_silently_dropped(db_session, capsys):
    fixture = _make_fixture(db_session)
    nicknames = _match(
        "Arsenal",
        "Chelsea",
        [
            {"name": "Gunners", "price": 1.9},
            {"name": "Draw", "price": 3.4},
            {"name": "Blues", "price": 4.1},
        ],
    )

    with patch("urllib.request.urlopen") as mock_urlopen:
        _serve(mock_urlopen, [nicknames])
        update_odds_from_api([fixture], db_session, sport_key=SPORT_KEY)

    out = capsys.readouterr().out
    skipped = [line for line in out.splitlines() if "skipped" in line]
    assert len(skipped) == 1
    assert "Arsenal" in skipped[0] and "Chelsea" in skipped[0]
    assert "Gunners" in skipped[0]
    assert _recorded_prices(db_session, fixture) == []


def test_malformed_outcome_is_logged_and_other_matches_still_recorded(db_session, capsys):
    fixture = _make_fixture(db_session)
    no_price = _match(
        "Liverpool",
        "Everton",
        [
            {"name": "Liverpool"},
            {"name": "Draw", "price": 3.6},
            {"name": "Everton", "price": 5.0},
        ],
    )

    with patch("urllib.request.urlopen") as mock_urlopen:
        _serve(mock_urlopen, [no_price, _arsenal_chelsea(1.9, 3.4, 4.1)])
        update_odds_from_api([fixture], db_session, sport_key=SPORT_KEY)

    out = capsys.readouterr().out
    skipped = [line for line in out.splitlines() if "skipped" in line]
    assert len(skipped) == 1
    assert "Liverpool" in skipped[0] and "Everton" in skipped[0]
    assert _recorded_prices(db_session, fixture) == [(1.9, 3.4, 4.1)]
