import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from pathlib import Path

import pytest

from backend import database
from backend.database import Fixture
from backend.routers import api_admin
from backend.services.providers.highlightly import HighlightlyProvider, normalize_match
from tests import factories


@pytest.mark.parametrize("flag", [None, "", "0", "false", "no", "enabled"])
def test_dev_admin_requires_explicit_enabled_flag(monkeypatch, flag):
    for name in ("ADMIN_TOKEN", "FFG_DEV_ADMIN", "ENVIRONMENT", "ENV",
                 "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_PUBLIC_URL", "sqlite:///:memory:")
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    if flag is not None:
        monkeypatch.setenv("FFG_DEV_ADMIN", flag)
    assert api_admin.configured_admin_token() is None


@pytest.mark.parametrize("flag", ["1", "true", "yes", " TRUE "])
@pytest.mark.parametrize("host", [None, "ENVIRONMENT", "ENV", "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID"])
def test_dev_admin_flag_respects_production_guard(monkeypatch, flag, host):
    for name in ("ADMIN_TOKEN", "ENVIRONMENT", "ENV", "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FFG_DEV_ADMIN", flag)
    if host:
        monkeypatch.setenv(host, "production")
    assert api_admin.configured_admin_token() == (None if host else "dev-admin-token")

def test_admin_update_missing_token_in_production_is_unavailable(monkeypatch, client):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    response = client.post("/api/admin/update", headers={"X-Admin-Token": "dev-admin-token"})
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]


@patch("backend.routers.api_admin.update_results_and_odds")
def test_admin_update_local_dev_flag_accepts_dev_token(mock_update, monkeypatch, client):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)
    monkeypatch.setenv("FFG_DEV_ADMIN", "1")
    mock_update.return_value = {"status": "success", "fixtures_created": 0, "fixtures_updated_results": 0, "simulation": "Skipped"}
    response = client.post("/api/admin/update", headers={"X-Admin-Token": "dev-admin-token"})
    assert response.status_code == 200
    assert response.json()["status"] == "success"


def test_admin_hygiene_report_is_read_only(monkeypatch, tmp_path, client):
    monkeypatch.setattr("backend.services.hygiene.REPORT_PATH", tmp_path / "hygiene_report.json")
    missing = client.get("/api/admin/hygiene", headers={"X-Admin-Token": "test-admin-token"})
    assert missing.status_code == 404
    created = client.post("/api/admin/hygiene", headers={"X-Admin-Token": "test-admin-token"})
    assert created.status_code == 200
    body = created.json()
    assert body["split_seasons"] == []
    assert "#145" in body["european_cup_leftovers"]["note"]
    stored = client.get("/api/admin/hygiene", headers={"X-Admin-Token": "test-admin-token"})
    assert stored.status_code == 200
    assert stored.json()["duplicate_fixtures"] == []


def test_admin_update_unauthorized_no_header(client):
    response = client.post("/api/admin/update")
    assert response.status_code == 401
    assert "detail" in response.json()

def test_admin_update_unauthorized_bad_token(client):
    response = client.post("/api/admin/update", headers={"X-Admin-Token": "bad-token-here"})
    assert response.status_code == 401

@patch("backend.routers.api_admin.update_results_and_odds")
def test_admin_update_success(mock_update, client):
    mock_update.return_value = {
        "status": "success",
        "fixtures_created": 1,
        "fixtures_updated_results": 2,
        "simulation": "Completed"
    }
    
    response = client.post("/api/admin/update", headers={"X-Admin-Token": "test-admin-token"})
    assert response.status_code == 200
    
    data = response.json()
    assert data["status"] == "success"
    assert data["fixtures_created"] == 1
    assert data["fixtures_updated_results"] == 2
    assert data["simulation"] == "Completed"
    mock_update.assert_called_once()

@patch("backend.routers.api_admin.backfill_football_data_results")
def test_admin_update_date_range_backfill(mock_backfill, client):
    mock_backfill.return_value = {
        "status": "success",
        "date_from": "2026-09-08",
        "date_to": "2026-09-10",
        "fixtures_updated_results": 3,
        "fixtures_finished": 12,
    }
    response = client.post(
        "/api/admin/update?date_from=2026-09-08&date_to=2026-09-10",
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["fixtures_finished"] == 12
    mock_backfill.assert_called_once()
    assert mock_backfill.call_args[0][1:] == ("2026-09-08", "2026-09-10")


def test_admin_update_date_range_requires_both(client):
    response = client.post(
        "/api/admin/update?date_from=2026-09-08",
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert response.status_code == 400


def test_admin_update_live_unauthorized_no_header(client):
    response = client.post("/api/admin/update-live")
    assert response.status_code == 401
    assert "detail" in response.json()

def test_admin_update_live_unauthorized_bad_token(client):
    response = client.post("/api/admin/update-live", headers={"X-Admin-Token": "bad-token-here"})
    assert response.status_code == 401

@patch("backend.routers.api_admin.update_live_scores")
def test_admin_update_live_success(mock_update_live, client):
    mock_update_live.return_value = {
        "status": "success",
        "fixtures_updated_live": 1,
        "fixtures_finished": 0,
        "simulation": "Skipped"
    }
    
    response = client.post("/api/admin/update-live", headers={"X-Admin-Token": "test-admin-token"})
    assert response.status_code == 200
    
    data = response.json()
    assert data["status"] == "success"
    assert data["fixtures_updated_live"] == 1
    assert data["fixtures_finished"] == 0
    assert data["simulation"] == "Skipped"
    mock_update_live.assert_called_once_with(mock_update_live.call_args[0][0], force=False)


# --- background tasks: TestClient runs them before post() returns ----------------------

ADMIN = {"X-Admin-Token": "test-admin-token"}


@pytest.fixture
def match_in_play(db_session, monkeypatch, tmp_path):
    """A stored match that kicked off 30 minutes ago, committed so a task's own session sees it."""
    monkeypatch.setattr("backend.services.feed_builder.CACHE_FILE_PATH", str(tmp_path / "feed.json"))
    monkeypatch.setenv("HIGHLIGHTLY_API_KEY", "hl-test")
    monkeypatch.setenv("FOOTBALL_DATA_ORG_KEY", "fd-test")
    league = factories.tournament(db_session, factories.league(db_session))
    home, away = factories.team(db_session, "Arsenal"), factories.team(db_session, "Chelsea")
    kickoff = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=30)
    match = factories.fixture(db_session, league, home, away, kickoff=kickoff, stamp="fd_4242",
                              stage="Regular Season")
    db_session.commit()
    return match


def _stored(match):
    """The committed row, read back through another session."""
    db = database.open_session()
    try:
        row = db.get(Fixture, match.id)
        return row.status, row.home_score, row.away_score
    finally:
        db.close()


@pytest.mark.parametrize("flag", ["async", "background"])
def test_background_live_update_writes_the_score(client, match_in_play, monkeypatch, flag):
    row = {
        "id": 1,
        "date": match_in_play.date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "league": {"name": "Premier League"},
        "homeTeam": {"id": 1, "name": "Arsenal"},
        "awayTeam": {"id": 2, "name": "Chelsea"},
        "state": {"description": "Second half", "score": {"current": "2-1"}},
    }
    monkeypatch.setattr(HighlightlyProvider, "fetch_matches_by_date", lambda self, date, league_name=None: [normalize_match(row)])

    response = client.post(f"/api/admin/update-live?{flag}=true", headers=ADMIN)

    assert response.json()["status"] == "processing"
    assert _stored(match_in_play) == ("Live", 2, 1)


@pytest.mark.parametrize("flag", ["async", "background"])
def test_background_update_settles_the_match_and_rebuilds_the_feed(client, match_in_play, monkeypatch, tmp_path, flag):
    monkeypatch.setattr("backend.services.providers.football_data.fetch_json_with_retry", lambda *_a, **_k: {"matches": [{
        "id": 4242,
        "utcDate": match_in_play.date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "FINISHED",
        "homeTeam": {"id": 57, "name": "Arsenal FC", "shortName": "Arsenal"},
        "awayTeam": {"id": 61, "name": "Chelsea FC", "shortName": "Chelsea"},
        "score": {"fullTime": {"home": 3, "away": 1}},
        "competition": {"code": "PL", "name": "Premier League"},
    }]})

    response = client.post(f"/api/admin/update?{flag}=true", headers=ADMIN)

    assert response.json()["status"] == "processing"
    assert _stored(match_in_play) == ("Finished", 3, 1)
    [cached] = json.loads((tmp_path / "feed.json").read_text(encoding="utf-8"))["fixtures"]
    assert (cached["id"], cached["status"]) == (match_in_play.id, "Finished")


@pytest.mark.parametrize("path, step", [
    ("/api/admin/update", "sync_global_date_results"),
    ("/api/admin/update-live", "sync_global_live_scores"),
])
def test_background_failure_keeps_nothing_and_closes_its_session(client, match_in_play, monkeypatch, capsys, path, step):
    sessions = []

    def write_then_fail(db, *_args):
        sessions.append(db)
        db.get(Fixture, match_in_play.id).status = "Half written"
        db.flush()
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(f"backend.services.updater.{step}", write_then_fail)

    for _attempt in range(2):  # A failed task does not stop the next one from running.
        response = client.post(f"{path}?async=true", headers=ADMIN)
        assert response.status_code == 200
        assert response.json()["status"] == "processing"

    assert capsys.readouterr().out.count("task failed: provider exploded") == 2
    assert _stored(match_in_play) == ("Scheduled", None, None)
    assert sessions[0] is not sessions[1]
    for db in sessions:
        assert not db.in_transaction() and not list(db), "the task left its session open"

def test_admin_seed_one_unauthorized_no_header(client):
    response = client.post("/api/admin/seed-one?league_id=39&confirm=true")
    assert response.status_code == 401
    assert "detail" in response.json()

def test_admin_seed_one_unauthorized_bad_token(client):
    response = client.post("/api/admin/seed-one?league_id=39&confirm=true", headers={"X-Admin-Token": "bad-token-here"})
    assert response.status_code == 401

def test_admin_seed_one_missing_confirm(client):
    response = client.post("/api/admin/seed-one?league_id=39", headers={"X-Admin-Token": "test-admin-token"})
    assert response.status_code == 400
    assert "confirm=true" in response.json()["detail"]

def test_admin_seed_one_missing_league_id(client):
    response = client.post("/api/admin/seed-one?confirm=true", headers={"X-Admin-Token": "test-admin-token"})
    assert response.status_code == 422

@patch("backend.services.seeder.seed_single_competition")
def test_admin_seed_one_not_found(mock_seed_one, client):
    mock_seed_one.side_effect = ValueError("Competition with league_id 999999 not found")
    response = client.post("/api/admin/seed-one?league_id=999999&confirm=true", headers={"X-Admin-Token": "test-admin-token"})
    assert response.status_code == 404
    assert "999999" in response.json()["detail"]

@patch("backend.services.seeder.seed_single_competition")
def test_admin_seed_one_success(mock_seed_one, client):
    mock_seed_one.return_value = {
        "status": "success",
        "message": "Competition 'Premier League' (league_id=39) seeded successfully.",
        "competition": "Premier League",
        "league_id": 39,
        "fixtures_created": 380,
        "fixtures_updated": 0,
        "odds_added": 380
    }
    response = client.post("/api/admin/seed-one?league_id=39&confirm=true", headers={"X-Admin-Token": "test-admin-token"})
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["competition"] == "Premier League"
    assert data["league_id"] == 39
    assert data["fixtures_created"] == 380
    mock_seed_one.assert_called_once()


