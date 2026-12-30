"""
Pre-Calculated Feed Builder Module
Generates backend/data/fixtures_feed_cache.json containing enriched match fixture data
within a rolling window (-14 days to +30 days) for instant zero-latency serving.
"""
import os
import sys
import json
import tempfile
import threading
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# Ensure backend modules can be imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from sqlalchemy.orm import Session, joinedload
from backend.database import Fixture, Tournament, Competition, Team, TournamentTeam, PlayerContract
from backend.services.enrichment import enrich_fixture
from backend.services.eligibility import active_tournament_ids, eligible_fixtures

CACHE_FILE_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "fixtures_feed_cache.json")

# Held while the file is built on demand or changed. Reentrant: a build and a score patch both write inside it.
_FEED_LOCK = threading.RLock()
# After a build that found nothing to publish, requests wait this long before they try another.
EMPTY_BUILD_RETRY_SECONDS = 60
_next_build_at = 0.0


def _write_feed_cache(payload: dict) -> None:
    """Replace the cache file in one step so readers never see a partial JSON document."""
    directory = os.path.dirname(os.path.abspath(CACHE_FILE_PATH))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        with _FEED_LOCK:
            os.replace(tmp_path, CACHE_FILE_PATH)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def build_fixtures_feed_cache(db: Session, force_enrichment: bool = False, now: datetime | None = None) -> dict:
    """
    Pre-calculates and serializes the global fixture feed for active competitions
    in a rolling window (-14 days to +30 days).
    Writes output to fixtures_feed_cache.json.
    """
    print(f"Building pre-calculated feed cache (force_enrichment={force_enrichment})...")
    start_time = time.time()

    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    # Use canonical query for eligible fixtures (rolling window, plus the next upcoming ones in the off-season)
    fixtures = eligible_fixtures(db, tournament_id=None, now_utc=now_utc)

    active_ids = active_tournament_ids(db)
    has_active_tournaments = bool(active_ids)
    if not active_ids:
        active_ids = [t.id for t in db.query(Tournament.id).all()]

    # Preload maps to avoid N+1 queries
    contracts = db.query(PlayerContract).options(joinedload(PlayerContract.player)).filter(
        PlayerContract.is_active == True
    ).all()
    team_players_map = {}
    for c in contracts:
        team_players_map.setdefault(c.team_id, []).append(c.player)

    tts = db.query(TournamentTeam).filter(TournamentTeam.tournament_id.in_(active_ids)).all()
    team_group_map = {(tt.tournament_id, tt.team_id): tt.group_name for tt in tts}

    target_tz = ZoneInfo("UTC")
    enriched_fixtures = []

    for f in fixtures:
        try:
            fdata = enrich_fixture(f, db, target_tz, team_players_map, team_group_map)
            enriched_fixtures.append(fdata)
        except Exception as e:
            print(f"Warning: Failed to enrich fixture ID {f.id}: {e}")

    if has_active_tournaments and not enriched_fixtures:
        print("Warning: No fixtures were enriched for active tournaments; preserving existing feed cache.")
        return load_precalculated_feed_cache()

    feed_payload = {
        "updated_at": now_utc.isoformat(),
        "total_fixtures": len(enriched_fixtures),
        "fixtures": enriched_fixtures
    }

    _write_feed_cache(feed_payload)

    elapsed = round((time.time() - start_time) * 1000, 2)
    print(f"Successfully generated {CACHE_FILE_PATH} with {len(enriched_fixtures)} fixtures in {elapsed}ms.")
    return feed_payload


def load_or_build_feed_cache(db: Session, now: datetime | None = None) -> dict | None:
    """The feed for a request: the file on disk, or a first build when there is none.

    Concurrent requests share one build. Returns None when active tournaments have
    nothing to publish: that is never written as an empty feed, and is not rebuilt
    on every request.
    """
    global _next_build_at
    feed = load_precalculated_feed_cache()
    if feed is not None:
        return feed
    with _FEED_LOCK:
        feed = load_precalculated_feed_cache()
        if feed is None and time.monotonic() >= _next_build_at:
            feed = build_fixtures_feed_cache(db, now=now)
            if feed is None:
                _next_build_at = time.monotonic() + EMPTY_BUILD_RETRY_SECONDS
        return feed


def patch_feed_cache_scores(updates: list[dict]) -> bool:
    """Replace ``status`` and ``score`` on cached fixtures. Leave every other key.

    Does not rebuild or re-enrich the feed. Returns True when the file changes.
    """
    if not updates:
        return False
    by_id = {}
    for item in updates:
        fixture_id = item.get("id")
        if fixture_id is None:
            continue
        by_id[fixture_id] = item
    # Load and write under one lock, or a build finishing in between would be overwritten.
    with _FEED_LOCK:
        cache = load_precalculated_feed_cache()
        if not cache or not isinstance(cache.get("fixtures"), list):
            return False
        changed = False
        for fixture in cache["fixtures"]:
            patch = by_id.get(fixture.get("id"))
            if not patch:
                continue
            status = patch.get("status")
            score = patch.get("score")
            if fixture.get("status") == status and fixture.get("score") == score:
                continue
            fixture["status"] = status
            fixture["score"] = score
            changed = True
        if not changed:
            return False
        _write_feed_cache(cache)
        return True


def load_precalculated_feed_cache() -> dict | None:
    """Loads pre-calculated feed cache from disk if available."""
    if os.path.exists(CACHE_FILE_PATH):
        try:
            with open(CACHE_FILE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading {CACHE_FILE_PATH}: {e}")
    return None

if __name__ == "__main__":
    import argparse
    from backend.database import open_session
    
    parser = argparse.ArgumentParser(description="Pre-Calculated Feed Generator")
    parser.add_argument("--force-enrichment", action="store_true", help="Force heavy enrichment calculation")
    args = parser.parse_args()

    db = open_session()
    try:
        build_fixtures_feed_cache(db, force_enrichment=args.force_enrichment)
    finally:
        db.close()
