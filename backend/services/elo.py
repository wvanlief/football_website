import os
import json
from datetime import datetime, timezone
from sqlalchemy.orm import Session
from backend.database import Team, Fixture, FixtureOdds, EloHistory, Competition
from backend.database import ODDS_SOURCE_BOOKMAKER, ODDS_SOURCE_MODEL
from backend.scoring import score
from backend.utils import fetch_url_with_retry
from backend.services.ingestion.normalizer import NameNormalizer
from backend.services.odds import calculate_default_odds

# review_elo_matches approves a fuzzy match on its own only at or above this
# confidence. An approved row below it needs a "reviewed_by" marker.
AUTO_APPROVE_CONFIDENCE = 0.85

def elo_to_form(elo: float) -> float:
    """
    Calculates form score from ELO rating, clamped between 45.0 and 95.0, rounded to 1 decimal place.
    Base form is 50.0 at 1500 ELO, scaling by 0.05 per ELO point.
    """
    if elo is None:
        elo = 1500.0
    return round(min(95.0, max(45.0, 50.0 + (float(elo) - 1500.0) * 0.05)), 1)

def fetch_current_elo_ratings() -> dict[str, int]:
    """
    Fetches current Elo ratings of international football teams from eloratings.net.
    Returns a dictionary mapping normalized team names to Elo ratings.
    """
    teams_url = "https://www.eloratings.net/en.teams.tsv"
    world_url = "https://www.eloratings.net/World.tsv"
    normalizer = NameNormalizer()
    
    teams_content = fetch_url_with_retry(teams_url, provider="eloratings").decode('utf-8')
        
    code_to_name = {}
    for line in teams_content.split('\n'):
        if not line.strip():
            continue
        parts = line.split('\t')
        if len(parts) >= 2:
            code = parts[0].strip()
            name = parts[1].strip()
            code_to_name[code] = normalizer.normalize(name)
            
    world_content = fetch_url_with_retry(world_url, provider="eloratings").decode('utf-8')
        
    parsed_ratings = {}
    for line in world_content.split('\n'):
        if not line.strip():
            continue
        parts = line.split('\t')
        if len(parts) >= 4:
            code = parts[2].strip()
            elo_str = parts[3].strip().replace('\u2212', '-')
            try:
                elo = int(elo_str)
                name = code_to_name.get(code)
                if name:
                    parsed_ratings[name] = elo
            except ValueError:
                pass
                
    return parsed_ratings

def fetch_clubelo_ratings(date_str: str = None) -> dict[str, int]:
    """Fetches Elo ratings of club teams from clubelo.com."""
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    url = f"http://api.clubelo.com/{date_str}"
    print(f"Fetching ClubElo CSV from: {url}")
    
    def _parse_csv(url_to_fetch: str) -> dict[str, int]:
        try:
            content = fetch_url_with_retry(url_to_fetch, provider="clubelo").decode('utf-8')
        except Exception as e:
            print(f"Error fetching ClubElo ratings from {url_to_fetch}: {e}")
            return {}
            
        res = {}
        lines = content.split('\n')
        if len(lines) < 2:
            return res
            
        for line in lines[1:]:
            if not line.strip():
                continue
            parts = line.split(',')
            if len(parts) >= 5:
                club_name = parts[1].strip()
                elo_str = parts[4].strip()
                try:
                    res[club_name] = int(float(elo_str))
                except ValueError:
                    pass
        return res

    ratings = _parse_csv(url)
    if "Bayern" not in ratings or len(ratings) < 500:
        print("Notice: Merging full ClubElo snapshot for complete coverage...")
        fallback_ratings = _parse_csv("http://api.clubelo.com/2025-05-25")
        for k, v in fallback_ratings.items():
            if k not in ratings:
                ratings[k] = v
            
    return ratings

def fuzzy_match_team(team_name: str, clubelo_names: list[str]) -> tuple[str, float]:
    """Fuzzy match team name against ClubElo name registry with fast exact-match short circuits."""
    if not team_name or not clubelo_names:
        return "", 0.0

    # 1. Fast exact & case-insensitive match
    t_lower = team_name.lower()
    for name in clubelo_names:
        if name.lower() == t_lower:
            return name, 1.0

    # 2. Try RapidFuzz if installed (C-accelerated)
    try:
        from rapidfuzz import process, fuzz
        match = process.extractOne(team_name, clubelo_names, scorer=fuzz.token_sort_ratio)
        if match:
            return match[0], match[1] / 100.0
    except ImportError:
        pass
        
    # 3. Fast substring check before difflib
    for name in clubelo_names:
        n_lower = name.lower()
        if t_lower in n_lower or n_lower in t_lower:
            return name, 0.90

    # 4. Fallback to difflib SequenceMatcher
    import difflib
    best_name = None
    best_score = 0.0
    for name in clubelo_names:
        score = difflib.SequenceMatcher(None, t_lower, name.lower()).ratio()
        if score > best_score:
            best_score = score
            best_name = name
            
    return best_name or "", best_score

def review_elo_matches(db: Session, output_path: str = "backend/data/elo_name_review.json") -> bool:
    """Generates an ELO match review file comparing DB club teams with ClubElo database.

    Returns False when no review file could be written.
    """
    teams = db.query(Team).filter(Team.team_type == "Club", Team.elo_source == "clubelo").all()
    if not teams:
        print("No club teams found in DB. Did you fetch teams first?")
        return False

    clubelo_ratings = fetch_clubelo_ratings()
    if not clubelo_ratings:
        print("Failed to fetch ClubElo ratings.")
        return False

    existing_map = {}
    if os.path.exists(output_path):
        try:
            with open(output_path, "r", encoding="utf-8") as f:
                existing_list = json.load(f)
                if isinstance(existing_list, list):
                    for item in existing_list:
                        api_name = item.get("api_football_name")
                        if api_name:
                            existing_map[api_name] = item
        except Exception as e:
            print(f"Warning: Could not parse existing review file {output_path}: {e}")

    clubelo_names = list(clubelo_ratings.keys())
    review_list = []
    team_names = set()

    for team in teams:
        team_names.add(team.name)
        prev_item = existing_map.get(team.name)
        if prev_item and (prev_item.get("status") == "approved" or prev_item.get("reviewed_by")):
            # Keep approved and reviewer-decided rows as written, reviewer
            # fields included, so a rejected match is never fuzzed again.
            row = dict(prev_item)
            if row.get("status") == "approved":
                row.setdefault("confidence", 1.0)
                row["elo"] = clubelo_ratings.get(row.get("clubelo_name"), row.get("elo", 1500))
            review_list.append(row)
        else:
            best_name, confidence = fuzzy_match_team(team.name, clubelo_names)
            elo_val = clubelo_ratings.get(best_name, 1500)
            status = "approved" if confidence >= AUTO_APPROVE_CONFIDENCE else "needs_review"

            review_list.append({
                "api_football_name": team.name,
                "clubelo_name": best_name,
                "confidence": round(confidence, 2),
                "elo": elo_val,
                "status": status
            })

    # A reviewed team missing from the DB today keeps its row, so the decision
    # is still there if the team is seeded again.
    for name, item in existing_map.items():
        if name not in team_names and item.get("reviewed_by"):
            review_list.append(item)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(review_list, f, indent=2, ensure_ascii=False)
        
    print(f"Generated ELO review file: {output_path}")
    return True

def record_elo_history(db: Session, team_id: int, elo_rating: int, recorded_at: datetime | None = None) -> EloHistory:
    """
    Records an EloHistory snapshot for a team, deduplicating by calendar date.
    If an entry already exists for the team on the same date, it updates the elo_rating rather than creating duplicates.
    """
    if recorded_at is None:
        recorded_at = datetime.now(timezone.utc)

    target_date = recorded_at.date() if isinstance(recorded_at, datetime) else recorded_at

    existing = db.query(EloHistory).filter(EloHistory.team_id == team_id).all()
    same_date_entry = None
    for entry in existing:
        if entry.recorded_at and entry.recorded_at.date() == target_date:
            same_date_entry = entry
            break

    if same_date_entry:
        same_date_entry.elo_rating = elo_rating
        same_date_entry.recorded_at = recorded_at
        return same_date_entry
    else:
        history = EloHistory(
            team_id=team_id,
            recorded_at=recorded_at,
            elo_rating=elo_rating
        )
        db.add(history)
        return history

def apply_elo_matches(db: Session, file_path: str) -> bool:
    """Applies verified ELO mappings from elo_name_review.json to DB.

    Returns False when the review file is missing.
    """
    if not os.path.exists(file_path):
        print(f"ELO review file {file_path} not found.")
        return False
        
    with open(file_path, "r", encoding="utf-8") as f:
        review_list = json.load(f)
        
    now_time = datetime.now(timezone.utc)
    count = 0
    for item in review_list:
        if item.get("status") == "approved":
            api_name = item.get("api_football_name")
            clubelo_name = item.get("clubelo_name")
            elo = item.get("elo")
            
            team = db.query(Team).filter(Team.name == api_name, Team.team_type == "Club").first()
            if team:
                team.elo = elo
                team.form_score = elo_to_form(elo)
                
                record_elo_history(db, team.id, elo, now_time)
                count += 1
                print(f"Applied ELO {elo} to {api_name} (mapped from {clubelo_name})")
                
    db.commit()
    print(f"Successfully applied ELO ratings to {count} teams.")

    all_fixtures = db.query(Fixture).all()
    print(f"Recalculating odds & watchability scores for {len(all_fixtures)} fixtures...")
    for f in all_fixtures:
        if f.home_team and f.away_team:
            comp = f.tournament.competition if f.tournament else None
            home_adv = comp.home_advantage_elo if (comp and comp.home_advantage_elo is not None) else 100
            neutral = comp.neutral_venue if comp else False
            
            h_odds, d_odds, a_odds = calculate_default_odds(
                f.home_team.elo or 1500, 
                f.away_team.elo or 1500, 
                neutral_venue=neutral, 
                home_advantage=home_adv
            )
            
            # Odds history is append-only: add a model row when the computed
            # prices change, and never edit a row (bookmaker rows above all).
            latest_model = max(
                (o for o in f.odds_history if o.source != ODDS_SOURCE_BOOKMAKER),
                key=lambda o: o.id,
                default=None,
            )
            latest_prices = (
                (latest_model.odds_home, latest_model.odds_draw, latest_model.odds_away)
                if latest_model else None
            )
            if latest_prices != (h_odds, d_odds, a_odds):
                f.odds_history.append(FixtureOdds(
                    recorded_at=now_time,
                    odds_home=h_odds,
                    odds_draw=d_odds,
                    odds_away=a_odds,
                    source=ODDS_SOURCE_MODEL,
                ))
                db.flush()

            score(f, db)
            
    db.commit()
    print("Successfully updated default odds and watchability scores across all fixtures.")
    return True


def sync_ratings_for_competition(db: Session, competition: Competition, now_time: datetime | None = None) -> int:
    """Apply live international or ClubElo ratings for a competition's teams.

    International / World Cup competitions pull eloratings.net. Club competitions
    pull ClubElo at most once per UTC day, using ``elo_name_review.json`` as a
    name map. Returns the number of teams whose stored ELO changed.
    """
    now_time = now_time or datetime.now(timezone.utc)
    updated = 0

    if competition.type == "International" or (competition.name and "World Cup" in competition.name):
        live_elo = fetch_current_elo_ratings()
        if not live_elo:
            return 0
        # eloratings.net rates countries, and some clubs share a country's name
        # (AS Monaco is "Monaco"), so only national teams may take these ratings.
        for team in db.query(Team).filter(Team.team_type == "National").all():
            fetched_elo = live_elo.get(team.name)
            if fetched_elo is not None and team.elo != fetched_elo:
                team.elo = fetched_elo
                team.form_score = elo_to_form(fetched_elo)
                record_elo_history(db, team.id, fetched_elo, now_time)
                updated += 1
        return updated

    last_club_sync = (
        db.query(EloHistory)
        .join(Team)
        .filter(Team.elo_source == "clubelo")
        .order_by(EloHistory.recorded_at.desc())
        .first()
    )
    if last_club_sync and last_club_sync.recorded_at.date() >= now_time.date():
        return 0

    print("Syncing Elo ratings from ClubElo...")
    club_ratings = fetch_clubelo_ratings()
    if not club_ratings:
        return 0

    review_path = "backend/data/elo_name_review.json"
    name_map = {}
    if os.path.exists(review_path):
        with open(review_path, "r", encoding="utf-8") as f:
            mappings = json.load(f)
        name_map = {
            m["api_football_name"]: m["clubelo_name"]
            for m in mappings
            if m.get("status") == "approved"
        }

    club_teams = db.query(Team).filter(Team.elo_source == "clubelo").all()
    for team in club_teams:
        clubelo_name = name_map.get(team.name, team.name)
        fetched_elo = club_ratings.get(clubelo_name)
        if fetched_elo is not None and team.elo != fetched_elo:
            team.elo = fetched_elo
            team.form_score = elo_to_form(fetched_elo)
            record_elo_history(db, team.id, fetched_elo, now_time)
            updated += 1
    if updated == 0 and club_teams:
        # An unchanged snapshot is the daily sync marker consumed by the guard above.
        marker_team = club_teams[0]
        marker_elo = marker_team.elo if marker_team.elo is not None else 1500
        record_elo_history(db, marker_team.id, marker_elo, now_time)
        db.flush()
    print(f"Successfully synced ClubElo ratings. Updated {updated} teams.")
    return updated
