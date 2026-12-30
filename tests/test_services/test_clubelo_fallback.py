"""ClubElo ratings survive a dead CSV API (issue #164).

Order: CSV API, then clubelo.com/Ranking, then the approved rows of
elo_name_review.json. The HTML below is hand-made and copies the row structure
of the real page.
"""
import json
from datetime import datetime, timezone

import pytest

from backend.database import Competition, EloHistory, Team
from backend.services import elo as elo_module
from backend.services.elo import (
    fetch_clubelo_ratings,
    fuzzy_match_candidates,
    live_ratings,
    review_elo_matches,
    sync_ratings_for_competition,
)
from backend.services.ingestion.team_merge import apply_clubelo_to_canonical_clubs
from backend.services.rate_limiter import rate_limiter
from backend.services.seeder import fetch_and_seed_teams

NOW = datetime(2026, 12, 28, 6, tzinfo=timezone.utc)


def _club(name, link, elo, code="ABC", country="GER", rank="1"):
    return (
        f'<tr><td class="l"><a href="/{country}"><img loading="lazy" src="flags/x.png" alt="{country}"></a> '
        f'<span class="min481"><small> {rank} </small></span>            '
        f'<a href="/{link}"><span class="NonAst">{code}</span><span class="Ast">{name}</span></a></td>'
        f'<td class="r">{elo}</td></tr>'
    )


def _table(country, *rows):
    # "</td</tr>" is how the real page closes a league-average row.
    return (
        f'<div class="accordion-item"><div class="accordion-header"> <a href="X">{country}</a></div>'
        '<table class="ast"><tr><th class="l">Club</th><th class="r">Elo</th></tr>'
        '<tr><td class="l"><i> Level 1 (18 teams)</i></td><td><i>⌀1766</i></td</tr>'
        + "".join(rows)
        + "</table></div>"
    )


def _page(*tables):
    return (
        "<!DOCTYPE html><html><head><title>ClubElo</title></head><body>"
        # The page also lists its top clubs as script data, which is no table row.
        "<script>const eloData = [['<td class=\"l\"><a href=\"/Script\">"
        "<span class=\"Ast\">Script Club</span></a></td>', '2054']];</script>"
        "<p><small>Page created on 2026-12-27 22:26:26.</small></p>"
        + "".join(tables)
        + "</body></html>"
    )


REAL_ROWS = [
    _table(
        "Germany",
        _club("Bayern München", "Bayern", "2002", code="BMU"),
        _club("Großaspach", "grossaspach", "1206p", code="GRO"),
    ),
    _table(
        "England",
        _club("Liverpool", "Liverpool", "1930", country="ENG"),
        _club("Brighton &amp; Hove", "Brighton", "1898", country="ENG"),
    ),
    _table("Spain", _club("Athletic Club", "Bilbao", "1796", country="ESP")),
    _table(
        "South America",
        _club("Athletic", "athletic-club-mg", "1573", country="BRA"),
        _club("Liverpool", "LiverpoolUY", "1591", country="URU"),
        _club("Fortaleza", "fortaleza-ce", "1681", country="BRA"),
        _club("Fortaleza", "FortalezaFC", "1520", country="COL"),
    ),
]
SMALL_PAGE = _page(*REAL_ROWS)
FULL_PAGE = _page(*REAL_ROWS, _table("Filler", *[_club(f"Filler {i}", f"filler-{i}", "1400") for i in range(500)]))


def _csv(clubs):
    lines = ["Rank,Club,Country,Level,Elo,From,To"]
    lines += [f"1,{name},GER,1,{elo},2026-12-27,2026-12-28" for name, elo in clubs.items()]
    return "\n".join(lines)


FULL_CSV = _csv({"Bayern": 1990.6, "Liverpool": 1925.2, **{f"Csv {i}": 1400 for i in range(500)}})

REVIEW = [
    {"api_football_name": "Bayern München", "clubelo_name": "Bayern", "confidence": 0.9, "elo": 1888, "status": "approved"},
    {"api_football_name": "Athletic Club", "clubelo_name": "Bilbao", "confidence": 1.0, "elo": 1677, "status": "approved"},
    {"api_football_name": "Only Reviewed", "clubelo_name": "", "confidence": 1.0, "elo": 1555, "status": "approved"},
    {"api_football_name": "Omonia Nicosia", "clubelo_name": "Monaco", "confidence": 0.5, "elo": 1717, "status": "needs_review"},
]


@pytest.fixture(autouse=True)
def review_file(monkeypatch, tmp_path):
    path = tmp_path / "elo_name_review.json"
    path.write_text(json.dumps(REVIEW), encoding="utf-8")
    monkeypatch.setattr(elo_module, "ELO_REVIEW_PATH", str(path))
    monkeypatch.setattr("backend.services.ingestion.team_merge._REVIEW_FILE", path)
    return path


@pytest.fixture
def clubelo(monkeypatch):
    """Serve canned bodies per source, and record each call. None means a dead host."""
    def serve(csv=None, html=None):
        calls = []

        def fetch(url, *args, provider=None, **kwargs):
            calls.append((url, provider))
            body = html if url == "https://clubelo.com/Ranking" else csv
            if body is None:
                raise OSError("502 Bad Gateway")
            return body.encode("utf-8")

        monkeypatch.setattr(elo_module, "fetch_url_with_retry", fetch)
        return calls

    return serve


# --- CSV first ----------------------------------------------------------------

def test_a_complete_csv_is_used_alone(clubelo):
    calls = clubelo(csv=FULL_CSV, html=FULL_PAGE)
    ratings = fetch_clubelo_ratings("2026-12-28")
    assert calls == [("http://api.clubelo.com/2026-12-28", "clubelo")]
    assert ratings["Bayern"] == 1990
    assert set(ratings.sources.values()) == {"csv"}


def test_html_fills_a_thin_csv_without_overwriting_it(clubelo):
    clubelo(csv=_csv({"Liverpool": 1925.2}), html=FULL_PAGE)
    ratings = fetch_clubelo_ratings()
    assert (ratings["Liverpool"], ratings.sources["Liverpool"]) == (1925, "csv")
    assert (ratings["Bayern München"], ratings.sources["Bayern München"]) == (2002, "html")


# --- Ranking page ---------------------------------------------------------------

@pytest.mark.parametrize("csv", [None, "", "Rank,Club,Country,Level,Elo,From,To\n"], ids=["dead", "empty", "header only"])
def test_ranking_page_serves_when_the_csv_is_dead_or_empty(clubelo, csv):
    """Original failure: a dead CSV API left every caller with no ratings."""
    clubelo(csv=csv, html=FULL_PAGE)
    ratings = fetch_clubelo_ratings()
    assert ratings["Bayern München"] == 2002
    assert ratings["Großaspach"] == 1206  # "1206p" is provisional
    assert ratings["Brighton & Hove"] == 1898
    assert all(type(elo) is int for elo in ratings.values())


def test_header_average_and_script_rows_are_no_clubs(clubelo):
    clubelo(html=FULL_PAGE)
    names = {name for name in fetch_clubelo_ratings() if not name.startswith("Filler ")}
    assert names == {
        "Bayern München", "Großaspach", "Liverpool", "Brighton & Hove", "Athletic Club", "Athletic",
        "Bayern", "Bilbao",  # the approved CSV names of two of them
    }


def test_clubs_sharing_a_name_do_not_swap_ratings(clubelo):
    """The page lists Liverpool twice: the last row is the Uruguayan club."""
    clubelo(html=FULL_PAGE)
    ratings = fetch_clubelo_ratings()
    assert ratings["Liverpool"] == 1930
    assert "Fortaleza" not in ratings  # no link says which club owns the name


def test_dead_csv_and_ranking_page_fit_in_one_minute_of_quota(monkeypatch):
    """Regression: a second CSV attempt before the page used up the 2 calls a minute."""
    calls = []

    def fetch(url, *args, provider=None, **kwargs):
        if not rate_limiter.try_call(provider):
            raise RuntimeError("Rate limit safeguard triggered")
        calls.append(url)
        if "api.clubelo.com" in url:
            raise OSError("timed out")
        return FULL_PAGE.encode("utf-8")

    monkeypatch.setattr(elo_module, "fetch_url_with_retry", fetch)
    rate_limiter.reset()
    try:
        ratings = fetch_clubelo_ratings("2026-12-28")
    finally:
        rate_limiter.reset()
    assert calls == ["http://api.clubelo.com/2026-12-28", "https://clubelo.com/Ranking"]
    assert ratings["Bayern München"] == 2002


# --- Review file ------------------------------------------------------------------

def test_approved_review_rows_serve_when_both_live_sources_fail(clubelo):
    clubelo()
    ratings = fetch_clubelo_ratings()
    assert ratings == {"Bayern": 1888, "Bilbao": 1677, "Only Reviewed": 1555}
    assert set(ratings.sources.values()) == {"review"}
    assert live_ratings(ratings) == {}


def test_unapproved_review_rows_never_feed_ratings(clubelo):
    for html in (None, SMALL_PAGE, FULL_PAGE):
        clubelo(html=html)
        ratings = fetch_clubelo_ratings()
        assert "Monaco" not in ratings
        assert "Omonia Nicosia" not in ratings


@pytest.mark.parametrize("html", [SMALL_PAGE, FULL_PAGE], ids=["thin page", "full page"])
def test_a_review_rating_never_beats_the_live_one_for_the_same_club(clubelo, html):
    """The page says "Bayern München" and "Athletic Club"; callers ask for "Bayern" and "Bilbao"."""
    clubelo(html=html)
    ratings = fetch_clubelo_ratings()
    assert (ratings["Bayern"], ratings.sources["Bayern"]) == (2002, "html")
    assert (ratings["Bilbao"], ratings.sources["Bilbao"]) == (1796, "html")


def test_a_complete_page_leaves_the_review_file_out(clubelo):
    clubelo(html=FULL_PAGE)
    ratings = fetch_clubelo_ratings()
    assert "Only Reviewed" not in ratings
    clubelo(html=SMALL_PAGE)
    assert fetch_clubelo_ratings()["Only Reviewed"] == 1555


def test_no_source_at_all_gives_an_empty_result(clubelo, review_file):
    review_file.unlink()
    clubelo()
    assert not fetch_clubelo_ratings()


def test_the_log_names_the_source_and_its_age(clubelo, capsys):
    clubelo(html=SMALL_PAGE)
    fetch_clubelo_ratings()
    out = capsys.readouterr().out
    assert "ClubElo ranking page created on: 2026-12-27" in out
    assert "0 CSV, 8 Ranking page, 1 review file (last known, not live)" in out
    assert "skipped 1 names shared by several clubs: ['Fortaleza']" in out


# --- Callers --------------------------------------------------------------------------

def _league_and_bayern(db_session, elo):
    competition = Competition(name="Bundesliga", type="League")
    bayern = Team(name="Bayern München", team_type="Club", elo=elo, elo_basis="provider", elo_source="clubelo")
    db_session.add_all([competition, bayern])
    db_session.commit()
    return competition, bayern


def test_daily_sync_stores_the_live_rating(db_session, clubelo):
    competition, bayern = _league_and_bayern(db_session, elo=1950)
    clubelo(html=FULL_PAGE)
    assert sync_ratings_for_competition(db_session, competition, NOW) == 1
    assert bayern.elo == 2002


def test_daily_sync_keeps_stored_ratings_when_only_the_review_file_answers(db_session, clubelo):
    """The stored rating is newer than the review file, and tomorrow's sync must still run."""
    competition, bayern = _league_and_bayern(db_session, elo=2002)
    clubelo()
    assert sync_ratings_for_competition(db_session, competition, NOW) == 0
    assert bayern.elo == 2002
    assert db_session.query(EloHistory).count() == 0


def test_review_generator_refuses_to_run_on_review_ratings(db_session, clubelo, review_file):
    _league_and_bayern(db_session, elo=2002)
    clubelo()
    before = review_file.read_text(encoding="utf-8")
    assert review_elo_matches(db_session, output_path=str(review_file)) is False
    assert review_file.read_text(encoding="utf-8") == before


def _seed(db_session, monkeypatch, *teams):
    monkeypatch.setattr(
        "backend.services.providers.football_data.FootballDataProvider.fetch_teams",
        lambda self, competition_name, season: list(teams),
    )
    fetch_and_seed_teams(db_session, api_league_id=78, api_season=2026)


BAYERN = {"id": 5, "name": "FC Bayern München", "shortName": "Bayern"}


@pytest.mark.parametrize("html, expected", [(FULL_PAGE, 2002), (None, 1888)], ids=["page", "review file"])
def test_seeding_a_new_club_rates_it_from_the_page_or_the_review_file(
    db_session, monkeypatch, clubelo, html, expected
):
    clubelo(html=html)
    _seed(db_session, monkeypatch, BAYERN)
    bayern = db_session.query(Team).one()
    assert (bayern.elo, bayern.elo_source) == (expected, "clubelo")


def test_seeding_keeps_a_stored_rating_over_the_review_file(db_session, monkeypatch, clubelo):
    _, bayern = _league_and_bayern(db_session, elo=2002)
    clubelo()
    _seed(db_session, monkeypatch, BAYERN)
    assert bayern.elo == 2002


def test_seeding_uses_the_approved_name_before_the_short_name(db_session, monkeypatch, clubelo):
    """Football-Data calls Athletic Club "Athletic", which is a Brazilian club on the page."""
    clubelo(html=FULL_PAGE)
    _seed(db_session, monkeypatch, {"id": 77, "name": "Athletic Club", "shortName": "Athletic"})
    assert db_session.query(Team).one().elo == 1796


IBERIAN_PAGE = _page(_table(
    "Any",
    _club("Sporting KC", "SportingKC", "1449", country="USA"),
    _club("Sporting B", "SportingB", "1447", country="POR"),
    _club("Sporting", "Sporting", "1861", country="POR"),
    _club("Willem II", "WillemII", "1402", country="NED"),
))


def test_fuzzy_candidates_leave_out_other_countries_and_reserve_sides(clubelo):
    clubelo(html=IBERIAN_PAGE)
    ratings = fetch_clubelo_ratings()
    review_names = ["Bayern", "Bilbao", "Only Reviewed"]  # the review file gives no country
    assert fuzzy_match_candidates(ratings, "POR") == ["Sporting", *review_names]
    assert fuzzy_match_candidates(ratings, "NED") == ["Willem II", *review_names]
    assert fuzzy_match_candidates({"Arsenal": 1888}, "ENG") == ["Arsenal"]


def test_seeding_fuzzy_matches_only_against_those_candidates(db_session, monkeypatch, clubelo):
    """RapidFuzz scores "Sporting CP" 0.91 with "Sporting KC", 0.86 with "Sporting B", 0.84 with "Sporting"."""
    clubelo(html=IBERIAN_PAGE)
    offered = []
    monkeypatch.setattr(
        "backend.services.seeder.fuzzy_match_team",
        lambda name, candidates: offered.extend(candidates) or ("", 0.0),
    )
    _seed(db_session, monkeypatch, {
        "id": 498, "name": "Sporting Clube de Portugal", "shortName": "Sporting CP", "area": {"name": "Portugal"},
    })
    assert "Sporting" in offered
    assert not {"Sporting KC", "Sporting B", "Willem II"} & set(offered)


def test_alias_merge_prefers_the_live_rating_of_the_approved_name(db_session, clubelo, review_file):
    """"Paris Saint Germain" matches no page name, so the old review rating used to win."""
    review_file.write_text(json.dumps([
        {"api_football_name": "Paris Saint Germain", "clubelo_name": "Paris SG", "elo": 1967, "status": "approved"},
    ]), encoding="utf-8")
    paris = Team(name="Paris Saint Germain", team_type="Club", elo=1500, elo_source="clubelo")
    db_session.add(paris)
    db_session.commit()
    clubelo(html=_page(_table("France", _club("Paris SG", "ParisSG", "1995", country="FRA"))))
    apply_clubelo_to_canonical_clubs(db_session, ["Paris Saint Germain"])
    assert paris.elo == 1995
