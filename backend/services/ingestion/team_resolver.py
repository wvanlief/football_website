from typing import Optional, Sequence
from sqlalchemy.orm import Session
from backend.database import Fixture, Team, Tournament
from backend.crud.mapping import get_team_by_external_id, link_team_external_id
from backend.services.ingestion.normalized_match import Club
from backend.services.ingestion.club_country import Origin, competitions_of, country_of, origin_of
from backend.services.ingestion.normalizer import NameNormalizer
from backend.services.ratings import country_baseline, elo_to_form


def is_placeholder(name: str) -> bool:
    if not name:
        return True
    n_lower = name.lower().strip()
    if n_lower in ("0", "tbd", "placeholder", "unknown", "null", "none"):
        return True
    if n_lower.startswith("winner") or n_lower.startswith("runner") or n_lower.startswith("loser"):
        return True
    return False


class AmbiguousClub(Exception):
    """Several stored clubs fit a name and nothing tells them apart. Nothing was linked or created."""


def _spellings(club: Club) -> list[str]:
    names = (name.strip() for name in (club.name, *club.alternate_names) if name)
    return list(dict.fromkeys(name for name in names if name))


class TeamResolver:
    """
    Unified team resolution service following ADR-0002.
    Resolves external team identifiers to database Team entities safely without data duplication.
    """
    def __init__(self, normalizer: Optional[NameNormalizer] = None):
        self.normalizer = normalizer or NameNormalizer()

    def resolve(
        self,
        db: Session,
        provider_name: str,
        raw_name: str,
        external_id: Optional[str | int] = None,
        team_type: str = "Club",
        country_code: Optional[str] = None,
        api_id: Optional[int] = None,
        logo_url: Optional[str] = None,
        elo_source: Optional[str] = None,
        alt_names: Optional[list[str]] = None,
        tournament_id: Optional[int] = None,
    ) -> Optional[Team]:
        """
        Resolves a raw API team payload to an internal database Team entity.
        Returns None for placeholder team strings.

        ``country_code`` is the club's country as the provider gives it, and
        ``tournament_id`` the tournament it plays in. A stored club of the same
        name that plays elsewhere is another club, so a new one is created.
        Raises ``AmbiguousClub`` when several stored clubs still fit.
        """
        club = Club(raw_name, external_id, tuple(alt_names or ()), country_code, logo_url)
        found = self._look_up(db, provider_name, club, team_type, api_id, tournament_id)
        return self._link_or_create(
            db, provider_name, club, found, team_type, api_id, elo_source=elo_source
        )

    def resolve_clubs(
        self,
        db: Session,
        provider_name: str,
        clubs: Sequence[Club],
        team_type: str = "Club",
        tournament_id: Optional[int] = None,
    ) -> list[Optional[Team]]:
        """Resolve the clubs of one match together.

        All of them are looked up first, so when one raises ``AmbiguousClub``
        the other was not linked or created either.
        """
        found = [self._look_up(db, provider_name, club, team_type, None, tournament_id) for club in clubs]
        return [
            self._link_or_create(db, provider_name, club, team, team_type, None)
            for club, team in zip(clubs, found)
        ]

    def find(
        self, db: Session, provider_name: str, club: Club, team_type: str = "Club",
        tournament_id: Optional[int] = None,
    ) -> Optional[Team]:
        """The stored team that ``resolve_clubs`` would use, or None when it would create one. Writes nothing."""
        return self._look_up(db, provider_name, club, team_type, None, tournament_id)[0]

    def _look_up(
        self, db: Session, provider_name: str, club: Club, team_type: str,
        api_id: Optional[int], tournament_id: Optional[int],
    ) -> tuple[Optional[Team], bool]:
        """The stored team for a provider's club, and whether its id is linked already. Writes nothing."""
        if not club.name or is_placeholder(club.name):
            return None, False
        if provider_name and club.external_id is not None and str(club.external_id) != "0":
            mapped_team = get_team_by_external_id(db, provider_name=provider_name, external_id=club.external_id)
            if mapped_team:
                return mapped_team, True
        if provider_name != "football_api":
            api_id = None
        return self._find_existing(db, _spellings(club), team_type, api_id, club.country_code, tournament_id), False

    def _link_or_create(
        self, db: Session, provider_name: str, club: Club, found: tuple[Optional[Team], bool], team_type: str,
        api_id: Optional[int], elo_source: Optional[str] = None,
    ) -> Optional[Team]:
        if not club.name or is_placeholder(club.name):
            return None
        if provider_name != "football_api":
            api_id = None  # Team.api_id holds API-Football ids, and crests are built from it.
        external_id = club.external_id
        team, linked = found
        if team:
            if club.crest_url and not team.logo_url:
                team.logo_url = club.crest_url
                db.flush()
            if linked:
                return team
            if provider_name and external_id is not None:
                link_team_external_id(db, team_id=team.id, provider_name=provider_name, external_id=external_id)
            if api_id and team.api_id is None:
                team.api_id = api_id
            db.flush()
            return team

        # Create new Team if not found. Prefer the first (usually official) name.
        canonical = self.normalizer.normalize(club.name.strip())
        calc_country_code = club.country_code
        if not calc_country_code and team_type == "National" and canonical:
            calc_country_code = self.normalizer.get_country_code(canonical)

        # An estimate until a provider rates the team. ``refresh_baselines``
        # corrects it from the competitions the team turns out to play in.
        elo = country_baseline(calc_country_code)
        resolved_elo_source = elo_source or (
            "clubelo" if team_type == "Club" else "eloratings"
        )

        new_team = Team(
            name=canonical or club.name.strip(),
            country_code=calc_country_code,
            team_type=team_type,
            elo_source=resolved_elo_source,
            elo=elo,
            form_score=elo_to_form(elo),
            api_id=api_id,
            logo_url=club.crest_url
        )
        db.add(new_team)
        db.flush()

        if provider_name and external_id is not None:
            link_team_external_id(db, team_id=new_team.id, provider_name=provider_name, external_id=external_id)

        return new_team

    def _find_existing(
        self,
        db: Session,
        candidate_names: list[str],
        team_type: str,
        api_id: Optional[int],
        country_code: Optional[str],
        tournament_id: Optional[int],
    ) -> Optional[Team]:
        origin = Origin()
        if team_type == "Club":
            tournament = db.get(Tournament, tournament_id) if tournament_id else None
            origin = origin_of([tournament.competition.name] if tournament else [], country_code)

        def choose(name: str, clubs: list[Team]) -> Optional[Team]:
            return self._choose(db, name, clubs, origin, tournament_id)

        seen_keys: list[str] = []
        for name in candidate_names:
            norm_name = self.normalizer.normalize(name)
            for spelling in dict.fromkeys((norm_name, name)):
                team = choose(name, db.query(Team).filter(Team.name == spelling).all())
                if team:
                    return team
            key = self.normalizer.lookup_key(name)
            if key and key not in seen_keys:
                seen_keys.append(key)

        if api_id:
            team = db.query(Team).filter(Team.api_id == api_id).first()
            if team:
                return team

        if not seen_keys:
            return None

        clubs = (
            db.query(Team)
            .filter(Team.team_type == team_type)
            .all()
        )
        matches: list[Team] = []
        for club in clubs:
            club_key = self.normalizer.lookup_key(club.name)
            if club_key in seen_keys:
                matches.append(club)

        return choose(" / ".join(candidate_names), matches)

    def _choose(
        self, db: Session, name: str, clubs: list[Team], origin: Origin, tournament_id: Optional[int]
    ) -> Optional[Team]:
        """The one club that can be ``name``, or None when all of them play elsewhere."""
        if not clubs:
            return None
        played = competitions_of(db, clubs)
        fits = []
        for club in clubs:
            home = origin_of(played[club.id], country_of(club))
            if not origin.conflicts_with(home):
                fits.append(club)
                continue
            print(
                f"Team matching: '{name}' is not '{club.name}' (id={club.id}), which plays in "
                f"{', '.join(sorted(home.countries or home.confederations))}, "
                f"not {', '.join(sorted(origin.countries or origin.confederations))}"
            )
        if len(fits) > 1:
            # A match without a provider id proves nothing: it can be a leftover of an old draw (#145).
            pairings = db.query(Fixture.home_team_id, Fixture.away_team_id).filter(
                Fixture.tournament_id == tournament_id, Fixture.api_id.isnot(None), Fixture.api_id != ""
            )
            playing = {team_id for pairing in pairings for team_id in pairing}
            fits = [club for club in fits if club.id in playing] or fits
        if len({self.normalizer.normalize(club.name) for club in fits}) == 1:
            # One club stored twice under a known alias, waiting for `merge-duplicate-teams`.
            fits = [club for club in fits if club.name == self.normalizer.normalize(club.name)] or fits
        if len(fits) > 1:
            raise AmbiguousClub(
                f"'{name}' can be " + " or ".join(f"'{club.name}' (id={club.id})" for club in fits)
            )
        return fits[0] if fits else None
