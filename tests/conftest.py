import os
import socket
import sys
import uuid
from pathlib import Path
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, StaticPool
from fastapi.testclient import TestClient

# Ensure root directory is always on sys.path
root_dir = str(Path(__file__).resolve().parent.parent)
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

# Set env variables BEFORE importing backend modules
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["DATABASE_PUBLIC_URL"] = "sqlite:///:memory:"
os.environ["TESTING"] = "True"
os.environ["ADMIN_TOKEN"] = "test-admin-token"

from backend import database
from backend.database import Base, get_db
from backend.main import app
from backend.services import feed_builder

_LOCAL_HOSTS = {None, "", "localhost", "127.0.0.1", "::1", "testserver"}
_real_getaddrinfo = socket.getaddrinfo


def _local_only_getaddrinfo(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else host
    if name not in _LOCAL_HOSTS:
        raise OSError(f"tests must not use the network: blocked a call to {name}")
    return _real_getaddrinfo(host, *args, **kwargs)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail any lookup of a real host at once, as if the machine were offline.

    A test that forgets to mock a provider would otherwise wait on its timeouts,
    spend its daily quota, and pass or fail with the provider's uptime.
    """
    monkeypatch.setattr(socket, "getaddrinfo", _local_only_getaddrinfo)


@pytest.fixture(autouse=True)
def private_feed_cache(tmp_path, monkeypatch):
    """Give each test its own feed file, absent at first, so tests run the cache path of production."""
    cache_path = tmp_path / "fixtures_feed_cache.json"
    monkeypatch.setattr(feed_builder, "CACHE_FILE_PATH", str(cache_path))
    monkeypatch.setattr(feed_builder, "_next_build_at", 0.0)
    return cache_path


@pytest.fixture(autouse=True)
def test_engine(monkeypatch):
    """This test's own in-memory database, where every session the app opens goes.

    It has no tables until ``db_session`` creates them, so code that opens a
    session in a test without that fixture fails instead of finding a database.
    """
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=engine))
    yield engine
    engine.dispose()


@pytest.fixture(scope="function")
def db_session(test_engine):
    """A session on a fresh schema in this test's database.

    Code under test that opens its own session shares this one's connection, and
    closing that session rolls the connection back: commit the rows it must see.
    """
    Base.metadata.create_all(bind=test_engine)
    db = database.open_session()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def postgres():
    """An engine on a new, empty Postgres database, dropped after the test.

    Needs TEST_POSTGRES_URL, as in CI, with a role that may create databases.
    """
    server_url = os.getenv("TEST_POSTGRES_URL", "").replace("postgres://", "postgresql://", 1)
    if not server_url:
        pytest.skip("needs a Postgres server: set TEST_POSTGRES_URL (CI does)")
    name = f"findfootball_test_{uuid.uuid4().hex}"
    server = create_engine(server_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(server_url).set(database=name), poolclass=NullPool)
    try:
        yield engine
    finally:
        with server.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


REPLICA_DB = Path(__file__).resolve().parent.parent / "football_games.db"


@pytest.fixture(scope="session")
def replica_db():
    """Read-only session against the local production SQLite replica."""
    if not REPLICA_DB.exists() or REPLICA_DB.stat().st_size == 0:
        pytest.skip("local production replica football_games.db is required")
    replica_engine = create_engine(
        "sqlite:///" + REPLICA_DB.resolve().as_posix(),
        connect_args={"check_same_thread": False},
    )
    ReplicaSession = sessionmaker(autocommit=False, autoflush=False, bind=replica_engine)
    db = ReplicaSession()
    try:
        yield db
    finally:
        db.close()
        replica_engine.dispose()


def replica_club(db, name: str):
    from backend.database import Team

    rows = db.query(Team).filter(Team.name == name).all()
    if not rows:
        pytest.fail(f"{name} is missing from the local production replica")
    clubs = [row for row in rows if (row.team_type or "") == "Club"] or rows
    with_key = [row for row in clubs if row.api_id is not None or row.logo_url]
    return with_key[0] if with_key else clubs[0]


def replica_badge_key(team) -> str | None:
    """Badge identity stored on the replica row, not a test-authored id."""
    if team.api_id is not None:
        return str(team.api_id)
    logo = team.logo_url or ""
    if "/static/badges/" in logo and not logo.endswith("default.png"):
        digits = "".join(ch for ch in logo.rsplit("/", 1)[-1] if ch.isdigit())
        return digits or None
    return None


@pytest.fixture(scope="function")
def client(db_session):
    """
    Yields a FastAPI TestClient that overrides get_db dependency.
    """
    def override_get_db():
        try:
            yield db_session
        finally:
            pass
            
    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()

