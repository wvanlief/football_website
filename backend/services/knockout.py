"""Knockout bracket propagation and placeholder resolution.

Write-path tournament progression: advancing winners/losers into later rounds
and turning fixture placeholders (e.g. ``Winner Match 78``) into readable labels.
"""
import re
from collections import defaultdict
from datetime import datetime

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from backend.database import Competition, Fixture, FixtureDependency, Tournament
from backend.services.ingestion.fixture_identity import as_utc, unstamped_clause
from backend.services.ingestion.normalized_match import ROUND_ROBIN_STAGES
from backend.services.rescoring import rescore_fixtures, scorable_fixtures
from backend.services.settling import shootout_winner

NEXT_ROUND_LOOKUP = {
    73: (90, "home"), 74: (89, "home"), 75: (90, "away"), 76: (91, "home"),
    77: (89, "away"), 78: (91, "away"), 79: (92, "home"), 80: (92, "away"),
    81: (94, "home"), 82: (94, "away"), 83: (93, "home"), 84: (93, "away"),
    85: (96, "home"), 86: (95, "home"), 87: (96, "away"), 88: (95, "away"),
    89: (97, "home"), 90: (97, "away"), 91: (99, "home"), 92: (99, "away"),
    93: (98, "home"), 94: (98, "away"), 95: (100, "home"), 96: (100, "away"),
    97: (101, "home"), 98: (101, "away"), 99: (102, "home"), 100: (102, "away"),
    101: (104, "home"), 102: (104, "away")
}


def _single_match_winner(fixture: Fixture) -> int | None:
    """Winner of a one-match tie from its score, then its shootout."""
    if fixture.home_score is None or fixture.away_score is None:
        return None
    if fixture.home_score != fixture.away_score:
        return fixture.home_team_id if fixture.home_score > fixture.away_score else fixture.away_team_id
    return shootout_winner(fixture)


def _other_leg(fixture: Fixture, leg_number: int, round_fixtures: list[Fixture]) -> Fixture | None:
    """The given leg between the same two teams, in either orientation."""
    teams = {fixture.home_team_id, fixture.away_team_id}
    if None in teams:
        return None
    return next((
        other for other in round_fixtures
        if other.leg_number == leg_number and {other.home_team_id, other.away_team_id} == teams
    ), None)


def _two_legged_tie_winner(leg1: Fixture | None, leg2: Fixture) -> int | None:
    """Winner of a two-legged tie on aggregate, then the shootout after leg 2.

    Away goals do not count. Returns None while leg 1 is missing, a leg has no
    score, or the aggregate is level with no shootout recorded on leg 2.
    """
    if leg1 is None:
        return None
    legs = (leg1, leg2)
    if any(leg.home_score is None or leg.away_score is None for leg in legs):
        return None

    aggregate = {leg2.home_team_id: 0, leg2.away_team_id: 0}
    for leg in legs:
        aggregate[leg.home_team_id] += leg.home_score
        aggregate[leg.away_team_id] += leg.away_score
    home_total = aggregate[leg2.home_team_id]
    away_total = aggregate[leg2.away_team_id]
    if home_total != away_total:
        return leg2.home_team_id if home_total > away_total else leg2.away_team_id
    return shootout_winner(leg2)


def number_legs(db: Session, tournament_id: int) -> None:
    """Number the two matches of each home-and-away tie by kickoff.

    Providers rarely say which leg it is. A tie is two matches of the same clubs in the same
    knockout stage with the venues swapped, so a final, a league double meeting
    or a tie whose other match is not stored yet keeps its number. Unstamped rows
    are left out: they are draw leftovers.
    """
    ties: dict[tuple, list[Fixture]] = {}
    for fixture in db.query(Fixture).filter(
        Fixture.tournament_id == tournament_id,
        Fixture.stage.notin_(ROUND_ROBIN_STAGES),
        Fixture.status != "Cancelled",
        Fixture.home_team_id.isnot(None),
        Fixture.away_team_id.isnot(None),
        ~unstamped_clause(),
    ):
        clubs = frozenset((fixture.home_team_id, fixture.away_team_id))
        ties.setdefault((fixture.stage, clubs), []).append(fixture)
    for legs in ties.values():
        if len(legs) != 2 or legs[0].home_team_id == legs[1].home_team_id:
            continue
        for number, leg in enumerate(sorted(legs, key=lambda leg: as_utc(leg.date_utc)), start=1):
            if leg.leg_number != number:
                leg.leg_number = number


def _tie_winner(fixture: Fixture, round_fixtures: list[Fixture]) -> int | None:
    """Who advances from a finished fixture, or None while the tie is undecided."""
    if fixture.leg_number == 2:
        # winner_id on leg 2 is that match's winner (settle_result), not
        # the tie's, so the tie is always decided from both legs.
        return _two_legged_tie_winner(_other_leg(fixture, 1, round_fixtures), fixture)
    if fixture.leg_number == 1 and _other_leg(fixture, 2, round_fixtures):
        # Two-legged ties only propagate after leg 2 is played
        return None
    return fixture.winner_id or _single_match_winner(fixture)


def _world_cup_links(fixture: Fixture) -> list[tuple[str, str, str]]:
    """(target api_id, slot, result type) from NEXT_ROUND_LOOKUP, for a World Cup match without dependencies."""
    try:
        match_num = int(fixture.api_id)
    except (TypeError, ValueError):
        return []
    links = []
    if match_num in NEXT_ROUND_LOOKUP:
        next_match_num, slot = NEXT_ROUND_LOOKUP[match_num]
        links.append((str(next_match_num), slot, "winner"))
    # Third-place play-off (api_id 103) is populated by the losers of match 101 and 102
    if match_num in (101, 102):
        links.append(("103", "home" if match_num == 101 else "away", "loser"))
    return links


def _set_team(fixture: Fixture, slot: str, team_id: int | None) -> bool:
    """Put a team in a slot. False when it is there already."""
    if team_id is None or getattr(fixture, f"{slot}_team_id") == team_id:
        return False
    setattr(fixture, f"{slot}_team_id", team_id)
    setattr(fixture, f"{slot}_team_placeholder", None)
    return True


def propagate_knockout_fixtures(db: Session, now: datetime | None = None):
    """
    Scans finished knockout fixtures in the database and propagates winners/losers
    to subsequent rounds using data-driven fixture_dependencies.

    Loads only the tournaments where a finished knockout match feeds another one.
    A target that already has a team is checked too, because a corrected result
    can replace it. Fixtures whose team changed get new model odds and a new score.
    Does not commit.
    """
    db.flush()
    is_result = and_(Fixture.status == "Finished", Fixture.stage.notin_(ROUND_ROBIN_STAGES))

    dependencies = defaultdict(list)
    tournament_ids = set()
    target_ids = set()
    linked = (
        db.query(FixtureDependency, Fixture.tournament_id)
        .join(Fixture, Fixture.id == FixtureDependency.source_fixture_id)
        .filter(is_result)
        .order_by(FixtureDependency.id)
    )
    for dep, tournament_id in linked:
        dependencies[dep.source_fixture_id].append(dep)
        tournament_ids.add(tournament_id)
        target_ids.add(dep.target_fixture_id)

    world_cups = {
        tournament_id for tournament_id, name in (
            db.query(Fixture.tournament_id, Competition.name)
            .join(Tournament, Tournament.id == Fixture.tournament_id)
            .join(Competition, Competition.id == Tournament.competition_id)
            .filter(is_result, Fixture.api_id.isnot(None), Competition.name.contains("World Cup"))
            .distinct()
        )
        if "World Cup" in name  # SQLite's LIKE ignores case.
    }
    tournament_ids |= world_cups
    if not tournament_ids:
        return

    fixtures = (
        db.query(Fixture)
        .filter(or_(Fixture.tournament_id.in_(tournament_ids), Fixture.id.in_(target_ids)))
        .order_by(Fixture.id)
        .all()
    )
    fixtures_by_id = {f.id: f for f in fixtures}
    fixtures_by_api_id = {(f.tournament_id, f.api_id): f for f in fixtures if f.api_id}
    rounds = defaultdict(list)
    for f in fixtures:
        rounds[(f.tournament_id, f.stage)].append(f)
    results = [f for f in fixtures if f.status == "Finished" and f.stage not in ROUND_ROBIN_STAGES]

    modified_fixtures = {}

    updated = True
    iterations = 0
    while updated and iterations < 10:
        updated = False
        iterations += 1

        for f in results:
            winner_id = _tie_winner(f, rounds[(f.tournament_id, f.stage)])
            if not winner_id:
                continue
            loser_id = f.away_team_id if winner_id == f.home_team_id else f.home_team_id

            if f.id in dependencies:
                targets = [
                    (fixtures_by_id.get(dep.target_fixture_id), dep.slot, dep.result_type)
                    for dep in dependencies[f.id]
                ]
            elif f.tournament_id in world_cups:
                # Backwards compatibility fallback to NEXT_ROUND_LOOKUP for World Cup
                targets = [
                    (fixtures_by_api_id.get((f.tournament_id, api_id)), slot, result_type)
                    for api_id, slot, result_type in _world_cup_links(f)
                ]
            else:
                continue

            for target, slot, result_type in targets:
                if target is None or slot not in ("home", "away"):
                    continue
                if _set_team(target, slot, winner_id if result_type == "winner" else loser_id):
                    updated = True
                    modified_fixtures[target.id] = target

    if not modified_fixtures:
        return
    db.flush()
    for fixture in modified_fixtures.values():
        # Setting the id does not reload a relationship that was already read.
        db.expire(fixture, ["home_team", "away_team"])
    rescore_fixtures(
        db,
        scorable_fixtures(db).filter(Fixture.id.in_(modified_fixtures)).all(),
        reprice=True,
        now=now,
    )


def resolve_placeholder_name(db: Session, placeholder: str, tournament_id: int) -> str:
    """
    Resolves a placeholder string (e.g., 'Winner Match 78') into a human-readable description.
    For match references, looks up the referenced fixture and returns participating team names.
    """
    if not placeholder:
        return "TBD"
    match_ref = re.search(r"Match (\d+)", placeholder)
    if match_ref:
        ref_api_id = match_ref.group(1)
        ref_fixture = db.query(Fixture).filter(
            Fixture.tournament_id == tournament_id,
            Fixture.api_id == ref_api_id
        ).first()
        if ref_fixture:
            h_name = ref_fixture.home_team.name if ref_fixture.home_team else ref_fixture.home_team_placeholder
            a_name = ref_fixture.away_team.name if ref_fixture.away_team else ref_fixture.away_team_placeholder
            if h_name and a_name:
                def simplify(name):
                    """Simplifies group placeholder labels by removing redundant text."""
                    return name.replace("Runner-up Group ", "Runner-up ").replace("Winner Group ", "Winner ")
                return f"{placeholder} ({simplify(h_name)} or {simplify(a_name)})"
    return placeholder
