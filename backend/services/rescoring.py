"""Recalculate stored watchability scores, only where the result can change.

A score can change while the fixture is not Finished and kicks off at or after
now. Settlement scores a match once more (``lifecycle.finish_fixture``), and the
score then stays. A Live match, and a Scheduled or Postponed one whose kickoff
has passed, keeps its score until it is settled or given a new date.

A fixture that was never scored is always included, whatever its status or date.

Nothing here commits. Callers commit the scores together with the change that
caused them, so an interrupted run leaves neither.
"""
from datetime import datetime, timezone
from typing import Collection, Iterable

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from backend.database import Fixture, Tournament
from backend.scoring import score
from backend.services.odds import refresh_model_odds


def rescore_fixtures(
    db: Session, fixtures: Iterable[Fixture], *, reprice: bool = False, now: datetime | None = None
) -> int:
    """Score the fixtures. ``reprice`` first records model odds that have moved. Returns the count."""
    count = 0
    for fixture in fixtures:
        if reprice:
            refresh_model_odds(db, fixture, now)
        score(fixture, db)
        count += 1
    db.flush()
    return count


def scorable_fixtures(db: Session):
    """Fixtures with both teams known, with what scoring reads from each row loaded."""
    db.flush()
    return db.query(Fixture).options(
        joinedload(Fixture.home_team),
        joinedload(Fixture.away_team),
        joinedload(Fixture.tournament).joinedload(Tournament.competition),
        selectinload(Fixture.odds_history),
    ).filter(
        Fixture.home_team_id.isnot(None), Fixture.away_team_id.isnot(None)
    ).order_by(Fixture.id)


def never_scored():
    return or_(Fixture.watchability_score.is_(None), Fixture.watchability_score == 0)


def rescore_upcoming(
    db: Session,
    *,
    tournament_id: int | None = None,
    team_ids: Collection[int] | None = None,
    fixture_ids: Collection[int] = (),
    reprice: bool = False,
    now: datetime | None = None,
) -> int:
    """Score the upcoming and never-scored fixtures of a tournament, or after a rating change.

    ``team_ids`` are the teams whose rating moved: upcoming fixtures of other
    teams are left out. ``fixture_ids`` adds rows that need a score even
    though they are over, such as results settled in the same batch.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    can_change = and_(
        Fixture.status != "Finished",
        Fixture.date_utc >= now.astimezone(timezone.utc).replace(tzinfo=None),
    )
    if team_ids is not None:
        can_change = and_(
            can_change, or_(Fixture.home_team_id.in_(team_ids), Fixture.away_team_id.in_(team_ids))
        )
    query = scorable_fixtures(db).filter(or_(can_change, never_scored(), Fixture.id.in_(fixture_ids)))
    if tournament_id is not None:
        query = query.filter(Fixture.tournament_id == tournament_id)
    return rescore_fixtures(db, query.all(), reprice=reprice, now=now)
