"""Frozen-clock coverage for the shared eligibility module."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from backend.database import Fixture
from backend.services import eligibility
from backend.services.eligibility import eligible_fixtures, recommended_fixtures, select_recommended
from backend.services.queries import get_grouped_fixtures, get_recommended_fixtures
from tests.factories import FROZEN_NOW, fixture, kickoff, league, team, tournament


def test_select_recommended_threshold_and_fallback_once():
    items = [{"id": 1, "score": 40}, {"id": 2, "score": 80}, {"id": 3, "score": 70}]
    above = select_recommended(items, lambda row: row["score"], min_score=65, min_count=1)
    assert [row["id"] for row in above] == [2, 3]
    topped_up = select_recommended(items, lambda row: row["score"], min_score=65, min_count=3)
    assert [row["id"] for row in topped_up] == [2, 3, 1]


def test_offseason_eligible_fixtures_are_future_only(db_session):
    comp = league(db_session, name="Eligibility Offseason")
    tourney = tournament(db_session, comp)
    home = team(db_session, "Off Home")
    away = team(db_session, "Off Away")
    fixture(db_session, tourney, home, away, kickoff=kickoff(days=-40), stamp="fd_past")
    future = fixture(db_session, tourney, home, away, kickoff=kickoff(days=45), stamp="fd_future")
    db_session.commit()

    rows = eligible_fixtures(db_session, tournament_id=tourney.id, now_utc=FROZEN_NOW)
    assert [row.id for row in rows] == [future.id]


def test_today_and_tomorrow_edges_use_frozen_clock(db_session):
    comp = league(db_session, name="Eligibility Edges")
    tourney = tournament(db_session, comp)
    home = team(db_session, "Edge Home")
    away = team(db_session, "Edge Away")
    today = fixture(db_session, tourney, home, away, kickoff=kickoff(days=0, hour=18), stamp="fd_today")
    tomorrow = fixture(db_session, tourney, home, away, kickoff=kickoff(days=1, hour=18), stamp="fd_tomorrow")
    db_session.commit()

    grouped = get_grouped_fixtures(db_session, "UTC", tournament_id=tourney.id, now=FROZEN_NOW)
    assert [row["id"] for row in grouped["today"]] == [today.id]
    assert [row["id"] for row in grouped["tomorrow"]] == [tomorrow.id]


def test_paris_and_utc_split_a_late_kickoff(db_session):
    """23:30 UTC on the frozen day is still today in UTC and already tomorrow in Paris."""
    comp = league(db_session, name="Eligibility Paris")
    tourney = tournament(db_session, comp)
    home = team(db_session, "Paris Home")
    away = team(db_session, "Paris Away")
    late = fixture(
        db_session,
        tourney,
        home,
        away,
        kickoff=FROZEN_NOW.replace(hour=23, minute=30),
        stamp="fd_late",
    )
    db_session.commit()

    utc = get_grouped_fixtures(db_session, "UTC", tournament_id=tourney.id, now=FROZEN_NOW)
    paris = get_grouped_fixtures(db_session, "Europe/Paris", tournament_id=tourney.id, now=FROZEN_NOW)
    assert [row["id"] for row in utc["today"]] == [late.id]
    assert late.id not in [row["id"] for row in utc["tomorrow"]]
    assert [row["id"] for row in paris["tomorrow"]] == [late.id]
    assert late.id not in [row["id"] for row in paris["today"]]
    paris_today = FROZEN_NOW.astimezone(ZoneInfo("Europe/Paris")).date()
    assert paris_today == (FROZEN_NOW + timedelta(hours=2)).date()


def test_a_whitespace_stamp_is_unstamped_for_the_hide_rule(db_session):
    """The hide rule used to accept "  " as a stamp in SQL and reject it in Python."""
    tourney = tournament(db_session, league(db_session, name="Eligibility Blank Stamp"))
    home, away = team(db_session, "Blank Home"), team(db_session, "Blank Away")
    stamped = fixture(db_session, tourney, home, away, kickoff=kickoff(days=1), stamp="fd_1")
    for blank in (None, "", "  "):
        fixture(db_session, tourney, away, home, kickoff=kickoff(days=2), stamp=blank)
    db_session.commit()

    rows = eligible_fixtures(db_session, tournament_id=tourney.id, now_utc=FROZEN_NOW)
    assert [row.id for row in rows] == [stamped.id]


def _match_factory(db, name):
    tourney = tournament(db, league(db, name=name))
    home, away = team(db, f"{name} Home"), team(db, f"{name} Away")

    def add(when, **kwargs):
        return fixture(db, tourney, home, away, kickoff=when, **{"watchability_score": 80.0, **kwargs})

    return tourney, add


def _ids(rows):
    return [row["id"] if isinstance(row, dict) else row.id for row in rows]


# "global" reads the feed cache, "tournament" reads the database.
both_paths = pytest.mark.parametrize("path", ["global", "tournament"])


def _scope(path, tourney):
    return None if path == "global" else tourney.id


def test_upcoming_rule_is_the_same_for_a_row_and_for_a_query(db_session):
    _, add = _match_factory(db_session, "One Rule")
    second = timedelta(seconds=1)
    expected = {add(FROZEN_NOW).id, add(FROZEN_NOW + second).id}
    add(FROZEN_NOW - second)
    for status in ("Live", "Finished", "Postponed"):
        add(FROZEN_NOW + second, status=status)
    db_session.commit()

    in_paris = FROZEN_NOW.astimezone(ZoneInfo("Europe/Paris"))
    for now in (FROZEN_NOW, FROZEN_NOW.replace(tzinfo=None), in_paris):
        queried = db_session.query(Fixture).filter(eligibility.upcoming_clause(now)).all()
        checked = [f for f in db_session.query(Fixture).all() if eligibility.is_upcoming(f.status, f.date_utc, now)]
        assert set(_ids(queried)) == set(_ids(checked)) == expected
    assert eligibility.is_upcoming("Scheduled", None, FROZEN_NOW) is False


@both_paths
def test_hot_list_holds_only_scheduled_matches_from_now_on(db_session, path):
    tourney, add = _match_factory(db_session, "Hot List Gate")
    at_kickoff = add(FROZEN_NOW, watchability_score=70.0)
    tonight = add(FROZEN_NOW + timedelta(hours=6), watchability_score=90.0)
    add(FROZEN_NOW - timedelta(hours=1))
    add(FROZEN_NOW - timedelta(hours=1), status="Live", home_score=1, away_score=0)
    add(FROZEN_NOW + timedelta(hours=1), status="Postponed")
    add(FROZEN_NOW - timedelta(days=1), status="Finished", home_score=1, away_score=0)
    db_session.commit()

    # Fewer than seven qualify, so the top-up runs too: it must not bring the others back.
    recs = get_recommended_fixtures(db_session, "UTC", tournament_id=_scope(path, tourney), now=FROZEN_NOW)
    assert _ids(recs) == [tonight.id, at_kickoff.id]


def test_hot_list_leaves_out_cached_matches_without_a_readable_date(db_session, private_feed_cache):
    good = {"id": 1, "status": "Scheduled", "date": "2026-06-16T18:00:00Z", "watchability": {"overall": 70.0}}
    broken = [
        {**good, "id": 2, "date": None},
        {**good, "id": 3, "date": "soon"},
        {key: value for key, value in good.items() if key != "date"},
    ]
    private_feed_cache.write_text(json.dumps({"total_fixtures": 4, "fixtures": [*broken, good]}), encoding="utf-8")
    assert _ids(get_recommended_fixtures(db_session, "UTC", now=FROZEN_NOW)) == [1]


def test_recommended_date_gate_needs_no_production_switch(db_session):
    """TESTING=True used to turn the gate off, so no test could see it work."""
    tourney, add = _match_factory(db_session, "Gate In Tests")
    add(FROZEN_NOW - timedelta(days=2))
    future = add(FROZEN_NOW + timedelta(days=2))
    db_session.commit()
    assert _ids(recommended_fixtures(db_session, tournament_id=tourney.id, now=FROZEN_NOW)) == [future.id]
    everything = recommended_fixtures(db_session, tournament_id=tourney.id, now=FROZEN_NOW, include_past=True)
    assert len(everything) == 2


def test_hot_list_gives_one_answer_from_the_cache_and_from_the_database(db_session):
    tourney, add = _match_factory(db_session, "Same Answer")
    soon = [add(kickoff(days=day), watchability_score=60.0 + day) for day in range(1, 4)]
    last_in_window = add(FROZEN_NOW + timedelta(days=30), watchability_score=99.0)
    add(FROZEN_NOW + timedelta(days=30, seconds=1), watchability_score=100.0)
    same_kickoff = [add(kickoff(days=5), watchability_score=50.0) for _ in range(5)]
    add(kickoff(days=6)).watchability_score = None
    db_session.commit()

    cached = _ids(get_recommended_fixtures(db_session, "UTC", now=FROZEN_NOW))
    assert cached == [last_in_window.id, *_ids(reversed(soon)), *_ids(same_kickoff[:3])]
    assert _ids(get_recommended_fixtures(db_session, "UTC", tournament_id=tourney.id, now=FROZEN_NOW)) == cached
    assert _ids(recommended_fixtures(db_session, min_count=7, now=FROZEN_NOW)) == cached


@both_paths
def test_offseason_adds_the_next_matches_to_a_window_of_results(db_session, path):
    tourney, add = _match_factory(db_session, "Results Only")
    result = add(kickoff(days=-3), status="Finished", home_score=2, away_score=1)
    # A match whose result never arrived stays Scheduled, so a past one must not count as upcoming.
    leftover = add(kickoff(days=-2))
    next_match = add(kickoff(days=45))
    later = add(kickoff(days=46), watchability_score=60.0)
    db_session.commit()

    scope = _scope(path, tourney)
    rows = eligible_fixtures(db_session, tournament_id=scope, now_utc=FROZEN_NOW)
    assert _ids(rows) == [result.id, leftover.id, next_match.id, later.id]

    grouped = get_grouped_fixtures(db_session, "UTC", tournament_id=scope, now=FROZEN_NOW)
    assert grouped["is_offseason"] is True
    assert _ids(grouped["this_week"]) == [next_match.id, later.id]
    assert _ids(grouped["finished"]) == [result.id]
    hot = get_recommended_fixtures(db_session, "UTC", tournament_id=scope, now=FROZEN_NOW)
    assert _ids(hot) == [next_match.id, later.id]


def test_offseason_adds_nothing_while_the_window_holds_an_upcoming_match(db_session):
    tourney, add = _match_factory(db_session, "In Season")
    result = add(kickoff(days=-3), status="Finished", home_score=2, away_score=1)
    upcoming = add(kickoff(days=30, hour=11))
    add(kickoff(days=45))
    db_session.commit()
    rows = eligible_fixtures(db_session, tournament_id=tourney.id, now_utc=FROZEN_NOW)
    assert _ids(rows) == [result.id, upcoming.id]


def test_offseason_adds_at_most_a_hundred_and_only_upcoming_ones(db_session):
    tourney, add = _match_factory(db_session, "Long Break")
    add(kickoff(days=40), status="Finished", home_score=0, away_score=0)
    coming = [add(kickoff(days=41) + timedelta(hours=hour)) for hour in range(101)]
    db_session.commit()
    rows = eligible_fixtures(db_session, tournament_id=tourney.id, now_utc=FROZEN_NOW)
    assert _ids(rows) == _ids(coming[:100])


@both_paths
@pytest.mark.parametrize(
    "tz, today, tomorrow",
    [
        ("UTC", ["utc evening"], ["utc midnight", "utc last minute"]),
        ("Europe/Paris", ["utc midnight"], ["utc last minute"]),
    ],
)
def test_day_edges_follow_the_viewer_but_the_hot_list_does_not(db_session, path, tz, today, tomorrow):
    """At 22:30 UTC on 14 June it is already 15 June in Paris (UTC+2)."""
    tourney, add = _match_factory(db_session, "Day Edges")
    now = datetime(2026, 6, 14, 22, 30, tzinfo=timezone.utc)
    kickoffs = {
        "utc evening": datetime(2026, 6, 14, 20, 0, tzinfo=timezone.utc),  # 22:00 in Paris, under way
        "utc midnight": datetime(2026, 6, 15, 0, 0, tzinfo=timezone.utc),  # 02:00 in Paris
        "utc last minute": datetime(2026, 6, 15, 23, 59, tzinfo=timezone.utc),  # 01:59 on the 16th in Paris
    }
    names = {
        add(when, status="Live" if name == "utc evening" else "Scheduled").id: name for name, when in kickoffs.items()
    }
    db_session.commit()

    scope = _scope(path, tourney)
    grouped = get_grouped_fixtures(db_session, tz, tournament_id=scope, now=now)
    assert [names[i] for i in _ids(grouped["today"])] == today
    assert [names[i] for i in _ids(grouped["tomorrow"])] == tomorrow

    hot = get_recommended_fixtures(db_session, tz, tournament_id=scope, now=now)
    assert [names[i] for i in _ids(hot)] == ["utc midnight", "utc last minute"]
