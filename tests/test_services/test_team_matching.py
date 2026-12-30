"""A provider's club is matched on more than its name (#227).

"Barcelona SC" of Ecuador resolved to FC Barcelona, and its provider id was then
linked to the Spanish club for good.
"""
import json
from unittest.mock import patch

import pytest

from backend.database import ExternalTeamMapping, FixtureOdds, Team
from backend.scoring import is_hot_list_eligible
from backend.services.ratings import regional_baselines
from backend.services.elo import AUTO_APPROVE_CONFIDENCE, fuzzy_match_team, review_elo_matches
from backend.services.ingestion import team_resolver
from backend.services.ingestion.club_country import country_of, origin_of
from backend.services.ingestion.fixture_upserter import FixtureUpserter
from backend.services.ingestion.normalizer import NameNormalizer
from backend.services.ingestion.team_resolver import TeamResolver
from backend.services.odds import update_odds_from_api
from backend.services.providers import football_api, football_data, highlightly, openfootball, thesportsdb
from backend.services.providers.football_data import FootballDataProvider
from backend.services.seeder import DEFAULT_LEAGUES_TO_SEED, fetch_and_seed_teams
from tests.factories import cup, fixture, league, tournament


def club(db, name, country_code=None, elo=1500, **fields):
    row = Team(name=name, country_code=country_code, elo=elo, team_type="Club", elo_source="clubelo", **fields)
    db.add(row)
    db.flush()
    return row


def plays_in(db, competition, *clubs, stamped=True):
    """A tournament of ``competition`` in which each club has a match."""
    row = tournament(db, competition)
    for number, team in enumerate(clubs):
        fixture(db, row, team, club(db, f"Opponent {row.id}-{number}"), stamp=f"fd_{row.id}{number}" if stamped else None)
    return row


def linked_club(db, provider, external_id):
    db.flush()
    row = db.query(ExternalTeamMapping).filter_by(provider_name=provider, external_id=str(external_id)).one_or_none()
    return row.team_id if row else None


# --- the resolver ---------------------------------------------------------------

def test_barcelona_of_ecuador_is_not_fc_barcelona(db_session):
    spanish = club(db_session, "Barcelona", "BAR", elo=1951, api_id=529)
    plays_in(db_session, league(db_session, "La Liga"), spanish)

    resolved = TeamResolver().resolve(
        db_session, "football_data", "Barcelona SC", external_id=9001, country_code="ECU",
    )

    assert resolved.id != spanish.id
    assert (resolved.name, resolved.country_code) == ("Barcelona SC", "ECU")
    assert linked_club(db_session, "football_data", 9001) == resolved.id


def test_liverpool_of_montevideo_is_not_liverpool(db_session, capsys):
    english = club(db_session, "Liverpool", "LIV", elo=1925)
    plays_in(db_session, league(db_session, "Premier League"), english)
    libertadores = tournament(db_session, cup(db_session, "Copa Libertadores"))
    champions_league = tournament(db_session, cup(db_session, "UEFA Champions League"))
    resolver = TeamResolver()

    uruguayan = resolver.resolve(
        db_session, "football_api", "Liverpool FC", external_id=2349, tournament_id=libertadores.id,
    )
    assert uruguayan.id != english.id
    assert linked_club(db_session, "football_api", 2349) == uruguayan.id
    assert "'Liverpool FC' is not 'Liverpool'" in capsys.readouterr().out

    # The English club still resolves, although a row now has its exact spelling.
    fixture(db_session, libertadores, uruguayan, club(db_session, "Nacional"), stamp="fa_1")
    again = resolver.resolve(
        db_session, "football_api", "Liverpool FC", external_id=40, tournament_id=champions_league.id,
    )
    assert again.id == english.id


def _matches():
    kickoff = "2026-08-12T19:00:00+00:00"
    names = {"home": "Liverpool FC", "away": "Racing Club"}
    return [
        football_data.normalize_match({
            "id": 1, "utcDate": kickoff, "homeTeam": {"id": 11, "name": names["home"]},
            "awayTeam": {"id": 12, "name": names["away"]},
        }),
        football_api.normalize_match({
            "fixture": {"id": 1, "date": kickoff, "status": {"short": "NS"}},
            "teams": {"home": {"id": 11, "name": names["home"]}, "away": {"id": 12, "name": names["away"]}},
        }),
        highlightly.normalize_match({
            "id": 1, "date": kickoff, "homeTeam": {"id": 11, "name": names["home"]},
            "awayTeam": {"id": 12, "name": names["away"]},
        }),
        openfootball.normalize_match(
            {"date": "2026-08-12", "team1": names["home"], "team2": names["away"]}, "Premier League"),
        thesportsdb.normalize_match({
            "idEvent": "1", "strTimestamp": "2026-08-12T19:00:00", "strHomeTeam": names["home"],
            "strAwayTeam": names["away"], "idHomeTeam": "11", "idAwayTeam": "12",
        }, "Copa Libertadores"),
    ]


@pytest.mark.parametrize("match", _matches(), ids=lambda match: match.provider)
def test_every_provider_says_which_tournament_the_club_plays_in(db_session, match):
    english = club(db_session, "Liverpool", "LIV", elo=1925)
    plays_in(db_session, league(db_session, "Premier League"), english)
    libertadores = tournament(db_session, cup(db_session, "Copa Libertadores"))

    row, _created = FixtureUpserter().upsert_fixture(db_session, libertadores, match)

    assert row.home_team.name == "Liverpool FC"
    assert row.home_team_id != english.id


def test_an_abbreviated_club_code_is_not_a_country(db_session):
    """Adjacent case: nearly every stored club code is one, so it must not refuse a right match."""
    madrid = club(db_session, "Real Madrid", "REA", elo=1990)
    porto = club(db_session, "FC Porto", "POR", elo=1800)
    plays_in(db_session, league(db_session, "La Liga"), madrid)
    resolver = TeamResolver()

    assert resolver.resolve(db_session, "football_data", "Real Madrid CF", 86, country_code="ESP").id == madrid.id
    assert resolver.resolve(db_session, "football_data", "Porto", 503, country_code="POR").id == porto.id


def test_a_club_without_evidence_still_matches_by_name(db_session):
    known = club(db_session, "Real Oviedo", "REA")
    laliga = tournament(db_session, league(db_session, "La Liga"))
    assert TeamResolver().resolve(
        db_session, "football_data", "Real Oviedo CF", 1048, country_code="ESP", tournament_id=laliga.id,
    ).id == known.id


def test_a_welsh_club_of_the_english_leagues_is_one_club(db_session):
    cardiff = club(db_session, "Cardiff", "CAR")
    plays_in(db_session, cup(db_session, "FA Cup"), cardiff)
    assert TeamResolver().resolve(db_session, "football_data", "Cardiff FC", 715, country_code="WAL").id == cardiff.id


def test_an_ambiguous_club_is_neither_linked_nor_created(db_session, capsys):
    first = club(db_session, "Union SC", elo=1700, api_id=1)
    second = club(db_session, "AC Union")
    cup_row = tournament(db_session, cup(db_session, "UEFA Europa League"))
    db_session.commit()

    with pytest.raises(team_resolver.AmbiguousClub) as refusal:
        TeamResolver().resolve(db_session, "highlightly", "Union", external_id=77, tournament_id=cup_row.id)
    assert "'Union SC'" in str(refusal.value) and "'AC Union'" in str(refusal.value)

    match = highlightly.normalize_match({
        "id": 5, "date": "2026-09-17T19:00:00Z",
        "homeTeam": {"id": 77, "name": "Union"}, "awayTeam": {"id": 78, "name": "Union SC"},
    })
    assert FixtureUpserter().upsert_fixture(db_session, cup_row, match) == (None, False)
    assert "match skipped, 'Union' can be" in capsys.readouterr().out
    assert linked_club(db_session, "highlightly", 77) is None
    assert {team.id for team in db_session.query(Team)} == {first.id, second.id}


def test_seeding_goes_on_after_an_ambiguous_club(db_session, monkeypatch, capsys):
    club(db_session, "Union SC")
    club(db_session, "AC Union")
    db_session.commit()
    monkeypatch.setattr("backend.services.seeder.fetch_clubelo_ratings", lambda: {})
    monkeypatch.setattr(
        FootballDataProvider, "fetch_teams", lambda *args: [{"id": 1, "name": "Union"}, {"id": 2, "name": "Getafe CF"}],
    )
    fetch_and_seed_teams(db_session, api_league_id=140, api_season=2026)
    assert "club skipped, 'Union' can be" in capsys.readouterr().out
    assert linked_club(db_session, "football_data", 1) is None
    assert linked_club(db_session, "football_data", 2) is not None


def test_the_club_with_provider_matches_beats_a_leftover_of_the_draw(db_session):
    """The better rated row used to win, whatever it played in."""
    real = club(db_session, "FC Lugano", "LUG")
    leftover = club(db_session, "Lugano", "SUI", elo=1450)
    row = tournament(db_session, cup(db_session, "UEFA Conference League"))
    opponent = club(db_session, "Opponent")
    fixture(db_session, row, real, opponent, stamp="hl_1")
    fixture(db_session, row, leftover, opponent)
    assert TeamResolver().resolve(db_session, "thesportsdb", "Lugano FC", 5, tournament_id=row.id).id == real.id


def test_a_known_alias_stored_twice_is_not_ambiguous(db_session):
    club(db_session, "Rapid Vienna", elo=1500, api_id=781)
    canonical = club(db_session, "Rapid Wien", elo=1381)
    assert TeamResolver().resolve(db_session, "thesportsdb", "SK Rapid Wien", 6).id == canonical.id


# --- country codes --------------------------------------------------------------

def _baseline(db, team):
    return regional_baselines(db, [team])[team.id]


def test_a_new_club_without_a_country_has_no_code(db_session):
    resolver = TeamResolver()
    parma = resolver.resolve(db_session, "openfootball", "Parma", "Parma")
    assert parma.country_code is None
    assert parma.badge_url == "/static/badges/default.png"
    assert resolver.resolve(db_session, "openfootball", "Parma", "Parma").id == parma.id
    assert resolver.resolve(db_session, "football_data", "Faroe Islands", 1, team_type="National").country_code is None
    assert resolver.resolve(db_session, "football_data", "Brazil", 2, team_type="National").country_code == "BRA"


@pytest.mark.parametrize("name,code", [("FK Partizan", "PAR"), ("Coleraine FC", "COL"), ("Bologna", "BOL"), ("Cannes", "CAN")])
def test_stored_abbreviations_are_not_read_as_american_countries(db_session, name, code):
    team = club(db_session, name, code)
    row = tournament(db_session, cup(db_session, "UEFA Conference League"))
    match = fixture(db_session, row, team, club(db_session, "Visitors"))
    assert country_of(team) is None
    assert _baseline(db_session, team) == 1500
    assert _baseline(db_session, club(db_session, f"{name} Reserves", code)) == 1500  # No matches to tell.
    assert is_hot_list_eligible(match, team, match.away_team)


def test_a_real_country_code_still_gives_the_regional_baseline(db_session):
    assert _baseline(db_session, club(db_session, "Libertad", "ECU")) == 1620
    assert _baseline(db_session, club(db_session, "Inter Miami", "USA")) == 1520
    brazil = Team(name="Brazil", country_code="BRA", team_type="National", elo=1500)
    db_session.add(brazil)
    db_session.flush()
    assert _baseline(db_session, brazil) == 1620
    assert _baseline(db_session, club(db_session, "No Country")) == 1500


def test_every_seeded_club_competition_tells_where_its_clubs_play():
    names = [entry[0] for entry in DEFAULT_LEAGUES_TO_SEED if entry[1] != "International"]
    assert [name for name in names if len(origin_of([name]).confederations) != 1] == []


# --- name comparison --------------------------------------------------------------

@pytest.mark.parametrize("stored,given", [
    ("Internacional", "Inter"),
    ("Salisbury", "Bury"),
    ("Hapoel Tel Aviv", "APOEL"),
    ("Nottingham Forest", "Forest Green Rovers"),
])
def test_part_of_a_word_is_not_a_match(stored, given):
    assert not NameNormalizer().match_names(stored, given)
    assert not NameNormalizer().match_names(given, stored)


@pytest.mark.parametrize("stored,given", [
    ("Inter Miami", "Inter"),
    ("Nottingham Forest", "Forest"),
    ("Wolves", "Wolverhampton Wanderers FC"),
    ("Kauno Žalgiris", "Kauno Zalgiris"),
    ("Paris Saint Germain", "Paris Saint-Germain FC"),
])
def test_whole_words_still_match(stored, given):
    assert NameNormalizer().match_names(stored, given)
    assert NameNormalizer().match_names(given, stored)


@pytest.mark.parametrize("stored,given", [("Alavés", "Deportivo Alavés"), ("Malaga", "Málaga"), ("Wolves", "Wolverhampton Wanderers")])
def test_odds_match_whichever_side_has_the_other_spelling(db_session, monkeypatch, stored, given):
    monkeypatch.setenv("THE_ODDS_API_KEY", "test")
    row = tournament(db_session, league(db_session, "La Liga"))
    match = fixture(db_session, row, club(db_session, stored), club(db_session, "Getafe"))
    prices = [{"name": given, "price": 2.5}, {"name": "Draw", "price": 3.1}, {"name": "Getafe CF", "price": 2.9}]
    odds = [{"home_team": given, "away_team": "Getafe CF", "bookmakers": [{"markets": [{"outcomes": prices}]}]}]
    with patch("backend.services.odds.fetch_json_with_retry", return_value=odds):
        update_odds_from_api([match], db_session, sport_key="soccer_test")
    db_session.flush()
    stored_odds = db_session.query(FixtureOdds).filter_by(fixture_id=match.id).one()
    assert (stored_odds.odds_home, stored_odds.odds_draw, stored_odds.odds_away) == (2.5, 3.1, 2.9)


# --- ClubElo names ----------------------------------------------------------------

CLUBELO_NAMES = ["Barcelona", "Lille", "Besiktas", "Bodoe Glimt", "Elversberg", "Juventus", "Sporting"]


@pytest.mark.parametrize("name", ["Unknown Rovers", "Lillestrøm", "Barcelona SC", "Sporting KC"])
def test_a_weak_clubelo_match_is_no_match(name):
    assert fuzzy_match_team(name, CLUBELO_NAMES) == ("", 0.0)


@pytest.mark.parametrize("name,clubelo_name", [
    ("Beşiktaş", "Besiktas"), ("Bodø/Glimt", "Bodoe Glimt"), ("SV Elversberg", "Elversberg"), ("barcelona", "Barcelona"),
])
def test_clubelo_names_are_compared_without_accents(name, clubelo_name):
    match, confidence = fuzzy_match_team(name, CLUBELO_NAMES)
    assert match == clubelo_name
    assert confidence >= AUTO_APPROVE_CONFIDENCE


def test_two_equally_close_clubelo_names_are_no_match():
    assert fuzzy_match_team("Rovers A", ["Rovers B", "Rovers C"], cutoff=0.5) == ("", 0.0)


def test_review_does_not_hand_one_clubs_name_to_another(db_session, monkeypatch, tmp_path):
    for name in ("Juventus", "Juventud", "Hammarby FF"):
        club(db_session, name)
    db_session.commit()
    monkeypatch.setattr("backend.services.elo.fetch_clubelo_ratings", lambda: {"Juventus": 1800, "Hammarby": 1507})
    path = tmp_path / "review.json"
    assert review_elo_matches(db_session, output_path=str(path))
    rows = {row["api_football_name"]: row for row in json.loads(path.read_text(encoding="utf-8"))}
    assert (rows["Juventus"]["clubelo_name"], rows["Juventus"]["status"]) == ("Juventus", "approved")
    assert (rows["Juventud"]["clubelo_name"], rows["Juventud"]["status"]) == ("", "needs_review")
    # A weak guess is still shown to the reviewer.
    assert (rows["Hammarby FF"]["clubelo_name"], rows["Hammarby FF"]["status"]) == ("Hammarby", "needs_review")
