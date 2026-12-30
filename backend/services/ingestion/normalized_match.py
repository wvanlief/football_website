"""The one match shape every provider returns, and the words it may use (ADR-0002).

A provider turns its raw payload into a ``NormalizedMatch``. It writes nothing
and resolves no club: ``FixtureUpserter`` does that. The tables that translate a
provider's own status and round codes stay in that provider's module.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from backend.database import Competition

# A match that did not go ahead or was broken off. It has no result and is not upcoming.
STOPPED_STATUSES = frozenset({"Postponed", "Suspended", "Cancelled"})
STATUSES = frozenset({"Scheduled", "Live", "Finished"}) | STOPPED_STATUSES

# Stages in which a pairing can meet again later. Only their matches have a matchday.
ROUND_ROBIN_STAGES = frozenset({"Group Stage", "Regular Season", "League Phase"})
_NAMED_STAGES = ROUND_ROBIN_STAGES | {
    "Preliminary Round", "Qualifying", "Play-offs", "Quarter-final", "Semi-final", "3rd Place", "Final",
    "Knockout Round",  # A cup match whose provider does not name the round.
}
_ORDINAL = r"[1-9]\d?(?:st|nd|rd|th)"
_NUMBERED_STAGE = re.compile(rf"Round of (?:16|32|64|128|256|512)|{_ORDINAL} (?:Qualifying )?Round")


def is_stage(label: str) -> bool:
    return label in _NAMED_STAGES or _NUMBERED_STAGE.fullmatch(label) is not None


@dataclass(frozen=True)
class Club:
    """A club as a provider names it. ``name`` is None while the draw has not decided it."""

    name: Optional[str]
    external_id: Optional[str | int] = None
    alternate_names: tuple[str, ...] = ()
    country_code: Optional[str] = None
    crest_url: Optional[str] = None


@dataclass(frozen=True)
class League:
    """The competition a match belongs to, as the provider names it."""

    id: Optional[str | int] = None
    name: str = ""
    code: Optional[str] = None
    country: tuple[str, ...] = ()


@dataclass(frozen=True)
class NormalizedMatch:
    api_id: str  # The stamp: provider prefix and match id.
    provider: str
    kickoff: datetime  # UTC
    home: Club
    away: Club
    status: str = "Scheduled"
    stage: Optional[str] = None  # None: the provider does not say, so a stored stage is kept.
    matchday: Optional[int] = None
    # Goals after extra time, without the shootout. Settling needs both.
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    home_penalties: Optional[int] = None
    away_penalties: Optional[int] = None
    extra_time: bool = False
    leg_number: Optional[int] = None
    time_known: bool = True  # False: only the day is known and ``kickoff`` is noon.
    league: League = field(default_factory=League)
    unknown: tuple[tuple[str, str], ...] = ()  # (kind, raw value) that the provider's tables lack.

    def __post_init__(self):
        if not str(self.api_id or "").strip():
            raise ValueError("a match needs its provider id")
        if self.kickoff is None or self.kickoff.tzinfo is None:
            raise ValueError(f"{self.api_id}: the kickoff needs a time zone, got {self.kickoff!r}")
        object.__setattr__(self, "kickoff", self.kickoff.astimezone(timezone.utc))
        if self.status not in STATUSES:
            raise ValueError(f"{self.api_id}: unknown status {self.status!r}")
        if self.stage is not None and not is_stage(self.stage):
            raise ValueError(f"{self.api_id}: unknown stage {self.stage!r}")
        if self.matchday is not None and self.stage not in ROUND_ROBIN_STAGES:
            raise ValueError(f"{self.api_id}: {self.stage!r} has no matchday {self.matchday!r}")
        if self.leg_number not in (None, 1, 2):
            raise ValueError(f"{self.api_id}: unknown leg {self.leg_number!r}")


# --- helpers for providers ----------------------------------------------------

_reported: set[tuple[str, str, str]] = set()


def report_unknown(match: NormalizedMatch) -> None:
    """Log each status or round that the provider's tables lack, once per process.

    Called for the matches we store: a date page also lists every other league of the world.
    """
    for kind, raw in match.unknown:
        if (match.provider, kind, raw) not in _reported:
            _reported.add((match.provider, kind, raw))
            print(f"{match.provider}: unknown {kind} {raw!r} ({match.api_id}); add it to the provider's table.")


def unknown_words(**words) -> tuple[tuple[str, str], ...]:
    """``unknown`` from the raw value of each kind, None when it is known."""
    return tuple((kind, str(raw)) for kind, raw in words.items() if raw)


def report_refused(provider: str, match_id, reason: str) -> None:
    print(f"{provider}: match {match_id or '?'} refused, {reason}.")


def parse_utc(raw) -> Optional[datetime]:
    """An ISO timestamp as UTC. One without an offset is UTC already."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def as_goals(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def ordinal(number: int) -> str:
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def round_of(clubs: int) -> Optional[str]:
    stage = {2: "Final", 4: "Semi-final", 8: "Quarter-final"}.get(clubs, f"Round of {clubs}")
    return stage if is_stage(stage) else None


@dataclass(frozen=True)
class Round:
    stage: Optional[str] = None
    matchday: Optional[int] = None
    leg_number: Optional[int] = None


def read_round(text: Optional[str]) -> Round:
    """Read an English round name such as "Group Stage - 3" or "1/8-finals".

    Used by the providers that send names, and to compare stages stored under an
    older spelling. An unknown name gives a ``Round`` without a stage.
    """
    lower = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    leg = re.search(r"\b(1st|2nd|first|second) leg\b", lower)
    leg_number = None
    if leg:
        leg_number = 1 if leg[1] in ("1st", "first") else 2
        lower = lower.replace(leg[0], "").strip(" -,()")
    trailing = re.search(r"- ?(\d+)$", lower)
    number = int(trailing[1]) if trailing else None

    def is_(stage, matchday=None):
        return Round(stage, matchday, leg_number)

    if "preliminary" in lower:
        return is_("Preliminary Round")
    if "qualif" in lower:
        nth = re.search(r"([1-9])(?:st|nd|rd|th)\b|round ([1-9])$", lower)
        return is_(f"{ordinal(int(nth[1] or nth[2]))} Qualifying Round" if nth else "Qualifying")
    if "league stage" in lower or "league phase" in lower:
        return is_("League Phase", number)
    if "regular season" in lower:
        return is_("Regular Season", number)
    if "group" in lower or re.match(r"league [a-d]\b", lower):  # "League A - 1": Nations League.
        return is_("Group Stage", number)
    if re.search(r"\b(3rd|third)[ -]place", lower):
        return is_("3rd Place")
    fraction = re.search(r"\b1/(\d+)[ -]finals?\b", lower) or re.search(r"\b(\d+)(?:st|nd|rd|th)[ -]finals?\b", lower)
    if fraction:
        return is_(round_of(2 * int(fraction[1])))
    if "quarter" in lower:
        return is_("Quarter-final")
    if "semi" in lower:
        return is_("Semi-final")
    clubs = re.search(r"\bround of (\d+)", lower)
    if clubs:
        return is_(round_of(int(clubs[1])))
    if re.search(r"play[ -]?offs?\b", lower):
        return is_("Play-offs")
    if re.search(r"\bfinals?\b", lower):
        return is_("Final")
    if number is not None and re.search(r"apertura|clausura|phase|(championship|relegation) round", lower):
        return is_("Regular Season", number)  # A league split into parts.
    nth = re.fullmatch(rf"({_ORDINAL}) round", lower)
    if nth:
        return is_(f"{nth[1]} Round")
    if lower == "knockout round":
        return is_("Knockout Round")
    return is_(None)


def league_phase_cup_round(round_: Round, kickoff: datetime) -> Round:
    """Correct two names that mean something else in a UEFA cup with a league phase.

    "Play-offs" in August are the last qualifying round, and the knockout
    play-offs of February are called "Round of 32".
    """
    if round_.stage == "Play-offs" and kickoff.month in (7, 8):
        return Round("Qualifying", None, round_.leg_number)
    if round_.stage == "Round of 32":
        return Round("Play-offs", None, round_.leg_number)
    return round_


# --- what a competition expects ------------------------------------------------

def table_stage_for_competition(comp: Optional[Competition]) -> str:
    """Fixture stage that feeds the competition's league/group table."""
    if comp is None:
        return "Group Stage"
    if comp.format_engine == "league" or comp.type == "League":
        return "Regular Season"
    if comp.format_engine == "league_phase_knockout":
        return "League Phase"
    return "Group Stage"


def default_stage(comp: Optional[Competition]) -> str:
    """Stage of a new match whose provider does not name one."""
    if comp is not None and comp.format_engine == "cup":
        return "Knockout Round"
    return table_stage_for_competition(comp)
