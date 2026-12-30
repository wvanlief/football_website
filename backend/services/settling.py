from typing import Iterable, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Query, Session, object_session

from backend.database import Fixture, Team


def results_query(db: Session) -> Query:
    """Finished fixtures that carry a result: both teams and both scores are known.

    A Finished row without a score has no result, so streaks leave it out.
    """
    return db.query(Fixture).filter(
        Fixture.status == "Finished",
        Fixture.home_score.isnot(None),
        Fixture.away_score.isnot(None),
        Fixture.home_team_id.isnot(None),
        Fixture.away_team_id.isnot(None),
    )


def newest_first(query: Query) -> Query:
    return query.order_by(Fixture.date_utc.desc(), Fixture.id.desc())


def _outcome_for(fixture: Fixture, team_id: int) -> str:
    if fixture.home_team_id == team_id:
        goals_for, goals_against = fixture.home_score, fixture.away_score
    else:
        goals_for, goals_against = fixture.away_score, fixture.home_score
    if goals_for > goals_against:
        return "W"
    if goals_for < goals_against:
        return "L"
    return "D"


def streaks_from_results(team_id: int, results_newest_first: Iterable[Fixture]) -> tuple[int, int, int]:
    """Return (win_streak, draw_streak, loss_streak) from a team's results, newest first.

    The streak is the length of the team's latest run of one outcome, so only
    one of the three values is non-zero.
    """
    run_outcome = None
    length = 0
    for fixture in results_newest_first:
        outcome = _outcome_for(fixture, team_id)
        if run_outcome is None:
            run_outcome = outcome
        elif outcome != run_outcome:
            break
        length += 1
    return (
        length if run_outcome == "W" else 0,
        length if run_outcome == "D" else 0,
        length if run_outcome == "L" else 0,
    )


def refresh_team_streaks(db: Session, teams: Iterable[Team]) -> None:
    """Derive each team's streaks from its stored results.

    Settling or re-ingesting the same result gives the same streaks, so
    settlement needs no record of whether a fixture was already settled.
    """
    db.flush()
    for team in teams:
        results = newest_first(results_query(db).filter(
            or_(Fixture.home_team_id == team.id, Fixture.away_team_id == team.id)
        ))
        team.win_streak, team.draw_streak, team.loss_streak = streaks_from_results(team.id, results)


def shootout_winner(fixture: Fixture) -> Optional[int]:
    """Winner of the penalty shootout recorded on ``fixture``, or None without one."""
    home_pens, away_pens = fixture.home_penalty_score, fixture.away_penalty_score
    if home_pens is None or away_pens is None or home_pens == away_pens:
        return None
    return fixture.home_team_id if home_pens > away_pens else fixture.away_team_id


def settle_result(fixture: Fixture, home_score: Optional[int], away_score: Optional[int]) -> None:
    """
    Settles a completed fixture by updating scores, status, winner, placeholders, and team streaks.

    A level score is won in the recorded shootout, if any. For streaks it stays a draw.
    Streaks are derived from stored results, so settling a fixture again is safe.
    The fixture must belong to a session.
    """
    fixture.status = "Finished"
    fixture.home_score = home_score
    fixture.away_score = away_score

    home_team = fixture.home_team
    away_team = fixture.away_team

    if home_team and away_team:
        fixture.home_team_id = home_team.id
        fixture.away_team_id = away_team.id
        fixture.home_team_placeholder = None
        fixture.away_team_placeholder = None

        if home_score is not None and away_score is not None:
            if home_score > away_score:
                fixture.winner_id = home_team.id
            elif home_score < away_score:
                fixture.winner_id = away_team.id
            else:
                fixture.winner_id = shootout_winner(fixture)
        else:
            fixture.winner_id = None

        session = object_session(fixture)
        if session is None:
            raise ValueError("settle_result needs a fixture that belongs to a session")
        refresh_team_streaks(session, (home_team, away_team))
    else:
        if home_score is not None and away_score is not None:
            if home_score > away_score:
                fixture.winner_id = fixture.home_team_id
            elif home_score < away_score:
                fixture.winner_id = fixture.away_team_id
            else:
                fixture.winner_id = shootout_winner(fixture)
        else:
            fixture.winner_id = None
