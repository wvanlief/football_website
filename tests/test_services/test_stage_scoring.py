"""Every competition stage gets its own narrative score and an honest reason (issue #252)."""
from datetime import datetime, timezone

import pytest
from sqlalchemy.orm import Session

from backend.database import Competition, Fixture, Team, Tournament, TournamentTeam
from backend.scoring import is_hot_list_eligible, score


def _fixture(
    db: Session,
    comp_name: str,
    stage: str | None,
    comp_type: str = "Cup",
    format_engine: str = "group_knockout",
    country: str = "XX",
    kickoff: datetime = datetime(2026, 9, 16, 19, tzinfo=timezone.utc),
) -> Fixture:
    comp = Competition(name=comp_name, type=comp_type, format_engine=format_engine)
    home = Team(name="Stage Home FC", elo=1820, form_score=50.0, country_code=country)
    away = Team(name="Stage Away FC", elo=1700, form_score=50.0, country_code=country)
    db.add_all([comp, home, away])
    db.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db.add(tourney)
    db.flush()
    db.add_all([
        TournamentTeam(tournament_id=tourney.id, team_id=team.id, group_name=None)
        for team in (home, away)
    ])
    row = Fixture(
        tournament_id=tourney.id,
        home_team=home,
        away_team=away,
        date_utc=kickoff,
        stage=stage or "",
        status="Scheduled",
    )
    db.add(row)
    db.flush()
    row.stage = stage
    return row


def _score(fixture: Fixture, db: Session):
    with db.no_autoflush:  # a None stage is scored, never written to the NOT NULL column
        return score(fixture, db)


def test_world_cup_round_of_32_scores_between_group_stage_and_round_of_16(db_session: Session):
    """Original failure: the first World Cup knockout round scored like a group match."""
    fixture = _fixture(db_session, "FIFA World Cup", "Round of 32", comp_type="International")

    result = score(fixture, db_session)

    assert 60.0 < result.narrative_score < 75.0
    assert "High stakes: FIFA World Cup Round of 32 knockout match (winner takes all)." in result.reasons


@pytest.mark.parametrize("stage", ["League Stage - 1", "League Phase", "LEAGUE_STAGE"])
def test_champions_league_league_phase_is_not_a_knockout(db_session: Session, stage: str):
    """Original failure: "League Stage - 1" was a "knockout match (winner takes all)"."""
    result = score(_fixture(db_session, "UEFA Champions League", stage), db_session)

    assert result.narrative_score == 60.0
    assert not any("knockout" in r or "winner takes all" in r for r in result.reasons)
    assert any("League Phase" in r for r in result.reasons)


@pytest.mark.parametrize("stage", ["Group Stage - 3", "Group Stage"])
def test_group_matchday_without_a_group_letter(db_session: Session, stage: str):
    """Original failures: a numbered group match was a knockout, a plain one a "Group None clash"."""
    result = score(_fixture(db_session, "Copa Libertadores", stage), db_session)

    assert result.narrative_score == 60.0
    assert "Crucial Copa Libertadores group stage clash." in result.reasons
    assert not any("None" in r or "knockout" in r for r in result.reasons)


def test_numbered_group_matchday_uses_the_simulated_stakes(db_session: Session, monkeypatch):
    monkeypatch.setattr(
        "backend.scoring.get_simulation_probabilities",
        lambda _tid: {"Stage Home FC": 50.0, "Stage Away FC": 50.0},
    )

    result = score(_fixture(db_session, "Copa Libertadores", "Group Stage - 6"), db_session)

    assert result.narrative_score == 100.0
    assert any("High stakes decider" in r for r in result.reasons)


@pytest.mark.parametrize("stage, expected", [
    ("Quarter-finals", 88.0), ("Quarter-final", 88.0),
    ("Semi-finals", 95.0), ("Semi-final", 95.0),
    ("Round of 16", 75.0), ("Final", 100.0),
])
def test_plural_spellings_score_like_the_singular(db_session: Session, stage: str, expected: float):
    result = score(_fixture(db_session, "UEFA Champions League", stage), db_session)

    assert result.narrative_score == expected


def test_league_match_is_unaffected(db_session: Session):
    """Adjacent case: a league match is scored on its table, never on a stage."""
    fixture = _fixture(
        db_session, "Premier League", "Regular Season", comp_type="League", format_engine="league"
    )

    result = score(fixture, db_session)

    assert result.narrative_score < 60.0
    assert any("league clash" in r for r in result.reasons)
    assert not any("knockout" in r for r in result.reasons)


def test_unknown_stage_is_logged_once_and_neutral(db_session: Session, caplog):
    fixture = _fixture(db_session, "DFB Pokal", "Mystery Round 252", format_engine="cup")

    with caplog.at_level("WARNING"):
        first = score(fixture, db_session)
        second = score(fixture, db_session)

    assert first.narrative_score == second.narrative_score == 60.0
    assert not any("knockout" in r or "Mystery" in r for r in first.reasons)
    assert len([r for r in caplog.records if "Mystery Round 252" in r.getMessage()]) == 1


@pytest.mark.parametrize("stage", ["", None])
def test_missing_stage_is_neutral(db_session: Session, stage):
    result = _score(_fixture(db_session, "DFB Pokal", stage, format_engine="cup"), db_session)

    assert result.narrative_score == 60.0
    assert not any("knockout" in r for r in result.reasons)


@pytest.mark.parametrize("stage, eligible", [
    ("Quarter-finals", True), ("Semi-finals", True), ("3rd Place Final", True), ("Final", True),
    ("Round of 16", False), ("Group Stage - 3", False), ("Unlisted Round", False),
])
def test_hot_list_reads_the_same_stage_list(db_session: Session, stage: str, eligible: bool):
    """Original failure: "Quarter-finals" missed the exact-name check for late knockouts."""
    fixture = _fixture(db_session, "Copa Libertadores", stage, country="BRA")

    assert is_hot_list_eligible(fixture, fixture.home_team, fixture.away_team) is eligible
