"""Shared builders for league, cup, and fixture rows.

Date-window tests pass ``FROZEN_NOW`` into eligibility, feed building, and
grouping so the window does not move at midnight or across a DST change.
"""
from datetime import datetime, timedelta, timezone

from backend.database import ELO_BASIS_PROVIDER, Competition, Fixture, Team, Tournament, TournamentTeam
from backend.services.ingestion.normalized_match import Club, NormalizedMatch

FROZEN_NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


def league(db, name="Premier League", **kwargs):
    row = Competition(
        name=name,
        type=kwargs.pop("type", "League"),
        format_engine=kwargs.pop("format_engine", "league"),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def cup(db, name="FA Cup", **kwargs):
    row = Competition(
        name=name,
        type=kwargs.pop("type", "Cup"),
        format_engine=kwargs.pop("format_engine", "cup"),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def tournament(db, competition, season="2026/27", status="Active"):
    row = Tournament(competition_id=competition.id, season_name=season, status=status)
    db.add(row)
    db.flush()
    return row


def team(db, name, elo=None, **fields):
    """A team that a provider rates at ``elo``, or an unrated one when ``elo`` is left out."""
    if elo is not None:
        fields = {"elo": elo, "elo_basis": ELO_BASIS_PROVIDER, **fields}
    row = Team(**{"name": name, "country_code": "XX", **fields})
    db.add(row)
    db.flush()
    return row


def membership(db, tournament_row, team_row, group_name=None):
    row = TournamentTeam(
        tournament_id=tournament_row.id,
        team_id=team_row.id,
        group_name=group_name,
    )
    db.add(row)
    db.flush()
    return row


def fixture(
    db,
    tournament_row,
    home,
    away,
    *,
    status="Scheduled",
    stamp=None,
    kickoff=None,
    stage="League Phase",
    home_score=None,
    away_score=None,
    watchability_score=None,
):
    """Build one fixture. ``stamp`` is the provider id stored on ``api_id``."""
    when = FROZEN_NOW + timedelta(days=1) if kickoff is None else kickoff
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    row = Fixture(
        tournament_id=tournament_row.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=when,
        stage=stage,
        status=status,
        api_id=stamp,
        home_score=home_score,
        away_score=away_score,
        watchability_score=watchability_score if watchability_score is not None else 0.0,
    )
    db.add(row)
    db.flush()
    return row


def reported_match(api_id, home, away, kickoff, *, provider=None, **fields):
    """A match as a provider reports it. A club is a ``Club``, a ``Team`` or a name."""
    def club(value):
        return value if isinstance(value, Club) else Club(getattr(value, "name", value))

    return NormalizedMatch(
        api_id=api_id, provider=provider or api_id.split("_")[0], kickoff=kickoff,
        home=club(home), away=club(away), **fields,
    )


def kickoff(days=0, *, hour=15, minute=0, base=None):
    """UTC kickoff relative to the frozen clock."""
    start = base or FROZEN_NOW
    shifted = (start + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if shifted.tzinfo is None:
        return shifted.replace(tzinfo=timezone.utc)
    return shifted
