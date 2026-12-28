"""Execute the calendar month-grid builder (calendar.js) via Node.

Regression for #223: when a month ended on a Saturday, the six-week padding
continued the current month's day numbers, rendering cells such as "32-38"
(January and October 2026) and "29-42" (February 2026).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

import pytest

CALENDAR_JS = Path("frontend/js/calendar.js")
GRID_CELLS = 42  # six weeks, Sunday first, matching the calendar.html header


def _extract_grid_builder() -> str:
    src = CALENDAR_JS.read_text(encoding="utf-8")
    start = src.index("function getDaysInMonthGrid")
    end = src.index("function renderCalendar")
    return src[start:end]


def _eval_js(expression: str, tz: str | None = None):
    """Evaluate a JS expression next to getDaysInMonthGrid and return its JSON."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute the calendar grid builder")
    harness = (
        _extract_grid_builder()
        + "\nprocess.stdout.write(JSON.stringify(" + expression + "));\n"
    )
    env = dict(os.environ)
    if tz:
        env["TZ"] = tz
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(harness)
        harness_path = handle.name
    try:
        result = subprocess.run(
            [node, harness_path],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    finally:
        Path(harness_path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr or "calendar grid harness failed")
    return json.loads(result.stdout)


def _grid(year: int, month0: int) -> list[dict]:
    return _eval_js(f"getDaysInMonthGrid({year}, {month0})")


def _expected_grid(year: int, month0: int) -> list[dict]:
    """Six consecutive real weeks starting on the Sunday on or before the 1st."""
    first = date(year, month0 + 1, 1)
    start = first - timedelta(days=(first.weekday() + 1) % 7)  # Python: Mon=0 .. Sun=6
    cells = []
    for offset in range(GRID_CELLS):
        day = start + timedelta(days=offset)
        cells.append(
            {
                "dayNumber": day.day,
                "month": day.month - 1,
                "year": day.year,
                "isCurrentMonth": (day.year, day.month) == (year, month0 + 1),
            }
        )
    return cells


def _labels(cells: list[dict]) -> list[int]:
    return [cell["dayNumber"] for cell in cells]


@pytest.mark.parametrize(
    ("year", "month0"),
    [(2026, 0), (2026, 9)],
    ids=["jan-2026", "oct-2026"],
)
def test_31_day_month_ending_saturday_pads_with_next_month(year, month0):
    """Original failure: 31-day months starting Thursday rendered cells 32-38."""
    grid = _grid(year, month0)
    assert len(grid) == GRID_CELLS
    assert max(_labels(grid)) <= 31
    tail = grid[-7:]
    assert _labels(tail) == [1, 2, 3, 4, 5, 6, 7]
    assert all(cell["month"] == month0 + 1 and not cell["isCurrentMonth"] for cell in tail)
    assert grid == _expected_grid(year, month0)


def test_january_2026_leading_cells_are_december_2025():
    grid = _grid(2026, 0)
    assert grid[:4] == [
        {"dayNumber": d, "month": 11, "year": 2025, "isCurrentMonth": False}
        for d in (28, 29, 30, 31)
    ]


def test_february_2026_pads_with_march_not_days_29_to_42():
    """Original failure: 28-day Feb 2026 (starts Sunday) rendered cells 29-42."""
    grid = _grid(2026, 1)
    assert len(grid) == GRID_CELLS
    current = [cell for cell in grid if cell["isCurrentMonth"]]
    assert _labels(current) == list(range(1, 29))
    assert _labels(grid[28:]) == list(range(1, 15))
    assert all(cell["month"] == 2 and cell["year"] == 2026 for cell in grid[28:])
    assert grid == _expected_grid(2026, 1)


def test_leap_february_2028_has_29_days():
    grid = _grid(2028, 1)
    assert len(grid) == GRID_CELLS
    current = [cell for cell in grid if cell["isCurrentMonth"]]
    assert _labels(current) == list(range(1, 30))
    assert _labels(grid[:2]) == [30, 31]  # Feb 1 2028 is a Tuesday
    assert grid == _expected_grid(2028, 1)


def test_month_starting_on_sunday_has_no_leading_padding():
    """March 2026 starts on the grid's first weekday (Sunday)."""
    grid = _grid(2026, 2)
    assert grid[0] == {"dayNumber": 1, "month": 2, "year": 2026, "isCurrentMonth": True}
    assert _labels(grid[31:]) == list(range(1, 12))
    assert all(cell["month"] == 3 for cell in grid[31:])
    assert grid == _expected_grid(2026, 2)


def test_december_2026_trailing_cells_roll_into_next_year():
    grid = _grid(2026, 11)
    assert grid[-1]["year"] == 2027
    assert grid[-1]["month"] == 0
    assert grid == _expected_grid(2026, 11)


@pytest.mark.parametrize("tz", ["UTC", "America/Santiago"])
def test_every_month_is_six_real_weeks_regardless_of_host_timezone(tz):
    """Each cell is a real date, consecutive from a Sunday, in any host time zone.

    America/Santiago switches DST at midnight, which breaks local-midnight Date
    arithmetic on hosts in that zone.
    """
    months = [(year, month0) for year in (2025, 2026, 2027, 2028) for month0 in range(12)]
    grids = _eval_js(
        json.dumps(months) + ".map(([y, m]) => getDaysInMonthGrid(y, m))",
        tz=tz,
    )
    for (year, month0), grid in zip(months, grids, strict=True):
        assert grid == _expected_grid(year, month0), (year, month0)
