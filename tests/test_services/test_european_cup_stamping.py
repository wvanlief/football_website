"""#165: overlay stamps official UCL pairings onto the existing draw row.

The 2026-09-17 production pass left unstamped draw rows beside stamped copies
of the same pairing (Shakhtar Donetsk vs Sporting CP: 12074 and 12193), and
left Barcelona vs Aston Villa and Villarreal vs Paris Saint Germain with no
stamped row on the same team ids. Football-Data.org seeding before
2026-09-11 resolved teams by short name, so it created duplicate clubs
("Shakhtar", "Barça", "PSG") and mapped the Football-Data ids onto them. The
overlay resolved through those mappings, missed the draw row's home/away ids
and inserted. Alias merging ran only after the upsert: it folded "Shakhtar"
into "Shakhtar Donetsk", which left two rows with the same team ids, and it
had no alias for "Barça" or "PSG", which left a stamped row on another club.
"PSG" still has no alias, and today's resolver turns "Paris Saint-Germain FC"
into a new club because its lookup key keeps the hyphen.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from backend.crud.mapping import link_team_external_id
from backend.database import Competition, Fixture, Team, Tournament
from backend.services.ingestion.engine import IngestionEngine
from backend.services.providers.football_data import FootballDataProvider
from backend.services.queries import get_calendar_fixtures

FD_HTTP = "backend.services.providers.football_data.fetch_json_with_retry"


def _ucl(db):
    comp = Competition(
        name="UEFA Champions League",
        type="Cup",
        format_engine="league_phase_knockout",
        api_league_id=2,
    )
    db.add(comp)
    db.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db.add(tourney)
    db.flush()
    return comp, tourney


def _club(db, name, elo=1800):
    row = Team(name=name, team_type="Club", elo=elo)
    db.add(row)
    db.flush()
    return row


def _draw_row(db, tourney, home, away, kickoff, stage="League Phase"):
    row = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=kickoff,
        stage=stage,
        status="Scheduled",
    )
    db.add(row)
    db.flush()
    return row


def _fd_team(ext_id, name, short_name):
    return {"id": ext_id, "name": name, "shortName": short_name}


def _fd_match(match_id, utc_date, home, away, stage="LEAGUE_STAGE"):
    return {
        "id": match_id,
        "utcDate": utc_date,
        "status": "TIMED",
        "matchday": 4,
        "stage": stage,
        "homeTeam": home,
        "awayTeam": away,
    }


def _fd_http(matches):
    def _fetch(url, *args, **kwargs):
        if "/matches" in url:
            return {"matches": list(matches)}
        return {}
    return _fetch


def _engine():
    return IngestionEngine(fd_provider=FootballDataProvider(api_key="fd-test-key"))


def _pairing(db, tourney, home_id, away_id):
    return (
        db.query(Fixture)
        .filter(
            Fixture.tournament_id == tourney.id,
            Fixture.home_team_id == home_id,
            Fixture.away_team_id == away_id,
        )
        .order_by(Fixture.id)
        .all()
    )


# Football-Data.org ids for the clubs, and the short name its early seeding
# used as the duplicate club's name. Barcelona's match id is made up.
ALIAS_DUPLICATE_CASES = [
    pytest.param(
        ("Shakhtar Donetsk", "Shakhtar", _fd_team(1887, "FC Shakhtar Donetsk", "Shakhtar")),
        ("Sporting CP", _fd_team(498, "Sporting Clube de Portugal", "Sporting CP")),
        575377,
        datetime(2026, 11, 3, 17, 45),
        id="shakhtar_vs_sporting",
    ),
    pytest.param(
        ("Barcelona", "Barça", _fd_team(81, "FC Barcelona", "Barça")),
        ("Aston Villa", _fd_team(58, "Aston Villa FC", "Aston Villa")),
        900077,
        datetime(2026, 11, 3, 20, 0),
        id="barcelona_vs_aston_villa",
    ),
]


@pytest.mark.parametrize("home_spec,away_spec,match_id,kickoff", ALIAS_DUPLICATE_CASES)
@patch(FD_HTTP)
def test_overlay_stamps_draw_row_when_provider_id_maps_to_alias_duplicate(
    mock_http, db_session, home_spec, away_spec, match_id, kickoff
):
    """Regression: the overlay inserted beside the draw row, then alias merging made them twins."""
    home_name, duplicate_name, fd_home = home_spec
    away_name, fd_away = away_spec
    comp, tourney = _ucl(db_session)
    home = _club(db_session, home_name)
    away = _club(db_session, away_name)
    duplicate = _club(db_session, duplicate_name, elo=1500)
    link_team_external_id(
        db_session, team_id=duplicate.id, provider_name="football_data", external_id=fd_home["id"]
    )
    draw = _draw_row(db_session, tourney, home, away, kickoff)
    db_session.commit()

    mock_http.side_effect = _fd_http([
        _fd_match(match_id, kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"), fd_home, fd_away),
    ])
    result = _engine().overlay_from_football_data(db_session, tourney, comp, 2026)
    db_session.commit()

    rows = _pairing(db_session, tourney, home.id, away.id)
    assert [row.id for row in rows] == [draw.id]
    assert rows[0].api_id == f"fd_{match_id}"
    assert (result.created, result.updated) == (0, 1)
    assert db_session.query(Fixture).filter_by(tournament_id=tourney.id).count() == 1


@patch(FD_HTTP)
def test_seed_path_already_merges_alias_duplicates_before_matching(mock_http, db_session):
    """Adjacent: seed-one runs through seed_competition, which merges aliases first."""
    _, tourney = _ucl(db_session)
    shakhtar = _club(db_session, "Shakhtar Donetsk")
    sporting = _club(db_session, "Sporting CP")
    duplicate = _club(db_session, "Shakhtar", elo=1500)
    link_team_external_id(
        db_session, team_id=duplicate.id, provider_name="football_data", external_id="1887"
    )
    draw = _draw_row(db_session, tourney, shakhtar, sporting, datetime(2026, 11, 3, 17, 45))
    db_session.commit()

    mock_http.side_effect = _fd_http([
        _fd_match(
            575377,
            "2026-11-03T17:45:00Z",
            _fd_team(1887, "FC Shakhtar Donetsk", "Shakhtar"),
            _fd_team(498, "Sporting Clube de Portugal", "Sporting CP"),
        ),
    ])
    _engine().seed_competition(
        db_session,
        competition_name="UEFA Champions League",
        competition_type="Cup",
        format_engine="league_phase_knockout",
        api_league_id=2,
    )

    rows = _pairing(db_session, tourney, shakhtar.id, sporting.id)
    assert [(row.id, row.api_id) for row in rows] == [(draw.id, "fd_575377")]


@patch(FD_HTTP)
def test_overlay_still_inserts_a_knockout_rematch_beside_the_stamped_draw_row(mock_http, db_session):
    """Adjacent (#216): merging first does not turn a knockout rematch into the league-phase row."""
    comp, tourney = _ucl(db_session)
    shakhtar = _club(db_session, "Shakhtar Donetsk")
    sporting = _club(db_session, "Sporting CP")
    duplicate = _club(db_session, "Shakhtar", elo=1500)
    link_team_external_id(
        db_session, team_id=duplicate.id, provider_name="football_data", external_id="1887"
    )
    draw = _draw_row(db_session, tourney, shakhtar, sporting, datetime(2026, 11, 3, 17, 45))
    db_session.commit()

    fd_home = _fd_team(1887, "FC Shakhtar Donetsk", "Shakhtar")
    fd_away = _fd_team(498, "Sporting Clube de Portugal", "Sporting CP")
    mock_http.side_effect = _fd_http([
        _fd_match(575377, "2026-11-03T17:45:00Z", fd_home, fd_away),
        _fd_match(900016, "2027-03-09T20:00:00Z", fd_home, fd_away, stage="LAST_16"),
    ])
    _engine().overlay_from_football_data(db_session, tourney, comp, 2026)
    db_session.commit()

    rows = _pairing(db_session, tourney, shakhtar.id, sporting.id)
    assert [(row.id, row.api_id, row.stage) for row in rows] == [
        (draw.id, "fd_575377", "League Phase"),
        (rows[1].id, "fd_900016", "Round of 16"),
    ]
    assert rows[1].id != draw.id


@patch(FD_HTTP)
def test_seed_stamps_draw_row_when_provider_spells_paris_saint_germain_with_a_hyphen(
    mock_http, db_session
):
    """Regression: "Paris Saint-Germain FC" became a new club, so the overlay inserted beside the draw row."""
    _, tourney = _ucl(db_session)
    villarreal = _club(db_session, "Villarreal")
    psg = _club(db_session, "Paris Saint Germain", elo=1967)
    _club(db_session, "Paris FC", elo=1629)
    draw = _draw_row(db_session, tourney, villarreal, psg, datetime(2026, 11, 3, 20, 0))
    db_session.commit()

    mock_http.side_effect = _fd_http([
        _fd_match(
            900082,
            "2026-11-03T20:00:00Z",
            _fd_team(94, "Villarreal CF", "Villarreal"),
            _fd_team(524, "Paris Saint-Germain FC", "PSG"),
        ),
    ])
    _engine().seed_competition(
        db_session,
        competition_name="UEFA Champions League",
        competition_type="Cup",
        format_engine="league_phase_knockout",
        api_league_id=2,
    )

    rows = db_session.query(Fixture).filter_by(tournament_id=tourney.id).all()
    assert [(row.id, row.api_id) for row in rows] == [(draw.id, "fd_900082")]
    assert rows[0].away_team_id == psg.id
    assert db_session.query(Team).filter(Team.name == "Paris Saint-Germain FC").count() == 0


def test_hyphen_folding_keeps_paris_fc_apart_from_paris_saint_germain(db_session):
    """Adjacent: Paris FC still resolves to itself, and PSG's short name alone creates no match."""
    psg = _club(db_session, "Paris Saint Germain", elo=1967)
    paris_fc = _club(db_session, "Paris FC", elo=1629)
    db_session.commit()

    provider = FootballDataProvider(api_key="fd-test-key")
    resolved_psg = provider.resolve_team(db_session, _fd_team(524, "Paris Saint-Germain FC", "PSG"))
    resolved_paris_fc = provider.resolve_team(db_session, _fd_team(1045, "Paris FC", "Paris FC"))

    assert resolved_psg.id == psg.id
    assert resolved_paris_fc.id == paris_fc.id


def test_calendar_hides_scheduled_unstamped_rows_once_tournament_is_stamped(db_session):
    """Regression: the calendar listed draw leftovers that the feed and fixture lists already hide."""
    _, stamped_cup = _ucl(db_session)
    other_comp = Competition(name="Unstamped Cup", type="Cup", format_engine="cup")
    db_session.add(other_comp)
    db_session.flush()
    unstamped_cup = Tournament(competition_id=other_comp.id, season_name="2026/27", status="Active")
    db_session.add(unstamped_cup)
    db_session.flush()

    a, b, c, d = (_club(db_session, name) for name in ("Cal A", "Cal B", "Cal C", "Cal D"))
    kickoff = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(days=3)
    stamped = _draw_row(db_session, stamped_cup, a, b, kickoff)
    stamped.api_id = "fd_1"
    leftover = _draw_row(db_session, stamped_cup, c, d, kickoff)
    finished = _draw_row(db_session, stamped_cup, b, c, kickoff - timedelta(days=6))
    finished.status = "Finished"
    finished.home_score, finished.away_score = 1, 0
    unstamped_only = _draw_row(db_session, unstamped_cup, a, d, kickoff)
    db_session.commit()

    start = (kickoff - timedelta(days=10)).strftime("%Y-%m-%d")
    end = (kickoff + timedelta(days=10)).strftime("%Y-%m-%d")

    stamped_ids = {
        row["id"]
        for row in get_calendar_fixtures(
            db_session, "UTC", tournament_id=stamped_cup.id, start_date_str=start, end_date_str=end
        )
    }
    assert stamped_ids == {stamped.id, finished.id}
    assert leftover.id not in stamped_ids

    other_ids = {
        row["id"]
        for row in get_calendar_fixtures(
            db_session, "UTC", tournament_id=unstamped_cup.id, start_date_str=start, end_date_str=end
        )
    }
    assert other_ids == {unstamped_only.id}
