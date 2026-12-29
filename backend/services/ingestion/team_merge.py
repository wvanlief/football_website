"""Merge duplicate club rows, and the matches they made us store twice.

``merge_team_into`` joins two rows of one club. ``correct_fixture_club`` changes
a club that was stored wrongly on one match. Both check everything first and
raise ``MergeRefused`` before they change anything.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import or_
from sqlalchemy.orm import Session

from backend.database import (
    ODDS_SOURCE_BOOKMAKER,
    EloHistory,
    ExternalTeamMapping,
    Fixture,
    FixtureDependency,
    FixtureOdds,
    PlayerContract,
    PlayerMatchStat,
    Team,
    TournamentTeam,
)
from backend.services.ingestion.fixture_identity import ROUND_ROBIN_STAGES
from backend.services.ingestion.normalizer import TEAM_NAME_ALIASES, NameNormalizer
from backend.services.elo import (
    elo_to_form,
    fetch_clubelo_ratings,
    fuzzy_match_team,
    live_ratings,
    record_elo_history,
)


DRAW_ELO_FALLBACK = {
    "Club Brugge KV": 1710,
    "BSC Young Boys": 1640,
    "Red Bull Salzburg": 1700,
}

_REVIEW_FILE = Path("backend/data/elo_name_review.json")


def _approved_review_elos() -> dict[str, tuple[str, int]]:
    if not _REVIEW_FILE.exists():
        return {}
    try:
        payload = json.loads(_REVIEW_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out = {}
    for item in payload:
        if item.get("status") != "approved":
            continue
        name = item.get("api_football_name")
        elo = item.get("elo")
        if name and elo:
            out[name] = (item.get("clubelo_name") or name, int(elo))
    return out


CLUB_ALIASES = {
    alias: canonical
    for alias, canonical in TEAM_NAME_ALIASES.items()
    if alias not in (
        "Korea Republic",
        "Czech Republic",
        "Bosnia & Herzegovina",
        "Bosnia & Herzegov.",
        "Bosnia & Herz.",
        "Cote d'Ivoire",
        "Ivory Coast",
        "Curacao",
        "United States",
        "Kosovo National Team",
        "FYR Macedonia",
        "Rep. Of Ireland",
        "Turkey",
    )
}


def teams_named(db: Session, name: str) -> list[Team]:
    return db.query(Team).filter(Team.name == name).order_by(Team.id).all()


def _find_team(db: Session, name: str) -> Team | None:
    team = db.query(Team).filter(Team.name == name).first()
    if team:
        return team
    return db.query(Team).filter(Team.name == NameNormalizer().normalize(name)).first()


class MergeRefused(Exception):
    """The rows must not be joined. Nothing was changed."""


def utc_day(value: datetime):
    return (value.astimezone(timezone.utc) if value.tzinfo else value).date()


def _is_stamped(fixture: Fixture) -> bool:
    return bool((fixture.api_id or "").strip())


def describe_fixture(fixture: Fixture) -> str:
    home = fixture.home_team.name if fixture.home_team else "?"
    away = fixture.away_team.name if fixture.away_team else "?"
    score = "" if fixture.home_score is None else f" {fixture.home_score}-{fixture.away_score}"
    return (
        f"#{fixture.id} {utc_day(fixture.date_utc)} {home} v {away}, {fixture.stage}, "
        f"{fixture.status}{score} [{fixture.api_id or 'no provider id'}]"
    )


# --- one match stored twice ---------------------------------------------------

def _check_same_result(rows: list[Fixture], same_club: dict[int, int]) -> None:
    """Refuse when two finished copies of a match disagree. ``same_club`` maps a merged club to the kept one."""
    finished = [row for row in rows if row.status == "Finished"]
    results = (
        {(r.home_score, r.away_score) for r in finished if None not in (r.home_score, r.away_score)},
        {(r.home_penalty_score, r.away_penalty_score) for r in finished
         if None not in (r.home_penalty_score, r.away_penalty_score)},
        {same_club.get(r.winner_id, r.winner_id) for r in finished if r.winner_id is not None},
    )
    if any(len(values) > 1 for values in results):
        raise MergeRefused(
            "two finished copies of one match have different results: "
            + "; ".join(describe_fixture(row) for row in finished)
        )


def _best_copy_first(fixture: Fixture) -> tuple:
    return {"Finished": 0, "Live": 1}.get(fixture.status, 2), not _is_stamped(fixture), fixture.id


def _move_odds(db: Session, kept: Fixture, other: Fixture) -> None:
    """Move bookmaker prices that ``kept`` lacks. Computed prices move only if it has none.

    The newest computed row is the one shown, and the merged club was often
    unrated, so its prices would replace better ones.
    """
    def price(row):
        return utc_day(row.recorded_at), row.odds_home, row.odds_draw, row.odds_away

    present = db.query(FixtureOdds).filter(FixtureOdds.fixture_id == kept.id).all()
    prices = {price(row) for row in present if row.source == ODDS_SOURCE_BOOKMAKER}
    has_computed = any(row.source != ODDS_SOURCE_BOOKMAKER for row in present)
    for row in db.query(FixtureOdds).filter(FixtureOdds.fixture_id == other.id).all():
        repeats = price(row) in prices if row.source == ODDS_SOURCE_BOOKMAKER else has_computed
        if not repeats:
            row.fixture_id = kept.id


def _move_player_stats(db: Session, kept: Fixture, other: Fixture) -> None:
    present = {row.player_id for row in db.query(PlayerMatchStat).filter(PlayerMatchStat.fixture_id == kept.id)}
    for row in db.query(PlayerMatchStat).filter(PlayerMatchStat.fixture_id == other.id).all():
        if row.player_id not in present:
            row.fixture_id = kept.id


def _move_bracket_links(db: Session, kept: Fixture, other: Fixture) -> None:
    def link(row):
        source, target = (kept.id if i == other.id else i for i in (row.source_fixture_id, row.target_fixture_id))
        return source, target, row.slot, row.result_type

    rows = db.query(FixtureDependency).filter(or_(
        FixtureDependency.source_fixture_id.in_((kept.id, other.id)),
        FixtureDependency.target_fixture_id.in_((kept.id, other.id)),
    )).order_by(FixtureDependency.id).all()
    seen = {link(row) for row in rows if other.id not in (row.source_fixture_id, row.target_fixture_id)}
    for row in rows:
        if other.id not in (row.source_fixture_id, row.target_fixture_id):
            continue
        moved = link(row)
        if moved in seen or moved[0] == moved[1]:
            db.delete(row)
        else:
            row.source_fixture_id, row.target_fixture_id = moved[:2]
            seen.add(moved)


def _join_copies(db: Session, rows: list[Fixture]) -> str:
    """Leave one row of a match stored several times. Call ``_check_same_result`` first."""
    kept, *others = sorted(rows, key=_best_copy_first)
    line = f"kept {describe_fixture(kept)}; removed " + ", ".join(describe_fixture(row) for row in others)
    for other in others:
        fields = ["matchday_number", "leg_number"]
        if other.status == kept.status:  # A live score is not a final one.
            fields += ["home_score", "away_score", "home_penalty_score", "away_penalty_score", "winner_id"]
            kept.has_extra_time = bool(kept.has_extra_time or other.has_extra_time)
            kept.has_penalties = bool(kept.has_penalties or other.has_penalties)
        for field in fields:
            if getattr(kept, field) is None:
                setattr(kept, field, getattr(other, field))
        # Some providers call every match "League Phase", so a named round is the better label.
        if kept.stage in ROUND_ROBIN_STAGES and other.stage not in ROUND_ROBIN_STAGES:
            kept.stage = other.stage

        _move_odds(db, kept, other)
        _move_player_stats(db, kept, other)
        _move_bracket_links(db, kept, other)
        stamp = None if _is_stamped(kept) else other.api_id
        db.flush()
        db.expire(other)  # Or the delete would cascade to rows that have just moved.
        db.delete(other)
        db.flush()
        if stamp:  # Unique per tournament, so only once the other row is gone.
            kept.api_id = stamp
            db.flush()
    db.expire(kept)
    return line


# --- one club stored twice ----------------------------------------------------

def _find_doubled_matches(db: Session, source: Team, target: Team) -> list[list[Fixture]]:
    """The matches that have several rows on one UTC day once the two clubs are one."""
    same_club = {source.id: target.id}
    clubs = (source.id, target.id)
    groups: dict[tuple, list[Fixture]] = {}
    for fixture in db.query(Fixture).filter(
        or_(Fixture.home_team_id.in_(clubs), Fixture.away_team_id.in_(clubs))
    ).order_by(Fixture.id):
        home, away = (same_club.get(i, i) for i in (fixture.home_team_id, fixture.away_team_id))
        if home is None or away is None:
            continue
        if home == away:
            raise MergeRefused(f"they played each other: {describe_fixture(fixture)}")
        groups.setdefault((fixture.tournament_id, home, away, utc_day(fixture.date_utc)), []).append(fixture)
    doubled = [rows for rows in groups.values() if len(rows) > 1]
    for rows in doubled:
        _check_same_result(rows, same_club)
    return doubled


def merge_team_into(db: Session, source: Team, target: Team, remove_matches: bool = True) -> list[str]:
    """Join ``source`` into ``target``, delete ``source``, and leave one row of each doubled match.

    Returns one line per match joined. Raises ``MergeRefused``, with nothing
    changed, when the rows are not clearly one club or two results disagree.
    ``remove_matches=False`` also refuses when a match row would be deleted.
    Does not commit.
    """
    if source.id == target.id:
        return []
    db.flush()
    if source.team_type != target.team_type:
        raise MergeRefused(f"one is {source.team_type} and the other {target.team_type}")
    doubled = _find_doubled_matches(db, source, target)
    if doubled and not remove_matches:
        raise MergeRefused(
            f"{len(doubled)} matches are stored under both names; run `merge-duplicate-teams` to join them"
        )

    moved = {fixture for rows in doubled for fixture in rows}
    for column in (Fixture.home_team_id, Fixture.away_team_id, Fixture.winner_id):
        for fixture in db.query(Fixture).filter(column == source.id).all():
            setattr(fixture, column.key, target.id)
            moved.add(fixture)

    for tt in db.query(TournamentTeam).filter(TournamentTeam.team_id == source.id).all():
        already = (
            db.query(TournamentTeam)
            .filter(
                TournamentTeam.tournament_id == tt.tournament_id,
                TournamentTeam.team_id == target.id,
            )
            .first()
        )
        if already:
            for field in ("group_name", "division", "final_stage_reached"):
                if getattr(already, field) is None:
                    setattr(already, field, getattr(tt, field))
            db.delete(tt)
        else:
            tt.team_id = target.id

    for model in (PlayerContract, EloHistory, ExternalTeamMapping):
        for row in db.query(model).filter(model.team_id == source.id).all():
            row.team_id = target.id

    if (not target.elo or target.elo == 1500) and source.elo and source.elo != 1500:
        target.elo = source.elo
        target.form_score = source.form_score or elo_to_form(source.elo)

    api_id, source.api_id = source.api_id, None  # Unique, so free it before the kept club takes it.
    db.flush()
    if target.api_id is None:
        target.api_id = api_id
    for field in ("logo_url", "country_code"):
        if not getattr(target, field):
            setattr(target, field, getattr(source, field))

    db.flush()
    db.expire(source)  # Or the delete would cascade to rows that have just moved.
    db.delete(source)
    db.flush()
    for fixture in moved:  # So that home_team and away_team are read again.
        db.expire(fixture)
    lines = [_join_copies(db, rows) for rows in doubled]
    db.expire(target)
    return lines


def correct_fixture_club(db: Session, fixture: Fixture, side: str, wrong: Team, right: Team) -> list[str]:
    """Replace a wrongly stored club on one match, then join the match with its correct copy.

    Both clubs keep existing. Raises ``MergeRefused`` with nothing changed. Does not commit.
    """
    db.flush()
    column = f"{side}_team_id"
    if getattr(fixture, column) != wrong.id:
        raise MergeRefused(f"{wrong.name} is not the {side} club of {describe_fixture(fixture)}")
    if right.id in (fixture.home_team_id, fixture.away_team_id):
        raise MergeRefused(f"{right.name} is already in {describe_fixture(fixture)}")
    if wrong.team_type != right.team_type:
        raise MergeRefused(f"one is {wrong.team_type} and the other {right.team_type}")

    pairing = {"home_team_id": fixture.home_team_id, "away_team_id": fixture.away_team_id, column: right.id}
    copies = [
        row for row in db.query(Fixture).filter_by(tournament_id=fixture.tournament_id, **pairing).order_by(Fixture.id)
        if utc_day(row.date_utc) == utc_day(fixture.date_utc)
    ]
    _check_same_result([fixture, *copies], {wrong.id: right.id})

    setattr(fixture, column, right.id)
    if fixture.winner_id == wrong.id:
        fixture.winner_id = right.id
    registration = {"tournament_id": fixture.tournament_id, "team_id": right.id}
    if not db.query(TournamentTeam).filter_by(**registration).first():
        db.add(TournamentTeam(**registration))
    db.flush()
    db.expire(fixture)
    return [_join_copies(db, [fixture, *copies])] if copies else [f"corrected {describe_fixture(fixture)}"]


def merge_club_aliases(db: Session, commit: bool = True, remove_matches: bool = True) -> list[str]:
    """Merge known draw-name duplicates onto canonical club rows. Returns log lines.

    Seeds and overlays pass ``remove_matches=False``: they never delete a match.
    """
    logs = []
    for alias, canonical in CLUB_ALIASES.items():
        source = _find_team(db, alias)
        target = _find_team(db, canonical)
        if len(teams_named(db, alias)) > 1 or len(teams_named(db, canonical)) > 1:
            logs.append(f"Skipped '{alias}': several rows are named '{alias}' or '{canonical}'")
        elif source and target and source.id != target.id:
            names = f"'{source.name}' (id={source.id}) -> '{target.name}' (id={target.id}, api_id={target.api_id})"
            try:
                joined = merge_team_into(db, source, target, remove_matches=remove_matches)
            except MergeRefused as refusal:
                logs.append(f"Skipped {names}: {refusal}")
                continue
            logs.append(f"Merged {names}")
            logs.extend(f"  {line}" for line in joined)
        elif source and not target:
            logs.append(f"Skipped '{alias}': canonical '{canonical}' not in DB")
        elif not source:
            logs.append(f"No duplicate named '{alias}'")
    if commit:
        db.commit()
    else:
        db.flush()
    return logs


def apply_clubelo_to_canonical_clubs(
    db: Session,
    canonical_names: list[str] | None = None,
    fetch_live: bool = True,
) -> list[str]:
    """Pull ClubElo for merged canonical clubs and write ratings + history."""
    names = canonical_names or sorted(set(CLUB_ALIASES.values()))
    ratings = live_ratings(fetch_clubelo_ratings()) if fetch_live else {}
    review_elos = _approved_review_elos()
    logs = []
    now = datetime.now(timezone.utc)
    clubelo_names = list(ratings.keys()) if ratings else []

    for name in names:
        team = _find_team(db, name)
        if not team:
            logs.append(f"ClubElo skip: '{name}' not in DB")
            continue

        elo = None
        source = None
        approved_name = review_elos.get(team.name, (None, None))[0]
        if approved_name in ratings:
            elo = ratings[approved_name]
            source = f"ClubElo '{approved_name}' (approved name)"
        elif ratings:
            best, confidence = fuzzy_match_team(team.name, clubelo_names)
            if confidence < 0.85:
                for alias, canonical in CLUB_ALIASES.items():
                    if canonical == team.name and alias in ratings:
                        best, confidence = alias, 1.0
                        break
            if confidence >= 0.85 and best in ratings:
                elo = ratings[best]
                source = f"ClubElo '{best}' conf={confidence:.2f}"

        if elo is None and team.name in review_elos:
            clubelo_name, elo = review_elos[team.name]
            source = f"review file '{clubelo_name}'"

        if elo is None and team.name in DRAW_ELO_FALLBACK:
            elo = DRAW_ELO_FALLBACK[team.name]
            source = "UEFA draw fallback"

        if elo is None:
            logs.append(f"ClubElo skip '{team.name}': no rating source")
            continue

        team.elo = elo
        team.form_score = elo_to_form(elo)
        record_elo_history(db, team.id, elo, now)
        logs.append(f"ELO {elo} -> {team.name} ({source})")
    db.commit()
    return logs
