"""Where a rating comes from is stored, never guessed from the number (#32).

1500 was both the default and a valid rating, so a real 1500 counted as unrated.
Scoring also gave South American and MLS clubs a regional value that odds and
the API never saw, and two such clubs scored as perfectly matched.
"""
from datetime import datetime, timedelta, timezone

import pytest

from backend.database import ELO_BASIS_BASELINE, ELO_BASIS_PROVIDER, EloHistory, FixtureOdds
from backend.schemas.fixture import FixtureOut
from backend.scoring import NEUTRAL_ODDS_SCORE, score
from backend.services import elo as elo_service
from backend.services import updater
from backend.services.elo import apply_elo_matches, refresh_baselines, sync_ratings_for_competition
from backend.services.enrichment import enrich_fixture
from backend.services.ingestion.team_merge import merge_team_into
from backend.services.ingestion.team_resolver import TeamResolver
from backend.services.odds import add_model_odds, calculate_default_odds
from backend.services.ratings import regional_baselines
from backend.services.simulation import get_tournament_bracket_tree
from backend.services.standings import calculate_standings
from tests.factories import cup, fixture, league, membership, team, tournament

NOW = datetime(2026, 8, 14, tzinfo=timezone.utc)
RATING_REASONS = ("extremely close", "Well-matched", "massive upset", "David vs. Goliath", "Elite tier",
                  "extremely tight", "odds disparity")


def _club(db, name, elo=None, **fields):
    return team(db, name, elo=elo, team_type="Club", elo_source="clubelo", **fields)


def _match(db, season, home, away, days=3, **kwargs):
    return fixture(db, season, home, away, kickoff=NOW + timedelta(days=days), **kwargs)


def _season(db, name, **kwargs):
    return tournament(db, cup(db, name, home_advantage_elo=0, neutral_venue=True, **kwargs))


def _rating_reasons(result):
    return [r for r in result.reasons if any(text in r for text in RATING_REASONS)]


def _prices(db, row):
    db.flush()
    return [(o.odds_home, o.odds_draw, o.odds_away)
            for o in db.query(FixtureOdds).filter_by(fixture_id=row.id).order_by(FixtureOdds.id)]


# --- scoring ------------------------------------------------------------------

@pytest.mark.parametrize("competition, rating", [
    ("Copa Libertadores", 1620), ("US Open Cup", 1520), ("DFB Pokal", 1500),
])
def test_two_unrated_clubs_are_not_a_perfect_match_in_any_region(db_session, competition, rating):
    """Original failure: 1620 v 1620 scored 100 for proximity; only 1500 v 1500 was capped."""
    season = _season(db_session, competition)
    row = _match(db_session, season, _club(db_session, "Palmeiras"), _club(db_session, "Lanus"))
    add_model_odds(db_session, row)
    refresh_baselines(db_session, NOW)

    result = score(row, db_session)

    assert (row.home_team.elo, row.away_team.elo) == (rating, rating)
    assert result.competitiveness_score < 40
    assert result.odds_score == NEUTRAL_ODDS_SCORE  # Even model prices come from the same two estimates.
    assert _rating_reasons(result) == []


def test_two_clubs_really_rated_1500_are_a_close_match(db_session):
    season = _season(db_session, "DFB Pokal")
    row = _match(db_session, season, _club(db_session, "Real A", 1500), _club(db_session, "Real B", 1500))

    result = score(row, db_session)

    assert result.competitiveness_score > 70
    assert any("extremely close" in r for r in result.reasons)


@pytest.mark.parametrize("rated", [1640, 2050, 2400])
def test_an_estimate_is_never_compared_with_a_rating(db_session, rated):
    """2400 v 1620 averages 2010, which used to read as an "Elite tier clash"."""
    season = _season(db_session, "Copa Libertadores")
    row = _match(db_session, season, _club(db_session, "Rated", rated), _club(db_session, "Unrated"))
    refresh_baselines(db_session, NOW)
    add_model_odds(db_session, row)

    assert _rating_reasons(score(row, db_session)) == []


def test_bookmaker_prices_still_count_for_unrated_clubs(db_session):
    season = _season(db_session, "Copa Libertadores")
    row = _match(db_session, season, _club(db_session, "A"), _club(db_session, "B"))
    db_session.add(FixtureOdds(fixture_id=row.id, recorded_at=NOW, odds_home=2.5, odds_draw=3.1,
                               odds_away=2.6, source="bookmaker"))
    db_session.flush()

    result = score(row, db_session)

    assert result.odds_score > 80
    assert any("extremely tight" in r for r in result.reasons)


# --- one number for everyone --------------------------------------------------

def test_every_reader_gets_the_same_rating(db_session):
    db = db_session
    comp = league(db, "Brasileirão Série A", home_advantage_elo=110)
    season = tournament(db, comp, "2026")
    home, away = _club(db, "Flamengo"), _club(db, "Santos")
    for club in (home, away):
        membership(db, season, club)
    row = _match(db, season, home, away)
    knockout = _match(db, season, home, away, 9, stage="Final")

    refresh_baselines(db, NOW)

    expected = {"elo": 1620, "elo_basis": ELO_BASIS_BASELINE}
    payload = enrich_fixture(row, db, timezone.utc)
    final = get_tournament_bracket_tree(db, season.id)["bracket"]["final"]
    for shown in (payload["home_team"], final["team1"], *calculate_standings(db, "standings", season.id)):
        assert {key: shown[key] for key in expected} == expected
    assert home.form_score == 56.0
    assert _prices(db, row) == [calculate_default_odds(1620, 1620, neutral_venue=False, home_advantage=110)]
    assert row.watchability_score > 0 and knockout.watchability_score > 0


def test_a_feed_file_from_before_the_marker_still_loads(db_session):
    season = _season(db_session, "DFB Pokal")
    row = _match(db_session, season, _club(db_session, "A", 1700), _club(db_session, "B"))
    payload = enrich_fixture(row, db_session, timezone.utc)
    assert [FixtureOut(**payload).model_dump()[side]["elo_basis"] for side in ("home_team", "away_team")] == [
        "provider", "baseline"
    ]
    for side in ("home_team", "away_team"):
        del payload[side]["elo_basis"]

    assert FixtureOut(**payload).home_team.elo_basis is None


# --- which region -------------------------------------------------------------

@pytest.mark.parametrize("name, code, competition, expected", [
    ("Parma", "PAR", "Serie A", 1500),
    ("SC Braga", "BRA", "Primeira Liga", 1500),
    ("Chicago Fire", "CHI", "Major League Soccer", 1520),
    ("Boca Juniors", "BOC", "Copa Libertadores", 1620),
])
def test_competitions_beat_a_wrong_country_code(db_session, name, code, competition, expected):
    """Club codes are often the first letters of a name (#227)."""
    club = _club(db_session, name, country_code=code)
    _match(db_session, _season(db_session, competition), club, _club(db_session, "Other"))
    assert regional_baselines(db_session, [club]) == {club.id: expected}


@pytest.mark.parametrize("name, code, team_type, expected", [
    ("Santos", "BRA", "Club", 1620),
    ("Partizan", "PAR", "Club", 1500),  # Made from the name, so it is no evidence.
    ("Brazil", "BRA", "National", 1620),
    ("Cruz Azul", "MEX", "Club", 1520),
    ("Nowhere", None, "Club", 1500),
])
def test_the_country_code_decides_without_matches(db_session, name, code, team_type, expected):
    row = team(db_session, name, country_code=code, team_type=team_type)
    assert regional_baselines(db_session, [row]) == {row.id: expected}


def test_a_club_in_two_regions_takes_the_one_it_plays_in_most(db_session):
    club, other = _club(db_session, "Wrongly Merged"), _club(db_session, "Other")
    _match(db_session, _season(db_session, "Serie A"), club, other)
    libertadores = _season(db_session, "Copa Libertadores")
    for days in (4, 5):
        _match(db_session, libertadores, other, club, days)
    assert regional_baselines(db_session, [club]) == {club.id: 1620}


# --- refreshing baselines -----------------------------------------------------

def test_refresh_leaves_a_rated_pair_alone(db_session):
    season = _season(db_session, "Copa Libertadores")
    rated = _match(db_session, season, _club(db_session, "A", 1500), _club(db_session, "B", 1874),
                   watchability_score=11.0)
    _match(db_session, season, _club(db_session, "C"), _club(db_session, "D"))

    moved = refresh_baselines(db_session, NOW)

    assert len(moved) == 2
    assert (rated.home_team.elo, rated.away_team.elo) == (1500, 1874)
    assert (rated.watchability_score, _prices(db_session, rated)) == (11.0, [])


def test_refresh_is_idempotent_and_never_scores_a_played_match_again(db_session):
    season = _season(db_session, "Copa Libertadores")
    a, b = _club(db_session, "A"), _club(db_session, "B")
    upcoming = _match(db_session, season, a, b, watchability_score=11.0)
    played = _match(db_session, season, b, a, -3, status="Finished", home_score=1, away_score=0,
                    watchability_score=11.0)

    assert refresh_baselines(db_session, NOW) == {a.id, b.id}
    assert upcoming.watchability_score != 11.0
    assert played.watchability_score == 11.0
    upcoming.watchability_score = 11.0
    assert refresh_baselines(db_session, NOW) == set()
    assert upcoming.watchability_score == 11.0
    assert len(_prices(db_session, upcoming)) == 1


def test_a_club_stays_on_its_baseline_after_ten_results(db_session):
    """The backtest did not support ratings computed from results, so ten wins change nothing."""
    season = _season(db_session, "Copa Libertadores")
    winner, loser = _club(db_session, "Winner"), _club(db_session, "Loser")
    for days in range(1, 13):
        _match(db_session, season, winner, loser, -days, status="Finished", home_score=3, away_score=0)
        refresh_baselines(db_session, NOW)
        assert (winner.elo, winner.elo_basis, loser.elo) == (1620, ELO_BASIS_BASELINE, 1620)


def test_the_daily_update_gives_new_clubs_their_baseline(db_session, monkeypatch):
    db = db_session
    season = _season(db, "Copa Sudamericana")
    monkeypatch.setattr(updater, "sync_global_date_results", lambda *args: (1, 0))
    monkeypatch.setattr(updater, "sync_non_fd_date_overlay", lambda *args: (0, 0))
    monkeypatch.setattr("backend.services.feed_builder.build_fixtures_feed_cache", lambda *args, **kwargs: {})

    def recover(session):
        _match(session, season, _club(session, "New Club"), _club(session, "Other"), -1,
               status="Finished", home_score=1, away_score=0)
        return {}

    monkeypatch.setattr(updater, "retry_overdue_results", recover)
    monkeypatch.setattr(elo_service, "fetch_clubelo_ratings", dict)
    updater.update_results_and_odds(db)

    assert [(row.home_team.elo, row.away_team.elo) for row in season.fixtures] == [(1620, 1620)]


# --- provider ratings ---------------------------------------------------------

def _sync(db, monkeypatch, ratings, competition="Premier League"):
    calls = []
    monkeypatch.setattr(elo_service, "fetch_clubelo_ratings", lambda: calls.append(1) or ratings)
    monkeypatch.setattr(elo_service, "approved_clubelo_names", dict)
    return sync_ratings_for_competition(db, league(db, competition), NOW), len(calls)


def test_a_provider_can_confirm_1500(db_session, monkeypatch):
    """Original failure: the sync skipped an equal number, so a real 1500 never counted as rated."""
    club = _club(db_session, "Real 1500")
    assert _sync(db_session, monkeypatch, {"Real 1500": 1500}) == (1, 1)
    assert (club.elo, club.elo_basis) == (1500, ELO_BASIS_PROVIDER)


def test_eloratings_can_confirm_1500(db_session, monkeypatch):
    haiti = team(db_session, "Haiti", team_type="National")
    monkeypatch.setattr(elo_service, "fetch_current_elo_ratings", lambda: {"Haiti": 1500})
    world_cup = cup(db_session, "FIFA World Cup", type="International")
    assert sync_ratings_for_competition(db_session, world_cup, NOW) == 1
    assert haiti.elo_basis == ELO_BASIS_PROVIDER


def test_a_provider_rating_replaces_a_baseline_and_then_stays(db_session, monkeypatch):
    season = _season(db_session, "Copa Libertadores")
    club, other = _club(db_session, "Flamengo"), _club(db_session, "Other")
    row = _match(db_session, season, club, other)
    refresh_baselines(db_session, NOW)

    _sync(db_session, monkeypatch, {"Flamengo": 1882})

    assert (club.elo, club.elo_basis, club.form_score) == (1882, ELO_BASIS_PROVIDER, 69.1)
    assert _prices(db_session, row)[-1] == calculate_default_odds(1882, 1620, neutral_venue=True)
    assert refresh_baselines(db_session, NOW) == set()


def test_baselines_do_not_block_the_clubelo_sync_of_the_day(db_session, monkeypatch):
    """The sync runs once a day, and today's EloHistory of a club is how it knows it ran."""
    _match(db_session, _season(db_session, "Copa Libertadores"), _club(db_session, "A"), _club(db_session, "B"))
    assert refresh_baselines(db_session, NOW)
    assert db_session.query(EloHistory).count() == 0
    assert _sync(db_session, monkeypatch, {"A": 1700}) == (1, 1)


def test_an_approved_name_without_a_rating_is_not_applied(db_session, tmp_path):
    club = _club(db_session, "Deportivo La Coruna")
    review = tmp_path / "review.json"
    review.write_text('[{"api_football_name": "Deportivo La Coruna", "clubelo_name": "Deportivo", '
                      '"elo": null, "status": "approved"}]', encoding="utf-8")
    assert apply_elo_matches(db_session, str(review), NOW)
    assert (club.elo, club.elo_basis) == (1500, ELO_BASIS_BASELINE)


# --- merging and matching clubs -----------------------------------------------

@pytest.mark.parametrize("source, target, expected", [
    ((1500, "provider"), (1620, "baseline"), (1500, "provider")),
    ((1620, "baseline"), (1500, "provider"), (1500, "provider")),
    ((1900, "provider"), (1700, "provider"), (1700, "provider")),
    ((1620, "baseline"), (1500, "baseline"), (1500, "baseline")),
])
def test_a_merge_keeps_the_better_basis(db_session, source, target, expected):
    duplicate = _club(db_session, "Duplicate", source[0], elo_basis=source[1])
    kept = _club(db_session, "Kept", target[0], elo_basis=target[1])
    merge_team_into(db_session, duplicate, kept)
    assert (kept.elo, kept.elo_basis) == expected


def test_the_resolver_prefers_the_rated_duplicate_whatever_its_number(db_session):
    _club(db_session, "Como 1907")
    rated = _club(db_session, "Como", 1500)
    found = TeamResolver().resolve(db_session, "football_data", "FC Como", 1)
    assert found is rated


def test_a_new_club_starts_as_an_estimate(db_session):
    club = TeamResolver().resolve(db_session, "football_data", "Santos FC", 1, country_code="BRA")
    assert (club.elo, club.elo_basis, club.form_score) == (1620, ELO_BASIS_BASELINE, 56.0)
