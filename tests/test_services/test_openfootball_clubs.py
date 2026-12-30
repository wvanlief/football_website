"""The openfootball fallback stored a season a second time under its own club names.

``openfootball_clubs.json`` maps every club name of the real 2026/27 files (2026
for Brazil) to the stored club with the same home and away dates.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.database import Fixture, Team
from backend.services.ingestion.engine import IngestionEngine
from backend.services.ingestion.normalizer import TEAM_NAME_ALIASES
from backend.services.ingestion.preflight import IngestionAborted
from backend.services.providers import openfootball
from tests.factories import fixture, league, tournament

CLUBS = json.loads((Path(__file__).parents[1] / "data" / "openfootball_clubs.json").read_text(encoding="utf-8"))
FIRST_DAY = datetime(2026, 8, 15, 15, tzinfo=timezone.utc)


def calendar(clubs):
    """Six rounds: (day, home, away). Each club has its own series of opponents and roles."""
    count = len(clubs)
    return [
        (FIRST_DAY + timedelta(days=7 * (gap - 1)), clubs[i], clubs[(i + gap) % count])
        for gap in range(1, 7) for i in range(count)
    ]


def store(db, name, matches):
    row = tournament(db, league(db, name))
    clubs = {club: Team(name=club, team_type="Club") for match in matches for club in match[1:]}
    db.add_all(clubs.values())
    db.flush()
    for number, (day, home, away) in enumerate(matches):
        fixture(db, row, clubs[home], clubs[away], kickoff=day, stage="Regular Season", stamp=f"15500{number}")
    db.commit()
    return row


class _Down:
    last_request_skipped = False

    def fetch_fixtures(self, *args):
        return []


def seed(db, monkeypatch, name, matches):
    """Seed ``name`` from an openfootball file while every other provider is down."""
    file = {"matches": [
        {"round": "Matchday 1", "date": f"{day:%Y-%m-%d}", "time": "15:00", "team1": home, "team2": away}
        for day, home, away in matches
    ]}
    monkeypatch.setattr(openfootball, "fetch_json_with_retry", lambda *args, **kwargs: file)
    down = _Down()
    engine = IngestionEngine(
        fd_provider=down, football_api_provider=down, highlightly_provider=down, tsdb_provider=down
    )
    return engine.seed_competition(db, name, season="2026/27")


def names(db):
    return {name for name, in db.query(Team.name)}


def spelled(matches, spelling):
    return [(day, spelling.get(home, home), spelling.get(away, away)) for day, home, away in matches]


# --- known spellings ------------------------------------------------------------

@pytest.mark.parametrize("name", CLUBS)
def test_the_openfootball_file_of_a_stored_season_adds_nothing(db_session, monkeypatch, name):
    file_name = {stored: given for given, stored in CLUBS[name].items()}
    stored = calendar(list(file_name))
    store(db_session, name, stored)

    result = seed(db_session, monkeypatch, name, spelled(stored, file_name))

    assert names(db_session) == set(file_name)
    assert (result.created, result.updated) == (0, len(stored))
    assert db_session.query(Fixture).count() == len(stored)


@pytest.mark.parametrize("name", CLUBS)
def test_the_file_finds_last_seasons_clubs_in_a_new_season(db_session, monkeypatch, name):
    """No match is stored yet, so only the name can tell."""
    for club in CLUBS[name].values():
        db_session.add(Team(name=club, team_type="Club"))
    db_session.commit()

    seed(db_session, monkeypatch, name, calendar(list(CLUBS[name])))

    assert names(db_session) == set(CLUBS[name].values())


def test_an_alias_never_points_at_another_alias():
    """``normalize`` looks a name up once."""
    assert not set(TEAM_NAME_ALIASES.values()) & set(TEAM_NAME_ALIASES)


# --- new and unknown clubs --------------------------------------------------------

STORED = [f"Club {letter}" for letter in "ABCDEFGHIJKLMNOPQR"]


def test_a_new_club_that_completes_the_league_is_created(db_session, monkeypatch):
    matches = calendar(STORED[:-1] + ["Promoted Town"])
    store(db_session, "Bundesliga", [match for match in matches if "Promoted Town" not in match])

    result = seed(db_session, monkeypatch, "Bundesliga", matches)

    assert names(db_session) == {*STORED[:-1], "Promoted Town"}
    assert result.created == 12


def test_a_promoted_club_in_the_place_of_a_relegated_one_is_created(db_session, monkeypatch):
    """The stored season still has last year's club, on other dates than the promoted one."""
    store(db_session, "Bundesliga", calendar(STORED))
    file_clubs = ["Promoted Town", *STORED[:-1]]

    seed(db_session, monkeypatch, "Bundesliga", [
        (day + timedelta(days=60), home, away) if "Promoted Town" in (home, away) else (day, home, away)
        for day, home, away in calendar(file_clubs)
    ])

    assert names(db_session) == {*STORED, "Promoted Town"}


def test_barcelona_sc_does_not_become_barcelona(db_session, monkeypatch):
    spanish = calendar(list(CLUBS["La Liga"].values()))
    store(db_session, "La Liga", spanish)
    ecuadorian = calendar(["Barcelona SC", "Emelec", "El Nacional", "Aucas", "Orense", "Macará", "Delfín", "Cuenca"])
    store(db_session, "Copa Libertadores", ecuadorian)

    seed(db_session, monkeypatch, "La Liga", spelled(spanish, {"Barcelona": "FC Barcelona"}))

    assert {"Barcelona", "Barcelona SC"} <= names(db_session)
    clubs = {row.name: row.id for row in db_session.query(Team)}
    assert db_session.query(Fixture).filter_by(home_team_id=clubs["Barcelona"]).count() == 6
    assert db_session.query(Fixture).filter_by(home_team_id=clubs["Barcelona SC"]).count() == 6


def assert_refused(db, monkeypatch, name, matches, capsys):
    clubs, count = names(db), db.query(Fixture).count()
    with pytest.raises(IngestionAborted) as refusal:
        seed(db, monkeypatch, name, matches)
    db.rollback()
    assert (names(db), db.query(Fixture).count()) == (clubs, count)
    assert str(refusal.value) in capsys.readouterr().out
    return str(refusal.value)


def test_one_unknown_spelling_of_a_stored_club_stops_the_seed(db_session, monkeypatch, capsys):
    stored = calendar(STORED)
    store(db_session, "Bundesliga", stored)

    message = assert_refused(
        db_session, monkeypatch, "Bundesliga", spelled(stored, {"Club C": "Sportverein Dritter"}), capsys
    )

    assert "'Sportverein Dritter' plays the matches of 'Club C'" in message


def test_many_unknown_clubs_stop_the_seed(db_session, monkeypatch, capsys):
    """Without a recognised opponent the calendars cannot be compared, so the number decides."""
    stored = calendar(STORED)
    store(db_session, "Bundesliga", stored)

    message = assert_refused(
        db_session, monkeypatch, "Bundesliga", spelled(stored, {club: f"Verein {club[-1]}" for club in STORED}), capsys
    )

    assert "18 clubs" in message


def test_a_league_stored_in_part_still_receives_its_other_clubs(db_session, monkeypatch):
    """Many new clubs, but every stored one is recognised, so nothing is stored twice."""
    matches = calendar(STORED)
    first_eight = set(STORED[:8])
    store(db_session, "Bundesliga", [match for match in matches if set(match[1:]) <= first_eight])

    seed(db_session, monkeypatch, "Bundesliga", matches)

    assert names(db_session) == set(STORED)
    assert db_session.query(Fixture).count() == len(matches)
