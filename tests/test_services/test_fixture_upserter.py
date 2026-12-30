from datetime import datetime, timedelta, timezone
import pytest
from backend.database import Competition, Tournament, Fixture, FixtureOdds, TournamentTeam, Team
from backend.services.ingestion.fixture_upserter import FixtureUpserter
from tests.factories import FROZEN_NOW, fixture, league, team, tournament


def test_upsert_creates_new_fixture(db_session):
    """Upserting a brand-new fixture payload creates a Fixture and default FixtureOdds."""
    comp = Competition(name="Premier League Test", type="League", format_engine="league")
    db_session.add(comp)
    db_session.flush()

    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.commit()

    upserter = FixtureUpserter()
    now_utc = datetime.now(timezone.utc)

    payload = {
        "api_id": "api_1001",
        "home_team_name": "Arsenal",
        "away_team_name": "Chelsea",
        "date_utc": now_utc,
        "stage": "Regular Season",
        "status": "Scheduled"
    }

    fixture, is_created = upserter.upsert_fixture(db_session, tourney, payload)
    db_session.commit()

    assert is_created is True
    assert fixture.api_id == "api_1001"
    assert fixture.home_team.name == "Arsenal"
    assert fixture.away_team.name == "Chelsea"

    odds = db_session.query(FixtureOdds).filter_by(fixture_id=fixture.id).all()
    assert len(odds) == 1

    tt_list = db_session.query(TournamentTeam).filter_by(tournament_id=tourney.id).all()
    assert len(tt_list) == 2


def test_upsert_updates_existing_fixture(db_session):
    """Upserting an existing fixture updates attributes without creating a duplicate Fixture."""
    comp = Competition(name="La Liga Test", type="League", format_engine="league")
    db_session.add(comp)
    db_session.flush()

    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.commit()

    upserter = FixtureUpserter()
    now_utc = datetime.now(timezone.utc)

    payload = {
        "api_id": "api_2001",
        "home_team_name": "Real Madrid",
        "away_team_name": "Barcelona",
        "date_utc": now_utc,
        "stage": "Regular Season",
        "status": "Scheduled"
    }

    f1, is_created1 = upserter.upsert_fixture(db_session, tourney, payload)
    db_session.commit()
    assert is_created1 is True

    updated_payload = {
        "api_id": "api_2001",
        "home_team_name": "Real Madrid",
        "away_team_name": "Barcelona",
        "date_utc": now_utc,
        "stage": "Regular Season",
        "status": "Finished",
        "home_score": 3,
        "away_score": 1
    }

    f2, is_created2 = upserter.upsert_fixture(db_session, tourney, updated_payload)
    db_session.commit()

    assert is_created2 is False
    assert f1.id == f2.id
    assert f2.status == "Finished"
    assert f2.home_score == 3
    assert f2.away_score == 1
    assert f2.winner_id == f2.home_team_id


def test_odds_date_deduplication(db_session):
    """Re-running fixture upserts on the same day skips duplicate FixtureOdds creation."""
    comp = Competition(name="Serie A Test", type="League", format_engine="league")
    db_session.add(comp)
    db_session.flush()

    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.commit()

    upserter = FixtureUpserter()
    now_utc = datetime.now(timezone.utc)

    payload = {
        "api_id": "api_3001",
        "home_team_name": "Juventus",
        "away_team_name": "Inter Milan",
        "date_utc": now_utc,
        "stage": "Regular Season",
        "status": "Scheduled"
    }

    fixture, _ = upserter.upsert_fixture(db_session, tourney, payload)
    db_session.commit()

    upserter.upsert_fixture(db_session, tourney, payload)
    db_session.commit()

    odds_entries = db_session.query(FixtureOdds).filter_by(fixture_id=fixture.id).all()
    assert len(odds_entries) == 1


def test_upsert_stamps_unique_pairing_without_changing_teams(db_session):
    """A unique home/away row is stamped even when the kickoff is outside the ±12h window."""
    comp = Competition(name="UCL Overlay Match", type="Cup", format_engine="league_phase_knockout")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.flush()

    home = Team(name="Liverpool", team_type="Club")
    away = Team(name="Atlético Madrid", team_type="Club")
    db_session.add_all([home, away])
    db_session.flush()

    original = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=datetime(2026, 9, 17, 18, 45, tzinfo=timezone.utc),
        stage="League Phase",
        status="Scheduled",
        watchability_score=88.0,
    )
    db_session.add(original)
    db_session.commit()

    upserter = FixtureUpserter()
    fixture, created = upserter.upsert_fixture(
        db_session,
        tourney,
        {
            "api_id": "fd_9002",
            "home_team": home,
            "away_team": away,
            "date_utc": datetime(2026, 9, 9, 19, 0, tzinfo=timezone.utc),
            "stage": "League Phase",
            "matchday_number": 1,
            "status": "Scheduled",
        },
        competition=comp,
    )
    db_session.commit()

    assert created is False
    assert fixture.id == original.id
    assert fixture.api_id == "fd_9002"
    assert fixture.home_team_id == home.id
    assert fixture.away_team_id == away.id
    stored = fixture.date_utc
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == datetime(2026, 9, 9, 19, 0, tzinfo=timezone.utc)
    assert fixture.watchability_score == 88.0
    assert fixture.matchday_number == 1
    assert db_session.query(Fixture).filter_by(tournament_id=tourney.id).count() == 1


def test_upsert_does_not_change_home_or_away_on_existing_row(db_session):
    comp = Competition(name="UCL Overlay Teams Locked", type="Cup", format_engine="league_phase_knockout")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.flush()

    home = Team(name="Liverpool", team_type="Club")
    away = Team(name="Atlético Madrid", team_type="Club")
    other = Team(name="Real Madrid", team_type="Club")
    db_session.add_all([home, away, other])
    db_session.flush()

    original = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=datetime(2026, 9, 9, 19, 0, tzinfo=timezone.utc),
        stage="League Phase",
        status="Scheduled",
        api_id="fd_9002",
        home_score=2,
        away_score=1,
        watchability_score=91.0,
    )
    db_session.add(original)
    db_session.flush()
    odds = FixtureOdds(
        fixture_id=original.id,
        recorded_at=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
        odds_home=1.9,
        odds_draw=3.5,
        odds_away=4.0,
    )
    db_session.add(odds)
    db_session.commit()

    upserter = FixtureUpserter()
    fixture, created = upserter.upsert_fixture(
        db_session,
        tourney,
        {
            "api_id": "fd_9002",
            "home_team": other,
            "away_team": home,
            "date_utc": datetime(2026, 9, 9, 19, 0, tzinfo=timezone.utc),
            "stage": "League Phase",
            "matchday_number": 1,
            "status": "Scheduled",
        },
        competition=comp,
    )
    db_session.commit()

    assert created is False
    assert fixture.home_team_id == home.id
    assert fixture.away_team_id == away.id
    assert fixture.home_score == 2
    assert fixture.away_score == 1
    assert fixture.watchability_score == 91.0
    kept_odds = db_session.query(FixtureOdds).filter_by(id=odds.id).one()
    assert (kept_odds.odds_home, kept_odds.odds_draw, kept_odds.odds_away) == (1.9, 3.5, 4.0)


def test_unique_pairing_updates_when_kickoff_and_stage_drift(db_session):
    """A single home/away row is updated even when kickoff moved by days and stage differs."""
    comp = Competition(name="UEL Unique Pairing", type="Cup", format_engine="league_phase_knockout")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.flush()

    home = Team(name="Roma", team_type="Club")
    away = Team(name="Sporting CP", team_type="Club")
    db_session.add_all([home, away])
    db_session.flush()

    original = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=datetime(2026, 8, 1, 19, 0, tzinfo=timezone.utc),
        stage="Qualifying",
        status="Scheduled",
    )
    db_session.add(original)
    db_session.commit()

    fixture, created = FixtureUpserter().upsert_fixture(
        db_session,
        tourney,
        {
            "api_id": "fd_88001",
            "home_team": home,
            "away_team": away,
            "date_utc": datetime(2026, 9, 24, 19, 0, tzinfo=timezone.utc),
            "stage": "League Phase",
            "status": "Scheduled",
        },
        competition=comp,
    )
    db_session.commit()

    assert created is False
    assert fixture.id == original.id
    assert fixture.api_id == "fd_88001"
    assert fixture.stage == "League Phase"
    stored = fixture.date_utc
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == datetime(2026, 9, 24, 19, 0, tzinfo=timezone.utc)
    assert db_session.query(Fixture).filter_by(tournament_id=tourney.id).count() == 1


def test_knockout_rematch_inserts_beside_the_league_phase_row(db_session):
    """#216: a knockout leg in the league-phase orientation is a new match.

    UCL 2025/26 had seven such pairings, e.g. Real Madrid v Manchester City on
    matchday 6 and again in the Round of 16. The single league-phase row must
    keep its stage, kickoff, stamp and score.
    """
    comp = Competition(name="UCL Knockout Rematch", type="Cup", format_engine="league_phase_knockout")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.flush()

    home = Team(name="Real Madrid", team_type="Club")
    away = Team(name="Manchester City", team_type="Club")
    db_session.add_all([home, away])
    db_session.flush()

    league_kickoff = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
    league_row = Fixture(
        tournament_id=tourney.id,
        home_team_id=home.id,
        away_team_id=away.id,
        date_utc=league_kickoff,
        stage="League Phase",
        matchday_number=6,
        status="Finished",
        home_score=1,
        away_score=2,
        api_id="fd_100",
    )
    db_session.add(league_row)
    db_session.commit()

    knockout_payload = {
        "api_id": "fd_200",
        "home_team": home,
        "away_team": away,
        "date_utc": datetime(2027, 3, 10, 20, 0, tzinfo=timezone.utc),
        "stage": "Round of 16",
        "matchday_number": None,
        "status": "Scheduled",
    }
    knockout, created = FixtureUpserter().upsert_fixture(
        db_session, tourney, knockout_payload, competition=comp
    )
    db_session.commit()

    assert created is True
    assert knockout.id != league_row.id
    assert knockout.stage == "Round of 16"
    assert knockout.api_id == "fd_200"

    db_session.refresh(league_row)
    assert league_row.stage == "League Phase"
    assert league_row.api_id == "fd_100"
    assert league_row.matchday_number == 6
    assert (league_row.status, league_row.home_score, league_row.away_score) == ("Finished", 1, 2)
    stored = league_row.date_utc
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == league_kickoff

    # The next overlay run finds the knockout row by its own stamp and adds nothing.
    again, created_again = FixtureUpserter().upsert_fixture(
        db_session, tourney, knockout_payload, competition=comp
    )
    db_session.commit()
    assert created_again is False
    assert again.id == knockout.id
    rows = db_session.query(Fixture).filter_by(tournament_id=tourney.id).all()
    assert sorted(row.stage for row in rows) == ["League Phase", "Round of 16"]


def test_multiple_legs_outside_window_insert_a_second_row(db_session):
    """Two existing legs of the same pairing stay distinct; a far kickoff inserts."""
    comp = Competition(name="UEL Two Legs", type="Cup", format_engine="league_phase_knockout")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.flush()

    home = Team(name="Ajax", team_type="Club")
    away = Team(name="Benfica", team_type="Club")
    db_session.add_all([home, away])
    db_session.flush()
    db_session.add_all([
        Fixture(
            tournament_id=tourney.id,
            home_team_id=home.id,
            away_team_id=away.id,
            date_utc=datetime(2026, 9, 17, 19, 0, tzinfo=timezone.utc),
            stage="League Phase",
            status="Scheduled",
            api_id="fd_1",
        ),
        Fixture(
            tournament_id=tourney.id,
            home_team_id=home.id,
            away_team_id=away.id,
            date_utc=datetime(2026, 10, 1, 19, 0, tzinfo=timezone.utc),
            stage="League Phase",
            status="Scheduled",
            api_id="fd_2",
        ),
    ])
    db_session.commit()

    _, created = FixtureUpserter().upsert_fixture(
        db_session,
        tourney,
        {
            "api_id": "fd_3",
            "home_team": home,
            "away_team": away,
            "date_utc": datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc),
            "stage": "League Phase",
            "status": "Scheduled",
        },
        competition=comp,
    )
    db_session.commit()

    assert created is True
    assert db_session.query(Fixture).filter_by(tournament_id=tourney.id).count() == 3


@pytest.mark.parametrize("stamp", ["fd_1", "fa_1", "hl_1"])
def test_unique_pairing_updates_when_same_provider_id_changes(db_session, stamp):
    comp = Competition(name="Repeated Pairing", type="Cup")
    tourney = Tournament(competition=comp, season_name="2026/27", status="Active")
    home = Team(name="Home", team_type="Club")
    away = Team(name="Away", team_type="Club")
    db_session.add_all([tourney, home, away])
    db_session.flush()
    original = Fixture(
        tournament_id=tourney.id, home_team_id=home.id, away_team_id=away.id,
        api_id=stamp, date_utc=datetime(2026, 9, 25, 19, tzinfo=timezone.utc),
        stage="League Phase", status="Scheduled",
    )
    db_session.add(original)
    db_session.commit()

    incoming = stamp.replace("_1", "_2")
    new_kickoff = datetime(2026, 9, 25, 20, tzinfo=timezone.utc)
    fixture, created = FixtureUpserter().upsert_fixture(db_session, tourney, {
        "api_id": incoming,
        "home_team": home, "away_team": away,
        "date_utc": new_kickoff,
        "stage": "League Phase", "status": "Scheduled",
    }, competition=comp)

    db_session.refresh(original)
    assert created is False
    assert fixture.id == original.id
    assert original.api_id == incoming
    stored = original.date_utc
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == new_kickoff
    assert db_session.query(Fixture).filter_by(tournament_id=tourney.id).count() == 1


def test_unique_pairing_can_match_another_provider_stamp(db_session):
    comp = Competition(name="Cross-provider Pairing", type="Cup")
    tourney = Tournament(competition=comp, season_name="2026/27", status="Active")
    home = Team(name="Home", team_type="Club")
    away = Team(name="Away", team_type="Club")
    db_session.add_all([tourney, home, away])
    db_session.flush()
    original = Fixture(
        tournament_id=tourney.id, home_team_id=home.id, away_team_id=away.id,
        api_id="fa_1", date_utc=datetime(2026, 9, 25, 19, tzinfo=timezone.utc),
        stage="League Phase", status="Scheduled",
    )
    db_session.add(original)
    db_session.commit()

    fixture, created = FixtureUpserter().upsert_fixture(db_session, tourney, {
        "api_id": "hl_2", "home_team": home, "away_team": away,
        "date_utc": datetime(2026, 9, 25, 20, tzinfo=timezone.utc),
        "stage": "League Phase", "status": "Scheduled",
    }, competition=comp)

    db_session.refresh(original)
    assert created is False
    assert fixture.id == original.id
    assert original.api_id == "fa_1"  # Matched; Football-API outranks Highlightly.


@pytest.mark.parametrize("stamp", ["fa_2", "hl_2"])
def test_overlay_stamp_matches_across_stages_within_window(db_session, stamp):
    comp = Competition(name="Cross-stage Pairing", type="Cup")
    tourney = Tournament(competition=comp, season_name="2026/27", status="Active")
    home = Team(name="Home", team_type="Club")
    away = Team(name="Away", team_type="Club")
    db_session.add_all([tourney, home, away])
    db_session.flush()
    near = Fixture(
        tournament_id=tourney.id, home_team_id=home.id, away_team_id=away.id,
        date_utc=datetime(2026, 9, 25, 19, tzinfo=timezone.utc),
        stage="Qualifying", status="Scheduled",
    )
    far = Fixture(
        tournament_id=tourney.id, home_team_id=home.id, away_team_id=away.id,
        date_utc=datetime(2026, 10, 25, 19, tzinfo=timezone.utc),
        stage="Qualifying", status="Scheduled",
    )
    db_session.add_all([near, far])
    db_session.commit()

    fixture = FixtureUpserter()._find_existing_fixture(
        db_session, tourney, stamp, home, away,
        datetime(2026, 9, 25, 20, tzinfo=timezone.utc), "League Phase",
    )
    assert fixture.id == near.id


def _stamped_rows(db, name, legs):
    """One tournament with a row per (home, away, stamp, kickoff, stage); home and away are 0 or 1."""
    tourney = tournament(db, league(db, name=name))
    clubs = [team(db, f"{name} A"), team(db, f"{name} B")]
    rows = [
        fixture(db, tourney, clubs[home], clubs[away], stamp=stamp, kickoff=when, stage=stage)
        for home, away, stamp, when, stage in legs
    ]
    db.commit()
    return tourney, clubs, rows


def _payload(clubs, home, away, api_id, when, stage):
    return {
        "api_id": api_id, "home_team": clubs[home], "away_team": clubs[away],
        "date_utc": when, "stage": stage, "status": "Scheduled",
    }


def test_lower_priority_provider_updates_the_row_but_not_its_stamp(db_session):
    tourney, clubs, (row,) = _stamped_rows(
        db_session, "Kept Stamp", [(0, 1, "fd_575331", FROZEN_NOW, "League Phase")]
    )
    moved = FROZEN_NOW + timedelta(hours=2)
    for api_id in ("tsdb_7", "hl_7", "fa_7", "of_7"):
        result = FixtureUpserter().upsert_fixtures(
            db_session, tourney, [_payload(clubs, 0, 1, api_id, moved, "League Phase")]
        )
        assert (result.created, result.updated) == (0, 1)
        assert row.api_id == "fd_575331"
    assert row.date_utc.replace(tzinfo=timezone.utc) == moved

    FixtureUpserter().upsert_fixtures(
        db_session, tourney, [_payload(clubs, 0, 1, "fd_600000", moved, "League Phase")]
    )
    assert row.api_id == "fd_600000"  # The provider re-issued its own id.


def test_two_legged_tie_and_rematch_match_again_when_the_stamp_is_refused(db_session):
    legs = [
        (0, 1, "fa_1", FROZEN_NOW, "League Phase"),
        (0, 1, "fa_2", FROZEN_NOW + timedelta(days=60), "Quarter-final"),
        (1, 0, "fa_3", FROZEN_NOW + timedelta(days=67), "Quarter-final"),
    ]
    tourney, clubs, rows = _stamped_rows(db_session, "Refused Legs", legs)
    payloads = [
        _payload(clubs, home, away, f"hl_{n}", when, stage)
        for n, (home, away, _, when, stage) in enumerate(legs)
    ]
    for _ in range(2):
        result = FixtureUpserter().upsert_fixtures(db_session, tourney, payloads)
        assert (result.created, result.updated) == (0, 3)
        assert [row.api_id for row in rows] == ["fa_1", "fa_2", "fa_3"]
        assert [row.stage for row in rows] == ["League Phase", "Quarter-final", "Quarter-final"]


def test_mislabelled_knockout_rematch_does_not_take_the_refused_league_row(db_session):
    """Highlightly labels every Europa League match "League Phase". The league row keeps
    its fa_ stamp, so only the kickoff tells that a February match is not that row."""
    knockout_day = FROZEN_NOW + timedelta(days=120)
    tourney, clubs, (league_row, knockout) = _stamped_rows(db_session, "Mislabelled Rematch", [
        (0, 1, "fa_1", FROZEN_NOW, "League Phase"),
        (0, 1, "fa_2", knockout_day, "Round of 16"),
    ])
    for api_id, when, expected in (("hl_1", FROZEN_NOW, league_row), ("hl_2", knockout_day, knockout)):
        found, created = FixtureUpserter().upsert_fixture(
            db_session, tourney, _payload(clubs, 0, 1, api_id, when, "League Phase")
        )
        assert (found.id, created) == (expected.id, False)
    assert league_row.date_utc.replace(tzinfo=timezone.utc) == FROZEN_NOW


@pytest.mark.parametrize("moved_leg", [0, 1])
def test_moved_meeting_still_matches_when_stamps_are_refused(db_session, moved_leg):
    """Scottish clubs host each other twice in one stage. The meeting that did not move
    is ruled out first, so the moved one is not inserted again, whichever is listed first."""
    second = FROZEN_NOW + timedelta(days=120)
    tourney, clubs, rows = _stamped_rows(db_session, "Refused Rematch", [
        (0, 1, "fa_1", FROZEN_NOW, "Regular Season"),
        (0, 1, "fa_2", second, "Regular Season"),
    ])
    kickoffs = [FROZEN_NOW, second]
    kickoffs[moved_leg] += timedelta(days=3)
    payloads = [_payload(clubs, 0, 1, f"hl_{n}", when, "Regular Season") for n, when in enumerate(kickoffs)]
    result = FixtureUpserter().upsert_fixtures(
        db_session, tourney, payloads + payloads  # A match listed twice stays one match.
    )
    assert (result.created, result.updated) == (0, 4)
    assert [row.api_id for row in rows] == ["fa_1", "fa_2"]
    assert [row.date_utc.replace(tzinfo=timezone.utc) for row in rows] == kickoffs
