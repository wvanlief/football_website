"""Pages render a fixture with no odds or no score without inventing one (#246).

``odds: null`` in the payload would throw in any card that reads
``match.odds.home`` and leave the rest of its column blank, so each card builder
runs here with shared.js, in the order the pages load them.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

JS = Path("frontend/js")

# Enough DOM to run shared.js, calendar.js and the card builders.
FAKE_DOM = r"""
const ready = [];
const elements = {};
function makeElement() {
    let html = '';
    return {
        get innerHTML() { return html; },
        set innerHTML(value) { html = value; this.children = []; },
        textContent: '', className: '', children: [], attributes: {}, listeners: {}, style: {},
        classList: { add() {}, remove() {}, toggle() {} },
        setAttribute(name, value) { this.attributes[name] = value; },
        getAttribute(name) { return this.attributes[name]; },
        addEventListener(type, fn) { this.listeners[type] = fn; },
        appendChild(child) { this.children.push(child); },
        querySelector() { return makeElement(); },
        querySelectorAll() { return []; },
    };
}
globalThis.window = globalThis;
window.addEventListener = () => {};
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.document = {
    getElementById: (id) => (elements[id] = elements[id] || makeElement()),
    createElement: makeElement,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: (type, fn) => ready.push(fn),
};
"""


def _run_js(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to render the pages")
    source = FAKE_DOM + (JS / "shared.js").read_text(encoding="utf-8") + "\n" + script
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(source)
        path = handle.name
    try:
        result = subprocess.run([node, path], capture_output=True, text=True, encoding="utf-8", check=False)
    finally:
        Path(path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr or "page harness failed")
    return json.loads(result.stdout)


def _match(fixture_id=1, **overrides) -> dict:
    match = {
        "id": fixture_id,
        "competition_name": "Copa del Rey",
        "competition_badge": "",
        "stage": "Round of 16",
        "status": "Scheduled",
        "score": None,
        "date": "2026-10-10T15:00:00+00:00",
        "formatted_time": "15:00",
        "formatted_date": "October 10, 2026",
        "home_team": {"name": f"Home {fixture_id}", "elo": 1800},
        "away_team": {"name": f"Away {fixture_id}", "elo": 1700},
        "odds": {"home": 1.5, "draw": 4.0, "away": 6.0},
        "watchability": {
            "overall": 70.0, "competitiveness": 81.0, "odds": 50.0, "form": 62.0, "narrative": 0.0,
        },
        "reasons": [],
    }
    match.update(overrides)
    return match


# page -> (first line of its card builder, first line after it, how to render a list)
CARD_BUILDERS = {
    "app": ("function renderColumn(", "// Docked Side Inspector",
            "const box = makeElement(); renderColumn(box, matches); const cards = box.children;"),
    "team": ("function renderSchedule(", None,
             "const teamMatchesContainer = makeElement(); renderSchedule(matches);"
             " const cards = teamMatchesContainer.children;"),
    "group": ("function createMatchCard(", "function updateToggleButtonsUI",
              "const cards = matches.map((m) => createMatchCard(m));"),
    "recommended": ("function createMatchCard(", "// Toggle UI Styling Helper",
                    "const cards = matches.map((m) => createMatchCard(m));"),
}


def _render_cards(page: str, matches: list[dict]) -> list[str]:
    start_marker, end_marker, render = CARD_BUILDERS[page]
    source = (JS / f"{page}.js").read_text(encoding="utf-8")
    start = source.index(start_marker)
    end = source.index(end_marker, start) if end_marker else source.rindex("});")
    return _run_js(
        source[start:end]
        + f"\nconst matches = {json.dumps(matches)};\n{render}\n"
        + "process.stdout.write(JSON.stringify(cards.map((card) => card.innerHTML)));"
    )


@pytest.mark.parametrize("page", sorted(CARD_BUILDERS))
def test_a_card_without_odds_does_not_blank_the_list(page):
    """Reading ``odds.home`` on null threw, and no later card rendered."""
    without, with_odds = _render_cards(page, [_match(1, odds=None), _match(2)])

    assert "Home 1" in without
    assert "No odds available" in without
    assert "odds-val" not in without
    # Adjacent case: a priced fixture still shows its three prices.
    for price in ("1.50", "4.00", "6.00"):
        assert f'<span class="odds-val">{price}</span>' in with_odds
    assert "No odds available" not in with_odds


def _calendar_entries(matches: list[dict], recommended_only: bool = False) -> list[dict]:
    """Load the calendar page against a stubbed API and return its match entries."""
    click = "elements['toggle-watchability-filter'].listeners.click();" if recommended_only else ""
    return _run_js(
        (JS / "calendar.js").read_text(encoding="utf-8")
        + f"""
globalThis.fetch = async () => ({{ ok: true, json: async () => ({json.dumps(matches)}) }});
elements['timezone-select'] = Object.assign(makeElement(), {{ options: [], selectedIndex: 0 }});
ready.forEach((fn) => fn());
setTimeout(() => {{
    {click}
    const entries = elements['calendar-container'].children
        .flatMap((day) => day.children.flatMap((child) => child.children))
        .map((entry) => ({{ className: entry.className, title: entry.attributes.title, html: entry.innerHTML }}));
    process.stdout.write(JSON.stringify(entries));
}}, 50);
"""
    )


def _calendar_match(fixture_id, score):
    match = _match(fixture_id, watchability_score=score)
    del match["watchability"], match["odds"]
    return match


def test_calendar_entry_without_a_score_shows_no_rating():
    """A null score was classed and labelled "Skip"."""
    entries = _calendar_entries([_calendar_match(1, None), _calendar_match(2, 80.0), _calendar_match(3, 0.0)])

    assert len(entries) == 3
    unscored, must_watch, zero = entries
    assert unscored["className"] == "calendar-compact-match unrated"
    assert unscored["title"].startswith("Home 1 vs Away 1 (")
    for text in ("Watchability", "Skip", "null", "NaN"):
        assert text not in unscored["title"] + unscored["html"]
    # Adjacent cases: real scores, including 0, keep their tier.
    assert must_watch["className"] == "calendar-compact-match must-watch"
    assert must_watch["title"].endswith("Watchability: Must Watch)")
    assert zero["className"] == "calendar-compact-match skip"
    assert zero["title"].endswith("Watchability: Skip)")


def test_calendar_recommended_filter_leaves_out_an_unscored_match():
    entries = _calendar_entries([_calendar_match(1, None), _calendar_match(2, 80.0)], recommended_only=True)
    assert [entry["title"].split(" (")[0] for entry in entries] == ["Home 2 vs Away 2"]


def test_match_modal_marks_a_missing_sub_score_instead_of_printing_null():
    match = _match(1)
    match["watchability"].update(competitiveness=None, odds=None)
    html = _run_js(
        f"openMatchDetails({json.dumps(match)}).then(() =>"
        " process.stdout.write(JSON.stringify(elements['modal-details-container'].innerHTML)));"
    )
    assert "null" not in html
    assert html.count("<span>N/A</span>") == 2
    # Adjacent case: stored sub-scores, including 0, still print.
    assert "<span>62%</span>" in html
    assert "<span>0%</span>" in html


@pytest.mark.parametrize("page", sorted(CARD_BUILDERS))
def test_a_card_marks_an_estimated_rating(page):
    """An unrated team showed a plain "ELO 1500", as if a provider had rated it (#32)."""
    estimated = {"name": "Santos", "elo": 1620, "elo_basis": "baseline"}
    rated = {"name": "Flamengo", "elo": 1500, "elo_basis": "provider"}
    (card,) = _render_cards(page, [_match(home_team=estimated, away_team=rated)])
    assert 'title="Estimate for the region: this team has no provider rating yet">ELO ~1620 est.</span>' in card
    assert '<span class="elo-val">ELO 1500</span>' in card


def test_ratings_without_a_basis_or_a_number():
    """An older feed has no elo_basis, and an open slot may have no rating at all."""
    shown = _run_js(
        "process.stdout.write(JSON.stringify(["
        "formatElo({elo: 1874}), eloTitle({elo: 1874}), eloHtml({elo: 1874}, 'x'), eloHtml({}, 'x'), formatElo(null)]));"
    )
    assert shown == ["1874", "", '<span class="x">ELO 1874</span>', "", ""]
