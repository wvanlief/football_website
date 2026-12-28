"""predeploy.py must leave the database at head, or stop the deploy and say why (#224).

Each run is a real ``python predeploy.py`` process against a temp SQLite file,
the way the Procfile starts it.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

import predeploy
from backend.database import Base
from backend.scripts.sync_production_db import sync_production_db

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ScriptDirectory.from_config(Config(str(predeploy.ALEMBIC_INI)))
HEAD = SCRIPT.get_current_head()
FIRST = SCRIPT.get_base()


def _url(db_path: Path) -> str:
    return "sqlite:///" + db_path.as_posix()


def _engine(db_path: Path):
    return create_engine(_url(db_path), poolclass=NullPool)


def _execute(db_path: Path, *statements: str) -> None:
    with _engine(db_path).begin() as db:
        for statement in statements:
            db.execute(text(statement))


def _predeploy(url: str, private_url: str | None = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "DATABASE_PUBLIC_URL": url,
        "DATABASE_URL": url if private_url is None else private_url,
        "PYTHONIOENCODING": "utf-8",
    }
    return subprocess.run(
        [sys.executable, "predeploy.py"],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


def _version(db_path: Path) -> str | None:
    with _engine(db_path).connect() as db:
        return MigrationContext.configure(db).get_current_revision()


def _schema(db_path: Path) -> dict:
    with _engine(db_path).connect() as db:
        return predeploy.describe_schema(db)


def _team_names(db_path: Path) -> list[str]:
    with _engine(db_path).connect() as db:
        return list(db.execute(text("SELECT name FROM teams ORDER BY id")).scalars())


@pytest.fixture(scope="module")
def templates(tmp_path_factory) -> Path:
    """Untracked databases, each holding one team: create_all's, and the first and head revisions'."""
    folder = tmp_path_factory.mktemp("templates")
    with _engine(folder / "create_all.db").begin() as db:
        Base.metadata.create_all(db)
    for name, revision in (("first", FIRST), ("head", HEAD)):
        with _engine(folder / f"{name}.db").begin() as db:
            predeploy.build_schema(db, SCRIPT, revision)
    for db_path in folder.glob("*.db"):
        _execute(db_path, "INSERT INTO teams (name, country_code) VALUES ('Benfica', 'PT')")
    return folder


@pytest.fixture
def database(templates, tmp_path):
    """Return a private copy of a template."""
    def copy(name: str) -> Path:
        return Path(shutil.copy(templates / f"{name}.db", tmp_path / f"{name}.db"))
    return copy


# --- Which revision an untracked database is stamped at ---

def test_create_all_database_is_stamped_at_head(database):
    """The original failure: it was stamped at revision 1 and the upgrade hit a duplicate column."""
    db_path = database("create_all")
    result = _predeploy(_url(db_path))

    assert result.returncode == 0, result.stderr
    assert _version(db_path) == HEAD
    assert _team_names(db_path) == ["Benfica"]


def test_revision_one_database_is_stamped_there_and_upgraded(database):
    db_path = database("first")
    result = _predeploy(_url(db_path))

    assert result.returncode == 0, result.stderr
    assert f"matches revision {FIRST}" in result.stdout
    assert _version(db_path) == HEAD
    assert _schema(db_path) == predeploy.expected_schema(SCRIPT, HEAD)
    assert _team_names(db_path) == ["Benfica"]


def test_empty_database_is_upgraded(tmp_path):
    db_path = tmp_path / "empty.db"
    result = _predeploy(_url(db_path))

    assert result.returncode == 0, result.stderr
    assert _version(db_path) == HEAD
    assert _schema(db_path) == predeploy.expected_schema(SCRIPT, HEAD)


@pytest.mark.parametrize("revision", [FIRST, HEAD])
def test_tracked_database_is_only_upgraded(tmp_path, revision):
    db_path = tmp_path / "tracked.db"
    with _engine(db_path).begin() as db:
        predeploy.build_schema(db, SCRIPT, revision)
        MigrationContext.configure(db).stamp(SCRIPT, revision)
    result = _predeploy(_url(db_path))

    assert result.returncode == 0, result.stderr
    assert "stamping" not in result.stdout
    assert _version(db_path) == HEAD
    assert _schema(db_path) == predeploy.expected_schema(SCRIPT, HEAD)


def test_unrecognised_schema_stops_and_is_left_alone(database):
    db_path = database("create_all")
    _execute(db_path, "ALTER TABLE teams DROP COLUMN logo_url", "CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    before = _schema(db_path)
    result = _predeploy(_url(db_path))

    assert result.returncode != 0
    assert "matches neither" in result.stderr
    assert "teams: missing column logo_url" in result.stderr
    assert "unexpected table notes" in result.stderr
    assert _version(db_path) is None
    assert _schema(db_path) == before


@pytest.mark.parametrize("change", [
    pytest.param("DROP INDEX ix_teams_api_id", id="unique rule gone"),
    pytest.param("ALTER TABLE teams ADD COLUMN nickname VARCHAR", id="column from newer models"),
    pytest.param("DROP TABLE fixture_dependencies", id="table missing"),
])
def test_a_schema_that_is_almost_head_is_not_stamped(database, change):
    db_path = database("head")
    _execute(db_path, change)
    with _engine(db_path).connect() as db, pytest.raises(predeploy.PredeployError, match="Nothing was changed"):
        predeploy.revision_to_stamp(db, SCRIPT)


@pytest.mark.parametrize("revision", [r.revision for r in SCRIPT.walk_revisions()][1:-1])
def test_a_revision_between_the_first_and_head_is_not_guessed(tmp_path, revision):
    with _engine(tmp_path / "between.db").begin() as db:
        predeploy.build_schema(db, SCRIPT, revision)
        with pytest.raises(predeploy.PredeployError):
            predeploy.revision_to_stamp(db, SCRIPT)


def test_harmless_differences_still_count_as_head(database):
    db_path = database("head")
    _execute(
        db_path,
        "DROP INDEX ix_fixtures_date_utc",
        "DROP INDEX ix_teams_api_id",
        "CREATE UNIQUE INDEX teams_api_id_key ON teams (api_id)",
        "ALTER TABLE players DROP COLUMN form_score",
        "ALTER TABLE players ADD COLUMN form_score DOUBLE DEFAULT 50.0",
    )
    with _engine(db_path).connect() as db:
        assert predeploy.revision_to_stamp(db, SCRIPT) == HEAD


# --- Failures stop the deploy ---

def test_failed_check_stops_before_the_upgrade(tmp_path):
    db_path = tmp_path / "broken.db"
    db_path.write_bytes(b"this is not a database file. " * 40)
    result = _predeploy(_url(db_path))

    assert result.returncode != 0
    assert "file is not a database" in result.stderr
    assert "Running database migrations" not in result.stdout


def test_failed_stamp_stops_before_the_upgrade(database):
    db_path = database("create_all")
    result = _predeploy(f"sqlite:///file:{db_path.as_posix()}?mode=ro&uri=true")

    assert result.returncode != 0
    assert "readonly database" in result.stderr
    assert "Running database migrations" not in result.stdout
    assert _version(db_path) is None


def test_failed_upgrade_exits_non_zero(database):
    db_path = database("head")
    _execute(
        db_path,
        "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)",
        "INSERT INTO alembic_version VALUES ('0123456789ab')",
    )
    result = _predeploy(_url(db_path))

    assert result.returncode != 0
    assert "Can't locate revision identified by '0123456789ab'" in result.stderr


@pytest.mark.parametrize("url", [
    pytest.param("postgresql://bob:s3cr%40t@127.0.0.1:1/app", id="unreachable server"),
    pytest.param("postgresql://bob:s3cr%40t@127.0.0.1:port/app", id="unreadable url"),
])
def test_errors_never_print_the_password(url):
    result = _predeploy(url)

    assert result.returncode != 0
    assert "ERROR: pre-deployment failed" in result.stderr
    assert "s3cr" not in result.stdout + result.stderr


def test_alembic_accepts_a_percent_encoded_password():
    """ConfigParser rejected the "%" and printed the whole URL in its error."""
    url = "postgresql://bob:s3cr%40t@127.0.0.1:1/app"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "current"],
        cwd=ROOT, env={**os.environ, "DATABASE_PUBLIC_URL": url, "DATABASE_URL": url},
        capture_output=True, text=True, timeout=120,
    )
    assert "invalid interpolation syntax" not in result.stderr
    assert "connection to server" in result.stderr
    assert "s3cr" not in result.stdout + result.stderr


# --- One database URL ---

def test_check_and_migration_use_the_same_database(database, tmp_path):
    """The check read DATABASE_URL while the migration ran on DATABASE_PUBLIC_URL."""
    public, private = database("create_all"), tmp_path / "private.db"
    result = _predeploy(_url(public), private_url=_url(private))

    assert result.returncode == 0, result.stderr
    assert _version(public) == HEAD
    assert not private.exists()


def test_database_url_is_used_when_there_is_no_public_url(database):
    db_path = database("create_all")
    # Empty rather than unset, so a developer's .env cannot fill it in.
    result = _predeploy("", private_url=_url(db_path))

    assert result.returncode == 0, result.stderr
    assert _version(db_path) == HEAD


# --- The migration lock ---

class _FakePostgres:
    """Answers pg_try_advisory_lock with the given results, the last one repeating."""
    dialect = SimpleNamespace(name="postgresql")

    def __init__(self, *answers: bool):
        self.answers = list(answers)
        self.asked = 0
        self.closed = False

    def connect(self):
        return self

    def execution_options(self, isolation_level):
        assert isolation_level == "AUTOCOMMIT"
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def execute(self, statement, parameters):
        assert "pg_try_advisory_lock" in str(statement)
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return SimpleNamespace(scalar=lambda: answer)


def test_lock_waits_for_the_other_container_then_continues(monkeypatch):
    monkeypatch.setattr(predeploy.time, "sleep", lambda _: None)
    postgres = _FakePostgres(False, False, True)
    with predeploy.migration_lock(postgres):
        assert postgres.asked == 3
        assert not postgres.closed, "the lock must be held while the migration runs"
    assert postgres.closed


def test_lock_wait_is_bounded(monkeypatch):
    monkeypatch.setenv(predeploy.LOCK_TIMEOUT_VAR, "0.05")
    monkeypatch.setattr(predeploy.time, "sleep", lambda _: None)
    postgres = _FakePostgres(False)
    with pytest.raises(predeploy.PredeployError, match="held the migration lock for 0.05 seconds"):
        with predeploy.migration_lock(postgres):
            pytest.fail("the migration ran without the lock")
    assert postgres.closed


# --- The local copy of production ---

def test_synced_local_copy_works_with_predeploy(database, tmp_path):
    """The sync rebuilt the tables at head but kept the old version row, so the next upgrade crashed."""
    source, local = database("head"), tmp_path / "local.db"
    with _engine(local).begin() as db:
        predeploy.build_schema(db, SCRIPT, FIRST)
        MigrationContext.configure(db).stamp(SCRIPT, FIRST)

    sync_production_db(_url(source), _url(local))
    assert _version(local) == HEAD
    result = _predeploy(_url(local))

    assert result.returncode == 0, result.stderr
    assert _team_names(local) == ["Benfica"]
    assert "alembic_version" not in inspect(_engine(source)).get_table_names()
