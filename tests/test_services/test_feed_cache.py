"""One feed file: built once when it is missing, never published empty, never rolled back."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base
from backend.routers import pages
from backend.services import feed_builder
from tests.factories import fixture, kickoff, league, team, tournament


@pytest.fixture
def builds(monkeypatch):
    """One entry per feed build that reads the database. Slow, so that concurrent requests overlap."""
    calls = []
    real = feed_builder.eligible_fixtures

    def counted(*args, **kwargs):
        calls.append(1)
        time.sleep(0.05)
        return real(*args, **kwargs)

    monkeypatch.setattr(feed_builder, "eligible_fixtures", counted)
    return calls


def _seed(db, with_match=True):
    tourney = tournament(db, league(db, "Cold Start"))
    home, away = team(db, "Cold Home"), team(db, "Cold Away")
    if with_match:
        fixture(db, tourney, home, away, kickoff=kickoff(1, base=datetime.now(timezone.utc)))
    db.commit()
    return tourney, home, away


def test_concurrent_first_requests_share_one_build(tmp_path, builds):
    engine = create_engine("sqlite:///" + (tmp_path / "app.db").as_posix(), connect_args={"timeout": 30})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        _seed(db)
    start = threading.Barrier(6)

    def request(_):
        with Session() as db:
            start.wait()
            return pages.get_index(db=db).body.decode()

    try:
        with ThreadPoolExecutor(6) as pool:
            bodies = list(pool.map(request, range(6)))
    finally:
        engine.dispose()

    assert len(builds) == 1
    assert all('"total_fixtures": 1' in body for body in bodies)


def test_nothing_to_publish_is_not_written_and_not_rebuilt_on_every_hit(
    client, db_session, builds, private_feed_cache, monkeypatch
):
    tourney, home, away = _seed(db_session, with_match=False)
    for path in ("/", "/", "/api/fixtures", "/api/fixtures/recommended"):
        assert client.get(path).status_code == 200
    assert len(builds) == 1
    assert not private_feed_cache.exists()

    match = fixture(db_session, tourney, home, away, kickoff=kickoff(1, base=datetime.now(timezone.utc)))
    db_session.commit()
    # As if the wait had passed.
    waited = feed_builder._next_build_at - feed_builder.EMPTY_BUILD_RETRY_SECONDS
    monkeypatch.setattr(feed_builder, "_next_build_at", waited)
    assert [row["id"] for row in client.get("/api/fixtures/recommended").json()] == [match.id]
    assert json.loads(private_feed_cache.read_text(encoding="utf-8"))["total_fixtures"] == 1


def test_an_empty_database_serves_an_empty_feed_built_once(client, builds):
    for path in ("/", "/api/fixtures", "/api/fixtures/recommended", "/"):
        assert client.get(path).status_code == 200
    assert len(builds) == 1


def test_api_serves_the_file_and_sees_a_score_patch_at_once(client, db_session, builds):
    """There is no second cache to expire: the next request shows what the live poll wrote."""
    today = datetime.now(timezone.utc).replace(hour=12)
    tourney, home, away = _seed(db_session, with_match=False)
    match = fixture(db_session, tourney, home, away, kickoff=today)
    db_session.commit()
    assert client.get("/api/fixtures").json()["today"][0]["status"] == "Scheduled"

    feed_builder.patch_feed_cache_scores([{"id": match.id, "status": "Live", "score": "1 - 0"}])

    row = client.get("/api/fixtures").json()["today"][0]
    assert (row["status"], row["score"]) == ("Live", "1 - 0")
    assert len(builds) == 1


def test_a_score_patch_does_not_overwrite_a_build_that_finishes_meanwhile(private_feed_cache, monkeypatch):
    feed_builder._write_feed_cache({"updated_at": "old", "fixtures": [{"id": 7, "status": "Scheduled", "score": None}]})
    real_load = feed_builder.load_precalculated_feed_cache
    writers = []

    def load_while_a_build_finishes():
        cache = real_load()
        writer = threading.Thread(target=feed_builder._write_feed_cache, args=({"updated_at": "new", "fixtures": []},))
        writer.start()
        writer.join(0.3)
        writers.append(writer)
        return cache

    monkeypatch.setattr(feed_builder, "load_precalculated_feed_cache", load_while_a_build_finishes)
    feed_builder.patch_feed_cache_scores([{"id": 7, "status": "Live", "score": "1 - 0"}])
    writers[0].join()
    assert json.loads(private_feed_cache.read_text(encoding="utf-8"))["updated_at"] == "new"
