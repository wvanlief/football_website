"""A database built by Alembic alone must serve the models (#215).

Each test runs ``python -m alembic`` in a subprocess against a temp SQLite
file, the way predeploy.py runs migrations. The URL goes in through
DATABASE_URL and DATABASE_PUBLIC_URL, so the in-memory test database that
conftest.py configures is never touched.
"""
import os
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

ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = ROOT / "alembic.ini"
LOGO_URL_REVISION = "5f5b152e98b9"


def _url(db_path: Path) -> str:
    return "sqlite:///" + db_path.as_posix()


def _alembic(db_path: Path, *args: str) -> None:
    env = dict(os.environ)
    env["DATABASE_URL"] = _url(db_path)
    env["DATABASE_PUBLIC_URL"] = _url(db_path)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    )


def _revision_before_logo_url() -> str:
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    return script.get_revision(LOGO_URL_REVISION).down_revision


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
