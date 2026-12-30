import os
import re
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from html.parser import HTMLParser
from sqlalchemy.orm import Session
from backend.database import ELO_BASIS_BASELINE, Team, EloHistory, Competition, Tournament
from backend.utils import fetch_url_with_retry
from backend.services.ingestion.normalizer import NameNormalizer
from backend.services.ratings import (
    current_rating, elo_to_form, is_rated, regional_baselines, set_provider_rating,
)
from backend.services.rescoring import rescore_upcoming

# review_elo_matches approves a fuzzy match on its own only at or above this
# confidence. An approved row below it needs a "reviewed_by" marker.
AUTO_APPROVE_CONFIDENCE = 0.85

ELO_REVIEW_PATH = "backend/data/elo_name_review.json"
CLUBELO_RANKING_URL = "https://clubelo.com/Ranking"
# Fewer clubs than this means the source is broken or cut short.
CLUBELO_MIN_CLUBS = 500
RESERVE_SIDE_SUFFIXES = (" B", " II", " U21", " U23")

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

class ClubEloRatings(dict):
    """ClubElo ratings by club name, with the source and country of each one.

    The source is "csv" or "html" for today's ratings and "review" for a last
    known rating from elo_name_review.json. The country is ClubElo's
    three-letter code, or "" when the source gives none.
    """

    def __init__(self):
        super().__init__()
        self.sources: dict[str, str] = {}
        self.countries: dict[str, str] = {}

    def add(self, clubs: dict[str, tuple[int, str]], source: str) -> None:
        """Add the clubs, as name -> (Elo, country), that no earlier source has rated."""
        for name, (elo, country) in clubs.items():
            if name not in self:
                self[name] = elo
                self.sources[name] = source
                self.countries[name] = country

    def is_complete(self) -> bool:
        has_bayern = "Bayern" in self or "Bayern München" in self
        return has_bayern and len(self) >= CLUBELO_MIN_CLUBS


def live_ratings(ratings: dict[str, int]) -> dict[str, int]:
    """The ratings without the last known ones from the review file.

    Callers that update clubs which already have a rating use this: the stored
    rating is newer than the review file.
    """
    sources = getattr(ratings, "sources", {})
    return {name: elo for name, elo in ratings.items() if sources.get(name) != "review"}


def fuzzy_match_candidates(ratings: dict[str, int], country_code: str | None) -> list[str]:
    """The names a club of this country may be fuzzy-matched against.

    The Ranking page covers the whole world and lists reserve sides, so
    "Sporting CP" is closer to "Sporting KC" and "Sporting B" than to "Sporting".
    """
    countries = getattr(ratings, "countries", {})
    return [
        name for name in ratings
        if (not country_code or countries.get(name, "") in ("", country_code))
        and not (name.endswith(RESERVE_SIDE_SUFFIXES) and name.rsplit(" ", 1)[0] in ratings)
    ]


def _review_rows() -> list[dict]:
    if not os.path.exists(ELO_REVIEW_PATH):
        return []
    with open(ELO_REVIEW_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _approved_review_rows() -> list[dict]:
    """The rows of elo_name_review.json that may feed ratings."""
    return [row for row in _review_rows() if row.get("status") == "approved"]


def approved_clubelo_names() -> dict[str, str]:
    """Maps Team.name to the ClubElo name approved for it."""
    return {
        row["api_football_name"]: row["clubelo_name"]
        for row in _approved_review_rows()
        if row.get("clubelo_name")
    }


def namesakes() -> set[str]:
    """Clubs whose name belongs to another club on ClubElo, as decided by a reviewer.

    ClubElo's "Portuguesa" is Venezuelan, and ours is the Brazilian one, which
    ClubElo does not rate. Without this the equal name would rate it.
    """
    return {
        row["api_football_name"]
        for row in _review_rows()
        if row.get("status") != "approved"
        and row.get("reviewed_by")
        and row.get("clubelo_name") == row["api_football_name"]
    }


def _fetch_clubelo_csv(url: str) -> dict[str, tuple[int, str]]:
    print(f"Fetching ClubElo CSV from: {url}")
    try:
        content = fetch_url_with_retry(url, provider="clubelo").decode('utf-8')
    except Exception as e:
        print(f"Error fetching ClubElo ratings from {url}: {e}")
        return {}

    clubs = {}
    for line in content.split('\n')[1:]:
        parts = line.split(',')
        if len(parts) >= 5:
            try:
                clubs[parts[1].strip()] = (int(float(parts[4].strip())), parts[2].strip())
            except ValueError:
                pass
    return clubs


class _RankingParser(HTMLParser):
    """Collects the club rows of the country tables on clubelo.com/Ranking.

    A club row reads: flag link, rank, club link, Elo cell. The club link holds
    the three-letter code (class "NonAst") and the name (class "Ast"). Header
    and league-average rows have no such name, so they never become a club.
    """

    def __init__(self):
        super().__init__()
        self.clubs: dict[str, tuple[str, int, str]] = {}  # link -> (name, Elo, country)
        self._start_row()

    def _start_row(self):
        self._links = []
        self._name = ""
        self._in_name = self._in_elo = False

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._start_row()
        elif tag == "a":
            self._links.append((dict(attrs).get("href") or "").strip("/"))
        elif tag == "span":
            self._in_name = "Ast" in (dict(attrs).get("class") or "").split()
        elif tag == "td":
            self._in_elo = bool(self._name)

    def handle_endtag(self, tag):
        self._in_name = self._in_elo = False

    def handle_data(self, data):
        if self._in_name:
            self._name += data.strip()
        elif self._in_elo:
            # A trailing "p" marks a provisional rating.
            elo = re.fullmatch(r"(\d+)p?", data.strip())
            if elo and self._links:
                *flag, link = self._links
                self.clubs[link] = (self._name, int(elo.group(1)), flag[0] if flag else "")


def _name_key(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _parse_clubelo_ranking(page: str) -> tuple[dict, dict]:
    """Returns the page's (Elo, country) by displayed name and by club link.

    The link is the club's CSV name without spaces ("/Bayern" for "Bayern
    München"). Clubs of different countries can share a displayed name: the one
    whose link is that name keeps it ("/Liverpool", not "/LiverpoolUY"). When
    no link settles it, nobody gets the name.
    """
    parser = _RankingParser()
    parser.feed(page)

    by_name, by_link = defaultdict(list), defaultdict(list)
    for link, (name, elo, country) in parser.clubs.items():
        by_name[name].append((_name_key(link), (elo, country)))
        by_link[_name_key(link)].append((elo, country))

    named, dropped = {}, []
    for name, clubs in by_name.items():
        if len(clubs) > 1:
            clubs = [club for club in clubs if club[0] == _name_key(name)]
        if len(clubs) == 1:
            named[name] = clubs[0][1]
        else:
            dropped.append(name)
    if dropped:
        print(f"ClubElo Ranking: skipped {len(dropped)} names shared by several clubs: {dropped}")
    return named, {link: clubs[0] for link, clubs in by_link.items() if len(clubs) == 1}


def _fetch_clubelo_ranking() -> tuple[dict, dict]:
    print(f"Fetching ClubElo ranking page from: {CLUBELO_RANKING_URL}")
    try:
        page = fetch_url_with_retry(CLUBELO_RANKING_URL, provider="clubelo").decode('utf-8')
    except Exception as e:
        print(f"Error fetching ClubElo ratings from {CLUBELO_RANKING_URL}: {e}")
        return {}, {}
    created = re.search(r"Page created on (\d{4}-\d{2}-\d{2})", page)
    print(f"ClubElo ranking page created on: {created.group(1) if created else 'unknown date'}")
    return _parse_clubelo_ranking(page)


def fetch_clubelo_ratings(date_str: str = None) -> ClubEloRatings:
    """Fetches Elo ratings of club teams from clubelo.com.

    The CSV API comes first, then the Ranking page, then the last known ratings
    of the approved rows in elo_name_review.json. A later source only adds
    clubs, and the review file is used only when the live sources are thin.
    Returns an empty mapping when no source has ratings.
    """
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    ratings = ClubEloRatings()
    ratings.add(_fetch_clubelo_csv(f"http://api.clubelo.com/{date_str}"), "csv")
    if not ratings.is_complete():
        by_name, by_link = _fetch_clubelo_ranking()
        ratings.add(by_name, "html")

        # Callers look clubs up by their approved CSV name, so give the live
        # rating that name too ("Bayern" as well as "Bayern München").
        approved = {
            row.get("clubelo_name") or row["api_football_name"]: row.get("elo")
            for row in _approved_review_rows()
        }
        linked = {
            name: by_link[_name_key(name)]
            for name in approved
            if name not in ratings and _name_key(name) in by_link
        }
        ratings.add(linked, "html")
        if linked:
            print(f"ClubElo Ranking: {len(linked)} clubs also stored under their approved CSV name.")
        if not ratings.is_complete():
            ratings.add({name: (int(elo), "") for name, elo in approved.items() if elo}, "review")

    counts = Counter(ratings.sources.values())
    print(
        f"ClubElo names by source: {counts['csv']} CSV, {counts['html']} Ranking page, "
        f"{counts['review']} review file (last known, not live)"
    )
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

def review_elo_matches(db: Session, output_path: str = ELO_REVIEW_PATH) -> bool:
    """Generates an ELO match review file comparing DB club teams with ClubElo database.

    Returns False when no review file could be written.
    """
    teams = db.query(Team).filter(Team.team_type == "Club", Team.elo_source == "clubelo").all()
    if not teams:
        print("No club teams found in DB. Did you fetch teams first?")
        return False

    clubelo_ratings = live_ratings(fetch_clubelo_ratings())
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
                row["elo"] = clubelo_ratings.get(row.get("clubelo_name"), row.get("elo"))
            review_list.append(row)
        else:
            best_name, confidence = fuzzy_match_team(team.name, clubelo_names)
            elo_val = clubelo_ratings.get(best_name)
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

def _apply_ratings(db: Session, ratings: list[tuple[Team, int]], now: datetime) -> set[int]:
    """Store provider ratings, then re-price and re-score the upcoming fixtures of the teams that moved.

    Returns the ids of those teams. All of it is kept or none: a rating stored
    without its scores would look unchanged to the next run, which would then
    never repair them. Does not commit.
    """
    with db.begin_nested():
        moved = set()
        for team, elo in ratings:
            if set_provider_rating(team, elo):
                moved.add(team.id)
            record_elo_history(db, team.id, elo, now)
        rescored = rescore_upcoming(db, team_ids=moved, reprice=True, now=now)
    print(f"{len(moved)} teams changed rating; re-scored {rescored} fixtures.")
    return moved


def refresh_baselines(db: Session, now: datetime | None = None) -> set[int]:
    """Give every team that no provider rates its regional baseline.

    Upcoming fixtures of the teams that moved are re-priced and re-scored, all
    or nothing. Returns the ids of those teams. Does not commit.

    No EloHistory is written: the history holds provider ratings, and its
    newest club row is what stops a second ClubElo sync on the same day.
    """
    db.flush()
    teams = db.query(Team).filter(Team.elo_basis == ELO_BASIS_BASELINE).all()
    baselines = regional_baselines(db, teams)
    with db.begin_nested():
        moved = set()
        for team in teams:
            elo = baselines[team.id]
            form = elo_to_form(elo)
            if (team.elo, team.form_score) != (elo, form):
                team.elo, team.form_score = elo, form
                moved.add(team.id)
        if moved:
            rescored = rescore_upcoming(db, team_ids=moved, reprice=True, now=now)
            print(f"{len(moved)} unrated teams took their regional baseline; re-scored {rescored} fixtures.")
    return moved


def apply_elo_matches(db: Session, file_path: str, now: datetime | None = None) -> bool:
    """Applies verified ELO mappings from elo_name_review.json to DB.

    Re-scores only the upcoming fixtures of teams whose rating moved, in the
    same transaction as the ratings. ``cli recalculate`` re-scores the rest.
    Returns False when the review file is missing.
    """
    if not os.path.exists(file_path):
        print(f"ELO review file {file_path} not found.")
        return False
        
    with open(file_path, "r", encoding="utf-8") as f:
        review_list = json.load(f)
        
    ratings = []
    for item in review_list:
        if item.get("status") == "approved":
            api_name = item.get("api_football_name")
            clubelo_name = item.get("clubelo_name")
            elo = item.get("elo")
            
            team = db.query(Team).filter(Team.name == api_name, Team.team_type == "Club").first()
            if team and elo is not None:
                ratings.append((team, elo))
                print(f"Applied ELO {elo} to {api_name} (mapped from {clubelo_name})")
                
    _apply_ratings(db, ratings, now or datetime.now(timezone.utc))
    db.commit()
    print(f"Successfully applied ELO ratings to {len(ratings)} teams.")
    return True


def _is_news(team: Team, fetched_elo: int) -> bool:
    """A provider that confirms an estimate is news too: the team is rated from then on."""
    return team.elo != fetched_elo or not is_rated(team)


def is_international(competition: Competition) -> bool:
    """Whether eloratings.net, and not ClubElo, rates the teams of a competition."""
    return competition.type == "International" or "World Cup" in (competition.name or "")


def _synced_today(db: Session, rated_teams, now: datetime) -> bool:
    """Whether the newest EloHistory row of these teams (a filter on Team) is from today, in UTC."""
    newest = (
        db.query(EloHistory)
        .join(Team)
        .filter(rated_teams)
        .order_by(EloHistory.recorded_at.desc())
        .first()
    )
    return newest is not None and newest.recorded_at.date() >= now.date()


def _store_daily_ratings(db: Session, teams: list[Team], changed: list[tuple[Team, int]], now: datetime) -> None:
    """Apply the ratings that changed, and leave the row that ``_synced_today`` looks for."""
    if changed:
        _apply_ratings(db, changed, now)
        return
    # An unchanged snapshot is the daily sync marker.
    record_elo_history(db, teams[0].id, current_rating(teams[0]), now)
    db.flush()


def sync_national_ratings(db: Session, now_time: datetime | None = None) -> int:
    """Apply today's eloratings.net ratings to every national team, at most once per UTC day.

    Asks nothing while no international competition is active. The newest
    EloHistory row of a national team tells whether today's sync ran. A failed
    fetch writes none, so the next run tries again. Upcoming fixtures of the
    teams that moved are re-scored. Returns the number of those teams. Does not
    commit.
    """
    now_time = now_time or datetime.now(timezone.utc)
    active = db.query(Competition).join(Tournament).filter(Tournament.status == "Active")
    if not any(is_international(competition) for competition in active):
        return 0

    # eloratings.net rates countries, and some clubs share a country's name
    # (AS Monaco is "Monaco"), so only national teams may take these ratings.
    national = Team.team_type == "National"
    national_teams = db.query(Team).filter(national).all()
    if not national_teams or _synced_today(db, national, now_time):
        return 0

    print("Syncing Elo ratings from eloratings.net...")
    live_elo = fetch_current_elo_ratings()
    if not live_elo:
        print("No live eloratings.net ratings: national teams keep their stored ratings.")
        return 0

    changed = [
        (team, live_elo[team.name])
        for team in national_teams
        if team.name in live_elo and _is_news(team, live_elo[team.name])
    ]
    _store_daily_ratings(db, national_teams, changed, now_time)
    print(f"Successfully synced eloratings.net ratings. Updated {len(changed)} teams.")
    return len(changed)


def sync_club_ratings(db: Session, now_time: datetime | None = None) -> int:
    """Apply today's ClubElo ratings to every club, at most once per UTC day.

    ``elo_name_review.json`` is the name map; a club without a row there is
    looked up by its own name. The newest EloHistory row of a club tells whether
    today's sync ran. A failed fetch writes none, so the next run tries again.
    Upcoming fixtures of the clubs that moved are re-scored. Returns the number
    of those clubs. Does not commit.
    """
    now_time = now_time or datetime.now(timezone.utc)
    club_teams = db.query(Team).filter(Team.elo_source == "clubelo").all()
    if not club_teams:
        return 0

    if _synced_today(db, Team.elo_source == "clubelo", now_time):
        return 0

    print("Syncing Elo ratings from ClubElo...")
    club_ratings = live_ratings(fetch_clubelo_ratings())
    if not club_ratings:
        print("No live ClubElo ratings: clubs keep their stored ratings.")
        return 0

    name_map = approved_clubelo_names()
    not_on_clubelo = namesakes()
    changed = []
    for team in club_teams:
        if team.name in not_on_clubelo:
            continue
        clubelo_name = name_map.get(team.name, team.name)
        fetched_elo = club_ratings.get(clubelo_name)
        if fetched_elo is not None and _is_news(team, fetched_elo):
            changed.append((team, fetched_elo))
    _store_daily_ratings(db, club_teams, changed, now_time)
    print(f"Successfully synced ClubElo ratings. Updated {len(changed)} teams.")
    return len(changed)
