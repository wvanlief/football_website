"""Every session the app opens comes from backend.database.open_session (#231).

tests/conftest.py replaces the factory behind it for each test, so code that
opens its own session works on the test database and never on a real one.
"""
import json
import runpy
import shutil
import sys
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path

import pytest

from backend.database import Fixture, TournamentTeam, get_db
from backend.scripts import stamp_nations_league_groups as stamp_script
from backend.services import hygiene
from tests import factories

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICES = REPO_ROOT / "backend" / "services"


def test_only_database_and_conftest_name_the_session_factory():
    """A module that imports the factory by name keeps the real one when a test replaces it."""
    allowed = {REPO_ROOT / "backend/database.py", REPO_ROOT / "tests/conftest.py", Path(__file__).resolve()}
    sources = [path for folder in ("backend", "tests") for path in (REPO_ROOT / folder).rglob("*.py")]
    assert allowed < set(sources)
    assert [str(p) for p in sources if p not in allowed and "SessionLocal" in p.read_text(encoding="utf-8")] == []


def test_get_db_opens_and_closes_a_session_on_the_test_database(db_session, test_engine):
    dependency = get_db()
    db = next(dependency)
    assert db is not db_session
    assert db.get_bind() is test_engine
    assert db.query(TournamentTeam).count() == 0 and db.in_transaction()
    dependency.close()
    assert not db.in_transaction()


def test_a_session_without_the_schema_fixture_finds_no_tables():
    db = next(get_db())
    with pytest.raises(Exception, match="no such table"):
        db.query(TournamentTeam).count()
    db.close()


@pytest.fixture
def upcoming_match(db_session):
    league = factories.tournament(db_session, factories.league(db_session))
    match = factories.fixture(
        db_session, league, factories.team(db_session, "Arsenal"), factories.team(db_session, "Chelsea"),
        kickoff=datetime.now(timezone.utc) + timedelta(days=2),
    )
    db_session.commit()
    return match


def _run_as_script(monkeypatch, path, *args):
    monkeypatch.setattr(sys, "argv", [str(path), *args])
    monkeypatch.setattr(sys, "path", list(sys.path))
    runpy.run_path(str(path), run_name="__main__")


def test_feed_builder_script_reads_the_test_database(upcoming_match, monkeypatch, tmp_path):
    # The script writes to ../data next to itself, so run a copy from a temp folder.
    (tmp_path / "services").mkdir()
    script = shutil.copy(SERVICES / "feed_builder.py", tmp_path / "services")
    _run_as_script(monkeypatch, script)
    feed = json.loads((tmp_path / "data" / "fixtures_feed_cache.json").read_text(encoding="utf-8"))
    assert [row["id"] for row in feed["fixtures"]] == [upcoming_match.id]


def test_updater_script_reads_the_test_database(upcoming_match, monkeypatch, capsys):
    """Two days before kickoff the live poll finds no match in play. Without tables it would crash."""
    _run_as_script(monkeypatch, SERVICES / "updater.py", "--live")
    assert '"status": "skipped"' in capsys.readouterr().out


def test_hygiene_script_reports_on_the_test_database(db_session, upcoming_match, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(hygiene, "REPORT_PATH", tmp_path / "report.json")
    twin = Fixture(tournament_id=upcoming_match.tournament_id, home_team_id=upcoming_match.home_team_id,
                   away_team_id=upcoming_match.away_team_id, date_utc=upcoming_match.date_utc, stage="League Phase")
    db_session.add(twin)
    db_session.commit()
    hygiene.main()
    report = json.loads(capsys.readouterr().out)
    assert len(report["duplicate_fixtures"]) == 1
    assert json.loads((tmp_path / "report.json").read_text(encoding="utf-8")) == report


@pytest.mark.parametrize("args, stamped", [([], 0), (["--execute"], 54)])
def test_nations_league_script_stamps_the_test_database(db_session, monkeypatch, args, stamped):
    league = factories.tournament(db_session, factories.league(
        db_session, "UEFA Nations League", type="International", format_engine="nations_league"))
    for teams in stamp_script.GROUPS.values():
        rows = [factories.team(db_session, name) for name in teams]
        for row in rows:
            factories.membership(db_session, league, row)
        for home, away in combinations(rows, 2):
            factories.fixture(db_session, league, home, away)
    db_session.commit()
    monkeypatch.setattr(sys, "argv", ["stamp_nations_league_groups", *args])
    with pytest.raises(SystemExit) as stopped:
        stamp_script.main()
    assert stopped.value.code == 0
    assert db_session.query(TournamentTeam).filter(TournamentTeam.division.isnot(None)).count() == stamped
