"""Run a whole frontend page in Node and let a test read what it shows.

The page's real HTML and scripts run on the small DOM in page_dom.js, so tests
assert on what a visitor sees (text, links, roles) and not on function or class
names. There is no CSS: check appearance in a browser.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
RUNNER = Path(__file__).with_name("page_dom.js")


def run_page(name: str, script: str, *, html: str | None = None, path: str = "/", now=None,
             width: int = 1280, fetch: dict | None = None, storage: dict | None = None):
    """Load ``frontend/<name>``, run ``script`` and return its value.

    ``script`` is the body of an async function: it sees the page's globals and
    ``page``, the helpers in page_dom.js. ``html`` replaces the file, ``now``
    freezes the page's clock and ``fetch`` maps a URL path to its JSON response.
    The visitor's time zone is UTC.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to run the frontend pages")
    request = {
        "frontend": str(FRONTEND),
        "html": html or (FRONTEND / name).read_text(encoding="utf-8"),
        "script": script,
        "path": path,
        "now": now.isoformat() if now else None,
        "width": width,
        "fetch": {"/api/competitions": [], **(fetch or {})},
        "storage": storage or {},
    }
    result = subprocess.run(
        [node, str(RUNNER)], input=json.dumps(request), capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "TZ": "UTC"}, check=False, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def team(name: str, **fields) -> dict:
    return {"name": name, "elo": 1800, "logo_url": "/static/badges/default.png", **fields}


def match(match_id: int, home, away, kickoff, *, score: float = 60, **fields) -> dict:
    """A match as the API sends it. ``home`` and ``away`` are names or teams."""
    return {
        "id": match_id,
        "date": kickoff.isoformat(),
        "status": "Scheduled",
        "score": None,
        "stage": "League Phase",
        "competition_name": "Premier League",
        "home_team": team(home) if isinstance(home, str) else home,
        "away_team": team(away) if isinstance(away, str) else away,
        "odds": {"home": 2.0, "draw": 3.0, "away": 4.0},
        "watchability": {"overall": score, "competitiveness": 50, "odds": 50, "form": 50, "narrative": 50},
        "reasons": [],
        **fields,
    }
