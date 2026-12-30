"""Atomic fixture lifecycle domain service.

``finish_fixture`` is the single authoritative entry point for marking a match
as complete.  It executes the three mandatory post-match steps in one call:

1. **Settlement** — sets final scores, status, winner, and team win/draw/loss
   streaks via ``settling.settle_result``.
2. **Watchability** — recalculates the watchability score and percentile for
   the fixture via ``scoring.score``, once per result.
3. **Standings** — updates the tournament standings cache for the fixture's
   tournament via ``standings.recalculate_tournament_team_standings``.

``record_match`` writes what a provider reports about a stored match: kickoff,
state, score and shootout. It settles a Finished one through ``finish_fixture``.

The session is *flushed* after each step so that later steps see consistent
state, but the caller remains responsible for the final ``db.commit()``.  This
lets callers batch multiple ``finish_fixture`` calls before committing.

All other code that previously called ``settle_result`` + ``score``
directly must be migrated to call ``finish_fixture`` instead, so that the three
steps can never be accidentally split.  The one exception is
``fixture_upserter.py``, which runs inside the ingestion pipeline and calls
``finish_fixture`` with ``update_standings=False`` because standings are
recalculated globally after the entire batch completes.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from backend.database import Fixture
from backend.scoring import score
from backend.services.ingestion.fixture_identity import as_utc
from backend.services.ingestion.normalized_match import STOPPED_STATUSES, NormalizedMatch, report_unknown
from backend.services.settling import settle_result
from backend.services.standings import recalculate_tournament_team_standings


def is_settled(fixture: Fixture, home_score: int | None, away_score: int | None) -> bool:
    """Whether this result was already settled, so the fixture keeps the score it got then.

    The live poll writes Finished and the goals without settling, which leaves
    a decisive match without a winner. A draw never has one, so a draw from the
    live poll counts as settled and keeps its pre-match watchability score.
    """
    return bool(
        fixture.status == "Finished"
        and home_score is not None
        and (fixture.home_score, fixture.away_score) == (home_score, away_score)
        and (fixture.winner_id is not None or home_score == away_score)
        and fixture.watchability_score
    )


def finish_fixture(
    fixture: Fixture,
    home_score: int | None,
    away_score: int | None,
    db: Session,
    *,
    update_standings: bool = True,
) -> bool:
    """Mark a fixture as finished and update all derived state atomically.

    Settling is idempotent: streaks are derived from stored results, so calling
    this again for the same result changes nothing. Callers may settle every
    Finished match a provider reports, including rows the live poll already
    marked Finished, without checking whether the row was settled before.

    Returns ``True`` when the fixture was settled. A result without both
    scores is not settled: the fixture is left unchanged, a warning is printed,
    and ``False`` is returned.

    Parameters
    ----------
    fixture:
        The ORM ``Fixture`` instance to settle.  Must have ``home_team`` and
        ``away_team`` relationships loaded (or loadable) by the session.
    home_score:
        Final goals scored by the home team.  ``None`` means the feed has no
        final score, and the fixture is not settled.
    away_score:
        Final goals scored by the away team.
    db:
        Active SQLAlchemy session.  The caller commits.
    update_standings:
        When ``False``, the standings-cache recalculation is skipped.  Use
        this inside batch ingestion pipelines that recalculate standings once
        after the whole batch.
    """
    if home_score is None or away_score is None:
        print(
            f"Warning: fixture {fixture.id} is Finished without a final score "
            f"({home_score}-{away_score}); not settled."
        )
        return False

    keep_score = is_settled(fixture, home_score, away_score)

    # Step 1 — settlement (scores, status, winner, team streaks)
    settle_result(fixture, home_score, away_score)
    db.flush()

    # Step 2 — watchability score
    if not keep_score:
        score(fixture, db)
        db.flush()

    # Step 3 — standings cache
    if update_standings and fixture.tournament_id is not None:
        recalculate_tournament_team_standings(db, fixture.tournament_id)
        db.flush()
    return True


# A kickoff further away than this is another date, not a correction of the time.
_SAME_DATE = timedelta(hours=12)


def record_match(
    fixture: Fixture, match: NormalizedMatch, db: Session, *, trusted: bool = True
) -> str | None:
    """Write the reported kickoff, state and score onto a stored match.

    ``trusted`` is False for a provider that ranks below the one whose stamp the
    row keeps. Returns "finished" when the match was settled, "updated" when
    something else changed, and None when nothing did.

    A Finished match only changes through another Finished report. An untrusted
    report that a match was called off counts only for the stored date: the other
    provider may already know the new one.
    """
    report_unknown(match)
    if fixture.status == "Finished" and match.status != "Finished":
        return None
    stored, kickoff = as_utc(fixture.date_utc), match.kickoff
    moved = stored is None or abs(stored - kickoff) > _SAME_DATE
    if moved and not trusted and match.status in STOPPED_STATUSES:
        return None
    if not match.time_known and not moved:
        kickoff = stored  # Same day, and the stored time is better than none.

    changed = kickoff != stored
    if changed:
        fixture.date_utc = kickoff
    if match.extra_time:
        fixture.has_extra_time = True
    if match.home_penalties is not None and match.away_penalties is not None:
        fixture.home_penalty_score = match.home_penalties
        fixture.away_penalty_score = match.away_penalties
        fixture.has_penalties = True

    if match.status == "Finished":
        # Also when it is stored as Finished: the live poll writes that without settling.
        if finish_fixture(fixture, match.home_score, match.away_score, db, update_standings=False):
            return "finished"
        return "updated" if changed else None

    status = _next_status(fixture.status, match.status, kickoff, moved=moved, trusted=trusted)
    if status == "Scheduled" and fixture.status != "Scheduled":
        scores = (None, None)  # Played again from the start.
    else:
        scores = (
            fixture.home_score if match.home_score is None else match.home_score,
            fixture.away_score if match.away_score is None else match.away_score,
        )
    if (fixture.status, fixture.home_score, fixture.away_score) != (status, *scores):
        fixture.status = status
        fixture.home_score, fixture.away_score = scores
        changed = True
    return "updated" if changed else None


def _next_status(stored: str | None, reported: str, kickoff: datetime, *, moved: bool, trusted: bool) -> str:
    """The state after an unfinished report about an unfinished match."""
    if reported != "Scheduled":
        return reported
    if stored == "Live":
        # A slow provider must not take a running match back, but a restarted one has a new date.
        return "Scheduled" if kickoff > datetime.now(timezone.utc) else "Live"
    if stored in STOPPED_STATUSES and not (moved or trusted):
        return stored
    return "Scheduled"
