"""Homepage mobile panes: Feed, Competitions drawer, Inspector."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.page import match, run_page

BASE_CSS = Path("frontend/css/base.css").read_text(encoding="utf-8")
NOW = datetime(2026, 6, 15, 9, 0, tzinfo=timezone.utc)
FEED, COMPETITIONS, INSPECTOR = "Feed", "Competitions", "Inspector"

HELPERS = """
    const bar = document.querySelector('[role="tablist"]');
    const tabs = bar.querySelectorAll('[role="tab"]');
    const tab = (name) => tabs.find((each) => page.text(each) === name);
    const panelOf = (each) => document.getElementById(each.getAttribute('aria-controls'));
    // The selected tab, once the tabs, the tab order and the panels all agree on it.
    function selected() {
        const [active, ...others] = tabs.filter((each) => each.getAttribute('aria-selected') === 'true');
        if (!active || others.length) throw new Error('exactly one tab must be selected');
        for (const each of tabs) {
            const off = each !== active;
            const panel = panelOf(each);
            if (each.tabIndex !== (off ? -1 : 0)) throw new Error(`wrong tab order at ${page.text(each)}`);
            if (panel.inert !== off || panel.getAttribute('aria-hidden') !== String(off)) {
                throw new Error(`wrong panel state at ${page.text(each)}`);
            }
        }
        return page.text(active);
    }
    const focused = () => tabs.includes(document.activeElement) ? page.text(document.activeElement) : null;
"""


def _home(script, width=767, feed=()):
    return run_page("index.html", HELPERS + script, width=width, now=NOW, fetch={"/api/fixtures": list(feed)})


def test_homepage_exposes_three_mobile_tabs():
    tabs = _home("""
        return tabs.map((each) => [page.text(each), panelOf(each).getAttribute('role'),
                                   panelOf(each).getAttribute('aria-labelledby') === each.id]);
    """)
    assert tabs == [[FEED, "tabpanel", True], [COMPETITIONS, "tabpanel", True], [INSPECTOR, "tabpanel", True]]


def test_tapping_a_tab_shows_its_pane():
    assert _home("""
        const seen = [selected()];
        for (const name of ['Inspector', 'Competitions', 'Feed']) {
            await page.click(tab(name));
            seen.push(selected());
        }
        return seen;
    """) == [FEED, INSPECTOR, COMPETITIONS, FEED]


def test_arrow_home_and_end_keys_move_between_the_tabs():
    steps = _home("""
        const seen = [];
        for (const [from, key] of [['Feed', 'ArrowLeft'], ['Inspector', 'ArrowRight'], ['Feed', 'End'],
                                   ['Inspector', 'Home'], ['Feed', 'ArrowRight']]) {
            const handled = page.press(tab(from), key);
            seen.push([handled, selected(), focused()]);
        }
        seen.push([page.press(tab('Competitions'), 'x'), selected(), focused()]);
        return seen;
    """)
    assert steps == [
        [True, INSPECTOR, INSPECTOR], [True, FEED, FEED], [True, INSPECTOR, INSPECTOR],
        [True, FEED, FEED], [True, COMPETITIONS, COMPETITIONS], [False, COMPETITIONS, COMPETITIONS],
    ]


def test_closing_the_drawer_returns_to_the_feed_and_keeps_focus_on_a_tab():
    assert _home("""
        await page.click(tab('Competitions'));
        const close = page.byText('×', panelOf(tab('Competitions')));
        close.focus();
        await page.click(close);
        return [selected(), focused()];
    """) == [FEED, FEED]


@pytest.mark.parametrize("start, dx, dy, end", [
    (FEED, -100, 0, INSPECTOR),
    (FEED, 100, 0, COMPETITIONS),
    (INSPECTOR, 100, 0, FEED),
    (INSPECTOR, -100, 0, INSPECTOR),
    (COMPETITIONS, -100, 0, FEED),
    (COMPETITIONS, 100, 0, COMPETITIONS),
    (FEED, -60, 0, FEED),  # Too short.
    (FEED, -100, 90, FEED),  # Mostly a scroll.
])
def test_horizontal_swipes_switch_panes(start, dx, dy, end):
    assert _home(f"""
        await page.click(tab('{start}'));
        page.swipe({dx}, {dy});
        return selected();
    """) == end


def test_swipes_that_belong_to_a_control_do_not_switch_panes():
    assert _home("""
        page.swipe(-100, 0, page.byText('All'));  // The filter bar scrolls sideways.
        return selected();
    """) == FEED


def test_wide_screens_show_every_pane():
    states = _home("""
        await page.click(tab('Inspector'));
        const states = [];
        const read = () => states.push(tabs.map((each) => [panelOf(each).inert, panelOf(each).getAttribute('aria-hidden')]));
        page.resize(768); read();
        page.swipe(-100); read();
        page.resize(767);
        return [...states, selected()];
    """)
    assert states == [[[False, None]] * 3, [[False, None]] * 3, FEED]


def test_every_class_that_switches_a_pane_has_a_style():
    """Scripts show a pane by adding a class, which does nothing unless base.css knows it."""
    added = _home("""
        const classes = (element) => element.className.split(' ');
        const before = {body: classes(document.body), drawer: classes(panelOf(tab('Competitions')))};
        await page.click(tab('Inspector'));
        const body = classes(document.body).filter((name) => !before.body.includes(name));
        await page.click(tab('Competitions'));
        return {body, drawer: classes(panelOf(tab('Competitions'))).filter((name) => !before.drawer.includes(name))};
    """)
    for names in added.values():
        assert len(names) == 1
        assert re.search(rf"\.{re.escape(names[0])}\b", BASE_CSS), names


@pytest.mark.parametrize("width, opens", [(767, "inspector"), (900, "dialog"), (1280, "inspector")])
def test_a_hero_match_opens_in_the_inspector_or_a_dialog(width, opens):
    """Between phone and desktop widths there is no room for the inspector."""
    result = _home("""
        await page.click(page.byText('Tactical Breakdown ›'));
        const shows = (element) => page.text(element).includes('Ajax');
        return {
            inspector: shows(panelOf(tab('Inspector'))),
            dialog: shows(document.getElementById('modal-details-container')),
            tab: window.innerWidth < 768 ? selected() : null,
        };
    """, width=width, feed=[match(1, "Ajax", "PSV", NOW + timedelta(hours=6))])
    assert result == {
        "inspector": opens == "inspector", "dialog": opens == "dialog", "tab": INSPECTOR if width < 768 else None}
