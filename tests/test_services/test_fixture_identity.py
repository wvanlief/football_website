"""Table-driven season-overlay identity. Matching never deletes or moves teams."""
from datetime import timedelta

import pytest

from backend.database import Fixture
from backend.services.ingestion.fixture_identity import (
    find_existing_fixture,
    is_stamped,
    stamp_fixture,
    unstamped_clause,
)
from tests.factories import FROZEN_NOW, cup, fixture, team, tournament


def _row(db, tourney, home, away, *, stamp=None, kickoff=None, stage="League Phase"):
    return fixture(
        db, tourney, home, away, stamp=stamp, kickoff=kickoff or FROZEN_NOW, stage=stage
    )


@pytest.mark.parametrize(
    "case",
    [
        "provider_id",
        "unique_pairing",
        "stage",
        "kickoff_window",
        "same_provider_other_leg",
        "cross_provider_single_row",
        "same_stage_single_row",
        "other_stage_single_row",
        "other_stage_unstamped_row",
        "other_stage_reversed_pairing",
        "other_stage_same_kickoff",
        "elimination_row_relabelled",
        "none",
    ],
)
def test_find_existing_fixture_table(db_session, case):
    comp = cup(db_session, name=f"Identity {case}")
    tourney = tournament(db_session, comp)
    home = team(db_session, f"Home {case}")
    away = team(db_session, f"Away {case}")
    other_home = team(db_session, f"Other home {case}")
    other_away = team(db_session, f"Other away {case}")
    near = FROZEN_NOW
    far = FROZEN_NOW + timedelta(days=20)

    expected_id = None
    expected_stamp = None
    incoming_api = "fd_9"
    incoming_home, incoming_away = home, away
    incoming_when = near
    incoming_stage = "League Phase"

    if case == "provider_id":
        target = _row(db_session, tourney, home, away, stamp="fd_9", kickoff=far)
        _row(db_session, tourney, other_home, other_away, stamp="fd_1", kickoff=near)
        incoming_home, incoming_away = other_home, other_away
        expected_id = target.id
    elif case == "unique_pairing":
        target = _row(db_session, tourney, home, away, stamp="tsdb_1", kickoff=far)
        incoming_api = "fd_9"
        incoming_when = near
        expected_id = target.id
    elif case == "stage":
        target = _row(db_session, tourney, home, away, kickoff=near, stage="League Phase")
        _row(db_session, tourney, home, away, kickoff=near + timedelta(hours=1), stage="Quarter-final")
        incoming_stage = "League Phase"
        expected_id = target.id
    elif case == "kickoff_window":
        target = _row(db_session, tourney, home, away, kickoff=near, stage="League Phase")
        _row(db_session, tourney, home, away, kickoff=far, stage="League Phase")
        incoming_when = near + timedelta(hours=2)
        expected_id = target.id
    elif case == "same_provider_other_leg":
        _row(db_session, tourney, home, away, stamp="fd_1", kickoff=far, stage="League Phase")
        target = _row(db_session, tourney, home, away, stamp=None, kickoff=near, stage="League Phase")
        incoming_api = "fd_2"
        incoming_when = near + timedelta(hours=1)
        expected_id = target.id
    elif case == "cross_provider_single_row":
        target = _row(db_session, tourney, home, away, stamp="fd_1", kickoff=far)
        incoming_api = "of_9"
        expected_id = target.id
        expected_stamp = "fd_1"  # Matched, but openfootball ranks below Football-Data.org.
    elif case == "same_stage_single_row":
        # Same pairing, same stage: the provider re-issued the match weeks later.
        target = _row(db_session, tourney, home, away, stamp="fd_1", kickoff=near)
        incoming_api = "fd_9"
        incoming_when = far
        expected_id = target.id
    elif case == "other_stage_single_row":
        # #216: a knockout rematch of a league-phase pairing is a new match.
        _row(db_session, tourney, home, away, stamp="fd_1", kickoff=near)
        incoming_api = "fd_9"
        incoming_when = far
        incoming_stage = "Round of 16"
    elif case == "other_stage_unstamped_row":
        _row(db_session, tourney, home, away, stamp=None, kickoff=near)
        incoming_api = "fd_9"
        incoming_when = far
        incoming_stage = "Round of 16"
    elif case == "other_stage_reversed_pairing":
        _row(db_session, tourney, home, away, stamp="fd_1", kickoff=near)
        incoming_api = "fd_9"
        incoming_home, incoming_away = away, home
        incoming_when = far
        incoming_stage = "Round of 16"
    elif case == "other_stage_same_kickoff":
        # Providers label one match differently; the kickoff still identifies it.
        target = _row(
            db_session, tourney, home, away, stamp="fa_1", kickoff=near, stage="Regular Season"
        )
        incoming_api = "hl_9"
        incoming_when = near + timedelta(hours=1)
        expected_id = target.id
        expected_stamp = "fa_1"
    elif case == "elimination_row_relabelled":
        # No rematch follows a qualifying meeting, so a lone row there is the
        # same match with a drifted stage label and placeholder kickoff.
        target = _row(db_session, tourney, home, away, kickoff=near, stage="Qualifying")
        incoming_when = far
        expected_id = target.id
    else:
        _row(db_session, tourney, other_home, other_away, stamp="fd_1")
        incoming_api = "fd_missing"

    db_session.commit()
    before = db_session.query(Fixture).filter(Fixture.tournament_id == tourney.id).count()
    found = find_existing_fixture(
        db_session,
        tourney,
        incoming_api,
        incoming_home,
        incoming_away,
        incoming_when,
        incoming_stage,
    )
    after = db_session.query(Fixture).filter(Fixture.tournament_id == tourney.id).count()
    assert after == before
    if expected_id is None:
        assert found is None
    else:
        assert found.id == expected_id
        home_id, away_id = found.home_team_id, found.away_team_id
        stamp_fixture(found, incoming_api)
        assert found.api_id == (expected_stamp or incoming_api)
        assert found.home_team_id == home_id
        assert found.away_team_id == away_id


# Written out by hand, best first, so a change to the declared order fails here.
PROVIDER_ORDER = ["fd_1", "of_1", "fa_1", "hl_1", "tsdb_1", "1377864"]


@pytest.mark.parametrize("incoming", PROVIDER_ORDER)
@pytest.mark.parametrize("current", PROVIDER_ORDER)
def test_stamp_overwrite_follows_provider_order(current, incoming):
    wins = PROVIDER_ORDER.index(incoming) <= PROVIDER_ORDER.index(current)
    new_id = f"{incoming}999"  # The same provider may replace its own id.
    row = Fixture(api_id=current)
    stamp_fixture(row, new_id)
    assert row.api_id == (new_id if wins else current)


@pytest.mark.parametrize("blank", [None, "", "  "])
@pytest.mark.parametrize("incoming", PROVIDER_ORDER)
def test_any_provider_stamps_a_blank_row_and_no_blank_removes_a_stamp(blank, incoming):
    row = Fixture(api_id=blank)
    stamp_fixture(row, incoming)
    assert row.api_id == incoming
    stamp_fixture(row, blank)
    assert row.api_id == incoming


def test_stamp_fixture_reports_a_refused_stamp():
    assert stamp_fixture(Fixture(api_id="fd_1"), "hl_1") is False
    assert stamp_fixture(Fixture(api_id="hl_1"), "fd_1") is True


def test_stamped_means_the_same_in_python_and_sql(db_session):
    tourney = tournament(db_session, cup(db_session, name="Stamped twice defined"))
    home, away = team(db_session, "Defined home"), team(db_session, "Defined away")
    expected = {None: False, "": False, "  ": False, "\t": True, "fd_1": True, "1377864": True}
    rows = {_row(db_session, tourney, home, away, stamp=value).id: value for value in expected}
    unstamped = {
        fixture_id for (fixture_id,) in db_session.query(Fixture.id).filter(
            Fixture.tournament_id == tourney.id, unstamped_clause()
        )
    }
    for fixture_id, value in rows.items():
        assert is_stamped(value) is expected[value], repr(value)
        assert (fixture_id not in unstamped) is expected[value], repr(value)
