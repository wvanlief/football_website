"""The app never creates tables: it says what to run when the migrations have not (#224)."""
import asyncio

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

import predeploy
from backend import database
from backend.main import app, lifespan

SCRIPT = ScriptDirectory.from_config(Config(str(predeploy.ALEMBIC_INI)))


@pytest.fixture
def app_engine(tmp_path, monkeypatch):
    """Start the app outside test mode on an empty temp database, with the feed cache left alone."""
    engine = create_engine("sqlite:///" + (tmp_path / "app.db").as_posix(), poolclass=NullPool)
    monkeypatch.setenv("TESTING", "False")
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr("backend.main.load_precalculated_feed_cache", lambda: {"fixtures": []})
    return engine


def _start_app() -> str:
    async def _enter():
        async with lifespan(app):
            return "serving"
    return asyncio.run(_enter())


def _migrate(engine) -> None:
    with engine.begin() as connection:
        predeploy.build_schema(connection, SCRIPT, "head")


def test_app_refuses_to_start_without_a_schema(app_engine):
    """create_all used to build an unversioned schema here, which predeploy then stamped wrongly."""
    with pytest.raises(RuntimeError, match="python predeploy.py") as error:
        _start_app()
    assert "fixtures" in str(error.value)
    assert inspect(app_engine).get_table_names() == []


def test_app_starts_on_a_migrated_schema(app_engine, capsys):
    _migrate(app_engine)
    assert _start_app() == "serving"
    assert "WARNING" not in capsys.readouterr().out


def test_app_warns_about_a_missing_column_and_starts(app_engine, capsys):
    _migrate(app_engine)
    with app_engine.begin() as connection:
        connection.execute(text("ALTER TABLE teams DROP COLUMN logo_url"))
    assert _start_app() == "serving"
    output = capsys.readouterr().out
    assert "teams.logo_url" in output
    assert "python predeploy.py" in output
