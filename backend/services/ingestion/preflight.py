from typing import Dict, List, Optional

from sqlalchemy.orm import Session
from backend.database import Fixture, Team, Tournament
from backend.services.ingestion.club_matching import shares_calendar
from backend.services.ingestion.fixture_identity import unstamped_clause
from backend.services.ingestion.normalized_match import NormalizedMatch, default_stage
from backend.services.ingestion.team_resolver import AmbiguousClub, TeamResolver, is_placeholder


class IngestionAborted(Exception):
    """Raised when pre-flight safety checks fail to prevent data loss."""
    pass


class PreflightGuard:
    """
    Pre-mutation safety checks for data ingestion and synchronization.
    Guarantees that broken, empty, or severely truncated API responses
    never overwrite or wipe existing database records.
    """
    MINIMUM_RATIO = 0.5  # Fetched fixture count must be >= 50% of existing DB fixture count
    MAX_REPLACED_CLUBS = 4  # No league relegates and promotes more clubs than this.

    def check_fixture_count(self, db: Session, tournament_id: int, fetched_count: int) -> None:
        """
        Validates the fetched fixture count against existing database fixtures for a tournament.

        - If existing fixture count is 0 (initial seed), passes unconditionally for any fetched_count.
        - If fetched_count < 0.5 * existing_count, raises IngestionAborted with zero database mutations.
        """
        if tournament_id is None:
            return

        existing_count = (
            db.query(Fixture)
            .filter(Fixture.tournament_id == tournament_id, ~unstamped_clause())
            .count()
        )

        if existing_count == 0:
            return

        min_threshold = existing_count * self.MINIMUM_RATIO
        if fetched_count < min_threshold:
            raise IngestionAborted(
                f"Aborting ingestion for tournament ID {tournament_id}: "
                f"fetched fixture count ({fetched_count}) is below 50% threshold of "
                f"existing count ({existing_count}, minimum required: {int(min_threshold)})."
            )

    def check_clubs(
        self, db: Session, tournament: Optional[Tournament], matches: List[NormalizedMatch], resolver: TeamResolver
    ) -> None:
        """
        Refuse a season that would store a league a second time under other club names.

        A newcomer is a club of the file that is not one of the league's stored clubs.
        It is a new club, unless a stored club is absent from the file and either
        - the newcomer plays that club's matches: it is that club, spelled differently; or
        - more than ``MAX_REPLACED_CLUBS`` clubs are exchanged like this.
        Cups are not checked: each round brings new clubs. Writes nothing.
        """
        if tournament is None or default_stage(tournament.competition) != "Regular Season":
            return
        fixtures = db.query(Fixture).filter(
            Fixture.tournament_id == tournament.id, ~unstamped_clause(),
            Fixture.home_team_id.isnot(None), Fixture.away_team_id.isnot(None), Fixture.date_utc.isnot(None),
        ).all()
        stored = {team.id: team for fixture in fixtures for team in (fixture.home_team, fixture.away_team)}
        if not stored:
            return

        known: Dict[str, Team] = {}
        newcomers = []
        clubs = {club.name: (match.provider, club) for match in matches for club in (match.home, match.away)}
        for name, (provider, club) in clubs.items():
            if is_placeholder(name):
                continue
            try:
                team = resolver.find(db, provider, club, tournament_id=tournament.id)
            except AmbiguousClub:
                continue  # The upserter skips and logs its matches.
            if team is not None and team.id in stored:
                known[name] = team
            else:
                newcomers.append(name)

        present = {team.id for team in known.values()}
        absent = [team for team in stored.values() if team.id not in present]
        same = [
            f"'{name}' plays the matches of '{team.name}' (id={team.id})"
            for name in newcomers for team in absent
            if shares_calendar(matches, name, team, known, fixtures)
        ]
        exchanged = min(len(newcomers), len(absent))
        if not same and exchanged <= self.MAX_REPLACED_CLUBS:
            return
        reason = "; ".join(same) or (
            f"{exchanged} clubs would be new ({', '.join(sorted(newcomers))}) "
            f"while as many stored ones are missing ({', '.join(sorted(team.name for team in absent))})"
        )
        message = (
            f"Aborting ingestion for {tournament.competition.name} {tournament.season_name}: {reason}. "
            "This would store matches twice. Add the spellings to TEAM_NAME_ALIASES."
        )
        print(message)
        raise IngestionAborted(message)
