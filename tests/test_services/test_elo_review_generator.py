"""Regenerating elo_name_review.json keeps reviewer decisions (issue #226).

The generator used to rebuild approved rows from five fixed keys and re-fuzz
every other row, so a reviewer's marker vanished and a rejected match could be
approved again on the next run.
"""
import json

from backend.database import Team
from backend.services.elo import review_elo_matches

REVIEWER = "reviewer"


def _regenerate(db_session, monkeypatch, tmp_path, team_names, ratings, existing):
    db_session.add_all([Team(name=n, team_type="Club", elo_source="clubelo") for n in team_names])
    db_session.commit()
    path = tmp_path / "elo_name_review.json"
    path.write_text(json.dumps(existing), encoding="utf-8")
    monkeypatch.setattr("backend.services.elo.fetch_clubelo_ratings", lambda: ratings)
    assert review_elo_matches(db_session, output_path=str(path)) is True
    return {row["api_football_name"]: row for row in json.loads(path.read_text(encoding="utf-8"))}


def test_rejected_match_stays_rejected(db_session, monkeypatch, tmp_path):
    """Original failure: the rejected row was re-fuzzed and lost its reviewer."""
    rejected = {
        "api_football_name": "Hamburger SV II",
        "clubelo_name": "Hamburg",
        "confidence": 0.64,
        "elo": 1602,
        "status": "needs_review",
        "reviewed_by": REVIEWER,
        "note": "Wrong club: 'Hamburg' is the Hamburger SV first team.",
    }
    rows = _regenerate(
        db_session, monkeypatch, tmp_path,
        ["Hamburger SV II"], {"Hamburg": 1610}, [rejected],
    )
    assert rows["Hamburger SV II"] == rejected


def test_reviewed_approval_keeps_its_marker_and_refreshes_elo(db_session, monkeypatch, tmp_path):
    reviewed = {
        "api_football_name": "AS Roma",
        "clubelo_name": "Roma",
        "confidence": 0.73,
        "elo": 1793,
        "status": "approved",
        "reviewed_by": REVIEWER,
    }
    rows = _regenerate(db_session, monkeypatch, tmp_path, ["AS Roma"], {"Roma": 1801}, [reviewed])
    assert rows["AS Roma"] == {**reviewed, "elo": 1801}


def test_reviewed_row_survives_while_its_team_is_not_in_the_db(db_session, monkeypatch, tmp_path):
    absent = {
        "api_football_name": "St. Pauli II",
        "clubelo_name": "St Pauli",
        "confidence": 0.8,
        "elo": 1532,
        "status": "needs_review",
        "reviewed_by": REVIEWER,
    }
    rows = _regenerate(db_session, monkeypatch, tmp_path, ["Arsenal"], {"Arsenal": 2063}, [absent])
    assert rows["St. Pauli II"] == absent


def test_unreviewed_rows_are_still_regenerated(db_session, monkeypatch, tmp_path):
    """Adjacent case: rows nobody reviewed keep the old regenerate behaviour."""
    stale_guess = {
        "api_football_name": "Arsenal",
        "clubelo_name": "Arsenal Tula",
        "confidence": 0.6,
        "elo": 1300,
        "status": "needs_review",
    }
    dropped = {**stale_guess, "api_football_name": "Gone FC"}
    rows = _regenerate(
        db_session, monkeypatch, tmp_path,
        ["Arsenal"], {"Arsenal": 2063, "Arsenal Tula": 1300}, [stale_guess, dropped],
    )
    assert rows == {"Arsenal": {
        "api_football_name": "Arsenal",
        "clubelo_name": "Arsenal",
        "confidence": 1.0,
        "elo": 2063,
        "status": "approved",
    }}
