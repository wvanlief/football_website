"""HTTP cache in backend/utils.py: entries expire, and no secret reaches disk or logs (#225)."""
import base64
import json
import os
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import backend.utils as utils
from backend.utils import fetch_url_with_retry, _get_cache_path

FD_TOKEN = "fd-token-SECRET-0001"
ODDS_KEY = "odds-key-SECRET-0002"
TSDB_KEY = "tsdb-key-SECRET-0003"

TSDB_URL = f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsseason.php?id=4480&s=2026-2027"
ODDS_URL = f"https://api.the-odds-api.com/v4/sports/soccer_epl/odds/?apiKey={ODDS_KEY}&regions=eu&markets=h2h"


@pytest.fixture(autouse=True)
def isolated_cache_dir(tmp_path, monkeypatch):
    """Run each test from a temp dir so the relative backend/data/cache is a throwaway.

    The previous fixture deleted backend/data/cache in whatever checkout the
    suite ran from, which wiped a developer's real HTTP cache.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path / "backend" / "data" / "cache"


def _response(body: bytes) -> MagicMock:
    response = MagicMock()
    response.read.return_value = body
    return response


def _clock_at(hours_from_now: float):
    """Patch the clock backend.utils reads to a moment hours_from_now ahead."""
    moment = datetime.now(timezone.utc) + timedelta(hours=hours_from_now)
    patcher = patch("backend.utils.datetime")
    mock_datetime = patcher.start()
    mock_datetime.now.return_value = moment
    return patcher


def _cache_files_text(cache_dir) -> str:
    return "\n".join(
        (cache_dir / name).read_text(encoding="utf-8") for name in os.listdir(cache_dir)
    )


def test_cache_creation_and_hit():
    url = "https://example.com/test-cache-api"
    headers = {"X-Test": "123"}

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = _response(b"Hello, World!")

        # First call: cache miss, network call
        assert fetch_url_with_retry(url, headers=headers, use_cache=True) == b"Hello, World!"
        assert mock_urlopen.call_count == 1
        assert os.path.exists(_get_cache_path(url, headers))

        # Second call: cache hit, no network call
        mock_urlopen.reset_mock()
        assert fetch_url_with_retry(url, headers=headers, use_cache=True) == b"Hello, World!"
        assert mock_urlopen.call_count == 0


def test_cache_bypass():
    url = "https://example.com/test-bypass-api"
    headers = {"X-Test": "456"}

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = _response(b"Bypassed Data")

        assert fetch_url_with_retry(url, headers=headers, use_cache=False) == b"Bypassed Data"
        assert mock_urlopen.call_count == 1
        assert not os.path.exists(_get_cache_path(url, headers))

        mock_urlopen.reset_mock()
        assert fetch_url_with_retry(url, headers=headers, use_cache=False) == b"Bypassed Data"
        assert mock_urlopen.call_count == 1


def test_cache_entry_a_day_old_is_refetched():
    """Regression: the old 'expiration' test asserted the reverse (served a day later)."""
    url = "https://example.com/test-expiration-api"
    headers = {"X-Test": "789"}

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = _response(b"Monday data")
        assert fetch_url_with_retry(url, headers=headers, use_cache=True) == b"Monday data"
        assert mock_urlopen.call_count == 1

        mock_urlopen.reset_mock()
        mock_urlopen.return_value.__enter__.return_value = _response(b"Tuesday data")
        patcher = _clock_at(hours_from_now=24)
        try:
            data = fetch_url_with_retry(url, headers=headers, use_cache=True)
        finally:
            patcher.stop()

    assert data == b"Tuesday data"
    assert mock_urlopen.call_count == 1


def test_cache_entry_within_default_ttl_is_served():
    url = "https://example.com/test-fresh-api"

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = _response(b"Fresh data")
        fetch_url_with_retry(url, use_cache=True)

        mock_urlopen.reset_mock()
        patcher = _clock_at(hours_from_now=5)
        try:
            data = fetch_url_with_retry(url, use_cache=True)
        finally:
            patcher.stop()

    assert data == b"Fresh data"
    assert mock_urlopen.call_count == 0


def test_caller_ttl_decides_freshness():
    """Seven hours on, a 24-hour entry is still served and a 6-hour entry is refetched."""
    teams_url = "https://example.com/teams"
    fixtures_url = "https://example.com/fixtures"

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = _response(b"first")
        fetch_url_with_retry(teams_url, use_cache=True, cache_ttl=24 * 60 * 60)
        fetch_url_with_retry(fixtures_url, use_cache=True, cache_ttl=6 * 60 * 60)

        mock_urlopen.reset_mock()
        mock_urlopen.return_value.__enter__.return_value = _response(b"second")
        patcher = _clock_at(hours_from_now=7)
        try:
            teams = fetch_url_with_retry(teams_url, use_cache=True, cache_ttl=24 * 60 * 60)
            fixtures = fetch_url_with_retry(fixtures_url, use_cache=True, cache_ttl=6 * 60 * 60)
        finally:
            patcher.stop()

    assert teams == b"first"
    assert fixtures == b"second"
    assert mock_urlopen.call_count == 1


def test_legacy_cache_file_without_timestamp_counts_as_expired(isolated_cache_dir):
    """Files written before the TTL have no fetched_at: refetch and overwrite them."""
    url = "https://api.football-data.org/v4/competitions/PL/teams?season=2026"
    headers = {"User-Agent": "Mozilla/5.0", "X-Auth-Token": FD_TOKEN}
    legacy_path = _get_cache_path(url, headers)
    os.makedirs(os.path.dirname(legacy_path), exist_ok=True)
    with open(legacy_path, "w", encoding="utf-8") as f:
        json.dump(
            {"url": url, "headers": headers, "content": base64.b64encode(b"stale").decode("utf-8")},
            f,
        )

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = _response(b"fresh")
        data = fetch_url_with_retry(url, headers=headers, use_cache=True)

    assert data == b"fresh"
    assert mock_urlopen.call_count == 1
    # The secret-bearing legacy entry is replaced in place by a clean one.
    assert os.listdir(isolated_cache_dir) == [os.path.basename(legacy_path)]
    assert FD_TOKEN not in _cache_files_text(isolated_cache_dir)


@pytest.mark.parametrize(
    "url, headers, secret",
    [
        (
            "https://api.football-data.org/v4/competitions/PL/matches?season=2026",
            {"User-Agent": "Mozilla/5.0", "X-Auth-Token": FD_TOKEN},
            FD_TOKEN,
        ),
        (ODDS_URL, None, ODDS_KEY),
        (TSDB_URL, {"User-Agent": "Mozilla/5.0"}, TSDB_KEY),
    ],
    ids=["header-token", "query-api-key", "path-api-key"],
)
def test_cache_file_holds_no_headers_or_api_keys(isolated_cache_dir, url, headers, secret):
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = _response(b'{"ok": true}')
        fetch_url_with_retry(url, headers=headers, use_cache=True)

        # The stripped-down entry still serves the next call.
        mock_urlopen.reset_mock()
        assert fetch_url_with_retry(url, headers=headers, use_cache=True) == b'{"ok": true}'
        assert mock_urlopen.call_count == 0

    (cache_file,) = os.listdir(isolated_cache_dir)
    stored_text = (isolated_cache_dir / cache_file).read_text(encoding="utf-8")
    assert secret not in stored_text
    assert set(json.loads(stored_text)) == {"fetched_at", "content"}


@pytest.mark.parametrize(
    "url, secret, kept",
    [(TSDB_URL, TSDB_KEY, "eventsseason.php?id=4480"), (ODDS_URL, ODDS_KEY, "regions=eu")],
    ids=["path-api-key", "query-api-key"],
)
def test_http_error_log_redacts_api_key(capsys, url, secret, kept):
    error = urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    with patch("urllib.request.urlopen", side_effect=error):
        with pytest.raises(urllib.error.HTTPError):
            fetch_url_with_retry(url, use_cache=False)

    out = capsys.readouterr().out
    assert "HTTP error 404" in out
    assert secret not in out
    # The rest of the URL stays in the log so the failing call is identifiable.
    assert kept in out


def test_retry_logs_redact_api_key(capsys):
    error = urllib.error.URLError("connection reset")
    with patch("urllib.request.urlopen", side_effect=error), patch("backend.utils.time.sleep"):
        with pytest.raises(urllib.error.URLError):
            fetch_url_with_retry(TSDB_URL, use_cache=False, retries=2)

    out = capsys.readouterr().out
    assert "after 2 attempts" in out
    assert TSDB_KEY not in out


def test_redact_secrets_masks_keys_and_nothing_else():
    assert utils.redact_secrets(TSDB_URL) == (
        "https://www.thesportsdb.com/api/v1/json/***/eventsseason.php?id=4480&s=2026-2027"
    )
    assert utils.redact_secrets(ODDS_URL) == (
        "https://api.the-odds-api.com/v4/sports/soccer_epl/odds/?apiKey=***&regions=eu&markets=h2h"
    )
    plain = [
        "https://api.football-data.org/v4/competitions/PL/matches?season=2026",
        "https://raw.githubusercontent.com/openfootball/football.json/master/2025-26/en.1.json",
        "http://api.clubelo.com/2026-12-20",
    ]
    for url in plain:
        assert utils.redact_secrets(url) == url
