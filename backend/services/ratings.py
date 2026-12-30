"""Where a team's rating comes from, and the estimate used when no provider rates it.

``Team.elo`` is the one number that odds, scoring, the simulation and the API
read. ``Team.elo_basis`` says what it is worth: "provider" for a ClubElo or
eloratings.net rating, "baseline" for a regional estimate. 1500 is a valid
rating, so nothing may tell the two apart by the number.
"""
from collections import Counter, defaultdict
from typing import Iterable

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.database import ELO_BASIS_BASELINE, ELO_BASIS_PROVIDER, Competition, Fixture, Team, Tournament

SOUTH_AMERICA_BASELINE = 1620
NORTH_AMERICA_BASELINE = 1520
DEFAULT_BASELINE = 1500

_COUNTRY_BASELINES = {
    **dict.fromkeys(
        ("ARG", "BOL", "BRA", "CHI", "COL", "ECU", "PAR", "PER", "URU", "VEN"), SOUTH_AMERICA_BASELINE
    ),
    **dict.fromkeys(("CAN", "CRC", "JAM", "MEX", "PAN", "USA"), NORTH_AMERICA_BASELINE),
}
_COMPETITION_BASELINES = (
    (("Libertadores", "Sudamericana", "Argentina", "Brasil"), SOUTH_AMERICA_BASELINE),
    (("Major League Soccer", "MLS", "US Open Cup", "CONCACAF"), NORTH_AMERICA_BASELINE),
)


def is_rated(team: Team | None) -> bool:
    """Whether the team's rating is more than a regional estimate."""
    return team is not None and team.elo_basis == ELO_BASIS_PROVIDER


def current_rating(team: Team | None) -> int:
    """The rating every calculation uses. A slot without a team gets the default estimate."""
    return team.elo if team is not None and team.elo is not None else DEFAULT_BASELINE


def rating_fields(team: Team | None) -> dict:
    """The rating of a team, or of an open slot, as API payloads carry it."""
    return {
        "elo": current_rating(team),
        "elo_basis": team.elo_basis if team is not None else ELO_BASIS_BASELINE,
    }


def elo_to_form(elo: float) -> float:
    """
    Calculates form score from ELO rating, clamped between 45.0 and 95.0, rounded to 1 decimal place.
    Base form is 50.0 at 1500 ELO, scaling by 0.05 per ELO point.
    """
    if elo is None:
        elo = 1500.0
    return round(min(95.0, max(45.0, 50.0 + (float(elo) - 1500.0) * 0.05)), 1)


def set_provider_rating(team: Team, elo: int) -> bool:
    """Store a provider's rating. Returns whether anything changed, the basis included."""
    values = {"elo": elo, "form_score": elo_to_form(elo), "elo_basis": ELO_BASIS_PROVIDER}
    changed = any(getattr(team, field) != value for field, value in values.items())
    for field, value in values.items():
        setattr(team, field, value)
    return changed


def country_baseline(country_code: str | None) -> int:
    return _COUNTRY_BASELINES.get(country_code, DEFAULT_BASELINE)


def _competition_baseline(name: str) -> int:
    for markers, baseline in _COMPETITION_BASELINES:
        if any(marker in name for marker in markers):
            return baseline
    return DEFAULT_BASELINE


def _baseline(team: Team, matches_by_baseline: Counter) -> int:
    if team.team_type == "National":
        return country_baseline(team.country_code)
    if matches_by_baseline:
        return max(matches_by_baseline, key=lambda baseline: (matches_by_baseline[baseline], baseline))
    # A club without a known country got the first letters of its name as a code
    # (#227): "PAR" may be Parma, so such a code says nothing.
    if team.country_code == team.name[:3].upper():
        return DEFAULT_BASELINE
    return country_baseline(team.country_code)


def regional_baselines(db: Session, teams: Iterable[Team]) -> dict[int, int]:
    """Team id -> regional baseline.

    A club belongs to the region of the competitions it has most matches in,
    because stored club country codes are often wrong (#227). The code decides
    for national teams, and for a club without matches.
    """
    matches: dict[int, Counter] = defaultdict(Counter)
    for side in (Fixture.home_team_id, Fixture.away_team_id):
        rows = (
            db.query(side, Competition.name, func.count(Fixture.id))
            .select_from(Fixture)
            .join(Tournament, Fixture.tournament_id == Tournament.id)
            .join(Competition, Tournament.competition_id == Competition.id)
            .filter(side.isnot(None))
            .group_by(side, Competition.name)
        )
        for team_id, competition, count in rows:
            matches[team_id][_competition_baseline(competition)] += count
    return {team.id: _baseline(team, matches[team.id]) for team in teams}
