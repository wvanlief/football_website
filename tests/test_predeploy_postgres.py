"""predeploy.py against a real Postgres server, the database production uses (#224).

Runs only when TEST_POSTGRES_URL is set, as in CI. Its role must be allowed to
create databases: every test gets a new database and drops only that one.
"""
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

import predeploy
from backend import database
from backend.database import Base

SERVER_URL = os.getenv("TEST_POSTGRES_URL", "").replace("postgres://", "postgresql://", 1)
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason="needs a Postgres server: set TEST_POSTGRES_URL (CI does)"
)

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ScriptDirectory.from_config(Config(str(predeploy.ALEMBIC_INI)))
HEAD = SCRIPT.get_current_head()
FIRST = SCRIPT.get_base()


@pytest.fixture
def postgres():
    """An engine on a new, empty database."""
    name = f"predeploy_test_{uuid.uuid4().hex}"
    server = create_engine(SERVER_URL, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(SERVER_URL).set(database=name), poolclass=NullPool)
    try:
        yield engine
    finally:
        with server.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


def _start(engine, *command: str, **env: str) -> subprocess.Popen:
    url = engine.url.render_as_string(hide_password=False)
    return subprocess.Popen(
        [sys.executable, *command],
        cwd=ROOT,
        env={**os.environ, "DATABASE_PUBLIC_URL": url, "DATABASE_URL": url, "PYTHONIOENCODING": "utf-8", **env},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    )


def _finish(process: subprocess.Popen) -> tuple[int, str]:
    try:
        output, _ = process.communicate(timeout=120)
    finally:
        process.kill()
    return process.returncode, output


def _predeploy(engine, **env: str) -> tuple[int, str]:
    return _finish(_start(engine, "predeploy.py", **env))


def _version(engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def _schema(engine) -> dict:
    with engine.connect() as connection:
        return predeploy.describe_schema(connection)


def test_fresh_database_is_upgraded_to_head(postgres, monkeypatch):
    code, output = _predeploy(postgres)

    assert code == 0, output
    assert _version(postgres) == HEAD
    assert _schema(postgres) == predeploy.expected_schema(SCRIPT, HEAD)
    monkeypatch.setattr(database, "engine", postgres)
    database.check_schema()


@pytest.mark.parametrize("revision", [FIRST, HEAD])
def test_tracked_database_is_only_upgraded(postgres, revision):
    """Production's path."""
    with postgres.begin() as connection:
        predeploy.build_schema(connection, SCRIPT, revision)
        MigrationContext.configure(connection).stamp(SCRIPT, revision)
        connection.execute(text("INSERT INTO teams (name, country_code) VALUES ('Benfica', 'PT')"))
    code, output = _predeploy(postgres)

    assert code == 0, output
    assert "stamping" not in output
    assert _version(postgres) == HEAD
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT name FROM teams")).scalars().all() == ["Benfica"]


def test_untracked_create_all_database_is_stamped_at_head(postgres):
    with postgres.begin() as connection:
        Base.metadata.create_all(connection)
    code, output = _predeploy(postgres)

    assert code == 0, output
    assert f"matches revision {HEAD}" in output
    assert _version(postgres) == HEAD


def test_untracked_revision_one_database_is_upgraded_from_there(postgres):
    with postgres.begin() as connection:
        predeploy.build_schema(connection, SCRIPT, FIRST)
    code, output = _predeploy(postgres)

    assert code == 0, output
    assert f"matches revision {FIRST}" in output
    assert _version(postgres) == HEAD


def test_two_predeploys_started_together_both_succeed(postgres):
    first, second = _start(postgres, "predeploy.py"), _start(postgres, "predeploy.py")
    results = [_finish(first), _finish(second)]

    assert [code for code, _ in results] == [0, 0], results
    assert _version(postgres) == HEAD


def test_a_lock_that_stays_held_fails_the_deploy_and_changes_nothing(postgres):
    with postgres.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": predeploy.LOCK_KEY})
        code, output = _predeploy(postgres, **{predeploy.LOCK_TIMEOUT_VAR: "2"})

    assert code != 0
    assert "held the migration lock for 2 seconds" in output
    assert inspect(postgres).get_table_names() == []

    code, output = _predeploy(postgres)
    assert code == 0, output


def test_refused_downgrade_rolls_back_the_whole_command(postgres):
    assert _predeploy(postgres)[0] == 0
    with postgres.begin() as connection:
        connection.execute(text("INSERT INTO competitions (id, name, type) VALUES (1, 'World Cup', 'International')"))
        connection.execute(text("INSERT INTO tournaments (id, competition_id, season_name) VALUES (1, 1, '2026')"))
        connection.execute(text(
            "INSERT INTO fixtures (tournament_id, date_utc, stage, home_team_placeholder) "
            "VALUES (1, '2026-07-19', 'Final', 'Winner SF1')"
        ))
    code, output = _finish(_start(postgres, "-m", "alembic", "downgrade", "7fa565bb1f2c"))

    assert code != 0
    assert "1 row(s) in fixtures have no home or away team" in output
    assert _version(postgres) == HEAD
    assert _schema(postgres) == predeploy.expected_schema(SCRIPT, HEAD)
