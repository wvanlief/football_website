"""A database built by Alembic alone must serve the models (#215), and unsafe
downgrades must refuse before they change anything (#224).

Each test runs ``python -m alembic`` in a subprocess against a temp SQLite
file, the way predeploy.py runs migrations. The URL goes in through
DATABASE_URL and DATABASE_PUBLIC_URL, so the in-memory test database that
conftest.py configures is never touched.
"""
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from backend.database import Base, Team
from predeploy import build_schema

ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = ROOT / "alembic.ini"
SCRIPT = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
LOGO_URL_REVISION = "5f5b152e98b9"
NULLABLE_TEAMS_REVISION = "4375071e371a"
MULTI_TOURNAMENT_REVISION = "4bb60ab74106"
ELO_BASIS_REVISION = "c3a91e5d7b24"


def _url(db_path: Path) -> str:
    return "sqlite:///" + db_path.as_posix()


def _run_alembic(db_path: Path, *args: str, ini: Path = ALEMBIC_INI) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["DATABASE_URL"] = _url(db_path)
    env["DATABASE_PUBLIC_URL"] = _url(db_path)
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ini), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def _alembic(db_path: Path, *args: str, ini: Path = ALEMBIC_INI) -> None:
    result = _run_alembic(db_path, *args, ini=ini)
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    )


def _revision_before(revision: str) -> str:
    return SCRIPT.get_revision(revision).down_revision


def _revision_before_logo_url() -> str:
    return _revision_before(LOGO_URL_REVISION)


@contextmanager
def _session(db_path: Path):
    engine = create_engine(_url(db_path))
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _schema(db_path: Path) -> dict:
    """Tables, columns, indexes, unique constraints and foreign keys, comparable across rebuilds."""
    engine = create_engine(_url(db_path))
    try:
        insp = inspect(engine)
        return {
            table: {
                "columns": [(c["name"], str(c["type"]), c["nullable"]) for c in insp.get_columns(table)],
                "indexes": sorted(
                    (i["name"], tuple(i["column_names"]), bool(i["unique"])) for i in insp.get_indexes(table)
                ),
                "uniques": sorted((u["name"], tuple(u["column_names"])) for u in insp.get_unique_constraints(table)),
                "foreign_keys": sorted(
                    (tuple(f["constrained_columns"]), f["referred_table"], tuple(f["referred_columns"]))
                    for f in insp.get_foreign_keys(table)
                ),
            }
            for table in insp.get_table_names()
            if table != "alembic_version"
        }
    finally:
        engine.dispose()


def _alembic_version(db_path: Path) -> str:
    with _session(db_path) as db:
        return db.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


@pytest.fixture(scope="module")
def head_db(tmp_path_factory) -> Path:
    db_path = tmp_path_factory.mktemp("alembic_head") / "fresh.db"
    _alembic(db_path, "upgrade", "head")
    return db_path


def test_upgrade_head_builds_a_schema_that_serves_team_queries(head_db):
    """The original failure: a fresh migrated DB raised 'no such column: teams.logo_url'."""
    crest = "https://crests.football-data.org/57.png"
    with _session(head_db) as db:
        db.add(Team(name="Arsenal", country_code="GB", team_type="Club", logo_url=crest))
        db.commit()
        team = db.query(Team).filter(Team.name == "Arsenal").one()
        assert team.logo_url == crest
        assert team.badge_url == crest


def test_upgrade_head_has_every_column_the_models_declare(head_db):
    migrated = _schema(head_db)
    missing = {
        table.name: sorted({c.name for c in table.columns} - {name for name, _, _ in migrated[table.name]["columns"]})
        for table in Base.metadata.sorted_tables
        if table.name in migrated
    }
    assert sorted(set(Base.metadata.tables) - set(migrated)) == []
    assert {table: cols for table, cols in missing.items() if cols} == {}


def test_migrations_and_models_describe_the_same_schema(head_db):
    """Nothing calls create_all at startup any more, so a model change needs its migration."""
    engine = create_engine(_url(head_db))
    with engine.connect() as db:
        assert compare_metadata(MigrationContext.configure(db), Base.metadata) == []
    engine.dispose()


def test_upgrade_keeps_logo_url_that_create_all_already_added(tmp_path):
    """Production got teams.logo_url from create_all and was stamped; the migration must not fail there."""
    db_path = tmp_path / "create_all.db"
    engine = create_engine(_url(db_path))
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        db.add(Team(name="Club Brugge KV", team_type="Club", api_id=569, logo_url="/static/badges/569.png"))
        db.commit()
    engine.dispose()

    _alembic(db_path, "stamp", _revision_before_logo_url())
    _alembic(db_path, "upgrade", LOGO_URL_REVISION)

    assert _alembic_version(db_path) == LOGO_URL_REVISION
    with _session(db_path) as db:
        assert db.query(Team).one().logo_url == "/static/badges/569.png"


def test_logo_url_migration_downgrades_and_upgrades_again(tmp_path):
    db_path = tmp_path / "round_trip.db"
    previous = _revision_before_logo_url()
    _alembic(db_path, "upgrade", previous)
    with _session(db_path) as db:
        db.execute(text("INSERT INTO teams (name, team_type, api_id, elo) VALUES ('Benfica', 'Club', 211, 1800)"))
        db.commit()
    schema_before = _schema(db_path)

    _alembic(db_path, "upgrade", "head")
    _alembic(db_path, "downgrade", previous)

    # The SQLite batch rebuild restores the earlier teams table, its indexes and the rows.
    assert _schema(db_path) == schema_before
    with _session(db_path) as db:
        assert db.execute(text("SELECT name, api_id, elo FROM teams")).all() == [("Benfica", 211, 1800)]

    _alembic(db_path, "upgrade", "head")
    with _session(db_path) as db:
        team = db.query(Team).one()
        assert (team.name, team.api_id, team.logo_url) == ("Benfica", 211, None)


def _execute(db_path: Path, *statements: str) -> None:
    with _session(db_path) as db:
        for statement in statements:
            db.execute(text(statement))
        db.commit()


def _database_with_a_tournament(tmp_path: Path, revision: str) -> Path:
    db_path = tmp_path / f"{revision}.db"
    engine = create_engine(_url(db_path))
    with engine.begin() as db:
        build_schema(db, SCRIPT, revision)
        MigrationContext.configure(db).stamp(SCRIPT, revision)
    engine.dispose()
    _execute(
        db_path,
        "INSERT INTO competitions (id, name, type) VALUES (1, 'World Cup', 'International')",
        "INSERT INTO tournaments (id, competition_id, season_name) VALUES (1, 1, '2022'), (2, 1, '2026')",
        "INSERT INTO teams (id, name, country_code) VALUES (1, 'Arsenal', 'GB'), (2, 'Benfica', 'PT')",
    )
    return db_path


def _add_fixture(db_path: Path, tournament_id: int, home: str, away: str, api_id: str) -> None:
    _execute(
        db_path,
        "INSERT INTO fixtures (tournament_id, home_team_id, away_team_id, date_utc, stage, api_id) "
        f"VALUES ({tournament_id}, {home}, {away}, '2026-07-19', 'Final', {api_id})",
    )


def _assert_downgrade_refused(db_path: Path, revision: str, *reasons: str) -> None:
    """The refusal gives its reasons and leaves the schema, the rows and the version as they were."""
    def snapshot():
        with _session(db_path) as db:
            rows = {t: db.execute(text(f"SELECT * FROM {t}")).all() for t in ("teams", "fixtures")}
        return _schema(db_path), rows, _alembic_version(db_path)

    before = snapshot()
    result = _run_alembic(db_path, "downgrade", _revision_before(revision))

    assert result.returncode != 0
    assert f"Cannot downgrade revision {revision}" in result.stderr
    for reason in reasons:
        assert reason in result.stderr
    assert snapshot() == before


def test_elo_basis_labels_existing_ratings_and_survives_a_round_trip(tmp_path):
    """1500 is indistinguishable from the default, so it starts as an estimate."""
    db_path = tmp_path / "elo_basis.db"
    previous = _revision_before(ELO_BASIS_REVISION)
    _alembic(db_path, "upgrade", previous)
    _execute(
        db_path,
        "INSERT INTO teams (name, elo, form_score) VALUES ('Rated', 1874, 68.7), ('Default', 1500, 50), ('Missing', NULL, 50)",
    )
    schema_before = _schema(db_path)
    query = "SELECT name, elo, form_score, elo_basis FROM teams ORDER BY id"

    _alembic(db_path, "upgrade", ELO_BASIS_REVISION)
    expected = [("Rated", 1874, 68.7, "provider"), ("Default", 1500, 50, "baseline"), ("Missing", 1500, 50, "baseline")]
    with _session(db_path) as db:
        assert [tuple(row) for row in db.execute(text(query))] == expected

    # A row written by code that does not know the column, and a refreshed baseline.
    _execute(
        db_path,
        "INSERT INTO teams (name, elo) VALUES ('Old Code', 1700)",
        "UPDATE teams SET elo = 1620, form_score = 56 WHERE name = 'Default'",
    )
    with _session(db_path) as db:
        assert db.execute(text("SELECT elo_basis FROM teams WHERE name = 'Old Code'")).scalar_one() == "baseline"
    _execute(db_path, "DELETE FROM teams WHERE name = 'Old Code'")

    _alembic(db_path, "downgrade", previous)
    assert _schema(db_path) == schema_before
    _alembic(db_path, "upgrade", ELO_BASIS_REVISION)
    with _session(db_path) as db:
        assert [tuple(row) for row in db.execute(text(query))] == expected


def test_downgrade_refuses_fixtures_that_wait_for_a_team(tmp_path):
    """The NOT NULL rebuild failed halfway and left _alembic_tmp_fixtures behind."""
    db_path = _database_with_a_tournament(tmp_path, NULLABLE_TEAMS_REVISION)
    _add_fixture(db_path, 2, "1", "2", "'100'")
    _add_fixture(db_path, 2, "1", "NULL", "'101'")
    _add_fixture(db_path, 2, "NULL", "NULL", "'102'")

    _assert_downgrade_refused(
        db_path, NULLABLE_TEAMS_REVISION, "2 row(s) in fixtures have no home or away team"
    )


def test_downgrade_restores_required_teams_when_every_fixture_has_both(tmp_path):
    db_path = _database_with_a_tournament(tmp_path, NULLABLE_TEAMS_REVISION)
    _add_fixture(db_path, 2, "1", "2", "'100'")
    previous = _revision_before(NULLABLE_TEAMS_REVISION)
    _alembic(db_path, "downgrade", previous)

    assert _alembic_version(db_path) == previous
    nullable = {name: null for name, _, null in _schema(db_path)["fixtures"]["columns"]}
    assert (nullable["home_team_id"], nullable["away_team_id"]) == (False, False)
    with _session(db_path) as db:
        assert db.execute(text("SELECT home_team_id, away_team_id FROM fixtures")).all() == [(1, 2)]


def test_downgrade_refuses_repeated_team_names_and_provider_ids(tmp_path):
    """The unique index failed after the standings columns were already dropped."""
    db_path = _database_with_a_tournament(tmp_path, MULTI_TOURNAMENT_REVISION)
    _execute(db_path, "INSERT INTO teams (id, name, country_code) VALUES (3, 'Arsenal', 'AR')")
    _add_fixture(db_path, 1, "1", "2", "'100'")
    _add_fixture(db_path, 2, "1", "2", "'100'")

    _assert_downgrade_refused(
        db_path,
        MULTI_TOURNAMENT_REVISION,
        "2 row(s) in teams share their name",
        "2 row(s) in fixtures share their api_id",
    )


def test_downgrade_restores_the_unique_indexes_when_values_are_unique(tmp_path):
    db_path = _database_with_a_tournament(tmp_path, MULTI_TOURNAMENT_REVISION)
    # Several fixtures without a provider id are fine: NULL never repeats.
    for api_id in ("'100'", "NULL", "NULL"):
        _add_fixture(db_path, 2, "1", "2", api_id)
    previous = _revision_before(MULTI_TOURNAMENT_REVISION)
    _alembic(db_path, "downgrade", previous)

    assert _alembic_version(db_path) == previous
    schema = _schema(db_path)
    assert ("ix_teams_name", ("name",), True) in schema["teams"]["indexes"]
    assert ("ix_fixtures_api_id", ("api_id",), True) in schema["fixtures"]["indexes"]
    with _session(db_path) as db:
        assert db.execute(text("SELECT COUNT(*) FROM fixtures")).scalar_one() == 3


def test_autogenerated_migration_runs_on_sqlite(head_db, tmp_path):
    """Autogenerate drafted a plain ALTER COLUMN, which SQLite rejects."""
    db_path = Path(shutil.copy(head_db, tmp_path / "draft.db"))
    engine = create_engine(_url(db_path))
    with engine.begin() as db:
        # Make the database differ from the models in one nullability rule.
        ddl = db.execute(text("SELECT sql FROM sqlite_master WHERE name = 'players'")).scalar_one()
        assert "name VARCHAR NOT NULL" in ddl
        db.execute(text("DROP TABLE players"))
        db.execute(text(ddl.replace("name VARCHAR NOT NULL", "name VARCHAR")))
        db.execute(text("CREATE INDEX ix_players_id ON players (id)"))
    engine.dispose()

    # Draft into a copy of the scripts, so the repository gets no new revision file.
    ini = Path(shutil.copy(ALEMBIC_INI, tmp_path))
    shutil.copytree(ROOT / "alembic", tmp_path / "alembic", ignore=shutil.ignore_patterns("__pycache__"))
    _alembic(db_path, "revision", "--autogenerate", "-m", "draft", ini=ini)
    draft = next((tmp_path / "alembic" / "versions").glob("*_draft.py")).read_text(encoding="utf-8")
    assert "batch_alter_table('players'" in draft

    _alembic(db_path, "upgrade", "head", ini=ini)
    nullable = {name: null for name, _, null in _schema(db_path)["players"]["columns"]}
    assert nullable["name"] is False
