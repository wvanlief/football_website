"""Reason text names the real competition and claims no closeness without ratings (issue #221)."""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from backend.database import Competition, Fixture, FixtureOdds, Team, Tournament, TournamentTeam
from backend.scoring import score

ELO_CLOSENESS_PHRASES = ("extremely close", "Well-matched clash")


def _fixture(db: Session, comp: Competition, home: Team, away: Team, stage: str) -> Fixture:
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db.add(tourney)
    db.flush()
    row = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=datetime.now(timezone.utc),
        stage=stage,
        status="Scheduled",
    )
    db.add(row)
    db.flush()
    db.add(FixtureOdds(
        fixture_id=row.id,
        recorded_at=datetime.now(timezone.utc),
        odds_home=2.3,
        odds_draw=3.3,
        odds_away=3.0,
    ))
    db.flush()
    return row


def _cup(db: Session, name: str, comp_type: str = "Cup", format_engine: str = "cup") -> Competition:
    comp = Competition(name=name, type=comp_type, format_engine=format_engine)
    db.add(comp)
    db.flush()
    return comp


def _teams(db: Session, home_elo: int, away_elo: int) -> tuple[Team, Team]:
    home = Team(name="Reason Home FC", elo=home_elo, form_score=50.0, country_code="XX")
    away = Team(name="Reason Away FC", elo=away_elo, form_score=50.0, country_code="XX")
    db.add_all([home, away])
    db.flush()
    return home, away


def test_knockout_reason_names_the_fixture_competition(db_session: Session):
    """Original failure: a DFB Pokal tie was called a "World Cup" knockout match."""
    home, away = _teams(db_session, 1820, 1700)
    fixture = _fixture(db_session, _cup(db_session, "DFB Pokal"), home, away, "Round of 64")

    reasons = score(fixture, db_session).reasons

    assert "High stakes: DFB Pokal Round of 64 knockout match (winner takes all)." in reasons
    assert not any("World Cup" in r for r in reasons)


def test_an_unnamed_cup_round_is_only_called_a_knockout_match(db_session: Session):
    home, away = _teams(db_session, 1820, 1700)
    fixture = _fixture(db_session, _cup(db_session, "DFB Pokal"), home, away, "Knockout Round")

    assert "High stakes: DFB Pokal knockout match (winner takes all)." in score(fixture, db_session).reasons


def test_group_stage_reason_names_the_fixture_competition(db_session: Session):
    """Original failure: every Group Stage clash was a "World Cup Group" clash."""
    comp = _cup(db_session, "Copa Libertadores", format_engine="group_knockout")
    home, away = _teams(db_session, 1820, 1700)
    fixture = _fixture(db_session, comp, home, away, "Group Stage")
    db_session.add(TournamentTeam(tournament_id=fixture.tournament_id, team_id=home.id, group_name="B"))
    db_session.flush()

    reasons = score(fixture, db_session).reasons

    assert "Crucial Copa Libertadores Group B clash." in reasons
    assert not any("World Cup" in r for r in reasons)


def test_world_cup_reason_still_says_world_cup(db_session: Session):
    """Adjacent case: the World Cup keeps its own name."""
    comp = _cup(db_session, "FIFA World Cup", comp_type="International", format_engine="group_knockout")
    home, away = _teams(db_session, 1820, 1700)
    fixture = _fixture(db_session, comp, home, away, "Final")

    reasons = score(fixture, db_session).reasons

    assert "High stakes: FIFA World Cup Final knockout match (winner takes all)." in reasons


def test_two_unrated_teams_are_not_called_extremely_close(db_session: Session):
    """Original failure: 1500 vs 1500 is missing ClubElo, yet the reason said "extremely close"."""
    home, away = _teams(db_session, 1500, 1500)
    fixture = _fixture(db_session, _cup(db_session, "DFB Pokal"), home, away, "Round of 64")

    result = score(fixture, db_session)

    # The score guard already caps proximity for this pair; the text must agree.
    assert result.competitiveness_score < 50
    assert not any(p in r for r in result.reasons for p in ELO_CLOSENESS_PHRASES)


def test_one_unrated_team_is_not_called_close(db_session: Session):
    """A 1500 default beside a real 1540 rating is no evidence of a close match."""
    home, away = _teams(db_session, 1540, 1500)
    fixture = _fixture(db_session, _cup(db_session, "DFB Pokal"), home, away, "Round of 64")

    reasons = score(fixture, db_session).reasons

    assert not any(p in r for r in reasons for p in ELO_CLOSENESS_PHRASES)


def test_two_rated_close_teams_are_still_called_extremely_close(db_session: Session):
    """Adjacent case: real ratings 30 points apart keep the closeness reason."""
    home, away = _teams(db_session, 1830, 1800)
    fixture = _fixture(db_session, _cup(db_session, "DFB Pokal"), home, away, "Round of 64")

    reasons = score(fixture, db_session).reasons

    assert any("extremely close" in r for r in reasons)
