"""
findfootball.games CLI Administration Entry Point.
Command-line tools for database seeding, ELO review/matching, badge caching, and competition seeding.
"""
import sys
import os
import argparse
import urllib.request
from pathlib import Path

# Add project root to sys.path if missing
project_root = str(Path(__file__).resolve().parent.parent)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from sqlalchemy.orm import Session
from backend.database import Fixture, SessionLocal, Team, Tournament
from backend.services.elo import apply_elo_matches, refresh_baselines, review_elo_matches
from backend.services.seeder import seed_database, fetch_and_seed_teams, seed_single_competition
from backend.services.ingestion import seed_competition
from backend.services.ingestion.team_merge import apply_clubelo_to_canonical_clubs, merge_club_aliases
from backend.services.ingestion.team_merge_review import merge_duplicate_teams
from backend.services.feed_builder import build_fixtures_feed_cache
from backend.services.rescoring import never_scored, rescore_fixtures, scorable_fixtures
from backend.services.standings import recalculate_team_streaks, recalculate_tournament_team_standings


def download_and_cache_badges(db: Session):
    """
    Downloads and caches team badge PNGs locally in backend/static/badges/{api_id}.png
    and updates team.logo_url in the database.
    """
    teams = db.query(Team).filter(Team.api_id.isnot(None)).all()
    static_badges_dir = Path("backend/static/badges")
    static_badges_dir.mkdir(parents=True, exist_ok=True)
    
    updated_count = 0
    for team in teams:
        if not team.api_id:
            continue
            
        badge_path = static_badges_dir / f"{team.api_id}.png"
        local_url = f"/static/badges/{team.api_id}.png"
        
        if not badge_path.exists():
            remote_url = f"https://media.api-sports.io/football/teams/{team.api_id}.png"
            try:
                print(f"Downloading badge for {team.name} ({team.api_id})...")
                req = urllib.request.Request(remote_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req) as resp, open(badge_path, "wb") as f:
                    f.write(resp.read())
            except Exception as e:
                print(f"Failed to download badge for {team.name}: {e}")
                continue
                
        if team.logo_url != local_url:
            team.logo_url = local_url
            updated_count += 1
            
    db.commit()
    print(f"Badge caching complete. Updated logo_url for {updated_count} teams.")


def recalculate(db: Session, include_finished: bool = False) -> None:
    """Rebuild what is derived from the stored matches: tables, streaks, baselines, model odds, scores and the feed.

    This is the full re-score. Finished matches keep the watchability score they
    had when they were played, unless they have none or ``include_finished`` is
    set. Their odds are left as they are.
    """
    for tournament in db.query(Tournament).order_by(Tournament.id).all():
        recalculate_tournament_team_standings(db, tournament.id)
    recalculate_team_streaks(db)
    refresh_baselines(db)
    fixtures = scorable_fixtures(db)
    finished = fixtures.filter(Fixture.status == "Finished")
    if not include_finished:
        finished = finished.filter(never_scored())
    scored = rescore_fixtures(db, fixtures.filter(Fixture.status != "Finished").all(), reprice=True)
    scored += rescore_fixtures(db, finished.all())
    db.commit()
    print(f"Recalculated tables and streaks, and scored {scored} matches.")
    build_fixtures_feed_cache(db)


def _failed(result) -> bool:
    """A command fails when it returns False or a result whose status is "error"."""
    if result is False:
        return True
    status = result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
    return status == "error"


def main(argv: list[str] | None = None) -> int:
    """Run one CLI command and return the process exit code."""
    parser = argparse.ArgumentParser(description="findfootball.games Database Ingestion and Seeding CLI")

    parser.add_argument("command",
                        choices=["seed-wc", "fetch-teams", "review-elo-matches", "apply-elo-matches", "seed-competition", "seed-one", "cache-badges", "merge-club-aliases", "merge-duplicate-teams", "recalculate"],
                        help="Command to run (required). apply-elo-matches re-scores only the upcoming matches of teams "
                             "whose rating changed. recalculate is the full re-score: tables, streaks, model odds and "
                             "scores of every unfinished match, then the feed")
    parser.add_argument("--league", type=int, help="Catalog competition identifier (Competition.api_league_id)")
    parser.add_argument("--season", type=int, help="Season year for team seeding")
    parser.add_argument("--comp-name", type=str, help="Competition name (for seed-competition)")
    parser.add_argument("--comp-type", type=str, default="League", help="Competition type (League/Cup/International)")
    parser.add_argument("--format-engine", type=str, default="league", help="Competition format engine")
    parser.add_argument("--neutral", action="store_true", help="Matches played on neutral venues")
    parser.add_argument("--file", type=str, default="backend/data/elo_name_review.json", help="Path to ELO review file")
    parser.add_argument("--odds-key", type=str, help="Odds API sport key (e.g. soccer_epl)")
    parser.add_argument("--home-advantage", type=int, default=100, help="ELO boost for home teams (if non-neutral)")
    parser.add_argument("--fetch-squads", action="store_true", help="Fetch full squad rosters for teams")
    parser.add_argument("--include-finished", action="store_true",
                        help="With recalculate, also re-score finished matches, using today's ratings and form")
    parser.add_argument("--execute", action="store_true", help="Make the changes merge-duplicate-teams reports")
    
    args = parser.parse_args(argv)

    if args.command == "fetch-teams" and not (args.league and args.season):
        parser.error("--league and --season are required for fetch-teams.")
    if args.command == "seed-one" and not args.league:
        parser.error("--league is required for seed-one.")
    if args.command == "seed-competition" and not (args.league and args.season and args.comp_name):
        parser.error("--league, --season, and --comp-name are required for seed-competition.")

    result = None
    db = SessionLocal()
    try:
        if args.command == "seed-wc":
            print("Seeding World Cup 2026...")
            result = seed_database(db)
        elif args.command == "fetch-teams":
            result = fetch_and_seed_teams(db, args.league, args.season)
        elif args.command == "review-elo-matches":
            result = review_elo_matches(db, output_path=args.file)
        elif args.command == "apply-elo-matches":
            result = apply_elo_matches(db, file_path=args.file)
        elif args.command == "merge-club-aliases":
            print("Merging draw-name duplicate clubs onto canonical catalog teams...")
            for line in merge_club_aliases(db):
                print(f"  {line}")
            print("Applying ClubElo to canonical clubs...")
            for line in apply_clubelo_to_canonical_clubs(db):
                print(f"  {line}")
        elif args.command == "merge-duplicate-teams":
            result = merge_duplicate_teams(db, execute=args.execute)
        elif args.command == "recalculate":
            recalculate(db, include_finished=args.include_finished)
        elif args.command == "cache-badges":
            download_and_cache_badges(db)
        elif args.command == "seed-one":
            result = seed_single_competition(db, league_id=args.league, fetch_squads=args.fetch_squads)
            print(f"Seed-one result: {result}")
        elif args.command == "seed-competition":
            result = seed_competition(
                db=db,
                competition_name=args.comp_name,
                competition_type=args.comp_type,
                format_engine=args.format_engine,
                season=str(args.season),
                api_league_id=args.league,
                api_season=args.season,
                odds_api_sport_key=args.odds_key,
                home_advantage_elo=0 if args.neutral else args.home_advantage,
            )
    finally:
        db.close()

    if _failed(result):
        reason = getattr(result, "message", "") or "see the output above"
        print(f"Error: {args.command} failed: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
