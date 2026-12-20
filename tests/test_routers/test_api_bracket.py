from datetime import datetime

import pytest

import backend.services.simulation as simulation
from backend.database import Competition, Tournament, Team, TournamentTeam, Fixture
from backend.routers import api_bracket

ADMIN_HEADERS = {"X-Admin-Token": "test-admin-token"}
UNKNOWN_TOURNAMENT_ID = 987654


@pytest.fixture
def results_dir(monkeypatch, tmp_path):
    """Write simulation results files to a temp dir so a test sees every file created."""
    monkeypatch.setattr(simulation, "_DATA_DIR", str(tmp_path))
    simulation._PROBABILITIES_CACHE.clear()
    yield tmp_path
    simulation._PROBABILITIES_CACHE.clear()


def _simulated_payload(num_simulations: int) -> dict:
    tbd = simulation._tbd_bracket_match()
    return {
        "bracket": {"r32": [], "r16": [], "qf": [], "sf": [], "third": tbd, "final": tbd, "champion": "Sim Champion"},
        "probabilities": [{
            "team": "Sim Champion", "elo": 1900, "group_name": "A",
            "group_exit_pct": 0.0, "r32_exit_pct": 0.0, "r16_exit_pct": 0.0, "qf_exit_pct": 0.0,
            "sf_exit_pct": 0.0, "runner_up_pct": 0.0, "champion_pct": 100.0,
        }],
        "last_updated": "2026-12-04T00:00:00+00:00",
        "num_simulations": num_simulations,
    }


@pytest.fixture
def monte_carlo_runs(monkeypatch, results_dir):
    """Stand in for the 5,000-iteration run: record each call and write the results file like the real one."""
    runs = []

    def fake_run(db, num_simulations=5000, tournament_id=None):
        runs.append(tournament_id)
        payload = _simulated_payload(num_simulations)
        simulation.save_probabilities(tournament_id, payload)
        return payload

    monkeypatch.setattr(simulation, "run_monte_carlo_simulation", fake_run)
    monkeypatch.setattr(api_bracket, "run_monte_carlo_simulation", fake_run)
    return runs


def _tournament(db, format_engine: str, status: str = "Active") -> Tournament:
    comp = Competition(name=f"Bracket Sim {format_engine}", type="Cup", format_engine=format_engine)
    db.add(comp)
    db.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026", status=status)
    db.add(tourney)
    db.commit()
    return tourney


def test_bracket_for_league_phase_cup_is_not_world_cup_tree(client, db_session):
    wc = Competition(name="FIFA World Cup Bracket Test", type="International", format_engine="group_knockout")
    ucl = Competition(name="UEFA Champions League Bracket Test", type="Cup", format_engine="league_phase_knockout")
    db_session.add_all([wc, ucl])
    db_session.flush()

    wc_tourney = Tournament(competition_id=wc.id, season_name="2026", status="Active")
    ucl_tourney = Tournament(competition_id=ucl.id, season_name="2026/27", status="Active")
    db_session.add_all([wc_tourney, ucl_tourney])
    db_session.flush()

    home = Team(name="Bracket Home", elo=1900)
    away = Team(name="Bracket Away", elo=1850)
    db_session.add_all([home, away])
    db_session.flush()
    db_session.add(TournamentTeam(tournament_id=ucl_tourney.id, team_id=home.id))
    db_session.add(TournamentTeam(tournament_id=ucl_tourney.id, team_id=away.id))
    db_session.add(Fixture(
        tournament_id=ucl_tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        stage="Round of 16",
        status="Scheduled",
        date_utc=datetime(2027, 3, 10),
    ))
    db_session.add(Fixture(
        tournament_id=ucl_tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        stage="3rd Qualifying Round",
        status="Finished",
        home_score=2,
        away_score=1,
        date_utc=datetime(2026, 8, 12),
    ))
    db_session.commit()

    response = client.get(f"/api/bracket?tournament_id={ucl_tourney.id}")
    assert response.status_code == 200
    payload = response.json()
    bracket = payload["bracket"]
    assert len(bracket["r16"]) == 1
    assert bracket["r16"][0]["team1"]["name"] == "Bracket Home"
    assert all(match.get("stage") != "3rd Qualifying Round" for match in bracket["r16"])
    assert bracket["r32"] == []
    assert "champion" in bracket


def test_get_unknown_tournament_is_404_and_starts_no_run(client, monte_carlo_runs, results_dir):
    """#213: a public GET for an unknown id ran the full Monte Carlo and wrote a results file."""
    response = client.get(f"/api/bracket?tournament_id={UNKNOWN_TOURNAMENT_ID}")

    assert response.status_code == 404
    assert monte_carlo_runs == []
    assert list(results_dir.iterdir()) == []


def test_get_without_active_tournament_is_404_and_starts_no_run(client, db_session, monte_carlo_runs, results_dir):
    _tournament(db_session, "group_knockout", status="Completed")

    response = client.get("/api/bracket")

    assert response.status_code == 404
    assert monte_carlo_runs == []
    assert list(results_dir.iterdir()) == []


def test_get_without_stored_results_serves_stored_fixtures_and_starts_no_run(
    client, db_session, monte_carlo_runs, results_dir
):
    """#213: a GET never starts a run; with no stored results it shows stored knockout fixtures, no probabilities."""
    wc = _tournament(db_session, "group_knockout")
    home = Team(name="Stored Home", elo=1800)
    away = Team(name="Stored Away", elo=1700)
    db_session.add_all([home, away])
    db_session.flush()
    db_session.add(Fixture(
        tournament_id=wc.id,
        home_team_id=home.id,
        away_team_id=away.id,
        stage="Round of 16",
        status="Scheduled",
        date_utc=datetime(2027, 6, 30),
    ))
    db_session.commit()

    response = client.get(f"/api/bracket?tournament_id={wc.id}")

    assert response.status_code == 200
    assert monte_carlo_runs == []
    assert list(results_dir.iterdir()) == []
    payload = response.json()
    assert payload["probabilities"] == []
    assert payload["bracket"]["r16"][0]["team1"]["name"] == "Stored Home"


def test_get_serves_stored_simulation_results(client, db_session, monte_carlo_runs, results_dir):
    wc = _tournament(db_session, "group_knockout")
    simulation.save_probabilities(wc.id, _simulated_payload(10))

    response = client.get(f"/api/bracket?tournament_id={wc.id}")

    assert response.status_code == 200
    assert monte_carlo_runs == []
    payload = response.json()
    assert payload["num_simulations"] == 10
    assert payload["bracket"]["champion"] == "Sim Champion"
    assert payload["probabilities"][0]["team"] == "Sim Champion"


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "bad-token-here"}])
def test_post_simulate_requires_admin_token(client, db_session, monte_carlo_runs, results_dir, headers):
    """#213: POST /api/bracket/simulate ran and overwrote the results file without the admin token."""
    wc = _tournament(db_session, "group_knockout")
    simulation.save_probabilities(wc.id, _simulated_payload(10))

    response = client.post(f"/api/bracket/simulate?tournament_id={wc.id}", headers=headers)

    assert response.status_code == 401
    assert monte_carlo_runs == []
    assert simulation.get_probabilities(wc.id)["num_simulations"] == 10


def test_post_simulate_unknown_tournament_is_404_and_writes_no_file(client, monte_carlo_runs, results_dir):
    response = client.post(
        f"/api/bracket/simulate?tournament_id={UNKNOWN_TOURNAMENT_ID}", headers=ADMIN_HEADERS
    )

    assert response.status_code == 404
    assert monte_carlo_runs == []
    assert list(results_dir.iterdir()) == []


def test_post_simulate_rejects_tournament_without_monte_carlo_engine(
    client, db_session, monte_carlo_runs, results_dir
):
    """#213: a league tournament id ran the World Cup simulation."""
    league = _tournament(db_session, "league")

    response = client.post(f"/api/bracket/simulate?tournament_id={league.id}", headers=ADMIN_HEADERS)

    assert response.status_code == 400
    assert monte_carlo_runs == []
    assert list(results_dir.iterdir()) == []


def test_post_simulate_with_admin_token_stores_fresh_results(client, db_session, monte_carlo_runs, results_dir):
    wc = _tournament(db_session, "group_knockout")
    simulation.save_probabilities(wc.id, _simulated_payload(10))

    response = client.post(f"/api/bracket/simulate?tournament_id={wc.id}", headers=ADMIN_HEADERS)

    assert response.status_code == 200
    assert monte_carlo_runs == [wc.id]
    assert response.json()["num_simulations"] == 5000
    served = client.get(f"/api/bracket?tournament_id={wc.id}").json()
    assert served["num_simulations"] == 5000
