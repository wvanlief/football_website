"""League-phase matrix: every match shows on both clubs' rows."""
from datetime import datetime, timezone

from tests.page import match, run_page, team

KICKOFF = datetime(2026, 9, 16, 19, 0, tzinfo=timezone.utc)


def _matrix(fixtures, *clubs):
    """The matrix as {(row club, column club): (cell text, tooltip)}, and the note below it."""
    standings = [
        team(name, played=1, won=0, drawn=0, lost=0, goal_difference=0, points=0, status="Active") for name in clubs]
    result = run_page("group.html", """
        await page.click(page.byText('Matrix View'));
        const table = document.querySelectorAll('table').find((each) => page.visible(each) && page.text(each).startsWith('vs'));
        const [header, ...rows] = table.querySelectorAll('tr').map((row) => row.childNodes);
        const clubs = header.slice(1).map((cell) => cell.title);
        return {
            cells: rows.flatMap(([club, ...cells]) => cells.map((cell, index) => [
                club.title, clubs[index], page.text(cell), cell.title])),
            note: page.text(table.parentNode).slice(page.text(table).length).trim(),
        };
    """, path="/group/standings", fetch={
        "/api/competitions": [{
            "id": 1, "name": "UEFA Champions League", "type": "Cup", "format_engine": "league_phase_knockout",
            "badge": "⭐", "tournaments": [{"id": 7, "status": "Active", "season_name": "2026/27"}],
        }],
        "/api/group/STANDINGS": {"standings": standings, "fixtures": fixtures},
        "/api/bracket": {"bracket": {"r32": []}},
    })
    return {(row, column): (text, title) for row, column, text, title in result["cells"]}, result["note"]


def test_league_phase_matrix_mirrors_away_fixtures_into_row():
    cells, note = _matrix([
        match(1, "Ajax", "PSV", KICKOFF, status="Finished", score=60) | {"score": "3 - 1"},
        match(2, "Porto", "Ajax", KICKOFF),
    ], "Ajax", "PSV", "Porto")
    assert cells == {
        ("Ajax", "Ajax"): ("", ""), ("PSV", "PSV"): ("", ""), ("Porto", "Porto"): ("", ""),
        ("Ajax", "PSV"): ("3 - 1", "Ajax vs PSV"),
        ("PSV", "Ajax"): ("@ 1 - 3", "PSV @ Ajax"),
        ("Porto", "Ajax"): ("16 Sep", "Porto vs Ajax"),
        ("Ajax", "Porto"): ("@ 16 Sep", "Ajax @ Porto"),
        ("PSV", "Porto"): ("—", ""), ("Porto", "PSV"): ("—", ""),
    }
    assert "Each fixture appears twice" in note and "@ marks the away side" in note


def test_a_return_match_is_not_replaced_by_the_mirror_of_the_first():
    first = match(1, "Ajax", "PSV", KICKOFF, status="Finished") | {"score": "3 - 1"}
    second = match(2, "PSV", "Ajax", KICKOFF, status="Finished") | {"score": "0 - 2"}
    for fixtures in ([first, second], [second, first]):
        cells, _note = _matrix(fixtures, "Ajax", "PSV")
        assert cells["Ajax", "PSV"] == ("3 - 1", "Ajax vs PSV")
        assert cells["PSV", "Ajax"] == ("0 - 2", "PSV vs Ajax")
