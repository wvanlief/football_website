"""Competition stages in order of importance, and the stored spellings that mean each one."""
import logging
import re
from datetime import datetime
from functools import lru_cache
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)

LEAGUE = "league"
GROUP = "group"
KNOCKOUT = "knockout"
UNKNOWN = "unknown"


class Stage(NamedTuple):
    name: str
    score: float  # Narrative component, 0-100
    kind: str


QUALIFYING = Stage("Qualifying", 50.0, KNOCKOUT)
EARLY_ROUND = Stage("Early Round", 50.0, KNOCKOUT)  # Before the last 64
ROUND_OF_64 = Stage("Round of 64", 55.0, KNOCKOUT)
QUALIFYING_PLAY_OFF = Stage("Qualifying Play-off", 58.0, KNOCKOUT)
# Cups number their rounds from different sizes: a "3rd Round" is the last 64 of
# the FA Cup and the last 32 of the EFL Cup, so the number says nothing of depth.
NUMBERED_ROUND = Stage("Numbered Round", 60.0, KNOCKOUT)
# Leagues are scored on their table instead. On a cup tie this is the label
# providers write when they do not know the round, so it scores as neutral.
REGULAR_SEASON = Stage("Regular Season", 60.0, LEAGUE)
GROUP_STAGE = Stage("Group Stage", 60.0, GROUP)
LEAGUE_PHASE = Stage("League Phase", 60.0, LEAGUE)
THIRD_PLACE = Stage("3rd Place", 65.0, KNOCKOUT)
ROUND_OF_32 = Stage("Round of 32", 68.0, KNOCKOUT)
ROUND_OF_16 = Stage("Round of 16", 75.0, KNOCKOUT)
QUARTER_FINAL = Stage("Quarter-final", 88.0, KNOCKOUT)
SEMI_FINAL = Stage("Semi-final", 95.0, KNOCKOUT)
FINAL = Stage("Final", 100.0, KNOCKOUT)

# Least to most important.
STAGES = (
    QUALIFYING,
    EARLY_ROUND,
    ROUND_OF_64,
    QUALIFYING_PLAY_OFF,
    NUMBERED_ROUND,
    REGULAR_SEASON,
    GROUP_STAGE,
    LEAGUE_PHASE,
    THIRD_PLACE,
    ROUND_OF_32,
    ROUND_OF_16,
    QUARTER_FINAL,
    SEMI_FINAL,
    FINAL,
)

UNKNOWN_STAGE = Stage("Unknown", 60.0, UNKNOWN)

LATE_STAGES = frozenset({THIRD_PLACE, QUARTER_FINAL, SEMI_FINAL, FINAL})

# Matched against the whole spelling, lower-cased, with "-" and "_" read as spaces.
_SPELLINGS = tuple((re.compile(pattern), stage) for pattern, stage in (
    (r"(\d(st|nd|rd|th) )?qualifying( round)?( \d+)?", QUALIFYING),
    (r"\d(st|nd|rd|th) round qualifying", QUALIFYING),
    (r"qualification( round)?( \d+)?", QUALIFYING),
    (r"(extra )?preliminary round", QUALIFYING),
    (r"1/(64|128|256) finals?|(round of|last) (128|256|512)", EARLY_ROUND),
    (r"1/32 finals?|(round of|last) 64", ROUND_OF_64),
    (r"play ?offs?( round)?( \d+)?", QUALIFYING_PLAY_OFF),
    (r"\d(st|nd|rd|th) round|round \d", NUMBERED_ROUND),
    (r"knockout round", NUMBERED_ROUND),  # A cup match whose provider does not name the round.
    (r"regular season( \d+)?", REGULAR_SEASON),
    (r"group stage( \d+)?", GROUP_STAGE),
    (r"league [a-d]( (group )?\d+)?", GROUP_STAGE),  # Nations League divisions
    (r"league( stage| phase)?( \d+)?", LEAGUE_PHASE),
    (r"(3rd|third) place( final| play ?off)?", THIRD_PLACE),
    (r"1/16 finals?|(round of|last) 32", ROUND_OF_32),
    (r"knockout( round| phase)? play ?offs?", ROUND_OF_32),
    (r"1/8 finals?|(round of|last) 16", ROUND_OF_16),
    (r"quarter ?finals?", QUARTER_FINAL),
    (r"semi ?finals?", SEMI_FINAL),
    (r"finals?", FINAL),
))


@lru_cache(maxsize=None)
def _match_spelling(stored: Optional[str]) -> Stage:
    """Cached, so an unknown spelling is logged once per process, not once per fixture."""
    key = " ".join(re.sub(r"[-_]", " ", stored or "").lower().split())
    for pattern, stage in _SPELLINGS:
        if pattern.fullmatch(key):
            return stage
    logger.warning("Unknown competition stage %r: scored as neutral. Add it to backend/stages.py.", stored)
    return UNKNOWN_STAGE


def canonical_stage(stored: Optional[str], kickoff: Optional[datetime] = None) -> Stage:
    """The canonical stage for a stored spelling, or UNKNOWN_STAGE."""
    stage = _match_spelling(stored)
    # "Play-offs" names two UEFA rounds: the last qualifying round in August and
    # the knockout play-off in February, which API-Football calls "Round of 32".
    if stage is QUALIFYING_PLAY_OFF and kickoff and kickoff.month < 7:
        return ROUND_OF_32
    return stage
