"""The canonical stage list and the stored spellings it covers (issue #252)."""
from datetime import datetime

import pytest

from backend import stages
from backend.services import format_adapters, seeder
from backend.services.ingestion.normalized_match import _NAMED_STAGES, is_stage, read_round
from backend.services.providers import football_data
from backend.stages import STAGES, UNKNOWN_STAGE, canonical_stage

# Every distinct value of fixtures.stage in the local replica of 13 August 2026.
REPLICA_STAGES = {
    "Regular Season": stages.REGULAR_SEASON,
    "1st Qualifying Round": stages.QUALIFYING,
    "2nd Qualifying Round": stages.QUALIFYING,
    "3rd Qualifying Round": stages.QUALIFYING,
    "Qualification Round 1": stages.QUALIFYING,
    "Qualification Round 2": stages.QUALIFYING,
    "Qualification Round 3": stages.QUALIFYING,
    "Play-offs": stages.QUALIFYING_PLAY_OFF,
    "1/256-finals": stages.EARLY_ROUND,
    "1/128-finals": stages.EARLY_ROUND,
    "Round of 128": stages.EARLY_ROUND,
    "Round of 64": stages.ROUND_OF_64,
    "Round of 32": stages.ROUND_OF_32,
    "Round of 16": stages.ROUND_OF_16,
    "Group Stage": stages.GROUP_STAGE,
    **{f"Group Stage - {n}": stages.GROUP_STAGE for n in range(1, 7)},
    **{f"League Stage - {n}": stages.LEAGUE_PHASE for n in range(1, 9)},
    "Quarter-finals": stages.QUARTER_FINAL,
    "Semi-finals": stages.SEMI_FINAL,
    "Semi-final": stages.SEMI_FINAL,
    "Final": stages.FINAL,
    "3rd Place Final": stages.THIRD_PLACE,
}

# Rows stored before every provider translated its rounds can still hold these.
PASSED_THROUGH = {
    "THIRD_PLACE": stages.THIRD_PLACE,
    "LAST_32": stages.ROUND_OF_32,
    "LAST_64": stages.ROUND_OF_64,
    "PRELIMINARY_ROUND": stages.QUALIFYING,
    "QUALIFICATION": stages.QUALIFYING,
    "QUALIFICATION_ROUND_1": stages.QUALIFYING,
    "PLAYOFF_ROUND_1": stages.QUALIFYING_PLAY_OFF,
    "ROUND_3": stages.NUMBERED_ROUND,
    "3rd Round": stages.NUMBERED_ROUND,
    "1st Round Qualifying": stages.QUALIFYING,
    "Regular Season - 12": stages.REGULAR_SEASON,
    "League A - 1": stages.GROUP_STAGE,
    "Knockout Play-off": stages.ROUND_OF_32,
    "Finals": stages.FINAL,
    "3rd Place": stages.THIRD_PLACE,
}


@pytest.mark.parametrize("stored, expected", {**REPLICA_STAGES, **PASSED_THROUGH}.items())
def test_stored_spelling_maps_to_its_stage(stored, expected):
    assert canonical_stage(stored) is expected


def test_every_stage_the_code_writes_is_known():
    written = {
        *football_data.STAGE_MAP.values(),
        *format_adapters.STAGE_MAPPING.values(),
        *seeder._WC_STAGE_MAPPING.values(),
        *_NAMED_STAGES,
        *(m["stage"] for m in seeder.get_fallback_matches() if m.get("stage")),
        *(read_round(r).stage for r in ("League Stage - 1", "1st Qualifying Round", "Group A", "Final")),
    }

    assert {s for s in written if canonical_stage(s) is UNKNOWN_STAGE} == set()


@pytest.mark.parametrize("label, expected", [
    ("Knockout Round", stages.NUMBERED_ROUND),  # The provider does not name the round.
    ("3rd Round", stages.NUMBERED_ROUND),
    ("2nd Qualifying Round", stages.QUALIFYING),
    ("Round of 512", stages.EARLY_ROUND),
    ("Round of 256", stages.EARLY_ROUND),
    ("Round of 128", stages.EARLY_ROUND),
    ("Round of 64", stages.ROUND_OF_64),
    ("Round of 32", stages.ROUND_OF_32),
    ("Round of 16", stages.ROUND_OF_16),
])
def test_every_label_a_provider_may_report_has_a_score(label, expected):
    assert is_stage(label)
    assert canonical_stage(label) is expected


def test_stages_are_listed_from_least_to_most_important():
    scores = [stage.score for stage in STAGES]

    assert scores == sorted(scores)
    assert UNKNOWN_STAGE not in STAGES


@pytest.mark.parametrize("kickoff, expected", [
    (datetime(2025, 8, 19, 19), stages.QUALIFYING_PLAY_OFF),
    (datetime(2027, 2, 17, 20), stages.ROUND_OF_32),
])
def test_play_offs_depend_on_the_season_half(kickoff, expected):
    """August play-offs lead into the league phase; February ones into the Round of 16."""
    assert canonical_stage("Play-offs", kickoff) is expected


@pytest.mark.parametrize("stored", ["", None, "Round of 24", "Grand Finale"])
def test_unlisted_spelling_is_unknown(stored):
    assert canonical_stage(stored) is UNKNOWN_STAGE
