"""The side inspector shows only numbers the fixture carries (issue #221).

Before the fix every match showed "Implied Probabilities 42/28/30", two invented
drivers ("xG > 2.4", "ELO < 50") when it had no reasons, and fallback odds
2.14/4.20/4.04 under a "Live Bookmaker Odds" heading.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

APP_JS = Path("frontend/js/app.js").read_text(encoding="utf-8")
SHARED_JS = Path("frontend/js/shared.js").read_text(encoding="utf-8")


def _extract_inspector() -> str:
    start = APP_JS.index("// Docked Side Inspector Panel Renderer")
    end = APP_JS.index("// Expose global filterMatchesByName")
    return APP_JS[start:end]


HARNESS_PRELUDE = r"""
const inspector = { innerHTML: '' };
const document = {
    getElementById: (id) => (id === 'proto-inspector' ? inspector : null),
    querySelectorAll: () => [],
};
const window = { innerWidth: 1280 };
function getRatingClass() { return 'average'; }
function isStopped() { return false; }
function getFlagUrl() { return '/static/badges/default.png'; }
""" + SHARED_JS[SHARED_JS.index("function formatElo"):SHARED_JS.index("/**\n * Returns the crest/flag URL")] \
    + SHARED_JS[SHARED_JS.index("function escapeHtml"):SHARED_JS.index("/**\n * Toast Notification Helper")]


def _render(match: dict) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to render the side inspector")
    harness = (
        HARNESS_PRELUDE
        + _extract_inspector()
        + "\nopenMatchInSideInspector("
        + json.dumps(match)
        + ", null);\nprocess.stdout.write(JSON.stringify(inspector.innerHTML));\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(harness)
        harness_path = handle.name
    try:
        result = subprocess.run([node, harness_path], capture_output=True, text=True, check=False)
    finally:
        Path(harness_path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr or "inspector harness failed")
    return json.loads(result.stdout)


def _match(**overrides) -> dict:
    match = {
        "id": 1,
        "competition_name": "UEFA Champions League",
        "competition_badge": "UCL",
        "stage": "Round of 16",
        "status": "Scheduled",
        "score": None,
        "home_team": {"name": "Home FC", "elo": 1800},
        "away_team": {"name": "Away FC", "elo": 1700},
        "odds": {"home": 1.5, "draw": 4.0, "away": 6.0},
        "watchability": {"overall": 70.0},
        "reasons": ["Well-matched clash: ELO difference is only 100 points."],
    }
    match.update(overrides)
    return match


def test_implied_probabilities_come_from_the_fixture_odds():
    """Original failure: 42/28/30 for every match, whatever its odds."""
    html = _render(_match())
    # 1/1.5, 1/4, 1/6 normalised by the overround: 61.5% / 23.1% / 15.4%.
    assert "Home Win: 62%" in html
    assert "Draw: 23%" in html
    assert "Away Win: 15%" in html
    assert "42%" not in html
    assert "28%" not in html
    assert "30%" not in html


def test_odds_are_not_labelled_live_bookmaker_odds():
    """Every stored price is an ELO-model estimate until #219 records a source."""
    html = _render(_match())
    assert "Live Bookmaker Odds" not in html
    assert "<strong>1.50</strong>" in html
    assert "<strong>4.00</strong>" in html
    assert "<strong>6.00</strong>" in html
    assert "ELO-model estimate" in html


def test_missing_odds_show_an_honest_empty_state():
    """No odds: no fallback prices and no probability bar."""
    for odds in (None, {"home": None, "draw": 3.1, "away": 2.4}, {"home": 0, "draw": 3.1, "away": 2.4}):
        html = _render(_match(odds=odds))
        assert "No odds available" in html
        for invented in ("2.14", "4.20", "4.04", "42%", "28%", "30%"):
            assert invented not in html
        assert "prob-bar" not in html
        assert "Implied Probabilities" not in html


def test_no_reasons_shows_no_invented_drivers():
    """Original failure: an empty reasons list rendered "xG > 2.4" and "ELO < 50"."""
    for reasons in ([], None):
        html = _render(_match(reasons=reasons))
        assert "xG" not in html
        assert "ELO Differential" not in html
        assert "fa-check" not in html
        assert "No watchability drivers recorded for this match." in html


def test_real_reasons_are_listed_as_drivers():
    """Adjacent case: stored reasons still render one driver each."""
    reasons = [
        "Local Rivalry: North London Derby clash!",
        "Gameweek 12 of 38 league clash.",
    ]
    html = _render(_match(reasons=reasons))
    for reason in reasons:
        assert f"<li><i class=\"fa-solid fa-check\"></i> {reason}</li>" in html
    assert "No watchability drivers recorded" not in html
