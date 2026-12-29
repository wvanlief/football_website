"""Data files name teams the way the database does (issue #226).

derbies.json is matched against Team.name with ==, so an alias such as
"Bayern Munich" never fires. elo_name_review.json drives club Elo ratings, so
a wrong approved mapping hands one club another club's rating.
"""
import collections
import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from backend.database import Competition, Fixture, FixtureOdds, Team, Tournament, TournamentTeam
from backend.scoring import score
from backend.services.elo import AUTO_APPROVE_CONFIDENCE
from backend.services.ingestion.normalizer import NameNormalizer

DATA_DIR = Path(__file__).resolve().parents[2] / "backend" / "data"
DERBIES = json.loads((DATA_DIR / "derbies.json").read_text(encoding="utf-8"))["derbies"]
REVIEW = json.loads((DATA_DIR / "elo_name_review.json").read_text(encoding="utf-8"))
DERBY_TEAMS = sorted({team for derby in DERBIES for team in derby["teams"]})
# Every review row is generated from a club Team.name, so this is the committed
# list of canonical club names.
CANONICAL_CLUBS = {row["api_football_name"] for row in REVIEW}
APPROVED = [row for row in REVIEW if row["status"] == "approved"]


# --- derbies.json -----------------------------------------------------------

def test_derby_names_are_not_aliases():
    """Original failure: "Bayern Munich" is an alias of "Bayern München"."""
    aliases = [team for team in DERBY_TEAMS if NameNormalizer().normalize(team) != team]
    assert not aliases, f"derbies.json uses alias names: {aliases}"


def test_derby_names_are_canonical_club_names():
    """Also catches names that are no alias at all, such as "Roma" for "AS Roma"."""
    unknown = [team for team in DERBY_TEAMS if team not in CANONICAL_CLUBS]
    assert not unknown, f"derbies.json names no canonical club: {unknown}"


def _rivalry_reasons(db: Session, home_name: str, away_name: str) -> list[str]:
    comp = Competition(name="Derby League", type="League", format_engine="league")
    db.add(comp)
    db.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    home = Team(name=home_name, elo=1800, form_score=70.0)
    away = Team(name=away_name, elo=1780, form_score=70.0)
    db.add_all([tourney, home, away])
    db.flush()
    fixture = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=datetime.now(timezone.utc),
        stage="Regular Season",
        matchday_number=12,
        status="Scheduled",
    )
    db.add(fixture)
    db.flush()
    db.add_all([
        FixtureOdds(fixture_id=fixture.id, recorded_at=datetime.now(timezone.utc),
                    odds_home=2.4, odds_draw=3.4, odds_away=2.8),
        TournamentTeam(tournament_id=tourney.id, team_id=home.id, points=30),
        TournamentTeam(tournament_id=tourney.id, team_id=away.id, points=28),
    ])
    db.flush()
    return [r for r in score(fixture, db).reasons if r.startswith("Local Rivalry")]


def test_der_klassiker_fires_for_the_canonical_bayern_name(db_session: Session):
    """Original failure: Bayern München v Borussia Dortmund got no derby boost."""
    reasons = _rivalry_reasons(db_session, "Bayern München", "Borussia Dortmund")
    assert reasons == ["Local Rivalry: Der Klassiker clash!"]


def test_derby_della_capitale_fires_for_as_roma(db_session: Session):
    """Same failure for "Roma": the club row is "AS Roma"."""
    reasons = _rivalry_reasons(db_session, "Lazio", "AS Roma")
    assert reasons == ["Local Rivalry: Derby della Capitale clash!"]


def test_two_derby_clubs_that_are_not_rivals_get_no_rivalry(db_session: Session):
    """Adjacent case: the fix adds no boost to a pair outside derbies.json."""
    assert _rivalry_reasons(db_session, "Bayern München", "AS Roma") == []


# --- elo_name_review.json -----------------------------------------------------

def test_sub_threshold_approvals_name_a_reviewer():
    """Original failure: 58 rows below the auto-approve bar were approved, unreviewed."""
    unreviewed = [
        f"{row['api_football_name']} -> {row['clubelo_name']} ({row['confidence']})"
        for row in APPROVED
        if row["confidence"] < AUTO_APPROVE_CONFIDENCE and not row.get("reviewed_by")
    ]
    assert not unreviewed, f"{len(unreviewed)} low-confidence rows approved without a reviewer: {unreviewed}"


def test_no_clubelo_name_is_approved_for_two_teams():
    """Original failure: Omonia and Monaco both took Monaco's rating."""
    claims = collections.Counter(row["clubelo_name"] for row in APPROVED)
    shared = {name: count for name, count in claims.items() if count > 1}
    assert not shared, f"ClubElo names approved for more than one team: {shared}"


def test_reported_wrong_club_mappings_are_not_approved():
    wrong = {
        ("Omonia Nicosia", "Monaco"),
        ("Qarabağ FK", "Ararat"),
        ("Lech Poznan", "Lechia"),
        ("Heart Of Midlothian", "Hertha"),
    }
    approved = {(row["api_football_name"], row["clubelo_name"]) for row in APPROVED}
    assert not wrong & approved


def test_correct_short_name_mappings_stay_approved():
    """Adjacent case: un-approving a right mapping freezes that club's rating."""
    expected = {
        ("AS Roma", "Roma"),
        ("AC Milan", "Milan"),
        ("Union St. Gilloise", "St Gillis"),
        ("Bayern München", "Bayern"),
    }
    approved = {(row["api_football_name"], row["clubelo_name"]) for row in APPROVED}
    assert expected <= approved
