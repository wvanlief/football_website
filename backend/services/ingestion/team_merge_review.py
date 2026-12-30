"""The ``merge-duplicate-teams`` command.

Only the approved entries of ``data/team_merge_review.json`` are acted on. The
report runs the same merges and then rolls everything back, so it shows what
``execute`` would do and which suspects would be left.
"""
import json
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path

from sqlalchemy.orm import Session

from backend.database import Competition, ExternalTeamMapping, Fixture, Team, Tournament, TournamentTeam
from backend.services.ingestion.club_matching import MOVED_WITHIN, fold_name
from backend.services.ingestion.fixture_identity import is_stamped
from backend.services.ingestion.normalizer import NameNormalizer
from backend.services.ingestion.team_merge import (
    MergeRefused,
    correct_fixture_club,
    describe_fixture,
    merge_team_into,
    teams_named,
    utc_day,
)

REVIEW_PATH = Path(__file__).resolve().parents[2] / "data" / "team_merge_review.json"
STATUSES = ("pending", "approved", "rejected")
ALIKE = 0.8  # "slavia prague" and "slavia praha" score exactly this.


def load_review(path: Path | None = None) -> dict:
    review = json.loads(Path(path or REVIEW_PATH).read_text(encoding="utf-8"))
    for entry in review["pairs"] + review["corrections"]:
        if entry.get("status") not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}: {entry}")
    return review


def _the_team(db: Session, name: str, team_type: str | None = None) -> Team:
    rows = teams_named(db, name)
    if len(rows) != 1:
        raise MergeRefused(f"{len(rows)} rows are named '{name}'")
    if team_type and rows[0].team_type != team_type:
        raise MergeRefused(f"'{name}' is stored as {rows[0].team_type}, not {team_type}")
    return rows[0]


def _provider_ids(db: Session, team: Team) -> list[ExternalTeamMapping]:
    return db.query(ExternalTeamMapping).filter_by(team_id=team.id).order_by(ExternalTeamMapping.id).all()


def _describe_team(db: Session, team: Team, tournaments: dict[int, str]) -> str:
    rows = db.query(Fixture.tournament_id).filter(
        (Fixture.home_team_id == team.id) | (Fixture.away_team_id == team.id)
    )
    matches = ", ".join(f"{tournaments[i]}: {n}" for i, n in sorted(Counter(i for i, in rows).items()))
    ids = ", ".join(f"{row.provider_name} {row.external_id}" for row in _provider_ids(db, team))
    return (
        f"#{team.id} {team.name} [{team.country_code}] api_id {team.api_id}; "
        f"provider ids: {ids or 'none'}; matches: {matches or 'none'}"
    )


def _merge_pair(db: Session, entry: dict, tournaments: dict[int, str]) -> tuple[str, list[str]]:
    if not teams_named(db, entry["merge"]):
        return "nothing to do", []
    source = _the_team(db, entry["merge"], entry["team_type"])
    target = _the_team(db, entry["keep"], entry["team_type"])
    lines = [f"keep  {_describe_team(db, target, tournaments)}", f"merge {_describe_team(db, source, tournaments)}"]
    return "merged", lines + [f"match {line}" for line in merge_team_into(db, source, target)]


def _correct_match(db: Session, entry: dict) -> tuple[str, list[str]]:
    fixture = db.get(Fixture, entry["fixture_id"])
    if fixture is None:
        return "nothing to do", []
    wrong, right = _the_team(db, entry["wrong"]), _the_team(db, entry["right"])
    if getattr(fixture, f"{entry['side']}_team_id") == right.id:
        return "nothing to do", []
    lines = [f"now   {describe_fixture(fixture)}"]
    return "corrected", lines + [
        f"match {line}" for line in correct_fixture_club(db, fixture, entry["side"], wrong, right)
    ]


def _names_look_alike(first: str, second: str) -> bool:
    first, second = (fold_name(NameNormalizer().lookup_key(name)) for name in (first, second))
    if not first or not second:
        return False
    return (
        f" {first} " in f" {second} "
        or f" {second} " in f" {first} "
        or SequenceMatcher(None, first, second).ratio() >= ALIKE
    )


def _is_hidden_leftover(fixture: Fixture, stamped_tournaments: set[int]) -> bool:
    """A scheduled draw row the site hides because the tournament has provider matches (#145)."""
    return (
        fixture.status == "Scheduled"
        and not is_stamped(fixture.api_id)
        and fixture.tournament_id in stamped_tournaments
    )


def _same_slot_suspects(fixtures: list[Fixture], reviewed: set[frozenset]) -> tuple[list[str], int]:
    """Pairs of clubs that met the same club, in the same role, on the same day.

    A pair seen only through hidden draw rows is listed when the names look
    alike. The others are counted: the draw calendar was simply different.
    """
    stamped = {fixture.tournament_id for fixture in fixtures if is_stamped(fixture.api_id)}
    slots = defaultdict(list)
    for fixture in fixtures:
        day = utc_day(fixture.date_utc)
        slots[(fixture.tournament_id, day, "home", fixture.home_team_id)].append((fixture.away_team, fixture))
        slots[(fixture.tournament_id, day, "away", fixture.away_team_id)].append((fixture.home_team, fixture))
    found = defaultdict(list)
    for rows in slots.values():
        for (first, one), (second, other) in combinations(rows, 2):
            pair = frozenset((first.name, second.name))
            if len(pair) == 2 and pair not in reviewed:
                found[pair].append((one, other))
    lines, hidden = [], 0
    for pair, evidence in sorted(found.items(), key=lambda item: (-len(item[1]), sorted(item[0]))):
        names = sorted(pair)
        visible = [rows for rows in evidence if not any(_is_hidden_leftover(row, stamped) for row in rows)]
        if not visible and not _names_look_alike(*names):
            hidden += 1
            continue
        one, other = (visible or evidence)[0]
        lines.append(
            f"{names[0]} / {names[1]}: {len(evidence)} matches, "
            f"for example {describe_fixture(one)} and {describe_fixture(other)}"
        )
    return lines, hidden


def _idle_suspects(db: Session, fixtures: list[Fixture], tournaments: dict[int, str], reviewed: set) -> list[str]:
    """Registered clubs without a match whose name resembles a club that plays there."""
    playing = defaultdict(set)
    for fixture in fixtures:
        playing[fixture.tournament_id] |= {fixture.home_team.name, fixture.away_team.name}
    lines = []
    registered = db.query(TournamentTeam.tournament_id, Team.name).join(Team, Team.id == TournamentTeam.team_id)
    for tournament_id, name in sorted(registered.all()):
        if name in playing[tournament_id]:
            continue
        alike = sorted(
            other for other in playing[tournament_id]
            if frozenset((name, other)) not in reviewed and _names_look_alike(name, other)
        )
        if alike:
            lines.append(f"{tournaments[tournament_id]}: {name} has no match; compare {', '.join(alike)}")
    return lines


def _nearby_days(fixtures: list[Fixture]) -> list[str]:
    pairings = defaultdict(list)
    for fixture in fixtures:
        pairings[(fixture.tournament_id, fixture.home_team_id, fixture.away_team_id)].append(fixture)
    return [
        f"{describe_fixture(one)} and {describe_fixture(other)}"
        for rows in pairings.values()
        for one, other in combinations(rows, 2)
        if utc_day(one.date_utc) != utc_day(other.date_utc)
        and abs(utc_day(one.date_utc) - utc_day(other.date_utc)) <= MOVED_WITHIN
    ]


def merge_duplicate_teams(db: Session, execute: bool = False, path: Path | None = None) -> dict:
    """Print the report; with ``execute``, merge and commit each approved entry on its own.

    An entry that cannot be merged safely is printed and skipped. The result's
    status is "error" when ``execute`` had to skip one.
    """
    review = load_review(path)
    tournaments = {
        row.id: f"{name} {row.season_name}"
        for row, name in db.query(Tournament, Competition.name).join(Competition)
    }
    result = {"status": "success", "merged": 0, "corrected": 0, "nothing to do": 0, "refused": []}

    def run(title: str, step, *args) -> None:
        try:
            outcome, lines = step(db, *args)
        except MergeRefused as refusal:
            if execute:
                db.rollback()
            result["refused"].append(title)
            print(f"\nREFUSED {title}: {refusal}")
            return
        if outcome == "nothing to do":
            result[outcome] += 1
            return
        if execute:
            db.commit()
        result[outcome] += 1
        print("\n".join([f"\n{title}", *(f"  {line}" for line in lines)]))

    try:
        print("== Approved pairs ==")
        for entry in review["pairs"]:
            if entry["status"] == "approved":
                run(f"{entry['keep']} <- {entry['merge']}", _merge_pair, entry, tournaments)
        print("\n== Approved corrections ==")
        corrections = [entry for entry in review["corrections"] if entry["status"] == "approved"]
        for entry in corrections:
            title = f"match {entry['fixture_id']}: {entry['wrong']} -> {entry['right']}"
            run(title, _correct_match, entry)
        print("\nProvider ids of the clubs above. An id on the wrong club repeats the mistake at the next sync:")
        for name in dict.fromkeys(name for entry in corrections for name in (entry["wrong"], entry["right"])):
            for team in teams_named(db, name):
                print(f"  {_describe_team(db, team, tournaments)}")

        for entry in review["pairs"] + review["corrections"]:
            if entry["status"] == "pending":
                print(f"\nWaiting for review: {json.dumps(entry, ensure_ascii=False)}")

        reviewed = {frozenset((entry["keep"], entry["merge"])) for entry in review["pairs"]}
        fixtures = db.query(Fixture).filter(
            Fixture.home_team_id.isnot(None), Fixture.away_team_id.isnot(None)
        ).order_by(Fixture.id).all()
        same_slot, hidden = _same_slot_suspects(fixtures, reviewed)
        idle = _idle_suspects(db, fixtures, tournaments, reviewed)
        nearby = _nearby_days(fixtures)
        for heading, lines in (
            ("New suspects: same opponent, role and day", same_slot),
            ("New suspects: registered without a match, with a similar name", idle),
            ("Same pairing on nearby days, never joined", nearby),
        ):
            print(f"\n== {heading}: {len(lines)} ==")
            print("\n".join(f"  {line}" for line in lines) or "  none")
        if hidden:
            print(f"\n{hidden} more pairs differ only on hidden draw rows, with names that do not look alike (#145).")
        result["suspects"] = {"same_slot": same_slot, "idle": idle, "nearby": nearby}
    finally:
        db.rollback()

    if execute and result["refused"]:
        result["status"] = "error"
    print(
        f"\n{'Done' if execute else 'Report only, nothing was changed'}: {result['merged']} pairs merged, "
        f"{result['corrected']} matches corrected, {result['nothing to do']} entries already done or not stored, "
        f"{len(result['refused'])} refused."
    )
    print("Next: python -m backend.cli recalculate" if execute else "Add --execute to make these changes.")
    return result
