"""The homepage hero shows real matches or an honest empty state, never invented ones."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.services import queries
from tests import factories
from tests.page import match, run_page

APP_JS = Path("frontend/js/app.js").read_text(encoding="utf-8")
NOW = datetime(2026, 6, 15, 9, 0, tzinfo=timezone.utc)
TODAY, TOMORROW, WEEK = NOW + timedelta(hours=6), NOW + timedelta(days=1), NOW + timedelta(days=3)

# What the hero shows: its whole text, and the title and message of each empty card.
READ_HERO = """
    const hero = document.getElementById('hero-match-spotlight');
    const shown = {
        text: page.text(hero),
        empty: hero.querySelectorAll('[role="status"]').map((card) => [
            page.text(card.querySelector('h4')), page.text(card.querySelector('p')),
        ]),
    };
"""


def _home(feed, script="return shown;", **options):
    options = {"now": NOW, **options}
    return run_page("index.html", READ_HERO + script, fetch={"/api/fixtures": feed}, **options)


def test_fabricated_hero_fallback_arrays_are_gone():
    assert "HERO_FALLBACK_TODAY" not in APP_JS
    assert "HERO_FALLBACK_WEEK" not in APP_JS
    assert "Finalissima" not in APP_JS
    assert "Grand Final" not in APP_JS
    assert "Derby d\\'Italia" not in APP_JS
    assert "odds: { home: 2.35" not in APP_JS


def test_hero_week_cards_take_the_best_of_tomorrow_and_the_week():
    """Tomorrow used to count only when the rest of the week had fewer than two matches."""
    hero = _home([
        match(1, "Lazio", "Roma", WEEK, score=80),
        match(2, "Lens", "Lille", WEEK, score=70),
        match(3, "Ajax", "PSV", TOMORROW, score=90),
    ])
    assert "Ajax" in hero["text"] and "Lazio" in hero["text"]
    assert hero["text"].index("Ajax") < hero["text"].index("Lazio")
    assert "Lens" not in hero["text"].replace("Next match: Ajax vs PSV", "")


def test_hero_shows_a_match_listed_for_tomorrow_and_the_week_once():
    twice = match(1, "Ajax", "PSV", TOMORROW, score=90)
    hero = _home({
        "today": [], "finished": [], "tomorrow": [twice],
        "this_week": [twice, match(2, "Lazio", "Roma", WEEK, score=80)],
    })
    assert "Lazio" in hero["text"]


@pytest.mark.parametrize("feed, title, message", [
    ([match(1, "Ajax", "PSV", TOMORROW), match(2, "Lens", "Lille", WEEK)],
     "No Matches Today", "Next match: Ajax vs PSV · Jun 16 · 09:00"),
    ([match(1, "Ajax", "PSV", NOW + timedelta(days=60))],
     "Off-Season", "Off-season: Showing next upcoming matches starting Aug 14, 2026."),
    ([], "No Matches Today", "No upcoming fixtures are scheduled in this window."),
    ([match(1, "Ajax", "PSV", NOW - timedelta(days=1))],
     "No Matches Today", "No upcoming fixtures are scheduled in this window."),
], ids=["next-match", "off-season", "nothing-scheduled", "only-past-matches"])
def test_hero_says_why_there_is_no_match_today(feed, title, message):
    assert _home(feed)["empty"][0] == [title, message]


def test_hero_fills_only_the_missing_cards_with_empty_states():
    hero = _home([match(1, "Ajax", "PSV", TODAY, score=88)])
    assert "Best Match Today" in hero["text"] and "88%" in hero["text"]
    assert [title for title, _message in hero["empty"]] == [
        "No More Matches Today", "Quiet Schedule", "Nothing in the Next 7 Days", "Next Match"]


HOSTILE = "<img src=x onerror=alert(1)>\"'&amp;"


def test_hero_shows_provider_text_as_text():
    """#242: a name from a provider must never become markup."""
    matches = [match(number, f"{HOSTILE}{number}", "PSV", day, score=90 - number, competition_name=HOSTILE,
                     stage=HOSTILE)
               for number, day in enumerate((TODAY, TODAY, TODAY, TOMORROW, WEEK))]
    result = _home(matches, """
        return {...shown, injected: hero.querySelectorAll('[onerror]').length};
    """)
    assert result["injected"] == 0
    for number in range(5):
        assert f"{HOSTILE}{number}" in result["text"]
    assert result["text"].count(HOSTILE) >= 5 + 4  # Names, competitions and the stage.


def test_off_season_notice_is_shown_as_text():
    notice = f"Back in August {HOSTILE}"
    result = _home({"today": [], "tomorrow": [], "this_week": [], "finished": [],
                    "is_offseason": True, "offseason_notice": notice}, """
        const main = document.querySelector('main');
        const banner = main.querySelectorAll('span').find((span) => page.text(span) === %s);
        return {...shown, banner: Boolean(banner) && page.visible(banner), injected: main.querySelectorAll('[onerror]').length};
    """ % json.dumps(notice))
    assert result["banner"] is True
    assert result["empty"][0] == ["Off-Season", notice]
    assert result["injected"] == 0


def test_clicking_a_hero_team_opens_its_page():
    href = _home([match(1, "Brighton & Hove", "PSV", TODAY)], """
        await page.click(page.byText('Brighton & Hove', hero));
        return window.location.href;
    """)
    assert href == "/team/Brighton%20%26%20Hove"


def test_served_homepage_shows_a_stored_match(client, db_session, monkeypatch, tmp_path):
    """End to end: the page and the feed as the server sends them."""
    monkeypatch.setattr("backend.services.feed_builder.CACHE_FILE_PATH", str(tmp_path / "feed.json"))
    monkeypatch.setattr(queries, "_FIXTURES_CACHE", {})
    league = factories.tournament(db_session, factories.league(db_session))
    factories.fixture(db_session, league, factories.team(db_session, "Ajax"), factories.team(db_session, "PSV"),
                      kickoff=datetime.now(timezone.utc) + timedelta(days=3), watchability_score=88)
    db_session.commit()
    home, feed = client.get("/"), client.get("/api/fixtures?tz=UTC")
    assert (home.status_code, feed.status_code) == (200, 200)
    hero = _home(feed.json(), html=home.text, now=None)
    assert "Next 7 Days" in hero["text"] and "Ajax" in hero["text"] and "88%" in hero["text"]
    assert hero["empty"][0][0] == "No Matches Today"
    assert hero["empty"][0][1].startswith("Next match: Ajax vs PSV")
