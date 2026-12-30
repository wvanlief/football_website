"""Season-overlay fixture identity.

Seeding and engine overlays ask this module whether an incoming provider match
is an existing fixture, then stamp that row. Matching does not delete rows and
does not change home or away. What counts as stamped, and which provider may
replace another's stamp, is defined here only.
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.database import Fixture, Tournament
from backend.services.ingestion.normalized_match import (
    ROUND_ROBIN_STAGES, default_stage, read_round,
)


# Highest first, in the order of the season fallback chain (CONTEXT.md, Stamp).
STAMP_PRIORITY = ("fd_", "of_", "fa_", "hl_", "tsdb_")


def is_stamped(api_id: Optional[str]) -> bool:
    """A stamp is any non-blank id. ``unstamped_clause`` is the same rule in SQL."""
    # Only spaces are stripped, because SQL trim() removes nothing else.
    return api_id is not None and str(api_id).strip(" ") != ""


def unstamped_clause():
    """SQL form of ``not is_stamped(Fixture.api_id)``."""
    return func.trim(func.coalesce(Fixture.api_id, "")) == ""


def _stamp_rank(api_id: str) -> int:
    """Position in ``STAMP_PRIORITY``. An id without a known prefix ranks last.

    Production still holds bare API-Football ids ("1377864") from before stamps
    had prefixes. No current overlay sends one, so any provider may replace it.
    """
    for rank, prefix in enumerate(STAMP_PRIORITY):
        if str(api_id).startswith(prefix):
            return rank
    return len(STAMP_PRIORITY)


def as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _stored_stage(fixture: Fixture, pure_cup: bool) -> Optional[str]:
    """The stage of a stored row in today's words, or None when its label says nothing.

    Rows keep spellings from earlier providers ("Group Stage - 3", "Quarter-finals").
    In a cup without a table, "Regular Season" stood for a round nobody named.
    """
    stage = read_round(fixture.stage).stage or fixture.stage
    return None if pure_cup and stage == "Regular Season" else stage


def _lone_row_fits_stage(stored: Optional[str], stage: Optional[str]) -> bool:
    """Can the only home/away row in a tournament stand for a match in ``stage``?

    A pairing meets twice in one tournament only after a round-robin meeting:
    a league-phase or group pairing can meet again in a knockout round. A lone
    round-robin row is therefore a different match than a knockout one, unless the
    kickoff window says otherwise. After a qualifying or knockout meeting one
    side is out, so a lone row there is the same match under a drifted label.
    A missing stage on either side cannot rule the row out.
    """
    if not stage or not stored or stored == stage:
        return True
    return stored not in ROUND_ROBIN_STAGES or stage in ROUND_ROBIN_STAGES


def find_existing_fixture(
    db: Session,
    tournament: Optional[Tournament],
    api_id: Optional[str],
    home_team: Optional[Any],
    away_team: Optional[Any],
    date_utc: datetime,
    stage: Optional[str],
    refused: Optional[Mapping[str, int]] = None,
) -> Optional[Fixture]:
    """Match by provider id, then a unique home/away row (no rematch possible), then kickoff window, then stage.

    ``refused`` maps ids that ``stamp_fixture`` turned down earlier in the same
    batch to their fixture ids. Those rows count as stamped by this provider.
    """
    if not tournament:
        return None
    refused = refused or {}

    if api_id:
        fixture = db.query(Fixture).filter(
            Fixture.tournament_id == tournament.id,
            Fixture.api_id == api_id,
        ).first()
        if fixture:
            return fixture
        if api_id in refused:
            return db.get(Fixture, refused[api_id])

    if not home_team or not away_team:
        return None

    pairing = db.query(Fixture).filter(
        Fixture.tournament_id == tournament.id,
        Fixture.home_team_id == home_team.id,
        Fixture.away_team_id == away_team.id,
    ).all()

    pure_cup = default_stage(tournament.competition) not in ROUND_ROBIN_STAGES

    # One pairing in this tournament is the official row, even when the
    # provider match id changed or another source already stamped it, unless
    # a rematch is possible: a lone league-phase or group row is not a knockout
    # match, and only the kickoff window below can match it across stages.
    # Multiple legs stay on ±12h after dropping other same-provider stamps.
    if len(pairing) == 1 and _lone_row_fits_stage(_stored_stage(pairing[0], pure_cup), stage):
        return pairing[0]

    provider_prefix = api_id.split("_", 1)[0] + "_" if api_id and "_" in api_id else None
    if provider_prefix:
        taken = set(refused.values())
        pairing = [
            candidate for candidate in pairing
            if candidate.id not in taken
            and not (candidate.api_id and candidate.api_id != api_id
                     and str(candidate.api_id).startswith(provider_prefix))
        ]

    if len(pairing) == 1 and _lone_row_fits_stage(_stored_stage(pairing[0], pure_cup), stage):
        return pairing[0]

    provider_stamp = bool(api_id) and str(api_id).startswith(STAMP_PRIORITY)

    kickoff = as_utc(date_utc)
    near = [
        candidate for candidate in pairing
        if kickoff is not None and candidate.date_utc is not None
        and abs(as_utc(candidate.date_utc) - kickoff) <= timedelta(hours=12)
    ]
    # Kickoff before stage: every Europa and Conference League row that came from
    # Highlightly was stored as "League Phase", so the stage can name the wrong row.
    if provider_stamp and len(near) == 1:
        return near[0]

    if stage:
        staged = [candidate for candidate in pairing if _stored_stage(candidate, pure_cup) == stage]
        if len(staged) == 1:
            return staged[0]

    for candidate in near:
        if not provider_stamp and stage and candidate.stage != stage:
            continue
        return candidate
    return None


def stamp_fixture(fixture: Fixture, api_id: Optional[str]) -> bool:
    """Record a provider id on an existing row, unless a higher-priority provider stamped it.

    A provider may replace its own stamp. Returns False when the stamp was
    refused. Does not change home or away.
    """
    if not is_stamped(api_id):
        return True
    if is_stamped(fixture.api_id) and _stamp_rank(api_id) > _stamp_rank(fixture.api_id):
        return False
    fixture.api_id = api_id
    return True
