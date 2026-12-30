"""Match a provider's club names to the clubs that play in one tournament.

Callers pass only the clubs of that tournament. Within 20 or so clubs a short
or partial name is safe to compare; against every team in the database "AZ" is
also found inside "Brazil".
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from backend.database import Fixture, Team
from backend.services.ingestion.normalized_match import NormalizedMatch
from backend.services.ingestion.normalizer import NameNormalizer, fold_name

KICKOFF_WINDOW = timedelta(hours=12)
# A round is often stored on one placeholder day and then played across several.
MOVED_WITHIN = timedelta(days=4)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def match_club(
    names: Iterable[Optional[str]], clubs: List[Team], normalizer: NameNormalizer
) -> Tuple[Optional[Team], bool]:
    """Return ``(club, certain)``.

    ``certain`` means the full name agrees, ignoring accents, punctuation and
    affixes such as FC. A partial name is accepted only when a single club fits,
    and is not certain. An ambiguous name returns ``(None, False)``.
    """
    names = [name for name in names if name]
    for name in names:
        canonical = normalizer.normalize(name)
        for club in clubs:
            if club.name == canonical:
                return club, True
    for name in names:
        key = fold_name(normalizer.lookup_key(name))
        hits = [club for club in clubs if key and fold_name(normalizer.lookup_key(club.name)) == key]
        if len(hits) == 1:
            return hits[0], True
    for name in names:
        words = f" {fold_name(normalizer.normalize(name))} "
        hits = []
        for club in clubs:
            club_words = f" {fold_name(club.name)} "
            if words in club_words or club_words in words or normalizer.match_names(club.name, name):
                hits.append(club)
        if len(hits) == 1:
            return hits[0], False
    return None, False


def shares_calendar(
    matches: Iterable[NormalizedMatch], name: str, club: Team, known: Dict[str, Team], fixtures: Iterable[Fixture]
) -> bool:
    """Whether the provider's club ``name`` plays the stored matches of ``club``.

    A match agrees when the opponent, the side and the day do. Only opponents in
    ``known`` (provider name -> stored club) count. In the real files a club agrees
    with itself on 86% of its matches or more, and with another on 11% at most.
    """
    stored = defaultdict(list)
    for fixture in fixtures:
        if club.id in (fixture.home_team_id, fixture.away_team_id):
            stored[fixture.home_team_id, fixture.away_team_id].append(_as_utc(fixture.date_utc))
    agreed = []
    for match in matches:
        if match.home.name == name and match.away.name in known:
            pairing = club.id, known[match.away.name].id
        elif match.away.name == name and match.home.name in known:
            pairing = known[match.home.name].id, club.id
        else:
            continue
        agreed.append(any(abs(day - _as_utc(match.kickoff)) <= MOVED_WITHIN for day in stored[pairing]))
    return sum(agreed) >= 3 and sum(agreed) * 2 > len(agreed)


def infer_fixture_from_one_club(
    fixtures: Iterable[Fixture],
    home: Tuple[Optional[Team], bool],
    away: Tuple[Optional[Team], bool],
    kickoff: Optional[datetime],
) -> Optional[Fixture]:
    """Find the row when only one side is certain.

    A club plays once in a 12-hour window, so a certain club in the same home or
    away role at that kickoff identifies the match. When both sides are certain
    the pairing itself must exist, and nothing is inferred.
    """
    if kickoff is None or home[1] == away[1]:
        return None
    kickoff = _as_utc(kickoff)
    hits = [
        fixture for fixture in fixtures
        if fixture.date_utc is not None
        and abs(_as_utc(fixture.date_utc) - kickoff) <= KICKOFF_WINDOW
        and (fixture.home_team_id == home[0].id if home[1] else fixture.away_team_id == away[0].id)
    ]
    return hits[0] if len(hits) == 1 else None


def match_fixture(
    fixtures: List[Fixture],
    home_names: Iterable[Optional[str]],
    away_names: Iterable[Optional[str]],
    kickoff: Optional[datetime],
    normalizer: NameNormalizer,
    any_date: bool = False,
) -> Optional[Fixture]:
    """Find the row of one tournament that a provider match describes.

    When both clubs are recognised, the row may be stored up to ``MOVED_WITHIN``
    away. ``any_date`` drops that limit for a pairing with a single row; use it
    for a league, where a pairing is not repeated in a knockout round.
    """
    if kickoff is None:
        return None
    clubs = list({
        team.id: team for fixture in fixtures for team in (fixture.home_team, fixture.away_team) if team
    }.values())
    home = match_club(home_names, clubs, normalizer)
    away = match_club(away_names, clubs, normalizer)
    if home[0] and away[0]:
        pairing = sorted(
            (abs(_as_utc(fixture.date_utc) - _as_utc(kickoff)), fixture.id, fixture)
            for fixture in fixtures
            if fixture.home_team_id == home[0].id and fixture.away_team_id == away[0].id
            and fixture.date_utc is not None
        )
        if sum(gap <= KICKOFF_WINDOW for gap, _, _ in pairing) > 1:
            return None
        if pairing and (pairing[0][0] <= MOVED_WITHIN or (any_date and len(pairing) == 1)):
            return pairing[0][2]
    return infer_fixture_from_one_club(fixtures, home, away, kickoff)
