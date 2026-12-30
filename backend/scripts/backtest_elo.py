"""Would Elo ratings computed from our own results beat the regional baselines? (#32)

    python -m backend.scripts.backtest_elo
    python -m backend.scripts.backtest_elo --k 30 --min-matches 5 --cutoffs 2026-05-01 2026-07-20

Read-only: it uses the database of DATABASE_URL and writes nothing. Takes a few seconds.

Clubs that no provider rates are replayed from their baseline over the matches
before each cut-off, in kickoff order. The matches between that cut-off and the
next are then predicted twice, with the baselines and with the computed ratings.
Only matches where a club has a computed rating are compared, because the
others get the same prediction. Lower log loss and Brier scores are better, so
a negative difference favours computed ratings. The interval is a paired
bootstrap over matches.

The control does the same for the big five leagues with their provider ratings
hidden. It shows that the method and the test can find a gain where there is one.

Leakage: a provider rating is today's, so it already knows the matches being
predicted. That touches only matches between a rated and an unrated club. The
"both unrated" line leaves them out.
"""
import argparse
import math
import random
from collections import Counter
from datetime import datetime

from backend.database import Competition, Fixture, Team, Tournament, open_session
from backend.services.odds import calculate_default_odds
from backend.services.ratings import DEFAULT_BASELINE, current_rating, is_rated, regional_baselines
from backend.services.settling import results_query

BIG_FIVE = ("Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1")
RESAMPLES = 2000


def load_matches(db) -> list[tuple]:
    """(kickoff, home id, away id, home goals, away goals, home advantage, competition), oldest first."""
    rows = (
        results_query(db)
        .join(Tournament, Fixture.tournament_id == Tournament.id)
        .join(Competition, Tournament.competition_id == Competition.id)
        .order_by(Fixture.date_utc, Fixture.id)
        .with_entities(
            Fixture.date_utc, Fixture.home_team_id, Fixture.away_team_id, Fixture.home_score, Fixture.away_score,
            Competition.home_advantage_elo, Competition.neutral_venue, Competition.name,
        )
    )
    return [
        (when, home, away, hg, ag, 0 if neutral else 100 if advantage is None else advantage, name)
        for when, home, away, hg, ag, advantage, neutral, name in rows
    ]


def replay(matches, start: dict[int, int], fixed: dict[int, int], k: float) -> tuple[dict, Counter]:
    """Ratings of the ``start`` teams after these matches, and how many each played."""
    ratings, played = dict(start), Counter()
    for _, home, away, home_goals, away_goals, advantage, _ in matches:
        gap = ratings.get(home, fixed.get(home)) + advantage - ratings.get(away, fixed.get(away))
        result = 0.5 if home_goals == away_goals else float(home_goals > away_goals)
        change = k * (result - 1 / (1 + 10 ** (-gap / 400)))
        for team, delta in ((home, change), (away, -change)):
            played[team] += 1
            if team in ratings:
                ratings[team] += delta
    return ratings, played


def losses(home: float, away: float, match: tuple) -> tuple[float, float]:
    """Log loss and Brier score of the model prices used on the site."""
    prices = calculate_default_odds(home, away, neutral_venue=False, home_advantage=match[5])
    total = sum(1 / price for price in prices)
    chances = [1 / price / total for price in prices]
    outcome = 1 if match[3] == match[4] else 0 if match[3] > match[4] else 2
    return -math.log(chances[outcome]), sum((p - (i == outcome)) ** 2 for i, p in enumerate(chances))


def compare(matches, start, fixed, cutoffs, k, min_matches) -> list[dict]:
    known = {**fixed, **start}
    rows = []
    for since, until in zip(cutoffs, [*cutoffs[1:], datetime.max]):
        ratings, played = replay([m for m in matches if m[0] < since], start, fixed, k)
        computed = {team: ratings[team] for team in start if played[team] >= min_matches}
        for match in matches:
            home, away = match[1], match[2]
            if since <= match[0] < until and (home in computed or away in computed):
                rows.append({
                    "since": since, "competition": match[6],
                    "unrated": home in start and away in start,
                    "computed": home in computed and away in computed,
                    "before": losses(known[home], known[away], match),
                    "after": losses(computed.get(home, known[home]), computed.get(away, known[away]), match),
                })
    return rows


def show(label: str, rows: list[dict]) -> None:
    if not rows:
        print(f"{label:<30} n=   0")
        return
    text = f"{label:<30} n={len(rows):4}"
    for index, name in enumerate(("log loss", "Brier")):
        changes = [row["after"][index] - row["before"][index] for row in rows]
        pick = random.Random(1)
        means = sorted(sum(pick.choices(changes, k=len(changes))) / len(changes) for _ in range(RESAMPLES))
        low, high = means[int(RESAMPLES * 0.025)], means[int(RESAMPLES * 0.975)]
        before, after = (sum(row[side][index] for row in rows) / len(rows) for side in ("before", "after"))
        better = sum(mean < 0 for mean in means) / RESAMPLES
        text += f" | {name} {before:.4f} -> {after:.4f}, {after - before:+.4f} [{low:+.4f}, {high:+.4f}] P(better) {better:.2f}"
    print(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--k", type=float, default=20)
    parser.add_argument("--min-matches", type=int, default=10)
    parser.add_argument("--cutoffs", nargs="+", type=datetime.fromisoformat,
                        default=[datetime(2026, 5, 1), datetime(2026, 7, 20)])
    parser.add_argument("--control-cutoffs", nargs="+", type=datetime.fromisoformat,
                        default=[datetime(2025, 12, 1), datetime(2026, 2, 1), datetime(2026, 4, 1)])
    args = parser.parse_args()

    db = open_session()
    try:
        matches = load_matches(db)
        teams = db.query(Team).all()
        start = regional_baselines(db, [team for team in teams if not is_rated(team)])
        fixed = {team.id: current_rating(team) for team in teams if is_rated(team)}
    finally:
        db.close()

    rows = compare(matches, start, fixed, args.cutoffs, args.k, args.min_matches)
    print(f"K={args.k:g}, at least {args.min_matches} matches, {len(start)} unrated clubs")
    show("all", rows)
    for cutoff in args.cutoffs:
        show(f"  from {cutoff:%Y-%m-%d}", [row for row in rows if row["since"] == cutoff])
    mls = "Major League Soccer"
    show("  MLS", [row for row in rows if row["competition"] == mls])
    south = ("Libertadores", "Sudamericana", "Argentina", "Bras")
    show("  South America", [row for row in rows if any(name in row["competition"] for name in south)])
    show("  both unrated", [row for row in rows if row["unrated"]])
    show("  both computed", [row for row in rows if row["computed"]])

    big_five = [match for match in matches if match[6] in BIG_FIVE]
    hidden = {team: DEFAULT_BASELINE for match in big_five for team in match[1:3]}
    show("control: big five", compare(big_five, hidden, {}, args.control_cutoffs, args.k, args.min_matches))


if __name__ == "__main__":
    main()
