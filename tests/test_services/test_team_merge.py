"""Duplicate clubs and their doubled matches (#259).

Original failure: "Man City" and "Manchester City" were two rows, so their
Champions League matches were stored twice and the table listed 45 clubs.
Every test here runs on SQLite, and on Postgres when TEST_POSTGRES_URL is set.
"""
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

from backend import cli
from backend.database import (
    ODDS_SOURCE_BOOKMAKER,
    ODDS_SOURCE_MODEL,
    Base,
    EloHistory,
    ExternalTeamMapping,
    Fixture,
    FixtureDependency,
    FixtureOdds,
    Player,
    PlayerContract,
    PlayerMatchStat,
    Team,
    TournamentTeam,
)
from backend.services.ingestion import team_merge_review
from backend.services.ingestion.engine import _merge_aliases
from backend.services.ingestion.fixture_upserter import FixtureUpserter
from backend.services.ingestion.normalizer import TEAM_NAME_ALIASES
from backend.services.ingestion.team_merge import CLUB_ALIASES, merge_club_aliases
from backend.services.ingestion.team_merge_review import load_review, merge_duplicate_teams
from backend.services.ingestion.team_resolver import TeamResolver
from tests import factories

DAY = datetime(2026, 9, 16, 19, 0)


@pytest.fixture(params=["sqlite", "postgres"])
def db(request):
    if request.param == "sqlite":
        yield request.getfixturevalue("db_session")
        return
    engine = request.getfixturevalue("postgres")
    Base.metadata.create_all(engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def ucl(db):
    return factories.tournament(db, factories.cup(db, "UEFA Champions League", format_engine="league_phase_knockout"))


def club(db, name, tournament=None, team_type="Club", **fields):
    row = Team(name=name, team_type=team_type, elo_source="clubelo", **fields)
    db.add(row)
    db.flush()
    db.add(ExternalTeamMapping(team_id=row.id, provider_name="football_data", external_id=f"id of {name}"))
    if tournament:
        factories.membership(db, tournament, row)
    return row


def match(db, tournament, home, away, kickoff=DAY, score=None, **fields):
    home_score, away_score = score or (None, None)
    fields.setdefault("status", "Finished" if score else "Scheduled")
    row = factories.fixture(
        db, tournament, home, away, kickoff=kickoff, home_score=home_score, away_score=away_score, **fields
    )
    if row.status == "Finished" and home_score != away_score:
        row.winner_id = home.id if home_score > away_score else away.id
    return row


def odds(db, fixture, price, source=ODDS_SOURCE_BOOKMAKER, day=DAY):
    row = FixtureOdds(
        fixture_id=fixture.id, recorded_at=day, odds_home=price, odds_draw=3.5, odds_away=4.0, source=source
    )
    db.add(row)
    db.flush()
    return row


@pytest.fixture
def merge(db, tmp_path):
    """Run the command on a review file with these entries."""
    def run(*pairs, corrections=(), execute=True, status="approved", team_type="Club"):
        path = tmp_path / "review.json"
        path.write_text(json.dumps({
            "pairs": [{"keep": k, "merge": m, "team_type": team_type, "status": status} for k, m in pairs],
            "corrections": [
                {"fixture_id": i, "side": side, "wrong": wrong, "right": right, "status": status}
                for i, side, wrong, right in corrections
            ],
        }), encoding="utf-8")
        db.commit()
        return merge_duplicate_teams(db, execute=execute, path=path)
    return run


def snapshot(db):
    db.expire_all()
    return {
        table.name: db.execute(table.select().order_by(*table.primary_key)).fetchall()
        for table in Base.metadata.sorted_tables
    }


def only_match(db) -> Fixture:
    db.expire_all()
    return db.query(Fixture).one()


CITY = ("Manchester City", "Man City")


def city(db, ucl):
    """The two City rows and their doubled match, as production stored them."""
    keep = club(db, "Manchester City", ucl, elo=1500)
    other = club(db, "Man City", ucl, api_id=50, logo_url="https://crests/65.png", country_code="ENG", elo=1950, elo_basis="provider")
    napoli = club(db, "Napoli", ucl)
    return keep, other, napoli


# --- the merge ----------------------------------------------------------------

def test_city_merge_keeps_one_match_with_everything_attached(db, ucl, merge):
    keep, other, napoli = city(db, ucl)
    kept = match(db, ucl, keep, napoli, score=(2, 0), stamp="fd_1")
    copy = match(db, ucl, other, napoli, score=(2, 0), stamp="tsdb_1")
    copy.matchday_number = 1
    odds(db, copy, 1.5)
    player = Player(name="Erling Haaland", position="FW")
    db.add(player)
    db.flush()
    db.add_all([
        PlayerContract(player_id=player.id, team_id=other.id, type="Club"),
        PlayerMatchStat(player_id=player.id, fixture_id=copy.id, goals=2),
        EloHistory(team_id=other.id, elo_rating=1950, recorded_at=DAY),
    ])
    keep_id, kept_id = keep.id, kept.id

    result = merge(CITY)

    assert (result["status"], result["merged"]) == ("success", 1)
    row = only_match(db)
    assert (row.id, row.api_id, row.matchday_number, row.home_team.name) == (kept_id, "fd_1", 1, "Manchester City")
    assert row.winner_id == keep_id
    assert [o.odds_home for o in row.odds_history] == [1.5]
    assert [s.goals for s in row.player_stats] == [2]
    assert db.query(Team).filter_by(name="Man City").count() == 0
    team = db.get(Team, keep_id)
    assert (team.api_id, team.logo_url, team.country_code, team.elo) == (50, "https://crests/65.png", "ENG", 1950)
    assert {m.external_id for m in team.external_mappings} == {"id of Manchester City", "id of Man City"}
    assert len(team.contracts) == len(team.elo_history) == len(team.tournament_teams) == 1


def test_every_table_that_points_to_a_club_or_a_match_is_moved():
    """A new foreign key must be added to the merge, or its rows die with the merged club."""
    pointers = {
        f"{table.name}.{column.name}"
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if any(key.column.table.name in ("teams", "fixtures") for key in column.foreign_keys)
    }
    assert pointers == {
        "tournament_teams.team_id", "player_contracts.team_id", "elo_history.team_id",
        "external_team_mappings.team_id", "fixtures.home_team_id", "fixtures.away_team_id", "fixtures.winner_id",
        "fixture_odds.fixture_id", "player_match_stats.fixture_id",
        "fixture_dependencies.source_fixture_id", "fixture_dependencies.target_fixture_id",
    }


def test_kept_club_keeps_its_own_badge_api_id_and_rating(db, ucl, merge):
    club(db, "Manchester City", ucl, api_id=50, logo_url="own.png", elo=1900)
    club(db, "Man City", ucl, api_id=9, logo_url="other.png", elo=1700)
    merge(CITY)
    team = db.query(Team).one()
    assert (team.api_id, team.logo_url, team.elo) == (50, "own.png", 1900)


@pytest.mark.parametrize("finished_first", [True, False])
def test_finished_and_scheduled_copies_become_one_finished_match(db, ucl, merge, finished_first):
    keep, other, napoli = city(db, ucl)
    first, second = (keep, other) if finished_first else (other, keep)
    match(db, ucl, first, napoli, score=(1, 0))
    match(db, ucl, second, napoli, stamp="fd_1")
    merge(CITY)
    row = only_match(db)
    assert (row.status, row.home_score, row.away_score, row.api_id) == ("Finished", 1, 0, "fd_1")


def test_a_live_score_never_replaces_the_final_one(db, ucl, merge):
    """Rows 12811 and 5949: Qarabag v Dynamo Kyiv, finished 2-0 and still live at 1-0."""
    keep, other, napoli = city(db, ucl)
    match(db, ucl, other, napoli, score=(1, 0), status="Live")
    match(db, ucl, keep, napoli, score=(2, 0))
    assert merge(CITY)["refused"] == []
    row = only_match(db)
    assert (row.status, row.home_score, row.away_score) == ("Finished", 2, 0)


def test_provider_row_then_lowest_id_is_kept(db, ucl, merge):
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli)
    stamped = match(db, ucl, other, napoli, stamp="fd_1").id
    lowest = match(db, ucl, napoli, other).id
    match(db, ucl, napoli, keep)
    merge(CITY)
    assert {row.id for row in db.query(Fixture)} == {stamped, lowest}


def test_a_named_round_replaces_a_provider_that_calls_everything_league_phase(db, ucl, merge):
    """Otherwise a club knocked out in qualifying is listed in the league table."""
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli, stage="3rd Qualifying Round")
    match(db, ucl, other, napoli, score=(1, 0), stage="League Phase")
    merge(CITY)
    row = only_match(db)
    assert (row.status, row.stage) == ("Finished", "3rd Qualifying Round")


def test_repeated_odds_and_computed_prices_are_not_added_twice(db, ucl, merge):
    keep, other, napoli = city(db, ucl)
    kept, copy = match(db, ucl, keep, napoli, stamp="fd_1"), match(db, ucl, other, napoli)
    odds(db, kept, 1.4)
    odds(db, kept, 1.6, ODDS_SOURCE_MODEL)
    odds(db, copy, 1.4)
    odds(db, copy, 1.5, day=DAY - timedelta(days=1))
    odds(db, copy, 2.9, ODDS_SOURCE_MODEL)  # Computed while "Man City" had no rating.
    merge(CITY)
    assert sorted((o.odds_home, o.source) for o in only_match(db).odds_history) == sorted([
        (1.4, ODDS_SOURCE_BOOKMAKER), (1.5, ODDS_SOURCE_BOOKMAKER), (1.6, ODDS_SOURCE_MODEL),
    ])
    assert db.query(FixtureOdds).count() == 3


def test_bracket_links_point_to_the_kept_match(db, ucl, merge):
    keep, other, napoli = city(db, ucl)
    kept, copy = match(db, ucl, keep, napoli, stamp="fd_1"), match(db, ucl, other, napoli)
    final = match(db, ucl, napoli, club(db, "Inter"), kickoff=DAY + timedelta(days=30))
    earlier = match(db, ucl, napoli, club(db, "Ajax"), kickoff=DAY - timedelta(days=30))
    links = [(kept, final, "home"), (copy, final, "home"), (copy, final, "away"), (earlier, copy, "home")]
    db.add_all([
        FixtureDependency(source_fixture_id=a.id, target_fixture_id=b.id, slot=slot, result_type="winner")
        for a, b, slot in links
    ])
    kept_id, final_id, earlier_id = kept.id, final.id, earlier.id
    merge(CITY)
    db.expire_all()
    assert sorted((d.source_fixture_id, d.target_fixture_id, d.slot) for d in db.query(FixtureDependency)) == sorted(
        [(kept_id, final_id, "home"), (kept_id, final_id, "away"), (earlier_id, kept_id, "home")]
    )


def test_both_clubs_duplicated_leaves_one_match(db, ucl, merge):
    keep, other, _ = city(db, ucl)
    paris, psg = club(db, "Paris Saint Germain", ucl), club(db, "PSG", ucl)
    match(db, ucl, keep, paris)
    match(db, ucl, other, psg, score=(1, 1))
    result = merge(CITY, ("Paris Saint Germain", "PSG"))
    row = only_match(db)
    assert result["merged"] == 2
    assert (row.home_team.name, row.away_team.name, row.home_score) == ("Manchester City", "Paris Saint Germain", 1)


def test_two_legs_and_other_days_are_untouched(db, ucl, merge, capsys):
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli)
    match(db, ucl, napoli, other)  # The return leg.
    match(db, ucl, other, napoli, kickoff=DAY + timedelta(days=1))
    match(db, ucl, other, napoli, kickoff=DAY + timedelta(days=60))
    result = merge(CITY)
    assert db.query(Fixture).count() == 4
    assert len(result["suspects"]["nearby"]) == 1
    assert "Same pairing on nearby days, never joined: 1" in capsys.readouterr().out


# --- what is refused ------------------------------------------------------------

def test_different_final_scores_roll_the_pair_back_and_are_printed(db, ucl, merge, capsys):
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli, score=(2, 0))
    match(db, ucl, other, napoli, score=(2, 1))
    match(db, ucl, napoli, other)
    club(db, "Lens", ucl), club(db, "RC Lens", ucl)
    db.commit()

    result = merge(CITY, ("Lens", "RC Lens"))

    assert result["status"] == "error"
    assert result["refused"] == ["Manchester City <- Man City"]
    printed = capsys.readouterr().out
    assert "Finished 2-0" in printed and "Finished 2-1" in printed
    assert {t.name for t in db.query(Team)} == {"Manchester City", "Man City", "Napoli", "Lens"}
    assert db.query(Fixture).count() == 3


def test_different_winners_are_refused(db, ucl, merge):
    """Same score, but the shoot-out winner differs."""
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli, score=(1, 1)).winner_id = keep.id
    match(db, ucl, other, napoli, score=(1, 1)).winner_id = napoli.id
    db.commit()
    before = snapshot(db)
    assert merge(CITY)["refused"]
    assert snapshot(db) == before


@pytest.mark.parametrize("case", ["kept club missing", "name used twice", "other team type", "played each other"])
def test_unclear_pairs_are_refused_without_a_change(db, ucl, merge, case):
    other = club(db, "Man City", ucl, team_type="National" if case == "other team type" else "Club")
    if case != "kept club missing":
        keep = club(db, "Manchester City", ucl)
    if case == "name used twice":
        db.add(Team(name="Man City", country_code="XX", team_type="Club"))
    if case == "played each other":
        match(db, ucl, keep, other)
    db.commit()
    before = snapshot(db)
    assert merge(CITY)["refused"] == ["Manchester City <- Man City"]
    assert snapshot(db) == before


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_only_approved_entries_are_acted_on(db, ucl, merge, status):
    keep, other, napoli = city(db, ucl)
    row = match(db, ucl, keep, napoli)
    match(db, ucl, other, napoli)
    db.commit()
    before = snapshot(db)
    result = merge(CITY, corrections=[(row.id, "home", "Manchester City", "Man City")], status=status)
    assert (result["merged"], result["corrected"], result["refused"]) == (0, 0, [])
    assert snapshot(db) == before


# --- wrong clubs ----------------------------------------------------------------

def vitebsk(db):
    uecl = factories.tournament(db, factories.cup(db, "UEFA Conference League", format_engine="league_phase_knockout"))
    borac, right, wrong = (club(db, name, uecl) for name in ("Borac Banja Luka", "ML Vitebsk", "MKK-Dnepr"))
    match(db, uecl, borac, right, stage="3rd Qualifying Round")
    row = match(db, uecl, borac, wrong, score=(0, 1), stamp="hl_1")
    return row.id, right.id


def test_wrong_club_is_corrected_and_its_result_kept(db, merge, capsys):
    """Row 12814 holds the result that the correct row, 5936, lacks."""
    row_id, right_id = vitebsk(db)
    correction = (row_id, "away", "MKK-Dnepr", "ML Vitebsk")

    assert merge(corrections=[correction])["corrected"] == 1

    row = only_match(db)
    assert (row.away_team.name, row.status, row.home_score, row.away_score) == ("ML Vitebsk", "Finished", 0, 1)
    assert (row.winner_id, row.stage, row.api_id) == (right_id, "3rd Qualifying Round", "hl_1")
    assert db.query(Team).filter_by(name="MKK-Dnepr").count() == 1
    assert "football_data id of MKK-Dnepr" in capsys.readouterr().out

    before = snapshot(db)
    assert merge(corrections=[correction])["nothing to do"] == 1
    assert snapshot(db) == before


def test_correction_is_refused_when_the_row_names_another_club(db, merge):
    """The same id can be another match in a local copy."""
    row_id, _ = vitebsk(db)
    db.commit()
    before = snapshot(db)
    assert merge(corrections=[(row_id, "home", "MKK-Dnepr", "ML Vitebsk")])["refused"]
    assert snapshot(db) == before


# --- the report -------------------------------------------------------------------

def test_report_changes_nothing_and_shows_what_would_happen(db, ucl, merge, capsys):
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli, stamp="fd_1")
    match(db, ucl, other, napoli, score=(1, 0))
    row_id, _ = vitebsk(db)
    db.commit()
    before = snapshot(db)

    result = merge(CITY, corrections=[(row_id, "away", "MKK-Dnepr", "ML Vitebsk")], execute=False)

    assert (result["merged"], result["corrected"]) == (1, 1)
    assert snapshot(db) == before
    printed = capsys.readouterr().out
    assert "api_id 50; provider ids: football_data id of Man City" in printed
    assert "UEFA Champions League 2026/27: 1" in printed
    assert "Report only, nothing was changed" in printed


def test_second_run_changes_nothing(db, ucl, merge):
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli)
    match(db, ucl, other, napoli, score=(1, 0))
    merge(CITY)
    before = snapshot(db)
    result = merge(CITY)
    assert (result["status"], result["merged"], result["nothing to do"]) == ("success", 0, 1)
    assert snapshot(db) == before


def test_suspects_are_found_after_the_approved_pairs_are_applied(db, ucl, merge):
    keep, other, napoli = city(db, ucl)
    naples = club(db, "SSC Napoli", ucl)
    match(db, ucl, keep, napoli, stamp="fd_1")
    match(db, ucl, other, naples, stamp="tsdb_1")
    club(db, "Slavia Prague", ucl)
    match(db, ucl, club(db, "Slavia Praha", ucl), napoli, kickoff=DAY + timedelta(days=9))

    suspects = merge(CITY, execute=False)["suspects"]

    assert [line.split(":")[0] for line in suspects["same_slot"]] == ["Napoli / SSC Napoli"]
    assert suspects["idle"] == ["UEFA Champions League 2026/27: Slavia Prague has no match; compare Slavia Praha"]


def test_hidden_draw_rows_do_not_make_unlike_names_suspects(db, ucl, merge, capsys):
    """Adjacent case: the old draw calendar paired clubs differently, which is #145."""
    _, _, napoli = city(db, ucl)
    match(db, ucl, napoli, club(db, "Ajax", ucl), stamp="fd_1")
    match(db, ucl, napoli, club(db, "Arsenal", ucl))
    assert merge(execute=False)["suspects"]["same_slot"] == []
    assert "1 more pairs differ only on hidden draw rows" in capsys.readouterr().out


# --- they do not come back ---------------------------------------------------------

def test_syncing_a_merged_name_again_creates_nothing(db, ucl, merge):
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli, stamp="fd_1")
    match(db, ucl, other, napoli, stamp="tsdb_1")
    merge(CITY)
    counts = db.query(Team).count(), db.query(Fixture).count(), db.query(TournamentTeam).count()
    for provider, external_id in (("football_data", "id of Man City"), ("a new provider", "77")):
        FixtureUpserter().upsert_fixtures(db, ucl, [{
            "provider_name": provider, "api_id": "tsdb_1", "date_utc": DAY, "stage": "League Phase",
            "home_team_name": "Man City", "home_team_external_id": external_id, "away_team_name": "Napoli",
        }])
    assert (db.query(Team).count(), db.query(Fixture).count(), db.query(TournamentTeam).count()) == counts


def test_alias_merge_joins_matches_too(db, ucl):
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli)
    match(db, ucl, other, napoli, score=(1, 0))
    assert any(line.startswith("Merged 'Man City'") for line in merge_club_aliases(db))
    assert only_match(db).status == "Finished"


def test_seeding_never_removes_a_match(db, ucl, capsys):
    """The aliases ship before anyone has read the report, and every seed applies them."""
    keep, other, napoli = city(db, ucl)
    match(db, ucl, keep, napoli)
    match(db, ucl, other, napoli, score=(1, 0))
    club(db, "Lens", ucl), club(db, "RC Lens", ucl)
    db.commit()
    _merge_aliases(db)
    assert db.query(Fixture).count() == 2
    assert {t.name for t in db.query(Team)} == {"Manchester City", "Man City", "Napoli", "Lens"}
    assert "run `merge-duplicate-teams` to join them" in capsys.readouterr().out


# --- the committed list, no database needed ------------------------------------------

def test_committed_list_matches_the_aliases():
    review = load_review()
    approved = {e["merge"]: e for e in review["pairs"] if e["status"] == "approved"}
    assert len(approved) == 44
    assert {name: TEAM_NAME_ALIASES.get(name) for name in approved} == {n: e["keep"] for n, e in approved.items()}
    assert not {e["keep"] for e in approved.values()} & set(TEAM_NAME_ALIASES)
    national = {name for name, entry in approved.items() if entry["team_type"] == "National"}
    assert len(national) == 4 and not national & set(CLUB_ALIASES)
    assert [(e["keep"], e["merge"]) for e in review["pairs"] if e["status"] == "rejected"] == [("ML Vitebsk", "MKK-Dnepr")]
    assert "MKK-Dnepr" not in TEAM_NAME_ALIASES


def test_highlightly_spellings_resolve(db_session):
    for spelling, stored in (("Lommel SK", "Lommel United"), ("Waasland-Beveren", "SK Beveren")):
        team = club(db_session, stored)
        assert TeamResolver().resolve(db_session, "highlightly", spelling, external_id=stored).id == team.id


def test_unknown_status_is_rejected(tmp_path):
    path = tmp_path / "review.json"
    path.write_text('{"pairs": [{"keep": "A", "merge": "B", "status": "aproved"}], "corrections": []}')
    with pytest.raises(ValueError, match="status must be"):
        load_review(path)


# --- the commands ----------------------------------------------------------------------

@pytest.fixture
def cli_db(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    path = tmp_path / "review.json"
    path.write_text(json.dumps({"corrections": [], "pairs": [
        {"keep": CITY[0], "merge": CITY[1], "team_type": "Club", "status": "approved"}]}))
    monkeypatch.setattr(team_merge_review, "REVIEW_PATH", path)
    return db_session


def test_command_only_reports_without_execute(cli_db):
    club(cli_db, "Manchester City"), club(cli_db, "Man City")
    cli_db.commit()
    assert cli.main(["merge-duplicate-teams"]) == 0
    assert cli_db.query(Team).count() == 2
    assert cli.main(["merge-duplicate-teams", "--execute"]) == 0
    assert cli_db.query(Team).count() == 1


def test_command_fails_when_a_pair_is_refused(cli_db):
    club(cli_db, "Man City")
    cli_db.commit()
    assert cli.main(["merge-duplicate-teams"]) == 0
    assert cli.main(["merge-duplicate-teams", "--execute"]) == 1


def test_recalculate_rebuilds_tables_streaks_and_upcoming_scores(cli_db, monkeypatch):
    built = []
    monkeypatch.setattr(cli, "build_fixtures_feed_cache", built.append)
    league = factories.tournament(cli_db, factories.league(cli_db))
    home, away = club(cli_db, "Arsenal", league), club(cli_db, "Chelsea", league)
    played = match(cli_db, league, home, away, score=(1, 0), stage="Regular Season", watchability_score=12.5)
    ahead = match(cli_db, league, away, home, kickoff=DAY + timedelta(days=60), stage="Regular Season")
    home.win_streak, away.win_streak = 4, 2
    cli_db.commit()
    assert cli.main(["recalculate"]) == 0
    assert cli_db.query(TournamentTeam).filter_by(team_id=home.id).one().points == 3
    assert (home.win_streak, away.win_streak, away.loss_streak) == (1, 0, 1)
    assert played.watchability_score == 12.5 and ahead.watchability_score > 0
    assert built == [cli_db]
