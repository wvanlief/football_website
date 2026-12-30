"""A postponed, suspended or cancelled match is shown as such and never as upcoming (#188)."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from backend.services.eligibility import recommended_fixtures
from backend.services.enrichment import group_enriched_fixtures
from tests import factories
from tests.page import match, run_page

STOPPED = ("Postponed", "Suspended", "Cancelled")
NOW = datetime(2026, 6, 15, 9, 0, tzinfo=timezone.utc)
TODAY, TOMORROW, WEEK, FAR = (NOW + timedelta(hours=hours) for hours in (6, 24, 72, 24 * 30))


def _grouped(*rows):
    return group_enriched_fixtures(list(rows), ZoneInfo("UTC"), NOW)


def _ids(rows):
    return [row["id"] for row in rows]


# --- the feed -------------------------------------------------------------------

@pytest.mark.parametrize("status", STOPPED)
def test_the_feed_keeps_it_on_its_day_but_not_in_the_week(status):
    feed = _grouped(
        match(1, "Ajax", "PSV", TODAY, score=95, status=status), match(2, "Lens", "Lille", TODAY, score=60),
        match(3, "Roma", "Lazio", WEEK, status=status), match(4, "Celtic", "Hearts", WEEK),
    )
    assert _ids(feed["today"]) == [1, 2]
    assert _ids(feed["this_week"]) == [4]
    labels = {row["id"]: row["watchability"].get("context_label") for row in feed["today"]}
    assert labels[1] is None and "#1 Match Today" in labels[2]


def test_the_next_matches_are_shown_when_everything_soon_is_called_off():
    feed = _grouped(match(1, "Ajax", "PSV", TODAY, status="Postponed"), match(2, "Lens", "Lille", FAR))
    assert feed["is_offseason"] is True
    assert _ids(feed["this_week"]) == [2]


@pytest.mark.parametrize("status", STOPPED)
def test_it_is_not_recommended(db_session, status):
    row = factories.tournament(db_session, factories.league(db_session))
    clubs = [factories.team(db_session, name) for name in ("Ajax", "PSV", "Lens", "Lille")]
    kickoff = datetime.now(timezone.utc) + timedelta(days=2)
    factories.fixture(db_session, row, *clubs[:2], status=status, stamp="fd_1", kickoff=kickoff, watchability_score=95)
    good = factories.fixture(db_session, row, *clubs[2:], stamp="fd_2", kickoff=kickoff, watchability_score=70)
    db_session.commit()
    assert [f.id for f in recommended_fixtures(db_session, tournament_id=row.id)] == [good.id]


def test_the_next_match_of_a_club_is_one_that_goes_ahead(client, db_session):
    row = factories.tournament(db_session, factories.league(db_session))
    ajax, psv = factories.team(db_session, "Ajax"), factories.team(db_session, "PSV")
    for club in (ajax, psv):
        factories.membership(db_session, row, club)
    soon = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    factories.fixture(db_session, row, ajax, psv, status="Postponed", stamp="fd_1", kickoff=soon)
    factories.fixture(db_session, row, psv, ajax, stamp="fd_2", kickoff=soon + timedelta(days=3))
    db_session.commit()
    clubs = client.get("/api/country").json()
    assert {club["next_match_date"] for club in clubs} == {(soon + timedelta(days=3)).replace(tzinfo=None).isoformat()}


# --- the pages ------------------------------------------------------------------

def _home(feed, script):
    return run_page("index.html", script, now=NOW, fetch={"/api/fixtures": feed})


HOME = """
    return {
        hero: page.text(document.getElementById('hero-match-spotlight')),
        today: page.text(document.getElementById('col-today')),
        week: page.text(document.getElementById('col-week')),
    };
"""


@pytest.mark.parametrize("status", STOPPED)
def test_the_homepage_says_so_instead_of_a_kickoff_time(status):
    shown = _home([
        match(1, "Ajax", "PSV", TODAY, score=95, status=status), match(2, "Lens", "Lille", TODAY),
        match(3, "Roma", "Lazio", WEEK, score=95, status=status), match(4, "Celtic", "Hearts", WEEK),
    ], HOME)
    assert "Ajax" in shown["today"] and status in shown["today"]
    assert "Ajax" not in shown["hero"] and "Roma" not in shown["hero"]
    assert "Lens" in shown["hero"] and "Celtic" in shown["hero"]
    assert "Roma" not in shown["week"] and "Celtic" in shown["week"]


def test_a_scheduled_match_still_shows_its_kickoff_time():
    shown = _home([match(1, "Ajax", "PSV", TODAY)], HOME)
    assert "15:00" in shown["today"]
    assert not any(status in shown["today"] for status in STOPPED)
