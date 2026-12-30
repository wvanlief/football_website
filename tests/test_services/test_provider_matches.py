"""What each provider's raw payload becomes in the database (#188).

Raw payloads go in at the HTTP call and stored rows come out, so the tests cover
the provider, the engine and the upserter together. ``provider_samples.json``
holds trimmed payloads of the live openfootball and TheSportsDB APIs. The other
payloads follow the providers' documentation.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.database import Competition, ExternalCompetitionMapping, ExternalTeamMapping, Fixture, Team, Tournament
from backend.services import updater
from backend.services.ingestion.engine import IngestionEngine
from backend.services.knockout import _two_legged_tie_winner

SAMPLES = json.loads(Path("tests/data/provider_samples.json").read_text(encoding="utf-8"))
AUTUMN = datetime(2026, 9, 24, 19, tzinfo=timezone.utc)
ENVELOPES = {
    "football_data": "matches", "openfootball": "matches", "football_api": "response",
    "highlightly": "data", "thesportsdb": "events",
}


@pytest.fixture
def serve(monkeypatch):
    """Let one provider's API answer with raw matches. The others have none. Returns the calls made."""
    for key in ("FOOTBALL_DATA_ORG_KEY", "FOOTBALLAPI_API_KEY", "HIGHLIGHTLY_API_KEY"):
        monkeypatch.setenv(key, "test")
    calls = []

    def answer(provider, raw):
        for module, envelope in ENVELOPES.items():
            body = {envelope: raw if module == provider else []}
            if module == "thesportsdb":
                body["countries"] = [{"idLeague": "4481", "strLeague": "UEFA Europa League", "strSport": "Soccer"}]
            monkeypatch.setattr(
                f"backend.services.providers.{module}.fetch_json_with_retry",
                lambda *a, module=module, body=body, **k: calls.append(module) or body,
            )
        return calls

    return answer


@pytest.fixture
def season(db_session, serve):
    """Seed a season from one provider's raw matches. Returns the stored rows by stamp."""
    def seed(provider, raw, name, engine="cup", season="2026/27", league_id=999):
        serve(provider, raw)
        IngestionEngine().seed_competition(
            db_session, name, "League" if engine == "league" else "Cup", engine,
            season=season, api_season=int(season[:4]), api_league_id=league_id,
        )
        return {row.api_id: row for row in db_session.query(Fixture)}

    return seed


@pytest.fixture
def day(db_session, serve):
    """Run the date overlay on one provider's raw matches, as the daily update does."""
    def sync(provider, raw):
        calls = serve(provider, raw)
        calls.clear()
        updater.sync_non_fd_date_overlay(db_session, ["2026-09-24"])
        return calls

    return sync


def _clubs(n):
    return f"Hosts {n} FC", f"Guests {n} FC"


def fd(n, when=AUTUMN, **fields):
    home, away = _clubs(n)
    return {
        "id": n, "utcDate": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "TIMED",
        "homeTeam": {"id": 10 * n, "name": home}, "awayTeam": {"id": 10 * n + 1, "name": away}, **fields,
    }


def fa(n, when=AUTUMN, status="NS", round_="Final", goals=(None, None), league=999, **fields):
    home, away = _clubs(n)
    return {
        "fixture": {"id": n, "date": when.isoformat(), "status": {"short": status}},
        "league": {"id": league, "round": round_},
        "teams": {"home": {"id": 10 * n, "name": home}, "away": {"id": 10 * n + 1, "name": away}},
        "goals": {"home": goals[0], "away": goals[1]}, **fields,
    }


def hl(n, league, when=AUTUMN, state="Not started", score=None, **fields):
    home, away = _clubs(n)
    return {
        "id": n, "date": when.isoformat(), "league": {"name": league}, "homeTeam": {"id": 10 * n, "name": home},
        "awayTeam": {"id": 10 * n + 1, "name": away},
        "state": {"description": state, "score": {"current": score}}, **fields,
    }


def ts(n, round_, when=AUTUMN, status="Not Started", score=(None, None), **fields):
    home, away = _clubs(n)
    return {
        "idEvent": str(n), "idLeague": "4481", "strTimestamp": when.strftime("%Y-%m-%dT%H:%M:%S"),
        "strHomeTeam": home, "strAwayTeam": away, "idHomeTeam": str(10 * n), "idAwayTeam": str(10 * n + 1),
        "intRound": str(round_), "strStatus": status, "intHomeScore": score[0], "intAwayScore": score[1], **fields,
    }


def _utc(row):
    return row.date_utc.replace(tzinfo=timezone.utc)


def _stages(rows):
    return [(row.stage, row.matchday_number) for row in rows.values()]


# --- statuses -----------------------------------------------------------------

@pytest.mark.parametrize("provider,build,statuses", [
    ("football_data", lambda n, status: fd(n, status=status, score={"fullTime": {"home": 1, "away": 0}}), {
        # Every status of the v4 documentation.
        "SCHEDULED": "Scheduled", "TIMED": "Scheduled", "IN_PLAY": "Live", "PAUSED": "Live", "EXTRA_TIME": "Live",
        "PENALTY_SHOOTOUT": "Live", "FINISHED": "Finished", "AWARDED": "Finished", "SUSPENDED": "Suspended",
        "POSTPONED": "Postponed", "CANCELLED": "Cancelled",
    }),
    ("football_api", lambda n, status: fa(n, status=status, goals=(1, 0)), {
        # Every short status of the v3 documentation.
        "TBD": "Scheduled", "NS": "Scheduled", "1H": "Live", "HT": "Live", "2H": "Live", "ET": "Live", "BT": "Live",
        "P": "Live", "SUSP": "Suspended", "INT": "Live", "FT": "Finished", "AET": "Finished", "PEN": "Finished",
        "PST": "Postponed", "CANC": "Cancelled", "ABD": "Suspended", "AWD": "Finished", "WO": "Finished",
        "LIVE": "Live",
    }),
    ("highlightly", lambda n, status: hl(n, "FA Cup", state=status, score="1 - 0"), {
        "Not started": "Scheduled", "First half": "Live", "Half time": "Live", "Second half": "Live",
        "Extra time": "Live", "Penalties": "Live", "Finished": "Finished", "Finished after extra time": "Finished",
        "Finished after penalties": "Finished", "Awarded": "Finished", "Postponed": "Postponed",
        "Suspended": "Suspended", "Abandoned": "Suspended", "Cancelled": "Cancelled",
    }),
    ("thesportsdb", lambda n, status: ts(n, 1, status=status, score=("1", "0"), idLeague="4482"), {
        "NS": "Scheduled", "1H": "Live", "FT": "Finished", "AET": "Finished", "PEN": "Finished",
        "Postponed": "Postponed", "PST": "Postponed", "CANC": "Cancelled", "ABD": "Suspended", "AWD": "Finished",
    }),
], ids=["football_data", "football_api", "highlightly", "thesportsdb"])
def test_every_documented_status_is_stored(season, capsys, provider, build, statuses):
    name = "Premier League" if provider == "football_data" else "FA Cup"
    rows = season(provider, [build(n, status) for n, status in enumerate(statuses, start=1)], name)
    assert dict(zip(statuses, (row.status for row in rows.values()))) == statuses
    assert "unknown status" not in capsys.readouterr().out


def test_an_awarded_match_settles_with_a_score_only(season):
    rows = season("football_data", [
        fd(1, status="AWARDED", score={"fullTime": {"home": 3, "away": 0}}),
        fd(2, status="AWARDED", score={"fullTime": {"home": None, "away": None}}),
    ], "Premier League", "league")
    assert (rows["fd_1"].status, rows["fd_1"].winner_id) == ("Finished", rows["fd_1"].home_team_id)
    assert (rows["fd_2"].status, rows["fd_2"].winner_id) == ("Scheduled", None)


# --- stages -------------------------------------------------------------------

@pytest.mark.parametrize("provider,name,engine,build,rounds", [
    ("football_data", "UEFA Champions League", "league_phase_knockout",
     lambda n, stage: fd(n, stage=stage, matchday=3), {
         "LEAGUE_STAGE": ("League Phase", 3), "GROUP_STAGE": ("Group Stage", 3), "PLAYOFFS": ("Play-offs", None),
         "PLAYOFF_ROUND_1": ("Qualifying", None), "QUALIFICATION_ROUND_2": ("2nd Qualifying Round", None),
         "LAST_64": ("Round of 64", None), "LAST_32": ("Round of 32", None), "LAST_16": ("Round of 16", None),
         "QUARTER_FINALS": ("Quarter-final", None), "SEMI_FINALS": ("Semi-final", None),
         "THIRD_PLACE": ("3rd Place", None), "FINAL": ("Final", None),
     }),
    ("football_api", "UEFA Europa League", "league_phase_knockout", lambda n, round_: fa(n, round_=round_, league=3), {
        "1st Qualifying Round": ("1st Qualifying Round", None), "League Stage - 7": ("League Phase", 7),
        "Round of 32": ("Play-offs", None), "Knockout Round Play-offs": ("Play-offs", None),
        "Round of 16": ("Round of 16", None), "Quarter-finals": ("Quarter-final", None),
        "Semi-finals": ("Semi-final", None), "Final": ("Final", None),
    }),
    ("football_api", "FA Cup", "cup", lambda n, round_: fa(n, round_=round_), {
        "3rd Round": ("3rd Round", None), "Round of 64": ("Round of 64", None), "1/8-finals": ("Round of 16", None),
        "8th Finals": ("Round of 16", None), "3rd Place Final": ("3rd Place", None), "Semi-finals": ("Semi-final", None),
    }),
    ("football_api", "UEFA Nations League", "group_knockout", lambda n, round_: fa(n, round_=round_), {
        "League A - 2": ("Group Stage", 2), "Group Stage - 4": ("Group Stage", 4), "Quarter-finals": ("Quarter-final", None),
    }),
    ("highlightly", "UEFA Europa League", "league_phase_knockout",
     lambda n, round_: hl(n, "UEFA Europa League", round=round_), {
         "Qualification Round 2": ("2nd Qualifying Round", None), "League Stage - 3": ("League Phase", 3),
         "Round of 16": ("Round of 16", None), "Final": ("Final", None),
     }),
    ("highlightly", "Belgian Pro League", "league", lambda n, round_: hl(n, "Jupiler Pro League", round=round_), {
        "Regular Season - 16": ("Regular Season", 16), "Championship Round - 2": ("Regular Season", 2),
    }),
    ("thesportsdb", "UEFA Europa League", "league_phase_knockout", ts, {
        "400": ("Qualifying", None), "8": ("League Phase", 8), "32": ("Play-offs", None), "16": ("Round of 16", None),
        "125": ("Quarter-final", None), "150": ("Semi-final", None), "200": ("Final", None),
    }),
    ("thesportsdb", "Copa Libertadores", "group_knockout", lambda n, round_: ts(n, round_, idLeague="4501"), {
        "6": ("Group Stage", 6), "16": ("Round of 16", None), "125": ("Quarter-final", None),
    }),
    ("thesportsdb", "Scottish Premiership", "league", lambda n, round_: ts(n, round_, idLeague="4330"), {
        "16": ("Regular Season", 16), "38": ("Regular Season", 38),
    }),
], ids=lambda value: value if isinstance(value, str) else "")
def test_rounds_become_a_stage_and_a_matchday(season, capsys, provider, name, engine, build, rounds):
    years = "2026" if name == "Copa Libertadores" else "2026/27"
    league_id = 3 if name == "UEFA Europa League" else 999
    rows = season(provider, [build(n, round_) for n, round_ in enumerate(rounds, start=1)], name, engine, years, league_id)
    assert dict(zip(rounds, _stages(rows))) == rounds
    assert "unknown" not in capsys.readouterr().out


def test_play_offs_in_august_are_the_last_qualifying_round(season):
    august = datetime(2026, 8, 20, 19, tzinfo=timezone.utc)
    rows = season("football_api", [
        fa(1, august, round_="Play-offs", league=3), fa(2, datetime(2027, 2, 18, 20, tzinfo=timezone.utc),
                                                       round_="Play-offs", league=3),
    ], "UEFA Europa League", "league_phase_knockout", league_id=3)
    assert _stages(rows) == [("Qualifying", None), ("Play-offs", None)]


def test_a_round_the_provider_does_not_name_is_a_knockout_match_in_a_cup(season):
    """Highlightly's season dump often has no round. "Regular Season" gave the cup a table."""
    assert _stages(season("highlightly", [hl(1, "FA Cup")], "FA Cup")) == [("Knockout Round", None)]


# --- scores -------------------------------------------------------------------

@pytest.mark.parametrize("provider,name,raw", [
    ("football_data", "UEFA Champions League", fd(1, status="FINISHED", stage="FINAL", score={
        "duration": "PENALTY_SHOOTOUT", "fullTime": {"home": 5, "away": 6}, "halfTime": {"home": 0, "away": 0},
        "regularTime": {"home": 0, "away": 1}, "extraTime": {"home": 1, "away": 0}, "penalties": {"home": 4, "away": 5},
    })),
    ("football_api", "FA Cup", fa(1, status="PEN", goals=(1, 1), score={
        "fulltime": {"home": 1, "away": 1}, "extratime": {"home": 0, "away": 0}, "penalty": {"home": 4, "away": 5},
    })),
    ("highlightly", "FA Cup", {**hl(1, "FA Cup"), "state": {
        "description": "Finished after penalties", "score": {"current": "1 - 1", "penalties": "4 - 5"},
    }}),
], ids=["football_data", "football_api", "highlightly"])
def test_the_shootout_decides_the_match_but_not_the_streak(season, provider, name, raw):
    (row,) = season(provider, [raw], name).values()
    assert (row.status, row.home_score, row.away_score) == ("Finished", 1, 1)
    assert (row.home_penalty_score, row.away_penalty_score, row.has_penalties) == (4, 5, True)
    assert row.winner_id == row.away_team_id
    assert (row.home_team.draw_streak, row.away_team.draw_streak, row.away_team.win_streak) == (1, 1, 0)


def test_a_shootout_without_its_score_stays_a_draw(season):
    """TheSportsDB says PEN and nothing else."""
    raw = SAMPLES["thesportsdb"]["UEFA Europa League"]
    rows = season("thesportsdb", raw, "UEFA Europa League", "league_phase_knockout", "2025/26")
    finished = {row.home_team.name: (row.home_score, row.away_score, row.winner_id) for row in rows.values()}
    assert finished["Hapoel Be'er Sheva"] == (0, 0, None)
    assert {row.stage for row in rows.values()} == {"Qualifying"}


def test_extra_time_goals_count_and_are_flagged(season):
    rows = season("football_data", [
        fd(1, status="FINISHED", stage="FINAL", score={
            "duration": "EXTRA_TIME", "fullTime": {"home": 2, "away": 1},
            "regularTime": {"home": 1, "away": 1}, "extraTime": {"home": 1, "away": 0},
        }),
        fd(2, status="FINISHED", stage="FINAL", score={"duration": "REGULAR", "fullTime": {"home": 2, "away": 1}}),
    ], "UEFA Champions League")
    assert [(r.home_score, r.away_score, bool(r.has_extra_time)) for r in rows.values()] == [(2, 1, True), (2, 1, False)]


# --- kickoffs -----------------------------------------------------------------

def test_openfootball_times_are_local(season, db_session):
    rows = season("openfootball", SAMPLES["openfootball"]["Premier League"], "Premier League", "league").values()
    assert {row.home_team.name: _utc(row) for row in rows} == {
        "Arsenal": datetime(2026, 8, 21, 19, tzinfo=timezone.utc),  # 20:00 in London, summer time.
        "Aston Villa FC": datetime(2027, 1, 30, 15, tzinfo=timezone.utc),
    }


def test_openfootball_times_of_another_continent(season):
    rows = season("openfootball", SAMPLES["openfootball"]["Brasileirão Série A"], "Brasileirão Série A",
                  "league", "2026").values()
    postponed, played = sorted(rows, key=lambda row: row.matchday_number, reverse=True)
    assert _utc(played) == datetime(2026, 1, 28, 22, tzinfo=timezone.utc)
    assert (played.status, played.home_score, played.away_score) == ("Finished", 2, 2)
    assert postponed.status == "Postponed"


def test_a_missing_time_does_not_replace_a_known_one(season, db_session):
    """openfootball lists later matchdays by day only: 198 of 306 Bundesliga matches."""
    raw = SAMPLES["openfootball"]["Bundesliga"][0]
    (row,) = season("openfootball", [{**raw, "time": "18:30"}], "Bundesliga", "league").values()
    known = _utc(row)
    assert known == datetime(2026, 12, 5, 17, 30, tzinfo=timezone.utc)

    season("openfootball", [raw], "Bundesliga", "league")
    assert _utc(row) == known

    season("openfootball", [{**raw, "date": "2026-12-08"}], "Bundesliga", "league")
    assert _utc(row).date().isoformat() == "2026-12-08"  # A new day counts, whatever the time.


@pytest.mark.parametrize("provider,name,good,undated", [
    ("football_data", "Premier League", fd(1), {**fd(2), "utcDate": None}),
    ("openfootball", "Premier League", {"date": "2026-09-24", "team1": "Arsenal", "team2": "Chelsea"},
     {"date": None, "team1": "Everton", "team2": "Fulham"}),
    ("football_api", "FA Cup", fa(1), {**fa(2), "fixture": {"id": 2, "date": None}}),
    ("highlightly", "FA Cup", hl(1, "FA Cup"), {**hl(2, "FA Cup"), "date": "soon"}),
    ("thesportsdb", "FA Cup", ts(1, 1, idLeague="4482"), {**ts(2, 1, idLeague="4482"), "strTimestamp": None}),
], ids=lambda value: value if isinstance(value, str) else "")
def test_a_match_without_a_date_is_refused_and_logged(season, db_session, capsys, provider, name, good, undated):
    """It used to be stored at the time of the sync."""
    assert len(season(provider, [good, undated], name)) == 1
    assert db_session.query(Team).count() == 2
    assert "refused" in capsys.readouterr().out


# --- unknown words --------------------------------------------------------------

def test_an_unknown_status_or_round_is_logged_once(season, capsys):
    raw = [fa(n, status="XYZ", round_="Some Mystery Heat") for n in (1, 2, 3)]
    rows = season("football_api", raw, "FA Cup")
    assert {(row.status, row.stage) for row in rows.values()} == {("Scheduled", "Knockout Round")}
    log = [line for line in capsys.readouterr().out.splitlines() if "unknown" in line]
    assert len(log) == 2
    assert any("football_api" in line and "'XYZ'" in line for line in log)
    assert any("football_api" in line and "'Some Mystery Heat'" in line for line in log)


# --- reports about a stored match -------------------------------------------------

LATER = AUTUMN + timedelta(days=100)


def test_a_postponed_match_leaves_the_day_and_returns_on_its_new_one(season, day):
    (row,) = season("football_api", [fa(1)], "FA Cup").values()
    day("football_api", [fa(1, status="PST")])
    assert (row.status, _utc(row)) == ("Postponed", AUTUMN)

    day("football_api", [fa(1, LATER)])
    assert (row.status, _utc(row)) == ("Scheduled", LATER)


def test_a_suspended_match_is_not_over_and_starts_again_without_its_score(season, day):
    (row,) = season("football_api", [fa(1)], "FA Cup").values()
    day("football_api", [fa(1, status="ABD", goals=(1, 0))])
    assert (row.status, row.home_score, row.winner_id) == ("Suspended", 1, None)
    assert row.home_team.win_streak == 0

    day("football_api", [fa(1, LATER)])
    assert (row.status, row.home_score, row.away_score) == ("Scheduled", None, None)


@pytest.mark.parametrize("status", ["NS", "2H", "PST", "ABD", "CANC"])
def test_a_finished_match_stays_finished(season, day, status):
    (row,) = season("football_api", [fa(1, status="FT", goals=(2, 1))], "FA Cup").values()
    day("football_api", [fa(1, LATER, status=status, goals=(0, 0))])
    assert (row.status, row.home_score, row.away_score, row.winner_id) == ("Finished", 2, 1, row.home_team_id)
    assert (_utc(row), row.home_team.win_streak) == (AUTUMN, 1)


def test_a_corrected_result_is_still_written(season, day):
    (row,) = season("football_api", [fa(1, status="FT", goals=(2, 1))], "FA Cup").values()
    day("football_api", [fa(1, status="AWD", goals=(0, 3))])
    assert (row.home_score, row.away_score, row.winner_id) == (0, 3, row.away_team_id)


def test_a_slow_provider_does_not_take_a_running_match_back(season, day, db_session):
    (row,) = season("football_api", [fa(1)], "FA Cup").values()
    row.status, row.home_score, row.away_score = "Live", 1, 0
    db_session.commit()
    day("football_api", [fa(1)])
    assert (row.status, row.home_score, row.away_score) == ("Live", 1, 0)


def test_a_provider_that_ranks_lower_does_not_postpone_a_match_that_moved(season, day):
    """Football-API knows the new date. Highlightly still lists the old day as postponed."""
    (row,) = season("football_api", [fa(1, LATER)], "FA Cup").values()
    day("highlightly", [hl(1, "FA Cup", state="Postponed")])
    assert (row.status, _utc(row)) == ("Scheduled", LATER)

    day("highlightly", [hl(1, "FA Cup", LATER, state="Postponed")])
    assert row.status == "Postponed"


def test_a_shootout_survives_a_result_without_one(season, day):
    shootout = {"fulltime": {"home": 1, "away": 1}, "penalty": {"home": 4, "away": 5}}
    (row,) = season("football_api", [fa(1, status="PEN", goals=(1, 1), score=shootout)], "FA Cup").values()
    day("highlightly", [hl(1, "FA Cup", state="Finished", score="1 - 1")])
    assert (row.home_penalty_score, row.away_penalty_score, row.winner_id) == (4, 5, row.away_team_id)


@pytest.mark.parametrize("status", ["POSTPONED", "SUSPENDED"])
def test_the_retry_finds_the_new_date_of_a_postponed_match(season, serve, db_session, status):
    (row,) = season("football_data", [fd(1, status=status, stage="REGULAR_SEASON")], "Premier League", "league").values()
    calls = serve("football_data", [fd(1, LATER, stage="REGULAR_SEASON")])
    calls.clear()
    assert updater.retry_overdue_results(db_session, now=AUTUMN + timedelta(days=30))["overdue"] == 1
    assert (row.status, _utc(row)) == ("Scheduled", LATER)
    assert calls == ["football_data"]


@pytest.mark.parametrize("provider,name,raw", [
    ("football_data", "Premier League", fd(1, status="CANCELLED", stage="REGULAR_SEASON")),
    ("highlightly", "FA Cup", hl(1, "FA Cup", state="Postponed")),
], ids=["cancelled", "highlightly"])
def test_the_retry_does_not_ask_again_for_a_match_that_has_no_result(season, serve, db_session, provider, name, raw):
    """A postponed cup match would use Highlightly's daily budget every day."""
    season(provider, [raw], name)
    calls = serve(provider, [raw])
    calls.clear()
    assert updater.retry_overdue_results(db_session, now=AUTUMN + timedelta(days=30)) == {"overdue": 0, "recovered": 0}
    assert calls == []


# --- rows stored under the labels of before -----------------------------------------

@pytest.mark.parametrize("engine,old_label,round_,stage", [
    ("cup", "Regular Season", "Round of 16", "Round of 16"),
    ("cup", "1/8-finals", "Round of 16", "Round of 16"),
    ("league_phase_knockout", "League Phase", "3rd Qualifying Round", "3rd Qualifying Round"),
    ("league_phase_knockout", "Qualification Round 3", "3rd Qualifying Round", "3rd Qualifying Round"),
    ("league_phase_knockout", "League Stage - 3", "League Stage - 3", "League Phase"),
    ("group_knockout", "Regular Season", "League A - 3", "Group Stage"),
    ("group_knockout", "Group Stage - 3", "Group Stage - 3", "Group Stage"),
    ("group_knockout", "Quarter-finals", "Quarter-finals", "Quarter-final"),
])
@pytest.mark.parametrize("stamp", ["fa_1", "hl_77"])
def test_a_row_with_an_old_label_is_corrected_and_not_doubled(
    season, db_session, engine, old_label, round_, stage, stamp,
):
    (row,) = season("football_api", [fa(1, round_=round_)], "Test Cup", engine).values()
    row.stage, row.api_id, row.matchday_number = old_label, stamp, 16
    db_session.commit()

    season("football_api", [fa(1, AUTUMN + timedelta(hours=2), round_=round_)], "Test Cup", engine)

    assert db_session.query(Fixture).one() is row
    assert (row.stage, row.matchday_number) == (stage, 3 if "3" in round_ and "Qualif" not in round_ else None)


def test_a_moved_cup_match_with_an_old_label_is_not_doubled(season, db_session):
    """206 FA Cup rows are stored as "Regular Season", which looks like a league match."""
    (row,) = season("highlightly", [hl(1, "FA Cup")], "FA Cup").values()
    row.stage = "Regular Season"
    db_session.commit()
    season("football_api", [fa(5, LATER, round_="Round of 64", teams=fa(1)["teams"])], "FA Cup")
    assert (db_session.query(Fixture).one().stage, _utc(row)) == ("Round of 64", LATER)


def test_an_old_cup_label_goes_although_the_provider_does_not_name_the_round(season, db_session):
    (row,) = season("highlightly", [hl(1, "FA Cup")], "FA Cup").values()
    row.stage = "Regular Season"
    db_session.commit()
    season("highlightly", [hl(1, "FA Cup")], "FA Cup")
    assert row.stage == "Knockout Round"
    row.stage = "Round of 64"
    db_session.commit()
    season("highlightly", [hl(1, "FA Cup")], "FA Cup")
    assert row.stage == "Round of 64"  # A named round is not replaced by nothing.


def test_a_provider_that_only_says_qualifying_keeps_the_named_round(season, day):
    (row,) = season("football_api", [fa(1, round_="2nd Qualifying Round", league=3)], "UEFA Europa League",
                    "league_phase_knockout", league_id=3).values()
    season("thesportsdb", [ts(1, 400)], "UEFA Europa League", "league_phase_knockout", league_id=3)
    assert row.stage == "2nd Qualifying Round"


# --- legs ---------------------------------------------------------------------------

def _tie(first, second, round_="Quarter-finals", **fields):
    """Two raw matches of the same clubs with the venues swapped."""
    away_leg = fa(2, second, round_=round_, **fields)
    teams = fa(1)["teams"]
    away_leg["teams"] = {"home": teams["away"], "away": teams["home"]}
    return [fa(1, first, round_=round_), away_leg]


def _legs(db):
    return [row.leg_number for row in db.query(Fixture).order_by(Fixture.date_utc)]


def test_the_two_matches_of_a_tie_are_numbered_and_stay_numbered(season, day, db_session):
    week = timedelta(days=7)
    legs = _tie(AUTUMN, AUTUMN + week)
    season("football_api", legs[::-1], "Copa del Rey")
    assert _legs(db_session) == [1, 2]

    day("football_api", _tie(AUTUMN, AUTUMN + week, status="FT", goals=(0, 1))[1:])
    assert _legs(db_session) == [1, 2]


def test_the_second_leg_of_a_later_batch_finds_the_first(season, day, db_session):
    first, second = _tie(AUTUMN, AUTUMN + timedelta(days=7))
    season("football_api", [first], "Copa del Rey")
    assert _legs(db_session) == [1]
    day("football_api", [second])
    assert _legs(db_session) == [1, 2]


def test_the_aggregate_decides_a_stored_tie(season, db_session):
    """No provider sent a leg number, so the winner of the second match went through (#242)."""
    first, second = _tie(AUTUMN, AUTUMN + timedelta(days=7), status="FT", goals=(1, 0))
    first["goals"], first["fixture"]["status"] = {"home": 3, "away": 0}, {"short": "FT"}
    leg1, leg2 = season("football_api", [first, second], "Copa del Rey").values()
    assert _two_legged_tie_winner(db_session, leg2) == leg1.home_team_id
    assert leg2.leg_number == 2


@pytest.mark.parametrize("name,engine,round_", [
    ("UEFA Nations League", "group_knockout", "League A - 1"),
    ("Scottish Premiership", "league", "Regular Season - 1"),
    ("Scottish Premiership", "league", "Quarter-finals"),
])
def test_clubs_that_meet_twice_in_a_table_have_no_legs(season, db_session, name, engine, round_):
    season("football_api", _tie(AUTUMN, LATER, round_), name, engine)
    assert _legs(db_session) == [1, 1]


def test_a_round_of_one_match_has_no_second_leg(season, db_session):
    season("football_api", [fa(1, round_="Final"), fa(2, LATER, round_="Final")], "FA Cup")
    assert _legs(db_session) == [1, 1]


def test_a_replay_is_won_by_its_own_result(season, db_session):
    """It looks like a second leg. The first match was a draw, so the aggregate says the same."""
    first, replay = _tie(AUTUMN, AUTUMN + timedelta(days=10), "3rd Round", status="FT", goals=(0, 1))
    first["goals"], first["fixture"]["status"] = {"home": 2, "away": 2}, {"short": "FT"}
    _, stored = season("football_api", [first, replay], "FA Cup").values()
    assert _two_legged_tie_winner(db_session, stored) == stored.winner_id == stored.away_team_id


# --- ambiguous clubs ------------------------------------------------------------------

@pytest.mark.parametrize("path", ["season", "date", "settled league"])
def test_an_ambiguous_match_is_skipped_once_and_the_rest_is_stored(season, day, db_session, capsys, path):
    """The batch writes in two passes. Neither may resolve, link or log the match again."""
    for name in ("Union SC", "AC Union"):
        db_session.add(Team(name=name, team_type="Club"))
    league = path == "settled league"
    name = "Scottish Premiership" if league else "FA Cup"
    season("football_api", [fa(9)], name, "league" if league else "cup")
    ambiguous = fa(2)
    ambiguous["teams"]["home"]["name"] = "Union"
    capsys.readouterr()

    raw = [fa(1), ambiguous, fa(3)]
    if path == "date":
        day("football_api", raw)
    else:
        season("football_api", raw, name, "league" if league else "cup")

    assert {row.api_id for row in db_session.query(Fixture)} == {"fa_9", "fa_1", "fa_3"}
    assert capsys.readouterr().out.count("Team matching: match skipped, 'Union' can be") == 1
    linked = {row.external_id for row in db_session.query(ExternalTeamMapping)}
    assert linked == {"90", "91", "10", "11", "30", "31"}  # Not 20 or 21: its opponent is not touched either.
    assert db_session.query(Team).filter(Team.name.like("Guests 2%")).count() == 0


# --- requests -------------------------------------------------------------------------

def test_a_refused_match_does_not_cost_another_request(season, day):
    """Football-API lists the competition that day, so Highlightly is not asked for it."""
    season("football_api", [fa(1)], "FA Cup")
    assert day("football_api", [fa(1, status="FT")]) == ["football_api"]
    assert day("football_api", [{**fa(1), "fixture": {"id": 1}}]) == ["football_api"]
    assert day("football_api", []) == ["football_api", "highlightly"]


def test_the_league_id_a_provider_looked_up_is_stored_with_a_new_competition(season, serve, db_session):
    season("thesportsdb", [ts(1, 1)], "UEFA Europa League", "league_phase_knockout")
    link = db_session.query(ExternalCompetitionMapping).one()
    assert (link.provider_name, link.external_id) == ("thesportsdb", "4481")
    assert db_session.get(Competition, link.competition_id).name == "UEFA Europa League"

    calls = serve("thesportsdb", [ts(1, 1)])
    calls.clear()
    IngestionEngine().sync_tournament(db_session, db_session.query(Tournament).one())
    assert calls.count("thesportsdb") == 1  # No second search.
