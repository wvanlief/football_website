"""Where a club plays: the evidence that keeps clubs with the same name apart.

``Team.country_code`` alone is not that evidence. Most stored club codes are
abbreviations of the club's name (Parma is "PAR", Liverpool "LIV"), so the
competitions a club plays in come first.
"""
from collections import defaultdict
from typing import Iterable, NamedTuple, Optional

from sqlalchemy.orm import Session

from backend.database import Competition, Fixture, Team, Tournament, TournamentTeam
from backend.services.ingestion.normalizer import COUNTRY_ISO_MAP, fold_name

# The name alone does not identify a national competition: Thailand also has an "FA Cup",
# and Northern Ireland a "Premiership". Competitions not listed here have a unique name.
COMPETITION_COUNTRIES = {
    "Premier League": "England",
    "FA Cup": "England",
    "EFL Cup": "England",
    "La Liga": "Spain",
    "Copa del Rey": "Spain",
    "Serie A": "Italy",
    "Coppa Italia": "Italy",
    "Bundesliga": "Germany",
    "DFB Pokal": "Germany",
    "Ligue 1": "France",
    "Coupe de France": "France",
    "Eredivisie": "Netherlands",
    "KNVB Beker": "Netherlands",
    "Primeira Liga": "Portugal",
    "Taça de Portugal": "Portugal",
    "Scottish Premiership": "Scotland",
    "Belgian Pro League": "Belgium",
    "Süper Lig": "Turkey",
    "Major League Soccer": "USA",
    "US Open Cup": "USA",
    "Brasileirão Série A": "Brazil",
    "Copa do Brasil": "Brazil",
    "Liga Profesional Argentina": "Argentina",
    "Copa Argentina": "Argentina",
}
# Continental competitions name no country, but a club enters only its own confederation's.
COMPETITION_CONFEDERATIONS = {
    "UEFA Champions League": "UEFA",
    "UEFA Europa League": "UEFA",
    "UEFA Conference League": "UEFA",
    "Copa Libertadores": "CONMEBOL",
    "Copa Sudamericana": "CONMEBOL",
    "CONCACAF Champions Cup": "CONCACAF",
}
# By country code, for every country of COMPETITION_COUNTRIES.
_CONFEDERATION_OF_CODE = {
    **dict.fromkeys(("ENG", "ESP", "ITA", "GER", "FRA", "NED", "POR", "SCO", "BEL", "TUR"), "UEFA"),
    **dict.fromkeys(("BRA", "ARG"), "CONMEBOL"),
    "USA": "CONCACAF",
}
# Welsh clubs play in the English leagues, and Canadian clubs in Major League Soccer.
_PLAYS_IN = {"WAL": "ENG", "CAN": "USA"}


class Origin(NamedTuple):
    """The countries and confederations a club is known to play in. Empty means unknown."""

    countries: frozenset = frozenset()
    confederations: frozenset = frozenset()

    def conflicts_with(self, other: "Origin") -> bool:
        """True only when both sides are known and nothing agrees."""
        if self.countries and other.countries:
            return self.countries.isdisjoint(other.countries)
        return bool(
            self.confederations and other.confederations
            and self.confederations.isdisjoint(other.confederations)
        )


def origin_of(competition_names: Iterable[str], country_code: Optional[str] = None) -> Origin:
    """``country_code`` is the club's own country. It is used when no national competition tells."""
    names = set(competition_names)
    countries = {COUNTRY_ISO_MAP[COMPETITION_COUNTRIES[name]] for name in names & COMPETITION_COUNTRIES.keys()}
    if not countries and country_code:
        countries = {_PLAYS_IN.get(country_code, country_code)}
    confederations = {COMPETITION_CONFEDERATIONS[name] for name in names & COMPETITION_CONFEDERATIONS.keys()}
    confederations |= {_CONFEDERATION_OF_CODE[code] for code in countries & _CONFEDERATION_OF_CODE.keys()}
    return Origin(frozenset(countries), frozenset(confederations))


def country_of(team: Optional[Team]) -> Optional[str]:
    """The stored country code, or None when it only abbreviates the club's name (Bologna is not Bolivia)."""
    code = team.country_code if team else None
    if not code or team.team_type != "Club":
        return code or None
    letters = iter(fold_name(team.name).replace(" ", ""))
    return None if all(letter in letters for letter in code.lower()) else code


def competitions_of(db: Session, teams: Iterable[Team]) -> dict[int, set[str]]:
    """Team id -> names of the competitions it plays in, from matches and registrations."""
    ids = [team.id for team in teams]
    played = defaultdict(set)
    for column in (Fixture.home_team_id, Fixture.away_team_id, TournamentTeam.team_id):
        rows = (
            db.query(column, Competition.name)
            .join(Tournament, column.class_.tournament_id == Tournament.id)
            .join(Competition, Tournament.competition_id == Competition.id)
            .filter(column.in_(ids))
            .distinct()
        )
        for team_id, name in rows:
            played[team_id].add(name)
    return played
