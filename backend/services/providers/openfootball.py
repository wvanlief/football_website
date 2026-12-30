"""openfootball/football.json community dataset provider."""
from __future__ import annotations

import re
from datetime import datetime, time
from typing import Dict, List, NamedTuple, Optional, Tuple
from zoneinfo import ZoneInfo

from backend.utils import CACHE_TTL_SEASON_FIXTURES, fetch_json_with_retry
from backend.services.ingestion.normalized_match import (
    Club, League, NormalizedMatch, ROUND_ROBIN_STAGES, as_goals, read_round, report_refused, unknown_words,
)
from backend.services.ingestion.normalizer import default_normalizer

PROVIDER_NAME = "openfootball"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com/openfootball/football.json/master"


class Dataset(NamedTuple):
    kind: str  # european → {season}-{season+1[-2:]}/{code}.json; calendar → {season}/{code}.json.
    code: str
    time_zone: str  # Kickoff times are local. The files do not say so.


# Datasets that repo actually publishes for the active season.
# There is no Champions League path.
OPENFOOTBALL_DATASETS: Dict[str, Dataset] = {
    "Premier League": Dataset("european", "en.1", "Europe/London"),
    "EFL Championship": Dataset("european", "en.2", "Europe/London"),
    "Bundesliga": Dataset("european", "de.1", "Europe/Berlin"),
    "La Liga": Dataset("european", "es.1", "Europe/Madrid"),
    "Serie A": Dataset("european", "it.1", "Europe/Rome"),
    "Ligue 1": Dataset("european", "fr.1", "Europe/Paris"),
    "Eredivisie": Dataset("european", "nl.1", "Europe/Amsterdam"),
    "Primeira Liga": Dataset("european", "pt.1", "Europe/Lisbon"),
    "Brasileirão Série A": Dataset("calendar", "br.1", "America/Sao_Paulo"),
}

# A match without a status is played when it has a score.
STATUS_MAP = {
    "postponed": "Postponed",
    "cancelled": "Cancelled",
    "canceled": "Cancelled",
    "suspended": "Suspended",
    "abandoned": "Suspended",
    "awarded": "Finished",
}


def _goals(value) -> Tuple[Optional[int], Optional[int]]:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return as_goals(value[0]), as_goals(value[1])
    return None, None


def _kickoff(item: dict, zone: ZoneInfo) -> Tuple[Optional[datetime], bool]:
    """The kickoff, and whether its time is known. Noon stands for a missing time."""
    try:
        day = datetime.fromisoformat(str(item.get("date"))).date()
    except ValueError:
        return None, False
    try:
        at = time.fromisoformat(str(item["time"]))
    except (KeyError, ValueError):
        return datetime.combine(day, time(12), zone), False
    return datetime.combine(day, at, zone), True


def normalize_match(item: dict, competition_name: str) -> Optional[NormalizedMatch]:
    home, away, date = item.get("team1") or "", item.get("team2") or "", item.get("date")
    kickoff, time_known = _kickoff(item, ZoneInfo(OPENFOOTBALL_DATASETS[competition_name].time_zone))
    if kickoff is None or not home or not away:
        report_refused(PROVIDER_NAME, f"{home} v {away}", f"no valid date ({date!r}) or no club")
        return None

    raw_score = item.get("score")
    score = raw_score if isinstance(raw_score, dict) else {"ft": raw_score}
    extra_time, penalties = _goals(score.get("et")), _goals(score.get("p"))
    home_score, away_score = _goals(score.get("ft")) if None in extra_time else extra_time

    raw_status = str(item.get("status") or "").strip().lower()
    played = "Scheduled" if None in (home_score, away_score) else "Finished"

    raw_round = item.get("round") or ""
    matchday = re.fullmatch(r"\s*(?:matchday|round) (\d+)\s*", raw_round, re.IGNORECASE)
    round_ = read_round(f"Regular Season - {matchday[1]}" if matchday else raw_round)

    slug_home, slug_away = (default_normalizer.normalize(name).replace(" ", "_") for name in (home, away))
    return NormalizedMatch(
        api_id=f"of_{date}_{slug_home}_{slug_away}",
        provider=PROVIDER_NAME,
        kickoff=kickoff,
        home=Club(home, home),
        away=Club(away, away),
        status=STATUS_MAP.get(raw_status, played),
        stage=round_.stage,
        matchday=round_.matchday if round_.stage in ROUND_ROBIN_STAGES else None,
        home_score=home_score,
        away_score=away_score,
        home_penalties=penalties[0],
        away_penalties=penalties[1],
        extra_time=None not in extra_time,
        leg_number=round_.leg_number,
        time_known=time_known,
        league=League(name=competition_name),
        unknown=unknown_words(
            status=None if raw_status in STATUS_MAP else raw_status,
            round=None if round_.stage else raw_round,
        ),
    )


class OpenFootballProvider:
    """Fetches public-domain football.json seasons as ``NormalizedMatch``."""

    def dataset_for(self, competition_name: str) -> Optional[Dataset]:
        return OPENFOOTBALL_DATASETS.get(competition_name)

    def dataset_path(self, competition_name: str, season: int) -> Optional[str]:
        spec = self.dataset_for(competition_name)
        if not spec:
            return None
        if spec.kind == "calendar":
            return f"{season}/{spec.code}.json"
        return f"{season}-{str(season + 1)[-2:]}/{spec.code}.json"

    def fetch_fixtures(
        self, competition_name: str, season: int, league_id: Optional[str] = None
    ) -> List[NormalizedMatch]:
        """Every match of a season. ``league_id`` is unused: a dataset has a fixed path."""
        rel_path = self.dataset_path(competition_name, season)
        if not rel_path:
            print(
                f"openfootball: Competition '{competition_name}' is not in the published coverage map."
            )
            return []

        url = f"{GITHUB_RAW_BASE}/{rel_path}"
        try:
            res = fetch_json_with_retry(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
                provider="openfootball",
                cache_ttl=CACHE_TTL_SEASON_FIXTURES,
            )
            if not isinstance(res, dict) or "matches" not in res:
                return []
            return [
                match for item in res["matches"] or []
                if (match := normalize_match(item, competition_name))
            ]
        except Exception as exc:
            print(f"openfootball error fetching fixtures for {competition_name}: {exc}")
            return []
