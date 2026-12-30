import urllib.error
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone

import pytest

from backend.services.rate_limiter import rate_limiter
from backend.services.providers.thesportsdb import (
    CALENDAR_YEAR_COMPETITIONS,
    LEAGUE_ID_MAP,
    SEARCH_RESOLVED_COMPETITIONS,
    TheSportsDBProvider,
    normalize_match,
    parse_event_status,
    season_string,
)

TSDB_UEL_EVENT = {
    "idEvent": "2272310",
    "strEvent": "Roma vs Athletic Club",
    "strSeason": "2026-2027",
    "idLeague": "4481",
    "strLeague": "UEFA Europa League",
    "strHomeTeam": "Roma",
    "strAwayTeam": "Athletic Club",
    "idHomeTeam": "133739",
    "idAwayTeam": "133704",
    "intRound": "1",
    "intHomeScore": "2",
    "intAwayScore": "1",
    "strTimestamp": "2026-09-17T19:00:00",
    "dateEvent": "2026-09-17",
    "strTime": "19:00:00",
    "strHomeTeamBadge": "https://r2.thesportsdb.com/images/media/team/badge/roma.png",
    "strAwayTeamBadge": "https://r2.thesportsdb.com/images/media/team/badge/athletic.png",
    "strPostponed": "no",
    "strStatus": "FT",
}

TSDB_UECL_EVENT = {
    "idEvent": "3000001",
    "idLeague": "5071",
    "strLeague": "UEFA Europa Conference League",
    "strHomeTeam": "Fiorentina",
    "strAwayTeam": "Real Betis",
    "idHomeTeam": "133832",
    "idAwayTeam": "133739",
    "intRound": "1",
    "intHomeScore": None,
    "intAwayScore": None,
    "strTimestamp": "2026-10-01T19:00:00",
    "dateEvent": "2026-10-01",
    "strTime": "19:00:00",
    "strPostponed": "no",
    "strStatus": "Not Started",
}

TSDB_EURO_SEARCH = {
    "countries": [
        {
            "idLeague": "4481",
            "strLeague": "UEFA Europa League",
            "strSport": "Soccer",
        },
        {
            "idLeague": "5071",
            "strLeague": "UEFA Europa Conference League",
            "strLeagueAlternate": "UEFA Conference League",
            "strSport": "Soccer",
        },
    ]
}


def _tsdb_http(events=None, search=None):
    """Route mocked TheSportsDB HTTP by endpoint."""

    def side_effect(url, *args, **kwargs):
        if "search_all_leagues.php" in url or "all_leagues.php" in url:
            return search if search is not None else TSDB_EURO_SEARCH
        if "eventsseason.php" in url:
            if isinstance(events, dict):
                return events
            return {"events": events}
        return {}

    return side_effect


def test_league_id_mapping_covers_european_cups():
    provider = TheSportsDBProvider()
    assert provider.get_league_id("UEFA Europa League") is None
    assert provider.get_league_id("UEFA Conference League") is None
    assert "UEFA Europa League" not in LEAGUE_ID_MAP
    assert "UEFA Conference League" not in LEAGUE_ID_MAP
    assert "UEFA Europa League" in SEARCH_RESOLVED_COMPETITIONS
    assert provider.get_league_id("UEFA Champions League") == "4480"
    assert provider.get_league_id("Premier League") == "4328"
    assert provider.get_league_id("Non Existent League") is None


def test_season_string_split_vs_calendar():
    assert season_string("UEFA Europa League", 2026) == "2026-2027"
    assert season_string("UEFA Conference League", 2026) == "2026-2027"
    assert season_string("Major League Soccer", 2026) == "2026"
    assert "Major League Soccer" in CALENDAR_YEAR_COMPETITIONS
    assert "UEFA Europa League" not in CALENDAR_YEAR_COMPETITIONS


@pytest.mark.parametrize(
    "raw,postponed,expected",
    [
        ("FT", "no", "Finished"),
        ("AET", None, "Finished"),
        ("PEN", None, "Finished"),
        ("Match Finished", None, "Finished"),
        ("1H", None, "Live"),
        ("2H", None, "Live"),
        ("HT", None, "Live"),
        ("Not Started", None, "Scheduled"),
        (None, None, "Scheduled"),
        ("", None, "Scheduled"),
        ("UNKNOWN", None, "Scheduled"),
        ("Not Started", "yes", "Postponed"),
        ("FT", "yes", "Finished"),  # The flag stays on when the match is played later.
        ("Postponed", None, "Postponed"),
        ("Cancelled", None, "Cancelled"),
    ],
)
def test_parse_event_status(raw, postponed, expected):
    assert parse_event_status(raw, postponed) == expected


@pytest.mark.parametrize("dates,kickoff,time_known", [
    ({"strTimestamp": "2026-09-17T19:00:00", "dateEvent": "2026-09-17"}, datetime(2026, 9, 17, 19), True),
    ({"strTimestamp": None, "dateEvent": "2026-09-17", "strTime": "19:00:00"}, datetime(2026, 9, 17, 19), True),
    ({"strTimestamp": None, "dateEvent": "2026-09-17", "strTime": None}, datetime(2026, 9, 17, 12), False),
])
def test_kickoff_from_timestamp_or_date_and_time(dates, kickoff, time_known):
    match = normalize_match({**TSDB_UEL_EVENT, **dates}, "UEFA Europa League")
    assert (match.kickoff, match.time_known) == (kickoff.replace(tzinfo=timezone.utc), time_known)


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_fetch_fixtures_mocked(mock_fetch):
    mock_fetch.side_effect = _tsdb_http(events=[TSDB_UEL_EVENT])
    provider = TheSportsDBProvider(api_key="test-key")
    fixtures = provider.fetch_fixtures("UEFA Europa League", 2026)

    assert len(fixtures) == 1
    assert fixtures[0].api_id == "tsdb_2272310"
    urls = [call.args[0] for call in mock_fetch.call_args_list]
    assert any("search_all_leagues.php" in url for url in urls)
    season_url = next(url for url in urls if "eventsseason.php" in url)
    assert season_url.startswith("https://www.thesportsdb.com/api/v1/json/test-key/eventsseason.php?")
    assert "id=4481" in season_url
    assert "s=2026-2027" in season_url
    assert mock_fetch.call_args.kwargs.get("provider") == "thesportsdb"


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_fetch_fixtures_drops_cross_league_events(mock_fetch):
    foreign = dict(TSDB_UEL_EVENT)
    foreign["idLeague"] = "4480"
    mock_fetch.side_effect = _tsdb_http(events=[TSDB_UEL_EVENT, foreign])

    provider = TheSportsDBProvider(api_key="test-key")
    fixtures = provider.fetch_fixtures("UEFA Europa League", 2026)

    assert len(fixtures) == 1
    assert fixtures[0].league.id == "4481"


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_fetch_fixtures_unmapped_competition_skips_http(mock_fetch):
    provider = TheSportsDBProvider()
    assert provider.fetch_fixtures("Unknown Cup", 2026) == []
    mock_fetch.assert_not_called()


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_fetch_fixtures_empty_payload(mock_fetch):
    mock_fetch.side_effect = _tsdb_http(events={"events": None})
    provider = TheSportsDBProvider(api_key="test-key")
    assert provider.fetch_fixtures("UEFA Conference League", 2026) == []
    urls = [call.args[0] for call in mock_fetch.call_args_list]
    season_url = next(url for url in urls if "eventsseason.php" in url)
    assert "id=5071" in season_url


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_empty_search_skips_season_events(mock_fetch):
    mock_fetch.side_effect = _tsdb_http(
        events=[TSDB_UEL_EVENT],
        search={"countries": [], "leagues": []},
    )
    provider = TheSportsDBProvider(api_key="test-key")
    assert provider.fetch_fixtures("UEFA Europa League", 2026) == []
    urls = [call.args[0] for call in mock_fetch.call_args_list]
    assert any("search_all_leagues.php" in url for url in urls)
    assert any("all_leagues.php" in url for url in urls)
    assert not any("eventsseason.php" in url for url in urls)


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_found_league_id_is_offered_and_a_given_one_is_not_searched(mock_fetch):
    mock_fetch.side_effect = _tsdb_http(events=[TSDB_UEL_EVENT])
    provider = TheSportsDBProvider(api_key="test-key")
    assert len(provider.fetch_fixtures("UEFA Europa League", 2026)) == 1
    assert provider.found_league_id == "4481"

    mock_fetch.reset_mock()
    mock_fetch.side_effect = _tsdb_http(events=[TSDB_UEL_EVENT], search={"countries": []})
    assert len(provider.fetch_fixtures("UEFA Europa League", 2026, "4481")) == 1
    assert provider.found_league_id is None
    urls = [call.args[0] for call in mock_fetch.call_args_list]
    assert not any("search_all_leagues.php" in url for url in urls)
    assert any("eventsseason.php" in url and "id=4481" in url for url in urls)


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_search_skips_non_soccer_and_prefers_exact_name(mock_fetch):
    mock_fetch.side_effect = _tsdb_http(
        events=[TSDB_UEL_EVENT],
        search={
            "countries": [
                {
                    "idLeague": "9999",
                    "strLeague": "UEFA Europa League",
                    "strSport": "Basketball",
                },
                {
                    "idLeague": "1111",
                    "strLeague": "Europa League",
                    "strSport": "Soccer",
                },
                {
                    "idLeague": "4481",
                    "strLeague": "UEFA Europa League",
                    "strSport": "Soccer",
                },
            ]
        },
    )
    provider = TheSportsDBProvider(api_key="test-key")
    fixtures = provider.fetch_fixtures("UEFA Europa League", 2026)
    assert len(fixtures) == 1
    season_url = next(
        call.args[0] for call in mock_fetch.call_args_list if "eventsseason.php" in call.args[0]
    )
    assert "id=4481" in season_url
    assert "id=9999" not in season_url
    assert "id=1111" not in season_url


def test_normalize_match():
    match = normalize_match(TSDB_UEL_EVENT, "UEFA Europa League")
    assert match.api_id == "tsdb_2272310"
    assert match.provider == "thesportsdb"
    assert (match.status, match.home_score, match.away_score) == ("Finished", 2, 1)
    assert (match.stage, match.matchday) == ("League Phase", 1)
    assert (match.home.name, match.home.external_id) == ("Roma", "133739")
    assert match.away.name == "Athletic Club"
    assert match.home.crest_url == TSDB_UEL_EVENT["strHomeTeamBadge"]


def test_missing_date_is_refused_and_logged(capsys):
    assert normalize_match({"idEvent": "1", "strHomeTeam": "A", "strAwayTeam": "B"}, "FA Cup") is None
    assert "thesportsdb: match 1 refused" in capsys.readouterr().out


@patch("backend.services.providers.thesportsdb.fetch_json_with_retry")
def test_http_cache_ttl_per_endpoint(mock_fetch):
    """#225: season events are cached for 6 hours, league and team lists for 24."""
    mock_fetch.side_effect = _tsdb_http(events=[TSDB_UEL_EVENT])
    provider = TheSportsDBProvider(api_key="test-key")
    provider.fetch_fixtures("UEFA Europa League", 2026)
    provider.fetch_teams("Premier League", 2026)

    ttl_by_endpoint = {
        call.args[0].split("?")[0].rsplit("/", 1)[-1]: call.kwargs.get("cache_ttl")
        for call in mock_fetch.call_args_list
    }
    assert ttl_by_endpoint == {
        "search_all_leagues.php": 24 * 60 * 60,
        "eventsseason.php": 6 * 60 * 60,
        "lookup_all_teams.php": 24 * 60 * 60,
    }


@pytest.fixture
def fresh_rate_limiter():
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def test_api_key_in_url_never_reaches_logs_or_cache(tmp_path, monkeypatch, capsys, fresh_rate_limiter):
    """#225: the /json/<key>/ path segment was printed on HTTP errors and cached on success."""
    secret = "tsdb-key-SECRET-0003"
    monkeypatch.chdir(tmp_path)  # the HTTP cache lives under the relative backend/data/cache
    provider = TheSportsDBProvider(api_key=secret)

    def not_found(request, *args, **kwargs):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    with patch("urllib.request.urlopen", side_effect=not_found):
        assert provider.fetch_fixtures("Premier League", 2026) == []
    failure_log = capsys.readouterr().out
    assert secret not in failure_log
    assert "eventsseason.php" in failure_log

    response = MagicMock()
    response.read.return_value = b'{"teams": [{"idTeam": "133604"}]}'
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = response
        assert provider.fetch_teams("Premier League", 2026) == [{"idTeam": "133604"}]

    cache_dir = tmp_path / "backend" / "data" / "cache"
    cached = [path.read_text(encoding="utf-8") for path in cache_dir.iterdir()]
    assert len(cached) == 1
    assert secret not in cached[0]
