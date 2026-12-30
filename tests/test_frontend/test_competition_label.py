"""Cards, inspector and filters use the fixture's real competition (issue #241).

The API used to drop the competition, so the badge code never ran and the
inspector header always read "Top League".
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

JS_DIR = Path("frontend/js")
APP_JS = (JS_DIR / "app.js").read_text(encoding="utf-8")
NAVIGATION_JS = (JS_DIR / "navigation.js").read_text(encoding="utf-8")
RECOMMENDED_JS = (JS_DIR / "recommended.js").read_text(encoding="utf-8")
SHARED_JS = (JS_DIR / "shared.js").read_text(encoding="utf-8")

# Just enough DOM to run the renderers: elements keep their attributes, their
# innerHTML and their click handlers. querySelector returns one stub per selector.
DOM_PRELUDE = r"""
class Element {
    constructor() {
        this.attributes = {}; this.innerHTML = ''; this.children = []; this.stubs = {};
        this.handlers = {}; this.style = {}; this.className = '';
        this.classList = { add() {}, remove() {}, contains() { return false; } };
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
    appendChild(child) { this.children.push(child); }
    addEventListener(type, handler) { this.handlers[type] = handler; }
    querySelector(selector) { return (this.stubs[selector] = this.stubs[selector] || new Element()); }
    querySelectorAll(selector) { return [this.querySelector(selector)]; }
    click() { this.handlers.click({ stopPropagation() {} }); }
}
const elements = { 'proto-inspector': new Element() };
let cards = [];
const document = {
    addEventListener() {},
    createElement: () => new Element(),
    getElementById: (id) => elements[id] || null,
    querySelectorAll: (selector) => (selector === '.match-card' ? cards : []),
};
const stored = {};
const localStorage = { setItem: (key, value) => { stored[key] = String(value); } };
const window = { innerWidth: 1280, location: { href: '' } };
"""


def _between(source: str, start: str, end: str) -> str:
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


RENDER_COLUMN = "let activeCompFilter = 'all';\n" + _between(
    APP_JS, "function renderColumn(", "// Expose global filterMatchesByName"
)
RECOMMENDED_CARD = _between(
    RECOMMENDED_JS, "function createMatchCard(", "// Toggle UI Styling Helper"
)
TEXT_FILTERS = APP_JS[APP_JS.index("window.filterMatchesByName = "):APP_JS.rindex("});")]
GEO_DATA = _between(NAVIGATION_JS, "const GEO_DATA = {", "const waterfallBar")


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to run the card renderers")
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write("\n".join([DOM_PRELUDE, SHARED_JS, body]))
        harness_path = handle.name
    try:
        result = subprocess.run(
            [node, harness_path], capture_output=True, text=True, encoding="utf-8", check=False
        )
    finally:
        Path(harness_path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr or "card harness failed")
    return json.loads(result.stdout)


def _match(**overrides) -> dict:
    match = {
        "id": 7,
        "tournament_id": 41,
        "competition_name": "Süper Lig",
        "competition_badge": "🇹🇷",
        "stage": "Regular Season",
        "group_name": None,
        "status": "Scheduled",
        "score": None,
        "formatted_time": "18:00",
        "formatted_date": "August 14, 2026",
        "home_team": {"name": "Home FC", "elo": 1800},
        "away_team": {"name": "Away FC", "elo": 1700},
        "odds": {"home": 1.5, "draw": 4.0, "away": 6.0},
        "watchability": {"overall": 70.0},
        "reasons": [],
    }
    match.update(overrides)
    return match


def _inspector_html(match: dict) -> str:
    return _run(
        RENDER_COLUMN
        + f"\nopenMatchInSideInspector({json.dumps(match)}, null);"
        + "\nprocess.stdout.write(JSON.stringify(elements['proto-inspector'].innerHTML));"
    )


def _home_card(match: dict) -> dict:
    return _run(
        RENDER_COLUMN
        + f"\nconst column = new Element();\nrenderColumn(column, [{json.dumps(match)}]);"
        + "\nconst card = column.children[0];"
        + "\nprocess.stdout.write(JSON.stringify({ html: card.innerHTML, attributes: card.attributes }));"
    )


def _recommended_html(match: dict) -> str:
    return _run(
        RECOMMENDED_CARD
        + f"\nprocess.stdout.write(JSON.stringify(createMatchCard({json.dumps(match)}).innerHTML));"
    )


def _all_html(match: dict) -> list[str]:
    return [_inspector_html(match), _home_card(match)["html"], _recommended_html(match)]


def test_inspector_shows_the_real_competition():
    html = _inspector_html(_match())
    assert "🇹🇷 Süper Lig</span>" in html
    assert "Top League" not in html


def test_missing_competition_shows_no_invented_label():
    """Original failure: a null name rendered "Top League"."""
    for html in _all_html(_match(competition_name=None, competition_badge="⚽")):
        assert "Top League" not in html
        assert "competition-badge" not in html
        assert "⚽" not in html
        assert "null" not in html


def test_missing_badge_falls_back_to_the_ball_icon():
    for html in _all_html(_match(competition_badge=None)):
        assert "⚽ Süper Lig</span>" in html
        assert "null" not in html


def test_competition_text_is_escaped():
    """The badge markup starts running with this change, so the name must not become HTML."""
    match = _match(competition_name='Cup "A" & <img src=x>', competition_badge="<b>x</b>")
    for html in _all_html(match):
        assert "<img src=x>" not in html
        assert "<b>x</b>" not in html
        assert 'title="Cup &quot;A&quot; &amp; &lt;img src=x&gt;"' in html


def test_home_card_carries_the_competition_and_region():
    card = _home_card(_match())
    assert card["attributes"]["data-competition"] == "Süper Lig"
    assert card["attributes"]["data-region"] == "Europe"

    card = _home_card(_match(competition_name="Brasileirão Série A"))
    assert card["attributes"]["data-competition"] == "Brasileirão Série A"
    assert card["attributes"]["data-region"] == "Americas"


def test_stage_and_team_clicks_store_the_tournament():
    renderers = {
        "home": RENDER_COLUMN + "\nconst make = (m) => { const c = new Element(); renderColumn(c, [m]); return c.children[0]; };",
        "recommended": RECOMMENDED_CARD + "\nconst make = (m) => createMatchCard(m);",
    }
    for page, renderer in renderers.items():
        clicks = _run(
            renderer
            + f"\nconst card = make({json.dumps(_match())});"
            + "\nconst clicks = ['.stage-tag', '.clickable-team'].map((selector) => {"
            + "\n    delete stored['findfootball-tournament-id'];"
            + "\n    card.querySelector(selector).click();"
            + "\n    return stored['findfootball-tournament-id'];"
            + "\n});"
            + "\nprocess.stdout.write(JSON.stringify(clicks));"
        )
        assert clicks == ["41", "41"], page


def test_country_chips_follow_the_competition_now_in_the_card_text():
    """Card text now holds the competition name, which the country chips match on.

    Brazil's "serie a" keyword would have pulled in every Italian league match.
    """
    names = ["Serie A", "Brasileirão Série A", "Liga Profesional Argentina", "Premier League"]
    shown = _run(
        TEXT_FILTERS
        + "\n"
        + GEO_DATA
        + f"\nconst names = {json.dumps(names)};"
        + "\nconst shown = {};"
        + "\n[...GEO_DATA.europe.countries, ...GEO_DATA.americas.countries].forEach((country) => {"
        + "\n    cards = names.map((name) => ({ style: {}, textContent: `Play-offs ⚽ ${name} Home FC Away FC` }));"
        + "\n    window.filterMatchesByKeywords(country.keywords);"
        + "\n    shown[country.id] = names.filter((_, i) => cards[i].style.display !== 'none');"
        + "\n});"
        + "\nprocess.stdout.write(JSON.stringify(shown));"
    )
    assert shown["brazil"] == ["Brasileirão Série A"]
    assert shown["italy"] == ["Serie A"]
    assert shown["argentina"] == ["Liga Profesional Argentina"]
    assert shown["england"] == ["Premier League"]
